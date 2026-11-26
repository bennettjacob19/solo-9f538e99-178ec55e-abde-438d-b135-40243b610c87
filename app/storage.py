"""SQLite 持久化：A/B 分区、安装会话、逐页进度、启动事件。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS partitions (
    slot       TEXT PRIMARY KEY,
    data       BLOB NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id                  TEXT PRIMARY KEY,
    target_slot         TEXT NOT NULL,
    base_slot           TEXT NOT NULL,
    page_size           INTEGER NOT NULL,
    page_count          INTEGER NOT NULL,
    target_sha256       TEXT NOT NULL,
    target_blob         BLOB NOT NULL,
    max_transfer_bytes  INTEGER NOT NULL,
    max_base_reads      INTEGER NOT NULL,
    status              TEXT NOT NULL,
    total_transfer_bytes INTEGER NOT NULL,
    total_base_reads    INTEGER NOT NULL,
    transferred_bytes   INTEGER NOT NULL DEFAULT 0,
    base_reads          INTEGER NOT NULL DEFAULT 0,
    verify_ok           INTEGER,
    verify_detail       TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plan_pages (
    session_id  TEXT NOT NULL REFERENCES sessions(id),
    idx         INTEGER NOT NULL,
    method      TEXT NOT NULL,              -- same | raw | xor_zlib
    payload     BLOB,
    payload_len INTEGER NOT NULL DEFAULT 0,
    cost_bytes  INTEGER NOT NULL,
    cost_reads  INTEGER NOT NULL,
    raw_option_bytes INTEGER,
    xor_option_bytes INTEGER,
    status      TEXT NOT NULL,              -- reused | pending | written
    restored_sha12 TEXT,
    updated_at  TEXT,
    PRIMARY KEY (session_id, idx)
);

CREATE TABLE IF NOT EXISTS boot_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    event_type  TEXT NOT NULL,              -- boot | confirm | init
    selected_slot TEXT,
    boot_role   TEXT,                       -- confirmed | trial | rollback
    reason      TEXT,
    summary_json TEXT NOT NULL,
    boot_id     INTEGER                     -- 启动号：每次模拟启动/回退递增
);
"""

DEFAULT_DB_PATH = "data/gateway.db"


def resolve_db_path() -> str:
    return (
        os.environ.get("GATEWAY_DB_PATH")
        or os.environ.get("DB_PATH")
        or DEFAULT_DB_PATH
    )


class Store:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = str(path or resolve_db_path())
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        # isolation_level=None：显式 BEGIN/COMMIT 由 tx() 管理，
        # 这样看门狗进程与服务进程都能用 BEGIN IMMEDIATE 做“检查并提交”。
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    @contextmanager
    def tx(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常退出提交，异常回滚，最终关闭连接。

        默认 BEGIN IMMEDIATE（进入即取写锁）：网关服务与独立看门狗两个进程
        并发写时，deferred 事务的“读快照升级为写”会撞上 SQLITE_BUSY_SNAPSHOT
        （busy_timeout 不重试），IMMEDIATE 则走 busy_timeout 等待，避免
        database is locked。单写者模型下代价可忽略。
        """
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            # 老库迁移：boot_events 增加 boot_id 列（启动号）
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(boot_events)").fetchall()
            }
            if "boot_id" not in cols:
                conn.execute("ALTER TABLE boot_events ADD COLUMN boot_id INTEGER")
        finally:
            conn.close()


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
    else:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
