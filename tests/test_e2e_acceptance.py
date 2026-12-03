"""Comprehensive isolated end-to-end acceptance tests for smart_proactive.

Runs 100% locally in a temporary directory with mock AstrBot context/adapters —
never touches user AstrBot runtime data or sends real network/QQ messages.
"""
from __future__ import annotations

import atexit
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

_TMP_ROOT = tempfile.mkdtemp(prefix="sp_e2e_astrbot_")
os.environ["ASTRBOT_ROOT"] = _TMP_ROOT
atexit.register(lambda: shutil.rmtree(_TMP_ROOT, ignore_errors=True))

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as plugin_main  # noqa: E402
from delivery import deliver_proactive_messages  # noqa: E402
from scope_config import PLUGIN_NAME, schema_defaults  # noqa: E402


class _FakeConfig(dict):
    def __init__(self, initial: dict):
        super().__init__(initial)
        self.save_calls = 0

    def save_config(self) -> None:
        self.save_calls += 1


class _FakeMeta:
    def __init__(self, pid: str):
        self.id = pid


class _FakePlatform:
    def __init__(self, pid: str):
        self._id = pid
        self.client_self_id = f"self_{pid}"

    def meta(self):
        return _FakeMeta(self._id)


class _FakeProvider:
    def __init__(self, pid: str):
        self._id = pid

    def meta(self):
        return _FakeMeta(self._id)


class _FakeConv:
    def __init__(self, user_id: str, title: str = "", history=None, persona_id: str | None = None):
        self.user_id = user_id
        self.title = title
        self.history = history or []
        self.persona_id = persona_id


class _FakeConversationManager:
    def __init__(self, convs: list[_FakeConv]):
        self._convs = {c.user_id: c for c in convs}
        self.written_pairs: list[tuple[str, str, str]] = []

    async def get_filtered_conversations(self, page=1, page_size=200, include_history=False):
        items = list(self._convs.values())
        return items, len(items)

    async def get_curr_conversation_id(self, scope: str):
        return f"cid_{scope}" if scope in self._convs else None

    async def new_conversation(self, scope: str):
        self._convs.setdefault(scope, _FakeConv(scope))
        return f"cid_{scope}"

    async def get_conversation(self, scope: str, cid: str, create_if_not_exists: bool = True):
        return self._convs.get(scope)

    async def add_message_pair(self, cid: str, user_message, assistant_message):
        u_txt = "".join(getattr(p, "text", "") for p in getattr(user_message, "content", ()))
        a_txt = "".join(getattr(p, "text", "") for p in getattr(assistant_message, "content", ()))
        self.written_pairs.append((cid, u_txt, a_txt))


class _FakePersonaManager:
    def __init__(self, personas: dict[str, str]):
        self._personas = personas
        self.personas_v3 = [{"name": k, "prompt": v} for k, v in personas.items()]

    def get_persona_v3_by_id(self, pid: str):
        if pid in self._personas:
            return {"name": pid, "prompt": self._personas[pid]}
        return None

    async def resolve_selected_persona(self, umo="", conversation_persona_id=None, platform_name=""):
        pid = conversation_persona_id or next(iter(self._personas), None)
        if pid and pid in self._personas:
            return pid, {"name": pid, "prompt": self._personas[pid]}, None, None
        return None, None, None, None


class _FakeLLMResp:
    def __init__(self, text: str, model: str = "mock-model", prompt_tokens=120, cached_tokens=40, completion_tokens=30):
        self.completion_text = text
        self.raw_completion = types.SimpleNamespace(
            model=model,
            usage=types.SimpleNamespace(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                prompt_tokens_details=types.SimpleNamespace(cached_tokens=cached_tokens),
            ),
        )


class _FakeTTSProvider:
    def __init__(self):
        self.calls: list[str] = []

    async def get_audio(self, text: str) -> str:
        self.calls.append(text)
        return f"/tmp/tts_{len(self.calls)}.wav"


class _FakeContext:
    def __init__(self, *, llm_handler, convs: list[_FakeConv] | None = None):
        self._llm_handler = llm_handler
        self.registered_web_apis = []
        self.sent_messages: list[tuple[str, list]] = []
        self.platform_manager = types.SimpleNamespace(
            platforms_config=[
                {"id": "botA", "enable": True, "type": "aiocqhttp"},
                {"id": "botB", "enable": True, "type": "aiocqhttp"},
                {"id": "webchat", "enable": True, "type": "webchat"},
            ],
            platform_insts=[
                _FakePlatform("botA"),
                _FakePlatform("botB"),
                _FakePlatform("webchat"),
            ],
        )
        self.provider_manager = types.SimpleNamespace(
            provider_insts=[
                _FakeProvider("fast/model-1"),
                _FakeProvider("backup/model-2"),
            ]
        )
        self.conversation_manager = _FakeConversationManager(convs or [])
        self.persona_manager = _FakePersonaManager(
            {
                "default_role": (
                    "你是一个温柔自然的聊天伙伴。\n"
                    "【系统工具规则】遇到问题时请调用 function_call / tool_call，并用 <tool_use> XML 格式严格输出 JSON。\n"
                    "平时喜欢喝热拿铁，说话口语化。"
                )
            }
        )
        self.tts_provider = _FakeTTSProvider()
        self.admins_id: list[str] = ["88881", "88882"]

    def get_config(self):
        return {"admins_id": list(self.admins_id)}

    def register_web_api(self, route, handler, methods, desc):
        self.registered_web_apis.append((route, handler, methods, desc))

    async def llm_generate(self, *, chat_provider_id="", prompt="", system_prompt="", max_tokens=512):
        return await self._llm_handler(chat_provider_id, prompt, system_prompt, max_tokens)

    async def send_message(self, scope: str, chain):
        self.sent_messages.append((scope, list(getattr(chain, "chain", chain))))
        return True

    async def get_current_chat_provider_id(self, scope: str):
        return "fast/model-1"

    async def get_using_tts_provider_async(self, scope: str):
        return self.tts_provider


class _FakeEvent:
    def __init__(
        self,
        *,
        scope: str,
        text: str = "",
        segments=None,
        raw_message=None,
        sender_id: str = "10001",
        self_id: str = "99999",
        is_admin: bool = True,
        group_id: str = "",
    ):
        self.unified_msg_origin = scope
        self._text = text
        self._segments = list(segments or [])
        self._sender_id = sender_id
        self._self_id = self_id
        self._is_admin = is_admin
        self._group_id = group_id
        self._extras: dict = {}
        self._stopped = False
        self.replies: list[str] = []
        self.message_obj = types.SimpleNamespace(
            raw_message=raw_message if raw_message is not None else {"post_type": "message", "message_type": "private"},
            message=self._segments,
        )

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_group_id(self):
        return self._group_id

    def get_sender_id(self):
        return self._sender_id

    def get_self_id(self):
        return self._self_id

    def get_sender_name(self):
        return "测试好友"

    def get_message_str(self):
        return self._text

    def get_messages(self):
        return self._segments

    def is_admin(self):
        return self._is_admin

    def stop_event(self):
        self._stopped = True

    def is_stopped(self):
        return self._stopped

    async def send(self, chain):
        parts = [getattr(p, "text", str(p)) for p in getattr(chain, "chain", ())]
        self.replies.append("".join(parts))


class _FakeRequest:
    def __init__(self, *, body=None, query=None):
        self._body = body
        self.query = query or {}

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _FakePlain:
    def __init__(self, text: str):
        self.text = text


class _FakeRecord:
    def __init__(self, file: str = "", url: str = "", text: str = ""):
        self.file = file
        self.url = url
        self.text = text


class _FakeImage:
    pass


class Poke:
    pass


class _FakeMessageChain:
    def __init__(self, chain):
        self.chain = list(chain)


class _FakeTool:
    def __init__(self, name: str):
        self.name = name


class _FakeToolSet:
    def __init__(self, tools):
        self.tools = list(tools)


class E2EAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory(prefix="sp_e2e_case_")
        self.addCleanup(self.td.cleanup)

        self.llm_calls: list[dict] = []
        self.llm_mode = "routine_ok"

        async def _llm_handler(pid, prompt, system_prompt, max_tokens):
            self.llm_calls.append({
                "pid": pid,
                "prompt": prompt,
                "system_prompt": system_prompt,
                "max_tokens": max_tokens,
            })
            if self.llm_mode == "fail_primary_then_ok":
                if pid == "fast/model-1":
                    raise TimeoutError("primary timed out")
                return _FakeLLMResp(json.dumps({
                    "should_send": True,
                    "reason": "备用模型接管成功",
                    "messages": ["刚忙完一小段，顺路来跟你打个招呼呀"],
                }, ensure_ascii=False), model="backup-model-2")
            if self.llm_mode == "silence":
                return _FakeLLMResp(json.dumps({
                    "should_send": False,
                    "reason": "对方刚聊完不久，先不打扰",
                    "messages": [],
                }, ensure_ascii=False))
            if self.llm_mode == "defer_commitment":
                return _FakeLLMResp(json.dumps({
                    "should_send": False,
                    "skip_action": "defer",
                    "defer_minutes": 15,
                    "reason": "先顺延 15 分钟",
                    "messages": [],
                }, ensure_ascii=False))
            if self.llm_mode == "persona_extract":
                return _FakeLLMResp("温柔自然的聊天伙伴，喜欢热拿铁，口语化表达，不刻意说教。")
            if self.llm_mode == "extract_commitment":
                return _FakeLLMResp(json.dumps({
                    "has_change": True,
                    "commitments_add": [
                        {
                            "kind": "reminder",
                            "summary": "喊对方喝水",
                            "due_at": "2026-12-03 07:00",
                            "context": "用户约定明早7点叫起床喝水",
                            "grace_minutes": 60,
                            "time_precision": "exact",
                            "bypass_quiet_hours": True,
                        }
                    ],
                    "commitments_update": [],
                    "commitments_cancel": [],
                    "commitments_fulfill": [],
                }, ensure_ascii=False))
            return _FakeLLMResp(json.dumps({
                "should_send": True,
                "reason": "时间合适，自然寒暄",
                "messages": ["忙完没呀", "我刚倒了杯温水准备歇会儿"],
            }, ensure_ascii=False))

        self.scope_b1 = "botB:FriendMessage:10001"
        self.scope_b2 = "botB:FriendMessage:10002"
        self.scope_a1 = "botA:FriendMessage:20001"
        self.scope_web = "webchat:FriendMessage:web99"

        convs = [
            _FakeConv(self.scope_b1, "好友一号", history=[
                {"role": "user", "content": "前几天去公园散步了"},
                {"role": "assistant", "content": "听起来好惬意呀"},
            ]),
            _FakeConv(self.scope_b2, "好友二号"),
            _FakeConv(self.scope_a1, "A号好友"),
            _FakeConv(self.scope_web, "网页调试"),
        ]
        self.ctx = _FakeContext(llm_handler=_llm_handler, convs=convs)

        cfg = schema_defaults()
        cfg["enabled_platforms"] = ["botB"]
        cfg["private_allowlist"] = [self.scope_b1, self.scope_b2, self.scope_a1]
        cfg["proactive_provider_id"] = "fast/model-1"
        cfg["proactive_fallback_provider_id"] = "backup/model-2"
        cfg["typing_delay_mode"] = "off"
        cfg["quiet_hours"] = "23:30-07:30"
        self.cfg = _FakeConfig(cfg)

        p_dir = Path(self.td.name) / PLUGIN_NAME
        p_dir.mkdir(parents=True, exist_ok=True)
        with patch.object(plugin_main.StarTools, "get_data_dir", return_value=str(p_dir)):
            self.plugin = plugin_main.SmartProactivePlugin(self.ctx, self.cfg)
        self.plugin.active = True

    async def test_01_multibot_isolation_whitelist_preservation_drag_order_and_no_webchat(self):
        # 1) Sessions & platforms exclude webchat
        res_sess = await self.plugin.api_sessions_list()
        self.assertEqual(res_sess["status"], "ok")
        scopes_found = [s["scope"] for s in res_sess["data"]["sessions"]]
        self.assertNotIn(self.scope_web, scopes_found)
        plat_ids = [p["id"] for p in res_sess["data"]["platforms"]]
        self.assertIn("botA", plat_ids)
        self.assertIn("botB", plat_ids)
        self.assertNotIn("webchat", plat_ids)

        # 2) Toggle botB OFF via api_settings_save -> allowlist & overrides preserved, status=platform_disabled
        new_cfg = dict(self.cfg)
        new_cfg["enabled_platforms"] = []
        new_cfg["session_overrides"] = json.dumps({self.scope_b1: {"idle_minutes": 30}})
        # Also simulate drag-reordering botB's two friends
        new_cfg["private_allowlist"] = [self.scope_b2, self.scope_b1, self.scope_a1]
        with patch.object(plugin_main, "request", _FakeRequest(body=new_cfg)):
            saved = await self.plugin.api_settings_save()
        self.assertEqual(saved["status"], "ok")
        self.assertEqual(self.cfg["private_allowlist"], [self.scope_b2, self.scope_b1, self.scope_a1])
        ov_off = self.plugin.scheduler.overview(self.scope_b1)
        self.assertEqual(ov_off["status_code"], "platform_disabled")

        # 3) Re-enable botB -> allowlist order & overrides remain intact!
        new_cfg["enabled_platforms"] = ["botB"]
        with patch.object(plugin_main, "request", _FakeRequest(body=new_cfg)):
            saved2 = await self.plugin.api_settings_save()
        self.assertEqual(saved2["status"], "ok")
        got = await self.plugin.api_settings_get()
        self.assertEqual(got["data"]["config"]["private_allowlist"][:2], [self.scope_b2, self.scope_b1])
        self.assertEqual(json.loads(got["data"]["config"]["session_overrides"])[self.scope_b1]["idle_minutes"], 30)
        # Clean provider labels (no duplicate suffix)
        self.assertEqual(got["data"]["providers"], [
            {"id": "fast/model-1", "label": "fast/model-1"},
            {"id": "backup/model-2", "label": "backup/model-2"},
        ])
        # botA stays disabled while botB is active
        self.assertEqual(self.plugin.scheduler.overview(self.scope_a1)["status_code"], "platform_disabled")

        # 4) Invalid schema payload rejected cleanly
        bad_cfg = dict(new_cfg)
        bad_cfg["daily_max"] = 999
        with patch.object(plugin_main, "request", _FakeRequest(body=bad_cfg)):
            bad_res = await self.plugin.api_settings_save()
        self.assertEqual(bad_res["status"], "error")

    async def test_02_all_web_apis_commitments_persona_and_usage(self):
        # Seed a real user chat so scope_b1 is active
        self.plugin.scheduler.on_user_message(self.scope_b1, "刚下班准备吃晚饭", now=time.time() - 3600)

        # Radar API
        with patch.object(plugin_main, "request", _FakeRequest(query={"scope": self.scope_b1})):
            r_radar = await self.plugin.api_radar()
        self.assertEqual(r_radar["status"], "ok")
        self.assertEqual(r_radar["data"]["overview"]["scope"], self.scope_b1)

        # Dry-run trigger API (zero QQ sends!)
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1, "dry_run": True})):
            r_dry = await self.plugin.api_proactive_trigger()
        self.assertEqual(r_dry["status"], "ok")
        self.assertTrue(r_dry["data"]["dry_run"])
        self.assertEqual(len(self.ctx.sent_messages), 0)

        # Commitment CRUD: add -> toggle_bypass -> postpone -> cancel -> list
        with patch.object(plugin_main, "request", _FakeRequest(body={
            "scope": self.scope_b1,
            "action": "add",
            "summary": "验收测试约定",
            "due_minutes": 120,
            "bypass_quiet_hours": False,
        })):
            r_add = await self.plugin.api_commitments_manage()
        self.assertEqual(r_add["status"], "ok")
        cid = r_add["data"]["commitment"]["id"]

        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1, "action": "toggle_bypass", "id": cid})):
            r_tog = await self.plugin.api_commitments_manage()
        self.assertEqual(r_tog["status"], "ok")
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1, "action": "postpone", "id": cid, "minutes": 30})):
            r_post = await self.plugin.api_commitments_manage()
        self.assertEqual(r_post["status"], "ok")
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1, "action": "cancel", "id": cid})):
            r_can = await self.plugin.api_commitments_manage()
        self.assertEqual(r_can["status"], "ok")

        with patch.object(plugin_main, "request", _FakeRequest(query={"scope": self.scope_b1})):
            r_list = await self.plugin.api_commitments_list()
        self.assertEqual(r_list["status"], "ok")
        item = next(c for c in r_list["data"]["commitments"] if c["id"] == cid)
        self.assertEqual(item["status"], "cancelled")
        self.assertTrue(item["bypass_quiet_hours"])

        # Commitment sync API
        self.llm_mode = "extract_commitment"
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1})):
            r_sync = await self.plugin.api_commitments_sync()
        self.assertEqual(r_sync["status"], "ok")

        # Persona APIs (list, raw with noise warnings, extract)
        with patch.object(plugin_main, "request", _FakeRequest(query={"scope": self.scope_b1})):
            r_plist = await self.plugin.api_personas_list()
        self.assertEqual(r_plist["status"], "ok")
        self.assertEqual(r_plist["data"]["current"]["id"], "default_role")

        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1})):
            r_praw = await self.plugin.api_persona_raw()
        self.assertEqual(r_praw["status"], "ok")
        self.assertGreater(len(r_praw["data"]["warnings"]), 0)  # detected tool/JSON rule noise

        self.llm_mode = "persona_extract"
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1, "target_chars": 400})):
            r_pext = await self.plugin.api_persona_extract()
        self.assertEqual(r_pext["status"], "ok")
        self.assertIn("热拿铁", r_pext["data"]["profile"])

        # Usage summary & clear APIs
        with patch.object(plugin_main, "request", _FakeRequest(query={"days": 7, "scope": self.scope_b1})):
            r_use = await self.plugin.api_usage_summary()
        self.assertEqual(r_use["status"], "ok")
        self.assertGreaterEqual(r_use["data"]["calls"], 2)

        with patch.object(plugin_main, "request", _FakeRequest(body={"days_older_than": 0})):
            r_clr = await self.plugin.api_usage_clear()
        self.assertEqual(r_clr["status"], "ok")
        self.assertGreaterEqual(r_clr["data"]["deleted"], 2)

    async def test_03_onebot_notice_storm_never_resets_unanswered_real_image_does(self):
        # Seed user chat + send 1 real proactive message -> unanswered becomes 1
        self.plugin.scheduler.on_user_message(self.scope_b1, "午安", now=time.time() - 5000)
        res = await self.plugin.scheduler.trigger_once(self.scope_b1, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(self.plugin.scheduler.overview(self.scope_b1)["unanswered_count"], 1)

        # Fire storm of OneBot non-message notices, requests, self-echoes, empty & poke events
        fake_noise = [
            _FakeEvent(scope=self.scope_b1, raw_message={"post_type": "notice", "notice_type": "notify", "sub_type": "input_status"}),
            _FakeEvent(scope=self.scope_b1, raw_message={"post_type": "notice", "notice_type": "friend_recall"}),
            _FakeEvent(scope=self.scope_b1, raw_message={"post_type": "request", "request_type": "friend"}),
            _FakeEvent(scope=self.scope_b1, raw_message={"post_type": "meta_event", "meta_event_type": "heartbeat"}),
            _FakeEvent(scope=self.scope_b1, text="自言自语", sender_id="99999", self_id="99999"),
            _FakeEvent(scope=self.scope_b1, text="", segments=[]),
            _FakeEvent(scope=self.scope_b1, text="", segments=[Poke()]),
        ]
        for ev in fake_noise:
            await self.plugin.on_incoming_message(ev)

        # Unanswered count MUST remain 1!
        self.assertEqual(self.plugin.scheduler.overview(self.scope_b1)["unanswered_count"], 1)

        # Real pure-image message from user -> MUST reset unanswered to 0!
        img_ev = _FakeEvent(scope=self.scope_b1, text="", segments=[_FakeImage()])
        await self.plugin.on_incoming_message(img_ev)
        self.assertEqual(self.plugin.scheduler.overview(self.scope_b1)["unanswered_count"], 0)

    async def test_04_quiet_hours_3_layer_bypass_and_short_commitment_hold_window(self):
        tz = ZoneInfo("Asia/Shanghai")
        t_evening = datetime(2026, 12, 2, 18, 0, tzinfo=tz).timestamp()
        self.plugin.scheduler.on_user_message(self.scope_b1, "晚上好呀", now=t_evening)

        # A) Inside quiet hours (02:00): routine MUST be blocked
        t_night = datetime(2026, 12, 3, 2, 0, tzinfo=tz).timestamp()
        r_routine = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_night)
        self.assertEqual(r_routine["status"], "quiet_hours")

        # B) Fuzzy commitment due at 02:00 (bypass=False) -> deferred to 07:30, routine stays quiet_hours!
        c_fuzzy = self.plugin.commitments.add_manual_commitment(
            self.scope_b1,
            "随口聊聊天",
            due_iso="2026-12-03 02:00",
            bypass_quiet_hours=False,
            time_precision="estimated",
            now=t_evening,
        )
        r_fuzzy = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_night + 60)
        self.assertEqual(r_fuzzy["status"], "quiet_hours")
        rows = self.plugin.commitments.list_commitments(self.scope_b1, now=t_night + 60, include_closed=False)
        fuzzy_after = next(c for c in rows if c["id"] == c_fuzzy["id"])
        self.assertEqual(datetime.fromtimestamp(fuzzy_after["effective_due_at"], tz).strftime("%H:%M"), "07:35")

        # C) Exact clock commitment due at 02:10 (bypass=True) -> PENETRATES quiet hours and sends!
        c_exact = self.plugin.commitments.add_manual_commitment(
            self.scope_b1,
            "凌晨看球喊我",
            due_iso="2026-12-03 02:10",
            bypass_quiet_hours=True,
            time_precision="exact",
            now=t_evening,
        )
        r_exact = await self.plugin.scheduler.try_proactive(self.scope_b1, now=datetime(2026, 12, 3, 2, 11, tzinfo=tz).timestamp())
        self.assertTrue(r_exact.get("ok"))
        self.assertEqual(r_exact.get("track"), "commitment")

        # D) Global forbid quiet hours switch blocks even bypass=True -> postponed to 07:30!
        self.cfg["commitment_forbid_quiet_hours"] = True
        c_exact2 = self.plugin.commitments.add_manual_commitment(
            self.scope_b1,
            "凌晨三点闹钟",
            due_iso="2026-12-03 03:00",
            bypass_quiet_hours=True,
            time_precision="exact",
            now=t_evening,
        )
        t_3am = datetime(2026, 12, 3, 3, 1, tzinfo=tz).timestamp()
        r_forbid = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_3am)
        self.assertEqual(r_forbid["status"], "quiet_hours")
        rows2 = self.plugin.commitments.list_commitments(self.scope_b1, now=t_3am, include_closed=False)
        exact2_after = next(c for c in rows2 if c["id"] == c_exact2["id"])
        self.assertEqual(datetime.fromtimestamp(exact2_after["effective_due_at"], tz).strftime("%H:%M"), "07:35")
        self.cfg["commitment_forbid_quiet_hours"] = False
        self.plugin.commitments.update_commitment(self.scope_b1, c_exact2["id"], status="cancelled")
        self.plugin.commitments.update_commitment(self.scope_b1, c_fuzzy["id"], status="cancelled")

        # E) Short-term commitment hold window (<=3h silences routine)
        t_noon = datetime(2026, 12, 3, 12, 0, tzinfo=tz).timestamp()
        self.plugin.scheduler.on_user_message(self.scope_b1, "中午吃完饭啦", now=t_noon - 7200)
        self.plugin.commitments.add_manual_commitment(
            self.scope_b1,
            "两点开会提醒",
            due_iso="2026-12-03 14:00",
            now=t_noon - 3600,
        )
        self.plugin.storage.upsert_state(self.scope_b1, now=t_noon, next_routine_at=t_noon - 60)
        r_hold = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_noon)
        self.assertEqual(r_hold["status"], "commitment_hold")

    async def test_05_night_sleep_mute_10min_3msg_grace_and_unmute(self):
        tz = ZoneInfo("Asia/Shanghai")
        t_goodnight = datetime(2026, 12, 2, 21, 30, tzinfo=tz).timestamp()
        self.plugin.scheduler.on_user_message(self.scope_b1, "好啦我先睡了晚安", now=t_goodnight)
        st = self.plugin.storage.get_state(self.scope_b1)
        self.assertGreater(st["sleep_muted_until"], t_goodnight)
        # Muted until 07:30 next morning
        self.assertEqual(datetime.fromtimestamp(st["sleep_muted_until"], tz).strftime("%m-%d %H:%M"), "12-03 07:30")

        # Grace window: 3 light messages/stickers within 10 min keep sleep mute active
        self.plugin.scheduler.on_user_message(self.scope_b1, "好梦~", now=t_goodnight + 60)
        self.plugin.scheduler.on_user_message(self.scope_b1, "", is_non_text=True, now=t_goodnight + 120)
        self.plugin.scheduler.on_user_message(self.scope_b1, "嗯嗯", now=t_goodnight + 180)
        self.assertGreater(self.plugin.storage.get_state(self.scope_b1)["sleep_muted_until"], t_goodnight)

        # 4th message exceeds grace_max_msgs (3) -> immediately unmutes!
        self.plugin.scheduler.on_user_message(self.scope_b1, "对了明天买啥", now=t_goodnight + 240)
        self.assertEqual(self.plugin.storage.get_state(self.scope_b1)["sleep_muted_until"], 0.0)

        # Re-mute at 22:00, then verify after >10 min ANY message unmutes
        t_gn2 = datetime(2026, 12, 2, 22, 0, tzinfo=tz).timestamp()
        self.plugin.scheduler.on_user_message(self.scope_b1, "真的睡啦晚安", now=t_gn2)
        self.assertGreater(self.plugin.storage.get_state(self.scope_b1)["sleep_muted_until"], t_gn2)
        self.plugin.scheduler.on_user_message(self.scope_b1, "", is_non_text=True, now=t_gn2 + 11 * 60)
        self.assertEqual(self.plugin.storage.get_state(self.scope_b1)["sleep_muted_until"], 0.0)

    async def test_06_silence_veto_dedup_daily_cap_defer_cap_and_no_self_trigger(self):
        tz = ZoneInfo("Asia/Shanghai")
        t_now = datetime(2026, 12, 2, 15, 0, tzinfo=tz).timestamp()
        self.plugin.scheduler.on_user_message(self.scope_b1, "刚喝完咖啡", now=t_now - 4000)

        # A) Autonomous silence veto (should_send=false)
        self.llm_mode = "silence"
        self.plugin.storage.upsert_state(self.scope_b1, now=t_now, next_routine_at=t_now - 10)
        r_sil = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_now)
        self.assertEqual(r_sil["status"], "skipped")
        self.assertEqual(len(self.ctx.sent_messages), 0)

        # B) Cooldown blocks too-soon retry (+60s), then after +4h r1 sends, and after +4h identical r2 is blocked by 30-day dedup
        self.llm_mode = "routine_ok"
        r_cd = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_now + 60)
        self.assertEqual(r_cd["status"], "cooldown")

        t_r1 = datetime(2026, 12, 2, 19, 10, tzinfo=tz).timestamp()
        self.plugin.storage.upsert_state(self.scope_b1, now=t_r1, next_routine_at=t_r1 - 10)
        r1 = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_r1)
        self.assertTrue(r1["ok"])

        t_r2 = datetime(2026, 12, 3, 10, 0, tzinfo=tz).timestamp()
        self.plugin.storage.upsert_state(self.scope_b1, now=t_r2, next_routine_at=t_r2 - 10)
        r2 = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_r2)
        self.assertFalse(r2["ok"])
        self.assertIn("重复", r2["reason"])

        # C) Proactive message does NOT trigger commitment sync delta on its own
        with self.plugin.storage.connect() as db:
            max_id = int(db.execute("SELECT COALESCE(MAX(id), 0) FROM chat_messages WHERE scope=?", (self.scope_b1,)).fetchone()[0])
            db.execute(
                "INSERT INTO sync_cursors(scope, last_msg_id, last_sync_at, last_status, last_summary) VALUES(?, ?, ?, 'ok', '') "
                "ON CONFLICT(scope) DO UPDATE SET last_msg_id=excluded.last_msg_id, last_sync_at=excluded.last_sync_at",
                (self.scope_b1, max_id, t_r2),
            )
        self.plugin.scheduler.on_assistant_message(self.scope_b1, "5分钟后喊你", is_proactive=True, now=t_r2 + 10)
        delta = self.plugin.commitments.has_pending_delta(self.scope_b1, now=t_r2 + 600)
        self.assertFalse(delta["ready_for_sync"])

        # D) Commitment defer cap (max 3 defers prevents infinite loop; 4th expires it)
        self.llm_mode = "defer_commitment"
        c_def = self.plugin.commitments.add_manual_commitment(
            self.scope_b1, "提醒伸懒腰", due_iso="2026-12-03 11:05", now=t_r2
        )
        t_chk = datetime(2026, 12, 3, 11, 6, tzinfo=tz).timestamp()
        for step in range(1, 4):
            r_d = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_chk)
            self.assertEqual(r_d["status"], "skipped")
            self.assertIn(f"第{step}/3次", r_d["reason"])
            t_chk += 20 * 60
        r_d4 = await self.plugin.scheduler.try_proactive(self.scope_b1, now=t_chk)
        self.assertEqual(r_d4["status"], "skipped")
        self.assertIn("连续推迟达上限", r_d4["reason"])
        rows_all = self.plugin.commitments.list_commitments(self.scope_b1, now=t_chk, include_closed=True)
        closed = next(c for c in rows_all if c["id"] == c_def["id"])
        self.assertEqual(closed["status"], "expired")

    async def test_07_delivery_3_modes_and_interrupt_on_user_msg(self):
        comps = {"MessageChain": _FakeMessageChain, "Plain": _FakePlain, "Record": _FakeRecord}
        mono_map: dict[str, float] = {}

        # Mode 1: plain (2 bubbles, no hooks, no TTS)
        self.ctx.sent_messages.clear()
        r_plain = await deliver_proactive_messages(
            self.ctx, self.scope_b1, ["第一句", "第二句"],
            cfg={"delivery_mode": "plain", "segmentation_enabled": True, "typing_delay_mode": "off"},
            last_user_mono_map=mono_map,
            components_override=comps,
        )
        self.assertTrue(r_plain["sent"])
        self.assertEqual(len(self.ctx.sent_messages), 2)
        self.assertEqual(len(self.ctx.tts_provider.calls), 0)

        # Mode 2: decorating_hooks -> triggers ONLY on LAST bubble!
        dec_calls = []
        after_calls = []

        class _Pseudo:
            def __init__(self, text):
                self.res = types.SimpleNamespace(chain=[_FakePlain(text)])

            def get_result(self):
                return self.res

        async def _fake_dec(ev, own_module_path=""):
            dec_calls.append(ev.res.chain[0].text)
            return True

        async def _fake_after(ev, own_module_path=""):
            after_calls.append(ev.res.chain[0].text)

        self.ctx.sent_messages.clear()
        r_dec = await deliver_proactive_messages(
            self.ctx, self.scope_b1, ["前戏第一句", "收尾最后一句"],
            cfg={"delivery_mode": "decorating_hooks", "segmentation_enabled": True, "typing_delay_mode": "off"},
            last_user_mono_map=mono_map,
            components_override=comps,
            hooks_override={
                "platform_inst": _FakePlatform("botB"),
                "build_pseudo_event": lambda sc, txt, pi: _Pseudo(txt),
                "dispatch_decorating_hooks": _fake_dec,
                "dispatch_after_sent_hooks": _fake_after,
            },
        )
        self.assertTrue(r_dec["sent"])
        self.assertEqual(dec_calls, ["收尾最后一句"])
        self.assertEqual(after_calls, ["收尾最后一句"])

        # Mode 3: builtin_tts -> Record sent separately from Plain, respects tts_always_send_text
        self.ctx.sent_messages.clear()
        self.ctx.tts_provider.calls.clear()
        r_tts = await deliver_proactive_messages(
            self.ctx, self.scope_b1, ["晚上好呀记得喝水"],
            cfg={"delivery_mode": "builtin_tts", "tts_always_send_text": True, "typing_delay_mode": "off"},
            last_user_mono_map=mono_map,
            components_override=comps,
        )
        self.assertTrue(r_tts["sent"])
        self.assertEqual(len(self.ctx.sent_messages), 2)  # 1 Record packet + 1 Plain packet
        self.assertIsInstance(self.ctx.sent_messages[0][1][0], _FakeRecord)
        self.assertIsInstance(self.ctx.sent_messages[1][1][0], _FakePlain)

        # Interrupt on user message mid-burst!
        self.ctx.sent_messages.clear()
        mono_map.clear()
        orig_send = self.ctx.send_message

        async def _interrupting_send(sc, ch):
            await orig_send(sc, ch)
            # Right after bubble 1 sends, simulate user interrupting!
            mono_map[sc] = time.monotonic() + 0.001
            return True

        with patch.object(self.ctx, "send_message", side_effect=_interrupting_send):
            r_int = await deliver_proactive_messages(
                self.ctx, self.scope_b1, ["第一句刚发出", "第二句应该被刹住", "第三句也不发"],
                cfg={"delivery_mode": "plain", "typing_delay_mode": "fixed", "typing_delay_min": 0.1, "interrupt_on_user_msg": True},
                last_user_mono_map=mono_map,
                components_override=comps,
            )
        self.assertEqual(r_int["bubbles"], ["第一句刚发出"])

    async def test_08_llm_fallback_future_task_suppression_and_commands(self):
        # A) Primary LLM times out -> fallback succeeds automatically
        self.llm_mode = "fail_primary_then_ok"
        self.plugin.scheduler.on_user_message(self.scope_b1, "忙完啦", now=time.time() - 5000)
        res = await self.plugin.scheduler.trigger_once(self.scope_b1, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual([c["pid"] for c in self.llm_calls[-2:]], ["fast/model-1", "backup/model-2"])
        # Verify history written with clean lightweight marker
        self.assertEqual(len(self.ctx.conversation_manager.written_pairs), 1)
        self.assertIn("[主动发起 · 日常主动", self.ctx.conversation_manager.written_pairs[0][1])

        # B) Request-level future_task suppression (never mutates global toolset or system_prompt!)
        shared_tools = _FakeToolSet([_FakeTool("future_task"), _FakeTool("web_search")])
        req = types.SimpleNamespace(func_tool=shared_tools, system_prompt="ORIGINAL_PROMPT")
        ev_priv = _FakeEvent(scope=self.scope_b1, text="hello")
        with patch.object(plugin_main, "ToolSet", _FakeToolSet):
            await self.plugin.on_llm_request(ev_priv, req)
        self.assertEqual(req.system_prompt, "ORIGINAL_PROMPT")  # Prompt cache 100% untouched!
        self.assertEqual([t.name for t in req.func_tool.tools], ["web_search"])
        self.assertEqual([t.name for t in shared_tools.tools], ["future_task", "web_search"])  # Original untouched!

        # C) Chat commands + non-admin guard + command_prefix
        ev_status = _FakeEvent(scope=self.scope_b1, text="/主动状态", is_admin=False)
        await self.plugin.on_incoming_message(ev_status)
        self.assertTrue(ev_status.is_stopped())
        self.assertIn("【主动消息状态】", ev_status.replies[0])

        ev_list = _FakeEvent(scope=self.scope_b1, text="/约定列表", is_admin=False)
        await self.plugin.on_incoming_message(ev_list)
        self.assertTrue(ev_list.is_stopped())

        ev_denied = _FakeEvent(scope=self.scope_b1, text="/主动开关 关", is_admin=False)
        await self.plugin.on_incoming_message(ev_denied)
        self.assertIn("仅管理员", ev_denied.replies[0])

        ev_off = _FakeEvent(scope=self.scope_b1, text="/主动开关 关", is_admin=True)
        await self.plugin.on_incoming_message(ev_off)
        self.assertIn("暂停", ev_off.replies[0])
        self.assertEqual(self.plugin.scheduler.overview(self.scope_b1)["status_code"], "scope_paused")

        self.cfg["command_prefix"] = "小智"
        ev_prefixed = _FakeEvent(scope=self.scope_b1, text="/小智主动开关 开", is_admin=True)
        await self.plugin.on_incoming_message(ev_prefixed)
        self.assertIn("开启", ev_prefixed.replies[0])

    async def test_09_deleted_model_fallback_single_admin_notice_and_sync_error_guard(self):
        # 1) Configure TWO different deleted models + one valid model -> sweeping clears BOTH deleted models in ONE shot while keeping the valid one!
        self.cfg["proactive_provider_id"] = "deleted/old-model"
        self.cfg["extract_provider_id"] = "deleted/other-dead-model"
        self.cfg["persona_extract_provider_id"] = "backup/model-2"
        save_before = self.cfg.save_calls
        self.plugin.scheduler.on_user_message(self.scope_b1, "晚上在看书呢", now=time.time() - 5000)

        # Trigger proactive on non-admin friend scope_b1 (10001)
        res = await self.plugin.scheduler.trigger_once(self.scope_b1, dry_run=False)
        self.assertTrue(res["ok"])
        # Seamlessly fell back to session chat provider 'fast/model-1' AND auto-reset ALL deleted models while preserving valid model!
        self.assertEqual(self.llm_calls[-1]["pid"], "fast/model-1")
        self.assertEqual(self.cfg["proactive_provider_id"], "")
        self.assertEqual(self.cfg["extract_provider_id"], "")
        self.assertEqual(self.cfg["persona_extract_provider_id"], "backup/model-2")
        self.assertGreater(self.cfg.save_calls, save_before)

        # Exactly ONE non-context notice sent ONLY to first admin (88881), listing BOTH swept dead models!
        admin1_scope = "botB:FriendMessage:88881"
        admin2_scope = "botB:FriendMessage:88882"
        admin1_msgs = [m for sc, m in self.ctx.sent_messages if sc == admin1_scope]
        admin2_msgs = [m for sc, m in self.ctx.sent_messages if sc == admin2_scope]
        self.assertEqual(len(admin1_msgs), 1)
        self.assertEqual(len(admin2_msgs), 0)
        notice_txt = "".join(getattr(p, "text", "") for p in admin1_msgs[0])
        self.assertIn("deleted/old-model", notice_txt)
        self.assertIn("deleted/other-dead-model", notice_txt)
        self.assertIn("不进入对话上下文", notice_txt)
        self.assertNotIn("今日", notice_txt)

        # Verify notice did NOT enter ConversationManager or admin's chat_messages or unanswered_count
        self.assertTrue(all("系统提示" not in a for _, _, a in self.ctx.conversation_manager.written_pairs))
        self.assertEqual(self.plugin.storage.get_state(admin1_scope)["unanswered_count"], 0)
        with self.plugin.storage.connect() as db:
            admin_rows = db.execute("SELECT COUNT(*) FROM chat_messages WHERE scope=?", (admin1_scope,)).fetchone()[0]
        self.assertEqual(admin_rows, 0)

        # 2) Subsequent calls -> NO repeat notice (config is now default "")
        await self.plugin.scheduler.trigger_once(self.scope_b1, dry_run=True)
        self.assertEqual(len([m for sc, m in self.ctx.sent_messages if sc == admin1_scope]), 1)

        # 3) If user later picks ANOTHER model that also gets deleted -> auto-resets & sends ONE new notice!
        self.cfg["proactive_provider_id"] = "deleted/second-model"
        await self.plugin.scheduler.trigger_once(self.scope_b1, dry_run=True)
        self.assertEqual(self.cfg["proactive_provider_id"], "")
        self.assertEqual(len([m for sc, m in self.ctx.sent_messages if sc == admin1_scope]), 2)

        # 4) Friendly delivery error completely hides raw 'ApiNotAvailable'
        from scheduler import friendly_delivery_error

        class ApiNotAvailable(Exception):
            pass

        msg_deliv = friendly_delivery_error(ApiNotAvailable())
        self.assertNotIn("ApiNotAvailable", msg_deliv)
        self.assertIn("QQ 聊天通道", msg_deliv)
        self.assertIn("非大模型问题", msg_deliv)

        # 5) api_commitments_sync catches LLM timeout cleanly with friendly Chinese message
        self.cfg["proactive_provider_id"] = "fast/model-1"
        self.cfg["auto_retries"] = 0
        self.llm_mode = "fail_primary_then_ok"
        self.plugin.scheduler.on_user_message(self.scope_b1, "一会儿提醒我喝水", now=time.time())
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1})):
            sync_err = await self.plugin.api_commitments_sync()
        self.assertEqual(sync_err["status"], "error")
        self.assertIn("超时", sync_err["message"])
        self.assertNotIn("TimeoutError", sync_err["message"])

    async def test_10_astrbot_430_persona_signature_none_and_fallback(self):
        """AstrBot 4.30.0 removed conversation_persona_id & returns 3-tuple; also respect [%None] & fallback."""
        # 1) Simulate strict AstrBot 4.30.0 PersonaManager signature (keyword-only umo, platform_name -> 3-tuple)
        class _AstrBot430PersonaManager:
            def __init__(self, personas: dict[str, str], selected_pid: str | None):
                self._personas = personas
                self._selected_pid = selected_pid
                self.personas_v3 = [{"name": k, "prompt": v} for k, v in personas.items()]
                self.default_called = False

            def get_persona_v3_by_id(self, pid: str):
                if pid in self._personas:
                    return {"name": pid, "prompt": self._personas[pid]}
                return None

            async def resolve_selected_persona(self, *, umo: str, platform_name: str):
                if self._selected_pid == "[%None]":
                    return ("[%None]", None, False)
                if self._selected_pid and self._selected_pid in self._personas:
                    return (
                        self._selected_pid,
                        {"name": self._selected_pid, "prompt": self._personas[self._selected_pid]},
                        False,
                    )
                return (None, None, False)

            async def get_default_persona_v3(self, umo=None):
                self.default_called = True
                return {"name": "fallback_role", "prompt": "这是兜底默认人格。"}

        # 1a) Normal 4.30.0 resolution works end-to-end (cold start, personas API, raw import, AI extract)
        self.ctx.persona_manager = _AstrBot430PersonaManager(
            {"role_430": "你是4.30新版测试伙伴，自然口语化。"},
            selected_pid="role_430",
        )
        cold = await self.plugin._resolve_cold_start_role_prompt(self.scope_b1, self.cfg)
        self.assertIn("4.30新版测试伙伴", cold)
        with patch.object(plugin_main, "request", _FakeRequest(query={"scope": self.scope_b1})):
            r_list = await self.plugin.api_personas_list()
        self.assertEqual(r_list["data"]["current"]["name"], "role_430")
        with patch.object(plugin_main, "request", _FakeRequest(body={"scope": self.scope_b1})):
            r_raw = await self.plugin.api_persona_raw()
        self.assertEqual(r_raw["status"], "ok")
        self.assertEqual(r_raw["data"]["source_persona_name"], "role_430")

        # 1b) Explicit "[%None]" MUST return None and NOT erroneously fall back to get_default_persona_v3
        pm_none = _AstrBot430PersonaManager(
            {"role_430": "不应该被回退读取"},
            selected_pid="[%None]",
        )
        self.ctx.persona_manager = pm_none
        resolved_none = await self.plugin._resolve_session_persona(self.scope_b1)
        self.assertIsNone(resolved_none)
        self.assertFalse(pm_none.default_called)

        # 1c) When resolve_selected_persona returns (None, None, False), fallback to get_default_persona_v3(umo)
        pm_empty = _AstrBot430PersonaManager({}, selected_pid=None)
        self.ctx.persona_manager = pm_empty
        resolved_fb = await self.plugin._resolve_session_persona(self.scope_b1)
        self.assertIsNotNone(resolved_fb)
        self.assertEqual(resolved_fb["name"], "fallback_role")
        self.assertTrue(pm_empty.default_called)


if __name__ == "__main__":
    unittest.main()
