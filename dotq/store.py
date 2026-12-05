"""SQLite 状态存储：任务台账、worktree 互斥锁、回执、通知队列、事件流水。

所有跨进程互斥与「只结束一次」都靠 BEGIN IMMEDIATE + 主键约束实现。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id              TEXT PRIMARY KEY,
    executor        TEXT NOT NULL,
    repo            TEXT NOT NULL,
    branch          TEXT NOT NULL,
    base_sha        TEXT NOT NULL,
    worktree        TEXT NOT NULL,
    worktree_key    TEXT NOT NULL,
    spec            TEXT NOT NULL,          -- 仅本地台账，绝不进回执/通知
    delivery_json   TEXT NOT NULL,
    timeout_sec     REAL NOT NULL,
    state           TEXT NOT NULL,
    created_at      REAL NOT NULL,
    started_at      REAL,
    ended_at        REAL,
    result          TEXT,
    reason          TEXT,
    commit_sha      TEXT,
    new_commits     INTEGER,
    cli_exit_code   INTEGER,
    cli_version     TEXT,
    lease_owner     TEXT,
    lease_until     REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    receipt_event_id TEXT,
    attempt         INTEGER NOT NULL DEFAULT 0,
    log_path        TEXT,
    model           TEXT,
    fallback_model  TEXT,
    parent_task_id  TEXT,
    suggested_model TEXT,
    effort          TEXT,             -- 旧字段：兼容别名，等于 confirmed_effort
    requested_effort TEXT,           -- 请求的等级（按单 --effort；未填为 NULL）
    confirmed_effort TEXT,           -- 实际确认的等级（不支持/未确认为 NULL）
    effort_status   TEXT,            -- not_requested | native_supported | unsupported | not_confirmed
    effort_note     TEXT             -- 判定依据，说明为何支持/不支持/未确认
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, created_at);
CREATE TABLE IF NOT EXISTS worktree_locks (
    worktree_key TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    owner        TEXT NOT NULL,
    acquired_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    event_id      TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL,
    executor      TEXT NOT NULL,
    branch        TEXT NOT NULL,
    commit_sha    TEXT,
    result        TEXT NOT NULL,
    ended_at      TEXT NOT NULL,
    reason        TEXT,
    created_at    REAL NOT NULL,
    payload_json  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    event_id       TEXT PRIMARY KEY,
    task_id        TEXT NOT NULL,
    state          TEXT NOT NULL,      -- pending | sent | failed | acked
    adapter        TEXT NOT NULL,
    endpoint       TEXT NOT NULL DEFAULT '',
    ext_id         TEXT,          -- GitHub 评论 ID
    ext_url        TEXT,          -- GitHub 评论链接
    ext_account    TEXT,          -- 发送账号 login
    attempts       INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT,
    created_at     REAL NOT NULL,
    sent_at        REAL,
    dot_acked_at   REAL,
    dot_ack_source TEXT,
    dot_ack_proof  TEXT,
    payload_json   TEXT NOT NULL       -- 白名单字段，不含日志/正文/凭据
);
CREATE INDEX IF NOT EXISTS idx_notif_state ON notifications(state);
CREATE TABLE IF NOT EXISTS events (
    event_id    TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,   -- execution_finished | notify_sent | dot_acked | notify_skipped
    created_at  REAL NOT NULL,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, created_at);
"""


class Store:
    def __init__(self, state_dir: str):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.receipt_dir = self.state_dir / "receipts"
        self.log_dir = self.state_dir / "logs"
        self.outbox_dir = Path(str(self.state_dir / "outbox"))
        for d in (self.receipt_dir, self.log_dir, self.outbox_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "dotq.sqlite3"
        self._init()

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA synchronous=FULL")
        return con

    def _init(self) -> None:
        con = self.connect()
        try:
            con.executescript(SCHEMA)
            con.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                ("1",),
            )
            # 轻量迁移：老库补上外部回执字段。
            cols = {r["name"] for r in con.execute("PRAGMA table_info(notifications)")}
            for name, decl in (
                ("ext_id", "TEXT"), ("ext_url", "TEXT"), ("ext_account", "TEXT"),
            ):
                if name not in cols:
                    con.execute("ALTER TABLE notifications ADD COLUMN %s %s" % (name, decl))
            tcols = {r["name"] for r in con.execute("PRAGMA table_info(tasks)")}
            for name, decl in (
                ("model", "TEXT"), ("fallback_model", "TEXT"),
                ("parent_task_id", "TEXT"), ("suggested_model", "TEXT"),
                ("effort", "TEXT"), ("requested_effort", "TEXT"),
                ("confirmed_effort", "TEXT"), ("effort_status", "TEXT"),
                ("effort_note", "TEXT"),
            ):
                if name not in tcols:
                    con.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (name, decl))
        finally:
            con.close()

    @contextmanager
    def transaction(self):
        con = self.connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except BaseException:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()

    def one(self, sql: str, args: tuple = ()) -> dict | None:
        con = self.connect()
        try:
            r = con.execute(sql, args).fetchone()
            return dict(r) if r else None
        finally:
            con.close()

    def all(self, sql: str, args: tuple = ()) -> list[dict]:
        con = self.connect()
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        finally:
            con.close()

    def execute(self, sql: str, args: tuple = ()) -> None:
        with self.transaction() as con:
            con.execute(sql, args)


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)
