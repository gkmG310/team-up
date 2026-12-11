"""Thin R9-free bridge to Team Up's quota pool and model catalog modules."""
from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Any

from . import SUPPORTED_ROLES


class QuotaAndModelBridge:
    """Caches quota pools and model catalogs cleanly without any R9 service/pipe coupling."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._quota_cache: dict[str, Any] | None = None
        self._quota_ts: float = 0.0
        self._quota_refreshing: bool = False
        self._models_cache: dict[str, Any] | None = None
        self._models_ts: float = 0.0

    def get_cached_quota_pools(self) -> dict[str, Any]:
        """Non-blocking cached quota snapshot for latency-sensitive endpoints; refreshes in background if stale."""
        now = time.monotonic()
        need_bg = False
        with self._lock:
            cached = dict(self._quota_cache) if self._quota_cache else {}
            stale = (not cached) or ((now - self._quota_ts) >= 60.0)
            if stale and not self._quota_refreshing:
                self._quota_refreshing = True
                need_bg = True
        if cached and stale:
            prev_cache = cached.get("cache") if isinstance(cached.get("cache"), dict) else {}
            cached["cache"] = {**prev_cache, "stale": True}
        if need_bg:
            def _bg() -> None:
                try:
                    self.get_quota_pools(force_refresh=False)
                finally:
                    with self._lock:
                        self._quota_refreshing = False
            threading.Thread(target=_bg, daemon=True, name="teamup-quota-bg").start()
        return cached

    def get_quota_pools(self, *, force_refresh: bool = False, roles: list[str] | None = None) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._quota_cache and (now - self._quota_ts) < 60.0:
                return dict(self._quota_cache)
        try:
            from trisession.quota_pool import read_quota_pools

            data = read_quota_pools(
                force_refresh=force_refresh, zcode_profile_dir=Path.home(),
            )
            if isinstance(data, dict):
                data = dict(data)
                data.setdefault("ok", True)
                with self._lock:
                    self._quota_cache = dict(data)
                    self._quota_ts = time.monotonic()
                if roles:
                    role_set = {str(r).lower() for r in roles}
                    bindings = {k: v for k, v in (data.get("bindings") or {}).items() if k in role_set}
                    pool_ids = set(bindings.values())
                    pools = {k: v for k, v in (data.get("pools") or {}).items() if k in pool_ids}
                    return {**data, "bindings": bindings, "pools": pools}
                return data
        except Exception as exc:
            return {
                "ok": True,
                "bindings": {},
                "pools": {},
                "localUsage": {},
                "cache": {"stale": True, "error": type(exc).__name__},
            }
        return {"ok": True, "bindings": {}, "pools": {}, "localUsage": {}}

    def get_models(self, *, force_refresh: bool = False, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._models_cache and (now - self._models_ts) < 120.0:
                base = dict(self._models_cache)
            else:
                base = None
        if base is None:
            try:
                from trisession.model_probe import probe_host_models

                probed = probe_host_models()
                roles_map = probed.get("roles") if isinstance(probed, dict) else {}
                base = {"ok": True, "roles": roles_map if isinstance(roles_map, dict) else {}}
            except Exception:
                base = {
                    "ok": True,
                    "roles": {
                        r: {
                            "defaultModel": None,
                            "selectedModel": None,
                            "defaultEffort": None,
                            "selectedEffort": None,
                            "supportsCliOverride": r != "zcode",
                            "supportsEffortOverride": r != "zcode",
                            "stale": False,
                            "availableModels": [],
                        }
                        for r in SUPPORTED_ROLES
                    },
                }
            with self._lock:
                self._models_cache = dict(base)
                self._models_ts = time.monotonic()

        # Overlay user-saved default overrides from teamupd settings
        saved = defaults or {}
        merged_roles: dict[str, Any] = {}
        for role, info in (base.get("roles") or {}).items():
            row = dict(info) if isinstance(info, dict) else {}
            ov = saved.get(role) if isinstance(saved.get(role), dict) else {}
            if ov.get("model"):
                row["workbenchOverride"] = ov["model"]
                row["selectedModel"] = ov["model"]
            if ov.get("effort"):
                row["workbenchEffortOverride"] = ov["effort"]
                row["selectedEffort"] = ov["effort"]
            merged_roles[role] = row
        return {"ok": True, "roles": merged_roles}

    def role_quota_score(self, role: str) -> float:
        """Higher score = healthier remaining quota (used for smart role rotation)."""
        try:
            snap = self.get_quota_pools(force_refresh=False)
            pool_id = (snap.get("bindings") or {}).get(role)
            pool = (snap.get("pools") or {}).get(pool_id) if pool_id else None
            if not isinstance(pool, dict):
                return 50.0
            sub_pools = pool.get("subPools") or pool.get("windows") or []
            pcts = [
                float(w.get("pct") if w.get("pct") is not None else w.get("remainingPercent"))
                for w in sub_pools
                if isinstance(w, dict) and (w.get("pct") is not None or w.get("remainingPercent") is not None)
            ]
            if pcts:
                return min(pcts)
        except Exception:
            pass
        return 50.0
