"""Incremental commitment extraction, anti-loop cursoring, 4-guardrail deferrals, and queries."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
import re
import time
from typing import Any

if __package__:
    from .prompts import (
        COMMITMENT_EXTRACT_SYSTEM_PROMPT,
        build_commitment_extract_prompt,
        parse_commitment_extract_response,
    )
    from .scope_config import resolve_zone
    from .storage import Storage
else:
    from prompts import (
        COMMITMENT_EXTRACT_SYSTEM_PROMPT,
        build_commitment_extract_prompt,
        parse_commitment_extract_response,
    )
    from scope_config import resolve_zone
    from storage import Storage

_UTC = timezone.utc
_CLOCK_RE = re.compile(r"(\d{1,2}):(\d{2})")
_FULL_DT_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?$")
_MD_DT_RE = re.compile(r"^(\d{1,2})-(\d{1,2})[T\s](\d{1,2}):(\d{2})$")

UPCOMING_COMMITMENTS_SQL = """
SELECT * FROM commitments
WHERE scope=? AND status='pending'
  AND grace_until>?
  AND (due_at>? OR (next_check_at IS NOT NULL AND next_check_at>?))
ORDER BY COALESCE(
    CASE WHEN next_check_at IS NOT NULL AND next_check_at > due_at
         THEN next_check_at ELSE due_at END,
    due_at
) ASC, id ASC
LIMIT ?
"""


def _instant(now: float | datetime | None) -> datetime:
    if isinstance(now, datetime):
        return now.astimezone(_UTC) if now.tzinfo else now.replace(tzinfo=_UTC)
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts, tz=_UTC)


def parse_clock_minutes(raw: Any) -> int | None:
    m = _CLOCK_RE.fullmatch(str(raw or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return hh * 60 + mm


def parse_due_datetime(raw: Any, local_now: datetime) -> datetime | None:
    """Parse ISO/local datetime or HH:MM into a timezone-aware local datetime."""
    text = str(raw or "").strip()
    if not text:
        return None
    zone = local_now.tzinfo or _UTC

    m = _FULL_DT_RE.fullmatch(text)
    if m:
        try:
            year, month, day, hh, mm = (int(m.group(i)) for i in range(1, 6))
            ss = int(m.group(6) or 0)
            return datetime(year, month, day, hh, mm, ss, tzinfo=zone)
        except ValueError:
            return None

    m = _MD_DT_RE.fullmatch(text)
    if m:
        try:
            month, day, hh, mm = (int(m.group(i)) for i in range(1, 5))
            cand = datetime(local_now.year, month, day, hh, mm, tzinfo=zone)
            if cand < local_now - timedelta(days=180):
                cand = cand.replace(year=local_now.year + 1)
            return cand
        except ValueError:
            return None

    mins = parse_clock_minutes(text)
    if mins is not None:
        cand = local_now.replace(hour=mins // 60, minute=mins % 60, second=0, microsecond=0)
        if cand <= local_now - timedelta(minutes=5):
            cand = cand + timedelta(days=1)
        return cand

    return None


def compute_defer_result(
    row: dict[str, Any],
    *,
    skip_action: str,
    defer_minutes: Any,
    defer_to: str,
    reason: str,
    local_now: datetime,
) -> dict[str, Any]:
    """Apply the 4 deferral guardrails (cancel / max-3 expire / [5m, 18h] clamp / 36h grace cap)."""
    at = local_now.timestamp()
    zone = local_now.tzinfo or _UTC
    clean_reason = (str(reason or "").strip() or "模型判定暂不适合发送")[:180]

    if str(skip_action or "").strip().lower() == "cancel":
        return {"action": "cancelled", "status": "cancelled", "reason": clean_reason}

    prev_count = int(row.get("defer_count") or 0)
    if prev_count >= 3:
        return {
            "action": "expired",
            "status": "expired",
            "defer_count": prev_count,
            "reason": clean_reason,
        }

    target_ts: float | None = None
    mins = parse_clock_minutes(defer_to)
    if mins is not None:
        cand = local_now.replace(hour=mins // 60, minute=mins % 60, second=0, microsecond=0)
        if cand <= local_now + timedelta(minutes=2):
            cand = cand + timedelta(days=1)
        target_ts = cand.astimezone(_UTC).timestamp()

    if target_ts is None and defer_minutes is not None and not isinstance(defer_minutes, bool):
        try:
            dm = float(defer_minutes)
            if dm > 0:
                target_ts = at + dm * 60.0
        except (TypeError, ValueError):
            target_ts = None

    if target_ts is None:
        target_ts = at + 15 * 60.0

    min_ts = at + 5 * 60.0
    max_ts = at + 18 * 3600.0
    next_check_at = max(min_ts, min(max_ts, float(target_ts)))

    created_at = float(row.get("created_at") or at)
    max_lifetime = created_at + 36 * 3600.0
    new_grace = float(row["grace_until"])
    if next_check_at >= new_grace:
        new_grace = min(max_lifetime, max(new_grace, next_check_at + 2 * 3600.0))
        if next_check_at >= new_grace:
            if new_grace <= min_ts:
                return {
                    "action": "expired",
                    "status": "expired",
                    "defer_count": prev_count,
                    "reason": clean_reason,
                }
            next_check_at = max(min_ts, new_grace - 300.0)

    new_count = prev_count + 1
    next_str = datetime.fromtimestamp(next_check_at, tz=_UTC).astimezone(zone).strftime("%m-%d %H:%M")
    return {
        "action": "deferred",
        "defer_count": new_count,
        "next_check_at": next_check_at,
        "next_check_str": next_str,
        "grace_until": new_grace,
        "reason": clean_reason,
    }


def _summary_overlap(a: str, b: str) -> bool:
    sa = "".join(ch for ch in str(a or "").casefold() if ch.isalnum())
    sb = "".join(ch for ch in str(b or "").casefold() if ch.isalnum())
    if not sa or not sb:
        return False
    if sa == sb or sa in sb or sb in sa:
        return True
    common = len(set(sa) & set(sb))
    return (common / max(1, min(len(set(sa)), len(set(sb))))) >= 0.6


class CommitmentManager:
    """Manages conversation delta cursors, LLM extraction, CRUD, and deferrals."""

    def __init__(
        self,
        storage: Storage,
        config_getter: Callable[[str], dict[str, Any]],
        llm_caller: Callable[..., Awaitable[str]] | None = None,
    ) -> None:
        self.storage = storage
        self._config = config_getter
        self._llm = llm_caller

    def _local(self, cfg: dict[str, Any], instant: datetime) -> tuple[datetime, Any]:
        zone = resolve_zone(cfg.get("timezone"))
        return instant.astimezone(zone), zone

    def get_cursor(self, scope: str) -> dict[str, Any]:
        with self.storage.connect() as db:
            row = db.execute("SELECT * FROM sync_cursors WHERE scope=?", (scope,)).fetchone()
        if row is None:
            return {
                "scope": scope,
                "last_msg_id": 0,
                "last_sync_at": 0.0,
                "last_status": "",
                "last_summary": "",
            }
        return dict(row)

    def has_pending_delta(self, scope: str, *, now: float | datetime | None = None) -> dict[str, Any]:
        """Check un-scanned non-proactive messages and debounce readiness."""
        instant = _instant(now)
        at = instant.timestamp()
        cfg = self._config(scope)
        cursor = self.get_cursor(scope)
        last_id = int(cursor.get("last_msg_id") or 0)
        with self.storage.connect() as db:
            row = db.execute(
                """
                SELECT COUNT(*) AS cnt, MIN(at) AS first_at, MAX(at) AS last_at, MAX(id) AS max_id
                FROM chat_messages
                WHERE scope=? AND id>? AND source!='proactive_reply' AND is_non_text=0 AND TRIM(text)!=''
                """,
                (scope, last_id),
            ).fetchone()
        cnt = int(row["cnt"] or 0) if row else 0
        if cnt <= 0:
            return {
                "pending": False,
                "count": 0,
                "first_at": 0.0,
                "last_at": 0.0,
                "max_id": last_id,
                "ready_for_sync": False,
            }
        first_at = float(row["first_at"] or at)
        last_at = float(row["last_at"] or at)
        debounce = int(cfg.get("commitment_sync_debounce_seconds", 90))
        max_wait = int(cfg.get("commitment_sync_max_wait_seconds", 300))
        ready = (at - last_at) >= debounce or (at - first_at) >= max_wait
        return {
            "pending": True,
            "count": cnt,
            "first_at": first_at,
            "last_at": last_at,
            "max_id": int(row["max_id"] or last_id),
            "ready_for_sync": ready,
        }

    def expire_commitments(self, scope: str | None = None, *, now: float | datetime | None = None) -> int:
        at = _instant(now).timestamp()
        with self.storage.connect() as db:
            if scope:
                cur = db.execute(
                    """
                    UPDATE commitments
                    SET status='expired', updated_at=?, last_reason='超过宽限期自动过期'
                    WHERE scope=? AND status='pending' AND grace_until<=?
                    """,
                    (at, scope, at),
                )
            else:
                cur = db.execute(
                    """
                    UPDATE commitments
                    SET status='expired', updated_at=?, last_reason='超过宽限期自动过期'
                    WHERE status='pending' AND grace_until<=?
                    """,
                    (at, at),
                )
            return int(cur.rowcount)

    @staticmethod
    def _format_row(row: Any, *, zone: Any, now_ts: float) -> dict[str, Any]:
        due_ts = float(row["due_at"])
        grace_ts = float(row["grace_until"])
        next_check_ts = float(row["next_check_at"] or 0.0)
        eff_due = max(due_ts, next_check_ts)
        due_local = datetime.fromtimestamp(due_ts, tz=_UTC).astimezone(zone)
        grace_local = datetime.fromtimestamp(grace_ts, tz=_UTC).astimezone(zone)
        eff_local = datetime.fromtimestamp(eff_due, tz=_UTC).astimezone(zone)
        is_deferred = row["status"] == "pending" and next_check_ts > now_ts
        is_due = (
            row["status"] == "pending"
            and eff_due <= now_ts < grace_ts
        )
        return {
            "id": int(row["id"]),
            "scope": row["scope"],
            "kind": row["kind"],
            "summary": row["summary"],
            "context": row["context"],
            "due_at": due_ts,
            "due_str": due_local.strftime("%m-%d %H:%M"),
            "due_iso": due_local.strftime("%Y-%m-%d %H:%M"),
            "effective_due_at": eff_due,
            "effective_due_str": eff_local.strftime("%m-%d %H:%M"),
            "grace_until": grace_ts,
            "grace_str": grace_local.strftime("%m-%d %H:%M"),
            "next_check_at": next_check_ts,
            "next_check_str": eff_local.strftime("%m-%d %H:%M") if is_deferred else "",
            "defer_count": int(row["defer_count"] or 0),
            "time_precision": str(row["time_precision"] or "estimated"),
            "bypass_quiet_hours": bool(row["bypass_quiet_hours"]),
            "status": row["status"],
            "source": row["source"],
            "last_reason": row["last_reason"] or "",
            "is_due": is_due,
            "is_deferred": is_deferred,
            "seconds_until": round(max(0.0, eff_due - now_ts), 1),
            "hours_until": round(max(0.0, (eff_due - now_ts) / 3600.0), 2),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def list_commitments(
        self,
        scope: str,
        *,
        now: float | datetime | None = None,
        include_closed: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        instant = _instant(now)
        self.expire_commitments(scope, now=instant)
        cfg = self._config(scope)
        _, zone = self._local(cfg, instant)
        now_ts = instant.timestamp()
        with self.storage.connect() as db:
            if include_closed:
                rows = db.execute(
                    """
                    SELECT * FROM commitments
                    WHERE scope=?
                    ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, due_at ASC, id DESC
                    LIMIT ?
                    """,
                    (scope, max(1, int(limit))),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM commitments
                    WHERE scope=? AND status='pending'
                    ORDER BY MAX(due_at, next_check_at) ASC, id ASC
                    LIMIT ?
                    """,
                    (scope, max(1, int(limit))),
                ).fetchall()
        return [self._format_row(r, zone=zone, now_ts=now_ts) for r in rows]

    def due_commitments(self, scope: str, *, now: float | datetime | None = None) -> list[dict[str, Any]]:
        instant = _instant(now)
        self.expire_commitments(scope, now=instant)
        cfg = self._config(scope)
        _, zone = self._local(cfg, instant)
        now_ts = instant.timestamp()
        with self.storage.connect() as db:
            rows = db.execute(
                """
                SELECT * FROM commitments
                WHERE scope=? AND status='pending'
                  AND due_at<=? AND grace_until>?
                  AND (next_check_at IS NULL OR next_check_at<=?)
                ORDER BY due_at ASC, id ASC
                """,
                (scope, now_ts, now_ts, now_ts),
            ).fetchall()
        return [self._format_row(r, zone=zone, now_ts=now_ts) for r in rows]

    def upcoming_commitments(
        self,
        scope: str,
        *,
        now: float | datetime | None = None,
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        instant = _instant(now)
        self.expire_commitments(scope, now=instant)
        cfg = self._config(scope)
        _, zone = self._local(cfg, instant)
        now_ts = instant.timestamp()
        with self.storage.connect() as db:
            rows = db.execute(
                UPCOMING_COMMITMENTS_SQL,
                (scope, now_ts, now_ts, now_ts, max(1, int(limit))),
            ).fetchall()
        out = []
        for r in rows:
            item = self._format_row(r, zone=zone, now_ts=now_ts)
            item["due_local"] = item["effective_due_str"]
            out.append(item)
        return out

    def add_manual_commitment(
        self,
        scope: str,
        summary: str,
        *,
        due_iso: str = "",
        due_minutes: Any = None,
        context: str = "",
        kind: str = "callback",
        bypass_quiet_hours: bool = False,
        time_precision: str = "exact",
        grace_minutes: int = 120,
        now: float | datetime | None = None,
    ) -> dict[str, Any] | None:
        clean_summary = str(summary or "").strip()[:120]
        if not clean_summary:
            return None
        instant = _instant(now)
        at = instant.timestamp()
        cfg = self._config(scope)
        local_now, zone = self._local(cfg, instant)

        due_ts: float | None = None
        if due_iso:
            dt = parse_due_datetime(due_iso, local_now)
            if dt is not None:
                due_ts = dt.astimezone(_UTC).timestamp()
        elif due_minutes is not None and not isinstance(due_minutes, bool):
            try:
                mins = float(due_minutes)
                if mins > 0:
                    due_ts = at + mins * 60.0
            except (TypeError, ValueError):
                due_ts = None

        if due_ts is None:
            return None

        clean_kind = kind if kind in ("callback", "reminder", "follow_up") else "callback"
        clean_prec = "exact" if time_precision == "exact" else "estimated"
        grace_until = due_ts + max(15, min(720, int(grace_minutes))) * 60.0
        with self.storage.connect() as db:
            cur = db.execute(
                """
                INSERT INTO commitments(
                    scope, kind, summary, context, due_at, grace_until, next_check_at,
                    defer_count, time_precision, bypass_quiet_hours, status, source,
                    last_reason, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 'pending', 'manual', '', ?, ?)
                """,
                (
                    scope,
                    clean_kind,
                    clean_summary,
                    str(context or "").strip()[:240],
                    due_ts,
                    grace_until,
                    clean_prec,
                    1 if bypass_quiet_hours else 0,
                    at,
                    at,
                ),
            )
            cid = int(cur.lastrowid)
            row = db.execute("SELECT * FROM commitments WHERE id=?", (cid,)).fetchone()
        return self._format_row(row, zone=zone, now_ts=at) if row else None

    def update_commitment(
        self,
        scope: str,
        cid: int,
        *,
        summary: str | None = None,
        due_iso: str | None = None,
        status: str | None = None,
        postpone_minutes: Any = None,
        bypass_quiet_hours: bool | None = None,
        time_precision: str | None = None,
        reason: str = "",
        now: float | datetime | None = None,
    ) -> bool:
        instant = _instant(now)
        at = instant.timestamp()
        cfg = self._config(scope)
        local_now, _ = self._local(cfg, instant)

        with self.storage.connect() as db:
            row = db.execute(
                "SELECT * FROM commitments WHERE id=? AND scope=?",
                (int(cid), scope),
            ).fetchone()
            if row is None:
                return False
            new_summary = str(summary).strip()[:120] if summary else row["summary"]
            new_due = float(row["due_at"])
            new_grace = float(row["grace_until"])
            new_next_check = float(row["next_check_at"] or 0.0)
            new_status = str(row["status"])
            new_bypass = int(row["bypass_quiet_hours"] or 0)
            new_prec = str(row["time_precision"] or "estimated")

            if due_iso:
                dt = parse_due_datetime(due_iso, local_now)
                if dt is None:
                    return False
                new_due = dt.astimezone(_UTC).timestamp()
                new_grace = max(new_grace, new_due + 7200.0)
                new_next_check = 0.0

            if postpone_minutes is not None and not isinstance(postpone_minutes, bool):
                try:
                    pm = max(1.0, float(postpone_minutes))
                except (TypeError, ValueError):
                    return False
                base = max(at, new_due, new_next_check)
                new_next_check = base + pm * 60.0
                if new_next_check >= new_grace:
                    new_grace = new_next_check + 7200.0

            if status in ("pending", "fulfilled", "cancelled", "expired"):
                new_status = status
            elif status == "completed":
                new_status = "fulfilled"

            if bypass_quiet_hours is not None:
                new_bypass = 1 if bypass_quiet_hours else 0
            if time_precision in ("exact", "estimated"):
                new_prec = time_precision

            db.execute(
                """
                UPDATE commitments
                SET summary=?, due_at=?, grace_until=?, next_check_at=?, status=?,
                    bypass_quiet_hours=?, time_precision=?, last_reason=?, updated_at=?
                WHERE id=? AND scope=?
                """,
                (
                    new_summary,
                    new_due,
                    new_grace,
                    new_next_check,
                    new_status,
                    new_bypass,
                    new_prec,
                    str(reason or row["last_reason"] or "")[:180],
                    at,
                    int(cid),
                    scope,
                ),
            )
            return True

    def defer_commitment(
        self,
        scope: str,
        cid: int,
        *,
        skip_action: str = "defer",
        defer_minutes: Any = None,
        defer_to: str = "",
        reason: str = "",
        now: float | datetime | None = None,
    ) -> dict[str, Any]:
        instant = _instant(now)
        at = instant.timestamp()
        cfg = self._config(scope)
        local_now, _ = self._local(cfg, instant)

        with self.storage.connect() as db:
            row = db.execute(
                "SELECT * FROM commitments WHERE id=? AND scope=? AND status='pending'",
                (int(cid), scope),
            ).fetchone()
            if row is None:
                return {"action": "missing"}
            res = compute_defer_result(
                dict(row),
                skip_action=skip_action,
                defer_minutes=defer_minutes,
                defer_to=defer_to,
                reason=reason,
                local_now=local_now,
            )
            if res["action"] in ("cancelled", "expired"):
                db.execute(
                    """
                    UPDATE commitments
                    SET status=?, last_reason=?, updated_at=?
                    WHERE id=? AND scope=?
                    """,
                    (res["status"], res["reason"], at, int(cid), scope),
                )
            else:
                db.execute(
                    """
                    UPDATE commitments
                    SET defer_count=?, next_check_at=?, grace_until=?, last_reason=?, updated_at=?
                    WHERE id=? AND scope=?
                    """,
                    (
                        res["defer_count"],
                        res["next_check_at"],
                        res["grace_until"],
                        res["reason"],
                        at,
                        int(cid),
                        scope,
                    ),
                )
            return res

    def postpone_past_quiet_hours(
        self,
        scope: str,
        cid: int,
        target_ts: float,
        *,
        reason: str = "免打扰时段顺延至结束后",
        now: float | datetime | None = None,
    ) -> bool:
        """Postpone a commitment past quiet hours without consuming defer_count."""
        at = _instant(now).timestamp()
        with self.storage.connect() as db:
            row = db.execute(
                "SELECT * FROM commitments WHERE id=? AND scope=? AND status='pending'",
                (int(cid), scope),
            ).fetchone()
            if row is None:
                return False
            new_next = max(float(target_ts), at + 60.0)
            max_life = float(row["created_at"]) + 48 * 3600.0
            new_grace = max(float(row["grace_until"]), min(max_life, new_next + 7200.0))
            db.execute(
                """
                UPDATE commitments
                SET next_check_at=?, grace_until=?, last_reason=?, updated_at=?
                WHERE id=? AND scope=?
                """,
                (new_next, new_grace, str(reason)[:180], at, int(cid), scope),
            )
            return True

    def mark_fulfilled(
        self,
        scope: str,
        cid: int,
        *,
        reason: str = "已自然回拨履约",
        now: float | datetime | None = None,
    ) -> bool:
        at = _instant(now).timestamp()
        with self.storage.connect() as db:
            cur = db.execute(
                """
                UPDATE commitments
                SET status='fulfilled', last_reason=?, updated_at=?
                WHERE id=? AND scope=? AND status='pending'
                """,
                (str(reason)[:180], at, int(cid), scope),
            )
            return cur.rowcount > 0

    async def sync_scope(
        self,
        scope: str,
        *,
        now: float | datetime | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Incrementally extract commitment changes from unread real messages."""
        instant = _instant(now)
        at = instant.timestamp()
        cfg = self._config(scope)
        if not cfg.get("commitment_enabled", True):
            return {"ok": False, "status": "disabled", "summary": "约定提取已关闭"}
        if self._llm is None:
            return {"ok": False, "status": "no_llm", "summary": "未配置提取模型调用器"}

        delta = self.has_pending_delta(scope, now=instant)
        if not delta["pending"]:
            return {"ok": True, "status": "no_delta", "summary": "无新增对话"}
        if not force and not delta["ready_for_sync"]:
            return {"ok": True, "status": "debouncing", "summary": "等待聊天停顿防抖"}

        token = self.storage.acquire_claim("sync", scope, ttl_seconds=120.0, now=at)
        if token is None:
            return {"ok": True, "status": "busy", "summary": "已有同步任务进行中"}

        try:
            cursor = self.get_cursor(scope)
            last_id = int(cursor.get("last_msg_id") or 0)
            local_now, zone = self._local(cfg, instant)

            with self.storage.connect() as db:
                bg_rows = db.execute(
                    """
                    SELECT id, role, text, at FROM chat_messages
                    WHERE scope=? AND id<=? AND is_non_text=0 AND TRIM(text)!=''
                    ORDER BY id DESC LIMIT 8
                    """,
                    (scope, last_id),
                ).fetchall()
                new_rows = db.execute(
                    """
                    SELECT id, role, text, at FROM chat_messages
                    WHERE scope=? AND id>? AND source!='proactive_reply'
                      AND is_non_text=0 AND TRIM(text)!=''
                    ORDER BY id ASC LIMIT 24
                    """,
                    (scope, last_id),
                ).fetchall()

            if not new_rows:
                return {"ok": True, "status": "no_delta", "summary": "无新增可扫描消息"}

            max_scanned_id = max(int(r["id"]) for r in new_rows)
            bg_ctx = [
                {
                    "role": r["role"],
                    "time": datetime.fromtimestamp(float(r["at"]), tz=_UTC).astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                    "text": str(r["text"])[:320],
                }
                for r in reversed(bg_rows)
            ]
            new_ctx = [
                {
                    "role": r["role"],
                    "time": datetime.fromtimestamp(float(r["at"]), tz=_UTC).astimezone(zone).strftime("%Y-%m-%d %H:%M"),
                    "text": str(r["text"])[:400],
                }
                for r in new_rows
            ]

            open_items = [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "summary": item["summary"],
                    "due_iso": item["due_iso"],
                    "context": item["context"],
                    "time_precision": item["time_precision"],
                    "bypass_quiet_hours": item["bypass_quiet_hours"],
                }
                for item in self.list_commitments(scope, now=instant, include_closed=False, limit=20)
            ]

            prompt = build_commitment_extract_prompt(
                local_now=local_now,
                tz_name=str(cfg.get("timezone") or "Asia/Shanghai"),
                open_commitments=open_items,
                background_context=bg_ctx,
                new_messages=new_ctx,
                quiet_hours=str(cfg.get("quiet_hours") or ""),
                max_horizon_hours=int(cfg.get("commitment_max_horizon_hours", 48)),
            )

            raw = await self._llm(
                scope=scope,
                purpose="commitment_extract",
                prompt=prompt,
                system_prompt=COMMITMENT_EXTRACT_SYSTEM_PROMPT,
                timeout=int(cfg.get("llm_timeout_seconds", 60)),
                max_tokens=1024,
            )
            parsed = parse_commitment_extract_response(raw)
            if parsed is None:
                with self.storage.connect() as db:
                    db.execute(
                        """
                        INSERT INTO sync_cursors(scope, last_msg_id, last_sync_at, last_status, last_summary)
                        VALUES(?, ?, ?, 'parse_error', '模型输出解析失败，等待下次重试')
                        ON CONFLICT(scope) DO UPDATE SET
                            last_sync_at=excluded.last_sync_at,
                            last_status=excluded.last_status,
                            last_summary=excluded.last_summary
                        """,
                        (scope, last_id, at),
                    )
                return {"ok": False, "status": "parse_error", "summary": "提取结果 JSON 解析失败"}

            horizon_sec = max(1, int(cfg.get("commitment_max_horizon_hours", 48))) * 3600.0
            added, updated, cancelled, completed = self._apply_extract_result(
                scope,
                parsed,
                local_now=local_now,
                at=at,
                horizon_sec=horizon_sec,
            )

            with self.storage.connect() as db:
                db.execute(
                    """
                    INSERT INTO sync_cursors(scope, last_msg_id, last_sync_at, last_status, last_summary)
                    VALUES(?, ?, ?, 'ok', ?)
                    ON CONFLICT(scope) DO UPDATE SET
                        last_msg_id=MAX(sync_cursors.last_msg_id, excluded.last_msg_id),
                        last_sync_at=excluded.last_sync_at,
                        last_status=excluded.last_status,
                        last_summary=excluded.last_summary
                    """,
                    (scope, max_scanned_id, at, parsed["summary"]),
                )

            return {
                "ok": True,
                "status": "ok",
                "summary": parsed["summary"],
                "added": added,
                "updated": updated,
                "cancelled": cancelled,
                "completed": completed,
                "last_msg_id": max_scanned_id,
            }
        finally:
            self.storage.release_claim("sync", scope, token)

    def _apply_extract_result(
        self,
        scope: str,
        parsed: dict[str, Any],
        *,
        local_now: datetime,
        at: float,
        horizon_sec: float,
    ) -> tuple[int, int, int, int]:
        added = updated = cancelled = completed = 0
        with self.storage.connect() as db:
            for item in parsed.get("commitments_cancel") or []:
                cur = db.execute(
                    """
                    UPDATE commitments
                    SET status='cancelled', last_reason=?, updated_at=?
                    WHERE id=? AND scope=? AND status='pending'
                    """,
                    (item["reason"] or "对话已取消", at, int(item["id"]), scope),
                )
                cancelled += int(cur.rowcount)

            for item in parsed.get("commitments_complete") or []:
                cur = db.execute(
                    """
                    UPDATE commitments
                    SET status='fulfilled', last_reason=?, updated_at=?
                    WHERE id=? AND scope=? AND status='pending'
                    """,
                    (item["reason"] or "双方已提前履约", at, int(item["id"]), scope),
                )
                completed += int(cur.rowcount)

            for item in parsed.get("commitments_update") or []:
                cid = int(item["id"])
                row = db.execute(
                    "SELECT * FROM commitments WHERE id=? AND scope=? AND status='pending'",
                    (cid, scope),
                ).fetchone()
                if row is None:
                    continue
                new_due = float(row["due_at"])
                new_grace = float(row["grace_until"])
                new_next = float(row["next_check_at"] or 0.0)
                if item.get("due_at"):
                    dt = parse_due_datetime(item["due_at"], local_now)
                    if dt is not None:
                        cand_ts = dt.astimezone(_UTC).timestamp()
                        if cand_ts <= at + horizon_sec:
                            new_due = cand_ts
                            new_grace = max(new_due + 7200.0, new_grace)
                            new_next = 0.0
                new_summary = item.get("summary") or row["summary"]
                new_prec = item.get("time_precision", row["time_precision"])
                new_bypass = (
                    1 if item["bypass_quiet_hours"] else 0
                    if "bypass_quiet_hours" in item
                    else int(row["bypass_quiet_hours"] or 0)
                )
                db.execute(
                    """
                    UPDATE commitments
                    SET summary=?, due_at=?, grace_until=?, next_check_at=?,
                        time_precision=?, bypass_quiet_hours=?, last_reason=?, updated_at=?
                    WHERE id=? AND scope=?
                    """,
                    (
                        new_summary,
                        new_due,
                        new_grace,
                        new_next,
                        new_prec,
                        new_bypass,
                        item.get("reason") or "对话改期",
                        at,
                        cid,
                        scope,
                    ),
                )
                updated += 1

            existing_pending = db.execute(
                "SELECT * FROM commitments WHERE scope=? AND status='pending'",
                (scope,),
            ).fetchall()

            for item in parsed.get("commitments_add") or []:
                dt = parse_due_datetime(item["due_at"], local_now)
                if dt is None:
                    continue
                due_ts = dt.astimezone(_UTC).timestamp()
                if due_ts < at - 180.0 or due_ts > at + horizon_sec:
                    continue
                grace_until = due_ts + int(item["grace_minutes"]) * 60.0

                dup_row = None
                for ex in existing_pending:
                    if abs(float(ex["due_at"]) - due_ts) <= 600.0 and _summary_overlap(ex["summary"], item["summary"]):
                        dup_row = ex
                        break

                if dup_row is not None:
                    db.execute(
                        """
                        UPDATE commitments
                        SET summary=?, context=?, due_at=?, grace_until=?,
                            time_precision=?, bypass_quiet_hours=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            item["summary"],
                            item["context"] or dup_row["context"],
                            due_ts,
                            max(float(dup_row["grace_until"]), grace_until),
                            item["time_precision"],
                            1 if item["bypass_quiet_hours"] else 0,
                            at,
                            int(dup_row["id"]),
                        ),
                    )
                    updated += 1
                else:
                    cur = db.execute(
                        """
                        INSERT INTO commitments(
                            scope, kind, summary, context, due_at, grace_until, next_check_at,
                            defer_count, time_precision, bypass_quiet_hours, status, source,
                            last_reason, created_at, updated_at
                        ) VALUES(?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 'pending', 'auto', '', ?, ?)
                        """,
                        (
                            scope,
                            item["kind"],
                            item["summary"],
                            item["context"],
                            due_ts,
                            grace_until,
                            item["time_precision"],
                            1 if item["bypass_quiet_hours"] else 0,
                            at,
                            at,
                        ),
                    )
                    new_row = db.execute("SELECT * FROM commitments WHERE id=?", (int(cur.lastrowid),)).fetchone()
                    if new_row is not None:
                        existing_pending.append(new_row)
                    added += 1

        return added, updated, cancelled, completed
