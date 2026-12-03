"""Proactive delivery: 3-way output/TTS mode, decorating hooks, interruptible bubbles, and history bridge."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
import hashlib
import json
import math
import random
import time
from typing import Any
import uuid

if __package__:
    from .prompts import clean_message_text
    from .scope_config import is_private_scope
else:
    from prompts import clean_message_text
    from scope_config import is_private_scope

SYNTHETIC_EXTRA_KEY = "smart_proactive_synthetic"
PROACTIVE_MARKER_PREFIXES = ("[主动发起", "[朝暮主动发起", "[轻伴主动发起")


def calc_typing_delay(
    text: str,
    *,
    mode: str = "log",
    min_sec: float = 1.0,
    max_sec: float = 2.8,
    seed: str | None = None,
    jitter: bool = True,
) -> float:
    """Compute realistic inter-bubble pause duration in seconds."""
    m = str(mode or "log").strip().lower()
    if m == "off":
        return 0.0
    lo = max(0.0, min(15.0, float(min_sec)))
    hi = max(lo, min(20.0, float(max_sec)))
    if m == "fixed":
        return round(lo, 3)

    n = max(1, sum(1 for ch in str(text or "") if not ch.isspace()))
    denom = math.log1p(90) - math.log1p(2)
    ratio = min(1.0, max(0.0, (math.log1p(n) - math.log1p(2)) / denom))
    base = lo + (hi - lo) * ratio

    delta = 0.0
    if jitter and hi > lo:
        if seed is not None:
            digest = hashlib.sha256(str(seed).encode("utf-8")).digest()
            frac = int.from_bytes(digest[:8], "big") / ((1 << 64) - 1)
        else:
            frac = random.random()
        amp = min(0.25, (hi - lo) * 0.12)
        delta = (frac * 2.0 - 1.0) * amp

    floor = max(0.05, lo * 0.85) if lo > 0 else 0.0
    return round(min(hi, max(floor, base + delta)), 3)


async def send_bubbles_with_interrupt(
    scope: str,
    parts: list[str],
    send_one: Callable[[int, str], Awaitable[bool]],
    *,
    cfg: dict[str, Any],
    last_user_mono_map: dict[str, float],
    can_continue: Callable[[int], bool] | None = None,
) -> list[str]:
    """Send proactive bubbles with <=0.25s sliced typing pauses; abort if user speaks mid-burst."""
    interrupt_on = cfg.get("interrupt_on_user_msg", True) is not False
    delay_mode = str(cfg.get("typing_delay_mode", "log") or "log")
    delay_min = float(cfg.get("typing_delay_min", 1.0))
    delay_max = float(cfg.get("typing_delay_max", 2.8))

    started_mono = time.monotonic()
    sent: list[str] = []
    for idx, part in enumerate(parts):
        if callable(can_continue) and not can_continue(idx):
            break
        if idx > 0:
            if interrupt_on and last_user_mono_map.get(scope, 0.0) > started_mono:
                break
            gap = calc_typing_delay(part, mode=delay_mode, min_sec=delay_min, max_sec=delay_max)
            if gap > 0:
                deadline = time.monotonic() + gap
                interrupted = False
                while True:
                    if callable(can_continue) and not can_continue(idx):
                        interrupted = True
                        break
                    if interrupt_on and last_user_mono_map.get(scope, 0.0) > started_mono:
                        interrupted = True
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    await asyncio.sleep(min(0.25, rem))
                if interrupted:
                    break
            if callable(can_continue) and not can_continue(idx):
                break
            if interrupt_on and last_user_mono_map.get(scope, 0.0) > started_mono:
                break
        ok = await send_one(idx, part)
        if ok is False:
            if idx == 0:
                return []
            break
        sent.append(part)
    return sent


def find_platform_inst(context: Any, scope: str) -> Any:
    """Find AstrBot platform instance matching scope's platform_id."""
    pm = getattr(context, "platform_manager", None)
    if pm is None or not scope or ":" not in scope:
        return None
    pid = scope.split(":", 1)[0]
    for platform in getattr(pm, "platform_insts", None) or ():
        with suppress(Exception):
            meta = platform.meta() if hasattr(platform, "meta") and callable(platform.meta) else None
            if str(getattr(meta, "id", "") or "").strip() == pid:
                return platform
    return None


def build_pseudo_event(
    scope: str,
    text: str,
    platform_inst: Any,
    *,
    deps: dict[str, Any] | None = None,
) -> Any | None:
    """Build a minimal AstrMessageEvent marked with `smart_proactive_synthetic=True`."""
    if platform_inst is None:
        return None
    parts = scope.split(":", 2)
    if len(parts) != 3:
        return None
    _pid, raw_type, session_id = parts
    is_group = raw_type == "GroupMessage"

    if deps is None:
        try:
            from astrbot.api.event import AstrMessageEvent
            from astrbot.api.message_components import Plain
            from astrbot.core.message.message_event_result import MessageEventResult, ResultContentType
            from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
            from astrbot.core.platform.message_type import MessageType

            deps = {
                "AstrMessageEvent": AstrMessageEvent,
                "Plain": Plain,
                "MessageEventResult": MessageEventResult,
                "ResultContentType": ResultContentType,
                "AstrBotMessage": AstrBotMessage,
                "Group": Group,
                "MessageMember": MessageMember,
                "MessageType": MessageType,
            }
        except Exception:
            return None

    abm = deps["AstrBotMessage"]()
    abm.type = deps["MessageType"].GROUP_MESSAGE if is_group else deps["MessageType"].FRIEND_MESSAGE
    abm.self_id = str(getattr(platform_inst, "client_self_id", "") or "bot")
    abm.session_id = session_id
    abm.message_id = f"smart_proactive_{uuid.uuid4().hex[:12]}"
    abm.timestamp = int(time.time())
    abm.sender = deps["MessageMember"](user_id=session_id, nickname="")
    abm.group = deps["Group"](group_id=session_id) if is_group else None
    abm.message = []
    abm.message_str = ""
    abm.raw_message = {}

    meta = platform_inst.meta()
    event = deps["AstrMessageEvent"](
        message_str="",
        message_obj=abm,
        platform_meta=meta,
        session_id=session_id,
    )
    event.unified_msg_origin = scope
    event.set_extra(SYNTHETIC_EXTRA_KEY, True)

    res = deps["MessageEventResult"]()
    res.result_content_type = deps["ResultContentType"].LLM_RESULT
    res.chain = [deps["Plain"](text)] if text else []
    event.set_result(res)
    return event


async def dispatch_decorating_hooks(
    event: Any,
    *,
    star_handlers_registry: Any = None,
    event_type_enum: Any = None,
    own_module_path: str = "",
) -> bool:
    """Run OnDecoratingResultEvent handlers; returns False if stopped or cleared."""
    if event is None:
        return True
    if star_handlers_registry is None or event_type_enum is None:
        try:
            from astrbot.core.star.star_handler import EventType, star_handlers_registry as reg

            star_handlers_registry = reg
            event_type_enum = EventType
        except Exception:
            return True

    handlers = star_handlers_registry.get_handlers_by_event_type(
        event_type_enum.OnDecoratingResultEvent,
        plugins_name=getattr(event, "plugins_name", None),
    )
    for handler in handlers:
        if own_module_path and getattr(handler, "handler_module_path", "") == own_module_path:
            continue
        try:
            await handler.handler(event)
        except Exception:
            continue
        if event.is_stopped():
            return False
    res = event.get_result()
    return bool(res and getattr(res, "chain", None))


async def dispatch_after_sent_hooks(
    event: Any,
    *,
    star_handlers_registry: Any = None,
    event_type_enum: Any = None,
    own_module_path: str = "",
) -> None:
    """Run OnAfterMessageSentEvent handlers after delivery."""
    if event is None:
        return
    if star_handlers_registry is None or event_type_enum is None:
        try:
            from astrbot.core.star.star_handler import EventType, star_handlers_registry as reg

            star_handlers_registry = reg
            event_type_enum = EventType
        except Exception:
            return

    handlers = star_handlers_registry.get_handlers_by_event_type(
        event_type_enum.OnAfterMessageSentEvent,
        plugins_name=getattr(event, "plugins_name", None),
    )
    for handler in handlers:
        if own_module_path and getattr(handler, "handler_module_path", "") == own_module_path:
            continue
        try:
            await handler.handler(event)
        except Exception:
            continue


async def apply_builtin_tts(
    context: Any,
    scope: str,
    chain: list[Any],
    *,
    plain_cls: Any,
    record_cls: Any,
    always_send_text: bool = True,
) -> list[Any]:
    """Convert Plain segments to Record via AstrBot TTS provider unless Record already exists."""
    if any(isinstance(c, record_cls) for c in chain):
        return chain

    getter_async = getattr(context, "get_using_tts_provider_async", None)
    tts_provider = None
    with suppress(Exception):
        if callable(getter_async):
            tts_provider = await getter_async(scope)
        elif hasattr(context, "get_using_tts_provider"):
            tts_provider = context.get_using_tts_provider(scope)

    if tts_provider is None:
        return chain

    out: list[Any] = []
    for comp in chain:
        if isinstance(comp, plain_cls) and len(str(comp.text or "").strip()) > 1:
            try:
                audio_path = await tts_provider.get_audio(comp.text)
                if audio_path:
                    out.append(record_cls(file=audio_path, url=audio_path, text=comp.text))
                    if always_send_text:
                        out.append(comp)
                    continue
            except Exception:
                pass
        out.append(comp)
    return out


async def send_chain_isolated(
    context: Any,
    scope: str,
    chain: list[Any],
    *,
    message_chain_cls: Any,
    plain_cls: Any,
    record_cls: Any,
) -> bool:
    """Send Record segments separately from text/image segments, cleaning Plain text."""
    cleaned: list[Any] = []
    for comp in chain:
        if isinstance(comp, plain_cls):
            txt = clean_message_text(comp.text)
            if not txt:
                continue
            comp.text = txt
        cleaned.append(comp)

    if not cleaned:
        return False

    records = [c for c in cleaned if isinstance(c, record_cls)]
    others = [c for c in cleaned if not isinstance(c, record_cls)]

    sent_any = False
    for rec in records:
        ok = await context.send_message(scope, message_chain_cls([rec]))
        if ok is False and not sent_any:
            return False
        sent_any = True

    if others:
        ok = await context.send_message(scope, message_chain_cls(others))
        if ok is False and not sent_any:
            return False
        sent_any = True

    return sent_any


async def deliver_proactive_messages(
    context: Any,
    scope: str,
    bubbles: list[str],
    *,
    cfg: dict[str, Any],
    last_user_mono_map: dict[str, float],
    own_module_path: str = "",
    can_continue: Callable[[int], bool] | None = None,
    hooks_override: dict[str, Any] | None = None,
    components_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Unified outbound delivery following the 3-way `delivery_mode` setting."""
    parts = [clean_message_text(b) for b in bubbles]
    parts = [p for p in parts if p]
    if not parts:
        return {"sent": False, "reason": "待发送消息为空"}
    if cfg.get("segmentation_enabled", True) is False and len(parts) > 1:
        parts = ["\n".join(parts)]

    if components_override is not None:
        MessageChain = components_override["MessageChain"]
        Plain = components_override["Plain"]
        Record = components_override["Record"]
    else:
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Plain, Record

    mode = str(cfg.get("delivery_mode") or "plain").strip()
    if mode not in ("plain", "decorating_hooks", "builtin_tts"):
        mode = "plain"

    intercepted = False
    after_sent_events: list[Any] = []
    delivered_texts: list[str] = []

    async def _send_one(idx: int, part: str) -> bool:
        nonlocal intercepted
        is_last = idx == (len(parts) - 1)
        chain: list[Any] = [Plain(part)]
        pseudo_event = None

        if mode == "decorating_hooks" and is_last:
            pinst = (hooks_override or {}).get("platform_inst") or find_platform_inst(context, scope)
            if pinst is not None:
                builder = (hooks_override or {}).get("build_pseudo_event", build_pseudo_event)
                pseudo_event = builder(scope, part, pinst)
            if pseudo_event is not None:
                dec_fn = (hooks_override or {}).get("dispatch_decorating_hooks", dispatch_decorating_hooks)
                keep = await dec_fn(pseudo_event, own_module_path=own_module_path)
                if not keep:
                    intercepted = True
                    return False
                res = pseudo_event.get_result()
                chain = list(getattr(res, "chain", ()) or [Plain(part)])
        elif mode == "builtin_tts":
            chain = await apply_builtin_tts(
                context,
                scope,
                chain,
                plain_cls=Plain,
                record_cls=Record,
                always_send_text=cfg.get("tts_always_send_text", True) is not False,
            )

        ok = await send_chain_isolated(
            context,
            scope,
            chain,
            message_chain_cls=MessageChain,
            plain_cls=Plain,
            record_cls=Record,
        )
        if not ok:
            return False

        # Track actual plain text (or fallback part if TTS-only voice note)
        plain_joined = " ".join(clean_message_text(c.text) for c in chain if isinstance(c, Plain) and clean_message_text(c.text))
        delivered_texts.append(plain_joined or part)
        if pseudo_event is not None:
            after_sent_events.append(pseudo_event)
        return True

    sent_parts = await send_bubbles_with_interrupt(
        scope,
        parts,
        _send_one,
        cfg=cfg,
        last_user_mono_map=last_user_mono_map,
        can_continue=can_continue,
    )

    if after_sent_events:
        after_fn = (hooks_override or {}).get("dispatch_after_sent_hooks", dispatch_after_sent_hooks)
        for ev in after_sent_events:
            await after_fn(ev, own_module_path=own_module_path)

    if not sent_parts:
        return {
            "sent": False,
            "intercepted": intercepted,
            "reason": "被装饰钩子拦截" if intercepted else "平台发送失败或被中断",
        }
    return {
        "sent": True,
        "text": "\n".join(delivered_texts) if delivered_texts else "\n".join(sent_parts),
        "bubbles": sent_parts,
    }


def extract_history_record_text(content: Any) -> str:
    """Flatten AstrBot Conversation history item content to clean readable text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for seg in content:
            if isinstance(seg, str) and seg.strip():
                parts.append(seg.strip())
            elif isinstance(seg, dict):
                if seg.get("type") == "text" and isinstance(seg.get("text"), str):
                    parts.append(seg["text"].strip())
                elif seg.get("type") == "image_url":
                    parts.append("[图片]")
        return " ".join(p for p in parts if p).strip()
    return ""


async def read_astrbot_history(context: Any, scope: str, *, limit: int = 16) -> list[dict[str, str]]:
    """Read real user/assistant turns from AstrBot ConversationManager, filtering synthetic markers."""
    cm = getattr(context, "conversation_manager", None)
    if cm is None:
        return []
    try:
        cid = await cm.get_curr_conversation_id(scope)
        if not cid:
            return []
        conv = await cm.get_conversation(scope, cid)
        if not conv or not getattr(conv, "history", None):
            return []
        raw = conv.history
        if isinstance(raw, str):
            raw = json.loads(raw)
        if not isinstance(raw, list):
            return []
        out: list[dict[str, str]] = []
        for rec in raw:
            if not isinstance(rec, dict):
                continue
            role = rec.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = extract_history_record_text(rec.get("content"))
            if not txt:
                continue
            if role == "user" and txt.startswith(PROACTIVE_MARKER_PREFIXES):
                continue
            out.append({"role": role, "text": txt[:360]})
        return out[-max(1, int(limit)) :]
    except Exception:
        return []


async def write_proactive_history(
    context: Any,
    scope: str,
    text: str,
    *,
    track: str = "routine",
    local_time: str = "",
    msg_classes: tuple[Any, Any, Any] | None = None,
) -> bool:
    """Persist proactive message to AstrBot ConversationManager using clean lightweight marker."""
    cm = getattr(context, "conversation_manager", None)
    clean_txt = (text or "").strip()
    if cm is None or not clean_txt:
        return False

    if msg_classes is not None:
        UserMessageSegment, AssistantMessageSegment, TextPart = msg_classes
    else:
        try:
            from astrbot.core.agent.message import (
                AssistantMessageSegment,
                TextPart,
                UserMessageSegment,
            )
        except Exception:
            return False

    try:
        cid = await cm.get_curr_conversation_id(scope)
        if not cid and hasattr(cm, "new_conversation"):
            cid = await cm.new_conversation(scope)
        if not cid:
            return False
        label = "约定回拨" if track == "commitment" else "日常主动"
        stamp = f" {local_time}" if local_time else ""
        marker = f"[主动发起 · {label}{stamp}]"
        for attempt in range(2):
            try:
                await cm.add_message_pair(
                    cid=cid,
                    user_message=UserMessageSegment(content=[TextPart(text=marker)]),
                    assistant_message=AssistantMessageSegment(content=[TextPart(text=clean_txt)]),
                )
                return True
            except Exception as exc:
                # AstrBot 4.30+ event-sourcing store uses optimistic leaf locking; retry once on conflict.
                if attempt == 0 and "conflict" in type(exc).__name__.lower():
                    await asyncio.sleep(0.08)
                    continue
                raise
        return False
    except Exception:
        return False


async def discover_known_sessions(
    context: Any,
    *,
    extra_scopes: tuple[str, ...] | list[str] = (),
    allowlist: tuple[str, ...] | list[str] = (),
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List known private UMOs from ConversationManager + local records without loading histories."""
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    allow_set = {s for s in allowlist if isinstance(s, str)}

    def _add(umo: str, title: str = "", source: str = "conversation") -> None:
        clean = str(umo or "").strip()
        if not clean or clean in seen or not is_private_scope(clean):
            return
        parts = clean.split(":", 2)
        if parts[0].strip().lower() == "webchat":
            return
        seen.add(clean)
        items.append({
            "scope": clean,
            "platform_id": parts[0],
            "message_type": parts[1],
            "session_id": parts[2],
            "title": str(title or "").strip(),
            "source": source,
            "selected": clean in allow_set,
        })

    cm = getattr(context, "conversation_manager", None)
    if cm is not None:
        rows = []
        get_filtered = getattr(cm, "get_filtered_conversations", None)
        if callable(get_filtered):
            with suppress(Exception):
                convs, _total = await get_filtered(page=1, page_size=limit, include_history=False)
                rows = convs or []
        elif callable(getattr(cm, "get_conversations", None)):
            with suppress(Exception):
                rows = await cm.get_conversations() or []
        for conv in rows:
            _add(str(getattr(conv, "user_id", "") or ""), str(getattr(conv, "title", "") or ""), "astrbot")

    for sc in extra_scopes:
        _add(sc, source="local")
    for sc in allowlist:
        _add(sc, source="allowlist")
    return items
