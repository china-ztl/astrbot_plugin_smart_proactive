"""Configuration defaults, session overrides, timezone/quiet-hours helpers, and safety gates."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone, tzinfo
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PLUGIN_NAME = "astrbot_plugin_smart_proactive"
PLUGIN_VERSION = "v0.1.1"
ASTRBOT_FUTURE_TASK_TOOL = "future_task"

DELIVERY_MODES = ("plain", "decorating_hooks", "builtin_tts")
TYPING_DELAY_MODES = ("log", "fixed", "off")

OVERRIDABLE_KEYS = frozenset({
    "enabled",
    "idle_minutes",
    "cooldown_min_minutes",
    "cooldown_max_minutes",
    "daily_max",
    "max_unanswered",
    "quiet_hours",
    "dedup_days",
    "night_sleep_mute_enabled",
    "night_sleep_start_hour",
    "night_sleep_grace_minutes",
    "night_sleep_grace_max_msgs",
    "commitment_enabled",
    "commitment_sync_debounce_seconds",
    "commitment_sync_max_wait_seconds",
    "commitment_hold_hours",
    "commitment_max_horizon_hours",
    "commitment_forbid_quiet_hours",
    "suppress_future_task",
    "role_profile_enabled",
    "role_profile",
    "role_profile_source_id",
    "role_profile_source_hash",
    "persona_extract_target_chars",
    "persona_extract_provider_id",
    "style_prompt",
    "delivery_mode",
    "tts_always_send_text",
    "write_history",
    "history_turns",
    "segmentation_enabled",
    "segment_max_bubbles",
    "typing_delay_mode",
    "typing_delay_min",
    "typing_delay_max",
    "interrupt_on_user_msg",
    "proactive_provider_id",
    "proactive_fallback_provider_id",
    "extract_provider_id",
    "extract_fallback_provider_id",
    "llm_timeout_seconds",
    "auto_retries",
})

_SCHEMA_PATH = Path(__file__).resolve().parent / "_conf_schema.json"
_NOISE_RULE_RE = re.compile(
    r"(?:<\s*(?:tool|function|thought|thinking|memory|system)\b|```(?:json|xml)|tool_call|function_call|防越狱|严禁调用|工具调用规则|输出\s*JSON\s*格式)",
    re.I,
)
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_STOPPED_STATUSES = frozenset({"stopped", "error", "terminated"})
_UTC = timezone.utc
_SHANGHAI_FALLBACK = timezone(timedelta(hours=8), name="Asia/Shanghai")


def load_schema(schema_path: Path | None = None) -> dict[str, Any]:
    """Load _conf_schema.json as a dict."""
    path = schema_path or _SCHEMA_PATH
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def schema_defaults(schema_path: Path | None = None) -> dict[str, Any]:
    """Extract default values for all top-level config items from _conf_schema.json."""
    schema = load_schema(schema_path)
    defaults: dict[str, Any] = {}
    for key, spec in schema.items():
        if isinstance(spec, Mapping) and "default" in spec:
            val = spec["default"]
            defaults[key] = list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val)
    return defaults


def parse_scope(scope: Any) -> tuple[str, str, str] | None:
    """Validate and split a canonical UMO string `platform_id:MessageType:session_id`."""
    if not isinstance(scope, str) or not scope or scope != scope.strip() or "\0" in scope:
        return None
    parts = scope.split(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[2]:
        return None
    if parts[1] not in ("FriendMessage", "GroupMessage", "OtherMessage"):
        return None
    return parts[0], parts[1], parts[2]


def scope_platform_id(scope: Any) -> str:
    parts = parse_scope(scope)
    return parts[0] if parts is not None else ""


def is_private_scope(scope: Any) -> bool:
    parts = parse_scope(scope)
    return parts is not None and parts[1] == "FriendMessage"


def is_group_scope(scope: Any) -> bool:
    parts = parse_scope(scope)
    return parts is not None and parts[1] == "GroupMessage"


def parse_session_overrides(raw: Any) -> dict[str, dict[str, Any]]:
    """Parse `session_overrides` from JSON text or mapping, returning clean dict."""
    data: Any = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            data = json.loads(stripped)
        except (TypeError, ValueError):
            return {}
    if not isinstance(data, Mapping):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for scope_key, override_val in data.items():
        if parse_scope(scope_key) is None or not isinstance(override_val, Mapping):
            continue
        item = {k: v for k, v in override_val.items() if k in OVERRIDABLE_KEYS}
        if item:
            cleaned[scope_key] = item
    return cleaned


def _clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(float(val)) if isinstance(val, str) else int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    return default


def resolve_scope_config(root_config: Mapping[str, Any] | None, scope: str | None = None) -> dict[str, Any]:
    """Merge schema defaults -> root_config -> per-scope overrides with validation/clamping."""
    cfg = schema_defaults()
    if isinstance(root_config, Mapping):
        for key, val in root_config.items():
            if key in cfg or key == "session_overrides":
                cfg[key] = list(val) if isinstance(val, list) else (dict(val) if isinstance(val, dict) else val)

    overrides_map = parse_session_overrides(cfg.get("session_overrides"))
    cfg["session_overrides"] = overrides_map
    if scope and scope in overrides_map:
        for key, val in overrides_map[scope].items():
            if key in OVERRIDABLE_KEYS:
                cfg[key] = val

    cfg["timezone"] = str(cfg.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"
    cfg["enabled_platforms"] = configured_enabled_platforms(cfg)
    cfg["private_allowlist"] = configured_private_scopes(cfg)

    cfg["idle_minutes"] = _clamp_int(cfg.get("idle_minutes"), 0, 10080, 45)
    cfg["cooldown_min_minutes"] = _clamp_int(cfg.get("cooldown_min_minutes"), 1, 43200, 180)
    raw_cmax = _clamp_int(cfg.get("cooldown_max_minutes"), 0, 43200, 300)
    cfg["cooldown_max_minutes"] = cfg["cooldown_min_minutes"] if raw_cmax <= cfg["cooldown_min_minutes"] else raw_cmax
    cfg["daily_max"] = _clamp_int(cfg.get("daily_max"), 1, 24, 4)
    cfg["max_unanswered"] = _clamp_int(cfg.get("max_unanswered"), 1, 10, 3)
    cfg["dedup_days"] = _clamp_int(cfg.get("dedup_days"), 0, 365, 30)

    cfg["night_sleep_mute_enabled"] = _as_bool(cfg.get("night_sleep_mute_enabled"), True)
    cfg["night_sleep_start_hour"] = _clamp_int(cfg.get("night_sleep_start_hour"), 18, 23, 20)
    cfg["night_sleep_grace_minutes"] = _clamp_int(cfg.get("night_sleep_grace_minutes"), 0, 60, 10)
    cfg["night_sleep_grace_max_msgs"] = _clamp_int(cfg.get("night_sleep_grace_max_msgs"), 0, 10, 3)

    cfg["commitment_enabled"] = _as_bool(cfg.get("commitment_enabled"), True)
    cfg["commitment_sync_debounce_seconds"] = _clamp_int(cfg.get("commitment_sync_debounce_seconds"), 10, 1800, 90)
    raw_max_wait = _clamp_int(cfg.get("commitment_sync_max_wait_seconds"), 30, 3600, 300)
    cfg["commitment_sync_max_wait_seconds"] = max(cfg["commitment_sync_debounce_seconds"], raw_max_wait)
    cfg["commitment_hold_hours"] = _clamp_int(cfg.get("commitment_hold_hours"), 0, 72, 3)
    cfg["commitment_max_horizon_hours"] = _clamp_int(cfg.get("commitment_max_horizon_hours"), 1, 720, 48)
    cfg["commitment_forbid_quiet_hours"] = _as_bool(cfg.get("commitment_forbid_quiet_hours"), False)
    cfg["suppress_future_task"] = _as_bool(cfg.get("suppress_future_task"), True)

    cfg["role_profile_enabled"] = _as_bool(cfg.get("role_profile_enabled"), True)
    cfg["role_profile"] = str(cfg.get("role_profile") or "")
    cfg["role_profile_source_id"] = str(cfg.get("role_profile_source_id") or "").strip()
    cfg["role_profile_source_hash"] = str(cfg.get("role_profile_source_hash") or "").strip()
    cfg["persona_extract_target_chars"] = _clamp_int(cfg.get("persona_extract_target_chars"), 200, 4000, 500)
    cfg["persona_extract_provider_id"] = str(cfg.get("persona_extract_provider_id") or "").strip()
    cfg["style_prompt"] = str(cfg.get("style_prompt") or "")

    mode = str(cfg.get("delivery_mode") or "plain").strip()
    cfg["delivery_mode"] = mode if mode in DELIVERY_MODES else "plain"
    cfg["tts_always_send_text"] = _as_bool(cfg.get("tts_always_send_text"), True)
    cfg["write_history"] = _as_bool(cfg.get("write_history"), True)
    cfg["history_turns"] = _clamp_int(cfg.get("history_turns"), 0, 50, 16)
    cfg["segmentation_enabled"] = _as_bool(cfg.get("segmentation_enabled"), True)
    cfg["segment_max_bubbles"] = _clamp_int(cfg.get("segment_max_bubbles"), 1, 6, 4)

    td_mode = str(cfg.get("typing_delay_mode") or "log").strip().lower()
    cfg["typing_delay_mode"] = td_mode if td_mode in TYPING_DELAY_MODES else "log"
    cfg["typing_delay_min"] = _clamp_float(cfg.get("typing_delay_min"), 0.0, 15.0, 1.0)
    raw_td_max = _clamp_float(cfg.get("typing_delay_max"), 0.0, 20.0, 2.8)
    cfg["typing_delay_max"] = max(cfg["typing_delay_min"], raw_td_max)
    cfg["interrupt_on_user_msg"] = _as_bool(cfg.get("interrupt_on_user_msg"), True)

    for pid_key in (
        "proactive_provider_id",
        "proactive_fallback_provider_id",
        "extract_provider_id",
        "extract_fallback_provider_id",
    ):
        cfg[pid_key] = str(cfg.get(pid_key) or "").strip()
    cfg["llm_timeout_seconds"] = _clamp_int(cfg.get("llm_timeout_seconds"), 10, 300, 60)
    cfg["auto_retries"] = _clamp_int(cfg.get("auto_retries"), 0, 3, 1)
    cfg["message_retention_days"] = _clamp_int(cfg.get("message_retention_days"), 1, 365, 30)
    cfg["usage_retention_days"] = _clamp_int(cfg.get("usage_retention_days"), 0, 365, 30)
    cfg["command_prefix"] = str(cfg.get("command_prefix") or "").strip()[:16]
    cfg["group_proactive_placeholder"] = _as_bool(cfg.get("group_proactive_placeholder"), False)
    return cfg


def configured_enabled_platforms(root_config: Mapping[str, Any] | None) -> list[str]:
    """Return deduplicated enabled platform IDs (excluding `webchat`)."""
    if not isinstance(root_config, Mapping):
        return []
    raw = root_config.get("enabled_platforms")
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            pid = item.strip()
            if pid and pid.lower() != "webchat" and pid not in seen:
                seen.add(pid)
                out.append(pid)
    return out


def is_platform_enabled(root_config: Mapping[str, Any] | None, platform_id: str) -> bool:
    """Check whether `platform_id` is explicitly enabled in `enabled_platforms`."""
    pid = str(platform_id or "").strip()
    if not pid or pid.lower() == "webchat":
        return False
    return pid in configured_enabled_platforms(root_config)


def configured_private_scopes(root_config: Mapping[str, Any] | None) -> list[str]:
    """Return deduplicated valid private UMOs in `private_allowlist` (excluding `webchat`)."""
    if not isinstance(root_config, Mapping):
        return []
    raw = root_config.get("private_allowlist")
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            cand = item.strip()
            if (
                cand
                and cand not in seen
                and is_private_scope(cand)
                and scope_platform_id(cand).lower() != "webchat"
            ):
                seen.add(cand)
                out.append(cand)
    return out


def is_scope_enabled(root_config: Mapping[str, Any] | None, scope: str) -> bool:
    """Scope gate: private chat in allowlist, owning bot enabled, and not individually paused."""
    if not isinstance(root_config, Mapping):
        return False
    if not is_private_scope(scope):
        return False
    if not is_platform_enabled(root_config, scope_platform_id(scope)):
        return False
    if scope not in configured_private_scopes(root_config):
        return False
    overrides = parse_session_overrides(root_config.get("session_overrides"))
    if scope in overrides and overrides[scope].get("enabled") is False:
        return False
    return True


def list_platform_entries(
    context: Any,
    root_config: Mapping[str, Any] | None = None,
    extra_scopes: tuple[str, ...] | list[str] = (),
) -> list[dict[str, Any]]:
    """List known bot platform instances (excluding `webchat`) with running & enabled states."""
    ordered_ids: list[str] = []
    seen: set[str] = set()
    adapter_type_map: dict[str, str] = {}

    def _add_pid(raw_pid: Any, adapter_type: Any = "") -> None:
        pid = str(raw_pid or "").strip()
        if not pid or pid.lower() == "webchat":
            return
        if pid not in seen:
            seen.add(pid)
            ordered_ids.append(pid)
        atype = str(adapter_type or "").strip()
        if atype and pid not in adapter_type_map:
            adapter_type_map[pid] = atype

    pm = getattr(context, "platform_manager", None)
    if pm is not None:
        for cfg_item in getattr(pm, "platforms_config", None) or ():
            if isinstance(cfg_item, Mapping):
                _add_pid(cfg_item.get("id"), cfg_item.get("type", ""))
        for inst in getattr(pm, "platform_insts", None) or ():
            try:
                meta = inst.meta() if hasattr(inst, "meta") and callable(inst.meta) else None
                _add_pid(getattr(meta, "id", ""), getattr(meta, "name", ""))
            except Exception:
                continue

    for pid in configured_enabled_platforms(root_config):
        _add_pid(pid)
    for sc in configured_private_scopes(root_config):
        _add_pid(scope_platform_id(sc))
    for sc in extra_scopes:
        _add_pid(scope_platform_id(sc))

    running_ids = running_platform_ids(context)
    enabled_set = set(configured_enabled_platforms(root_config))
    return [
        {
            "id": pid,
            "running": True if running_ids is None else (pid in running_ids),
            "enabled": pid in enabled_set,
            "adapter_type": adapter_type_map.get(pid, ""),
        }
        for pid in ordered_ids
    ]


def running_platform_ids(context: Any) -> set[str] | None:
    """Return active platform IDs, or None when platform_manager is absent (unit test stub)."""
    pm = getattr(context, "platform_manager", None)
    if pm is None:
        return None
    insts = getattr(pm, "platform_insts", None)
    if not isinstance(insts, (list, tuple, set)):
        return None
    running: set[str] = set()
    for platform in insts:
        try:
            status = getattr(platform, "status", None)
            status_val = getattr(status, "value", status)
            if isinstance(status_val, str) and status_val.strip().lower() in _STOPPED_STATUSES:
                continue
            meta = platform.meta() if hasattr(platform, "meta") and callable(platform.meta) else None
            pid = str(getattr(meta, "id", "") or "").strip()
            if pid:
                running.add(pid)
        except Exception:
            continue
    return running


def is_platform_running(context: Any, scope: str) -> bool:
    """Check whether the platform adapter owning `scope` is currently running."""
    pid = scope_platform_id(scope)
    if not pid:
        return False
    running = running_platform_ids(context)
    if running is None:
        return True
    return pid in running


def should_suppress_future_task(
    root_config: Mapping[str, Any] | None,
    scope: str,
    *,
    is_group: bool = False,
) -> bool:
    """Check if AstrBot built-in `future_task` should be stripped for this request."""
    if is_group or is_group_scope(scope) or not is_scope_enabled(root_config, scope):
        return False
    eff = resolve_scope_config(root_config, scope)
    return bool(eff.get("commitment_enabled") and eff.get("suppress_future_task"))


def suppress_future_task_locally(req: Any, toolset_cls: Any, should_suppress: bool) -> bool:
    """Clone `req.func_tool` without `future_task`, never mutating the shared ToolSet in place."""
    if not should_suppress:
        return False
    existing = getattr(req, "func_tool", None)
    if not existing:
        return False
    get_tool = getattr(existing, "get_tool", None)
    tools = getattr(existing, "tools", None)
    has_ft = bool(callable(get_tool) and get_tool(ASTRBOT_FUTURE_TASK_TOOL))
    if not has_ft and isinstance(tools, (list, tuple)):
        has_ft = any(getattr(t, "name", "") == ASTRBOT_FUTURE_TASK_TOOL for t in tools)
    if not has_ft or not isinstance(tools, (list, tuple)):
        return False
    req.func_tool = toolset_cls([t for t in tools if getattr(t, "name", "") != ASTRBOT_FUTURE_TASK_TOOL])
    return True


def resolve_zone(tz_name: str | None) -> tzinfo:
    """Resolve IANA timezone with safe fallback to Asia/Shanghai or UTC+8."""
    name = str(tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        try:
            return ZoneInfo("Asia/Shanghai")
        except ZoneInfoNotFoundError:
            return _SHANGHAI_FALLBACK if name == "Asia/Shanghai" else _UTC


def _parse_hhmm_minutes(raw: Any) -> int | None:
    m = _HHMM_RE.fullmatch(str(raw or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def parse_quiet_hours(raw: Any) -> tuple[int, int] | None:
    """Parse `"HH:MM-HH:MM"` or `{"start": ..., "end": ...}` into minute-of-day bounds."""
    if raw is None or raw == "" or raw == {}:
        return None
    if isinstance(raw, Mapping):
        s_raw, e_raw = raw.get("start"), raw.get("end")
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        parts = text.split("-", 1)
        if len(parts) != 2:
            return None
        s_raw, e_raw = parts[0], parts[1]
    else:
        return None
    s_min = _parse_hhmm_minutes(s_raw)
    e_min = _parse_hhmm_minutes(e_raw)
    if s_min is None or e_min is None or s_min == e_min:
        return None
    return s_min, e_min


def is_in_quiet_hours(local_dt: datetime, quiet_hours: Any) -> bool:
    """Check whether `local_dt` falls inside `[start, end)` quiet window (cross-midnight supported)."""
    bounds = parse_quiet_hours(quiet_hours)
    if bounds is None:
        return False
    start_m, end_m = bounds
    cur_m = local_dt.hour * 60 + local_dt.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def next_quiet_hours_end(local_dt: datetime, quiet_hours: Any) -> datetime | None:
    """Compute the next local datetime when the quiet window ends."""
    bounds = parse_quiet_hours(quiet_hours)
    if bounds is None:
        return None
    _start_m, end_m = bounds
    end_h, end_min = divmod(end_m, 60)
    cand = local_dt.replace(hour=end_h, minute=end_min, second=0, microsecond=0)
    if cand <= local_dt:
        cand = cand + timedelta(days=1)
    return cand


def text_hash(text: str) -> str:
    """Normalize whitespace/case and return SHA-256 hex digest."""
    normalized = " ".join(str(text or "").casefold().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def inspect_raw_persona_warnings(raw_prompt: str) -> list[str]:
    """Return gentle non-blocking warnings when importing a raw AstrBot persona."""
    prompt = str(raw_prompt or "")
    warnings: list[str] = []
    length = len(prompt)
    if length > 15000:
        warnings.append(
            f"原人格共 {length} 字，冷启动透传超过安全帽 15000 字时将被截断；建议点击「一键 AI 精炼」保留核心语气与设定。"
        )
    elif length > 4000:
        warnings.append(
            f"原人格共 {length} 字，篇幅较长；每次主动判定携带全文会消耗较多 Token，建议使用「一键 AI 精炼」压缩背景噪音。"
        )
    if _NOISE_RULE_RE.search(prompt):
        warnings.append(
            "检测到原人格中可能包含工具调用、XML/JSON 输出格式或防越狱规则段，直接带入可能与主动消息 JSON 协议冲突；推荐精炼或手动删去规则段落。"
        )
    return warnings
