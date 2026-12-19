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
    PROFILE_WAVE_XLR,
    PROFILE_WAVE_XLR_MK2,
    PROFILE_WAVE_XLR_PRO,
    PROFILE_WAVE_3,
    PROFILE_WAVE_1,
    PROFILE_XLR_DOCK,
    PROFILE_XLR_DOCK_MK2,
)
from wavecontroller.utils.logger import get_logger
from wavecontroller.utils.pipewire_utils import safe_pw_dump

log = get_logger("HardwareManager")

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
            "hp": "#2ECC71",
            "mix": "#FF9500",
            "mute": "#FF0000"
        }))
        self.led_colors["mute"] = "#FF0000"
        self.exclusive_mic_lock: bool = bool(config_manager.get("hardware_settings", {}).get("exclusive_mic_lock", True))
        self.exclusive_output_lock: bool = bool(config_manager.get("hardware_settings", {}).get("exclusive_output_lock", True))
        self.discovered_devices: dict[str, dict] = {} # {device_key: dev_info_dict}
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
        
        self.is_monitoring_mic = False
        self._loopback_proc = None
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
        self._elgato_write_lock = threading.Lock()
        self._pending_elgato_writes: dict = {}
        self._elgato_writer_active = False

    def _ensure_elgato_card_profile(self, card_id: int, objects: list = None):
        """Ensures the ALSA device profile is locked to an active native duplex profile (both playback and capture)."""
        if card_id in self._profile_enforced_cards:
            return
        try:
            data = objects if objects is not None else safe_pw_dump()
            card = next((obj for obj in data if obj.get("id") == card_id), None)
            if not card:
                return
            params = card.get("info", {}).get("params", {})
            active_list = params.get("Profile", [])
            active_name = active_list[0].get("name", "") if active_list else ""
            enum_profs = params.get("EnumProfile", [])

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
        if getattr(elgato_manager, "is_connected", False) or getattr(elgato_manager, "device", None) is not None:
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
        if self._startup_capture_recovery_done:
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
    def on_hardware_state_changed_callback(self):
        return None

    @on_hardware_state_changed_callback.setter
    def on_hardware_state_changed_callback(self, cb):
        if cb:
            self.add_hardware_listener(cb)

    @property
    def is_connected(self) -> bool:
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and elgato_dev.is_connected():
            return True
        info = self.get_elgato_device_info()
        if info and info.get("connected", False):
            return True
        prim_k = config_manager.get("primary_device_key")
        if prim_k and prim_k in self.discovered_devices:
            return bool(self.discovered_devices[prim_k].get("connected", True))
        return False

    @property
    def is_elgato(self) -> bool:
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and elgato_dev.is_connected():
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

        if "mute" in changed and "dial_mode" not in changed:
            self.hardware_mute = bool(changed["mute"])
            active_mode = curr.get("dial_mode", "gain")

            if active_mode == "gain":
                # Mode 1 (LED 1): Mute / Unmute Microphone ONLY
                target_id = self._resolve_source_node_id()
                try:
                    subprocess.Popen(["wpctl", "set-mute", target_id, "1" if self.hardware_mute else "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    pass
                if getattr(self, "pipewire_mgr", None):
                    for ch_key in ("elgato_wave_xlr", "mic", "microphone"):
                        self.pipewire_mgr.set_channel_master_mute(ch_key, self.hardware_mute)

            elif active_mode == "hp":
                # Mode 2 (LED 2): Mute / Unmute Headphone Output Mix ONLY
                target_id = self._resolve_sink_node_id()
                try:
                    subprocess.Popen(["wpctl", "set-mute", target_id, "1" if self.hardware_mute else "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    pass
                if getattr(self, "pipewire_mgr", None):
                    target_mix_id = self._get_elgato_output_mix_id()
                    self.pipewire_mgr.set_mix_master_mute(target_mix_id, self.hardware_mute)

            elif active_mode == "mix":
                # Mode 3 (LED 3): Mutes BOTH Microphone AND Headphone Output
                src_id = self._resolve_source_node_id()
                sink_id = self._resolve_sink_node_id()
                try:
                    subprocess.Popen(["wpctl", "set-mute", src_id, "1" if self.hardware_mute else "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    subprocess.Popen(["wpctl", "set-mute", sink_id, "1" if self.hardware_mute else "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    pass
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

        if "led_colors" in changed:
            self.led_colors.update(changed["led_colors"])

        if "clipguard" in changed:
            self.clipguard_enabled = bool(changed["clipguard"])

        if "low_cut" in changed:
            self.low_cut_filter = str(changed["low_cut"])

        if "low_impedance" in changed:
            self.low_impedance_mode = bool(changed["low_impedance"])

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
        Uses pw-dump with fallback to wpctl status.
        """
        hw_map = {}
        objects = safe_pw_dump()

        devices = {}
        stem_to_dev_id = {}
        nodes = []

        for obj in objects:
            if not isinstance(obj, dict):
                continue
            info = obj.get("info") or {}
            props = info.get("props") or {}
            obj_type = obj.get("type")
            obj_id = obj.get("id")
            
            if obj_type == "PipeWire:Interface:Device":
                bus_id = props.get("device.bus-id") or props.get("device.name") or str(obj_id)
                dev_name = props.get("device.name", "")
                devices[obj_id] = {
                    "device_id": obj_id,
                    "device_key": bus_id,
                    "device_name": dev_name,
                    "device_api": str(props.get("device.api", "")),
                    "media_class": str(props.get("media.class", "")),
                    "vendor_id": str(props.get("device.vendor.id", "")),
                    "name": props.get("device.nick") or props.get("device.description") or props.get("device.name"),
                    "description": props.get("device.description", ""),
                    "bus": props.get("device.bus", ""),
                    "form_factor": props.get("device.form-factor", ""),
                    "icon_name": props.get("device.icon-name", ""),
                    "sources": [],
                    "sinks": []
                }
                stem = self._extract_alsa_card_stem(dev_name)
                if stem:
                    stem_to_dev_id[stem] = obj_id
            elif obj_type == "PipeWire:Interface:Node":
                media_class = props.get("media.class", "")
                if media_class in ["Audio/Sink", "Audio/Source"]:
                    name = props.get("node.name", "")
                    desc = props.get("node.description", "")
                    dev_id = props.get("device.id")
                    if "wavecontroller" in name.lower() or "null" in name.lower() or "virtual" in name.lower():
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
                if n["media_class"] == "Audio/Source":
                    devices[dev_id]["sources"].append(n)
                elif n["media_class"] == "Audio/Sink":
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
                    or d.get("device_api") == "alsa"
                    or str(d.get("device_name", "")).startswith("alsa_card.")
                )
                if is_elgato_card and is_audio_card:
                    self._ensure_elgato_card_profile(dev_id, objects=objects)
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
                name=d["name"],
                form_factor=d.get("form_factor", ""),
                icon_name=d.get("icon_name", ""),
                dev_type=d["type"]
            )
            
            d["primary_source_id"] = d["sources"][0]["id"] if d["sources"] else None
            d["primary_sink_id"] = d["sinks"][0]["id"] if d["sinks"] else None
            d["connected"] = True
            d["is_elgato"] = is_elgato_card
            hw_map[d["device_key"]] = d

        # Check any truly orphaned nodes without a parent device
        for n in orphaned_nodes:
            key = n["name"]
            dtype = "input" if n["media_class"] == "Audio/Source" else "output"
            smart_icon = self._detect_smart_icon(
                name=n["description"] or n["name"],
                dev_type=dtype
            )
            is_el = self._is_elgato_device_props(n["description"] or n["name"], key)
            hw_map[key] = {
                "device_id": n["id"],
                "device_key": key,
                "name": n["description"] or n["name"],
                "description": n["description"] or n["name"],
                "bus": "",
                "form_factor": "",
                "type": dtype,
                "badge": "In" if dtype == "input" else "Out",
                "icon": smart_icon,
                "sources": [n] if dtype == "input" else [],
                "sinks": [n] if dtype == "output" else [],
                "primary_source_id": n["id"] if dtype == "input" else None,
                "primary_sink_id": n["id"] if dtype == "output" else None,
                "connected": True,
                "is_elgato": is_el
            }

        self.discovered_devices = hw_map

        # Persist discovered device metadata for tracked devices so disconnected devices keep their friendly names & types
        tracked_keys = config_manager.get("tracked_devices", []) or []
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
            dev = elgato_manager.get_device()
            if not (dev and dev.is_connected()):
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
            if isinstance(hw_settings.get("led_colors"), dict) and hw_settings["led_colors"]:
                self.led_colors = dict(hw_settings["led_colors"])
                self.led_colors["mute"] = "#FF0000"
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
            dev = elgato_manager.get_device()
            if dev and dev.is_connected():
                log.info("[WaveController.Hardware] Pre-muting hardware channels, extinguishing LEDs, and zeroing mic monitor mix before sleep...")
                dev.set_mode_mute("gain", True)
                dev.set_mode_mute("hp", True)
                dev.set_monitor_mix(100)  # 100% PC, 0% direct mic monitoring
                if hasattr(dev, "turn_off_leds_for_suspend"):
                    dev.turn_off_leds_for_suspend()
        except Exception as e:
            log.warning(f"[WaveController.Hardware] Error pre-muting hardware and turning off LEDs before sleep: {e}")
        elgato_manager.on_system_suspend()

    def on_system_resume(self):
        """Restores physical USB hardware and applies saved configuration immediately after system wake."""
        log.info("[WaveController.Hardware] System resumed: fast-restoring USB audio hardware and saved configuration...")
        self._is_sleeping = False
        self._restoring_hardware = True
        self._last_gain_set_time = time.time() + 3.0
        self._last_hp_set_time = time.time() + 3.0
        self._elgato_initialized = False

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

    def _start_hotplug_monitor(self):
        """Background worker checking for newly attached or detached hardware devices via kernel uevents."""
        def _monitor_loop():
            known_keys = set(self.discovered_devices.keys())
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

                had_uevent = False
                if nl_sock:
                    try:
                        # Wait up to 1.5s for kernel uevent or wake immediately on hardware hotplug
                        r, _, _ = select.select([nl_sock], [], [], 1.5)
                        if r:
                            had_uevent = True
                            while True:
                                try:
                                    data = nl_sock.recv(4096)
                                    if not data:
                                        break
                                except Exception:
                                    break
                            time.sleep(0.08) # Short debounce for ALSA/PipeWire node creation
                    except Exception:
                        time.sleep(0.4)
                else:
                    time.sleep(2.0)
                    had_uevent = True

                now_mono = time.monotonic()
                if not had_uevent and (now_mono - last_scan_ts) < 10.0 and not self._device_missing_since:
                    continue
                last_scan_ts = now_mono

                try:
                    self.detect_connected_hardware()
                    curr_keys = set(self.discovered_devices.keys())
                    if curr_keys != known_keys:
                        new_keys = curr_keys - known_keys
                        stably_removed_keys = self._get_stably_removed_keys(known_keys, curr_keys)
                        if new_keys:
                            tracked = set(config_manager.get("tracked_devices", []))
                            for nk in new_keys:
                                dev = self.discovered_devices.get(nk)
                                if dev and nk not in tracked:
                                    if self.on_new_device_detected_callback:
                                        self.on_new_device_detected_callback(dev)
                        if stably_removed_keys and self.on_device_disconnected_callback:
                            for removed_key in stably_removed_keys:
                                if (removed_key in config_manager.get("tracked_devices", [])
                                        and not self._is_live_elgato_device(removed_key)):
                                    self.on_device_disconnected_callback(removed_key)
                        known_keys = curr_keys
                        if self.on_devices_changed_callback:
                            self.on_devices_changed_callback()
                        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "_sync_channel_audio_routing"):
                            if hasattr(self.pipewire_mgr, "_ensure_virtual_mix_nodes"):
                                self.pipewire_mgr._ensure_virtual_mix_nodes()
                            if hasattr(self.pipewire_mgr, "_refresh_node_cache"):
                                self.pipewire_mgr._refresh_node_cache()
                            self.pipewire_mgr._sync_channel_audio_routing()
                    else:
                        stably_removed_keys = self._get_stably_removed_keys(known_keys, curr_keys)
                        if stably_removed_keys and self.on_device_disconnected_callback:
                            for removed_key in stably_removed_keys:
                                if (removed_key in config_manager.get("tracked_devices", [])
                                        and not self._is_live_elgato_device(removed_key)):
                                    self.on_device_disconnected_callback(removed_key)
                except Exception:
                    pass

        t = threading.Thread(target=_monitor_loop, daemon=True)
        t.start()

    def _detect_smart_icon(self, name: str, form_factor: str = "", icon_name: str = "", dev_type: str = "duplex") -> str:
        """Smart icon selector matching physical hardware form factors accurately."""
        name_low = name.lower()
        form_factor = form_factor.lower()
        icon_name = icon_name.lower()

        # 0a. Elgato Wave XLR Dock MK.2 / XLR Dock
        if any(token in name_low for token in ("xlr dock mk.2", "xlr_dock_mk.2", "xlr dock mk2", "xlr_dock_mk2", "00c7", "xlr dock", "xlr_dock", "00a6")):
            return "elgato-xlr-dock-mk2-symbolic"

        # 0b. Elgato Wave XLR Pro / MK.2
        if any(token in name_low for token in ("wave xlr pro", "wave_xlr_pro", "00b4", "wave xlr mk.2", "wave_xlr_mk.2", "wave xlr mk2", "wave_xlr_mk2", "00b6", "mk.2", "mk2")):
            return "elgato-wave-xlr-mk2-symbolic"

        # 0c. Elgato Wave XLR (Gen 1)
        if any(token in name_low for token in ("wave xlr", "wave_xlr")) or "007d" in name_low:
            return "elgato-wave-xlr-symbolic"

        # 0c. Elgato Wave USB Microphones (Wave:3, Wave:1, Wave Neo)
        if any(token in name_low for token in ("wave:3", "wave 3", "wave_3", "wave:1", "wave 1", "wave_1", "wave neo", "wave_neo", "elgato wave")) or any(pid in name_low for pid in ("0070", "006f", "0088", "009c")):
            return "elgato-wave-3-symbolic"

        # 1. Desktop Standalone Microphones (Fifine, Blue Yeti, Rode, Shure, QuadCast, etc.)
        if form_factor == "microphone" or any(x in name_low for x in ["mic", "fifine", "yeti", "shure", "rode", "quadcast", "seiren"]):
            return "audio-input-microphone-symbolic"

        # 2. Integrated Headsets (Gaming headphones with attached boom mic)
        if form_factor == "headset" or "headset" in name_low:
            return "audio-headset-symbolic"

        # 3. Headphones / In-Ear Monitors (Playback Only)
        if form_factor == "headphone" or any(x in name_low for x in ["headphone", "iem", "earphone", "airpods", "buds"]):
            return "audio-headphones-symbolic"

        # 4. Speakers / Studio Monitors / Soundbars
        if form_factor == "speaker" or any(x in name_low for x in ["speaker", "soundbar"]):
            return "audio-speakers-symbolic"

        # 5. Audio Interfaces / Dedicated Soundcards / DACs
        if "card" in icon_name or any(x in name_low for x in ["interface", "dac", "focusrite", "scarlett", "hd-audio", "starship", "realtek", "alc"]):
            return "audio-card-symbolic"

        # 6. Fallback based on device capability
        if dev_type == "input":
            return "audio-input-microphone-symbolic"
        elif dev_type == "output":
            return "audio-speakers-symbolic"
        return "audio-input-microphone-symbolic"

    def get_device_icon(self, dev_key_or_name: str) -> str:
        """Returns the custom icon if set by user, else the smart detected icon."""
        if not dev_key_or_name:
            if self.device_type == "elgato":
                dev_name_low = str(getattr(self, "device_name", "")).lower()
                if any(x in dev_name_low for x in ("xlr dock", "xlr_dock", "00c7", "00a6")):
                    return "elgato-xlr-dock-mk2-symbolic"
                if any(x in dev_name_low for x in ("wave:3", "wave 3", "wave_3", "wave:1", "wave 1", "wave neo", "0070", "006f", "009c")):
                    return "elgato-wave-3-symbolic"
                elif any(x in dev_name_low for x in ("mk.2", "mk2", "00b6", "00b4")):
                    return "elgato-wave-xlr-mk2-symbolic"
                return "elgato-wave-xlr-symbolic"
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
        k_lower = k_str.lower()
        if any(w in k_lower for w in ("xlr dock", "xlr_dock", "00c7", "00a6")):
            return "elgato-xlr-dock-mk2-symbolic"
        if any(w in k_lower for w in ("wave xlr pro", "wave_xlr_pro", "00b4", "wave xlr mk.2", "wave_xlr_mk.2", "wave xlr mk2", "wave_xlr_mk2", "00b6", "mk.2", "mk2")):
            return "elgato-wave-xlr-mk2-symbolic"
        if any(w in k_lower for w in ("wave:3", "wave 3", "wave_3", "wave:1", "wave 1", "wave_1", "wave neo", "wave_neo")) or any(pid in k_lower for pid in ("0070", "006f", "0088", "009c")):
            return "elgato-wave-3-symbolic"
        if any(w in k_lower for w in ("wave xlr", "wave_xlr")) or "007d" in k_lower or (k_str == self.device_name and self.device_type == "elgato"):
            dev_name_low = str(getattr(self, "device_name", "")).lower()
            if any(x in dev_name_low for x in ("xlr dock", "xlr_dock", "00c7", "00a6")):
                return "elgato-xlr-dock-mk2-symbolic"
            if any(x in dev_name_low for x in ("wave:3", "wave 3", "wave_3", "wave:1", "wave 1", "0070", "006f", "009c")):
                return "elgato-wave-3-symbolic"
            if any(x in dev_name_low for x in ("mk.2", "mk2", "00b6", "00b4")):
                return "elgato-wave-xlr-mk2-symbolic"
            return "elgato-wave-xlr-symbolic"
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
        for key in tracked_keys:
            if key in self.discovered_devices:
                dev = dict(self.discovered_devices[key])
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

    def get_all_available_input_devices(self) -> list:
        """Returns all connected/discovered and tracked input devices."""
        self.detect_connected_hardware()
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
        self.detect_connected_hardware()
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

    def add_tracked_device(self, device_key: str):
        tracked = list(config_manager.get("tracked_devices", []))
        if device_key not in tracked:
            tracked.append(device_key)
            config_manager.set("tracked_devices", tracked, immediate=True)
            if self.on_devices_changed_callback:
                self.on_devices_changed_callback()

    def remove_tracked_device(self, device_key: str):
        log.info(f"[WaveController.Hardware] remove_tracked_device: removing '{device_key}' from tracked_devices")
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

    def set_device_assigned_mix(self, device_key: str, mix_id: str):
        mixes = dict(config_manager.get("device_assigned_mixes", {}))
        mixes[device_key] = mix_id
        config_manager.set("device_assigned_mixes", mixes, immediate=True)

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

    def set_active_input_device(self, source_id_or_key: str):
        """Sets the selected primary hardware input device in configuration."""
        if not source_id_or_key:
            return
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["selected_input_id"] = str(source_id_or_key)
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
        target_name = self._resolve_source_target(source_id_or_key)
        ok, out = self._run_wpctl(
            ["get-volume", target_id],
            pactl_fallback=["get-source-volume", target_name] if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@" else None,
        )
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
        target_name = self._resolve_sink_target(sink_id_or_key)
        ok, out = self._run_wpctl(
            ["get-volume", target_id],
            pactl_fallback=["get-sink-volume", target_name] if target_name and target_name != "@DEFAULT_AUDIO_SINK@" else None,
        )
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

        target_name = self._resolve_sink_target(sink_id_or_key)
        target_id = self._resolve_sink_node_id(sink_id_or_key)
        vol_frac = max(0.0, min(1.5, clamped_pct / 100.0))
        # Never attenuate virtual WaveController mix sinks when changing output headphone volume!
        # Only physical hardware sinks (e.g. Focusrite, Realtek ALSA) receive PipeWire volume.
        is_virtual = "wavecontroller" in str(target_name).lower() or target_name == "@DEFAULT_AUDIO_SINK@"
        if not is_virtual:
            self._run_wpctl(
                ["set-volume", target_id, f"{vol_frac:.2f}"],
                pactl_fallback=["set-sink-volume", target_name, f"{clamped_pct}%"],
            )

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
        if mode == "mute":
            color_hex = "#FF0000"
        self.led_colors[mode] = color_hex
        self.led_colors["mute"] = "#FF0000"
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["led_colors"] = dict(self.led_colors)
        config_manager.set("hardware_settings", hw, immediate=True)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            elgato_dev.set_led_colors(self.led_colors)
        self.notify_hardware_listeners({"led_colors": self.led_colors}, {"led_colors": self.led_colors})

    def is_user_interacting(self) -> bool:
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            return elgato_dev.is_user_interacting()
        return False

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
        if s_key.startswith("alsa_output.") or s_key.startswith("WaveController_"):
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
        clean_key = s_key.replace("alsa_card.", "").replace("alsa_output.", "").replace("usb-", "").lower().split("-00")[0]
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") == "Audio/Sink":
                        n_name = props.get("node.name", "")
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key == obj_id or (clean_key and (clean_key in n_name.lower() or clean_key in d_name.lower() or clean_key in d_desc.lower() or clean_key in n_desc.lower())):
                            return n_name
        except Exception:
            pass

        return "@DEFAULT_AUDIO_SINK@"

    def _resolve_source_target(self, source_id_or_key: str = None) -> str:
        if not source_id_or_key:
            return "@DEFAULT_AUDIO_SOURCE@"
        s_key = str(source_id_or_key)
        if s_key.startswith("alsa_input.") or s_key.startswith("WaveController_"):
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

        clean_key = s_key.replace("alsa_card.", "").replace("alsa_input.", "").replace("usb-", "").lower().split("-00")[0]
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") == "Audio/Source":
                        n_name = props.get("node.name", "")
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key == obj_id or (clean_key and (clean_key in n_name.lower() or clean_key in d_name.lower() or clean_key in d_desc.lower() or clean_key in n_desc.lower())):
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

        clean_key = s_key.replace("alsa_card.", "").replace("alsa_output.", "").replace("usb-", "").lower().split("-00")[0]
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") == "Audio/Sink":
                        n_name = props.get("node.name", "")
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key in (obj_id, n_name) or (clean_key and (clean_key in n_name.lower() or clean_key in d_name.lower() or clean_key in d_desc.lower() or clean_key in n_desc.lower())):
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

        clean_key = s_key.replace("alsa_card.", "").replace("alsa_input.", "").replace("usb-", "").lower().split("-00")[0]
        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Node":
                    props = o.get("info", {}).get("props", {})
                    if props.get("media.class") == "Audio/Source":
                        n_name = props.get("node.name", "")
                        d_name = props.get("device.name", "")
                        d_desc = props.get("device.description", "")
                        n_desc = props.get("node.description", "")
                        obj_id = str(o.get("id", ""))
                        if s_key in (obj_id, n_name) or (clean_key and (clean_key in n_name.lower() or clean_key in d_name.lower() or clean_key in d_desc.lower() or clean_key in n_desc.lower())):
                            return obj_id
        except Exception:
            pass
        return "@DEFAULT_AUDIO_SOURCE@"

    def _is_target_elgato(self, key_or_id: str = None) -> bool:
        elgato_dev = elgato_manager.get_device()
        has_elgato = bool(elgato_dev and getattr(elgato_dev, "is_connected", False))
        if not key_or_id:
            return has_elgato or self.is_elgato or self.device_type == "elgato"
        k = str(key_or_id)
        if k in self.discovered_devices:
            return self.discovered_devices[k].get("is_elgato", False)
        k_low = k.lower()
        return any(
            w in k_low
            for w in ("elgato", "wave_xlr", "wave xlr", "xlr dock", "xlr_dock", "wave:3", "wave:1", "wave neo", "wave_neo", "0fd9", "00b4", "00b6", "00a6", "00c7")
        ) or k_low.startswith("elgato_wave") or k == self.device_name

    def get_elgato_capabilities(self, key_or_name: str = None) -> dict:
        """Returns hardware capability metadata for the connected or identified Elgato Wave model."""
        def _match_hint(text: str):
            hint = str(text or "").lower().strip()
            if not hint:
                return None
            if any(tok in hint for tok in ("wave xlr pro", "wave_xlr_pro", "00b4")):
                return dict(PROFILE_WAVE_XLR_PRO.capabilities)
            if any(tok in hint for tok in ("xlr dock mk.2", "xlr_dock_mk.2", "xlr dock mk2", "xlr_dock_mk2", "00c7")):
                return dict(PROFILE_XLR_DOCK_MK2.capabilities)
            if any(tok in hint for tok in ("xlr dock", "xlr_dock", "00a6")):
                return dict(PROFILE_XLR_DOCK.capabilities)
            if any(tok in hint for tok in ("wave xlr mk.2", "wave_xlr_mk.2", "wave xlr mk2", "wave_xlr_mk2", "00b6", "mk.2", "mk2")):
                return dict(PROFILE_WAVE_XLR_MK2.capabilities)
            if any(tok in hint for tok in ("wave:1", "wave 1", "wave_1", "0088")):
                return dict(PROFILE_WAVE_1.capabilities)
            if any(tok in hint for tok in ("wave:3", "wave 3", "wave_3", "wave3", "0070")):
                return dict(PROFILE_WAVE_3.capabilities)
            if any(tok in hint for tok in ("wave xlr", "wave_xlr", "007d")):
                return dict(PROFILE_WAVE_XLR.capabilities)
            return None

        if key_or_name:
            matched = _match_hint(key_or_name)
            if matched is not None:
                return matched

        elgato_dev = elgato_manager.get_device()
        if elgato_dev and elgato_dev.is_connected():
            return dict(elgato_dev.profile.capabilities)

        matched = _match_hint(self.device_name)
        if matched is not None:
            return matched
        return dict(PROFILE_WAVE_XLR.capabilities)

    def get_max_gain_db(self, key_or_name: str = None) -> int:
        """Returns maximum preamp gain in dB for the active Elgato model (40, 75, or 80 dB)."""
        caps = self.get_elgato_capabilities(key_or_name)
        return int(round(float(caps.get("gain_max_db", 75.0))))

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

    def _schedule_elgato_gain_write(self, elgato_dev, gain_db: int, transient: bool = False):
        val = int(gain_db)
        is_trans = bool(transient)
        self._schedule_elgato_write(
            "gain",
            lambda d=elgato_dev, v=val, tr=is_trans: d.set_gain_db(v, transient=tr),
        )

    # Input Gain & Hardware DSP Controls
    def set_gain(self, gain_db: int, source_id_or_key: str = None, transient: bool = False):
        elgato_dev = elgato_manager.get_device()
        is_elgato = self._is_target_elgato(source_id_or_key)

        if is_elgato:
            max_gain = self.get_max_gain_db(source_id_or_key)
            self.hardware_gain_db = max(0, min(max_gain, int(round(float(gain_db)))))
            self._last_gain_set_time = time.time()
            hw = dict(config_manager.get("hardware_settings", {}))
            hw["gain_db"] = self.hardware_gain_db
            config_manager.set("hardware_settings", hw, immediate=False)

            if elgato_dev:
                self._schedule_elgato_gain_write(elgato_dev, self.hardware_gain_db, transient=transient)
            payload = {"gain_db": self.hardware_gain_db, "_source": "ui"}
            self.notify_hardware_listeners(payload, payload)
        else:
            clamped_pct = max(0, min(150, int(round(float(gain_db)))))
            vol_pct = clamped_pct / 100.0
            target_id = self._resolve_source_node_id(source_id_or_key)
            target_name = self._resolve_source_target(source_id_or_key)
            self._run_wpctl(
                ["set-volume", target_id, f"{vol_pct:.2f}"],
                pactl_fallback=["set-source-volume", target_name, f"{clamped_pct}%"] if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@" else None,
            )

    def set_phantom_power(self, enabled: bool) -> bool:
        self.phantom_power_48v = bool(enabled)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["phantom_power"] = self.phantom_power_48v
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            elgato_dev.set_phantom_power(self.phantom_power_48v)
        self.notify_hardware_listeners({"phantom_power": self.phantom_power_48v}, {"phantom_power": self.phantom_power_48v})
        return self.phantom_power_48v

    def toggle_phantom_power(self) -> bool:
        return self.set_phantom_power(not self.phantom_power_48v)

    def set_low_cut(self, mode: str):
        self.low_cut_filter = mode
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["low_cut"] = mode
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            elgato_dev.set_low_cut(mode)
        self.notify_hardware_listeners({"low_cut": self.low_cut_filter}, {"low_cut": self.low_cut_filter})

    def toggle_clipguard(self) -> bool:
        self.clipguard_enabled = not self.clipguard_enabled
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["clipguard"] = self.clipguard_enabled
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev:
            elgato_dev.set_clipguard(self.clipguard_enabled)
        self.notify_hardware_listeners({"clipguard": self.clipguard_enabled}, {"clipguard": self.clipguard_enabled})
        return self.clipguard_enabled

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

    # --- Wave FX Onboard DSP Controls (MK.2 / XLR Dock MK.2) ---
    def set_expander(self, enabled: bool) -> bool:
        self.expander_enabled = bool(enabled)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["expander"] = self.expander_enabled
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_expander"):
            elgato_dev.set_expander(self.expander_enabled)
        self.notify_hardware_listeners({"expander": self.expander_enabled}, {"expander": self.expander_enabled})
        return self.expander_enabled

    def set_voice_tune(self, enabled: bool) -> bool:
        self.voice_tune_enabled = bool(enabled)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["voice_tune"] = self.voice_tune_enabled
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_voice_tune"):
            elgato_dev.set_voice_tune(self.voice_tune_enabled)
        self.notify_hardware_listeners({"voice_tune": self.voice_tune_enabled}, {"voice_tune": self.voice_tune_enabled})
        return self.voice_tune_enabled

    def set_voice_tune_strength(self, strength: int) -> int:
        self.voice_tune_strength = max(0, min(100, int(round(float(strength)))))
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["voice_tune_strength"] = self.voice_tune_strength
        config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_voice_tune_strength"):
            elgato_dev.set_voice_tune_strength(self.voice_tune_strength)
        self.notify_hardware_listeners({"voice_tune_strength": self.voice_tune_strength}, {"voice_tune_strength": self.voice_tune_strength})
        return self.voice_tune_strength

    def set_compressor(self, enabled: bool) -> bool:
        self.compressor_enabled = bool(enabled)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["compressor"] = self.compressor_enabled
        config_manager.set("hardware_settings", hw)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_compressor"):
            elgato_dev.set_compressor(self.compressor_enabled)
        self.notify_hardware_listeners({"compressor": self.compressor_enabled}, {"compressor": self.compressor_enabled})
        return self.compressor_enabled

    def set_hw_eq(self, enabled: bool = None, bands: list = None):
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
            elgato_dev.set_eq(enabled=enabled, bands=bands)
        payload = {"hw_eq_enabled": self.hw_eq_enabled, "hw_eq_bands": self.hw_eq_bands}
        self.notify_hardware_listeners(payload, payload)

    def set_hw_expander_params(self, params: dict):
        if not params:
            return
        self.hw_expander_params.update(params)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["hw_expander_params"] = dict(self.hw_expander_params)
        config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_expander_params"):
            elgato_dev.set_expander_params(params)
        self.notify_hardware_listeners({"hw_expander_params": dict(self.hw_expander_params)}, {"hw_expander_params": dict(self.hw_expander_params)})

    def set_hw_compressor_params(self, params: dict):
        if not params:
            return
        self.hw_compressor_params.update(params)
        hw = dict(config_manager.get("hardware_settings", {}))
        hw["hw_compressor_params"] = dict(self.hw_compressor_params)
        config_manager.set("hardware_settings", hw, immediate=False)
        elgato_dev = elgato_manager.get_device()
        if elgato_dev and hasattr(elgato_dev, "set_compressor_params"):
            elgato_dev.set_compressor_params(params)
        self.notify_hardware_listeners({"hw_compressor_params": dict(self.hw_compressor_params)}, {"hw_compressor_params": dict(self.hw_compressor_params)})

    def get_active_wave_fx_names(self) -> list:
        """Returns list of currently active onboard Hardware Wave FX processor names."""
        caps = self.get_elgato_capabilities()
        if not caps.get("has_wave_fx_dsp", False):
            return []
        active = []
        if str(self.low_cut_filter).strip().lower() not in ("off", "0", "false", ""):
            active.append("Low-Cut")
        if self.expander_enabled:
            active.append("Expander")
        if self.voice_tune_enabled:
            active.append("Voice Tune")
        if self.compressor_enabled:
            active.append("Compressor")
        if self.hw_eq_enabled:
            active.append("4-Band EQ")
        return active

    def toggle_mute(self, source_id_or_key: str = None, transient: bool = False) -> bool:
        self.hardware_mute = not self.hardware_mute
        target_id = self._resolve_source_node_id(source_id_or_key)
        target_name = self._resolve_source_target(source_id_or_key)
        self._run_wpctl(
            ["set-mute", target_id, "1" if self.hardware_mute else "0"],
            pactl_fallback=["set-source-mute", target_name, "1" if self.hardware_mute else "0"] if target_name and target_name != "@DEFAULT_AUDIO_SOURCE@" else None,
        )
        if self._is_target_elgato(source_id_or_key):
            self.set_mode_mute("gain", self.hardware_mute, transient=transient)
        return self.hardware_mute

    def get_elgato_device_info(self) -> dict:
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

            dial_mode = str(hw_info.get("dial_mode", "gain")).capitalize()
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
        vendor_id = ""
        vendor_name = ""
        product_id = ""
        product_name = ""
        serial_str = ""
        bus_type = dev.get("bus", "")
        bus_path = dev.get("bus_path", "")
        alsa_card_name = ""
        alsa_driver = "snd_usb_audio" if bus_type == "usb" else "snd_hda_intel"

        try:
            objs = safe_pw_dump()
            for o in objs:
                if o.get("type") == "PipeWire:Interface:Device":
                    props = o.get("info", {}).get("props", {})
                    b_id = props.get("device.bus-id") or props.get("device.name") or ""
                    d_name_prop = props.get("device.name") or ""
                    if k in (b_id, d_name_prop) or b_id in k or d_name_prop in k:
                        vendor_id = str(props.get("device.vendor.id", ""))
                        vendor_name = str(props.get("device.vendor.name", ""))
                        product_id = str(props.get("device.product.id", ""))
                        product_name = str(props.get("device.product.name", ""))
                        serial_str = str(props.get("device.serial", ""))
                        bus_type = str(props.get("device.bus", bus_type))
                        bus_path = str(props.get("device.bus-path", bus_path))
                        alsa_card_name = str(props.get("api.alsa.card.longname") or props.get("api.alsa.card.name") or "")
                        alsa_driver = str(props.get("alsa.driver_name") or alsa_driver)
                        break
        except Exception:
            pass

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

    def toggle_mic_monitoring(self, device_key: str = None) -> bool:
        """Toggles live microphone loopback to headphones for instant testing on the selected device."""
        if self.is_monitoring_mic:
            if self._loopback_proc:
                try:
                    self._loopback_proc.terminate()
                except Exception:
                    pass
                self._loopback_proc = None
            self.is_monitoring_mic = False
        else:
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

                self._loopback_proc = subprocess.Popen(
                    [
                        "pw-loopback",
                        "--latency=20ms",
                        f"--capture-props={{ {cap_props} }}",
                        f"--playback-props={{ {play_props} }}",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                self.is_monitoring_mic = True
            except Exception as e:
                log.warning(f"[WaveController.Hardware] toggle_mic_monitoring failed for {device_key}: {e}")
                self.is_monitoring_mic = False
        return self.is_monitoring_mic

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
