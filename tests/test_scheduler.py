"""Unit tests for dual-track scheduler, 3-layer quiet bypass, bedtime mute+grace, and invariants."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commitments import CommitmentManager
from scheduler import (
    ProactiveScheduler,
    evaluate_commitment_quiet_gate,
    is_bedtime_light_closing,
    is_sleep_farewell,
)
from scope_config import resolve_scope_config, resolve_zone
from storage import Storage


class TestScheduler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.storage = Storage(self.tmp.name)
        self.scope = "p1:FriendMessage:1001"
        self.zone = resolve_zone("Asia/Shanghai")
        self.root_cfg: dict = {
            "enabled_platforms": ["p1"],
            "timezone": "Asia/Shanghai",
            "private_allowlist": [self.scope],
            "idle_minutes": 45,
            "cooldown_min_minutes": 180,
            "cooldown_max_minutes": 180,
            "daily_max": 2,
            "max_unanswered": 2,
            "quiet_hours": "23:30-07:30",
            "commitment_hold_hours": 3,
            "dedup_days": 30,
            "night_sleep_mute_enabled": True,
            "night_sleep_start_hour": 20,
            "night_sleep_grace_minutes": 10,
            "night_sleep_grace_max_msgs": 3,
            "commitment_forbid_quiet_hours": False,
        }
        self.llm_calls: list[dict] = []
        self.llm_reply_queue: list[str] = []
        self.sent_batches: list[dict] = []
        self.history_writes: list[dict] = []
        self.platform_live = True

        async def fake_llm(**kwargs) -> str:
            self.llm_calls.append(kwargs)
            if self.llm_reply_queue:
                return self.llm_reply_queue.pop(0)
            return '{"should_send": true, "reason": "自然问候", "messages": ["在忙啥呀"]}'

        async def fake_sender(scope: str, bubbles: list[str], **kwargs) -> dict:
            self.sent_batches.append({"scope": scope, "bubbles": list(bubbles), **kwargs})
            return {"sent": True, "text": "\n".join(bubbles), "bubbles": list(bubbles)}

        async def fake_history_writer(scope: str, text: str, **kwargs) -> bool:
            self.history_writes.append({"scope": scope, "text": text, **kwargs})
            return True

        self.cm = CommitmentManager(
            self.storage,
            lambda s: resolve_scope_config(self.root_cfg, s),
            llm_caller=fake_llm,
        )
        self.sched = ProactiveScheduler(
            self.storage,
            self.cm,
            lambda: self.root_cfg,
            fake_llm,
            fake_sender,
            history_writer=fake_history_writer,
            platform_running_checker=lambda _s: self.platform_live,
        )

    def test_blank_session_blocked_and_dry_run_preview_has_no_side_effects(self) -> None:
        noon = datetime(2026, 11, 28, 12, 0, tzinfo=self.zone)
        res = asyncio.run(self.sched.try_proactive(self.scope, now=noon))
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "blank_session")
        self.assertEqual(len(self.llm_calls), 0)

        # Dry-run preview works even on blank/disabled session with zero send or state mutation
        self.llm_reply_queue.append('{"should_send": true, "reason": "试跑打招呼", "messages": ["你好呀", "今天怎么样"]}')
        preview = asyncio.run(self.sched.trigger_once(self.scope, dry_run=True, now=noon))
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["messages"], ["你好呀", "今天怎么样"])
        self.assertEqual(len(self.sent_batches), 0)
        self.assertEqual(self.storage.get_state(self.scope)["unanswered_count"], 0)

        # Disabling platform reports platform_disabled while dry_run still works
        self.root_cfg["enabled_platforms"] = []
        ov_off = self.sched.overview(self.scope, now=noon)
        self.assertEqual(ov_off["status_code"], "platform_disabled")
        self.llm_reply_queue.append('{"should_send": true, "reason": "平台关闭试跑", "messages": ["嗨"]}')
        prev_off = asyncio.run(self.sched.trigger_once(self.scope, dry_run=True, now=noon))
        self.assertTrue(prev_off["ok"])
        self.root_cfg["enabled_platforms"] = ["p1"]

    def test_commitment_hold_window_and_upcoming_injection(self) -> None:
        now_dt = datetime(2026, 11, 28, 14, 0, tzinfo=self.zone)
        # User spoke 1h ago (passes 45m idle)
        self.sched.on_user_message(self.scope, "嗯嗯好", now=now_dt - timedelta(hours=1))

        # 1. Commitment due in 2h (<= 3h hold) -> hard-mutes routine with 0 LLM calls
        c_short = self.cm.add_manual_commitment(self.scope, "4点喊我喝水", due_iso="2026-11-28 16:00", now=now_dt)
        assert c_short
        r_hold = asyncio.run(self.sched.try_proactive(self.scope, now=now_dt))
        self.assertFalse(r_hold["ok"])
        self.assertEqual(r_hold["status"], "commitment_hold")
        self.assertEqual(len(self.llm_calls), 0)
        ov = self.sched.overview(self.scope, now=now_dt)
        self.assertEqual(ov["status_code"], "commitment_hold")
        self.assertIn("4点喊我喝水", ov["status_text"])

        # 2. Push commitment to +5h (> 3h hold) -> routine proceeds & injects upcoming_commitments
        self.cm.update_commitment(self.scope, c_short["id"], due_iso="2026-11-28 19:00", now=now_dt)
        self.llm_reply_queue.append('{"should_send": true, "reason": "午后闲聊", "messages": ["下午晒太阳了吗"]}')
        r_go = asyncio.run(self.sched.try_proactive(self.scope, now=now_dt))
        self.assertTrue(r_go["ok"])
        self.assertIn("4点喊我喝水", self.llm_calls[-1]["prompt"])
        self.assertEqual(len(self.history_writes), 1)

    def test_three_layer_quiet_hours_bypass_and_forbid_toggle(self) -> None:
        night_0700 = datetime(2026, 11, 28, 7, 0, tzinfo=self.zone)
        created_prev = night_0700 - timedelta(hours=8)

        # Case 1: exact + bypass=True -> penetrates 07:00 quiet hours
        c_exact = self.cm.add_manual_commitment(
            self.scope, "7点叫起床", due_iso="2026-11-28 07:00",
            time_precision="exact", bypass_quiet_hours=True, now=created_prev,
        )
        assert c_exact
        # Set routine daily_max exhausted to prove commitment bypasses daily_max too
        self.storage.upsert_state(self.scope, unanswered_count=1, now=created_prev.timestamp())
        with self.storage.connect() as db:
            for idx in range(2):
                db.execute(
                    "INSERT INTO proactive_runs(scope, day, track, state, attempted) VALUES(?, ?, 'routine', 'sent', ?)",
                    (self.scope, "2026-11-28", night_0700.timestamp() - 600 - idx),
                )
        self.llm_reply_queue.append('{"should_send": true, "reason": "定点叫醒", "messages": ["七点啦快起床"]}')
        res = asyncio.run(self.sched.try_proactive(self.scope, now=night_0700))
        self.assertTrue(res["ok"])
        self.assertEqual(res["track"], "commitment")
        # Both routine and commitment increment unanswered_count (1 -> 2), while today_routine_sent stays 2
        self.assertEqual(self.storage.get_state(self.scope)["unanswered_count"], 2)

        # Case 2: estimated + bypass=True created >2h ago -> postponed to 07:35 without consuming defer_count
        c_old_est = self.cm.add_manual_commitment(
            self.scope, "忙完回来聊", due_iso="2026-11-28 07:05",
            time_precision="estimated", bypass_quiet_hours=True, now=night_0700 - timedelta(hours=5),
        )
        assert c_old_est
        ok_est, _reason, target_ts = evaluate_commitment_quiet_gate(
            c_old_est,
            cfg=resolve_scope_config(self.root_cfg, self.scope),
            state=self.storage.get_state(self.scope),
            local_now=night_0700 + timedelta(minutes=5),
        )
        self.assertFalse(ok_est)
        self.assertIsNotNone(target_ts)

        # Case 3: estimated + bypass=True created 25m ago & no sleep farewell -> penetrates
        c_fresh_est = self.cm.add_manual_commitment(
            self.scope, "洗完澡回来聊", due_iso="2026-11-28 07:10",
            time_precision="estimated", bypass_quiet_hours=True, now=night_0700 - timedelta(minutes=25),
        )
        assert c_fresh_est
        ok_fresh, _, _ = evaluate_commitment_quiet_gate(
            c_fresh_est,
            cfg=resolve_scope_config(self.root_cfg, self.scope),
            state=self.storage.get_state(self.scope),
            local_now=night_0700 + timedelta(minutes=10),
        )
        self.assertTrue(ok_fresh)

        # Case 4: global forbid switch blocks even exact+bypass
        self.root_cfg["commitment_forbid_quiet_hours"] = True
        ok_forbid, _, _ = evaluate_commitment_quiet_gate(
            c_exact,
            cfg=resolve_scope_config(self.root_cfg, self.scope),
            state=self.storage.get_state(self.scope),
            local_now=night_0700,
        )
        self.assertFalse(ok_forbid)

    def test_night_sleep_mute_grace_and_non_text_reset(self) -> None:
        # Daytime 14:00 nap message must NOT trigger night sleep mute
        t14 = datetime(2026, 11, 27, 14, 0, tzinfo=self.zone)
        r_day = self.sched.on_user_message(self.scope, "先睡啦午觉", now=t14)
        self.assertEqual(r_day["sleep_mute"], "none")

        # 21:30 user says goodnight -> enters mute until 07:30 next morning
        t2130 = datetime(2026, 11, 27, 21, 30, tzinfo=self.zone)
        self.storage.upsert_state(self.scope, unanswered_count=2, now=t2130.timestamp() - 10)
        r_night = self.sched.on_user_message(self.scope, "好困先睡啦，晚安", now=t2130)
        self.assertEqual(r_night["sleep_mute"], "entered")
        self.assertEqual(self.storage.get_state(self.scope)["unanswered_count"], 0)

        # Within 10m & <=3 light messages: sticker + short closing keep mute active
        self.assertTrue(is_sleep_farewell("晚安啦"))
        self.assertFalse(is_sleep_farewell("你这么早就睡啦？"))
        self.assertTrue(is_bedtime_light_closing("[图片]", is_non_text=True))

        g1 = self.sched.on_user_message(self.scope, "[动画表情]", is_non_text=True, now=t2130 + timedelta(minutes=1))
        g2 = self.sched.on_user_message(self.scope, "你也是早点睡", now=t2130 + timedelta(minutes=2))
        g3 = self.sched.on_user_message(self.scope, "好梦~", now=t2130 + timedelta(minutes=3))
        self.assertEqual((g1["sleep_mute"], g2["sleep_mute"], g3["sleep_mute"]), ("grace_kept", "grace_kept", "grace_kept"))

        # At 22:20 (after 45m idle), routine proactive is muted with 0 LLM calls
        r_muted = asyncio.run(self.sched.try_proactive(self.scope, now=t2130 + timedelta(minutes=50)))
        self.assertFalse(r_muted["ok"])
        self.assertEqual(r_muted["status"], "sleep_muted")
        self.assertEqual(len(self.llm_calls), 0)

        # 4th message or substantive insomnia message clears mute immediately
        g4 = self.sched.on_user_message(self.scope, "哎呀睡不着，起来聊会天吗？", now=t2130 + timedelta(minutes=55))
        self.assertEqual(g4["sleep_mute"], "cleared")
        self.assertEqual(self.storage.get_state(self.scope)["sleep_muted_until"], 0.0)

        # Pure image resets unanswered_count
        self.storage.upsert_state(self.scope, unanswered_count=2, now=t2130.timestamp() + 4000)
        self.sched.on_user_message(self.scope, "", is_non_text=True, now=t2130 + timedelta(minutes=70))
        self.assertEqual(self.storage.get_state(self.scope)["unanswered_count"], 0)

    def test_30_day_dedup_user_interruption_during_llm_and_platform_offline(self) -> None:
        t1 = datetime(2026, 11, 28, 11, 0, tzinfo=self.zone)
        self.sched.on_user_message(self.scope, "在干嘛", now=t1 - timedelta(hours=1))

        # 1. Platform offline -> zero LLM cost
        self.platform_live = False
        r_off = asyncio.run(self.sched.try_proactive(self.scope, now=t1))
        self.assertEqual(r_off["status"], "platform_offline")
        self.assertEqual(len(self.llm_calls), 0)
        self.platform_live = True

        # 2. First send succeeds
        self.llm_reply_queue.append('{"should_send": true, "reason": "分享", "messages": ["刚泡了杯热奶茶"]}')
        r1 = asyncio.run(self.sched.try_proactive(self.scope, now=t1))
        self.assertTrue(r1["ok"])

        # 3. User replies, then 4h later model repeats exact same message -> 30-day dedup blocks it
        t2 = t1 + timedelta(hours=4)
        self.sched.on_user_message(self.scope, "真好", now=t2 - timedelta(hours=1))
        self.llm_reply_queue.append('{"should_send": true, "reason": "重复", "messages": ["刚泡了杯热奶茶"]}')
        r_dup = asyncio.run(self.sched.try_proactive(self.scope, now=t2))
        self.assertFalse(r_dup["ok"])
        self.assertIn("重复内容拦截", r_dup["reason"])

        # 4. User speaks WHILE LLM is thinking -> aborted before delivery
        t3 = t2 + timedelta(hours=4)
        self.sched.on_user_message(self.scope, "嗯嗯", now=t3 - timedelta(hours=1))

        async def interrupting_llm(**kwargs) -> str:
            self.llm_calls.append(kwargs)
            self.sched.on_user_message(self.scope, "我回来啦", now=t3 + timedelta(seconds=0.5))
            return '{"should_send": true, "reason": "开口", "messages": ["刚刚想找你"]}'

        self.sched._llm = interrupting_llm
        r_abort = asyncio.run(self.sched.try_proactive(self.scope, now=t3))
        self.assertFalse(r_abort["ok"])
        self.assertIn("思考期间用户已发言", r_abort["reason"])

    def test_hybrid_history_separates_today_and_earlier_untimed_astrbot_history(self) -> None:
        async def fake_history_reader(_scope: str, _limit: int) -> list[dict]:
            return [
                {"role": "user", "text": "下午打排位输麻了"},
                {"role": "user", "text": "刚到家"},
            ]

        self.sched._history_reader = fake_history_reader
        today_1743 = datetime(2026, 11, 28, 17, 43, tzinfo=self.zone)
        yesterday_2100 = datetime(2026, 11, 27, 21, 0, tzinfo=self.zone)
        today_1610 = datetime(2026, 11, 28, 16, 10, tzinfo=self.zone)

        self.sched.on_user_message(self.scope, "昨晚吃了火锅", now=yesterday_2100)
        self.sched.on_user_message(self.scope, "刚到家", now=today_1610)

        self.llm_reply_queue.append('{"should_send": true, "reason": "傍晚问候", "messages": ["快六点啦，晚上准备吃点啥"]}')
        res = asyncio.run(self.sched.trigger_once(self.scope, dry_run=True, now=today_1743))
        self.assertTrue(res["ok"])

        prompt_text = self.llm_calls[-1]["prompt"]
        payload = json.loads(prompt_text.split("背景数据（JSON，只读）：\n", 1)[1])

        today_texts = [x["text"] for x in payload["today_conversation"]]
        earlier_items = payload["earlier_history_reference"]
        earlier_texts = [x["text"] for x in earlier_items]

        self.assertEqual(today_texts, ["刚到家"])
        self.assertTrue(payload["today_conversation"][0]["time"].startswith("今天 16:10"))
        self.assertIn("昨晚吃了火锅", earlier_texts)
        self.assertIn("下午打排位输麻了", earlier_texts)
        self.assertNotIn("刚到家", earlier_texts)
        untimed = next(x for x in earlier_items if x["text"] == "下午打排位输麻了")
        self.assertIn("更早历史", untimed["time"])
        self.assertIn("今天 16:10", payload["last_real_chat"])


if __name__ == "__main__":
    unittest.main()
