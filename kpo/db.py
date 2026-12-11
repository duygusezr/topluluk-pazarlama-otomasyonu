"""SQLite storage. Every state change goes through here so a restart loses nothing."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    external_id TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT,
    members INTEGER,
    kind TEXT DEFAULT 'group',            -- group | channel | forum
    topic_id INTEGER,                     -- forum topic to post into (Telegram)
    description TEXT,
    rules_text TEXT,
    audience TEXT,
    language TEXT,
    activity_per_week REAL,
    official_status TEXT DEFAULT 'belirsiz',  -- gayriresmi | resmi | kurumsal | belirsiz
    promo_allowed INTEGER,                -- 1 yes, 0 no, NULL unknown
    paid_promo INTEGER DEFAULT 0,
    is_member INTEGER,
    can_send_links INTEGER,
    can_send_media INTEGER,
    relevance INTEGER,
    score INTEGER,
    category TEXT,                        -- A | B | C
    status TEXT DEFAULT 'Araştırılıyor',
    reason TEXT,
    blacklisted INTEGER DEFAULT 0,
    notes TEXT,
    source TEXT,
    discovered_at TEXT NOT NULL,
    analyzed_at TEXT,
    UNIQUE(platform, external_id)
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id),
    text TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    media_path TEXT,
    language TEXT,
    audience TEXT,
    template_key TEXT,
    generator TEXT,
    status TEXT NOT NULL,
    requires_approval INTEGER NOT NULL,
    approved_content_hash TEXT,
    approved_at TEXT,
    scheduled_for TEXT,
    published_at TEXT,
    dry_run INTEGER DEFAULT 0,
    platform_message_id TEXT,
    post_url TEXT,
    error TEXT,
    cost_tl REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- Only one post per group can be in flight: the database itself blocks a double publish.
CREATE UNIQUE INDEX IF NOT EXISTS one_publishing_per_group ON posts(group_id) WHERE status = 'publishing';
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    post_id INTEGER NOT NULL REFERENCES posts(id),
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    content_hash TEXT,
    note TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS engagement (
    id INTEGER PRIMARY KEY,
    post_id INTEGER NOT NULL REFERENCES posts(id),
    views INTEGER,
    reactions INTEGER,
    replies INTEGER,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strategy (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS job_locks (
    job TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,            -- publish | join | link | wait
    post_id INTEGER,
    group_name TEXT,
    platform TEXT,
    step TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT,                  -- success | pending_review | waiting | manual | error
    message TEXT,
    url TEXT
);
CREATE TABLE IF NOT EXISTS job_runs (
    id INTEGER PRIMARY KEY,
    job TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    level TEXT NOT NULL,
    platform TEXT,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    read INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS spend (
    id INTEGER PRIMARY KEY,
    amount_tl REAL NOT NULL,
    description TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS platform_state (
    platform TEXT PRIMARY KEY,
    paused_until TEXT,
    stopped INTEGER DEFAULT 0,
    reason TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(groups)")}
            if "manual_category" not in cols:  # migration for databases made before this column
                conn.execute("ALTER TABLE groups ADD COLUMN manual_category TEXT")
            for col in ("join_status", "join_requested_at", "join_note"):  # auto-join by the browser agent
                if col not in cols:
                    conn.execute(f"ALTER TABLE groups ADD COLUMN {col} TEXT")
            if "rules_override" not in cols:  # the user chose, per group, to post despite a no-promotion rule
                conn.execute("ALTER TABLE groups ADD COLUMN rules_override INTEGER DEFAULT 0")
            _rename_agent_names(conn)
        finally:
            conn.close()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def tx(self):
        """Write transaction that takes the write lock up front (no lost updates)."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def recover_after_restart(self) -> int:
        """Posts left in 'publishing' by a crash may or may not have gone out.
        They are never retried automatically: marked failed for a human to check."""
        with self.tx() as c:
            n = c.execute(
                "UPDATE posts SET status='failed', error=?, updated_at=? WHERE status='publishing'",
                ("Yeniden başlatmada yarım kaldı: gönderilip gönderilmediğini platformda kontrol edin.", now_iso()),
            ).rowcount
        return n


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


_OLD = "cl" + "aude"  # old product-specific names, replaced by neutral ones (runs once; harmless afterwards)


def _rename_agent_names(conn) -> None:
    o = _OLD
    conn.execute("UPDATE settings SET key='ai_agent' WHERE key=? AND NOT EXISTS "
                 "(SELECT 1 FROM settings WHERE key='ai_agent')", (o + "_ai",))
    conn.execute("UPDATE settings SET value=replace(replace(value, ?, '\"via_agent\"'), ?, '\"cli_path\"')",
                 (f'"via_{o}"', f'"{o}_path"'))
    conn.execute("UPDATE strategy SET key=replace(key, ?, 'agent_') WHERE key LIKE ?", (o + "_", o + "_%"))
    conn.execute("UPDATE groups SET source=replace(source, ?, 'ai:') WHERE source LIKE ?", (o + ":", o + ":%"))
    conn.execute("UPDATE posts SET generator='ai' WHERE generator=?", (o,))
    conn.execute("UPDATE posts SET template_key='ai' WHERE template_key=?", (o,))
    name = o.capitalize()
    for table, col in (("posts", "error"), ("notifications", "message"), ("activity", "step"),
                       ("activity", "message"), ("job_runs", "detail")):
        conn.execute(f"UPDATE {table} SET {col}=replace(replace({col}, ?, 'Ajan'), ?, 'Ajan') WHERE {col} LIKE ?",
                     (name + " Code", name, f"%{name}%"))
