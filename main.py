"""AstrBot plugin entry point for `astrbot_plugin_smart_proactive`."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime, timezone
import inspect
import json
from pathlib import Path
import re
import time
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, StarTools
from astrbot.api.web import request
from astrbot.core.agent.tool import ToolSet

if __package__:
    from .commitments import CommitmentManager
    from .delivery import (
        SYNTHETIC_EXTRA_KEY,
        deliver_proactive_messages,
        discover_known_sessions,
        read_astrbot_history,
        write_proactive_history,
    )
    from .prompts import (
        PERSONA_EXTRACT_SYSTEM_PROMPT,
        build_persona_extract_prompt,
        clean_message_text,
    )
    from .scheduler import ProactiveScheduler, friendly_llm_error
    from .scope_config import (
        PLUGIN_NAME,
        PLUGIN_VERSION,
        configured_enabled_platforms,
        configured_private_scopes,
        inspect_raw_persona_warnings,
        is_platform_running,
        is_private_scope,
        is_scope_enabled,
        list_platform_entries,
        load_schema,
        parse_session_overrides,
        resolve_scope_config,
        resolve_zone,
        schema_defaults,
        scope_platform_id,
        should_suppress_future_task,
        suppress_future_task_locally,
        text_hash,
    )
    from .storage import Storage
    from .usage_stats import UsageStats, extract_llm_usage
else:
    from commitments import CommitmentManager
    from delivery import (
        SYNTHETIC_EXTRA_KEY,
        deliver_proactive_messages,
        discover_known_sessions,
        read_astrbot_history,
        write_proactive_history,
    )
    from prompts import (
        PERSONA_EXTRACT_SYSTEM_PROMPT,
        build_persona_extract_prompt,
        clean_message_text,
    )
    from scheduler import ProactiveScheduler, friendly_llm_error
    from scope_config import (
        PLUGIN_NAME,
        PLUGIN_VERSION,
        configured_enabled_platforms,
        configured_private_scopes,
        inspect_raw_persona_warnings,
        is_platform_running,
        is_private_scope,
        is_scope_enabled,
        list_platform_entries,
        load_schema,
        parse_session_overrides,
        resolve_scope_config,
        resolve_zone,
        schema_defaults,
        scope_platform_id,
        should_suppress_future_task,
        suppress_future_task_locally,
        text_hash,
    )
    from storage import Storage
    from usage_stats import UsageStats, extract_llm_usage

__version__ = PLUGIN_VERSION

_COMMAND_NAMES = ("主动状态", "主动发送", "主动开关", "约定列表")
_PREFIX_CLEAN_RE = re.compile(r"[\s/\\]+")
_UTC = timezone.utc


def _normalize_prefix(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return _PREFIX_CLEAN_RE.sub("", raw.strip())[:16]


def _match_command(text: str, prefix: str = "", *, require_slash: bool = True) -> tuple[str, str] | None:
    if not isinstance(text, str):
        return None
    s = text.strip()
    if require_slash:
        if not s.startswith("/"):
            return None
        body = s[1:].strip()
    else:
        body = s[1:].strip() if s.startswith("/") else s
    if prefix:
        if not body.startswith(prefix):
            return None
        body = body[len(prefix) :]
    for cmd in _COMMAND_NAMES:
        if body == cmd or (body.startswith(cmd) and body[len(cmd)].isspace()):
            return cmd, body[len(cmd) :].strip()
    return None


def _match_event_command(event: Any, prefix: str = "") -> tuple[str, str] | None:
    """Match slash commands even after AstrBot waking_check strips leading `/` from message_str."""
    msg_text = ""
    get_msg = getattr(event, "get_message_str", None)
    if callable(get_msg):
        with suppress(Exception):
            msg_text = (get_msg() or "").strip()

    raw_text = str(getattr(getattr(event, "message_obj", None), "message_str", "") or "").strip()

    # 1) Direct slash match on either original raw text or current message_str
    for cand in (raw_text, msg_text):
        if cand:
            hit = _match_command(cand, prefix, require_slash=True)
            if hit is not None:
                return hit

    # 2) Custom wake prefix stripped by AstrBot waking_check (e.g. `/` or `!` removed)
    is_wake = bool(getattr(event, "is_at_or_wake_command", False))
    if is_wake and msg_text and raw_text and raw_text != msg_text:
        return _match_command(msg_text, prefix, require_slash=False)
    return None


def _is_admin_event(event: Any) -> bool:
    checker = getattr(event, "is_admin", None)
    if callable(checker):
        with suppress(Exception):
            return bool(checker())
    return str(getattr(event, "role", "") or "").lower() == "admin"


def _is_real_user_private_message(event: Any) -> bool:
    """Reject non-message notices (input_status/poke), requests, self-echoes, and empty events."""
    sender_id = ""
    self_id = ""
    get_sender = getattr(event, "get_sender_id", None)
    if callable(get_sender):
        with suppress(Exception):
            sender_id = str(get_sender() or "").strip()
    get_self = getattr(event, "get_self_id", None)
    if callable(get_self):
        with suppress(Exception):
            self_id = str(get_self() or "").strip()
    if sender_id and self_id and sender_id == self_id:
        return False

    raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
    if isinstance(raw_msg, Mapping):
        post_type = str(raw_msg.get("post_type") or "").strip().lower()
        if post_type and post_type != "message":
            return False
        if raw_msg.get("notice_type") or raw_msg.get("request_type") or raw_msg.get("meta_event_type"):
            return False

    text = ""
    get_msg_str = getattr(event, "get_message_str", None)
    if callable(get_msg_str):
        with suppress(Exception):
            text = (get_msg_str() or "").strip()
    if text:
        return True

    segments: list[Any] = []
    get_msgs = getattr(event, "get_messages", None)
    if callable(get_msgs):
        with suppress(Exception):
            segments = list(get_msgs() or [])
    else:
        segments = list(getattr(getattr(event, "message_obj", None), "message", None) or [])

    if not segments:
        return False
    non_chat_types = {"Poke", "Shake"}
    return any(type(seg).__name__ not in non_chat_types for seg in segments)


def _validate_and_normalize_settings(payload: Any, schema: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("配置请求体必须是 JSON 对象")
    defaults = schema_defaults()
    result: dict[str, Any] = {}
    for key, spec in schema.items():
        val = payload.get(key, defaults.get(key))
        kind = spec.get("type", "string")
        if kind == "bool":
            if type(val) is not bool:
                raise ValueError(f"{spec.get('description', key)} 必须是布尔开关")
        elif kind == "int":
            if type(val) is not int:
                raise ValueError(f"{spec.get('description', key)} 必须是整数")
            if "min" in spec and val < int(spec["min"]):
                raise ValueError(f"{spec.get('description', key)} 不能小于 {spec['min']}")
            if "max" in spec and val > int(spec["max"]):
                raise ValueError(f"{spec.get('description', key)} 不能大于 {spec['max']}")
        elif kind == "float":
            if type(val) not in (int, float):
                raise ValueError(f"{spec.get('description', key)} 必须是数字")
            val = float(val)
            if "min" in spec and val < float(spec["min"]):
                raise ValueError(f"{spec.get('description', key)} 不能小于 {spec['min']}")
            if "max" in spec and val > float(spec["max"]):
                raise ValueError(f"{spec.get('description', key)} 不能大于 {spec['max']}")
        elif kind == "list":
            if not isinstance(val, list) or any(not isinstance(x, str) for x in val):
                raise ValueError(f"{spec.get('description', key)} 必须是字符串列表")
        elif kind in ("string", "text"):
            if not isinstance(val, str):
                raise ValueError(f"{spec.get('description', key)} 必须是字符串")
            if "options" in spec and val not in spec["options"]:
                raise ValueError(f"{spec.get('description', key)} 取值不在允许范围内")
            if key == "session_overrides":
                stripped = val.strip() or "{}"
                try:
                    parsed = json.loads(stripped)
                except ValueError as exc:
                    raise ValueError(f"会话覆写 JSON 格式有误（第 {exc.lineno} 行）") from None
                if not isinstance(parsed, dict):
                    raise ValueError("会话覆写必须是 JSON 对象")
                val = json.dumps(parsed, ensure_ascii=False)
        result[key] = val
    return result


class SmartProactivePlugin(Star):
    """独立、高拟人度双轨主动消息插件。"""

    def __init__(self, context: Context, config: Any) -> None:
        super().__init__(context)
        self.config = config
        self.schema = load_schema(Path(__file__).with_name("_conf_schema.json"))
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.storage = Storage(self.data_dir)
        self.usage = UsageStats(self.storage)
        self._last_user_msg_monotonic: dict[str, float] = {}
        self._last_maintenance_ts = 0.0
        self.active = False
        self.bg: asyncio.Task[Any] | None = None

        self.commitments = CommitmentManager(
            self.storage,
            lambda sc: resolve_scope_config(self._root_config(), sc),
            llm_caller=self._call_llm,
        )
        self.scheduler = ProactiveScheduler(
            self.storage,
            self.commitments,
            self._root_config,
            self._call_llm,
            self._deliver,
            history_reader=self._read_history,
            history_writer=self._write_history,
            platform_running_checker=lambda sc: is_platform_running(self.context, sc),
            role_prompt_resolver=self._resolve_cold_start_role_prompt,
        )

    def _root_config(self) -> dict[str, Any]:
        cfg = self.config
        if isinstance(cfg, Mapping):
            return dict(cfg)
        return schema_defaults()

    async def initialize(self) -> None:
        self.active = True
        self.context.register_web_api(f"{PLUGIN_NAME}/settings", self.api_settings_get, ["GET"], "读取插件配置与模型列表")
        self.context.register_web_api(f"{PLUGIN_NAME}/settings", self.api_settings_save, ["POST"], "保存插件配置")
        self.context.register_web_api(f"{PLUGIN_NAME}/sessions", self.api_sessions_list, ["GET"], "拉取已有私聊会话供白名单勾选")
        self.context.register_web_api(f"{PLUGIN_NAME}/radar", self.api_radar, ["GET"], "读取全部已纳管会话实时雷达")
        self.context.register_web_api(f"{PLUGIN_NAME}/proactive/trigger", self.api_proactive_trigger, ["POST"], "试跑预览或立即测试发送")
        self.context.register_web_api(f"{PLUGIN_NAME}/commitments", self.api_commitments_list, ["GET"], "读取约定队列与日志")
        self.context.register_web_api(f"{PLUGIN_NAME}/commitments/manage", self.api_commitments_manage, ["POST"], "新增/修改/切换免打扰穿透/延期/取消约定")
        self.context.register_web_api(f"{PLUGIN_NAME}/commitments/sync", self.api_commitments_sync, ["POST"], "立即触发增量约定提取")
        self.context.register_web_api(f"{PLUGIN_NAME}/personas", self.api_personas_list, ["GET"], "读取 AstrBot 人格与变更状态")
        self.context.register_web_api(f"{PLUGIN_NAME}/persona/raw", self.api_persona_raw, ["POST"], "导入 AstrBot 原人格全文并体检")
        self.context.register_web_api(f"{PLUGIN_NAME}/persona/extract", self.api_persona_extract, ["POST"], "一键 AI 精炼后台角色档案")
        self.context.register_web_api(f"{PLUGIN_NAME}/usage/summary", self.api_usage_summary, ["GET"], "读取 Token 与缓存命中统计")
        self.context.register_web_api(f"{PLUGIN_NAME}/usage/clear", self.api_usage_clear, ["POST"], "清理统计日志")
        self.bg = asyncio.create_task(self._clock(), name="smart-proactive-clock")

    async def terminate(self) -> None:
        self.active = False
        if self.bg is not None:
            self.bg.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.bg
            self.bg = None
        prefix = f"{PLUGIN_NAME}/"
        reg = getattr(self.context, "registered_web_apis", None)
        if isinstance(reg, list):
            reg[:] = [api for api in reg if not (api and str(api[0]).startswith(prefix))]

    # ------------------------------------------------------------------
    # LLM routing, cold-start persona resolution & history adapters
    # ------------------------------------------------------------------
    def _active_provider_ids(self) -> set[str]:
        return {str(p.get("id") or "").strip() for p in self._list_providers_brief() if p.get("id")}

    def _get_admin_ids(self) -> list[str]:
        raw_cfg: Any = None
        get_cfg = getattr(self.context, "get_config", None)
        if callable(get_cfg):
            with suppress(Exception):
                raw_cfg = get_cfg()
        if not isinstance(raw_cfg, Mapping):
            raw_cfg = getattr(self.context, "astrbot_config", None) or getattr(self.context, "_config", None)
        if not isinstance(raw_cfg, Mapping):
            return []
        raw_admins = raw_cfg.get("admins_id")
        if not isinstance(raw_admins, (list, tuple, set)):
            return []
        out: list[str] = []
        seen: set[str] = set()
        for item in raw_admins:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def _pick_single_admin_scope(self, scope: str) -> str:
        admins = self._get_admin_ids()
        if not admins:
            return ""
        parts = str(scope or "").split(":", 2)
        pid = parts[0].strip() if len(parts) == 3 else ""
        uid = parts[2].strip() if len(parts) == 3 else ""
        if pid and uid and uid in admins and is_private_scope(scope):
            return scope
        if not pid:
            enabled_bots = configured_enabled_platforms(self._root_config())
            pid = enabled_bots[0] if enabled_bots else ""
        if not pid:
            return ""
        return f"{pid}:FriendMessage:{admins[0]}"

    def _sweep_all_deleted_providers(self, active_ids: set[str]) -> list[str]:
        """Sweep all 5 provider slots (global + all session overrides) and reset every deleted model to `""`."""
        if not active_ids:
            return []
        provider_keys = (
            "proactive_provider_id",
            "proactive_fallback_provider_id",
            "extract_provider_id",
            "extract_fallback_provider_id",
            "persona_extract_provider_id",
        )
        root_cfg = self._root_config()
        overrides = parse_session_overrides(root_cfg.get("session_overrides"))
        removed_models: list[str] = []
        seen_removed: set[str] = set()
        changed = False
        ov_any_changed = False

        def _mark_removed(pid: str) -> None:
            if pid and pid not in seen_removed:
                seen_removed.add(pid)
                removed_models.append(pid)

        for k in provider_keys:
            val = str(root_cfg.get(k) or "").strip()
            if val and val not in active_ids:
                self.config[k] = ""
                _mark_removed(val)
                changed = True

        for sc in list(overrides.keys()):
            ov = overrides.get(sc)
            if not isinstance(ov, dict):
                continue
            ov_copy = dict(ov)
            sc_changed = False
            for k in provider_keys:
                val = str(ov_copy.get(k) or "").strip()
                if val and val not in active_ids:
                    ov_copy.pop(k, None)
                    _mark_removed(val)
                    sc_changed = True
            if sc_changed:
                ov_any_changed = True
                if ov_copy:
                    overrides[sc] = ov_copy
                else:
                    overrides.pop(sc, None)

        if ov_any_changed:
            self.config["session_overrides"] = json.dumps(overrides, ensure_ascii=False)
            changed = True

        if changed and hasattr(self.config, "save_config"):
            with suppress(Exception):
                self.config.save_config()
        return removed_models

    async def _notify_missing_providers_once(
        self,
        *,
        scope: str,
        missing_pids: list[str],
        fallback_pid: str,
        purpose: str,
    ) -> bool:
        """Send one non-context QQ notice to ONE admin summarizing all deleted models reset to default."""
        if not missing_pids:
            return False
        target_scope = self._pick_single_admin_scope(scope)
        if not target_scope:
            return False

        purpose_labels = {
            "proactive_generate": "主动消息生成",
            "commitment_extract": "对话约定提取",
            "persona_extract": "角色档案精炼",
        }
        p_label = purpose_labels.get(purpose, "后台任务")
        fb_label = fallback_pid or "当前会话默认主聊模型"
        models_str = "、".join(missing_pids)
        notice_text = (
            "【主动消息系统提示】\n"
            f"检测到配置中指定的模型「{models_str}」在 AstrBot 中已不存在，已一次性全部自动切回默认设置（主聊模型：{fb_label}），本次（{p_label}）已无缝继续。\n"
            "之后将默认沿用当前设置，不再重复提醒；如需改用其他指定模型，可随时前往控制台「配置中心 → 模型与维护」重新选择。\n"
            "（此提示不进入对话上下文，不计入未回复）"
        )
        try:
            await self.context.send_message(target_scope, MessageChain([Plain(notice_text)]))
            return True
        except Exception as exc:
            logger.warning("SmartProactive failed to notify admin about missing providers %s: %s", models_str, type(exc).__name__)
            return False

    async def _call_llm(
        self,
        *,
        scope: str,
        purpose: str,
        prompt: str,
        system_prompt: str,
        timeout: int = 60,
        max_tokens: int = 512,
        provider_override: str | None = None,
    ) -> str:
        eff = resolve_scope_config(self._root_config(), scope or None)
        if purpose == "commitment_extract":
            primary = eff.get("extract_provider_id") or eff.get("proactive_provider_id") or ""
            fallback = eff.get("extract_fallback_provider_id") or eff.get("proactive_fallback_provider_id") or ""
        elif purpose == "persona_extract":
            primary = (provider_override or "").strip() or eff.get("persona_extract_provider_id") or eff.get("proactive_provider_id") or ""
            fallback = eff.get("proactive_fallback_provider_id") or ""
        else:
            primary = eff.get("proactive_provider_id") or ""
            fallback = eff.get("proactive_fallback_provider_id") or ""

        active_ids = self._active_provider_ids()
        if active_ids:
            primary_dead = bool(primary and primary not in active_ids)
            fallback_dead = bool(fallback and fallback not in active_ids)
            if primary_dead or fallback_dead:
                removed_models = self._sweep_all_deleted_providers(active_ids)
                if primary_dead and primary not in removed_models:
                    removed_models.insert(0, primary)
                if fallback_dead and fallback not in removed_models:
                    removed_models.append(fallback)

                chat_pid = ""
                if scope and hasattr(self.context, "get_current_chat_provider_id"):
                    with suppress(Exception):
                        chat_pid = str(await self.context.get_current_chat_provider_id(scope) or "")

                if primary_dead:
                    primary = chat_pid
                if fallback_dead:
                    fallback = ""

                logger.warning(
                    "SmartProactive swept deleted providers %s; reset to default (chat=%r)",
                    removed_models,
                    chat_pid,
                )
                await self._notify_missing_providers_once(
                    scope=scope,
                    missing_pids=removed_models,
                    fallback_pid=primary or chat_pid,
                    purpose=purpose,
                )

        if not primary and scope and hasattr(self.context, "get_current_chat_provider_id"):
            with suppress(Exception):
                primary = str(await self.context.get_current_chat_provider_id(scope) or "")

        retries = int(eff.get("auto_retries", 1))
        attempts = [primary]
        if retries > 0:
            target_fb = fallback if (fallback and fallback != primary) else primary
            attempts.extend([target_fb] * retries)

        last_err: Exception | None = None
        for idx, pid in enumerate(attempts):
            t0 = time.monotonic()
            is_fb = idx > 0
            try:
                resp = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=pid,
                        prompt=prompt,
                        system_prompt=system_prompt,
                        max_tokens=max_tokens,
                    ),
                    timeout=max(5, int(timeout)),
                )
                ms = int(round((time.monotonic() - t0) * 1000))
                text = (getattr(resp, "completion_text", "") or "").strip() if resp else ""
                u = extract_llm_usage(resp)
                self.usage.record(
                    purpose=purpose,
                    provider_id=str(pid or ""),
                    model_name=u["model_name"],
                    scope=str(scope or ""),
                    is_fallback=is_fb,
                    status="ok" if text else "empty",
                    input_other=u["input_other"],
                    input_cached=u["input_cached"],
                    output_tokens=u["output"],
                    usage_reported=u["usage_reported"],
                    latency_ms=ms,
                    error_type="" if text else "EmptyCompletion",
                )
                if text:
                    return getattr(resp, "completion_text", "") or ""
                last_err = ValueError("empty completion")
            except Exception as exc:
                ms = int(round((time.monotonic() - t0) * 1000))
                err_name = type(exc).__name__
                self.usage.record(
                    purpose=purpose,
                    provider_id=str(pid or ""),
                    scope=str(scope or ""),
                    is_fallback=is_fb,
                    status="timeout" if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) else "error",
                    latency_ms=ms,
                    error_type=err_name,
                )
                last_err = exc
                logger.warning("SmartProactive %s attempt %d/%d failed: %s", purpose, idx + 1, len(attempts), err_name)

        if last_err is not None and not isinstance(last_err, ValueError):
            raise last_err
        return ""

    async def _deliver(
        self,
        scope: str,
        bubbles: list[str],
        *,
        cfg: dict[str, Any],
        track: str = "routine",
        commitment: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await deliver_proactive_messages(
            self.context,
            scope,
            bubbles,
            cfg=cfg,
            last_user_mono_map=self._last_user_msg_monotonic,
            own_module_path=__name__,
            can_continue=lambda _idx: self.active and is_scope_enabled(self._root_config(), scope),
        )

    async def _read_history(self, scope: str, limit: int) -> list[dict[str, Any]]:
        return await read_astrbot_history(self.context, scope, limit=limit)

    async def _write_history(self, scope: str, text: str, *, track: str = "routine", local_time: str = "") -> bool:
        return await write_proactive_history(self.context, scope, text, track=track, local_time=local_time)

    # ------------------------------------------------------------------
    # Persona read / cold-start fallback / fingerprint change detection
    # ------------------------------------------------------------------
    async def _read_persona_by_id(self, persona_id: str) -> dict[str, str] | None:
        pm = getattr(self.context, "persona_manager", None)
        if pm is None or not persona_id:
            return None
        pid = str(persona_id).strip()
        get_v3 = getattr(pm, "get_persona_v3_by_id", None)
        if callable(get_v3):
            with suppress(Exception):
                p = get_v3(pid)
                if isinstance(p, dict) and str(p.get("prompt") or "").strip():
                    name = str(p.get("name") or pid)
                    return {"id": name, "name": name, "prompt": str(p.get("prompt") or "")}
        get_one = getattr(pm, "get_persona", None)
        if callable(get_one):
            with suppress(Exception):
                p = await get_one(pid)
                if p is not None and str(getattr(p, "system_prompt", "") or "").strip():
                    name = str(getattr(p, "persona_id", "") or pid)
                    return {"id": name, "name": name, "prompt": str(getattr(p, "system_prompt", "") or "")}
        return None

    async def _resolve_session_persona(self, scope: str) -> dict[str, str] | None:
        pm = getattr(self.context, "persona_manager", None)
        if pm is None:
            return None
        platform_name = scope.split(":", 1)[0] if scope and ":" in scope else ""
        resolve_fn = getattr(pm, "resolve_selected_persona", None)
        if callable(resolve_fn):
            try:
                params: Mapping[str, Any] = {}
                with suppress(TypeError, ValueError):
                    params = inspect.signature(resolve_fn).parameters
                if "conversation_persona_id" in params:
                    # AstrBot <= 4.29.x signature (accepts conversation_persona_id, returns 4-tuple)
                    conv_persona_id = None
                    cm = getattr(self.context, "conversation_manager", None)
                    if cm is not None and scope:
                        with suppress(Exception):
                            cid = await cm.get_curr_conversation_id(scope)
                            if cid:
                                conv = await cm.get_conversation(scope, cid, create_if_not_exists=False)
                                if conv is not None:
                                    conv_persona_id = getattr(conv, "persona_id", None)
                    res = await resolve_fn(
                        umo=scope or "",
                        conversation_persona_id=conv_persona_id,
                        platform_name=platform_name,
                    )
                else:
                    # AstrBot >= 4.30.0 signature (keyword-only umo & platform_name, returns 3-tuple)
                    res = await resolve_fn(
                        umo=scope or "",
                        platform_name=platform_name,
                    )
                selected_pid = res[0] if isinstance(res, tuple) and len(res) >= 1 else None
                persona = res[1] if isinstance(res, tuple) and len(res) >= 2 else None
                if selected_pid == "[%None]":
                    # Respect explicit "no persona" setting; never override with default persona.
                    return None
                if isinstance(persona, dict) and str(persona.get("prompt") or "").strip():
                    name = str(persona.get("name") or selected_pid or "")
                    return {"id": name, "name": name, "prompt": str(persona.get("prompt") or "")}
                if selected_pid:
                    resolved = await self._read_persona_by_id(selected_pid)
                    if resolved:
                        return resolved
            except Exception as exc:
                logger.debug("SmartProactive resolve_selected_persona(%s) failed: %s", scope, type(exc).__name__)
        get_def = getattr(pm, "get_default_persona_v3", None)
        if callable(get_def):
            with suppress(Exception):
                p = await get_def(scope or None)
                if isinstance(p, dict) and str(p.get("prompt") or "").strip():
                    name = str(p.get("name") or "")
                    return {"id": name, "name": name, "prompt": str(p.get("prompt") or "")}
        return None

    async def _list_astrbot_personas(self) -> list[dict[str, Any]]:
        pm = getattr(self.context, "persona_manager", None)
        if pm is None:
            return []
        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        get_all = getattr(pm, "get_all_personas", None)
        if callable(get_all):
            with suppress(Exception):
                for p in (await get_all()) or []:
                    pid = str(getattr(p, "persona_id", "") or "").strip()
                    prompt = str(getattr(p, "system_prompt", "") or "")
                    if pid and pid not in seen:
                        seen.add(pid)
                        items.append({"id": pid, "name": pid, "chars": len(prompt.strip())})
        for p in getattr(pm, "personas_v3", None) or []:
            if not isinstance(p, dict):
                continue
            pid = str(p.get("name") or "").strip()
            prompt = str(p.get("prompt") or "")
            if pid and pid not in seen:
                seen.add(pid)
                items.append({"id": pid, "name": pid, "chars": len(prompt.strip())})
        return items

    async def _resolve_cold_start_role_prompt(self, scope: str, cfg: dict[str, Any]) -> str:
        """Cold-start fallback: pass through active AstrBot persona when no distilled profile is set."""
        if not cfg.get("role_profile_enabled", True):
            return ""
        src = await self._resolve_session_persona(scope)
        if src and src.get("prompt"):
            return src["prompt"][:15000]
        return ""

    # ------------------------------------------------------------------
    # AstrBot event hooks & admin commands
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_incoming_message(self, event: AstrMessageEvent) -> None:
        if event.get_extra(SYNTHETIC_EXTRA_KEY) or event.get_group_id():
            return
        scope = str(getattr(event, "unified_msg_origin", "") or "")
        if not is_private_scope(scope):
            return
        if not _is_real_user_private_message(event):
            return

        text = (event.get_message_str() or "").strip()
        root_cfg = self._root_config()
        prefix = _normalize_prefix(root_cfg.get("command_prefix", ""))
        matched = _match_event_command(event, prefix)
        if matched is not None:
            await self._handle_command(event, scope, matched[0], matched[1])
            return

        if not is_scope_enabled(root_cfg, scope):
            return

        # Any inbound user message (including pure images/stickers/voice) resets interrupt & unanswered count.
        self._last_user_msg_monotonic[scope] = time.monotonic()
        sender_name = ""
        if hasattr(event, "get_sender_name") and callable(event.get_sender_name):
            with suppress(Exception):
                sender_name = str(event.get_sender_name() or "").strip()
        self.scheduler.on_user_message(
            scope,
            text,
            is_non_text=not bool(text),
            sender_name=sender_name,
        )

    async def _handle_command(self, event: AstrMessageEvent, scope: str, cmd: str, arg: str) -> None:
        if cmd in ("主动发送", "主动开关") and not _is_admin_event(event):
            await event.send(MessageChain([Plain("仅管理员可执行该主动消息控制指令。")]))
            event.stop_event()
            return

        if cmd == "主动状态":
            ov = self.scheduler.overview(scope)
            lines = [
                f"【主动消息状态】{ov['status_text']}",
                f"今日日常已发：{ov['today_routine_sent']}/{ov['daily_max']} | 连续未回：{ov['unanswered_count']}/{ov['max_unanswered']}",
                f"下次日常窗口：{ov['next_routine_str']} | 待履约约定：{len(ov['pending_commitments'])} 条",
            ]
            await event.send(MessageChain([Plain("\n".join(lines))]))
            event.stop_event()
            return

        if cmd == "约定列表":
            items = self.commitments.list_commitments(scope, include_closed=False, limit=10)
            if not items:
                await event.send(MessageChain([Plain("当前暂无待履约的对话约定。")]))
            else:
                lines = ["【待履约约定队列】"]
                for item in items:
                    moon = " 🌙免打扰时段仍会提醒" if item["bypass_quiet_hours"] else ""
                    lines.append(f"#{item['id']} [{item['due_str']}] {item['summary']}{moon}")
                await event.send(MessageChain([Plain("\n".join(lines))]))
            event.stop_event()
            return

        if cmd == "主动开关":
            root_cfg = self._root_config()
            overrides = parse_session_overrides(root_cfg.get("session_overrides"))
            cur_on = is_scope_enabled(root_cfg, scope)
            target_on = not cur_on
            if arg in ("开", "开启", "on", "1", "true"):
                target_on = True
            elif arg in ("关", "关闭", "off", "0", "false"):
                target_on = False

            allow = list(configured_private_scopes(root_cfg))
            enabled_bots = list(configured_enabled_platforms(root_cfg))
            ov_entry = dict(overrides.get(scope, {}))
            if target_on:
                if scope not in allow:
                    allow.append(scope)
                pid = scope_platform_id(scope)
                if pid and pid not in enabled_bots:
                    enabled_bots.append(pid)
                ov_entry.pop("enabled", None)
            else:
                ov_entry["enabled"] = False
            self.config["private_allowlist"] = allow
            self.config["enabled_platforms"] = enabled_bots
            if ov_entry:
                overrides[scope] = ov_entry
            else:
                overrides.pop(scope, None)
            self.config["session_overrides"] = json.dumps(overrides, ensure_ascii=False)
            if hasattr(self.config, "save_config"):
                self.config.save_config()
            await event.send(MessageChain([Plain(f"当前会话主动消息已{'开启' if target_on else '暂停'}。")]))
            event.stop_event()
            return

        if cmd == "主动发送":
            res = await self.scheduler.trigger_once(scope, dry_run=False)
            if res.get("ok"):
                await event.send(MessageChain([Plain("已手动触发并发送一条主动消息。")]))
            else:
                await event.send(MessageChain([Plain(f"未能触发主动消息：{res.get('message') or res.get('reason') or res.get('status')}")]))
            event.stop_event()

    @filter.on_llm_request(priority=-1000)
    async def on_llm_request(self, event: AstrMessageEvent, req: Any) -> None:
        if event.get_extra(SYNTHETIC_EXTRA_KEY):
            return
        scope = str(getattr(event, "unified_msg_origin", "") or "")
        is_group = bool(event.get_group_id())
        if should_suppress_future_task(self._root_config(), scope, is_group=is_group):
            suppress_future_task_locally(req, ToolSet, True)

    @filter.after_message_sent()
    async def on_after_message_sent(self, event: AstrMessageEvent) -> None:
        if event.get_extra(SYNTHETIC_EXTRA_KEY) or event.get_group_id() or event.is_stopped():
            return
        scope = str(getattr(event, "unified_msg_origin", "") or "")
        if not is_scope_enabled(self._root_config(), scope):
            return
        result = event.get_result()
        if result is None or not result.is_llm_result():
            return
        text = "".join(p.text for p in getattr(result, "chain", ()) if isinstance(p, Plain)).strip()
        if text:
            self.scheduler.on_assistant_message(scope, text, is_proactive=False)

    # ------------------------------------------------------------------
    # Background 30s tick loop
    # ------------------------------------------------------------------
    async def _clock(self) -> None:
        while self.active:
            try:
                await self._tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("SmartProactive clock tick error: %s", type(exc).__name__)
            await asyncio.sleep(30)

    async def _tick_once(self) -> None:
        root_cfg = self._root_config()
        if not configured_enabled_platforms(root_cfg):
            return
        now_ts = time.time()
        scopes = configured_private_scopes(root_cfg)
        for scope in scopes:
            if not is_scope_enabled(root_cfg, scope):
                continue
            if not is_platform_running(self.context, scope):
                continue
            eff = resolve_scope_config(root_cfg, scope)
            if eff.get("commitment_enabled", True):
                delta = self.commitments.has_pending_delta(scope, now=now_ts)
                if delta.get("ready_for_sync"):
                    await self.commitments.sync_scope(scope, now=now_ts, force=False)
            await self.scheduler.try_proactive(scope, now=now_ts)

        if now_ts - self._last_maintenance_ts >= 6 * 3600.0:
            self._last_maintenance_ts = now_ts
            msg_days = int(root_cfg.get("message_retention_days", 30) or 30)
            use_days = int(root_cfg.get("usage_retention_days", 30) or 30)
            self.storage.purge_expired(message_retention_days=msg_days, usage_retention_days=use_days, now=now_ts)

    # ------------------------------------------------------------------
    # Dashboard Web API handlers (zero extra port, bridge-sdk.js)
    # ------------------------------------------------------------------
    def _list_providers_brief(self) -> list[dict[str, str]]:
        pm = getattr(self.context, "provider_manager", None)
        if pm is None:
            return []
        seen: set[str] = set()
        out: list[dict[str, str]] = []
        for p in getattr(pm, "provider_insts", None) or []:
            with suppress(Exception):
                meta = p.meta() if hasattr(p, "meta") and callable(p.meta) else None
                pid = str(getattr(meta, "id", "") or "").strip()
                if pid and pid not in seen:
                    seen.add(pid)
                    out.append({"id": pid, "label": pid})
        return out

    async def _collect_platforms(self, root_cfg: dict[str, Any]) -> list[dict[str, Any]]:
        allow = configured_private_scopes(root_cfg)
        with self.storage.connect() as db:
            local_rows = db.execute("SELECT DISTINCT scope FROM proactive_state UNION SELECT DISTINCT scope FROM chat_messages").fetchall()
        local_scopes = [str(r[0]) for r in local_rows if r and r[0]]
        sessions = await discover_known_sessions(self.context, extra_scopes=local_scopes, allowlist=allow)
        return list_platform_entries(self.context, root_cfg, extra_scopes=[s["scope"] for s in sessions])

    async def api_settings_get(self) -> dict[str, Any]:
        root_cfg = self._root_config()
        return {
            "status": "ok",
            "data": {
                "plugin": {"name": PLUGIN_NAME, "version": PLUGIN_VERSION},
                "schema": self.schema,
                "defaults": schema_defaults(),
                "config": root_cfg,
                "providers": self._list_providers_brief(),
                "platforms": await self._collect_platforms(root_cfg),
                "scopes": configured_private_scopes(root_cfg),
            },
        }

    async def api_settings_save(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            return {"status": "error", "message": "无效的 JSON 请求体"}
        try:
            normalized = _validate_and_normalize_settings(body, self.schema)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        for k, v in normalized.items():
            self.config[k] = v
        if hasattr(self.config, "save_config"):
            self.config.save_config()
        updated_cfg = self._root_config()
        return {
            "status": "ok",
            "data": {
                "config": updated_cfg,
                "platforms": await self._collect_platforms(updated_cfg),
            },
        }

    async def api_sessions_list(self) -> dict[str, Any]:
        root_cfg = self._root_config()
        allow = configured_private_scopes(root_cfg)
        with self.storage.connect() as db:
            local_rows = db.execute("SELECT DISTINCT scope FROM proactive_state UNION SELECT DISTINCT scope FROM chat_messages").fetchall()
        local_scopes = [str(r[0]) for r in local_rows if r and r[0]]
        sessions = await discover_known_sessions(self.context, extra_scopes=local_scopes, allowlist=allow)
        platforms = list_platform_entries(self.context, root_cfg, extra_scopes=[s["scope"] for s in sessions])
        return {"status": "ok", "data": {"sessions": sessions, "allowlist": allow, "platforms": platforms}}

    async def api_radar(self) -> dict[str, Any]:
        root_cfg = self._root_config()
        scopes = configured_private_scopes(root_cfg)
        query = getattr(request, "query", {}) or {}
        selected = str(query.get("scope") or "").strip()
        page = max(1, int(query.get("page") or 1))
        page_size = max(1, min(30, int(query.get("page_size") or 10)))

        cards = [self.scheduler.overview(sc, page=1, page_size=5) for sc in scopes]
        if not selected and len(scopes) == 1:
            selected = scopes[0]
        detail = self.scheduler.overview(selected, page=page, page_size=page_size) if selected else None
        return {"status": "ok", "data": {"scopes": scopes, "scope": selected, "cards": cards, "overview": detail}}

    async def api_proactive_trigger(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return {"status": "error", "message": "无效的请求体"}
        scopes = configured_private_scopes(self._root_config())
        selected = str(body.get("scope") or "").strip() or (scopes[0] if len(scopes) == 1 else "")
        if not selected or not is_private_scope(selected):
            return {"status": "error", "message": "请选择有效的私聊会话 UMO"}
        dry_run = body.get("dry_run") is True
        cid = body.get("commitment_id")
        res = await self.scheduler.trigger_once(selected, dry_run=dry_run, commitment_id=cid)
        ov = self.scheduler.overview(selected)
        payload = {**res, "scope": selected, "overview": ov}
        if not res.get("ok"):
            return {"status": "error", "message": res.get("message") or res.get("reason") or "触发未成功", "data": payload}
        return {"status": "ok", "data": payload}

    async def api_commitments_list(self) -> dict[str, Any]:
        query = getattr(request, "query", {}) or {}
        scopes = configured_private_scopes(self._root_config())
        selected = str(query.get("scope") or "").strip() or (scopes[0] if len(scopes) == 1 else "")
        if not selected:
            return {"status": "ok", "data": {"scopes": scopes, "scope": "", "commitments": [], "cursor": None}}
        items = self.commitments.list_commitments(selected, include_closed=True, limit=50)
        return {
            "status": "ok",
            "data": {
                "scopes": scopes,
                "scope": selected,
                "commitments": items,
                "cursor": self.commitments.get_cursor(selected),
            },
        }

    async def api_commitments_manage(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return {"status": "error", "message": "无效的请求体"}
        scopes = configured_private_scopes(self._root_config())
        selected = str(body.get("scope") or "").strip() or (scopes[0] if len(scopes) == 1 else "")
        if not selected or not is_private_scope(selected):
            return {"status": "error", "message": "请选择有效的私聊会话 UMO"}

        action = str(body.get("action") or "update").strip().lower()
        if action in ("create", "add"):
            created = self.commitments.add_manual_commitment(
                selected,
                str(body.get("summary") or "").strip(),
                due_iso=str(body.get("due_iso") or "").strip(),
                due_minutes=body.get("due_minutes"),
                context=str(body.get("context") or "").strip(),
                kind=str(body.get("kind") or "callback").strip(),
                bypass_quiet_hours=bool(body.get("bypass_quiet_hours")),
                time_precision=str(body.get("time_precision") or "exact"),
            )
            if created is None:
                return {"status": "error", "message": "约定内容或时间格式无效"}
            return {"status": "ok", "data": {"commitment": created, "overview": self.scheduler.overview(selected)}}

        cid = body.get("id")
        if cid is None:
            return {"status": "error", "message": "缺少约定 ID"}
        cid_int = int(cid)

        if action == "toggle_bypass":
            items = self.commitments.list_commitments(selected, include_closed=True, limit=50)
            cur = next((x for x in items if x["id"] == cid_int), None)
            if cur is None:
                return {"status": "error", "message": "未找到该约定"}
            next_val = not cur["bypass_quiet_hours"] if body.get("bypass_quiet_hours") is None else bool(body.get("bypass_quiet_hours"))
            ok = self.commitments.update_commitment(selected, cid_int, bypass_quiet_hours=next_val, reason="控制台切换免打扰穿透")
        elif action == "cancel":
            ok = self.commitments.update_commitment(selected, cid_int, status="cancelled", reason="控制台手动取消")
        elif action == "complete":
            ok = self.commitments.update_commitment(selected, cid_int, status="fulfilled", reason="控制台手动标记已完成")
        elif action == "postpone":
            ok = self.commitments.update_commitment(
                selected, cid_int, postpone_minutes=body.get("minutes") or 30, reason="控制台顺延"
            )
        else:
            ok = self.commitments.update_commitment(
                selected,
                cid_int,
                summary=body.get("summary"),
                due_iso=body.get("due_iso"),
                status=body.get("status"),
                bypass_quiet_hours=body.get("bypass_quiet_hours"),
                time_precision=body.get("time_precision"),
                reason="控制台手动编辑",
            )
        if not ok:
            return {"status": "error", "message": "未找到该约定或更新失败"}
        return {"status": "ok", "data": {"overview": self.scheduler.overview(selected)}}

    async def api_commitments_sync(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        scopes = configured_private_scopes(self._root_config())
        selected = str((body or {}).get("scope") or "").strip() or (scopes[0] if len(scopes) == 1 else "")
        if not selected:
            return {"status": "error", "message": "请选择有效会话"}
        try:
            res = await self.commitments.sync_scope(selected, force=True)
        except Exception as exc:
            return {"status": "error", "message": f"约定扫描失败：{friendly_llm_error(exc)}"}
        return {"status": "ok" if res.get("ok") else "error", "message": res.get("summary", ""), "data": res}

    async def api_personas_list(self) -> dict[str, Any]:
        query = getattr(request, "query", {}) or {}
        scopes = configured_private_scopes(self._root_config())
        selected = str(query.get("scope") or "").strip() or (scopes[0] if scopes else "")
        eff = resolve_scope_config(self._root_config(), selected or None)
        current = await self._resolve_session_persona(selected) if selected else None
        personas = await self._list_astrbot_personas()
        saved_hash = str(eff.get("role_profile_source_hash") or "").strip()
        cur_hash = text_hash(current["prompt"]) if current and current.get("prompt") else ""
        changed = bool(saved_hash and cur_hash and saved_hash != cur_hash and eff.get("role_profile"))
        return {
            "status": "ok",
            "data": {
                "scopes": scopes,
                "scope": selected,
                "current": {
                    "id": current["id"],
                    "name": current["name"],
                    "chars": len(current["prompt"].strip()),
                    "hash": cur_hash,
                }
                if current
                else None,
                "personas": personas,
                "persona_changed": changed,
            },
        }

    async def api_persona_raw(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        scopes = configured_private_scopes(self._root_config())
        selected = str(body.get("scope") or "").strip() or (scopes[0] if scopes else "")
        persona_id = str(body.get("persona_id") or "").strip()
        source = await (self._read_persona_by_id(persona_id) if persona_id else self._resolve_session_persona(selected))
        if not source or not source.get("prompt", "").strip():
            return {"status": "error", "message": "未读取到可用的 AstrBot 人格，请确认会话已绑定人格或在下拉框中手动选择"}
        raw_prompt = source["prompt"].strip()
        return {
            "status": "ok",
            "data": {
                "scope": selected,
                "source_persona_id": source["id"],
                "source_persona_name": source["name"],
                "source_hash": text_hash(raw_prompt),
                "profile": raw_prompt,
                "chars": len(raw_prompt),
                "warnings": inspect_raw_persona_warnings(raw_prompt),
            },
        }

    async def api_persona_extract(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        scopes = configured_private_scopes(self._root_config())
        selected = str(body.get("scope") or "").strip() or (scopes[0] if scopes else "")
        persona_id = str(body.get("persona_id") or "").strip()
        source = await (self._read_persona_by_id(persona_id) if persona_id else self._resolve_session_persona(selected))
        if not source or not source.get("prompt", "").strip():
            return {"status": "error", "message": "未读取到可用的 AstrBot 人格内容"}

        eff = resolve_scope_config(self._root_config(), selected or None)
        try:
            target_chars = max(200, min(4000, int(body.get("target_chars") or eff.get("persona_extract_target_chars", 500))))
        except (TypeError, ValueError):
            target_chars = 500
        raw_prompt = source["prompt"].strip()
        extract_prompt = build_persona_extract_prompt(
            persona_name=source["name"],
            raw_prompt=raw_prompt,
            target_chars=target_chars,
        )
        t0 = time.monotonic()
        try:
            profile = await self._call_llm(
                scope=selected,
                purpose="persona_extract",
                prompt=extract_prompt,
                system_prompt=PERSONA_EXTRACT_SYSTEM_PROMPT,
                timeout=120 if target_chars >= 1500 else 90,
                max_tokens=min(8192, max(1536, int(target_chars * 2.8))),
                provider_override=str(body.get("provider_id") or "").strip() or None,
            )
        except Exception as exc:
            return {"status": "error", "message": f"精炼人设失败：{friendly_llm_error(exc)}"}

        cleaned = clean_message_text(profile)
        if not cleaned:
            return {"status": "error", "message": "精炼模型返回为空，请检查模型配置是否可用"}
        return {
            "status": "ok",
            "data": {
                "scope": selected,
                "source_persona_id": source["id"],
                "source_persona_name": source["name"],
                "source_hash": text_hash(raw_prompt),
                "source_chars": len(raw_prompt),
                "target_chars": target_chars,
                "profile": cleaned,
                "chars": len(cleaned),
                "duration_ms": int(round((time.monotonic() - t0) * 1000)),
            },
        }

    async def api_usage_summary(self) -> dict[str, Any]:
        query = getattr(request, "query", {}) or {}
        try:
            days = max(0, min(365, int(query.get("days") or 7)))
        except (TypeError, ValueError):
            days = 7
        scope = str(query.get("scope") or "").strip()
        return {"status": "ok", "data": self.usage.summary(days=days, scope=scope)}

    async def api_usage_clear(self) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        days = int((body or {}).get("days_older_than") or 0)
        deleted = self.usage.clear(days_older_than=days)
        return {"status": "ok", "data": {"deleted": deleted}}
