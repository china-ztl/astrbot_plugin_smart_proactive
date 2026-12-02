"""Dual-track proactive scheduler with quiet-hours 3-layer bypass, sleep mute + grace, and atomic locks."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import hashlib
import random
import re
import time
from typing import Any

if __package__:
    from .commitments import CommitmentManager
    from .prompts import (
        PROACTIVE_DEFAULT_SYSTEM_PROMPT,
        build_proactive_prompt,
        parse_proactive_response,
    )
    from .scope_config import (
        configured_private_scopes,
        is_in_quiet_hours,
        is_platform_enabled,
        is_scope_enabled,
        next_quiet_hours_end,
        resolve_scope_config,
        resolve_zone,
        scope_platform_id,
    )
    from .storage import Storage
else:
    from commitments import CommitmentManager
    from prompts import (
        PROACTIVE_DEFAULT_SYSTEM_PROMPT,
        build_proactive_prompt,
        parse_proactive_response,
    )
    from scope_config import (
        configured_private_scopes,
        is_in_quiet_hours,
        is_platform_enabled,
        is_scope_enabled,
        next_quiet_hours_end,
        resolve_scope_config,
        resolve_zone,
        scope_platform_id,
    )
    from storage import Storage

_UTC = timezone.utc


def friendly_llm_error(exc: Exception) -> str:
    """Translate raw LLM/network exceptions into clear, non-misleading Chinese messages."""
    name = type(exc).__name__.lower()
    detail = str(exc or "").lower()
    joined = f"{name} {detail}"
    if "timeout" in joined:
        return "大模型响应超时，请稍后重试"
    if "ratelimit" in joined or "429" in joined or "too many requests" in joined:
        return "大模型触发频率限流，稍后自动恢复"
    if "auth" in joined or "401" in joined or "api key" in joined:
        return "大模型密钥鉴权失败，请检查模型配置"
    if "connect" in joined or "network" in joined or "dns" in joined:
        return "无法连接到大模型服务，请检查网络"
    return "大模型调用失败，请检查模型配置或网络"


def friendly_delivery_error(exc: Exception) -> str:
    """Translate platform/QQ delivery exceptions into clear Chinese (never blaming the LLM)."""
    name = type(exc).__name__.lower()
    detail = str(exc or "").lower()
    joined = f"{name} {detail}"
    if "apinotavailable" in joined or "actionfailed" in joined or "offline" in joined:
        return "QQ 聊天通道暂不可用，消息未能发出（非大模型问题，请检查 QQ/NapCat 连接）"
    if "timeout" in joined:
        return "QQ 聊天通道发送超时（非大模型问题，请检查 QQ/NapCat 状态）"
    if "connect" in joined or "network" in joined:
        return "QQ 聊天通道网络连接断开（非大模型问题）"
    return "QQ 聊天通道发送失败（非大模型问题，请检查机器人在线状态）"

_SLEEP_FAREWELL_RE = re.compile(
    r"(?:晚安安?|睡啦|先睡了|先睡啦|去睡了|去睡啦|也睡了|也睡啦|睡觉去了|睡觉去啦|睡觉啦|准备睡了|困死了.*睡|good\s*night|\bgn\b)",
    re.I,
)
_QUESTION_END_RE = re.compile(r"[?？]\s*$")
_INSOMNIA_WAKE_RE = re.compile(
    r"(?:睡不着|失眠|醒了|睡醒|起来了|还没睡着|睡着没|陪我聊|再聊会|有件事)",
    re.I,
)
_LIGHT_CLOSING_RE = re.compile(
    r"^(?:(?:嗯|好|哦|哈|唔|哇|嗷){1,3}|好的|好吧|好哒|好嘞|好滴|收到|知道了|谢谢|谢啦|晚安安?|好梦|做个好梦|拜拜|再见|明天见|明天聊|明天再聊|你也是|早点睡|快睡吧|快去睡|快去吧|盖好被子|ok|okay|good\s*night|gn|bye)[呀啊哦啦喔嘛呢~～。.!！\s]*$",
    re.I,
)


def normalize_fingerprint(text: str) -> str:
    """Normalize text and return SHA-256 hex digest for 30-day deduplication."""
    return hashlib.sha256(" ".join(str(text or "").casefold().split()).encode("utf-8")).hexdigest()


def is_sleep_farewell(text: str) -> bool:
    """Detect explicit bedtime farewells while excluding interrogative questions."""
    s = str(text or "").strip()
    if not s or _QUESTION_END_RE.search(s) or "?" in s or "？" in s:
        return False
    if _INSOMNIA_WAKE_RE.search(s):
        return False
    tail = "\n".join(ln.strip() for ln in s.splitlines() if ln.strip())[-60:]
    return bool(_SLEEP_FAREWELL_RE.search(tail))


def is_substantive_new_topic(text: str) -> bool:
    """Return True if message clearly starts a new topic / wakes up from bedtime mute."""
    s = str(text or "").strip()
    if not s:
        return False
    if "?" in s or "？" in s:
        return True
    if _INSOMNIA_WAKE_RE.search(s):
        return True
    visible = "".join(ch for ch in s if not ch.isspace())
    if len(visible) > 15 and not is_sleep_farewell(s):
        return True
    return False


def is_bedtime_light_closing(text: str, *, is_non_text: bool = False) -> bool:
    """Check if message is a sticker/image or brief closing reply tolerated during bedtime grace."""
    s = str(text or "").strip()
    if is_non_text and (not s or s.startswith("[")):
        return True
    if is_substantive_new_topic(s):
        return False
    if _LIGHT_CLOSING_RE.fullmatch(s):
        return True
    visible = "".join(ch for ch in s if not ch.isspace())
    return 0 < len(visible) <= 6


def evaluate_commitment_quiet_gate(
    commitment: dict[str, Any],
    *,
    cfg: dict[str, Any],
    state: dict[str, Any],
    local_now: datetime,
) -> tuple[bool, str, float | None]:
    """3-layer quiet-hours hard gate for Track 1 commitments.

    Returns `(allowed, reason, postpone_target_ts)`.
    """
    quiet_hours = cfg.get("quiet_hours", "")
    if not is_in_quiet_hours(local_now, quiet_hours):
        return True, "", None

    end_local = next_quiet_hours_end(local_now, quiet_hours)
    postpone_ts = (end_local + timedelta(minutes=5)).astimezone(_UTC).timestamp() if end_local else (local_now.timestamp() + 3600.0)

    if cfg.get("commitment_forbid_quiet_hours") is True:
        return False, "已开启免打扰期间禁止一切约定提醒，顺延至免打扰结束", postpone_ts

    if not commitment.get("bypass_quiet_hours"):
        return False, "常规约定在免打扰时段自动顺延至天亮", postpone_ts

    precision = str(commitment.get("time_precision") or "estimated").strip().lower()
    if precision == "exact":
        return True, "", None

    now_ts = local_now.timestamp()
    created_at = float(commitment.get("created_at") or now_ts)
    sleep_entered = float(state.get("sleep_entered_at") or 0.0)
    if (now_ts - created_at) > 7200.0:
        return False, "早先建立的模糊时间约定在免打扰时段顺延至结束", postpone_ts
    if sleep_entered > created_at:
        return False, "约定建立后已道晚安休息，顺延至免打扰结束", postpone_ts
    return True, "", None


class ProactiveScheduler:
    """Core dual-track scheduler, bedtime mute + grace tracker, and run logger."""

    def __init__(
        self,
        storage: Storage,
        commitments: CommitmentManager,
        root_config_getter: Callable[[], dict[str, Any]],
        llm_caller: Callable[..., Awaitable[str]],
        sender: Callable[..., Awaitable[dict[str, Any]]],
        *,
        history_reader: Callable[[str, int], Awaitable[list[dict[str, Any]]]] | None = None,
        history_writer: Callable[..., Awaitable[bool]] | None = None,
        platform_running_checker: Callable[[str], bool] | None = None,
        external_context_provider: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None,
        role_prompt_resolver: Callable[[str, dict[str, Any]], Awaitable[str]] | None = None,
    ) -> None:
        self.storage = storage
        self.commitments = commitments
        self._root_config = root_config_getter
        self._llm = llm_caller
        self._sender = sender
        self._history_reader = history_reader
        self._history_writer = history_writer
        self._platform_running = platform_running_checker
        self._external_ctx = external_context_provider
        self._role_prompt_resolver = role_prompt_resolver

    def _eff_cfg(self, scope: str) -> dict[str, Any]:
        return resolve_scope_config(self._root_config(), scope)

    def _compute_sleep_mute_until(self, cfg: dict[str, Any], local_now: datetime) -> float:
        end_local = next_quiet_hours_end(local_now, cfg.get("quiet_hours", ""))
        if end_local is not None:
            return end_local.astimezone(_UTC).timestamp()
        return local_now.timestamp() + 8 * 3600.0

    def on_user_message(
        self,
        scope: str,
        text: str,
        *,
        is_non_text: bool = False,
        sender_name: str = "",
        now: float | datetime | None = None,
    ) -> dict[str, Any]:
        """Record any inbound user message, reset unanswered_count, and update bedtime mute/grace."""
        instant = datetime.fromtimestamp(float(now), tz=_UTC) if isinstance(now, (int, float)) else (
            now.astimezone(_UTC) if isinstance(now, datetime) and now.tzinfo else (
                now.replace(tzinfo=_UTC) if isinstance(now, datetime) else datetime.now(_UTC)
            )
        )
        at = instant.timestamp()
        cfg = self._eff_cfg(scope)
        zone = resolve_zone(cfg.get("timezone"))
        local_now = instant.astimezone(zone)

        display_text = str(text or "").strip() or ("[图片/表情/语音]" if is_non_text else "")
        msg_id = self.storage.record_message(
            scope,
            "user",
            display_text,
            source="chat",
            sender_name=sender_name,
            is_non_text=is_non_text,
            at=at,
        )

        state = self.storage.get_state(scope)
        muted_until = float(state.get("sleep_muted_until") or 0.0)
        sleep_entered = float(state.get("sleep_entered_at") or 0.0)
        grace_cnt = int(state.get("sleep_grace_count") or 0)
        mute_status = "none"

        updates: dict[str, Any] = {
            "unanswered_count": 0,
            "last_user_at": at,
        }

        mute_enabled = cfg.get("night_sleep_mute_enabled", True)
        start_hour = int(cfg.get("night_sleep_start_hour", 20))
        grace_mins = int(cfg.get("night_sleep_grace_minutes", 10))
        grace_max = int(cfg.get("night_sleep_grace_max_msgs", 3))

        is_night = local_now.hour >= start_hour or is_in_quiet_hours(local_now, cfg.get("quiet_hours", ""))

        if muted_until > at:
            within_window = (at - sleep_entered) <= grace_mins * 60.0 if sleep_entered > 0 else False
            light = is_bedtime_light_closing(display_text, is_non_text=is_non_text)
            if within_window and light and (grace_cnt + 1) <= grace_max:
                updates["sleep_grace_count"] = grace_cnt + 1
                mute_status = "grace_kept"
            else:
                updates["sleep_muted_until"] = 0.0
                updates["sleep_entered_at"] = 0.0
                updates["sleep_grace_count"] = 0
                mute_status = "cleared"
        elif mute_enabled and is_night and not is_non_text and is_sleep_farewell(display_text):
            updates["sleep_muted_until"] = self._compute_sleep_mute_until(cfg, local_now)
            updates["sleep_entered_at"] = at
            updates["sleep_grace_count"] = 0
            mute_status = "entered"

        self.storage.upsert_state(scope, now=at, **updates)
        return {"message_id": msg_id, "sleep_mute": mute_status, "at": at}

    def on_assistant_message(
        self,
        scope: str,
        text: str,
        *,
        is_proactive: bool = False,
        now: float | datetime | None = None,
    ) -> dict[str, Any]:
        """Record assistant output; normal bedtime farewell can also arm bedtime mute."""
        instant = datetime.fromtimestamp(float(now), tz=_UTC) if isinstance(now, (int, float)) else (
            now.astimezone(_UTC) if isinstance(now, datetime) and now.tzinfo else (
                now.replace(tzinfo=_UTC) if isinstance(now, datetime) else datetime.now(_UTC)
            )
        )
        at = instant.timestamp()
        clean = str(text or "").strip()
        if not clean:
            return {"message_id": 0, "sleep_mute": "none"}

        msg_id = self.storage.record_message(
            scope,
            "assistant",
            clean,
            source="proactive_reply" if is_proactive else "chat_reply",
            at=at,
        )
        mute_status = "none"
        if not is_proactive:
            cfg = self._eff_cfg(scope)
            zone = resolve_zone(cfg.get("timezone"))
            local_now = instant.astimezone(zone)
            start_hour = int(cfg.get("night_sleep_start_hour", 20))
            is_night = local_now.hour >= start_hour or is_in_quiet_hours(local_now, cfg.get("quiet_hours", ""))
            state = self.storage.get_state(scope)
            if (
                cfg.get("night_sleep_mute_enabled", True)
                and is_night
                and float(state.get("sleep_muted_until") or 0.0) <= at
                and is_sleep_farewell(clean)
            ):
                self.storage.upsert_state(
                    scope,
                    now=at,
                    sleep_muted_until=self._compute_sleep_mute_until(cfg, local_now),
                    sleep_entered_at=at,
                    sleep_grace_count=0,
                )
                mute_status = "entered"
        return {"message_id": msg_id, "sleep_mute": mute_status}

    def compute_next_routine_at(self, cfg: dict[str, Any], at: float, unanswered_count: int) -> float:
        low_min = max(1, int(cfg.get("cooldown_min_minutes", 180)))
        high_min = max(low_min, int(cfg.get("cooldown_max_minutes", 300)))
        backoff = (1.0, 1.35, 1.85, 2.4)[min(3, max(0, int(unanswered_count)))]
        eff_low = max(1, int(round(low_min * backoff)))
        eff_high = max(eff_low, int(round(high_min * backoff)))
        chosen = eff_low if eff_high == eff_low else random.randint(eff_low, eff_high)
        return at + chosen * 60.0

    @staticmethod
    def _format_relative_time(msg_dt: datetime, local_now: datetime) -> tuple[bool, str]:
        day_diff = (local_now.date() - msg_dt.date()).days
        if day_diff == 0:
            return True, f"今天 {msg_dt.strftime('%H:%M')}"
        if day_diff == 1:
            return False, f"昨天 {msg_dt.strftime('%H:%M')}"
        if day_diff > 1:
            return False, f"{msg_dt.strftime('%m-%d %H:%M')} ({day_diff}天前)"
        return True, msg_dt.strftime("%Y-%m-%d %H:%M")

    async def _load_conversation_context(
        self,
        scope: str,
        cfg: dict[str, Any],
        zone: Any,
        local_now: datetime,
    ) -> dict[str, Any]:
        """Load timestamped local history split into today vs earlier, supplementing with deduped AstrBot history."""
        limit = int(cfg.get("history_turns", 16))
        now_ts = local_now.timestamp()
        with self.storage.connect() as db:
            latest_real = self._latest_real_message(db, scope, now_ts)
            local_rows = (
                db.execute(
                    """
                    SELECT role, text, at, source FROM chat_messages
                    WHERE scope=? AND TRIM(text)!='' AND at<=?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (scope, now_ts, limit),
                ).fetchall()
                if limit > 0
                else []
            )

        if latest_real is not None:
            last_ts = float(latest_real["at"])
            mins = max(0, int(round((now_ts - last_ts) / 60.0)))
            last_dt = datetime.fromtimestamp(last_ts, tz=_UTC).astimezone(zone)
            day_diff = (local_now.date() - last_dt.date()).days
            if day_diff == 0:
                last_real_chat = f"今天 {last_dt.strftime('%H:%M')}（距今约 {mins} 分钟）"
            elif day_diff == 1:
                last_real_chat = f"昨天 {last_dt.strftime('%H:%M')}（距今约 {max(1, mins // 60)} 小时，今天尚未聊过）"
            elif day_diff > 1:
                last_real_chat = f"{last_dt.strftime('%m-%d %H:%M')}（{day_diff}天前，今天尚未聊过）"
            else:
                last_real_chat = last_dt.strftime("%Y-%m-%d %H:%M")
        else:
            last_real_chat = "尚无近期带时间戳对话（今天尚未聊过）"

        if limit <= 0:
            return {"today": [], "earlier": [], "last_real_chat": last_real_chat}

        today_rows: list[dict[str, Any]] = []
        earlier_rows: list[dict[str, Any]] = []
        seen_sigs: set[tuple[str, str]] = set()
        for r in reversed(local_rows):
            msg_dt = datetime.fromtimestamp(float(r["at"]), tz=_UTC).astimezone(zone)
            is_today, label = self._format_relative_time(msg_dt, local_now)
            txt = str(r["text"])[:360]
            sig = (str(r["role"]), " ".join(txt[:120].split()))
            seen_sigs.add(sig)
            entry: dict[str, Any] = {"role": r["role"], "time": label, "text": txt}
            if r["source"] == "proactive_reply":
                entry["is_proactive"] = True
            if is_today:
                today_rows.append(entry)
            else:
                earlier_rows.append(entry)

        remaining = limit - len(local_rows)
        if remaining > 0 and self._history_reader is not None:
            hist_rows: list[dict[str, Any]] = []
            try:
                hist_rows = list(await self._history_reader(scope, limit) or [])
            except Exception:
                hist_rows = []
            extra_earlier: list[dict[str, Any]] = []
            for item in hist_rows:
                if not isinstance(item, dict):
                    continue
                role = str(item.get("role") or "")
                txt = str(item.get("text") or "").strip()[:360]
                if not role or not txt:
                    continue
                sig = (role, " ".join(txt[:120].split()))
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                t_val = str(item.get("time") or "").strip()
                extra_earlier.append({
                    "role": role,
                    "time": t_val or "更早历史(无精确日期，切勿当成今天刚发生的事)",
                    "text": txt,
                })
            if extra_earlier:
                earlier_rows = extra_earlier[-remaining:] + earlier_rows

        return {"today": today_rows, "earlier": earlier_rows, "last_real_chat": last_real_chat}

    async def _load_recent_conversation(self, scope: str, cfg: dict[str, Any], zone: Any) -> list[dict[str, str]]:
        now_local = datetime.now(_UTC).astimezone(zone)
        ctx = await self._load_conversation_context(scope, cfg, zone, now_local)
        return [*ctx["earlier"], *ctx["today"]]

    async def _build_system_prompt(self, scope: str, cfg: dict[str, Any]) -> str:
        if not cfg.get("role_profile_enabled", True):
            return PROACTIVE_DEFAULT_SYSTEM_PROMPT
        profile = str(cfg.get("role_profile") or "").strip()
        if not profile and self._role_prompt_resolver is not None:
            try:
                profile = str(await self._role_prompt_resolver(scope, cfg) or "").strip()
            except Exception:
                profile = ""
        if not profile:
            return PROACTIVE_DEFAULT_SYSTEM_PROMPT
        return (
            f"{profile[:15000]}\n\n"
            "【主动消息协议约束】无论角色背景如何，本次你必须严格按用户指令要求的 JSON 格式返回决策结果；"
            "档案中提到的对方平时爱好或生活习惯仅作长期背景参考，绝不可在对方今日未提及时脑补成今天正在发生的事。"
        )

    def _latest_real_message(self, db: Any, scope: str, at: float) -> Any:
        return db.execute(
            """
            SELECT id, at, role, source FROM chat_messages
            WHERE scope=? AND source!='proactive_reply' AND at<=?
            ORDER BY at DESC, id DESC LIMIT 1
            """,
            (scope, at),
        ).fetchone()

    def _latest_user_message_at(self, db: Any, scope: str, at: float) -> float:
        row = db.execute(
            """
            SELECT at FROM chat_messages
            WHERE scope=? AND role='user' AND at<=?
            ORDER BY at DESC, id DESC LIMIT 1
            """,
            (scope, at),
        ).fetchone()
        return float(row["at"]) if row else 0.0

    def _record_retry_failure(self, db: Any, kind: str, scope: str, day: str, at: float, err_text: str) -> None:
        row = db.execute(
            "SELECT failures FROM retry_state WHERE kind=? AND scope=? AND day=?",
            (kind, scope, day),
        ).fetchone()
        failures = int(row["failures"] or 0) + 1 if row else 1
        next_retry = at + min(1800.0, 300.0 * failures)
        db.execute(
            """
            INSERT INTO retry_state(kind, scope, day, failures, next_retry_at, last_error)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(kind, scope, day) DO UPDATE SET
                failures=excluded.failures,
                next_retry_at=excluded.next_retry_at,
                last_error=excluded.last_error
            """,
            (kind, scope, day, failures, next_retry, str(err_text or "")[:180]),
        )

    def _clear_retry_state(self, db: Any, kind: str, scope: str, day: str) -> None:
        db.execute("DELETE FROM retry_state WHERE kind=? AND scope=? AND day=?", (kind, scope, day))

    async def try_proactive(self, scope: str, *, now: float | datetime | None = None) -> dict[str, Any]:
        """Run one full dual-track evaluation and delivery attempt for `scope`."""
        root_cfg = self._root_config()
        if not is_scope_enabled(root_cfg, scope):
            return {"ok": False, "status": "disabled"}
        if self._platform_running is not None and not self._platform_running(scope):
            return {"ok": False, "status": "platform_offline"}

        instant = datetime.fromtimestamp(float(now), tz=_UTC) if isinstance(now, (int, float)) else (
            now.astimezone(_UTC) if isinstance(now, datetime) and now.tzinfo else (
                now.replace(tzinfo=_UTC) if isinstance(now, datetime) else datetime.now(_UTC)
            )
        )
        at = instant.timestamp()
        cfg = self._eff_cfg(scope)
        zone = resolve_zone(cfg.get("timezone"))
        local_now = instant.astimezone(zone)
        day = local_now.date().isoformat()
        in_quiet = is_in_quiet_hours(local_now, cfg.get("quiet_hours", ""))

        due_commitment: dict[str, Any] | None = None
        upcoming_list: list[dict[str, Any]] = []
        hold_hours = int(cfg.get("commitment_hold_hours", 3))
        state_snap = self.storage.get_state(scope)

        # Track 1: commitment callback (higher priority)
        if cfg.get("commitment_enabled", True):
            delta = self.commitments.has_pending_delta(scope, now=instant)
            dues_pre = self.commitments.due_commitments(scope, now=instant)
            if delta.get("pending") and delta.get("count", 0) > 0 and dues_pre:
                await self.commitments.sync_scope(scope, now=instant, force=True)

            for cand in self.commitments.due_commitments(scope, now=instant):
                allowed, gate_reason, postpone_ts = evaluate_commitment_quiet_gate(
                    cand,
                    cfg=cfg,
                    state=state_snap,
                    local_now=local_now,
                )
                if allowed:
                    due_commitment = cand
                    break
                if postpone_ts is not None:
                    self.commitments.postpone_past_quiet_hours(
                        scope,
                        cand["id"],
                        postpone_ts,
                        reason=gate_reason,
                        now=instant,
                    )

            if due_commitment is None:
                upcoming_list = self.commitments.upcoming_commitments(scope, now=instant, limit=6)

        track = "commitment" if due_commitment is not None else "routine"

        # Track 2 hard gates BEFORE reserving/calling LLM (zero token cost)
        if track == "routine":
            if in_quiet:
                return {"ok": False, "status": "quiet_hours"}
            if float(state_snap.get("sleep_muted_until") or 0.0) > at:
                return {"ok": False, "status": "sleep_muted"}
            if hold_hours > 0:
                hold_sec = hold_hours * 3600.0
                if any(float(c.get("seconds_until") or 0.0) <= hold_sec for c in upcoming_list):
                    return {"ok": False, "status": "commitment_hold"}

        idle_sec = int(cfg.get("idle_minutes", 45)) * 60.0
        cooldown_min_sec = int(cfg.get("cooldown_min_minutes", 180)) * 60.0
        daily_max = int(cfg.get("daily_max", 4))
        max_unans = int(cfg.get("max_unanswered", 3))
        max_retries = int(cfg.get("auto_retries", 1))
        dedup_days = int(cfg.get("dedup_days", 30))

        row_id: int | None = None
        unans_before = 0
        reserved_user_at = 0.0

        with self.storage.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = self._latest_real_message(db, scope, at)
            reserved_user_at = self._latest_user_message_at(db, scope, at)
            pstate = self.storage.get_state(scope) if False else db.execute(
                "SELECT * FROM proactive_state WHERE scope=?",
                (scope,),
            ).fetchone()
            unans_before = int(pstate["unanswered_count"] or 0) if pstate else 0
            next_routine_at = float(pstate["next_routine_at"] or 0.0) if pstate else 0.0

            active_row = db.execute(
                "SELECT id FROM proactive_runs WHERE scope=? AND state IN ('reserved', 'sending') AND attempted>=? LIMIT 1",
                (scope, at - 600.0),
            ).fetchone()
            if active_row is not None:
                return {"ok": False, "status": "concurrent_reserved"}

            gen_failed = db.execute(
                """
                SELECT id, track, commitment_id FROM proactive_runs
                WHERE scope=? AND day=? AND state='gen_failed'
                ORDER BY id DESC LIMIT 1
                """,
                (scope, day),
            ).fetchone()

            if gen_failed is not None and (gen_failed["track"] == track):
                retry_row = db.execute(
                    "SELECT failures, next_retry_at FROM retry_state WHERE kind='proactive' AND scope=? AND day=?",
                    (scope, day),
                ).fetchone()
                if max_retries <= 0 or retry_row is None or int(retry_row["failures"]) > max_retries or at < float(retry_row["next_retry_at"]):
                    if track == "routine":
                        return {"ok": False, "status": "retry_cooldown"}
                else:
                    row_id = int(gen_failed["id"])
                    db.execute(
                        "UPDATE proactive_runs SET state='reserved', attempted=? WHERE id=?",
                        (at, row_id),
                    )

            if row_id is None:
                if track == "commitment":
                    if reserved_user_at > 0 and (at - reserved_user_at) < 180.0:
                        return {"ok": False, "status": "user_typing"}
                else:
                    # Blank newly-added session must wait for first real chat message.
                    if latest is None:
                        return {"ok": False, "status": "blank_session"}
                    if (at - float(latest["at"])) < idle_sec:
                        return {"ok": False, "status": "idle_waiting"}
                    if unans_before >= max_unans:
                        return {"ok": False, "status": "max_unanswered"}
                    today_sent = int(
                        db.execute(
                            "SELECT COUNT(*) FROM proactive_runs WHERE scope=? AND day=? AND state='sent' AND track='routine'",
                            (scope, day),
                        ).fetchone()[0]
                        or 0
                    )
                    if today_sent >= daily_max:
                        return {"ok": False, "status": "daily_max"}
                    prior = db.execute(
                        "SELECT MAX(attempted) FROM proactive_runs WHERE scope=? AND state IN ('sent', 'failed', 'skipped') AND track='routine'",
                        (scope,),
                    ).fetchone()[0]
                    if prior is not None and (at - float(prior)) < cooldown_min_sec:
                        return {"ok": False, "status": "cooldown"}
                    if int(cfg.get("cooldown_max_minutes", 300)) > int(cfg.get("cooldown_min_minutes", 180)) and next_routine_at > at:
                        return {"ok": False, "status": "random_window"}

                cur = db.execute(
                    """
                    INSERT INTO proactive_runs(scope, day, track, commitment_id, state, attempted)
                    VALUES(?, ?, ?, ?, 'reserved', ?)
                    """,
                    (scope, day, track, due_commitment["id"] if due_commitment else None, at),
                )
                row_id = int(cur.lastrowid)

        return await self._execute_reserved_attempt(
            scope=scope,
            cfg=cfg,
            zone=zone,
            local_now=local_now,
            day=day,
            at=at,
            row_id=row_id,
            track=track,
            due_commitment=due_commitment,
            upcoming_list=upcoming_list,
            in_quiet=in_quiet,
            unans_before=unans_before,
            reserved_user_at=reserved_user_at,
            dedup_days=dedup_days,
            manual_send=False,
        )

    async def trigger_once(
        self,
        scope: str,
        *,
        dry_run: bool = False,
        commitment_id: int | None = None,
        now: float | datetime | None = None,
    ) -> dict[str, Any]:
        """Dashboard manual action: preview (`dry_run=True`) or force-send (`dry_run=False`)."""
        root_cfg = self._root_config()
        cfg = self._eff_cfg(scope)
        if not dry_run and not is_scope_enabled(root_cfg, scope):
            return {"ok": False, "status": "disabled", "message": "请先在顶部开启对应机器人开关并将该会话加入私聊白名单"}

        instant = datetime.fromtimestamp(float(now), tz=_UTC) if isinstance(now, (int, float)) else (
            now.astimezone(_UTC) if isinstance(now, datetime) and now.tzinfo else (
                now.replace(tzinfo=_UTC) if isinstance(now, datetime) else datetime.now(_UTC)
            )
        )
        at = instant.timestamp()
        zone = resolve_zone(cfg.get("timezone"))
        local_now = instant.astimezone(zone)
        day = local_now.date().isoformat()
        in_quiet = is_in_quiet_hours(local_now, cfg.get("quiet_hours", ""))

        due_commitment = None
        track = "routine"
        if commitment_id is not None:
            for item in self.commitments.list_commitments(scope, now=instant, include_closed=False):
                if int(item["id"]) == int(commitment_id):
                    due_commitment = item
                    track = "commitment"
                    break

        upcoming_list = self.commitments.upcoming_commitments(scope, now=instant, limit=6) if track == "routine" else []
        state = self.storage.get_state(scope)
        unans_before = int(state.get("unanswered_count") or 0)

        if dry_run:
            conv_ctx = await self._load_conversation_context(scope, cfg, zone, local_now)
            ext_ctx = await self._external_ctx(scope) if self._external_ctx else None
            prompt = build_proactive_prompt(
                local_now=local_now,
                track=track,
                recent_conversation=conv_ctx["today"],
                earlier_conversation=conv_ctx["earlier"],
                last_real_chat=conv_ctx["last_real_chat"],
                unanswered_count=unans_before,
                due_commitment=due_commitment,
                upcoming_commitments=upcoming_list if track == "routine" else None,
                in_quiet_hours=in_quiet,
                manual_send=False,
                style_prompt=str(cfg.get("style_prompt") or ""),
                external_context=ext_ctx,
            )
            sys_prompt = await self._build_system_prompt(scope, cfg)
            t0 = time.monotonic()
            try:
                raw = await self._llm(
                    scope=scope,
                    purpose="proactive_generate",
                    prompt=prompt,
                    system_prompt=sys_prompt,
                    timeout=int(cfg.get("llm_timeout_seconds", 60)),
                    max_tokens=512,
                )
            except Exception as exc:
                return {"ok": False, "dry_run": True, "status": "error", "message": friendly_llm_error(exc)}
            dur_ms = int(round((time.monotonic() - t0) * 1000))
            parsed = parse_proactive_response(raw, max_bubbles=int(cfg.get("segment_max_bubbles", 4)))
            return {
                "ok": parsed["ok"],
                "dry_run": True,
                "track": track,
                "in_quiet_hours": in_quiet,
                "should_send": parsed["should_send"],
                "reason": parsed["reason"],
                "messages": parsed["messages"],
                "message": "\n".join(parsed["messages"]),
                "skip_action": parsed["skip_action"],
                "defer_minutes": parsed["defer_minutes"],
                "defer_to": parsed["defer_to"],
                "duration_ms": dur_ms,
            }

        with self.storage.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active_row = db.execute(
                "SELECT id FROM proactive_runs WHERE scope=? AND state IN ('reserved', 'sending') AND attempted>=? LIMIT 1",
                (scope, at - 600.0),
            ).fetchone()
            if active_row is not None:
                return {"ok": False, "status": "busy", "message": "该会话当前有正在发送中的主动任务"}
            reserved_user_at = self._latest_user_message_at(db, scope, at)
            cur = db.execute(
                """
                INSERT INTO proactive_runs(scope, day, track, commitment_id, state, attempted)
                VALUES(?, ?, ?, ?, 'reserved', ?)
                """,
                (scope, day, track, due_commitment["id"] if due_commitment else None, at),
            )
            row_id = int(cur.lastrowid)

        return await self._execute_reserved_attempt(
            scope=scope,
            cfg=cfg,
            zone=zone,
            local_now=local_now,
            day=day,
            at=at,
            row_id=row_id,
            track=track,
            due_commitment=due_commitment,
            upcoming_list=upcoming_list,
            in_quiet=in_quiet,
            unans_before=unans_before,
            reserved_user_at=reserved_user_at,
            dedup_days=int(cfg.get("dedup_days", 30)),
            manual_send=True,
        )

    async def _execute_reserved_attempt(
        self,
        *,
        scope: str,
        cfg: dict[str, Any],
        zone: Any,
        local_now: datetime,
        day: str,
        at: float,
        row_id: int,
        track: str,
        due_commitment: dict[str, Any] | None,
        upcoming_list: list[dict[str, Any]],
        in_quiet: bool,
        unans_before: int,
        reserved_user_at: float,
        dedup_days: int,
        manual_send: bool,
    ) -> dict[str, Any]:
        conv_ctx = await self._load_conversation_context(scope, cfg, zone, local_now)
        ext_ctx = await self._external_ctx(scope) if self._external_ctx else None
        prompt = build_proactive_prompt(
            local_now=local_now,
            track=track,
            recent_conversation=conv_ctx["today"],
            earlier_conversation=conv_ctx["earlier"],
            last_real_chat=conv_ctx["last_real_chat"],
            unanswered_count=unans_before,
            due_commitment=due_commitment,
            upcoming_commitments=upcoming_list if track == "routine" else None,
            in_quiet_hours=in_quiet,
            manual_send=manual_send,
            style_prompt=str(cfg.get("style_prompt") or ""),
            external_context=ext_ctx,
        )
        sys_prompt = await self._build_system_prompt(scope, cfg)

        try:
            raw = await self._llm(
                scope=scope,
                purpose="proactive_generate",
                prompt=prompt,
                system_prompt=sys_prompt,
                timeout=int(cfg.get("llm_timeout_seconds", 60)),
                max_tokens=512,
            )
            parsed = parse_proactive_response(raw, max_bubbles=int(cfg.get("segment_max_bubbles", 4)))
        except Exception as exc:
            err_msg = friendly_llm_error(exc)[:160]
            with self.storage.connect() as db:
                db.execute("UPDATE proactive_runs SET state='gen_failed', reason=? WHERE id=?", (err_msg, row_id))
                self._record_retry_failure(db, "proactive", scope, day, at, err_msg)
            return {"ok": False, "status": "gen_failed", "reason": err_msg}

        if not parsed["ok"]:
            err_msg = parsed["reason"]
            with self.storage.connect() as db:
                db.execute("UPDATE proactive_runs SET state='gen_failed', reason=? WHERE id=?", (err_msg, row_id))
                self._record_retry_failure(db, "proactive", scope, day, at, err_msg)
            return {"ok": False, "status": "gen_failed", "reason": err_msg}

        if not parsed["should_send"] or not parsed["messages"]:
            skip_reason = parsed["reason"] or "模型判定暂不适合打扰"
            if track == "commitment" and due_commitment is not None and not manual_send:
                dres = self.commitments.defer_commitment(
                    scope,
                    due_commitment["id"],
                    skip_action=parsed["skip_action"],
                    defer_minutes=parsed["defer_minutes"],
                    defer_to=parsed["defer_to"],
                    reason=skip_reason,
                    now=at,
                )
                if dres.get("action") == "deferred":
                    skip_reason = f"{skip_reason}（已推迟至 {dres.get('next_check_str', '')}，第{dres.get('defer_count', 1)}/3次）"[:180]
                elif dres.get("action") == "cancelled":
                    skip_reason = f"{skip_reason}（已自动取消约定）"[:180]
                elif dres.get("action") == "expired":
                    skip_reason = f"{skip_reason}（连续推迟达上限，已过期结案）"[:180]

            next_r = self.compute_next_routine_at(cfg, at, unans_before) if track == "routine" else float(self.storage.get_state(scope).get("next_routine_at") or 0.0)
            with self.storage.connect() as db:
                db.execute("UPDATE proactive_runs SET state='skipped', reason=? WHERE id=?", (skip_reason, row_id))
                self._clear_retry_state(db, "proactive", scope, day)
            if track == "routine":
                self.storage.upsert_state(scope, now=at, next_routine_at=next_r, last_track=track, last_reason=skip_reason)
            return {"ok": False, "status": "skipped", "track": track, "reason": skip_reason}

        bubbles = parsed["messages"]
        joined_reply = "\n".join(bubbles).strip()
        if len(joined_reply) > 1500:
            joined_reply = joined_reply[:1500]
        fp = normalize_fingerprint(joined_reply)

        # Pre-send atomic commit gate: check user interruption while LLM was thinking & 30-day dedup.
        with self.storage.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not manual_send:
                cur_user_at = self._latest_user_message_at(db, scope, time.time() + 1.0 if at == 0 else at + 1.0)
                if cur_user_at > reserved_user_at:
                    db.execute(
                        "UPDATE proactive_runs SET state='skipped', reason='思考期间用户已发言，放弃打扰' WHERE id=?",
                        (row_id,),
                    )
                    self._clear_retry_state(db, "proactive", scope, day)
                    return {"ok": False, "status": "skipped", "reason": "思考期间用户已发言，放弃打扰"}

                if dedup_days > 0:
                    dup = db.execute(
                        """
                        SELECT id FROM proactive_runs
                        WHERE scope=? AND state='sent' AND fingerprint=? AND attempted>=?
                        LIMIT 1
                        """,
                        (scope, fp, at - dedup_days * 86400.0),
                    ).fetchone()
                    if dup is not None:
                        next_r = self.compute_next_routine_at(cfg, at, unans_before) if track == "routine" else float(self.storage.get_state(scope).get("next_routine_at") or 0.0)
                        db.execute(
                            "UPDATE proactive_runs SET state='skipped', reason='30天内重复内容拦截' WHERE id=?",
                            (row_id,),
                        )
                        self._clear_retry_state(db, "proactive", scope, day)
                        if track == "routine":
                            db.execute(
                                "UPDATE proactive_state SET next_routine_at=?, last_reason=?, updated_at=? WHERE scope=?",
                                (next_r, "30天内重复内容拦截", at, scope),
                            )
                        return {"ok": False, "status": "skipped", "reason": "30天内重复内容拦截"}

            db.execute(
                "UPDATE proactive_runs SET state='sending', fingerprint=?, message=?, reason=? WHERE id=?",
                (fp, joined_reply, parsed["reason"], row_id),
            )

        # Deliver outside SQLite transaction lock.
        try:
            deliv = await self._sender(scope, bubbles, cfg=cfg, track=track, commitment=due_commitment)
        except Exception as exc:
            err_msg = friendly_delivery_error(exc)[:180]
            with self.storage.connect() as db:
                db.execute("UPDATE proactive_runs SET state='failed', reason=? WHERE id=?", (err_msg, row_id))
            return {"ok": False, "status": "failed", "reason": err_msg}

        if not isinstance(deliv, dict) or not deliv.get("sent"):
            fail_reason = str((deliv or {}).get("reason") or "平台未发送或被装饰钩子拦截")[:180]
            state_val = "skipped" if (deliv or {}).get("intercepted") else "failed"
            with self.storage.connect() as db:
                db.execute("UPDATE proactive_runs SET state=?, reason=? WHERE id=?", (state_val, fail_reason, row_id))
            return {"ok": False, "status": state_val, "reason": fail_reason}

        actual_text = str(deliv.get("text") or joined_reply).strip()
        actual_fp = normalize_fingerprint(actual_text)

        with self.storage.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE proactive_runs SET state='sent', fingerprint=?, message=?, reason=? WHERE id=?",
                (actual_fp, actual_text, parsed["reason"], row_id),
            )
            self._clear_retry_state(db, "proactive", scope, day)

        if track == "commitment" and due_commitment is not None:
            self.commitments.mark_fulfilled(scope, due_commitment["id"], reason="已自然回拨履约", now=at)

        # Both routine and commitment increment unanswered_count to prevent nagging while user is away.
        new_unans = unans_before + 1
        next_r = self.compute_next_routine_at(cfg, at, new_unans)
        self.storage.upsert_state(
            scope,
            now=at,
            unanswered_count=new_unans,
            next_routine_at=next_r if track == "routine" else float(self.storage.get_state(scope).get("next_routine_at") or next_r),
            last_sent_at=at,
            last_track=track,
            last_reason=parsed["reason"] or ("约定回拨" if track == "commitment" else "日常主动"),
        )
        self.on_assistant_message(scope, actual_text, is_proactive=True, now=at)

        if self._history_writer is not None and cfg.get("write_history", True):
            try:
                await self._history_writer(
                    scope,
                    actual_text,
                    track=track,
                    local_time=local_now.strftime("%m-%d %H:%M"),
                )
            except Exception:
                pass

        return {
            "ok": True,
            "status": "sent",
            "track": track,
            "text": actual_text,
            "bubbles": deliv.get("bubbles") or bubbles,
            "reason": parsed["reason"],
            "unanswered_count": new_unans,
        }

    def overview(
        self,
        scope: str,
        *,
        now: float | datetime | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        """Return live radar state, pending commitments, and recent audit runs for Web UI / commands."""
        root_cfg = self._root_config()
        cfg = self._eff_cfg(scope)
        instant = datetime.fromtimestamp(float(now), tz=_UTC) if isinstance(now, (int, float)) else (
            now.astimezone(_UTC) if isinstance(now, datetime) and now.tzinfo else (
                now.replace(tzinfo=_UTC) if isinstance(now, datetime) else datetime.now(_UTC)
            )
        )
        at = instant.timestamp()
        zone = resolve_zone(cfg.get("timezone"))
        local_now = instant.astimezone(zone)
        day = local_now.date().isoformat()
        in_quiet = is_in_quiet_hours(local_now, cfg.get("quiet_hours", ""))

        state = self.storage.get_state(scope)
        pending_list = self.commitments.list_commitments(scope, now=instant, include_closed=False, limit=30)
        all_commitments = self.commitments.list_commitments(scope, now=instant, include_closed=True, limit=50)
        hold_hours = int(cfg.get("commitment_hold_hours", 3))

        hold_commitment = None
        if hold_hours > 0:
            for item in pending_list:
                if item["effective_due_at"] > at and item["seconds_until"] <= hold_hours * 3600.0:
                    hold_commitment = item
                    break

        with self.storage.connect() as db:
            today_sent = int(
                db.execute(
                    "SELECT COUNT(*) FROM proactive_runs WHERE scope=? AND day=? AND state='sent' AND track='routine'",
                    (scope, day),
                ).fetchone()[0]
                or 0
            )
            latest = self._latest_real_message(db, scope, at)
            total_runs = int(
                db.execute("SELECT COUNT(*) FROM proactive_runs WHERE scope=?", (scope,)).fetchone()[0] or 0
            )
            p = max(1, int(page))
            ps = max(1, min(50, int(page_size)))
            run_rows = db.execute(
                """
                SELECT id, day, track, commitment_id, state, message, reason, attempted
                FROM proactive_runs
                WHERE scope=?
                ORDER BY attempted DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (scope, ps, (p - 1) * ps),
            ).fetchall()

        runs = []
        for r in run_rows:
            t_local = datetime.fromtimestamp(float(r["attempted"]), tz=_UTC).astimezone(zone).strftime("%m-%d %H:%M")
            runs.append({
                "id": int(r["id"]),
                "day": r["day"],
                "track": r["track"],
                "commitment_id": r["commitment_id"],
                "state": r["state"],
                "message": r["message"],
                "reason": r["reason"],
                "attempted": float(r["attempted"]),
                "time_str": t_local,
            })

        platform_live = True if self._platform_running is None else bool(self._platform_running(scope))
        scope_on = is_scope_enabled(root_cfg, scope)
        sleep_muted_until = float(state.get("sleep_muted_until") or 0.0)
        unans = int(state.get("unanswered_count") or 0)
        max_unans = int(cfg.get("max_unanswered", 3))
        daily_max = int(cfg.get("daily_max", 4))

        if not is_platform_enabled(root_cfg, scope_platform_id(scope)):
            status_code, status_text = "platform_disabled", "当前机器人开关未开启"
        elif scope not in configured_private_scopes(root_cfg):
            status_code, status_text = "disabled", "不在私聊白名单"
        elif not scope_on:
            status_code, status_text = "scope_paused", "此好友已单独暂停"
        elif not platform_live:
            status_code, status_text = "platform_offline", "平台已停 / 离线"
        elif in_quiet:
            status_code, status_text = "quiet_hours", f"免打扰时段 ({cfg.get('quiet_hours')})"
        elif sleep_muted_until > at:
            mute_str = datetime.fromtimestamp(sleep_muted_until, tz=_UTC).astimezone(zone).strftime("%H:%M")
            status_code, status_text = "sleep_muted", f"夜间晚安静默至 {mute_str}"
        elif hold_commitment is not None:
            mins_left = max(1, int(round(hold_commitment["seconds_until"] / 60.0)))
            status_code = "commitment_hold"
            status_text = f"距约定《{hold_commitment['summary']}》仅剩 {mins_left} 分钟，日常主动暂避"
        elif latest is None:
            status_code, status_text = "blank_session", "空白会话，等待首条真实聊天"
        elif unans >= max_unans:
            status_code, status_text = "max_unanswered", f"连续未回复已达上限 ({unans}/{max_unans})"
        elif today_sent >= daily_max:
            status_code, status_text = "daily_max", f"今日日常次数已满 ({today_sent}/{daily_max})"
        else:
            status_code, status_text = "active", "正常监测中"

        next_r = float(state.get("next_routine_at") or 0.0)
        next_r_str = (
            datetime.fromtimestamp(next_r, tz=_UTC).astimezone(zone).strftime("%m-%d %H:%M")
            if next_r > at
            else "窗口已就绪"
        )

        return {
            "scope": scope,
            "enabled": scope_on,
            "platform_running": platform_live,
            "status_code": status_code,
            "status_text": status_text,
            "in_quiet_hours": in_quiet,
            "sleep_muted_until": sleep_muted_until,
            "hold_commitment": hold_commitment,
            "today_routine_sent": today_sent,
            "daily_max": daily_max,
            "unanswered_count": unans,
            "max_unanswered": max_unans,
            "next_routine_at": next_r,
            "next_routine_str": next_r_str,
            "pending_commitments": pending_list,
            "commitments": all_commitments,
            "sync_cursor": self.commitments.get_cursor(scope),
            "runs": runs,
            "total_runs": total_runs,
        }
