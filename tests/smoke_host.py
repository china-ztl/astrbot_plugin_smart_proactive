"""Host smoke test running inside AstrBot's real PluginManager with isolated TemporaryDirectory."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


@dataclass
class _Tool:
    name: str


class _ToolSet:
    def __init__(self, tools):
        self.tools = list(tools)

    def get_tool(self, name: str):
        return next((t for t in self.tools if t.name == name), None)


async def smoke(root: Path, source: Path) -> None:
    from astrbot.core.agent.tool import FunctionTool, ToolSet as RealToolSet
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from astrbot.core.star.context import Context
    from astrbot.core.star.star import star_map
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.dashboard.api.plugins import _match_registered_web_api
    from astrbot.dashboard.services.plugin_page_service import PluginPageService

    name = "astrbot_plugin_smart_proactive"
    module = f"data.plugins.{name}.main"
    dest = root / "data" / "plugins" / name
    (root / "data" / "config").mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        dest,
        ignore=shutil.ignore_patterns(".git", ".agents", "proactive_handoff", "data", "__pycache__", "tests"),
    )

    context = SimpleNamespace(
        registered_web_apis=[],
        provider_manager=SimpleNamespace(
            provider_insts=[
                SimpleNamespace(meta=lambda: SimpleNamespace(id="my/model-a", model="model-a"))
            ]
        ),
        platform_manager=SimpleNamespace(
            platforms_config=[
                {"id": "p1", "enable": True, "type": "aiocqhttp"},
                {"id": "p2", "enable": False, "type": "aiocqhttp"},
            ],
            platform_insts=[
                SimpleNamespace(status="running", meta=lambda: SimpleNamespace(id="p1", name="aiocqhttp")),
                SimpleNamespace(status="running", meta=lambda: SimpleNamespace(id="webchat", name="webchat")),
            ],
        ),
        conversation_manager=SimpleNamespace(
            get_filtered_conversations=AsyncMock(
                return_value=([SimpleNamespace(user_id="p1:FriendMessage:1001", title="好友A")], 1)
            ),
            get_curr_conversation_id=AsyncMock(return_value="conv1"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(history=[], persona_id=None)),
        ),
        llm_generate=AsyncMock(
            return_value=SimpleNamespace(
                completion_text='{"should_send": true, "reason": "试跑", "messages": ["早安呀"]}',
                usage=SimpleNamespace(input_other=50, input_cached=100, output=12),
                raw_completion=SimpleNamespace(model="mock-llm"),
            )
        ),
        send_message=AsyncMock(return_value=True),
    )
    context.register_web_api = Context.register_web_api.__get__(context)

    manager = PluginManager(context, {})
    prefs = {"inactivated_plugins": [module]}

    async def fake_get(key, default):
        return prefs.get(key, default)

    with patch("astrbot.core.star.star_manager.sp.global_get", new=fake_get), patch(
        "astrbot.core.star.star_manager.sync_command_configs", new_callable=AsyncMock
    ):
        ok, detail = await manager.load(specified_dir_name=name)
        assert ok, detail
        metadata = star_map[module]
        assert not metadata.activated and metadata.star_cls is None
        assert context.registered_web_apis == []
        assert not (root / "data" / "plugin_data" / name).exists()

        prefs.clear()
        ok, detail = await manager.load(specified_dir_name=name)
        assert ok, detail
        app = star_map[module].star_cls
        assert app is not None

        try:
            # 0. Verify AstrBot PluginPageService discovers the zero-port page
            page_service = PluginPageService.__new__(PluginPageService)
            page_service.plugin_manager = manager
            pages = await page_service.discover_plugin_pages(metadata)
            assert [p.name for p in pages] == ["主动消息"], f"Unexpected pages: {pages}"
            page_html = (dest / "pages" / "主动消息" / "index.html").read_text(encoding="utf-8")
            assert "/api/plugin/page/bridge-sdk.js" in page_html

            # 1. Verify all 13 routes registered
            expected_routes = [
                (f"{name}/settings", "GET"),
                (f"{name}/settings", "POST"),
                (f"{name}/sessions", "GET"),
                (f"{name}/radar", "GET"),
                (f"{name}/proactive/trigger", "POST"),
                (f"{name}/commitments", "GET"),
                (f"{name}/commitments/manage", "POST"),
                (f"{name}/commitments/sync", "POST"),
                (f"{name}/personas", "GET"),
                (f"{name}/persona/raw", "POST"),
                (f"{name}/persona/extract", "POST"),
                (f"{name}/usage/summary", "GET"),
                (f"{name}/usage/clear", "POST"),
            ]
            for route, method in expected_routes:
                handler, _ = _match_registered_web_api(context.registered_web_apis, route, method)
                assert handler is not None, f"Missing route {method} {route}"

            # 2. Settings GET/POST persistence + clean provider/platform shapes
            getter, _ = _match_registered_web_api(context.registered_web_apis, f"{name}/settings", "GET")
            setter, _ = _match_registered_web_api(context.registered_web_apis, f"{name}/settings", "POST")
            settings_data = (await getter())["data"]
            assert settings_data["providers"] == [{"id": "my/model-a", "label": "my/model-a"}], settings_data["providers"]
            plat_by_id = {p["id"]: p for p in settings_data["platforms"]}
            assert "webchat" not in plat_by_id, plat_by_id
            assert plat_by_id["p1"]["running"] is True and plat_by_id["p1"]["enabled"] is False
            assert plat_by_id["p2"]["running"] is False and plat_by_id["p2"]["enabled"] is False

            cfg = settings_data["config"]
            cfg["enabled_platforms"] = ["p1"]
            cfg["private_allowlist"] = ["p1:FriendMessage:1001"]
            cfg["idle_minutes"] = 30
            with patch(f"{module}.request", SimpleNamespace(json=AsyncMock(return_value=cfg))):
                save_res = await setter()
                assert save_res["status"] == "ok", save_res

            stored = root / "data" / "config" / f"{name}_config.json"
            saved_json = json.loads(stored.read_text(encoding="utf-8-sig"))
            assert saved_json["idle_minutes"] == 30
            assert AstrBotConfig(config_path=str(stored), schema=settings_data["schema"])["enabled_platforms"] == ["p1"]

            # 3. Session discovery
            sess_handler, _ = _match_registered_web_api(context.registered_web_apis, f"{name}/sessions", "GET")
            sess_res = await sess_handler()
            assert sess_res["status"] == "ok"
            assert sess_res["data"]["sessions"][0]["scope"] == "p1:FriendMessage:1001"

            # 4. Commitment manage (add + toggle_bypass + cancel)
            cm_manage, _ = _match_registered_web_api(context.registered_web_apis, f"{name}/commitments/manage", "POST")
            with patch(
                f"{module}.request",
                SimpleNamespace(json=AsyncMock(return_value={
                    "scope": "p1:FriendMessage:1001",
                    "action": "add",
                    "summary": "7点叫起床",
                    "due_minutes": 60,
                    "bypass_quiet_hours": True,
                })),
            ):
                add_res = await cm_manage()
                assert add_res["status"] == "ok", add_res
                cid = add_res["data"]["commitment"]["id"]
                assert add_res["data"]["commitment"]["bypass_quiet_hours"] is True

            with patch(
                f"{module}.request",
                SimpleNamespace(json=AsyncMock(return_value={
                    "scope": "p1:FriendMessage:1001",
                    "action": "toggle_bypass",
                    "id": cid,
                })),
            ):
                tog_res = await cm_manage()
                assert tog_res["status"] == "ok"
                assert tog_res["data"]["overview"]["pending_commitments"][0]["bypass_quiet_hours"] is False

            # 5. Dry-run preview trigger (no message sent)
            trig, _ = _match_registered_web_api(context.registered_web_apis, f"{name}/proactive/trigger", "POST")
            with patch(
                f"{module}.request",
                SimpleNamespace(json=AsyncMock(return_value={"scope": "p1:FriendMessage:1001", "dry_run": True})),
            ):
                prev_res = await trig()
                assert prev_res["status"] == "ok", prev_res
                assert prev_res["data"]["messages"] == ["早安呀"]
                context.send_message.assert_not_called()

            # 6. Request-local future_task suppression does not mutate shared ToolSet
            async def _noop_handler(**_kw):
                return ""

            t_other = FunctionTool(name="other", description="other", parameters={}, handler=_noop_handler)
            t_future = FunctionTool(name="future_task", description="ft", parameters={}, handler=_noop_handler)
            shared = RealToolSet([t_other, t_future])
            req = SimpleNamespace(func_tool=shared)
            ev = SimpleNamespace(
                unified_msg_origin="p1:FriendMessage:1001",
                get_extra=lambda _k, d=None: d,
                get_group_id=lambda: "",
            )
            await app.on_llm_request(ev, req)
            assert req.func_tool is not shared
            assert req.func_tool.get_tool("future_task") is None
            assert shared.get_tool("future_task") is not None

            # 7. Synthetic event ignored in after_message_sent
            syn_ev = SimpleNamespace(
                unified_msg_origin="p1:FriendMessage:1001",
                get_extra=lambda k, d=None: True if k == "smart_proactive_synthetic" else d,
                get_group_id=lambda: "",
                is_stopped=lambda: False,
            )
            await app.on_after_message_sent(syn_ev)
        finally:
            await app.terminate()

        assert not context.registered_web_apis
        assert app.bg is None

    print("SMOKE_HOST_OK")


def main() -> None:
    source = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        old_cwd = Path.cwd()
        sys.path.insert(0, str(root))
        try:
            import os

            os.chdir(root)
            asyncio.run(smoke(root, source))
        finally:
            os.chdir(old_cwd)


if __name__ == "__main__":
    main()
