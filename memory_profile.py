"""Profile 画像的纯规则投影（v1.1.0 r9 Phase 2）。

本模块只做无 IO 的确定性转换：把一条 ``memories`` 行的字段投影成
``memory_profiles`` 分区更新所需的候选（规格书 §5.2–5.4、§7），并提供候选
应用与紧凑注入格式化。不依赖 AstrBot、数据库或网络，便于单测与回放。

设计约束：
- 不调用 LLM：全部规则由固定正则、固定 token 表与字段白名单驱动，同一输入
  必然得到同一输出。
- 只允许 ``PROFILE_FIELD_WHITELIST`` 内的字段，禁止上游随意扩展字段或写入
  不受控的大段文本。
- 低置信度（< 0.5）候选只进入 Pending，是否落库/升级由存储层按
  ``pending_reason`` 决定（规格书 §5.4、§7.3）。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

# 与规格书 §5.2 / §7.1 对齐的分区固定顺序；compact_profile 的排序依据。
PROFILE_SECTIONS = ("basic", "preferences", "status", "task_preferences")

# 与规格书 §7.2 对齐的受控操作枚举。
PROFILE_OPERATIONS = ("set", "append", "remove")

# 字段白名单：section → 允许的字段。field_path 用裸字段名（不含分区前缀）。
PROFILE_FIELD_WHITELIST: dict[str, tuple[str, ...]] = {
    "basic": (
        "name",
        "gender",
        "age",
        "location",
        "occupation",
        "birthday",
        "language",
    ),
    "preferences": ("likes", "dislikes"),
    "status": ("current_task", "mood", "recent"),
    "task_preferences": ("output_style", "detail_level", "format"),
}

# 低置信度候选的 pending 原因（规格书 §5.4）；空串表示可直接应用。
PENDING_LOW_CONFIDENCE = "low_confidence"

_VALUE_MAX_CHARS = 120
_CONFIDENCE_THRESHOLD = 0.5
_DEFAULT_CONFIDENCE = 0.5
_DEFAULT_COMPACT_ITEMS = 12
_LIST_SEP = "、"

# 偏好否定 token；「不再喜欢」同时触发 likes.remove。
_NEGATIVE_TOKENS = ("不再喜欢", "不喜欢", "讨厌")
_NEGATE_ALL_TOKEN = "不再喜欢"
_TRAILING_PARTICLES = "了啦呀啊哦嘛呢哈～~ "

# fact 类文本的截取边界：遇到标点即停止，避免把整句塞进标量字段。
_FACT_STOP = r"[^，。！？；,.\n\r\t]"
_NAME_PATTERNS = (
    re.compile(rf"我叫({_FACT_STOP}+)"),
    re.compile(rf"我是({_FACT_STOP}+)"),
)
_LOCATION_PATTERNS = (
    re.compile(rf"我住在({_FACT_STOP}+)"),
    re.compile(rf"我在({_FACT_STOP}+?)住"),
)
_BIRTHDAY_PATTERNS = (re.compile(rf"我的生日是({_FACT_STOP}+)"),)
_AGE_PATTERN = re.compile(r"我今年(\d{1,3})岁")
_LANGUAGE_PREFIX = "我说"
# 规格书 §7 列举的三种语言；只认固定词表，不做模糊推断。
_LANGUAGE_WORDS = ("中文", "英文", "日语")
_CLAUSE_END_RE = re.compile(r"[，。！？；,.!?\n\r\t]")

# compact_profile 的展示标签；分区顺序由 PROFILE_SECTIONS 固定。
_SECTION_LABELS = {
    "basic": "基本信息",
    "preferences": "偏好",
    "status": "状态",
    "task_preferences": "任务偏好",
}
_FIELD_LABELS = {
    ("basic", "name"): "名字",
    ("basic", "gender"): "性别",
    ("basic", "age"): "年龄",
    ("basic", "location"): "所在地",
    ("basic", "occupation"): "职业",
    ("basic", "birthday"): "生日",
    ("basic", "language"): "语言",
    ("preferences", "likes"): "喜欢",
    ("preferences", "dislikes"): "不喜欢",
    ("status", "current_task"): "当前任务",
    ("status", "mood"): "情绪",
    ("status", "recent"): "最近",
    ("task_preferences", "output_style"): "输出风格",
    ("task_preferences", "detail_level"): "详细程度",
    ("task_preferences", "format"): "格式",
}


def normalize_profile_value(value: Any) -> str:
    """归一 Profile 标量值：折叠空白、去首尾空白，并截断到 120 字。

    ``None``/空串返回空串；非字符串先转字符串（不抛异常）。截断后再 strip
    一次，保证结果不会以空白结尾。
    """
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = " ".join(text.split())
    return text[:_VALUE_MAX_CHARS].strip()


def build_profile_candidates(
    *,
    memory_id: int,
    content: str,
    kind: str,
    confidence: float,
    entities: list[str] | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """把一条记忆投影为 Profile 候选更新列表（确定性、规则化、不调 LLM）。

    参数：
    - ``memory_id``：证据记忆 ID，写入候选的 ``evidence_memory_id``。
    - ``content``：记忆正文；先做 ``normalize_profile_value`` 归一。
    - ``kind``：记忆类型，只处理 ``preference`` / ``fact`` / ``plan``。
    - ``confidence``：上游置信度，钳制到 0–1；< 0.5 的候选带
      ``pending_reason="low_confidence"``。
    - ``entities`` / ``extra_metadata``：r9 仅接收、不消费，保留给后续
      实体感知扩展，不影响输出。

    返回候选列表，每条 dict 固定 7 键：operation、section、field_path、
    value、confidence、evidence_memory_id、pending_reason。无法可靠投影的
    kind 或正文返回 ``[]``，不产生猜测性候选。
    """
    text = normalize_profile_value(content)
    if not text:
        return []
    kind_value = str(kind or "").strip().lower()
    confidence_value = _clamp_confidence(confidence)
    evidence_id = int(memory_id)

    if kind_value == "preference":
        return _preference_candidates(
            text, confidence=confidence_value, evidence_memory_id=evidence_id
        )
    if kind_value == "fact":
        return _fact_candidates(
            text, confidence=confidence_value, evidence_memory_id=evidence_id
        )
    if kind_value == "plan":
        return [
            _candidate(
                operation="set",
                section="status",
                field_path="current_task",
                value=text,
                confidence=confidence_value,
                evidence_memory_id=evidence_id,
            )
        ]
    return []


def apply_profile_update(
    profile: dict[str, Any],
    candidate: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把一条候选应用到画像，返回 (新画像, 变更记录)，不修改入参。

    ``append`` / ``remove`` 的字段值统一为去重保序的 ``list[str]``；``set``
    写入标量字符串。变更记录固定 5 键：operation、section、field_path、
    old_value_json、new_value_json（JSON 文本，``ensure_ascii=False``）。
    缺失的分区自动补空 dict；非法操作/分区/白名单外字段抛 ``ValueError``。
    本函数不做置信度拦截——低置信候选的 Pending 分流由存储层负责。
    """
    source = profile if isinstance(profile, dict) else {}
    operation = str(candidate.get("operation") or "").strip().lower()
    section = str(candidate.get("section") or "").strip().lower()
    field_path = str(candidate.get("field_path") or "").strip()
    if operation not in PROFILE_OPERATIONS:
        raise ValueError(f"非法 Profile 操作: {operation!r}")
    if section not in PROFILE_SECTIONS:
        raise ValueError(f"非法 Profile 分区: {section!r}")
    if field_path not in PROFILE_FIELD_WHITELIST[section]:
        raise ValueError(f"非法 Profile 字段: {section}.{field_path}")

    updated = copy.deepcopy(source)
    for name in PROFILE_SECTIONS:
        if not isinstance(updated.get(name), dict):
            updated[name] = {}
    bucket = updated[section]
    value = normalize_profile_value(candidate.get("value"))
    raw_old = bucket.get(field_path)

    if operation == "set":
        old_json_value = raw_old
        bucket[field_path] = value
        new_json_value = value
    else:
        old_items = _as_item_list(raw_old)
        if operation == "append":
            new_items = _append_item(old_items, value)
        else:
            new_items = _remove_item(old_items, value)
        bucket[field_path] = new_items
        old_json_value = old_items
        new_json_value = new_items

    change = {
        "operation": operation,
        "section": section,
        "field_path": field_path,
        "old_value_json": _dump_json(old_json_value),
        "new_value_json": _dump_json(new_json_value),
    }
    return updated, change


def compact_profile(
    profile: dict[str, Any],
    *,
    max_items: int = 12,
) -> list[str]:
    """把画像压成注入用紧凑行，如 ``"偏好·喜欢：日式咖啡"``。

    分区按 ``PROFILE_SECTIONS`` 固定顺序、分区内字段按字典序排序；空值、
    空列表与白名单外字段跳过；最多返回 ``max_items`` 行。列表值用「、」
    连接。``max_items <= 0`` 或画像非法时返回 ``[]``。
    """
    if not isinstance(profile, dict):
        return []
    try:
        limit = int(max_items)
    except (TypeError, ValueError):
        limit = _DEFAULT_COMPACT_ITEMS
    if limit <= 0:
        return []

    lines: list[str] = []
    for section in PROFILE_SECTIONS:
        bucket = profile.get(section)
        if not isinstance(bucket, dict):
            continue
        section_label = _SECTION_LABELS.get(section, section)
        for field_path in sorted(PROFILE_FIELD_WHITELIST[section]):
            if len(lines) >= limit:
                return lines
            text = _format_compact_value(bucket.get(field_path))
            if not text:
                continue
            field_label = _FIELD_LABELS.get((section, field_path), field_path)
            lines.append(f"{section_label}·{field_label}：{text}")
    return lines


def _preference_candidates(
    text: str,
    *,
    confidence: float,
    evidence_memory_id: int,
) -> list[dict[str, Any]]:
    """偏好候选：否定表达进 dislikes，否则进 likes；「不再喜欢」追加 remove。"""
    common = {
        "section": "preferences",
        "confidence": confidence,
        "evidence_memory_id": evidence_memory_id,
    }
    if _has_negative_signal(text):
        rows = [
            _candidate(operation="append", field_path="dislikes", value=text, **common)
        ]
        if _NEGATE_ALL_TOKEN in text:
            original = _extract_negated_value(text)
            if original and original != text:
                rows.append(
                    _candidate(
                        operation="remove",
                        field_path="likes",
                        value=original,
                        **common,
                    )
                )
        return rows
    return [_candidate(operation="append", field_path="likes", value=text, **common)]


def _fact_candidates(
    text: str,
    *,
    confidence: float,
    evidence_memory_id: int,
) -> list[dict[str, Any]]:
    """fact 候选：按 name → location → birthday → age → language 固定顺序抽取。"""
    rows: list[dict[str, Any]] = []
    extractors = (
        ("name", _extract_first(_NAME_PATTERNS, text)),
        ("location", _extract_first(_LOCATION_PATTERNS, text)),
        ("birthday", _extract_first(_BIRTHDAY_PATTERNS, text)),
        ("age", _extract_age(text)),
        ("language", _extract_language(text)),
    )
    for field_path, value in extractors:
        if not value:
            continue
        rows.append(
            _candidate(
                operation="set",
                section="basic",
                field_path=field_path,
                value=value,
                confidence=confidence,
                evidence_memory_id=evidence_memory_id,
            )
        )
    return rows


def _has_negative_signal(text: str) -> bool:
    """是否包含任一偏好否定 token（按固定 token 表判断，不做语义推断）。"""
    return any(token in text for token in _NEGATIVE_TOKENS)


def _extract_negated_value(text: str) -> str:
    """从「不再喜欢X……」里尽力还原此前喜欢过的 X，用于 likes.remove。"""
    index = text.find(_NEGATE_ALL_TOKEN)
    if index < 0:
        return ""
    tail = text[index + len(_NEGATE_ALL_TOKEN) :]
    tail = _CLAUSE_END_RE.split(tail, maxsplit=1)[0]
    tail = tail.strip().rstrip(_TRAILING_PARTICLES)
    return normalize_profile_value(tail)


def _extract_first(patterns: tuple[re.Pattern[str], ...], text: str) -> str:
    """按模式顺序返回第一个归一后非空的捕获组；全不匹配返回空串。"""
    for pattern in patterns:
        match = pattern.search(text)
        if match is None:
            continue
        value = normalize_profile_value(match.group(1))
        if value:
            return value
    return ""


def _extract_age(text: str) -> str:
    """抽取「我今年N岁」中的数字年龄；仅接受 1–3 位阿拉伯数字。"""
    match = _AGE_PATTERN.search(text)
    if match is None:
        return ""
    return match.group(1)


def _extract_language(text: str) -> str:
    """抽取「我说中文/英文/日语」；多种语言按出现顺序用「、」连接。"""
    index = text.find(_LANGUAGE_PREFIX)
    if index < 0:
        return ""
    tail = text[index + len(_LANGUAGE_PREFIX) :]
    hits = [(tail.find(word), word) for word in _LANGUAGE_WORDS]
    hits = [hit for hit in hits if hit[0] >= 0]
    hits.sort()
    return _LIST_SEP.join(word for _, word in hits)


def _candidate(
    *,
    operation: str,
    section: str,
    field_path: str,
    value: str,
    confidence: float,
    evidence_memory_id: int,
) -> dict[str, Any]:
    """构造固定 7 键的候选 dict，键顺序与接口契约一致。"""
    pending_reason = (
        PENDING_LOW_CONFIDENCE if confidence < _CONFIDENCE_THRESHOLD else ""
    )
    return {
        "operation": operation,
        "section": section,
        "field_path": field_path,
        "value": value,
        "confidence": confidence,
        "evidence_memory_id": evidence_memory_id,
        "pending_reason": pending_reason,
    }


def _clamp_confidence(value: Any) -> float:
    """把置信度钳制到 0–1；无法解析或 NaN 时回退默认值 0.5。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_CONFIDENCE
    if parsed != parsed:  # NaN 自身不相等
        return _DEFAULT_CONFIDENCE
    return max(0.0, min(1.0, parsed))


def _as_item_list(value: Any) -> list[str]:
    """把已有字段值归一成去重保序的 list[str]（标量视为单元素列表）。"""
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            text = normalize_profile_value(item)
            if text and text not in items:
                items.append(text)
        return items
    if value is None:
        return []
    text = normalize_profile_value(value)
    return [text] if text else []


def _append_item(items: list[str], value: str) -> list[str]:
    """列表追加并去重（保留原顺序）；空值不追加。"""
    result = list(items)
    if value and value not in result:
        result.append(value)
    return result


def _remove_item(items: list[str], value: str) -> list[str]:
    """按值移除列表元素（移除全部同值项）；空值不改变列表。"""
    if not value:
        return list(items)
    return [item for item in items if item != value]


def _format_compact_value(value: Any) -> str:
    """把字段值渲染成紧凑文本：列表用「、」连接并去重，空值返回空串。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts: list[str] = []
        for item in value:
            text = normalize_profile_value(item)
            if text and text not in parts:
                parts.append(text)
        return _LIST_SEP.join(parts)
    return normalize_profile_value(value)


def _dump_json(value: Any) -> str:
    """序列化变更值：``ensure_ascii=False`` 保留中文，键排序保证确定性。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
