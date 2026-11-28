"""插件控制台页面的后端接口与数据整形层。

各 handler 通过 ``web_compat`` 读取请求并返回统一 JSON，不直接操作 HTTP
响应对象。全局设置依据 ``_conf_schema.json`` 过滤并转换提交字段；群设置只允许
配置模型声明的覆盖字段；记忆管理接口则将 SQLite 存储结果加工成控制台需要的
分页、统计、自检和清理数据。前端由 ``views/console`` 下的脚本通过 AstrBot
插件视图 bridge 调用这些处理器。
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .block_store import (
    PermanentRecordError,
    default_reason,
    format_remaining,
    parse_duration_seconds,
)
from .config_model import (
    DEFAULT_GROUP_SUMMARY_PROMPT,
    DEFAULT_MODEL_CHOICE_PROMPT,
    DEFAULT_PRIVATE_SUMMARY_PROMPT,
    GROUP_FIELD_BY_PATH,
    GROUP_OVERRIDE_FIELDS,
    build_global_snapshot,
    build_schema_patch,
    coerce_group_value,
    deep_merge,
    get_by_path,
)
from .constants import IMPORTANCE_DEFAULT, IMPORTANCE_MAX
from .memory_store import compute_effective_importance
from .web_compat import JsonBodyError, fail, header_get, ok, query_get, read_json

# 屏蔽接口的群号白名单：纯数字群号，或「平台:群号」形式；长度另设上限。
_GROUP_ID_RE = re.compile(r"^(?:[A-Za-z0-9_.\-]{1,32}:)?\d{1,20}$")
_GROUP_ID_MAX_LEN = 64

# 记忆列表接口只回传轻量元数据：证据类大字段留给详情接口，避免一页
# 200 条各带数 KB 正文把页面拖慢（F40）。
_RAG_LIST_BULK_KEYS = ("source_messages", "quotes", "evidence")
_RAG_LIST_METADATA_MAX_BYTES = 1024
_RAG_LIST_SCALAR_MAX_CHARS = 200

# r5（PR-08）：记忆「可见范围」与「来源」的展示口径。
# 与 memory_scope.py 的可见性规则对应：私聊作用域不跨会话；普通群记忆绑定
# 写入会话；全局层（group_scope 为空）记忆随参与者跨群，无参与者时按全局展示。
_MEMORY_VISIBILITIES = ("session", "cross_group", "private", "global")
_PRIVATE_SCOPE_MARK = ":private:"
# 调试接口允许透传的记忆类型（与 memory_store 已有的 kind 枚举一致）。
_DEBUG_MEMORY_KINDS = frozenset(
    {"fact", "episode", "plan", "preference", "relation", "experience"}
)

# r5（PR-03）：调试/轨迹接口可能回传记忆摘要，禁止把服务器绝对路径带到前端（F43）。
_ABS_PATH_RE = re.compile(r"(?<![\w:/])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"']+")
_PATH_PLACEHOLDER = "[路径]"


def _as_int(value: Any, default: int = 0) -> int:
    """把调试接口里的任意值安全转成整数，非法值回落到默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """把调试接口里的任意值安全转成浮点数，非法值回落到默认值。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class _ParamError(ValueError):
    """请求参数类型非法；由 handler 统一转成 fail() 响应（r6 审查 P2）。"""


_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})


def _as_bool(value: Any) -> bool:
    """严格解析请求布尔参数，避免字符串误判（r6 审查 P2）。

    Python 中非空字符串都是真值，``bool("false") is True``。这里只接受
    JSON 原生布尔值、整数 0/1，以及约定的真/假字符串；其余类型（含
    ``None``、空串、列表、对象和其他数字）抛 :class:`_ParamError`，由调用方
    返回统一参数错误，不静默猜测调用方意图。

    Args:
        value: 请求体或 query 中的原始值。

    Returns:
        解析后的布尔值。

    Raises:
        _ParamError: 值不是约定可接受的布尔形式。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUE_TOKENS:
            return True
        if token in _FALSE_TOKENS:
            return False
    raise _ParamError(f"不是有效的布尔值: {value!r}")


def _payload_bool(
    payload: dict[str, Any], key: str, default: bool = False
) -> bool:
    """从 JSON 请求体读取布尔参数；缺省用 default，非法值抛 _ParamError。"""
    if key not in payload:
        return default
    return _as_bool(payload.get(key))


def _query_bool(name: str, default: bool = False) -> tuple[bool, str | None]:
    """读取 query 布尔参数；返回 (值, 错误文案)，缺省/空串用 default。"""
    raw = query_get(name, None)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default, None
    try:
        return _as_bool(raw), None
    except _ParamError:
        return default, f"查询参数 {name} 必须是布尔值（true/false/1/0）"


def _memory_visibility(item: Any) -> str:
    """返回一条记忆的可见范围枚举：session / cross_group / private / global。

    私聊作用域优先；普通群作用域绑定写入会话；全局层作用域（``group_scope``
    为空）在有参与者时随参与者跨群，否则按全局层展示（r5 PR-08）。
    """
    if not isinstance(item, dict):
        return "global"
    scope = str(item.get("group_scope") or "").strip()
    if _PRIVATE_SCOPE_MARK in scope.lower():
        return "private"
    if not scope:
        roles = item.get("related_role_ids")
        return "cross_group" if roles else "global"
    return "session"


def _memory_origin_label(item: Any, group_names: dict[str, str] | None = None) -> str:
    """返回记忆列表「来源」列文案：群名 / 私聊 / 全局。"""
    if not isinstance(item, dict):
        return "全局"
    if _memory_visibility(item) == "private":
        return "私聊"
    if not str(item.get("group_scope") or "").strip():
        return "全局"
    group_id = str(item.get("group_id") or "").strip()
    if not group_id:
        return "群聊"
    name = (group_names or {}).get(group_id, "")
    if name:
        return name
    return f"群 {group_id}"


def _memory_quality(item: Any) -> str:
    """返回记忆质量标记：低质量为 ``"low"``，其余为空串（r5 PR-07）。"""
    if not isinstance(item, dict):
        return ""
    meta = item.get("extra_metadata")
    if isinstance(meta, dict):
        value = str(meta.get("quality") or "").strip().lower()
        if value == "low":
            return "low"
    return "low" if str(item.get("quality") or "").strip().lower() == "low" else ""


def _sanitize_absolute_paths(text: str) -> str:
    """把文本里的服务器绝对路径替换成占位符，避免经页面接口外泄（F43）。"""
    cleaned = _ABS_PATH_RE.sub(_PATH_PLACEHOLDER, str(text or ""))
    return _WIN_PATH_RE.sub(_PATH_PLACEHOLDER, cleaned)


def _sanitize_api_payload(value: Any) -> Any:
    """递归清理调试结果显示字段里的绝对路径；数字/布尔等原样返回。"""
    if isinstance(value, str):
        return _sanitize_absolute_paths(value)
    if isinstance(value, dict):
        return {key: _sanitize_api_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_api_payload(item) for item in value]
    return value

# r3.3 开发者模式：密钥只保存加盐哈希，令牌只存在进程内存、30 分钟后过期。
# r7（用户指定，2026-11-19）：开发者密钥恒为固定项目密钥，明文只记录在工作区
# AGENTS.md，不进入源码、发布包或发布文档；源码仅保存加盐 SHA-256。仍可用宿主
# 环境变量 ACTIVE_REPLY_DEV_KEY（至少 16 位）覆盖以轮换。
_DEV_KEY_SALT = "ActiveReply::devkey::v1::"
_DEV_KEY_ENV = "ACTIVE_REPLY_DEV_KEY"
_DEV_KEY_MIN_LEN = 16
_DEV_KEY_BUILTIN_SHA256 = (
    "87734c8bcb6f0975e3cd1c2b288b1bb25b40f53214c04c50b83c2be20dae4782"
)
_DEV_TOKEN_TTL_SEC = 1800
_DEV_MAX_FAILS = 5
_DEV_FAIL_WINDOW_SEC = 600
_DEV_INVALID_MSG = "开发者密钥无效或已过期，请重新进入开发者模式"
_DEV_DISABLED_MSG = (
    "开发者模式未启用：请在宿主环境设置 ACTIVE_REPLY_DEV_KEY（至少 "
    f"{_DEV_KEY_MIN_LEN} 位）后重启插件"
)


def _resolve_dev_key_sha256() -> str:
    """解析当前生效的开发者密钥哈希。

    r6（审查 P2）曾改为未配置即禁用；r7 按用户要求恢复固定项目密钥：未设置
    环境变量时使用内置固定密钥的加盐哈希（明文只记录在工作区 AGENTS.md，
    不写入源码/发布包），仍可用 ``ACTIVE_REPLY_DEV_KEY``（至少 16 位）覆盖以
    轮换。模块加载时只计算一次哈希，日志只提示配置状态，不打印密钥或哈希。
    """
    env_key = os.environ.get(_DEV_KEY_ENV, "")
    if not env_key:
        logger.info(
            "[ActiveReply] 使用固定项目开发者密钥；如需轮换，请设置环境变量 %s"
            "（至少 %s 位）后重启插件。",
            _DEV_KEY_ENV,
            _DEV_KEY_MIN_LEN,
        )
        return _DEV_KEY_BUILTIN_SHA256
    if len(env_key) < _DEV_KEY_MIN_LEN:
        logger.warning(
            "[ActiveReply] 环境变量 %s 长度不足 %s 位，已改用固定项目开发者密钥；"
            "请改用至少 %s 位的密钥并重启插件。",
            _DEV_KEY_ENV,
            _DEV_KEY_MIN_LEN,
            _DEV_KEY_MIN_LEN,
        )
        return _DEV_KEY_BUILTIN_SHA256
    return hashlib.sha256((_DEV_KEY_SALT + env_key).encode("utf-8")).hexdigest()


# 模块加载时解析一次，供 dev_login 做常量时间比较。
_DEV_KEY_EFFECTIVE_SHA256 = _resolve_dev_key_sha256()


async def _read_payload() -> tuple[dict[str, Any], str]:
    """读取 JSON 请求体；解析失败时返回错误文案而不是静默当作空对象。

    Returns:
        ``(payload, error)``；``error`` 非空表示请求体语法错误，调用方应
        直接返回 ``fail(error)``（F22）。
    """
    try:
        return await read_json(), ""
    except JsonBodyError as exc:
        return {}, str(exc)


def bind_memory_switch_patch(patch: dict[str, Any]) -> None:
    """让记忆 RAG 总开关和自动记忆开关保持同值。

    任一开关出现在补丁里时，同步另一个字段；这样自动记忆页和全局设置页
    无论从哪边切换，保存后的状态都一致。
    """
    memory = patch.get("memory_rag")
    if not isinstance(memory, dict):
        return
    control = memory.get("memory_control")
    generation = memory.get("memory_generation")
    if isinstance(control, dict) and "enable" in control:
        value = bool(control["enable"])
        if isinstance(generation, dict):
            generation["auto_extract_enable"] = value
        else:
            memory["memory_generation"] = {"auto_extract_enable": value}
    elif isinstance(generation, dict) and "auto_extract_enable" in generation:
        value = bool(generation["auto_extract_enable"])
        if isinstance(control, dict):
            control["enable"] = value
        else:
            memory["memory_control"] = {"enable": value}


class PageApi:
    """将控制台路由操作映射到插件配置、存储和运行状态的适配器。

    实例不拥有独立业务状态，而是引用插件对象并委托给其配置模型、群配置仓库、
    记忆存储和运行态。响应使用 ``ok``/``fail`` 统一包装，避免每个端点自行
    决定错误结构或重复实现配置校验。
    """

    def __init__(self, plugin: Any) -> None:
        """保存插件实例，以便各页面处理器访问配置、存储和运行状态。"""
        # 保留插件实例，以共享配置、存储、提供商列表与运行时状态。
        self.plugin = plugin
        # r3.3：开发者令牌与失败时间戳都只放进程内存，插件重载后自然失效。
        self._dev_tokens: dict[str, float] = {}
        self._dev_fail_times: list[float] = []
        # 修复预览缓存：模型复核成本较高，确认应用时复用最近一次预览，
        # 避免第二次再调用模型；缓存只存在进程内。
        self._kind_repair_preview: tuple[
            float, list[dict[str, Any]], list[dict[str, Any]]
        ] = (0.0, [], [])
        # C20/B-L5：预览缓存串行更新，避免并发预览互相覆盖。
        self._kind_repair_preview_lock = asyncio.Lock()
        # r65：界面偏好与引导状态共用 console_ui_state.json，写入需串行。
        self._ui_state_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # 展示与校验辅助
    # ------------------------------------------------------------------ #
    @staticmethod
    def _display_data_dir(path: Any) -> str:
        """只回传数据目录名，避免向控制台暴露服务器绝对路径（F43）。"""
        try:
            name = Path(path).name
        except (TypeError, ValueError):
            return ""
        return name or "."

    @staticmethod
    def _safe_until(value: Any) -> float:
        """把屏蔽记录的 ``until`` 安全转成浮点，坏值按永久处理（F24）。"""
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _valid_group_id(value: Any) -> str:
        """校验屏蔽接口的 ``group_id``，非法时返回空字符串（F24）。"""
        text = str(value or "").strip()
        if not text or len(text) > _GROUP_ID_MAX_LEN:
            return ""
        if not _GROUP_ID_RE.fullmatch(text):
            return ""
        return text

    @classmethod
    def _compact_list_metadata(cls, meta: Any) -> dict[str, Any]:
        """裁剪列表接口的 ``extra_metadata``，大字段只在详情接口返回（F40）。

        ``source_messages`` / ``quotes`` / ``evidence`` 往往是完整的消息正文，
        列表页并不展示；超过序列化上限后再退化为只保留短标量字段。
        """
        if not isinstance(meta, dict):
            return {}
        compact = {
            key: value
            for key, value in meta.items()
            if key not in _RAG_LIST_BULK_KEYS
        }
        try:
            size = len(json.dumps(compact, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            return {}
        if size <= _RAG_LIST_METADATA_MAX_BYTES:
            return compact
        trimmed: dict[str, Any] = {}
        for key, value in compact.items():
            if (
                isinstance(value, (str, int, float, bool)) or value is None
            ) and len(str(value)) <= _RAG_LIST_SCALAR_MAX_CHARS:
                trimmed[key] = value
        # 列表展开详情直接用这份元数据渲染角色昵称；不能因为总字节超限
        # 就把 participant_identities 丢掉，否则界面全部退化成“用户#后四位”。
        identities = compact.get("participant_identities")
        if isinstance(identities, list):
            compact_identities = []
            for entry in identities[:8]:
                if not isinstance(entry, dict):
                    continue
                compact_identities.append(
                    {
                        key: entry.get(key)
                        for key in ("sender_id", "display_name", "is_bot")
                        if key in entry
                    }
                )
            if compact_identities:
                trimmed["participant_identities"] = compact_identities
        return trimmed

    @staticmethod
    def _plugin_version() -> str:
        """复用 main.PLUGIN_VERSION，避免两处 metadata 解析漂移。"""
        try:
            from .main import PLUGIN_VERSION

            return PLUGIN_VERSION
        except Exception:
            return "unknown"

    def _embedding_options(self) -> list[dict[str, str]]:
        """列出当前可用的 embedding 提供商，方便用户复制 ID / 模型名。"""
        options: list[dict[str, str]] = []
        try:
            providers = self.plugin.context.get_all_embedding_providers() or []
        except Exception:
            return options
        for provider in providers:
            provider_id, model = self.plugin._provider_meta_label(provider)
            if provider_id or model:
                options.append({"id": provider_id, "model": model})
        return options

    # ------------------------------------------------------------------ #
    # 全局配置
    # ------------------------------------------------------------------ #
    def _schema_path(self) -> Path:
        """返回插件目录中的 JSON 配置 schema 文件路径。"""
        # schema 与插件源码同目录，避免依赖 AstrBot 当前工作目录。
        return Path(__file__).with_name("_conf_schema.json")

    def _load_schema(self) -> dict[str, Any]:
        """读取页面表单 schema；失败时记录错误并返回空对象。"""
        # 读取全局配置表单定义；失败时记录日志并返回空 schema。
        try:
            return json.loads(self._schema_path().read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取配置 schema 失败: {exc}")
            return {}

    def _inject_memory_tuning_values(self, values: dict[str, Any]) -> None:
        """把解析后的记忆调优值填到新路径 runtime.memory_tuning（r3.3n）。

        这些配置从 memory_rag 迁到「调用配置」，旧配置仍保留在原路径；
        这里把当前生效值写到新路径，保证页面显示的是实际值、保存后也不会
        用 schema 默认值覆盖用户历史设置。
        """
        try:
            rag = self.plugin._global_cfg().memory_rag
        except Exception:
            return
        mapping = {
            "recall_k": rag.recall_k,
            "max_return_results": rag.max_return_results,
            "memory_online_scan_limit": rag.online_scan_limit,
            "memory_min_similarity": rag.min_similarity,
            "memory_mmr_enabled": rag.mmr_enabled,
            "memory_kind_badge": rag.kind_badge,
            "memory_entity_boost": rag.entity_boost,
            "memory_lexical_recall": rag.lexical_recall,
            "memory_embedding_cache_ttl": rag.embedding_cache_ttl,
            "memory_embedding_cache_size": rag.embedding_cache_size,
            "memory_recall_cache_ttl_sec": rag.recall_cache_ttl,
            "memory_recall_cache_entries": rag.recall_cache_entries,
            "memory_dedup_threshold": rag.dedup_threshold,
            "memory_conflict_threshold": rag.conflict_threshold,
            "memory_window_gap_minutes": rag.window_gap_minutes,
            "memory_importance_decay": rag.importance_decay_enable,
            "memory_importance_decay_rate": rag.importance_decay_rate,
            "memory_importance_decay_floor": rag.importance_decay_floor,
            "memory_importance_decay_access_window_days": (
                rag.importance_decay_access_window_days
            ),
            "memory_importance_decay_access_max_count": (
                rag.importance_decay_access_max_count
            ),
            "memory_importance_protected_threshold": rag.importance_protected_threshold,
            "memory_archive_retention_days": rag.archive_retention_days,
        }
        runtime = values.get("runtime")
        if not isinstance(runtime, dict):
            runtime = {}
            values["runtime"] = runtime
        tuning = runtime.get("memory_tuning")
        if not isinstance(tuning, dict):
            tuning = {}
            runtime["memory_tuning"] = tuning
        for key, value in mapping.items():
            tuning[key] = value

    def _inject_memory_engine_values(self, values: dict[str, Any]) -> None:
        """把解析后的记忆引擎开关回填到 runtime.memory_engine（v1.1.0 r8）。

        新键默认不在旧配置里；回填后页面显示实际生效值，保存时也不会被
        schema 默认值覆盖。所有开关默认关闭，关闭时行为与原版一致。
        """
        try:
            engine = self.plugin._global_cfg().runtime.memory_engine
        except Exception:
            return
        runtime = values.get("runtime")
        if not isinstance(runtime, dict):
            runtime = {}
            values["runtime"] = runtime
        node = runtime.get("memory_engine")
        if not isinstance(node, dict):
            node = {}
            runtime["memory_engine"] = node
        node.update(
            {
                "memory_atom_enabled": engine.atom_enabled,
                "memory_atom_shadow_recall": engine.atom_shadow_recall,
                "memory_new_recall_shadow": engine.new_recall_shadow,
                "memory_atom_backfill_batch_size": engine.atom_backfill_batch_size,
                "memory_profile_enabled": engine.profile_enabled,
                "memory_profile_inject_enabled": engine.profile_inject_enabled,
                "memory_entity_index_enabled": engine.entity_index_enabled,
                "memory_graph_shadow_recall": engine.graph_shadow_recall,
            }
        )

    async def get_config(self) -> dict[str, Any]:
        """返回配置 schema 与当前配置值，供页面渲染全局设置表单。"""
        values = copy.deepcopy(dict(self.plugin.config))
        self._inject_memory_tuning_values(values)
        self._inject_memory_engine_values(values)
        # C9/B-M2：/config 会回传全部配置；开发者提示词只在 dev 接口返回。
        self._strip_dev_prompt_values(values)
        return ok(
            {
                "schema": self._load_schema(),
                "values": values,
                "providers": self._provider_options(),
                "embedding_providers": self._embedding_options(),
            }
        )

    @staticmethod
    def _strip_dev_prompt_values(values: dict[str, Any]) -> None:
        """剔除 /config 返回值里的开发者提示词字段（C9/B-M2）。"""
        memory = values.get("memory_rag")
        if not isinstance(memory, dict):
            return
        for key in ("memory_group_prompt", "memory_private_prompt"):
            memory.pop(key, None)
        active = values.get("active_reply")
        if isinstance(active, dict):
            active.pop("model_choice_prompt", None)
        generation = memory.get("memory_generation")
        if isinstance(generation, dict):
            for key in list(generation):
                if str(key).endswith("_prompt"):
                    generation.pop(key, None)

    def _apply_config_patch(
        self,
        patch: dict[str, Any],
        *,
        error_prefix: str,
        require_saver: bool = True,
    ) -> tuple[str | None, str]:
        """统一配置补丁：快照 → 合并 → 写内存/磁盘 → 失败回滚。

        返回 ``(error, warning)``；成功时 error 为 None。``require_saver=False``
        允许宿主不支持写盘，仅本次运行生效。
        """
        previous = copy.deepcopy(dict(self.plugin.config))
        bind_memory_switch_patch(patch)
        merged = deep_merge(copy.deepcopy(previous), patch)
        warning = ""
        try:
            # C41/F-B4：逐键深合并，避免先 clear() 造成读到空配置的窗口。
            self._merge_config_in_place(self.plugin.config, merged)
            saver = getattr(self.plugin, "_save_config", None)
            if not callable(saver):
                if require_saver:
                    raise RuntimeError("当前 AstrBot 版本不支持自动保存")
                warning = "当前 AstrBot 版本不支持自动保存，配置仅在本次运行生效"
            else:
                saver()
        except Exception as exc:
            logger.error(f"[ActiveReply] {error_prefix}: {exc}", exc_info=True)
            self._restore_config(previous)
            self.plugin.invalidate_config_cache()
            return f"{error_prefix}：{exc}", ""
        self.plugin.invalidate_config_cache()
        return None, warning

    async def save_config(self) -> dict[str, Any]:
        """按 schema 校验并保存全局配置。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        values = (
            payload.get("values") if isinstance(payload.get("values"), dict) else {}
        )
        if not values:
            return fail("没有需要保存的配置项")

        schema = self._load_schema()
        if not schema:
            return fail("配置 schema 不可用")

        patch = build_schema_patch(schema, values)
        if not patch:
            return fail("没有可保存的配置项（提交的值与 schema 不匹配）")
        error, warning = self._apply_config_patch(
            patch, error_prefix="保存配置失败", require_saver=False
        )
        if error:
            return fail(error)
        logger.info(
            "[ActiveReply] 页面保存全局配置 | 字段数=%s 写盘=%s",
            len(patch),
            "成功" if not warning else "失败",
        )
        return ok({"saved": True, "warning": warning, "applied": patch})

    # ------------------------------------------------------------------ #
    # 概览
    # ------------------------------------------------------------------ #
    def _memory_stats(self) -> dict[str, Any]:
        """统一的记忆统计入口：总数、来源与今日新增，供两个页面复用。

        本方法是同步纯函数，内部所有 SQLite 访问（``get_stats`` /
        ``source_counts`` / ``count_since``）都集中在这里；调用方必须通过
        ``await asyncio.to_thread(self._memory_stats)`` 执行，避免同步数据库
        操作阻塞事件循环。
        """
        store = self.plugin.memory_store
        if store is None:
            return {}
        stats = store.get_stats()
        counts = store.source_counts()
        now = datetime.datetime.now(self.plugin._tzinfo())
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        stats["source_counts"] = {
            "keyword": int(counts.get("keyword", 0)),
            "model": int(counts.get("model", 0)),
            "manual": int(counts.get("manual", 0)),
            "consolidation": int(counts.get("consolidation", 0)),
        }
        stats["today"] = int(store.count_since(today_start))
        # r3.3k：遗忘可见性统计（即将过期 / 已过期未归档 / 已归档）。
        try:
            stats.update(store.forgetting_counts(now=time.time()))
        except Exception as exc:  # 统计失败不影响记忆列表
            logger.debug(f"[ActiveReply] 读取遗忘统计失败: {exc}")
        # r3.3l：最近 7 天新归档数量与原因分布（每周遗忘汇总）。
        try:
            stats.update(store.weekly_forgetting_counts(now=time.time()))
        except Exception as exc:
            logger.debug(f"[ActiveReply] 读取每周遗忘统计失败: {exc}")
        # r5（PR-08）：作用域分布统计。存储层实现 scope_stats 时直接合并；
        # 旧存储或统计失败时保留 0/空结构，状态页仍能渲染。
        stats.setdefault("private_users", 0)
        stats.setdefault("global_count", 0)
        stats.setdefault("group_top", [])
        stats.setdefault(
            "visibility_counts",
            {"session": 0, "cross_group": 0, "private": 0, "global": 0},
        )
        scope_stats = getattr(store, "scope_stats", None)
        if callable(scope_stats):
            try:
                extra = scope_stats()
            except Exception as exc:  # 统计失败不影响记忆列表
                logger.debug(f"[ActiveReply] 读取作用域统计失败: {exc}")
                extra = None
            if isinstance(extra, dict):
                for key in (
                    "private_users",
                    "global_count",
                    "group_top",
                    "visibility_counts",
                ):
                    value = extra.get(key)
                    if value is not None:
                        stats[key] = value
        # r42：分类待复核的记忆数（状态页「待处理」展示）。
        stats.setdefault("needs_review", 0)
        review_counter = getattr(store, "kind_review_count", None)
        if callable(review_counter):
            try:
                stats["needs_review"] = int(review_counter())
            except Exception as exc:
                logger.debug(f"[ActiveReply] 读取待复核记忆统计失败: {exc}")
        # r41：近 7 天每日新增记忆（含今日），供状态页头图趋势条使用。
        try:
            midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
            daily_new: list[int] = []
            for offset in range(6, -1, -1):
                start = midnight - datetime.timedelta(days=offset)
                end = start + datetime.timedelta(days=1)
                since_start = int(store.count_since(start.timestamp()))
                since_end = int(store.count_since(end.timestamp()))
                daily_new.append(max(0, since_start - since_end))
            stats["daily_new"] = daily_new
            stats["daily_new_start"] = (
                midnight - datetime.timedelta(days=6)
            ).strftime("%Y-%m-%d")
        except Exception as exc:
            logger.debug(f"[ActiveReply] 读取近 7 天新增记忆失败: {exc}")
            stats["daily_new"] = []
            stats["daily_new_start"] = ""
        return stats

    # 召回指标键名：与 main.py 主流程 bump_metric 写入 RuntimeState.turn_usage
    # 的键保持一致（recall_deadline_hit / embedding_timeout / recall_degraded 等）。
    _RECALL_METRIC_KEYS = (
        "recall_ms",
        "memory_hits",
        "lexical_hits",
        "embedding_cache_hit",
        "recall_cache_hit",
        "recall_deadline_hit",
        "embedding_timeout",
        "recall_degraded",
        # N-06：并行取舍与分阶段耗时也要在控制台可见。
        "embedding_wasted",
        "lexical_ms",
        "embedding_ms",
        "vector_ms",
        # P1-3：词法超时后转向量兜底的次数（与整体降级区分）。
        "lexical_timeout",
        # 这些状态原先只写不读；纳入运行态快照后可在诊断接口看到。
        "recall_abandoned",
        "recall_busy",
        "embedding_write_timeout",
        "tool_recall_busy",
        # r5（PR-02/PR-03）：召回轨迹写入次数，供状态页/诊断核对追踪是否生效。
        "trace_recorded",
    )

    def _runtime_metrics(self) -> dict[str, Any]:
        """读取最近一轮的记忆召回指标，供状态页展示耗时与降级情况。

        只读进程内的 ``RuntimeState``（纯内存，不触碰存储），因此无需线程池。
        运行态或轮次数据缺失时返回空 dict；存在运行态时保证指标键稳定出现，
        缺失的计数器按 0 返回，而不是让整个概览接口失败。
        """
        state = getattr(self.plugin, "state", None)
        if state is None:
            return {}
        usage_map = getattr(state, "turn_usage", None) or {}
        started_map = getattr(state, "turn_started_at", None) or {}
        # 取最近开始的一轮；没有轮次时间时退回第一个有数据的来源。
        origin = ""
        latest = -1.0
        for key, stamp in started_map.items():
            try:
                value = float(stamp)
            except (TypeError, ValueError):
                continue
            if value >= latest:
                latest = value
                origin = str(key)
        if not origin and usage_map:
            origin = str(next(iter(usage_map)))
        bucket = usage_map.get(origin) or {}
        metrics: dict[str, Any] = {"origin": origin}
        for key in self._RECALL_METRIC_KEYS:
            try:
                metrics[key] = int(bucket.get(key, 0) or 0)
            except (TypeError, ValueError):
                metrics[key] = 0
        metrics["degraded"] = bool(
            metrics["recall_deadline_hit"]
            or metrics["embedding_timeout"]
            or metrics["recall_degraded"]
        )
        # C42/F-B3：召回并发槽用量（启动时读配置，busy 峰值为进程内累计）。
        limiter = getattr(self.plugin, "_recall_limiter", None)
        metrics["recall_slots_busy_peak"] = int(
            getattr(limiter, "busy_peak", 0) or 0
        )
        metrics["recall_slots_limit"] = int(getattr(limiter, "limit", 0) or 0)
        metrics["auto_extract"] = self._auto_extract_metrics(state)
        return metrics

    @staticmethod
    def _auto_extract_metrics(state: Any) -> dict[str, Any]:
        """汇总后台记忆抽取的运行态计数；结构缺失时返回空 dict。

        运行态目前只按来源记录待抽取消息数、最近抽取时间和重试次数，没有
        「累计抽取次数」字段，因此这里不臆造该数字；前端如需展示可先用
        ``origins`` 表示有过抽取的来源数。
        """
        counters = getattr(state, "extract_counters", None)
        last_at = getattr(state, "last_extract_at", None)
        retries = getattr(state, "extract_retries", None)
        if not any(isinstance(item, dict) for item in (counters, last_at, retries)):
            return {}
        try:
            pending = sum(int(value or 0) for value in (counters or {}).values())
            retry_total = sum(int(value or 0) for value in (retries or {}).values())
            last_value = max(
                (float(value) for value in (last_at or {}).values()), default=0.0
            )
        except (TypeError, ValueError):
            return {}
        return {
            "pending_messages": pending,
            "retries": retry_total,
            "last_at": last_value,
            "origins": len(counters or {}),
        }

    async def overview(self) -> dict[str, Any]:
        """汇总插件版本、群组、记忆统计、提供商和功能开关。"""
        # 汇总版本、群、记忆、Embedding 和全局开关供状态页一次渲染。
        plugin = self.plugin
        cfg = plugin._global_cfg()
        force, force_error = _query_bool("force")
        if force_error:
            return fail(force_error)
        try:
            groups = await plugin.collect_groups(force=force)
        except Exception as exc:
            logger.error(f"[ActiveReply] 获取群列表失败: {exc}", exc_info=True)
            groups = []

        stats: dict[str, Any] = {}
        try:
            stats = await asyncio.to_thread(self._memory_stats)
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取记忆统计失败: {exc}", exc_info=True)

        metrics: dict[str, Any] = {}
        try:
            metrics = self._runtime_metrics()
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取召回指标失败: {exc}", exc_info=True)

        embedding_options = self._embedding_options()
        embedding = {
            "available": bool(embedding_options),
            "count": len(embedding_options),
            "configured": bool(cfg.memory_rag.embedding_provider_id),
            "providers": embedding_options,
        }

        # r41：今日运行概览（主动回复、召回命中、活跃群、7 天趋势）。
        today: dict[str, Any] = {
            "date": "",
            "replies": {"triggers": 0, "sent": 0, "failed": 0},
            "recall": {"rounds": 0, "hits": 0, "injected": 0},
            "active_groups": 0,
            "groups_total": len(groups),
            "memory_new": int(stats.get("today") or 0),
            "daily_new": [],
            "daily_new_start": "",
        }
        try:
            snapshot = getattr(plugin.state, "daily_snapshot", None)
            snap = snapshot() if callable(snapshot) else {}
            snap = snap if isinstance(snap, dict) else {}
            counters = snap.get("counters")
            counters = counters if isinstance(counters, dict) else {}
            active_groups = snap.get("active_groups")
            active_groups = active_groups if isinstance(active_groups, list) else []
            daily_new = stats.get("daily_new")
            daily_new = daily_new if isinstance(daily_new, list) else []
            today.update(
                {
                    "date": str(snap.get("date") or ""),
                    "replies": {
                        "triggers": int(counters.get("reply_triggers", 0) or 0),
                        "sent": int(counters.get("reply_sent", 0) or 0),
                        "failed": int(counters.get("reply_failed", 0) or 0),
                    },
                    "recall": {
                        "rounds": int(counters.get("recall_rounds", 0) or 0),
                        "hits": int(counters.get("recall_hits", 0) or 0),
                        "injected": int(counters.get("inject_items", 0) or 0),
                    },
                    "active_groups": len(active_groups),
                    "memory_new": int(stats.get("today") or 0),
                    "daily_new": [int(value or 0) for value in daily_new][-7:],
                    "daily_new_start": str(stats.get("daily_new_start") or ""),
                }
            )
        except Exception as exc:
            logger.debug(f"[ActiveReply] 读取今日运行概览失败: {exc}")

        return ok(
            {
                "version": self._plugin_version(),
                "timezone": plugin._resolve_timezone_name(),
                # 只回传目录名：绝对路径属于服务器内部信息（F43）。
                "data_dir": self._display_data_dir(plugin.data_dir),
                "groups": groups,
                "stats": stats,
                "metrics": metrics,
                "today": today,
                "embedding": embedding,
                "global": build_global_snapshot(cfg),
                "switches": {
                    "active_reply": cfg.active_reply.enable,
                    "mode": cfg.active_reply.mode,
                    "context": cfg.group_context.enable,
                    "react_pattern": cfg.group_reply.react_pattern,
                    "smart_reply": cfg.smart_reply_enabled,
                    "web_search": cfg.web_search.enable,
                    "memory_rag": cfg.memory_rag.enable,
                },
                "memory_engine": {
                    "fts_enabled": bool(
                        getattr(plugin.memory_store, "fts_enabled", False)
                    ),
                    "lexical_recall": cfg.memory_rag.lexical_recall,
                    "inject_items": cfg.memory_rag.inject_max_items,
                    "inject_chars": cfg.memory_rag.inject_max_chars,
                    "online_scan_limit": cfg.memory_rag.online_scan_limit,
                    "min_similarity": cfg.memory_rag.min_similarity,
                    "embedding_cache_ttl": cfg.memory_rag.embedding_cache_ttl,
                    "trigger_mode": cfg.memory_rag.trigger_mode,
                    "trigger_min_interval_seconds": cfg.memory_rag.trigger_min_interval_seconds,
                    "fusion_mode": cfg.memory_rag.fusion_mode,
                    "fusion_bm25_weight": cfg.memory_rag.fusion_bm25_weight,
                    "fusion_agreement_bonus": cfg.memory_rag.fusion_agreement_bonus,
                    "recall_candidate_multiplier": cfg.memory_rag.recall_candidate_multiplier,
                    "recent_filler_count": cfg.memory_rag.recent_filler_count,
                    "graph_recall_enable": cfg.memory_rag.graph_recall_enable,
                    "graph_route_weight": cfg.memory_rag.graph_route_weight,
                    "graph_expansion_limit": cfg.memory_rag.graph_expansion_limit,
                    "graph_min_confidence": cfg.memory_rag.graph_min_confidence,
                },
                "providers": self._provider_options(),
            }
        )

    # ------------------------------------------------------------------ #
    # 群配置
    # ------------------------------------------------------------------ #
    async def list_groups(self) -> dict[str, Any]:
        """获取已知群列表，并按查询参数决定是否强制刷新缓存。"""
        # 查询平台、运行时和本地配置中已知的群，并支持强制刷新缓存。
        force, force_error = _query_bool("force")
        if force_error:
            return fail(force_error)
        try:
            groups = await self.plugin.collect_groups(force=force)
        except Exception as exc:
            logger.error(f"[ActiveReply] 获取群列表失败: {exc}", exc_info=True)
            return fail(f"获取群列表失败：{exc}")
        return ok({"groups": groups})

    @staticmethod
    def _schema_default(schema: dict[str, Any], path: str) -> Any:
        """按路径取出 schema 里该配置项的默认值。"""
        node: Any = schema
        parts = path.split(".")
        for part in parts[:-1]:
            node = (node.get(part) or {}).get("items") or {}
        leaf = node.get(parts[-1]) if isinstance(node, dict) else None
        return (leaf or {}).get("default")

    @staticmethod
    def _schema_hint(schema: dict[str, Any], path: str) -> str:
        """按 "a.b.c" 路径取出 schema 里对应配置项的 hint 文案。"""
        node: Any = schema
        parts = path.split(".")
        for part in parts[:-1]:
            node = (node.get(part) or {}).get("items") or {}
        leaf = node.get(parts[-1]) if isinstance(node, dict) else None
        return str((leaf or {}).get("hint") or "")

    @staticmethod
    def _schema_special(schema: dict[str, Any], path: str) -> str:
        """按路径取出 schema 的 ``_special`` 控件类型（如 select_provider）。"""
        node: Any = schema
        parts = path.split(".")
        for part in parts[:-1]:
            node = (node.get(part) or {}).get("items") or {}
        leaf = node.get(parts[-1]) if isinstance(node, dict) else None
        return str((leaf or {}).get("_special") or "")

    async def get_group(self, group_id: str) -> dict[str, Any]:
        """返回指定群的有效配置、全局值、字段说明和展示名称。"""
        # 返回群级有效值、全局快照、字段元数据和展示名称。
        group_id = self._valid_group_id(group_id)
        if not group_id:
            return fail("群号格式不正确")
        plugin = self.plugin
        cfg = plugin._global_cfg()
        global_values = build_global_snapshot(cfg)
        values, independent = plugin.group_store.effective_values(
            group_id, global_values
        )
        meta = plugin.group_store.get_meta(group_id)

        # 群名优先取平台返回的群列表，其次才是本地备注
        name = ""
        try:
            for item in await plugin.collect_groups():
                if item.get("group_id") == group_id:
                    name = str(item.get("name") or "")
                    break
        except Exception:
            name = ""
        if not name:
            name = str(meta.get("note") or "")

        schema = self._load_schema()
        return ok(
            {
                "group_id": group_id,
                "name": name,
                "independent": independent,
                "global": global_values,
                "values": values,
                "meta": meta,
                "fields": [
                    {
                        "path": spec.path,
                        "label": spec.label,
                        "kind": spec.kind,
                        "options": list(spec.options),
                        "labels": list(spec.labels),
                        "min": spec.minimum,
                        "max": spec.maximum,
                        "step": spec.step,
                        "hint": self._schema_hint(schema, spec.path),
                        "default": self._schema_default(schema, spec.path),
                        "special": self._schema_special(schema, spec.path),
                    }
                    for spec in GROUP_OVERRIDE_FIELDS
                ],
                "providers": self._provider_options(),
            }
        )

    async def save_group(self, group_id: str) -> dict[str, Any]:
        """校验并保存群级覆盖，或切换为跟随全局配置。"""
        # 校验并保存群级允许覆盖项，或将该群设置为跟随全局配置。
        group_id = self._valid_group_id(group_id)
        if not group_id:
            return fail("群号格式不正确")
        payload, error = await _read_payload()
        if error:
            return fail(error)
        try:
            independent = _payload_bool(payload, "independent", True)
        except _ParamError as exc:
            return fail(f"independent 参数非法：{exc}")
        note = str(payload.get("note") or "")
        if len(note) > 128:
            return fail("备注过长（最多 128 字）")
        values = (
            payload.get("values") if isinstance(payload.get("values"), dict) else {}
        )

        plugin = self.plugin
        try:
            if independent:
                if not values:
                    return fail("启用独立配置时至少需要提交一个字段")
                # 只保存“与全局值不同”的字段。页面会提交完整表单，
                # 若把未修改的默认值（尤其是记忆 RAG 的默认 False）也写入，
                # 会导致该群记忆在没有提示的情况下被关闭。
                global_values = build_global_snapshot(plugin._global_cfg())
                existing = plugin.group_store.get_overrides(group_id)
                overrides: dict[str, Any] = {}
                for spec in GROUP_OVERRIDE_FIELDS:
                    current = get_by_path(existing, spec.path)
                    if current is not None:
                        overrides[spec.path] = current
                for path, value in values.items():
                    spec = GROUP_FIELD_BY_PATH.get(str(path))
                    if spec is None:
                        continue
                    coerced = coerce_group_value(spec, value)
                    if coerced == global_values.get(path):
                        overrides.pop(path, None)
                    else:
                        overrides[path] = coerced
                saved = plugin.group_store.save_group_config(
                    group_id,
                    overrides,
                    independent=True,
                    note=note,
                )
            else:
                saved = plugin.group_store.save_group_config(
                    group_id, {}, independent=False, note=note
                )
        except Exception as exc:
            logger.error(f"[ActiveReply] 保存群配置失败: {exc}", exc_info=True)
            return fail("保存失败，请查看插件运行日志")

        plugin.invalidate_config_cache()
        # 显式开启独立配置后即使所有值暂时等于全局，也保留独立状态；
        # 返回值仍以实际存储为准，避免前端显示与落盘不一致。
        actual_independent = bool(
            plugin.group_store.get_meta(group_id).get("independent")
        )
        logger.info(
            "[ActiveReply] 群配置已保存 | group=%s independent=%s",
            group_id,
            actual_independent,
        )
        return ok(
            {
                "group_id": group_id,
                "independent": actual_independent,
                "saved": saved,
            }
        )

    async def reset_group(self, group_id: str) -> dict[str, Any]:
        """删除指定群的本地覆盖配置，使其恢复继承全局设置。"""
        # 删除该群持久化覆盖项，使其恢复跟随全局设置。
        group_id = self._valid_group_id(group_id)
        if not group_id:
            return fail("群号格式不正确")
        try:
            removed = self.plugin.group_store.remove(group_id)
            self.plugin.invalidate_config_cache()
        except Exception as exc:
            logger.error(f"[ActiveReply] 重置群配置失败: {exc}", exc_info=True)
            return fail(f"重置失败：{exc}")
        return ok({"group_id": group_id, "removed": removed})

    # ------------------------------------------------------------------ #
    # 开发者模式
    # ------------------------------------------------------------------ #
    @staticmethod
    def _hash_dev_key(key: str) -> str:
        """计算开发者密钥的加盐 SHA-256，用于与固定哈希做常量时间比对。"""
        # 只比较哈希，源码、日志和响应里都不出现明文密钥。
        return hashlib.sha256((_DEV_KEY_SALT + str(key)).encode("utf-8")).hexdigest()

    def _check_dev_token(self, token: str) -> bool:
        """校验开发者令牌是否仍在有效期内；随机令牌只做字典查找。"""
        token = str(token or "")
        if not token:
            return False
        now = time.time()
        # 顺手清理过期令牌，避免长时间运行时内存条目越积越多。
        expired = [
            key for key, expiry in self._dev_tokens.items() if float(expiry) <= now
        ]
        for key in expired:
            self._dev_tokens.pop(key, None)
        expiry = self._dev_tokens.get(token)
        return bool(expiry and float(expiry) > now)

    def _dev_token_from_request(self, payload: dict[str, Any] | None = None) -> str:
        """从请求体或 X-Dev-Token 请求头取开发者令牌（不再接受 query 参数）。

        令牌可能出现在 URL、代理日志与 Referer 中，query 回退会把它泄露给
        这些中间环节，因此只信 body 与专用请求头。
        """
        if isinstance(payload, dict):
            token = payload.get("dev_token")
            if token:
                return str(token)
        return header_get("X-Dev-Token", "")

    def _require_dev(self, payload: dict[str, Any] | None = None) -> str | None:
        """开发者接口门禁：令牌有效返回 ``None``，否则返回统一错误文案。"""
        if self._check_dev_token(self._dev_token_from_request(payload)):
            return None
        return _DEV_INVALID_MSG

    def _dev_login_blocked(self) -> bool:
        """失败次数达到窗口内上限时拒绝继续尝试（防暴力破解）。"""
        now = time.time()
        cutoff = now - _DEV_FAIL_WINDOW_SEC
        kept = [stamp for stamp in self._dev_fail_times if float(stamp) > cutoff]
        self._dev_fail_times[:] = kept
        return len(kept) >= _DEV_MAX_FAILS

    async def dev_login(self) -> dict[str, Any]:
        """校验开发者密钥，成功时签发短时内存令牌。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        # r6（审查 P2）：未配置有效密钥时 fail-closed，且不计入失败限流。
        effective_hash = _DEV_KEY_EFFECTIVE_SHA256
        if not effective_hash:
            return fail(_DEV_DISABLED_MSG)
        if self._dev_login_blocked():
            return fail("尝试过于频繁，请稍后再试")
        key = str(payload.get("key") or "")
        # 常量时间比较，避免通过响应耗时逐字节猜哈希。
        if not hmac.compare_digest(self._hash_dev_key(key), effective_hash):
            self._dev_fail_times.append(time.time())
            logger.warning("[ActiveReply] 开发者密钥校验失败")
            return fail("开发者密钥错误")
        token = secrets.token_urlsafe(32)
        self._dev_tokens[token] = time.time() + _DEV_TOKEN_TTL_SEC
        self._dev_fail_times.clear()
        logger.info("[ActiveReply] 开发者模式已解锁")
        return ok({"token": token, "expires_in": _DEV_TOKEN_TTL_SEC})

    async def dev_logout(self) -> dict[str, Any]:
        """销毁当前开发者令牌，退出开发者模式。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        self._dev_tokens.pop(self._dev_token_from_request(payload), None)
        logger.info("[ActiveReply] 开发者审计 | 操作=登出")
        return ok({})

    def _current_prompt_overrides(self) -> dict[str, str]:
        """读取当前已保存的群/私聊抽取提示词补充层（r3.3n）。"""
        raw = getattr(self.plugin, "config", {}) or {}
        mem = raw.get("memory_rag") if isinstance(raw, dict) else {}
        if not isinstance(mem, dict):
            mem = {}
        gen = mem.get("memory_generation")
        if not isinstance(gen, dict):
            gen = {}

        def pick(key: str) -> str:
            return str(gen.get(key) or mem.get(key) or "").strip()

        active = raw.get("active_reply") if isinstance(raw, dict) else {}
        if not isinstance(active, dict):
            active = {}
        return {
            "group_prompt": pick("memory_group_prompt"),
            "private_prompt": pick("memory_private_prompt"),
            "model_choice_prompt": str(active.get("model_choice_prompt") or "").strip(),
        }

    async def dev_prompts(self) -> dict[str, Any]:
        """开发者接口：读取群/私聊抽取提示词（r3.3n）。

        与 dev_prompts_save 一致从 JSON body 读令牌，配合路由改为 POST，
        令牌不再经过 URL。
        """
        payload, error = await _read_payload()
        if error:
            return fail(error)
        denied = self._require_dev(payload if isinstance(payload, dict) else None)
        if denied:
            return fail(denied)
        data = self._current_prompt_overrides()
        data["default_group"] = DEFAULT_GROUP_SUMMARY_PROMPT
        data["default_private"] = DEFAULT_PRIVATE_SUMMARY_PROMPT
        data["default_model_choice"] = DEFAULT_MODEL_CHOICE_PROMPT
        return ok(data)

    async def dev_prompts_save(self) -> dict[str, Any]:
        """开发者接口：保存群/私聊抽取提示词补充层（r3.3n）。

        提示词已从「记忆 RAG」全局设置移到开发者模式，因此这里绕过 schema
        校验直接写配置；空字符串表示恢复默认补充层。
        """
        payload, error = await _read_payload()
        if error:
            return fail(error)
        denied = self._require_dev(payload if isinstance(payload, dict) else None)
        if denied:
            return fail(denied)
        group_prompt = str(payload.get("group_prompt") or "").strip()
        private_prompt = str(payload.get("private_prompt") or "").strip()
        model_choice_prompt = str(payload.get("model_choice_prompt") or "").strip()
        max_chars = 8000
        if max(
            len(group_prompt), len(private_prompt), len(model_choice_prompt)
        ) > max_chars:
            return fail(f"提示词过长（单条最多 {max_chars} 字）")
        patch = {
            "memory_rag": {
                "memory_generation": {
                    "memory_group_prompt": group_prompt,
                    "memory_private_prompt": private_prompt,
                }
            },
            "active_reply": {"model_choice_prompt": model_choice_prompt},
        }
        error, _ = self._apply_config_patch(
            patch, error_prefix="保存提示词失败"
        )
        if error:
            return fail(error)
        logger.info(
            "[ActiveReply] 开发者保存提示词 | group=%s private=%s model=%s",
            len(group_prompt),
            len(private_prompt),
            len(model_choice_prompt),
        )
        return ok(self._current_prompt_overrides())

    # ------------------------------------------------------------------ #
    # 记忆 RAG
    # ------------------------------------------------------------------ #
    def _forgetting_rules(self) -> dict[str, Any]:
        """返回当前生效的遗忘规则摘要，供记忆页展示（r3.3l）。"""
        try:
            rag = self.plugin._global_cfg().memory_rag
        except Exception:
            return {}
        return {
            "ttl_adaptive": bool(rag.ttl_adaptive_enable),
            "ttl_base": {
                "plan": int(rag.ttl_base.base_days("plan")),
                "episode": int(rag.ttl_base.base_days("episode")),
                "preference": int(rag.ttl_base.base_days("preference")),
                "relation": int(rag.ttl_base.base_days("relation")),
                "experience": int(rag.ttl_base.base_days("experience")),
                "fact": int(rag.ttl_base.base_days("fact")),
            },
            "decay_enable": bool(rag.importance_decay_enable),
            "decay_rate": float(rag.importance_decay_rate),
            "decay_floor": float(rag.importance_decay_floor),
            "archive_enable": bool(rag.archive_enable),
            "archive_days": int(rag.archive_days),
            "archive_importance": float(rag.archive_importance),
            "archive_retention_days": int(rag.archive_retention_days),
            "consolidation_enable": bool(rag.consolidation_enable),
            "consolidation_interval_days": int(rag.consolidation_interval_days),
        }

    async def rag_stats(self) -> dict[str, Any]:
        """返回记忆库统计信息及已存在的记忆作用域列表。"""
        # 获取记忆库统计信息及已存在作用域列表。
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        try:
            stats = await asyncio.to_thread(self._memory_stats)
            scopes = await asyncio.to_thread(store.list_group_scopes)
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取记忆统计失败: {exc}", exc_info=True)
            return fail("读取失败，请查看插件运行日志")
        return ok(
            {
                "stats": stats,
                "group_scopes": scopes,
                "rules": self._forgetting_rules(),
            }
        )

    @staticmethod
    def _higher_display_role(old: object, new: object) -> str:
        """展示层身份只升不降：所有者 > 群主 > 群管 > 群成员。"""
        ranks = {
            "member": 0,
            "group_admin": 1,
            "group_owner": 2,
            "owner": 3,
        }

        def normalize(value: object) -> str:
            text = str(value or "").strip().lower()
            if text == "admin":
                return "owner"
            if text == "administrator":
                return "group_admin"
            return text if text in ranks else ""

        old_role = normalize(old)
        new_role = normalize(new)
        if not new_role:
            return old_role or "member"
        if not old_role:
            return new_role
        return new_role if ranks[new_role] > ranks[old_role] else old_role

    def _enrich_group_roles(self, item: dict[str, Any]) -> None:
        """用当前群角色缓存补全记忆里的参与者身份（旧记忆没有 role_identities 时）。

        角色缓存只保留群主/群管与最近查询的成员，TTL 10 分钟；这里只读缓存，
        不触发网络请求，避免打开列表时卡住。找不到缓存时保持原样（前端按群成员显示）。
        """
        if not isinstance(item, dict):
            return
        group_id = str(item.get("group_id") or "").strip()
        related = item.get("related_role_ids")
        if not group_id or not isinstance(related, list) or not related:
            return
        cache = getattr(self.plugin, "_group_role_cache", None)
        if not isinstance(cache, dict):
            return
        entry = cache.get(group_id)
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            return
        updated_at, roles = entry
        if not isinstance(roles, dict):
            return
        try:
            if time.time() - float(updated_at) > 600:
                return
        except (TypeError, ValueError):
            return
        meta = item.get("extra_metadata")
        if not isinstance(meta, dict):
            meta = {}
        identities = meta.get("role_identities")
        if not isinstance(identities, dict):
            identities = {}
        merged = dict(identities)
        changed = False
        for role_id in related:
            role = roles.get(str(role_id))
            if not role:
                continue
            higher = self._higher_display_role(merged.get(str(role_id)), role)
            if merged.get(str(role_id)) != higher:
                merged[str(role_id)] = higher
                changed = True
        sender_id = str(item.get("sender_id") or "")
        if sender_id:
            role = roles.get(sender_id)
            if role:
                higher = self._higher_display_role(item.get("sender_role"), role)
                if item.get("sender_role") != higher:
                    item["sender_role"] = higher
                    merged[sender_id] = higher
                    changed = True
        if changed:
            meta = dict(meta)
            meta["role_identities"] = merged
            item["extra_metadata"] = meta

    async def _group_name_map(self) -> dict[str, str]:
        """尽力返回 group_id -> 群名；优先用插件缓存，避免每次列表都拉平台。"""
        groups = getattr(self.plugin, "_groups_cache", None)
        if not groups:
            try:
                groups = await self.plugin.collect_groups(force=False)
            except Exception:
                groups = []
        mapping: dict[str, str] = {}
        for group in groups or []:
            if not isinstance(group, dict):
                continue
            gid = str(group.get("group_id") or "").strip()
            name = str(group.get("name") or "").strip()
            if gid and name:
                mapping[gid] = name
        return mapping

    async def rag_list(self) -> dict[str, Any]:
        """按 URL 查询条件分页列出记忆，并补充记忆来源字段。"""
        # 从 URL 查询参数读取筛选和分页条件，补充来源标签后返回记忆行。
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        page = query_get("page", 1, int)
        page_size = query_get("page_size", 20, int)
        keyword = query_get("keyword", "", str)
        group_scope = query_get("group_scope", "", str)
        role_id = query_get("role_id", "", str)
        memory_type = query_get("memory_type", "", str)
        kind = query_get("kind", "", str)
        needs_review, bool_error = _query_bool("needs_review")
        if bool_error:
            return fail(bool_error)
        identity = query_get("identity", "", str)
        lifecycle = str(query_get("lifecycle", "", str) or "").strip().lower()
        include_archived, bool_error = _query_bool("include_archived")
        if bool_error:
            return fail(bool_error)
        # r3.3：控制台「已归档」开关只看归档记录，优先于 include_archived。
        archived_only, bool_error = _query_bool("archived_only")
        if bool_error:
            return fail(bool_error)
        # r5（PR-08/PR-07）：可见范围与低质量筛选交给存储层 SQL 过滤。
        origin = str(query_get("origin", "", str) or "").strip().lower()
        if origin not in _MEMORY_VISIBILITIES:
            origin = ""
        quality = str(query_get("quality", "", str) or "").strip().lower()
        if quality != "low":
            quality = ""
        rag_cfg = self.plugin._global_cfg().memory_rag
        if archived_only:
            # r3.3m：「已归档」视图与生命周期筛选互斥，避免 SQL 恒空（P2 F-01）。
            lifecycle = ""
        try:
            data = await asyncio.to_thread(
                store.list_memories,
                page=page or 1,
                page_size=page_size or 20,
                keyword=keyword or "",
                group_scope=group_scope or "",
                role_id=role_id or "",
                memory_type=memory_type or "",
                kind=kind or "",
                needs_review=needs_review,
                identity=identity or "",
                include_archived=include_archived,
                archived_only=archived_only,
                origin=origin,
                quality=quality,
                lifecycle=lifecycle,
                lifecycle_importance=float(rag_cfg.archive_importance),
                lifecycle_days=float(rag_cfg.archive_days),
                lifecycle_decay_enable=bool(rag_cfg.importance_decay_enable),
                lifecycle_decay_rate=float(rag_cfg.importance_decay_rate),
                lifecycle_decay_floor=float(rag_cfg.importance_decay_floor),
                lifecycle_access_window_days=float(
                    rag_cfg.importance_decay_access_window_days
                ),
                lifecycle_access_max_count=int(
                    rag_cfg.importance_decay_access_max_count
                ),
                lifecycle_protected=float(
                    rag_cfg.importance_protected_threshold
                ),
            )
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取记忆列表失败: {exc}", exc_info=True)
            return fail("读取失败，请查看插件运行日志")
        decor_now = time.time()
        decor_rag = self.plugin._global_cfg().memory_rag
        group_names = await self._group_name_map()
        for item in data.get("items") or []:
            if not isinstance(item, dict):
                continue
            self._enrich_group_roles(item)
            meta = item.get("extra_metadata") or {}
            group_id = str(item.get("group_id") or "").strip()
            item["group_name"] = group_names.get(group_id, "")
            item["source"] = str(meta.get("source") or "manual")
            # r5（PR-07/PR-08）：列表来源列、可见范围徽标与低质量标记。
            item["quality"] = _memory_quality(item)
            item["visibility"] = _memory_visibility(item)
            item["origin_label"] = _memory_origin_label(item, group_names)
            for key in (
                "kind_confidence",
                "kind_reason",
                "kind_source",
                "kind_needs_review",
                "kind_repaired_from",
                "kind_repaired_by",
                "kind_repaired_at",
                "kind_review_suggested",
                "kind_review_reason",
            ):
                if key in meta:
                    item[key] = meta[key]
            item["extra_metadata"] = self._compact_list_metadata(meta)
            self._decorate_forgetting(item, now=decor_now, rag=decor_rag)
        return ok(data)

    # ------------------------------------------------------------------ #
    # 召回调试（r5 PR-03：只读，不写库、不增加访问计数）
    # ------------------------------------------------------------------ #
    def _normalize_debug_channels(self, raw_channels: Any) -> dict[str, Any]:
        """把调试结果的分路候选收敛成稳定结构，前端渲染无需再判类型。"""
        channels = raw_channels if isinstance(raw_channels, dict) else {}
        normalized: dict[str, Any] = {}
        for name in ("lexical", "vector"):
            raw = channels.get(name)
            raw = raw if isinstance(raw, dict) else {}
            candidates = []
            for candidate in raw.get("candidates") or []:
                if not isinstance(candidate, dict):
                    continue
                candidates.append(
                    {
                        "id": candidate.get("id"),
                        "score": _as_float(candidate.get("score")),
                        "excerpt": str(candidate.get("excerpt") or ""),
                    }
                )
            normalized[name] = {
                "ran": bool(raw.get("ran")),
                "count": _as_int(raw.get("count")),
                "top": _as_float(raw.get("top")),
                "skip_reason": str(raw.get("skip_reason") or ""),
                "candidates": candidates,
            }
        return normalized

    def _normalize_debug_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """补齐调试接口的固定字段，防止后端字段缺失把前端渲染打断。"""
        filters = result.get("filters")
        normalized_filters = (
            {str(key): _as_int(value) for key, value in filters.items()}
            if isinstance(filters, dict)
            else {}
        )
        selected = []
        for entry in result.get("selected") or []:
            if not isinstance(entry, dict):
                continue
            selected.append(
                {
                    "id": entry.get("id"),
                    "kind": str(entry.get("kind") or ""),
                    "origin_label": str(entry.get("origin_label") or ""),
                    "card_line": str(entry.get("card_line") or ""),
                    "content_excerpt": str(entry.get("content_excerpt") or ""),
                }
            )
        return {
            "query_hash": str(result.get("query_hash") or ""),
            "rules_hit": bool(result.get("rules_hit")),
            "mode": str(result.get("mode") or ""),
            "channels": self._normalize_debug_channels(result.get("channels")),
            "fused_count": _as_int(result.get("fused_count")),
            "filters": normalized_filters,
            "rerank_top": _as_float(result.get("rerank_top")),
            "selected": selected,
            "inject_chars": _as_int(result.get("inject_chars")),
            # 实际注入预览：调试台核对「结果与实际回复一致」用（可选字段）。
            "inject_preview": str(result.get("inject_preview") or "")[:4000],
            "elapsed_ms": _as_float(result.get("elapsed_ms")),
            "degraded": bool(result.get("degraded")),
            "cache_hit": bool(result.get("cache_hit")),
        }

    async def rag_trace(self) -> dict[str, Any]:
        """返回最近召回轨迹快照（进程内环形缓冲），只读且只含摘要。

        C9/B-M2：路由改为 POST，令牌从 JSON body 读取（bridge 无 header 能力）；
        轨迹含跨会话统计，必须开发者令牌才能查看。
        """
        payload, error = await _read_payload()
        if error:
            return fail(error)
        denied = self._require_dev(payload)
        if denied:
            return fail(denied)
        snapshot = getattr(self.plugin, "recall_trace_snapshot", None)
        if not callable(snapshot):
            return fail("召回追踪未启用")
        limit = max(1, min(200, _as_int(payload.get("limit"), 20)))
        try:
            result = snapshot(limit=limit)
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取召回轨迹失败: {exc}", exc_info=True)
            return fail(f"读取召回轨迹失败：{_sanitize_absolute_paths(str(exc))}")
        data = result if isinstance(result, dict) else {}
        records = [
            _sanitize_api_payload(record)
            for record in (data.get("records") or [])
            if isinstance(record, dict)
        ]
        return ok(
            {
                "enabled": bool(data.get("enabled", True)),
                "limit": _as_int(data.get("limit"), limit),
                "total": _as_int(data.get("total"), len(records)),
                "records": records,
            }
        )

    async def rag_debug(self) -> dict[str, Any]:
        """用一段文本模拟自动召回，返回分路候选、过滤原因与最终卡片；只读。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        # C9/B-M2：召回调试会暴露跨会话候选摘要，必须开发者令牌。
        denied = self._require_dev(payload)
        if denied:
            return fail(denied)
        text = str(payload.get("text") or "").strip()
        if not text:
            return fail("请输入要模拟召回的文本")
        if len(text) > 2000:
            return fail("模拟文本过长（最多 2000 字）")
        scope = str(payload.get("scope") or "").strip()
        sender = str(payload.get("sender") or "").strip()
        kind = str(payload.get("kind") or "").strip().lower()
        if len(scope) > 200:
            return fail("会话 scope 过长（最多 200 字）")
        if len(sender) > 100:
            return fail("发送者过长（最多 100 字）")
        if kind not in _DEBUG_MEMORY_KINDS:
            kind = ""
        debug = getattr(self.plugin, "debug_recall", None)
        if not callable(debug):
            return fail("召回调试未启用")
        try:
            result = debug(text, scope=scope, sender=sender, kind=kind)
            if hasattr(result, "__await__"):
                result = await result
        except Exception as exc:
            logger.error(f"[ActiveReply] 模拟召回失败: {exc}", exc_info=True)
            return fail(f"模拟召回失败：{_sanitize_absolute_paths(str(exc))}")
        if not isinstance(result, dict):
            return fail("模拟召回返回格式错误")
        status = str(result.get("status") or "ok").strip().lower()
        if status in {"error", "unavailable"}:
            note = str(result.get("note") or "模拟召回失败")
            return fail(_sanitize_absolute_paths(note))
        return ok(_sanitize_api_payload(self._normalize_debug_result(result)))

    # ------------------------------------------------------------------ #
    # 记忆引擎（v1.1.0 r8 C7：只读诊断 + 手动回填，均需开发者令牌）
    # ------------------------------------------------------------------ #
    async def memory_engine_status(self) -> dict[str, Any]:
        """返回 Atom/Evidence/影子召回的只读诊断状态。

        开发者接口：GET 请求通过 ``X-Dev-Token`` 头传递令牌（不接受 query）。
        """
        payload, error = await _read_payload()
        if error:
            return fail(error)
        error = self._require_dev(payload)
        if error:
            return fail(error)
        store = getattr(self.plugin, "memory_store", None)
        if store is None:
            return fail("记忆库未初始化")
        try:
            engine = self.plugin._global_cfg().runtime.memory_engine
        except Exception:
            engine = None
        try:
            stats = await asyncio.to_thread(store.atom_stats)
            backfill = await asyncio.to_thread(store.atom_backfill_state)
            profiles = await asyncio.to_thread(store.profile_stats)
            entities = await asyncio.to_thread(store.entity_stats)
        except Exception as exc:
            logger.error(f"[ActiveReply] 读取记忆引擎状态失败: {exc}", exc_info=True)
            return fail(f"读取记忆引擎状态失败：{_sanitize_absolute_paths(str(exc))}")
        flags = {
            "memory_atom_enabled": bool(getattr(engine, "atom_enabled", False)),
            "memory_atom_shadow_recall": bool(
                getattr(engine, "atom_shadow_recall", False)
            ),
            "memory_new_recall_shadow": bool(
                getattr(engine, "new_recall_shadow", True)
            ),
            "memory_atom_backfill_batch_size": _as_int(
                getattr(engine, "atom_backfill_batch_size", 50), 50
            ),
        }
        traces: list[dict[str, Any]] = []
        snapshot = getattr(self.plugin, "recall_trace_snapshot", None)
        if callable(snapshot):
            try:
                result = snapshot(limit=5)
                if hasattr(result, "__await__"):
                    result = await result
                if isinstance(result, dict):
                    traces = [
                        _sanitize_api_payload(record)
                        for record in (result.get("records") or [])
                        if isinstance(record, dict)
                    ]
            except Exception:
                traces = []
        return ok(
            _sanitize_api_payload(
                {
                    "flags": flags,
                    "store_version": _as_int(
                        getattr(store, "store_version", 0), 0
                    ),
                    "counts": stats,
                    "profile": profiles,
                    "entities": entities,
                    "backfill": backfill,
                    "recent_traces": traces,
                }
            )
        )

    async def memory_atom_backfill(self) -> dict[str, Any]:
        """手动触发 Atom 历史回填（支持 dry-run/resync），需开发者令牌。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        error = self._require_dev(payload)
        if error:
            return fail(error)
        store = getattr(self.plugin, "memory_store", None)
        if store is None:
            return fail("记忆库未初始化")
        dry_run = self._truthy(payload.get("dry_run"))
        resync = self._truthy(payload.get("resync"))
        max_batches = max(1, min(50, _as_int(payload.get("max_batches"), 20)))
        try:
            batch_size = int(
                self.plugin._global_cfg().runtime.memory_engine.atom_backfill_batch_size
            )
        except Exception:
            batch_size = 50
        try:
            result = await asyncio.to_thread(
                store.backfill_atoms,
                dry_run=dry_run,
                batch_size=batch_size,
                max_batches=max_batches,
                resync=resync,
            )
        except Exception as exc:
            logger.error(f"[ActiveReply] Atom 回填失败: {exc}", exc_info=True)
            return fail(f"Atom 回填失败：{_sanitize_absolute_paths(str(exc))}")
        if isinstance(result, dict) and result.get("error"):
            logger.warning(
                "[ActiveReply] 开发者审计 | 操作=Atom回填 结果=中止"
                " dry_run=%s resync=%s max_batches=%s",
                dry_run,
                resync,
                max_batches,
            )
            return fail(f"Atom 回填中止：{result['error']}")
        logger.info(
            "[ActiveReply] 开发者审计 | 操作=Atom回填 结果=完成"
            " dry_run=%s resync=%s max_batches=%s",
            dry_run,
            resync,
            max_batches,
        )
        return ok(_sanitize_api_payload(result))

    # ------------------------------------------------------------------ #
    # 自动记忆
    # ------------------------------------------------------------------ #
    def _auto_memory_state(self) -> dict[str, Any]:
        """返回自动抽取参数与开关状态（统计数字由记忆页统一提供）。"""
        # 自动抽取参数；统计数字由记忆页统一提供，这里不再重复查询。
        cfg = self.plugin._global_cfg()
        return {
            "enabled": bool(
                cfg.memory_rag.enable and cfg.memory_rag.auto_extract_enable
            ),
            "memory_enabled": bool(cfg.memory_rag.enable),
            "provider_id": cfg.memory_rag.auto_extract_provider_id,
            "batch_messages": cfg.memory_rag.batch_messages,
            "interval_minutes": cfg.memory_rag.auto_extract_interval_minutes,
            "private_every_n": cfg.memory_rag.private_extract_every_n,
            "min_confidence": cfg.memory_rag.auto_extract_min_confidence,
            "scope": cfg.memory_rag.auto_extract_scope,
            "providers": self._provider_options(),
        }

    async def memory_auto(self) -> dict[str, Any]:
        """返回自动记忆面板所需的只读状态。"""
        # 自动记忆面板的只读状态接口。
        return ok(self._auto_memory_state())

    async def memory_auto_toggle(self) -> dict[str, Any]:
        """只更新自动抽取开关，保存配置并使运行时解析缓存失效。

        写盘失败不再静默返回成功：恢复内存中的旧配置并返回统一错误响应，
        让前端能提示用户，避免重启后开关被悄悄回滚（F21）。
        """
        payload, error = await _read_payload()
        if error:
            return fail(error)
        if "enable" not in payload:
            return fail("缺少 enable 参数")
        try:
            enable = _as_bool(payload.get("enable"))
        except _ParamError as exc:
            return fail(f"enable 参数非法：{exc}")
        patch = {"memory_rag": {"memory_generation": {"auto_extract_enable": enable}}}
        error, _ = self._apply_config_patch(patch, error_prefix="保存配置失败")
        if error:
            return fail(error)
        return ok(self._auto_memory_state())

    @staticmethod
    def _merge_config_in_place(
        target: dict[str, Any], source: dict[str, Any]
    ) -> None:
        """把 source 逐键深合并进 target，不整体清空（C41/F-B4）。"""
        for key, value in source.items():
            existing = target.get(key)
            if isinstance(existing, dict) and isinstance(value, dict):
                PageApi._merge_config_in_place(existing, value)
            else:
                target[key] = value

    def _restore_config(self, previous: dict[str, Any]) -> None:
        """保存失败时把内存配置回滚到改动前的快照（F21）。"""
        try:
            self.plugin.config.clear()
            self.plugin.config.update(previous)
        except Exception as exc:
            logger.warning(f"[ActiveReply] 回滚内存配置失败: {exc}")

    def _decorate_forgetting(
        self,
        item: dict[str, Any],
        now: float | None = None,
        rag: Any = None,
    ) -> None:
        """为记忆行补充「遗忘可见性」字段（r3.3k）。

        字段：``effective_importance``（当前衰减后的有效重要性）、
        ``valid_until_iso``、``days_left``（可为负）、``expired``；
        归档原因已在 ``archive_reason`` 中。
        """
        if not isinstance(item, dict):
            return
        current = time.time() if now is None else float(now)
        if rag is None:
            try:
                rag = self.plugin._global_cfg().memory_rag
            except Exception:
                rag = None
        try:
            raw_importance = item.get("importance")
            # importance 为 0-10，缺省或非法时按默认 5.0 展示（confidence 仍是 0-1）。
            importance = (
                IMPORTANCE_DEFAULT if raw_importance is None else float(raw_importance)
            )
        except (TypeError, ValueError):
            importance = IMPORTANCE_DEFAULT
        effective = importance
        if rag is not None and bool(rag.importance_decay_enable):
            try:
                effective = compute_effective_importance(
                    importance=importance,
                    confidence=item.get("confidence"),
                    created_at=float(item.get("created_at") or 0.0),
                    last_access=float(item.get("last_access") or 0.0),
                    access_count=int(item.get("access_count") or 0),
                    decay_reset_at=float(item.get("decay_reset_at") or 0.0),
                    now=current,
                    decay_rate=float(rag.importance_decay_rate),
                    decay_floor=float(rag.importance_decay_floor),
                    access_window_days=float(
                        rag.importance_decay_access_window_days
                    ),
                    access_max_count=int(rag.importance_decay_access_max_count),
                    protected=float(rag.importance_protected_threshold),
                )
            except Exception:
                effective = importance
        # 有效重要性只应衰减，不允许高于写入时的 importance；
        # 旧缓存/旧版本字段若给出更大值，展示层在此夹紧。
        effective = min(importance, effective)
        item["effective_importance"] = round(
            max(0.0, min(IMPORTANCE_MAX, effective)), 3
        )
        store = getattr(self.plugin, "memory_store", None)
        try:
            item["created_at_iso"] = (
                store.format_timestamp_iso(float(item.get("created_at") or 0.0))
                if store
                else ""
            )
        except Exception:
            item["created_at_iso"] = ""
        try:
            last_access_ts = float(item.get("last_access") or 0.0)
            item["last_access_iso"] = (
                store.format_timestamp_iso(last_access_ts)
                if store and last_access_ts > 0
                else ""
            )
        except Exception:
            item["last_access_iso"] = ""
        if item.get("archived"):
            # r3.3m：优先用独立 archived_at，旧归档行回落到 decay_reset_at。
            store = getattr(self.plugin, "memory_store", None)
            try:
                archived_at = float(
                    item.get("archived_at") or item.get("decay_reset_at") or 0.0
                )
            except (TypeError, ValueError):
                archived_at = 0.0
            item["archived_at"] = archived_at
            try:
                item["archived_at_iso"] = (
                    store.format_timestamp_iso(archived_at)
                    if store and archived_at > 0
                    else ""
                )
            except Exception:
                item["archived_at_iso"] = ""
        try:
            valid_ts = float(item.get("valid_until") or 0.0)
        except (TypeError, ValueError):
            valid_ts = 0.0
        if valid_ts > 0:
            store = getattr(self.plugin, "memory_store", None)
            try:
                item["valid_until_iso"] = (
                    store.format_timestamp_iso(valid_ts) if store else ""
                )
            except Exception:
                item["valid_until_iso"] = ""
            item["days_left"] = int(math.ceil((valid_ts - current) / 86400.0))
            item["expired"] = valid_ts < current
        else:
            item["valid_until_iso"] = ""
            item["days_left"] = None
            item["expired"] = False

    async def _episode_atoms(self, episode_id: int) -> list[dict[str, Any]]:
        """返回挂在某个 episode 下的原子记忆（最多扫描 200 条）。"""
        store = self.plugin.memory_store
        if store is None:
            return []
        atoms = await asyncio.to_thread(
            store.find_atoms_by_episode, int(episode_id)
        )
        atoms.sort(key=lambda entry: int(entry.get("memory_id") or 0))
        return atoms

    async def rag_detail(self, memory_id: str) -> dict[str, Any]:
        """按记忆 ID 返回完整记录；记录不存在时返回统一失败响应。"""
        # 按 ID 返回完整记忆对象供详情抽屉显示。
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        item = await asyncio.to_thread(store.get_memory, memory_id)
        if not item:
            return fail("记忆不存在")
        self._enrich_group_roles(item)
        self._decorate_forgetting(
            item, now=time.time(), rag=self.plugin._global_cfg().memory_rag
        )
        # r5（PR-07/PR-08）：详情页同样展示来源、可见范围与低质量标记。
        try:
            group_names = await self._group_name_map()
        except Exception:
            group_names = {}
        item["group_name"] = group_names.get(str(item.get("group_id") or "").strip(), "")
        item["quality"] = _memory_quality(item)
        item["visibility"] = _memory_visibility(item)
        item["origin_label"] = _memory_origin_label(item, group_names)
        meta = item.get("extra_metadata")
        meta = meta if isinstance(meta, dict) else {}
        for key in (
            "kind_confidence",
            "kind_reason",
            "kind_source",
            "kind_needs_review",
            "kind_repaired_from",
            "kind_repaired_by",
            "kind_repaired_at",
            "kind_review_suggested",
            "kind_review_reason",
        ):
            if key in meta:
                item[key] = meta[key]
        try:
            parent_id = int(meta.get("episode_id") or 0)
        except (TypeError, ValueError):
            parent_id = 0
        if parent_id:
            parent = await asyncio.to_thread(store.get_memory, parent_id)
            if parent:
                item["episode"] = {
                    "memory_id": parent.get("memory_id"),
                    "kind": parent.get("kind"),
                    "content": parent.get("content"),
                }
        if str(item.get("kind") or "").lower() == "episode":
            atoms = await self._episode_atoms(int(item.get("memory_id") or 0))
            item["atoms"] = atoms
        return ok(item)

    def _invalidate_recall_cache_hook(self, action: str) -> None:
        """页面改动了记忆数据后，通知插件失效短期召回缓存。

        使用 ``getattr`` 探测插件钩子：旧版本插件还没有
        ``_invalidate_recall_cache`` 时静默跳过，避免页面接口因缓存钩子缺失
        而失败。缓存失效失败只记日志，不回滚已经完成的记忆操作。
        """
        invalidate = getattr(self.plugin, "_invalidate_recall_cache", None)
        if not callable(invalidate):
            return
        try:
            invalidate(action)
        except Exception as exc:
            logger.warning(f"[ActiveReply] 失效召回缓存失败: {exc}")

    def _memory_readonly_error(self) -> str:
        """高版本记忆库只读时返回统一错误，页面写操作不得继续。"""
        store = self.plugin.memory_store
        if store is not None and not getattr(store, "store_compatible", True):
            return "记忆库版本高于插件，当前为只读模式。"
        return ""

    async def rag_delete(self, memory_id: str) -> dict[str, Any]:
        """删除指定记忆，并记录页面操作日志。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        # 删除指定记忆并记录页面操作日志。
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        # 同事务返回本次删除的 trash_id；不能删除后再查全局 latest，
        # 并发删除时会把别人的回收站 ID 返回给 Snackbar。
        trash_id = await asyncio.to_thread(
            store.delete_memory_with_trash_id, memory_id
        )
        if trash_id is None:
            return fail("记忆不存在或已删除")
        self._invalidate_recall_cache_hook("page_api")
        logger.info("[ActiveReply] 页面删除记忆 | id=%s", memory_id)
        return ok(
            {
                "memory_id": memory_id,
                "deleted": True,
                "trash_id": trash_id,
            }
        )

    async def rag_archive(self, memory_id: str) -> dict[str, Any]:
        """归档指定记忆：保留数据但不再参与召回。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        # r3.3：归档是遗忘链路的手动入口，只改 archived 标记。
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        archived = await asyncio.to_thread(store.archive_memory, memory_id)
        if not archived:
            return fail("记忆不存在或已归档")
        self._invalidate_recall_cache_hook("page_api-archive")
        logger.info("[ActiveReply] 页面归档记忆 | id=%s", memory_id)
        return ok({"memory_id": int(memory_id), "archived": True})

    def _unarchive_ttl_days(self, item: dict[str, Any]) -> float | None:
        """按 TTL 自适应配置计算恢复后的有效期天数；``None`` 表示不续期。

        与写入侧保持一致：基础天数乘以 ``0.5 + clamp(importance)/10`` 的系数；
        关闭 TTL 自适应或该类型基础天数为 0（永不过期）时不写有效期。
        """
        kind = str(item.get("kind") or "fact")
        try:
            cfg = self.plugin._global_cfg().memory_rag
            adaptive = bool(cfg.ttl_adaptive_enable)
            base = int(cfg.ttl_base.base_days(kind))
        except Exception as exc:
            logger.warning(f"[ActiveReply] 计算恢复有效期失败: {exc}")
            return None
        if not adaptive:
            # r3.3m：关闭自适应 TTL 时沿用旧按类型硬过期，避免恢复后仍过期。
            try:
                legacy_days = cfg.kind_decay.expiry_days(kind)
            except Exception:
                legacy_days = None
            return float(legacy_days) if legacy_days else None
        if base <= 0:
            return None
        try:
            importance = float(item.get("importance", 5.0))
        except (TypeError, ValueError):
            importance = 5.0
        importance = min(IMPORTANCE_MAX, max(0.0, importance))
        return float(base) * (0.5 + importance / 10.0)

    async def rag_unarchive(self, memory_id: str) -> dict[str, Any]:
        """取消归档：重置衰减基准并按 TTL 自适应恢复有效期。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        item = await asyncio.to_thread(store.get_memory, memory_id)
        if not item:
            return fail("记忆不存在")
        ttl_days = self._unarchive_ttl_days(item)
        new_item = await asyncio.to_thread(
            store.unarchive_memory, memory_id, ttl_days=ttl_days
        )
        if new_item is None:
            return fail("记忆不存在或未归档")
        self._invalidate_recall_cache_hook("page_api-unarchive")
        logger.info("[ActiveReply] 页面取消归档记忆 | id=%s", memory_id)
        return ok(
            {
                "memory_id": int(new_item.get("memory_id") or 0),
                "archived": False,
                "memory": new_item,
            }
        )

    @staticmethod
    def _truthy(value: Any) -> bool:
        """把 ``1/true/"1"`` 等提交值归一化成布尔真值。"""
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value > 0
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

    async def rag_purge(self, memory_id: str) -> dict[str, Any]:
        """彻底删除指定记忆：不写回收站且不可撤销，必须显式确认。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        payload, error = await _read_payload()
        if error:
            return fail(error)
        if not self._truthy(payload.get("confirm")):
            return fail("彻底删除需要确认（confirm）")
        removed = await asyncio.to_thread(store.delete_memory_permanently, memory_id)
        if not removed:
            return fail("记忆不存在或已删除")
        self._invalidate_recall_cache_hook("page_api-purge")
        logger.info("[ActiveReply] 页面彻底删除记忆 | id=%s", memory_id)
        return ok({"memory_id": int(memory_id), "purged": True})

    async def rag_restore(self) -> dict[str, Any]:
        """撤销删除：从回收站恢复一条记忆。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        payload, error = await _read_payload()
        if error:
            return fail(error)
        try:
            trash_id = int(payload.get("trash_id") or 0)
        except (TypeError, ValueError):
            return fail("trash_id 无效")
        if trash_id <= 0:
            return fail("trash_id 无效")
        new_id = await asyncio.to_thread(store.restore_memory, trash_id)
        if new_id is None:
            return fail("回收站中没有该记录")
        self._invalidate_recall_cache_hook("page_api")
        logger.info("[ActiveReply] 页面撤销删除 | trash=%s new_id=%s", trash_id, new_id)
        return ok({"memory_id": new_id, "restored": True})

    async def rag_cleanup(self) -> dict[str, Any]:
        """在线程池执行旧格式记忆数据清理，避免阻塞事件循环。

        C9/B-M2：清理会改写全库记忆，必须开发者令牌才能调用。
        """
        payload, error = await _read_payload()
        if error:
            return fail(error)
        denied = self._require_dev(payload)
        if denied:
            return fail(denied)
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        # 在线程池执行旧数据规范化，避免同步 SQLite 操作阻塞事件循环。
        store = self.plugin.memory_store
        if store is None:
            return fail("记忆库未初始化")
        try:
            result = await asyncio.to_thread(store.cleanup_legacy_records)
        except Exception as exc:
            logger.error(f"[ActiveReply] 清理记忆失败: {exc}", exc_info=True)
            return fail(f"清理失败：{exc}")
        self._invalidate_recall_cache_hook("page_api")
        return ok(result)

    def _tour_state_path(self) -> Path | None:
        """控制台引导状态文件；放在插件数据目录，避免依赖 iframe localStorage。"""
        root = getattr(self.plugin, "data_dir", None)
        if root is None:
            return None
        try:
            return Path(root) / "console_ui_state.json"
        except (TypeError, ValueError):
            return None

    def _read_tour_state(self) -> dict[str, Any]:
        path = self._tour_state_path()
        if path is None:
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write_tour_state(self, state: dict[str, Any]) -> str | None:
        """原子写入控制台 UI 状态文件；返回错误文案，成功返回 None。"""
        path = self._tour_state_path()
        if path is None:
            return "插件数据目录不可用"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(path.suffix + ".tmp")
            temp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(temp, path)
        except OSError as exc:
            logger.warning("[ActiveReply] 保存控制台状态失败: %s", exc)
            return f"保存控制台状态失败：{exc}"
        return None

    async def get_tour_state(self) -> dict[str, Any]:
        """返回当前版本引导是否已看；由 Dashboard 会话保护，无需开发者密钥。"""
        version = str(query_get("version", "", str) or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", version):
            return fail("版本号无效")
        state = self._read_tour_state()
        seen = state.get("tour_seen")
        seen = seen if isinstance(seen, dict) else {}
        return ok({"version": version, "seen": bool(seen.get(version))})

    async def mark_tour_seen(self) -> dict[str, Any]:
        """持久化记录引导已看，避免 iframe 每次重新进入都重复播放。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        body = payload if isinstance(payload, dict) else {}
        version = str(body.get("version") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", version):
            return fail("版本号无效")
        path = self._tour_state_path()
        if path is None:
            return fail("插件数据目录不可用")
        async with self._ui_state_lock:
            state = self._read_tour_state()
            seen = state.get("tour_seen")
            seen = dict(seen) if isinstance(seen, dict) else {}
            seen[version] = True
            state["tour_seen"] = seen
            write_error = self._write_tour_state(state)
        if write_error:
            return fail(f"保存引导状态失败：{write_error}")
        return ok({"version": version, "seen": True})

    # r65：界面偏好（风格 / 侧栏）保存到插件数据目录。AstrBot 插件视图 iframe
    # 不保证能使用 localStorage，用服务端文件兜底，保证「保存」真实持久化。
    _UI_PREF_VALUES: dict[str, set[str]] = {
        "skin": {"lingdong", "lines"},
        "sidebar": {"expanded", "collapsed"},
    }

    def _read_ui_prefs(self) -> dict[str, str]:
        state = self._read_tour_state()
        prefs = state.get("prefs")
        if not isinstance(prefs, dict):
            return {}
        return {
            key: str(prefs[key])
            for key, allowed in self._UI_PREF_VALUES.items()
            if key in prefs and str(prefs[key]) in allowed
        }

    async def get_ui_prefs(self) -> dict[str, Any]:
        """返回已保存的界面偏好；未保存时返回空对象。"""
        return ok(self._read_ui_prefs())

    async def save_ui_prefs(self) -> dict[str, Any]:
        """保存界面风格 / 侧栏偏好（仅白名单键值，原子写入数据目录）。"""
        payload, error = await _read_payload()
        if error:
            return fail(error)
        body = payload if isinstance(payload, dict) else {}
        updates: dict[str, str] = {}
        for key, allowed in self._UI_PREF_VALUES.items():
            if key not in body:
                continue
            value = str(body.get(key) or "").strip()
            if value not in allowed:
                return fail(f"界面偏好 {key} 取值无效")
            updates[key] = value
        if not updates:
            return fail("没有可保存的界面偏好")
        async with self._ui_state_lock:
            state = self._read_tour_state()
            prefs = state.get("prefs")
            prefs = dict(prefs) if isinstance(prefs, dict) else {}
            prefs.update(updates)
            state["prefs"] = prefs
            write_error = self._write_tour_state(state)
        if write_error:
            return fail(write_error)
        # r66：同步生成首屏偏好脚本，下一次进入页面时在首次绘制前就应用，
        # 避免先渲染默认风格再异步切换造成的闪烁（r71 起默认为「线条」）。
        self.sync_skin_boot()
        return ok(self._read_ui_prefs())

    def _console_dir(self) -> Path:
        """控制台静态目录；测试可用 plugin.console_dir 覆盖。"""
        custom = getattr(self.plugin, "console_dir", None)
        if custom:
            return Path(custom)
        return Path(__file__).resolve().parent / "views" / "console"

    def sync_skin_boot(self) -> bool:
        """把已保存的界面偏好写成 views/console/skin-boot.js（首屏同步读取）。

        成功返回 True；目录不可写或文件无法替换时记录警告并返回 False，
        前端仍会通过 GET ui/prefs 异步回退，不会丢失偏好。
        """
        try:
            console_dir = self._console_dir()
        except (TypeError, ValueError):
            logger.warning("[ActiveReply] 无法定位控制台目录，跳过首屏偏好同步")
            return False
        path = console_dir / "skin-boot.js"
        if not console_dir.is_dir():
            logger.warning("[ActiveReply] 控制台目录不存在，跳过首屏偏好同步")
            return False
        prefs = self._read_ui_prefs()
        # 没有服务端偏好时不写入默认值：让内联脚本继续回退 localStorage，
        # 兼容升级前只用本地偏好的用户。
        payload = {
            key: prefs[key]
            for key in ("skin", "sidebar")
            if key in prefs
        }
        content = (
            "/* ActiveReply 控制台 · 首屏界面偏好（插件保存时自动生成，勿手改）。 */\n"
            "window.__AREPLY_UI_PREFS__ = "
            + json.dumps(payload, ensure_ascii=False)
            + ";\n"
        )
        try:
            temp = path.with_suffix(path.suffix + ".tmp")
            temp.write_text(content, encoding="utf-8")
            os.replace(temp, path)
        except OSError as exc:
            logger.warning("[ActiveReply] 写入首屏界面偏好失败: %s", exc)
            return False
        return True

    async def rag_set_kind(self, memory_id: str) -> dict[str, Any]:
        """人工修改记忆类型；可同时清除待复核标记。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        payload, error = await _read_payload()
        if error:
            return fail(error)
        body = payload if isinstance(payload, dict) else {}
        kind = str(body.get("kind") or "").strip().lower()
        from .constants import MEMORY_KINDS

        if kind not in MEMORY_KINDS:
            return fail("无效的记忆类型")
        expected_kind = str(body.get("expected_kind") or "").strip().lower()
        mark_reviewed = self._truthy(body.get("mark_reviewed"))
        try:
            result = await self.plugin.set_memory_kind(
                int(memory_id),
                kind,
                mark_reviewed=mark_reviewed,
                reviewer="page",
                expected_kind=expected_kind,
            )
        except (TypeError, ValueError):
            return fail("记忆 ID 无效")
        except Exception as exc:
            logger.error(f"[ActiveReply] 人工修改记忆类型失败: {exc}", exc_info=True)
            return fail(f"修改失败：{exc}")
        if not result.get("ok"):
            return fail(str(result.get("error") or "修改失败"))
        if int(result.get("applied") or 0) > 0:
            self._invalidate_recall_cache_hook("manual_kind_change")
        logger.info(
            "[ActiveReply] 人工修改记忆类型 | id=%s %s -> %s reviewed=%s",
            result.get("memory_id"),
            result.get("old_kind"),
            result.get("kind"),
            result.get("reviewed"),
        )
        return ok(result)

    async def rag_repair_kinds(self) -> dict[str, Any]:
        """规则 + 模型复核记忆分类；默认只预览，显式 apply 才写库。"""
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        payload, error = await _read_payload()
        if error:
            return fail(error)
        body = payload if isinstance(payload, dict) else {}
        apply_changes = self._truthy(body.get("apply"))
        use_model = self._truthy(body.get("use_model", True))
        try:
            async with self._kind_repair_preview_lock:
                if apply_changes:
                    cached_at, cached_items, cached_review = self._kind_repair_preview
                    if cached_items and time.time() - cached_at < 600:
                        # C20/B-L5：预览后可能被人工修改；逐条复核 updated_at，
                        # 过期条目跳过并计入 skipped，避免用旧预览覆盖新修改。
                        valid_items = []
                        skipped = 0
                        for item in cached_items:
                            memory_id = int(item.get("memory_id") or 0)
                            expected = item.get("updated_at")
                            current = await asyncio.to_thread(
                                self.plugin.memory_store.get_memory, memory_id
                            )
                            if current is None:
                                skipped += 1
                                continue
                            if expected is not None and abs(
                                float(current.get("updated_at") or 0.0)
                                - float(expected)
                            ) > 0.000001:
                                skipped += 1
                                continue
                            valid_items.append(item)
                        applied = await asyncio.to_thread(
                            self.plugin.memory_store.apply_kind_repairs,
                            valid_items,
                        )
                        review_marked = await asyncio.to_thread(
                            self.plugin.memory_store.mark_kind_review,
                            cached_review,
                        )
                        self._kind_repair_preview = (0.0, [], [])
                        result = {
                            "applied": int(applied),
                            "review_marked": int(review_marked),
                            "skipped": skipped,
                            "cached": True,
                        }
                    else:
                        result = await self.plugin.apply_memory_kind_repairs(
                            use_model=use_model
                        )
                else:
                    result = await self.plugin.repair_memory_kind_candidates(
                        use_model=use_model
                    )
                    self._kind_repair_preview = (
                        time.time(),
                        list(result.pop("_all", [])),
                        list(result.pop("_review_all", result.get("review") or [])),
                    )
        except Exception as exc:
            logger.error(f"[ActiveReply] 记忆分类修复失败: {exc}", exc_info=True)
            return fail(f"修复失败：{exc}")
        result.pop("_all", None)
        if apply_changes and int(result.get("applied") or 0) > 0:
            self._invalidate_recall_cache_hook("repair_kinds")
        return ok(result)

    async def prompt_preview(self) -> dict[str, Any]:
        """返回最终提示词（含系统追加规则）供面板展示。"""
        # r3.5a：与 dev_prompts 一致从 JSON body 读令牌，避免 token 进 URL。
        payload, error = await _read_payload()
        if error:
            return fail(error)
        denied = self._require_dev(payload if isinstance(payload, dict) else None)
        if denied:
            return fail(denied)
        kind = (
            "private"
            if str((payload or {}).get("kind") or "").strip().lower() == "private"
            else "group"
        )
        try:
            return ok(self.plugin.prompt_preview(kind))
        except Exception as exc:
            logger.error(f"[ActiveReply] 生成提示词预览失败: {exc}", exc_info=True)
            return fail(f"生成预览失败：{exc}")

    async def rag_selftest(self) -> dict[str, Any]:
        """记忆 RAG 自检：默认只读检查，deep 模式才写临时记忆并调用模型。

        默认（shallow）只检查记忆库可读、FTS 能力与 Embedding 提供商是否就绪，
        不向生产库写入任何数据，也不调用 embedding / 抽取模型；只有显式传入
        ``deep=true`` 时才执行「生成向量 → 写入/读回/语义检索/删除临时记忆」
        并运行一次提示词抽取自检（F23）。``steps`` 里不回传服务器绝对路径
        （F43）。
        """
        readonly = self._memory_readonly_error()
        if readonly:
            return fail(readonly)
        plugin = self.plugin
        steps: list[dict[str, Any]] = []

        def add(name: str, passed: bool, detail: str = "") -> None:
            """将单项自检结果追加到统一结构的步骤列表。"""
            # 使用同一结构累计每个自检步骤，便于前端逐项显示失败原因。
            steps.append({"name": name, "ok": bool(passed), "detail": str(detail)})

        def finish() -> dict[str, Any]:
            """按已收集的步骤计算总结果并返回统一响应。"""
            result["passed"] = all(step["ok"] for step in steps)
            logger.info(
                "[ActiveReply] 开发者审计 | 操作=记忆自检 deep=%s passed=%s",
                deep,
                result["passed"],
            )
            return ok(result)

        try:
            payload = await read_json()
        except JsonBodyError:
            payload = {}
        # r3.3：自检（含 deep 模式会写临时记忆）只对开发者模式开放。
        denied = self._require_dev(payload if isinstance(payload, dict) else None)
        if denied:
            return fail(denied)
        try:
            deep = _payload_bool(payload, "deep", False)
        except _ParamError as exc:
            return fail(f"deep 参数非法：{exc}")
        query_deep, deep_error = _query_bool("deep")
        if deep_error:
            return fail(deep_error)
        deep = deep or query_deep
        result: dict[str, Any] = {
            "passed": False,
            "mode": "deep" if deep else "shallow",
            "steps": steps,
        }

        store = plugin.memory_store
        if store is None:
            add("记忆库初始化", False, "memory_store 为 None")
            return finish()
        # 只回传文件名：绝对路径属于服务器内部信息（F43）。
        add("记忆库初始化", True, "memory_rag.db")

        try:
            stats = await asyncio.to_thread(store.get_stats)
        except Exception as exc:
            add("记忆库可读", False, str(exc))
        else:
            try:
                total = int((stats or {}).get("total_memories") or 0)
            except (AttributeError, TypeError, ValueError):
                total = 0
            add("记忆库可读", True, f"共 {total} 条记忆")

        fts_enabled = bool(getattr(store, "fts_enabled", False))
        add(
            "FTS 索引",
            True,
            "已启用" if fts_enabled else "未启用（词法检索走兼容路径）",
        )

        provider = plugin._embedding_provider()
        if provider is None:
            add("Embedding 提供商", False, "未找到可用的 embedding provider")
        else:
            provider_id, model = plugin._provider_meta_label(provider)
            add("Embedding 提供商", True, model or provider_id or "unknown")

        if not deep or provider is None:
            return finish()

        try:
            vector = await provider.get_embedding("ActiveReply 记忆自检")
        except Exception as exc:
            add("生成向量", False, str(exc))
            return finish()
        if not vector:
            add("生成向量", False, "返回空向量")
            return finish()
        add("生成向量", True, f"dim={len(vector)}")

        memory_id: int | None = None
        try:
            memory_id = await asyncio.to_thread(
                store.add_memory,
                content="ActiveReply 记忆自检",
                embedding=vector,
                role_ids=["selftest"],
                memory_time=time.time(),
                group_scope="selftest",
                group_id="selftest",
                platform_id="selftest",
                extra_metadata={"selftest": True},
            )
            add("写入记忆", True, f"id={memory_id}")
        except Exception as exc:
            add("写入记忆", False, str(exc))
            return finish()

        try:
            got = await asyncio.to_thread(store.get_memory, memory_id or 0)
            add(
                "读回记忆",
                bool(got and got.get("content") == "ActiveReply 记忆自检"),
                "内容一致" if got else "读回为空",
            )

            hits = await asyncio.to_thread(
                store.search_memories,
                query_embedding=vector,
                recall_k=5,
                group_scope="selftest",
                max_results=5,
            )
            found = any(int(hit["memory_id"]) == int(memory_id or 0) for hit in hits)
            add("语义检索", found, f"返回 {len(hits)} 条，命中={found}")
        except Exception as exc:
            add("读回/检索", False, str(exc))
        finally:
            try:
                removed = await asyncio.to_thread(store.delete_memory, memory_id or 0)
                add("清理自检数据", removed, f"删除 id={memory_id}")
            except Exception as exc:
                add("清理自检数据", False, str(exc))

        # 提示词自检与存储自检合并成一次「自检」，结果单独成段，互不影响成败判定。
        try:
            prompt_result = await plugin.run_prompt_test("group")
        except Exception as exc:
            prompt_result = {"ok": False, "error": str(exc)}
        result["prompt"] = {
            "ok": bool(prompt_result.get("ok")),
            "error": str(prompt_result.get("error") or ""),
            "version": prompt_result.get("prompt_version"),
            "model": prompt_result.get("model"),
            "parser": prompt_result.get("parser"),
            "elapsed_ms": prompt_result.get("elapsed_ms"),
            "items": prompt_result.get("items") or [],
            "evidence_ok": prompt_result.get("evidence_ok"),
            "raw": str(prompt_result.get("raw") or "")[:2000],
        }
        return finish()

    # ------------------------------------------------------------------ #
    # 用户屏蔽
    # ------------------------------------------------------------------ #
    @staticmethod
    def _block_view(entry: dict[str, Any]) -> dict[str, Any]:
        item = dict(entry)
        item["until_text"] = format_remaining(PageApi._safe_until(entry.get("until")))
        item["target"] = str(entry.get("umo") or entry.get("user_id") or "")
        if entry.get("umo"):
            item["scope_text"] = "整个会话"
        elif str(entry.get("scope")) == "all":
            item["scope_text"] = "全部会话（含私聊）"
        else:
            item["scope_text"] = "仅本群"
        return item

    async def blocks(self) -> dict[str, Any]:
        plugin = self.plugin
        cfg = plugin._global_cfg()
        group_id = str(query_get("group_id", "", str)).strip()
        # 屏蔽记录保存在 JSON 文件中，读取/同步同样走线程池，避免文件 IO 与
        # 锁等待阻塞事件循环（与记忆接口的处理方式保持一致）。
        try:
            await asyncio.to_thread(
                plugin.block_store.sync_from_config, cfg.user_block.blacklist
            )
        except Exception as exc:
            logger.warning(f"[ActiveReply] 同步屏蔽配置失败: {exc}")
        store = plugin.block_store
        global_entries = await asyncio.to_thread(store.global_entries)
        group_entries = (
            await asyncio.to_thread(store.group_entries, group_id) if group_id else []
        )
        umo_bans = await asyncio.to_thread(store.umo_ban_entries)
        return ok(
            {
                "enabled": bool(plugin._block_enabled()),
                "hint": bool(cfg.user_block.block_hint),
                "global": [self._block_view(item) for item in global_entries],
                "group": [self._block_view(item) for item in group_entries],
                "umo_ban": [self._block_view(item) for item in umo_bans],
                "group_id": group_id,
                "defaults": [
                    {
                        "user_id": uid,
                        "reason": default_reason(uid),
                    }
                    for uid in cfg.user_block.blacklist
                ],
            }
        )

    async def blocks_add(self) -> dict[str, Any]:
        payload, error = await _read_payload()
        if error:
            return fail(error)
        scope_raw = str(payload.get("scope") or "all").strip().lower()
        scope = scope_raw if scope_raw in {"all", "group", "umo"} else "all"
        reason = str(payload.get("reason") or "").strip()[:200]
        seconds = parse_duration_seconds(str(payload.get("duration") or "0"))
        if seconds is None:
            return fail("时间格式不正确：0 表示永久，或使用 1d2h / 30m / 60（分钟）")
        group_id = ""
        if scope == "umo":
            target = str(payload.get("umo") or "").strip()
            if not target or len(target) > 200 or re.search(r"\s", target):
                return fail("会话 UMO 无效，应形如 平台:GroupMessage:群号")
            # 面板里手填的 UMO 通常是当前会话键，直接使用
        else:
            target = str(payload.get("user_id") or "").strip()
            if (
                not target
                or len(target) > 64
                or not target.isalnum()
                or not target.isascii()
            ):
                return fail("用户 ID 只能包含 1-64 位英文字母和数字")
            if scope == "group":
                group_id = self._valid_group_id(payload.get("group_id"))
                if not group_id:
                    return fail("群号无效：只允许纯数字群号或「平台:群号」形式")
        try:
            _mode, entry = self.plugin.block_store.grant(
                target,
                scope=scope,
                seconds=seconds,
                reason=reason,
                source="page",
                group_id=group_id,
            )
        except PermanentRecordError:
            return fail("该记录已设为永久时限，不支持叠加时长；请先解除记录")
        except Exception as exc:
            return fail(f"添加屏蔽失败：{exc}")
        return ok({"entry": self._block_view(entry)})

    async def blocks_remove(self) -> dict[str, Any]:
        payload, error = await _read_payload()
        if error:
            return fail(error)
        scope_raw = str(payload.get("scope") or "all").strip().lower()
        scope = scope_raw if scope_raw in {"all", "group", "umo"} else "all"
        group_id = ""
        if scope == "umo":
            target = str(payload.get("umo") or "").strip()
            if not target or len(target) > 200 or re.search(r"\s", target):
                return fail("会话 UMO 无效，应形如 平台:GroupMessage:群号")
        else:
            target = str(payload.get("user_id") or "").strip()
            if (
                not target
                or len(target) > 64
                or not target.isalnum()
                or not target.isascii()
            ):
                return fail("用户 ID 只能包含 1-64 位英文字母和数字")
            if scope == "group":
                group_id = self._valid_group_id(payload.get("group_id"))
                if not group_id:
                    return fail("群号无效：只允许纯数字群号或「平台:群号」形式")
        try:
            removed = self.plugin.block_store.revoke(
                target, scope=scope, group_id=group_id
            )
        except Exception as exc:
            return fail(f"解除失败：{exc}")
        if not removed:
            return fail("未找到对应的屏蔽记录")
        if scope == "all":
            self.plugin._clear_config_mirror(target)
        return ok({"removed": True, "target": target, "scope": scope})

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def _provider_options(self) -> list[dict[str, str]]:
        """生成按提供商 ID 排序的文本模型选择项。"""
        # 生成配置页面可用的文本模型提供商下拉选项并按 ID 排序。
        options: list[dict[str, str]] = []
        try:
            providers = self.plugin.context.get_all_providers() or []
        except Exception:
            return options
        for provider in providers:
            provider_id = ""
            model = ""
            try:
                meta = provider.meta()
                provider_id = str(getattr(meta, "id", "") or "")
                model = str(getattr(meta, "model", "") or "")
            except Exception:
                provider_id = str(getattr(provider, "provider_id", "") or "")
            if not provider_id:
                continue
            options.append(
                {
                    "id": provider_id,
                    "label": f"{provider_id}（{model}）" if model else provider_id,
                }
            )
        options.sort(key=lambda item: item["id"])
        return options
