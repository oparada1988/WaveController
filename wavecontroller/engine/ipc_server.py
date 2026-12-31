import os
import json
import socket
import threading
from .config_manager import config_manager
from .profile_manager import profile_manager as default_profile_manager
from ..utils.logger import get_logger

log = get_logger("IPCServer")

CONFIG_SOCKET_PATH = os.path.expanduser("~/.config/WaveController/wavecontroller.sock")
USER_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
USER_SOCKET_PATH = os.path.join(USER_RUNTIME_DIR, "wavecontroller.sock")
TMP_SOCKET_PATH = "/tmp/wavecontroller.sock"

class IPCServer:
    """
    Unix Domain Socket IPC Server allowing WaveController Plugin and StreamController
    to interact directly with WaveController sub-mixes, faders, and meters.
    """
    def __init__(self, pipewire_mgr, peak_monitor, hardware_mgr, app=None, profile_mgr=None, ducking_engine=None):
        self.pipewire_mgr = pipewire_mgr
        self.peak_monitor = peak_monitor
        self.hardware_mgr = hardware_mgr
        self.app = app
        self.profile_mgr = profile_mgr if profile_mgr is not None else default_profile_manager
        self.ducking_engine = ducking_engine if ducking_engine is not None else getattr(pipewire_mgr, "ducking_engine", None)
        self.running = False
        self.server_sock = None
        self.thread = None

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run_server, daemon=True)
        self.thread.start()

    def _clean_sockets(self):
        for path in [CONFIG_SOCKET_PATH, USER_SOCKET_PATH, TMP_SOCKET_PATH]:
            if os.path.exists(path) or os.path.islink(path):
                try:
                    os.remove(path)
                except Exception:
                    pass

    def stop(self):
        self.running = False
        if self.server_sock:
            try:
                self.server_sock.close()
            except Exception:
                pass
        self._clean_sockets()

    def _run_server(self):
        self._clean_sockets()

        os.makedirs(os.path.dirname(CONFIG_SOCKET_PATH), exist_ok=True)

        bound_path = None
        # Prioritize CONFIG_SOCKET_PATH for Flatpak access
        for path in [CONFIG_SOCKET_PATH, USER_SOCKET_PATH, TMP_SOCKET_PATH]:
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.bind(path)
                sock.listen(10)
                sock.settimeout(1.0)
                self.server_sock = sock
                bound_path = path
                break
            except Exception:
                continue

        if not bound_path:
            return

        # Symlink other paths to the bound socket path for host & flatpak interop
        for path in [CONFIG_SOCKET_PATH, USER_SOCKET_PATH, TMP_SOCKET_PATH]:
            if path != bound_path and not os.path.exists(path) and not os.path.islink(path):
                try:
                    os.symlink(bound_path, path)
                except Exception:
                    pass

        while self.running:
            try:
                conn, _ = self.server_sock.accept()
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
            except socket.timeout:
                continue
            except Exception:
                break

    def _match_channel_id(self, target: str) -> str:
        if not target:
            return "mic"
        target_low = str(target).lower().strip()
        with self.pipewire_mgr._lock:
            # 1. Exact ID match
            for c in self.pipewire_mgr.channels:
                if c["id"].lower() == target_low or c["name"].lower() == target_low:
                    return c["id"]
            # 2. Assigned apps match
            for c in self.pipewire_mgr.channels:
                assigned = self.pipewire_mgr.assigned_apps.get(c["id"], [])
                for a in assigned:
                    if target_low in a.lower() or a.lower() in target_low:
                        return c["id"]
            # 3. Fuzzy name match
            for c in self.pipewire_mgr.channels:
                if target_low in c["name"].lower() or c["name"].lower() in target_low:
                    return c["id"]
        return target_low

    def _match_mix_id(self, target: str) -> str:
        if not target:
            with self.pipewire_mgr._lock:
                return self.pipewire_mgr.mixes[0]["id"] if self.pipewire_mgr.mixes else "personal_mix"
        target_low = str(target).lower().strip()
        with self.pipewire_mgr._lock:
            # 1. Exact match
            for m in self.pipewire_mgr.mixes:
                if m["id"].lower() == target_low or m["name"].lower() == target_low:
                    return m["id"]
            # 2. Suffix/prefix match (e.g. "personal" -> "personal_mix")
            for m in self.pipewire_mgr.mixes:
                m_id_low = m["id"].lower()
                m_name_low = m["name"].lower()
                if target_low in m_id_low or m_id_low in target_low:
                    return m["id"]
                if target_low in m_name_low or m_name_low in target_low:
                    return m["id"]
        return target_low

    def _is_hardware_connected(self) -> bool:
        if not self.hardware_mgr:
            return False
        if hasattr(self.hardware_mgr, "is_connected"):
            conn = self.hardware_mgr.is_connected
            return bool(conn() if callable(conn) else conn)
        info = self.hardware_mgr.get_elgato_device_info(use_cached=True) if hasattr(self.hardware_mgr, "get_elgato_device_info") else {}
        if info:
            return bool(info.get("connected", False))
        return bool(getattr(self.hardware_mgr, "device_name", ""))

    def _is_wave_channel(self, ch_id: str) -> bool:
        if not self._is_hardware_connected():
            return False
        c = str(ch_id).lower()
        if c in ("mic", "elgato_wave_xlr") or c.startswith("elgato_wave") or "wave_xlr" in c or "wave_3" in c or "wave_1" in c or "wave_neo" in c:
            return True
        with self.pipewire_mgr._lock:
            ch_info = next((dict(ch) for ch in self.pipewire_mgr.channels if ch.get("id") == ch_id), None)
        if ch_info and ch_info.get("type") in ("source", "hardware"):
            n = ch_info.get("name", "").lower()
            if "elgato" in n or "wave_xlr" in n or "wave:3" in n or "wave:1" in n or "wave neo" in n or "0fd9" in n:
                return True
        return False

    def _is_wave_mix(self, mix_id: str) -> bool:
        if not self._is_hardware_connected():
            return False
        with self.pipewire_mgr._lock:
            mixes_snap = list(self.pipewire_mgr.mixes)
        mix_info = next((m for m in mixes_snap if m.get("id") == mix_id), None)
        if not mix_info:
            for m in mixes_snap:
                if self._match_mix_id(m.get("id")) == mix_id:
                    mix_info = m
                    break
        if not mix_info:
            return False

        # Virtual sources (Chat Mix, Stream Mix) are inputs and NEVER drive the physical headphone output
        if str(mix_info.get("type", "sink")).lower() in ("source", "input", "virtual_source"):
            return False

        target = str(mix_info.get("target_device", "")).lower()
        if "wave" in target or "elgato" in target:
            return True
        if ("personal" in str(mix_id).lower() or mix_info.get("id") == "personal") and (not target or "wave" in target or "elgato" in target):
            return True
        return False

    def _process_command(self, req: dict) -> dict:
        cmd = req.get("command")
        res = {"status": "ok"}

        if cmd == "get_channels":
            with self.pipewire_mgr._lock:
                raw_channels = [dict(c) for c in self.pipewire_mgr.channels]
                raw_mixes = [dict(m) for m in self.pipewire_mgr.mixes]
                states_snap = {k: {mk: dict(mv) for mk, mv in v.items()} for k, v in self.pipewire_mgr.channel_states.items()}
                master_snap = {k: dict(v) for k, v in self.pipewire_mgr.channel_master_states.items()}
                mix_states_snap = {k: dict(v) for k, v in self.pipewire_mgr.mix_states.items()}
                assigned_snap = {k: list(v) for k, v in self.pipewire_mgr.assigned_apps.items()}
            channels_list = []
            for c_data in raw_channels:
                ch_id = str(c_data.get("id", "")).lower()
                if ch_id in ("mic", "microphone"):
                    if self._is_hardware_connected():
                        dev_icon = getattr(self.hardware_mgr, "get_device_icon", lambda *a: None)(self.hardware_mgr.device_name)
                        if dev_icon and dev_icon not in ("audio-input-microphone-symbolic", "network-offline-symbolic"):
                            c_data["icon"] = dev_icon
                if hasattr(self.pipewire_mgr, "fx_manager"):
                    c_data["fx_enabled"] = self.pipewire_mgr.fx_manager.is_fx_enabled(c_data.get("id", ""))
                c_data["linked"] = self.pipewire_mgr.is_channel_linked(c_data.get("id", ""))
                channels_list.append(c_data)
            res["channels"] = channels_list
            mixes_list = []
            for m_data in raw_mixes:
                m_data["is_default"] = self.pipewire_mgr.is_mix_system_default(m_data.get("id", ""))
                mixes_list.append(m_data)
            res["mixes"] = mixes_list
            res["states"] = states_snap
            res["master_states"] = master_snap
            res["mix_states"] = mix_states_snap
            res["assigned_apps"] = assigned_snap
            if self.profile_mgr:
                res["active_profile"] = self.profile_mgr.get_active_profile()
            if self.ducking_engine:
                res["ducking"] = self.ducking_engine.get_live_status()
        elif cmd == "get_volume":
            raw_target = req.get("channel_id") or req.get("target") or "mic"
            ch = self._match_channel_id(raw_target)
            mx = self._match_mix_id(req.get("mix_id")) if req.get("mix_id") else None
            if mx:
                res["state"] = self.pipewire_mgr.get_channel_state(ch, mx)
            else:
                res["state"] = {
                    "volume": self.pipewire_mgr.get_channel_master_volume(ch),
                    "muted": self.pipewire_mgr.get_channel_master_mute(ch)
                }
        elif cmd in ["set_volume", "sync_volume"]:
            raw_target = req.get("channel_id") or req.get("target") or req.get("app_name") or "mic"
            ch = self._match_channel_id(raw_target)
            mx = self._match_mix_id(req.get("mix_id")) if req.get("mix_id") else None
            vol = req.get("volume")
            muted = req.get("muted")
            
            if mx:
                if vol is not None:
                    self.pipewire_mgr.set_channel_volume(ch, mx, int(vol))
                if muted is not None:
                    self.pipewire_mgr.set_channel_mute(ch, mx, bool(muted))
                res["state"] = self.pipewire_mgr.get_channel_state(ch, mx)
            else:
                if vol is not None:
                    self.pipewire_mgr.set_channel_master_volume(ch, int(vol))
                    if self._is_wave_channel(ch):
                        max_gain = float(self.hardware_mgr.get_max_gain_db()) if hasattr(self.hardware_mgr, "get_max_gain_db") else 75.0
                        gain_db = int(round((int(vol) / 100.0) * max_gain))
                        self.hardware_mgr.set_gain(gain_db, transient=True)
                if muted is not None:
                    self.pipewire_mgr.set_channel_master_mute(ch, bool(muted))
                    if self._is_wave_channel(ch):
                        self.hardware_mgr.set_mode_mute("gain", bool(muted), transient=True)
                res["state"] = {
                    "volume": self.pipewire_mgr.get_channel_master_volume(ch),
                    "muted": self.pipewire_mgr.get_channel_master_mute(ch)
                }
            
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback, "channel", ch)
                
        elif cmd in ["get_mix_volume", "get_mix_master_volume"]:
            mx = self._match_mix_id(req.get("mix_id"))
            res["volume"] = self.pipewire_mgr.get_mix_master_volume(mx)
            res["muted"] = self.pipewire_mgr.get_mix_master_mute(mx)
        elif cmd in ["set_mix_volume", "set_mix_master_volume"]:
            mx = self._match_mix_id(req.get("mix_id"))
            vol = req.get("volume")
            muted = req.get("muted")
            log.info(f"[WaveController.IPC] set_mix_master_volume mix={mx} volume={vol} muted={muted}")
            if vol is not None:
                self.pipewire_mgr.set_mix_master_volume(mx, int(vol))
                if self._is_wave_mix(mx):
                    self.hardware_mgr.set_output_volume(volume_pct=int(vol), transient=True)
            if muted is not None:
                self.pipewire_mgr.set_mix_master_mute(mx, bool(muted))
                if self._is_wave_mix(mx):
                    self.hardware_mgr.set_mode_mute("hp", bool(muted), transient=True)
            res["volume"] = self.pipewire_mgr.get_mix_master_volume(mx)
            res["muted"] = self.pipewire_mgr.get_mix_master_mute(mx)
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                val_arg = int(vol) if vol is not None else None
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback, "mix", mx, val_arg)
        elif cmd in ["toggle_mix_mute", "toggle_mix_master_mute"]:
            mx = self._match_mix_id(req.get("mix_id"))
            is_muted = self.pipewire_mgr.toggle_mix_master_mute(mx)
            if self._is_wave_mix(mx):
                self.hardware_mgr.set_mode_mute("hp", is_muted, transient=True)
            res["muted"] = is_muted
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback, "mix", mx, None)
        elif cmd == "toggle_mute":
            raw_target = req.get("channel_id") or req.get("target") or "mic"
            ch = self._match_channel_id(raw_target)
            mx = self._match_mix_id(req.get("mix_id")) if req.get("mix_id") else None
            if mx:
                is_muted = self.pipewire_mgr.toggle_channel_mute(ch, mx)
            else:
                is_muted = self.pipewire_mgr.toggle_channel_master_mute(ch)
                if self._is_wave_channel(ch):
                    self.hardware_mgr.set_mode_mute("gain", is_muted, transient=True)
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback, "channel", ch)
            res["muted"] = is_muted
        elif cmd == "get_peaks":
            res["peaks"] = self.peak_monitor.get_all_peaks()
            # High-speed telemetry fusion: stream real-time mix & channel volumes at 30 FPS
            if hasattr(self, "pipewire_mgr") and self.pipewire_mgr:
                with self.pipewire_mgr._lock:
                    res["mix_states"] = dict(self.pipewire_mgr.mix_states)
                    res["channel_master_states"] = dict(getattr(self.pipewire_mgr, "channel_master_states", {}))
                    res["channel_states"] = {
                        k: dict(v) for k, v in self.pipewire_mgr.channel_states.items()
                    }
                    res["channel_links"] = {
                        c["id"]: self.pipewire_mgr.is_channel_linked(c["id"])
                        for c in self.pipewire_mgr.channels
                    }
            if hasattr(self, "hardware_mgr") and self.hardware_mgr:
                # Use cached hardware snapshot for 30 FPS telemetry (never hammer USB bus at 30 Hz!)
                try:
                    elg_info = self.hardware_mgr.get_elgato_device_info(use_cached=True) if hasattr(self.hardware_mgr, "get_elgato_device_info") else {}
                except TypeError:
                    elg_info = self.hardware_mgr.get_elgato_device_info() if hasattr(self.hardware_mgr, "get_elgato_device_info") else {}
                res["hardware"] = {
                    "device_name": getattr(self.hardware_mgr, "device_name", ""),
                    "is_connected": self._is_hardware_connected(),
                    "gain_db": getattr(self.hardware_mgr, "hardware_gain_db", 0),
                    "phantom_48v": getattr(self.hardware_mgr, "phantom_power_48v", False),
                    "clipguard": getattr(self.hardware_mgr, "clipguard_enabled", False),
                    "elgato_info": elg_info
                }
        elif cmd == "get_hardware_status":
            res["device_name"] = self.hardware_mgr.device_name
            res["is_connected"] = self._is_hardware_connected()
            res["gain_db"] = self.hardware_mgr.hardware_gain_db
            res["phantom_48v"] = self.hardware_mgr.phantom_power_48v
            res["clipguard"] = self.hardware_mgr.clipguard_enabled
            res["low_cut"] = self.hardware_mgr.low_cut_filter
            res["low_impedance"] = self.hardware_mgr.low_impedance_mode
            res["monitor_mix_pct"] = self.hardware_mgr.get_monitor_mix()
            res["led_colors"] = getattr(self.hardware_mgr, "led_colors", {})
            res["led_brightness_pct"] = getattr(self.hardware_mgr, "led_brightness_pct", 100)
            res["led_inner_brightness_pct"] = getattr(self.hardware_mgr, "led_inner_brightness_pct", 100)
            res["elgato_info"] = self.hardware_mgr.get_elgato_device_info()
            if hasattr(self.hardware_mgr, "get_elgato_capabilities"):
                res["capabilities"] = self.hardware_mgr.get_elgato_capabilities()
            if hasattr(self.hardware_mgr, "get_max_gain_db"):
                res["gain_max_db"] = self.hardware_mgr.get_max_gain_db()
            from .elgato_wave import elgato_manager
            res["poll_thread_alive"] = bool(elgato_manager._poll_thread and elgato_manager._poll_thread.is_alive())
            res["on_state_changed_set"] = bool(elgato_manager.on_state_changed is not None)
            res["listeners_count"] = len(self.hardware_mgr._hardware_listeners)
            res["last_state"] = dict(elgato_manager.last_state) if hasattr(elgato_manager, "last_state") else {}
        elif cmd in ["set_hardware_gain", "set_gain"]:
            gain_val = req.get("gain_db")
            if gain_val is not None:
                self.hardware_mgr.set_gain(int(gain_val), transient=req.get("transient", False))
            elif "delta" in req:
                curr = self.hardware_mgr.hardware_gain_db
                max_gain = int(self.hardware_mgr.get_max_gain_db()) if hasattr(self.hardware_mgr, "get_max_gain_db") else 75
                self.hardware_mgr.set_gain(max(0, min(max_gain, curr + int(req["delta"]))), transient=req.get("transient", False))
            res["gain_db"] = self.hardware_mgr.hardware_gain_db
            if hasattr(self.hardware_mgr, "get_max_gain_db"):
                res["gain_max_db"] = self.hardware_mgr.get_max_gain_db()
        elif cmd == "set_monitor_mix":
            pct = req.get("percent", req.get("pct", 50))
            self.hardware_mgr.set_monitor_mix(int(pct), transient=req.get("transient", False))
            res["monitor_mix_pct"] = self.hardware_mgr.get_monitor_mix()
        elif cmd == "get_monitor_mix":
            res["monitor_mix_pct"] = self.hardware_mgr.get_monitor_mix()
        elif cmd == "set_led_color":
            mode = req.get("mode", "hp")
            color_hex = req.get("color", "#FFFFFF")
            self.hardware_mgr.set_led_color(mode, color_hex)
            res["led_colors"] = self.hardware_mgr.led_colors
        elif cmd == "set_led_brightness":
            pct = req.get("percent", req.get("pct", 100))
            if hasattr(self.hardware_mgr, "set_led_brightness_pct"):
                self.hardware_mgr.set_led_brightness_pct(int(pct))
            res["led_brightness_pct"] = getattr(self.hardware_mgr, "led_brightness_pct", 100)
        elif cmd == "set_led_inner_brightness":
            pct = req.get("percent", req.get("pct", 100))
            if hasattr(self.hardware_mgr, "set_led_inner_brightness_pct"):
                self.hardware_mgr.set_led_inner_brightness_pct(int(pct))
            res["led_inner_brightness_pct"] = getattr(self.hardware_mgr, "led_inner_brightness_pct", 100)
        elif cmd == "toggle_phantom_power":
            res["phantom_48v"] = self.hardware_mgr.toggle_phantom_power()
        elif cmd == "toggle_clipguard":
            res["clipguard"] = self.hardware_mgr.toggle_clipguard()
        elif cmd == "set_low_cut":
            mode = req.get("mode", "80Hz")
            self.hardware_mgr.set_low_cut(mode)
            res["low_cut"] = self.hardware_mgr.low_cut_filter
        elif cmd == "toggle_low_impedance":
            res["low_impedance"] = self.hardware_mgr.toggle_low_impedance()
        elif cmd == "get_output_devices":
            devices = self.hardware_mgr.get_tracked_output_devices() if self.hardware_mgr else []
            res["devices"] = devices
        elif cmd == "set_mix_target_device":
            mx = self._match_mix_id(req.get("mix_id"))
            target_dev = req.get("target_device") or "none"
            self.pipewire_mgr.update_mix(mx, target_device=target_dev)
            res["target_device"] = target_dev
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback)
        elif cmd == "cycle_mix_target_device":
            mx = self._match_mix_id(req.get("mix_id"))
            devices = self.hardware_mgr.get_tracked_output_devices() if self.hardware_mgr else []
            dev_ids = [d["name"] for d in devices if "name" in d]
            if not dev_ids:
                dev_ids = ["none"]
            
            with self.pipewire_mgr._lock:
                mix_obj = next((m for m in self.pipewire_mgr.mixes if m["id"] == mx), None)
                curr_target = mix_obj.get("target_device", "none") if mix_obj else "none"
                try:
                    curr_idx = dev_ids.index(curr_target)
                    next_idx = (curr_idx + 1) % len(dev_ids)
                except ValueError:
                    next_idx = 0
                
                new_target = dev_ids[next_idx]
                self.pipewire_mgr.update_mix(mx, target_device=new_target)
                res["target_device"] = new_target
                if self.pipewire_mgr.on_external_change_callback:
                    from gi.repository import GLib
                    GLib.idle_add(self.pipewire_mgr.on_external_change_callback)
        elif cmd in ["toggle_channel_link", "toggle_link"]:
            raw_target = req.get("channel_id") or req.get("target") or "mic"
            ch = self._match_channel_id(raw_target)
            curr = self.pipewire_mgr.is_channel_linked(ch)
            new_val = not curr
            self.pipewire_mgr.set_channel_linked(ch, new_val)
            res["channel_id"] = ch
            res["linked"] = new_val
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback, "channel", ch)
        elif cmd in ["set_channel_link", "set_link"]:
            raw_target = req.get("channel_id") or req.get("target") or "mic"
            ch = self._match_channel_id(raw_target)
            val = bool(req.get("linked", True))
            self.pipewire_mgr.set_channel_linked(ch, val)
            res["channel_id"] = ch
            res["linked"] = val
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback, "channel", ch)
        elif cmd in ["get_channel_link", "get_link"]:
            raw_target = req.get("channel_id") or req.get("target") or "mic"
            ch = self._match_channel_id(raw_target)
            res["channel_id"] = ch
            res["linked"] = self.pipewire_mgr.is_channel_linked(ch)
        elif cmd == "get_fx_status":
            raw_target = req.get("channel_id") or "mic"
            ch = self._match_channel_id(raw_target)
            effect_id = req.get("effect_id")
            if effect_id:
                ch_fx = dict(config_manager.get("channel_fx", {}).get(ch, {}))
                master_enabled = bool(ch_fx.get("enabled", True))
                if effect_id.startswith("dsp_"):
                    globally_active = bool(config_manager.get(effect_id, True))
                    chan_active = bool(ch_fx.get(effect_id, globally_active))
                    is_enabled = chan_active and globally_active and master_enabled
                else:
                    chan_ext = dict(ch_fx.get("external_plugins", {}))
                    is_active = bool(chan_ext.get(effect_id, False))
                    globally_ext = dict(config_manager.get("external_plugin_enabled", {}))
                    is_global = bool(globally_ext.get(effect_id, True))
                    try:
                        from .plugins import plugin_scanner
                        from .plugins.fx_chain import FXChainManager
                        plugin_obj = plugin_scanner.get_plugin(effect_id)
                        if plugin_obj is not None:
                            is_global = FXChainManager.is_plugin_globally_enabled(
                                plugin_obj,
                                globally_enabled=globally_ext,
                                active_channel_ids={effect_id} if is_active else set(),
                            )
                    except Exception:
                        pass
                    is_enabled = is_active and is_global and master_enabled
                res["channel_id"] = ch
                res["effect_id"] = effect_id
                res["enabled"] = is_enabled
            else:
                is_enabled = False
                if hasattr(self.pipewire_mgr, "fx_manager"):
                    is_enabled = self.pipewire_mgr.fx_manager.is_fx_enabled(ch)
                res["enabled"] = is_enabled
        elif cmd == "get_channel_fx":
            raw_target = req.get("channel_id") or "mic"
            ch = self._match_channel_id(raw_target)
            ch_fx = dict(config_manager.get("channel_fx", {}).get(ch, {}))
            master_enabled = bool(ch_fx.get("enabled", True))

            builtin_effects = {}
            for effect_key, title, default_val in [
                ("dsp_highpass", "Low-Cut / High-Pass Filter (80 Hz)", True),
                ("dsp_noise_suppression", "AI Noise Suppression (RNNoise)", True),
                ("dsp_noise_gate", "Broadcast Noise Gate", False),
                ("dsp_equalizer", "Parametric Vocal Equalizer", True),
                ("dsp_compressor", "Broadcast Vocal Compressor", True),
                ("dsp_deesser", "Vocal De-Esser", False),
                ("dsp_limiter", "Broadcast Peak Limiter", True),
            ]:
                globally_active = bool(config_manager.get(effect_key, default_val))
                chan_active = bool(ch_fx.get(effect_key, globally_active))
                builtin_effects[effect_key] = {
                    "enabled": chan_active and globally_active,
                    "globally_enabled": globally_active,
                    "title": title
                }

            chan_ext = dict(ch_fx.get("external_plugins", {}))
            globally_ext = dict(config_manager.get("external_plugin_enabled", {}))
            available_ext = []
            try:
                from .plugins import plugin_scanner
                from .plugins.fx_chain import FXChainManager
                all_plugins = plugin_scanner.get_all_plugins()
                hostable = [p for p in all_plugins if FXChainManager.is_plugin_hostable(p)]
                active_ch_ids = FXChainManager.get_active_channel_external_plugin_ids()
                hide_dups = bool(config_manager.get("hide_duplicate_plugin_formats", True))
                deduped, _ = FXChainManager.deduplicate_external_plugins(
                    hostable, keep_ids=active_ch_ids, hide_duplicates=hide_dups
                )
                bundle_counts = FXChainManager.get_bundle_plugin_counts(all_plugins)
                for p in sorted(deduped, key=lambda item: (item.format.value, item.name.lower())):
                    is_global = FXChainManager.is_plugin_globally_enabled(
                        p,
                        globally_enabled=globally_ext,
                        bundle_counts=bundle_counts,
                        active_channel_ids=active_ch_ids,
                    )
                    is_active = bool(chan_ext.get(p.id, False))
                    available_ext.append({
                        "id": p.id,
                        "name": p.name,
                        "category": p.category.value if hasattr(p.category, "value") else str(p.category),
                        "enabled": is_active and is_global,
                        "globally_enabled": is_global
                    })
            except Exception as e:
                log.warning(f"Error fetching hostable external plugins: {e}")

            res["channel_id"] = ch
            res["master_enabled"] = master_enabled
            res["builtin_effects"] = builtin_effects
            res["external_plugins"] = chan_ext
            res["available_external_plugins"] = available_ext
        elif cmd in ["toggle_channel_effect", "set_channel_effect"]:
            raw_target = req.get("channel_id") or "mic"
            ch = self._match_channel_id(raw_target)
            effect_id = req.get("effect_id", "").strip()
            explicit_val = req.get("enabled")

            if not effect_id:
                res["status"] = "error"
                res["error"] = "Missing effect_id"
            else:
                all_fx = dict(config_manager.get("channel_fx", {}))
                ch_fx = dict(all_fx.get(ch, {}))
                
                if effect_id.startswith("dsp_"):
                    curr_val = bool(ch_fx.get(effect_id, config_manager.get(effect_id, True)))
                    new_val = (not curr_val) if explicit_val is None else bool(explicit_val)
                    ch_fx[effect_id] = new_val
                else:
                    ext_plugins = dict(ch_fx.get("external_plugins", {}))
                    curr_val = bool(ext_plugins.get(effect_id, False))
                    new_val = (not curr_val) if explicit_val is None else bool(explicit_val)
                    ext_plugins[effect_id] = new_val
                    ch_fx["external_plugins"] = ext_plugins

                # If turning on an effect and channel rack master bypass was off, activate master
                if new_val and not ch_fx.get("enabled", True):
                    ch_fx["enabled"] = True

                all_fx[ch] = ch_fx
                config_manager.set("channel_fx", all_fx, immediate=True)

                if hasattr(self.pipewire_mgr, "reload_channel_fx"):
                    self.pipewire_mgr.reload_channel_fx(ch)

                if self.pipewire_mgr.on_external_change_callback:
                    from gi.repository import GLib
                    GLib.idle_add(self.pipewire_mgr.on_external_change_callback)

                res["channel_id"] = ch
                res["effect_id"] = effect_id
                res["enabled"] = new_val
                res["master_enabled"] = ch_fx.get("enabled", True)
        elif cmd == "toggle_fx":
            raw_target = req.get("channel_id") or "mic"
            ch = self._match_channel_id(raw_target)
            is_enabled = False
            if hasattr(self.pipewire_mgr, "fx_manager"):
                ch_fx = dict(config_manager.get("channel_fx", {}).get(ch, {}))
                curr_enabled = ch_fx.get("enabled", True)
                new_val = not curr_enabled
                ch_fx["enabled"] = new_val
                all_fx = dict(config_manager.get("channel_fx", {}))
                all_fx[ch] = ch_fx
                config_manager.set("channel_fx", all_fx, immediate=True)
                if hasattr(self.pipewire_mgr, "reload_channel_fx"):
                    self.pipewire_mgr.reload_channel_fx(ch)
                else:
                    if not new_val:
                        self.pipewire_mgr.fx_manager.stop_fx_node(ch)
                    else:
                        self.pipewire_mgr.fx_manager.ensure_fx_node(ch)
                is_enabled = self.pipewire_mgr.fx_manager.is_fx_enabled(ch)
            res["enabled"] = is_enabled
            if self.pipewire_mgr.on_external_change_callback:
                from gi.repository import GLib
                GLib.idle_add(self.pipewire_mgr.on_external_change_callback)
        elif cmd == "list_profiles":
            res["profiles"] = self.profile_mgr.list_profiles() if self.profile_mgr else []
            res["active_profile"] = self.profile_mgr.get_active_profile() if self.profile_mgr else ""
        elif cmd == "get_active_profile":
            res["active_profile"] = self.profile_mgr.get_active_profile() if self.profile_mgr else ""
        elif cmd in ["switch_profile", "load_profile"]:
            name = str(req.get("name") or "").strip()
            if not name:
                res["status"] = "error"
                res["error"] = "Missing profile name"
            elif not self.profile_mgr:
                res["status"] = "error"
                res["error"] = "ProfileManager unavailable"
            else:
                ok, msg = self.profile_mgr.load_profile(
                    name,
                    pipewire_mgr=self.pipewire_mgr,
                    hardware_mgr=self.hardware_mgr,
                    ducking_engine=self.ducking_engine,
                )
                res["status"] = "ok" if ok else "error"
                res["message"] = msg
                res["active_profile"] = self.profile_mgr.get_active_profile()
                if ok and self.app:
                    try:
                        from gi.repository import GLib
                        def _refresh_ui():
                            win = getattr(self.app.props, "active_window", None)
                            if win and hasattr(win, "refresh_after_profile_change"):
                                win.refresh_after_profile_change()
                            return False
                        GLib.idle_add(_refresh_ui)
                    except Exception:
                        pass
        elif cmd == "save_profile":
            name = str(req.get("name") or "").strip()
            desc = str(req.get("description") or "").strip()
            if not name:
                res["status"] = "error"
                res["error"] = "Missing profile name"
            elif not self.profile_mgr:
                res["status"] = "error"
                res["error"] = "ProfileManager unavailable"
            else:
                ok, msg = self.profile_mgr.save_profile(
                    name,
                    pipewire_mgr=self.pipewire_mgr,
                    hardware_mgr=self.hardware_mgr,
                    ducking_engine=self.ducking_engine,
                    description=desc,
                )
                res["status"] = "ok" if ok else "error"
                res["message"] = msg
                res["active_profile"] = self.profile_mgr.get_active_profile()
        elif cmd == "delete_profile":
            name = str(req.get("name") or "").strip()
            if not name:
                res["status"] = "error"
                res["error"] = "Missing profile name"
            elif not self.profile_mgr:
                res["status"] = "error"
                res["error"] = "ProfileManager unavailable"
            else:
                ok, msg = self.profile_mgr.delete_profile(name)
                res["status"] = "ok" if ok else "error"
                res["message"] = msg
                res["active_profile"] = self.profile_mgr.get_active_profile()
        elif cmd == "get_ducking_state":
            if self.ducking_engine:
                res["ducking"] = self.ducking_engine.get_live_status()
            else:
                res["ducking"] = dict(config_manager.get("audio_ducking", {}) or {})
        elif cmd == "set_ducking_enabled":
            enabled = bool(req.get("enabled", False))
            if self.ducking_engine:
                self.ducking_engine.set_enabled(enabled)
                res["ducking"] = self.ducking_engine.get_live_status()
            else:
                cfg = dict(config_manager.get("audio_ducking", {}) or {})
                cfg["enabled"] = enabled
                config_manager.set("audio_ducking", cfg, immediate=True)
                res["ducking"] = cfg
        elif cmd == "toggle_ducking":
            if self.ducking_engine:
                self.ducking_engine.toggle_enabled()
                res["ducking"] = self.ducking_engine.get_live_status()
            else:
                cfg = dict(config_manager.get("audio_ducking", {}) or {})
                cfg["enabled"] = not bool(cfg.get("enabled", False))
                config_manager.set("audio_ducking", cfg, immediate=True)
                res["ducking"] = cfg
        elif cmd == "update_ducking_config":
            updates = req.get("config") if isinstance(req.get("config"), dict) else {
                k: v for k, v in req.items() if k != "command"
            }
            if self.ducking_engine:
                self.ducking_engine.update_config(updates, save=True)
                res["ducking"] = self.ducking_engine.get_live_status()
            else:
                cfg = dict(config_manager.get("audio_ducking", {}) or {})
                cfg.update(updates)
                config_manager.set("audio_ducking", cfg, immediate=True)
                res["ducking"] = cfg
        elif cmd == "get_view_mode":
            mode = "full"
            if self.app:
                win = getattr(self.app.props, "active_window", None)
                if win and hasattr(win, "compact_window") and win.compact_window and win.compact_window.is_visible():
                    mode = "compact"
            res["mode"] = mode
        elif cmd == "toggle_compact_mode":
            if self.app:
                from gi.repository import GLib
                def _do_toggle():
                    win = getattr(self.app.props, "active_window", None)
                    if win and hasattr(win, "_enter_compact_mode") and hasattr(win, "_restore_from_compact"):
                        if win.compact_window and win.compact_window.is_visible():
                            win._restore_from_compact()
                        else:
                            win._enter_compact_mode()
                    return False
                GLib.idle_add(_do_toggle)
            res["status"] = "ok"
        else:
            res["status"] = "unknown_command"

        return res

    def _handle_client(self, conn):
        try:
            conn.settimeout(10.0)
            buf = bytearray()
            while self.running:
                try:
                    chunk = conn.recv(8192)
                except socket.timeout:
                    continue
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break

                if not chunk:
                    break

                buf.extend(chunk)
                while b"\n" in buf:
                    nl_idx = buf.index(b"\n")
                    raw_line = bytes(buf[:nl_idx]).strip()
                    del buf[: nl_idx + 1]
                    if not raw_line:
                        continue
                    try:
                        req = json.loads(raw_line.decode("utf-8", errors="replace"))
                        res = self._process_command(req)
                        conn.sendall((json.dumps(res) + "\n").encode("utf-8"))
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    except Exception as e:
                        log.error(f"[WaveController.IPC] Command processing error: {e}", exc_info=True)
                        try:
                            conn.sendall(json.dumps({"status": "error", "error": str(e)}).encode("utf-8") + b"\n")
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            return

                # Handle one-shot payloads without newline
                if buf and b"{" in buf and b"}" in buf:
                    try:
                        req = json.loads(buf.decode("utf-8").strip())
                        res = self._process_command(req)
                        conn.sendall((json.dumps(res) + "\n").encode("utf-8"))
                        buf.clear()
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        pass
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
