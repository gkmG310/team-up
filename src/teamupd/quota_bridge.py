"""Pluggable, optional quota and model catalog bridge for Team Up v0.4.0+.

Works out-of-the-box with zero external dependencies (gracefully degrades to
`NoopQuotaProvider` when `cc-switch` is absent or `TEAMUP_QUOTA_PROVIDER=none`),
and automatically overlays all registered `CliAdapter` roles into `/api/models`.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time
from typing import Any, Protocol, runtime_checkable

from .adapters import AdapterRegistry, get_registry


@runtime_checkable
class QuotaProvider(Protocol):
    name: str

    def is_available(self) -> bool: ...

    def read_quota_pools(self, *, force_refresh: bool = False) -> dict[str, Any]: ...

    def probe_models(self) -> dict[str, Any]: ...


class NoopQuotaProvider:
    """Zero-dependency fallback provider when no external quota database (`cc-switch`) is present."""

    name = "none"

    def __init__(self, *, home_dir: Path | None = None, probe_native_models: bool = False) -> None:
        self._explicit_home = home_dir is not None
        self._home = Path(home_dir) if home_dir is not None else Path.home()
        self._probe_native_models = bool(probe_native_models)

    def is_available(self) -> bool:
        return False

    def read_quota_pools(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return {
            "ok": True,
            "provider": self.name,
            "degraded": True,
            "bindings": {},
            "pools": {},
            "localUsage": {},
            "cache": {"stale": False, "provider": self.name},
        }

    def probe_models(self) -> dict[str, Any]:
        if not self._probe_native_models:
            return {"ok": True, "provider": self.name, "roles": {}}
        from trisession.model_probe import probe_host_models

        # Preserve ordinary-home semantics (keep Codex Cockpit cache discovery & Z-Code local_direct=True)
        if self._explicit_home:
            ck = self._home / ".cockpit_tools"
            probed = probe_host_models(home_dir=self._home, cockpit_dir=ck if ck.is_dir() else None)
        else:
            probed = probe_host_models()
        roles_map = probed.get("roles") if isinstance(probed, dict) else {}
        return {
            "ok": True,
            "provider": self.name,
            "roles": roles_map if isinstance(roles_map, dict) else {},
        }


class CcSwitchQuotaProvider:
    """Optional provider backed by local `trisession.quota_pool` / `cc-switch` if available."""

    name = "cc_switch"

    def __init__(self, *, home_dir: Path | None = None) -> None:
        self._explicit_home = home_dir is not None
        self._home = Path(home_dir) if home_dir is not None else Path.home()

    def _resolved_cc_switch_dir(self) -> Path | None:
        dir_cands = (
            self._home / ".cc-switch",
            self._home / "AppData" / "Roaming" / "cc-switch",
            self._home / ".config" / "cc-switch",
        )
        for d in dir_cands:
            if (d / "cc-switch.db").is_file():
                return d
        return None

    def is_available(self) -> bool:
        return self._resolved_cc_switch_dir() is not None

    def read_quota_pools_with_meta(self, *, force_refresh: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        from trisession.quota_pool import read_quota_pools

        cc_dir = self._resolved_cc_switch_dir()
        default_cc = self._home / ".cc-switch"
        meta: dict[str, Any] = {}
        kwargs: dict[str, Any] = {
            "force_refresh": force_refresh,
            "zcode_profile_dir": self._home,
            "internal_meta": meta,
        }
        if cc_dir is not None and cc_dir != default_cc:
            kwargs["cc_switch_dir"] = cc_dir
        data = read_quota_pools(**kwargs)
        if isinstance(data, dict):
            out = dict(data)
            out.setdefault("ok", True)
            out.setdefault("provider", self.name)
            return out, meta
        return {"ok": True, "provider": self.name, "bindings": {}, "pools": {}, "localUsage": {}}, meta

    def read_quota_pools(self, *, force_refresh: bool = False) -> dict[str, Any]:
        return self.read_quota_pools_with_meta(force_refresh=force_refresh)[0]

    def invalidate_cache(self) -> None:
        from trisession.quota_pool import clear_quota_pool_cache

        clear_quota_pool_cache()

    def probe_models(self) -> dict[str, Any]:
        from trisession.model_probe import probe_host_models

        cc_dir = self._resolved_cc_switch_dir()
        default_cc = self._home / ".cc-switch"
        kwargs: dict[str, Any] = {}
        if self._explicit_home:
            kwargs["home_dir"] = self._home
            ck = self._home / ".cockpit_tools"
            if ck.is_dir():
                kwargs["cockpit_dir"] = ck
        if cc_dir is not None and cc_dir != default_cc:
            kwargs["cc_switch_dir"] = cc_dir
        # Omit zcode_profile_dir so ordinary home uses local_direct=True and Cockpit cache remains enabled
        probed = probe_host_models(**kwargs)
        roles_map = probed.get("roles") if isinstance(probed, dict) else {}
        return {
            "ok": True,
            "provider": self.name,
            "roles": roles_map if isinstance(roles_map, dict) else {},
        }


def resolve_quota_provider(*, home_dir: Path | None = None) -> QuotaProvider:
    mode = str(os.environ.get("TEAMUP_QUOTA_PROVIDER") or "auto").strip().lower()
    if mode in ("none", "off", "disabled", "noop"):
        return NoopQuotaProvider(home_dir=home_dir, probe_native_models=False)
    cc = CcSwitchQuotaProvider(home_dir=home_dir)
    if mode in ("cc_switch", "cc-switch", "ccswitch"):
        return cc
    # Auto mode: use CcSwitch when local cc-switch DB exists; otherwise degrade quota cleanly
    # to NoopQuotaProvider while keeping native local CLI model probing intact.
    if cc.is_available():
        return cc
    return NoopQuotaProvider(home_dir=home_dir, probe_native_models=True)


class QuotaAndModelBridge:
    """Caches quota pools and model catalogs cleanly via an optional `QuotaProvider`."""

    def __init__(
        self,
        *,
        provider: QuotaProvider | None = None,
        registry: AdapterRegistry | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._provider: QuotaProvider = provider if provider is not None else resolve_quota_provider()
        self._registry = registry
        self._quota_cache: dict[str, Any] | None = None
        self._quota_meta: dict[str, Any] = {}
        self._quota_ts: float = 0.0
        self._quota_ttl: float = 60.0
        self._quota_refreshing: bool = False
        self._quota_req_seq: int = 0
        self._quota_published_seq: int = 0
        self._models_cache: dict[str, Any] | None = None
        self._models_ts: float = 0.0
        self._models_ttl: float = 120.0
        self._models_refreshing: bool = False
        self._models_refresh_event: threading.Event | None = None
        self._models_req_seq: int = 0
        self._models_published_seq: int = 0
        self._cache_gen: int = 0

    def _get_registry(self) -> AdapterRegistry:
        return self._registry if self._registry is not None else get_registry()

    def provider_status(self) -> dict[str, Any]:
        avail = False
        try:
            avail = bool(self._provider.is_available())
        except Exception:
            avail = False
        return {
            "name": getattr(self._provider, "name", "none"),
            "available": avail,
            "degraded": not avail,
        }

    def is_quota_observation_current(self, cache_gen: int, published_seq: int) -> bool:
        """Return True iff the quota snapshot identified by (cache_gen, published_seq) is still authoritative."""
        with self._lock:
            return self._cache_gen == cache_gen and self._quota_published_seq == published_seq

    @contextmanager
    def quota_observation_guard(self, cache_gen: int, published_seq: int):
        """Serialize final renewal authorization against quota publication under the bridge lock."""
        with self._lock:
            yield (self._cache_gen == cache_gen and self._quota_published_seq == published_seq)

    def peek_cached_quota_snapshot(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Pure side-effect-free peek of cached quota pools and internal metadata (never spawns a background refresh)."""
        now = time.monotonic()
        with self._lock:
            cached = dict(self._quota_cache) if self._quota_cache else {}
            stale = (not cached) or ((now - self._quota_ts) >= self._quota_ttl)
            meta = {} if stale else dict(self._quota_meta)
        if cached and stale:
            prev_cache = cached.get("cache") if isinstance(cached.get("cache"), dict) else {}
            cached["cache"] = {**prev_cache, "stale": True}
        return cached, meta

    def peek_cached_quota_pools(self) -> dict[str, Any]:
        """Pure side-effect-free peek of cached quota pools (never spawns a background refresh)."""
        return self.peek_cached_quota_snapshot()[0]

    def get_cached_quota_pools(self) -> dict[str, Any]:
        """Non-blocking cached quota snapshot for latency-sensitive endpoints; refreshes in background if stale."""
        now = time.monotonic()
        need_bg = False
        with self._lock:
            cached = dict(self._quota_cache) if self._quota_cache else {}
            stale = (not cached) or ((now - self._quota_ts) >= self._quota_ttl)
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

    def get_quota_pools_with_meta(
        self,
        *,
        force_refresh: bool = False,
        roles: list[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        now = time.monotonic()
        req_seq = 0
        with self._lock:
            if not force_refresh and self._quota_cache and (now - self._quota_ts) < self._quota_ttl:
                cached = dict(self._quota_cache)
                meta: dict[str, Any] = {
                    **self._quota_meta,
                    "superseded": False,
                    "cache_gen": self._cache_gen,
                    "published_seq": self._quota_published_seq,
                }
            else:
                cached = None
                meta = {"kimi_401_digest": None, "superseded": False}
                self._quota_req_seq += 1
                req_seq = self._quota_req_seq
            gen = self._cache_gen
        if cached is None:
            try:
                read_with_meta = getattr(self._provider, "read_quota_pools_with_meta", None)
                if callable(read_with_meta):
                    data, prov_meta = read_with_meta(force_refresh=force_refresh)
                    if not isinstance(prov_meta, dict):
                        prov_meta = {}
                else:
                    data = self._provider.read_quota_pools(force_refresh=force_refresh)
                    prov_meta = {}
                if not isinstance(data, dict):
                    data = NoopQuotaProvider().read_quota_pools()
                data = dict(data)
                data.setdefault("ok", True)
                data.setdefault("provider", getattr(self._provider, "name", "none"))
                digest = prov_meta.get("kimi_401_digest")
                next_meta = {"kimi_401_digest": digest if isinstance(digest, str) else None}
                with self._lock:
                    if self._cache_gen == gen and req_seq >= self._quota_published_seq:
                        self._quota_published_seq = req_seq
                        self._quota_cache = dict(data)
                        self._quota_meta = dict(next_meta)
                        self._quota_ts = time.monotonic()
                        self._quota_ttl = 60.0
                        cached = data
                        meta = {
                            **next_meta,
                            "superseded": False,
                            "cache_gen": gen,
                            "published_seq": req_seq,
                        }
                    else:
                        cached = dict(self._quota_cache) if self._quota_cache else data
                        meta = {"kimi_401_digest": None, "superseded": True}
            except Exception as exc:
                err_payload = {
                    "ok": True,
                    "provider": getattr(self._provider, "name", "none"),
                    "degraded": True,
                    "bindings": {},
                    "pools": {},
                    "localUsage": {},
                    "cache": {"stale": True, "error": type(exc).__name__},
                }
                with self._lock:
                    if self._cache_gen == gen and req_seq >= self._quota_published_seq:
                        self._quota_published_seq = req_seq
                        self._quota_cache = dict(err_payload)
                        self._quota_meta = {}
                        self._quota_ts = time.monotonic()
                        self._quota_ttl = 10.0
                        cached = err_payload
                        meta = {
                            "kimi_401_digest": None,
                            "superseded": False,
                            "cache_gen": gen,
                            "published_seq": req_seq,
                        }
                    else:
                        cached = dict(self._quota_cache) if self._quota_cache else err_payload
                        meta = {"kimi_401_digest": None, "superseded": True}
        if roles:
            role_set = {str(r).strip().lower() for r in roles if str(r).strip()}
            bindings = {k: v for k, v in (cached.get("bindings") or {}).items() if k in role_set}
            pool_ids = set(bindings.values())
            pools = {k: v for k, v in (cached.get("pools") or {}).items() if k in pool_ids}
            return {**cached, "bindings": bindings, "pools": pools}, meta
        return cached, meta

    def get_quota_pools(self, *, force_refresh: bool = False, roles: list[str] | None = None) -> dict[str, Any]:
        return self.get_quota_pools_with_meta(force_refresh=force_refresh, roles=roles)[0]

    def _adapter_default_model_row(self, adapter: Any) -> dict[str, Any]:
        caps = adapter.capabilities
        avail = [
            {"id": m, "label": m, "supportedEfforts": list(adapter.supported_efforts)}
            for m in adapter.supported_models
        ]
        return {
            "defaultModel": adapter.default_model or None,
            "selectedModel": adapter.default_model or None,
            "defaultEffort": adapter.default_effort or None,
            "selectedEffort": adapter.default_effort or None,
            "supportsCliOverride": bool(caps.model_override),
            "supportsEffortOverride": bool(caps.effort_override),
            "stale": False,
            "availableModels": avail,
        }

    def _probe_models_and_store(self, expected_gen: int, req_seq: int) -> dict[str, Any]:
        ttl = 120.0
        try:
            probed = self._provider.probe_models()
            roles_map = probed.get("roles") if isinstance(probed, dict) else {}
            base = {"ok": True, "roles": dict(roles_map) if isinstance(roles_map, dict) else {}}
        except Exception:
            base = {"ok": True, "roles": {}}
            ttl = 10.0
        with self._lock:
            if self._cache_gen == expected_gen and req_seq >= self._models_published_seq:
                self._models_published_seq = req_seq
                self._models_cache = dict(base)
                self._models_ts = time.monotonic()
                self._models_ttl = ttl
            elif self._models_cache is not None:
                return dict(self._models_cache)
        return base

    def _ensure_models_refresh_async(self) -> threading.Event:
        with self._lock:
            if self._models_refreshing and self._models_refresh_event is not None:
                return self._models_refresh_event
            self._models_refreshing = True
            ev = threading.Event()
            self._models_refresh_event = ev
            gen = self._cache_gen
            self._models_req_seq += 1
            req_seq = self._models_req_seq

        def _bg() -> None:
            try:
                self._probe_models_and_store(gen, req_seq)
            finally:
                with self._lock:
                    if self._models_refresh_event is ev:
                        self._models_refreshing = False
                        self._models_refresh_event = None
                ev.set()

        try:
            threading.Thread(target=_bg, daemon=True, name="teamup-models-bg").start()
        except Exception:
            with self._lock:
                if self._models_refresh_event is ev:
                    self._models_refreshing = False
                    self._models_refresh_event = None
            ev.set()
        return ev

    def prewarm_models_async(self) -> bool:
        """Start a non-blocking singleflight background model probe if cache is cold or stale."""
        now = time.monotonic()
        with self._lock:
            if self._models_cache is not None and (now - self._models_ts) < self._models_ttl:
                return False
            if self._models_refreshing:
                return False
        self._ensure_models_refresh_async()
        return True

    def get_models(
        self,
        *,
        force_refresh: bool = False,
        defaults: dict[str, Any] | None = None,
        cold_wait_sec: float | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic()
        need_bg_refresh = False
        warming = False
        req_seq = 0
        with self._lock:
            if not force_refresh and self._models_cache is not None:
                base = dict(self._models_cache)
                if (now - self._models_ts) >= self._models_ttl:
                    need_bg_refresh = True
            else:
                base = None
                if force_refresh or cold_wait_sec is None:
                    self._models_req_seq += 1
                    req_seq = self._models_req_seq
            gen = self._cache_gen
        if need_bg_refresh:
            self._ensure_models_refresh_async()
        if base is None:
            if not force_refresh and cold_wait_sec is not None:
                ev = self._ensure_models_refresh_async()
                ev.wait(timeout=max(0.0, float(cold_wait_sec)))
                need_rearm = False
                with self._lock:
                    if self._models_cache is not None:
                        base = dict(self._models_cache)
                    else:
                        base = {"ok": True, "roles": {}}
                        warming = True
                        if not self._models_refreshing:
                            need_rearm = True
                if need_rearm:
                    self._ensure_models_refresh_async()
            else:
                base = self._probe_models_and_store(gen, req_seq)

        # Ensure EVERY enabled registered adapter (built-in or custom) appears cleanly in /api/models
        reg = self._get_registry()
        disabled_roles = {a.role for a in reg.all_adapters(include_disabled=True) if not a.enabled}
        saved = defaults or {}
        probed_roles = base.get("roles") if isinstance(base.get("roles"), dict) else {}
        merged_roles: dict[str, Any] = {}
        seen: set[str] = set()
        for adapter in reg.all_adapters(include_disabled=False):
            role = adapter.role
            seen.add(role)
            if isinstance(probed_roles.get(role), dict):
                row = dict(probed_roles[role])
                if not row.get("defaultModel") and adapter.default_model:
                    row["defaultModel"] = adapter.default_model
                if not row.get("selectedModel") and adapter.default_model:
                    row["selectedModel"] = adapter.default_model
                if not row.get("defaultEffort") and adapter.default_effort:
                    row["defaultEffort"] = adapter.default_effort
                if not row.get("selectedEffort") and adapter.default_effort:
                    row["selectedEffort"] = adapter.default_effort
                if not row.get("availableModels") and adapter.supported_models:
                    row["availableModels"] = [
                        {"id": m, "label": m, "supportedEfforts": list(adapter.supported_efforts)}
                        for m in adapter.supported_models
                    ]
            else:
                row = self._adapter_default_model_row(adapter)
            ov = saved.get(role) if isinstance(saved.get(role), dict) else {}
            if ov.get("model"):
                row["workbenchOverride"] = ov["model"]
                row["selectedModel"] = ov["model"]
            if ov.get("effort"):
                row["workbenchEffortOverride"] = ov["effort"]
                row["selectedEffort"] = ov["effort"]
            merged_roles[role] = row
        # Preserve any extra probed roles (e.g. legacy desktop roles) unless explicitly disabled
        for role, info in probed_roles.items():
            if role in seen or role in disabled_roles or not isinstance(info, dict):
                continue
            row = dict(info)
            ov = saved.get(role) if isinstance(saved.get(role), dict) else {}
            if ov.get("model"):
                row["workbenchOverride"] = ov["model"]
                row["selectedModel"] = ov["model"]
            if ov.get("effort"):
                row["workbenchEffortOverride"] = ov["effort"]
                row["selectedEffort"] = ov["effort"]
            merged_roles[role] = row
        payload: dict[str, Any] = {
            "ok": True,
            "provider": getattr(self._provider, "name", "none"),
            "roles": merged_roles,
        }
        if warming:
            payload["warming"] = True
        return payload

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cache_gen += 1
            self._quota_published_seq = max(self._quota_published_seq, self._quota_req_seq)
            self._quota_cache = None
            self._quota_meta = {}
            self._quota_ts = 0.0
            self._models_published_seq = max(self._models_published_seq, self._models_req_seq)
            self._models_cache = None
            self._models_ts = 0.0
            old_models_ev = self._models_refresh_event
            self._models_refreshing = False
            self._models_refresh_event = None
        if old_models_ev is not None:
            old_models_ev.set()
        prov_inv = getattr(self._provider, "invalidate_cache", None)
        if callable(prov_inv):
            try:
                prov_inv()
            except Exception:
                pass

    def role_quota_score(self, role: str) -> float:
        """Higher score = healthier remaining quota (neutral 50.0 when no quota provider/pool is bound)."""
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
