"""SQLite-backed reliability and usage telemetry for the canonical store."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import time
from typing import Any


class StoreTelemetryMixin:
    def role_recent_reliability(
        self,
        *,
        window_days: int = 7,
        prior_passed: float = 2.0,
        prior_total: float = 3.0,
        use_cache: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Compute Bayesian-smoothed per-role pass rate over recent worker dispatches.

        Non-host failures (daemon restart interruption, user cancellation, bad verify config,
        worktree prep errors, superseded runs) are strictly excluded.
        """
        days = max(1, int(window_days))
        p_pass = max(0.0, float(prior_passed))
        raw_pt = float(prior_total)
        p_tot = max(p_pass, raw_pt if raw_pt > 0 else 1.0, 1e-9)
        cache_key = (days, p_pass, p_tot)
        now_m = time.monotonic()
        with self._lock:
            gen_before = self._reliability_gen
            if use_cache:
                cached = self._reliability_cache.get(cache_key)
                if cached and (now_m - cached[0]) < 15.0:
                    return {r: dict(v) for r, v in cached[1].items()}

        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        # Coarse SQL lower bound with 1-day buffer for ±14h timezone safety; exact check below
        sql_floor = (cutoff - timedelta(days=1)).isoformat()
        excluded_reasons = frozenset((
            "headless_runner_interrupted",
            "task_cancelled",
            "verify_hook_config_invalid",
            "worktree_prepare_failed",
        ))
        from .store import _known_roles

        known = _known_roles()
        counts: dict[str, list[int]] = {r: [0, 0] for r in known}  # [passed, failed]
        with self._read() as conn:
            rows = conn.execute(
                "SELECT role, status, reason_code, ended_at, started_at FROM dispatches "
                "WHERE kind = 'worker' AND status IN ('passed', 'failed') "
                "AND COALESCE(ended_at, started_at) >= ?",
                (sql_floor,),
            ).fetchall()
        for row in rows:
            role = str(row["role"] or "").strip().lower()
            if not role:
                continue
            if role not in counts:
                counts[role] = [0, 0]
            ts_raw = str(row["ended_at"] or row["started_at"] or "").strip()
            if not ts_raw:
                continue
            try:
                ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if ts < cutoff:
                continue
            if row["status"] == "passed":
                counts[role][0] += 1
            else:
                reason = str(row["reason_code"] or "").strip().lower()
                if reason in excluded_reasons or reason.startswith("superseded_"):
                    continue
                counts[role][1] += 1

        out: dict[str, dict[str, Any]] = {}
        for role, pair in counts.items():
            passed, failed = pair
            total = passed + failed
            score = round(max(0.0, min(1.0, (passed + p_pass) / (total + p_tot))), 4)
            raw_rate = round(passed / total, 4) if total > 0 else None
            out[role] = {
                "passed": passed,
                "failed": failed,
                "total": total,
                "rawRate": raw_rate,
                "score": score,
                "windowDays": days,
            }
        with self._lock:
            # Publish only if no finish_dispatch settlement advanced the generation during our read
            if self._reliability_gen == gen_before:
                self._reliability_cache[cache_key] = (time.monotonic(), {r: dict(v) for r, v in out.items()})
        return out

    def record_usage_call(
        self,
        *,
        project_id: str = "",
        task_ref: str = "",
        dispatch_id: str = "",
        attempt: int = 0,
        turn: int = 1,
        call_id: str = "call-1",
        role: str = "",
        model: str = "",
        purpose: str = "implement",
        input_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        output_tokens: int | None = None,
        input_includes_cache: bool | None = None,
        is_cumulative: bool = False,
        granularity: str = "call",
        source: str = "unknown",
        precision: str = "unknown",
        cost_amount: float | None = None,
        cost_currency: str = "",
        forward_bytes: int | None = None,
        unknown_reason: str = "",
    ) -> dict[str, Any]:
        """Idempotently persist a single per-call (or session-summary) usage record without coercing None to 0."""
        from .store import utcnow

        now = utcnow()
        norm_role = str(role or "").strip().lower()
        norm_purpose = str(purpose or "implement").strip().lower()
        norm_gran = str(granularity or "call").strip().lower()
        if norm_gran not in ("call", "session_summary", "unknown"):
            norm_gran = "unknown"
        inc_val = None if input_includes_cache is None else (1 if input_includes_cache else 0)
        with self._tx() as (conn, _):
            conn.execute(
                "INSERT INTO usage_records("
                "project_id, task_ref, dispatch_id, attempt, turn, call_id, role, model, purpose, "
                "input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, input_includes_cache, "
                "is_cumulative, granularity, source, precision, cost_amount, cost_currency, forward_bytes, unknown_reason, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, task_ref, dispatch_id, attempt, turn, call_id, role, model, purpose) DO UPDATE SET "
                "input_tokens=excluded.input_tokens, cache_read_tokens=excluded.cache_read_tokens, "
                "cache_write_tokens=excluded.cache_write_tokens, output_tokens=excluded.output_tokens, "
                "input_includes_cache=excluded.input_includes_cache, is_cumulative=excluded.is_cumulative, "
                "granularity=excluded.granularity, source=excluded.source, precision=excluded.precision, "
                "cost_amount=excluded.cost_amount, cost_currency=excluded.cost_currency, "
                "forward_bytes=COALESCE(excluded.forward_bytes, usage_records.forward_bytes), "
                "unknown_reason=excluded.unknown_reason",
                (
                    str(project_id or ""), str(task_ref or ""), str(dispatch_id or ""),
                    int(attempt or 0), max(1, int(turn or 1)), str(call_id or "call-1"),
                    norm_role, str(model or ""), norm_purpose,
                    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, inc_val,
                    1 if is_cumulative else 0, norm_gran, str(source or "unknown"), str(precision or "unknown"),
                    cost_amount, str(cost_currency or "").strip().upper(), forward_bytes, str(unknown_reason or ""), now,
                ),
            )
        return {
            "projectId": str(project_id or ""),
            "taskRef": str(task_ref or ""),
            "dispatchId": str(dispatch_id or ""),
            "attempt": int(attempt or 0),
            "turn": max(1, int(turn or 1)),
            "callId": str(call_id or "call-1"),
            "role": norm_role,
            "model": str(model or ""),
            "purpose": norm_purpose,
            "inputTokens": input_tokens,
            "cacheReadTokens": cache_read_tokens,
            "cacheWriteTokens": cache_write_tokens,
            "outputTokens": output_tokens,
            "granularity": norm_gran,
            "precision": str(precision or "unknown"),
            "unknownReason": str(unknown_reason or ""),
            "forwardBytes": forward_bytes,
        }
