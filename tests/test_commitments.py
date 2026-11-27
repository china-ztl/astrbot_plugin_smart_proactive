"""Unit tests for commitment extraction, anti-loop cursors, 4 deferral guardrails, and upcoming queries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commitments import CommitmentManager, compute_defer_result
from scope_config import resolve_scope_config, resolve_zone
from storage import Storage


class TestCommitments(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(self.tmp.name)
        self.scope = "p1:FriendMessage:1001"
        self.zone = resolve_zone("Asia/Shanghai")

    def _cfg(self, _scope: str) -> dict:
        return resolve_scope_config({"enabled_platforms": ["p1"], "private_allowlist": [self.scope], "quiet_hours": "23:30-07:30"})

    def test_anti_loop_excludes_proactive_from_pending_delta_and_debounce(self) -> None:
        cm = CommitmentManager(self.storage, self._cfg)
        base_ts = 1_700_000_000.0
        # Proactive message must NOT create pending extraction delta
        self.storage.record_message(self.scope, "assistant", "等我忙完再找你聊", source="proactive_reply", at=base_ts)
        self.assertFalse(cm.has_pending_delta(self.scope, now=base_ts + 200.0)["pending"])

        # Real user message triggers debounce
        self.storage.record_message(self.scope, "user", "半小时后喊我一下", source="chat", at=base_ts + 10.0)
        d1 = cm.has_pending_delta(self.scope, now=base_ts + 40.0)
        self.assertTrue(d1["pending"])
        self.assertFalse(d1["ready_for_sync"])

        # Ready once debounce (90s) elapses
        d2 = cm.has_pending_delta(self.scope, now=base_ts + 105.0)
        self.assertTrue(d2["ready_for_sync"])

    def test_sync_add_dedup_update_cancel_and_parse_error(self) -> None:
        now_dt = datetime(2026, 11, 27, 20, 0, tzinfo=self.zone)
        now_ts = now_dt.timestamp()
        self.storage.record_message(self.scope, "user", "我先去洗澡了，洗完回来找你", source="chat", at=now_ts - 120.0)

        captured_prompts: list[str] = []
        responses: list[str] = [
            "broken json {{{",
            json.dumps({
                "has_change": True,
                "commitments_add": [{
                    "kind": "callback",
                    "summary": "洗完澡回来找用户聊天",
                    "due_at": "2026-11-27 20:30",
                    "context": "用户去洗澡",
                    "grace_minutes": 120,
                    "time_precision": "estimated",
                    "bypass_quiet_hours": False,
                }],
                "commitments_update": [],
                "commitments_cancel": [],
                "commitments_complete": [],
                "summary": "登记洗澡回调",
            }, ensure_ascii=False),
        ]

        async def fake_llm(**kwargs) -> str:
            captured_prompts.append(kwargs["prompt"])
            return responses.pop(0)

        cm = CommitmentManager(self.storage, self._cfg, llm_caller=fake_llm)

        # First call returns malformed JSON -> cursor must NOT advance
        r1 = asyncio.run(cm.sync_scope(self.scope, now=now_dt, force=True))
        self.assertFalse(r1["ok"])
        self.assertEqual(cm.get_cursor(self.scope)["last_msg_id"], 0)

        # Second call succeeds -> adds commitment and advances cursor
        r2 = asyncio.run(cm.sync_scope(self.scope, now=now_dt, force=True))
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["added"], 1)
        self.assertGreater(cm.get_cursor(self.scope)["last_msg_id"], 0)

        items = cm.list_commitments(self.scope, now=now_dt, include_closed=False)
        self.assertEqual(len(items), 1)
        cid = items[0]["id"]
        self.assertEqual(items[0]["time_precision"], "estimated")
        self.assertFalse(items[0]["bypass_quiet_hours"])

        # Toggle bypass_quiet_hours manually from dashboard
        self.assertTrue(cm.update_commitment(self.scope, cid, bypass_quiet_hours=True, now=now_dt))
        self.assertTrue(cm.list_commitments(self.scope, now=now_dt, include_closed=False)[0]["bypass_quiet_hours"])

        # New message updates same commitment via commitments_update
        self.storage.record_message(self.scope, "user", "算了不聊了直接睡", source="chat", at=now_ts + 60.0)
        responses.append(json.dumps({
            "has_change": True,
            "commitments_add": [],
            "commitments_update": [],
            "commitments_cancel": [{"id": cid, "reason": "用户改主意先睡"}],
            "commitments_complete": [],
            "summary": "已取消洗澡约定",
        }, ensure_ascii=False))
        r3 = asyncio.run(cm.sync_scope(self.scope, now=now_ts + 200.0, force=True))
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["cancelled"], 1)
        self.assertEqual(cm.list_commitments(self.scope, now=now_ts + 200.0, include_closed=False), [])

    def test_defer_guardrails_and_upcoming_ordering(self) -> None:
        local_now = datetime(2026, 11, 27, 23, 40, tzinfo=self.zone)
        at = local_now.timestamp()
        row = {
            "id": 1,
            "created_at": at - 3600.0,
            "grace_until": at + 1800.0,
            "defer_count": 0,
        }
        # 1. cancel
        c_res = compute_defer_result(row, skip_action="cancel", defer_minutes=30, defer_to="", reason="不用了", local_now=local_now)
        self.assertEqual(c_res["status"], "cancelled")

        # 2. HH:MM target crosses midnight + auto-extends grace_until capped within 36h
        d_res = compute_defer_result(row, skip_action="defer", defer_minutes=30, defer_to="08:00", reason="天亮再喊", local_now=local_now)
        self.assertEqual(d_res["action"], "deferred")
        self.assertEqual(d_res["defer_count"], 1)
        expected_8am = (local_now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0).timestamp()
        self.assertAlmostEqual(d_res["next_check_at"], expected_8am, delta=1.0)
        self.assertGreater(d_res["grace_until"], expected_8am)

        # 3. Clamping lower bound [now + 5m]
        min_res = compute_defer_result(row, skip_action="defer", defer_minutes=1, defer_to="", reason="等会", local_now=local_now)
        self.assertAlmostEqual(min_res["next_check_at"], at + 300.0, delta=1.0)

        # 4. 4th deferral expires
        maxed_row = {**row, "defer_count": 3}
        exp_res = compute_defer_result(maxed_row, skip_action="defer", defer_minutes=30, defer_to="", reason="又推迟", local_now=local_now)
        self.assertEqual(exp_res["status"], "expired")

        # Test postpone_past_quiet_hours does NOT increment defer_count & upcoming ordering
        cm = CommitmentManager(self.storage, self._cfg)
        c1 = cm.add_manual_commitment(self.scope, "明天早起", due_iso="2026-11-28 07:00", bypass_quiet_hours=True, now=local_now)
        c2 = cm.add_manual_commitment(self.scope, "明晚开黑", due_iso="2026-11-28 20:00", bypass_quiet_hours=False, now=local_now)
        assert c1 and c2
        up = cm.upcoming_commitments(self.scope, now=local_now)
        self.assertEqual([x["id"] for x in up], [c1["id"], c2["id"]])
        self.assertTrue(cm.postpone_past_quiet_hours(self.scope, c1["id"], at + 3600.0, now=local_now))
        refreshed = [x for x in cm.list_commitments(self.scope, now=local_now, include_closed=False) if x["id"] == c1["id"]][0]
        self.assertEqual(refreshed["defer_count"], 0)


if __name__ == "__main__":
    unittest.main()
