"""Atom 原子事实的纯规则投影（v1.1.0 r8 Phase 1）。

本模块只做无 IO 的确定性转换：把一条 ``memories`` 行的字段投影成
``memory_atoms`` 行所需的数据。不依赖 AstrBot、数据库或网络，便于单测与
回填 dry-run。

r0 采用「一条 Memory ↔ 一条 Atom」的保守映射：写入侧已有的原子粒度
（``multi_atom`` 两段式）保持不变，本层只负责事实级数据结构化。
"""

from __future__ import annotations

import hashlib
import json
import time
import unicodedata
from typing import Any

from .constants import IMPORTANCE_MAX, MEMORY_KINDS

# 受控枚举：与规格书 §5.1 对齐。
ATOM_TYPES = (
    "factual",
    "preference",
    "planned",
    "episodic",
    "relational",
    "unknown",
)
ATOM_STATUSES = ("active", "dormant", "superseded", "expired", "forgotten")

# 现有 6 类 kind → 规格 atom_type；experience 暂归 episodic（待定项 Q1）。
KIND_TO_ATOM_TYPE = {
    "fact": "factual",
    "preference": "preference",
    "plan": "planned",
    "episode": "episodic",
    "relation": "relational",
    "experience": "episodic",
}

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)
_METADATA_MAX_CHARS = 1024
_TOPIC_LIMIT = 5
_TOPIC_CHARS = 32
_TEXT_CHARS = 16


def normalize_atom_content(text: Any) -> str:
    """把正文归一为去重比较用的稳定文本（NFKC + 折叠空白 + 小写）。"""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.translate(_ZERO_WIDTH)
    value = " ".join(value.split())
    return value.strip().lower()


def atom_content_hash(normalized: str) -> str:
    """计算归一文本的短哈希（16 位十六进制），用于幂等与去重统计。"""
    return hashlib.sha256(str(normalized or "").encode("utf-8")).hexdigest()[:16]


def map_kind_to_atom_type(kind: Any) -> str:
    """把记忆 kind 映射为受控 atom_type；未知值归 unknown。"""
    value = str(kind or "").strip().lower()
    if value not in MEMORY_KINDS:
        return "unknown"
    return KIND_TO_ATOM_TYPE.get(value, "unknown")


def derive_atom_status(
    *,
    archived: Any,
    superseded_by: Any,
    valid_until: Any,
    now: float | None = None,
) -> str:
    """按父记忆状态推导 Atom 状态（r0 暂定映射，Phase 3 换成正式状态机）。

    优先级：已取代 → 归档(dormant) → 过期(expired) → active。
    ``forgotten`` 在 r0 不会产生（物理删除/回收站走父表语义）。
    """
    if superseded_by not in (None, "", 0, "0"):
        return "superseded"
    if bool(archived):
        return "dormant"
    stamp = _as_float(valid_until)
    if stamp is not None:
        current = time.time() if now is None else float(now)
        if stamp < current:
            return "expired"
    return "active"


def build_atom_payload(
    *,
    memory_id: int,
    content: str,
    kind: str = "fact",
    confidence: float = 0.5,
    importance: float = 5.0,
    memory_time: float | None = None,
    valid_until: float | None = None,
    archived: Any = 0,
    superseded_by: Any = None,
    scope: str = "",
    memory_type: str = "group",
    source_time: float | None = None,
    extra_metadata: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """把一条 Memory 投影为 Atom 行载荷（不含 id/时间戳/grams）。

    ``parent_memory_id`` 只是**候选**父行（来自 ``extra_metadata.episode_id``）；
    父行是否真实存在由存储层在同一事务内复核，不存在时回落自身。
    """
    metadata = extra_metadata if isinstance(extra_metadata, dict) else {}
    normalized = normalize_atom_content(content)
    current = time.time() if now is None else float(now)
    event_time = _as_float(source_time)
    if event_time is None:
        event_time = _as_float(memory_time)
    if event_time is None:
        event_time = current
    parent_hint = _as_positive_int(metadata.get("episode_id"))
    return {
        "memory_id": int(memory_id),
        "parent_memory_id": parent_hint if parent_hint is not None else int(memory_id),
        "scope_id": str(scope or ""),
        "memory_type": str(memory_type or "group"),
        "persona_id": None,
        "subject_entity_id": None,
        "atom_type": map_kind_to_atom_type(kind),
        "content": str(content or ""),
        "normalized_content": normalized,
        "content_hash": atom_content_hash(normalized),
        "confidence": _clamp(confidence, 0.0, 1.0, 0.5),
        "importance": _clamp(importance, 0.0, IMPORTANCE_MAX, 5.0),
        "event_time": event_time,
        "valid_from": _as_float(memory_time),
        "valid_until": _as_float(valid_until),
        "expires_at": None,
        "status": derive_atom_status(
            archived=archived,
            superseded_by=superseded_by,
            valid_until=valid_until,
            now=current,
        ),
        "metadata_json": serialize_atom_metadata(metadata),
    }


def serialize_atom_metadata(
    metadata: dict[str, Any] | None,
    *,
    max_chars: int = _METADATA_MAX_CHARS,
) -> str:
    """把父行元数据裁剪成 ≤1KB 的 Atom 审计字段（不复制原文）。"""
    source = metadata if isinstance(metadata, dict) else {}
    topics: list[str] = []
    for item in source.get("topics") or []:
        text = str(item or "").strip()
        if text:
            topics.append(text[:_TOPIC_CHARS])
        if len(topics) >= _TOPIC_LIMIT:
            break
    compact: dict[str, Any] = {}
    for key in ("source", "confidence_tier", "quality"):
        value = str(source.get(key) or "").strip()
        if value:
            compact[key] = value[:_TEXT_CHARS]
    episode_id = _as_positive_int(source.get("episode_id"))
    if episode_id is not None:
        compact["episode_id"] = episode_id
    prompt_version = _as_positive_int(source.get("prompt_version"))
    if prompt_version is not None:
        compact["prompt_version"] = prompt_version
    prompt_hash = str(source.get("prompt_hash") or "").strip()
    if prompt_hash:
        compact["prompt_hash"] = prompt_hash[:_TEXT_CHARS]
    if topics:
        compact["topics"] = topics
    text = json.dumps(compact, ensure_ascii=False, sort_keys=True)
    if len(text) <= max_chars:
        return text
    # 极端情况下逐级丢弃可选字段，保证始终是合法 JSON 且不超限。
    for drop in ("topics", "prompt_hash", "prompt_version", "episode_id"):
        compact.pop(drop, None)
        text = json.dumps(compact, ensure_ascii=False, sort_keys=True)
        if len(text) <= max_chars:
            return text
    fallback = {"source": str(compact.get("source") or "")[:_TEXT_CHARS]}
    return json.dumps(fallback, ensure_ascii=False, sort_keys=True)


def _as_float(value: Any) -> float | None:
    """安全转 float；空值/非法值返回 None（不引入魔法默认值）。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_positive_int(value: Any) -> int | None:
    """安全转正整数；空值/非法值/非正数返回 None。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _clamp(value: Any, minimum: float, maximum: float, default: float) -> float:
    """把数值钳制到闭区间；无法解析时用默认值。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))
