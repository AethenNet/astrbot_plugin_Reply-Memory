"""记忆 RAG 的 SQLite 存储层。

设计取舍：
* 向量以 JSON 文本落库，检索时在进程内计算余弦相似度；
* 单次检索最多扫描 ``default_scan_limit`` 条最新记录，避免全表读取；
* 角色与记忆是多对多关系，单独建表并开启外键级联删除；
* 所有查询参数化，不拼接外部输入。

数据文件位于 ``data/plugin_data/astrbot_plugin_active_reply/memory_rag.db``。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import weakref
from array import array
from collections.abc import Iterable
from contextlib import closing, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.api import logger

from . import memory_atom, memory_evidence
from .constants import IMPORTANCE_DEFAULT, IMPORTANCE_MAX
from .memory_scope import ScopeFilter, is_private_scope
from .vector_math import cosine_scores

DEFAULT_SCAN_LIMIT = 5000


class MemoryStoreNotReady(RuntimeError):
    """记忆库尚未完成建表/迁移时访问存储抛出的可读错误（C4/B-M6）。"""


def _restrict_permissions(path: Path, mode: int) -> None:
    """POSIX 下收紧敏感数据路径权限；其它平台或失败时静默忽略。"""
    if os.name != "posix":
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:  # pragma: no cover - 平台/权限差异
        logger.debug("[ActiveReply] 收紧记忆库权限失败 | path=%s | %s", path, exc)


class MemoryStoreClosed(RuntimeError):
    """记忆库已关闭后继续访问存储抛出的可读错误（C48/F-B2）。

    插件卸载/重载时 main.py 的 terminate() 会调用 ``MemoryStore.close()``；
    旧实例上残留的调用方随后再访问会抛此异常，而不是静默复用已关闭的
    连接或继续持有旧库句柄。
    """


class _PooledConnection(sqlite3.Connection):
    """可归还给 MemoryStore 连接池的 SQLite 连接（C48/F-B2）。

    ``close()`` 不真正关闭底层句柄，而是把连接交还给所属 ``MemoryStore``
    的线程局部空闲表，供同线程后续操作复用；``MemoryStore.close()`` 负责
    真正关闭全部连接。除 ``close()`` 外与 ``sqlite3.Connection`` 行为一致：
    ``with conn:`` 的提交/回滚语义、``backup``、``row_factory`` 等均保持原生。
    """

    # 连接创建时写入的实例属性；类属性只作为取值兜底，避免旧引用报错。
    _store_ref: Any = None
    _pool_state: int = 0  # 0=空闲可复用，1=已签出，2=已真正关闭
    _pool_owner: int = 0  # 创建线程 ident，连接只在所属线程复用
    _pool_readonly: bool = False

    def close(self) -> None:
        """归还连接给所属 MemoryStore；所属实例已回收时退化为真正关闭。"""
        store = None
        store_ref = self._store_ref
        if store_ref is not None:
            store = store_ref()
        if store is None:
            sqlite3.Connection.close(self)
            return
        store._release_connection(self)


# 相似记忆扫描窗口：沿用历史默认值，避免多候选把每次写入扫描量放大，
# 避免为了「多候选」而把每次写入的扫描量悄悄放大。
_SIMILAR_SCAN_LIMIT = 2000
# 数据版本号：启动时的全表 backfill（作用域归一 + 角色回填）只跑一次，
# 版本一致时直接跳过，避免每次启动都全表扫描。新增迁移时递增。
# v2：清空历史 ``superseded_by``（M-01 取消取代语义后，旧数据不再隐藏）；
# 迁移前会备份 DB，失败时不推进版本、下次启动重试。
_DATA_VERSION = 2
_DATA_VERSION_KEY = "data_version"
# F04：v2 迁移曾把 ``qq:private:u1`` 归一成 ``qq:u1``，把私聊标记永久丢掉。
# 修复后的作用域归一由独立版本号控制：已经跑过旧迁移的 r3.1 库也要再扫一次，
# 但不需要因此递增 ``_DATA_VERSION``（否则会重复执行 superseded 迁移）。
_SCOPE_PRIVATE_VERSION = 1
_SCOPE_PRIVATE_VERSION_KEY = "scope_private_version"

# 存储版本：数据库结构性兼容版本，与 _DATA_VERSION（数据回填版本）分开。
# 每次改变表结构/语义时递增；高于当前插件的数据库只告警并跳过迁移，避免降级写坏。
# v4：新增 Atom/Evidence 数据层（memory_atoms / memory_evidence / memory_atoms_fts）。
# v5：新增 Profile/Entity/Graph 数据层（profiles/history/pending、entities/aliases/atom_entities/graph_edges）。
STORE_VERSION = 5
_STORE_VERSION_KEY = "store_version"
_DAILY_BACKUP_KEEP = 7
# Atom 数据回填版本（M1）：新增一次性回填时递增；游标/统计分开存，支持中断续跑。
_ATOM_BACKFILL_VERSION = 1
_ATOM_BACKFILL_VERSION_KEY = "atom_backfill_version"
_ATOM_BACKFILL_CURSOR_KEY = "atom_backfill_cursor"
_ATOM_BACKFILL_STATS_KEY = "atom_backfill_stats"
_ATOM_BACKFILL_DONE_AT_KEY = "atom_backfill_done_at"
_ATOM_BACKFILL_BATCH = 50
_ATOM_BACKFILL_MAX_BATCHES = 200

# F02：角色 ID 白名单（与计划 §4 的跨文件契约一致），最多保留 32 个。
_ROLE_ID_RE = re.compile(r"^[A-Za-z0-9_.:@\-]{1,64}$")
_MAX_ROLE_IDS = 32

# 内部身份等级与归一表：所有者 > 群主 > 群管 > 群成员，数值越大权限越高。
# 历史/元数据里的中文与别名在这里统一成规范值；宿主用户识别格式所需的
# admin/member 输出由 main._inject_role 单独映射，不经过这张表。
ROLE_RANK = {"member": 0, "group_admin": 1, "group_owner": 2, "owner": 3}
ROLE_ALIASES = {
    "member": "member",
    "群成员": "member",
    "admin": "owner",          # 历史行里的 admin 表示 AstrBot 管理员=所有者
    "administrator": "group_admin",
    "owner": "owner",
    "所有者": "owner",
    "group_owner": "group_owner",
    "群主": "group_owner",
    "group_admin": "group_admin",
    "群管": "group_admin",
    "管理员": "group_admin",
}


def normalize_role(role: object) -> str:
    """把角色文本归一为内部规范值；未知/空值返回空串。"""
    text = str(role or "").strip().lower()
    return ROLE_ALIASES.get(text, "")


def higher_role(*roles: object) -> str:
    """返回多个身份中权限最高的一个；空值/未知值按 member 处理。"""
    best = "member"
    for role in roles:
        normalized = normalize_role(role)
        if normalized and ROLE_RANK[normalized] > ROLE_RANK[best]:
            best = normalized
    return best


# F05：merge 覆盖旧正文前，把旧正文快照写进 extra_metadata，最多保留最近 3 条。
_PREVIOUS_CONTENT_LIMIT = 3
_PREVIOUS_CONTENT_MAX_LEN = 500
_PREVIOUS_EVIDENCE_MAX_LEN = 200



def compute_effective_importance(
    *,
    importance: float,
    confidence: float | None = None,
    created_at: float,
    last_access: float = 0.0,
    access_count: int = 0,
    decay_reset_at: float = 0.0,
    now: float | None = None,
    decay_rate: float = 0.01,
    decay_floor: float = 0.5,
    access_window_days: float = 30.0,
    access_max_count: int = 10,
    protected: float = IMPORTANCE_MAX,
) -> float:
    """计算记忆在查询时刻的「有效重要性」（r3.3，不写库）。

    以近似公式做时间演化：从 ``decay_reset_at``（恢复归档时
    重置）或 ``created_at`` 起按指数衰减；近期被访问过、访问次数多的记忆衰减
    更慢（访问越多越「抗遗忘」）。结果夹在 ``[decay_floor, 10.0]`` 之间；
    ``importance >= protected`` 的记忆视为受保护，直接返回原值。

    Args:
        importance: 写入时记录的原始重要性。
        confidence: 兼容参数，当前公式不参与计算（保留给调用方对齐口径）。
        created_at: 记忆创建时间（Unix 秒）。
        last_access: 最近一次被召回的时间；0 表示从未访问。
        access_count: 累计访问次数。
        decay_reset_at: 衰减基准重置时间；非 0 时优先于 ``created_at``。
        now: 计算时刻，默认当前时间。
        decay_rate: 每天的重要性衰减率。
        decay_floor: 有效重要性下限。
        access_window_days: 判定「近期访问」的窗口天数。
        access_max_count: 访问次数的饱和上限。
        protected: 受保护阈值，达到或超过时不再衰减。
    """
    del confidence  # 保留该参数只为与调用方口径对齐，当前公式不使用。
    try:
        base = float(importance)
    except (TypeError, ValueError):
        base = IMPORTANCE_DEFAULT
    base = max(0.0, min(IMPORTANCE_MAX, base))
    if base >= max(0.0, min(IMPORTANCE_MAX, float(protected))):
        return base
    current = time.time() if now is None else float(now)
    try:
        anchor = float(decay_reset_at or 0.0) or float(created_at or 0.0)
    except (TypeError, ValueError):
        anchor = 0.0
    if anchor <= 0:
        anchor = current
    age_days = max(0.0, (current - anchor) / 86400.0)
    window_sec = max(1.0, float(access_window_days)) * 86400.0
    recent = 1.0 if current - float(last_access or 0.0) <= window_sec else 0.5
    try:
        hits = max(0.0, float(access_count))
        max_hits = max(1.0, float(access_max_count))
        access_factor = min(1.0, hits / max_hits)
    except (TypeError, ValueError):
        access_factor = 0.0
    rate = max(0.0, min(0.999, float(decay_rate)))
    rate *= 1.0 - 0.5 * access_factor * recent
    value = base * (1.0 - rate) ** age_days
    floor = max(0.0, min(IMPORTANCE_MAX, float(decay_floor)))
    return max(floor, min(IMPORTANCE_MAX, value))


class MemoryStore:
    """记忆记录与角色标签的 SQLite 持久化存储。

    记忆正文、时间、作用域、来源元数据和 embedding 存在 ``memories`` 主表，
    每条记忆关联的角色 ID 单独放入 ``memory_roles``。向量按 JSON 保存，
    检索时只扫描满足结构化条件的一段最新记录，再在 Python 中计算余弦相似度；
    该实现不依赖额外向量数据库，但扫描上限意味着语义检索并非全库精确索引。
    """

    def __init__(
        self,
        db_path: Path | str,
        *,
        default_scan_limit: int = DEFAULT_SCAN_LIMIT,
        display_timezone: str = "Asia/Shanghai",
        defer_ready: bool = False,
    ) -> None:
        """初始化 SQLite 记忆存储、展示时区和兼容性迁移。

        Args:
            db_path: SQLite 数据库文件路径。
            default_scan_limit: 语义检索默认扫描的最新记录数上限。
            display_timezone: ISO 时间字段使用的时区名称。
        """
        # 建立数据库目录与 schema，随后将历史群范围格式迁移到规范形式。
        self.db_path = Path(db_path)
        self.default_scan_limit = max(1, int(default_scan_limit))
        self._lock = threading.RLock()
        self._timezone_name = "Asia/Shanghai"
        self._tzinfo: Any = timezone.utc
        # FTS5 可用性在 _init_schema 里探测；不可用时词法通道自动降级为空结果。
        self.fts_enabled = False
        # Atom FTS 可用性同样在 _init_schema 探测；不可用时影子召回跳过 Atom 路线。
        self.atom_fts_enabled = False
        # 词法查询失败只告警一次，避免坏索引/超时把日志刷满（F28）。
        self._lexical_error_logged = False
        # 数据库版本高于插件时置 False：只告警并跳过迁移，避免降级写坏新库。
        self.store_compatible = True
        self.store_version = 0
        # 派生数据开关读取器（r9）：None = 关闭，由插件注入。
        self._atom_gate: Any = None
        self._profile_gate: Any = None
        self._entity_gate: Any = None
        self._ready = False
        self._initializing = False
        # C48/F-B2：线程局部连接复用池。SQLite 连接不能跨线程使用，所以每条
        # 连接只登记在创建线程的空闲表里；_pooled 统一登记全部活跃连接，
        # close() 时集中真正关闭（插件卸载/重载）。
        self._pool_lock = threading.Lock()
        self._pooled: dict[int, _PooledConnection] = {}
        self._tls = threading.local()
        self._closed = False
        self.set_display_timezone(display_timezone)
        # C4/B-M6：插件 __init__ 不再同步跑建表/迁移/备份；由 initialize()
        # 通过 asyncio.to_thread 调 ensure_ready() 完成。测试/直接构造默认立即完成。
        if not defer_ready:
            self._bootstrap()

    # ------------------------------------------------------------------ #
    # 延迟初始化（C4/B-M6）
    # ------------------------------------------------------------------ #
    @property
    def ready(self) -> bool:
        """是否已完成建表、迁移与每日备份。"""
        return bool(self._ready)

    def _bootstrap(self) -> None:
        """完整初始化：版本检查 → 建表 → 每日备份 → 版本迁移 → 回填。"""
        self._initializing = True
        try:
            # 版本检查必须早于任何 DDL/DML：高版本库只允许只读，不能先建表/补列。
            declared_version = self._declared_store_version()
            if declared_version > STORE_VERSION:
                self.store_version = declared_version
                self.store_compatible = False
                logger.error(
                    "[ActiveReply] 记忆库版本高于插件 | db=%s plugin=%s；"
                    "已在建表/迁移前切换只读，请升级插件",
                    declared_version,
                    STORE_VERSION,
                )
                # 只读备份仍然安全且必要；build 只读连接由 _connect 的 query_only 保证。
                self._daily_backup()
                return
            self._init_schema()
            # D6/r74：记忆库与备份含聊天摘录，POSIX 下把库文件收紧到 600。
            _restrict_permissions(self.db_path, 0o600)
            # 先做每日快照，再执行版本检查/迁移；备份失败不阻塞启动。
            self._daily_backup()
            self._ensure_store_version()
            # L-09：只有数据版本落后时才做全表 backfill；正常启动不再扫描整表。
            self.ensure_backfills()
        finally:
            self._initializing = False
            self._ready = True

    def ensure_ready(self) -> None:
        """同步、幂等地完成延迟初始化（C4/B-M6）。

        由插件 initialize() 用 asyncio.to_thread 调用，避免在事件循环线程里
        同步执行重型 SQLite 操作。

        C48/F-B2：如果同一实例先被 terminate() 调用 ``close()``、随后又被
        initialize()（部分宿主重载不重建插件实例），这里负责重建连接池并
        重新校验库版本；数据操作则必须先经过它，直接访问旧实例仍抛
        ``MemoryStoreClosed``，不会静默使用已关闭的连接。
        """
        if self._closed:
            with self._lock:
                if self._closed:
                    self._closed = False
                    self._ready = False
                    self._tls = threading.local()
        if self._ready:
            return
        with self._lock:
            if self._ready:
                return
            self._bootstrap()

    def ensure_daily_backup(self) -> Path | None:
        """当天快照不存在时补齐；供维护循环每小时调用（C4）。"""
        if not self._ready:
            return None
        return self._daily_backup()

    def close(self) -> None:
        """关闭全部池化 SQLite 连接，幂等（C48/F-B2）。

        插件卸载/重载时由 main.py 的 terminate() 在取消后台任务后调用；
        主动关闭可确保旧实例不再持有旧库文件句柄/WAL，避免重载后新旧连接
        叠加。关闭后本实例的任何数据库操作都会抛 ``MemoryStoreClosed``；
        新加载的插件会创建新的 ``MemoryStore`` 重新连接同一个库文件。
        若宿主对同一实例再次调用 initialize()，``ensure_ready()`` 会重建
        连接池并重新校验库版本。
        """
        with self._pool_lock:
            if self._closed:
                return
            self._closed = True
            pooled = list(self._pooled.values())
            self._pooled.clear()
        closed = 0
        deferred = 0
        for conn in pooled:
            if conn._pool_state == 1:
                # 已签出的连接可能仍在别的线程执行查询（terminate 不保证在途
                # 的 to_thread 已结束）。此时只标记关闭，等它归还时由
                # _release_connection 真正关闭，避免把在途查询的连接抽走。
                deferred += 1
                continue
            conn._pool_state = 2
            with suppress(sqlite3.Error):
                # 直接调基类 close：绕过 _PooledConnection.close 的归还逻辑。
                sqlite3.Connection.close(conn)
            closed += 1
        # 当前线程的空闲表已无意义；其他线程的空闲表由 _closed 兜底。
        self._tls.free = []
        logger.debug(
            "[ActiveReply] 记忆库连接池已关闭 | 关闭=%s 在途待归还=%s",
            closed,
            deferred,
        )

    # ------------------------------------------------------------------ #
    # 基础设施
    # ------------------------------------------------------------------ #
    def _connect(self) -> _PooledConnection:
        """签出一条配置好行映射、外键与忙等待的数据库连接。

        C48/F-B2：优先复用当前线程归还的空闲连接（每次操作不再新建，省掉
        手机 SQLite 的 connect + PRAGMA 开销）；线程首次访问或连接正被外层
        占用的嵌套调用才新建，因此嵌套调用拿到的一定是不同连接，不会共享
        进行中的事务。用 ``closing()`` 结束时连接归还池中（见
        ``_PooledConnection.close``），``MemoryStore.close()`` 真正关闭。

        连接创建时统一设置：``busy_timeout=3000``（并发写短暂排队 3 秒）、
        ``foreign_keys=ON``（删除记忆时级联清理角色关联）、库版本高于插件时
        ``query_only=ON``、``synchronous=NORMAL``（与 WAL 配合降低提交延迟）。
        """
        if self._closed:
            raise MemoryStoreClosed("记忆库已关闭，请重新创建 MemoryStore")
        if not self._ready and not self._initializing:
            raise MemoryStoreNotReady("记忆库尚未就绪，请稍后重试")
        free = getattr(self._tls, "free", None)
        if free is None:
            free = self._tls.free = []
        conn: _PooledConnection | None = None
        while free:
            candidate = free.pop()
            if candidate._pool_state == 0:
                conn = candidate
                break
        if conn is None:
            return self._new_connection()
        if self._closed:
            # 与 close() 竞争：刚取出的空闲连接可能已被统一关闭。
            conn._pool_state = 2
            with suppress(sqlite3.Error):
                sqlite3.Connection.close(conn)
            raise MemoryStoreClosed("记忆库已关闭，请重新创建 MemoryStore")
        conn._pool_state = 1
        # 只读标记正常只在启动阶段由 False 变 True；运行中切换时给已有连接补上。
        if not self.store_compatible and not conn._pool_readonly:
            with suppress(sqlite3.Error):
                conn.execute("PRAGMA query_only = ON")
                conn._pool_readonly = True
        return conn

    def _new_connection(self) -> _PooledConnection:
        """新建一条池化连接并登记（仅由 _connect 在无空闲连接时调用）。"""
        # check_same_thread=False 只用于允许 terminate() 从事件循环线程关闭
        # 工作线程创建的空闲连接；连接始终只登记在创建线程的空闲表中，不会被
        # 跨线程签出使用，线程亲和性由连接池保证。
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=3.0,
            factory=_PooledConnection,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        # 所属 store 用弱引用，避免 store 与连接相互持有导致无法回收。
        conn._store_ref = weakref.ref(self)
        conn._pool_state = 1
        conn._pool_owner = threading.get_ident()
        conn._pool_readonly = False
        conn.execute("PRAGMA busy_timeout = 3000")
        conn.execute("PRAGMA foreign_keys = ON")
        # 数据库版本高于插件时只允许读，防止降级写入破坏新结构。
        if not self.store_compatible:
            conn.execute("PRAGMA query_only = ON")
            conn._pool_readonly = True
        try:
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.DatabaseError:  # pragma: no cover - 只读库等极端环境
            # 同步级别设置失败不影响读写，保持默认级别即可。
            logger.debug("[ActiveReply] 无法设置 SQLite synchronous=NORMAL")
        with self._pool_lock:
            if self._closed:
                # 与 close() 竞争：不再登记，直接真正关闭并给出可读错误。
                conn._pool_state = 2
                with suppress(sqlite3.Error):
                    sqlite3.Connection.close(conn)
                raise MemoryStoreClosed("记忆库已关闭，请重新创建 MemoryStore")
            self._pooled[id(conn)] = conn
        return conn

    def _release_connection(self, conn: _PooledConnection) -> None:
        """归还连接：回滚残留事务后放回创建线程的空闲表，异常/关闭时真正关闭。

        与 ``sqlite3.Connection.close()`` 的语义对齐：未提交事务在关闭时本来
        会被隐式回滚，这里显式回滚，避免下一位使用者复用到带脏事务的连接。
        """
        if conn._pool_state != 1:
            # 重复 close 或已被 MemoryStore.close() 关闭：什么都不做。
            return
        conn._pool_state = 0
        owner = conn._pool_owner
        same_thread = owner == threading.get_ident()
        if same_thread:
            with suppress(sqlite3.Error):
                if conn.in_transaction:
                    conn.rollback()
        if self._closed or not same_thread:
            # 已关闭或跨线程归还：连接不能进入当前线程空闲表，真正关闭并出池。
            with self._pool_lock:
                self._pooled.pop(id(conn), None)
            conn._pool_state = 2
            with suppress(sqlite3.Error):
                sqlite3.Connection.close(conn)
            return
        free = getattr(self._tls, "free", None)
        if free is None:
            free = self._tls.free = []
        free.append(conn)

    def _init_schema(self) -> None:
        """确保记忆表、角色关联表及检索所需索引存在。"""
        # 创建记忆主表、角色关联表及常用筛选索引；已有数据库保持兼容。
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as conn, conn:
            # PRAGMA 必须在任何 DDL 开启事务之前执行，否则切 WAL 会失败。
            self._apply_schema_pragmas(conn)
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    embedding TEXT NOT NULL,
                    embedding_dim INTEGER NOT NULL,
                    memory_time REAL NOT NULL,
                    group_scope TEXT NOT NULL DEFAULT '',
                    group_id TEXT NOT NULL DEFAULT '',
                    platform_id TEXT NOT NULL DEFAULT '',
                    extra_metadata TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memory_roles (
                    memory_id INTEGER NOT NULL,
                    role_id TEXT NOT NULL,
                    PRIMARY KEY (memory_id, role_id),
                    FOREIGN KEY(memory_id) REFERENCES memories(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_memories_time ON memories(memory_time);
                CREATE INDEX IF NOT EXISTS idx_memories_scope ON memories(group_scope);
                CREATE INDEX IF NOT EXISTS idx_memories_group ON memories(group_id);
                CREATE INDEX IF NOT EXISTS idx_memories_platform ON memories(platform_id);
                CREATE INDEX IF NOT EXISTS idx_memories_content ON memories(content);
                CREATE INDEX IF NOT EXISTS idx_roles_role ON memory_roles(role_id);
                CREATE INDEX IF NOT EXISTS idx_roles_memory ON memory_roles(memory_id);

                CREATE TABLE IF NOT EXISTS memory_trash (
                    trash_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    roles TEXT NOT NULL DEFAULT '[]',
                    deleted_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS plugin_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS memory_atoms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id INTEGER NOT NULL
                        REFERENCES memories(id) ON DELETE CASCADE,
                    parent_memory_id INTEGER NOT NULL DEFAULT 0,
                    scope_id TEXT NOT NULL DEFAULT '',
                    memory_type TEXT NOT NULL DEFAULT 'group',
                    persona_id TEXT DEFAULT NULL,
                    subject_entity_id INTEGER DEFAULT NULL,
                    atom_type TEXT NOT NULL DEFAULT 'factual',
                    content TEXT NOT NULL,
                    normalized_content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    grams TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    importance REAL NOT NULL DEFAULT 5.0,
                    event_time REAL DEFAULT NULL,
                    valid_from REAL DEFAULT NULL,
                    valid_until REAL DEFAULT NULL,
                    expires_at REAL DEFAULT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    reinforcement_count INTEGER NOT NULL DEFAULT 0,
                    candidate_hit_count INTEGER NOT NULL DEFAULT 0,
                    injected_count INTEGER NOT NULL DEFAULT 0,
                    deep_read_count INTEGER NOT NULL DEFAULT 0,
                    confirmed_use_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_accessed_at REAL DEFAULT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_atoms_memory
                    ON memory_atoms(memory_id);
                CREATE INDEX IF NOT EXISTS idx_atoms_scope_state
                    ON memory_atoms(scope_id, status, atom_type);
                CREATE INDEX IF NOT EXISTS idx_atoms_parent
                    ON memory_atoms(parent_memory_id);
                CREATE INDEX IF NOT EXISTS idx_atoms_scope_event
                    ON memory_atoms(scope_id, event_time);
                CREATE INDEX IF NOT EXISTS idx_atoms_scope_expiry
                    ON memory_atoms(scope_id, expires_at);

                CREATE TABLE IF NOT EXISTS memory_evidence (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    atom_id INTEGER NOT NULL
                        REFERENCES memory_atoms(id) ON DELETE CASCADE,
                    memory_id INTEGER NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'message_window',
                    source_ref TEXT NOT NULL DEFAULT '',
                    source_time REAL DEFAULT NULL,
                    evidence_excerpt TEXT NOT NULL DEFAULT '',
                    evidence_hash TEXT NOT NULL DEFAULT '',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    created_at REAL NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_evidence_atom_hash
                    ON memory_evidence(atom_id, evidence_hash);
                CREATE INDEX IF NOT EXISTS idx_evidence_memory
                    ON memory_evidence(memory_id);
                CREATE INDEX IF NOT EXISTS idx_evidence_source
                    ON memory_evidence(source_type, source_time);

                CREATE TABLE IF NOT EXISTS memory_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT DEFAULT NULL,
                    profile_json TEXT NOT NULL DEFAULT '{}',
                    version INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(scope_id)
                );

                CREATE TABLE IF NOT EXISTS memory_profile_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_id INTEGER NOT NULL
                        REFERENCES memory_profiles(id) ON DELETE CASCADE,
                    version INTEGER NOT NULL,
                    operation TEXT NOT NULL,
                    section TEXT NOT NULL,
                    field_path TEXT NOT NULL,
                    old_value_json TEXT NOT NULL DEFAULT 'null',
                    new_value_json TEXT NOT NULL DEFAULT 'null',
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_profile_history_profile
                    ON memory_profile_history(profile_id, version);

                CREATE TABLE IF NOT EXISTS memory_profile_pending (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL DEFAULT '',
                    persona_id TEXT DEFAULT NULL,
                    operation TEXT NOT NULL,
                    section TEXT NOT NULL,
                    field_path TEXT NOT NULL,
                    proposed_value_json TEXT NOT NULL DEFAULT 'null',
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    pending_reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    resolved_at REAL DEFAULT NULL,
                    UNIQUE(scope_id, operation, section, field_path, proposed_value_json)
                );

                CREATE INDEX IF NOT EXISTS idx_profile_pending_scope
                    ON memory_profile_pending(scope_id, status);

                CREATE TABLE IF NOT EXISTS memory_entities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL DEFAULT 'topic',
                    created_at REAL NOT NULL,
                    UNIQUE(scope_id, canonical_name)
                );

                CREATE INDEX IF NOT EXISTS idx_entities_scope_type
                    ON memory_entities(scope_id, entity_type);

                CREATE TABLE IF NOT EXISTS memory_entity_aliases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id INTEGER NOT NULL
                        REFERENCES memory_entities(id) ON DELETE CASCADE,
                    alias TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(entity_id, alias)
                );

                CREATE TABLE IF NOT EXISTS memory_atom_entities (
                    atom_id INTEGER NOT NULL
                        REFERENCES memory_atoms(id) ON DELETE CASCADE,
                    entity_id INTEGER NOT NULL
                        REFERENCES memory_entities(id) ON DELETE CASCADE,
                    memory_id INTEGER NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.8,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(atom_id, entity_id)
                );

                CREATE INDEX IF NOT EXISTS idx_atom_entities_entity
                    ON memory_atom_entities(entity_id);
                CREATE INDEX IF NOT EXISTS idx_atom_entities_memory
                    ON memory_atom_entities(memory_id);

                CREATE TABLE IF NOT EXISTS memory_graph_edges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_id TEXT NOT NULL DEFAULT '',
                    source_type TEXT NOT NULL DEFAULT 'atom',
                    source_id TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    target_type TEXT NOT NULL DEFAULT 'entity',
                    target_id TEXT NOT NULL,
                    source_atom_id INTEGER NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.8,
                    status TEXT NOT NULL DEFAULT 'active',
                    valid_until REAL DEFAULT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(scope_id, source_type, source_id, relation,
                           target_type, target_id)
                );

                CREATE INDEX IF NOT EXISTS idx_graph_scope_relation
                    ON memory_graph_edges(scope_id, relation, status);
                CREATE INDEX IF NOT EXISTS idx_graph_source_atom
                    ON memory_graph_edges(source_atom_id);
                """
            )
            self._ensure_columns(conn)
            # 列补齐后再建召回复合索引；旧库升级时同样适用。
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_recall "
                "ON memories(archived, superseded_by, memory_time DESC)"
            )
            self._ensure_fts(conn)
            self._ensure_atom_fts(conn)

    def _apply_schema_pragmas(self, conn: sqlite3.Connection) -> None:
        """尝试把数据库切到 WAL 并放宽同步级别。

        网络盘、只读目录或受限文件系统上 PRAGMA 可能失败；此时只记 warning
        并继续，插件仍以回滚日志模式启动，不能让启动路径被阻塞。
        """
        for pragma, value in (("journal_mode", "WAL"), ("synchronous", "NORMAL")):
            try:
                conn.execute(f"PRAGMA {pragma} = {value}")
            except sqlite3.DatabaseError as exc:
                logger.warning(
                    "[ActiveReply] SQLite PRAGMA %s=%s 设置失败，继续使用默认模式: %s",
                    pragma,
                    value,
                    exc,
                )

    _EXTRA_COLUMNS = {
        "memory_type": "TEXT NOT NULL DEFAULT 'group'",
        "sender_id": "TEXT NOT NULL DEFAULT ''",
        "sender_role": "TEXT NOT NULL DEFAULT 'member'",
        "source_msg_id": "TEXT NOT NULL DEFAULT ''",
        "source_time": "REAL NOT NULL DEFAULT 0",
        "importance": "REAL NOT NULL DEFAULT 5.0",
        "last_access": "REAL NOT NULL DEFAULT 0",
        "access_count": "INTEGER NOT NULL DEFAULT 0",
        "superseded_by": "INTEGER DEFAULT NULL",
        "archived": "INTEGER NOT NULL DEFAULT 0",
        # 向量改用二进制存储，避免每次召回都 json.loads 数万字符；JSON 列保留给
        # 旧库与回收站兼容，读取时优先用 BLOB。
        "embedding_blob": "BLOB",
        "embedding_norm": "REAL",
        # 中文 bigram 文本，供 FTS5 词法通道使用。
        "grams": "TEXT",
        # 原子记忆维度：类型、实体、有效期、置信度、抽取批次。
        "kind": "TEXT NOT NULL DEFAULT 'fact'",
        "entities": "TEXT NOT NULL DEFAULT '[]'",
        "valid_until": "REAL DEFAULT NULL",
        "confidence": "REAL NOT NULL DEFAULT 0.5",
        "source_batch": "TEXT NOT NULL DEFAULT ''",
        # r3.3：取消归档/回收站恢复时重置的重要性衰减基准时间。
        "decay_reset_at": "REAL DEFAULT NULL",
        # r3.3k：归档原因（manual/expired/stale/consolidation），供控制台展示遗忘原因。
        "archive_reason": "TEXT NOT NULL DEFAULT ''",
        # r3.3m：独立记录归档时间，避免与重要性衰减锚点 decay_reset_at 语义耦合。
        "archived_at": "REAL DEFAULT NULL",
    }

    def _ensure_columns(self, conn: sqlite3.Connection) -> None:
        """为旧版数据库补齐新增字段（幂等）。"""
        existing = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        for name, ddl in self._EXTRA_COLUMNS.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE memories ADD COLUMN {name} {ddl}")

    # ------------------------------------------------------------------ #
    # 词法索引（FTS5）与二进制向量
    # ------------------------------------------------------------------ #
    _GRAM_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")

    @classmethod
    def _build_grams(cls, text: str) -> str:
        """把正文切成「英文词 + 中文 bigram」的检索词串。

        FTS5 的 trigram 分词对两个汉字的中文查询不生效（实测 ``火锅`` 匹配不到），
        因此这里自己生成 bigram，用 unicode61 分词器索引，2 字查询也能命中。
        """
        tokens: list[str] = []
        for match in cls._GRAM_TOKEN_RE.finditer(str(text or "").lower()):
            segment = match.group(0)
            if segment[0].isascii():
                if len(segment) >= 2:
                    tokens.append(segment)
                continue
            if len(segment) == 1:
                tokens.append(segment)
            else:
                tokens.extend(segment[i : i + 2] for i in range(len(segment) - 1))
        return " ".join(dict.fromkeys(tokens))

    @staticmethod
    def _encode_vector(vector: list[float]) -> bytes:
        """把浮点向量编码为小端 float32 BLOB。"""
        return array("f", [float(value) for value in vector]).tobytes()

    @staticmethod
    def _decode_vector(raw: Any) -> list[float]:
        """把 BLOB 还原成浮点列表；格式不符时返回空列表。"""
        if not raw:
            return []
        try:
            values = array("f")
            values.frombytes(bytes(raw))
        except (ValueError, TypeError):
            return []
        return [float(value) for value in values]

    def _row_embedding(self, row: sqlite3.Row) -> list[float]:
        """读取一行记录的记忆向量：优先 BLOB，回退旧版 JSON。"""
        try:
            keys = row.keys()
        except AttributeError:
            keys = []
        if "embedding_blob" in keys:
            vector = self._decode_vector(row["embedding_blob"])
            if vector:
                return vector
        return self._parse_embedding(row["embedding"])

    def _ensure_fts(self, conn: sqlite3.Connection) -> None:
        """建立记忆全文索引与同步触发器；FTS5 不可用时安静降级。

        外部内容表（content='memories'）只存索引，正文仍以主表为准；触发器
        保证插入 / 更新 / 删除时索引与主表一致，``rebuild`` 用于整体重建。
        """
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5("
                "content, grams, content='memories', content_rowid='id', "
                "tokenize='unicode61')"
            )
        except sqlite3.DatabaseError:  # pragma: no cover - 依赖 SQLite 构建
            self.fts_enabled = False
            return
        self.fts_enabled = True
        conn.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS memory_fts_ai AFTER INSERT ON memories BEGIN
              INSERT INTO memory_fts(rowid, content, grams)
              VALUES (new.id, new.content, coalesce(new.grams, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS memory_fts_ad AFTER DELETE ON memories BEGIN
              INSERT INTO memory_fts(memory_fts, rowid, content, grams)
              VALUES ('delete', old.id, old.content, coalesce(old.grams, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS memory_fts_au
            AFTER UPDATE OF content, grams ON memories BEGIN
              INSERT INTO memory_fts(memory_fts, rowid, content, grams)
              VALUES ('delete', old.id, old.content, coalesce(old.grams, ''));
              INSERT INTO memory_fts(rowid, content, grams)
              VALUES (new.id, new.content, coalesce(new.grams, ''));
            END;
            """
        )
        self._backfill_grams(conn)
        # F28：索引被清空 / 触发器缺失 / 文件损坏时自动重建，避免词法通道永久为空。
        try:
            self._verify_fts_index(conn)
        except Exception as exc:  # 自检失败只告警，绝不能阻塞启动
            logger.warning("[ActiveReply] FTS 索引自检失败，本次启动跳过: %s", exc)

    def _verify_fts_index(self, conn: sqlite3.Connection) -> None:
        """自检 FTS 索引与主表是否一致，不一致时重建并告警（F28）。

        外部内容表（``content='memories'``）的 ``SELECT COUNT(*) FROM memory_fts``
        实际会去读内容表，行数永远等于 ``memories``，不能作为索引自检依据；
        这里改用 ``memory_fts_docsize`` 影子表的行数（每个被索引的行一条），
        清空索引后会变 0。行数一致时再用 FTS5 的 ``integrity-check`` 兜底。
        """
        memories_count = int(
            conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        )
        fts_count = self._fts_index_row_count(conn)
        if fts_count is None or fts_count != memories_count:
            logger.warning(
                "[ActiveReply] FTS 索引与记忆表不一致（索引 %s 行 / 记忆 %s 行），"
                "正在重建",
                fts_count,
                memories_count,
            )
            self._rebuild_fts(conn, memories_count)
            return
        try:
            conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('integrity-check')")
        except sqlite3.DatabaseError as exc:
            logger.warning(
                "[ActiveReply] FTS 索引完整性校验失败（可能已损坏），正在重建: %s", exc
            )
            self._rebuild_fts(conn, memories_count)

    @staticmethod
    def _fts_index_row_count(conn: sqlite3.Connection) -> int | None:
        """返回 FTS5 索引实际行数；无法读取时返回 None（交给 rebuild 兜底）。"""
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_fts_docsize"
            ).fetchone()
            if row is not None:
                return int(row["cnt"])
        except (sqlite3.DatabaseError, TypeError, ValueError):
            pass
        try:
            # 极少数没有 docsize 影子表的构建：退回文档表 count（仅作参考）。
            row = conn.execute("SELECT COUNT(*) AS cnt FROM memory_fts").fetchone()
            if row is not None:
                return int(row["cnt"])
        except (sqlite3.DatabaseError, TypeError, ValueError):
            return None
        return None

    def _rebuild_fts(self, conn: sqlite3.Connection, expected: int) -> None:
        """重建 FTS 索引；失败时降级为不可用并告警，不向调用方抛错。"""
        try:
            conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('rebuild')")
            repaired = self._fts_index_row_count(conn)
        except sqlite3.DatabaseError as exc:
            self.fts_enabled = False
            logger.error(
                "[ActiveReply] FTS 索引重建失败，词法检索降级为空: %s", exc
            )
            return
        if repaired != expected:
            logger.warning(
                "[ActiveReply] FTS 索引重建后仍有差异（索引 %s 行 / 记忆 %s 行）",
                repaired,
                expected,
            )
        else:
            logger.info("[ActiveReply] FTS 索引已重建 | rows=%s", repaired)

    def _backfill_grams(self, conn: sqlite3.Connection, batch: int = 500) -> int:
        """为旧数据补算 bigram 文本；只有真的补了数据才重建索引。

        旧实现单次只处理 5000 行，库更大时要重启多次才能补齐；这里循环分批，
        一次启动就能完成，同时避免每次启动都做无谓的全量 rebuild。
        """
        size = max(1, int(batch))
        filled = 0
        while True:
            rows = conn.execute(
                "SELECT id, content FROM memories WHERE grams IS NULL LIMIT ?",
                (size,),
            ).fetchall()
            if not rows:
                break
            conn.executemany(
                "UPDATE memories SET grams = ? WHERE id = ?",
                [(self._build_grams(row["content"]), int(row["id"])) for row in rows],
            )
            filled += len(rows)
            if len(rows) < size:
                break
        if filled:
            conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('rebuild')")
        return filled

    # ------------------------------------------------------------------ #
    # Atom 全文索引（v1.1.0 r8 数据层）
    # ------------------------------------------------------------------ #
    def _ensure_atom_fts(self, conn: sqlite3.Connection) -> None:
        """建立 Atom 全文索引与同步触发器；FTS5 不可用时安静降级。

        与 ``memory_fts`` 同构：外部内容表只存索引，正文以 ``memory_atoms``
        为准。Atom 索引不可用只影响影子召回，不影响任何既有功能。
        """
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_atoms_fts USING fts5("
                "content, grams, content='memory_atoms', content_rowid='id', "
                "tokenize='unicode61')"
            )
        except sqlite3.DatabaseError:  # pragma: no cover - 依赖 SQLite 构建
            self.atom_fts_enabled = False
            return
        self.atom_fts_enabled = True
        conn.executescript(
            """
            CREATE TRIGGER IF NOT EXISTS memory_atoms_fts_ai
            AFTER INSERT ON memory_atoms BEGIN
              INSERT INTO memory_atoms_fts(rowid, content, grams)
              VALUES (new.id, new.content, coalesce(new.grams, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS memory_atoms_fts_ad
            AFTER DELETE ON memory_atoms BEGIN
              INSERT INTO memory_atoms_fts(memory_atoms_fts, rowid, content, grams)
              VALUES ('delete', old.id, old.content, coalesce(old.grams, ''));
            END;
            CREATE TRIGGER IF NOT EXISTS memory_atoms_fts_au
            AFTER UPDATE OF content, grams ON memory_atoms BEGIN
              INSERT INTO memory_atoms_fts(memory_atoms_fts, rowid, content, grams)
              VALUES ('delete', old.id, old.content, coalesce(old.grams, ''));
              INSERT INTO memory_atoms_fts(rowid, content, grams)
              VALUES (new.id, new.content, coalesce(new.grams, ''));
            END;
            """
        )
        try:
            self._verify_atom_fts_index(conn)
        except Exception as exc:  # 自检失败只告警，绝不能阻塞启动
            logger.warning("[ActiveReply] Atom FTS 索引自检失败，本次启动跳过: %s", exc)

    def _verify_atom_fts_index(self, conn: sqlite3.Connection) -> None:
        """自检 Atom FTS 索引与原子表是否一致，不一致时重建。"""
        atoms_count = int(
            conn.execute("SELECT COUNT(*) FROM memory_atoms").fetchone()[0]
        )
        fts_count = self._atom_fts_index_row_count(conn)
        if fts_count is None or fts_count != atoms_count:
            logger.warning(
                "[ActiveReply] Atom FTS 索引与原子表不一致（索引 %s 行 / 原子 %s 行），"
                "正在重建",
                fts_count,
                atoms_count,
            )
            self._rebuild_atom_fts(conn, atoms_count)
            return
        try:
            conn.execute(
                "INSERT INTO memory_atoms_fts(memory_atoms_fts) "
                "VALUES('integrity-check')"
            )
        except sqlite3.DatabaseError as exc:
            logger.warning(
                "[ActiveReply] Atom FTS 索引完整性校验失败，正在重建: %s", exc
            )
            self._rebuild_atom_fts(conn, atoms_count)

    @staticmethod
    def _atom_fts_index_row_count(conn: sqlite3.Connection) -> int | None:
        """返回 Atom FTS 索引实际行数；无法读取时返回 None（交给 rebuild 兜底）。"""
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_atoms_fts_docsize"
            ).fetchone()
            if row is not None:
                return int(row["cnt"])
        except (sqlite3.DatabaseError, TypeError, ValueError):
            pass
        return None

    def _rebuild_atom_fts(self, conn: sqlite3.Connection, expected: int) -> None:
        """重建 Atom FTS 索引；失败时降级为不可用并告警，不向调用方抛错。"""
        try:
            conn.execute(
                "INSERT INTO memory_atoms_fts(memory_atoms_fts) VALUES('rebuild')"
            )
            repaired = self._atom_fts_index_row_count(conn)
        except sqlite3.DatabaseError as exc:
            self.atom_fts_enabled = False
            logger.error("[ActiveReply] Atom FTS 索引重建失败，影子召回降级: %s", exc)
            return
        if repaired != expected:
            logger.warning(
                "[ActiveReply] Atom FTS 索引重建后仍有差异（索引 %s 行 / 原子 %s 行）",
                repaired,
                expected,
            )
        else:
            logger.info("[ActiveReply] Atom FTS 索引已重建 | rows=%s", repaired)

    _MESSAGE_TYPE_SEGMENTS = {
        "group",
        "groupmessage",
        "friend",
        "friendmessage",
        "private",
    }
    # F04：私聊消息段必须保留 ``:private:`` 标记，不能再归一成 ``平台:用户ID``。
    _PRIVATE_MESSAGE_SEGMENTS = frozenset({"friend", "friendmessage", "private"})

    def normalize_group_scopes(self) -> int:
        """归一遍历史作用域格式，并修复丢失的私聊标记（F04）。

        * ``platform:GroupMessage:123`` → ``platform:123``（群作用域）；
        * ``platform:FriendMessage:u1`` / ``platform:private:u1`` → ``platform:private:u1``
          （私聊作用域，保留 ``:private:`` 供 ``memory_scope.is_private_scope`` 识别）；
        * ``memory_type='private'`` 但作用域缺少 ``:private:`` 的旧行，用发送者 ID
          兜底补成私聊作用域（v2 迁移丢标记后的补救）。

        群作用域与既有群记忆保持原语义；只更新真正需要变化的行。
        """
        changed = 0
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT id, group_scope, group_id, platform_id, memory_type, "
                "sender_id FROM memories"
            ).fetchall()
            for row in rows:
                memory_id = int(row["id"])
                scope = str(row["group_scope"] or "").strip()
                current_group = str(row["group_id"] or "")
                current_platform = str(row["platform_id"] or "")
                memory_type = str(row["memory_type"] or "group").strip().lower()
                new_scope: str | None = None
                new_group = current_group
                new_platform = current_platform
                new_type = memory_type

                if not scope:
                    # 私聊类型却没有作用域：能拿到发送者时补全，其它保持原样。
                    sender = str(row["sender_id"] or "").strip()
                    if memory_type == "private" and sender and current_platform:
                        new_scope = f"{current_platform}:private:{sender}"
                else:
                    parts = scope.split(":")
                    segment = parts[1].strip().lower() if len(parts) >= 3 else ""
                    platform = parts[0].strip()
                    tail = parts[-1].strip()
                    if segment in self._PRIVATE_MESSAGE_SEGMENTS:
                        # F04：friend/private 段统一规范成 ``平台:private:用户ID``。
                        if platform and tail:
                            new_scope = f"{platform}:private:{tail}"
                            new_platform = platform
                            # 私聊记忆不能挂在群号下，避免按群号过滤时串味。
                            new_group = ""
                            if new_type not in {"personal", "private"}:
                                new_type = "private"
                    elif segment in self._MESSAGE_TYPE_SEGMENTS:
                        # 群作用域：``平台:GroupMessage:群号`` → ``平台:群号``。
                        if platform and tail:
                            new_scope = f"{platform}:{tail}"
                        elif tail:
                            new_scope = tail
                        if new_scope is not None:
                            new_group = current_group or tail
                            new_platform = current_platform or platform
                    elif (
                        memory_type == "private"
                        and not is_private_scope(scope)
                        # F04 兜底：v2 迁移把私聊行写成了 ``平台:用户ID``。
                        and len(parts) >= 2
                        and tail
                        and platform
                    ):
                        new_scope = f"{platform}:private:{tail}"
                        new_platform = platform
                        new_group = ""

                if new_scope is None:
                    continue
                if (
                    new_scope == scope
                    and new_group == current_group
                    and new_platform == current_platform
                    and new_type == memory_type
                ):
                    continue
                conn.execute(
                    "UPDATE memories SET group_scope = ?, group_id = ?, "
                    "platform_id = ?, memory_type = ? WHERE id = ?",
                    (new_scope, new_group, new_platform, new_type, memory_id),
                )
                changed += 1
        return changed

    def _ensure_private_scope_repair(self) -> None:
        """对已经跑过 v2 迁移的库补做一次私聊作用域修复（F04，幂等）。

        r3.1 的 ``data_version`` 已经是 2，``ensure_backfills`` 不会再跑全表
        归一；这里用独立版本号，只补扫一次，不改动 ``data_version`` 契约。
        """
        try:
            raw = self.get_meta(_SCOPE_PRIVATE_VERSION_KEY)
            if int(raw or 0) >= _SCOPE_PRIVATE_VERSION:
                return
        except (TypeError, ValueError):
            pass
        try:
            changed = self.normalize_group_scopes()
            self.set_meta(_SCOPE_PRIVATE_VERSION_KEY, str(_SCOPE_PRIVATE_VERSION))
        except Exception as exc:  # 修复失败不阻塞启动，下次再试
            logger.warning("[ActiveReply] 私聊作用域修复失败（下次启动重试）: %s", exc)
            return
        if changed:
            logger.info("[ActiveReply] 私聊作用域修复完成 | updated=%s", changed)

    def backfill_roles_from_sender(self) -> int:
        """给没有角色关联的旧记忆补上写入时的发送者（幂等）。

        可见性规则依赖 ``memory_roles`` 判断“本人参与”；v1.1 之前写入的全局
        记忆可能只有 ``sender_id`` 没有角色行，补不上的仍按不可跨群处理，
        宁可少召回，也不把别人的记忆带到别的会话。
        """
        with self._lock, closing(self._connect()) as conn, conn:
            before = conn.total_changes
            conn.execute(
                "INSERT INTO memory_roles(memory_id, role_id) "
                "SELECT m.id, m.sender_id FROM memories AS m "
                "WHERE m.sender_id != '' AND NOT EXISTS ("
                "SELECT 1 FROM memory_roles AS r WHERE r.memory_id = m.id)"
            )
            return int(conn.total_changes - before)

    # ------------------------------------------------------------------ #
    # 启动期迁移标记（L-09）
    # ------------------------------------------------------------------ #
    def get_meta(self, key: str) -> str | None:
        """读取 ``plugin_meta`` 中的一项；键为空或不存在时返回 None。"""
        name = str(key or "").strip()
        if not name:
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT value FROM plugin_meta WHERE key = ?", (name,)
            ).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> bool:
        """写入或覆盖一项 ``plugin_meta``；键为空时返回 False。"""
        name = str(key or "").strip()
        if not name:
            return False
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO plugin_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (name, str(value)),
            )
        return True

    def needs_backfill(self) -> bool:
        """数据版本是否落后于 ``_DATA_VERSION``（需要跑一次全表 backfill）。"""
        raw = self.get_meta(_DATA_VERSION_KEY)
        try:
            return int(raw or 0) < _DATA_VERSION
        except (TypeError, ValueError):
            return True

    def mark_backfilled(self) -> None:
        """记录当前数据版本，后续启动直接跳过全表 backfill。"""
        self.set_meta(_DATA_VERSION_KEY, str(_DATA_VERSION))

    def _data_version(self) -> int:
        """读取当前数据版本；缺失或非法值按 0（最旧版本）处理。"""
        raw = self.get_meta(_DATA_VERSION_KEY)
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def _declared_store_version(self) -> int:
        """在初始化 schema 前读取已声明版本；无库/无表按 0 处理。"""
        if not self.db_path.exists():
            return 0
        try:
            with closing(sqlite3.connect(str(self.db_path), timeout=3.0)) as conn:
                row = conn.execute(
                    "SELECT value FROM plugin_meta WHERE key = 'store_version'"
                ).fetchone()
        except sqlite3.Error:
            return 0
        if not row:
            return 0
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return 0

    def _ensure_store_version(self) -> None:
        """记录/检查数据库存储版本；高于插件版本时跳过迁移。"""
        if not self.store_compatible:
            return
        try:
            stored = int(self.get_meta(_STORE_VERSION_KEY) or 0)
        except (TypeError, ValueError):
            stored = 0
        if stored > STORE_VERSION:
            self.store_compatible = False
            self.store_version = stored
            logger.error(
                "[ActiveReply] 记忆库版本高于插件 | db=%s plugin=%s；已跳过迁移，"
                "请升级插件，避免降级写入",
                stored,
                STORE_VERSION,
            )
            return
        self.store_version = STORE_VERSION
        if stored < STORE_VERSION:
            self.set_meta(_STORE_VERSION_KEY, str(STORE_VERSION))
            logger.info(
                "[ActiveReply] 记忆库存储版本 %s → %s", stored or "未记录", STORE_VERSION
            )

    def _daily_backup(self) -> Path | None:
        """每次插件初始化时，若当天快照不存在则做一份完整 SQLite 快照，保留最近 7 份。"""
        if not self.db_path.exists():
            return None
        backup_dir = self.db_path.parent / "backups"
        target = backup_dir / f"{self.db_path.stem}-{datetime.now().strftime('%Y%m%d')}.db"
        temp = target.with_suffix(target.suffix + ".tmp")
        if target.exists():
            return target
        try:
            with closing(self._connect()) as source:
                count = int(
                    source.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                )
            if count <= 0:
                return None
            backup_dir.mkdir(parents=True, exist_ok=True)
            with (
                closing(self._connect()) as source,
                closing(sqlite3.connect(str(temp))) as backup,
            ):
                source.backup(backup)
                check = backup.execute("PRAGMA quick_check").fetchone()
                if not check or str(check[0]).lower() != "ok":
                    raise sqlite3.DatabaseError(f"quick_check={check!r}")
            os.replace(temp, target)
            backups = sorted(backup_dir.glob(f"{self.db_path.stem}-*.db"))
            for old in backups[:-_DAILY_BACKUP_KEEP]:
                with suppress(OSError):
                    old.unlink()
            logger.info(
                "[ActiveReply] 记忆库每日备份完成 | %s（%s 条）",
                target.name,
                count,
            )
            return target
        except (sqlite3.DatabaseError, OSError) as exc:
            with suppress(OSError):
                temp.unlink(missing_ok=True)
            logger.warning("[ActiveReply] 记忆库每日备份失败，继续启动: %s", exc)
            return None

    # C5/B-L7：迁移前备份只保留最近 5 份，避免长期升级后 .bak 无限增长。
    _MIGRATION_BACKUP_KEEP = 5

    def _prune_migration_backups(self) -> None:
        """按本函数命名模式清理旧 .bak，保留最近 N 份（失败只告警）。"""
        try:
            pattern = f"{self.db_path.name}.*.bak"
            backups = sorted(
                self.db_path.parent.glob(pattern),
                key=lambda item: item.stat().st_mtime,
            )
            for old in backups[: -self._MIGRATION_BACKUP_KEEP]:
                with suppress(OSError):
                    old.unlink()
        except OSError as exc:
            logger.warning("[ActiveReply] 清理旧迁移备份失败: %s", exc)

    def _backup_database(self, suffix: str) -> Path | None:
        """迁移前把数据库完整备份到同目录；失败返回 None（由调用方中止迁移）。"""
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        target = self.db_path.with_name(f"{self.db_path.name}.{suffix}.{stamp}.bak")
        try:
            with (
                closing(self._connect()) as source,
                closing(sqlite3.connect(str(target))) as backup,
            ):
                source.backup(backup)
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.error("[ActiveReply] 记忆库迁移前备份失败: %s", exc)
            return None
        logger.info("[ActiveReply] 记忆库迁移前已备份 | %s", target.name)
        self._prune_migration_backups()
        return target

    def _scale_original_importance(self, raw: Any) -> str | None:
        """把旧元数据中的原始重要性放大到 0–10；无需变更时返回 None。"""
        try:
            metadata = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(metadata, dict) or "original_importance" not in metadata:
            return None
        original = self._safe_float(metadata["original_importance"], IMPORTANCE_MAX)
        if original > 1.0:
            return None
        metadata["original_importance"] = min(
            IMPORTANCE_MAX, original * IMPORTANCE_MAX
        )
        return json.dumps(metadata, ensure_ascii=False)

    def _migrate_importance_scale(self) -> None:
        """把旧库的 0–1 重要性迁移为 0–10；失败时不写完成标记。"""
        if self.get_meta("importance_scale") == "10":
            return
        if self._backup_database("importance-scale") is None:
            logger.error("[ActiveReply] 记忆库备份失败，跳过重要性量表迁移")
            return
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute(
                    "UPDATE memories SET importance = MIN(?, importance * ?) "
                    "WHERE importance <= 1.0",
                    (IMPORTANCE_MAX, IMPORTANCE_MAX),
                )
                rows = conn.execute(
                    "SELECT id, extra_metadata FROM memories"
                ).fetchall()
                for row in rows:
                    metadata = self._scale_original_importance(row["extra_metadata"])
                    if metadata is not None:
                        conn.execute(
                            "UPDATE memories SET extra_metadata = ? WHERE id = ?",
                            (metadata, int(row["id"])),
                        )
                rows = conn.execute(
                    "SELECT trash_id, payload FROM memory_trash"
                ).fetchall()
                for row in rows:
                    try:
                        payload = json.loads(row["payload"])
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    changed = False
                    importance = self._safe_float(
                        payload.get("importance"), IMPORTANCE_MAX
                    )
                    if "importance" in payload and importance <= 1.0:
                        payload["importance"] = min(
                            IMPORTANCE_MAX, importance * IMPORTANCE_MAX
                        )
                        changed = True
                    metadata = self._scale_original_importance(
                        payload.get("extra_metadata")
                    )
                    if metadata is not None:
                        payload["extra_metadata"] = metadata
                        changed = True
                    if changed:
                        conn.execute(
                            "UPDATE memory_trash SET payload = ? WHERE trash_id = ?",
                            (
                                json.dumps(payload, ensure_ascii=False),
                                int(row["trash_id"]),
                            ),
                        )
            self.set_meta("importance_scale", "10")
        except Exception as exc:
            logger.error("[ActiveReply] 重要性量表迁移失败，下次启动重试: %s", exc)

    def clear_superseded(self) -> int:
        """清空历史 ``superseded_by`` 标记，返回更新的行数（v2 迁移）。"""
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE memories SET superseded_by = NULL "
                "WHERE superseded_by IS NOT NULL"
            )
            return int(cursor.rowcount or 0)

    def ensure_backfills(self) -> None:
        """数据版本落后时执行一次性迁移，并把版本标记为最新。

        幂等：重复调用在标记完成后直接返回。旧库（无 ``plugin_meta`` 记录）
        首次仍会执行，行为与升级前一致；之后每次启动不再扫描全表。
        v2 迁移失败时不推进版本号（下次启动重试），也不影响本次其它读写。
        数据库版本高于插件时跳过迁移，避免降级写坏新库。
        """
        if not self.store_compatible:
            logger.warning("[ActiveReply] 数据库版本不兼容，跳过记忆库迁移")
            return
        self._migrate_importance_scale()
        if not self.needs_backfill():
            # F04：data_version 已是 2 的 r3.1 库仍需要补做一次私聊作用域修复。
            self._ensure_private_scope_repair()
            return
        previous = self._data_version()
        try:
            if previous < 2:
                legacy_rows = 0
                if previous == 0:
                    # previous=0 既可能是全新库，也可能是没有 plugin_meta 的旧库：
                    # 有数据就要备份，只有真正空库才跳过（M1）。
                    with closing(self._connect()) as conn:
                        legacy_rows = int(
                            conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
                        )
                # M-01 收尾：v1 写入的 superseded_by 已无对应语义，清空后旧记忆
                # 重新参与召回与去重；列与查询过滤保留作防御（半迁移库兜底）。
                # 升级库必须先有备份；备份失败中止迁移（不 UPDATE、不推进版本）。
                needs_backup = previous > 0 or legacy_rows > 0
                suffix = f"v{previous}" if previous > 0 else "legacy"
                if needs_backup and self._backup_database(suffix) is None:
                    logger.error(
                        "[ActiveReply] 记忆库备份失败，中止 v2 迁移（下次启动重试）"
                    )
                    return
                cleared = self.clear_superseded()
                logger.info(
                    "[ActiveReply] 记忆库 v2 迁移完成 | cleared_superseded=%s",
                    cleared,
                )
            # 后续步骤也必须受控：任一步抛错都不能让 MemoryStore 初始化失败。
            changed_scopes = self.normalize_group_scopes()
            added_roles = self.backfill_roles_from_sender()
            self.mark_backfilled()
            # 归一逻辑已包含 F04 的私聊修复，标记独立版本号避免重复全表扫描。
            self.set_meta(_SCOPE_PRIVATE_VERSION_KEY, str(_SCOPE_PRIVATE_VERSION))
        except Exception as exc:  # 迁移失败不阻塞启动，也不推进版本
            logger.error("[ActiveReply] 记忆库迁移失败，下次启动重试: %s", exc)
            return
        logger.info(
            "[ActiveReply] 记忆库一次性迁移完成 | data_version=%s 作用域归一=%s "
            "角色回填=%s",
            _DATA_VERSION,
            changed_scopes,
            added_roles,
        )

    def set_display_timezone(self, timezone_name: str) -> str:
        """设置时间展示使用的时区（与 AstrBot 全局 timezone 保持一致）。"""
        name = str(timezone_name or "").strip() or "Asia/Shanghai"
        try:
            tzinfo = ZoneInfo(name)
        except Exception:
            name = "Asia/Shanghai"
            try:
                tzinfo = ZoneInfo(name)
            except Exception:  # pragma: no cover - 极端环境兜底
                name = "UTC"
                tzinfo = timezone.utc
        self._timezone_name = name
        self._tzinfo = tzinfo
        return name

    def format_timestamp_iso(self, timestamp: float | int) -> str:
        """将 Unix 时间秒数转换为当前展示时区下的 ISO 8601 时间。

        F27：毫秒时间戳先归一成秒；非法/超出 ``datetime`` 范围的值回退到
        Unix 纪元，保证坏数据不会让列表/召回整条链抛 ``ValueError``。
        """
        # 将 Unix 秒时间戳按当前展示时区格式化为 ISO 8601 字符串。
        return self._format_iso_seconds(self._safe_timestamp(timestamp))

    def _format_iso_seconds(self, seconds: float) -> str:
        """把已经归一成秒的时间戳格式化为 ISO；越界值回退 Unix 纪元。"""
        try:
            dt = datetime.fromtimestamp(seconds, tz=self._tzinfo)
        except (OverflowError, OSError, ValueError):
            dt = datetime.fromtimestamp(0.0, tz=self._tzinfo)
        return dt.isoformat()

    # ------------------------------------------------------------------ #
    # 内部工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def _normalize_role_ids(role_ids: list[str] | tuple[str, ...]) -> list[str]:
        """清理角色 ID，按输入顺序去重并做白名单过滤（F02）。

        控制台会把角色 ID 直接渲染进页面，写库前必须限制字符集与数量：
        只接受 ``^[A-Za-z0-9_.:@\\-]{1,64}$``，最多 32 个；非法值丢弃并告警
        （只记数量，不把恶意内容写进日志）。
        """
        # 清理空 ID 并按首次出现顺序去重，供关系表写入使用。
        result: list[str] = []
        seen: set[str] = set()
        rejected = 0
        for raw in role_ids or ():
            role_id = str(raw or "").strip()
            if not role_id or role_id in seen:
                continue
            if not _ROLE_ID_RE.fullmatch(role_id):
                rejected += 1
                continue
            seen.add(role_id)
            if len(result) >= _MAX_ROLE_IDS:
                rejected += 1
                continue
            result.append(role_id)
        if rejected:
            logger.warning(
                "[ActiveReply] 过滤非法/超限角色 ID %s 个（上限 %s 个，字符集白名单）",
                rejected,
                _MAX_ROLE_IDS,
            )
        return result

    @staticmethod
    def _parse_embedding(raw: str | None) -> list[float]:
        """将存储的 JSON 向量解析为浮点列表，解析失败时返回空列表。"""
        # 将数据库中的 JSON 向量还原；损坏或不符合数组格式时返回空向量。
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        vector: list[float] = []
        for item in parsed:
            try:
                vector.append(float(item))
            except (TypeError, ValueError):
                return []
        return vector

    @staticmethod
    def _parse_entities(raw: str | None) -> list[str]:
        """把实体 JSON 还原成字符串列表；损坏时返回空列表。"""
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item).strip() for item in parsed if str(item).strip()][:8]

    @staticmethod
    def _parse_metadata(raw: str | None) -> dict[str, Any]:
        """将扩展元数据 JSON 还原为字典，其他内容返回空字典。"""
        # 将扩展元数据安全还原为字典，未知或损坏内容按空元数据处理。
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _safe_float(value: Any, default: float = 0.0) -> float:
        """把任意列值转成有限浮点数；非法值回退默认值（F27）。"""
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return default
        return number if math.isfinite(number) else default

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        """把任意列值转成整数；非法值回退默认值（F27）。"""
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default

    @classmethod
    def _safe_timestamp(cls, value: Any, default: float = 0.0) -> float:
        """归一 Unix 时间戳：毫秒换算为秒、非法/非有限值回退默认值（F27）。"""
        number = cls._safe_float(value, default)
        if number > 1e12:  # 毫秒时间戳
            number /= 1000.0
        return number

    @staticmethod
    def _normalize_timestamp(raw: float | int) -> tuple[float, bool]:
        """把毫秒时间戳换算为秒，并返回换算后的数值和是否转换标记。"""
        # 兼容秒/毫秒两种 Unix 时间戳，第二个返回值表示是否执行了换算。
        value = float(raw)
        if value > 1e12:  # 毫秒时间戳
            return value / 1000.0, True
        return value, False

    def _time_fields(self, timestamp: Any) -> dict[str, Any]:
        """为记忆 API 生成时间戳、ISO 字符串及展示时区字段（F27 容错）。

        坏数据或毫秒时间戳不能让整表读取抛错：非有限 / 非法值回退 0，
        毫秒值先归一成秒，再从时间戳生成 ISO 字符串。
        """
        # 生成 API/页面共用的时间字段，明确携带展示时区名称。
        value = self._safe_timestamp(timestamp)
        return {
            "memory_time": value,
            "memory_time_iso": self._format_iso_seconds(value),
            "memory_time_timezone": self._timezone_name,
        }

    def _row_to_item(self, row: sqlite3.Row, role_ids: list[str]) -> dict[str, Any]:
        """将数据库行转换为包含角色和时区信息的普通字典。"""
        # 把 SQLite 行转换为不依赖 sqlite3.Row 的普通 API 字典。
        keys = row.keys()
        item: dict[str, Any] = {
            "memory_id": int(row["id"]),
            "content": str(row["content"]),
            "embedding_dim": self._safe_int(row["embedding_dim"], 0),
            "group_scope": str(row["group_scope"] or ""),
            "group_id": str(row["group_id"] or ""),
            "platform_id": str(row["platform_id"] or ""),
            "related_role_ids": role_ids,
            "extra_metadata": self._parse_metadata(row["extra_metadata"]),
            "created_at": self._safe_float(row["created_at"], 0.0),
            "updated_at": self._safe_float(row["updated_at"], 0.0),
            "memory_type": str(row["memory_type"] or "group")
            if "memory_type" in keys
            else "group",
            "sender_id": str(row["sender_id"] or "") if "sender_id" in keys else "",
            "sender_role": str(row["sender_role"] or "member")
            if "sender_role" in keys
            else "member",
            "source_msg_id": str(row["source_msg_id"] or "")
            if "source_msg_id" in keys
            else "",
            "source_time": self._safe_float(row["source_time"], 0.0)
            if "source_time" in keys
            else 0.0,
            # F54：0.0 是合法置信度/重要性，不能被 ``or`` 默认值吞掉。
            "importance": (
                IMPORTANCE_DEFAULT
                if "importance" not in keys or row["importance"] is None
                else self._safe_float(row["importance"], IMPORTANCE_DEFAULT)
            ),
            "last_access": self._safe_float(row["last_access"], 0.0)
            if "last_access" in keys
            else 0.0,
            "access_count": self._safe_int(row["access_count"], 0)
            if "access_count" in keys
            else 0,
            # r3.3：重要性衰减基准重置时间；旧库缺列时安全回落到 0。
            "decay_reset_at": (
                self._safe_float(row["decay_reset_at"], 0.0)
                if "decay_reset_at" in keys and row["decay_reset_at"] is not None
                else 0.0
            ),
            "superseded_by": (
                self._safe_int(row["superseded_by"], 0) or None
                if row["superseded_by"] is not None
                else None
            )
            if "superseded_by" in keys
            else None,
            "archived": self._safe_int(row["archived"], 0)
            if "archived" in keys
            else 0,
            # r3.3k：归档原因，旧库缺列时为空串（前端按“已归档”显示）。
            "archive_reason": str(row["archive_reason"] or "")
            if "archive_reason" in keys
            else "",
            "archived_at": (
                self._safe_float(row["archived_at"], 0.0)
                if "archived_at" in keys and row["archived_at"] is not None
                else 0.0
            ),
            "kind": str(row["kind"] or "fact") if "kind" in keys else "fact",
            "entities": self._parse_entities(row["entities"])
            if "entities" in keys
            else [],
            "valid_until": (
                self._safe_float(row["valid_until"], 0.0)
                if "valid_until" in keys and row["valid_until"] is not None
                else None
            ),
            "confidence": (
                0.5
                if "confidence" not in keys or row["confidence"] is None
                else self._safe_float(row["confidence"], 0.5)
            ),
            "source_batch": str(row["source_batch"] or "")
            if "source_batch" in keys
            else "",
        }
        item["type_label"] = {
            "personal": "个人",
            "group": "群聊",
            "private": "私聊",
        }.get(item["memory_type"], "未知")
        item["identity_label"] = {
            "owner": "所有者",
            "group_owner": "群主",
            "group_admin": "群管",
            "member": "群成员",
        }.get(item["sender_role"], "群成员")
        if item["source_time"]:
            item["source_time_iso"] = self.format_timestamp_iso(item["source_time"])
        item.update(self._time_fields(row["memory_time"]))
        return item

    def _roles_map(self, ids: list[int]) -> dict[int, list[str]]:
        """批量取回记忆关联的角色 ID，按 ``memory_id`` 分组。"""
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT memory_id, role_id FROM memory_roles "
                f"WHERE memory_id IN ({placeholders}) ORDER BY memory_id, role_id",
                ids,
            ).fetchall()
        grouped: dict[int, list[str]] = {}
        for row in rows:
            grouped.setdefault(int(row["memory_id"]), []).append(str(row["role_id"]))
        return grouped

    # ------------------------------------------------------------------ #
    # 写入 / 读取
    # ------------------------------------------------------------------ #
    def find_exact_memory(
        self, content: str, group_scope: str = "", kind: str = ""
    ) -> int | None:
        """查找同作用域下正文完全相同的未归档、未过期记忆，用于快速去重。

        作用域必须精确匹配：否则两个群说同一句话时，后写入的那条会被当成
        重复丢弃，还会返回别的群的记忆 ID。过期记忆不参与去重，避免新记忆
        被一个已经不再召回的旧 ID 吞掉（P1-2）。
        """
        text = str(content or "").strip()
        if not text:
            return None
        scope = str(group_scope or "").strip()
        clean_kind = str(kind or "").strip().lower()
        kind_sql = " AND kind = ?" if clean_kind else ""
        params: list[Any] = [text, scope]
        if clean_kind:
            params.append(clean_kind)
        params.append(time.time())
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id FROM memories WHERE content = ? AND group_scope = ? "
                + kind_sql
                + " AND archived = 0 AND superseded_by IS NULL "
                "AND (valid_until IS NULL OR valid_until >= ?) "
                "ORDER BY id DESC LIMIT 1",
                params,
            ).fetchone()
        return int(row["id"]) if row else None

    # ------------------------------------------------------------------ #
    # Atom / Evidence 双写（v1.1.0 r8 C4）
    # ------------------------------------------------------------------ #
    def set_atom_gate(self, gate: Any = None) -> None:
        """注入 Atom 双写开关读取器；None 表示关闭。

        读取器在每次写入时调用，保证控制台保存配置后无需重载插件即可生效；
        读取异常一律按关闭处理，绝不影响记忆主流程。
        """
        self._atom_gate = gate

    def _atom_enabled(self) -> bool:
        """当前是否启用 Atom 双写；gate 缺失/异常视为关闭。"""
        gate = self._atom_gate
        if gate is None:
            return False
        try:
            return bool(gate())
        except Exception:
            return False

    def set_profile_gate(self, gate: Any = None) -> None:
        """注入 Profile 投影开关读取器；None 表示关闭。"""
        self._profile_gate = gate

    def _profile_enabled(self) -> bool:
        """当前是否启用 Profile 投影；gate 缺失/异常视为关闭。"""
        gate = self._profile_gate
        if gate is None:
            return False
        try:
            return bool(gate())
        except Exception:
            return False

    def set_entity_gate(self, gate: Any = None) -> None:
        """注入实体/图谱索引开关读取器；None 表示关闭。"""
        self._entity_gate = gate

    def _entity_enabled(self) -> bool:
        """当前是否启用实体/图谱索引；gate 缺失/异常视为关闭。"""
        gate = self._entity_gate
        if gate is None:
            return False
        try:
            return bool(gate())
        except Exception:
            return False

    def _run_savepoint(
        self, conn: sqlite3.Connection, name: str, action: Any
    ) -> bool:
        """在调用方事务内执行派生写入；失败只回滚保存点并告警。"""
        conn.execute(f"SAVEPOINT {name}")
        try:
            action()
        except Exception as exc:
            with suppress(sqlite3.DatabaseError):
                conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
            with suppress(sqlite3.DatabaseError):
                conn.execute(f"RELEASE SAVEPOINT {name}")
            logger.warning(
                "[ActiveReply] 派生数据写入失败（记忆已写入，待回填修复）| %s: %s",
                name,
                exc,
            )
            return False
        conn.execute(f"RELEASE SAVEPOINT {name}")
        return True

    def _write_atom_savepoint(
        self, conn: sqlite3.Connection, memory_id: int
    ) -> None:
        """在调用方事务内写派生数据（Atom/Profile/实体图谱，SAVEPOINT 降级）。

        派生数据写入失败只回滚对应保存点并告警，记忆写入照常提交，由回填
        收敛，避免新引擎故障阻断消息主流程。
        """
        if not self.store_compatible:
            return
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return
        if target <= 0:
            return
        atom_ready = False
        if self._atom_enabled():
            atom_ready = self._run_savepoint(
                conn, "atom_write", lambda: self._upsert_atom_locked(conn, target)
            )
        if self._profile_enabled():
            self._run_savepoint(
                conn, "profile_write", lambda: self._apply_profile_locked(conn, target)
            )
        if atom_ready and self._entity_enabled():
            self._run_savepoint(
                conn, "entity_write", lambda: self._sync_entity_graph_locked(conn, target)
            )

    def _upsert_atom_locked(
        self,
        conn: sqlite3.Connection,
        memory_id: int,
        *,
        counts: dict[str, int] | None = None,
    ) -> bool:
        """在事务内为一条记忆 upsert Atom 与 Evidence；父行不存在返回 False。

        ``counts`` 传入时累计 atom_created / atom_updated / evidence_inserted，
        供回填统计使用；正常写入路径不传。
        """
        row = conn.execute(
            "SELECT id, content, kind, confidence, importance, memory_time,"
            " valid_until, archived, superseded_by, group_scope, memory_type,"
            " source_time, source_msg_id, extra_metadata"
            " FROM memories WHERE id = ?",
            (int(memory_id),),
        ).fetchone()
        if row is None:
            return False
        atom_exists = (
            conn.execute(
                "SELECT 1 FROM memory_atoms WHERE memory_id = ?", (int(row["id"]),)
            ).fetchone()
            is not None
        )
        metadata = self._parse_metadata(row["extra_metadata"])
        payload = memory_atom.build_atom_payload(
            memory_id=int(row["id"]),
            content=row["content"],
            kind=row["kind"],
            confidence=row["confidence"],
            importance=row["importance"],
            memory_time=row["memory_time"],
            valid_until=row["valid_until"],
            archived=row["archived"],
            superseded_by=row["superseded_by"],
            scope=row["group_scope"],
            memory_type=row["memory_type"],
            source_time=row["source_time"] or None,
            extra_metadata=metadata,
        )
        parent = int(payload["parent_memory_id"])
        if parent != int(row["id"]):
            exists = conn.execute(
                "SELECT 1 FROM memories WHERE id = ?", (parent,)
            ).fetchone()
            if exists is None:
                payload["parent_memory_id"] = int(row["id"])
        now = time.time()
        conn.execute(
            "INSERT INTO memory_atoms("
            "memory_id, parent_memory_id, scope_id, memory_type, persona_id,"
            " subject_entity_id, atom_type, content, normalized_content,"
            " content_hash, grams, confidence, importance, event_time, valid_from,"
            " valid_until, expires_at, status, created_at, updated_at, metadata_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(memory_id) DO UPDATE SET"
            " parent_memory_id = excluded.parent_memory_id,"
            " scope_id = excluded.scope_id,"
            " memory_type = excluded.memory_type,"
            " atom_type = excluded.atom_type,"
            " content = excluded.content,"
            " normalized_content = excluded.normalized_content,"
            " content_hash = excluded.content_hash,"
            " grams = excluded.grams,"
            " confidence = excluded.confidence,"
            " importance = excluded.importance,"
            " event_time = excluded.event_time,"
            " valid_from = excluded.valid_from,"
            " valid_until = excluded.valid_until,"
            " expires_at = excluded.expires_at,"
            " status = excluded.status,"
            " updated_at = excluded.updated_at,"
            " metadata_json = excluded.metadata_json",
            (
                int(row["id"]),
                payload["parent_memory_id"],
                payload["scope_id"],
                payload["memory_type"],
                payload["persona_id"],
                payload["subject_entity_id"],
                payload["atom_type"],
                payload["content"],
                payload["normalized_content"],
                payload["content_hash"],
                self._build_grams(payload["content"]),
                payload["confidence"],
                payload["importance"],
                payload["event_time"],
                payload["valid_from"],
                payload["valid_until"],
                payload["expires_at"],
                payload["status"],
                now,
                now,
                payload["metadata_json"],
            ),
        )
        atom_row = conn.execute(
            "SELECT id FROM memory_atoms WHERE memory_id = ?", (int(row["id"]),)
        ).fetchone()
        if atom_row is None:
            return False
        atom_id = int(atom_row["id"])
        for evidence in memory_evidence.build_evidence_payloads(
            memory_id=int(row["id"]),
            content=row["content"],
            source_msg_id=row["source_msg_id"] or "",
            source_time=row["source_time"] or None,
            confidence=row["confidence"],
            extra_metadata=metadata,
        ):
            cursor = conn.execute(
                "INSERT OR IGNORE INTO memory_evidence("
                "atom_id, memory_id, source_type, source_ref, source_time,"
                " evidence_excerpt, evidence_hash, confidence, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    atom_id,
                    int(row["id"]),
                    evidence["source_type"],
                    evidence["source_ref"],
                    evidence["source_time"],
                    evidence["evidence_excerpt"],
                    evidence["evidence_hash"],
                    evidence["confidence"],
                    now,
                ),
            )
            if counts is not None:
                counts["evidence_inserted"] = counts.get("evidence_inserted", 0) + max(
                    0, int(cursor.rowcount or 0)
                )
        if counts is not None:
            key = "atoms_updated" if atom_exists else "atoms_created"
            counts[key] = counts.get(key, 0) + 1
        return True

    # ------------------------------------------------------------------ #
    # Profile 投影（r9 / 规格 5.2-5.4、7）
    # ------------------------------------------------------------------ #
    def _apply_profile_locked(self, conn: sqlite3.Connection, memory_id: int) -> None:
        """在事务内用规则化候选更新 Profile（低置信进 pending，版本递增）。"""
        from . import memory_profile

        row = conn.execute(
            "SELECT id, content, kind, confidence, group_scope FROM memories"
            " WHERE id = ?",
            (int(memory_id),),
        ).fetchone()
        if row is None:
            return
        candidates = memory_profile.build_profile_candidates(
            memory_id=int(row["id"]),
            content=str(row["content"] or ""),
            kind=str(row["kind"] or "fact"),
            confidence=float(row["confidence"] or 0.0),
        )
        if not candidates:
            return
        scope = str(row["group_scope"] or "")
        now = time.time()
        profile_row = conn.execute(
            "SELECT id, profile_json, version FROM memory_profiles WHERE scope_id = ?",
            (scope,),
        ).fetchone()
        if profile_row is None:
            conn.execute(
                "INSERT INTO memory_profiles(scope_id, persona_id, profile_json,"
                " version, created_at, updated_at) VALUES (?, NULL, '{}', 0, ?, ?)",
                (scope, now, now),
            )
            profile_row = conn.execute(
                "SELECT id, profile_json, version FROM memory_profiles"
                " WHERE scope_id = ?",
                (scope,),
            ).fetchone()
        profile_id = int(profile_row["id"])
        version = int(profile_row["version"] or 0)
        profile = self._parse_metadata(profile_row["profile_json"])
        for candidate in candidates:
            pending_reason = str(candidate.get("pending_reason") or "")
            evidence_ids = [int(candidate.get("evidence_memory_id") or 0)]
            if pending_reason:
                conn.execute(
                    "INSERT OR IGNORE INTO memory_profile_pending("
                    "scope_id, persona_id, operation, section, field_path,"
                    " proposed_value_json, evidence_ids_json, confidence,"
                    " pending_reason, status, created_at) "
                    "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                    (
                        scope,
                        str(candidate.get("operation") or ""),
                        str(candidate.get("section") or ""),
                        str(candidate.get("field_path") or ""),
                        json.dumps(candidate.get("value"), ensure_ascii=False),
                        json.dumps(evidence_ids, ensure_ascii=False),
                        float(candidate.get("confidence") or 0.0),
                        pending_reason,
                        now,
                    ),
                )
                continue
            profile, change = memory_profile.apply_profile_update(profile, candidate)
            version += 1
            conn.execute(
                "UPDATE memory_profiles SET profile_json = ?, version = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(profile, ensure_ascii=False), version, now, profile_id),
            )
            conn.execute(
                "INSERT INTO memory_profile_history("
                "profile_id, version, operation, section, field_path,"
                " old_value_json, new_value_json, evidence_ids_json,"
                " confidence, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    profile_id,
                    version,
                    str(change.get("operation") or ""),
                    str(change.get("section") or ""),
                    str(change.get("field_path") or ""),
                    str(change.get("old_value_json") or "null"),
                    str(change.get("new_value_json") or "null"),
                    json.dumps(evidence_ids, ensure_ascii=False),
                    float(candidate.get("confidence") or 0.0),
                    "rule_projection",
                    now,
                ),
            )

    def profile_get(self, scope: str) -> dict[str, Any] | None:
        """返回某作用域的当前 Profile（含版本），不存在返回 None。"""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, scope_id, profile_json, version, updated_at"
                " FROM memory_profiles WHERE scope_id = ?",
                (str(scope or ""),),
            ).fetchone()
        if row is None:
            return None
        return {
            "scope_id": str(row["scope_id"] or ""),
            "version": int(row["version"] or 0),
            "updated_at": float(row["updated_at"] or 0.0),
            "profile": self._parse_metadata(row["profile_json"]),
        }

    def profile_compact(self, scope: str, *, max_items: int = 12) -> list[str]:
        """返回某作用域 Profile 的紧凑注入行（空/不存在返回 []）。"""
        from . import memory_profile

        data = self.profile_get(scope)
        if data is None:
            return []
        return memory_profile.compact_profile(data["profile"], max_items=max_items)

    def profile_stats(self) -> dict[str, Any]:
        """返回 Profile 数量与 Pending 统计（诊断用）。"""
        with closing(self._connect()) as conn:
            profiles = int(
                conn.execute("SELECT COUNT(*) FROM memory_profiles").fetchone()[0]
            )
            history = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_profile_history"
                ).fetchone()[0]
            )
            pending = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_profile_pending"
                    " WHERE status = 'pending'"
                ).fetchone()[0]
            )
        return {"profiles": profiles, "history": history, "pending": pending}

    # ------------------------------------------------------------------ #
    # 实体 / 图谱索引（r9 / 规格 5.6、11）
    # ------------------------------------------------------------------ #
    def _sync_entity_graph_locked(
        self, conn: sqlite3.Connection, memory_id: int
    ) -> None:
        """在事务内从 Atom + 父记忆构建实体/别名/关联与关系边（幂等）。"""
        from . import memory_entity, memory_graph

        atom_row = conn.execute(
            "SELECT id, scope_id, atom_type FROM memory_atoms WHERE memory_id = ?",
            (int(memory_id),),
        ).fetchone()
        if atom_row is None:
            return
        memory_row = conn.execute(
            "SELECT entities, extra_metadata, group_scope FROM memories"
            " WHERE id = ?",
            (int(memory_id),),
        ).fetchone()
        if memory_row is None:
            return
        atom_id = int(atom_row["id"])
        scope = str(atom_row["scope_id"] or memory_row["group_scope"] or "")
        entities = self._parse_entities(memory_row["entities"])
        metadata = self._parse_metadata(memory_row["extra_metadata"])
        participants = (
            metadata.get("participant_identities")
            or metadata.get("participants")
            or []
        )
        payloads = memory_entity.build_entity_payloads(
            atom_id=atom_id,
            memory_id=int(memory_id),
            scope_id=scope,
            entities=entities,
            participants=participants,
        )
        if not payloads:
            return
        now = time.time()
        for entity in payloads:
            conn.execute(
                "INSERT INTO memory_entities("
                "scope_id, name, canonical_name, entity_type, created_at"
                ") VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(scope_id, canonical_name) DO UPDATE SET"
                " name = excluded.name",
                (
                    scope,
                    str(entity.get("name") or ""),
                    str(entity.get("canonical_name") or ""),
                    str(entity.get("entity_type") or "topic"),
                    now,
                ),
            )
            entity_row = conn.execute(
                "SELECT id FROM memory_entities WHERE scope_id = ?"
                " AND canonical_name = ?",
                (scope, str(entity.get("canonical_name") or "")),
            ).fetchone()
            if entity_row is None:
                continue
            entity_id = int(entity_row["id"])
            for alias in memory_entity.build_alias_payloads([entity]):
                conn.execute(
                    "INSERT OR IGNORE INTO memory_entity_aliases("
                    "entity_id, alias, created_at) VALUES (?, ?, ?)",
                    (entity_id, str(alias.get("alias") or ""), now),
                )
            conn.execute(
                "INSERT OR IGNORE INTO memory_atom_entities("
                "atom_id, entity_id, memory_id, confidence, created_at"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    atom_id,
                    entity_id,
                    int(memory_id),
                    float(entity.get("confidence") or 0.8),
                    now,
                ),
            )
        edges = memory_graph.build_graph_edge_payloads(
            atom_id=atom_id,
            memory_id=int(memory_id),
            scope_id=scope,
            atom_type=str(atom_row["atom_type"] or "factual"),
            entity_payloads=payloads,
            participants=participants,
        )
        for edge in edges:
            conn.execute(
                "INSERT OR IGNORE INTO memory_graph_edges("
                "scope_id, source_type, source_id, relation, target_type,"
                " target_id, source_atom_id, confidence, status, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    scope,
                    str(edge.get("source_type") or "atom"),
                    str(edge.get("source_id") or ""),
                    str(edge.get("relation") or "about"),
                    str(edge.get("target_type") or "entity"),
                    str(edge.get("target_id") or ""),
                    int(edge.get("source_atom_id") or atom_id),
                    float(edge.get("confidence") or 0.8),
                    str(edge.get("status") or "active"),
                    now,
                ),
            )

    def entity_stats(self) -> dict[str, Any]:
        """返回实体/别名/关联/图谱边计数（诊断用）。"""
        with closing(self._connect()) as conn:
            entities = int(
                conn.execute("SELECT COUNT(*) FROM memory_entities").fetchone()[0]
            )
            aliases = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_entity_aliases"
                ).fetchone()[0]
            )
            links = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_atom_entities"
                ).fetchone()[0]
            )
            edges = int(
                conn.execute("SELECT COUNT(*) FROM memory_graph_edges").fetchone()[0]
            )
        return {
            "entities": entities,
            "aliases": aliases,
            "atom_entities": links,
            "graph_edges": edges,
        }

    def search_graph_atoms(
        self,
        query: str,
        *,
        group_scope: str = "",
        scope_mode: str = "exact",
        limit: int = 20,
        scope_filter: ScopeFilter | None = None,
    ) -> list[dict[str, Any]]:
        """按查询中的实体名做图谱影子召回（只读，供 Trace 使用）。"""
        from . import memory_graph

        names = memory_graph.build_query_entity_candidates(query)
        if not names:
            return []
        now = time.time()
        placeholders = ",".join("?" for _ in names)
        where = [
            "a.status = 'active'",
            "m.archived = 0",
            "m.superseded_by IS NULL",
            "(m.valid_until IS NULL OR m.valid_until >= ?)",
            f"(e.canonical_name IN ({placeholders})"
            f" OR EXISTS (SELECT 1 FROM memory_entity_aliases al"
            f" WHERE al.entity_id = e.id AND al.alias IN ({placeholders})))",
        ]
        params: list[Any] = [now, *names, *names]
        if scope_filter is not None:
            clause, values = scope_filter.clause("m")
            where.append(clause)
            params.extend(values)
        else:
            scope = str(group_scope or "").strip()
            if scope:
                where.append("m.group_scope = ?")
                params.append(scope)
            elif str(scope_mode).strip().lower() == "exact":
                where.append("m.group_scope = ''")
        params.append(max(1, int(limit)))
        sql = (
            "SELECT DISTINCT a.memory_id, a.id AS atom_id, e.id AS entity_id,"
            " e.canonical_name, e.entity_type, a.parent_memory_id,"
            " ae.confidence AS confidence"
            " FROM memory_entities e"
            " JOIN memory_atom_entities ae ON ae.entity_id = e.id"
            " JOIN memory_atoms a ON a.id = ae.atom_id"
            " JOIN memories m ON m.id = a.memory_id"
            " WHERE " + " AND ".join(where) + " LIMIT ?"
        )
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.DatabaseError as exc:
            logger.warning("[ActiveReply] 图谱影子检索失败: %s", exc)
            return []
        return [
            {
                "memory_id": int(row["memory_id"]),
                "atom_id": int(row["atom_id"]),
                "parent_memory_id": int(row["parent_memory_id"] or 0),
                "entity_id": int(row["entity_id"]),
                "canonical_name": str(row["canonical_name"] or ""),
                "entity_type": str(row["entity_type"] or ""),
                "confidence": float(row["confidence"] or 0.0),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # Atom 生命周期与计数（r9 / 规格 8.2、8.3）
    # ------------------------------------------------------------------ #
    def sweep_atoms(self, now: float | None = None) -> dict[str, int]:
        """按父记忆/有效期刷新 Atom 状态（active/dormant/expired）。"""
        if not self.store_compatible:
            return {"expired": 0, "dormant": 0, "revived": 0}
        ts = time.time() if now is None else float(now)
        with self._lock, closing(self._connect()) as conn, conn:
            expired = conn.execute(
                "UPDATE memory_atoms SET status = 'expired', updated_at = ?"
                " WHERE status = 'active' AND valid_until IS NOT NULL"
                " AND valid_until < ?",
                (ts, ts),
            ).rowcount
            dormant = conn.execute(
                "UPDATE memory_atoms SET status = 'dormant', updated_at = ?"
                " WHERE status = 'active' AND EXISTS ("
                "SELECT 1 FROM memories m WHERE m.id = memory_atoms.memory_id"
                " AND m.archived = 1)",
                (ts,),
            ).rowcount
            revived = conn.execute(
                "UPDATE memory_atoms SET status = 'active', updated_at = ?"
                " WHERE status IN ('dormant', 'expired') AND EXISTS ("
                "SELECT 1 FROM memories m WHERE m.id = memory_atoms.memory_id"
                " AND m.archived = 0 AND (m.valid_until IS NULL"
                " OR m.valid_until >= ?))"
                " AND (valid_until IS NULL OR valid_until >= ?)",
                (ts, ts, ts),
            ).rowcount
        return {
            "expired": int(expired or 0),
            "dormant": int(dormant or 0),
            "revived": int(revived or 0),
        }

    def bump_atom_counters(
        self,
        memory_ids: list[int],
        *,
        injected: int = 0,
        candidate: int = 0,
        deep_read: int = 0,
    ) -> int:
        """按记忆 ID 批量累加 Atom 四类计数（只增，失败不影响主流程）。"""
        ids = sorted({int(item) for item in memory_ids or [] if int(item) > 0})
        if not ids or not (injected or candidate or deep_read):
            return 0
        fields: list[str] = []
        values: list[int] = []
        for column, delta in (
            ("injected_count", injected),
            ("candidate_hit_count", candidate),
            ("deep_read_count", deep_read),
        ):
            if delta:
                fields.append(f"{column} = {column} + ?")
                values.append(int(delta))
        if not fields:
            return 0
        now = time.time()
        placeholders = ",".join("?" for _ in ids)
        sql = (
            f"UPDATE memory_atoms SET {', '.join(fields)}, updated_at = ?"
            f" WHERE memory_id IN ({placeholders})"
        )
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                cursor = conn.execute(sql, (*values, now, *ids))
                return max(0, int(cursor.rowcount or 0))
        except sqlite3.DatabaseError as exc:
            logger.debug("[ActiveReply] Atom 计数更新失败: %s", exc)
            return 0

    # ------------------------------------------------------------------ #
    # Atom 历史回填（v1.1.0 r8 C5 / M1）
    # ------------------------------------------------------------------ #
    def atom_backfill_state(self) -> dict[str, Any]:
        """返回 Atom 回填进度：版本、游标、完成时间与最近一次统计。"""
        return {
            "version": self._safe_int(self.get_meta(_ATOM_BACKFILL_VERSION_KEY), 0),
            "cursor": self._safe_int(self.get_meta(_ATOM_BACKFILL_CURSOR_KEY), 0),
            "done_at": self._safe_float(
                self.get_meta(_ATOM_BACKFILL_DONE_AT_KEY), 0.0
            ),
            "stats": self._parse_metadata(self.get_meta(_ATOM_BACKFILL_STATS_KEY)),
        }

    def atom_stats(self) -> dict[str, Any]:
        """返回 Atom/Evidence 计数与一致性指标（诊断接口用，只读）。"""
        with closing(self._connect()) as conn:
            atoms = int(
                conn.execute("SELECT COUNT(*) FROM memory_atoms").fetchone()[0]
            )
            evidence = int(
                conn.execute("SELECT COUNT(*) FROM memory_evidence").fetchone()[0]
            )
            memories = int(
                conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            )
            orphans = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_atoms a "
                    "LEFT JOIN memories m ON m.id = a.memory_id WHERE m.id IS NULL"
                ).fetchone()[0]
            )
            parent_missing = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_atoms a "
                    "LEFT JOIN memories m ON m.id = a.parent_memory_id "
                    "WHERE m.id IS NULL"
                ).fetchone()[0]
            )
            scope_mismatch = int(
                conn.execute(
                    "SELECT COUNT(*) FROM memory_atoms a "
                    "JOIN memories m ON m.id = a.memory_id "
                    "WHERE a.scope_id != COALESCE(m.group_scope, '') "
                    "OR a.memory_type != COALESCE(m.memory_type, 'group')"
                ).fetchone()[0]
            )
            fts_rows = self._atom_fts_index_row_count(conn) or 0
        return {
            "memories": memories,
            "atoms": atoms,
            "evidence": evidence,
            "orphans": orphans,
            "parent_missing": parent_missing,
            "scope_mismatch": scope_mismatch,
            "fts_enabled": bool(self.atom_fts_enabled),
            "fts_rows": fts_rows,
        }

    def backfill_atoms(
        self,
        *,
        dry_run: bool = False,
        batch_size: int = _ATOM_BACKFILL_BATCH,
        max_batches: int = _ATOM_BACKFILL_MAX_BATCHES,
        resync: bool = False,
    ) -> dict[str, Any]:
        """为历史记忆补齐/刷新 Atom 与 Evidence（M1 回填，可中断续跑）。

        - ``dry_run``：只统计将创建数量，不写库、不推进游标；
        - ``resync``：从 id=0 全量重扫（upsert，不重复），用于修复不一致；
        - 每批独立事务；游标写 ``plugin_meta``，中断后下次从游标继续；
        - 首次 apply（version=0）前强制备份，失败则中止且不写任何数据。
        """
        if not self.store_compatible:
            return {"dry_run": bool(dry_run), "error": "store_readonly", "done": False}
        size = max(1, min(500, int(batch_size or _ATOM_BACKFILL_BATCH)))
        batches = max(1, min(_ATOM_BACKFILL_MAX_BATCHES, int(max_batches or 1)))
        state = self.atom_backfill_state()
        if (
            not dry_run
            and not resync
            and int(state["version"] or 0) == 0
            and self._backup_database("atom-v1") is None
        ):
            logger.error("[ActiveReply] Atom 回填前备份失败，已中止")
            return {"dry_run": False, "error": "backup_failed", "done": False}
        cursor = 0 if resync else int(state["cursor"] or 0)
        scanned = 0
        counts: dict[str, int] = {
            "atoms_created": 0,
            "atoms_updated": 0,
            "evidence_inserted": 0,
        }
        errors = 0
        for _ in range(batches):
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT id FROM memories WHERE id > ? ORDER BY id LIMIT ?",
                    (cursor, size),
                ).fetchall()
                ids = [int(row["id"]) for row in rows]
                if not ids:
                    break
                existing = self._existing_atom_ids(conn, ids)
            scanned += len(ids)
            if dry_run:
                missing = [item for item in ids if item not in existing]
                counts["atoms_created"] += len(missing)
                counts["evidence_inserted"] += len(missing)
            else:
                batch_counts: dict[str, int] = {}
                failed = 0
                with self._lock, closing(self._connect()) as conn, conn:
                    for memory_id in ids:
                        try:
                            if not self._upsert_atom_locked(
                                conn, memory_id, counts=batch_counts
                            ):
                                failed += 1
                                continue
                            if self._profile_enabled():
                                self._apply_profile_locked(conn, memory_id)
                            if self._entity_enabled():
                                self._sync_entity_graph_locked(conn, memory_id)
                        except sqlite3.DatabaseError as exc:
                            failed += 1
                            logger.warning(
                                "[ActiveReply] Atom 回填单条失败 id=%s: %s",
                                memory_id,
                                exc,
                            )
                errors += failed
                for key in counts:
                    counts[key] += int(batch_counts.get(key, 0))
                self.set_meta(_ATOM_BACKFILL_CURSOR_KEY, str(ids[-1]))
            cursor = ids[-1]
        stats = {
            "scanned": scanned,
            **counts,
            "errors": errors,
            "last_run_at": round(time.time(), 3),
            "dry_run": bool(dry_run),
            "resync": bool(resync),
        }
        remaining = self._remaining_memory_count(cursor)
        finished = remaining == 0
        if not dry_run:
            self.set_meta(_ATOM_BACKFILL_VERSION_KEY, str(_ATOM_BACKFILL_VERSION))
            self.set_meta(
                _ATOM_BACKFILL_STATS_KEY, json.dumps(stats, ensure_ascii=False)
            )
            if finished:
                self.set_meta(_ATOM_BACKFILL_DONE_AT_KEY, f"{time.time():.3f}")
        return {
            "dry_run": bool(dry_run),
            "scanned": scanned,
            "atoms_created": counts["atoms_created"],
            "atoms_updated": counts["atoms_updated"],
            "evidence_inserted": counts["evidence_inserted"],
            "errors": errors,
            "cursor": cursor,
            "done": bool(finished),
            "remaining": remaining,
        }

    @staticmethod
    def _existing_atom_ids(
        conn: sqlite3.Connection, ids: list[int]
    ) -> set[int]:
        """返回给定记忆 ID 中已存在 Atom 的集合（dry-run 统计用）。"""
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT memory_id FROM memory_atoms "
            f"WHERE memory_id IN ({placeholders})",
            ids,
        ).fetchall()
        return {int(row["memory_id"]) for row in rows}

    def _remaining_memory_count(self, cursor: int) -> int:
        """返回游标之后仍有待回填的记忆条数。"""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE id > ?", (int(cursor),)
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def add_memory(
        self,
        *,
        content: str,
        embedding: list[float],
        role_ids: list[str],
        memory_time: float | None = None,
        group_scope: str = "",
        group_id: str = "",
        platform_id: str = "",
        extra_metadata: dict[str, Any] | None = None,
        memory_type: str = "group",
        sender_id: str = "",
        sender_role: str = "member",
        source_msg_id: str = "",
        source_time: float | None = None,
        importance: float = IMPORTANCE_DEFAULT,
        kind: str = "fact",
        entities: list[str] | None = None,
        valid_until: float | None = None,
        confidence: float = 0.5,
        source_batch: str = "",
    ) -> int:
        """持久化一条记忆及其角色关联，并返回新记录 ID。

        正文、角色列表和 embedding 必须非空；记忆时间支持秒或毫秒。主表行
        与角色关联写入同一个 SQLite 事务，任一 SQL 操作失败时事务会回滚，
        避免留下没有关联角色或关联指向无效记忆的半成品。

        Args:
            content: 记忆正文；保存前去除首尾空白。
            embedding: 正文对应的数值向量；其维度随记录一起存储。
            role_ids: 与这条记忆相关的用户/角色 ID；空值会在写库前拒绝。
            memory_time: 记忆实际发生时间；省略时使用当前 Unix 秒时间。
            group_scope: 规范化群范围；空字符串表示全局记忆。
            group_id: 群号，用于结构化过滤及后台列表展示。
            platform_id: 平台标识，用于区分跨平台的同号群。
            extra_metadata: 来源、置信度等扩展信息，非字典输入不会被保存。

        Returns:
            SQLite 自动分配的正整数主键。

        Raises:
            ValueError: 正文、角色集合或 embedding 为空。
        """
        # 校验正文、角色与 embedding 后，在同一事务写入主记录和角色关联。
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("content 不能为空")
        clean_roles = self._normalize_role_ids(role_ids)
        if not clean_roles:
            raise ValueError("至少需要一个 role_id")
        if not embedding:
            raise ValueError("embedding 不能为空")

        vector = [float(value) for value in embedding]
        raw_time = float(memory_time) if memory_time is not None else time.time()
        timestamp, _ = self._normalize_timestamp(raw_time)
        now = time.time()
        metadata = extra_metadata if isinstance(extra_metadata, dict) else {}
        clean_entities = [
            str(item).strip()
            for item in (entities or [])
            if str(item).strip() and len(str(item).strip()) >= 2
        ][:8]
        clean_kind = str(kind or "fact").strip().lower()
        if clean_kind not in {"fact", "preference", "plan", "episode", "relation", "experience"}:
            clean_kind = "fact"

        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO memories (
                    content, embedding, embedding_dim, memory_time,
                    group_scope, group_id, platform_id, extra_metadata,
                    created_at, updated_at, memory_type, sender_id, sender_role,
                    source_msg_id, source_time, importance,
                    embedding_blob, embedding_norm, grams,
                    kind, entities, valid_until, confidence, source_batch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_content,
                    # 向量只存 BLOB；JSON 列留空串，仅供旧库/第三方读取回退。
                    "",
                    len(vector),
                    timestamp,
                    str(group_scope or "").strip(),
                    str(group_id or "").strip(),
                    str(platform_id or "").strip(),
                    json.dumps(metadata, ensure_ascii=False),
                    now,
                    now,
                    str(memory_type or "group"),
                    str(sender_id or "").strip(),
                    str(sender_role or "member"),
                    str(source_msg_id or "").strip(),
                    float(source_time or timestamp),
                    max(0.0, min(IMPORTANCE_MAX, float(importance))),
                    self._encode_vector(vector),
                    math.sqrt(sum(value * value for value in vector)),
                    self._build_grams(" ".join([clean_content, *clean_entities])),
                    clean_kind,
                    json.dumps(clean_entities, ensure_ascii=False),
                    float(valid_until) if valid_until else None,
                    max(0.0, min(1.0, float(confidence))),
                    str(source_batch or ""),
                ),
            )
            memory_id = int(cursor.lastrowid or 0)
            conn.executemany(
                "INSERT OR IGNORE INTO memory_roles(memory_id, role_id) VALUES (?, ?)",
                [(memory_id, role_id) for role_id in clean_roles],
            )
            self._write_atom_savepoint(conn, memory_id)
            return memory_id

    def filter_recallable_ids(
        self, memory_ids: list[int], now: float | None = None
    ) -> set[int]:
        """返回仍然可召回的 ID（未归档、未失效、TTL 未过期）。"""
        ids: list[int] = []
        for raw in memory_ids or []:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > 0:
                ids.append(value)
        if not ids:
            return set()
        current = time.time() if now is None else float(now)
        placeholders = ",".join("?" for _ in ids)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT id FROM memories WHERE id IN ({placeholders}) "
                "AND archived = 0 AND superseded_by IS NULL "
                "AND (valid_until IS NULL OR valid_until >= ?)",
                [*ids, current],
            ).fetchall()
        return {int(row["id"]) for row in rows}

    def get_memory(self, memory_id: int) -> dict[str, Any] | None:
        """按主键读取完整记忆；无效 ID 或记录不存在时返回 None。"""
        # 按主键取一条完整记忆；无效 ID 或不存在时返回 None。
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return None
        if target <= 0:
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?", (target,)
            ).fetchone()
            if not row:
                return None
            role_rows = conn.execute(
                "SELECT role_id FROM memory_roles WHERE memory_id = ? ORDER BY role_id",
                (target,),
            ).fetchall()
        return self._row_to_item(row, [str(r["role_id"]) for r in role_rows])

    def _stale_archive_candidates(
        self,
        *,
        days: float = 30.0,
        max_importance: float = 3.0,
        decay_enable: bool = True,
        decay_rate: float = 0.01,
        decay_floor: float = 0.5,
        access_window_days: float = 30.0,
        access_max_count: int = 10,
        protected: float = IMPORTANCE_MAX,
    ) -> list[int]:
        """返回「低价值将归档」筛选命中的记忆 ID（r3.3m）。

        与 ``archive_stale`` 完全同口径：先 SQL 粗筛原始 importance，再用
        ``compute_effective_importance`` 精筛有效重要性 <= 阈值，最后校验
        最后活跃时间超过 ``days``。最多扫描 2000 条，避免大库全表读。
        """
        now = time.time()
        threshold = self._safe_float(max_importance, 3.0)
        cutoff = now - max(1.0, self._safe_float(days, 30.0)) * 86400
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, importance, confidence, created_at, last_access, "
                "access_count, decay_reset_at FROM memories "
                "WHERE archived = 0 ORDER BY id LIMIT 2000",
            ).fetchall()
        ids: list[int] = []
        for row in rows:
            importance = self._safe_float(row["importance"], IMPORTANCE_DEFAULT)
            # 与 archive_stale 原行为一致：异常/越界值先夹到 0–10 再判断。
            effective = max(0.0, min(IMPORTANCE_MAX, importance))
            if decay_enable:
                effective = compute_effective_importance(
                    importance=importance,
                    confidence=self._safe_float(row["confidence"], 0.5),
                    created_at=self._safe_float(row["created_at"], 0.0),
                    last_access=self._safe_float(row["last_access"], 0.0),
                    access_count=self._safe_int(row["access_count"], 0),
                    decay_reset_at=self._safe_float(row["decay_reset_at"], 0.0),
                    now=now,
                    decay_rate=self._safe_float(decay_rate, 0.01),
                    decay_floor=self._safe_float(decay_floor, 0.5),
                    access_window_days=self._safe_float(access_window_days, 30.0),
                    access_max_count=self._safe_int(access_max_count, 10),
                    protected=self._safe_float(protected, IMPORTANCE_MAX),
                )
            if effective > threshold:
                continue
            last_touch = (
                self._safe_float(row["last_access"], 0.0)
                or self._safe_float(row["decay_reset_at"], 0.0)
                or self._safe_float(row["created_at"], 0.0)
            )
            if last_touch >= cutoff:
                continue
            ids.append(int(row["id"]))
        return ids

    def find_atoms_by_episode(
        self, episode_id: int, limit: int = 500
    ) -> list[dict[str, Any]]:
        """按 episode_id 定向查询原子记忆，避免只扫全库最近 200 条。"""
        try:
            linked = int(episode_id)
        except (TypeError, ValueError):
            return []
        if linked <= 0:
            return []
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT m.* FROM memories m "
                "WHERE json_valid(m.extra_metadata) "
                "AND CAST(json_extract(m.extra_metadata, '$.episode_id') AS INTEGER) = ? "
                "ORDER BY m.id LIMIT ?",
                (linked, max(1, min(500, int(limit)))),
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
        roles_map = self._roles_map(ids)
        return [
            self._row_to_item(row, roles_map.get(int(row["id"]), []))
            for row in rows
        ]

    def _append_memory_match_filters(
        self,
        where: list[str],
        params: list[Any],
        *,
        keyword: str,
        group_scope: str,
        role_id: str,
        memory_type: str,
        kind: str,
    ) -> None:
        """追加关键词、群范围、角色、来源类型与记忆类型过滤条件。"""
        keyword = str(keyword or "").strip()
        if keyword:
            # F54：转义 LIKE 通配符，避免用户搜 %/_ 时全表命中。
            escaped = (
                keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            where.append(
                "(m.content LIKE ? ESCAPE '\\' OR CAST(m.id AS TEXT) LIKE ? ESCAPE '\\')"
            )
            params.extend([f"%{escaped}%", f"%{escaped}%"])
        group_scope = str(group_scope or "").strip()
        if group_scope == "__global__":
            # r3.3j：控制台「群范围=全局」筛选只看全局层（group_scope 为空）。
            where.append("m.group_scope = ''")
        elif group_scope:
            where.append("m.group_scope = ?")
            params.append(group_scope)
        role_id = str(role_id or "").strip()
        if role_id:
            where.append(
                "EXISTS (SELECT 1 FROM memory_roles r "
                "WHERE r.memory_id = m.id AND r.role_id = ?)"
            )
            params.append(role_id)
        memory_type = str(memory_type or "").strip()
        if memory_type == "unknown":
            # r3.3m：控制台「未知来源」筛选匹配非 personal/group/private 的旧数据。
            where.append("m.memory_type NOT IN ('personal', 'group', 'private')")
        elif memory_type:
            where.append("m.memory_type = ?")
            params.append(memory_type)
        kind = str(kind or "").strip().lower()
        if kind in {"fact", "episode", "plan", "preference", "relation", "experience"}:
            where.append("m.kind = ?")
            params.append(kind)

    def _append_memory_visibility_filters(
        self,
        where: list[str],
        params: list[Any],
        *,
        needs_review: bool,
        quality: str,
        origin: str,
        identity: str,
    ) -> None:
        """追加复核、质量闸门、可见性口径与身份过滤条件。"""
        if needs_review:
            where.append(
                "CASE WHEN json_valid(m.extra_metadata) THEN "
                "json_extract(m.extra_metadata, '$.kind_needs_review') = 1 "
                "ELSE 0 END"
            )
        # r5 PR-07：质量闸门筛选；low 由抽取侧写入 extra_metadata.quality。
        quality = str(quality or "").strip().lower()
        if quality == "low":
            where.append(
                "CASE WHEN json_valid(m.extra_metadata) THEN "
                "json_extract(m.extra_metadata, '$.quality') = 'low' "
                "ELSE 0 END"
            )
        elif quality in {"normal", "ok"}:
            where.append(
                "(CASE WHEN json_valid(m.extra_metadata) THEN "
                "COALESCE(json_extract(m.extra_metadata, '$.quality'), '') "
                "ELSE '' END) <> 'low'"
            )
        # r5 PR-08：按可见性口径筛选（与 ScopeFilter / scope_stats 同一口径）。
        origin = str(origin or "").strip().lower()
        if origin == "private":
            where.append("instr(lower(m.group_scope), ':private:') > 0")
        elif origin == "session":
            where.append(
                "m.group_scope <> '' AND instr(lower(m.group_scope), ':private:') = 0"
            )
        elif origin == "global":
            where.append(
                "m.group_scope = '' AND NOT EXISTS ("
                "SELECT 1 FROM memory_roles r WHERE r.memory_id = m.id)"
            )
        elif origin == "cross_group":
            where.append(
                "m.group_scope = '' AND EXISTS ("
                "SELECT 1 FROM memory_roles r WHERE r.memory_id = m.id)"
            )
        identity = str(identity or "").strip()
        if identity:
            # r3.3f：身份筛选改为「发送者身份 或 任一参与者角色徽标」。
            # 旧实现只比 m.sender_role，会出现卡片上明明有「群主」徽标、
            # 但按「群主」筛选返回 0 条的情况（发送者本身是群成员）。
            where.append(
                "(m.sender_role = ? OR CASE WHEN json_valid(m.extra_metadata) "
                "THEN EXISTS ("
                "SELECT 1 FROM json_each(m.extra_metadata, '$.role_identities') "
                "WHERE json_each.value = ?) ELSE 0 END)"
            )
            params.extend([identity, identity])

    def _append_memory_lifecycle_filters(
        self,
        where: list[str],
        params: list[Any],
        *,
        lifecycle: str,
        lifecycle_importance: float,
        lifecycle_days: float,
        lifecycle_decay_enable: bool,
        lifecycle_decay_rate: float,
        lifecycle_decay_floor: float,
        lifecycle_access_window_days: float,
        lifecycle_access_max_count: int,
        lifecycle_protected: float,
    ) -> bool:
        """追加生命周期过滤；stale 无候选 ID 时返回 False（结果必然为空）。"""
        lifecycle = str(lifecycle or "").strip().lower()
        if lifecycle == "stale":
            # r3.3m：低价值将归档必须与 archive_stale 用同一算法（有效重要性），
            # 否则衰减后会被静默归档、筛选却看不到。
            stale_ids = self._stale_archive_candidates(
                days=lifecycle_days,
                max_importance=lifecycle_importance,
                decay_enable=lifecycle_decay_enable,
                decay_rate=lifecycle_decay_rate,
                decay_floor=lifecycle_decay_floor,
                access_window_days=lifecycle_access_window_days,
                access_max_count=lifecycle_access_max_count,
                protected=lifecycle_protected,
            )
            if not stale_ids:
                return False
            placeholders = ",".join("?" for _ in stale_ids)
            where.append(f"m.id IN ({placeholders})")
            params.extend(stale_ids)
        elif lifecycle in {"expiring", "expired", "cold"}:
            # r3.3l：生命周期筛选（即将过期 / 已过期 / 长期未访问）。
            now = time.time()
            if lifecycle == "expiring":
                where.append(
                    "m.archived = 0 AND m.valid_until IS NOT NULL "
                    "AND m.valid_until >= ? AND m.valid_until < ?"
                )
                params.extend([now, now + 7 * 86400.0])
            elif lifecycle == "expired":
                where.append(
                    "m.archived = 0 AND m.valid_until IS NOT NULL "
                    "AND m.valid_until < ?"
                )
                params.append(now)
            else:  # cold：长期未访问（按最后活跃时间）
                cutoff = now - max(1.0, self._safe_float(lifecycle_days, 30.0)) * 86400
                where.append(
                    "m.archived = 0 AND COALESCE(NULLIF(m.last_access, 0), "
                    "m.decay_reset_at, m.created_at) < ?"
                )
                params.append(cutoff)
        return True

    def _list_memories_where(
        self,
        *,
        keyword: str,
        group_scope: str,
        role_id: str,
        memory_type: str,
        kind: str,
        needs_review: bool,
        quality: str,
        origin: str,
        identity: str,
        lifecycle: str,
        lifecycle_importance: float,
        lifecycle_days: float,
        lifecycle_decay_enable: bool,
        lifecycle_decay_rate: float,
        lifecycle_decay_floor: float,
        lifecycle_access_window_days: float,
        lifecycle_access_max_count: int,
        lifecycle_protected: float,
        include_archived: bool,
        archived_only: bool,
    ) -> tuple[str, list[Any]] | None:
        """组装 list_memories 的 WHERE 子句与绑定参数。

        生命周期筛选为 stale 且没有候选 ID 时返回 None，由调用方直接返回空页。
        """
        where: list[str] = []
        params: list[Any] = []
        self._append_memory_match_filters(
            where,
            params,
            keyword=keyword,
            group_scope=group_scope,
            role_id=role_id,
            memory_type=memory_type,
            kind=kind,
        )
        self._append_memory_visibility_filters(
            where,
            params,
            needs_review=needs_review,
            quality=quality,
            origin=origin,
            identity=identity,
        )
        if not self._append_memory_lifecycle_filters(
            where,
            params,
            lifecycle=lifecycle,
            lifecycle_importance=lifecycle_importance,
            lifecycle_days=lifecycle_days,
            lifecycle_decay_enable=lifecycle_decay_enable,
            lifecycle_decay_rate=lifecycle_decay_rate,
            lifecycle_decay_floor=lifecycle_decay_floor,
            lifecycle_access_window_days=lifecycle_access_window_days,
            lifecycle_access_max_count=lifecycle_access_max_count,
            lifecycle_protected=lifecycle_protected,
        ):
            return None
        if archived_only:
            # r3.3：控制台「已归档」视图只列归档记录。
            where.append("m.archived = 1")
        elif not include_archived:
            where.append("m.archived = 0")
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        return where_sql, params

    def _query_memory_list_page(
        self,
        where_sql: str,
        params: list[Any],
        *,
        page_size: int,
        offset: int,
    ) -> tuple[int, list[Any], dict[int, list[str]]]:
        """在单次加锁连接内查询总数、当前页行与批量角色映射。"""
        with self._lock, closing(self._connect()) as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS total FROM memories m {where_sql}", params
            ).fetchone()
            total = int(total_row["total"]) if total_row else 0
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memories m {where_sql}
                ORDER BY m.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

            ids = [int(row["id"]) for row in rows]
            roles_map: dict[int, list[str]] = {}
            if ids:
                placeholders = ",".join("?" for _ in ids)
                role_rows = conn.execute(
                    f"""
                    SELECT memory_id, role_id FROM memory_roles
                    WHERE memory_id IN ({placeholders})
                    ORDER BY memory_id, role_id
                    """,
                    ids,
                ).fetchall()
                for role_row in role_rows:
                    roles_map.setdefault(int(role_row["memory_id"]), []).append(
                        str(role_row["role_id"])
                    )
        return total, rows, roles_map

    def list_memories(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        keyword: str = "",
        group_scope: str = "",
        role_id: str = "",
        memory_type: str = "",
        kind: str = "",
        needs_review: bool = False,
        identity: str = "",
        include_archived: bool = False,
        archived_only: bool = False,
        quality: str = "",
        origin: str = "",
        lifecycle: str = "",
        lifecycle_importance: float = 3.0,
        lifecycle_days: float = 30.0,
        lifecycle_decay_enable: bool = True,
        lifecycle_decay_rate: float = 0.01,
        lifecycle_decay_floor: float = 0.5,
        lifecycle_access_window_days: float = 30.0,
        lifecycle_access_max_count: int = 10,
        lifecycle_protected: float = IMPORTANCE_MAX,
    ) -> dict[str, Any]:
        """按关键词、作用域和角色过滤记忆，并返回一页结果及分页信息。

        关键词同时匹配正文和字符串形式的记忆 ID，方便控制台按内容或编号
        查找。总数查询和当前页查询共用同一组过滤条件；角色关联在页结果取出后
        批量读取，避免对每条记忆各发起一次查询。

        Args:
            page: 从 1 开始的页码，低于 1 时校正为 1。
            page_size: 每页记录数，限定在 1 到 200 之间。
            keyword: 可选正文/记录 ID 子串。
            group_scope: 可选精确作用域；空字符串表示不过滤作用域。
            role_id: 可选精确角色 ID。
            include_archived: 是否把已归档记忆也纳入列表。
            archived_only: 只返回已归档记忆（优先于 ``include_archived``）。

        Returns:
            包含 ``items``、``total``、``page``、``page_size`` 与 ``has_more`` 的字典。
        """
        # 组合关键词、群范围和角色条件分页查询，并批量装配角色列表。
        page = max(1, int(page))
        page_size = max(1, min(200, int(page_size)))
        offset = (page - 1) * page_size
        where = self._list_memories_where(
            keyword=keyword,
            group_scope=group_scope,
            role_id=role_id,
            memory_type=memory_type,
            kind=kind,
            needs_review=needs_review,
            quality=quality,
            origin=origin,
            identity=identity,
            lifecycle=lifecycle,
            lifecycle_importance=lifecycle_importance,
            lifecycle_days=lifecycle_days,
            lifecycle_decay_enable=lifecycle_decay_enable,
            lifecycle_decay_rate=lifecycle_decay_rate,
            lifecycle_decay_floor=lifecycle_decay_floor,
            lifecycle_access_window_days=lifecycle_access_window_days,
            lifecycle_access_max_count=lifecycle_access_max_count,
            lifecycle_protected=lifecycle_protected,
            include_archived=include_archived,
            archived_only=archived_only,
        )
        if where is None:
            return {
                "items": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "has_more": False,
            }
        where_sql, params = where
        total, rows, roles_map = self._query_memory_list_page(
            where_sql, params, page_size=page_size, offset=offset
        )
        items = [
            self._row_to_item(row, roles_map.get(int(row["id"]), [])) for row in rows
        ]
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": offset + page_size < total,
        }

    def delete_memory(self, memory_id: int) -> bool:
        """删除记忆；ID 保持稳定不重排，被删内容暂存回收站以便撤销。"""
        return self.delete_memory_with_trash_id(memory_id) is not None

    def delete_memory_with_trash_id(
        self, memory_id: int, *, expected_updated_at: float | None = None
    ) -> int | None:
        """删除记忆并返回回收站 ID（同一条连接内完成，F54）。

        ``delete_memory`` 只能返回 bool，调用方若要立刻撤销删除还需要重新查询；
        两次连接之间可能插入别的删除。本方法在同一个事务里返回 ``trash_id``；
        记录不存在或 ID 非法时返回 ``None``。
        """
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return None
        if target <= 0:
            return None
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?", (target,)
            ).fetchone()
            if row is None:
                return None
            if expected_updated_at is not None:
                current = self._safe_float(row["updated_at"], 0.0)
                if abs(current - float(expected_updated_at)) > 0.000001:
                    return None
            payload = self._payload_for_trash(row)
            roles = [
                str(item["role_id"])
                for item in conn.execute(
                    "SELECT role_id FROM memory_roles WHERE memory_id = ?", (target,)
                ).fetchall()
            ]
            cursor = conn.execute(
                "INSERT INTO memory_trash(original_id, payload, roles, deleted_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    target,
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(roles, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.execute("DELETE FROM memories WHERE id = ?", (target,))
            trash_id = int(cursor.lastrowid or 0)
        return trash_id or None

    @staticmethod
    def _encode_trash_vector(vector: list[float]) -> dict[str, Any]:
        """把回收站向量压成 base64(float32) 编码（F54：不存完整 JSON 向量）。"""
        raw = array("f", [float(value) for value in vector]).tobytes()
        return {
            "codec": "float32-base64",
            "dim": len(vector),
            "data": base64.b64encode(raw).decode("ascii"),
        }

    @classmethod
    def _decode_trash_vector(cls, raw: Any) -> list[float]:
        """还原回收站向量；兼容旧版 JSON 文本/列表载荷。"""
        if isinstance(raw, dict):
            if str(raw.get("codec") or "") != "float32-base64":
                return []
            try:
                data = base64.b64decode(str(raw.get("data") or ""))
                values = array("f")
                values.frombytes(data)
            except (ValueError, TypeError):
                return []
            return [float(value) for value in values]
        if isinstance(raw, list):
            return cls._parse_embedding(json.dumps(raw))
        if isinstance(raw, str):
            return cls._parse_embedding(raw)
        return []

    def _payload_for_trash(self, row: sqlite3.Row) -> dict[str, Any]:
        """把一行记忆转成可 JSON 序列化的回收站载荷。

        F54：向量不再以 JSON 小数列表完整落库，改用 base64(float32) 编码，
        体积约为原 JSON 的 1/4；恢复时优先走新编码，同时兼容旧版 JSON 载荷。
        索引列（grams / norm）不需要进回收站，恢复时按正文重算。
        """
        payload: dict[str, Any] = {}
        for key in row.keys():  # noqa: SIM118 - sqlite3.Row 直接迭代会得到值而非列名
            if key in {"embedding_blob", "embedding_norm", "grams"}:
                continue
            value = row[key]
            if isinstance(value, (bytes, bytearray, memoryview)):
                # 坏数据可能是 BLOB：转成文本，保证回收站载荷一定可 JSON 序列化。
                value = bytes(value).decode("utf-8", "replace")
            payload[key] = value
        vector = self._row_embedding(row)
        if vector:
            payload["embedding"] = self._encode_trash_vector(vector)
        else:
            payload["embedding"] = "[]"
        return payload

    def restore_memory(self, trash_id: int) -> int | None:
        """从回收站恢复一条记忆，优先返回原 ID；原 ID 被占用时返回新 ID。"""
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT original_id, payload, roles FROM memory_trash WHERE trash_id = ?",
                (int(trash_id),),
            ).fetchone()
            if row is None:
                return None
            try:
                payload = json.loads(row["payload"])
            except (json.JSONDecodeError, TypeError):
                logger.warning("[ActiveReply] 回收站载荷损坏，无法恢复: %s", trash_id)
                return None
            if not isinstance(payload, dict):
                return None
            try:
                roles = json.loads(row["roles"]) if row["roles"] else []
            except (json.JSONDecodeError, TypeError):
                roles = []
            if not isinstance(roles, list):
                roles = []
            content = str(payload.get("content", ""))
            # F54：新载荷是 base64(float32) 编码；旧载荷是 JSON 文本，二者都兼容。
            vector = self._decode_trash_vector(payload.get("embedding"))
            # 向量为空时不能沿用旧 embedding_dim：否则会出现「维度>0 但无向量」
            # 的活跃记录，永久失去语义召回能力。
            embedding_dim = len(vector) if vector else 0
            # r3.3：恢复后重新计时——衰减基准与最近访问都记为现在，
            # created_at 仍保留载荷里的旧值（修复 r3.2 的 D01）。
            restored_at = time.time()
            archived = bool(self._safe_int(payload.get("archived"), 0))
            archive_reason = str(payload.get("archive_reason") or "")[:32]
            archived_at = self._safe_float(payload.get("archived_at"), 0.0)
            if archived and archived_at <= 0:
                archived_at = restored_at
            valid_until = payload.get("valid_until")
            try:
                valid_until = (
                    float(valid_until) if valid_until is not None else None
                )
            except (TypeError, ValueError):
                valid_until = None
            # 恢复的是「活跃」记忆时，过期 TTL 会立即再次不可召回/被归档；
            # 撤销删除应当让它重新可用，因此清掉已过期的有效期。
            if not archived and valid_until is not None and valid_until <= restored_at:
                valid_until = None
            # 撤销删除应恢复原 memory_id；只有原 ID 已被占用时才回退到新 ID。
            original_id = self._safe_int(payload.get("id"), 0)
            if original_id <= 0:
                original_id = self._safe_int(row["original_id"], 0)
            if original_id > 0 and conn.execute(
                "SELECT 1 FROM memories WHERE id = ?", (original_id,)
            ).fetchone():
                logger.warning(
                    "[ActiveReply] 原记忆 ID 已被占用，撤销时将使用新 ID: %s",
                    original_id,
                )
                original_id = 0
            id_column = "id, " if original_id > 0 else ""
            id_mark = "?, " if original_id > 0 else ""
            values = (
                    (original_id, content) if original_id > 0 else (content,)
            ) + (
                    "",
                    embedding_dim,
                    self._safe_timestamp(payload.get("memory_time"), restored_at),
                    payload.get("group_scope", ""),
                    payload.get("group_id", ""),
                    payload.get("platform_id", ""),
                    payload.get("extra_metadata", "{}"),
                    self._safe_timestamp(payload.get("created_at"), restored_at),
                    self._safe_timestamp(payload.get("updated_at"), restored_at),
                    payload.get("memory_type", "group"),
                    payload.get("sender_id", ""),
                    payload.get("sender_role", "member"),
                    payload.get("source_msg_id", ""),
                    payload.get("source_time", 0),
                    payload.get("importance", IMPORTANCE_DEFAULT),
                    self._encode_vector(vector) if vector else None,
                    math.sqrt(sum(value * value for value in vector))
                    if vector
                    else None,
                    self._build_grams(
                        " ".join(
                            [content, *self._parse_entities(payload.get("entities"))]
                        )
                    ),
                    payload.get("kind", "fact"),
                    payload.get("entities", "[]"),
                    valid_until,
                    payload.get("confidence", 0.5),
                    payload.get("source_batch", ""),
                    restored_at,
                    restored_at,
                    int(archived),
                    archive_reason,
                    archived_at,
            )
            conn.execute(
                f"""
                INSERT INTO memories (
                    {id_column}content, embedding, embedding_dim, memory_time,
                    group_scope, group_id, platform_id, extra_metadata,
                    created_at, updated_at, memory_type, sender_id, sender_role,
                    source_msg_id, source_time, importance,
                    embedding_blob, embedding_norm, grams,
                    kind, entities, valid_until, confidence, source_batch,
                    last_access, decay_reset_at, archived, archive_reason, archived_at
                ) VALUES ({id_mark}?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            new_id = original_id or int(
                conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            )
            conn.executemany(
                "INSERT OR IGNORE INTO memory_roles(memory_id, role_id) VALUES (?, ?)",
                [(new_id, role) for role in roles],
            )
            conn.execute(
                "DELETE FROM memory_trash WHERE trash_id = ?", (int(trash_id),)
            )
            self._write_atom_savepoint(conn, new_id)
            return new_id

    def purge_trash(self, days: float) -> int:
        """删除回收站中超过保留期的记录，返回删除条数。

        ``days <= 0`` 视为关闭自动清理，直接返回 0，避免误传 0 时清空整个
        回收站。保留期按 ``deleted_at``（删除时间，Unix 秒）计算。
        """
        try:
            retention = float(days)
        except (TypeError, ValueError):
            return 0
        if retention <= 0:
            return 0
        cutoff = time.time() - retention * 86400
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "DELETE FROM memory_trash WHERE deleted_at < ?", (cutoff,)
            )
            return int(cursor.rowcount or 0)

    def bump_access(
        self,
        memory_ids: list[int],
        counts: dict[int, int] | None = None,
        *,
        count: bool = True,
    ) -> None:
        """命中记忆时更新最后访问时间；``count=True`` 时同时累加访问次数。

        r5 PR-01：被动自动注入传 ``count=False``，只刷新 ``last_access``，
        避免热门记忆靠「被注入」自我强化；模型主动阅读（工具）才计数。
        """
        if not self.store_compatible:
            return
        ids = [int(item) for item in memory_ids if int(item) > 0]
        if not ids:
            return
        now = time.time()
        increments = counts or {}
        with self._lock, closing(self._connect()) as conn, conn:
            if not count:
                conn.executemany(
                    "UPDATE memories SET last_access = ? WHERE id = ?",
                    [(now, memory_id) for memory_id in ids],
                )
                return
            conn.executemany(
                "UPDATE memories SET last_access = ?, "
                "access_count = access_count + ? WHERE id = ?",
                [
                    (now, max(1, int(increments.get(memory_id, 1))), memory_id)
                    for memory_id in ids
                ],
            )

    def apply_access_batch(
        self,
        counts: dict[int, int],
        touch_ids: Iterable[int] | None = None,
    ) -> int:
        """在单个事务内批量更新访问次数与最近访问时间（r6 审查 P1）。

        访问缓冲一次 flush 可能同时包含两类命中：模型主动阅读（要累计
        ``access_count``）与被动自动注入（只刷新 ``last_access``）。若调用方
        先后执行两次 :meth:`bump_access`，第一条 UPDATE 已提交、第二条失败时
        整批数据会被并回缓冲重试，已提交的计数因此被重复累加。

        本方法把两类 UPDATE 放进同一个 SQLite 事务：任一步失败整体回滚，
        提交成功才算整批成功，调用方可以安全地整批重试。

        Args:
            counts: ``memory_id -> 本次窗口累计次数``；次数至少按 1 计。
            touch_ids: 只刷新 ``last_access`` 的记忆 ID；与 ``counts`` 重叠的
                记录会被跳过（计数更新本身已刷新 ``last_access``）。

        Returns:
            实际尝试写入的记录数（行不存在也算尝试）；只读库或没有有效 ID
            时返回 0。
        """
        if not self.store_compatible:
            return 0
        increments: dict[int, int] = {}
        for raw_id, raw_count in (counts or {}).items():
            try:
                memory_id = int(raw_id)
                increment = max(1, int(raw_count))
            except (TypeError, ValueError):
                continue
            if memory_id > 0:
                increments[memory_id] = increment
        touches: list[int] = []
        for raw_id in touch_ids or ():
            try:
                memory_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if memory_id > 0 and memory_id not in increments:
                touches.append(memory_id)
        if not increments and not touches:
            return 0
        now = time.time()
        # 两个 executemany 共享同一个 conn 上下文：异常时整体回滚，成功后统一提交。
        with self._lock, closing(self._connect()) as conn, conn:
            if increments:
                conn.executemany(
                    "UPDATE memories SET last_access = ?, "
                    "access_count = access_count + ? WHERE id = ?",
                    [
                        (now, increment, memory_id)
                        for memory_id, increment in increments.items()
                    ],
                )
            if touches:
                conn.executemany(
                    "UPDATE memories SET last_access = ? WHERE id = ?",
                    [(now, memory_id) for memory_id in touches],
                )
        return len(increments) + len(touches)

    @staticmethod
    def _merge_kind_audit(
        old: dict[str, Any],
        new: Any,
        old_kind: str,
        old_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """合并分类审计字段；新置信度更高且类型一致时才更新。

        正文/去重合并不能把旧记录的低置信度、待复核标记永久锁死，也不能
        在类型不一致时把新类型的审计字段贴到旧类型上。
        """
        if not isinstance(new, dict):
            return old
        new_kind = str(new.get("kind") or old_kind).strip().lower()
        if new_kind and new_kind != old_kind:
            # 上游 _merge_extra_metadata 可能已经补进了新类型的审计字段；
            # 类型不一致时全部移除，避免 metadata.kind 与 kind 列分叉。
            snapshot = old_snapshot if isinstance(old_snapshot, dict) else {}
            for key in (
                "kind",
                "kind_confidence",
                "kind_reason",
                "kind_source",
                "kind_needs_review",
                "kind_review_suggested",
                "kind_review_reason",
            ):
                if key in snapshot:
                    old[key] = snapshot[key]
                else:
                    old.pop(key, None)
            old["kind"] = old_kind
            return old
        old_conf = old.get("kind_confidence")
        new_conf = new.get("kind_confidence")
        try:
            old_value = float(old_conf) if old_conf is not None else -1.0
        except (TypeError, ValueError):
            old_value = -1.0
        try:
            new_value = float(new_conf) if new_conf is not None else -1.0
        except (TypeError, ValueError):
            new_value = -1.0
        if new_value < old_value:
            return old
        for key in (
            "kind_confidence",
            "kind_reason",
            "kind_source",
            "kind_needs_review",
        ):
            if key in new:
                old[key] = new[key]
        old["kind"] = old_kind
        return old

    @staticmethod
    def _merge_extra_metadata(
        old: dict[str, Any] | None, new: dict[str, Any] | None
    ) -> dict[str, Any]:
        """有界合并记忆元数据：证据/来源只增不减，其它键保留旧值（P2-1）。"""
        merged = dict(old) if isinstance(old, dict) else {}
        if not isinstance(new, dict):
            return merged

        def as_list(value: object) -> list[str]:
            """把字符串/序列归一成去重文本列表；其它类型忽略（L1）。"""
            if isinstance(value, str):
                raw = [value]
            elif isinstance(value, (list, tuple, set)):
                raw = list(value)
            else:
                return []
            result: list[str] = []
            for item in raw:
                text = str(item).strip()[:300]
                if text and text not in result:
                    result.append(text)
            return result

        for key, value in new.items():
            if key not in merged:
                merged[key] = value
            elif key == "role_identities":
                # 角色修复会写入更高身份；普通合并只能升不能降，避免新窗口
                # 参与者更少时把 owner/群主覆盖成 member。
                if isinstance(value, dict):
                    current = merged.get(key)
                    current = dict(current) if isinstance(current, dict) else {}
                    for user_id, role in value.items():
                        old_role = normalize_role(current.get(str(user_id)))
                        new_role = normalize_role(role)
                        if new_role and ROLE_RANK[new_role] > ROLE_RANK.get(
                            old_role, -1
                        ):
                            current[str(user_id)] = new_role
                    merged[key] = current
            elif key == "participant_identities":
                previous = merged.get(key)
                old_list = previous if isinstance(previous, list) else []
                new_list = value if isinstance(value, list) else []
                by_id: dict[str, dict[str, Any]] = {}
                for entry in old_list + new_list:
                    if not isinstance(entry, dict):
                        continue
                    sender_id = str(entry.get("sender_id") or "").strip()
                    if not sender_id:
                        continue
                    current = by_id.get(sender_id, {})
                    name = str(entry.get("display_name") or "").strip()
                    if name and name != sender_id or "display_name" not in current:
                        current["display_name"] = name
                    current["sender_id"] = sender_id
                    current["is_bot"] = bool(entry.get("is_bot", current.get("is_bot", False)))
                    aliases = entry.get("aliases")
                    if isinstance(aliases, list):
                        current["aliases"] = list(dict.fromkeys(
                            [str(item) for item in current.get("aliases", []) + aliases]
                        ))
                    by_id[sender_id] = current
                merged[key] = list(by_id.values())[:16]
            elif key in {"quotes", "sources"}:
                limit = 5 if key == "quotes" else 8
                current = as_list(merged.get(key))
                for text in as_list(value):
                    if text not in current and len(current) < limit:
                        current.append(text)
                merged[key] = current[:limit]
            elif key == "evidence":
                previous = str(merged.get("evidence") or "").strip()
                addition = str(value or "").strip()
                if addition and addition not in previous:
                    merged["evidence"] = (
                        f"{previous} | {addition}"[:1200]
                        if previous
                        else addition[:1200]
                    )

        return merged

    @staticmethod
    def _append_previous_content(
        metadata: dict[str, Any],
        *,
        old_content: str,
        old_meta: dict[str, Any],
        source: str,
    ) -> None:
        """把被覆盖的旧正文/旧证据追加进 ``extra_metadata.previous_content``（F05）。

        * 有界：最多保留最近 ``_PREVIOUS_CONTENT_LIMIT`` 条；
        * 单条正文/证据都截断，避免元数据无限膨胀；
        * 每条带 ``replaced_at`` 与 ``source``，便于回溯是谁在什么时候改的；
        * 只记录文本，不写旧向量（向量放回收站或重建，不塞进元数据）。
        """
        text = str(old_content or "").strip()
        if not text:
            return
        entries: list[dict[str, Any]] = []
        existing = metadata.get("previous_content")
        if isinstance(existing, list):
            for item in existing:
                if isinstance(item, dict) and str(item.get("content") or "").strip():
                    entries.append(dict(item))
                elif isinstance(item, str) and item.strip():
                    # 兼容早期可能写过的纯字符串快照。
                    entries.append({"content": item.strip()[:_PREVIOUS_CONTENT_MAX_LEN]})
        entry: dict[str, Any] = {
            "content": text[:_PREVIOUS_CONTENT_MAX_LEN],
            "replaced_at": time.time(),
            "source": str(source or "").strip()[:64] or "merge",
        }
        evidence = str(old_meta.get("evidence") or "").strip()
        if evidence:
            entry["evidence"] = evidence[:_PREVIOUS_EVIDENCE_MAX_LEN]
        entries.append(entry)
        metadata["previous_content"] = entries[-_PREVIOUS_CONTENT_LIMIT:]

    def merge_memory(
        self,
        memory_id: int,
        *,
        content: str = "",
        embedding: list[float] | None = None,
        entities: list[str] | None = None,
        importance: float | None = None,
        valid_until: float | None = None,
        role_ids: list[str] | None = None,
        confidence: float | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> bool:
        """把新信息合并进已有记忆，保留原 ID。

        用于「同一件事被重新总结」的场景：默认用新正文与新向量覆盖旧值，
        实体取并集、重要性取较大值、有效期取较晚者、角色取并集，避免重复行。

        当传入的 ``confidence`` 低于该行现有置信度时（后一次抽取更不确定），
        保留旧正文与旧向量，只合并实体 / 重要性 / 有效期 / 角色，防止一次低
        置信度的重新总结把可靠内容覆盖掉；不传 ``confidence`` 时行为与旧版
        一致。``role_ids`` 与主表更新在同一个事务内完成，任一失败一起回滚。
        ``extra_metadata`` 会与旧元数据做有界合并（quotes 去重≤5、sources 并集、
        evidence 拼接≤1200 字），用于把新证据/来源并入已有记忆（P2-1）。
        """
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        try:
            new_confidence = None if confidence is None else float(confidence)
        except (TypeError, ValueError):
            new_confidence = None
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ?", (target,)
            ).fetchone()
            if row is None:
                return False
            old_entities = self._parse_entities(row["entities"])
            merged_entities = list(dict.fromkeys([*old_entities, *(entities or [])]))[
                :8
            ]
            expiry = self._safe_float(valid_until, 0.0) if valid_until else None
            importance_delta = (
                self._safe_float(importance, 0.0) if importance is not None else 0.0
            )
            merged_entities_json = json.dumps(merged_entities, ensure_ascii=False)
            old_metadata = self._parse_metadata(row["extra_metadata"])
            merged_metadata = self._merge_extra_metadata(old_metadata, extra_metadata)
            merged_metadata = self._merge_kind_audit(
                merged_metadata,
                extra_metadata,
                str(row["kind"] or "fact").strip().lower() or "fact",
                old_metadata,
            )
            # 两个分支共用的「只增不减」字段：重要性取大、有效期取晚、实体并集。
            shared_fields = (
                "importance = MAX(importance, ?), "
                "valid_until = CASE WHEN ? IS NULL THEN valid_until "
                "WHEN valid_until IS NULL THEN ? "
                "ELSE MAX(valid_until, ?) END, "
                "entities = ?, updated_at = ?, extra_metadata = ? "
            )
            keep_old_content = new_confidence is not None and new_confidence < (
                self._safe_float(row["confidence"], 0.0)
            )
            old_content = str(row["content"] or "").strip()
            if keep_old_content:
                # 低置信度合并：不动正文 / 向量，但实体变化后必须重算 grams，
                # 否则 FTS 永远搜不到新实体。
                merged_metadata_json = json.dumps(merged_metadata, ensure_ascii=False)
                grams = self._build_grams(
                    " ".join([old_content, *merged_entities])
                )
                conn.execute(
                    "UPDATE memories SET " + shared_fields + ", grams = ? WHERE id = ?",
                    (
                        importance_delta,
                        expiry,
                        expiry,
                        expiry,
                        merged_entities_json,
                        time.time(),
                        merged_metadata_json,
                        grams,
                        target,
                    ),
                )
            else:
                new_content = str(content or row["content"]).strip() or old_content
                vector = [
                    float(value) for value in (embedding or self._row_embedding(row))
                ]
                normalized_confidence = (
                    None
                    if new_confidence is None
                    else max(0.0, min(1.0, new_confidence))
                )
                if new_content != old_content:
                    # brief 必须跟随被覆盖的正文；重复合并只并参与者、
                    # 不改正文时不能用新 brief 覆盖旧摘要。
                    new_brief = str(
                        (extra_metadata or {}).get("brief") or ""
                    ).strip()
                    if new_brief:
                        merged_metadata["brief"] = new_brief[:60]
                    # F05：覆盖前快照旧正文/旧证据，旧细节不再静默丢失。
                    source = (
                        str(old_metadata.get("source") or "").strip()
                        or str(row["source_msg_id"] or "").strip()
                        or str(row["source_batch"] or "").strip()
                    )
                    self._append_previous_content(
                        merged_metadata,
                        old_content=old_content,
                        old_meta=old_metadata,
                        source=source,
                    )
                merged_metadata_json = json.dumps(merged_metadata, ensure_ascii=False)
                conn.execute(
                    "UPDATE memories SET content = ?, embedding = '', "
                    "embedding_dim = ?, "
                    + shared_fields
                    + ", embedding_blob = ?, embedding_norm = ?, grams = ?, "
                    "confidence = COALESCE(?, confidence) WHERE id = ?",
                    (
                        new_content,
                        len(vector),
                        importance_delta,
                        expiry,
                        expiry,
                        expiry,
                        merged_entities_json,
                        time.time(),
                        merged_metadata_json,
                        self._encode_vector(vector) if vector else None,
                        math.sqrt(sum(value * value for value in vector))
                        if vector
                        else None,
                        self._build_grams(" ".join([new_content, *merged_entities])),
                        normalized_confidence,
                        target,
                    ),
                )
            clean_roles = self._normalize_role_ids(role_ids or [])
            if clean_roles:
                conn.executemany(
                    "INSERT OR IGNORE INTO memory_roles(memory_id, role_id) "
                    "VALUES (?, ?)",
                    [(target, role_id) for role_id in clean_roles],
                )
            self._write_atom_savepoint(conn, target)
        return True

    def archive_memory(
        self,
        memory_id: int,
        reason: str = "manual",
        *,
        expected_updated_at: float | None = None,
    ) -> bool:
        """归档一条记忆（不删除，仍可回溯）；已归档或不存在时返回 False。

        ``reason`` 会写入 ``archive_reason`` 列，控制台据此显示遗忘原因。
        ``expected_updated_at`` 非空时做乐观并发校验（C15/B-M11）：期间被别处
        修改过的记忆不会被归档，返回 False 由调用方统计 skipped。
        """
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        safe_reason = str(reason or "manual").strip().lower()[:32] or "manual"
        with self._lock, closing(self._connect()) as conn, conn:
            archived_at = time.time()
            sql = (
                "UPDATE memories SET archived = 1, decay_reset_at = ?, "
                "archive_reason = ?, archived_at = ? "
                "WHERE id = ? AND archived = 0"
            )
            params: list[Any] = [archived_at, safe_reason, archived_at, target]
            if expected_updated_at is not None:
                sql += " AND ABS(COALESCE(updated_at, 0) - ?) <= 0.000001"
                params.append(float(expected_updated_at))
            cursor = conn.execute(sql, params)
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def archive_stale(
        self,
        *,
        days: float = 20.0,
        max_importance: float = 3.0,
        decay_rate: float = 0.01,
        decay_floor: float = 0.5,
        access_window_days: float = 30.0,
        access_max_count: int = 10,
        protected: float = IMPORTANCE_MAX,
    ) -> int:
        """归档低价值且长期未访问/未写入的记忆（r3.3 改写）。

        复用 ``_stale_archive_candidates`` 的同一套 SQL/有效重要性/最后活跃
        判定，避免候选预览和实际归档两套算法漂移；``decay_rate <= 0`` 表示
        直接用原始重要性判断。最后活跃时间优先取 ``last_access``，从未访问
        过则回落到 ``decay_reset_at`` / ``created_at``。
        """
        rate = self._safe_float(decay_rate, 0.0)
        targets = self._stale_archive_candidates(
            days=days,
            max_importance=max_importance,
            decay_enable=rate > 0,
            decay_rate=rate,
            decay_floor=decay_floor,
            access_window_days=access_window_days,
            access_max_count=access_max_count,
            protected=protected,
        )
        if not targets:
            return 0
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE memories SET archived = 1, decay_reset_at = ?, "
                "archive_reason = 'stale', archived_at = ? WHERE archived = 0 "
                f"AND id IN ({','.join('?' for _ in targets)})",
                [now, now, *targets],
            )
            return int(cursor.rowcount or 0)

    def unarchive_memory(
        self, memory_id: int, ttl_days: float | None = None
    ) -> dict[str, Any] | None:
        """取消归档并重置重要性衰减基准，可选按 TTL 恢复有效期（r3.3）。

        置 ``archived=0``、``decay_reset_at=now``、``updated_at=now``；当
        ``ttl_days`` 非空且当前有效期为空或已过期时，把 ``valid_until`` 续到
        ``now + ttl_days`` 天。返回更新后的完整记录，记录不存在时返回 None。
        """
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return None
        if target <= 0:
            return None
        try:
            ttl = float(ttl_days) if ttl_days is not None else 0.0
        except (TypeError, ValueError):
            ttl = 0.0
        now = time.time()
        with self._lock, closing(self._connect()) as conn, conn:
            exists = conn.execute(
                "SELECT id FROM memories WHERE id = ?", (target,)
            ).fetchone()
            if exists is None:
                return None
            if ttl > 0:
                conn.execute(
                    "UPDATE memories SET archived = 0, archive_reason = '', "
                    "archived_at = NULL, decay_reset_at = ?, updated_at = ?, "
                    "valid_until = CASE WHEN valid_until IS NULL "
                    "OR valid_until <= ? THEN ? ELSE valid_until END "
                    "WHERE id = ?",
                    (now, now, now, now + ttl * 86400.0, target),
                )
            else:
                # r3.3m：关闭自适应 TTL 时，旧的有效期可能已过期；恢复时清空
                # 过期的 valid_until（视为永久），否则召回过滤 + 维护会立刻再归档。
                conn.execute(
                    "UPDATE memories SET archived = 0, archive_reason = '', "
                    "archived_at = NULL, decay_reset_at = ?, updated_at = ?, "
                    "valid_until = CASE WHEN valid_until IS NOT NULL "
                    "AND valid_until <= ? THEN NULL ELSE valid_until END "
                    "WHERE id = ?",
                    (now, now, now, target),
                )
        return self.get_memory(target)

    # C3/B-M8：删除记忆时清理派生数据，并标记受影响的 Profile 重建。
    _PROFILE_REBUILD_META_PREFIX = "profile_rebuild_scope:"

    @staticmethod
    def _pending_evidence_without_memory(raw: Any, memory_id: int) -> list[Any] | None:
        """从 evidence_ids_json 中去掉指定 memory；无法解析/未变化返回 None。"""
        try:
            refs = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(refs, list):
            return None
        filtered = [ref for ref in refs if str(ref) != str(memory_id)]
        if len(filtered) == len(refs):
            return None
        return filtered

    def _purge_profile_pending_evidence(
        self, conn: sqlite3.Connection, memory_id: int
    ) -> int:
        """把 profile_pending 里引用该 memory 的待处理项清理掉（C3）。

        证据被删空的待处理项没有意义，直接删除；否则回写过滤后的证据列表。
        """
        rows = conn.execute(
            "SELECT id, evidence_ids_json FROM memory_profile_pending"
        ).fetchall()
        removed = 0
        for row in rows:
            filtered = self._pending_evidence_without_memory(
                row["evidence_ids_json"], memory_id
            )
            if filtered is None:
                continue
            if filtered:
                conn.execute(
                    "UPDATE memory_profile_pending SET evidence_ids_json = ?"
                    " WHERE id = ?",
                    (json.dumps(filtered, ensure_ascii=False), int(row["id"])),
                )
            else:
                conn.execute(
                    "DELETE FROM memory_profile_pending WHERE id = ?",
                    (int(row["id"]),),
                )
            removed += 1
        return removed

    def _mark_profile_rebuild(
        self, conn: sqlite3.Connection, scopes: set[str]
    ) -> None:
        """把受影响作用域记入 plugin_meta，由维护循环异步重建（C3）。"""
        stamp = f"{time.time():.6f}"
        for scope in scopes:
            if not scope:
                continue
            conn.execute(
                "INSERT INTO plugin_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (self._PROFILE_REBUILD_META_PREFIX + scope, stamp),
            )

    def pending_profile_rebuild_scopes(self) -> list[str]:
        """返回等待重建 Profile 的作用域列表（C3）。"""
        prefix = self._PROFILE_REBUILD_META_PREFIX
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT key FROM plugin_meta WHERE key LIKE ? ORDER BY key",
                (prefix + "%",),
            ).fetchall()
        return [
            str(row["key"])[len(prefix) :]
            for row in rows
            if str(row["key"]).startswith(prefix)
        ]

    def rebuild_profile_scope(self, scope: str) -> bool:
        """按该作用域剩余有效记忆重建 Profile，并清除重建标记（C3/B-M8）。

        画像开关关闭时保留标记、返回 False，由后续维护循环重试。
        """
        scope = str(scope or "").strip()
        if not scope or not self._profile_enabled():
            return False
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute(
                    "DELETE FROM memory_profiles WHERE scope_id = ?", (scope,)
                )
                conn.execute(
                    "DELETE FROM memory_profile_pending WHERE scope_id = ?", (scope,)
                )
                rows = conn.execute(
                    "SELECT id FROM memories WHERE group_scope = ? AND archived = 0"
                    " ORDER BY memory_time ASC, id ASC",
                    (scope,),
                ).fetchall()
                for row in rows:
                    self._apply_profile_locked(conn, int(row["id"]))
                conn.execute(
                    "DELETE FROM plugin_meta WHERE key = ?",
                    (self._PROFILE_REBUILD_META_PREFIX + scope,),
                )
        except sqlite3.DatabaseError as exc:
            logger.warning(f"[ActiveReply] 重建 Profile 失败 | scope=%s: {exc}", scope)
            return False
        return True

    def delete_memory_permanently(self, memory_id: int) -> bool:
        """彻底删除一条记忆，并在同一事务内清理派生数据（C3/B-M8）。

        用于控制台「彻底删除」：记录不存在或 ID 非法时返回 False。与回收站
        删除不同，这里会清掉 Atom 对应的图谱边、引用该记忆的画像待处理证据，
        并把受影响作用域标记为需要重建 Profile（重建由维护循环异步执行，
        避免在删除事务里做重计算）。
        """
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT id, group_scope FROM memories WHERE id = ?", (target,)
            ).fetchone()
            if row is None:
                return False
            scopes: set[str] = {str(row["group_scope"] or "")}
            atom_rows = conn.execute(
                "SELECT id, scope_id FROM memory_atoms WHERE memory_id = ?", (target,)
            ).fetchall()
            atom_ids = [int(atom["id"]) for atom in atom_rows]
            scopes.update(str(atom["scope_id"] or "") for atom in atom_rows)
            scopes.discard("")
            if atom_ids:
                placeholders = ",".join("?" for _ in atom_ids)
                conn.execute(
                    f"DELETE FROM memory_graph_edges WHERE source_atom_id IN ({placeholders})",
                    atom_ids,
                )
                conn.execute(
                    f"DELETE FROM memory_graph_edges WHERE target_type = 'atom'"
                    f" AND target_id IN ({placeholders})",
                    [str(atom_id) for atom_id in atom_ids],
                )
            self._purge_profile_pending_evidence(conn, target)
            cursor = conn.execute("DELETE FROM memories WHERE id = ?", (target,))
            deleted = bool(cursor.rowcount and cursor.rowcount > 0)
            if deleted:
                self._mark_profile_rebuild(conn, scopes)
            return deleted

    def weekly_forgetting_counts(
        self, *, now: float | None = None, days: float = 7.0
    ) -> dict[str, Any]:
        """统计最近 N 天新归档（遗忘）的记忆数量与原因分布（r3.3l）。

        使用独立的 ``archived_at`` 作为归档时间；r3.3 之前归档的旧行没有该
        时间，不计入（首周数字会偏少）。返回
        ``{"weekly_forgotten": total, "weekly_by_reason": {...}}``。
        """
        current = time.time() if now is None else float(now)
        cutoff = current - max(1.0, float(days)) * 86400.0
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT archive_reason, COUNT(*) AS cnt FROM memories "
                "WHERE archived = 1 AND archived_at IS NOT NULL "
                "AND archived_at >= ? GROUP BY archive_reason",
                (cutoff,),
            ).fetchall()
        by_reason = {
            str(row["archive_reason"] or "unknown"): int(row["cnt"]) for row in rows
        }
        return {
            "weekly_forgotten": int(sum(by_reason.values())),
            "weekly_by_reason": by_reason,
        }

    def forgetting_counts(
        self, *, now: float | None = None, expiring_days: float = 7.0
    ) -> dict[str, int]:
        """统计遗忘可见性数据（r3.3k，供记忆页顶部卡片）。

        Returns:
            ``expiring_soon``（未归档且 N 天内到期）、``expired_active``
            （未归档但已过期，等待维护归档）、``archived_count``（已归档）。
        """
        current = time.time() if now is None else float(now)
        window = max(0.0, float(expiring_days)) * 86400.0
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT "
                "SUM(CASE WHEN archived = 0 AND valid_until IS NOT NULL "
                "AND valid_until >= ? AND valid_until < ? THEN 1 ELSE 0 END) "
                "AS expiring_soon, "
                "SUM(CASE WHEN archived = 0 AND valid_until IS NOT NULL "
                "AND valid_until < ? THEN 1 ELSE 0 END) AS expired_active, "
                "SUM(CASE WHEN archived = 1 THEN 1 ELSE 0 END) AS archived_count "
                "FROM memories",
                (current, current + window, current),
            ).fetchone()
        return {
            "expiring_soon": int((row["expiring_soon"] if row else 0) or 0),
            "expired_active": int((row["expired_active"] if row else 0) or 0),
            "archived_count": int((row["archived_count"] if row else 0) or 0),
        }

    def purge_archived(self, days: float, limit: int = 500) -> int:
        """物理删除超过保留期的归档记忆，返回删除条数（r3.3）。

        ``days <= 0`` 表示关闭归档清理，直接返回 0；保留期按
        ``decay_reset_at``（恢复归档时重置）或 ``created_at`` 计算，物理删除且
        不写回收站。单次最多处理 ``limit`` 条，避免一次大事务卡住写入。
        """
        try:
            retention = float(days)
        except (TypeError, ValueError):
            return 0
        if retention <= 0:
            return 0
        cutoff = time.time() - retention * 86400
        batch = max(1, self._safe_int(limit, 500))
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT id FROM memories WHERE archived = 1 "
                "AND COALESCE(decay_reset_at, created_at) < ? "
                "ORDER BY id LIMIT ?",
                (cutoff, batch),
            ).fetchall()
            ids = [int(row["id"]) for row in rows]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            cursor = conn.execute(
                f"DELETE FROM memories WHERE id IN ({placeholders})", ids
            )
            return int(cursor.rowcount or 0)

    def archive_expired(self, now: float | None = None) -> int:
        """把有效期已过的计划/事件归档（不删除，仍可回溯）。"""
        cutoff = float(now if now is not None else time.time())
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE memories SET archived = 1, decay_reset_at = ?, "
                "archive_reason = 'expired', archived_at = ? WHERE archived = 0 "
                "AND valid_until IS NOT NULL AND valid_until < ?",
                (cutoff, cutoff, cutoff),
            )
            return int(cursor.rowcount or 0)

    def _similar_records(
        self,
        embedding: list[float],
        *,
        group_scope: str,
        scan_limit: int,
    ) -> list[dict[str, Any]]:
        """取限定作用域内近期记忆的相似度列表，按相似度降序。

        作用域语义与 ``search_memories(scope_mode="exact")`` 一致：非空作用域
        匹配「本作用域 + 全局记忆」，空作用域只匹配全局记忆。已归档、已被
        取代或已过有效期的记忆不参与比较：否则新记忆会被误判为「已有记忆」
        而丢弃，过期记忆也可能被 merge 延长有效期「复活」（P1-2）。
        候选先按记忆时间倒序截取 ``scan_limit`` 条，再在进程内批量算余弦。
        """
        if not embedding:
            return []
        scope = str(group_scope or "").strip()
        if scope:
            where = " WHERE (m.group_scope = ? OR m.group_scope = '')"
            params: list[Any] = [scope]
        else:
            where = " WHERE m.group_scope = ''"
            params = []
        where += (
            " AND m.archived = 0 AND m.superseded_by IS NULL"
            " AND (m.valid_until IS NULL OR m.valid_until >= ?)"
        )
        params.append(time.time())
        sql = (
            "SELECT m.id, m.content, m.embedding, m.embedding_blob, "
            "m.group_scope, m.memory_time, m.kind, m.entities "
            f"FROM memories m{where} ORDER BY m.memory_time DESC LIMIT ?"
        )
        params.append(max(1, int(scan_limit)))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
        if not rows:
            return []
        # 与召回共用批量余弦（numpy 可用时一次矩阵乘法）；维度不一致记 -1。
        scores = cosine_scores(
            [float(value) for value in embedding],
            [row["embedding_blob"] or row["embedding"] for row in rows],
        )
        order = sorted(range(len(rows)), key=lambda index: scores[index], reverse=True)
        return [
            {
                "memory_id": int(rows[index]["id"]),
                "content": rows[index]["content"],
                "group_scope": rows[index]["group_scope"],
                "kind": rows[index]["kind"],
                "entities": self._parse_entities(rows[index]["entities"]),
                "similarity": round(scores[index], 4),
            }
            for index in order
        ]

    def find_similar_memories(
        self,
        embedding: list[float],
        group_scope: str = "",
        threshold: float = 0.0,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """返回限定作用域内最相似的至多 ``limit`` 条近期记忆（相似度降序）。

        候选集合与单条相似查找完全一致，只是保留前 N 条，供多
        候选去重决策使用；``threshold`` 以下的条目直接丢弃（默认 0.0 会过滤
        掉无法比较的 -1 分，而不是把它当成「完全无关」）。
        """
        count = max(1, int(limit))
        records = self._similar_records(
            embedding, group_scope=group_scope, scan_limit=_SIMILAR_SCAN_LIMIT
        )
        return [item for item in records if item["similarity"] >= threshold][:count]

    def source_counts(self) -> dict[str, int]:
        """按 ``keyword``、``model``、``manual`` 等来源统计记忆数量。"""
        counts: dict[str, int] = {}
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute("SELECT extra_metadata FROM memories").fetchall()
        for row in rows:
            meta = self._parse_metadata(row["extra_metadata"])
            source = str(meta.get("source") or "manual")
            counts[source] = counts.get(source, 0) + 1
        return counts

    def kind_review_count(self) -> int:
        """统计分类待复核（kind_needs_review）的活跃记忆数量。

        r42：状态页「待处理」需要展示未复核的记忆；与列表筛选项使用同一
        JSON 字段口径（extra_metadata.kind_needs_review），并做 json_valid 保护。
        """
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories m WHERE m.archived = 0 AND "
                "CASE WHEN json_valid(m.extra_metadata) THEN "
                "json_extract(m.extra_metadata, '$.kind_needs_review') = 1 "
                "ELSE 0 END"
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def count_since(self, timestamp: float) -> int:
        """统计记忆时间不早于给定 Unix 时间的记录数量。"""
        # 统计指定 Unix 时间之后的记忆数，用于自动记忆面板的今日新增量。
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE memory_time >= ?",
                (float(timestamp),),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def list_kind_repair_rows(self) -> list[dict[str, Any]]:
        """返回可参与“规则重分类”的活动记忆字段快照。"""
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, content, kind, importance, access_count, "
                "created_at, memory_time, valid_until, extra_metadata, "
                "sender_id, sender_role, updated_at "
                "FROM memories WHERE archived = 0 ORDER BY id"
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            result.append(
                {
                    "memory_id": int(row["id"]),
                    "content": str(row["content"] or ""),
                    "kind": str(row["kind"] or "fact"),
                    "importance": self._safe_float(row["importance"], IMPORTANCE_DEFAULT),
                    "access_count": self._safe_int(row["access_count"], 0),
                    "created_at": self._safe_float(
                        row["created_at"], self._safe_float(row["memory_time"], 0.0)
                    ),
                    "memory_time": self._safe_float(row["memory_time"], 0.0),
                    "valid_until": (
                        self._safe_float(row["valid_until"], 0.0)
                        if row["valid_until"] is not None
                        else None
                    ),
                    "extra_metadata": self._parse_metadata(row["extra_metadata"]),
                    "sender_id": str(row["sender_id"] or ""),
                    "sender_role": str(row["sender_role"] or "member"),
                }
            )
        return result

    def apply_kind_repairs(self, repairs: list[dict[str, Any]]) -> int:
        """原子写回规则重分类结果，返回实际更新条数。"""
        if not repairs:
            return 0
        now = time.time()
        updated = 0
        with self._lock, closing(self._connect()) as conn, conn:
            for item in repairs:
                try:
                    memory_id = int(item.get("memory_id"))
                except (TypeError, ValueError):
                    continue
                kind = str(
                    item.get("kind") or item.get("new_kind") or ""
                ).strip().lower()
                if memory_id <= 0 or kind not in {"fact", "preference", "plan", "episode", "relation", "experience"}:
                    continue
                metadata = item.get("extra_metadata")
                if not isinstance(metadata, dict):
                    metadata = {}
                old_kind = str(item.get("old_kind") or "").strip().lower()
                row = conn.execute(
                    "SELECT kind, content, valid_until, extra_metadata FROM memories "
                    "WHERE id = ? AND archived = 0",
                    (memory_id,),
                ).fetchone()
                if row is None:
                    continue
                # 预览后被人工改过类型：不要用过期候选覆盖。
                if old_kind and str(row["kind"] or "").strip().lower() != old_kind:
                    continue
                content_hash = str(item.get("content_hash") or "")
                if content_hash and hashlib.sha1(
                    str(row["content"] or "").encode("utf-8")
                ).hexdigest() != content_hash:
                    continue
                # 保留预览后新增的参与者/证据等字段；审计字段以本次候选为准。
                merged = self._merge_extra_metadata(
                    self._parse_metadata(row["extra_metadata"]), metadata
                )
                merged["kind"] = kind
                for key in (
                    "kind_confidence",
                    "kind_reason",
                    "kind_source",
                    "kind_needs_review",
                    "kind_repaired_from",
                    "kind_repaired_at",
                    "kind_repaired_by",
                    "ttl_base_days",
                    "ttl_days",
                ):
                    if key in metadata:
                        merged[key] = metadata[key]
                candidate_until = item.get("valid_until")
                existing_until = row["valid_until"]
                if candidate_until is None:
                    final_until = existing_until
                elif existing_until is None:
                    final_until = candidate_until
                else:
                    final_until = max(float(existing_until), float(candidate_until))
                if old_kind and kind != old_kind:
                    merged.pop("kind_review_suggested", None)
                    merged.pop("kind_review_reason", None)
                if final_until is not None:
                    merged["ttl_days"] = round(
                        max(0.0, (float(final_until) - now) / 86400.0), 3
                    )
                cursor = conn.execute(
                    "UPDATE memories SET kind = ?, valid_until = ?, "
                    "extra_metadata = ?, updated_at = ?, "
                    "sender_role = COALESCE(?, sender_role) "
                    "WHERE id = ? AND archived = 0",
                    (
                        kind,
                        final_until,
                        json.dumps(merged, ensure_ascii=False),
                        now,
                        str(item.get("sender_role") or "").strip() or None,
                        memory_id,
                    ),
                )
                updated_rows = max(0, int(cursor.rowcount or 0))
                updated += updated_rows
                if updated_rows:
                    self._write_atom_savepoint(conn, memory_id)
        return updated

    def mark_kind_reviewed(
        self, memory_id: int, reviewer: str = "manual"
    ) -> bool:
        """人工确认分类后清除待复核标记，保留分类依据。"""
        try:
            target = int(memory_id)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT extra_metadata FROM memories "
                "WHERE id = ? AND archived = 0",
                (target,),
            ).fetchone()
            if row is None:
                return False
            metadata = self._parse_metadata(row["extra_metadata"])
            metadata["kind_needs_review"] = False
            metadata.pop("kind_review_suggested", None)
            metadata.pop("kind_review_reason", None)
            metadata["kind_reviewed_by"] = str(reviewer or "manual")[:32]
            metadata["kind_reviewed_at"] = time.time()
            conn.execute(
                "UPDATE memories SET extra_metadata = ?, updated_at = ? "
                "WHERE id = ? AND archived = 0",
                (json.dumps(metadata, ensure_ascii=False), time.time(), target),
            )
        return True

    def mark_kind_review(
        self, items: list[dict[str, Any]], reason: str = "分类置信度不足"
    ) -> int:
        """把低置信度候选标记为待复核，不改动 kind 列。"""
        if not items:
            return 0
        now = time.time()
        updated = 0
        with self._lock, closing(self._connect()) as conn, conn:
            for item in items:
                try:
                    memory_id = int(item.get("memory_id") or item.get("id"))
                except (TypeError, ValueError):
                    continue
                if memory_id <= 0:
                    continue
                row = conn.execute(
                    "SELECT extra_metadata FROM memories "
                    "WHERE id = ? AND archived = 0",
                    (memory_id,),
                ).fetchone()
                if row is None:
                    continue
                metadata = self._parse_metadata(row["extra_metadata"])
                metadata["kind_needs_review"] = True
                suggested = str(item.get("suggested_kind") or "").strip().lower()
                if suggested:
                    metadata["kind_review_suggested"] = suggested
                review_reason = str(
                    item.get("kind_reason") or reason
                ).strip()[:240]
                if review_reason:
                    # 不要覆盖当前类型的 kind_reason；建议依据单独存放，
                    # 避免出现 kind=fact 而 reason 描述 episode 的分叉。
                    metadata["kind_review_reason"] = review_reason
                conn.execute(
                    "UPDATE memories SET extra_metadata = ?, updated_at = ? "
                    "WHERE id = ? AND archived = 0",
                    (json.dumps(metadata, ensure_ascii=False), now, memory_id),
                )
                updated += 1
        return updated

    def get_stats(self) -> dict[str, Any]:
        """统计记忆总量、关联范围/角色数和最早、最近记忆时间。"""
        # 汇总条数、群/角色维度以及时间跨度供控制台状态卡展示。
        with self._lock, closing(self._connect()) as conn:
            total_row = conn.execute(
                "SELECT COUNT(*) AS total FROM memories"
            ).fetchone()
            total = int(total_row["total"]) if total_row else 0
            scope_row = conn.execute(
                "SELECT COUNT(DISTINCT group_scope) AS cnt FROM memories "
                "WHERE group_scope <> ''"
            ).fetchone()
            group_row = conn.execute(
                "SELECT COUNT(DISTINCT group_id) AS cnt FROM memories "
                "WHERE group_id <> ''"
            ).fetchone()
            role_row = conn.execute(
                "SELECT COUNT(DISTINCT role_id) AS cnt FROM memory_roles"
            ).fetchone()
            type_rows = conn.execute(
                "SELECT memory_type, COUNT(*) AS cnt FROM memories "
                "WHERE archived = 0 GROUP BY memory_type"
            ).fetchall()
            identity_rows = conn.execute(
                "SELECT sender_role, COUNT(*) AS cnt FROM memories "
                "WHERE archived = 0 GROUP BY sender_role"
            ).fetchall()
            archived_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE archived = 1"
            ).fetchone()
            range_row = conn.execute(
                "SELECT MIN(memory_time) AS oldest, MAX(memory_time) AS latest "
                "FROM memories"
            ).fetchone()

        oldest = (
            self._safe_float(range_row["oldest"], 0.0)
            if range_row and range_row["oldest"] is not None
            else None
        )
        latest = (
            self._safe_float(range_row["latest"], 0.0)
            if range_row and range_row["latest"] is not None
            else None
        )
        type_counts = {
            str(row["memory_type"] or "group"): int(row["cnt"]) for row in type_rows
        }
        identity_counts = {
            str(row["sender_role"] or "member"): int(row["cnt"])
            for row in identity_rows
        }
        return {
            "type_counts": {
                "personal": type_counts.get("personal", 0),
                "group": type_counts.get("group", 0),
                "private": type_counts.get("private", 0),
                "unknown": max(
                    0,
                    total
                    - sum(
                        type_counts.get(key, 0)
                        for key in ("personal", "group", "private")
                    )
                    - (int(archived_row["cnt"]) if archived_row else 0),
                ),
            },
            "identity_counts": {
                "owner": identity_counts.get("owner", 0),
                "group_owner": identity_counts.get("group_owner", 0),
                "group_admin": identity_counts.get("group_admin", 0),
                "member": identity_counts.get("member", 0),
            },
            "archived_count": int(archived_row["cnt"]) if archived_row else 0,
            "total_memories": total,
            "group_scope_count": int(scope_row["cnt"]) if scope_row else 0,
            "group_id_count": int(group_row["cnt"]) if group_row else 0,
            "role_count": int(role_row["cnt"]) if role_row else 0,
            "oldest_memory_time": oldest,
            "latest_memory_time": latest,
            "oldest_memory_time_iso": (
                self.format_timestamp_iso(oldest) if oldest is not None else None
            ),
            "latest_memory_time_iso": (
                self.format_timestamp_iso(latest) if latest is not None else None
            ),
            "display_timezone": self._timezone_name,
        }

    def scope_stats(self, limit_groups: int = 5) -> dict[str, Any]:
        """按可见性口径统计活跃记忆分布（r5 PR-08）。

        与 ``ScopeFilter`` 的口径一致：私聊作用域带 ``:private:`` 标记；空
        作用域按「是否有参与者」区分「随参与者跨群」与「旧全局层」；其余为
        绑定会话的群记忆。只统计 ``archived = 0`` 的活跃记忆。
        """
        try:
            limit = max(1, min(50, int(limit_groups)))
        except (TypeError, ValueError):
            limit = 5
        with self._lock, closing(self._connect()) as conn:
            private_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COUNT(DISTINCT group_scope) AS users "
                "FROM memories WHERE archived = 0 "
                "AND instr(lower(group_scope), ':private:') > 0"
            ).fetchone()
            global_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories m WHERE m.archived = 0 "
                "AND m.group_scope = '' AND NOT EXISTS ("
                "SELECT 1 FROM memory_roles r WHERE r.memory_id = m.id)"
            ).fetchone()
            cross_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories m WHERE m.archived = 0 "
                "AND m.group_scope = '' AND EXISTS ("
                "SELECT 1 FROM memory_roles r WHERE r.memory_id = m.id)"
            ).fetchone()
            session_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM memories WHERE archived = 0 "
                "AND group_scope <> '' AND instr(lower(group_scope), ':private:') = 0"
            ).fetchone()
            group_rows = conn.execute(
                "SELECT group_id, COUNT(*) AS cnt FROM memories "
                "WHERE archived = 0 AND group_id <> '' "
                "GROUP BY group_id ORDER BY cnt DESC, group_id ASC LIMIT ?",
                (limit,),
            ).fetchall()
        return {
            "private_users": int(private_row["users"] or 0) if private_row else 0,
            "global_count": int(global_row["cnt"] or 0) if global_row else 0,
            "group_top": [
                {"group_id": str(row["group_id"]), "count": int(row["cnt"])}
                for row in group_rows
            ],
            "visibility_counts": {
                "session": int(session_row["cnt"] or 0) if session_row else 0,
                "cross_group": int(cross_row["cnt"] or 0) if cross_row else 0,
                "private": int(private_row["cnt"] or 0) if private_row else 0,
                "global": int(global_row["cnt"] or 0) if global_row else 0,
            },
        }

    def consolidation_candidates(
        self,
        *,
        older_than_days: float = 7.0,
        group_scope: str = "",
        limit: int = 80,
        exact_scope: bool = False,
    ) -> list[dict[str, Any]]:
        """返回可参与巩固的旧记忆（含 embedding 与角色）。

        已过期（``valid_until`` 早于当前时间）的记忆不参与巩固，避免它们被
        合并后再写回时延长有效期「复活」（P1-2）。``exact_scope=True`` 时
        空作用域表示「只取全局层记忆」，否则空作用域表示不过滤（r3.3：巩固
        流程把全局层当成一个真实作用域处理，必须精确匹配）。
        """
        cutoff = time.time() - max(1.0, float(older_than_days)) * 86400
        now = time.time()
        where = [
            "m.archived = 0",
            "m.superseded_by IS NULL",
            "m.memory_time < ?",
            "(m.valid_until IS NULL OR m.valid_until >= ?)",
        ]
        params: list[Any] = [cutoff, now]
        if group_scope:
            where.append("m.group_scope = ?")
            params.append(str(group_scope))
        elif exact_scope:
            where.append("m.group_scope = ''")
        sql = (
            "SELECT m.* FROM memories m WHERE "
            + " AND ".join(where)
            + " ORDER BY m.memory_time ASC LIMIT ?"
        )
        params.append(max(1, int(limit)))
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            ids = [int(row["id"]) for row in rows]
            roles_map: dict[int, list[str]] = {}
            if ids:
                placeholders = ",".join("?" for _ in ids)
                for item in conn.execute(
                    f"SELECT memory_id, role_id FROM memory_roles "
                    f"WHERE memory_id IN ({placeholders})",
                    ids,
                ).fetchall():
                    roles_map.setdefault(int(item["memory_id"]), []).append(
                        str(item["role_id"])
                    )
        items = []
        for row in rows:
            item = self._row_to_item(row, roles_map.get(int(row["id"]), []))
            item["embedding"] = self._row_embedding(row)
            items.append(item)
        return items

    def list_group_scopes(self, include_global: bool = False) -> list[str]:
        """按字典序返回最多 200 个记忆作用域（r3.3 支持包含全局层）。

        ``include_global=True`` 时结果包含全局作用域空字符串 ``""``（即使库里
        还没有全局记忆），供巩固流程把全局层也纳入处理。
        """
        # 返回有限数量的作用域，供记忆筛选下拉框与定期巩固使用。
        where = "" if include_global else " WHERE group_scope <> ''"
        sql = (
            "SELECT DISTINCT group_scope FROM memories"
            f"{where} ORDER BY group_scope LIMIT 200"
        )
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql).fetchall()
        scopes = [str(row["group_scope"]) for row in rows]
        if include_global and "" not in scopes:
            scopes.append("")
        return scopes

    # ------------------------------------------------------------------ #
    # 语义检索
    # ------------------------------------------------------------------ #
    def search_memories(
        self,
        *,
        query_embedding: list[float] | None = None,
        recall_k: int = 20,
        role_ids: list[str] | None = None,
        role_match_mode: str = "any",
        group_scope: str = "",
        group_id: str = "",
        platform_id: str = "",
        start_time: float | None = None,
        end_time: float | None = None,
        sort_by: str = "relevance",
        sort_order: str = "desc",
        max_results: int = 10,
        scan_limit: int | None = None,
        scope_mode: str = "all",
        scope_filter: ScopeFilter | None = None,
    ) -> list[dict[str, Any]]:
        """先按结构化条件筛选，再可选地执行有限窗口内的语义召回。

        执行分为三个阶段：SQL 使用参数化条件筛选作用域、群号、平台、时间和
        角色；按记忆时间倒序最多读取 ``scan_limit`` 条候选并批量取回角色；
        若提供查询向量，则对候选逐条计算余弦相似度并先截取 ``recall_k``，
        最后按时间或相关度排序并应用 ``max_results``。因此扫描上限和召回数
        是两层不同的限制，前者约束数据库读取量，后者约束语义排序后的候选量。

        读路径不拿 ``_lock``：每次查询用独立连接，SQLite 允许并发读，写操作仍由
        写锁串行；这样词法 FTS 超时后即使线程仍持锁，向量检索也能立即执行（H1）。

        Args:
            query_embedding: 查询向量；为空时不计算相似度，按时间返回结果。
            recall_k: 语义相关候选的截取数量；小于等于 0 时不做该层截断。
            role_ids: 可选角色 ID 列表。
            role_match_mode: ``any`` 命中任一角色，``all`` 要求所有角色都关联。
            start_time: 可选包含式时间下界（Unix 秒）。
            end_time: 可选包含式时间上界（Unix 秒）。
            group_scope: 可选精确的规范作用域。
            group_id: 可选精确群号。
            platform_id: 可选精确平台 ID。
            sort_by: ``relevance`` 优先按相似度；否则按记忆时间。
            sort_order: ``asc`` 正序，其他值按倒序处理。
            max_results: 最终最大结果数；小于等于 0 时不截断结果。
            scan_limit: SQL 阶段的最大候选数量；未指定时采用实例默认值。
            scope_mode: ``all`` 时空作用域表示不限制（供控制台全库列表使用）；
                ``exact`` 时空作用域只匹配全局记忆（``group_scope = ''``），
                自动回忆必须用这一档，否则会把别的群的记忆当成全局记忆召回。
            scope_filter: 可见性条件；传入后忽略 ``group_scope`` / ``scope_mode``，
                自动回忆与模型工具统一走这一条路径。

        Returns:
            记忆摘要字典列表，语义检索项额外含 ``similarity`` 分数。
        """
        roles = self._normalize_role_ids(role_ids or [])
        mode = "all" if str(role_match_mode).strip().lower() == "all" else "any"

        where: list[str] = ["m.archived = 0", "m.superseded_by IS NULL"]
        params: list[Any] = []
        # 有效期过滤：过期的计划/事件不再参与召回，fact 类没有有效期。
        where.append("(m.valid_until IS NULL OR m.valid_until >= ?)")
        params.append(time.time())
        if scope_filter is not None:
            # 统一可见性：本会话 ∪ 本人参与。条件由 memory_scope 生成，
            # 与工具侧的 is_visible 共用同一条规则。
            clause, values = scope_filter.clause("m")
            where.append(clause)
            params.extend(values)
        elif group_scope:
            where.append("m.group_scope = ?")
            params.append(str(group_scope).strip())
        elif str(scope_mode).strip().lower() == "exact":
            # 空作用域在 exact 档表示「全局记忆」，必须精确匹配，不能用
            # 省略条件代替——那会扫描所有群/私聊的记忆，造成跨群串味。
            where.append("m.group_scope = ''")
        if group_id:
            where.append("m.group_id = ?")
            params.append(str(group_id).strip())
        if platform_id:
            where.append("m.platform_id = ?")
            params.append(str(platform_id).strip())
        if start_time is not None:
            where.append("m.memory_time >= ?")
            params.append(float(start_time))
        if end_time is not None:
            where.append("m.memory_time <= ?")
            params.append(float(end_time))
        if roles:
            placeholders = ",".join("?" for _ in roles)
            if mode == "all":
                where.append(
                    f"m.id IN (SELECT memory_id FROM memory_roles "
                    f"WHERE role_id IN ({placeholders}) "
                    f"GROUP BY memory_id HAVING COUNT(DISTINCT role_id) = ?)"
                )
                params.extend(roles)
                params.append(len(roles))
            else:
                where.append(
                    f"m.id IN (SELECT DISTINCT memory_id FROM memory_roles "
                    f"WHERE role_id IN ({placeholders}))"
                )
                params.extend(roles)

        # 只在 SQL 中生成筛选子句，所有外部值仍通过 params 绑定；LIMIT 也受
        # scan_limit 约束，避免在 Python 层一次性载入整个记忆库再做排序。
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""
        base_sql = "SELECT m.* FROM memories m" + where_sql
        limit = (
            self.default_scan_limit if scan_limit is None else max(1, int(scan_limit))
        )
        params.append(limit)

        has_query = bool(query_embedding)
        query_vec = [float(value) for value in (query_embedding or [])]

        if has_query:
            # 只取 id 与向量先算相似度，再取回前 K 条完整行：
            # 避免为上千条候选构造 item，也避免把正文整页读进内存。
            light_sql = (
                "SELECT m.id AS id, m.embedding AS embedding, "
                "m.embedding_blob AS embedding_blob FROM memories m"
                + where_sql
                + " ORDER BY m.memory_time DESC LIMIT ?"
            )
            with closing(self._connect()) as conn:
                light_rows = conn.execute(light_sql, params).fetchall()
            if not light_rows:
                return []
            scores = cosine_scores(
                query_vec,
                [row["embedding_blob"] or row["embedding"] for row in light_rows],
            )
            order = sorted(
                range(len(light_rows)), key=lambda index: scores[index], reverse=True
            )
            if recall_k > 0:
                order = order[: int(recall_k)]
            selected_ids = [int(light_rows[index]["id"]) for index in order]
            score_map = {int(light_rows[index]["id"]): scores[index] for index in order}
            with closing(self._connect()) as conn:
                placeholders = ",".join("?" for _ in selected_ids)
                row_map = {
                    int(row["id"]): row
                    for row in conn.execute(
                        f"SELECT m.* FROM memories m WHERE m.id IN ({placeholders})",
                        selected_ids,
                    ).fetchall()
                }
            roles_map = self._roles_map(selected_ids)
            candidates: list[dict[str, Any]] = []
            for memory_id in selected_ids:
                row = row_map.get(memory_id)
                if row is None:
                    continue
                item = self._row_to_item(row, roles_map.get(memory_id, []))
                item["similarity"] = score_map.get(memory_id, -1.0)
                candidates.append(item)
        else:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    base_sql + " ORDER BY m.memory_time DESC LIMIT ?", params
                ).fetchall()
            if not rows:
                return []
            ids = [int(row["id"]) for row in rows]
            roles_map = self._roles_map(ids)
            candidates = []
            for row in rows:
                item = self._row_to_item(row, roles_map.get(int(row["id"]), []))
                item["similarity"] = None
                candidates.append(item)

        reverse = str(sort_order).strip().lower() != "asc"
        if str(sort_by).strip().lower() == "relevance" and has_query:
            candidates.sort(
                key=lambda item: (
                    item["similarity"]
                    if isinstance(item["similarity"], (int, float))
                    else -1.0
                ),
                reverse=reverse,
            )
        else:
            candidates.sort(key=lambda item: item["memory_time"], reverse=reverse)

        if max_results > 0:
            return candidates[: int(max_results)]
        return candidates

    def get_recall_items_by_ids(
        self,
        memory_ids: list[int],
        *,
        scope_filter: ScopeFilter | None = None,
        group_scope: str = "",
        scope_mode: str = "exact",
    ) -> list[dict[str, Any]]:
        """按 ID 批量取出可召回的记忆条目（r45 图谱路复用）。

        只返回未归档、未被取代、未过期且作用域合规的记录；顺序与入参去重
        后的顺序一致，供图谱候选映射为完整记忆卡片。
        """
        ids: list[int] = []
        for raw in memory_ids or []:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value > 0 and value not in ids:
                ids.append(value)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        where = [
            f"m.id IN ({placeholders})",
            "m.archived = 0",
            "m.superseded_by IS NULL",
            "(m.valid_until IS NULL OR m.valid_until >= ?)",
        ]
        params: list[Any] = [*ids, time.time()]
        if scope_filter is not None:
            clause, values = scope_filter.clause("m")
            where.append(clause)
            params.extend(values)
        else:
            scope = str(group_scope or "").strip()
            if scope:
                where.append("m.group_scope = ?")
                params.append(scope)
            elif str(scope_mode).strip().lower() == "exact":
                where.append("m.group_scope = ''")
        sql = "SELECT m.* FROM memories m WHERE " + " AND ".join(where)
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(sql, params).fetchall()
                if not rows:
                    return []
                row_ids = [int(row["id"]) for row in rows]
                ph = ",".join("?" for _ in row_ids)
                role_rows = conn.execute(
                    f"SELECT memory_id, role_id FROM memory_roles "
                    f"WHERE memory_id IN ({ph}) ORDER BY memory_id, role_id",
                    row_ids,
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            logger.warning("[ActiveReply] 图谱候选读取失败: %s", exc)
            return []
        roles_map: dict[int, list[str]] = {}
        for role_row in role_rows:
            roles_map.setdefault(int(role_row["memory_id"]), []).append(
                str(role_row["role_id"])
            )
        by_id = {
            int(row["id"]): self._row_to_item(
                row, roles_map.get(int(row["id"]), [])
            )
            for row in rows
        }
        return [by_id[memory_id] for memory_id in ids if memory_id in by_id]

    def list_recent_recallable(
        self,
        *,
        scope_filter: ScopeFilter | None = None,
        group_scope: str = "",
        scope_mode: str = "exact",
        limit: int = 5,
        since: float = 0.0,
    ) -> list[dict[str, Any]]:
        """列出作用域内最近的可用记忆，供「近期记忆补位」（r44）使用。

        过滤口径与 ``search_lexical`` 一致：未归档、未被取代、未过期；
        只按 memory_time 倒序，不做相关性计算。
        """
        where = ["m.archived = 0", "m.superseded_by IS NULL"]
        where.append("(m.valid_until IS NULL OR m.valid_until >= ?)")
        params: list[Any] = [time.time()]
        if since and since > 0:
            where.append("m.memory_time >= ?")
            params.append(float(since))
        if scope_filter is not None:
            clause, values = scope_filter.clause("m")
            where.append(clause)
            params.extend(values)
        else:
            scope = str(group_scope or "").strip()
            if scope:
                where.append("m.group_scope = ?")
                params.append(scope)
            elif str(scope_mode).strip().lower() == "exact":
                where.append("m.group_scope = ''")
        params.append(max(1, int(limit)))
        sql = (
            "SELECT m.* FROM memories m WHERE "
            + " AND ".join(where)
            + " ORDER BY m.memory_time DESC, m.id DESC LIMIT ?"
        )
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(sql, params).fetchall()
                if not rows:
                    return []
                ids = [int(row["id"]) for row in rows]
                placeholders = ",".join("?" for _ in ids)
                role_rows = conn.execute(
                    f"SELECT memory_id, role_id FROM memory_roles "
                    f"WHERE memory_id IN ({placeholders}) ORDER BY memory_id, role_id",
                    ids,
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            logger.warning("[ActiveReply] 近期记忆补位检索失败: %s", exc)
            return []
        roles_map: dict[int, list[str]] = {}
        for role_row in role_rows:
            roles_map.setdefault(int(role_row["memory_id"]), []).append(
                str(role_row["role_id"])
            )
        return [
            self._row_to_item(row, roles_map.get(int(row["id"]), []))
            for row in rows
        ]

    def search_lexical(
        self,
        query: str,
        *,
        group_scope: str = "",
        scope_mode: str = "exact",
        limit: int = 20,
        scope_filter: ScopeFilter | None = None,
    ) -> list[dict[str, Any]]:
        """用 bigram 全文索引做关键词召回，不调用 embedding。

        只返回未归档、未被取代的记忆；作用域语义与 ``search_memories`` 一致。
        FTS5 不可用或查询没有有效检索词时返回空列表，调用方据此回退到向量检索。
        读路径不拿 ``_lock``（独立连接、SQLite 并发读），避免慢 FTS 阻塞向量检索（H1）。
        """
        grams = self._build_grams(query)
        if not grams or not self.fts_enabled:
            return []
        tokens = grams.split(" ")[:16]
        expression = " OR ".join(f'"{token}"' for token in tokens)
        # FTS5 的 MATCH 左操作数必须是表名本身，不能写成别名。
        where = ["memory_fts MATCH ?", "m.archived = 0", "m.superseded_by IS NULL"]
        where.append("(m.valid_until IS NULL OR m.valid_until >= ?)")
        params: list[Any] = [f"grams:({expression})", time.time()]
        if scope_filter is not None:
            clause, values = scope_filter.clause("m")
            where.append(clause)
            params.extend(values)
        else:
            scope = str(group_scope or "").strip()
            if scope:
                where.append("m.group_scope = ?")
                params.append(scope)
            elif str(scope_mode).strip().lower() == "exact":
                where.append("m.group_scope = ''")
        params.append(max(1, int(limit)))
        sql = (
            "SELECT m.* FROM memory_fts f JOIN memories m ON m.id = f.rowid "
            "WHERE " + " AND ".join(where) + " ORDER BY f.rank LIMIT ?"
        )
        with closing(self._connect()) as conn:
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.DatabaseError as exc:
                # F28：词法通道失败不能静默——启动自检会尝试修复，这里保留告警。
                if not self._lexical_error_logged:
                    self._lexical_error_logged = True
                    logger.warning("[ActiveReply] FTS 词法检索失败: %s", exc)
                else:
                    logger.debug("[ActiveReply] FTS 词法检索再次失败: %s", exc)
                return []
            if not rows:
                return []
            ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in ids)
            role_rows = conn.execute(
                f"SELECT memory_id, role_id FROM memory_roles "
                f"WHERE memory_id IN ({placeholders}) ORDER BY memory_id, role_id",
                ids,
            ).fetchall()
        roles_map: dict[int, list[str]] = {}
        for role_row in role_rows:
            roles_map.setdefault(int(role_row["memory_id"]), []).append(
                str(role_row["role_id"])
            )
        return [
            self._row_to_item(row, roles_map.get(int(row["id"]), [])) for row in rows
        ]

    def search_atoms(
        self,
        query: str,
        *,
        group_scope: str = "",
        scope_mode: str = "exact",
        limit: int = 20,
        scope_filter: ScopeFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Atom 词法召回（影子用）：只返回 active 原子且父记忆可召回的行。

        与 ``search_lexical`` 同源（bigram 查询 + FTS5 rank）；额外 JOIN 父表
        兜底父记忆的归档/过期/取代过滤，避免 Atom 状态陈旧时泄漏。仅用于
        影子对比，不参与正式召回；任何失败都返回空列表，不影响主链路。
        """
        grams = self._build_grams(query)
        if not grams or not self.atom_fts_enabled:
            return []
        tokens = grams.split(" ")[:16]
        expression = " OR ".join(f'"{token}"' for token in tokens)
        now = time.time()
        where = [
            "memory_atoms_fts MATCH ?",
            "a.status = 'active'",
            "m.archived = 0",
            "m.superseded_by IS NULL",
            "(m.valid_until IS NULL OR m.valid_until >= ?)",
        ]
        params: list[Any] = [f"grams:({expression})", now]
        if scope_filter is not None:
            clause, values = scope_filter.clause("m")
            where.append(clause)
            params.extend(values)
        else:
            scope = str(group_scope or "").strip()
            if scope:
                where.append("m.group_scope = ?")
                params.append(scope)
            elif str(scope_mode).strip().lower() == "exact":
                where.append("m.group_scope = ''")
        params.append(max(1, int(limit)))
        sql = (
            "SELECT a.id AS atom_id, a.memory_id, a.parent_memory_id, a.content,"
            " a.atom_type, a.status, f.rank AS rank"
            " FROM memory_atoms_fts f"
            " JOIN memory_atoms a ON a.id = f.rowid"
            " JOIN memories m ON m.id = a.memory_id"
            " WHERE " + " AND ".join(where) + " ORDER BY f.rank LIMIT ?"
        )
        with closing(self._connect()) as conn:
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.DatabaseError as exc:
                if not self._lexical_error_logged:
                    self._lexical_error_logged = True
                    logger.warning("[ActiveReply] Atom FTS 检索失败: %s", exc)
                return []
        return [
            {
                "atom_id": int(row["atom_id"]),
                "memory_id": int(row["memory_id"]),
                "parent_memory_id": int(row["parent_memory_id"] or 0),
                "content": str(row["content"] or ""),
                "atom_type": str(row["atom_type"] or ""),
                "status": str(row["status"] or ""),
                "rank": float(row["rank"] or 0.0),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------ #
    # 维护
    # ------------------------------------------------------------------ #
    def cleanup_legacy_records(self) -> dict[str, Any]:
        """把毫秒时间戳规范化，并刷新时区相关的元数据（幂等）。"""
        updated = 0
        normalized_ms = 0
        metadata_refreshed = 0
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT id, memory_time, extra_metadata FROM memories ORDER BY id"
            ).fetchall()
            now = time.time()
            cleaned_at = self.format_timestamp_iso(now)
            for row in rows:
                memory_id = int(row["id"])
                normalized_time, converted = self._normalize_timestamp(
                    self._safe_float(row["memory_time"], 0.0)
                )
                if converted:
                    normalized_ms += 1

                metadata = self._parse_metadata(row["extra_metadata"])
                previous = metadata.get("_active_reply_cleanup")
                previous_cleaned_at = (
                    str(previous.get("cleaned_at") or "").strip()
                    if isinstance(previous, dict)
                    else ""
                )
                payload = {
                    "version": 1,
                    "timezone": self._timezone_name,
                    "memory_time_iso": self.format_timestamp_iso(normalized_time),
                    "cleaned_at": previous_cleaned_at or cleaned_at,
                }
                changed = previous != payload
                if changed:
                    metadata["_active_reply_cleanup"] = payload
                    metadata_refreshed += 1
                if not converted and not changed:
                    continue
                conn.execute(
                    "UPDATE memories SET memory_time = ?, extra_metadata = ?, "
                    "updated_at = ? WHERE id = ?",
                    (
                        normalized_time,
                        json.dumps(metadata, ensure_ascii=False),
                        now,
                        memory_id,
                    ),
                )
                updated += 1

        return {
            "status": "ok",
            "scanned": len(rows),
            "updated": updated,
            "normalized_millisecond_timestamps": normalized_ms,
            "metadata_refreshed": metadata_refreshed,
            "display_timezone": self._timezone_name,
        }
