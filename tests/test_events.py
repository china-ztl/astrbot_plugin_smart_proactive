"""Unit tests for inbound event filtering (ignoring OneBot notices, requests, self-echoes, and empty events)."""
from __future__ import annotations

import asyncio
import atexit
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest

_TMP_ASTRBOT_ROOT = tempfile.mkdtemp(prefix="astrbot_test_root_")
os.environ.setdefault("ASTRBOT_ROOT", _TMP_ASTRBOT_ROOT)
atexit.register(shutil.rmtree, _TMP_ASTRBOT_ROOT, ignore_errors=True)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from commitments import CommitmentManager  # noqa: E402
from main import SmartProactivePlugin, _is_real_user_private_message  # noqa: E402
from scheduler import ProactiveScheduler  # noqa: E402
from scope_config import resolve_scope_config  # noqa: E402
from storage import Storage  # noqa: E402


class _Image:
    pass


class Poke:
    pass


class _FakeEvent:
    def __init__(
        self,
        *,
        scope: str = "qq2:FriendMessage:1001",
        text: str = "",
        segments: list | None = None,
        raw_message: dict | None = None,
        sender_id: str = "1001",
        self_id: str = "99999",
        sender_name: str = "好友",
    ) -> None:
        self.unified_msg_origin = scope
        self._text = text
        self._segments = list(segments or [])
        self._sender_id = sender_id
        self._self_id = self_id
        self._sender_name = sender_name
        self.message_obj = SimpleNamespace(raw_message=raw_message, message=self._segments)

    def get_extra(self, _k: str, default=None):
        return default

    def get_group_id(self) -> str:
        return ""

    def get_message_str(self) -> str:
        return self._text

    def get_messages(self) -> list:
        return list(self._segments)

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_self_id(self) -> str:
        return self._self_id

    def get_sender_name(self) -> str:
        return self._sender_name


class TestEventFiltering(unittest.TestCase):
    def test_is_real_user_private_message_filters_non_chat_events(self) -> None:
        # 1. OneBot input_status notice (empty message)
        self.assertFalse(
            _is_real_user_private_message(
                _FakeEvent(
                    raw_message={"post_type": "notice", "notice_type": "notify", "sub_type": "input_status"},
                )
            )
        )
        # 2. OneBot poke notice
        self.assertFalse(
            _is_real_user_private_message(
                _FakeEvent(
                    segments=[Poke()],
                    raw_message={"post_type": "notice", "notice_type": "notify", "sub_type": "poke"},
                )
            )
        )
        # 3. Request event
        self.assertFalse(
            _is_real_user_private_message(
                _FakeEvent(raw_message={"post_type": "request", "request_type": "friend"})
            )
        )
        # 4. message_sent self-echo
        self.assertFalse(
            _is_real_user_private_message(
                _FakeEvent(
                    text="早安",
                    raw_message={"post_type": "message_sent", "message_type": "private"},
                )
            )
        )
        # 5. Bot self-echo by sender_id == self_id
        self.assertFalse(
            _is_real_user_private_message(
                _FakeEvent(text="早安", sender_id="99999", self_id="99999")
            )
        )
        # 6. Generic empty event
        self.assertFalse(_is_real_user_private_message(_FakeEvent(raw_message={})))

        # 7. Real user text message
        self.assertTrue(
            _is_real_user_private_message(
                _FakeEvent(
                    text="在呢",
                    raw_message={"post_type": "message", "message_type": "private"},
                )
            )
        )
        # 8. Real user pure image/sticker message
        self.assertTrue(
            _is_real_user_private_message(
                _FakeEvent(
                    text="",
                    segments=[_Image()],
                    raw_message={"post_type": "message", "message_type": "private"},
                )
            )
        )

    def test_incoming_notice_and_echo_do_not_reset_unanswered_count(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage = Storage(tmp.name)
        scope = "qq2:FriendMessage:1001"
        root_cfg = {
            "enabled_platforms": ["qq2"],
            "private_allowlist": [scope],
            "command_prefix": "",
        }

        async def _noop_llm(**_kw) -> str:
            return "{}"

        async def _noop_send(_s: str, _b: list[str], **_kw) -> dict:
            return {"sent": False}

        plugin = SmartProactivePlugin.__new__(SmartProactivePlugin)
        plugin.config = root_cfg
        plugin.storage = storage
        plugin._last_user_msg_monotonic = {}
        cm = CommitmentManager(storage, lambda s: resolve_scope_config(root_cfg, s), llm_caller=_noop_llm)
        plugin.scheduler = ProactiveScheduler(storage, cm, lambda: root_cfg, _noop_llm, _noop_send)

        storage.upsert_state(scope, unanswered_count=1, now=1_700_000_000.0)

        # Feed OneBot input_status notice -> must NOT reset unanswered_count or write ghost chat_messages
        asyncio.run(
            plugin.on_incoming_message(
                _FakeEvent(
                    scope=scope,
                    raw_message={"post_type": "notice", "notice_type": "notify", "sub_type": "input_status"},
                )
            )
        )
        self.assertEqual(storage.get_state(scope)["unanswered_count"], 1)
        with storage.connect() as db:
            rows = db.execute("SELECT text FROM chat_messages WHERE scope=?", (scope,)).fetchall()
        self.assertEqual(rows, [])

        # Feed bot self-echo -> must NOT reset unanswered_count
        asyncio.run(
            plugin.on_incoming_message(
                _FakeEvent(scope=scope, text="自言自语", sender_id="99999", self_id="99999")
            )
        )
        self.assertEqual(storage.get_state(scope)["unanswered_count"], 1)

        # Feed genuine user pure image -> DOES reset unanswered_count to 0
        asyncio.run(
            plugin.on_incoming_message(
                _FakeEvent(
                    scope=scope,
                    text="",
                    segments=[_Image()],
                    raw_message={"post_type": "message", "message_type": "private"},
                )
            )
        )
        self.assertEqual(storage.get_state(scope)["unanswered_count"], 0)

    def test_match_event_command_after_astrbot_strips_slash(self) -> None:
        from main import _match_event_command

        # Simulate AstrBot waking_check stripping leading '/' from event.message_str while message_obj.message_str keeps it
        ev_stripped = _FakeEvent(text="主动状态")
        ev_stripped.message_obj.message_str = "/主动状态"
        ev_stripped.is_at_or_wake_command = True
        self.assertEqual(_match_event_command(ev_stripped), ("主动状态", ""))

        # Custom wake prefix '!' stripped by AstrBot
        ev_bang = _FakeEvent(text="约定列表")
        ev_bang.message_obj.message_str = "!约定列表"
        ev_bang.is_at_or_wake_command = True
        self.assertEqual(_match_event_command(ev_bang), ("约定列表", ""))

        # Plain chat without slash/wake prefix MUST NOT match command
        ev_chat = _FakeEvent(text="主动状态")
        ev_chat.message_obj.message_str = "主动状态"
        ev_chat.is_at_or_wake_command = False
        self.assertIsNone(_match_event_command(ev_chat))


if __name__ == "__main__":
    unittest.main()
