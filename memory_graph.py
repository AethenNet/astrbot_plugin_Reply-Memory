"""Atom/实体关系边与查询实体候选的纯规则模块（v1.1.0 r9 图谱前置层）。

本模块只做无 IO 的确定性转换：把 Atom 类型与实体载荷投影成
``memory_graph_edges`` 行所需的数据，并给出查询侧的实体候选抽取规则
（供图谱 shadow 召回匹配 canonical_name）。不依赖 AstrBot、数据库或网络。

Graph 是派生索引而非事实源：边可以由 Atom/Entity 全量重建，不存在唯一图
状态（规格书 §11.3）。本模块不做图遍历、不读库，也不决定召回融合权重。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from .memory_entity import normalize_entity_name

# 受控关系枚举：与规格书 §11.2 对齐；mentioned_in 为记忆级引用关系预留。
GRAPH_RELATIONS = ("about", "involves", "prefers", "happened_at", "mentioned_in")

# Atom 类型 → 关系：factual/unknown 统一归 about，planned 先按 about 记录。
_ATOM_TYPE_TO_RELATION = {
    "factual": "about",
    "preference": "prefers",
    "planned": "about",
    "episodic": "happened_at",
    "relational": "involves",
    "unknown": "about",
}
_DEFAULT_RELATION = "about"
_PARTICIPANT_RELATION = "involves"
_PARTICIPANT_CONFIDENCE = 1.0
_DEFAULT_CONFIDENCE = 0.5

# 查询实体抽取：只取中文/英文连续片段，长度 2-32，避免把整句当候选。
_QUERY_CHARS_MAX = 256
_CANDIDATE_MIN_CHARS = 2
_CANDIDATE_MAX_CHARS = 32
_QUERY_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]*|[\u4e00-\u9fff]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

# 中文停用词：人称/疑问词/助词/连接词/常见谓词。按最长优先切分，避免
# 「为什么」被拆成「为」「什么」后残留噪声；分词后长度不足 2 的片段丢弃。
_CJK_STOPWORDS = (
    # 人称与指代
    "我",
    "你",
    "他",
    "她",
    "它",
    "您",
    "我们",
    "你们",
    "他们",
    "她们",
    "咱们",
    # 疑问与请求
    "请",
    "请问",
    "麻烦",
    "帮我",
    "给我",
    "告诉",
    "说说",
    "讲讲",
    "知道",
    "记得",
    "认识",
    "关于",
    "什么",
    "哪些",
    "哪个",
    "哪里",
    "哪儿",
    "谁",
    "怎么",
    "怎样",
    "怎么样",
    "如何",
    "为何",
    "为什么",
    "多少",
    "几个",
    "是否",
    "是不是",
    "有没有",
    "能不能",
    "可不可以",
    "可以",
    "能否",
    "还有",
    "以及",
    # 助词、连接与语气
    "的",
    "了",
    "吗",
    "呢",
    "吧",
    "啊",
    "呀",
    "哦",
    "嗯",
    "是",
    "在",
    "有",
    "这",
    "那",
    "这个",
    "那个",
    "这些",
    "那些",
    "一个",
    "和",
    "与",
    "跟",
    "然后",
    "而且",
    "但是",
    "因为",
    "所以",
    "就是",
    "还是",
    "或者",
    "并且",
    "最近",
    "现在",
    "之前",
    "以后",
    "刚才",
    "上次",
    "一下",
    # 常见谓词：避免把「白饭喜欢」这类短语当成实体。
    # 单字谓词不进停用词表——「成都/太原/大学/同仁堂」等实体名会被误切。
    "喜欢",
    "讨厌",
    "不爱",
    "想",
    "要",
    "会",
    "能",
    "去",
    "来",
    "说",
    "看",
    "听",
    "吃",
    "喝",
    "买",
    "卖",
    "做",
    "用",
    "叫",
    "住",
    "玩",
    "打",
    "问",
    "聊",
    "觉得",
    "认为",
    "忘记",
)
_CJK_STOPWORD_SET = frozenset(_CJK_STOPWORDS)
_CJK_STOPWORD_RE = re.compile(
    "|".join(
        re.escape(word)
        for word in sorted(_CJK_STOPWORD_SET, key=lambda item: (-len(item), item))
    )
)

# 英文停用词：疑问词/代词/介词/请求谓词；实体候选只保留信息词。
_EN_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "am",
        "be",
        "been",
        "being",
        "do",
        "does",
        "did",
        "you",
        "your",
        "yours",
        "i",
        "me",
        "my",
        "mine",
        "we",
        "us",
        "our",
        "he",
        "him",
        "his",
        "she",
        "her",
        "hers",
        "it",
        "its",
        "they",
        "them",
        "their",
        "what",
        "who",
        "whom",
        "whose",
        "which",
        "when",
        "where",
        "why",
        "how",
        "about",
        "and",
        "or",
        "but",
        "if",
        "then",
        "than",
        "so",
        "to",
        "of",
        "in",
        "on",
        "at",
        "for",
        "with",
        "from",
        "by",
        "as",
        "this",
        "that",
        "these",
        "those",
        "there",
        "here",
        "can",
        "could",
        "would",
        "should",
        "will",
        "shall",
        "may",
        "might",
        "must",
        "please",
        "tell",
        "know",
        "remember",
        "recall",
        "like",
        "likes",
        "liked",
        "love",
        "hate",
        "prefer",
        "prefers",
        "favorite",
        "favourite",
        "any",
        "some",
        "all",
        "not",
        "no",
        "yes",
        "just",
        "also",
        "very",
        "really",
        "recent",
        "recently",
        "now",
    }
)


def build_graph_edge_payloads(
    *,
    atom_id: int,
    memory_id: int,
    scope_id: str,
    atom_type: str,
    entity_payloads: Any,
    participants: Any = None,
) -> list[dict[str, Any]]:
    """为一条 Atom 生成图谱边载荷（按 (relation, target_id) 去重）。

    主边：Atom 的所有实体按 ``atom_type`` 映射到受控关系。参与者额外生成
    ``involves`` 边（若同 (involves, target_id) 已存在则跳过），置信度沿用
    实体载荷；原始 participant 条目的稳定身份按 1.0 计。

    ``memory_id`` 由存储层用于审计/重建定位，不写进边载荷；每条边固定九个
    键，其中 ``source_atom_id`` 保留整数、``source_id`` 用字符串形式。
    """
    relation = _relation_for_atom_type(atom_type)
    edges: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for payload in _as_items(entity_payloads):
        if not isinstance(payload, dict):
            continue
        target_id = normalize_entity_name(
            payload.get("canonical_name") or payload.get("name")
        )
        if not target_id:
            continue
        key = (relation, target_id)
        if key in seen:
            continue
        seen.add(key)
        edges.append(
            _make_edge(
                scope_id=scope_id,
                atom_id=atom_id,
                relation=relation,
                target_id=target_id,
                confidence=_clamp_confidence(
                    payload.get("confidence"), _DEFAULT_CONFIDENCE
                ),
            )
        )

    for target_id, confidence in _participant_targets(participants):
        key = (_PARTICIPANT_RELATION, target_id)
        if key in seen:
            continue
        seen.add(key)
        edges.append(
            _make_edge(
                scope_id=scope_id,
                atom_id=atom_id,
                relation=_PARTICIPANT_RELATION,
                target_id=target_id,
                confidence=confidence,
            )
        )
    return edges


def build_query_entity_candidates(
    query: Any, *, max_items: int = 8
) -> list[str]:
    """从查询文本抽取可能的实体名，供图谱 shadow 召回匹配 canonical_name。

    规则化、确定性、不调 LLM：按中文/英文连续片段切分，用停用词表去掉
    疑问词、人称与常见谓词，保留 2-32 字的片段，按首次出现去重，最多
    ``max_items`` 条。返回值已归一（NFKC + 小写），与
    ``memory_entity.normalize_entity_name`` 的 canonical 形式一致。
    """
    limit = int(max_items)
    if limit <= 0:
        return []
    text = unicodedata.normalize("NFKC", str(query or "")).strip()[:_QUERY_CHARS_MAX]
    if not text:
        return []

    candidates: list[str] = []
    seen: set[str] = set()
    for match in _QUERY_RUN_RE.finditer(text):
        for token in _split_run(match.group(0)):
            candidate = _clean_candidate(token)
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            candidates.append(candidate)
            if len(candidates) >= limit:
                return candidates
    return candidates


def _relation_for_atom_type(atom_type: Any) -> str:
    """把 atom_type 映射为受控关系；未知类型保守归 about。"""
    value = str(atom_type or "").strip().lower()
    return _ATOM_TYPE_TO_RELATION.get(value, _DEFAULT_RELATION)


def _make_edge(
    *,
    scope_id: Any,
    atom_id: Any,
    relation: str,
    target_id: str,
    confidence: float,
) -> dict[str, Any]:
    """构造一条图谱边载荷（键顺序与存储层列顺序一致）。"""
    return {
        "scope_id": str(scope_id or ""),
        "source_type": "atom",
        "source_id": str(atom_id),
        "relation": relation,
        "target_type": "entity",
        "target_id": target_id,
        "source_atom_id": atom_id,
        "confidence": confidence,
        "status": "active",
    }


def _participant_targets(participants: Any) -> list[tuple[str, float]]:
    """把参与者来源解析成 (canonical_name, 置信度) 序列。

    兼容两种真实来源：原始 ``participant_identities`` dict（取 display_name
    等显示名，置信度 1.0）与实体载荷 dict（直接取 canonical_name/confidence）。
    """
    targets: list[tuple[str, float]] = []
    for item in _as_items(participants):
        payload_style = isinstance(item, dict) and bool(
            normalize_entity_name(item.get("canonical_name"))
        )
        if payload_style:
            target_id = normalize_entity_name(item.get("canonical_name"))
            confidence = _clamp_confidence(
                item.get("confidence"), _PARTICIPANT_CONFIDENCE
            )
        else:
            target_id = normalize_entity_name(_participant_display_name(item))
            confidence = _PARTICIPANT_CONFIDENCE
        if target_id:
            targets.append((target_id, confidence))
    return targets


def _participant_display_name(item: Any) -> str:
    """从参与者条目取显示名：dict 按固定键序兜底，字符串直接使用。"""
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


def _split_run(run: str) -> list[str]:
    """把一段连续中文按停用词切开；英文片段原样返回（后续统一过滤）。"""
    if _CJK_RUN_RE.fullmatch(run):
        return _CJK_STOPWORD_RE.split(run)
    return [run]


def _clean_candidate(token: Any) -> str:
    """校验并返回一个候选实体名；不符合长度/停用词规则返回空串。"""
    value = str(token or "").strip()
    if not value:
        return ""
    if _CJK_RUN_RE.fullmatch(value):
        candidate = value
        if candidate in _CJK_STOPWORD_SET:
            return ""
    else:
        candidate = value.strip("._-").lower()
        if candidate in _EN_STOPWORDS:
            return ""
    if not _CANDIDATE_MIN_CHARS <= len(candidate) <= _CANDIDATE_MAX_CHARS:
        return ""
    return candidate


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


def _clamp_confidence(value: Any, default: float) -> float:
    """把置信度钳制到 [0, 1]；无法解析时用默认值。"""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, parsed))
