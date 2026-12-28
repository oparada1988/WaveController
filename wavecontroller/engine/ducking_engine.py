"""
Sidechain Audio Ducking Engine for WaveController.

Monitors a trigger channel's real-time pre-fader peak level (e.g., Microphone)
via PeakMonitor and applies a smooth exponential attack / hold / release
attenuation multiplier to selected target channels and submixes through
PipeWireManager — strictly WITHOUT modifying the user's saved slider positions
or breaking WaveController's zero-bleed contract.
"""

import copy
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .config_manager import config_manager as default_config_manager
from ..utils.logger import get_logger

log = get_logger("AudioDucking")

DEFAULT_DUCKING_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "trigger_channel_id": "mic",
    "target_channel_ids": [],
    "target_mix_ids": ["personal"],
    "threshold_db": -32.0,
    "duck_amount_db": -12.0,
    "attack_ms": 40,
    "hold_ms": 350,
    "release_ms": 450,
}

_TICK_INTERVAL_S = 0.040  # 25 Hz smooth sidechain envelope follower
_SNAP_RELEASE_DB = 0.08


def peak_to_db(peak: float) -> float:
    """Converts WaveController's normalized perceptual peak [0.0..1.0] to dBFS."""
    p = float(peak or 0.0)
    if p <= 0.002:
        return -96.0
    p = max(0.0, min(1.0, p))
    return -54.0 + (p * 54.0)


def db_to_gain(db: float) -> float:
    """Converts attenuation in dB (<= 0.0) into a linear gain multiplier in (0.0..1.0]."""
    if db >= 0.0:
        return 1.0
    return max(0.02, min(1.0, 10.0 ** (float(db) / 20.0)))


def compute_ducking_step(
    trigger_db: float,
    threshold_db: float,
    duck_amount_db: float,
    current_reduction_db: float,
    hold_remaining_ms: float,
    dt_ms: float,
    attack_ms: float,
    hold_ms: float,
    release_ms: float,
) -> Tuple[float, float]:
    """
    Pure sidechain envelope step.

    Returns (next_reduction_db, next_hold_remaining_ms), where reduction_db <= 0.0.
    """
    target_duck_db = min(0.0, float(duck_amount_db))
    dt = max(1.0, float(dt_ms))
    cur = min(0.0, float(current_reduction_db))
    hold_rem = max(0.0, float(hold_remaining_ms))

    if float(trigger_db) >= float(threshold_db):
        # Signal exceeds threshold: refresh hold timer and ramp down toward target_duck_db
        hold_rem = max(0.0, float(hold_ms))
        tau = max(1.0, float(attack_ms))
        alpha = 1.0 - math.exp(-dt / tau)
        nxt = cur + (target_duck_db - cur) * alpha
        if abs(target_duck_db - nxt) < _SNAP_RELEASE_DB:
            nxt = target_duck_db
        return min(0.0, nxt), hold_rem

    # Signal below threshold
    if hold_rem > 0.0:
        hold_rem = max(0.0, hold_rem - dt)
        return cur, hold_rem

    if abs(cur) < _SNAP_RELEASE_DB:
        return 0.0, 0.0

    tau = max(1.0, float(release_ms))
    alpha = 1.0 - math.exp(-dt / tau)
    nxt = cur + (0.0 - cur) * alpha
    if abs(nxt) < _SNAP_RELEASE_DB:
        nxt = 0.0
    return min(0.0, nxt), 0.0


def normalize_ducking_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Sanitizes and clamps an audio ducking configuration dictionary."""
    cfg = copy.deepcopy(DEFAULT_DUCKING_CONFIG)
    if isinstance(raw, dict):
        cfg.update(raw)

    cfg["enabled"] = bool(cfg.get("enabled", False))
    cfg["trigger_channel_id"] = str(cfg.get("trigger_channel_id") or "mic").strip() or "mic"

    targets = cfg.get("target_channel_ids", [])
    if not isinstance(targets, list):
        targets = []
    # Deduplicate and never allow trigger channel to duck itself
    trig_low = cfg["trigger_channel_id"].lower()
    seen = set()
    clean_targets = []
    for ch in targets:
        s = str(ch or "").strip()
        if s and s.lower() != trig_low and s not in seen:
            seen.add(s)
            clean_targets.append(s)
    cfg["target_channel_ids"] = clean_targets

    mixes = cfg.get("target_mix_ids", [])
    if not isinstance(mixes, list):
        mixes = []
    cfg["target_mix_ids"] = [str(m).strip() for m in mixes if str(m or "").strip()]

    cfg["threshold_db"] = round(max(-54.0, min(-4.0, float(cfg.get("threshold_db", -32.0)))), 1)
    duck_amt = float(cfg.get("duck_amount_db", -12.0))
    if duck_amt > 0.0:
        duck_amt = -duck_amt
    cfg["duck_amount_db"] = round(max(-36.0, min(-1.0, duck_amt)), 1)

    cfg["attack_ms"] = int(max(5, min(1000, round(float(cfg.get("attack_ms", 40))))))
    cfg["hold_ms"] = int(max(0, min(5000, round(float(cfg.get("hold_ms", 350))))))
    cfg["release_ms"] = int(max(20, min(5000, round(float(cfg.get("release_ms", 450))))))
    return cfg


class AudioDuckingEngine:
    """Real-time sidechain ducking controller integrated with PeakMonitor and PipeWireManager."""

    def __init__(self, pipewire_mgr=None, peak_monitor=None, cfg_mgr=None):
        self.pipewire_mgr = pipewire_mgr
        self.peak_monitor = peak_monitor
        self.cfg = cfg_mgr if cfg_mgr is not None else default_config_manager

        self._lock = threading.RLock()
        self._config: Dict[str, Any] = normalize_ducking_config(self.cfg.get("audio_ducking", {}))
        self._running = False
        self._is_sleeping = False
        self._thread: Optional[threading.Thread] = None
        self._wakeup_event = threading.Event()

        # Envelope state
        self._current_reduction_db: float = 0.0
        self._hold_remaining_ms: float = 0.0
        self._last_trigger_db: float = -96.0
        self._applied_pairs: Set[Tuple[str, str]] = set()
        self._last_pushed_scale: Optional[float] = None
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            self._wakeup_event.set()
            self._thread = threading.Thread(target=self._run_loop, daemon=True, name="WaveController-Ducking")
            self._thread.start()

    def stop(self):
        with self._lock:
            self._running = False
            self._wakeup_event.set()
        if self._thread and self._thread.is_alive():
            try:
                self._thread.join(timeout=0.5)
            except Exception:
                pass
        self._release_all_immediately()

    def on_system_suspend(self):
        with self._lock:
            self._is_sleeping = True
        self._release_all_immediately()

    def on_system_resume(self):
        with self._lock:
            self._is_sleeping = False
            self._wakeup_event.set()

    def add_listener(self, cb: Callable[[Dict[str, Any]], None]):
        with self._lock:
            if cb and cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[Dict[str, Any]], None]):
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def _notify_listeners(self):
        status = self.get_live_status()
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(status)
            except Exception:
                pass

    # --- Configuration ---
    def get_config(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._config)

    def reload_from_config(self):
        raw = self.cfg.get("audio_ducking", {})
        with self._lock:
            self._config = normalize_ducking_config(raw)
            enabled = self._config["enabled"]
        if not enabled:
            self._release_all_immediately()
        self._wakeup_event.set()
        self._notify_listeners()

    def update_config(self, partial: Dict[str, Any], save: bool = True) -> Dict[str, Any]:
        with self._lock:
            merged = dict(self._config)
            if isinstance(partial, dict):
                merged.update(partial)
            old_enabled = self._config["enabled"]
            self._config = normalize_ducking_config(merged)
            new_cfg = copy.deepcopy(self._config)
        if save:
            self.cfg.set("audio_ducking", new_cfg, immediate=True)
        if old_enabled and not new_cfg["enabled"]:
            self._release_all_immediately()
        self._wakeup_event.set()
        self._notify_listeners()
        return new_cfg

    def set_enabled(self, enabled: bool) -> bool:
        cfg = self.update_config({"enabled": bool(enabled)}, save=True)
        return cfg["enabled"]

    def toggle_enabled(self) -> bool:
        with self._lock:
            curr = self._config["enabled"]
        return self.set_enabled(not curr)

    def get_live_status(self) -> Dict[str, Any]:
        with self._lock:
            red = round(self._current_reduction_db, 2)
            cfg = copy.deepcopy(self._config)
            return {
                **cfg,
                "is_ducking": bool(cfg["enabled"] and red < -0.2),
                "current_reduction_db": red,
                "multiplier": round(db_to_gain(red), 4),
                "trigger_db": round(self._last_trigger_db, 1),
            }

    # --- Internal execution ---
    def _resolve_target_pairs(self, cfg: Dict[str, Any]) -> Set[Tuple[str, str]]:
        """Computes all active (channel_id, mix_id) pairs eligible for ducking."""
        if not self.pipewire_mgr:
            return set()

        target_channels = list(cfg.get("target_channel_ids") or [])
        if not target_channels:
            return set()

        configured_mixes = list(cfg.get("target_mix_ids") or [])
        if not configured_mixes:
            # Empty target_mix_ids means duck across all configured mixes
            with self.pipewire_mgr._lock:
                configured_mixes = [m.get("id") for m in self.pipewire_mgr.mixes if m.get("id")]

        pairs: Set[Tuple[str, str]] = set()
        trig_low = str(cfg.get("trigger_channel_id", "mic")).lower()
        for ch_id in target_channels:
            if ch_id.lower() == trig_low:
                continue
            for mx_id in configured_mixes:
                canon_mx = self.pipewire_mgr._match_mix_id(mx_id) if hasattr(self.pipewire_mgr, "_match_mix_id") else mx_id
                if hasattr(self.pipewire_mgr, "is_channel_mix_enabled") and not self.pipewire_mgr.is_channel_mix_enabled(ch_id, canon_mx):
                    continue
                pairs.add((ch_id, canon_mx))
        return pairs

    def _release_all_immediately(self):
        with self._lock:
            self._current_reduction_db = 0.0
            self._hold_remaining_ms = 0.0
            self._last_pushed_scale = None
            stale = list(self._applied_pairs)
            self._applied_pairs.clear()

        if self.pipewire_mgr:
            if hasattr(self.pipewire_mgr, "set_ducking_multiplier"):
                for ch_id, mx_id in stale:
                    try:
                        self.pipewire_mgr.set_ducking_multiplier(ch_id, mx_id, 1.0)
                    except Exception:
                        pass
            elif hasattr(self.pipewire_mgr, "clear_ducking_multipliers"):
                try:
                    self.pipewire_mgr.clear_ducking_multipliers()
                except Exception:
                    pass

    def step_once(self, dt_ms: float) -> float:
        """Runs a single deterministic ducking tick and returns the current linear multiplier."""
        with self._lock:
            enabled = bool(self._config["enabled"])
            sleeping = self._is_sleeping
            if not enabled or sleeping:
                need_release = bool(self._applied_pairs) or abs(self._current_reduction_db) > 0.0
                cfg = None
            else:
                need_release = False
                cfg = {
                    "trigger_channel_id": self._config["trigger_channel_id"],
                    "target_channel_ids": list(self._config["target_channel_ids"]),
                    "target_mix_ids": list(self._config["target_mix_ids"]),
                    "threshold_db": self._config["threshold_db"],
                    "duck_amount_db": self._config["duck_amount_db"],
                    "attack_ms": self._config["attack_ms"],
                    "hold_ms": self._config["hold_ms"],
                    "release_ms": self._config["release_ms"],
                }

        if need_release:
            self._release_all_immediately()
            return 1.0

        if cfg is None:
            return 1.0

        # Read pre-fader trigger peak from PeakMonitor
        trig_peak = 0.0
        if self.peak_monitor and hasattr(self.peak_monitor, "get_channel_peak"):
            try:
                trig_peak = float(self.peak_monitor.get_channel_peak(cfg["trigger_channel_id"]) or 0.0)
            except Exception:
                trig_peak = 0.0
        trig_db = peak_to_db(trig_peak)

        with self._lock:
            prev_active = self._current_reduction_db < -0.2
            next_red, next_hold = compute_ducking_step(
                trigger_db=trig_db,
                threshold_db=cfg["threshold_db"],
                duck_amount_db=cfg["duck_amount_db"],
                current_reduction_db=self._current_reduction_db,
                hold_remaining_ms=self._hold_remaining_ms,
                dt_ms=dt_ms,
                attack_ms=cfg["attack_ms"],
                hold_ms=cfg["hold_ms"],
                release_ms=cfg["release_ms"],
            )
            self._current_reduction_db = next_red
            self._hold_remaining_ms = next_hold
            self._last_trigger_db = trig_db
            now_active = next_red < -0.2
            has_applied = bool(self._applied_pairs)

        scale = db_to_gain(next_red)
        # Fast idle short-circuit: skip _resolve_target_pairs & PipeWire dispatch when completely idle
        if scale >= 0.999 and not has_applied:
            self._last_pushed_scale = None
            if prev_active != now_active:
                self._notify_listeners()
            return scale

        active_pairs = self._resolve_target_pairs(cfg)

        with self._lock:
            prev_pairs = set(self._applied_pairs)
            removed_pairs = self._applied_pairs - active_pairs
            if scale < 0.999:
                self._applied_pairs = set(active_pairs)
            else:
                # Returning to unity gain: clear tracked pairs after releasing them
                removed_pairs |= self._applied_pairs
                self._applied_pairs.clear()
                self._last_pushed_scale = None

        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_ducking_multiplier"):
            for ch_id, mx_id in removed_pairs:
                try:
                    self.pipewire_mgr.set_ducking_multiplier(ch_id, mx_id, 1.0)
                except Exception:
                    pass
            if scale < 0.999:
                pairs_changed = (active_pairs != prev_pairs)
                scale_changed = (
                    self._last_pushed_scale is None
                    or abs(scale - self._last_pushed_scale) >= 0.008
                )
                if pairs_changed or scale_changed:
                    self._last_pushed_scale = scale
                    for ch_id, mx_id in active_pairs:
                        try:
                            self.pipewire_mgr.set_ducking_multiplier(ch_id, mx_id, scale)
                        except Exception:
                            pass

        if prev_active != now_active:
            self._notify_listeners()

        return scale

    def _run_loop(self):
        last_ts = time.monotonic()
        while self._running:
            with self._lock:
                enabled = self._config["enabled"] and not self._is_sleeping
                has_residual = bool(self._applied_pairs) or abs(self._current_reduction_db) > 0.0

            if not enabled and not has_residual:
                self._wakeup_event.clear()
                self._wakeup_event.wait(timeout=0.5)
                last_ts = time.monotonic()
                continue

            now = time.monotonic()
            dt_ms = max(10.0, min(250.0, (now - last_ts) * 1000.0))
            last_ts = now
            try:
                self.step_once(dt_ms)
            except Exception as e:
                log.debug(f"[AudioDucking] tick error: {e}")
            time.sleep(_TICK_INTERVAL_S)
