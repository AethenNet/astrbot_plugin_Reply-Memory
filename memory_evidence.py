"""Evidence 证据引用的纯规则生成（v1.1.0 r8 Phase 1）。

把 ``memories`` 行里已有的来源字段（``source_msg_id`` / ``source_time`` /
``quotes`` 等）投影成 ``memory_evidence`` 行载荷；不依赖 AstrBot、数据库或网络。

r0 每条 Atom 生成 1 条证据（父行级）；后续 Atom 拆分再扩展多条。无法定位消息
ID 时只记录父记忆引用，不伪造消息 ID（规格书 §5.5）。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

# 受控枚举：与规格书 §5.5 对齐。
EVIDENCE_SOURCE_TYPES = (
    "message_window",
    "memory",
    "explicit_correction",
    "import",
)

_EXCERPT_MAX_CHARS = 240
_EXCERPT_SEP = " | "
_HASH_CHARS = 16
_WHITESPACE_RE = re.compile(r"\s+")


def clean_excerpt(text: Any, *, max_chars: int = _EXCERPT_MAX_CHARS) -> str:
    """折叠空白并截断证据摘录，保证入库长度可控。"""
    value = _WHITESPACE_RE.sub(" ", str(text or "")).strip()
    return value[:max_chars]


def evidence_hash(source_type: str, source_ref: str, excerpt: str) -> str:
    """证据幂等键：来源类型 + 引用 + 摘录的短哈希。"""
    raw = f"{source_type}|{source_ref}|{excerpt}".encode()
    return hashlib.sha256(raw).hexdigest()[:_HASH_CHARS]


def build_evidence_payloads(
    *,
    memory_id: int,
    content: str,
    source_msg_id: str = "",
    source_time: float | None = None,
    source_batch: str = "",
    confidence: float = 0.5,
    extra_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """为一条父记忆生成 Evidence 载荷列表（r0 固定 1 条）。

    ``source_batch`` 仅保留在父行审计字段里（r0 不写入证据行），参数保留以便
    后续批次级证据扩展。
    """
    metadata = extra_metadata if isinstance(extra_metadata, dict) else {}
    msg_id = str(source_msg_id or "").strip()
    if msg_id:
        source_type = "message_window"
        source_ref = msg_id
    else:
        source_type = "memory"
        source_ref = f"memory:{int(memory_id)}"
    excerpt = _excerpt_from_metadata(metadata, content)
    return [
        {
            "source_type": source_type,
            "source_ref": source_ref,
            "source_time": _as_float(source_time),
            "evidence_excerpt": excerpt,
            "evidence_hash": evidence_hash(source_type, source_ref, excerpt),
            "confidence": _clamp(confidence, 0.0, 1.0, 0.5),
        }
    ]


def _excerpt_from_metadata(metadata: dict[str, Any], content: str) -> str:
    """按 quotes → evidence → 正文的顺序生成证据摘录。"""
    quotes = _join_items(metadata.get("quotes"))
    if quotes:
        return clean_excerpt(quotes)
    evidence = metadata.get("evidence")
    if isinstance(evidence, str) and evidence.strip():
        return clean_excerpt(evidence)
    joined = _join_items(evidence)
    if joined:
        return clean_excerpt(joined)
    return clean_excerpt(content)


def _join_items(value: Any) -> str:
    """把 list/tuple 来源项用固定分隔符拼接；非序列返回空串。"""
    if not isinstance(value, (list, tuple)):
        return ""
    parts = [str(item).strip() for item in value if str(item or "").strip()]
    return _EXCERPT_SEP.join(parts)


def _as_float(value: Any) -> float | None:
    """安全转 float；空值/非法值返回 None。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp(value: Any, minimum: float, maximum: float, default: float) -> float:
    """把数值钳制到闭区间；无法解析时用默认值。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))
