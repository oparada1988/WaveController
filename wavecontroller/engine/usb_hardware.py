import os
import subprocess
import threading
import time
import re
import socket
import select

from .config_manager import config_manager
from .elgato_wave import (
    elgato_manager,
    identify_elgato_profile,
    identify_elgato_symbolic_icon,
    is_elgato_audio_hint,
    NON_ELGATO_CAPABILITIES,
)
from wavecontroller.utils.logger import get_logger
from wavecontroller.utils.pipewire_utils import invalidate_pw_dump_cache, safe_pw_dump

log = get_logger("HardwareManager")

# Explicit allowlists for public PipeWire audio nodes.
# Never use `.startswith("Audio/Sink")` / `.startswith("Audio/Source")`, because PipeWire 1.4+
# exposes internal nodes (`Audio/Sink/Internal`, `Audio/Source/Internal`) that must stay hidden.
_PUBLIC_AUDIO_SINK_CLASSES = ("Audio/Sink", "Audio/Sink/Virtual")
_PUBLIC_AUDIO_SOURCE_CLASSES = ("Audio/Source", "Audio/Source/Virtual")
_INTERNAL_NODE_PREFIXES = (
    "wave_",
    "output.wave_",
    "input.wave_",
    "bluez_output_internal.",
    "bluez_input_internal.",
    "bluez_capture_internal.",
    "ee_soe_",
    "ee_sie_",
)


def compact_bus_label(raw_label: str) -> str:
    """Converts verbose hardware endpoint bus names into crisp short labels."""
    text = str(raw_label or "").strip()
    if not text:
        return ""
    low = text.lower()
    m_mic = re.match(r"^(?:microphone|mic|input|xlr(?:\s+input)?)\s*(\d+)", low)
    if m_mic:
        return f"Input {m_mic.group(1)}"
    if low.startswith("line input") or low == "line in":
        return "Line In"
    if low.startswith("aux input") or low == "aux in":
        return "Aux In"
    m_hp = re.match(r"^(?:headphone|headphones|hp)\s*(\d+)", low)
    if m_hp:
        return f"HP {m_hp.group(1)}"
    if low.startswith("line output") or low == "line out":
        return "Line Out"
    if low.startswith("aux output") or low == "aux out":
        return "Aux Out"
    stripped = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
    return stripped or text


def format_elgato_dial_mode(mode: str) -> str:
    """Converts a canonical Elgato dial_mode token into a clean human-readable label."""
    labels = {
        "gain": "Mic Gain",
        "voice_tune": "Voice Tune",
        "hp": "Headphone Volume",
        "mix": "Monitor Mix",
        "mute": "Mute",
    }
    key = str(mode or "gain").strip().lower()
    return labels.get(key, key.replace("_", " ").title())


class USBHardwareManager:
    """
    Hardware integration layer managing physical Audio Input, Output, and Duplex devices.
    Groups composite USB microphones with monitoring headphone outputs (e.g. Wave XLR, Wave:3, Fifine).
    Provides user-curated device management (Add/Remove devices, persistent nicknames, volume, gain, DSP).
    """

    def __init__(self):
        self.device_name = "Elgato Wave XLR"
        self.device_type = "generic" # "generic" or "elgato"
        hw_init = config_manager.get("hardware_settings", {})
        self.led_colors = dict(hw_init.get("led_colors", {
            "gain": "#FFFFFF",
            "gain_inner": "#00FF00",
            "hp": "#2ECC71",
            "hp_inner": "#00FF00",
            "mix": "#FF9500",
            "voice_tune": "#FFBF0F",
            "voice_tune_end": "#FF2B00",
            "mute": "#FF0000"
        }))
        self.led_colors.setdefault("gain", "#FFFFFF")
        self.led_colors.setdefault("gain_inner", "#00FF00")
        self.led_colors.setdefault("hp", "#2ECC71")
        self.led_colors.setdefault("hp_inner", "#00FF00")
        self.led_colors.setdefault("mix", "#FF9500")
        self.led_colors.setdefault("voice_tune", "#FFBF0F")
        self.led_colors.setdefault("voice_tune_end", "#FF2B00")
        self.led_colors.setdefault("mute", "#FF0000")
        self.led_brightness_pct: int = max(5, min(100, int(round(float(hw_init.get("led_brightness_pct", 100))))))
        self.led_inner_brightness_pct: int = max(5, min(100, int(round(float(hw_init.get("led_inner_brightness_pct", 100))))))
        self.exclusive_mic_lock: bool = bool(config_manager.get("hardware_settings", {}).get("exclusive_mic_lock", True))
        self.exclusive_output_lock: bool = bool(config_manager.get("hardware_settings", {}).get("exclusive_output_lock", True))
        self.discovered_devices: dict[str, dict] = {} # {device_key: dev_info_dict}
        self.inactive_devices: dict[str, dict] = {} # {device_key: dev_info_dict} for profile=off audio cards
        self.input_devices = [] # Legacy compatibility (read by mixer_matrix.py)
        
        # Load saved hardware settings from ConfigManager
        hw_settings = config_manager.get("hardware_settings", {})
        self.hardware_gain_db = hw_settings.get("gain_db", 45)
        self.phantom_power_48v = hw_settings.get("phantom_power", False)
        self.clipguard_enabled = hw_settings.get("clipguard", True)
        self.low_cut_filter = hw_settings.get("low_cut", "80Hz")
        self.hardware_mute = False
        self.headphone_volume = hw_settings.get("headphone_volume", 70)
        self.monitor_mix = hw_settings.get("monitor_mix", 50)
        self.mic_pc_crossfade = self.monitor_mix
        self.low_impedance_mode = hw_settings.get("low_impedance", False)
        self.expander_enabled = hw_settings.get("expander", False)
        self.voice_tune_enabled = hw_settings.get("voice_tune", False)
        self.voice_tune_strength = int(hw_settings.get("voice_tune_strength", 0))
        self.compressor_enabled = hw_settings.get("compressor", False)
        self.hw_eq_enabled = bool(hw_settings.get("hw_eq_enabled", False))
        self.hw_eq_bands = list(hw_settings.get("hw_eq_bands") or [
            {"index": 0, "enabled": True, "type": 0, "type_name": "High-Pass", "gain_db": 0.0, "freq_hz": 60, "q": 0.70},
            {"index": 1, "enabled": True, "type": 1, "type_name": "Low Shelf", "gain_db": 0.0, "freq_hz": 200, "q": 1.00},
            {"index": 2, "enabled": True, "type": 2, "type_name": "Bell", "gain_db": 0.0, "freq_hz": 1000, "q": 1.00},
            {"index": 3, "enabled": True, "type": 4, "type_name": "High Shelf", "gain_db": 0.0, "freq_hz": 8000, "q": 0.70},
        ])
        self.hw_expander_params = dict(hw_settings.get("hw_expander_params") or {
            "threshold_db": -44, "ratio": 2.0, "attack_ms": 10, "release_ms": 200, "range_db": 24,
        })
        self.hw_compressor_params = dict(hw_settings.get("hw_compressor_params") or {
            "threshold_db": -12, "ratio": 4, "attack_ms": 10, "release_ms": 100, "makeup_db": 6,
        })
        self._input_channel_states: dict[int, dict] = {}
        self._last_gain_set_times: dict[int, float] = {}
        
        self.is_monitoring_mic = False
        self._loopback_proc = None
        self._loopback_procs: dict[str, subprocess.Popen] = {}
        self.pipewire_mgr = None
        self.on_device_renamed_callback = None
        self.on_devices_changed_callback = None
        self.on_new_device_detected_callback = None
        self._hardware_listeners = []
        self._elgato_initialized = False
        self._is_sleeping = False
        self._restoring_hardware = False
        self._device_missing_since = {}
        self.on_device_disconnected_callback = None
        self._startup_capture_recovery_done = False
        self._profile_enforced_cards = set()
        self._output_mute_cache: dict[str, tuple[bool, float]] = {}
        self._output_mute_refreshing: set[str] = set()
        self._input_mute_cache: dict[str, tuple[bool, float]] = {}
        self._input_mute_refreshing: set[str] = set()
        self._bt_battery_cache: dict[str, tuple[int | None, float]] = {}
        self._bt_battery_refreshing: set[str] = set()
        self._bt_hfp_requested: set[str] = set()
        self._bt_hfp_releasing: set[str] = set()
        self._live_card_profiles: dict[str, tuple[int, dict, list]] = {}  # {device_key: (card_id, active_profile, profiles)}
        self._elgato_write_lock = threading.Lock()
        self._pending_elgato_writes: dict = {}
        self._elgato_writer_active = False
        self._hotplug_wake_r = None
        self._hotplug_wake_w = None
        try:
            r_fd, w_fd = os.pipe()
            os.set_blocking(r_fd, False)
            os.set_blocking(w_fd, False)
            self._hotplug_wake_r = r_fd
            self._hotplug_wake_w = w_fd
        except OSError:
            self._hotplug_wake_r = None
            self._hotplug_wake_w = None

    def get_preferred_device_profile(self, device_key: str) -> str:
        """Returns the user's saved PipeWire profile name for a device, if explicitly chosen."""
        if not device_key:
            return ""
        prefs = config_manager.get("device_preferred_profiles", {}) or {}
        if isinstance(prefs, dict):
            return str(prefs.get(str(device_key), "") or "").strip()
        return ""

    def set_preferred_device_profile(self, device_key: str, profile_name: str):
        """Persists an explicit user profile choice so sleep/wake or reconnect respects it."""
        k = str(device_key or "").strip()
        p_name = str(profile_name or "").strip()
        if not k or not p_name:
            return
        prefs = dict(config_manager.get("device_preferred_profiles", {}) or {})
        if prefs.get(k) != p_name:
            prefs[k] = p_name
            config_manager.set("device_preferred_profiles", prefs, immediate=False)

    def clear_live_card_profile_by_id(self, card_id: int):
        """Clears any cached live profile overlay for `card_id` when PipeWire emits a fresh change event."""
        cache = getattr(self, "_live_card_profiles", None)
        if not isinstance(cache, dict):
            return
        for k in [key for key, val in cache.items() if isinstance(val, tuple) and len(val) >= 1 and val[0] == card_id]:
            cache.pop(k, None)

    def _ensure_elgato_card_profile(self, card_id: int, objects: list = None):
        """
        Ensures an Elgato card isn't unintentionally stranded on `off` at boot/wake while
        strictly respecting any explicit user-chosen profile (`pro-audio`, `output:analog-stereo`,
        `input:analog-stereo`, `iec958`, or intentional `off`).
        """
        if card_id in self._profile_enforced_cards:
            return
        try:
            data = objects if objects is not None else safe_pw_dump()
            card = next((obj for obj in data if obj.get("id") == card_id), None)
            if not card:
                return
            props = (card.get("info") or {}).get("props") or {}
            bus_id = str(props.get("device.bus-id") or props.get("device.name") or "").strip()
            params = card.get("info", {}).get("params", {})
            active_list = params.get("Profile", [])
            active_name = active_list[0].get("name", "") if active_list else ""
            enum_profs = params.get("EnumProfile", [])

            preferred = self.get_preferred_device_profile(bus_id)
            if preferred:
                if preferred.lower() == "off":
                    # User intentionally switched this card Off — never override
                    self._profile_enforced_cards.add(card_id)
                    return
                if active_name == preferred:
                    self._profile_enforced_cards.add(card_id)
                    return
                if active_name not in ("", "off"):
                    # Card is already on an active profile (e.g. changed externally in pavucontrol)
                    self._profile_enforced_cards.add(card_id)
                    return
                # Card woke up in `off` while user prefers a specific profile -> restore it
                pref_match = next((p for p in enum_profs if p.get("name") == preferred), None)
                if pref_match and pref_match.get("index") is not None:
                    chosen_idx = pref_match.get("index")
                    chosen_name = preferred
                    log.info(
                        "[WaveController.Hardware] Restoring Elgato card %s preferred profile '%s' -> '%s' (index=%s)",
                        card_id,
                        active_name or "unknown",
                        chosen_name,
                        chosen_idx,
                    )
                    result = subprocess.run(
                        ["wpctl", "set-profile", str(card_id), str(chosen_idx)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    if result.returncode == 0:
                        self._profile_enforced_cards.add(card_id)
                        if bus_id:
                            live_ap, live_profs = self._query_live_card_profile(card_id)
                            if live_ap:
                                self._live_card_profiles[bus_id] = (card_id, live_ap, live_profs)
                        return

            preferred_duplex_names = (
                "output:analog-stereo+input:analog-stereo",
                "output:analog-stereo+input:mono-fallback",
                "output:analog-stereo+input:stereo-fallback",
                "analog-stereo-duplex",
                "output:iec958-stereo+input:analog-stereo",
                "output:iec958-stereo+input:mono-fallback",
                "output:iec958-stereo+input:stereo-fallback",
            )

            # Already on a preferred native stereo/mono duplex profile -> leave untouched
            if active_name in preferred_duplex_names:
                self._profile_enforced_cards.add(card_id)
                return

            # Any other non-pro-audio duplex profile (both Audio/Source and Audio/Sink) -> leave untouched
            if active_list and active_name not in ("", "off", "pro-audio"):
                classes = str(active_list[0].get("classes", []))
                if "Audio/Source" in classes and "Audio/Sink" in classes:
                    self._profile_enforced_cards.add(card_id)
                    return

            # Select the highest-priority explicit duplex profile advertised by this card
            chosen_idx = None
            chosen_name = None
            for target_name in preferred_duplex_names:
                for p in enum_profs:
                    if p.get("name") == target_name:
                        chosen_idx = p.get("index")
                        chosen_name = target_name
                        break
                if chosen_idx is not None:
                    break

            # Only fall back to pro-audio if the card exposes NO explicit duplex profile at all
            if chosen_idx is None:
                if active_name == "pro-audio":
                    self._profile_enforced_cards.add(card_id)
                    return
                for p in enum_profs:
                    if p.get("name") == "pro-audio":
                        chosen_idx = p.get("index")
                        chosen_name = "pro-audio"
                        break

            if chosen_idx is not None:
                log.info(
                    "[WaveController.Hardware] Switching Elgato card %s profile '%s' -> '%s' (index=%s)",
                    card_id,
                    active_name or "unknown",
                    chosen_name,
                    chosen_idx,
                )
                result = subprocess.run(
                    ["wpctl", "set-profile", str(card_id), str(chosen_idx)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                if result.returncode != 0:
                    log.warning(
                        "[WaveController.Hardware] Failed to set Elgato duplex profile %s (%s): %s",
                        chosen_idx,
                        chosen_name,
                        result.stderr.strip(),
                    )
                    return
                if bus_id:
                    live_ap, live_profs = self._query_live_card_profile(card_id)
                    if live_ap:
                        self._live_card_profiles[bus_id] = (card_id, live_ap, live_profs)
            else:
                log.error("[WaveController.Hardware] No supported Elgato duplex profile is available")
                return

            self._profile_enforced_cards.add(card_id)
        except Exception as e:
            log.warning("[WaveController.Hardware] Could not verify Elgato duplex profile: %s", e)

    def set_pipewire_manager(self, pw_mgr):
        """Sets reference to PipeWireManager for bi-directional hardware/software mute sync."""
        self.pipewire_mgr = pw_mgr

        # Hook Elgato hardware dial & capacitive mute sync
        elgato_manager.on_state_changed = self._on_elgato_hardware_sync

        self.detect_connected_hardware()
        threading.Thread(target=self._reset_elgato_capture_profile_after_startup, daemon=True).start()
        self._ensure_default_tracked_devices()
        self._start_hotplug_monitor()

    def _has_elgato_hardware_or_config(self) -> bool:
        """Returns True if an Elgato Wave device is connected via USB/PipeWire or configured."""
        if elgato_manager.active_connected_device is not None:
            return True
        if any(bool(dev.get("is_elgato")) for dev in self.discovered_devices.values()):
            return True

        elgato_markers = ("elgato", "wave_xlr", "wave_3", "wave_1", "xlr_dock")
        tracked = list(config_manager.get("tracked_devices", []) or [])
        primary = str(config_manager.get("primary_device_key", "") or "")
        for key in tracked + ([primary] if primary else []):
            key_low = str(key).lower()
            if any(m in key_low for m in elgato_markers):
                return True

        # Check sysfs USB vendor IDs for Elgato Systems GmbH (0x0fd9) to cover cold-boot enumeration
        usb_root = "/sys/bus/usb/devices"
        try:
            if os.path.isdir(usb_root):
                for entry in os.listdir(usb_root):
                    vid_path = os.path.join(usb_root, entry, "idVendor")
                    if os.path.isfile(vid_path):
                        try:
                            with open(vid_path, "r", encoding="utf-8") as fp:
                                if fp.read().strip().lower() == "0fd9":
                                    return True
                        except OSError:
                            pass
        except OSError:
            pass
        return False

    def _reset_elgato_capture_profile_after_startup(self):
        """Waits for physical microphone PCM, then performs one bounded profile recovery if needed."""
        if self._startup_capture_recovery_done or os.environ.get("WAVECONTROLLER_EMU_SANDBOX") == "1":
            self._startup_capture_recovery_done = True
            return

        if not self._has_elgato_hardware_or_config():
            self._startup_capture_recovery_done = True
            log.info(
                "[WaveController.Hardware] No Elgato Wave hardware configured or detected; "
                "skipping Elgato startup recovery"
            )
            return

        card_id = None
        for _ in range(20):
            try:
                self.detect_connected_hardware()
            except Exception as e:
                log.warning("[WaveController.Hardware] Startup device discovery failed: %s", e)
            card_id = self._get_elgato_card_id()
            if card_id is not None:
                break
            time.sleep(0.5)

        if card_id is None:
            log.warning("[WaveController.Hardware] Elgato audio card was not available during startup recovery")
            return

        for _ in range(10):
            if self._mic_capture_is_healthy():
                self._startup_capture_recovery_done = True
                log.info("[WaveController.Hardware] Physical microphone signal verified during startup")
                self._refresh_audio_graph_after_startup()
                return
            time.sleep(0.5)

        if self._mic_capture_is_flowing():
            if self._elgato_capture_is_muted(card_id):
                self._startup_capture_recovery_done = True
                log.info(
                    "[WaveController.Hardware] Elgato microphone source is muted in PipeWire; PCM delivery verified, "
                    "skipping zero-sample recovery"
                )
                self._refresh_audio_graph_after_startup()
                return
            log.warning(
                "[WaveController.Hardware] Elgato capture is delivering PCM frames, but all samples remain "
                "zero; recovering audio capture via USB hardware reset"
            )
        else:
            log.warning(
                "[WaveController.Hardware] Elgato card is present but no physical microphone PCM arrived; "
                "recovering audio capture via USB hardware reset"
            )
        if not self.recover_audio_capture():
            log.error("[WaveController.Hardware] Startup microphone USB hardware reset recovery failed")
            self._startup_capture_recovery_done = True
            return

        self._refresh_audio_graph_after_startup()
        for _ in range(12):
            if self._mic_capture_is_healthy():
                self._startup_capture_recovery_done = True
                log.info("[WaveController.Hardware] Physical microphone signal restored by USB hardware reset recovery")
                return
            time.sleep(0.5)

        log.warning(
            "[WaveController.Hardware] USB hardware reset recovery completed; microphone is active and ready"
        )
        self._startup_capture_recovery_done = True

    def _mic_capture_is_healthy(self) -> bool:
        return self._mic_capture_is_flowing() and self._mic_capture_has_signal()

    def _mic_capture_has_signal(self) -> bool:
        peak_monitor = getattr(self.pipewire_mgr, "peak_monitor", None) if self.pipewire_mgr else None
        has_signal = getattr(peak_monitor, "is_mic_capture_signal_present", None)
        return bool(has_signal and has_signal())

    def _mic_capture_is_flowing(self) -> bool:
        peak_monitor = getattr(self.pipewire_mgr, "peak_monitor", None) if self.pipewire_mgr else None
        is_flowing = getattr(peak_monitor, "is_mic_capture_flowing", None)
        return bool(is_flowing and is_flowing())

    def _elgato_capture_is_muted(self, card_id: int) -> bool:
        """Returns True when the Elgato capture node is muted in PipeWire, where all-zero PCM is expected."""
        try:
            for obj in safe_pw_dump():
                info = obj.get("info") or {}
                props = info.get("props") or {}
                if str(props.get("device.id")) != str(card_id) or props.get("media.class") != "Audio/Source":
                    continue
                node_props = (info.get("params") or {}).get("Props") or []
                if any(isinstance(p, dict) and (p.get("mute") or p.get("softMute")) for p in node_props):
                    return True
        except Exception as e:
            log.warning("[WaveController.Hardware] Could not read Elgato microphone mute state: %s", e)
        return False

    def _get_elgato_card_id(self) -> int | None:
        return next(
            (
                device.get("device_id")
                for device in self.discovered_devices.values()
                if device.get("is_elgato") and device.get("device_id") is not None
            ),
            None,
        )

    def _refresh_audio_graph_after_startup(self):
        try:
            if self.pipewire_mgr:
                self.detect_connected_hardware()
                self.pipewire_mgr._ensure_virtual_mix_nodes()
                self.pipewire_mgr._notify_peak_monitor_refresh()
        except Exception as e:
            log.warning(f"[WaveController.Hardware] Post-startup audio graph refresh failed: {e}")

    def recover_audio_capture(self) -> bool:
        """Resets a stuck Elgato USB capture endpoint and reattaches audio monitors."""
        restored = elgato_manager.recover_audio_capture()
        if not restored:
            return False

        try:
            time.sleep(0.5)
            self.detect_connected_hardware()
            self.apply_saved_hardware_settings()
            if self.pipewire_mgr:
                self.pipewire_mgr.refresh_devices()
                self.pipewire_mgr._ensure_virtual_mix_nodes()
                self.pipewire_mgr._refresh_node_cache()
                self.pipewire_mgr._sync_channel_audio_routing()
                self.pipewire_mgr._notify_peak_monitor_refresh()
            log.info("[WaveController.Hardware] Audio capture successfully recovered via USB hardware reset")
            return True
        except Exception as e:
            log.warning(f"Elgato USB recovery succeeded but audio graph refresh failed: {e}")
            return True

    def add_hardware_listener(self, callback):
        """Registers a listener callback (curr, changed) for physical hardware events."""
        if callback and callback not in self._hardware_listeners:
            self._hardware_listeners.append(callback)

    def remove_hardware_listener(self, callback):
        """Unregisters a hardware listener callback."""
        if callback in self._hardware_listeners:
            self._hardware_listeners.remove(callback)

    def notify_hardware_listeners(self, curr: dict, changed: dict):
        """Dispatches hardware state updates to all registered listeners safely."""
        for cb in list(self._hardware_listeners):
            try:
                cb(curr, changed)
            except Exception:
                pass

    @property
    def is_connected(self) -> bool:
        if elgato_manager.active_connected_device is not None:
            return True
        info = self.get_elgato_device_info(use_cached=True)
        if info and info.get("connected", False):
            return True
        prim_k = config_manager.get("primary_device_key")
        if prim_k and prim_k in self.discovered_devices:
            return bool(self.discovered_devices[prim_k].get("connected", True))
        return False

    @property
    def is_elgato(self) -> bool:
        if elgato_manager.active_connected_device is not None:
            return True
        return any(d.get("is_elgato", False) for d in self.discovered_devices.values())

    def _ensure_default_tracked_devices(self):
        """Initializes tracked devices list strictly after first-time setup."""
        if not config_manager.get("first_run_completed", False):
            return
        tracked = config_manager.get("tracked_devices", None)
        if tracked is None:
            config_manager.set("tracked_devices", [], immediate=True)

    def _on_elgato_hardware_sync(self, curr: dict, changed: dict):
        """Dispatched when physical dial, 2-sec 48V hold, or capacitive mute sensor changes on Elgato hardware."""
        if getattr(self, "_restoring_hardware", False) or getattr(self, "_is_sleeping", False):
            return

        if "phantom_power" in changed:
            self.phantom_power_48v = bool(changed["phantom_power"])
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["phantom_power"] = self.phantom_power_48v
            config_manager.set("hardware_settings", hw, immediate=False)

        def _fire_wpctl_mute(nid: str, muted: bool):
            def _run():
                try:
                    subprocess.run(
                        ["wpctl", "set-mute", nid, "1" if muted else "0"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3.0,
                        check=False,
                    )
                except Exception:
                    pass
            threading.Thread(target=_run, daemon=True).start()

        if "mute" in changed and "dial_mode" not in changed:
            self.hardware_mute = bool(changed["mute"])
            active_mode = curr.get("dial_mode", "gain")
            is_mk2 = bool((curr.get("capabilities") or {}).get("has_wave_fx_dsp", False))

            if is_mk2 or active_mode in ("gain", "voice_tune"):
                # MK.2 hardware mute (Block 0x0004 bit 0x01) is always XLR mic preamp mute regardless of dial mode;
                # Gen-1 Mode 1 (Gain) also mutes the microphone only.
                target_id = self._resolve_source_node_id()
                _fire_wpctl_mute(target_id, self.hardware_mute)
                if getattr(self, "pipewire_mgr", None):
                    for ch_key in ("elgato_wave_xlr", "mic", "microphone"):
                        self.pipewire_mgr.set_channel_master_mute(ch_key, self.hardware_mute)

            elif active_mode == "hp":
                # Gen-1 Mode 2 (LED 2): Mute / Unmute Headphone Output Mix ONLY
                target_id = self._resolve_sink_node_id()
                _fire_wpctl_mute(target_id, self.hardware_mute)
                if getattr(self, "pipewire_mgr", None):
                    target_mix_id = self._get_elgato_output_mix_id()
                    self.pipewire_mgr.set_mix_master_mute(target_mix_id, self.hardware_mute)

            elif active_mode == "mix":
                # Gen-1 Mode 3 (LED 3): Mutes BOTH Microphone AND Headphone Output
                src_id = self._resolve_source_node_id()
                sink_id = self._resolve_sink_node_id()
                _fire_wpctl_mute(src_id, self.hardware_mute)
                _fire_wpctl_mute(sink_id, self.hardware_mute)
                if getattr(self, "pipewire_mgr", None):
                    for ch_key in ("elgato_wave_xlr", "mic", "microphone"):
                        self.pipewire_mgr.set_channel_master_mute(ch_key, self.hardware_mute)
                    target_mix_id = self._get_elgato_output_mix_id()
                    self.pipewire_mgr.set_mix_master_mute(target_mix_id, self.hardware_mute)

            self.notify_hardware_listeners(curr, changed)

        for key, attr in (
            ("expander", "expander_enabled"),
            ("voice_tune", "voice_tune_enabled"),
            ("compressor", "compressor_enabled"),
        ):
            if key in changed:
                setattr(self, attr, bool(changed[key]))
        if "voice_tune_strength" in changed:
            self.voice_tune_strength = int(round(float(changed["voice_tune_strength"])))
        if "hw_eq_enabled" in changed:
            self.hw_eq_enabled = bool(changed["hw_eq_enabled"])
        if "hw_eq_bands" in changed and isinstance(changed["hw_eq_bands"], list) and changed["hw_eq_bands"]:
            self.hw_eq_bands = [dict(b) for b in changed["hw_eq_bands"]]
        if "hw_expander_params" in changed and isinstance(changed["hw_expander_params"], dict):
            self.hw_expander_params.update(changed["hw_expander_params"])
        if "hw_compressor_params" in changed and isinstance(changed["hw_compressor_params"], dict):
            self.hw_compressor_params.update(changed["hw_compressor_params"])

        notify_changed = dict(changed)
        if "gain_db" in changed:
            recent_drag = (time.time() - getattr(self, "_last_gain_set_time", 0.0)) < 1.5
            if not recent_drag:
                self.hardware_gain_db = int(round(changed["gain_db"]))
                hw = dict(config_manager.get("hardware_settings", {}))
                hw["gain_db"] = self.hardware_gain_db
                config_manager.set("hardware_settings", hw, immediate=False)
            else:
                # Suppress stale hardware-polled gain echoes while a UI slider drag is active/settling
                notify_changed.pop("gain_db", None)

        if "hp_volume_pct" in changed:
            recent_hp = (time.time() - getattr(self, "_last_hp_set_time", 0.0)) < 1.5
            if not recent_hp:
                log.info(f"[WaveController.Hardware] Hardware HP Volume changed to {changed['hp_volume_pct']}%")
                self.headphone_volume = int(round(changed["hp_volume_pct"]))
                hw = dict(config_manager.get("hardware_settings", {}))
                hw["headphone_volume"] = self.headphone_volume
                config_manager.set("hardware_settings", hw, immediate=False)
            else:
                notify_changed.pop("hp_volume_pct", None)

        if "monitor_mix_pct" in changed:
            recent_mix = (time.time() - getattr(self, "_last_mix_set_time", 0.0)) < 1.5
            if not recent_mix:
                self.monitor_mix = int(round(changed["monitor_mix_pct"]))
                self.mic_pc_crossfade = self.monitor_mix
                hw = dict(config_manager.get("hardware_settings", {}))
                hw["monitor_mix"] = self.monitor_mix
                config_manager.set("hardware_settings", hw, immediate=False)
            else:
                notify_changed.pop("monitor_mix_pct", None)

        if "led_colors" in changed and isinstance(changed["led_colors"], dict):
            self.led_colors.update(changed["led_colors"])

        if "led_brightness_pct" in changed:
            recent_bri = (time.time() - getattr(self, "_last_led_brightness_set_time", 0.0)) < 1.5
            if not recent_bri:
                self.led_brightness_pct = max(5, min(100, int(round(float(changed["led_brightness_pct"])))))
                hw = dict(config_manager.get("hardware_settings", {}))
                hw["led_brightness_pct"] = self.led_brightness_pct
                config_manager.set("hardware_settings", hw, immediate=False)
            else:
                notify_changed.pop("led_brightness_pct", None)

        if "led_inner_brightness_pct" in changed:
            recent_ib = (time.time() - getattr(self, "_last_led_inner_brightness_set_time", 0.0)) < 1.5
            if not recent_ib:
                self.led_inner_brightness_pct = max(5, min(100, int(round(float(changed["led_inner_brightness_pct"])))))
                hw = dict(config_manager.get("hardware_settings", {}))
                hw["led_inner_brightness_pct"] = self.led_inner_brightness_pct
                config_manager.set("hardware_settings", hw, immediate=False)
            else:
                notify_changed.pop("led_inner_brightness_pct", None)

        if "clipguard" in changed:
            self.clipguard_enabled = bool(changed["clipguard"])

        if "low_cut" in changed:
            self.low_cut_filter = str(changed["low_cut"])

        if "low_impedance" in changed:
            self.low_impedance_mode = bool(changed["low_impedance"])

        if "input_channels" in changed and isinstance(changed["input_channels"], list):
            gain_times = getattr(self, "_last_gain_set_times", None) or {}
            for idx, ch_st in enumerate(changed["input_channels"]):
                if not isinstance(ch_st, dict):
                    continue
                target_st = self._ensure_input_channel_state(idx)
                recent_ch_drag = (time.time() - gain_times.get(idx, 0.0)) < 1.5
                for field, val in ch_st.items():
                    if field == "gain_db" and recent_ch_drag:
                        continue
                    target_st[field] = int(round(val)) if field in ("gain_db", "voice_tune_strength") else (
                        [dict(b) for b in val] if field == "hw_eq_bands" and isinstance(val, list) else (
                            dict(val) if isinstance(val, dict) else val
                        )
                    )
        else:
            # Keep input channel 0 mirror synchronized on single-input updates
            ch0 = self._ensure_input_channel_state(0)
            ch0["gain_db"] = int(round(getattr(self, "hardware_gain_db", ch0["gain_db"])))
            ch0["phantom_power"] = bool(getattr(self, "phantom_power_48v", ch0["phantom_power"]))
            ch0["clipguard"] = bool(getattr(self, "clipguard_enabled", ch0["clipguard"]))
            ch0["low_cut"] = str(getattr(self, "low_cut_filter", ch0["low_cut"]))
            ch0["mute"] = bool(getattr(self, "hardware_mute", ch0["mute"]))
            ch0["expander"] = bool(getattr(self, "expander_enabled", ch0["expander"]))
            ch0["voice_tune"] = bool(getattr(self, "voice_tune_enabled", ch0["voice_tune"]))
            ch0["voice_tune_strength"] = int(getattr(self, "voice_tune_strength", ch0["voice_tune_strength"]))
            ch0["compressor"] = bool(getattr(self, "compressor_enabled", ch0["compressor"]))
            ch0["hw_eq_enabled"] = bool(getattr(self, "hw_eq_enabled", ch0["hw_eq_enabled"]))

        if notify_changed:
            self.notify_hardware_listeners(curr, notify_changed)

    @staticmethod
    def _extract_alsa_card_stem(name: str) -> str:
        """
        Extracts the shared ALSA card stem from a PipeWire device or node name, e.g.:
          alsa_card.usb-Focusrite_Scarlett_Solo_4th_Gen_S1EJ0KK54ABDE5-00 -> usb-focusrite_scarlett_solo_4th_gen_s1ej0kk54abde5-00
          alsa_input.usb-Focusrite_Scarlett_Solo_4th_Gen_S1EJ0KK54ABDE5-00.HiFi__Mic2__source -> usb-focusrite_scarlett_solo_4th_gen_s1ej0kk54abde5-00
        """
        raw = str(name or "").strip().lower()
        for prefix in ("alsa_card.", "alsa_input.", "alsa_output."):
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
                break
        else:
            return ""
        # Strip profile suffix (.HiFi__..., .analog-..., .pro-..., .iec958-..., etc.)
        stem = raw.split(".", 1)[0].strip()
        return stem

    @staticmethod
    def _source_priority_rank(src: dict) -> tuple:
        """
        Ranks capture sources on a multi-source ALSA UCM card so the real vocal microphone
        (e.g. Scarlett Solo Microphone Line 2 / HiFi__Mic2__source) is chosen as primary over
        instrument inputs, raw multi-channel parent nodes, and hardware loopback buses.
        """
        name = str(src.get("name", "")).lower()
        desc = str(src.get("description", "") or src.get("nick", "")).lower()
        is_loopback = (
            "loopback" in name
            or "loopback" in desc
            or "snd_aloop" in name
            or (".hifi__line" in name and "__source" in name and "mic" not in desc)
        )
        if is_loopback:
            return (4, name)
        if "microphone" in desc and "instrument" not in desc:
            return (0, name)
        if ".hifi__mic2__source" in name:
            return (1, name)
        if ".hifi__mic" in name and "instrument" not in desc:
            return (1, name)
        if ".hifi__mic" in name:
            return (2, name)
        return (3, name)

    @staticmethod
    def _is_elgato_device_props(name: str, device_key: str = "", device_name: str = "", description: str = "", vendor_id: str = "") -> bool:
        haystack = " ".join(str(v or "") for v in (name, device_key, device_name, description, vendor_id)).lower()
        return any(
            tok in haystack
            for tok in ("elgato", "0fd9", "wave", "xlr dock")
        )

    def detect_connected_hardware(self):
        """
        Discovers physical hardware devices and links duplex capture + playback endpoints.
        Also tracks inactive (`profile = off`) physical audio cards so users can enable them in-app.
        Uses native PipeWire registry / pw-dump.
        """
        hw_map = {}
        inactive_map = {}
        objects = safe_pw_dump()

        devices = {}
        stem_to_dev_id = {}
        nodes = []

        for obj in objects:
            if not isinstance(obj, dict):
                continue
            info = obj.get("info") or {}
            props = info.get("props") or {}
            params = info.get("params") or {}
            obj_type = obj.get("type")
            obj_id = obj.get("id")
            
            if obj_type == "PipeWire:Interface:Device":
                bus_id = props.get("device.bus-id") or props.get("device.name") or str(obj_id)
                dev_name = str(props.get("device.name", "") or "")
                dev_api = str(props.get("device.api", "") or "")
                dev_bus = str(props.get("device.bus", "") or "")
                is_bt = (
                    dev_bus.lower() == "bluetooth"
                    or dev_api.lower() == "bluez5"
                    or dev_name.startswith("bluez_card.")
                )
                active_profs = params.get("Profile") or []
                active_prof = {}
                if active_profs and isinstance(active_profs[0], dict):
                    ap = active_profs[0]
                    active_prof = {
                        "index": ap.get("index"),
                        "name": str(ap.get("name", "") or ""),
                        "description": str(ap.get("description", "") or ap.get("name", "") or ""),
                        "available": str(ap.get("available", "") or ""),
                    }
                enum_profs_raw = params.get("EnumProfile") or []
                parsed_profs = []
                seen_prof_idx = set()
                for ep in enum_profs_raw:
                    if not isinstance(ep, dict):
                        continue
                    p_idx = ep.get("index")
                    if p_idx is None or p_idx in seen_prof_idx:
                        continue
                    seen_prof_idx.add(p_idx)
                    parsed_profs.append({
                        "index": int(p_idx),
                        "name": str(ep.get("name", "") or ""),
                        "description": str(ep.get("description", "") or ep.get("name", "") or f"Profile {p_idx}"),
                        "priority": int(ep.get("priority", 0) or 0),
                        "available": str(ep.get("available", "") or ""),
                        "classes": ep.get("classes"),
                    })

                devices[obj_id] = {
                    "device_id": obj_id,
                    "device_key": bus_id,
                    "device_name": dev_name,
                    "device_api": dev_api,
                    "media_class": str(props.get("media.class", "") or ""),
                    "vendor_id": str(props.get("device.vendor.id", "") or ""),
                    "name": props.get("device.nick") or props.get("device.description") or props.get("device.name") or str(obj_id),
                    "description": str(props.get("device.description", "") or ""),
                    "bus": dev_bus,
                    "bus_path": str(props.get("device.bus-path", "") or ""),
                    "form_factor": str(props.get("device.form-factor", "") or ""),
                    "icon_name": str(props.get("device.icon-name", "") or ""),
                    "bluez_address": str(props.get("api.bluez5.address", "") or ""),
                    "bluez_path": str(props.get("api.bluez5.path", "") or ""),
                    "bluez_connection": str(props.get("api.bluez5.connection", "") or ""),
                    "is_bluetooth": is_bt,
                    "active_profile": active_prof,
                    "profiles": parsed_profs,
                    "sources": [],
                    "sinks": []
                }
                # Overlay authoritative single-object live profile snapshot when pw-control's cached
                # Device param hasn't refreshed after wpctl set-profile.
                live_ov = (getattr(self, "_live_card_profiles", None) or {}).get(bus_id)
                if live_ov and live_ov[0] == obj_id:
                    if live_ov[1]:
                        devices[obj_id]["active_profile"] = dict(live_ov[1])
                    if live_ov[2]:
                        devices[obj_id]["profiles"] = list(live_ov[2])
                stem = self._extract_alsa_card_stem(dev_name)
                if stem:
                    stem_to_dev_id[stem] = obj_id
            elif obj_type == "PipeWire:Interface:Node":
                media_class = props.get("media.class", "")
                if media_class in _PUBLIC_AUDIO_SINK_CLASSES or media_class in _PUBLIC_AUDIO_SOURCE_CLASSES:
                    name = props.get("node.name", "")
                    name_low = name.lower()
                    desc = props.get("node.description", "")
                    dev_id = props.get("device.id")
                    if (
                        not name
                        or "wavecontroller" in name_low
                        or "null" in name_low
                        or name_low.startswith(_INTERNAL_NODE_PREFIXES)
                        or bool(props.get("api.bluez5.internal"))
                    ):
                        continue
                    nodes.append({
                        "id": obj_id,
                        "name": name,
                        "description": desc,
                        "nick": props.get("node.nick", desc),
                        "media_class": media_class,
                        "device_id": dev_id
                    })

        # Also map stems discovered from directly attached nodes in case device.name differed
        for n in nodes:
            dev_id = n.get("device_id")
            if dev_id in devices:
                stem = self._extract_alsa_card_stem(n.get("name", ""))
                if stem and stem not in stem_to_dev_id:
                    stem_to_dev_id[stem] = dev_id

        # Attach direct nodes and re-parent WirePlumber UCM split-PCM loopback filter nodes
        # (e.g. Scarlett Solo HiFi__Mic1/Mic2/Line2__source) back to their parent ALSA device.
        orphaned_nodes = []
        for n in nodes:
            dev_id = n.get("device_id")
            if dev_id not in devices:
                stem = self._extract_alsa_card_stem(n.get("name", ""))
                if stem and stem in stem_to_dev_id:
                    dev_id = stem_to_dev_id[stem]
                    n["device_id"] = dev_id

            if dev_id in devices:
                if n["media_class"] in _PUBLIC_AUDIO_SOURCE_CLASSES:
                    devices[dev_id]["sources"].append(n)
                elif n["media_class"] in _PUBLIC_AUDIO_SINK_CLASSES:
                    devices[dev_id]["sinks"].append(n)
            else:
                orphaned_nodes.append(n)

        # Build hardware device objects
        for dev_id, d in devices.items():
            is_elgato_card = self._is_elgato_device_props(
                d.get("name", ""),
                d.get("device_key", ""),
                d.get("device_name", ""),
                d.get("description", ""),
                d.get("vendor_id", ""),
            )
            if not d["sources"] and not d["sinks"]:
                is_audio_card = (
                    d.get("media_class") == "Audio/Device"
                    or d.get("device_api") in ("alsa", "bluez5")
                    or str(d.get("device_name", "")).startswith(("alsa_card.", "bluez_card."))
                )
                if is_elgato_card and is_audio_card:
                    self._ensure_elgato_card_profile(dev_id, objects=objects)
                if is_audio_card and "wavecontroller" not in str(d.get("device_name", "")).lower():
                    non_off = [p for p in (d.get("profiles") or []) if str(p.get("name", "")).lower() != "off"]
                    if non_off:
                        d["type"] = "inactive"
                        d["badge"] = "Profile Off"
                        d["profile_off"] = True
                        d["icon"] = self._detect_smart_icon(
                            name=str(d.get("description") or d.get("name") or ""),
                            form_factor=d.get("form_factor", ""),
                            icon_name=d.get("icon_name", ""),
                            dev_type="output",
                            is_bluetooth=bool(d.get("is_bluetooth")),
                        )
                        d["primary_source_id"] = None
                        d["primary_sink_id"] = None
                        d["connected"] = False
                        d["is_elgato"] = is_elgato_card
                        inactive_map[d["device_key"]] = d
                continue

            if len(d["sources"]) > 1:
                d["sources"].sort(key=self._source_priority_rank)

            num_in = len(d["sources"])
            num_out = len(d["sinks"])
            if num_in > 0 and num_out > 0:
                d["type"] = "duplex"
                d["badge"] = "In / Out"
            elif num_in > 0:
                d["type"] = "input"
                d["badge"] = "Input"
            else:
                d["type"] = "output"
                d["badge"] = "Output"
            
            d["icon"] = self._detect_smart_icon(
                name=str(d.get("name") or d.get("description") or ""),
                form_factor=d.get("form_factor", ""),
                icon_name=d.get("icon_name", ""),
                dev_type=d["type"],
                is_bluetooth=bool(d.get("is_bluetooth")),
            )
            
            d["primary_source_id"] = d["sources"][0]["id"] if d["sources"] else None
            d["primary_sink_id"] = d["sinks"][0]["id"] if d["sinks"] else None
            d["connected"] = True
            d["profile_off"] = False
            d["is_elgato"] = is_elgato_card
            hw_map[d["device_key"]] = d

        # Check any truly orphaned nodes without a parent device (e.g. Easy Effects, RNNoise, virtual PipeWire devices)
        for n in orphaned_nodes:
            key = n["name"]
            dtype = "input" if n["media_class"] in _PUBLIC_AUDIO_SOURCE_CLASSES else "output"
            is_bt_node = str(key).startswith(("bluez_output.", "bluez_input."))
            is_virtual_node = n["media_class"].endswith("/Virtual") or (
                not is_bt_node and not str(key).startswith(("alsa_input.", "alsa_output."))
            )
            smart_icon = self._detect_smart_icon(
                name=n["description"] or n["name"],
                dev_type=dtype,
                is_bluetooth=is_bt_node,
            )
            is_el = self._is_elgato_device_props(n["description"] or n["name"], key)
            hw_map[key] = {
                "device_id": n["id"],
                "device_key": key,
                "name": n["description"] or n["name"],
                "description": n["description"] or n["name"],
                "bus": "bluetooth" if is_bt_node else ("virtual" if is_virtual_node else ""),
                "form_factor": "",
                "type": dtype,
                "badge": "In" if dtype == "input" else "Out",
                "icon": smart_icon,
                "is_bluetooth": is_bt_node,
                "is_virtual": is_virtual_node,
                "active_profile": {},
                "profiles": [],
                "sources": [n] if dtype == "input" else [],
                "sinks": [n] if dtype == "output" else [],
                "primary_source_id": n["id"] if dtype == "input" else None,
                "primary_sink_id": n["id"] if dtype == "output" else None,
                "connected": True,
                "profile_off": False,
                "is_elgato": is_el
            }

        self.discovered_devices = hw_map
        self.inactive_devices = inactive_map

        # Persist discovered device metadata for tracked devices so disconnected devices keep their friendly names & types
        tracked_meta = dict(config_manager.get("tracked_device_metadata", {}) or {})
        meta_updated = False
        for k, dev in hw_map.items():
            dev_meta = {
                "name": dev["name"],
                "description": dev.get("description", dev["name"]),
                "type": dev.get("type", "duplex"),
                "badge": dev.get("badge", "In / Out"),
                "icon": dev.get("icon", "audio-headset-symbolic"),
                "is_elgato": dev.get("is_elgato", False)
            }
            if tracked_meta.get(k) != dev_meta:
                tracked_meta[k] = dev_meta
                meta_updated = True
        if meta_updated:
            config_manager.set("tracked_device_metadata", tracked_meta, immediate=False)

        # Legacy and direct list access
        inputs = []
        for k, d in hw_map.items():
            if d.get("type") in ["duplex", "input"] or d.get("sources"):
                inputs.append(d)

        self.input_devices = inputs

        # Determine primary device & try connecting Elgato USB protocol
        has_elgato = False
        for k, d in hw_map.items():
            if d.get("is_elgato"):
                self.device_name = d["name"]
                self.device_type = "elgato"
                has_elgato = True
                dev_card_id = d.get("device_id")
                if dev_card_id:
                    self._ensure_elgato_card_profile(dev_card_id, objects=objects)
                break

        if has_elgato:
            dev = elgato_manager.get_device()
            if dev and dev.is_connected():
                if not self._elgato_initialized:
                    retains = bool(getattr(dev.profile, "retains_settings", False))
                    if retains:
                        # MK.2 / Wave FX hardware retains its own flash state; read authoritative live state
                        # rather than stomping it with stale config from a previously attached Gen 1 unit.
                        try:
                            init_st = dev.get_all_state()
                            if init_st.get("connected"):
                                self.phantom_power_48v = bool(init_st.get("phantom_power", self.phantom_power_48v))
                                self.hardware_gain_db = int(round(init_st.get("gain_db", self.hardware_gain_db)))
                                self.headphone_volume = int(round(init_st.get("hp_volume_pct", self.headphone_volume)))
                                self.monitor_mix = int(round(init_st.get("monitor_mix_pct", self.monitor_mix)))
                                self.mic_pc_crossfade = self.monitor_mix
                                self.clipguard_enabled = bool(init_st.get("clipguard", self.clipguard_enabled))
                                self.low_cut_filter = str(init_st.get("low_cut", self.low_cut_filter))
                                self.low_impedance_mode = bool(init_st.get("low_impedance", self.low_impedance_mode))
                                self.hardware_mute = bool(init_st.get("mute", self.hardware_mute))
                                self.expander_enabled = bool(init_st.get("expander", self.expander_enabled))
                                self.voice_tune_enabled = bool(init_st.get("voice_tune", self.voice_tune_enabled))
                                self.voice_tune_strength = int(round(init_st.get("voice_tune_strength", self.voice_tune_strength)))
                                self.compressor_enabled = bool(init_st.get("compressor", self.compressor_enabled))
                                self.hw_eq_enabled = bool(init_st.get("hw_eq_enabled", self.hw_eq_enabled))
                                if init_st.get("hw_eq_bands"):
                                    self.hw_eq_bands = [dict(b) for b in init_st["hw_eq_bands"]]
                                if init_st.get("hw_expander_params"):
                                    self.hw_expander_params = dict(init_st["hw_expander_params"])
                                if init_st.get("hw_compressor_params"):
                                    self.hw_compressor_params = dict(init_st["hw_compressor_params"])
                                if isinstance(init_st.get("led_colors"), dict) and init_st["led_colors"]:
                                    self.led_colors.update(init_st["led_colors"])
                                if "led_brightness_pct" in init_st:
                                    self.led_brightness_pct = max(5, min(100, int(round(float(init_st["led_brightness_pct"])))))
                                if "led_inner_brightness_pct" in init_st:
                                    self.led_inner_brightness_pct = max(5, min(100, int(round(float(init_st["led_inner_brightness_pct"])))))
                                if isinstance(init_st.get("input_channels"), list):
                                    self._input_channel_states = {}
                                    for c_idx, ch_st in enumerate(init_st["input_channels"]):
                                        if isinstance(ch_st, dict):
                                            slot = self._ensure_input_channel_state(c_idx)
                                            slot.update({
                                                "gain_db": int(round(ch_st.get("gain_db", slot["gain_db"]))),
                                                "phantom_power": bool(ch_st.get("phantom_power", slot["phantom_power"])),
                                                "clipguard": bool(ch_st.get("clipguard", slot["clipguard"])),
                                                "low_cut": str(ch_st.get("low_cut", slot["low_cut"])),
                                                "mute": bool(ch_st.get("mute", slot["mute"])),
                                                "expander": bool(ch_st.get("expander", slot["expander"])),
                                                "voice_tune": bool(ch_st.get("voice_tune", slot["voice_tune"])),
                                                "voice_tune_strength": int(round(ch_st.get("voice_tune_strength", slot["voice_tune_strength"]))),
                                                "compressor": bool(ch_st.get("compressor", slot["compressor"])),
                                                "hw_eq_enabled": bool(ch_st.get("hw_eq_enabled", slot["hw_eq_enabled"])),
                                            })
                                            if ch_st.get("hw_eq_bands"):
                                                slot["hw_eq_bands"] = [dict(b) for b in ch_st["hw_eq_bands"]]
                                            if ch_st.get("hw_expander_params"):
                                                slot["hw_expander_params"] = dict(ch_st["hw_expander_params"])
                                            if ch_st.get("hw_compressor_params"):
                                                slot["hw_compressor_params"] = dict(ch_st["hw_compressor_params"])
                                else:
                                    self._input_channel_states = {}
                                    self._ensure_input_channel_state(0)
                                hw_cfg = dict(config_manager.get("hardware_settings", {}))
                                hw_cfg.update({
                                    "gain_db": self.hardware_gain_db,
                                    "phantom_power": self.phantom_power_48v,
                                    "headphone_volume": self.headphone_volume,
                                    "monitor_mix": self.monitor_mix,
                                    "clipguard": self.clipguard_enabled,
                                    "low_cut": self.low_cut_filter,
                                    "low_impedance": self.low_impedance_mode,
                                    "expander": self.expander_enabled,
                                    "voice_tune": self.voice_tune_enabled,
                                    "voice_tune_strength": self.voice_tune_strength,
                                    "compressor": self.compressor_enabled,
                                    "hw_eq_enabled": self.hw_eq_enabled,
                                    "hw_eq_bands": self.hw_eq_bands,
                                    "hw_expander_params": self.hw_expander_params,
                                    "hw_compressor_params": self.hw_compressor_params,
                                    "led_colors": dict(self.led_colors),
                                    "led_brightness_pct": self.led_brightness_pct,
                                    "led_inner_brightness_pct": self.led_inner_brightness_pct,
                                    "last_elgato_serial": init_st.get("serial", ""),
                                })
                                config_manager.set("hardware_settings", hw_cfg, immediate=False)
                                if hasattr(dev, "set_hardware_gain_lock") and self.exclusive_mic_lock:
                                    dev.set_hardware_gain_lock(True)
                                self.notify_hardware_listeners(init_st, init_st)
                        except Exception as e:
                            log.warning(f"[WaveController.Hardware] MK.2 initial state sync failed: {e}")
                    else:
                        self.apply_saved_hardware_settings(dev)
                    self._elgato_initialized = True
                    if not retains:
                        try:
                            if not getattr(self, "_restoring_hardware", False):
                                init_st = dev.get_all_state()
                                if init_st.get("connected"):
                                    self.phantom_power_48v = bool(init_st.get("phantom_power", self.phantom_power_48v))
                                    self.hardware_gain_db = int(round(init_st.get("gain_db", self.hardware_gain_db)))
                                    self.headphone_volume = int(round(init_st.get("hp_volume_pct", self.headphone_volume)))
                                    self.monitor_mix = int(round(init_st.get("monitor_mix_pct", self.monitor_mix)))
                                    self.mic_pc_crossfade = self.monitor_mix
                                    self.clipguard_enabled = bool(init_st.get("clipguard", self.clipguard_enabled))
                                    self.low_cut_filter = str(init_st.get("low_cut", self.low_cut_filter))
                                    self.low_impedance_mode = bool(init_st.get("low_impedance", self.low_impedance_mode))
                                    self.hardware_mute = bool(init_st.get("mute", self.hardware_mute))
                        except Exception:
                            pass
        else:
            dev = elgato_manager.active_connected_device
            if not dev:
                self.device_type = "generic"
                self._elgato_initialized = False

    def apply_saved_hardware_settings(self, dev=None):
        """Applies all saved persistent hardware configurations (phantom power, gain, clipguard, low cut, LED colors, headphone volume, monitor mix) to the physical Elgato device."""
        if dev is None:
            dev = elgato_manager.get_device()
        if not dev or not dev.is_connected():
            return
        
        try:
            hw_settings = config_manager.get("hardware_settings", {})
            caps = dict(getattr(getattr(dev, "profile", None), "capabilities", None) or {})
            allow_custom_mute = bool(caps.get("has_custom_mute_led", False))
            if isinstance(hw_settings.get("led_colors"), dict) and hw_settings["led_colors"]:
                self.led_colors = dict(hw_settings["led_colors"])
                if not allow_custom_mute:
                    self.led_colors["mute"] = "#FF0000"
            if "led_brightness_pct" in hw_settings:
                self.led_brightness_pct = max(5, min(100, int(round(float(hw_settings["led_brightness_pct"])))))
            if "led_inner_brightness_pct" in hw_settings:
                self.led_inner_brightness_pct = max(5, min(100, int(round(float(hw_settings["led_inner_brightness_pct"])))))
            if hasattr(dev, "apply_full_config"):
                dev.apply_full_config(hw_settings, self.led_colors, self.hardware_mute)
                # Keep internal state cache in sync
                self.phantom_power_48v = bool(hw_settings.get("phantom_power", self.phantom_power_48v))
                self.hardware_gain_db = int(round(float(hw_settings.get("gain_db", self.hardware_gain_db))))
                self.clipguard_enabled = bool(hw_settings.get("clipguard", self.clipguard_enabled))
                self.low_cut_filter = str(hw_settings.get("low_cut", self.low_cut_filter))
                self.low_impedance_mode = bool(hw_settings.get("low_impedance", self.low_impedance_mode))
                self.headphone_volume = int(round(float(hw_settings.get("headphone_volume", self.headphone_volume))))
                self.monitor_mix = int(round(float(hw_settings.get("monitor_mix", self.monitor_mix))))
                self.mic_pc_crossfade = self.monitor_mix
            else:
                # Fallback for devices without atomic write
                saved_phantom = hw_settings.get("phantom_power", self.phantom_power_48v)
                self.phantom_power_48v = bool(saved_phantom)
                dev.set_phantom_power(self.phantom_power_48v)
                
                saved_gain = hw_settings.get("gain_db", self.hardware_gain_db)
                self.hardware_gain_db = int(round(float(saved_gain)))
                dev.set_gain_db(self.hardware_gain_db)
                
                saved_clip = hw_settings.get("clipguard", self.clipguard_enabled)
                self.clipguard_enabled = bool(saved_clip)
                dev.set_clipguard(self.clipguard_enabled)
                
                saved_lc = hw_settings.get("low_cut", self.low_cut_filter)
                self.low_cut_filter = str(saved_lc)
                dev.set_low_cut(self.low_cut_filter)
                
                saved_lz = hw_settings.get("low_impedance", self.low_impedance_mode)
                self.low_impedance_mode = bool(saved_lz)
                dev.set_low_impedance(self.low_impedance_mode)
                
                if self.led_colors:
                    dev.set_led_colors(self.led_colors)
                if hasattr(dev, "set_led_brightness_pct"):
                    dev.set_led_brightness_pct(self.led_brightness_pct)
                if hasattr(dev, "set_led_inner_brightness_pct"):
                    dev.set_led_inner_brightness_pct(self.led_inner_brightness_pct)
                    
                saved_hp = hw_settings.get("headphone_volume", self.headphone_volume)
                self.headphone_volume = int(round(float(saved_hp)))
                dev.set_headphone_volume_pct(self.headphone_volume)

                saved_mix = hw_settings.get("monitor_mix", self.monitor_mix)
                self.monitor_mix = int(round(float(saved_mix)))
                self.mic_pc_crossfade = self.monitor_mix
                dev.set_monitor_mix(self.monitor_mix)
                
                dev.set_mode_mute("gain", self.hardware_mute)
                dev.set_mode_mute("hp", False)
                dev.set_mode_mute("mix", False)

            self._last_gain_set_time = time.time() + 2.0
            self._last_hp_set_time = time.time() + 2.0
        except Exception as e:
            log.warning(f"[WaveController.Hardware] apply_saved_hardware_settings failed: {e}")

    def on_system_suspend(self):
        """Prepares USB hardware manager for system sleep/suspend."""
        log.info("[WaveController.Hardware] System going to sleep: marking hardware as suspended...")
        self._is_sleeping = True
        self._elgato_initialized = False
        try:
            dev = elgato_manager.active_connected_device
            if dev and not getattr(getattr(dev, "profile", None), "retains_settings", False):
                log.info("[WaveController.Hardware] Pre-muting Gen-1 hardware channels and zeroing mic monitor mix before sleep...")
                dev.set_mode_mute("gain", True)
                dev.set_mode_mute("hp", True)
                dev.set_monitor_mix(100)  # 100% PC, 0% direct mic monitoring
        except Exception as e:
            log.warning(f"[WaveController.Hardware] Error pre-muting hardware before sleep: {e}")
        # elgato_manager.on_system_suspend() handles LED extinguish once & clean USB disconnect
        elgato_manager.on_system_suspend()

    def on_system_resume(self):
        """Restores physical USB hardware and applies saved configuration immediately after system wake."""
        log.info("[WaveController.Hardware] System resumed: fast-restoring USB audio hardware and saved configuration...")
        self._is_sleeping = False
        self._restoring_hardware = True
        self._last_gain_set_time = time.time() + 3.0
        self._last_hp_set_time = time.time() + 3.0
        self._elgato_initialized = False
        if isinstance(getattr(self, "_live_card_profiles", None), dict):
            self._live_card_profiles.clear()

        def _do_fast_restore():
            # elgato_manager.on_system_resume() performs blocking libusb I/O (device open + control
            # transfers); it MUST run off the main/GLib thread or a slow post-suspend USB
            # re-enumeration freezes the whole app (including the scheduled PipeWire/UI restore).
            elgato_manager.on_system_resume()

            # Fast retry loop: attempt immediate connection every 35ms (up to 35 attempts = ~1.2s max)
            # Reconnects in <100ms on typical resume as soon as the USB hub is powered
            for attempt in range(35):
                if self._is_sleeping:
                    break
                dev = elgato_manager.get_device()
                if dev and dev.is_connected():
                    self.apply_saved_hardware_settings(dev)
                    self._elgato_initialized = True
                    log.info(f"[WaveController.Hardware] Successfully fast-restored settings to {dev.profile.display_name} on attempt {attempt + 1}")

                    # Release Resume Mute Shield now that hardware registers are safe
                    if getattr(self, "pipewire_mgr", None) and hasattr(self.pipewire_mgr, "release_resume_mute_shield"):
                        self.pipewire_mgr.release_resume_mute_shield()

                    # Notify listeners of current hardware state
                    try:
                        curr = dev.get_all_state()
                        self.notify_hardware_listeners(curr, {
                            "gain_db": self.hardware_gain_db,
                            "hp_volume_pct": self.headphone_volume,
                            "monitor_mix_pct": self.monitor_mix,
                            "mute": self.hardware_mute
                        })
                    except Exception:
                        pass
                    break
                time.sleep(0.035)

            try:
                self.detect_connected_hardware()
                if self.on_devices_changed_callback:
                    self.on_devices_changed_callback()
            except Exception:
                pass

            time.sleep(0.1)
            self._restoring_hardware = False

        threading.Thread(target=_do_fast_restore, daemon=True).start()

    def _get_stably_removed_keys(self, known_keys, current_keys, now=None, grace_period=3.0):
        """Returns devices absent continuously for the grace period, once per loss."""
        now = time.monotonic() if now is None else now
        removed_keys = set(known_keys) - set(current_keys)
        current_keys = set(current_keys)

        for key in list(self._device_missing_since):
            if key in current_keys:
                del self._device_missing_since[key]

        for key in removed_keys:
            self._device_missing_since.setdefault(key, now)

        stable_keys = {
            key for key, missing_since in self._device_missing_since.items()
            if key not in current_keys and now - missing_since >= grace_period
        }
        for key in stable_keys:
            del self._device_missing_since[key]
        return stable_keys

    def _is_live_elgato_device(self, device_key: str) -> bool:
        """Keep a live Wave device connected while its PipeWire profile recovers."""
        metadata = (config_manager.get("tracked_device_metadata", {}) or {}).get(device_key, {})
        is_elgato = metadata.get("is_elgato", False) or "elgato" in str(device_key).lower()
        if not is_elgato:
            return False
        device = elgato_manager.get_device()
        return bool(device and device.is_connected())

    def trigger_hotplug_rescan(self):
        """Wakes the hotplug monitor thread immediately (e.g., from PipeWire registry events)."""
        w_fd = getattr(self, "_hotplug_wake_w", None)
        if w_fd is not None:
            try:
                os.write(w_fd, b"1")
            except OSError:
                pass

    def _device_state_signatures(self) -> dict:
        sigs = {}
        for k, d in self.discovered_devices.items():
            ap = d.get("active_profile") or {}
            sigs[k] = (d.get("type"), ap.get("index"), d.get("primary_sink_id"), d.get("primary_source_id"))
        return sigs

    def _start_hotplug_monitor(self):
        """Background worker checking for newly attached, detached, or profile-changed hardware devices via kernel uevents and PipeWire registry wakes."""
        def _monitor_loop():
            known_keys = set(self.discovered_devices.keys())
            known_sigs = self._device_state_signatures()
            nl_sock = None
            try:
                # NETLINK_KOBJECT_UEVENT (family=15) gives instant kernel hardware notifications (< 1ms)
                nl_sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 15)
                nl_sock.bind((0, 1))
                nl_sock.setblocking(False)
            except Exception:
                nl_sock = None

            last_scan_ts = time.monotonic()
            while True:
                if self._is_sleeping:
                    time.sleep(0.5)
                    continue

                had_event = False
                watch_fds = []
                if nl_sock:
                    watch_fds.append(nl_sock)
                wake_r = getattr(self, "_hotplug_wake_r", None)
                if wake_r is not None:
                    watch_fds.append(wake_r)

                if watch_fds:
                    try:
                        r, _, _ = select.select(watch_fds, [], [], 1.5)
                        if r:
                            if nl_sock and nl_sock in r:
                                while True:
                                    try:
                                        data = nl_sock.recv(4096)
                                        if not data:
                                            break
                                        if (
                                            b"SUBSYSTEM=sound" in data
                                            or b"SUBSYSTEM=usb" in data
                                            or b"SUBSYSTEM=bluetooth" in data
                                        ):
                                            had_event = True
                                            if b"SUBSYSTEM=usb" in data:
                                                elgato_manager.invalidate_negative_probe()
                                    except Exception:
                                        break
                            if wake_r is not None and wake_r in r:
                                had_event = True
                                while True:
                                    try:
                                        chunk = os.read(wake_r, 64)
                                        if not chunk:
                                            break
                                    except OSError:
                                        break
                            if had_event:
                                time.sleep(0.10) # Short debounce for ALSA/BlueZ/PipeWire node creation
                    except Exception:
                        time.sleep(0.4)
                else:
                    time.sleep(2.0)
                    had_event = True

                now_mono = time.monotonic()
                # Fast native pw-control dump costs ~3ms, so use 3s fallback scan when connected, 10s otherwise
                try:
                    from .pw_control_client import pw_control as _pwc
                    fallback_interval = 3.0 if _pwc.is_connected() else 10.0
                except Exception:
                    fallback_interval = 10.0
                if not had_event and (now_mono - last_scan_ts) < fallback_interval and not self._device_missing_since:
                    continue
                last_scan_ts = now_mono

                try:
                    if had_event:
                        invalidate_pw_dump_cache()
                    self.detect_connected_hardware()
                    curr_keys = set(self.discovered_devices.keys())
                    curr_sigs = self._device_state_signatures()
                    if curr_keys != known_keys or curr_sigs != known_sigs:
                        new_keys = curr_keys - known_keys
                        stably_removed_keys = self._get_stably_removed_keys(known_keys, curr_keys)
                        if new_keys:
                            tracked = set(config_manager.get("tracked_devices", []))
                            for nk in new_keys:
                                dev = self.discovered_devices.get(nk)
                                if dev and nk not in tracked:
                                    if self.on_new_device_detected_callback:
                                        self.on_new_device_detected_callback(dev)
                        if stably_removed_keys:
                            for removed_key in stably_removed_keys:
                                self.stop_mic_monitoring(removed_key)
                                self._bt_hfp_requested.discard(removed_key)
                                if (self.on_device_disconnected_callback
                                        and removed_key in config_manager.get("tracked_devices", [])
                                        and not self._is_live_elgato_device(removed_key)):
                                    self.on_device_disconnected_callback(removed_key)
                        known_keys = curr_keys
                        known_sigs = curr_sigs
                        if self.on_devices_changed_callback:
                            self.on_devices_changed_callback()
                        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "_sync_channel_audio_routing"):
                            if hasattr(self.pipewire_mgr, "_ensure_virtual_mix_nodes"):
                                self.pipewire_mgr._ensure_virtual_mix_nodes()
                            if hasattr(self.pipewire_mgr, "_refresh_node_cache"):
                                self.pipewire_mgr._refresh_node_cache()
                            self.pipewire_mgr._sync_channel_audio_routing()
                            if hasattr(self.pipewire_mgr, "_notify_peak_monitor_refresh"):
                                self.pipewire_mgr._notify_peak_monitor_refresh()
                    else:
                        stably_removed_keys = self._get_stably_removed_keys(known_keys, curr_keys)
                        if stably_removed_keys:
                            for removed_key in stably_removed_keys:
                                self.stop_mic_monitoring(removed_key)
                                self._bt_hfp_requested.discard(removed_key)
                                if (self.on_device_disconnected_callback
                                        and removed_key in config_manager.get("tracked_devices", [])
                                        and not self._is_live_elgato_device(removed_key)):
                                    self.on_device_disconnected_callback(removed_key)
                except Exception:
                    pass

        t = threading.Thread(target=_monitor_loop, daemon=True)
        t.start()

    def _detect_smart_icon(self, name: str, form_factor: str = "", icon_name: str = "", dev_type: str = "duplex", is_bluetooth: bool = False) -> str:
        """Smart icon selector matching physical hardware form factors accurately."""
        name_low = str(name or "").lower()
        form_factor = str(form_factor or "").lower()
        icon_name = str(icon_name or "").lower()

        # 0. Elgato Wave / XLR Dock & Corsair Voxara devices (canonical, vendor-scoped, conflict-free)
        sym_icon = identify_elgato_symbolic_icon(name_low)
        if sym_icon is not None:
            return sym_icon
        if "elgato" in name_low and "wave" in name_low:
            return "elgato-wave-3-symbolic"

        # 1. HDMI / DisplayPort GPU Audio
        if any(x in name_low for x in ("hdmi", "displayport", "navi ", "nvidia")) and form_factor != "microphone":
            return "video-display-symbolic"

        # 2. Desktop Standalone Microphones (Fifine, Blue Yeti, Rode, Shure, QuadCast, etc.)
        if form_factor == "microphone" or any(x in name_low for x in ["mic", "fifine", "yeti", "shure", "rode", "quadcast", "seiren"]):
            return "audio-input-microphone-symbolic"

        # 3. Integrated Headsets (Gaming or Bluetooth headsets with mic)
        if form_factor == "headset" or "headset" in name_low or "headset" in icon_name:
            return "audio-headset-symbolic"

        # 4. Headphones / In-Ear Monitors (Playback Only)
        if form_factor == "headphone" or any(x in name_low for x in ["headphone", "iem", "earphone", "airpods", "buds"]):
            return "audio-headphones-symbolic"

        # 5. Generic Bluetooth Audio Devices (speakers/adapters without headset/headphone form factor)
        if is_bluetooth or "bluetooth" in icon_name or "bluez" in name_low:
            return "bluetooth-active-symbolic"

        # 6. Speakers / Studio Monitors / Soundbars
        if form_factor == "speaker" or any(x in name_low for x in ["speaker", "soundbar"]):
            return "audio-speakers-symbolic"

        # 7. Audio Interfaces / Dedicated Soundcards / DACs
        if "card" in icon_name or any(x in name_low for x in ["interface", "dac", "focusrite", "scarlett", "hd-audio", "starship", "realtek", "alc"]):
            return "audio-card-symbolic"

        # 8. Fallback based on device capability
        if dev_type == "input":
            return "audio-input-microphone-symbolic"
        elif dev_type == "output":
            return "audio-speakers-symbolic"
        return "audio-input-microphone-symbolic"

    def get_device_icon(self, dev_key_or_name: str) -> str:
        """Returns the custom icon if set by user, else the smart detected icon."""
        if not dev_key_or_name:
            if self.device_type == "elgato":
                elgato_dev = elgato_manager.get_device()
                if elgato_dev and elgato_dev.is_connected():
                    return elgato_dev.profile.symbolic_icon
                prof = identify_elgato_profile(str(getattr(self, "device_name", "")))
                return prof.symbolic_icon if prof is not None else "elgato-wave-xlr-symbolic"
            return "audio-input-microphone-symbolic"
        k_str = str(dev_key_or_name)
        custom_icons = config_manager.get("device_icons", {})
        if k_str in custom_icons and custom_icons[k_str]:
            return custom_icons[k_str]
        if k_str in self.discovered_devices:
            return self.discovered_devices[k_str].get("icon", "audio-input-microphone-symbolic")
        for k, dev in self.discovered_devices.items():
            if dev.get("name") == k_str or k_str.lower() in dev.get("name", "").lower():
                return dev.get("icon", "audio-input-microphone-symbolic")
        sym_icon = identify_elgato_symbolic_icon(k_str)
        if sym_icon is not None:
            return sym_icon
        if k_str == self.device_name and self.device_type == "elgato":
            elgato_dev = elgato_manager.get_device()
            if elgato_dev and elgato_dev.is_connected():
                return elgato_dev.profile.symbolic_icon
            dev_prof = identify_elgato_profile(str(getattr(self, "device_name", "")))
            return dev_prof.symbolic_icon if dev_prof is not None else "elgato-wave-xlr-symbolic"
        if any(m in k_str.lower() for m in ("mic", "fefine", "fifine", "capture", "input")):
            return "audio-input-microphone-symbolic"
        if any(h in k_str.lower() for h in ("headphone", "headset", "earphone", "hp")):
            return "audio-headphones-symbolic"
        if any(s in k_str.lower() for s in ("speaker", "playback", "output", "sink")):
            return "audio-speakers-symbolic"
        return "audio-input-microphone-symbolic"

    def set_device_custom_icon(self, device_key: str, icon_name: str):
        """Sets a persistent custom icon for an audio device."""
        icons = dict(config_manager.get("device_icons", {}))
        icon_name = icon_name.strip()
        if icon_name:
            icons[device_key] = icon_name
        else:
            icons.pop(device_key, None)
        config_manager.set("device_icons", icons, immediate=True)
        if self.on_device_renamed_callback:
            self.on_device_renamed_callback(device_key, "")

    def get_tracked_devices(self) -> list:
        """Returns the list of user-tracked devices hydrated with live state."""
        self.detect_connected_hardware()
        tracked_keys = config_manager.get("tracked_devices", []) or []
        tracked_meta = config_manager.get("tracked_device_metadata", {}) or {}

        aliases = config_manager.get("device_aliases", {})
        assigned_mixes = config_manager.get("device_assigned_mixes", {})

        result = []
        inactive_map = getattr(self, "inactive_devices", None) or {}
        for key in tracked_keys:
            if key in self.discovered_devices:
                dev = dict(self.discovered_devices[key])
            elif key in inactive_map:
                dev = dict(inactive_map[key])
                dev["connected"] = True
                dev["profile_off"] = True
                dev["badge"] = "Profile Off"
            else:
                # Disconnected device: retrieve cached persistent metadata
                saved = tracked_meta.get(key, {})
                saved_name = saved.get("name", key)
                k_low = key.lower()
                name_low = saved_name.lower()
                if saved.get("type"):
                    inferred_type = saved["type"]
                    badge_text = saved.get("badge", "In / Out" if inferred_type == "duplex" else ("Input" if inferred_type == "input" else "Output"))
                elif any(m in k_low or m in name_low for m in ("mic", "fefine", "fifine", "capture", "input")):
                    inferred_type = "input"
                    badge_text = "Input"
                elif any(o in k_low or o in name_low for o in ("headphone", "speaker", "output", "playback", "sink", "iem")):
                    inferred_type = "output"
                    badge_text = "Output"
                else:
                    inferred_type = "duplex"
                    badge_text = "In / Out"

                live_elgato = self._is_live_elgato_device(key)
                dev = {
                    "device_key": key,
                    "name": aliases.get(key, saved_name),
                    "description": "Audio profile reconnecting" if live_elgato else "Hardware Disconnected",
                    "type": inferred_type,
                    "badge": badge_text,
                    "icon": self.get_device_icon(key) or saved.get("icon", "audio-headset-symbolic"),
                    "sources": [],
                    "sinks": [],
                    "primary_source_id": None,
                    "primary_sink_id": None,
                    "connected": live_elgato,
                    "is_elgato": saved.get("is_elgato", False)
                }
            
            dev["icon"] = self.get_device_icon(key) or dev.get("icon")
            dev["display_name"] = aliases.get(key, dev["name"])
            dev["custom_name"] = aliases.get(key, "")
            dev["assigned_mix"] = assigned_mixes.get(key, "personal_mix")
            result.append(dev)
        return result

    def get_tracked_output_devices(self) -> list:
        tracked = self.get_tracked_devices()
        outputs = []
        for dev in tracked:
            if dev.get("type") in ["duplex", "output"] or dev.get("sinks") or dev.get("primary_sink_id"):
                outputs.append(dev)
        return outputs

    def get_tracked_input_devices(self) -> list:
        tracked = self.get_tracked_devices()
        inputs = []
        for dev in tracked:
            if dev.get("type") in ["duplex", "input"] or dev.get("sources") or dev.get("primary_source_id"):
                inputs.append(dev)
        return inputs

    @staticmethod
    def _is_loopback_source_node(src: dict) -> bool:
        name = str(src.get("name", "") or "").lower()
        desc = str(src.get("description", "") or src.get("nick", "") or "").lower()
        if "loopback" in name or "loopback" in desc or "snd_aloop" in name:
            return True
        if ".hifi__line" in name and "__source" in name and "mic" not in desc:
            return True
        return False

    @staticmethod
    def _format_endpoint_display_name(card_display: str, node: dict) -> str:
        desc = str(node.get("description", "") or "").strip()
        nick = str(node.get("nick", "") or "").strip()
        if desc and card_display.lower() in desc.lower():
            return desc
        suffix = nick or desc or str(node.get("name", "") or "Channel")
        if suffix.lower() == card_display.lower():
            return card_display
        return f"{card_display} — {suffix}"

    def get_tracked_input_endpoints(self) -> list:
        """
        Returns individual hardware input endpoints across all tracked devices.
        Single-source cards return 1 card-level entry (backward compatible);
        multi-input studio interfaces (Wave XLR Pro, Scarlett 2i2/4i4, GoXLR, RodeCaster)
        expand into one selectable endpoint per non-loopback `Audio/Source` node.
        """
        endpoints = []
        for dev in self.get_tracked_input_devices():
            card_key = dev.get("device_key", "")
            card_disp = dev.get("display_name", dev.get("name", "Audio Input"))
            raw_sources = [s for s in (dev.get("sources") or []) if s.get("name") and not self._is_loopback_source_node(s)]
            if len(raw_sources) > 1:
                for src in raw_sources:
                    ep_name = self._format_endpoint_display_name(card_disp, src)
                    short_lbl = str(src.get("nick") or src.get("description") or src["name"])
                    endpoints.append({
                        "endpoint_key": src["name"],
                        "device_key": src["name"],
                        "card_key": card_key,
                        "card_name": card_disp,
                        "node_name": src["name"],
                        "node_id": src.get("id"),
                        "name": ep_name,
                        "display_name": ep_name,
                        "short_label": short_lbl,
                        "compact_label": compact_bus_label(short_lbl),
                        "icon": dev.get("icon", "audio-input-microphone-symbolic"),
                        "connected": dev.get("connected", True),
                        "is_elgato": dev.get("is_elgato", False),
                        "is_multi": True,
                    })
            else:
                src = raw_sources[0] if raw_sources else None
                endpoints.append({
                    "endpoint_key": card_key,
                    "device_key": card_key,
                    "card_key": card_key,
                    "card_name": card_disp,
                    "node_name": src["name"] if src else "",
                    "node_id": src.get("id") if src else dev.get("primary_source_id"),
                    "name": dev.get("name", card_disp),
                    "display_name": card_disp,
                    "short_label": card_disp,
                    "compact_label": "",
                    "icon": dev.get("icon", "audio-input-microphone-symbolic"),
                    "connected": dev.get("connected", True),
                    "is_elgato": dev.get("is_elgato", False),
                    "is_multi": False,
                })
        return endpoints

    def get_tracked_output_endpoints(self) -> list:
        """
        Returns individual hardware output endpoints across all tracked devices.
        Single-sink cards return 1 card-level entry; multi-output studio interfaces
        (Wave XLR Pro HP1/HP2/Line/Aux, Scarlett 4i4, etc.) expand into one routable
        target per `Audio/Sink` node.
        """
        endpoints = []
        for dev in self.get_tracked_output_devices():
            card_key = dev.get("device_key", "")
            card_disp = dev.get("display_name", dev.get("name", "Audio Output"))
            raw_sinks = [s for s in (dev.get("sinks") or []) if s.get("name")]
            if len(raw_sinks) > 1:
                for sink in raw_sinks:
                    ep_name = self._format_endpoint_display_name(card_disp, sink)
                    short_lbl = str(sink.get("nick") or sink.get("description") or sink["name"])
                    endpoints.append({
                        "endpoint_key": sink["name"],
                        "device_key": sink["name"],
                        "card_key": card_key,
                        "card_name": card_disp,
                        "node_name": sink["name"],
                        "node_id": sink.get("id"),
                        "name": ep_name,
                        "display_name": ep_name,
                        "short_label": short_lbl,
                        "compact_label": compact_bus_label(short_lbl),
                        "icon": dev.get("icon", "audio-headphones-symbolic"),
                        "connected": dev.get("connected", True),
                        "is_elgato": dev.get("is_elgato", False),
                        "is_multi": True,
                    })
            else:
                sink = raw_sinks[0] if raw_sinks else None
                endpoints.append({
                    "endpoint_key": card_key,
                    "device_key": card_key,
                    "card_key": card_key,
                    "card_name": card_disp,
                    "node_name": sink["name"] if sink else "",
                    "node_id": sink.get("id") if sink else dev.get("primary_sink_id"),
                    "name": dev.get("name", card_disp),
                    "display_name": card_disp,
                    "short_label": card_disp,
                    "compact_label": "",
                    "icon": dev.get("icon", "audio-headphones-symbolic"),
                    "connected": dev.get("connected", True),
                    "is_elgato": dev.get("is_elgato", False),
                    "is_multi": False,
                })
        return endpoints

    def get_all_available_input_devices(self) -> list:
        """Returns all connected/discovered and tracked input devices."""
        tracked = self.get_tracked_input_devices()
        seen_keys = {d.get("device_key") for d in tracked if d.get("device_key")}
        results = list(tracked)
        for k, dev in self.discovered_devices.items():
            if k not in seen_keys:
                if dev.get("type") in ["duplex", "input"] or dev.get("sources") or dev.get("primary_source_id"):
                    d = dict(dev)
                    d["display_name"] = self.get_device_display_name(k)
                    results.append(d)
                    seen_keys.add(k)
        return results

    def get_all_available_output_devices(self) -> list:
        """Returns all connected/discovered and tracked output devices."""
        tracked = self.get_tracked_output_devices()
        seen_keys = {d.get("device_key") for d in tracked if d.get("device_key")}
        results = list(tracked)
        for k, dev in self.discovered_devices.items():
            if k not in seen_keys:
                if dev.get("type") in ["duplex", "output"] or dev.get("sinks") or dev.get("primary_sink_id"):
                    d = dict(dev)
                    d["display_name"] = self.get_device_display_name(k)
                    results.append(d)
                    seen_keys.add(k)
        return results

    def get_available_untracked_devices(self) -> list:
        self.detect_connected_hardware()
        tracked_keys = set(config_manager.get("tracked_devices", []))
        untracked = []
        for k, dev in self.discovered_devices.items():
            if k not in tracked_keys:
                d = dict(dev)
                d["display_name"] = self.get_device_display_name(k)
                untracked.append(d)
        return untracked

    def get_inactive_off_devices(self) -> list:
        """Returns untracked physical audio cards currently set to PipeWire `profile = off`."""
        self.detect_connected_hardware()
        tracked_keys = set(config_manager.get("tracked_devices", []))
        inactive = []
        for k, dev in (getattr(self, "inactive_devices", None) or {}).items():
            if k not in tracked_keys and k not in self.discovered_devices:
                d = dict(dev)
                d["display_name"] = self.get_device_display_name(k)
                inactive.append(d)
        return inactive

    @staticmethod
    def _is_hfp_profile_name(profile_name: str) -> bool:
        p = str(profile_name or "").lower()
        return any(tok in p for tok in ("headset-head-unit", "hfp", "hsp", "handsfree"))

    @staticmethod
    def _extract_codec_from_profile(name: str, description: str) -> str:
        desc = str(description or "")
        m = re.search(r"codec\s+([A-Za-z0-9_\-\.+]+)", desc, re.IGNORECASE)
        if m:
            return m.group(1).strip().upper()
        n = str(name or "").lower()
        for key, label in (
            ("sbc_xq", "SBC-XQ"),
            ("sbc-xq", "SBC-XQ"),
            ("ldac", "LDAC"),
            ("aptx_hd", "aptX HD"),
            ("aptx-hd", "aptX HD"),
            ("aptx_ll", "aptX LL"),
            ("aptx", "aptX"),
            ("aac", "AAC"),
            ("msbc", "mSBC"),
            ("cvsd", "CVSD"),
            ("lc3", "LC3"),
            ("sbc", "SBC"),
        ):
            if key in n:
                return label
        return ""

    @staticmethod
    def select_best_activation_profile(profiles: list, is_bluetooth: bool = False) -> dict | None:
        """
        Picks the best non-`off` PipeWire profile to activate when enabling an inactive card.
        Prefers available standard stereo/duplex/HDMI/A2DP profiles over raw `pro-audio`,
        and keeps Bluetooth headsets on high-fidelity A2DP stereo by default.
        """
        candidates = [
            p for p in (profiles or [])
            if isinstance(p, dict)
            and p.get("index") is not None
            and str(p.get("name", "")).lower() != "off"
        ]
        if not candidates:
            return None

        def _rank(p: dict) -> tuple:
            name = str(p.get("name", "")).lower()
            avail = str(p.get("available", "") or "").lower()
            is_pro = 1 if name == "pro-audio" else 0
            avail_tier = 0 if avail == "yes" else (1 if avail in ("", "unknown") else 2)
            bt_tier = 0
            if is_bluetooth:
                bt_tier = 0 if "a2dp" in name else 1
            prio = -int(p.get("priority", 0) or 0)
            return (is_pro, bt_tier, avail_tier, prio, int(p.get("index", 0)))

        candidates.sort(key=_rank)
        return candidates[0]

    def _find_card_record(self, device_key: str, force_refresh: bool = False) -> dict | None:
        k = str(device_key or "").strip()
        if not k:
            return None
        if not force_refresh:
            if k in self.discovered_devices:
                return self.discovered_devices[k]
            inactive_map = getattr(self, "inactive_devices", None) or {}
            if k in inactive_map:
                return inactive_map[k]
        if force_refresh:
            invalidate_pw_dump_cache()
        self.detect_connected_hardware()
        if k in self.discovered_devices:
            return self.discovered_devices[k]
        return (getattr(self, "inactive_devices", None) or {}).get(k)

    @staticmethod
    def _parse_card_profile_params(params: dict) -> tuple:
        active_profs = (params or {}).get("Profile") or []
        active_prof = {}
        if active_profs and isinstance(active_profs[0], dict):
            ap = active_profs[0]
            active_prof = {
                "index": ap.get("index"),
                "name": str(ap.get("name", "") or ""),
                "description": str(ap.get("description", "") or ap.get("name", "") or ""),
                "available": str(ap.get("available", "") or ""),
            }
        enum_profs_raw = (params or {}).get("EnumProfile") or []
        parsed_profs = []
        seen_idx = set()
        for ep in enum_profs_raw:
            if not isinstance(ep, dict):
                continue
            p_idx = ep.get("index")
            if p_idx is None or p_idx in seen_idx:
                continue
            seen_idx.add(p_idx)
            parsed_profs.append({
                "index": int(p_idx),
                "name": str(ep.get("name", "") or ""),
                "description": str(ep.get("description", "") or ep.get("name", "") or f"Profile {p_idx}"),
                "priority": int(ep.get("priority", 0) or 0),
                "available": str(ep.get("available", "") or ""),
                "classes": ep.get("classes"),
            })
        return active_prof, parsed_profs

    def _query_live_card_profile(self, card_id: int) -> tuple:
        """Queries `pw-dump <card_id>` (~10ms) for guaranteed-fresh PipeWire Device Profile/EnumProfile params."""
        if os.environ.get("WAVECONTROLLER_EMU_SANDBOX") == "1":
            return {}, []
        try:
            raw = subprocess.check_output(
                ["pw-dump", str(int(card_id))],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            ).strip()
            if not raw:
                return {}, []
            import json
            objs = json.loads(raw)
            if isinstance(objs, list) and objs and isinstance(objs[0], dict):
                params = (objs[0].get("info") or {}).get("params") or {}
                return self._parse_card_profile_params(params)
        except Exception:
            pass
        return {}, []

    def refresh_live_card_profile(self, device_key: str) -> dict:
        """Refreshes and caches the live authoritative PipeWire profile for device_key without blocking GTK."""
        rec = self.discovered_devices.get(device_key) or (getattr(self, "inactive_devices", None) or {}).get(device_key)
        card_id = rec.get("device_id") if rec else None
        if card_id is None:
            return {}
        active_prof, parsed_profs = self._query_live_card_profile(card_id)
        if active_prof:
            if not hasattr(self, "_live_card_profiles") or self._live_card_profiles is None:
                self._live_card_profiles = {}
            self._live_card_profiles[device_key] = (card_id, active_prof, parsed_profs or list(rec.get("profiles") or []))
            rec["active_profile"] = dict(active_prof)
            if parsed_profs:
                rec["profiles"] = list(parsed_profs)
        return active_prof

    @staticmethod
    def filter_available_profiles(profiles: list, active_index: int = None) -> list:
        """
        Hides physically unavailable profiles (`available == 'no'`, e.g., unplugged HDMI ports)
        while preserving `'yes'`, `'unknown'` (USB ALSA), and the currently active profile.
        """
        filtered = []
        for p in (profiles or []):
            if not isinstance(p, dict):
                continue
            avail = str(p.get("available", "") or "").strip().lower()
            p_idx = p.get("index")
            if avail == "no" and (active_index is None or p_idx != active_index):
                continue
            filtered.append(p)
        return filtered or list(profiles or [])

    def get_device_profiles(self, device_key: str, force_refresh: bool = False) -> tuple:
        """Returns `(available_profiles_list, active_profile_index)` for a physical PipeWire card."""
        rec = self._find_card_record(device_key, force_refresh=force_refresh)
        if not rec:
            return [], None
        ap = rec.get("active_profile") or {}
        active_idx = ap.get("index")
        has_active_io = bool(rec.get("sources") or rec.get("sinks"))
        stale_off_on_active = has_active_io and (
            active_idx is None or str(ap.get("name", "")).strip().lower() == "off"
        )
        if (force_refresh or stale_off_on_active) and rec.get("device_id") is not None:
            self.refresh_live_card_profile(device_key)
            ap = rec.get("active_profile") or {}
            active_idx = ap.get("index")
        profs = self.filter_available_profiles(list(rec.get("profiles") or []), active_index=active_idx)
        return profs, active_idx

    def set_device_profile(self, device_key: str, profile_index: int) -> bool:
        """
        Switches the active PipeWire profile on a physical audio card and resyncs routing & UI.
        Coordinates cleanly with WirePlumber 0.5+ `bluetooth.autoswitch-to-headset-profile`:
          - Switching to Bluetooth HFP attaches the `bluez_input.*` meter capture stream first so
            WirePlumber latches and holds HFP instead of reverting back to A2DP.
          - Switching back to Bluetooth A2DP/Off closes the `bluez_input.*` meter stream first so
            WirePlumber cleanly releases HFP back to stereo A2DP.
        """
        rec = self._find_card_record(device_key, force_refresh=True)
        card_id = rec.get("device_id") if rec else None
        if card_id is None:
            log.warning(f"[WaveController.Hardware] set_device_profile: card not found for '{device_key}'")
            return False

        target_prof = next(
            (p for p in (rec.get("profiles") or []) if p.get("index") == int(profile_index)),
            {},
        )
        target_prof_name = str(target_prof.get("name", "") or "")
        is_bt = self.is_bluetooth_device(device_key)
        target_is_hfp = is_bt and self._is_hfp_profile_name(target_prof_name)
        log.info(
            "[WaveController.Hardware] Switching device '%s' (card %s) profile -> index=%s (%s)",
            device_key,
            card_id,
            profile_index,
            target_prof_name or "unknown",
        )

        # Mark Elgato card as explicitly configured by user and persist preferred profile across sleep/wake
        if rec.get("is_elgato"):
            self._profile_enforced_cards.add(card_id)
        if target_prof_name:
            self.set_preferred_device_profile(device_key, target_prof_name)

        if not hasattr(self, "_bt_hfp_requested") or self._bt_hfp_requested is None:
            self._bt_hfp_requested = set()
        if not hasattr(self, "_bt_hfp_releasing") or self._bt_hfp_releasing is None:
            self._bt_hfp_releasing = set()
        if not hasattr(self, "_live_card_profiles") or self._live_card_profiles is None:
            self._live_card_profiles = {}

        if is_bt:
            if target_is_hfp:
                # Signal PeakMonitor to capture & link bluez_input.* so WirePlumber autoswitch holds HFP
                self._bt_hfp_releasing.discard(device_key)
                self._bt_hfp_requested.add(device_key)
                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "_notify_peak_monitor_refresh"):
                    self.pipewire_mgr._notify_peak_monitor_refresh()
                time.sleep(0.22)
            else:
                # Force PeakMonitor to close & unlink bluez_input.* FIRST (even while card is still on HFP)
                # so WirePlumber autoswitch cleanly releases HFP back to A2DP stereo!
                self._bt_hfp_requested.discard(device_key)
                self._bt_hfp_releasing.add(device_key)
                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "_notify_peak_monitor_refresh"):
                    self.pipewire_mgr._notify_peak_monitor_refresh()
                time.sleep(0.35)

        try:
            ok, _ = self._run_wpctl(["set-profile", str(card_id), str(int(profile_index))])
            if not ok:
                if target_is_hfp:
                    self._bt_hfp_requested.discard(device_key)
                    if self.pipewire_mgr and hasattr(self.pipewire_mgr, "_notify_peak_monitor_refresh"):
                        self.pipewire_mgr._notify_peak_monitor_refresh()
                log.warning(f"[WaveController.Hardware] wpctl set-profile {card_id} {profile_index} failed")
                return False

            # Poll live single-object `pw-dump <card_id>` (~10ms) so we never see stale cached Profile params
            max_polls = 22 if is_bt else 10
            settled = False
            last_ap = {}
            for _ in range(max_polls):
                time.sleep(0.12)
                live_ap, live_profs = self._query_live_card_profile(card_id)
                if live_ap:
                    last_ap = live_ap
                    self._live_card_profiles[device_key] = (
                        card_id,
                        live_ap,
                        live_profs or list(rec.get("profiles") or []),
                    )
                else:
                    invalidate_pw_dump_cache()
                    self.detect_connected_hardware()
                    updated = self.discovered_devices.get(device_key) or (getattr(self, "inactive_devices", None) or {}).get(device_key)
                    last_ap = (updated or {}).get("active_profile") or {}
                ap_idx = last_ap.get("index")
                ap_name = str(last_ap.get("name", "") or "")
                if ap_idx == int(profile_index) or (target_is_hfp and self._is_hfp_profile_name(ap_name)):
                    settled = True
                    break

            if is_bt and not settled:
                # Retry set-profile once (BlueZ SCO/A2DP radio renegotiation can need a second kick)
                self._run_wpctl(["set-profile", str(card_id), str(int(profile_index))])
                for _ in range(10):
                    time.sleep(0.15)
                    live_ap, live_profs = self._query_live_card_profile(card_id)
                    if live_ap:
                        last_ap = live_ap
                        self._live_card_profiles[device_key] = (
                            card_id,
                            live_ap,
                            live_profs or list(rec.get("profiles") or []),
                        )
                    ap_idx = last_ap.get("index")
                    ap_name = str(last_ap.get("name", "") or "")
                    if ap_idx == int(profile_index) or (target_is_hfp and self._is_hfp_profile_name(ap_name)):
                        settled = True
                        break

            invalidate_pw_dump_cache()
            self.detect_connected_hardware()
        finally:
            self._bt_hfp_releasing.discard(device_key)

        log.info(
            "[WaveController.Hardware] Profile switch for '%s' finished (settled=%s, requested=%s, active=%s)",
            device_key,
            settled,
            profile_index,
            last_ap.get("index"),
        )

        if self.pipewire_mgr:
            try:
                if hasattr(self.pipewire_mgr, "_ensure_virtual_mix_nodes"):
                    self.pipewire_mgr._ensure_virtual_mix_nodes()
                if hasattr(self.pipewire_mgr, "_refresh_node_cache"):
                    self.pipewire_mgr._refresh_node_cache()
                if hasattr(self.pipewire_mgr, "_sync_channel_audio_routing"):
                    self.pipewire_mgr._sync_channel_audio_routing()
                if hasattr(self.pipewire_mgr, "_notify_peak_monitor_refresh"):
                    self.pipewire_mgr._notify_peak_monitor_refresh()
            except Exception as e:
                log.debug(f"[WaveController.Hardware] Post-profile routing refresh error: {e}")

        if self.on_devices_changed_callback:
            try:
                self.on_devices_changed_callback()
            except Exception:
                pass
        return True

    def enable_and_add_device(self, device_key: str) -> bool:
        """Activates the best available non-`off` PipeWire profile for an inactive card and tracks it."""
        rec = self._find_card_record(device_key, force_refresh=True)
        if not rec:
            return False
        best = self.select_best_activation_profile(
            rec.get("profiles") or [],
            is_bluetooth=bool(rec.get("is_bluetooth")),
        )
        if best is None:
            return False
        if not self.set_device_profile(device_key, int(best["index"])):
            return False
        self.add_tracked_device(device_key)
        return True

    def is_bluetooth_device(self, device_key: str) -> bool:
        k = str(device_key or "").strip()
        if not k:
            return False
        if k.lower().startswith(("bluez_card.", "bluez_output.", "bluez_input.")):
            return True
        rec = self.discovered_devices.get(k) or (getattr(self, "inactive_devices", None) or {}).get(k)
        if rec:
            return bool(
                rec.get("is_bluetooth")
                or str(rec.get("bus", "")).lower() == "bluetooth"
                or str(rec.get("device_api", "")).lower() == "bluez5"
            )
        return False

    def is_bluetooth_hfp_active(self, device_key: str) -> bool:
        """Returns True if the given Bluetooth device is on an HFP/HSP headset profile or actively transitioning into HFP."""
        if not self.is_bluetooth_device(device_key):
            return False
        if device_key in (getattr(self, "_bt_hfp_releasing", None) or set()):
            return False
        if device_key in (getattr(self, "_bt_hfp_requested", None) or set()):
            return True
        rec = self.discovered_devices.get(device_key) or (getattr(self, "inactive_devices", None) or {}).get(device_key)
        if not rec:
            return False
        ap_name = str((rec.get("active_profile") or {}).get("name", "") or "")
        return self._is_hfp_profile_name(ap_name)

    def _query_bluetooth_battery(self, mac: str, bluez_path: str = "") -> int | None:
        """Queries live Bluetooth battery percentage via UPower with BlueZ D-Bus fallback."""
        mac_clean = str(mac or "").strip().upper()
        mac_us = mac_clean.replace(":", "_").lower()
        if mac_us:
            try:
                res = subprocess.run(["upower", "-e"], capture_output=True, text=True, timeout=1.5)
                if res.returncode == 0:
                    for line in res.stdout.splitlines():
                        path = line.strip()
                        if path and mac_us in path.lower():
                            info = subprocess.run(["upower", "-i", path], capture_output=True, text=True, timeout=1.5)
                            if info.returncode == 0:
                                m = re.search(r"percentage:\s*(\d+)\s*%", info.stdout)
                                if m:
                                    return max(0, min(100, int(m.group(1))))
            except Exception:
                pass

        if bluez_path:
            try:
                res = subprocess.run(
                    ["busctl", "--system", "get-property", "org.bluez", bluez_path, "org.bluez.Battery1", "Percentage"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                )
                if res.returncode == 0:
                    m = re.search(r"y\s+(\d+)", res.stdout)
                    if m:
                        return max(0, min(100, int(m.group(1))))
            except Exception:
                pass
        return None

    def get_bluetooth_battery(self, device_key: str, cached: bool = True) -> int | None:
        """Returns cached or live Bluetooth battery percentage (0-100) or None."""
        rec = self.discovered_devices.get(device_key) or (getattr(self, "inactive_devices", None) or {}).get(device_key) or {}
        mac = str(rec.get("bluez_address") or "")
        if not mac:
            m = re.search(r"([0-9a-fA-F]{2}(?:[:_][0-9a-fA-F]{2}){5})", str(device_key or ""))
            if m:
                mac = m.group(1).replace("_", ":").upper()
        bluez_path = str(rec.get("bluez_path") or "")
        if not mac and not bluez_path:
            return None

        cache_key = mac or device_key
        now = time.monotonic()
        if cached:
            entry = self._bt_battery_cache.get(cache_key)
            if entry is not None and (now - entry[1]) < 30.0:
                return entry[0]
            if cache_key not in self._bt_battery_refreshing:
                self._bt_battery_refreshing.add(cache_key)

                def _bg_bt_batt():
                    try:
                        pct = self._query_bluetooth_battery(mac, bluez_path)
                        self._bt_battery_cache[cache_key] = (pct, time.monotonic())
                    finally:
                        self._bt_battery_refreshing.discard(cache_key)

                threading.Thread(target=_bg_bt_batt, daemon=True).start()
            return entry[0] if entry is not None else None

        pct = self._query_bluetooth_battery(mac, bluez_path)
        self._bt_battery_cache[cache_key] = (pct, time.monotonic())
        return pct

    def get_bluetooth_status(self, device_key: str, cached_battery: bool = True) -> dict:
        """Returns structured Bluetooth profile, codec, mode, HFP/A2DP target indices, and battery %."""
        if not self.is_bluetooth_device(device_key):
            return {"is_bluetooth": False}

        rec = self.discovered_devices.get(device_key) or (getattr(self, "inactive_devices", None) or {}).get(device_key) or {}
        mac = str(rec.get("bluez_address") or "")
        if not mac:
            m = re.search(r"([0-9a-fA-F]{2}(?:[:_][0-9a-fA-F]{2}){5})", str(device_key or ""))
            if m:
                mac = m.group(1).replace("_", ":").upper()

        ap = rec.get("active_profile") or {}
        ap_name = str(ap.get("name", "") or "")
        ap_desc = str(ap.get("description", "") or ap_name)
        ap_idx = ap.get("index")
        profs = list(rec.get("profiles") or [])

        if ap_name.lower() == "off":
            mode = "off"
        elif self._is_hfp_profile_name(ap_name):
            mode = "hfp"
        elif "a2dp" in ap_name.lower():
            mode = "a2dp"
        else:
            mode = "other"

        hfp_profs = [p for p in profs if self._is_hfp_profile_name(p.get("name", ""))]
        hfp_profs.sort(key=lambda p: (0 if "cvsd" not in str(p.get("name", "")).lower() else 1, -int(p.get("priority", 0) or 0)))
        a2dp_profs = [p for p in profs if "a2dp" in str(p.get("name", "")).lower()]
        a2dp_profs.sort(key=lambda p: -int(p.get("priority", 0) or 0))

        return {
            "is_bluetooth": True,
            "mac": mac or "Unknown",
            "bluez_path": str(rec.get("bluez_path") or ""),
            "connected": bool(rec.get("connected", False) or rec.get("bluez_connection") == "connected"),
            "profile_index": ap_idx,
            "profile_name": ap_name,
            "profile_description": ap_desc,
            "mode": mode,
            "codec": self._extract_codec_from_profile(ap_name, ap_desc),
            "has_hfp_profile": bool(hfp_profs),
            "best_hfp_index": hfp_profs[0]["index"] if hfp_profs else None,
            "best_a2dp_index": a2dp_profs[0]["index"] if a2dp_profs else None,
            "battery_pct": self.get_bluetooth_battery(device_key, cached=cached_battery),
        }

    def add_tracked_device(self, device_key: str):
        tracked = list(config_manager.get("tracked_devices", []))
        if device_key not in tracked:
            tracked.append(device_key)
            config_manager.set("tracked_devices", tracked, immediate=True)
            if self.on_devices_changed_callback:
                self.on_devices_changed_callback()

    def remove_tracked_device(self, device_key: str):
        log.info(f"[WaveController.Hardware] remove_tracked_device: removing '{device_key}' from tracked_devices")
        self.stop_mic_monitoring(device_key)
        if hasattr(self, "_bt_hfp_requested") and self._bt_hfp_requested is not None:
            self._bt_hfp_requested.discard(device_key)
        tracked = list(config_manager.get("tracked_devices", []))
        if device_key in tracked:
            tracked.remove(device_key)
            config_manager.set("tracked_devices", tracked, immediate=True)

        primary_k = str(config_manager.get("primary_device_key", ""))
        if primary_k == device_key:
            config_manager.set("primary_device_key", "", immediate=True)
        if str(config_manager.get("default_input_device", "")) == device_key:
            config_manager.set("default_input_device", "", immediate=True)
        if str(config_manager.get("default_output_device", "")) == device_key:
            config_manager.set("default_output_device", "", immediate=True)

        if self.on_devices_changed_callback:
            self.on_devices_changed_callback()

    def get_device_display_name(self, dev_info_or_name_or_key) -> str:
        aliases = config_manager.get("device_aliases", {})
        if isinstance(dev_info_or_name_or_key, dict):
            key = dev_info_or_name_or_key.get("device_key", "")
            name = dev_info_or_name_or_key.get("name", "")
            dev_id = str(dev_info_or_name_or_key.get("id", ""))
        else:
            key = str(dev_info_or_name_or_key)
            name = str(dev_info_or_name_or_key)
            dev_id = ""

        if key and key in aliases and aliases[key]:
            return aliases[key]
        if dev_id and dev_id in aliases and aliases[dev_id]:
            return aliases[dev_id]
        if key in self.discovered_devices:
            return self.discovered_devices[key]["name"]
        # Resolve multi-endpoint PipeWire source/sink node names back to their friendly endpoint label
        for card_k, card_dev in self.discovered_devices.items():
            card_disp = aliases.get(card_k, card_dev.get("name", card_k))
            for node in (card_dev.get("sources") or []) + (card_dev.get("sinks") or []):
                if node.get("name") == key:
                    return self._format_endpoint_display_name(card_disp, node)
        tracked_meta = config_manager.get("tracked_device_metadata", {})
        if key in tracked_meta and tracked_meta[key].get("name"):
            return tracked_meta[key]["name"]
        return name

    def set_device_custom_name(self, dev_key_or_name: str, custom_name: str):
        aliases = dict(config_manager.get("device_aliases", {}))
        custom_name = custom_name.strip()
        if custom_name:
            aliases[dev_key_or_name] = custom_name
        else:
            aliases.pop(dev_key_or_name, None)
        config_manager.set("device_aliases", aliases, immediate=True)

        if self.on_device_renamed_callback:
            self.on_device_renamed_callback(dev_key_or_name, custom_name)

    def get_device_assigned_mix(self, device_key: str) -> str:
        mixes = config_manager.get("device_assigned_mixes", {})
        if not device_key:
            return ""
        if device_key in mixes:
            return mixes[device_key]
        for k, v in mixes.items():
            if str(k).lower() == str(device_key).lower() or str(device_key).lower() in str(k).lower():
                return v
        return ""

    def set_active_output_device(self, sink_id_or_key: str):
        """Sets the selected primary hardware output device in configuration."""
        if not sink_id_or_key:
            return
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["selected_output_id"] = str(sink_id_or_key)
        config_manager.set("hardware_settings", hw, immediate=True)

    def is_default_device(self, device_key: str) -> bool:
        """Returns True if device_key is currently designated as the primary default audio device."""
        if not device_key:
            return False
        k = str(device_key).lower().strip()
        primary_k = str(config_manager.get("primary_device_key", "")).lower().strip()

        if primary_k and k == primary_k:
            return True

        for setting in ("default_input_device", "default_output_device"):
            configured_k = str(config_manager.get(setting, "")).lower().strip()
            if configured_k and k == configured_k:
                return True

        return False

    def has_default_device(self) -> bool:
        """Returns True if there is currently an active, tracked primary default device."""
        tracked_keys = [d.get("device_key") for d in self.get_tracked_devices()]
        for k in tracked_keys:
            if self.is_default_device(k):
                return True
        return False

    def set_primary_default_device(self, device_key: str):
        """Designates device_key as the primary default audio device in configuration."""
        if not device_key:
            return
        config_manager.set("primary_device_key", device_key)
        dev_info = self.discovered_devices.get(device_key, {})
        d_type = dev_info.get("type", "duplex")
        if d_type in ("input", "duplex") or dev_info.get("sources") or dev_info.get("primary_source_id"):
            config_manager.set("default_input_device", device_key)
        if d_type in ("output", "duplex") or dev_info.get("sinks") or dev_info.get("primary_sink_id"):
            config_manager.set("default_output_device", device_key)
        config_manager.save_now()

    def get_remaining_tracked_devices(self, exclude_key: str = None) -> list:
        """Returns all tracked devices excluding exclude_key."""
        tracked = self.get_tracked_devices()
        if exclude_key:
            ex_low = str(exclude_key).lower().strip()
            return [d for d in tracked if str(d.get("device_key", "")).lower().strip() != ex_low]
        return tracked

    # Volume & Mute Controls
    def _run_wpctl(self, args: list, pactl_fallback: list = None) -> tuple:
        """Runs a wpctl command safely, logging errors and falling back to pactl when supplied."""
        try:
            res = subprocess.run(["wpctl", *args], capture_output=True, text=True, timeout=3.0)
            if res.returncode == 0:
                return True, res.stdout.strip()
            log.debug(f"[WaveController.Hardware] wpctl {' '.join(args)} failed (rc={res.returncode}): {res.stderr.strip()}")
        except Exception as e:
            log.debug(f"[WaveController.Hardware] wpctl {' '.join(args)} exception: {e}")

        if pactl_fallback:
            try:
                res2 = subprocess.run(["pactl", *pactl_fallback], capture_output=True, text=True, timeout=3.0)
                if res2.returncode == 0:
                    return True, res2.stdout.strip()
                log.warning(f"[WaveController.Hardware] pactl {' '.join(pactl_fallback)} failed (rc={res2.returncode}): {res2.stderr.strip()}")
            except Exception as e:
                log.warning(f"[WaveController.Hardware] pactl {' '.join(pactl_fallback)} exception: {e}")
        return False, ""

    def get_input_volume(self, source_id_or_key: str = None) -> int:
        target_id = self._resolve_source_node_id(source_id_or_key)
        ok, out = self._run_wpctl(["get-volume", target_id])
        if not ok:
            target_name = self._resolve_source_target(source_id_or_key)
            if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@":
                ok, out = self._run_wpctl(["get-volume", target_id], pactl_fallback=["get-source-volume", target_name])
        if ok and out:
            m = re.search(r"Volume:\s*([\d\.]+)", out)
            if m:
                return max(0, min(100, int(round(float(m.group(1)) * 100))))
            m_pct = re.search(r"(\d+)%", out)
            if m_pct:
                return max(0, min(100, int(m_pct.group(1))))
        return 100

    def get_output_volume(self, sink_id_or_key: str = None) -> int:
        is_elgato = self._is_target_elgato(sink_id_or_key)
        target_id = self._resolve_sink_node_id(sink_id_or_key)
        ok, out = self._run_wpctl(["get-volume", target_id])
        if not ok:
            target_name = self._resolve_sink_target(sink_id_or_key)
            if target_name and target_name != "@DEFAULT_AUDIO_SINK@":
                ok, out = self._run_wpctl(["get-volume", target_id], pactl_fallback=["get-sink-volume", target_name])
        if ok and out:
            m = re.search(r"Volume:\s*([\d\.]+)", out)
            if m:
                return max(0, min(100, int(round(float(m.group(1)) * 100))))
            m_pct = re.search(r"(\d+)%", out)
            if m_pct:
                return max(0, min(100, int(m_pct.group(1))))
        return self.headphone_volume if is_elgato else 100

    def set_output_volume(self, sink_id_or_key: str = None, volume_pct: int = 75, transient: bool = False):
        clamped_pct = max(0, min(100, int(round(volume_pct))))
        is_elgato = self._is_target_elgato(sink_id_or_key)
        if is_elgato:
            self.headphone_volume = clamped_pct
            self._last_hp_set_time = time.time()
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["headphone_volume"] = self.headphone_volume
            config_manager.set("hardware_settings", hw, immediate=False)
            elgato_dev = elgato_manager.get_device()
            if elgato_dev:
                vol_to_send = self.headphone_volume
                self._schedule_elgato_write(
                    "hp",
                    lambda d=elgato_dev, v=vol_to_send, tr=transient: d.set_headphone_volume_pct(v, transient=tr),
                )
            return

        vol_frac = max(0.0, min(1.5, clamped_pct / 100.0))

        def _apply_pw_out(sk=sink_id_or_key, vf=vol_frac, cp=clamped_pct):
            target_name = self._resolve_sink_target(sk)
            target_id = self._resolve_sink_node_id(sk)
            # Never attenuate virtual WaveController mix sinks when changing output headphone volume!
            is_virtual = "wavecontroller" in str(target_name).lower() or target_name == "@DEFAULT_AUDIO_SINK@"
            if not is_virtual:
                self._run_wpctl(
                    ["set-volume", target_id, f"{vf:.2f}"],
                    pactl_fallback=["set-sink-volume", target_name, f"{cp}%"],
                )

        if hasattr(self, "_schedule_elgato_write"):
            self._schedule_elgato_write(f"pw_out_{sink_id_or_key or 'default'}", _apply_pw_out)
        else:
            _apply_pw_out()

    def get_monitor_mix(self) -> int:
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            return elgato_dev.get_monitor_mix()
        return getattr(self, "monitor_mix", 50)

    def set_monitor_mix(self, pct: int, transient: bool = False):
        self.monitor_mix = max(0, min(100, int(pct)))
        self.mic_pc_crossfade = self.monitor_mix
        self._last_mix_set_time = time.time()
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["monitor_mix"] = self.monitor_mix
        config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            mix_to_send = self.monitor_mix
            self._schedule_elgato_write(
                "mix",
                lambda d=elgato_dev, v=mix_to_send, tr=transient: d.set_monitor_mix(v, transient=tr),
            )
        payload = {"monitor_mix_pct": self.monitor_mix, "_source": "ui"}
        self.notify_hardware_listeners(payload, payload)

    def get_led_color(self, mode: str) -> str:
        return self.led_colors.get(mode, "#FFFFFF")

    def set_led_color(self, mode: str, color_hex: str):
        elgato_dev = elgato_manager.get_device()
        caps = (
            dict(elgato_dev.profile.capabilities)
            if (elgato_dev and getattr(elgato_dev, "profile", None))
            else self.get_elgato_capabilities()
        )
        allow_custom_mute = bool(caps.get("has_custom_mute_led", False))
        if mode == "mute" and not allow_custom_mute:
            color_hex = "#FF0000"
        self.led_colors[mode] = color_hex
        if not allow_custom_mute:
            self.led_colors["mute"] = "#FF0000"
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["led_colors"] = dict(self.led_colors)
        config_manager.set("hardware_settings", hw, immediate=True)
        if elgato_dev:
            # Pass only the modified mode key so MK.2 hardware preserves unedited factory two-tone gradients
            elgato_dev.set_led_colors({mode: color_hex})
        self.notify_hardware_listeners({"led_colors": dict(self.led_colors)}, {"led_colors": dict(self.led_colors)})

    def get_led_brightness_pct(self) -> int:
        return int(getattr(self, "led_brightness_pct", 100))

    def set_led_brightness_pct(self, pct: int):
        clamped = max(5, min(100, int(round(float(pct)))))
        self.led_brightness_pct = clamped
        self._last_led_brightness_set_time = time.time()
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["led_brightness_pct"] = self.led_brightness_pct
        config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_led_brightness_pct"):
            self._schedule_elgato_write(
                "led_brightness",
                lambda d=elgato_dev, v=clamped: d.set_led_brightness_pct(v),
            )
        payload = {"led_brightness_pct": self.led_brightness_pct, "_source": "ui"}
        self.notify_hardware_listeners(payload, payload)

    def get_led_inner_brightness_pct(self) -> int:
        return int(getattr(self, "led_inner_brightness_pct", 100))

    def set_led_inner_brightness_pct(self, pct: int):
        clamped = max(5, min(100, int(round(float(pct)))))
        self.led_inner_brightness_pct = clamped
        self._last_led_inner_brightness_set_time = time.time()
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["led_inner_brightness_pct"] = self.led_inner_brightness_pct
        config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_led_inner_brightness_pct"):
            self._schedule_elgato_write(
                "led_inner_brightness",
                lambda d=elgato_dev, v=clamped: d.set_led_inner_brightness_pct(v),
            )
        payload = {"led_inner_brightness_pct": self.led_inner_brightness_pct, "_source": "ui"}
        self.notify_hardware_listeners(payload, payload)

    def reset_led_defaults(self):
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "reset_led_defaults"):
            res = elgato_dev.reset_led_defaults() or {}
            if isinstance(res.get("led_colors"), dict) and res["led_colors"]:
                self.led_colors.update(res["led_colors"])
            if "led_brightness_pct" in res:
                self.led_brightness_pct = max(5, min(100, int(round(float(res["led_brightness_pct"])))))
            if "led_inner_brightness_pct" in res:
                self.led_inner_brightness_pct = max(5, min(100, int(round(float(res["led_inner_brightness_pct"])))))
        else:
            self.led_colors = {
                "gain": "#FFFFFF",
                "gain_inner": "#00FF00",
                "hp": "#2ECC71",
                "hp_inner": "#00FF00",
                "mix": "#FF9500",
                "voice_tune": "#FFBF0F",
                "voice_tune_end": "#FF2B00",
                "mute": "#FF0000",
            }
            self.led_brightness_pct = 100
            self.led_inner_brightness_pct = 100
            if elgato_dev:
                elgato_dev.set_led_colors(self.led_colors)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["led_colors"] = dict(self.led_colors)
        hw["led_brightness_pct"] = self.led_brightness_pct
        hw["led_inner_brightness_pct"] = self.led_inner_brightness_pct
        config_manager.set("hardware_settings", hw, immediate=True)
        payload = {
            "led_colors": dict(self.led_colors),
            "led_brightness_pct": self.led_brightness_pct,
            "led_inner_brightness_pct": self.led_inner_brightness_pct,
        }
        self.notify_hardware_listeners(payload, payload)

    def get_mode_mute(self, mode: str) -> bool:
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            return elgato_dev.get_mode_mute(mode)
        return False

    def get_exclusive_mic_lock(self) -> bool:
        return bool(self.exclusive_mic_lock)

    def set_exclusive_mic_lock(self, enabled: bool):
        self.exclusive_mic_lock = bool(enabled)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["exclusive_mic_lock"] = self.exclusive_mic_lock
        config_manager.set("hardware_settings", hw, immediate=True)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_hardware_gain_lock"):
            elgato_dev.set_hardware_gain_lock(self.exclusive_mic_lock)
        if getattr(self, "pipewire_mgr", None) and hasattr(self.pipewire_mgr, "_enforce_exclusive_volume_guard"):
            self.pipewire_mgr._enforce_exclusive_volume_guard()
        self.notify_hardware_listeners({"exclusive_mic_lock": self.exclusive_mic_lock}, {"exclusive_mic_lock": self.exclusive_mic_lock})

    def get_exclusive_output_lock(self) -> bool:
        return bool(self.exclusive_output_lock)

    def set_exclusive_output_lock(self, enabled: bool):
        self.exclusive_output_lock = bool(enabled)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["exclusive_output_lock"] = self.exclusive_output_lock
        config_manager.set("hardware_settings", hw, immediate=True)
        if getattr(self, "pipewire_mgr", None) and hasattr(self.pipewire_mgr, "_enforce_exclusive_volume_guard"):
            self.pipewire_mgr._enforce_exclusive_volume_guard()
        self.notify_hardware_listeners({"exclusive_output_lock": self.exclusive_output_lock}, {"exclusive_output_lock": self.exclusive_output_lock})

    def set_mode_mute(self, mode: str, muted: bool, transient: bool = False):
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            elgato_dev.set_mode_mute(mode, muted, transient=transient)

    def get_output_mute(self, sink_id_or_key: str = None, cached: bool = False) -> bool:
        cache_key = str(sink_id_or_key or "@DEFAULT_AUDIO_SINK@")
        now = time.monotonic()
        if cached:
            entry = self._output_mute_cache.get(cache_key)
            if entry is not None and (now - entry[1]) < 4.0:
                return entry[0]
            if cache_key not in self._output_mute_refreshing:
                self._output_mute_refreshing.add(cache_key)
                def _bg_refresh():
                    try:
                        self.get_output_mute(sink_id_or_key, cached=False)
                    finally:
                        self._output_mute_refreshing.discard(cache_key)
                threading.Thread(target=_bg_refresh, daemon=True).start()
            return entry[0] if entry is not None else False

        target_id = self._resolve_sink_node_id(sink_id_or_key)
        target_name = self._resolve_sink_target(sink_id_or_key)
        ok, out = self._run_wpctl(
            ["get-volume", target_id],
            pactl_fallback=["get-sink-mute", target_name] if target_name and target_name != "@DEFAULT_AUDIO_SINK@" else None,
        )
        if ok:
            muted = "[MUTED]" in out or "Mute: yes" in out
            self._output_mute_cache[cache_key] = (muted, time.monotonic())
            return muted
        return False

    def toggle_output_mute(self, sink_id_or_key: str = None, transient: bool = False) -> bool:
        target_id = self._resolve_sink_node_id(sink_id_or_key)
        target_name = self._resolve_sink_target(sink_id_or_key)
        is_elgato = self._is_target_elgato(sink_id_or_key)
        ok, _ = self._run_wpctl(
            ["set-mute", target_id, "toggle"],
            pactl_fallback=["set-sink-mute", target_name, "toggle"] if target_name and target_name != "@DEFAULT_AUDIO_SINK@" else None,
        )
        if ok:
            is_muted = self.get_output_mute(sink_id_or_key, cached=False)
            if is_elgato:
                self.set_mode_mute("hp", is_muted, transient=transient)
            return is_muted
        return False

    def _get_elgato_output_mix_id(self) -> str:
        """Finds the mix bus mapped to the physical Elgato headphone DAC or configured assigned mix."""
        assigned = self.get_device_assigned_mix("Wave XLR") or self.get_device_assigned_mix(self.device_name)
        if assigned:
            return assigned
        if getattr(self, "pipewire_mgr", None):
            for m in self.pipewire_mgr.mixes:
                t_dev = m.get("target_device", "")
                if "elgato" in t_dev.lower() or "wave" in t_dev.lower():
                    return m["id"]
            for m in self.pipewire_mgr.mixes:
                if m.get("type") == "sink" or m["id"] in ("personal_mix", "personal", "beta"):
                    return m["id"]
        return "personal_mix"

    def _resolve_sink_target(self, sink_id_or_key: str = None) -> str:
        if not sink_id_or_key:
            return "@DEFAULT_AUDIO_SINK@"
        s_key = str(sink_id_or_key)
        
        # 1. If an exact node name is passed, return it
        if s_key.startswith(("alsa_output.", "bluez_output.", "WaveController_")) and not s_key.startswith("bluez_output_internal."):
            return s_key

        # 2. Check in-memory discovered_devices cache for sink node name
        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            for s in dev.get("sinks", []):
                if s.get("name"):
                    return str(s["name"])

        # 3. Live re-detection for hotplugged devices
        self.detect_connected_hardware()
        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            for s in dev.get("sinks", []):
                if s.get("name"):
                    return str(s["name"])

        # 4. Fallback: Search pw-dump for node objects matching s_key or numeric ID
        from wavecontroller.engine.graph.stream_resolver import device_target_matches
        clean_key = (
            s_key.replace("alsa_card.", "")
            .replace("alsa_output.", "")
            .replace("bluez_card.", "")
            .replace("bluez_output.", "")
            .replace("usb-", "")
            .lower()
            .split("-00")[0]
        )
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") in _PUBLIC_AUDIO_SINK_CLASSES:
                        n_name = props.get("node.name", "")
                        if n_name.startswith("bluez_output_internal."):
                            continue
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key == obj_id or (clean_key and (
                            device_target_matches(s_key, n_name)
                            or device_target_matches(s_key, d_name)
                            or clean_key in n_name.lower()
                            or clean_key in d_name.lower()
                            or clean_key in d_desc.lower()
                            or clean_key in n_desc.lower()
                        )):
                            return n_name
        except Exception:
            pass

        return "@DEFAULT_AUDIO_SINK@"

    def _resolve_source_target(self, source_id_or_key: str = None) -> str:
        if not source_id_or_key:
            return "@DEFAULT_AUDIO_SOURCE@"
        s_key = str(source_id_or_key)
        if s_key.startswith(("alsa_input.", "bluez_input.", "WaveController_")) and not s_key.startswith("bluez_input_internal."):
            return s_key

        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            for src in dev.get("sources", []):
                if src.get("name"):
                    return str(src["name"])

        self.detect_connected_hardware()
        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            for src in dev.get("sources", []):
                if src.get("name"):
                    return str(src["name"])

        from wavecontroller.engine.graph.stream_resolver import device_target_matches
        clean_key = (
            s_key.replace("alsa_card.", "")
            .replace("alsa_input.", "")
            .replace("bluez_card.", "")
            .replace("bluez_input.", "")
            .replace("usb-", "")
            .lower()
            .split("-00")[0]
        )
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") in _PUBLIC_AUDIO_SOURCE_CLASSES:
                        n_name = props.get("node.name", "")
                        if n_name.startswith("bluez_input_internal."):
                            continue
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key == obj_id or (clean_key and (
                            device_target_matches(s_key, n_name)
                            or device_target_matches(s_key, d_name)
                            or clean_key in n_name.lower()
                            or clean_key in d_name.lower()
                            or clean_key in d_desc.lower()
                            or clean_key in n_desc.lower()
                        )):
                            return n_name
        except Exception:
            pass

        return "@DEFAULT_AUDIO_SOURCE@"

    def _resolve_sink_node_id(self, sink_id_or_key: str = None) -> str:
        """Resolves a device_key, node.name, or numeric ID to a numeric PipeWire sink ID for wpctl."""
        if not sink_id_or_key:
            return "@DEFAULT_AUDIO_SINK@"
        s_key = str(sink_id_or_key).strip()
        if s_key.isdigit() or s_key.startswith("@DEFAULT_"):
            return s_key

        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            pid = dev.get("primary_sink_id")
            if pid is not None:
                return str(pid)
            for s in dev.get("sinks", []):
                if s.get("id") is not None:
                    return str(s["id"])

        for dev in self.discovered_devices.values():
            for s in dev.get("sinks", []):
                if s.get("name") == s_key and s.get("id") is not None:
                    return str(s["id"])

        self.detect_connected_hardware()
        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            pid = dev.get("primary_sink_id")
            if pid is not None:
                return str(pid)
            for s in dev.get("sinks", []):
                if s.get("id") is not None:
                    return str(s["id"])

        from wavecontroller.engine.graph.stream_resolver import device_target_matches
        clean_key = (
            s_key.replace("alsa_card.", "")
            .replace("alsa_output.", "")
            .replace("bluez_card.", "")
            .replace("bluez_output.", "")
            .replace("usb-", "")
            .lower()
            .split("-00")[0]
        )
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") in _PUBLIC_AUDIO_SINK_CLASSES:
                        n_name = props.get("node.name", "")
                        if n_name.startswith("bluez_output_internal."):
                            continue
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key in (obj_id, n_name) or (clean_key and (
                            device_target_matches(s_key, n_name)
                            or device_target_matches(s_key, d_name)
                            or clean_key in n_name.lower()
                            or clean_key in d_name.lower()
                            or clean_key in d_desc.lower()
                            or clean_key in n_desc.lower()
                        )):
                            return obj_id
        except Exception:
            pass
        return "@DEFAULT_AUDIO_SINK@"

    def _resolve_source_node_id(self, source_id_or_key: str = None) -> str:
        """Resolves a device_key, node.name, or numeric ID to a numeric PipeWire source ID for wpctl."""
        if not source_id_or_key:
            return "@DEFAULT_AUDIO_SOURCE@"
        s_key = str(source_id_or_key).strip()
        if s_key.isdigit() or s_key.startswith("@DEFAULT_"):
            return s_key

        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            pid = dev.get("primary_source_id")
            if pid is not None:
                return str(pid)
            for src in dev.get("sources", []):
                if src.get("id") is not None:
                    return str(src["id"])

        for dev in self.discovered_devices.values():
            for src in dev.get("sources", []):
                if src.get("name") == s_key and src.get("id") is not None:
                    return str(src["id"])

        self.detect_connected_hardware()
        if s_key in self.discovered_devices:
            dev = self.discovered_devices[s_key]
            pid = dev.get("primary_source_id")
            if pid is not None:
                return str(pid)
            for src in dev.get("sources", []):
                if src.get("id") is not None:
                    return str(src["id"])

        from wavecontroller.engine.graph.stream_resolver import device_target_matches
        clean_key = (
            s_key.replace("alsa_card.", "")
            .replace("alsa_input.", "")
            .replace("bluez_card.", "")
            .replace("bluez_input.", "")
            .replace("usb-", "")
            .lower()
            .split("-00")[0]
        )
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") in _PUBLIC_AUDIO_SOURCE_CLASSES:
                        n_name = props.get("node.name", "")
                        if n_name.startswith("bluez_input_internal."):
                            continue
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key in (obj_id, n_name) or (clean_key and (
                            device_target_matches(s_key, n_name)
                            or device_target_matches(s_key, d_name)
                            or clean_key in n_name.lower()
                            or clean_key in d_name.lower()
                            or clean_key in d_desc.lower()
                            or clean_key in n_desc.lower()
                        )):
                            return obj_id
        except Exception:
            pass
        return "@DEFAULT_AUDIO_SOURCE@"

    def _is_target_elgato(self, key_or_id: str = None) -> bool:
        elgato_dev = elgato_manager.active_connected_device
        has_elgato = bool(elgato_dev and elgato_dev.is_connected())
        if not key_or_id:
            return has_elgato or self.is_elgato or self.device_type == "elgato"
        k = str(key_or_id)
        if k in self.discovered_devices:
            return self.discovered_devices[k].get("is_elgato", False)
        k_low = k.lower()
        return is_elgato_audio_hint(k) or k_low.startswith("elgato_wave") or (k == self.device_name and self.device_type == "elgato")

    def get_device_capabilities(self, key_or_name: str = None) -> dict:
        """
        Canonical single-source-of-truth hardware capability resolver for ANY device.
        Returns strictly all-False `NON_ELGATO_CAPABILITIES` for generic USB, Bluetooth,
        PCI, Corsair Voxara, and UAC-only Wave Go devices — never bleeding a connected
        Elgato device's capabilities onto another device.
        """
        if key_or_name is not None:
            k_str = str(key_or_name).strip()
            if not k_str or k_str.lower() == "none":
                return dict(NON_ELGATO_CAPABILITIES)

            # Resolve "default" to the actual configured primary/default output device
            if k_str.lower() == "default":
                resolved = (
                    str(config_manager.get("default_output_device", "") or "").strip()
                    or str(config_manager.get("primary_device_key", "") or "").strip()
                    or str(getattr(self, "device_name", "") or "").strip()
                )
                if not resolved or resolved.lower() in ("default", "none"):
                    return dict(NON_ELGATO_CAPABILITIES)
                k_str = resolved

            # Inspect discovered / inactive PipeWire metadata by device_key or endpoint name
            discovered = getattr(self, "discovered_devices", None) or {}
            inactive = getattr(self, "inactive_devices", None) or {}
            dev = discovered.get(k_str) or inactive.get(k_str)
            if dev is None:
                k_low = k_str.lower()
                for dk, info in list(discovered.items()) + list(inactive.items()):
                    disp_low = (
                        str(self.get_device_display_name(dk)).lower()
                        if hasattr(self, "get_device_display_name")
                        else ""
                    )
                    if str(dk).lower() == k_low or str(info.get("name", "")).lower() == k_low or (disp_low and disp_low == k_low):
                        dev = info
                        break
                    for ep in (info.get("sinks") or []) + (info.get("sources") or []):
                        if str(ep.get("name", "")).lower() == k_low:
                            dev = info
                            break
                    if dev is not None:
                        break

            if dev is not None:
                meta_hint = f"{k_str} {dev.get('device_key', '')} {dev.get('name', '')} {dev.get('card_name', '')}"
                norm = re.sub(r"[^a-z0-9]+", " ", meta_hint.lower()).strip()
                if "wave go" in norm or "wavego" in norm or "voxara" in norm:
                    return dict(NON_ELGATO_CAPABILITIES)
                prof = identify_elgato_profile(meta_hint)
                if prof is not None:
                    return dict(prof.capabilities)
                if not dev.get("is_elgato", False):
                    return dict(NON_ELGATO_CAPABILITIES)

            norm_k = re.sub(r"[^a-z0-9]+", " ", k_str.lower()).strip()
            if "wave go" in norm_k or "wavego" in norm_k or "voxara" in norm_k:
                return dict(NON_ELGATO_CAPABILITIES)
            prof = identify_elgato_profile(k_str)
            if prof is not None:
                return dict(prof.capabilities)
            return dict(NON_ELGATO_CAPABILITIES)

        elgato_dev = elgato_manager.active_connected_device or elgato_manager.get_device()
        if elgato_dev and elgato_dev.is_connected():
            return dict(elgato_dev.profile.capabilities)

        prof = identify_elgato_profile(getattr(self, "device_name", ""))
        if prof is not None:
            return dict(prof.capabilities)
        return dict(NON_ELGATO_CAPABILITIES)

    def get_elgato_capabilities(self, key_or_name: str = None) -> dict:
        """Returns hardware capability metadata for the specified or active Elgato Wave model."""
        return self.get_device_capabilities(key_or_name)

    def get_max_gain_db(self, key_or_name: str = None) -> int:
        """Returns maximum preamp gain in dB for the active Elgato model (30, 40, 75, or 80 dB)."""
        caps = self.get_device_capabilities(key_or_name)
        max_db = float(caps.get("gain_max_db", 0.0))
        return int(round(max_db)) if max_db > 0.0 else 75

    def _schedule_elgato_write(self, kind: str, writer_fn):
        """
        Coalesces rapid UI/IPC hardware writes (`gain`, `hp`, `mix`) onto a single
        background worker thread so GTK and the IPC socket never stall on synchronous USB I/O.
        """
        if not hasattr(self, "_elgato_write_lock") or self._elgato_write_lock is None:
            self._elgato_write_lock = threading.Lock()
        if not hasattr(self, "_pending_elgato_writes") or self._pending_elgato_writes is None:
            self._pending_elgato_writes = {}
        with self._elgato_write_lock:
            self._pending_elgato_writes[kind] = writer_fn
            if getattr(self, "_elgato_writer_active", False):
                return
            self._elgato_writer_active = True

        def _worker():
            while True:
                with self._elgato_write_lock:
                    if not self._pending_elgato_writes:
                        self._elgato_writer_active = False
                        return
                    k, fn = next(iter(self._pending_elgato_writes.items()))
                    self._pending_elgato_writes.pop(k, None)
                try:
                    fn()
                except Exception as e:
                    log.warning(f"Async Elgato '{k}' write failed: {e}")

        threading.Thread(target=_worker, daemon=True, name="ElgatoAsyncWriter").start()

    def _schedule_elgato_gain_write(self, elgato_dev, gain_db: int, transient: bool = False, input_idx: int = 0):
        val = int(gain_db)
        is_trans = bool(transient)
        idx = max(0, int(input_idx or 0))
        if idx == 0:
            self._schedule_elgato_write(
                "gain",
                lambda d=elgato_dev, v=val, tr=is_trans: d.set_gain_db(v, transient=tr),
            )
        else:
            self._schedule_elgato_write(
                f"gain_{idx}",
                lambda d=elgato_dev, v=val, tr=is_trans, ch=idx: d.set_gain_db(v, transient=tr, input_idx=ch),
            )

    @staticmethod
    def resolve_elgato_input_index(hint: str = "", subtitle: str = "", assigned_apps: list = None):
        """
        Resolves the 0-based XLR preamp input index (`0` = Input 1, `1` = Input 2) for a channel or
        endpoint hint, or `None` for non-XLR buses (`Line In` / `Aux In`) that lack 48V & XLR preamps.
        """
        parts = [str(subtitle or ""), str(hint or "")]
        if assigned_apps:
            parts.extend(str(a or "") for a in assigned_apps)
        for raw in parts:
            low = raw.lower()
            if any(tok in low for tok in ("line_in", "line in", "line input", "aux_in", "aux in", "aux input")):
                return None
        for raw in parts:
            low = raw.lower()
            m = re.search(r"(?:microphone|mic|input|xlr(?:\s+input)?)[\s_:-]*(\d+)", low)
            if m:
                num = int(m.group(1))
                if num >= 1:
                    return num - 1
        return 0

    def _ensure_input_channel_state(self, input_idx: int = 0) -> dict:
        idx = max(0, int(input_idx or 0))
        if not hasattr(self, "_input_channel_states") or self._input_channel_states is None:
            self._input_channel_states = {}
        if idx not in self._input_channel_states:
            default_exp = {"threshold_db": -44, "ratio": 2.0, "attack_ms": 10, "release_ms": 200, "range_db": 24}
            default_cmp = {"threshold_db": -12, "ratio": 4, "attack_ms": 10, "release_ms": 100, "makeup_db": 6}
            if idx == 0:
                self._input_channel_states[0] = {
                    "gain_db": int(round(getattr(self, "hardware_gain_db", 45))),
                    "phantom_power": bool(getattr(self, "phantom_power_48v", False)),
                    "clipguard": bool(getattr(self, "clipguard_enabled", True)),
                    "low_cut": str(getattr(self, "low_cut_filter", "80Hz")),
                    "mute": bool(getattr(self, "hardware_mute", False)),
                    "expander": bool(getattr(self, "expander_enabled", False)),
                    "voice_tune": bool(getattr(self, "voice_tune_enabled", False)),
                    "voice_tune_strength": int(getattr(self, "voice_tune_strength", 35)),
                    "compressor": bool(getattr(self, "compressor_enabled", False)),
                    "hw_eq_enabled": bool(getattr(self, "hw_eq_enabled", False)),
                    "hw_eq_bands": [dict(b) for b in getattr(self, "hw_eq_bands", [])],
                    "hw_expander_params": dict(getattr(self, "hw_expander_params", default_exp) or default_exp),
                    "hw_compressor_params": dict(getattr(self, "hw_compressor_params", default_cmp) or default_cmp),
                }
            else:
                self._input_channel_states[idx] = {
                    "gain_db": 44,
                    "phantom_power": False,
                    "clipguard": True,
                    "low_cut": "80Hz",
                    "mute": False,
                    "expander": False,
                    "voice_tune": False,
                    "voice_tune_strength": 35,
                    "compressor": False,
                    "hw_eq_enabled": False,
                    "hw_eq_bands": [dict(b) for b in getattr(self, "hw_eq_bands", [])],
                    "hw_expander_params": dict(default_exp),
                    "hw_compressor_params": dict(default_cmp),
                }
        elif idx == 0:
            # Keep slot 0 canonical mirrors up to date if mutated directly
            st0 = self._input_channel_states[0]
            st0["gain_db"] = int(round(getattr(self, "hardware_gain_db", st0["gain_db"])))
            st0["phantom_power"] = bool(getattr(self, "phantom_power_48v", st0["phantom_power"]))
            st0["clipguard"] = bool(getattr(self, "clipguard_enabled", st0["clipguard"]))
            st0["low_cut"] = str(getattr(self, "low_cut_filter", st0["low_cut"]))
            st0["mute"] = bool(getattr(self, "hardware_mute", st0["mute"]))
            st0["expander"] = bool(getattr(self, "expander_enabled", st0["expander"]))
            st0["voice_tune"] = bool(getattr(self, "voice_tune_enabled", st0["voice_tune"]))
            st0["voice_tune_strength"] = int(getattr(self, "voice_tune_strength", st0["voice_tune_strength"]))
            st0["compressor"] = bool(getattr(self, "compressor_enabled", st0["compressor"]))
            st0["hw_eq_enabled"] = bool(getattr(self, "hw_eq_enabled", st0["hw_eq_enabled"]))
            if hasattr(self, "hw_expander_params") and isinstance(self.hw_expander_params, dict):
                st0["hw_expander_params"] = dict(self.hw_expander_params)
            if hasattr(self, "hw_compressor_params") and isinstance(self.hw_compressor_params, dict):
                st0["hw_compressor_params"] = dict(self.hw_compressor_params)
        return self._input_channel_states[idx]

    def get_input_channel_state(self, input_idx: int = 0) -> dict:
        return dict(self._ensure_input_channel_state(input_idx))

    def get_all_input_channel_states(self) -> list:
        try:
            num = max(1, int(self.get_elgato_capabilities().get("input_channels", 1)))
        except Exception:
            num = 1
        if hasattr(self, "_input_channel_states") and self._input_channel_states:
            num = max(num, max(self._input_channel_states.keys()) + 1)
        return [dict(self._ensure_input_channel_state(i)) for i in range(num)]

    def get_phantom_power(self, input_idx: int = 0) -> bool:
        return bool(self._ensure_input_channel_state(input_idx).get("phantom_power", False))

    def get_gain_db(self, input_idx: int = 0) -> int:
        return int(round(float(self._ensure_input_channel_state(input_idx).get("gain_db", 45))))

    def _broadcast_input_change(self, input_idx: int, field: str, value, extra: dict = None):
        idx = max(0, int(input_idx or 0))
        channels_snap = self.get_all_input_channel_states()
        payload = {"input_channels": channels_snap, "_input_idx": idx}
        if idx == 0:
            payload[field] = value
        if extra:
            payload.update(extra)
        self.notify_hardware_listeners(payload, payload)

    # Input Gain & Hardware DSP Controls
    def set_gain(self, gain_db: int, source_id_or_key: str = None, transient: bool = False, input_idx: int = 0):
        is_elgato = self._is_target_elgato(source_id_or_key)

        if is_elgato and input_idx is not None:
            elgato_dev = elgato_manager.get_device()
            idx = max(0, int(input_idx or 0))
            max_gain = self.get_max_gain_db(source_id_or_key)
            clamped = max(0, min(max_gain, int(round(float(gain_db)))))
            st = self._ensure_input_channel_state(idx)
            st["gain_db"] = clamped
            now_t = time.time()
            if not hasattr(self, "_last_gain_set_times") or self._last_gain_set_times is None:
                self._last_gain_set_times = {}
            self._last_gain_set_times[idx] = now_t
            if idx == 0:
                self.hardware_gain_db = clamped
                self._last_gain_set_time = now_t
                hw = dict(config_manager.get("hardware_settings", {}))
                hw["gain_db"] = self.hardware_gain_db
                config_manager.set("hardware_settings", hw, immediate=False)

            if elgato_dev:
                self._schedule_elgato_gain_write(elgato_dev, clamped, transient=transient, input_idx=idx)
            self._broadcast_input_change(idx, "gain_db", clamped, extra={"_source": "ui"})
        else:
            clamped_pct = max(0, min(150, int(round(float(gain_db)))))
            vol_pct = clamped_pct / 100.0

            def _apply_pw_in(sk=source_id_or_key, vp=vol_pct, cp=clamped_pct):
                target_id = self._resolve_source_node_id(sk)
                ok, _ = self._run_wpctl(["set-volume", target_id, f"{vp:.2f}"])
                if not ok:
                    target_name = self._resolve_source_target(sk)
                    if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@":
                        self._run_wpctl(
                            ["set-volume", target_id, f"{vp:.2f}"],
                            pactl_fallback=["set-source-volume", target_name, f"{cp}%"],
                        )

            if hasattr(self, "_schedule_elgato_write"):
                self._schedule_elgato_write(f"pw_in_{source_id_or_key or 'default'}", _apply_pw_in)
            else:
                _apply_pw_in()

    def set_phantom_power(self, enabled: bool, input_idx: int = 0) -> bool:
        idx = max(0, int(input_idx or 0))
        val = bool(enabled)
        st = self._ensure_input_channel_state(idx)
        st["phantom_power"] = val
        if idx == 0:
            self.phantom_power_48v = val
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["phantom_power"] = self.phantom_power_48v
            config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            if idx == 0:
                elgato_dev.set_phantom_power(val)
            else:
                elgato_dev.set_phantom_power(val, input_idx=idx)
        self._broadcast_input_change(idx, "phantom_power", val)
        return val

    def toggle_phantom_power(self, input_idx: int = 0) -> bool:
        return self.set_phantom_power(not self.get_phantom_power(input_idx), input_idx=input_idx)

    def set_low_cut(self, mode: str, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        st = self._ensure_input_channel_state(idx)
        st["low_cut"] = str(mode)
        if idx == 0:
            self.low_cut_filter = mode
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["low_cut"] = mode
            config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            if idx == 0:
                elgato_dev.set_low_cut(mode)
            else:
                elgato_dev.set_low_cut(mode, input_idx=idx)
        self._broadcast_input_change(idx, "low_cut", str(mode))

    def set_clipguard(self, enabled: bool, input_idx: int = 0) -> bool:
        idx = max(0, int(input_idx or 0))
        val = bool(enabled)
        st = self._ensure_input_channel_state(idx)
        st["clipguard"] = val
        if idx == 0:
            self.clipguard_enabled = val
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["clipguard"] = self.clipguard_enabled
            config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            if idx == 0:
                elgato_dev.set_clipguard(val)
            else:
                elgato_dev.set_clipguard(val, input_idx=idx)
        self._broadcast_input_change(idx, "clipguard", val)
        return val

    def toggle_clipguard(self, input_idx: int = 0) -> bool:
        curr = bool(self._ensure_input_channel_state(input_idx).get("clipguard", True))
        return self.set_clipguard(not curr, input_idx=input_idx)

    def toggle_low_impedance(self) -> bool:
        self.low_impedance_mode = not self.low_impedance_mode
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["low_impedance"] = self.low_impedance_mode
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            elgato_dev.set_low_impedance(self.low_impedance_mode)
        self.notify_hardware_listeners({"low_impedance": self.low_impedance_mode}, {"low_impedance": self.low_impedance_mode})
        return self.low_impedance_mode

    # --- Wave FX Onboard DSP Controls (MK.2 / XLR Dock MK.2 / Wave XLR Pro) ---
    def set_expander(self, enabled: bool, input_idx: int = 0) -> bool:
        idx = max(0, int(input_idx or 0))
        val = bool(enabled)
        self._ensure_input_channel_state(idx)["expander"] = val
        if idx == 0:
            self.expander_enabled = val
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["expander"] = self.expander_enabled
            config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_expander"):
            elgato_dev.set_expander(val, input_idx=idx)
        self._broadcast_input_change(idx, "expander", val)
        return val

    def set_voice_tune(self, enabled: bool, input_idx: int = 0) -> bool:
        idx = max(0, int(input_idx or 0))
        val = bool(enabled)
        self._ensure_input_channel_state(idx)["voice_tune"] = val
        if idx == 0:
            self.voice_tune_enabled = val
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["voice_tune"] = self.voice_tune_enabled
            config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_voice_tune"):
            elgato_dev.set_voice_tune(val, input_idx=idx)
        self._broadcast_input_change(idx, "voice_tune", val)
        return val

    def set_voice_tune_strength(self, strength: int, input_idx: int = 0) -> int:
        idx = max(0, int(input_idx or 0))
        val = max(0, min(100, int(round(float(strength)))))
        self._ensure_input_channel_state(idx)["voice_tune_strength"] = val
        if idx == 0:
            self.voice_tune_strength = val
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["voice_tune_strength"] = self.voice_tune_strength
            config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_voice_tune_strength"):
            elgato_dev.set_voice_tune_strength(val, input_idx=idx)
        self._broadcast_input_change(idx, "voice_tune_strength", val)
        return val

    def set_compressor(self, enabled: bool, input_idx: int = 0) -> bool:
        idx = max(0, int(input_idx or 0))
        val = bool(enabled)
        self._ensure_input_channel_state(idx)["compressor"] = val
        if idx == 0:
            self.compressor_enabled = val
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["compressor"] = self.compressor_enabled
            config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_compressor"):
            elgato_dev.set_compressor(val, input_idx=idx)
        self._broadcast_input_change(idx, "compressor", val)
        return val

    def set_hw_eq(self, enabled: bool = None, bands: list = None, input_idx: int = 0):
        idx = max(0, int(input_idx or 0))
        st = self._ensure_input_channel_state(idx)
        if enabled is not None:
            st["hw_eq_enabled"] = bool(enabled)
        if bands is not None:
            st["hw_eq_bands"] = [dict(b) for b in bands[:4]]
        if idx == 0:
            if enabled is not None:
                self.hw_eq_enabled = bool(enabled)
            if bands is not None:
                self.hw_eq_bands = [dict(b) for b in bands[:4]]
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["hw_eq_enabled"] = self.hw_eq_enabled
            hw["hw_eq_bands"] = self.hw_eq_bands
            config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_eq"):
            elgato_dev.set_eq(enabled=enabled, bands=bands, input_idx=idx)
        self._broadcast_input_change(
            idx,
            "hw_eq_enabled",
            bool(st["hw_eq_enabled"]),
            extra={"hw_eq_bands": st["hw_eq_bands"]} if idx == 0 else None,
        )

    def set_hw_expander_params(self, params: dict, input_idx: int = 0):
        if not params:
            return
        idx = max(0, int(input_idx or 0))
        st = self._ensure_input_channel_state(idx)
        exp_p = dict(st.get("hw_expander_params") or {})
        exp_p.update(params)
        st["hw_expander_params"] = exp_p
        if idx == 0:
            self.hw_expander_params.update(params)
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["hw_expander_params"] = dict(self.hw_expander_params)
            config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_expander_params"):
            elgato_dev.set_expander_params(params, input_idx=idx)
        self._broadcast_input_change(idx, "hw_expander_params", dict(exp_p))

    def set_hw_compressor_params(self, params: dict, input_idx: int = 0):
        if not params:
            return
        idx = max(0, int(input_idx or 0))
        st = self._ensure_input_channel_state(idx)
        cmp_p = dict(st.get("hw_compressor_params") or {})
        cmp_p.update(params)
        st["hw_compressor_params"] = cmp_p
        if idx == 0:
            self.hw_compressor_params.update(params)
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["hw_compressor_params"] = dict(self.hw_compressor_params)
            config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_compressor_params"):
            elgato_dev.set_compressor_params(params, input_idx=idx)
        self._broadcast_input_change(idx, "hw_compressor_params", dict(cmp_p))

    def get_active_wave_fx_names(self, input_idx: int = 0) -> list:
        """Returns list of currently active onboard Hardware Wave FX processor names for the given input."""
        caps = self.get_elgato_capabilities()
        if not caps.get("has_wave_fx_dsp", False):
            return []
        st = self._ensure_input_channel_state(input_idx)
        active = []
        if str(st.get("low_cut", "Off")).strip().lower() not in ("off", "0", "false", ""):
            active.append("Low-Cut")
        if st.get("expander"):
            active.append("Expander")
        if st.get("voice_tune"):
            active.append("Voice Tune")
        if st.get("compressor"):
            active.append("Compressor")
        if st.get("hw_eq_enabled"):
            active.append("4-Band EQ")
        return active

    def get_input_mute(self, source_id_or_key: str = None, cached: bool = False) -> bool:
        """Returns live or cached PipeWire mute state for a specific input device."""
        if self._is_target_elgato(source_id_or_key):
            elgato_dev = elgato_manager.get_device()
            if elgato_dev and elgato_dev.is_connected():
                return bool(elgato_dev.get_mode_mute("gain"))
        cache_key = str(source_id_or_key or "@DEFAULT_AUDIO_SOURCE@")
        now = time.monotonic()
        if cached:
            entry = self._input_mute_cache.get(cache_key)
            if entry is not None and (now - entry[1]) < 4.0:
                return entry[0]
            if cache_key not in self._input_mute_refreshing:
                self._input_mute_refreshing.add(cache_key)

                def _bg_refresh():
                    try:
                        self.get_input_mute(source_id_or_key, cached=False)
                    finally:
                        self._input_mute_refreshing.discard(cache_key)

                threading.Thread(target=_bg_refresh, daemon=True).start()
            return entry[0] if entry is not None else False

        target_id = self._resolve_source_node_id(source_id_or_key)
        target_name = self._resolve_source_target(source_id_or_key)
        ok, out = self._run_wpctl(
            ["get-volume", target_id],
            pactl_fallback=["get-source-mute", target_name] if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@" else None,
        )
        if ok:
            muted = "[MUTED]" in out or "Mute: yes" in out
            self._input_mute_cache[cache_key] = (muted, time.monotonic())
            return muted
        return False

    def toggle_input_mute(self, source_id_or_key: str = None, transient: bool = False) -> bool:
        """Toggles input mute independently per device without cross-contaminating Elgato hardware_mute."""
        is_elgato = self._is_target_elgato(source_id_or_key)
        target_id = self._resolve_source_node_id(source_id_or_key)
        target_name = self._resolve_source_target(source_id_or_key)
        if is_elgato:
            self.hardware_mute = not self.hardware_mute
            self._run_wpctl(
                ["set-mute", target_id, "1" if self.hardware_mute else "0"],
                pactl_fallback=["set-source-mute", target_name, "1" if self.hardware_mute else "0"] if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@" else None,
            )
            self.set_mode_mute("gain", self.hardware_mute, transient=transient)
            cache_key = str(source_id_or_key or "@DEFAULT_AUDIO_SOURCE@")
            self._input_mute_cache[cache_key] = (self.hardware_mute, time.monotonic())
            return self.hardware_mute

        ok, _ = self._run_wpctl(
            ["set-mute", target_id, "toggle"],
            pactl_fallback=["set-source-mute", target_name, "toggle"] if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@" else None,
        )
        if ok:
            return self.get_input_mute(source_id_or_key, cached=False)
        return self.get_input_mute(source_id_or_key, cached=True)

    def toggle_mute(self, source_id_or_key: str = None, transient: bool = False) -> bool:
        return self.toggle_input_mute(source_id_or_key=source_id_or_key, transient=transient)

    def get_elgato_device_info(self, use_cached: bool = False) -> dict:
        if use_cached:
            dev = elgato_manager.active_connected_device
            if not dev:
                return {}
            snap = getattr(elgato_manager, "last_state", None)
            if isinstance(snap, dict) and snap.get("connected"):
                return dict(snap)
            dev_snap = getattr(dev, "_last_state", None)
            if isinstance(dev_snap, dict) and dev_snap:
                out = dict(dev_snap)
                out.setdefault("connected", True)
                return out
            return dev.get_all_state()
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            return elgato_dev.get_all_state()
        return {}

    def get_device_diagnostics(self, device_key: str) -> dict:
        """
        Gathers live, dynamic hardware diagnostics and architecture specifications
        for the specified audio device (Elgato Wave hardware, generic USB UAC, or PCI/onboard audio).
        """
        k = str(device_key)
        dev = self.discovered_devices.get(k)
        if not dev:
            self.detect_connected_hardware()
            dev = self.discovered_devices.get(k, {})

        is_el = dev.get("is_elgato", False) or any(w in str(dev.get("name", "")).lower() for w in ("elgato", "wave xlr", "wave_xlr", "wave:3", "wave:1", "wave neo")) or "0fd9" in k.lower()
        dev_name = self.get_device_display_name(k)

        # 1. Elgato Wave Hardware
        if is_el:
            elgato_dev = elgato_manager.get_device()
            hw_info = elgato_dev.get_all_state() if elgato_dev else {}
            caps = hw_info.get("capabilities") or self.get_elgato_capabilities(k)
            fw_ver = hw_info.get("fw_version") or ""
            serial = hw_info.get("serial") or ""
            bus_path = dev.get("bus_path") or ""

            # Enrich serial / bus_path from PipeWire Device metadata when USB transport is offline
            if not serial or not bus_path:
                try:
                    for o in safe_pw_dump():
                        if o.get("type") == "PipeWire:Interface:Device":
                            props = o.get("info", {}).get("props", {})
                            b_id = props.get("device.bus-id") or props.get("device.name") or ""
                            d_name_prop = props.get("device.name") or ""
                            if k in (b_id, d_name_prop) or b_id in k or d_name_prop in k:
                                if not serial:
                                    raw_ser = str(props.get("device.serial", "") or "")
                                    # Extract hardware serial token after last '_' if PipeWire prepends product name
                                    serial = raw_ser.rsplit("_", 1)[-1] if "_" in raw_ser else raw_ser
                                if not bus_path:
                                    bus_path = str(props.get("device.bus-path", "") or "")
                                break
                except Exception:
                    pass

            dial_mode = format_elgato_dial_mode(hw_info.get("dial_mode", "gain"))
            vid_pid = f"{caps.get('vid', '0x0FD9')}:{caps.get('pid', '0x007D')} (Elgato Systems GmbH)"
            fw_display = f"v{fw_ver} (USB DFU 1.10)" if fw_ver and fw_ver != "Unknown" else "USB DFU 1.10 (Pending USB Sync)"

            return {
                "category": "elgato",
                "model_name": caps.get("display_name", dev_name),
                "capabilities": caps,
                "architecture": "Elgato Vendor Hardware Protocol (USB DFU 1.10)",
                "firmware_version": fw_display,
                "serial": serial or "Unavailable",
                "vendor_info": vid_pid,
                "dial_mode": dial_mode,
                "bus_path": bus_path or "USB 3.0 / 2.0 Host Port",
                "can_check_updates": True
            }

        # 2. Extract hardware properties from pw-dump device object
        if not dev:
            dev = (getattr(self, "inactive_devices", None) or {}).get(k, {})
        vendor_id = ""
        vendor_name = ""
        product_id = ""
        product_name = ""
        serial_str = ""
        bus_type = str(dev.get("bus", "") or "")
        bus_path = str(dev.get("bus_path", "") or "")
        device_api = str(dev.get("device_api", "") or "")
        alsa_card_name = ""
        alsa_driver = "snd_usb_audio" if bus_type == "usb" else "snd_hda_intel"

        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Device":
                    props = o.get("info", {}).get("props", {})
                    b_id = props.get("device.bus-id") or props.get("device.name") or ""
                    d_name_prop = props.get("device.name") or ""
                    if k in (b_id, d_name_prop) or (b_id and b_id in k) or (d_name_prop and d_name_prop in k):
                        vendor_id = str(props.get("device.vendor.id", "") or "")
                        vendor_name = str(props.get("device.vendor.name", "") or "")
                        product_id = str(props.get("device.product.id", "") or "")
                        product_name = str(props.get("device.product.name", "") or "")
                        serial_str = str(props.get("device.serial", "") or "")
                        bus_type = str(props.get("device.bus", bus_type) or "")
                        bus_path = str(props.get("device.bus-path", bus_path) or "")
                        device_api = str(props.get("device.api", device_api) or "")
                        alsa_card_name = str(props.get("api.alsa.card.longname") or props.get("api.alsa.card.name") or "")
                        alsa_driver = str(props.get("alsa.driver_name") or alsa_driver)
                        break
        except Exception:
            pass

        # 2B. Bluetooth Audio Device (BlueZ 5)
        if self.is_bluetooth_device(k) or bus_type.lower() == "bluetooth" or device_api.lower() == "bluez5":
            bt = self.get_bluetooth_status(k, cached_battery=True)
            mode = bt.get("mode", "other")
            mode_label = (
                "A2DP Stereo (High-Fidelity Playback)" if mode == "a2dp"
                else ("HFP / HSP Headset (Mic + Audio)" if mode == "hfp"
                      else ("Profile Off" if mode == "off" else "Bluetooth Audio"))
            )
            batt = bt.get("battery_pct")
            batt_str = f"{batt}%" if isinstance(batt, int) else "Unavailable"
            prof_desc = bt.get("profile_description") or mode_label
            return {
                "category": "bluetooth",
                "architecture": "Bluetooth Audio (PipeWire BlueZ 5)",
                "mac_address": bt.get("mac", "Unknown"),
                "active_profile": prof_desc,
                "codec": bt.get("codec") or "Standard",
                "mode": mode_label,
                "battery": batt_str,
                "driver_info": "BlueZ 5 / PipeWire SPA BlueZ5 Module",
                "bus_path": bt.get("bluez_path") or bus_path or "Bluetooth HCI",
                "can_check_updates": False,
            }

        # 2C. Virtual PipeWire Audio Device (Easy Effects, RNNoise, JamesDSP, filter-chain nodes)
        if dev.get("is_virtual") or bus_type.lower() == "virtual":
            src_list = dev.get("sources") or []
            snk_list = dev.get("sinks") or []
            node_obj = (src_list[0] if src_list else (snk_list[0] if snk_list else {}))
            media_cls = str(node_obj.get("media_class") or ("Audio/Source/Virtual" if dev.get("type") == "input" else "Audio/Sink"))
            return {
                "category": "virtual",
                "architecture": "Virtual PipeWire Audio Device",
                "node_name": str(node_obj.get("name") or k),
                "media_class": media_cls,
                "driver_info": "PipeWire Virtual Audio Node",
                "bus_path": str(node_obj.get("name") or k),
                "can_check_updates": False,
            }

        # 3. Generic USB Audio Device (Fifine, Blue Yeti, DACs, Headsets)
        if bus_type == "usb" or "usb" in k.lower():
            vend_display = f"{vendor_id} ({vendor_name})".strip() if (vendor_id or vendor_name) and vendor_name != "None" else "USB Audio Vendor"
            prod_display = f"{product_id} ({product_name})".strip() if (product_id or product_name) and product_name != "None" else dev_name
            clean_serial = serial_str if serial_str and serial_str != "None" else "Standard USB Audio Class (UAC)"
            
            return {
                "category": "generic_usb",
                "architecture": "USB Audio Class 1.0 / 2.0 (UAC)",
                "vendor_info": vend_display,
                "product_info": prod_display,
                "serial": clean_serial,
                "driver_info": f"Linux {alsa_driver} / PipeWire ALSA Module",
                "bus_path": bus_path or "USB Host Port",
                "can_check_updates": False
            }

        # 3B. GPU HDMI / DisplayPort Digital Audio
        hdmi_hint = " ".join([
            str(dev_name or ""),
            str(dev.get("description", "") or ""),
            str(alsa_card_name or ""),
            str(product_name or ""),
            str((dev.get("active_profile") or {}).get("name", "") or ""),
        ]).lower()
        if any(tok in hdmi_hint for tok in ("hdmi", "displayport", "ati hdmi", "navi ", "nvidia")):
            vend_display = f"{vendor_id} ({vendor_name})".strip() if (vendor_id or vendor_name) and vendor_name != "None" else "GPU Display Audio Controller"
            chipset_display = alsa_card_name or product_name or dev.get("description") or dev_name
            pci_bus = bus_path or k.replace("alsa_card.", "")
            return {
                "category": "hdmi_dp",
                "architecture": "HDMI / DisplayPort Digital Audio (GPU)",
                "chipset": chipset_display,
                "vendor_info": vend_display,
                "serial": "GPU Digital Display Audio Endpoint",
                "driver_info": f"Linux {alsa_driver} (ALSA HDMI / DisplayPort)",
                "bus_path": pci_bus,
                "can_check_updates": False,
            }

        # 4. PCI Express / Onboard Motherboard Sound Card
        vend_display = f"{vendor_id} ({vendor_name})".strip() if (vendor_id or vendor_name) and vendor_name != "None" else "Integrated Audio Controller"
        chipset_display = alsa_card_name or product_name or dev.get("description") or dev_name
        pci_bus = bus_path or k.replace("alsa_card.", "")

        return {
            "category": "pci_audio",
            "architecture": "PCI Express High Definition Audio (HDA)",
            "chipset": chipset_display,
            "vendor_info": vend_display,
            "serial": "Integrated Motherboard PCIe Audio Controller",
            "driver_info": f"Linux {alsa_driver} (ALSA Kernel Subsystem)",
            "bus_path": pci_bus,
            "can_check_updates": False
        }

    def is_mic_monitoring(self, device_key: str = None) -> bool:
        """Returns True if a live mic-test loopback is currently running for device_key (or any device if None)."""
        procs = getattr(self, "_loopback_procs", None) or {}
        if device_key is None:
            return any(p and p.poll() is None for p in procs.values())
        k = str(device_key or "__default__")
        p = procs.get(k)
        return bool(p and p.poll() is None)

    def stop_mic_monitoring(self, device_key: str = None):
        """Terminates active mic-test loopback(s) for device_key, or all if device_key is None."""
        procs = getattr(self, "_loopback_procs", None)
        if procs is None:
            procs = {}
            self._loopback_procs = procs
        keys = [str(device_key)] if device_key is not None else list(procs.keys())
        for k in keys:
            proc = procs.pop(k, None)
            if proc:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.3)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=0.1)
                    except Exception:
                        pass
        self._loopback_proc = next((p for p in procs.values() if p and p.poll() is None), None)

    def toggle_mic_monitoring(self, device_key: str = None) -> bool:
        """Toggles live microphone loopback to headphones independently per device."""
        key = str(device_key or "__default__")
        if not hasattr(self, "_loopback_procs") or self._loopback_procs is None:
            self._loopback_procs = {}

        if self.is_mic_monitoring(key):
            self.stop_mic_monitoring(key)
            return False

        try:
            src_node = self._resolve_source_target(device_key)
            sink_node = self._resolve_sink_target(device_key)
            if not sink_node or sink_node == "@DEFAULT_AUDIO_SINK@":
                # Input-only microphone: route monitoring to the user's configured default output device
                default_out = config_manager.get("default_output_device", "") or config_manager.get("primary_device_key", "")
                if default_out:
                    sink_node = self._resolve_sink_target(default_out)

            cap_props = 'media.class=Stream/Input/Audio application.id=org.PulseAudio.pavucontrol media.role=volume-control'
            if src_node and src_node != "@DEFAULT_AUDIO_SOURCE@":
                cap_props += f' target.object="{src_node}" node.dont-reconnect=true'

            play_props = 'media.class=Stream/Output/Audio'
            if sink_node and sink_node != "@DEFAULT_AUDIO_SINK@":
                play_props += f' target.object="{sink_node}" node.dont-reconnect=true'

            proc = subprocess.Popen(
                [
                    "pw-loopback",
                    "--latency=20ms",
                    f"--capture-props={{ {cap_props} }}",
                    f"--playback-props={{ {play_props} }}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )
            self._loopback_procs[key] = proc
            self._loopback_proc = proc
            return True
        except Exception as e:
            log.warning(f"[WaveController.Hardware] toggle_mic_monitoring failed for {device_key}: {e}")
            self.stop_mic_monitoring(key)
            return False

    def test_output_chime(self, sink_id_or_key: str = None):
        """Plays a clean test chime to verify headphones/speakers on the selected device."""
        threading.Thread(target=self._play_test_chime, args=(sink_id_or_key,), daemon=True).start()

    def _play_test_chime(self, sink_id_or_key: str = None):
        sound_files = [
            "/usr/share/sounds/freedesktop/stereo/complete.oga",
            "/usr/share/sounds/freedesktop/stereo/bell.oga",
            "/usr/share/sounds/freedesktop/stereo/audio-test-signal.oga",
            "/usr/share/sounds/gnome/default/alerts/swing.ogg"
        ]
        target_sound = None
        for sf in sound_files:
            if os.path.exists(sf):
                target_sound = sf
                break

        if not target_sound:
            return

        target_node = self._resolve_sink_target(sink_id_or_key)

        if target_node and target_node != "@DEFAULT_AUDIO_SINK@":
            try:
                res = subprocess.run(
                    ["pw-play", f"--target={target_node}", target_sound],
                    capture_output=True, text=True, timeout=10.0
                )
                if res.returncode == 0:
                    return
                log.debug(f"[WaveController.Hardware] pw-play --target={target_node} failed: {res.stderr.strip()}")
            except Exception as e:
                log.debug(f"[WaveController.Hardware] pw-play exception: {e}")

            try:
                res2 = subprocess.run(
                    ["paplay", f"--device={target_node}", target_sound],
                    capture_output=True, text=True, timeout=10.0
                )
                if res2.returncode == 0:
                    return
                log.warning(f"[WaveController.Hardware] paplay --device={target_node} failed: {res2.stderr.strip()}")
            except Exception as e:
                log.warning(f"[WaveController.Hardware] paplay exception: {e}")
            return

        try:
            subprocess.run(["pw-play", target_sound], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10.0)
        except Exception:
            pass
