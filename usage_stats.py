"""Zero-extra-cost LLM token and prompt-cache usage extractor and SQLite statistics."""
from __future__ import annotations

import time
from typing import Any

if __package__:
    from .storage import Storage
else:
    from storage import Storage


def _safe_int(val: Any) -> int:
    try:
        if val is None or isinstance(val, bool):
            return 0
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _read_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def extract_llm_usage(response: Any) -> dict[str, Any]:
    """Extract input/cached/output token counts across AstrBot/OpenAI/DeepSeek/Gemini/Anthropic."""
    out: dict[str, Any] = {
        "input_other": 0,
        "input_cached": 0,
        "output": 0,
        "usage_reported": False,
        "model_name": "",
    }
    if response is None:
        return out
    try:
        raw = getattr(response, "raw_completion", None)
        if raw is not None:
            model_name = _read_attr_or_key(raw, "model", "") or _read_attr_or_key(raw, "model_version", "")
            if isinstance(model_name, str):
                out["model_name"] = model_name.strip()[:120]

        usage = getattr(response, "usage", None)
        if usage is not None:
            in_other = _safe_int(_read_attr_or_key(usage, "input_other", 0))
            in_cached = _safe_int(_read_attr_or_key(usage, "input_cached", 0))
            out_tok = _safe_int(_read_attr_or_key(usage, "output", 0))
            if (in_other + in_cached + out_tok) > 0:
                out.update(
                    input_other=in_other,
                    input_cached=in_cached,
                    output=out_tok,
                    usage_reported=True,
                )

        if raw is not None:
            raw_usage = _read_attr_or_key(raw, "usage", None) or _read_attr_or_key(raw, "usage_metadata", None)
            if raw_usage is not None:
                prompt_tok = _safe_int(
                    _read_attr_or_key(raw_usage, "prompt_tokens", None)
                    or _read_attr_or_key(raw_usage, "input_tokens", None)
                    or _read_attr_or_key(raw_usage, "prompt_token_count", None)
                )
                comp_tok = _safe_int(
                    _read_attr_or_key(raw_usage, "completion_tokens", None)
                    or _read_attr_or_key(raw_usage, "output_tokens", None)
                    or _read_attr_or_key(raw_usage, "candidates_token_count", None)
                )
                details = (
                    _read_attr_or_key(raw_usage, "prompt_tokens_details", None)
                    or _read_attr_or_key(raw_usage, "input_tokens_details", None)
                )
                cached_tok = _safe_int(
                    _read_attr_or_key(details, "cached_tokens", None)
                    or _read_attr_or_key(raw_usage, "prompt_cache_hit_tokens", None)
                    or _read_attr_or_key(raw_usage, "cached_content_token_count", None)
                    or _read_attr_or_key(raw_usage, "cache_read_input_tokens", None)
                )
                if not out["usage_reported"] and (prompt_tok + comp_tok + cached_tok) > 0:
                    has_anthropic_cache = _read_attr_or_key(raw_usage, "cache_read_input_tokens", None) is not None
                    has_prompt_tokens = _read_attr_or_key(raw_usage, "prompt_tokens", None) is not None
                    if has_anthropic_cache and not has_prompt_tokens:
                        in_other_raw = prompt_tok
                    else:
                        in_other_raw = max(0, prompt_tok - cached_tok)
                    out.update(
                        input_other=in_other_raw,
                        input_cached=cached_tok,
                        output=comp_tok,
                        usage_reported=True,
                    )
                elif out["usage_reported"] and out["input_cached"] == 0 and cached_tok > 0:
                    total_in = out["input_other"] + out["input_cached"]
                    out["input_cached"] = cached_tok
                    if cached_tok <= total_in:
                        out["input_other"] = max(0, total_in - cached_tok)
    except Exception:
        pass
    return out


class UsageStats:
    """SQLite-backed LLM call and prompt-cache hit statistics store."""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def record(
        self,
        purpose: str,
        *,
        provider_id: str = "",
        model_name: str = "",
        scope: str = "",
        is_fallback: bool = False,
        status: str = "ok",
        input_other: int = 0,
        input_cached: int = 0,
        output_tokens: int = 0,
        usage_reported: bool = False,
        latency_ms: int = 0,
        error_type: str = "",
        created_at: float | None = None,
    ) -> int:
        ts = time.time() if created_at is None else float(created_at)
        with self.storage.connect() as db:
            cur = db.execute(
                """
                INSERT INTO model_usage_logs(
                    created_at, scope, purpose, provider_id, model_name, is_fallback,
                    status, input_other, input_cached, output_tokens, usage_reported,
                    latency_ms, error_type
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    str(scope or ""),
                    str(purpose or "unknown")[:64],
                    str(provider_id or "")[:120],
                    str(model_name or "")[:120],
                    1 if is_fallback else 0,
                    str(status or "ok")[:32],
                    max(0, int(input_other)),
                    max(0, int(input_cached)),
                    max(0, int(output_tokens)),
                    1 if usage_reported else 0,
                    max(0, int(latency_ms)),
                    str(error_type or "")[:64],
                ),
            )
            return int(cur.lastrowid)

    def summary(
        self,
        *,
        days: int = 7,
        scope: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        window_days = max(0, int(days))
        cutoff = (ts - window_days * 86400.0) if window_days > 0 else 0.0

        where_parts = ["created_at>=?"]
        params: list[Any] = [cutoff]
        if scope:
            where_parts.append("scope=?")
            params.append(scope)
        where_sql = " AND ".join(where_parts)

        with self.storage.connect() as db:
            totals_row = db.execute(
                f"""
                SELECT
                    COUNT(*) AS calls,
                    SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok_calls,
                    SUM(CASE WHEN status!='ok' THEN 1 ELSE 0 END) AS err_calls,
                    COALESCE(SUM(input_other), 0) AS input_other,
                    COALESCE(SUM(input_cached), 0) AS input_cached,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
                FROM model_usage_logs
                WHERE {where_sql}
                """,
                params,
            ).fetchone()

            purpose_rows = db.execute(
                f"""
                SELECT
                    purpose,
                    COUNT(*) AS calls,
                    SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok_calls,
                    COALESCE(SUM(input_other), 0) AS input_other,
                    COALESCE(SUM(input_cached), 0) AS input_cached,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens
                FROM model_usage_logs
                WHERE {where_sql}
                GROUP BY purpose
                ORDER BY calls DESC, purpose ASC
                """,
                params,
            ).fetchall()

            model_rows = db.execute(
                f"""
                SELECT
                    COALESCE(NULLIF(model_name, ''), NULLIF(provider_id, ''), '(默认会话模型)') AS model_label,
                    COUNT(*) AS calls,
                    SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok_calls,
                    COALESCE(SUM(input_other), 0) AS input_other,
                    COALESCE(SUM(input_cached), 0) AS input_cached,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens
                FROM model_usage_logs
                WHERE {where_sql}
                GROUP BY model_label
                ORDER BY calls DESC, model_label ASC
                """,
                params,
            ).fetchall()

            recent_rows = db.execute(
                f"""
                SELECT id, created_at, scope, purpose, provider_id, model_name, is_fallback,
                       status, input_other, input_cached, output_tokens, latency_ms, error_type
                FROM model_usage_logs
                WHERE {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT 30
                """,
                params,
            ).fetchall()

        in_other = int(totals_row["input_other"] or 0)
        in_cached = int(totals_row["input_cached"] or 0)
        total_in = in_other + in_cached
        hit_rate = round((in_cached / total_in), 4) if total_in > 0 else 0.0

        by_purpose = []
        for r in purpose_rows:
            po, pc = int(r["input_other"] or 0), int(r["input_cached"] or 0)
            pt = po + pc
            by_purpose.append({
                "purpose": r["purpose"],
                "calls": int(r["calls"] or 0),
                "ok_calls": int(r["ok_calls"] or 0),
                "input_other": po,
                "input_cached": pc,
                "output_tokens": int(r["output_tokens"] or 0),
                "cache_hit_rate": round(pc / pt, 4) if pt > 0 else 0.0,
            })

        by_model = []
        for r in model_rows:
            mo, mc = int(r["input_other"] or 0), int(r["input_cached"] or 0)
            mt = mo + mc
            by_model.append({
                "model": r["model_label"],
                "calls": int(r["calls"] or 0),
                "ok_calls": int(r["ok_calls"] or 0),
                "input_other": mo,
                "input_cached": mc,
                "output_tokens": int(r["output_tokens"] or 0),
                "cache_hit_rate": round(mc / mt, 4) if mt > 0 else 0.0,
            })

        recent = [dict(r) for r in recent_rows]
        return {
            "days": window_days,
            "scope": scope,
            "calls": int(totals_row["calls"] or 0),
            "ok_calls": int(totals_row["ok_calls"] or 0),
            "err_calls": int(totals_row["err_calls"] or 0),
            "input_other": in_other,
            "input_cached": in_cached,
            "input_total": total_in,
            "output_tokens": int(totals_row["output_tokens"] or 0),
            "cache_hit_rate": hit_rate,
            "avg_latency_ms": int(round(float(totals_row["avg_latency_ms"] or 0))),
            "by_purpose": by_purpose,
            "by_model": by_model,
            "recent": recent,
        }

    def clear(self, *, days_older_than: int = 0, now: float | None = None) -> int:
        ts = time.time() if now is None else float(now)
        with self.storage.connect() as db:
            if int(days_older_than) <= 0:
                return db.execute("DELETE FROM model_usage_logs").rowcount
            cutoff = ts - int(days_older_than) * 86400.0
            return db.execute("DELETE FROM model_usage_logs WHERE created_at<?", (cutoff,)).rowcount
