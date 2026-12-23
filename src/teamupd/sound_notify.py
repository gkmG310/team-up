"""Native system sound notifications for Team Up daemon events.

Two semantic cues only:
- ``ready``: a task reached ``ready_to_accept`` (work finished, awaiting human acceptance).
- ``attention``: human intervention required (run failed, strict approval pending,
  review blocked, turbo auto-accept conflict).

On Windows the built-in system aliases are replaced by soft Team Up chord chimes
synthesized in memory (pure stdlib, cached for the process lifetime) and played
via ``PlaySound(SND_MEMORY)`` inside the notifier worker thread.

Playback is strictly asynchronous: ``on_event`` only classifies, debounces, and
signals a single daemon worker thread holding one latest-pending slot, so the
SQLite event callback thread is never blocked and playback errors never escape.
"""
from __future__ import annotations

from functools import lru_cache
import io
import math
import os
import struct
import threading
import time
from typing import Any, Callable, Mapping
import wave

try:  # pragma: no cover - only importable on Windows
    import winsound  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    winsound = None  # type: ignore[assignment]

SOUND_CATEGORIES = ("ready", "attention")

_ENV_VAR = "TEAMUP_SOUND_NOTIFY"
_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})
_DUE_EPSILON_SEC = 1e-9

_CHIME_SAMPLE_RATE = 22050
_CHIME_SAMPLE_WIDTH = 2
_CHIME_CHANNELS = 1
_CHIME_ATTACK_SEC = 0.008
_CHIME_RELEASE_SEC = 0.015
_CHIME_PEAK_LIMIT = 0.98


@lru_cache(maxsize=2)
def _build_chime_wav(normalized_category: str) -> bytes:
    """Synthesize a soft xylophone/chime WAV cue in memory and cache it per process."""
    if normalized_category == "ready":
        # Bright ascending C-major arpeggio: C5 -> E5 -> G5, slight overlap.
        notes = ((523.25, 0.0), (659.25, 0.11), (783.99, 0.22))
        note_duration = 0.30
        total_duration = 0.52
        decay_tau = 0.10
        target_peak = 0.28
    else:
        # Warm two-beat descending reminder: D5 -> A4 with a clear separation.
        notes = ((587.33, 0.0), (440.00, 0.26))
        note_duration = 0.22
        total_duration = 0.48
        decay_tau = 0.085
        target_peak = 0.32
    frame_count = int(round(total_duration * _CHIME_SAMPLE_RATE))
    raw: list[float] = [0.0] * frame_count
    for freq, start in notes:
        start_idx = int(round(start * _CHIME_SAMPLE_RATE))
        note_frames = int(round(note_duration * _CHIME_SAMPLE_RATE))
        attack_frames = max(1, int(round(_CHIME_ATTACK_SEC * _CHIME_SAMPLE_RATE)))
        release_frames = max(1, int(round(_CHIME_RELEASE_SEC * _CHIME_SAMPLE_RATE)))
        for offset in range(note_frames):
            idx = start_idx + offset
            if idx >= frame_count:
                break
            t = offset / _CHIME_SAMPLE_RATE
            if offset < attack_frames:
                attack = 0.5 - 0.5 * math.cos(math.pi * offset / attack_frames)
            else:
                attack = 1.0
            decay = math.exp(-t / decay_tau)
            remaining = note_frames - offset
            if remaining < release_frames:
                release = 0.5 - 0.5 * math.cos(math.pi * remaining / release_frames)
            else:
                release = 1.0
            phase = 2.0 * math.pi * freq * t
            # Fundamental plus soft 2nd/3rd overtones: xylophone-like chime timbre.
            tone = (
                math.sin(phase)
                + 0.22 * math.sin(2.0 * phase)
                + 0.06 * math.sin(3.0 * phase)
            )
            raw[idx] += tone * attack * decay * release
    peak = max((abs(v) for v in raw), default=0.0)
    scale = (target_peak / peak) if peak > 0.0 else 0.0
    pcm = bytearray()
    for value in raw:
        sample = value * scale
        # Hard-limit before quantization so the waveform can never clip.
        if sample > _CHIME_PEAK_LIMIT:
            sample = _CHIME_PEAK_LIMIT
        elif sample < -_CHIME_PEAK_LIMIT:
            sample = -_CHIME_PEAK_LIMIT
        int_sample = int(round(sample * 32767.0))
        if int_sample > 32767:
            int_sample = 32767
        elif int_sample < -32768:
            int_sample = -32768
        pcm.extend(struct.pack("<h", int_sample))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(_CHIME_CHANNELS)
        wav.setsampwidth(_CHIME_SAMPLE_WIDTH)
        wav.setframerate(_CHIME_SAMPLE_RATE)
        wav.writeframes(bytes(pcm))
    return buf.getvalue()


def _synthesize_chime_wav(category: str) -> bytes:
    """Normalize category before caching so unknown labels never evict valid chimes."""
    return _build_chime_wav("ready" if category == "ready" else "attention")


def _env_enabled(env: Mapping[str, str] | None) -> bool:
    source: Mapping[str, str] = os.environ if env is None else env
    raw = source.get(_ENV_VAR)
    if raw is None:
        return True
    return str(raw).strip().lower() not in _DISABLED_VALUES


def classify_sound_event(ev: dict[str, Any]) -> str | None:
    """Map a persisted store event to ``"ready"``, ``"attention"``, or ``None`` (silent)."""
    if not isinstance(ev, dict):
        return None
    kind = str(ev.get("kind") or "")
    meta_raw = ev.get("meta")
    meta = meta_raw if isinstance(meta_raw, dict) else {}
    if kind == "review_blocked":
        return "attention"
    if kind == "lead_plan" and meta.get("status") == "pending_approval":
        return "attention"
    if kind == "workbench_sync":
        status = meta.get("status")
        if bool(meta.get("autoAcceptError")):
            return "attention"
        if status == "ready_to_accept":
            approval_mode = str(meta.get("approvalMode") or ev.get("approvalMode") or "").strip().lower()
            eligible = meta.get("turboAutoAcceptEligible")
            if eligible is None:
                eligible = ev.get("turboAutoAcceptEligible")
            if eligible is None:
                eligible = True
            if approval_mode == "turbo" and bool(eligible):
                return None
            return "ready"
        if status == "failed":
            return "attention"
    is_accept = kind == "artifact_accepted" or (
        kind == "approval_decided" and meta.get("status") == "accepted"
    )
    if is_accept:
        approval_mode = str(
            meta.get("approvalMode") or meta.get("approval_mode") or ev.get("approvalMode") or ""
        ).strip().lower()
        if meta.get("autoAccepted") or ev.get("autoAccepted") or approval_mode == "turbo":
            return "ready"
    return None


def _event_task_key(ev: dict[str, Any]) -> str:
    for key in ("taskId", "taskRef"):
        val = ev.get(key)
        if val:
            return str(val)
    meta = ev.get("meta")
    if isinstance(meta, dict):
        for key in ("taskRef", "taskId"):
            val = meta.get(key)
            if val:
                return str(val)
    val = ev.get("projectId")
    return str(val) if val else ""


def _play_windows(category: str) -> None:
    """Play the cached Team Up chime from memory; fall back to MessageBeep."""
    mod = winsound
    if mod is None:
        try:  # pragma: no cover - defensive fallback
            import winsound as _winsound  # type: ignore[import-not-found]

            mod = _winsound
        except Exception:
            return
    if category == "ready":
        fallback_attr = "MB_ICONASTERISK"
    else:
        fallback_attr = "MB_ICONEXCLAMATION"
    try:
        wav_bytes = _synthesize_chime_wav(category)
        # Synchronous memory playback runs inside the notifier worker thread; never pass
        # SND_ASYNC so the Win32 buffer pointer cannot dangle or truncate overlapping notes.
        flags = int(mod.SND_MEMORY) | int(mod.SND_NODEFAULT)
        mod.PlaySound(wav_bytes, flags)
    except Exception:
        try:
            fallback = getattr(mod, fallback_attr, getattr(mod, "MB_OK", 0))
            mod.MessageBeep(fallback)
        except Exception:
            pass


class SystemSoundNotifier:
    """Debounced, non-blocking native system sound notifier."""

    def __init__(
        self,
        *,
        player: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cooldown_sec: float = 3.0,
        min_interval_sec: float = 0.8,
        enabled: bool | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._clock = clock
        self._cooldown_sec = max(0.0, float(cooldown_sec))
        self._min_interval_sec = max(0.0, float(min_interval_sec))
        if player is not None:
            self._player: Callable[[str], None] | None = player
            self._supported = True
        elif os.name == "nt":
            self._player = _play_windows
            self._supported = True
        else:
            self._player = None
            self._supported = False
        self._enabled = _env_enabled(env) if enabled is None else bool(enabled)
        self._cond = threading.Condition()
        self._closed = False
        self._worker: threading.Thread | None = None
        self._pending: str | None = None
        self._pending_due_at: float | None = None
        self._last_by_key: dict[tuple[str, str], float] = {}
        self._last_global: float | None = None

    @classmethod
    def from_env(
        cls,
        *,
        clock: Callable[[], float] = time.monotonic,
        player: Callable[[str], None] | None = None,
        cooldown_sec: float = 3.0,
        min_interval_sec: float = 0.8,
        env: Mapping[str, str] | None = None,
    ) -> "SystemSoundNotifier":
        return cls(
            player=player,
            clock=clock,
            cooldown_sec=cooldown_sec,
            min_interval_sec=min_interval_sec,
            env=env,
        )

    def status(self) -> dict[str, Any]:
        with self._cond:
            closed = self._closed
        return {
            "enabled": bool(self._enabled and not closed),
            "supported": bool(self._supported),
            "mode": "system_sound",
            "triggers": list(SOUND_CATEGORIES),
        }

    def _ensure_worker_locked(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            worker = threading.Thread(target=self._run, name="teamupd-sound-notify", daemon=True)
            self._worker = worker
            worker.start()

    def on_event(self, ev: dict[str, Any]) -> None:
        """Classify, debounce, and enqueue playback without blocking the caller."""
        category = classify_sound_event(ev)
        if category is None:
            return
        if not self._enabled or not self._supported:
            return
        task_key = _event_task_key(ev)
        now = float(self._clock())
        with self._cond:
            if self._closed:
                return
            key = (category, task_key)
            last_key = self._last_by_key.get(key)
            if last_key is not None and (now - last_key) < self._cooldown_sec:
                return
            if len(self._last_by_key) > 512:
                self._last_by_key = {
                    k: ts for k, ts in self._last_by_key.items() if (now - ts) < self._cooldown_sec
                }
                if len(self._last_by_key) > 512:
                    newest = sorted(self._last_by_key.items(), key=lambda item: item[1], reverse=True)[:512]
                    self._last_by_key = dict(newest)
            last_global = self._last_global
            if last_global is not None and (now - last_global) < self._min_interval_sec:
                if category != "attention":
                    return
                if self._pending == "ready":
                    # Upgrade an untaken ready slot in place, keeping its due time.
                    self._pending = "attention"
                elif self._pending is None:
                    # Ready was already taken for playback: defer attention until the global window reopens.
                    self._pending = "attention"
                    self._pending_due_at = last_global + self._min_interval_sec
                # An already pending attention coalesces short-window repeats into a single cue.
                self._last_by_key[key] = now
                self._ensure_worker_locked()
                self._cond.notify_all()
                return
            if self._pending == "attention" and category == "ready":
                # Never let a ready cue overwrite an untaken higher-priority attention slot.
                return
            self._last_by_key[key] = now
            self._last_global = now
            self._pending = category
            self._pending_due_at = None
            self._ensure_worker_locked()
            self._cond.notify_all()

    def _run(self) -> None:
        while True:
            with self._cond:
                while self._pending is None and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                due_at = self._pending_due_at
                if due_at is not None:
                    remaining = due_at - float(self._clock())
                    if remaining > _DUE_EPSILON_SEC:
                        # Bounded slices keep close() responsive while still waking promptly once
                        # an injected clock crosses the deferred attention due timestamp.
                        self._cond.wait(timeout=min(remaining, 0.05))
                        continue
                category = self._pending
                self._pending = None
                self._pending_due_at = None
                self._last_global = float(self._clock())
            player = self._player
            if player is None:
                continue
            try:
                player(category)
            except Exception:
                pass

    def close(self) -> None:
        """Wake and stop the worker thread; idempotent."""
        with self._cond:
            self._closed = True
            self._pending = None
            self._pending_due_at = None
            worker = self._worker
            self._cond.notify_all()
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=1.0)
