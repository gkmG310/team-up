"""SQLite-backed reliability and usage telemetry for the canonical store."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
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

    def unit_cost_and_cache_summary(
        self,
        *,
        window_hours: int = 168,
    ) -> dict[str, Any]:
        """Aggregate exact Decimal known cost, strict cache hit rate, and unit cost per accepted run.

        - Never coerces None cost/token values to 0.
        - Cache hit rate strictly uses rows where both input_tokens and cache_read_tokens
          are known and total input > 0, respecting input_includes_cache.
        - Deduplicates cumulative/session_summary turns per (project_id, task_ref, dispatch_id,
          attempt, role, model, purpose) so repeated snapshots are not double-counted.
        - unitCostPerAccepted is None unless acceptedRunCount > 0 and at least one known cost exists.
        """
        hours = max(1, int(window_hours))
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        sql_floor = (cutoff - timedelta(days=1)).isoformat()
        q6 = Decimal("0.000001")

        def _parse_ts(raw: Any) -> datetime | None:
            ts_raw = str(raw or "").strip()
            if not ts_raw:
                return None
            try:
                ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                return ts
            except ValueError:
                return None

        def _to_decimal(val: Any) -> Decimal | None:
            if val is None:
                return None
            try:
                dec = Decimal(str(val))
            except (InvalidOperation, ValueError, TypeError):
                return None
            if not dec.is_finite():
                return None
            return dec

        with self._read() as conn:
            usage_rows = conn.execute(
                "SELECT id, project_id, task_ref, dispatch_id, attempt, turn, call_id, "
                "role, model, purpose, input_tokens, cache_read_tokens, cache_write_tokens, "
                "input_includes_cache, is_cumulative, granularity, cost_amount, cost_currency, created_at "
                "FROM usage_records WHERE created_at >= ? ORDER BY turn ASC, id ASC",
                (sql_floor,),
            ).fetchall()
            run_rows = conn.execute(
                "SELECT updated_at, created_at FROM runs "
                "WHERE status = 'accepted' AND deleted = 0 AND COALESCE(updated_at, created_at) >= ?",
                (sql_floor,),
            ).fetchall()

        accepted_run_count = 0
        for rrow in run_rows:
            ts = _parse_ts(rrow["updated_at"] or rrow["created_at"])
            if ts is not None and ts >= cutoff:
                accepted_run_count += 1

        # Filter to exact window and deduplicate cumulative/session_summary snapshots.
        # Group key separates distinct call streams while collapsing repeated summaries/cumulative turns.
        call_rows: list[Any] = []
        call_keys: set[tuple[Any, ...]] = set()
        latest_summary_by_key: dict[tuple[Any, ...], Any] = {}
        latest_cum_by_key: dict[tuple[Any, ...], Any] = {}

        for row in usage_rows:
            ts = _parse_ts(row["created_at"])
            if ts is None or ts < cutoff:
                continue
            key = (
                str(row["project_id"] or ""),
                str(row["task_ref"] or ""),
                str(row["dispatch_id"] or ""),
                int(row["attempt"] or 0),
                str(row["role"] or "").strip().lower(),
                str(row["model"] or ""),
                str(row["purpose"] or "").strip().lower(),
            )
            gran = str(row["granularity"] or "call").strip().lower()
            is_cum = bool(row["is_cumulative"])
            if gran == "session_summary":
                prev = latest_summary_by_key.get(key)
                if prev is None or (int(row["turn"] or 0), int(row["id"] or 0)) >= (
                    int(prev["turn"] or 0), int(prev["id"] or 0)
                ):
                    latest_summary_by_key[key] = row
            elif is_cum:
                prev = latest_cum_by_key.get(key)
                if prev is None or (int(row["turn"] or 0), int(row["id"] or 0)) >= (
                    int(prev["turn"] or 0), int(prev["id"] or 0)
                ):
                    latest_cum_by_key[key] = row
            else:
                call_keys.add(key)
                call_rows.append(row)

        effective_rows: list[Any] = list(call_rows)
        for key, row in latest_cum_by_key.items():
            if key not in call_keys:
                effective_rows.append(row)
        for key, row in latest_summary_by_key.items():
            if key not in call_keys and key not in latest_cum_by_key:
                effective_rows.append(row)

        total_known_cost = Decimal("0")
        has_known_cost = False
        total_cache_read = 0
        total_input_known = 0
        total_calls = 0
        total_unknown_calls = 0
        total_unknown_cost_calls = 0

        role_acc: dict[str, dict[str, Any]] = {}

        for row in effective_rows:
            role = str(row["role"] or "").strip().lower() or "unknown"
            bucket = role_acc.get(role)
            if bucket is None:
                bucket = {
                    "cost": Decimal("0"),
                    "hasCost": False,
                    "cacheRead": 0,
                    "totalInput": 0,
                    "calls": 0,
                    "unknownCalls": 0,
                }
                role_acc[role] = bucket

            total_calls += 1
            bucket["calls"] += 1

            cost_cur = str(row["cost_currency"] or "").strip().upper()
            cost_dec = _to_decimal(row["cost_amount"]) if cost_cur in ("", "USD") else None
            if cost_dec is not None:
                total_known_cost += cost_dec
                has_known_cost = True
                bucket["cost"] += cost_dec
                bucket["hasCost"] = True
            else:
                total_unknown_cost_calls += 1

            inp_raw = row["input_tokens"]
            cr_raw = row["cache_read_tokens"]
            cw_raw = row["cache_write_tokens"]
            inc_raw = row["input_includes_cache"]

            if inp_raw is None or cr_raw is None:
                total_unknown_calls += 1
                bucket["unknownCalls"] += 1
                continue

            inp = int(inp_raw)
            cr = int(cr_raw)
            cw = int(cw_raw) if cw_raw is not None else 0
            if inc_raw == 1:
                tot_in = inp
            elif inc_raw == 0:
                tot_in = inp + cr + cw
            else:
                tot_in = inp if inp >= cr else (inp + cr)

            if tot_in <= 0:
                total_unknown_calls += 1
                bucket["unknownCalls"] += 1
                continue

            total_cache_read += cr
            total_input_known += tot_in
            bucket["cacheRead"] += cr
            bucket["totalInput"] += tot_in

        cache_hit_rate = (
            float((Decimal(total_cache_read) / Decimal(total_input_known)).quantize(q6, rounding=ROUND_HALF_UP))
            if total_input_known > 0
            else None
        )
        known_cost_usd = (
            float(total_known_cost.quantize(q6, rounding=ROUND_HALF_UP))
            if has_known_cost
            else None
        )
        unit_cost_per_accepted = (
            float((total_known_cost / Decimal(accepted_run_count)).quantize(q6, rounding=ROUND_HALF_UP))
            if (accepted_run_count > 0 and has_known_cost)
            else None
        )

        by_role: dict[str, dict[str, Any]] = {}
        for role in sorted(role_acc.keys()):
            b = role_acc[role]
            r_rate = (
                float((Decimal(b["cacheRead"]) / Decimal(b["totalInput"])).quantize(q6, rounding=ROUND_HALF_UP))
                if b["totalInput"] > 0
                else None
            )
            r_cost = (
                float(b["cost"].quantize(q6, rounding=ROUND_HALF_UP))
                if b["hasCost"]
                else None
            )
            by_role[role] = {
                "cacheHitRate": r_rate,
                "knownCostUsd": r_cost,
                "knownCacheReadTokens": b["cacheRead"],
                "knownTotalInputTokens": b["totalInput"],
                "calls": b["calls"],
                "unknownCalls": b["unknownCalls"],
            }

        return {
            "windowHours": hours,
            "acceptedRunCount": accepted_run_count,
            "knownCostUsd": known_cost_usd,
            "unitCostPerAccepted": unit_cost_per_accepted,
            "cacheHitRate": cache_hit_rate,
            "knownCacheReadTokens": total_cache_read,
            "knownTotalInputTokens": total_input_known,
            "calls": total_calls,
            "unknownCalls": total_unknown_calls,
            "unknownCostCalls": total_unknown_cost_calls,
            "byRole": by_role,
        }
