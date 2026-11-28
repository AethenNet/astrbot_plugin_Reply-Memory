"""实体规范化与实体载荷生成的纯规则模块（v1.1.0 r9 图谱前置层）。

本模块只做无 IO 的确定性转换：把父记忆 ``memories.entities``（≤8 个字符串）
与 ``extra_metadata.participant_identities``（参与者身份）投影成
``memory_entities`` / ``memory_entity_aliases`` 行所需的数据。不依赖
AstrBot、数据库或网络，便于单测与历史回填 dry-run。

实体是图谱节点，也是图谱 shadow 召回的目标。本模块只做同名文本归一与
同作用域内去重；「同名异人」的身份消歧交给存储层按 scope 处理，本模块
不做跨人格/跨群组的强制合并（规格书 §11.2）。
"""

from __future__ import annotations

import unicodedata
from typing import Any

# 受控枚举：与规格书 §11.2 的节点类型对齐；fact/unknown 为预留值。
ENTITY_TYPES = ("person", "topic", "place", "organization", "fact", "unknown")

# 单条 Atom 的实体上限：父行 entities 上限为 8，额外名额留给参与者，
# 避免多人群聊里主体被普通主题挤出。
ENTITY_LIMIT = 16
ENTITY_NAME_MAX_CHARS = 64
# 参与者来自稳定身份（sender_id/display_name），置信度高于模型给的普通实体。
PARTICIPANT_CONFIDENCE = 1.0
ENTITY_CONFIDENCE = 0.8

# 零宽字符不参与实体比较（与 memory_atom 的正文归一保持一致）。
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)

# 后缀判定顺序：地名与机构名后缀互不重叠，顺序只为可读；均按归一后名称判断。
_PLACE_SUFFIXES = ("市", "省", "国", "区", "县", "路", "街", "镇", "村")
_ORGANIZATION_SUFFIXES = ("公司", "集团", "银行", "大学", "学院", "政府", "医院")
_PERSON_ROLE_HINTS = ("person", "bot")


def normalize_entity_name(name: Any) -> str:
    """把实体名归一为去重比较用的稳定文本。

    规则：NFKC 归一（全角转半角）→ 去零宽字符 → 折叠连续空白 → 小写 →
    截断到 64 字。空值或纯空白返回空串，由调用方跳过。
    """
    value = unicodedata.normalize("NFKC", str(name or ""))
    value = value.translate(_ZERO_WIDTH)
    value = " ".join(value.split()).lower()
    return value[:ENTITY_NAME_MAX_CHARS].strip()


def classify_entity_type(name: Any, *, role_hint: str = "") -> str:
    """按角色提示与名称后缀判定实体类型（规则化、确定性，不调 LLM）。

    判定优先级：role_hint 为 person/bot → person；名称以地名后缀结尾 →
    place；以机构后缀结尾 → organization；其余归 topic。``fact`` / ``unknown``
    是受控枚举里的预留值，本函数不主动产出，保证节点类型稳定可预期。
    """
    hint = str(role_hint or "").strip().lower()
    if hint in _PERSON_ROLE_HINTS:
        return "person"
    value = normalize_entity_name(name)
    if not value:
        return "topic"
    if value.endswith(_PLACE_SUFFIXES):
        return "place"
    if value.endswith(_ORGANIZATION_SUFFIXES):
        return "organization"
    return "topic"


def build_entity_payloads(
    *,
    atom_id: int,
    memory_id: int,
    scope_id: str,
    entities: Any = None,
    participants: Any = None,
) -> list[dict[str, Any]]:
    """为一条 Atom 生成实体候选载荷（按 canonical_name 去重，最多 16 条）。

    ``atom_id`` / ``memory_id`` / ``scope_id`` 由存储层在同一事务内绑定到
    ``memory_atom_entities`` 关联行，本函数只产出实体自身字段，避免把父行
    信息重复写进每个节点。

    参与者先于普通实体入列：稳定身份（confidence 1.0）先占 canonical_name，
    后面同名同作用域的普通实体（0.8）不会覆盖它。每条载荷固定四个键
    ``name`` / ``canonical_name`` / ``entity_type`` / ``confidence``。
    """
    candidates: list[tuple[str, str, float]] = []
    candidates.extend(_participant_candidates(participants))
    candidates.extend(_entity_candidates(entities))

    payloads: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, role_hint, confidence in candidates:
        canonical = normalize_entity_name(name)
        if not canonical or canonical in seen:
            continue
        seen.add(canonical)
        payloads.append(
            {
                "name": str(name).strip(),
                "canonical_name": canonical,
                "entity_type": classify_entity_type(name, role_hint=role_hint),
                "confidence": confidence,
            }
        )
        if len(payloads) >= ENTITY_LIMIT:
            break
    return payloads


def build_alias_payloads(
    entity_payloads: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """从实体载荷中提取「显示名 ≠ canonical_name」的别名行。

    canonical_name 已经是归一文本，显示名保留原始大小写/写法，供界面展示
    与别名检索；两者相同则无需重复记录。按 (alias, canonical_name) 去重，
    顺序与输入一致。
    """
    aliases: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for payload in _as_items(entity_payloads):
        if not isinstance(payload, dict):
            continue
        name = _clean_text(payload.get("name"))
        canonical = _clean_text(payload.get("canonical_name"))
        if not name or not canonical or name == canonical:
            continue
        key = (name, canonical)
        if key in seen:
            continue
        seen.add(key)
        aliases.append({"alias": name, "canonical_name": canonical})
    return aliases


def _participant_candidates(participants: Any) -> list[tuple[str, str, float]]:
    """把参与者来源解析成 (显示名, person 角色提示, 1.0) 候选序列。"""
    candidates: list[tuple[str, str, float]] = []
    for item in _as_items(participants):
        name = _participant_display_name(item)
        if name:
            candidates.append((name, "person", PARTICIPANT_CONFIDENCE))
    return candidates


def _entity_candidates(entities: Any) -> list[tuple[str, str, float]]:
    """把实体字符串来源解析成 (显示名, 空角色提示, 0.8) 候选序列。"""
    candidates: list[tuple[str, str, float]] = []
    for item in _as_items(entities):
        if not isinstance(item, str):
            continue
        name = item.strip()
        if name:
            candidates.append((name, "", ENTITY_CONFIDENCE))
    return candidates


def _participant_display_name(item: Any) -> str:
    """从参与者条目取显示名：dict 按固定键序兜底，字符串直接使用。

    真实来源有两种：``participant_identities`` 的 dict（display_name 为首选，
    缺失时依次回落 name/alias/nickname/aliases/sender_id/identity_key），以及
    旧 ``participants`` 元数据里的昵称字符串。
    """
    if isinstance(item, dict):
        for key in ("display_name", "name", "alias", "nickname"):
            name = _clean_text(item.get(key))
            if name:
                return name
        for key in ("aliases", "names"):
            aliases = item.get(key)
            if isinstance(aliases, (list, tuple)):
                for alias in aliases:
                    name = _clean_text(alias)
                    if name:
                        return name
        for key in ("sender_id", "identity_key"):
            name = _clean_text(item.get(key))
            if name:
                return name
        return ""
    return _clean_text(item)


def _clean_text(value: Any) -> str:
    """把标量转成去首尾空白的文本；非字符串/数字返回空串。"""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value).strip()
    return ""


def _as_items(value: Any) -> list[Any]:
    """把来源值规整成列表；字符串/字典按单项处理，None 与其它标量忽略。"""
    if value is None:
        return []
    if isinstance(value, (str, dict)):
        return [value]
    if isinstance(value, (list, tuple)):
        return list(value)
    return []
