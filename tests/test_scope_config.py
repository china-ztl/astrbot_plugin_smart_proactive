"""Unit tests for metadata, _conf_schema.json, scope gates, overrides, and platform/future_task safety."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scope_config import (
    ASTRBOT_FUTURE_TASK_TOOL,
    DELIVERY_MODES,
    PLUGIN_NAME,
    PLUGIN_VERSION,
    configured_enabled_platforms,
    configured_private_scopes,
    inspect_raw_persona_warnings,
    is_in_quiet_hours,
    is_platform_enabled,
    is_platform_running,
    is_scope_enabled,
    list_platform_entries,
    load_schema,
    next_quiet_hours_end,
    parse_quiet_hours,
    parse_scope,
    resolve_scope_config,
    resolve_zone,
    running_platform_ids,
    schema_defaults,
    should_suppress_future_task,
    suppress_future_task_locally,
)


@dataclass
class _FakeTool:
    name: str


class _FakeToolSet:
    def __init__(self, tools):
        self.tools = list(tools)

    def get_tool(self, name: str):
        return next((t for t in self.tools if t.name == name), None)


class _FakeReq:
    def __init__(self, func_tool):
        self.func_tool = func_tool


class _FakeMeta:
    def __init__(self, pid: str):
        self.id = pid


class _FakePlatform:
    def __init__(self, pid: str, status: str):
        self._pid = pid
        self.status = status

    def meta(self):
        return _FakeMeta(self._pid)


class TestScopeConfig(unittest.TestCase):
    def test_metadata_and_schema_consistency(self) -> None:
        root = Path(__file__).resolve().parents[1]
        meta_text = (root / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn(f"name: {PLUGIN_NAME}", meta_text)
        self.assertIn("display_name: 主动消息（真人感，不机械）", meta_text)
        self.assertIn(f"version: {PLUGIN_VERSION}", meta_text)
        self.assertIn("author: china-ztl", meta_text)
        self.assertIn("repo: https://github.com/china-ztl/astrbot_plugin_smart_proactive", meta_text)

        schema = load_schema()
        defaults = schema_defaults()
        self.assertEqual(set(schema.keys()), set(defaults.keys()))
        self.assertNotIn("enabled", schema)
        self.assertEqual(defaults["enabled_platforms"], [])
        self.assertEqual(tuple(schema["delivery_mode"]["options"]), DELIVERY_MODES)
        self.assertEqual(defaults["delivery_mode"], "plain")
        self.assertFalse(defaults["group_proactive_placeholder"])
        placeholder_hint = schema["group_proactive_placeholder"]["hint"]
        self.assertIn("方案 A", placeholder_hint)
        self.assertIn("方案 B", placeholder_hint)
        self.assertIn("方案 C", placeholder_hint)

    def test_scope_parsing_and_session_overrides(self) -> None:
        self.assertEqual(parse_scope("p1:FriendMessage:1001"), ("p1", "FriendMessage", "1001"))
        self.assertIsNone(parse_scope("bad_scope"))
        self.assertIsNone(parse_scope("p1:UnknownType:1001"))

        root_cfg = {
            "enabled_platforms": ["p1", "webchat"],
            "private_allowlist": [
                "p1:FriendMessage:1001",
                "p1:FriendMessage:1002",
                "p2:FriendMessage:1001",
                "webchat:FriendMessage:abc",
                "p1:GroupMessage:999",
                "p1:FriendMessage:1001",
            ],
            "cooldown_min_minutes": 180,
            "cooldown_max_minutes": 300,
            "session_overrides": '{"p1:FriendMessage:1002": {"enabled": false, "idle_minutes": 20}, "p1:FriendMessage:1001": {"delivery_mode": "builtin_tts", "cooldown_max_minutes": 0, "unknown_key": 123}}',
        }
        self.assertEqual(configured_enabled_platforms(root_cfg), ["p1"])
        self.assertTrue(is_platform_enabled(root_cfg, "p1"))
        self.assertFalse(is_platform_enabled(root_cfg, "p2"))
        self.assertFalse(is_platform_enabled(root_cfg, "webchat"))

        self.assertEqual(
            configured_private_scopes(root_cfg),
            ["p1:FriendMessage:1001", "p1:FriendMessage:1002", "p2:FriendMessage:1001"],
        )
        self.assertTrue(is_scope_enabled(root_cfg, "p1:FriendMessage:1001"))
        self.assertFalse(is_scope_enabled(root_cfg, "p1:FriendMessage:1002"))
        self.assertFalse(is_scope_enabled(root_cfg, "p2:FriendMessage:1001"))
        self.assertFalse(is_scope_enabled(root_cfg, "p1:GroupMessage:999"))

        # Turning bot OFF then back ON preserves allowlist & overrides cleanly (Option 4-1 A)
        paused_cfg = {**root_cfg, "enabled_platforms": []}
        self.assertFalse(is_scope_enabled(paused_cfg, "p1:FriendMessage:1001"))
        resumed_cfg = {**paused_cfg, "enabled_platforms": ["p1", "p2"]}
        self.assertTrue(is_scope_enabled(resumed_cfg, "p1:FriendMessage:1001"))
        self.assertTrue(is_scope_enabled(resumed_cfg, "p2:FriendMessage:1001"))
        self.assertFalse(is_scope_enabled(resumed_cfg, "p1:FriendMessage:1002"))

        eff1 = resolve_scope_config(root_cfg, "p1:FriendMessage:1001")
        self.assertEqual(eff1["delivery_mode"], "builtin_tts")
        # 0 means fixed cooldown equal to cooldown_min_minutes
        self.assertEqual(eff1["cooldown_max_minutes"], 180)
        self.assertNotIn("unknown_key", eff1)

        eff_bad = resolve_scope_config({"delivery_mode": "invalid", "typing_delay_mode": "bogus"})
        self.assertEqual(eff_bad["delivery_mode"], "plain")
        self.assertEqual(eff_bad["typing_delay_mode"], "log")

    def test_platform_liveness_and_entries(self) -> None:
        class _EmptyCtx:
            pass

        self.assertIsNone(running_platform_ids(_EmptyCtx()))
        self.assertTrue(is_platform_running(_EmptyCtx(), "p1:FriendMessage:1001"))

        class _LiveCtx:
            class platform_manager:
                platforms_config = [
                    {"id": "p_live", "type": "aiocqhttp", "enable": True},
                    {"id": "p_stop", "type": "aiocqhttp", "enable": False},
                    {"id": "webchat", "type": "webchat", "enable": True},
                ]
                platform_insts = [
                    _FakePlatform("p_live", "running"),
                    _FakePlatform("p_stop", "stopped"),
                    _FakePlatform("p_err", "error"),
                    _FakePlatform("webchat", "running"),
                ]

        self.assertEqual(running_platform_ids(_LiveCtx()), {"p_live", "webchat"})
        self.assertTrue(is_platform_running(_LiveCtx(), "p_live:FriendMessage:1001"))
        self.assertFalse(is_platform_running(_LiveCtx(), "p_stop:FriendMessage:1001"))
        self.assertFalse(is_platform_running(_LiveCtx(), "p_err:FriendMessage:1001"))

        entries = list_platform_entries(
            _LiveCtx(),
            {"enabled_platforms": ["p_live"], "private_allowlist": ["p_extra:FriendMessage:888"]},
            extra_scopes=["p_hist:FriendMessage:999", "webchat:FriendMessage:ignored"],
        )
        by_id = {e["id"]: e for e in entries}
        self.assertNotIn("webchat", by_id)
        self.assertEqual(by_id["p_live"], {"id": "p_live", "running": True, "enabled": True, "adapter_type": "aiocqhttp"})
        self.assertEqual(by_id["p_stop"], {"id": "p_stop", "running": False, "enabled": False, "adapter_type": "aiocqhttp"})
        self.assertEqual(by_id["p_err"]["running"], False)
        self.assertIn("p_extra", by_id)
        self.assertIn("p_hist", by_id)

    def test_suppress_future_task_locally_without_mutating_shared_toolset(self) -> None:
        shared = _FakeToolSet([_FakeTool("search"), _FakeTool(ASTRBOT_FUTURE_TASK_TOOL)])
        req_private = _FakeReq(shared)
        req_group = _FakeReq(shared)

        cfg = {
            "enabled_platforms": ["p1"],
            "private_allowlist": ["p1:FriendMessage:1001"],
            "commitment_enabled": True,
            "suppress_future_task": True,
        }
        self.assertTrue(should_suppress_future_task(cfg, "p1:FriendMessage:1001", is_group=False))
        self.assertFalse(should_suppress_future_task(cfg, "p1:FriendMessage:1001", is_group=True))
        self.assertFalse(should_suppress_future_task(cfg, "p1:FriendMessage:9999", is_group=False))

        changed = suppress_future_task_locally(req_private, _FakeToolSet, True)
        self.assertTrue(changed)
        self.assertIsNot(req_private.func_tool, shared)
        self.assertIsNone(req_private.func_tool.get_tool(ASTRBOT_FUTURE_TASK_TOOL))
        # Shared ToolSet and non-suppressed requests stay completely intact.
        self.assertIsNotNone(shared.get_tool(ASTRBOT_FUTURE_TASK_TOOL))
        self.assertFalse(suppress_future_task_locally(req_group, _FakeToolSet, False))
        self.assertIs(req_group.func_tool, shared)
        self.assertIsNotNone(req_group.func_tool.get_tool(ASTRBOT_FUTURE_TASK_TOOL))

    def test_quiet_hours_cross_midnight_and_end_time(self) -> None:
        zone = resolve_zone("Asia/Shanghai")
        self.assertEqual(parse_quiet_hours("23:30-07:30"), (23 * 60 + 30, 7 * 60 + 30))
        self.assertIsNone(parse_quiet_hours(""))

        dt_night = datetime(2026, 11, 27, 23, 45, tzinfo=zone)
        dt_dawn = datetime(2026, 11, 28, 7, 29, tzinfo=zone)
        dt_wake = datetime(2026, 11, 28, 7, 30, tzinfo=zone)
        dt_noon = datetime(2026, 11, 28, 12, 0, tzinfo=zone)

        self.assertTrue(is_in_quiet_hours(dt_night, "23:30-07:30"))
        self.assertTrue(is_in_quiet_hours(dt_dawn, "23:30-07:30"))
        self.assertFalse(is_in_quiet_hours(dt_wake, "23:30-07:30"))
        self.assertFalse(is_in_quiet_hours(dt_noon, "23:30-07:30"))

        end_after_night = next_quiet_hours_end(dt_night, "23:30-07:30")
        self.assertEqual(end_after_night, datetime(2026, 11, 28, 7, 30, tzinfo=zone))
        end_after_noon = next_quiet_hours_end(dt_noon, "23:30-07:30")
        self.assertEqual(end_after_noon, datetime(2026, 11, 29, 7, 30, tzinfo=zone))

        # Same-day window
        self.assertTrue(is_in_quiet_hours(datetime(2026, 11, 28, 13, 15, tzinfo=zone), "13:00-14:00"))
        self.assertFalse(is_in_quiet_hours(datetime(2026, 11, 28, 14, 0, tzinfo=zone), "13:00-14:00"))

    def test_raw_persona_warnings(self) -> None:
        self.assertEqual(inspect_raw_persona_warnings("温柔体贴，喜欢喝热可可。"), [])
        warns = inspect_raw_persona_warnings("x" * 4500 + "\n<tool_call>foo</tool_call>")
        self.assertEqual(len(warns), 2)


if __name__ == "__main__":
    unittest.main()
