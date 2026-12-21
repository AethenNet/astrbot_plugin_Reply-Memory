"""召回追踪（r5 PR-02）。

自动召回需要可解释：每次召回在进程内环形缓冲里留下一条轻量轨迹，记录查询
哈希、分路候选计数、重排 top、过滤原因、最终选中的记忆 ID、注入字数与耗时，
供控制台「召回调试台」查看最近 N 次召回。轨迹**只存查询哈希，不存查询原文**，
避免把用户聊天内容长期留在内存里。

本模块只依赖标准库，便于单测；缓冲对召回路径只做一次 append，不做 IO。
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

# 环形缓冲允许的配置范围（与 _conf_schema.json 的 memory_trace_records 一致）。
MAX_TRACE_RECORDS = 200
DEFAULT_TRACE_RECORDS = 50
# 查询哈希取 SHA-1 前 16 位十六进制：足够区分同一会话内的不同查询，
# 又不会因为原文过短而被反推（不存原文的前提下只用于对照）。
_QUERY_HASH_CHARS = 16


def query_hash(text: Any) -> str:
    """生成查询文本的短哈希（只用于轨迹对照，不保留原文）。"""
    raw = str(text or "")
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:_QUERY_HASH_CHARS]


@dataclass(frozen=True)
class RecallTrace:
    """一次自动召回的轨迹快照（不可变，写入后不再修改）。"""

    ts: float
    origin: str
    query_hash: str
    rules_hit: bool = False
    lexical_count: int = 0
    lexical_top: float = 0.0
    vector_count: int = 0
    vector_top: float = 0.0
    fused_count: int = 0
    rerank_top: float = 0.0
    filter_reasons: dict[str, int] = field(default_factory=dict)
    selected_ids: tuple[int, ...] = ()
    inject_chars: int = 0
    elapsed_ms: int = 0
    degraded: bool = False
    cache_hit: bool = False
    mode: str = "adaptive"
    # v1.1.0 r8 C6：Atom 影子召回（只记录，不参与注入）
    atom_shadow_enabled: bool = False
    atom_shadow_skipped: bool = False
    atom_candidates: int = 0
    atom_top: float = 0.0
    atom_selected_ids: tuple[int, ...] = ()
    atom_overlap: float = 0.0
    atom_shadow_degraded: bool = False
    # r9：Profile 注入 / 图谱影子
    profile_injected: bool = False
    profile_fields: int = 0
    graph_shadow_enabled: bool = False
    graph_candidates: int = 0
    graph_selected_ids: tuple[int, ...] = ()
    graph_overlap: float = 0.0
    graph_shadow_degraded: bool = False

    def to_dict(self) -> dict[str, Any]:
        """序列化成控制台可直接渲染的纯 JSON 结构。"""
        return {
            "ts": round(float(self.ts), 3),
            "origin": str(self.origin or ""),
            "query_hash": str(self.query_hash or ""),
            "rules_hit": bool(self.rules_hit),
            "lexical_count": int(self.lexical_count),
            "lexical_top": round(float(self.lexical_top), 4),
            "vector_count": int(self.vector_count),
            "vector_top": round(float(self.vector_top), 4),
            "fused_count": int(self.fused_count),
            "rerank_top": round(float(self.rerank_top), 4),
            "filter_reasons": {
                str(key): int(value)
                for key, value in (self.filter_reasons or {}).items()
            },
            "selected_ids": [int(item) for item in self.selected_ids],
            "inject_chars": int(self.inject_chars),
            "elapsed_ms": int(self.elapsed_ms),
            "degraded": bool(self.degraded),
            "cache_hit": bool(self.cache_hit),
            "mode": str(self.mode or "adaptive"),
            "atom_shadow_enabled": bool(self.atom_shadow_enabled),
            "atom_shadow_skipped": bool(self.atom_shadow_skipped),
            "atom_candidates": int(self.atom_candidates),
            "atom_top": round(float(self.atom_top), 4),
            "atom_selected_ids": [
                int(item) for item in self.atom_selected_ids
            ],
            "atom_overlap": round(float(self.atom_overlap), 4),
            "atom_shadow_degraded": bool(self.atom_shadow_degraded),
            "profile_injected": bool(self.profile_injected),
            "profile_fields": int(self.profile_fields),
            "graph_shadow_enabled": bool(self.graph_shadow_enabled),
            "graph_candidates": int(self.graph_candidates),
            "graph_selected_ids": [int(item) for item in self.graph_selected_ids],
            "graph_overlap": round(float(self.graph_overlap), 4),
            "graph_shadow_degraded": bool(self.graph_shadow_degraded),
        }


class RecallTraceBuffer:
    """进程内环形缓冲：保存最近 N 次召回轨迹。

    Args:
        maxlen: 最大保留条数，超出后淘汰最旧记录；0 表示不记录。
            配置范围收敛到 ``0..MAX_TRACE_RECORDS``。

    线程安全：召回在事件循环里 append，控制台读取可能发生在同进程的其它
    执行上下文，因此用一把轻量锁保护 deque 的替换与读取；锁内只做 O(n) 的
    拷贝，不调用任何外部逻辑。
    """

    def __init__(self, maxlen: int = DEFAULT_TRACE_RECORDS) -> None:
        self._lock = threading.Lock()
        self._limit = self._normalize_limit(maxlen)
        self._records: deque[RecallTrace] = deque(maxlen=self._limit or 1)
        self._total = 0

    @staticmethod
    def _normalize_limit(value: Any) -> int:
        """把配置/入参收敛到合法条数；非法值回退默认。"""
        try:
            limit = int(value)
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_TRACE_RECORDS
        return max(0, min(MAX_TRACE_RECORDS, limit))

    @property
    def limit(self) -> int:
        """当前保留上限（0 表示停用记录）。"""
        with self._lock:
            return self._limit

    @property
    def total(self) -> int:
        """进程启动以来写过的轨迹总数（含已被淘汰的）。"""
        with self._lock:
            return self._total

    def set_limit(self, maxlen: Any) -> None:
        """更新保留上限；缩小时裁剪最旧记录，保留最近的部分。"""
        limit = self._normalize_limit(maxlen)
        with self._lock:
            if limit == self._limit:
                return
            keep = list(self._records)[-limit:] if limit > 0 else []
            self._limit = limit
            # deque 的 maxlen 创建后不可变，这里整体替换。
            self._records = deque(keep, maxlen=limit or 1)

    def record(self, trace: RecallTrace) -> None:
        """追加一条轨迹；上限为 0 时静默丢弃。"""
        with self._lock:
            if self._limit <= 0:
                return
            self._records.append(trace)
            self._total += 1

    def recent(self, limit: int | None = None) -> list[dict[str, Any]]:
        """按「最新在前」返回最近若干条轨迹的 JSON 结构。"""
        with self._lock:
            limit_value = self._limit if limit is None else self._normalize_limit(limit)
            records = list(self._records)
        if limit_value > 0:
            records = records[-limit_value:]
        return [item.to_dict() for item in reversed(records)]

    def clear(self) -> None:
        """清空轨迹（保留总数与上限）。"""
        with self._lock:
            self._records.clear()


def now_ts() -> float:
    """轨迹时间戳；单独成函数便于测试注入。"""
    return time.time()


__all__ = [
    "DEFAULT_TRACE_RECORDS",
    "MAX_TRACE_RECORDS",
    "RecallTrace",
    "RecallTraceBuffer",
    "now_ts",
    "query_hash",
]
