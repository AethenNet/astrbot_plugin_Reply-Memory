"""召回触发策略（r5 PR-05，纯函数）。

旧行为只有规则命中（疑问 + 人称/时间，或命中历史实体）才发起向量召回，
「上次说的那个方案还记得吗」之外的短句/追问容易漏。本模块把两个决策抽成
可单测的纯函数：

* :func:`should_query_vector`：词法通道跑完后，是否需要（或需要保留）向量
  通道。``adaptive`` 模式下规则未命中且词法为空时补一次向量，减少漏召回；
  ``rules_only`` 保持旧行为。阈值不再一刀切：规则命中且词法覆盖已经很强时
  仍然省掉向量调用（旧优化），其余交给整轮 deadline 兜底。
* :func:`expand_query`：短句或含代词的查询用最近一小段对话补全，再把展开后
  的文本用于词法/向量检索。总长受配置约束（默认 120 字，上限 300），避免
  把整段上下文塞进 embedding。

本模块不依赖插件运行态，只依赖标准库与历史行解析，便于单测与复用。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .constants import RECALL_PRONOUNS
from .history_format import parse_line

# 低于这个长度（去空白后）视为短句：单独一句「那个呢」几乎不可能命中词法。
SHORT_TEXT_CHARS = 8
# 规则命中时，词法首条覆盖达到该比例就不再调用向量（沿用旧优化）。
STRONG_LEXICAL_COVERAGE = 0.34
# 动态相似度阈值下限（与 PR-05 施工卡一致）：>max(0.45, top1-0.12) 保留。
DYNAMIC_SIMILARITY_FLOOR = 0.45
DYNAMIC_SIMILARITY_DELTA = 0.12
# 上下文扩展最多取几条最近消息（群聊 1 条用户 + 1 条回复；私聊同量级）。
MAX_CONTEXT_LINES = 2
# 指代/追问词：短句里有它们时几乎必须靠上下文补全。
EXTRA_PRONOUNS = (
    "这个",
    "那个",
    "这些",
    "那些",
    "这件",
    "那件",
    "刚才",
    "上面",
    "前面",
    "之前说",
    "你说的",
    "它",
    "他们",
    "她们",
)


def has_pronoun(text: Any) -> bool:
    """判断文本是否含人称/指代，供上下文扩展与向量触发使用。"""
    value = str(text or "")
    if not value:
        return False
    return any(word in value for word in RECALL_PRONOUNS) or any(
        word in value for word in EXTRA_PRONOUNS
    )


def _compact_len(text: str) -> int:
    """去掉空白后的字符数：中文聊天里空格不应让短句变「长句」。"""
    return len("".join(str(text or "").split()))


def should_trigger_recall(
    *,
    mode: str,
    has_text: bool,
    rules_hit: bool = False,
    lexical_probe_hit: bool = False,
    entity_probe_hit: bool = False,
) -> bool:
    """判断本轮是否值得进入完整召回（r44，多模式触发）。

    * ``always``：只要请求里有可用用户内容就召回（默认），
      成本由调用方的预算/缓存/deadline 控制；
    * ``hybrid``：规则、词法探针、实体探针任一命中才召回；
    * ``rules``：沿用旧行为（规则未命中时仍交给自适应词法/向量策略，
      本函数只负责 always/hybrid 的提前放行判断）。

    纯函数，无副作用；非法模式按 ``always`` 处理，避免配置写坏后静默丢失召回。
    """
    if not has_text:
        return False
    normalized = str(mode or "always").strip().lower()
    if normalized not in {"always", "hybrid", "rules"}:
        normalized = "always"
    if normalized == "always":
        return True
    if normalized == "hybrid":
        return bool(rules_hit or lexical_probe_hit or entity_probe_hit)
    return True


def should_query_vector(
    *,
    rules_hit: bool,
    lexical_count: int,
    lexical_top: float,
    text_len: int,
    has_pronoun: bool,
    mode: str = "adaptive",
) -> bool:
    """判断本轮是否需要向量通道。

    Args:
        rules_hit: 规则触发（``_should_recall``）是否命中。
        lexical_count: 词法通道返回的候选条数。
        lexical_top: 词法首条对查询的覆盖度（0~1）。
        text_len: 原始查询去掉空白后的字符数。
        has_pronoun: 查询是否含人称/指代。
        mode: ``adaptive``（默认）或 ``rules_only``（一键回退旧行为）。

    Returns:
        是否需要（或需要保留）向量召回。纯函数，无副作用。
    """
    normalized = str(mode or "adaptive").strip().lower()
    try:
        count = int(lexical_count)
    except (TypeError, ValueError):
        count = 0
    try:
        top = float(lexical_top or 0.0)
    except (TypeError, ValueError):
        top = 0.0
    try:
        length = int(text_len)
    except (TypeError, ValueError):
        length = 0
    rules_hit = bool(rules_hit)

    if rules_hit:
        # 规则命中：词法已经能覆盖查询时省掉向量（旧行为，保留以控成本）。
        return not (count > 0 and top >= STRONG_LEXICAL_COVERAGE)
    if normalized == "rules_only":
        return False
    # adaptive：规则没命中时，只有词法完全空才补向量；至少 2 个字避免
    # 单字/表情消息每轮都触发 embedding。含代词/短句本身不提高成本，只
    # 影响 expand_query 是否补上下文。
    if count > 0:
        return False
    return length >= 2


def dynamic_similarity_threshold(*, top_similarity: float) -> float:
    """计算动态相似度保留阈值：``max(0.45, top1-0.12)``。

    调用方的保留条件是「coverage>0 **或** sim>=min_similarity **或**
    sim>=本函数返回值」，因此本函数只给出动态分支自己的阈值，不与配置的
    固定阈值取小：两条 OR 分支天然取更宽松的那一边。
    """
    try:
        top = float(top_similarity or 0.0)
    except (TypeError, ValueError):
        top = 0.0
    return max(DYNAMIC_SIMILARITY_FLOOR, top - DYNAMIC_SIMILARITY_DELTA)


def _line_body(line: Any) -> str:
    """从一条历史行里取正文；解析失败返回空串。"""
    parsed = parse_line(line)
    if parsed is None:
        return ""
    return str(getattr(parsed, "body", "") or "").strip()


def expand_query(
    text: Any,
    recent_lines: Iterable[Any] | None = None,
    max_chars: int = 120,
) -> str:
    """短句/含代词查询用最近对话补全，返回用于检索的查询文本。

    只在「去空白后 ≤8 字」或「含人称/指代」时扩展；上下文取最近
    :data:`MAX_CONTEXT_LINES` 条有效历史行正文，按时间顺序拼在原文后面，
    总长不超过 ``max_chars``（0 表示不扩展，上限 300）。没有可用上下文时
    原样返回查询，保证行为可预期。
    """
    clean = str(text or "").strip()
    if not clean:
        return ""
    try:
        limit = max(0, min(300, int(max_chars)))
    except (TypeError, ValueError):
        limit = 120
    if limit <= 0:
        return clean
    by_pronoun = has_pronoun(clean)
    if _compact_len(clean) > SHORT_TEXT_CHARS and not by_pronoun:
        return clean
    bodies: list[str] = []
    for line in reversed(list(recent_lines or [])[-20:]):
        body = _line_body(line)
        if not body or body == clean:
            continue
        bodies.append(body)
        if len(bodies) >= MAX_CONTEXT_LINES:
            break
    if not bodies:
        return clean
    context = " ".join(reversed(bodies)).strip()
    room = limit - len(clean) - 1
    if room <= 0 or not context:
        return clean
    return f"{clean} {context[:room]}".strip()


__all__ = [
    "DYNAMIC_SIMILARITY_DELTA",
    "DYNAMIC_SIMILARITY_FLOOR",
    "MAX_CONTEXT_LINES",
    "SHORT_TEXT_CHARS",
    "STRONG_LEXICAL_COVERAGE",
    "dynamic_similarity_threshold",
    "expand_query",
    "has_pronoun",
    "should_query_vector",
]
