"""用户封禁记录的持久化存储与指令参数解析。

三种作用域：

- ``all``：全局封禁，对所有会话（含私聊）生效；
- ``group``：本会话封禁，键为群号（私聊时为本会话 key）；
- ``umo``：整个会话封禁，键为归一化后的 UMO。

记录时间为 0 表示永久，否则为到期绝对时间戳。v3 起不再保存独立的
「豁免（pass）」名单：``/pass`` 是解除/减免封禁，旧版 v2 数据里的豁免记录
会在加载时兑现为删除对应封禁记录。

数据文件保持 v1/v2 兼容：旧 ``global`` / ``groups`` / ``umo_bans`` 键直接
沿用，读到旧豁免键时自动迁移。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger

STORE_VERSION = 3
USER_ID_RE = re.compile(r"^[A-Za-z0-9]+$")
_DURATION_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")

# 用户 ID 最短长度（指令层规则，与 md 一致）
ID_MIN_LENGTH = 5
# 表示「当前会话」的关键字
CURRENT_SESSION_TOKENS = {"当前", "本会话", "本群"}


class PermanentRecordError(ValueError):
    """对永久记录追加/扣减有限时长。

    永久记录（``until == 0``）的语义是“无限期”，既不能叠加时长，也不能
    扣减有限时长；只能整条删除。
    """


class BanArgError(ValueError):
    """指令参数解析失败；消息文本可直接回复给用户。"""


def time_format_error(token: str) -> str:
    """时间字符串非法时的统一提示（与 md 文案一致）。"""
    return f"时间字符串“{token}”格式错误，请使用数字或+单位，如：1d3m51s"


def parse_duration_seconds(text: str) -> int | None:
    """把时长文本解析成秒数（0 表示永久）；非法返回 None。

    支持 ``0``/``永久``、``1d2h30m``、``30m``、``2h``、``10s``；裸数字按
    **分钟**处理（与 md 的「未填写单位时默认为分钟」一致）。
    """
    raw = str(text or "").strip().lower()
    if raw in {"0", "永久", "永久屏蔽", "forever", "perm", "none", ""}:
        return 0
    match = _DURATION_RE.fullmatch(raw)
    if match and any(match.groups()):
        days, hours, minutes, seconds = (int(x or 0) for x in match.groups())
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    if raw.isdigit():
        return int(raw) * 60
    return None


# 默认全局屏蔽用户与原因（与插件配置里的默认黑名单保持一致）
DEFAULT_REASONS: dict[str, str] = {
    "2854196310": "Q群管家",
    "2854197266": "AL_1S",
    "3889239358": "chaob",
    "3889001246": "幽幽子",
}


def default_reason(user_id: str) -> str:
    return DEFAULT_REASONS.get(str(user_id), "配置黑名单")


def format_remaining(until: float) -> str:
    """把到期时间格式化为「永久 / 剩余 X」的易读文本。"""
    if not until:
        return "永久"
    try:
        remaining = float(until) - time.time()
    except (TypeError, ValueError):
        return "永久"
    if remaining <= 0:
        return "已过期"
    total = int(remaining)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if minutes and len(parts) < 2:
        parts.append(f"{minutes}分钟")
    if not parts:
        parts.append(f"{seconds}秒")
    return "剩余" + "".join(parts)


# --------------------------------------------------------------------------- #
# 指令参数解析（纯函数：不依赖 astrbot，便于单测）
# --------------------------------------------------------------------------- #
def validate_user_id(user_id: str) -> str:
    """校验指令里的用户 ID：字母数字复合且不少于 5 位。"""
    uid = str(user_id or "").strip()
    if not USER_ID_RE.fullmatch(uid) or len(uid) < ID_MIN_LENGTH:
        raise BanArgError(
            f"用户 ID 需为 {ID_MIN_LENGTH} 位以上的数字/英文字母，或直接 @ 用户"
        )
    return uid


def _clean_tokens(tokens: list[str] | tuple[str, ...] | None) -> list[str]:
    return [str(token).strip() for token in (tokens or []) if str(token).strip()]


def resolve_ban_args(
    tokens: list[str] | tuple[str, ...] | None, at_id: str = ""
) -> tuple[str, int, str]:
    """解析 ``<用户ID|@用户> [时间] [理由]``，返回 ``(uid, 秒, 理由)``。

    有 @ 时：下一个参数能解析成时长就当时长，否则整段作为理由
    （对应 md 示例 ``/屏蔽 @用户 违规``）。
    无 @ 时：第二个参数必须是合法时长，否则按 md 报时间格式错误。
    """
    tokens = _clean_tokens(tokens)
    at_uid = str(at_id or "").strip()
    if at_uid:
        uid = validate_user_id(at_uid)
        seconds = 0
        rest = list(tokens)
        if rest:
            parsed = parse_duration_seconds(rest[0])
            if parsed is not None:
                seconds = parsed
                rest = rest[1:]
        return uid, seconds, " ".join(rest).strip()
    if not tokens:
        raise BanArgError(
            f"用法：<用户ID|@用户> [时间] [理由]，用户 ID 需为 {ID_MIN_LENGTH} 位以上"
        )
    uid = validate_user_id(tokens[0])
    seconds = 0
    reason = ""
    if len(tokens) >= 2:
        parsed = parse_duration_seconds(tokens[1])
        if parsed is None:
            raise BanArgError(time_format_error(tokens[1]))
        seconds = parsed
        reason = " ".join(tokens[2:]).strip()
    return uid, seconds, reason


def resolve_session_args(
    tokens: list[str] | tuple[str, ...] | None,
) -> tuple[str | None, int, str]:
    """解析 ``[UMO] [时间] [理由]``，返回 ``(umo 或 None=当前会话, 秒, 理由)``。"""
    tokens = _clean_tokens(tokens)
    if not tokens:
        return None, 0, ""
    first = tokens[0]
    if ":" in first or first in CURRENT_SESSION_TOKENS:
        umo = "" if first in CURRENT_SESSION_TOKENS else first
        rest = tokens[1:]
        if umo and (len(umo) > 200 or any(ch.isspace() for ch in umo)):
            raise BanArgError("会话 UMO 非法，应形如 平台:GroupMessage:群号")
        seconds = 0
        if rest:
            parsed = parse_duration_seconds(rest[0])
            if parsed is not None:
                seconds = parsed
                rest = rest[1:]
        return (umo or None), seconds, " ".join(rest).strip()
    parsed = parse_duration_seconds(first)
    if parsed is None:
        raise BanArgError(time_format_error(first))
    return None, parsed, " ".join(tokens[1:]).strip()


def resolve_reset_args(
    tokens: list[str] | tuple[str, ...] | None, at_id: str = ""
) -> str:
    """解析 ``/banreset <用户ID|@用户>``。"""
    at_uid = str(at_id or "").strip()
    if at_uid:
        return validate_user_id(at_uid)
    tokens = _clean_tokens(tokens)
    if not tokens or len(tokens) > 1:
        raise BanArgError("用法：/banreset <用户ID|@用户>")
    return validate_user_id(tokens[0])


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #
def _coerce_float(value: Any, default: float = 0.0) -> tuple[float, bool]:
    """返回 ``(有限浮点数, 是否合法)``；非法/非有限值回退默认值（F19）。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default, False
    if not math.isfinite(number):
        return default, False
    return number, True


def _safe_float(value: Any, default: float = 0.0) -> float:
    """把任意 JSON 值转成有限浮点数；非法值回退默认值（F19）。"""
    return _coerce_float(value, default)[0]


def _as_text(value: Any) -> str:
    """把 JSON 标量转成清理后的文本；对象/数组等结构返回空串。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _quarantine_corrupt_file(path: Path) -> Path | None:
    """把损坏的 JSON 文件改名保留现场，避免下一次写入覆盖唯一原文件（C2/B-M7）。"""
    stamp = time.strftime("%Y%m%d%H%M%S")
    target = path.with_name(f"{path.name}.corrupt.{stamp}")
    try:
        path.replace(target)
        return target
    except OSError as exc:
        logger.warning("[ActiveReply] 保留损坏的屏蔽记录文件失败: %s", exc)
        return None


class BlockStore:
    """封禁记录的读写、查询与判定。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        # 用户级封禁
        self._global: list[dict[str, Any]] = []
        self._groups: dict[str, list[dict[str, Any]]] = {}
        # 会话级封禁，键为归一化 UMO
        self._umo_bans: dict[str, dict[str, Any]] = {}
        self._load()

    # ------------------------------------------------------------------ #
    # 持久化
    # ------------------------------------------------------------------ #
    def _reset_state(self) -> None:
        """把所有内存容器清空（加载失败或重新解析前调用）。"""
        self._global = []
        self._groups = {}
        self._umo_bans = {}

    def _load(self) -> None:
        """从 JSON 文件恢复封禁记录；任何坏数据只告警、不阻塞插件加载。"""
        self._reset_state()
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            quarantined = _quarantine_corrupt_file(self.path)
            logger.warning(
                "[ActiveReply] 屏蔽记录文件损坏，已按空配置启动 | file=%s backup=%s err=%s",
                self.path.name,
                quarantined.name if quarantined is not None else "-",
                exc,
            )
            return
        except Exception as exc:
            logger.warning("[ActiveReply] 屏蔽记录文件读取失败，按空配置启动: %s", exc)
            return
        if not isinstance(data, dict):
            logger.warning("[ActiveReply] 屏蔽记录文件顶层不是对象，按空配置启动")
            return
        legacy_pass_present = False
        try:
            raw_global = data.get("global")
            if isinstance(raw_global, list):
                self._global = [
                    item for item in map(self._normalize, raw_global) if item
                ]
            raw_groups = data.get("groups")
            if isinstance(raw_groups, dict):
                for group_id, entries in raw_groups.items():
                    if not isinstance(entries, list):
                        logger.warning(
                            "[ActiveReply] 屏蔽记录群 %s 的条目不是数组，已跳过",
                            str(group_id)[:64],
                        )
                        continue
                    # 注意：这里不把外层 key 注入条目的 group_id。既有测试
                    # ``test_bad_records_are_filtered`` 约定「scope=group 但缺
                    # group_id 的条目」视为坏数据丢弃，保持旧行为兼容。
                    cleaned = [item for item in map(self._normalize, entries) if item]
                    if cleaned:
                        self._groups[str(group_id)] = cleaned
            raw_umo_bans = data.get("umo_bans")
            if isinstance(raw_umo_bans, dict):
                for umo, entry in raw_umo_bans.items():
                    cleaned = self._normalize_umo(entry, umo)
                    if cleaned:
                        self._umo_bans[cleaned["umo"]] = cleaned
            legacy_pass_present = any(
                key in data for key in ("pass_global", "pass_groups", "umo_passes")
            )
            if legacy_pass_present:
                self._migrate_legacy_pass(data)
        except Exception as exc:  # 兜底：坏文件结构也不能让插件加载失败
            logger.warning("[ActiveReply] 屏蔽记录载入异常，按空配置启动: %s", exc)
            self._reset_state()
            return
        if legacy_pass_present:
            try:
                self._save()
            except Exception as exc:
                logger.warning("[ActiveReply] 迁移后的屏蔽记录写盘失败: %s", exc)

    def _migrate_legacy_pass(self, data: dict[str, Any]) -> None:
        """v2→v3：把旧「豁免(pass)」记录兑现为删除对应封禁记录。

        旧逻辑里 pass 表示放行；v3 没有豁免名单，因此用「删掉被豁免对象的
        封禁记录」来保持这些用户升级后仍可正常使用。
        """
        removed = 0
        raw_pass_global = data.get("pass_global")
        if isinstance(raw_pass_global, list):
            for raw in raw_pass_global:
                item = self._normalize_legacy_pass(raw)
                if item is None or not self._active(item):
                    continue
                before = len(self._global)
                self._global = [
                    entry
                    for entry in self._global
                    if entry["user_id"] != item["user_id"]
                ]
                removed += before - len(self._global)
        raw_pass_groups = data.get("pass_groups")
        if isinstance(raw_pass_groups, dict):
            for group_id, entries in raw_pass_groups.items():
                if not isinstance(entries, list):
                    continue
                for raw in entries:
                    item = self._normalize_legacy_pass(raw)
                    if item is None or not self._active(item):
                        continue
                    key = str(group_id)
                    bucket = self._groups.get(key, [])
                    kept = [
                        entry
                        for entry in bucket
                        if entry["user_id"] != item["user_id"]
                    ]
                    removed += len(bucket) - len(kept)
                    if kept:
                        self._groups[key] = kept
                    else:
                        self._groups.pop(key, None)
        raw_umo_passes = data.get("umo_passes")
        if isinstance(raw_umo_passes, dict):
            for umo, raw in raw_umo_passes.items():
                item = self._normalize_umo(raw, umo)
                if item is None or not self._active(item):
                    continue
                if self._umo_bans.pop(item["umo"], None) is not None:
                    removed += 1
        logger.warning(
            "[ActiveReply] 已迁移旧版豁免记录：删除对应封禁 %s 条", removed
        )

    @staticmethod
    def _normalize_legacy_pass(item: Any) -> dict[str, Any] | None:
        """只读取旧豁免记录里迁移需要的最小字段。"""
        if not isinstance(item, dict):
            return None
        user_id = _as_text(item.get("user_id"))
        if not USER_ID_RE.fullmatch(user_id):
            return None
        raw_until = item.get("until")
        until, until_ok = _coerce_float(raw_until, 0.0)
        if not until_ok:
            until = 0.0
        return {"user_id": user_id, "until": until}

    @staticmethod
    def _normalize(item: Any) -> dict[str, Any] | None:
        """清洗单条屏蔽记录；结构或字段非法的条目返回 None（F19）。"""
        if not isinstance(item, dict):
            logger.warning("[ActiveReply] 屏蔽记录不是对象，已跳过")
            return None
        user_id = _as_text(item.get("user_id"))
        if not USER_ID_RE.fullmatch(user_id):
            logger.warning("[ActiveReply] 屏蔽记录用户 ID 非法，已跳过")
            return None
        scope = _as_text(item.get("scope")).lower() or "all"
        if scope not in {"all", "group"}:
            scope = "all"
        group_id = _as_text(item.get("group_id"))
        if scope == "group" and not group_id:
            logger.warning(
                "[ActiveReply] 群级屏蔽记录缺少群号，已跳过 | user=%s", user_id
            )
            return None
        # created_at/until 必须容错：手改或旧版本的坏 JSON 曾让 float() 直接
        # 抛错，进而在插件 __init__ 里把整个插件加载带崩。
        raw_until = item.get("until")
        until, until_ok = _coerce_float(raw_until, 0.0)
        if not until_ok and raw_until not in (None, ""):
            logger.warning(
                "[ActiveReply] 屏蔽记录 until 非法，按永久处理 | user=%s", user_id
            )
        raw_created = item.get("created_at")
        created_at, created_ok = _coerce_float(raw_created, 0.0)
        if not created_ok and raw_created not in (None, ""):
            logger.warning(
                "[ActiveReply] 屏蔽记录 created_at 非法，按当前时间处理 | user=%s",
                user_id,
            )
        if created_at <= 0:
            created_at = time.time()
        return {
            "user_id": user_id,
            "reason": _as_text(item.get("reason")) or default_reason(user_id),
            "scope": scope,
            "group_id": group_id,
            "until": until,
            "created_at": created_at,
            "source": _as_text(item.get("source")) or "page",
        }

    @staticmethod
    def _normalize_umo(item: Any, umo_key: str) -> dict[str, Any] | None:
        """清洗一条会话级记录；键来自外层字典时以键为准。"""
        if not isinstance(item, dict):
            logger.warning("[ActiveReply] 会话级记录不是对象，已跳过")
            return None
        umo = _as_text(item.get("umo")) or _as_text(umo_key)
        if not umo or len(umo) > 200 or any(ch.isspace() for ch in umo):
            logger.warning("[ActiveReply] 会话级记录 UMO 非法，已跳过")
            return None
        raw_until = item.get("until")
        until, until_ok = _coerce_float(raw_until, 0.0)
        if not until_ok and raw_until not in (None, ""):
            logger.warning("[ActiveReply] 会话级记录 until 非法，按永久处理")
        raw_created = item.get("created_at")
        created_at, created_ok = _coerce_float(raw_created, 0.0)
        if not created_ok and raw_created not in (None, ""):
            logger.warning("[ActiveReply] 会话级记录 created_at 非法，按当前时间处理")
        if created_at <= 0:
            created_at = time.time()
        return {
            "umo": umo,
            "reason": _as_text(item.get("reason")),
            "until": until,
            "created_at": created_at,
            "source": _as_text(item.get("source")) or "page",
        }

    def _save(self) -> None:
        payload = {
            "version": STORE_VERSION,
            "global": self._global,
            "groups": self._groups,
            "umo_bans": self._umo_bans,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        # flush + fsync 后再替换，降低断电/杀进程后留下 0 字节文件的概率（C2）。
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(self.path)

    @staticmethod
    def _active(entry: dict[str, Any]) -> bool:
        until = _safe_float(entry.get("until"), 0.0)
        return until == 0 or until > time.time()

    # ------------------------------------------------------------------ #
    # 配置同步
    # ------------------------------------------------------------------ #
    def sync_from_config(self, user_ids: tuple[str, ...] | list[str]) -> None:
        """把配置里的黑名单同步为全局屏蔽记录。

        只回收 ``source=config`` 的旧配置条目；页面与指令记录带原因、时长
        和来源，不因配置缺失而被删除。写盘失败时恢复内存并抛出。
        """
        # 配置里的重复 ID 只处理一次；只把“仍有效”的记录当作已存在，
        # 避免过期页面临时屏蔽占位导致配置永久条目补不进来。
        wanted = list(
            dict.fromkeys(str(uid).strip() for uid in user_ids if str(uid).strip())
        )
        wanted_set = set(wanted)
        with self._lock:
            previous = copy.deepcopy((self._global, self._groups))
            existing = {
                entry["user_id"] for entry in self._global if self._active(entry)
            }
            changed = False
            # 配置镜像只增不删会让解除操作失效：只回收 source=config 的条目，
            # 页面/指令记录保留。
            kept = [
                entry
                for entry in self._global
                if not (
                    entry.get("source") == "config"
                    and entry.get("user_id") not in wanted_set
                )
            ]
            if len(kept) != len(self._global):
                self._global = kept
                existing = {
                    entry["user_id"] for entry in self._global if self._active(entry)
                }
                changed = True
            for user_id in wanted:
                if user_id not in existing:
                    # 同一 ID 的过期临时记录让位给配置源永久记录。
                    self._global = [
                        entry
                        for entry in self._global
                        if not (
                            entry.get("user_id") == user_id
                            and not self._active(entry)
                        )
                    ]
                    self._global.append(
                        {
                            "user_id": user_id,
                            "reason": default_reason(user_id),
                            "scope": "all",
                            "group_id": "",
                            "until": 0.0,
                            "created_at": time.time(),
                            "source": "config",
                        }
                    )
                    changed = True
            if changed:
                try:
                    self._save()
                except Exception:
                    self._global, self._groups = previous
                    raise

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def global_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._global if self._active(item)]

    def group_entries(self, group_id: str) -> list[dict[str, Any]]:
        group_id = str(group_id or "").strip()
        if not group_id:
            return []
        with self._lock:
            entries = self._groups.get(group_id, [])
            return [dict(item) for item in entries if self._active(item)]

    def umo_ban_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(item) for item in self._umo_bans.values() if self._active(item)
            ]

    def is_blocked(self, user_id: str, group_id: str) -> dict[str, Any] | None:
        """兼容旧调用：只回答“是否被 ban”。"""
        return self.judge(user_id, group_id, "")

    # ------------------------------------------------------------------ #
    # 兼容旧接口（页面/测试使用）
    # ------------------------------------------------------------------ #
    def add(
        self,
        user_id: str,
        *,
        reason: str = "",
        scope: str = "all",
        until: float = 0.0,
        group_id: str = "",
        source: str = "page",
    ) -> dict[str, Any]:
        user_id = str(user_id or "").strip()
        if not USER_ID_RE.fullmatch(user_id):
            raise ValueError("用户 ID 只能包含英文字母和数字")
        scope = "group" if str(scope).lower() == "group" else "all"
        group_id = str(group_id or "").strip()
        if scope == "group" and not group_id:
            raise ValueError("群级屏蔽缺少群号")
        entry = {
            "user_id": user_id,
            "reason": str(reason or "").strip() or default_reason(user_id),
            "scope": scope,
            "group_id": group_id if scope == "group" else "",
            "until": _safe_float(until, 0.0),
            "created_at": time.time(),
            "source": str(source or "page"),
        }
        with self._lock:
            previous = copy.deepcopy((self._global, self._groups))
            try:
                if scope == "all":
                    self._global = [e for e in self._global if e["user_id"] != user_id]
                    self._global.append(entry)
                else:
                    entries = [
                        e for e in self._groups.get(group_id, [])
                        if e["user_id"] != user_id
                    ]
                    entries.append(entry)
                    self._groups[group_id] = entries
                self._save()
            except Exception:
                self._global, self._groups = previous
                raise
        return dict(entry)

    def remove(self, user_id: str, *, scope: str = "all", group_id: str = "") -> bool:
        user_id = str(user_id or "").strip()
        scope = "group" if str(scope).lower() == "group" else "all"
        group_id = str(group_id or "").strip()
        removed = False
        with self._lock:
            previous = copy.deepcopy((self._global, self._groups))
            try:
                if scope == "all":
                    before = len(self._global)
                    self._global = [e for e in self._global if e["user_id"] != user_id]
                    removed = len(self._global) != before
                else:
                    entries = self._groups.get(group_id, [])
                    new_entries = [e for e in entries if e["user_id"] != user_id]
                    removed = len(new_entries) != len(entries)
                    if new_entries:
                        self._groups[group_id] = new_entries
                    else:
                        self._groups.pop(group_id, None)
                if removed:
                    self._save()
            except Exception:
                self._global, self._groups = previous
                raise
        return removed

    def remove_all_for_user(self, user_id: str) -> int:
        """删除某用户的全部用户级记录（全局 + 各会话），返回删除数量。"""
        user_id = str(user_id or "").strip()
        removed = 0
        with self._lock:
            previous = copy.deepcopy((self._global, self._groups))
            try:
                before = len(self._global)
                self._global = [e for e in self._global if e["user_id"] != user_id]
                removed += before - len(self._global)
                for group_id in list(self._groups):
                    entries = self._groups[group_id]
                    new_entries = [e for e in entries if e["user_id"] != user_id]
                    if len(new_entries) != len(entries):
                        removed += len(entries) - len(new_entries)
                        if new_entries:
                            self._groups[group_id] = new_entries
                        else:
                            self._groups.pop(group_id, None)
                if removed:
                    self._save()
            except Exception:
                self._global, self._groups = previous
                raise
        return removed

    # ------------------------------------------------------------------ #
    # 新增 / 解除 / 减免 / 清空
    # ------------------------------------------------------------------ #
    def _containers(self) -> tuple[Any, ...]:
        """返回全部可变容器，供快照/回滚使用。"""
        return (self._global, self._groups, self._umo_bans)

    def _snapshot(self) -> tuple[Any, ...]:
        return copy.deepcopy(self._containers())

    def _restore(self, snapshot: tuple[Any, ...]) -> None:
        self._global, self._groups, self._umo_bans = snapshot

    @staticmethod
    def _clean_scope(scope: str) -> str:
        value = str(scope or "").strip().lower()
        return value if value in {"all", "group", "umo"} else "all"

    def grant(
        self,
        target: str,
        *,
        scope: str = "all",
        seconds: int = 0,
        reason: str = "",
        source: str = "command",
        group_id: str = "",
    ) -> tuple[str, dict[str, Any]]:
        """新增或叠加一条封禁记录，返回 ``(created|extended, entry)``。

        ``seconds > 0`` 时在已有剩余时长上叠加；``seconds == 0`` 表示永久。
        给永久记录叠加有限时长会抛 :class:`PermanentRecordError`（只能整体删除）。
        """
        scope = self._clean_scope(scope)
        group_id = str(group_id or "").strip()
        seconds = int(seconds or 0)
        if seconds < 0:
            raise ValueError("时长不能为负数")
        target = str(target or "").strip()
        if scope == "umo":
            if not target or len(target) > 200 or any(ch.isspace() for ch in target):
                raise ValueError("会话 UMO 非法")
        elif not USER_ID_RE.fullmatch(target):
            raise ValueError("用户 ID 只能包含英文字母和数字")
        now = time.time()
        reason_text = str(reason or "").strip()
        entry: dict[str, Any] = {}
        mode = "created"
        with self._lock:
            snapshot = self._snapshot()
            try:
                if scope == "umo":
                    current = self._umo_bans.get(target)
                    if current is not None:
                        old_until = _safe_float(current.get("until"))
                        if old_until == 0 or old_until > now:
                            entry = dict(current)
                            if old_until == 0 and seconds > 0:
                                raise PermanentRecordError(
                                    "该会话的记录已设为永久，不支持叠加时长"
                                )
                            entry["until"] = (
                                0.0 if seconds == 0 else old_until + seconds
                            )
                            entry["reason"] = reason_text
                            entry["source"] = str(source or "command")
                            mode = "extended"
                        else:
                            current = None
                    if current is None:
                        entry = {
                            "umo": target,
                            "reason": reason_text,
                            "until": 0.0 if seconds == 0 else now + seconds,
                            "created_at": now,
                            "source": str(source or "command"),
                        }
                    self._umo_bans[target] = entry
                else:
                    bucket = (
                        self._global
                        if scope == "all"
                        else self._groups.setdefault(group_id, [])
                    )
                    current = next(
                        (item for item in bucket if item["user_id"] == target), None
                    )
                    if current is not None:
                        old_until = _safe_float(current.get("until"))
                        if old_until == 0 or old_until > now:
                            entry = dict(current)
                            if old_until == 0 and seconds > 0:
                                raise PermanentRecordError(
                                    "该用户的记录已设为永久，不支持叠加时长"
                                )
                            entry["until"] = (
                                0.0 if seconds == 0 else old_until + seconds
                            )
                            entry["reason"] = reason_text or str(
                                entry.get("reason") or ""
                            )
                            entry["source"] = str(source or "command")
                            bucket[bucket.index(current)] = entry
                            mode = "extended"
                        else:
                            bucket.remove(current)
                            current = None
                    if current is None:
                        entry = {
                            "user_id": target,
                            "reason": reason_text,
                            "scope": scope,
                            "group_id": group_id if scope == "group" else "",
                            "until": 0.0 if seconds == 0 else now + seconds,
                            "created_at": now,
                            "source": str(source or "command"),
                        }
                        bucket.append(entry)
                self._save()
            except Exception:
                self._restore(snapshot)
                raise
        return mode, dict(entry)

    def revoke(
        self, target: str, *, scope: str = "all", group_id: str = ""
    ) -> bool:
        """整条删除一条封禁记录（不区分剩余时长）。"""
        scope = self._clean_scope(scope)
        target = str(target or "").strip()
        group_id = str(group_id or "").strip()
        if not target:
            return False
        removed = False
        with self._lock:
            snapshot = self._snapshot()
            try:
                if scope == "umo":
                    removed = self._umo_bans.pop(target, None) is not None
                else:
                    bucket = (
                        self._global
                        if scope == "all"
                        else self._groups.get(group_id, [])
                    )
                    kept = [item for item in bucket if item["user_id"] != target]
                    removed = len(kept) != len(bucket)
                    if removed:
                        if scope == "all":
                            self._global = kept
                        elif kept:
                            self._groups[group_id] = kept
                        else:
                            self._groups.pop(group_id, None)
                if removed:
                    self._save()
            except Exception:
                self._restore(snapshot)
                raise
        return removed

    def reduce(
        self,
        target: str,
        *,
        scope: str = "all",
        seconds: int = 0,
        reason: str = "",
        group_id: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """解除或减免一条封禁记录（``/pass`` 系列）。

        返回 ``(status, entry)``，status 取值：

        - ``no_record``：没有可解除的记录；
        - ``permanent``：记录是永久，且传入有限时长（需传 0 直接解除）；
        - ``removed``：按 0 直接解除，或减免后立即过期，记录已移除；
        - ``updated``：剩余时长已减免。
        """
        scope = self._clean_scope(scope)
        target = str(target or "").strip()
        group_id = str(group_id or "").strip()
        seconds = int(seconds or 0)
        if seconds < 0:
            raise ValueError("时长不能为负数")
        now = time.time()
        with self._lock:
            snapshot = self._snapshot()
            try:
                if scope == "umo":
                    current = self._umo_bans.get(target)
                    if current is None:
                        return "no_record", None
                    entry = dict(current)
                    if _safe_float(entry.get("until")) == 0:
                        if seconds > 0:
                            return "permanent", entry
                        self._umo_bans.pop(target, None)
                        self._save()
                        return "removed", entry
                    remaining = max(0.0, _safe_float(entry.get("until")) - now)
                    if seconds == 0 or remaining - seconds <= 0:
                        self._umo_bans.pop(target, None)
                        self._save()
                        return "removed", entry
                    entry["until"] = now + (remaining - seconds)
                    entry["reason"] = str(reason or "").strip() or str(
                        entry.get("reason") or ""
                    )
                    self._umo_bans[target] = entry
                    self._save()
                    return "updated", entry
                bucket = (
                    self._global
                    if scope == "all"
                    else self._groups.get(group_id, [])
                )
                current = next(
                    (item for item in bucket if item["user_id"] == target), None
                )
                if current is None:
                    return "no_record", None
                entry = dict(current)
                if _safe_float(entry.get("until")) == 0:
                    if seconds > 0:
                        return "permanent", entry
                    self.revoke(target, scope=scope, group_id=group_id)
                    return "removed", entry
                remaining = max(0.0, _safe_float(entry.get("until")) - now)
                if seconds == 0 or remaining - seconds <= 0:
                    self.revoke(target, scope=scope, group_id=group_id)
                    return "removed", entry
                entry["until"] = now + (remaining - seconds)
                entry["reason"] = str(reason or "").strip() or str(
                    entry.get("reason") or ""
                )
                index = bucket.index(current)
                if scope == "all":
                    self._global[index] = entry
                else:
                    self._groups[group_id][index] = entry
                self._save()
                return "updated", entry
            except Exception:
                self._restore(snapshot)
                raise

    def reset_user(self, user_id: str) -> int:
        """删除某用户的全部用户级封禁记录（全局 + 各会话），返回删除数量。"""
        user_id = str(user_id or "").strip()
        if not user_id:
            return 0
        removed = 0
        with self._lock:
            snapshot = self._snapshot()
            try:
                before = len(self._global)
                self._global = [e for e in self._global if e["user_id"] != user_id]
                removed += before - len(self._global)
                for group_id in list(self._groups):
                    entries = self._groups[group_id]
                    kept = [e for e in entries if e["user_id"] != user_id]
                    if len(kept) != len(entries):
                        removed += len(entries) - len(kept)
                        if kept:
                            self._groups[group_id] = kept
                        else:
                            self._groups.pop(group_id, None)
                if removed:
                    self._save()
            except Exception:
                self._restore(snapshot)
                raise
        return removed

    def reset_umo(self, umo: str) -> int:
        """删除某个会话的会话级封禁记录，返回删除数量。"""
        umo = str(umo or "").strip()
        if not umo:
            return 0
        with self._lock:
            snapshot = self._snapshot()
            try:
                removed = 1 if self._umo_bans.pop(umo, None) is not None else 0
                if removed:
                    self._save()
            except Exception:
                self._restore(snapshot)
                raise
        return removed

    # ------------------------------------------------------------------ #
    # 判定
    # ------------------------------------------------------------------ #
    def judge(
        self,
        user_id: str,
        local_key: str = "",
        session_key: str = "",
    ) -> dict[str, Any] | None:
        """判断当前用户/会话是否被封禁。

        顺序：本会话用户封禁 → 全局用户封禁 → 会话级封禁，任一命中即返回。
        返回的记录额外带 ``match`` 字段（``local`` / ``global`` / ``umo``）。
        """
        uid = str(user_id or "").strip()
        local = str(local_key or "").strip()
        session = str(session_key or "").strip()
        with self._lock:
            if local:
                for entry in self._groups.get(local, []):
                    if entry["user_id"] == uid and self._active(entry):
                        return {**dict(entry), "match": "local"}
            if uid:
                for entry in self._global:
                    if entry["user_id"] == uid and self._active(entry):
                        return {**dict(entry), "match": "global"}
            if session:
                umo_entry = self._umo_bans.get(session)
                if umo_entry is not None and self._active(umo_entry):
                    return {**dict(umo_entry), "match": "umo"}
        return None
