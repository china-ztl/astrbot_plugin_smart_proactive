"""Unit tests for SQLite storage, WAL connection closing, lease claims, and maintenance."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from storage import Storage


class TestStorage(unittest.TestCase):
    def test_windows_safe_close_and_schema_idempotent(self) -> None:
        # Must clean up TemporaryDirectory cleanly on Windows without PermissionError.
        with tempfile.TemporaryDirectory() as tmp:
            store = Storage(tmp)
            # Re-running init_db must stay idempotent.
            store.init_db()
            with store.connect() as db:
                tables = {
                    row["name"]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                expected = {
                    "chat_messages",
                    "sync_cursors",
                    "commitments",
                    "proactive_state",
                    "proactive_runs",
                    "claims",
                    "model_usage_logs",
                    "retry_state",
                }
                self.assertTrue(expected.issubset(tables))

                c_cols = {
                    row["name"]
                    for row in db.execute("PRAGMA table_info(commitments)").fetchall()
                }
                self.assertIn("time_precision", c_cols)
                self.assertIn("bypass_quiet_hours", c_cols)

                s_cols = {
                    row["name"]
                    for row in db.execute("PRAGMA table_info(proactive_state)").fetchall()
                }
                self.assertIn("sleep_muted_until", s_cols)
                self.assertIn("sleep_grace_count", s_cols)

                m_cols = {
                    row["name"]
                    for row in db.execute("PRAGMA table_info(chat_messages)").fetchall()
                }
                self.assertIn("is_non_text", m_cols)

    def test_acquire_and_release_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Storage(tmp)
            scope = "mock:FriendMessage:1001"
            tok1 = store.acquire_claim("proactive", scope, ttl_seconds=60.0, now=1000.0)
            self.assertIsNotNone(tok1)
            # Concurrent acquire while active must fail.
            self.assertIsNone(store.acquire_claim("proactive", scope, ttl_seconds=60.0, now=1020.0))
            # Wrong token cannot release.
            self.assertFalse(store.release_claim("proactive", scope, "wrong-token"))
            # Different kind is independent.
            tok_sync = store.acquire_claim("sync", scope, ttl_seconds=60.0, now=1020.0)
            self.assertIsNotNone(tok_sync)
            # Expired claim can be taken over.
            tok2 = store.acquire_claim("proactive", scope, ttl_seconds=60.0, now=1061.0)
            self.assertIsNotNone(tok2)
            self.assertNotEqual(tok1, tok2)
            self.assertTrue(store.release_claim("proactive", scope, tok2))
            self.assertTrue(store.release_claim("sync", scope, tok_sync))

    def test_state_messages_and_purge_preserves_pending_commitments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Storage(tmp)
            scope = "mock:FriendMessage:1002"
            st0 = store.get_state(scope)
            self.assertEqual(st0["unanswered_count"], 0)
            st1 = store.upsert_state(scope, unanswered_count=2, sleep_grace_count=1, now=5000.0)
            self.assertEqual(st1["unanswered_count"], 2)
            self.assertEqual(store.get_state(scope)["sleep_grace_count"], 1)

            store.record_message(scope, "user", "old", at=100.0)
            store.record_message(scope, "user", "[图片]", is_non_text=True, at=9000000.0)
            with store.connect() as db:
                db.execute(
                    """
                    INSERT INTO commitments(
                        scope, kind, summary, due_at, grace_until, status, created_at, updated_at
                    ) VALUES(?, 'callback', '早7点叫起床', 9001000.0, 9008200.0, 'pending', 100.0, 100.0)
                    """,
                    (scope,),
                )
                db.execute(
                    """
                    INSERT INTO model_usage_logs(created_at, purpose, status)
                    VALUES(100.0, 'proactive_generate', 'ok')
                    """
                )

            deleted = store.purge_expired(
                message_retention_days=30,
                usage_retention_days=30,
                now=9000100.0,
            )
            self.assertEqual(deleted["chat_messages"], 1)
            self.assertEqual(deleted["model_usage_logs"], 1)
            with store.connect() as db:
                msgs = db.execute("SELECT text, is_non_text FROM chat_messages WHERE scope=?", (scope,)).fetchall()
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0]["is_non_text"], 1)
                pending = db.execute("SELECT COUNT(*) FROM commitments WHERE scope=? AND status='pending'", (scope,)).fetchone()[0]
                self.assertEqual(pending, 1)


if __name__ == "__main__":
    unittest.main()
