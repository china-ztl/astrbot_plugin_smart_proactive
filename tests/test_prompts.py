"""Unit tests for prompt builders, think-tag stripping, and robust JSON parsers."""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from prompts import (
    build_commitment_extract_prompt,
    build_persona_extract_prompt,
    build_proactive_prompt,
    extract_json_object,
    parse_commitment_extract_response,
    parse_proactive_response,
)
from scope_config import resolve_zone


class TestPrompts(unittest.TestCase):
    def test_extract_json_with_think_tags_and_braces_in_strings(self) -> None:
        raw = (
            "<think>先分析一下 {临时括号} 不要被干扰</think>\n"
            "这是说明文字：\n"
            "```json\n"
            '{"should_send": true, "reason": "对方刚发了{emoji}", "messages": ["刚到家啦", "你吃饭了吗"]}\n'
            "```\n"
            "结束"
        )
        obj = extract_json_object(raw)
        self.assertIsNotNone(obj)
        assert obj is not None
        self.assertTrue(obj["should_send"])
        self.assertEqual(obj["messages"], ["刚到家啦", "你吃饭了吗"])

    def test_parse_proactive_response_variants(self) -> None:
        # 1. Valid skip + defer_to
        skip_raw = '{"should_send":false,"reason":"太晚了","skip_action":"defer","defer_to":"08:00","defer_minutes":999}'
        res_skip = parse_proactive_response(skip_raw)
        self.assertTrue(res_skip["ok"])
        self.assertFalse(res_skip["should_send"])
        self.assertEqual(res_skip["skip_action"], "defer")
        self.assertEqual(res_skip["defer_to"], "08:00")

        # 2. Broken partial JSON must fail rather than leak raw JSON to QQ
        broken = '{"should_send": true, "messages": ["你好'
        res_broken = parse_proactive_response(broken)
        self.assertFalse(res_broken["ok"])
        self.assertFalse(res_broken["should_send"])
        self.assertEqual(res_broken["parse_error"], "malformed_json")

        # 3. Clean natural prose fallback
        prose = "<thought>想一句</thought>刚忙完手头的事，你那会儿说的小吃买到啦？"
        res_prose = parse_proactive_response(prose)
        self.assertTrue(res_prose["ok"])
        self.assertTrue(res_prose["should_send"])
        self.assertEqual(res_prose["messages"], ["刚忙完手头的事，你那会儿说的小吃买到啦？"])

        # 4. Bubble cap + dedup + control tag cleanup
        multi = '{"should_send":true,"reason":"日常问候","messages":["早呀<pc_mood>开心</pc_mood>","早呀","起来了吗","记得吃早饭","多余第5句"]}'
        res_multi = parse_proactive_response(multi, max_bubbles=3)
        self.assertTrue(res_multi["ok"])
        self.assertEqual(res_multi["messages"], ["早呀", "起来了吗", "记得吃早饭"])

    def test_commitment_extract_prompt_and_parser(self) -> None:
        zone = resolve_zone("Asia/Shanghai")
        now_dt = datetime(2026, 11, 27, 23, 15, tzinfo=zone)
        prompt = build_commitment_extract_prompt(
            local_now=now_dt,
            tz_name="Asia/Shanghai",
            open_commitments=[],
            background_context=[{"role": "user", "time": "2026-11-27 23:10", "text": "刚才说到哪"}],
            new_messages=[{"role": "user", "time": "2026-11-27 23:14", "text": "明早7点叫我起床"}],
            quiet_hours="23:30-07:30",
        )
        self.assertIn("background_context_readonly", prompt)
        self.assertIn("new_messages_to_extract", prompt)
        self.assertIn("bypass_quiet_hours", prompt)

        parsed = parse_commitment_extract_response(
            """{
              "has_change": true,
              "commitments_add": [
                {
                  "kind": "reminder",
                  "summary": "明早7点叫用户起床",
                  "due_at": "2026-11-28 07:00",
                  "context": "用户明早要赶早",
                  "grace_minutes": 90,
                  "time_precision": "exact",
                  "bypass_quiet_hours": true
                }
              ],
              "commitments_update": [],
              "commitments_cancel": [],
              "commitments_complete": [],
              "summary": "新增明早7点起床提醒"
            }"""
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["has_change"])
        item = parsed["commitments_add"][0]
        self.assertEqual(item["time_precision"], "exact")
        self.assertTrue(item["bypass_quiet_hours"])

    def test_proactive_and_persona_prompts(self) -> None:
        zone = resolve_zone("Asia/Shanghai")
        now_dt = datetime(2026, 11, 27, 22, 0, tzinfo=zone)
        p_prompt = build_proactive_prompt(
            local_now=now_dt,
            track="routine",
            recent_conversation=[{"role": "user", "time": "今天 20:30", "text": "晚上好"}],
            in_quiet_hours=False,
            style_prompt="称呼对方小名",
            external_context={"energy": 80},
        )
        self.assertIn("today_conversation", p_prompt)
        self.assertIn("earlier_history_reference", p_prompt)
        self.assertIn("last_real_chat", p_prompt)
        self.assertIn("严禁脑补对方今天正在做的事", p_prompt)
        self.assertIn("静态背景认知", p_prompt)
        self.assertIn("upcoming_commitments", p_prompt)
        self.assertIn("external_context", p_prompt)
        self.assertIn("称呼对方小名", p_prompt)

        p_isolated = build_proactive_prompt(
            local_now=now_dt,
            track="routine",
            recent_conversation=[],
            earlier_conversation=[{"role": "user", "time": "昨天 21:00", "text": "打排位连赢三把"}],
            last_real_chat="昨天 21:00（今天尚未聊过）",
        )
        payload_json = json.loads(p_isolated.split("背景数据（JSON，只读）：\n", 1)[1])
        self.assertEqual(payload_json["today_conversation"], [])
        self.assertEqual(payload_json["earlier_history_reference"][0]["text"], "打排位连赢三把")
        self.assertEqual(payload_json["last_real_chat"], "昨天 21:00（今天尚未聊过）")

        persona_p = build_persona_extract_prompt(
            persona_name="测试角色",
            raw_prompt="原设定文本",
            target_chars=1000,
        )
        self.assertIn("1000 字", persona_p)
        self.assertIn("850～1150 字", persona_p)


if __name__ == "__main__":
    unittest.main()
