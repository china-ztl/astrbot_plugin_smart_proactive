"""Windows-safe SQLite storage, schema migration, and lease claims."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time
from typing import Any
import uuid

DEFAULT_DB_NAME = "proactive.sqlite3"

_STATE_DEFAULTS: dict[str, Any] = {
    "unanswered_count": 0,
    "next_routine_at": 0.0,
    "last_sent_at": 0.0,
    "last_user_at": 0.0,
    "last_track": "",
    "last_reason": "",
    "sleep_muted_until": 0.0,
    "sleep_entered_at": 0.0,
    "sleep_grace_count": 0,
    "updated_at": 0.0,
}

_STATE_UPDATABLE_COLS = frozenset(_STATE_DEFAULTS.keys())

_REQUIRED_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "chat_messages": (
        ("sender_name", "TEXT NOT NULL DEFAULT ''"),
        ("is_non_text", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "sync_cursors": (
        ("last_status", "TEXT NOT NULL DEFAULT ''"),
        ("last_summary", "TEXT NOT NULL DEFAULT ''"),
    ),
    "commitments": (
        ("next_check_at", "REAL NOT NULL DEFAULT 0"),
        ("defer_count", "INTEGER NOT NULL DEFAULT 0"),
        ("time_precision", "TEXT NOT NULL DEFAULT 'estimated'"),
        ("bypass_quiet_hours", "INTEGER NOT NULL DEFAULT 0"),
        ("last_reason", "TEXT NOT NULL DEFAULT ''"),
    ),
    "proactive_state": (
        ("sleep_muted_until", "REAL NOT NULL DEFAULT 0"),
        ("sleep_entered_at", "REAL NOT NULL DEFAULT 0"),
        ("sleep_grace_count", "INTEGER NOT NULL DEFAULT 0"),
    ),
    "model_usage_logs": (
        ("is_fallback", "INTEGER NOT NULL DEFAULT 0"),
        ("usage_reported", "INTEGER NOT NULL DEFAULT 0"),
        ("error_type", "TEXT NOT NULL DEFAULT ''"),
    ),
}


@contextmanager
def sqlite_conn(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    """Open a WAL-mode SQLite connection and guarantee conn.close() on exit."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            yield conn
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, specs: tuple[tuple[str, str], ...]) -> None:
    existing = {
        str(row["name"])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    for col_name, col_def in specs:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


class Storage:
    """SQLite persistence manager for proactive scheduling, commitments, and usage logs."""

    def __init__(self, data_dir: Path | str, db_name: str = DEFAULT_DB_NAME) -> None:
        self.data_dir = Path(data_dir)
        self.db_path = self.data_dir / db_name
        self.init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with sqlite_conn(self.db_path) as conn:
            yield conn

    def init_db(self) -> None:
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    source TEXT NOT NULL,
                    is_non_text INTEGER NOT NULL DEFAULT 0,
                    at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_messages_scope_id
                    ON chat_messages(scope, id);
                CREATE INDEX IF NOT EXISTS idx_chat_messages_scope_at
                    ON chat_messages(scope, at);

                CREATE TABLE IF NOT EXISTS sync_cursors (
                    scope TEXT PRIMARY KEY,
                    last_msg_id INTEGER NOT NULL DEFAULT 0,
                    last_sync_at REAL NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_summary TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS commitments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'callback',
                    summary TEXT NOT NULL,
                    context TEXT NOT NULL DEFAULT '',
                    due_at REAL NOT NULL,
                    grace_until REAL NOT NULL,
                    next_check_at REAL NOT NULL DEFAULT 0,
                    defer_count INTEGER NOT NULL DEFAULT 0,
                    time_precision TEXT NOT NULL DEFAULT 'estimated',
                    bypass_quiet_hours INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending',
                    source TEXT NOT NULL DEFAULT 'auto',
                    last_reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_commitments_scope_status_due
                    ON commitments(scope, status, due_at);

                CREATE TABLE IF NOT EXISTS proactive_state (
                    scope TEXT PRIMARY KEY,
                    unanswered_count INTEGER NOT NULL DEFAULT 0,
                    next_routine_at REAL NOT NULL DEFAULT 0,
                    last_sent_at REAL NOT NULL DEFAULT 0,
                    last_user_at REAL NOT NULL DEFAULT 0,
                    last_track TEXT NOT NULL DEFAULT '',
                    last_reason TEXT NOT NULL DEFAULT '',
                    sleep_muted_until REAL NOT NULL DEFAULT 0,
                    sleep_entered_at REAL NOT NULL DEFAULT 0,
                    sleep_grace_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS proactive_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope TEXT NOT NULL,
                    day TEXT NOT NULL,
                    track TEXT NOT NULL,
                    commitment_id INTEGER,
                    state TEXT NOT NULL,
                    fingerprint TEXT,
                    message TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    attempted REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_proactive_runs_scope_day_state
                    ON proactive_runs(scope, day, state, track);
                CREATE INDEX IF NOT EXISTS idx_proactive_runs_scope_fp_at
                    ON proactive_runs(scope, fingerprint, attempted);

                CREATE TABLE IF NOT EXISTS claims (
                    kind TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    token TEXT NOT NULL,
                    expires REAL NOT NULL,
                    PRIMARY KEY (kind, scope)
                );

                CREATE TABLE IF NOT EXISTS model_usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    scope TEXT NOT NULL DEFAULT '',
                    purpose TEXT NOT NULL,
                    provider_id TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT '',
                    is_fallback INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    input_other INTEGER NOT NULL DEFAULT 0,
                    input_cached INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    usage_reported INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    error_type TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_usage_created_purpose
                    ON model_usage_logs(created_at, purpose);

                CREATE TABLE IF NOT EXISTS retry_state (
                    kind TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    day TEXT NOT NULL,
                    failures INTEGER NOT NULL DEFAULT 0,
                    next_retry_at REAL NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (kind, scope, day)
                );
                """
            )
            for table, specs in _REQUIRED_COLUMNS.items():
                _ensure_columns(db, table, specs)

    def acquire_claim(
        self,
        kind: str,
        scope: str,
        ttl_seconds: float = 120.0,
        *,
        now: float | None = None,
    ) -> str | None:
        """Atomically acquire a lease token for (kind, scope); returns None if held."""
        ts = time.time() if now is None else float(now)
        ttl = max(1.0, float(ttl_seconds))
        token = uuid.uuid4().hex
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM claims WHERE kind=? AND scope=? AND expires<=?",
                (kind, scope, ts),
            )
            cur = db.execute(
                "INSERT OR IGNORE INTO claims(kind, scope, token, expires) VALUES(?, ?, ?, ?)",
                (kind, scope, token, ts + ttl),
            )
            if cur.rowcount == 1:
                return token
        return None

    def release_claim(self, kind: str, scope: str, token: str) -> bool:
        """Release lease only when token matches."""
        if not token:
            return False
        with self.connect() as db:
            cur = db.execute(
                "DELETE FROM claims WHERE kind=? AND scope=? AND token=?",
                (kind, scope, token),
            )
            return cur.rowcount > 0

    def get_state(self, scope: str) -> dict[str, Any]:
        """Fetch scope runtime state with safe defaults."""
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM proactive_state WHERE scope=?",
                (scope,),
            ).fetchone()
        out = {"scope": scope, **_STATE_DEFAULTS}
        if row is not None:
            for key in _STATE_DEFAULTS:
                val = row[key]
                out[key] = val if val is not None else _STATE_DEFAULTS[key]
        return out

    def upsert_state(self, scope: str, *, now: float | None = None, **fields: Any) -> dict[str, Any]:
        """Update whitelisted fields in proactive_state atomically."""
        ts = time.time() if now is None else float(now)
        clean = {k: v for k, v in fields.items() if k in _STATE_UPDATABLE_COLS}
        clean.setdefault("updated_at", ts)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM proactive_state WHERE scope=?",
                (scope,),
            ).fetchone()
            merged = dict(_STATE_DEFAULTS)
            if row is not None:
                for key in _STATE_DEFAULTS:
                    if row[key] is not None:
                        merged[key] = row[key]
            merged.update(clean)
            db.execute(
                """
                INSERT INTO proactive_state(
                    scope, unanswered_count, next_routine_at, last_sent_at, last_user_at,
                    last_track, last_reason, sleep_muted_until, sleep_entered_at,
                    sleep_grace_count, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET
                    unanswered_count=excluded.unanswered_count,
                    next_routine_at=excluded.next_routine_at,
                    last_sent_at=excluded.last_sent_at,
                    last_user_at=excluded.last_user_at,
                    last_track=excluded.last_track,
                    last_reason=excluded.last_reason,
                    sleep_muted_until=excluded.sleep_muted_until,
                    sleep_entered_at=excluded.sleep_entered_at,
                    sleep_grace_count=excluded.sleep_grace_count,
                    updated_at=excluded.updated_at
                """,
                (
                    scope,
                    int(merged["unanswered_count"]),
                    float(merged["next_routine_at"]),
                    float(merged["last_sent_at"]),
                    float(merged["last_user_at"]),
                    str(merged["last_track"] or ""),
                    str(merged["last_reason"] or ""),
                    float(merged["sleep_muted_until"]),
                    float(merged["sleep_entered_at"]),
                    int(merged["sleep_grace_count"]),
                    float(merged["updated_at"]),
                ),
            )
        return {"scope": scope, **merged}

    def record_message(
        self,
        scope: str,
        role: str,
        text: str,
        *,
        source: str = "chat",
        sender_name: str = "",
        is_non_text: bool = False,
        at: float | None = None,
    ) -> int:
        """Append a lightweight chat message record and return its row id."""
        ts = time.time() if at is None else float(at)
        clean_role = "assistant" if role == "assistant" else "user"
        with self.connect() as db:
            cur = db.execute(
                """
                INSERT INTO chat_messages(scope, role, sender_name, text, source, is_non_text, at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope,
                    clean_role,
                    str(sender_name or "")[:64],
                    str(text or "")[:2000],
                    str(source or "chat")[:32],
                    1 if is_non_text else 0,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def purge_expired(
        self,
        message_retention_days: int = 30,
        usage_retention_days: int = 30,
        run_retention_days: int = 35,
        *,
        now: float | None = None,
    ) -> dict[str, int]:
        """Clean up expired logs without touching pending commitments or runtime state."""
        ts = time.time() if now is None else float(now)
        deleted = {"chat_messages": 0, "model_usage_logs": 0, "proactive_runs": 0, "claims": 0}
        with self.connect() as db:
            if int(message_retention_days) > 0:
                cutoff = ts - int(message_retention_days) * 86400.0
                deleted["chat_messages"] = db.execute(
                    "DELETE FROM chat_messages WHERE at<?",
                    (cutoff,),
                ).rowcount
            if int(usage_retention_days) > 0:
                cutoff = ts - int(usage_retention_days) * 86400.0
                deleted["model_usage_logs"] = db.execute(
                    "DELETE FROM model_usage_logs WHERE created_at<?",
                    (cutoff,),
                ).rowcount
            if int(run_retention_days) > 0:
                cutoff = ts - int(run_retention_days) * 86400.0
                deleted["proactive_runs"] = db.execute(
                    "DELETE FROM proactive_runs WHERE attempted<?",
                    (cutoff,),
                ).rowcount
            deleted["claims"] = db.execute(
                "DELETE FROM claims WHERE expires<=?",
                (ts,),
            ).rowcount
        return deleted
