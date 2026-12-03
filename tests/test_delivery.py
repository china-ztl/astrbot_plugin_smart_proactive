"""Unit tests for 3-way delivery mode, decorating hooks, TTS dedup, bubble interrupt, and history."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from delivery import (
    SYNTHETIC_EXTRA_KEY,
    deliver_proactive_messages,
    discover_known_sessions,
    read_astrbot_history,
    write_proactive_history,
)


@dataclass
class _Plain:
    text: str


@dataclass
class _Record:
    file: str
    url: str = ""
    text: str = ""


class _MessageChain:
    def __init__(self, chain):
        self.chain = list(chain)


@dataclass
class _TextPart:
    text: str


@dataclass
class _UserSeg:
    content: list


@dataclass
class _AssistantSeg:
    content: list


class _FakePseudoEvent:
    def __init__(self, scope: str, text: str):
        self.unified_msg_origin = scope
        self._extras = {SYNTHETIC_EXTRA_KEY: True}
        self._stopped = False
        self._result = SimpleNamespace(chain=[_Plain(text)])

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def get_result(self):
        return self._result

    def stop_event(self):
        self._stopped = True

    def is_stopped(self):
        return self._stopped


class _FakeContext:
    def __init__(self, *, tts_audio: str | None = None):
        self.sent: list[tuple[str, list]] = []
        self.tts_calls: list[str] = []
        self._tts_audio = tts_audio
        self.conversations = {"s1": [{"role": "user", "content": "你好"}, {"role": "user", "content": "[主动发起 · 日常主动 10:00]"}, {"role": "assistant", "content": "早呀"}]}

    async def send_message(self, scope: str, mc: _MessageChain) -> bool:
        self.sent.append((scope, mc.chain))
        return True

    async def get_using_tts_provider_async(self, _scope: str):
        if not self._tts_audio:
            return None
        audio = self._tts_audio
        calls = self.tts_calls

        class _TTS:
            async def get_audio(self, txt: str):
                calls.append(txt)
                return audio

        return _TTS()

    @property
    def conversation_manager(self):
        convs = self.conversations

        class _CM:
            async def get_curr_conversation_id(self, scope: str):
                return scope

            async def get_conversation(self, scope: str, _cid: str):
                return SimpleNamespace(history=convs.get(scope, []))

            async def add_message_pair(self, *, cid: str, user_message, assistant_message):
                convs.setdefault(cid, []).append({"role": "user", "content": user_message.content[0].text})
                convs[cid].append({"role": "assistant", "content": assistant_message.content[0].text})

        return _CM()


class TestDelivery(unittest.TestCase):
    def _components(self):
        return {"MessageChain": _MessageChain, "Plain": _Plain, "Record": _Record}

    def test_plain_mode_and_mid_burst_interrupt(self) -> None:
        ctx = _FakeContext(tts_audio="/tmp/ignored.wav")
        mono_map: dict[str, float] = {}
        cfg = {
            "delivery_mode": "plain",
            "typing_delay_mode": "fixed",
            "typing_delay_min": 0.6,
            "typing_delay_max": 0.6,
            "interrupt_on_user_msg": True,
        }

        async def _run():
            async def _interrupt_soon():
                await asyncio.sleep(0.15)
                mono_map["s1"] = time.monotonic()

            task = asyncio.create_task(_interrupt_soon())
            res = await deliver_proactive_messages(
                ctx,
                "s1",
                ["第一句", "第二句不该发", "第三句不该发"],
                cfg=cfg,
                last_user_mono_map=mono_map,
                components_override=self._components(),
            )
            await task
            return res

        res = asyncio.run(_run())
        self.assertTrue(res["sent"])
        self.assertEqual(res["bubbles"], ["第一句"])
        self.assertEqual(len(ctx.sent), 1)
        self.assertEqual(ctx.tts_calls, [])

    def test_decorating_hooks_last_bubble_only_and_stop_guard(self) -> None:
        ctx = _FakeContext(tts_audio="/tmp/ignored.wav")
        hook_calls: list[str] = []
        after_calls: list[str] = []

        async def _dec(ev, **_kw) -> bool:
            hook_calls.append(ev.get_result().chain[0].text)
            ev.get_result().chain.append(_Record(file="sticker.amr"))
            return True

        async def _after(ev, **_kw) -> None:
            after_calls.append(ev.get_result().chain[0].text)

        hooks = {
            "platform_inst": object(),
            "build_pseudo_event": lambda sc, txt, _p: _FakePseudoEvent(sc, txt),
            "dispatch_decorating_hooks": _dec,
            "dispatch_after_sent_hooks": _after,
        }
        cfg = {"delivery_mode": "decorating_hooks", "typing_delay_mode": "off"}
        res = asyncio.run(
            deliver_proactive_messages(
                ctx,
                "s1",
                ["第一条", "第二条"],
                cfg=cfg,
                last_user_mono_map={},
                hooks_override=hooks,
                components_override=self._components(),
            )
        )
        self.assertTrue(res["sent"])
        # Decorating hook fired ONLY on the last bubble; Record sent in its own isolated packet.
        self.assertEqual(hook_calls, ["第二条"])
        self.assertEqual(after_calls, ["第二条"])
        self.assertEqual(len(ctx.sent), 3)
        self.assertIsInstance(ctx.sent[1][1][0], _Record)

        # Hook stops event -> delivery aborted cleanly
        async def _dec_stop(ev, **_kw) -> bool:
            ev.stop_event()
            return False

        hooks_stop = {**hooks, "dispatch_decorating_hooks": _dec_stop}
        res_stop = asyncio.run(
            deliver_proactive_messages(
                ctx,
                "s1",
                ["将被拦截"],
                cfg=cfg,
                last_user_mono_map={},
                hooks_override=hooks_stop,
                components_override=self._components(),
            )
        )
        self.assertFalse(res_stop["sent"])
        self.assertTrue(res_stop["intercepted"])

    def test_builtin_tts_isolated_record_and_text_toggle(self) -> None:
        ctx = _FakeContext(tts_audio="voice.wav")
        cfg = {"delivery_mode": "builtin_tts", "tts_always_send_text": True, "typing_delay_mode": "off"}
        res = asyncio.run(
            deliver_proactive_messages(
                ctx,
                "s1",
                ["早安呀"],
                cfg=cfg,
                last_user_mono_map={},
                components_override=self._components(),
            )
        )
        self.assertTrue(res["sent"])
        # Record and Plain MUST be sent in separate packets
        self.assertEqual(len(ctx.sent), 2)
        self.assertIsInstance(ctx.sent[0][1][0], _Record)
        self.assertIsInstance(ctx.sent[1][1][0], _Plain)

        # Voice-only mode (tts_always_send_text=False)
        ctx2 = _FakeContext(tts_audio="voice.wav")
        res2 = asyncio.run(
            deliver_proactive_messages(
                ctx2,
                "s1",
                ["晚安"],
                cfg={**cfg, "tts_always_send_text": False},
                last_user_mono_map={},
                components_override=self._components(),
            )
        )
        self.assertTrue(res2["sent"])
        self.assertEqual(len(ctx2.sent), 1)
        self.assertIsInstance(ctx2.sent[0][1][0], _Record)

    def test_clean_history_read_and_write(self) -> None:
        ctx = _FakeContext()
        hist = asyncio.run(read_astrbot_history(ctx, "s1", limit=10))
        # Synthetic marker filtered out
        self.assertEqual(hist, [{"role": "user", "text": "你好"}, {"role": "assistant", "text": "早呀"}])

        ok = asyncio.run(
            write_proactive_history(
                ctx,
                "s1",
                "七点啦快起床",
                track="commitment",
                local_time="07:00",
                msg_classes=(_UserSeg, _AssistantSeg, _TextPart),
            )
        )
        self.assertTrue(ok)
        self.assertEqual(ctx.conversations["s1"][-2]["content"], "[主动发起 · 约定回拨 07:00]")
        self.assertEqual(ctx.conversations["s1"][-1]["content"], "七点啦快起床")

    def test_discover_known_sessions_filters_webchat(self) -> None:
        rows = [
            SimpleNamespace(user_id="webchat:FriendMessage:webchat!astrbot!abc", title="WebChat"),
            SimpleNamespace(user_id="qq2:FriendMessage:1001", title="好友A"),
            SimpleNamespace(user_id="qq2:GroupMessage:2002", title="群B"),
        ]
        cm = SimpleNamespace(
            get_filtered_conversations=lambda **_kw: asyncio.sleep(0, result=(rows, 3))
        )
        ctx = SimpleNamespace(conversation_manager=cm)
        found = asyncio.run(
            discover_known_sessions(
                ctx,
                extra_scopes=["webchat:FriendMessage:extra", "qq:FriendMessage:3003"],
                allowlist=["qq2:FriendMessage:1001"],
            )
        )
        scopes = [x["scope"] for x in found]
        self.assertEqual(scopes, ["qq2:FriendMessage:1001", "qq:FriendMessage:3003"])
        self.assertTrue(found[0]["selected"])

    def test_write_proactive_history_retries_once_on_430_conflict(self) -> None:
        class ConversationConflictError(RuntimeError):
            pass

        calls = {"n": 0}

        class _ConflictOnceCM:
            async def get_curr_conversation_id(self, scope: str):
                return "cid-430"

            async def add_message_pair(self, *, cid: str, user_message, assistant_message):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise ConversationConflictError("leaf mismatch")

        ctx = SimpleNamespace(conversation_manager=_ConflictOnceCM())
        ok = asyncio.run(
            write_proactive_history(
                ctx,
                "s1",
                "到点啦记得喝水",
                msg_classes=(_UserSeg, _AssistantSeg, _TextPart),
            )
        )
        self.assertTrue(ok)
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
