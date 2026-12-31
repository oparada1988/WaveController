"""
Named Profiles Manager for WaveController.

Captures and restores complete studio presets — channels, mixes, app assignments,
submix volumes/mutes, built-in & external DSP FX racks, Audio Ducking rules, and
Elgato hardware settings (gain, HP volume, monitor mix, 48V, Clipguard, low-cut,
low-Z, and LED ring colors) — stored as atomic JSON snapshots in
~/.config/WaveController/profiles/.
"""

import copy
import datetime
import json
import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config_manager import config_manager as default_config_manager
from ..utils.logger import get_logger

log = get_logger("ProfileManager")

PROFILE_SCHEMA_VERSION = 1

_DSP_CONFIG_KEYS = (
    "dsp_highpass",
    "dsp_noise_suppression",
    "dsp_noise_engine",
    "dsp_noise_gate",
    "dsp_equalizer",
    "dsp_compressor",
    "dsp_deesser",
    "dsp_limiter",
)

_HARDWARE_PROFILE_KEYS = (
    "gain_db",
    "headphone_volume",
    "monitor_mix",
    "phantom_power",
    "clipguard",
    "low_cut",
    "low_impedance",
    "led_colors",
    "led_brightness_pct",
    "led_inner_brightness_pct",
)


def slugify_profile_name(name: str) -> str:
    """Converts a human-readable profile name into a safe filesystem slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (name or "").strip().lower()).strip("._-")
    return cleaned or "profile"


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


class ProfileManager:
    """Thread-safe manager for saving, loading, renaming, and deleting Named Profiles."""

    def __init__(self, profiles_dir: Optional[str] = None, cfg_mgr=None):
        self.cfg = cfg_mgr if cfg_mgr is not None else default_config_manager
        base_dir = getattr(self.cfg, "config_dir", os.path.expanduser("~/.config/WaveController"))
        self.profiles_dir = profiles_dir or os.path.join(base_dir, "profiles")
        self._lock = threading.RLock()
        self._listeners: List[Callable[[str, str], None]] = []
        os.makedirs(self.profiles_dir, exist_ok=True)

    # --- Listener registration ---
    def add_listener(self, cb: Callable[[str, str], None]):
        """Registers a listener callback(event_type, profile_name) for profile changes."""
        with self._lock:
            if cb and cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[str, str], None]):
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def _notify(self, event_type: str, profile_name: str):
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event_type, profile_name)
            except TypeError:
                try:
                    cb()
                except Exception as e:
                    log.warning(f"Profile listener error: {e}")
            except Exception as e:
                log.warning(f"Profile listener error: {e}")

    # --- Path / lookup helpers ---
    def _iter_profile_files(self) -> List[str]:
        os.makedirs(self.profiles_dir, exist_ok=True)
        files = []
        try:
            for entry in os.listdir(self.profiles_dir):
                if entry.endswith(".json") and not entry.endswith(".tmp"):
                    files.append(os.path.join(self.profiles_dir, entry))
        except OSError:
            pass
        return sorted(files)

    def _read_profile_file(self, path: str) -> Optional[Dict[str, Any]]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("name"):
                return data
        except Exception as e:
            log.warning(f"Failed to read profile file {path}: {e}")
        return None

    def _write_profile_file(self, path: str, payload: Dict[str, Any]):
        os.makedirs(self.profiles_dir, exist_ok=True)
        tmp_path = f"{path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    def _find_profile_path(self, name: str) -> Optional[str]:
        target_norm = (name or "").strip().lower()
        if not target_norm:
            return None
        for path in self._iter_profile_files():
            data = self._read_profile_file(path)
            if data and str(data.get("name", "")).strip().lower() == target_norm:
                return path
        # Fallback direct slug match
        slug_path = os.path.join(self.profiles_dir, f"{slugify_profile_name(name)}.json")
        if os.path.isfile(slug_path):
            return slug_path
        return None

    def _allocate_path_for_name(self, name: str) -> str:
        existing = self._find_profile_path(name)
        if existing:
            return existing
        base_slug = slugify_profile_name(name)
        candidate = os.path.join(self.profiles_dir, f"{base_slug}.json")
        idx = 2
        while os.path.exists(candidate):
            candidate = os.path.join(self.profiles_dir, f"{base_slug}_{idx}.json")
            idx += 1
        return candidate

    # --- Query methods ---
    def get_active_profile(self) -> str:
        return str(self.cfg.get("active_profile", "") or "")

    def profile_exists(self, name: str) -> bool:
        with self._lock:
            return self._find_profile_path(name) is not None

    def get_profile(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            path = self._find_profile_path(name)
            if not path:
                return None
            return self._read_profile_file(path)

    def list_profiles(self) -> List[Dict[str, Any]]:
        """Returns metadata summaries for all saved profiles, sorted alphabetically."""
        with self._lock:
            active_low = self.get_active_profile().strip().lower()
            items = []
            for path in self._iter_profile_files():
                data = self._read_profile_file(path)
                if not data:
                    continue
                name = str(data.get("name", "")).strip()
                mixer = data.get("mixer") or {}
                items.append({
                    "name": name,
                    "slug": os.path.splitext(os.path.basename(path))[0],
                    "description": str(data.get("description", "") or ""),
                    "created_at": str(data.get("created_at", "") or ""),
                    "updated_at": str(data.get("updated_at", "") or ""),
                    "channel_count": len(mixer.get("channels") or []),
                    "mix_count": len(mixer.get("mixes") or []),
                    "is_active": bool(active_low and name.lower() == active_low),
                })
            items.sort(key=lambda item: item["name"].lower())
            return items

    # --- Snapshot building ---
    def build_snapshot(
        self,
        name: str,
        pipewire_mgr=None,
        hardware_mgr=None,
        ducking_engine=None,
        description: str = "",
        created_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Captures a complete serializable snapshot of current mixer, FX, ducking, and hardware state."""
        if pipewire_mgr is not None:
            lock = getattr(pipewire_mgr, "_lock", None)
            if lock:
                with lock:
                    mixer_snap = {
                        "channels": copy.deepcopy(getattr(pipewire_mgr, "channels", [])),
                        "mixes": copy.deepcopy(getattr(pipewire_mgr, "mixes", [])),
                        "assigned_apps": copy.deepcopy(getattr(pipewire_mgr, "assigned_apps", {})),
                        "channel_states": copy.deepcopy(getattr(pipewire_mgr, "channel_states", {})),
                        "channel_master_states": copy.deepcopy(getattr(pipewire_mgr, "channel_master_states", {})),
                        "mix_states": copy.deepcopy(getattr(pipewire_mgr, "mix_states", {})),
                    }
            else:
                mixer_snap = {
                    "channels": copy.deepcopy(getattr(pipewire_mgr, "channels", [])),
                    "mixes": copy.deepcopy(getattr(pipewire_mgr, "mixes", [])),
                    "assigned_apps": copy.deepcopy(getattr(pipewire_mgr, "assigned_apps", {})),
                    "channel_states": copy.deepcopy(getattr(pipewire_mgr, "channel_states", {})),
                    "channel_master_states": copy.deepcopy(getattr(pipewire_mgr, "channel_master_states", {})),
                    "mix_states": copy.deepcopy(getattr(pipewire_mgr, "mix_states", {})),
                }
        else:
            mixer_snap = {
                "channels": copy.deepcopy(self.cfg.get("channels", []) or []),
                "mixes": copy.deepcopy(self.cfg.get("mixes", []) or []),
                "assigned_apps": copy.deepcopy(self.cfg.get("assigned_apps", {}) or {}),
                "channel_states": copy.deepcopy(self.cfg.get("channel_states", {}) or {}),
                "channel_master_states": copy.deepcopy(self.cfg.get("channel_master_states", {}) or {}),
                "mix_states": copy.deepcopy(self.cfg.get("mix_states", {}) or {}),
            }

        fx_snap: Dict[str, Any] = {
            "channel_fx": copy.deepcopy(self.cfg.get("channel_fx", {}) or {}),
            "external_plugin_enabled": copy.deepcopy(self.cfg.get("external_plugin_enabled", {}) or {}),
        }
        for key in _DSP_CONFIG_KEYS:
            val = self.cfg.get(key, None)
            if val is not None:
                fx_snap[key] = copy.deepcopy(val)

        if ducking_engine is not None and hasattr(ducking_engine, "get_config"):
            ducking_snap = copy.deepcopy(ducking_engine.get_config())
        else:
            ducking_snap = copy.deepcopy(self.cfg.get("audio_ducking", {}) or {})

        cfg_hw = copy.deepcopy(self.cfg.get("hardware_settings", {}) or {})
        hw_snap: Dict[str, Any] = {}
        for key in _HARDWARE_PROFILE_KEYS:
            if key in cfg_hw:
                hw_snap[key] = copy.deepcopy(cfg_hw[key])

        if hardware_mgr is not None:
            hw_snap["gain_db"] = int(round(float(getattr(hardware_mgr, "hardware_gain_db", hw_snap.get("gain_db", 45)))))
            hw_snap["headphone_volume"] = int(round(float(getattr(hardware_mgr, "headphone_volume", hw_snap.get("headphone_volume", 70)))))
            hw_snap["monitor_mix"] = int(round(float(getattr(hardware_mgr, "monitor_mix", hw_snap.get("monitor_mix", 50)))))
            hw_snap["phantom_power"] = bool(getattr(hardware_mgr, "phantom_power_48v", hw_snap.get("phantom_power", False)))
            hw_snap["clipguard"] = bool(getattr(hardware_mgr, "clipguard_enabled", hw_snap.get("clipguard", True)))
            hw_snap["low_cut"] = str(getattr(hardware_mgr, "low_cut_filter", hw_snap.get("low_cut", "80Hz")))
            hw_snap["low_impedance"] = bool(getattr(hardware_mgr, "low_impedance_mode", hw_snap.get("low_impedance", False)))
            if hasattr(hardware_mgr, "led_colors") and isinstance(hardware_mgr.led_colors, dict):
                hw_snap["led_colors"] = copy.deepcopy(hardware_mgr.led_colors)
            bri_val = getattr(hardware_mgr, "led_brightness_pct", None)
            if isinstance(bri_val, (int, float)) and not isinstance(bri_val, bool):
                hw_snap["led_brightness_pct"] = max(5, min(100, int(round(float(bri_val)))))
            ib_val = getattr(hardware_mgr, "led_inner_brightness_pct", None)
            if isinstance(ib_val, (int, float)) and not isinstance(ib_val, bool):
                hw_snap["led_inner_brightness_pct"] = max(5, min(100, int(round(float(ib_val)))))

        now_iso = _utc_now_iso()
        return {
            "schema_version": PROFILE_SCHEMA_VERSION,
            "name": name.strip(),
            "description": (description or "").strip(),
            "created_at": created_at or now_iso,
            "updated_at": now_iso,
            "mixer": mixer_snap,
            "fx": fx_snap,
            "ducking": ducking_snap,
            "hardware": hw_snap,
        }

    # --- CRUD & Apply ---
    def save_profile(
        self,
        name: str,
        pipewire_mgr=None,
        hardware_mgr=None,
        ducking_engine=None,
        description: str = "",
    ) -> Tuple[bool, str]:
        clean_name = (name or "").strip()
        if not clean_name:
            return False, "Profile name cannot be empty."

        with self._lock:
            path = self._allocate_path_for_name(clean_name)
            existing = self._read_profile_file(path) if os.path.isfile(path) else None
            created_at = existing.get("created_at") if existing else None
            if not description and existing:
                description = str(existing.get("description", "") or "")

            snapshot = self.build_snapshot(
                name=clean_name,
                pipewire_mgr=pipewire_mgr,
                hardware_mgr=hardware_mgr,
                ducking_engine=ducking_engine,
                description=description,
                created_at=created_at,
            )
            try:
                self._write_profile_file(path, snapshot)
                self.cfg.set("active_profile", clean_name, immediate=True)
            except Exception as e:
                log.error(f"Failed to save profile '{clean_name}': {e}")
                return False, f"Failed to save profile: {e}"

        log.info(f"[ProfileManager] Saved profile '{clean_name}' ({len(snapshot['mixer']['channels'])} channels, {len(snapshot['mixer']['mixes'])} mixes)")
        self._notify("saved", clean_name)
        return True, f"Saved profile '{clean_name}'."

    def load_profile(
        self,
        name: str,
        pipewire_mgr=None,
        hardware_mgr=None,
        ducking_engine=None,
    ) -> Tuple[bool, str]:
        clean_name = (name or "").strip()
        with self._lock:
            snapshot = self.get_profile(clean_name)
            if not snapshot:
                return False, f"Profile '{clean_name}' not found."

            canonical_name = str(snapshot.get("name", clean_name)).strip()
            mixer = snapshot.get("mixer") or {}
            fx = snapshot.get("fx") or {}
            ducking = snapshot.get("ducking")
            hardware = snapshot.get("hardware") or {}

            # 1. Persist merged state atomically to config_manager
            updates: Dict[str, Any] = {
                "active_profile": canonical_name,
            }
            for key in ("channels", "mixes", "assigned_apps", "channel_states", "channel_master_states", "mix_states"):
                if key in mixer:
                    updates[key] = copy.deepcopy(mixer[key])

            if "channel_fx" in fx:
                updates["channel_fx"] = copy.deepcopy(fx["channel_fx"])
            if "external_plugin_enabled" in fx:
                updates["external_plugin_enabled"] = copy.deepcopy(fx["external_plugin_enabled"])
            for key in _DSP_CONFIG_KEYS:
                if key in fx:
                    updates[key] = copy.deepcopy(fx[key])

            if isinstance(ducking, dict) and ducking:
                updates["audio_ducking"] = copy.deepcopy(ducking)

            if isinstance(hardware, dict) and hardware:
                merged_hw = copy.deepcopy(self.cfg.get("hardware_settings", {}) or {})
                for key in _HARDWARE_PROFILE_KEYS:
                    if key in hardware:
                        merged_hw[key] = copy.deepcopy(hardware[key])
                updates["hardware_settings"] = merged_hw

            self.cfg.update(updates, immediate=True)

        # 2. Apply live mixer & routing state cleanly (outside profile lock to avoid lock inversion)
        if pipewire_mgr is not None:
            try:
                if hasattr(pipewire_mgr, "apply_profile_state"):
                    pipewire_mgr.apply_profile_state(mixer)
                else:
                    if hasattr(pipewire_mgr, "reload_channel_fx"):
                        pipewire_mgr.reload_channel_fx()
            except Exception as e:
                log.warning(f"[ProfileManager] Error applying mixer state for '{canonical_name}': {e}")

        # 3. Apply Elgato hardware state atomically
        if hardware_mgr is not None and isinstance(hardware, dict) and hardware:
            try:
                if isinstance(hardware.get("led_colors"), dict):
                    hardware_mgr.led_colors = copy.deepcopy(hardware["led_colors"])
                    caps = (
                        hardware_mgr.get_elgato_capabilities()
                        if hasattr(hardware_mgr, "get_elgato_capabilities")
                        else {}
                    )
                    if not isinstance(caps, dict) or not caps.get("has_custom_mute_led", False):
                        hardware_mgr.led_colors["mute"] = "#FF0000"
                if "led_brightness_pct" in hardware and hasattr(hardware_mgr, "led_brightness_pct"):
                    hardware_mgr.led_brightness_pct = max(5, min(100, int(round(float(hardware["led_brightness_pct"])))))
                if "led_inner_brightness_pct" in hardware and hasattr(hardware_mgr, "led_inner_brightness_pct"):
                    hardware_mgr.led_inner_brightness_pct = max(5, min(100, int(round(float(hardware["led_inner_brightness_pct"])))))
                hardware_mgr.hardware_gain_db = int(round(float(hardware.get("gain_db", getattr(hardware_mgr, "hardware_gain_db", 45)))))
                hardware_mgr.headphone_volume = int(round(float(hardware.get("headphone_volume", getattr(hardware_mgr, "headphone_volume", 70)))))
                hardware_mgr.monitor_mix = int(round(float(hardware.get("monitor_mix", getattr(hardware_mgr, "monitor_mix", 50)))))
                hardware_mgr.mic_pc_crossfade = hardware_mgr.monitor_mix
                hardware_mgr.phantom_power_48v = bool(hardware.get("phantom_power", getattr(hardware_mgr, "phantom_power_48v", False)))
                hardware_mgr.clipguard_enabled = bool(hardware.get("clipguard", getattr(hardware_mgr, "clipguard_enabled", True)))
                hardware_mgr.low_cut_filter = str(hardware.get("low_cut", getattr(hardware_mgr, "low_cut_filter", "80Hz")))
                hardware_mgr.low_impedance_mode = bool(hardware.get("low_impedance", getattr(hardware_mgr, "low_impedance_mode", False)))
                if hasattr(hardware_mgr, "apply_saved_hardware_settings"):
                    hardware_mgr.apply_saved_hardware_settings()
            except Exception as e:
                log.warning(f"[ProfileManager] Error applying hardware state for '{canonical_name}': {e}")

        # 4. Reload Audio Ducking engine
        if ducking_engine is not None and hasattr(ducking_engine, "reload_from_config"):
            try:
                ducking_engine.reload_from_config()
            except Exception as e:
                log.warning(f"[ProfileManager] Error reloading ducking for '{canonical_name}': {e}")

        log.info(f"[ProfileManager] Switched active profile to '{canonical_name}'")
        self._notify("loaded", canonical_name)
        return True, f"Switched to profile '{canonical_name}'."

    def rename_profile(self, old_name: str, new_name: str) -> Tuple[bool, str]:
        old_clean = (old_name or "").strip()
        new_clean = (new_name or "").strip()
        if not old_clean or not new_clean:
            return False, "Profile names cannot be empty."

        with self._lock:
            old_path = self._find_profile_path(old_clean)
            if not old_path:
                return False, f"Profile '{old_clean}' not found."
            existing_new = self._find_profile_path(new_clean)
            if existing_new and os.path.abspath(existing_new) != os.path.abspath(old_path):
                return False, f"A profile named '{new_clean}' already exists."

            data = self._read_profile_file(old_path)
            if not data:
                return False, f"Could not read profile '{old_clean}'."

            data["name"] = new_clean
            data["updated_at"] = _utc_now_iso()
            new_path = os.path.join(self.profiles_dir, f"{slugify_profile_name(new_clean)}.json")
            if os.path.exists(new_path) and os.path.abspath(new_path) != os.path.abspath(old_path):
                new_path = self._allocate_path_for_name(new_clean)

            self._write_profile_file(new_path, data)
            if os.path.abspath(new_path) != os.path.abspath(old_path) and os.path.exists(old_path):
                try:
                    os.remove(old_path)
                except OSError:
                    pass

            if self.get_active_profile().strip().lower() == old_clean.lower():
                self.cfg.set("active_profile", new_clean, immediate=True)

        self._notify("renamed", new_clean)
        return True, f"Renamed profile to '{new_clean}'."

    def delete_profile(self, name: str) -> Tuple[bool, str]:
        clean_name = (name or "").strip()
        with self._lock:
            path = self._find_profile_path(clean_name)
            if not path:
                return False, f"Profile '{clean_name}' not found."
            try:
                os.remove(path)
            except OSError as e:
                return False, f"Failed to delete profile: {e}"
            if self.get_active_profile().strip().lower() == clean_name.lower():
                self.cfg.set("active_profile", "", immediate=True)

        log.info(f"[ProfileManager] Deleted profile '{clean_name}'")
        self._notify("deleted", clean_name)
        return True, f"Deleted profile '{clean_name}'."

    def duplicate_profile(self, src_name: str, dst_name: str) -> Tuple[bool, str]:
        dst_clean = (dst_name or "").strip()
        if not dst_clean:
            return False, "Destination profile name cannot be empty."
        with self._lock:
            src_data = self.get_profile(src_name)
            if not src_data:
                return False, f"Source profile '{src_name}' not found."
            if self.profile_exists(dst_clean):
                return False, f"A profile named '{dst_clean}' already exists."
            dup = copy.deepcopy(src_data)
            now_iso = _utc_now_iso()
            dup["name"] = dst_clean
            dup["created_at"] = now_iso
            dup["updated_at"] = now_iso
            dst_path = self._allocate_path_for_name(dst_clean)
            self._write_profile_file(dst_path, dup)
        self._notify("saved", dst_clean)
        return True, f"Duplicated profile to '{dst_clean}'."

    def export_profile(self, name: str, dest_path: str) -> bool:
        data = self.get_profile(name)
        if not data:
            return False
        try:
            os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
            with open(dest_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            return True
        except Exception as e:
            log.error(f"Export profile failed: {e}")
            return False

    def import_profile(self, src_path: str) -> Tuple[bool, str]:
        try:
            with open(src_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not data.get("name") or not isinstance(data.get("mixer"), dict):
                return False, "Invalid WaveController profile file."
            name = str(data["name"]).strip()
            data["schema_version"] = PROFILE_SCHEMA_VERSION
            data["updated_at"] = _utc_now_iso()
            with self._lock:
                path = self._allocate_path_for_name(name)
                self._write_profile_file(path, data)
            self._notify("saved", name)
            return True, f"Imported profile '{name}'."
        except Exception as e:
            return False, f"Failed to import profile: {e}"


profile_manager = ProfileManager()
