"""访问计数的批量缓冲。

召回命中后需要更新 ``last_access`` / ``access_count``，但一次请求里可能命中
十几条记忆，逐次写库会把请求路径拖长。本模块只在内存里累积命中的记忆 ID，
由后台任务（``main.py`` 的 3 秒窗口）调用 :meth:`AccessBuffer.flush` 合并成
一次 ``bump_access``；``aclose`` 负责最后一次落库。

r5 PR-01：访问强化语义区分两种命中——模型主动阅读（工具）累计
``access_count``；被动自动注入只刷新 ``last_access``，不再自我强化。缓冲因此
同时维护「计数集合」与「仅触达集合」，flush 时一次数据库连接内分两条
UPDATE 执行，请求路径仍然零 IO。

r6（审查 P1）：两类 UPDATE 改由存储层 ``apply_access_batch`` 在同一个
SQLite 事务内完成，任一步失败整体回滚；失败重试不会重复累加计数。

设计取舍：不做定时器、不持有任务、不依赖 AstrBot；定时与生命周期由调用方
管理，便于测试与在插件卸载时确定性地收尾。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from astrbot.api import logger


class AccessBuffer:
    """把短时间内的多次访问计数合并成一次数据库写入。

    Args:
        store: 提供同步 ``bump_access(memory_ids, counts=None, count=True)``
            的存储对象（通常是 :class:`MemoryStore`）。
        max_pending: 缓冲内最多保留的记忆 ID 数；超出后丢弃新的 ID，保证
            长时间不 flush 时内存仍有上限。
    """

    def __init__(self, store: Any, *, max_pending: int = 4096) -> None:
        self._store = store
        self._max_pending = max(1, int(max_pending))
        # 计数命中：memory_id -> 本次窗口内的累计次数。
        self._pending: dict[int, int] = {}
        # 仅更新 last_access 的命中（r5 PR-01：被动注入不计数）。
        self._pending_touch: set[int] = set()
        self._closed = False
        # r6（审查 P1）：失败重试次数与因容量上限丢弃的 ID 数，供告警观测。
        self._retry_count = 0
        self._dropped_total = 0

    def _size(self) -> int:
        """当前缓冲内的 ID 总数（计数集合 + 仅触达集合）。"""
        return len(self._pending) + len(self._pending_touch)

    def add(self, memory_ids: Sequence[int], *, count: bool = True) -> None:
        """累积记忆 ID（去重、忽略非正数），不阻塞、不写库。

        Args:
            memory_ids: 命中的记忆 ID 序列。
            count: True 表示计入访问次数（模型主动阅读）；False 表示只更新
                最近访问时间（被动自动注入，r5 PR-01）。
        """
        if self._closed or not getattr(self._store, "store_compatible", True):
            return
        for raw in memory_ids or ():
            try:
                memory_id = int(raw)
            except (TypeError, ValueError):
                continue
            if memory_id <= 0:
                continue
            if count:
                if self._pending_touch and memory_id in self._pending_touch:
                    # 同一窗口内先「仅触达」后「计数」：升级为计数即可。
                    self._pending_touch.discard(memory_id)
                if memory_id not in self._pending and self._size() >= self._max_pending:
                    # 缓冲区满：宁可少记一次访问，也不无限吃内存（丢弃可观测）。
                    self._dropped_total += 1
                    continue
                self._pending[memory_id] = self._pending.get(memory_id, 0) + 1
            else:
                if memory_id in self._pending:
                    # 已按计数命中，计数版 UPDATE 同样刷新 last_access。
                    continue
                if (
                    memory_id not in self._pending_touch
                    and self._size() >= self._max_pending
                ):
                    self._dropped_total += 1
                    continue
                self._pending_touch.add(memory_id)

    def _flush_sync(self, pending: dict[int, int], touch_ids: list[int]) -> None:
        """在同一事务里执行两类 UPDATE；由 :meth:`flush` 放进线程池调用。

        r6（审查 P1）：优先调用存储层的 :meth:`apply_access_batch`，计数与
        触达更新共享一个 SQLite 事务，失败整体回滚，重试不会重复计数。
        ``bump_access`` 两次独立调用的分支只用于兼容旧存储/测试桩。
        """
        apply_batch = getattr(self._store, "apply_access_batch", None)
        if callable(apply_batch):
            apply_batch(dict(pending), touch_ids)
            return
        # 兼容路径：两次调用不是原子操作，第一条成功、第二条失败时整批重试
        # 可能重复累加；MemoryStore 已实现 apply_access_batch，此分支仅测试桩
        # 或第三方存储会走到。
        if pending:
            self._store.bump_access(
                sorted(pending), counts=dict(pending)
            )
        if touch_ids:
            self._store.bump_access(touch_ids, count=False)

    async def flush(self) -> int:
        """把缓冲的 ID 排序后一次性写库，返回成功写入的条数。

        写入在 ``asyncio.to_thread`` 中执行，不阻塞事件循环。F53：先取快照、
        写库成功后再清空缓冲；写库失败时把这批 ID 并回缓冲（受 ``max_pending``
        约束），避免「先 clear 再写库」失败后整批访问计数永久丢失。失败仍按
        旧契约返回 0，由调用方按需重试（``aclose`` 会再 flush 一次）。
        """
        pending = dict(self._pending)
        touch_ids = sorted(self._pending_touch - set(pending))
        if not pending and not touch_ids:
            return 0
        if not getattr(self._store, "store_compatible", True):
            self._pending.clear()
            self._pending_touch.clear()
            return 0
        # 先摘掉快照；flush 期间 add() 进来的新 ID 不会被这次写入影响。
        self._pending = {}
        self._pending_touch = set()
        try:
            await asyncio.to_thread(self._flush_sync, pending, touch_ids)
        except Exception as exc:
            # 把这批 ID 并回缓冲重试；仍受 max_pending 上限约束，避免无限吃内存。
            # 本次因容量不足被丢弃的 ID 计入 _dropped_total，随告警一起输出。
            self._retry_count += 1
            dropped = 0
            for memory_id, count in pending.items():
                if memory_id not in self._pending and self._size() >= self._max_pending:
                    dropped += 1
                    continue
                self._pending[memory_id] = self._pending.get(memory_id, 0) + count
            for memory_id in touch_ids:
                if memory_id in self._pending:
                    continue
                if (
                    memory_id not in self._pending_touch
                    and self._size() >= self._max_pending
                ):
                    dropped += 1
                    continue
                self._pending_touch.add(memory_id)
            self._dropped_total += dropped
            logger.warning(
                "[ActiveReply] 访问计数批量写入失败，已并回缓冲待重试"
                " | 计数ID=%s 触达ID=%s 重试次数=%s 本次丢弃=%s 累计丢弃=%s 原因=%s",
                len(pending),
                len(touch_ids),
                self._retry_count,
                dropped,
                self._dropped_total,
                exc,
            )
            return 0
        return sum(pending.values()) + len(touch_ids)

    async def aclose(self) -> None:
        """停止接收新 ID 并做最后一次 flush（幂等，可重复调用）。"""
        self._closed = True
        await self.flush()


__all__ = ["AccessBuffer"]
