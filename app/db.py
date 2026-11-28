"""SQLite persistence: independent volume per role, explicit transactions,
and pinned snapshot sessions so reconciliation only reads committed data at
one consistent point in time per side."""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    price_cents INTEGER,
    status TEXT NOT NULL DEFAULT 'on_sale',   -- on_sale | delisted
    version INTEGER NOT NULL DEFAULT 1,
    updated_seq INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'user',      -- user | repair
    order_id TEXT
);

CREATE TABLE IF NOT EXISTS change_log (
    seq INTEGER PRIMARY KEY,                  -- 即该边全局版本号
    product_id INTEGER NOT NULL,
    action TEXT NOT NULL,                     -- price | delist | relist | repair_put | repair_delete
    origin TEXT NOT NULL,                     -- user | repair（“其他改动”只认 user）
    order_id TEXT,
    from_price_cents INTEGER,
    to_price_cents INTEGER,
    from_status TEXT,
    to_status TEXT,
    product_version INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_change_user ON change_log(origin, seq);
CREATE INDEX IF NOT EXISTS idx_change_order ON change_log(order_id);

CREATE TABLE IF NOT EXISTS digest_nodes (
    level INTEGER NOT NULL,                   -- 0 root, 1 大类, 2 中类, 3 商品叶
    prefix TEXT NOT NULL,
    hash TEXT NOT NULL,
    dcount INTEGER NOT NULL DEFAULT 0,
    updated_seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (level, prefix)
);

CREATE TABLE IF NOT EXISTS repair_applies (
    order_id TEXT NOT NULL,
    product_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'committed',
    outcome TEXT NOT NULL DEFAULT 'applied',  -- applied（already_applied 不另写行）
    price_cents INTEGER,
    pstatus TEXT,
    product_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (order_id, product_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL,                     -- pending | confirmed | completed | failed
    phase TEXT NOT NULL DEFAULT 'issued',
    central_global_version INTEGER NOT NULL DEFAULT 0,
    central_user_seq INTEGER NOT NULL DEFAULT 0,
    store_global_version INTEGER NOT NULL DEFAULT 0,
    store_user_seq INTEGER NOT NULL DEFAULT 0,
    reads_total INTEGER NOT NULL DEFAULT 0,
    central_reads INTEGER NOT NULL DEFAULT 0,
    store_reads INTEGER NOT NULL DEFAULT 0,
    empty_reads INTEGER NOT NULL DEFAULT 0,
    digest_reads INTEGER NOT NULL DEFAULT 0,
    diff_count INTEGER NOT NULL DEFAULT 0,
    clean INTEGER NOT NULL DEFAULT 0,
    dirty INTEGER NOT NULL DEFAULT 0,
    cashier_source TEXT NOT NULL DEFAULT 'central', -- central | store
    last_result TEXT,
    note TEXT,
    fail_flag INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    issued_at TEXT,
    confirmed_at TEXT,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS order_items (
    order_id TEXT NOT NULL,
    product_id INTEGER NOT NULL,
    diff_kind TEXT NOT NULL DEFAULT 'mismatch',
    central_exists INTEGER NOT NULL DEFAULT 0,
    central_price_cents INTEGER,
    central_status TEXT,
    central_version INTEGER NOT NULL DEFAULT 0,
    store_exists INTEGER NOT NULL DEFAULT 0,
    store_price_cents INTEGER,
    store_status TEXT,
    store_version INTEGER NOT NULL DEFAULT 0,
    target_exists INTEGER NOT NULL DEFAULT 1,
    target_price_cents INTEGER,
    target_status TEXT,
    item_status TEXT NOT NULL DEFAULT 'pending', -- pending | committed | confirmed | conflict | stale
    store_committed INTEGER NOT NULL DEFAULT 0,
    central_confirmed INTEGER NOT NULL DEFAULT 0,
    apply_count INTEGER NOT NULL DEFAULT 0,
    applied_version INTEGER,
    last_outcome TEXT,
    conflict_reason TEXT,
    PRIMARY KEY (order_id, product_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);

-- 流水回收（GC）：作业台账。每边本库独立，旧卷靠 IF NOT EXISTS 直接建表可用。
CREATE TABLE IF NOT EXISTS recycle_jobs (
    job_id TEXT PRIMARY KEY,                    -- 回收号，如 RCV-000001
    seq INTEGER NOT NULL UNIQUE,
    keep_recent INTEGER NOT NULL,               -- 开工时指定保留的最近已提交流水条数 0..64
    min_seq INTEGER NOT NULL,                   -- 开工时 change_log 最小 seq（扫描起点）
    max_seq_at_start INTEGER NOT NULL,          -- 开工时 change_log 最大 seq
    cutoff_seq INTEGER NOT NULL,                -- 仅 seq <= cutoff 的旧流水可回收；之后写入的 seq 更大，永不选中
    cursor_seq INTEGER NOT NULL,                -- 下一个待扫描 seq（进度游标，随步提交）
    eligible_count INTEGER NOT NULL DEFAULT 0,  -- 开工时冻结的可回收窗口行数
    status TEXT NOT NULL DEFAULT 'running',     -- running | completed
    step_count INTEGER NOT NULL DEFAULT 0,
    rows_read INTEGER NOT NULL DEFAULT 0,       -- 累计逐行读取条数
    rows_copied INTEGER NOT NULL DEFAULT 0,     -- 累计逐行复制（归档）条数
    rows_deleted INTEGER NOT NULL DEFAULT 0,    -- 累计逐行删除条数
    total_accesses INTEGER NOT NULL DEFAULT 0,  -- 累计实访问条数 = 读+复制+删
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);

-- 被回收流水的完整归档（逐行复制，审计可查；不再计入 change_log 的版本推导）
CREATE TABLE IF NOT EXISTS change_log_archive (
    seq INTEGER PRIMARY KEY,
    product_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    origin TEXT NOT NULL,
    order_id TEXT,
    from_price_cents INTEGER,
    to_price_cents INTEGER,
    from_status TEXT,
    to_status TEXT,
    product_version INTEGER,
    created_at TEXT NOT NULL,
    job_id TEXT NOT NULL,
    archived_at TEXT NOT NULL
) WITHOUT ROWID;
"""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + f".{int((time.time() % 1) * 1000):03d}Z"


class Snapshot:
    __slots__ = ("sid", "conn", "lock", "opened_at")

    def __init__(self, sid: str, conn: sqlite3.Connection) -> None:
        self.sid = sid
        self.conn = conn
        self.lock = threading.Lock()
        self.opened_at = time.time()


class Database:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or settings.db_path
        self._snapshots: dict[str, Snapshot] = {}
        self._snap_registry_lock = threading.Lock()
        self.init_schema()

    # ---------- connections / transactions ----------
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=20.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def reset(self) -> None:
        with self._snap_registry_lock:
            for snap in list(self._snapshots.values()):
                try:
                    snap.conn.close()
                except sqlite3.Error:
                    pass
            self._snapshots.clear()
        with self.tx() as conn:
            for table in (
                "order_items",
                "orders",
                "repair_applies",
                "digest_nodes",
                "change_log_archive",
                "change_log",
                "recycle_jobs",
                "products",
                "meta",
            ):
                conn.execute(f"DELETE FROM {table}")
            try:
                conn.execute("DELETE FROM sqlite_sequence")
            except sqlite3.Error:
                pass

    # ---------- meta / versions ----------
    @staticmethod
    def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
        row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
        return row["v"] if row is not None else default

    @staticmethod
    def set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
        conn.execute(
            "INSERT INTO meta(k,v) VALUES(?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, str(value)),
        )

    @staticmethod
    def global_version(conn: sqlite3.Connection) -> int:
        v = Database.get_meta(conn, "global_version", "0")
        return int(v or 0)

    @staticmethod
    def user_version(conn: sqlite3.Connection) -> int:
        # user_version_floor 在流水回收开工事务内被抬到“当时最新 user seq”，
        # 因此即使旧的 user 流水被逐行删除，人工改动版本也不会下降或回退。
        floor = int(Database.get_meta(conn, "user_version_floor", "0") or 0)
        row = conn.execute("SELECT COALESCE(MAX(seq),0) AS m FROM change_log WHERE origin='user'").fetchone()
        return max(floor, int(row["m"] or 0))

    def versions(self) -> dict[str, int]:
        with self.read_tx() as conn:
            return {
                "global_version": self.global_version(conn),
                "user_version": self.user_version(conn),
            }

    # ---------- pinned snapshots (same point in time) ----------
    def open_snapshot(self) -> dict[str, Any]:
        self._reap_snapshots()
        sid = uuid.uuid4().hex
        conn = self.connect()
        conn.execute("BEGIN")
        # 读一次 meta，确保快照已经建立，且版本与随后读到的摘要处于同一时点
        gv = self.global_version(conn)
        uv = self.user_version(conn)
        snap = Snapshot(sid, conn)
        with self._snap_registry_lock:
            self._snapshots[sid] = snap
        return {"snapshot_id": sid, "global_version": gv, "user_version": uv}

    def snapshot(self, sid: str) -> Snapshot:
        with self._snap_registry_lock:
            snap = self._snapshots.get(sid)
        if snap is None:
            raise KeyError(sid)
        if time.time() - snap.opened_at > settings.snapshot_ttl_seconds:
            self.close_snapshot(sid)
            raise TimeoutError(f"snapshot expired: {sid}")
        return snap

    def close_snapshot(self, sid: str) -> None:
        with self._snap_registry_lock:
            snap = self._snapshots.pop(sid, None)
        if snap is not None:
            try:
                snap.conn.rollback()  # 只读事务，rollback 即结束
                snap.conn.close()
            except sqlite3.Error:
                pass

    def _reap_snapshots(self) -> None:
        now = time.time()
        with self._snap_registry_lock:
            stale = [sid for sid, s in self._snapshots.items() if now - s.opened_at > settings.snapshot_ttl_seconds]
        for sid in stale:
            self.close_snapshot(sid)


db = Database()
