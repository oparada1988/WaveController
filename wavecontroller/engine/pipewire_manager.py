import os
import re
import json
import subprocess
import threading
import time
from gi.repository import GLib

from .config_manager import config_manager
from wavecontroller.engine.graph.process_classifier import (
    KNOWN_AUDIO_BINARIES,
    get_known_audio_applications,
    GENERIC_COMPATIBILITY_RUNNERS,
    DEDICATED_NON_GAME_BINARIES,
    _word_match,
    _get_steam_manifests_map,
    get_match_tokens,
    get_active_port_metadata_map,
    invalidate_port_metadata_cache,
    is_game_app_or_channel,
    port_matches_tokens,
    score_port_match,
    resolve_pid_game_metadata,
    resolve_steam_app_id,
    resolve_steam_game_icon,
    sync_installed_steam_icons_async,
)
from wavecontroller.engine.routing.source_manager import MicrophoneSourceManager
from wavecontroller.engine.routing.sink_manager import SubmixSinkManager
from wavecontroller.engine.plugins.fx_chain import fx_manager
from wavecontroller.engine.pw_control_client import pw_control
from wavecontroller.utils.logger import get_logger
from wavecontroller.utils.pipewire_utils import (
    invalidate_pw_dump_cache,
    pw_create_adapter_node,
    pw_delete_metadata,
    pw_destroy_global,
    pw_get_metadata,
    pw_link_ports,
    pw_list_links_map,
    pw_list_ports,
    pw_ping,
    pw_set_metadata,
    pw_unlink_ports,
    safe_pw_dump,
)

log = get_logger("PipeWireManager")

ROUTE_GUARD_METADATA_KEY = "wavecontroller.route_guard"
_ROUTE_GUARD_GENERIC_TOKENS = frozenset({
    "music", "audio", "sound", "video", "media", "playback",
    "chromium", "webrtc", "webrtc voiceengine", "webrtc_voiceengine", "webrtc_audio_sink",
    "stream", "client", "player", "companion", "app", "game", "assistant",
    "desktop", "system", "browser", "chat", "voice", "mic", "microphone",
    "input", "output", "sink", "source", "default", "unknown",
    "alsa", "pipewire", "pulse", "pulseaudio", "pavucontrol",
})

class PipeWireManager:
    """
    High-performance PipeWire manager with stream node caching, debounced
    asynchronous volume dispatch, bidirectional sync with Volume Controller Plus,
    and automatic configuration persistence to ~/.config/WaveController/config.json.
    """
    
    DEFAULT_CHANNELS = [
        {"id": "mic", "name": "Microphone", "type": "source", "icon": "audio-input-microphone-symbolic", "default_vol": 80, "sync_meter": False}
    ]

    DEFAULT_MIXES = [
        {"id": "personal", "name": "Personal Mix", "subtitle": "1 output", "icon": "personal-symbolic", "color": "#3db356", "type": "sink"}
    ]

    DEFAULT_APP_MAPPINGS = {
        "mic": ["System capture"]
    }

    _resume_mute_shield: bool = False
    _is_sleeping: bool = False
    fx_manager = fx_manager

    def __init__(self, hardware_mgr=None):
        self.hardware_mgr = hardware_mgr
        saved_channels = config_manager.get("channels", None)
        saved_mixes = config_manager.get("mixes", None)
        saved_apps = config_manager.get("assigned_apps", None)
        saved_states = config_manager.get("channel_states", None)
        saved_masters = config_manager.get("channel_master_states", None)
        saved_mix_states = config_manager.get("mix_states", None)
        first_run_done = config_manager.get("first_run_completed", False)
        has_saved_channels = saved_channels is not None and len(saved_channels) > 0

        if not first_run_done and not has_saved_channels:
            self.channels = []
            self.mixes = []
            self.assigned_apps = {}
            self.channel_states = {}
            self.channel_master_states = {}
            self.mix_states = {}
        else:
            self.channels = list(saved_channels) if saved_channels is not None else list(self.DEFAULT_CHANNELS)
            self.mixes = list(saved_mixes) if saved_mixes is not None else list(self.DEFAULT_MIXES)
            self.assigned_apps = dict(saved_apps) if saved_apps is not None else dict(self.DEFAULT_APP_MAPPINGS)
            self.channel_states = dict(saved_states) if saved_states is not None else {}
            self.channel_master_states = dict(saved_masters) if saved_masters is not None else {}
            self.mix_states = dict(saved_mix_states) if saved_mix_states is not None else {}
        self.output_devices = []
        self.selected_monitor_device = config_manager.get("default_output_device", None)
        if self.selected_monitor_device and "wavecontroller" in str(self.selected_monitor_device).lower():
            self.selected_monitor_device = None
        self.default_input_device = config_manager.get("default_input_device", "")
        if not self.default_input_device:
            for ch in self.channels:
                if ch.get("type") == "source" or ch.get("id") in ("mic", "elgato_wave_xlr"):
                    apps = self.assigned_apps.get(ch["id"], [])
                    if apps:
                        self.default_input_device = apps[-1] if len(apps) > 1 else apps[0]
                    break
        self.running = False
        self._lock = threading.RLock()
        self._virtual_nodes_lock = threading.RLock()
        self.fx_manager = fx_manager
        
        # High-Performance Node Cache & Volume Dispatch Queue
        self._node_cache = {} # {app_name_lower: [node_id, ...]}
        self._last_cache_time = 0.0
        self._volume_queue = {} # {channel_id: (volume_pct, is_muted)}
        self._submix_volume_queue = {} # {(channel_id, mix_id): (volume_pct, is_muted)}
        self._mix_volume_queue = {} # {mix_id: (volume_pct, is_muted)}
        self._volume_event = threading.Event()
        self._worker_thread = None
        self._sync_thread = None
        self._submix_procs = {} # {(channel_id, mix_id): subprocess.Popen}
        self._submix_node_ids = {} # {(channel_id, mix_id): [node_id, ...]}
        self._mix_node_ids_cache = {} # {mix_id: [node_id, ...]}
        self._in_flight_nodes = set()
        self._pending_node_dispatches = {}
        self._last_dispatched_node_vol = {} # {node_id_str: (gain_rounded, is_muted)}
        self._ducking_multipliers = {} # {(channel_id, canon_mix): float in (0.0..1.0]}
        self._unmuted_mix_sink_ids = set()
        self._proc_apps_cache = []
        self._proc_apps_cache_ts = 0.0
        self._bound_stream_nodes = set()
        self._bound_unassigned_nodes = set()   # tracks unassigned streams bound to physical fallback
        self._external_change_listeners = []
        self._is_sleeping = False
        self._resume_mute_shield = False
        self.peak_monitor = None
        self._pw_links_cache = {}
        self._pw_links_cache_ts = 0.0
        self._pw_links_lock = threading.Lock()
        self._last_route_guard_json = None
        self._route_guard_lock = threading.Lock()
        self._stream_watch_timer = None
        self._stream_watch_timer_lock = threading.Lock()
        self._stream_watch_reconcile_lock = threading.Lock()
        self._unassigned_sync_lock = threading.Lock()
        self._fx_reload_guard = threading.Lock()
        self._fx_reload_active = set()
        self._fx_reload_pending = set()
        self._fx_reload_debounce_sec = 0.12

        # Dedicated Isolated Routing Sub-Managers
        self.source_manager = MicrophoneSourceManager(self, hardware_mgr=self.hardware_mgr)
        self.sink_manager = SubmixSinkManager(self)

        self._init_default_states()

    def set_peak_monitor(self, peak_mon):
        """Links the active MultiChannelPeakMonitor instance for real-time <25ms reactive metering."""
        self.peak_monitor = peak_mon

    def add_external_change_listener(self, cb):
        """Registers a listener callback for external IPC or hardware volume/mix changes."""
        if not hasattr(self, "_external_change_listeners"):
            self._external_change_listeners = []
        if cb and cb not in self._external_change_listeners:
            self._external_change_listeners.append(cb)

    def remove_external_change_listener(self, cb):
        """Unregisters an external change listener callback."""
        if hasattr(self, "_external_change_listeners") and cb in self._external_change_listeners:
            self._external_change_listeners.remove(cb)

    def dispatch_external_change(self, target_type=None, target_id=None, value=None):
        """Dispatches an external change event to all registered listeners on the GTK main loop."""
        for cb in list(getattr(self, "_external_change_listeners", [])):
            try:
                cb(target_type, target_id, value)
            except TypeError:
                try:
                    cb()
                except Exception as e:
                    log.error(f"[WaveController] Error dispatching to external change listener: {e}")
            except Exception as e:
                log.error(f"[WaveController] Error dispatching to external change listener: {e}")
        return False

    @property
    def on_external_change_callback(self):
        return self.dispatch_external_change

    @on_external_change_callback.setter
    def on_external_change_callback(self, cb):
        if cb is not None:
            self.add_external_change_listener(cb)

    def _notify_peak_monitor_refresh(self):
        """Immediately signals the peak monitor to attach to newly assigned or modified streams (<25ms)."""
        pm = getattr(self, "peak_monitor", None)
        if pm and hasattr(pm, "trigger_refresh"):
            pm.trigger_refresh()

    def _save_state_to_config(self, immediate: bool = False):
        """Persists current channels, mixes, assigned apps, and channel states."""
        with self._lock:
            data = {
                "channels": self.channels,
                "mixes": self.mixes,
                "assigned_apps": self.assigned_apps,
                "channel_states": self.channel_states,
                "channel_master_states": self.channel_master_states,
                "mix_states": self.mix_states
            }
            config_manager.update(data, immediate=immediate)
        
    def _init_default_states(self):
        # Sanitize any legacy channel or mix IDs containing invalid PipeWire characters (e.g. colons ':')
        used_ch_ids = set()
        for ch in self.channels:
            old_id = str(ch.get("id", ""))
            clean_id = re.sub(r'[^a-z0-9_]+', '_', old_id.lower()).strip('_') or "ch"
            if clean_id != old_id:
                while clean_id in used_ch_ids:
                    clean_id = f"{clean_id}_1"
                ch["id"] = clean_id
                if old_id in self.assigned_apps and clean_id not in self.assigned_apps:
                    self.assigned_apps[clean_id] = self.assigned_apps.pop(old_id)
                if old_id in self.channel_states and clean_id not in self.channel_states:
                    self.channel_states[clean_id] = self.channel_states.pop(old_id)
                if old_id in self.channel_master_states and clean_id not in self.channel_master_states:
                    self.channel_master_states[clean_id] = self.channel_master_states.pop(old_id)
            used_ch_ids.add(ch["id"])

        # Query real initial mic volume
        init_mic_vol, init_mic_muted = self._query_system_source_status()
        mic_vol = init_mic_vol if init_mic_vol is not None else 80
        mic_muted = init_mic_muted if init_mic_muted is not None else False

        for mx in self.mixes:
            mx_id = mx["id"]
            if mx_id not in self.mix_states:
                self.mix_states[mx_id] = {"volume": 100, "muted": False}

        valid_ch_ids = {ch["id"] for ch in self.channels}
        self.assigned_apps = {k: v for k, v in self.assigned_apps.items() if k in valid_ch_ids}
        self.channel_states = {k: v for k, v in self.channel_states.items() if k in valid_ch_ids}
        self.channel_master_states = {k: v for k, v in self.channel_master_states.items() if k in valid_ch_ids}

        for ch in self.channels:
            ch_id = ch["id"]
            if ch_id not in self.channel_master_states:
                self.channel_master_states[ch_id] = {
                    "volume": mic_vol if ch_id == "mic" else ch.get("default_vol", 80),
                    "muted": False
                }
            if ch_id not in self.channel_states:
                self.channel_states[ch_id] = {}
            if ch_id not in self.assigned_apps:
                self.assigned_apps[ch_id] = []
            for mx in self.mixes:
                mx_id = mx["id"]
                if mx_id not in self.channel_states[ch_id]:
                    self.channel_states[ch_id][mx_id] = {
                        "volume": mic_vol if ch_id == "mic" else ch.get("default_vol", 80),
                        "muted": False,
                        "linked": True
                    }
            # Upgrade generic icons & game metadata for saved application/game channels
            if ch.get("type") in ("app", "sink"):
                if ch.get("icon") in (
                    "", None, "audio-x-generic-symbolic", "audio-x-generic",
                    "applications-multimedia-symbolic", "input-gaming-symbolic",
                    "application-default-icon"
                ):
                    new_ic = self.resolve_icon_for_app(ch.get("name", ""))
                    if new_ic and new_ic not in ("audio-x-generic-symbolic", "audio-card-symbolic"):
                        ch["icon"] = new_ic
                    else:
                        for assigned_app in self.assigned_apps.get(ch_id, []):
                            new_ic = self.resolve_icon_for_app(assigned_app)
                            if new_ic and new_ic not in ("audio-x-generic-symbolic", "audio-card-symbolic"):
                                ch["icon"] = new_ic
                                break
                if not ch.get("category"):
                    ic_val = str(ch.get("icon", ""))
                    s_aid = str(ch.get("steam_app_id", ""))
                    if not s_aid and ic_val.startswith("steam_icon_"):
                        s_aid = ic_val.replace("steam_icon_", "").strip()
                    if not s_aid:
                        s_aid = resolve_steam_app_id(ch.get("name", ""))
                        if not s_aid:
                            for assigned_app in self.assigned_apps.get(ch_id, []):
                                s_aid = resolve_steam_app_id(assigned_app)
                                if s_aid:
                                    break
                    if s_aid:
                        ch["steam_app_id"] = s_aid
                    if is_game_app_or_channel(
                        name=ch.get("name", ""),
                        steam_app_id=s_aid,
                        category=ch.get("category", ""),
                        icon=ic_val,
                    ):
                        ch["category"] = "game"
        self._save_state_to_config(immediate=False)
        sync_installed_steam_icons_async()

    def _query_system_source_status(self):
        if hasattr(self, "source_manager") and self.source_manager:
            return self.source_manager.get_system_source_status()
        return None, None

    def start(self):
        # Session startup: clean up any orphaned background pw-loopbacks from past crashed sessions
        try:
            subprocess.run(["pkill", "-f", "pw-loopback.*WaveController_submix_"], stderr=subprocess.DEVNULL)
            time.sleep(0.05)
        except Exception:
            pass

        self.running = True
        pw_control.add_event_callback(self._on_pw_control_event)
        if pw_control.start(wait_ready_s=1.5):
            log.info("[WaveController.PipeWire] Native libpipewire control plane active (zero-fork mode).")
        self.fx_manager.set_recovery_callback(
            lambda ch_id: threading.Thread(
                target=self._sync_channel_audio_routing,
                kwargs={"channel_id": ch_id},
                daemon=True,
            ).start()
        )
        self.refresh_devices()
        self._ensure_virtual_mix_nodes()
        self._publish_wireplumber_route_guard(force=True)
        self._refresh_node_cache()
        self.apply_pipewire_quantum()
        self._ensure_client_streams_unity_volume()
        
        # 1. Volume dispatch worker
        self._worker_thread = threading.Thread(target=self._volume_worker_loop, daemon=True)
        self._worker_thread.start()

        # 2. External volume sync poller (Syncs Volume Controller Plus on Stream Deck +)
        self._sync_thread = threading.Thread(target=self._external_sync_loop, daemon=True)
        self._sync_thread.start()

        # 3. Real-time new-stream watcher (reacts to new app audio streams within ms,
        # instead of waiting for the periodic poll in _external_sync_loop to notice them)
        self._stream_watch_proc = None
        self._stream_watch_thread = threading.Thread(target=self._realtime_stream_watch_loop, daemon=True)
        self._stream_watch_thread.start()

    def apply_pipewire_quantum(self, quantum=None) -> bool:
        """Applies the configured system-wide PipeWire processing quantum."""
        if quantum is None:
            quantum = config_manager.get("pipewire_quantum", 512)
        try:
            quantum = int(quantum)
        except (TypeError, ValueError):
            return False
        if quantum not in (64, 128, 256, 512, 1024):
            return False

        min_q = min(128, quantum)
        pw_set_metadata("settings", 0, "clock.min-quantum", str(min_q))
        ok = pw_set_metadata("settings", 0, "clock.quantum", str(quantum))
        pw_set_metadata("settings", 0, "clock.force-quantum", str(quantum))
        if ok:
            config_manager.set("pipewire_quantum", quantum, immediate=True)
            log.info(f"[WaveController.PipeWire] Set global quantum to {quantum} frames (force-quantum locked)")
            return True
        log.warning(f"[WaveController.PipeWire] Failed to set global quantum to {quantum} frames")
        return False

    def _ensure_virtual_mix_nodes(self, sync_routing: bool = True):
        """Runs virtual-node reconciliation as a single PipeWire transaction."""
        with self._virtual_nodes_lock:
            self._synchronize_virtual_mix_nodes(sync_routing=sync_routing)

    def _synchronize_virtual_mix_nodes(self, sync_routing: bool = True):
        """
        Synchronizes PipeWire virtual audio nodes strictly with currently configured mixes.
        Prunes any stale/orphan WaveController virtual devices and provisions only active Source/Sink nodes.
        """
        with self._lock:
            mixes_copy = list(self.mixes)
            channels_copy = list(self.channels)

        needed_nodes = {}
        for m in mixes_copy:
            m_id = m["id"]
            m_name = m["name"]
            m_type = m.get("type", "source")

            if m_id == "personal" or m_type == "sink":
                node_name = f"WaveController_{m_id}_Sink"
                needed_nodes[node_name] = (f"WaveController {m_name} (Sink)", "Audio/Sink", True)
            else:
                node_name = f"WaveController_{m_id}_Source"
                # Audio/Source/Virtual (not Audio/Duplex) so GNOME/OBS list it as input-only, not also as an output
                needed_nodes[node_name] = (f"WaveController {m_name}", "Audio/Source/Virtual", False)

        # Provision dedicated pre-fader virtual ingestion nodes ONLY for exposed Group Channels
        for ch in channels_copy:
            ch_id = ch["id"]
            ch_type = ch.get("type", "sink")
            if ch_type == "source":
                continue
            if ch.get("expose_sink", False):
                ch_name = ch.get("name", ch_id)
                node_name = f"WaveController_Channel_{ch_id}"
                # Exposed virtual sound card for Group Channels (visible in GNOME Settings and app pickers)
                needed_nodes[node_name] = (f"WaveController {ch_name} (Sink)", "Audio/Sink", False)

        existing_active_names = set()
        try:
            data = safe_pw_dump()
            valid_submix_names = set()
            for ch in channels_copy:
                for mx in mixes_copy:
                    valid_submix_names.add(f"WaveController_submix_{ch['id']}_{mx['id']}")

            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                n_name = props.get("node.name", "")
                n_desc = props.get("node.description", "")
                if "WaveController_submix_" in n_name:
                    sub_clean = n_name.replace("input.", "").replace("output.", "")
                    if sub_clean not in valid_submix_names:
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
                elif "WaveController_fx_" in n_name:
                    # Live pre-fader DSP filter nodes are owned by FXChainManager, never prune here
                    continue
                elif n_name.startswith("WaveController_") or n_desc.startswith("WaveController "):
                    if n_name not in needed_nodes:
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
                    elif props.get("media.class") != needed_nodes[n_name][1]:
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
                    elif (str(props.get("node.hidden", False)).lower() in ("true", "1")) != needed_nodes[n_name][2]:
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
                    elif n_desc != needed_nodes[n_name][0]:
                        # Description changed! Destroy stale node so it is recreated with updated description
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
                    elif n_name in existing_active_names:
                        # Duplicate node with identical name already tracked! Destroy duplicate to ensure strict 1:1 node cardinality
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
                    else:
                        existing_active_names.add(n_name)
        except Exception:
            pass

        # 1. Provision any missing needed nodes
        nodes_created = False
        for node_name, node_tuple in needed_nodes.items():
            desc = node_tuple[0]
            media_class = node_tuple[1]
            is_hidden = node_tuple[2]
            if node_name not in existing_active_names:
                if not pw_create_adapter_node(
                    node_name=node_name,
                    description=desc,
                    media_class=media_class,
                    node_hidden=is_hidden,
                ):
                    log.error(f"[WaveController.PipeWire] Failed to create node '{node_name}'")
                    continue
                nodes_created = True

        if nodes_created:
            # PipeWire registers adapter ports asynchronously. Verify the nodes
            # before synchronizing links, otherwise the first sync silently sees
            # no Personal/Chat targets and leaves the submixes disconnected.
            registered = {}
            for _ in range(10):
                try:
                    data = safe_pw_dump(force_refresh=True)
                    registered = {}
                    for obj in data:
                        name = obj.get("info", {}).get("props", {}).get("node.name")
                        if name in needed_nodes:
                            registered.setdefault(name, []).append(obj.get("id"))
                    if all(len(registered.get(name, [])) == 1 for name in needed_nodes):
                        break
                except Exception:
                    pass
                time.sleep(0.05)

            missing = sorted(name for name in needed_nodes if not registered.get(name))
            if missing:
                log.error(f"[WaveController.PipeWire] Required virtual nodes did not register: {', '.join(missing)}")

            # A stale or concurrent PipeWire registration must not leave two
            # same-named devices for routing/default selection to disagree on.
            for name, node_ids in registered.items():
                for node_id in sorted(node_id for node_id in node_ids if node_id is not None)[1:]:
                    pw_destroy_global(node_id)

        with self._lock:
            self._mix_node_ids_cache.clear()

        # Real-time synchronization of PipeWire port connections (pw-link)
        if sync_routing:
            self._sync_channel_audio_routing()

        self._apply_configured_system_defaults()

        # Enforce all configured volumes to override stale WirePlumber state on startup
        with self._lock:
            for ch in self.channels:
                ch_id = ch["id"]
                st_dict = self.channel_states.get(ch_id, {})
                for mx_id, st in st_dict.items():
                    if self.is_channel_mix_enabled(ch_id, mx_id):
                        self._submix_volume_queue[(ch_id, mx_id)] = (st.get("volume", 100), st.get("muted", False))
            for mx in self.mixes:
                mx_id = mx["id"]
                st = self.mix_states.get(mx_id, {})
                self._mix_volume_queue[mx_id] = (st.get("volume", 100), st.get("muted", False))
            self._volume_event.set()

    def stop(self):
        self.running = False
        self._volume_event.set()
        self._clear_wireplumber_route_guard()

        timer_lock = getattr(self, "_stream_watch_timer_lock", None)
        if timer_lock is not None:
            with timer_lock:
                timer = getattr(self, "_stream_watch_timer", None)
                if timer is not None:
                    timer.cancel()
                    self._stream_watch_timer = None

        proc = getattr(self, "_stream_watch_proc", None)
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=0.3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=0.2)
                except Exception:
                    pass

        # 1. Gracefully reconnect all active app streams back to physical default audio sink
        try:
            out_ports = pw_list_ports("out", with_ids=False)
            in_ports = pw_list_ports("in", with_ids=False)

            # Determine default physical playback ports
            from wavecontroller.engine.graph.stream_resolver import (
                device_target_matches,
                is_physical_output_port,
                normalize_device_target,
            )
            default_phys_in = []
            target_device = self.selected_monitor_device or ""
            clean_target = normalize_device_target(target_device)

            if clean_target and clean_target != "none":
                for p in in_ports:
                    if is_physical_output_port(p) and ":playback_" in p and device_target_matches(clean_target, p):
                        default_phys_in.append(p)

            if not default_phys_in:
                # Fallback to any active physical sink ports (ALSA or BlueZ)
                default_phys_in = [p for p in in_ports if is_physical_output_port(p) and ":playback_" in p][:2]

            if default_phys_in:
                for ch in self.channels:
                    ch_type = ch.get("type", "sink")
                    if ch_type in ("app", "sink", "group") or (ch_type != "source" and not any(k in ch["id"].lower() for k in ("mic", "fefine", "microphone", "input", "capture"))):
                        ch_out = []
                        assigned = self.get_assigned_apps(ch["id"])
                        for app in assigned:
                            app_low = app.lower()
                            for p in out_ports:
                                if p.startswith("output.WaveController_") or p.startswith("WaveController_"):
                                    continue
                                p_low = p.lower()
                                if (app_low in p_low or p_low.startswith(app_low)) and ":output_" in p:
                                    ch_out.append(p)
                        if ch_out:
                            self._link_stereo_ports(ch_out, default_phys_in, unlink=False)
        except Exception:
            pass

        # 2. Cleanly terminate and reap all submix loopback processes
        with self._lock:
            procs_to_reap = list(self._submix_procs.values())
            self._submix_procs.clear()
            self._submix_node_ids.clear()
            self._submix_volume_queue.clear()
            self._mix_node_ids_cache.clear()
            self._mix_volume_queue.clear()
            self._last_dispatched_node_vol.clear()
            self._ducking_multipliers.clear()
            self._unmuted_mix_sink_ids.clear()

        for p in procs_to_reap:
            try:
                p.terminate()
                p.wait(timeout=0.2)
            except Exception:
                try:
                    p.kill()
                    p.wait(timeout=0.1)
                except Exception:
                    pass

        # Stop any running DSP FX filter chains
        try:
            self.fx_manager.stop_all()
        except Exception:
            pass


        # 3. Destroy virtual mixing and per-channel ingestion sink nodes
        try:
            data = safe_pw_dump()
            phys_sink_id = None
            phys_source_id = None

            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    media_class = props.get("media.class", "")
                    n_name = props.get("node.name", "")
                    obj_id = obj.get("id")

                    # Destroy WaveController virtual nodes so PipeWire falls back to physical devices
                    if n_name.startswith("WaveController_Channel_") or n_name.startswith("WaveController_") or n_name.startswith("input.WaveController_") or n_name.startswith("output.WaveController_"):
                        if obj_id:
                            pw_destroy_global(obj_id)
                    elif media_class == "Audio/Sink" and (n_name.startswith("alsa_output.") or props.get("device.api") == "alsa"):
                        if not phys_sink_id or "elgato" in n_name.lower() or "wave" in n_name.lower():
                            phys_sink_id = obj_id
                    elif media_class == "Audio/Source" and (n_name.startswith("alsa_input.") or props.get("device.api") == "alsa"):
                        if not phys_source_id or "elgato" in n_name.lower() or "wave" in n_name.lower():
                            phys_source_id = obj_id

            # 4. Restore system default audio sink and source back to physical hardware
            if phys_sink_id:
                subprocess.run(["wpctl", "set-default", str(phys_sink_id)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if phys_source_id:
                subprocess.run(["wpctl", "set-default", str(phys_source_id)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            # 5. Clear all target.object and target.node metadata bindings on active streams
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    if props.get("media.class") == "Stream/Output/Audio":
                        nid = str(obj["id"])
                        pw_delete_metadata("default", nid, "target.object")
                        pw_delete_metadata("default", nid, "target.node")
        except Exception:
            pass

        try:
            pw_control.remove_event_callback(self._on_pw_control_event)
            pw_control.stop()
        except Exception:
            pass

    def engage_resume_mute_shield(self):
        """
        Engages the Resume Mute Shield before system suspend.
        Mutes PipeWire virtual mix sinks, physical hardware audio endpoints,
        and ALSA controls to prevent feedback bursts and 100% volume squeals on wake.
        """
        log.info("[WaveController.PipeWire] Engaging Resume Mute Shield...")
        self._resume_mute_shield = True

        # Pre-mute ALSA hardware controls if present
        for card in ("XLR", "Wave:3", "Wave:1", "Neo", "2", "3"):
            try:
                subprocess.run(["amixer", "-c", card, "sset", "Mic", "mute"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["amixer", "-c", card, "sset", "PCM", "mute"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                n_name = props.get("node.name", "")
                media_class = props.get("media.class", "")
                obj_id = obj.get("id")
                if not obj_id:
                    continue

                # Mute virtual mix sinks
                if n_name.startswith("WaveController_") and n_name.endswith("_Sink"):
                    try:
                        subprocess.run(["wpctl", "set-mute", str(obj_id), "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass

                # Mute physical Elgato audio endpoints or ALSA sinks/sources
                is_alsa = props.get("device.api") == "alsa" or n_name.startswith("alsa_")
                is_elgato = is_alsa and ("elgato" in n_name.lower() or "0fd9" in n_name.lower() or any(k in n_name.lower() for k in ("wave_xlr", "wave:3", "wave:1", "wave_neo")))
                if is_elgato or (is_alsa and media_class in ("Audio/Sink", "Audio/Source")):
                    try:
                        subprocess.run(["wpctl", "set-mute", str(obj_id), "1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass
        except Exception as e:
            log.warning(f"[WaveController.PipeWire] Error engaging resume mute shield: {e}")

    def release_resume_mute_shield(self):
        """
        Releases the Resume Mute Shield once hardware registers and routing are safely restored.
        Unmutes virtual mix sinks and physical endpoints back to their user-configured state.
        """
        if not getattr(self, "_resume_mute_shield", False):
            return
        log.info("[WaveController.PipeWire] Releasing Resume Mute Shield: restoring audio endpoints...")
        self._resume_mute_shield = False

        # Unmute ALSA hardware controls
        for card in ("XLR", "Wave:3", "Wave:1", "Neo", "2", "3"):
            try:
                subprocess.run(["amixer", "-c", card, "sset", "Mic", "unmute"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["amixer", "-c", card, "sset", "PCM", "unmute"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass

        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                n_name = props.get("node.name", "")
                media_class = props.get("media.class", "")
                obj_id = obj.get("id")
                if not obj_id:
                    continue

                if n_name.startswith("WaveController_") and n_name.endswith("_Sink"):
                    m_id = n_name.replace("WaveController_", "").replace("_Sink", "")
                    mix_muted = self.mix_states.get(m_id, {}).get("muted", False)
                    try:
                        subprocess.run(["wpctl", "set-mute", str(obj_id), "1" if mix_muted else "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass

                is_alsa = props.get("device.api") == "alsa" or n_name.startswith("alsa_")
                if is_alsa and media_class in ("Audio/Sink", "Audio/Source"):
                    try:
                        subprocess.run(["wpctl", "set-mute", str(obj_id), "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except Exception:
                        pass
        except Exception as e:
            log.warning(f"[WaveController.PipeWire] Error releasing resume mute shield: {e}")

        # Queue re-assertion of mix master volumes and unmuted states
        with self._lock:
            for m_id, m_st in self.mix_states.items():
                self._mix_volume_queue[m_id] = (m_st.get("volume", 100), m_st.get("muted", False))
            self._volume_event.set()

        self._ensure_mix_sinks_unmuted()
        self._enforce_exclusive_volume_guard()

    def on_system_suspend(self):
        """Prepares PipeWire manager for system sleep/suspend."""
        log.info("[WaveController.PipeWire] System going to sleep: pausing volume guards & engaging resume mute shield...")
        self._is_sleeping = True
        self.clear_ducking_multipliers()
        self.engage_resume_mute_shield()

    def on_system_resume(self):
        """Restores all virtual nodes, channel master volumes, submix faders, and audio routing after system resume."""
        log.info("[WaveController.PipeWire] System resumed: restoring virtual nodes, volumes, and routing...")
        self._is_sleeping = False

        # 0. Wait for PipeWire daemon to be responsive before re-provisioning
        for attempt in range(20):
            if pw_ping(timeout=1.0):
                log.info(f"[WaveController.PipeWire] PipeWire daemon ready on attempt {attempt + 1}")
                break
            time.sleep(0.15)

        # 1. Clear stale caches — PipeWire node IDs are invalid after suspend
        with self._lock:
            self._node_cache.clear()
            self._mix_node_ids_cache.clear()
            self._submix_node_ids.clear()
            self._last_cache_time = 0

        # 2. Re-provision virtual mix/channel sink/source nodes (step 7 runs routing sync after cache/mute refresh)
        self._ensure_virtual_mix_nodes(sync_routing=False)
        self._refresh_node_cache()

        # 2b. Re-bind system default sink/source since node ids are regenerated above
        self._apply_configured_system_defaults()

        # 3. Re-assert all Channel Master Volumes
        with self._lock:
            master_states = {k: dict(v) for k, v in self.channel_master_states.items()}
            submix_states = {k: {m: dict(v) for m, v in mv.items()} for k, mv in self.channel_states.items()}
            mix_states = {k: dict(v) for k, v in self.mix_states.items()}

        for ch_id, st in master_states.items():
            vol = st.get("volume", 80)
            muted = st.get("muted", False)
            self.set_channel_master_volume(ch_id, vol)
            if muted:
                self.set_channel_master_mute(ch_id, True)

        # 4. Re-assert all Submix Faders
        for ch_id, m_map in submix_states.items():
            for m_id, s_st in m_map.items():
                vol = s_st.get("volume", 80)
                muted = s_st.get("muted", False)
                self.set_channel_volume(ch_id, m_id, vol)
                if muted:
                    self.set_channel_mute(ch_id, m_id, True)

        # 5. Re-assert Mix Master Volumes
        for m_id, m_st in mix_states.items():
            vol = m_st.get("volume", 100)
            muted = m_st.get("muted", False)
            self.set_mix_master_volume(m_id, vol)
            if muted:
                self.set_mix_master_mute(m_id, True)

        # 6. Trigger volume event to dispatch to PipeWire nodes immediately
        with self._lock:
            self._last_dispatched_node_vol.clear()
            self._ducking_multipliers.clear()
            self._unmuted_mix_sink_ids.clear()
            self._volume_event.set()

        # 7. Re-synchronize channel audio routing
        self._sync_channel_audio_routing()

    def _external_sync_loop(self):
        """Monitors system source changes in real-time (e.g. system default microphone)."""
        while self.running:
            try:
                changed = False
                
                # 1. Sync Microphone (Source) Channel Master (Generic ALSA only; 1 Hz via native PipeWire Props / wpctl fallback)
                sync_tick = getattr(self, "_sync_loop_tick", 0) + 1
                self._sync_loop_tick = sync_tick
                is_elgato_mic = self.hardware_mgr and (getattr(self.hardware_mgr, "is_elgato", False) or getattr(self.hardware_mgr, "device_type", "") == "elgato")
                if not is_elgato_mic and (sync_tick % 4 == 1):
                    curr_mic_vol, curr_mic_muted = self._query_system_source_status()
                    if curr_mic_vol is not None:
                        with self._lock:
                            if "mic" not in self.channel_master_states:
                                self.channel_master_states["mic"] = {"volume": 80, "muted": False}
                            st = self.channel_master_states["mic"]
                            if abs(st["volume"] - curr_mic_vol) >= 2 or st["muted"] != curr_mic_muted:
                                st["volume"] = curr_mic_vol
                                st["muted"] = curr_mic_muted
                                changed = True

                if changed and self.on_external_change_callback:
                    GLib.idle_add(self.on_external_change_callback)

                # 2. Periodic real-time stream, guard & mix reconciliation
                if sync_tick % 6 == 0:
                    self._reconcile_app_streams_fast()
                if sync_tick % 20 == 0:
                    if not getattr(self, "_resume_mute_shield", False) and not getattr(self, "_is_sleeping", False):
                        self._enforce_exclusive_volume_guard()
                        self._ensure_mix_sinks_unmuted()
                    self._sync_channel_audio_routing(notify_peak_monitor=False)
            except Exception:
                pass
            time.sleep(0.25) # 4 Hz source-volume poller; graph work is rate-limited above

    def _on_pw_control_event(self, ev_name: str, payload: dict):
        """Handles structured real-time PipeWire registry events from the native Rust daemon."""
        if not getattr(self, "running", False):
            return
        if ev_name == "metadata_default_added":
            threading.Thread(
                target=self._publish_wireplumber_route_guard,
                kwargs={"force": True},
                daemon=True,
            ).start()
            return
        if ev_name in ("stream_node_added", "stream_node_running", "stream_port_added"):
            self._schedule_stream_watch_reconcile()
            return
        if ev_name == "device_profile_changed":
            invalidate_pw_dump_cache()
            invalidate_port_metadata_cache()
            self.invalidate_pw_links_cache()
            card_id = payload.get("id") if isinstance(payload, dict) else None
            if self.hardware_mgr:
                if card_id is not None and hasattr(self.hardware_mgr, "clear_live_card_profile_by_id"):
                    self.hardware_mgr.clear_live_card_profile_by_id(card_id)
                if hasattr(self.hardware_mgr, "trigger_hotplug_rescan"):
                    self.hardware_mgr.trigger_hotplug_rescan()
            self._schedule_stream_watch_reconcile()
            return
        if ev_name == "node_removed":
            if self.hardware_mgr and hasattr(self.hardware_mgr, "trigger_hotplug_rescan"):
                self.hardware_mgr.trigger_hotplug_rescan()
            return
        if ev_name == "reconnected":
            log.info(
                "[WaveController.PipeWire] Native libpipewire daemon reconnected; re-syncing graph & route guard."
            )
            invalidate_pw_dump_cache()
            invalidate_port_metadata_cache()
            self.invalidate_pw_links_cache()
            if self.hardware_mgr and hasattr(self.hardware_mgr, "trigger_hotplug_rescan"):
                self.hardware_mgr.trigger_hotplug_rescan()

            def _resync_after_reconnect():
                if not getattr(self, "running", False) or getattr(self, "_is_sleeping", False):
                    return
                self._publish_wireplumber_route_guard(force=True)
                self._ensure_virtual_mix_nodes()

            threading.Thread(target=_resync_after_reconnect, daemon=True).start()

    def _realtime_stream_watch_loop(self):
        """
        Watches the live PipeWire event stream (via native `wavecontroller-pw-control`
        when connected, with automatic `pw-mon` fallback if offline) for newly-created
        Stream/Output/Audio nodes (e.g. Spotify or a Chrome tab starting playback)
        and immediately triggers a fast non-blocking reconciliation pass, instead
        of waiting for the periodic poll in _external_sync_loop.
        Also re-publishes the WirePlumber route-guard metadata if WirePlumber
        restarts and recreates the `default` metadata object.
        """
        backoff = 1.0
        while self.running:
            if pw_control.is_connected():
                time.sleep(0.5)
                continue
            proc = None
            try:
                proc = subprocess.Popen(
                    ["pw-mon"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1
                )
                self._stream_watch_proc = proc
                backoff = 1.0  # reset backoff after a successful (re)connect

                block_lines = []
                block_kind = None  # "added" / "changed" / "removed" of the block being buffered
                node_states = {}  # {node_id_str: last_state}
                pending_stream_nodes = set()  # non-WaveController Stream/Output/Audio node IDs awaiting ports

                def _flush(kind, lines):
                    if not kind or not lines:
                        return
                    text = "\n".join(lines)
                    if "PipeWire:Interface:Device" in text:
                        if self.hardware_mgr and hasattr(self.hardware_mgr, "trigger_hotplug_rescan"):
                            self.hardware_mgr.trigger_hotplug_rescan()
                        return
                    if kind == "added" and "PipeWire:Interface:Metadata" in text and 'metadata.name = "default"' in text:
                        threading.Thread(
                            target=self._publish_wireplumber_route_guard,
                            kwargs={"force": True},
                            daemon=True,
                        ).start()
                        return

                    if kind == "removed":
                        m_id = re.search(r"^\s*id:\s*(\d+)", text, re.M)
                        if m_id:
                            node_states.pop(m_id.group(1), None)
                            pending_stream_nodes.discard(m_id.group(1))
                        return

                    if kind == "added" and "PipeWire:Interface:Port" in text and pending_stream_nodes:
                        m_port_nid = re.search(r'node\.id\s*=\s*"(\d+)"', text)
                        if m_port_nid and m_port_nid.group(1) in pending_stream_nodes:
                            if 'port.direction = "out"' in text or 'port.name = "output_' in text:
                                self._schedule_stream_watch_reconcile()
                        return

                    if "PipeWire:Interface:Node" not in text:
                        return
                    if 'media.class = "Stream/Output/Audio"' not in text:
                        return
                    m = re.search(r'node\.name\s*=\s*"([^"]*)"', text)
                    node_name = m.group(1) if m else ""
                    if node_name.startswith(("WaveController_", "output.WaveController_", "input.WaveController_", "wave_", "output.wave_", "input.wave_")):
                        return

                    m_id = re.search(r"^\s*id:\s*(\d+)", text, re.M)
                    m_state = re.search(r'state:\s*"([^"]+)"', text)
                    nid = m_id.group(1) if m_id else None
                    new_state = m_state.group(1) if m_state else None

                    if kind == "added":
                        if nid:
                            pending_stream_nodes.add(nid)
                            if len(pending_stream_nodes) > 128:
                                pending_stream_nodes.clear()
                                pending_stream_nodes.add(nid)
                            if new_state:
                                node_states[nid] = new_state
                        self._schedule_stream_watch_reconcile()
                    elif kind == "changed" and nid and new_state:
                        prev_state = node_states.get(nid)
                        node_states[nid] = new_state
                        if new_state == "running":
                            pending_stream_nodes.discard(nid)
                            if prev_state != "running":
                                self._schedule_stream_watch_reconcile()

                for line in proc.stdout:
                    stripped = line.rstrip("\n")
                    if stripped in ("added:", "changed:", "removed:"):
                        _flush(block_kind, block_lines)
                        block_kind = stripped[:-1]
                        block_lines = []
                    else:
                        block_lines.append(stripped)
                    if not self.running or pw_control.is_connected():
                        break
                _flush(block_kind, block_lines)
            except FileNotFoundError:
                log.warning("[WaveController.PipeWire] 'pw-mon' not found; real-time stream watcher disabled, falling back to periodic poll only.")
                return
            except Exception:
                pass
            finally:
                if proc:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                self._stream_watch_proc = None

            if not self.running:
                break
            time.sleep(backoff)
            backoff = min(backoff * 2, 10.0)

    def _schedule_stream_watch_reconcile(self):
        """Debounces rapid bursts of stream events on a dedicated background timer (never blocking the GTK main thread)."""
        def _fire():
            if not self.running:
                return
            reconcile_lock = getattr(self, "_stream_watch_reconcile_lock", None)
            if reconcile_lock is not None:
                acquired = reconcile_lock.acquire(blocking=False)
                if not acquired:
                    return
            try:
                invalidate_pw_dump_cache()
                invalidate_port_metadata_cache()
                self.invalidate_pw_links_cache()
                self._reconcile_app_streams_fast()
            except Exception:
                pass
            finally:
                if reconcile_lock is not None:
                    reconcile_lock.release()

        timer_lock = getattr(self, "_stream_watch_timer_lock", None)
        if timer_lock is None:
            timer_lock = threading.Lock()
            self._stream_watch_timer_lock = timer_lock
        with timer_lock:
            existing = getattr(self, "_stream_watch_timer", None)
            if existing is not None:
                existing.cancel()
            timer = threading.Timer(0.008, _fire)
            timer.daemon = True
            self._stream_watch_timer = timer
            timer.start()

    def _enforce_exclusive_volume_guard(self):
        """
        Enforces Exclusive Volume Guard & Protection for hardware devices.
        When exclusive_output_lock is active:
          - Locks physical ALSA output sink volume to 100% (1.0) and unmuted in PipeWire
            so external tools (pavucontrol, GNOME volume) cannot attenuate physical DAC output.
        When exclusive_mic_lock is active:
          - Locks physical ALSA input source capture volume to 100% (1.0) in PipeWire
            so external apps (Discord AGC, WebRTC, pavucontrol) cannot override analog preamp gain.
        """
        if getattr(self, "_is_sleeping", False) or getattr(self, "_resume_mute_shield", False):
            return

        if not getattr(self, "hardware_mgr", None):
            return

        excl_out = getattr(self.hardware_mgr, "exclusive_output_lock", True)
        excl_mic = getattr(self.hardware_mgr, "exclusive_mic_lock", True)

        if not excl_out and not excl_mic:
            return

        out_node_ids = set()
        in_node_ids = set()

        if hasattr(self.hardware_mgr, "discovered_devices"):
            for dev_key, dev in self.hardware_mgr.discovered_devices.items():
                if "wavecontroller" in str(dev_key).lower():
                    continue
                is_elgato = dev.get("is_elgato", False) or "wave" in str(dev.get("name", "")).lower()
                if is_elgato:
                    if excl_out and dev.get("primary_sink_id"):
                        out_node_ids.add(str(dev["primary_sink_id"]))
                    for s in dev.get("sinks", []):
                        if excl_out and s.get("id") and "wavecontroller" not in str(s.get("name", "")).lower():
                            out_node_ids.add(str(s["id"]))

                    if excl_mic and dev.get("primary_source_id"):
                        in_node_ids.add(str(dev["primary_source_id"]))
                    for src in dev.get("sources", []):
                        if excl_mic and src.get("id") and "wavecontroller" not in str(src.get("name", "")).lower():
                            in_node_ids.add(str(src["id"]))

        # Verify api.alsa.soft-mixer=true on Elgato ALSA devices before ever writing 1.0 via wpctl.
        # Without soft-mixer enabled in WirePlumber, wpctl set-volume 1.0 writes +75dB / 100%
        # directly to UAC2 hardware mixer controls, causing feedback and poisoning asound.state.
        soft_mixer_nodes = set()
        node_linear_vols = {}
        need_fallback_scan = (excl_out and not out_node_ids) or (excl_mic and not in_node_ids)
        try:
            objs = safe_pw_dump()
            soft_mixer_devices = set()
            for obj in objs:
                if obj.get("type") == "PipeWire:Interface:Device":
                    props = (obj.get("info") or {}).get("props") or {}
                    if str(props.get("api.alsa.soft-mixer", "")).lower() == "true":
                        soft_mixer_devices.add(str(obj.get("id")))
            for obj in objs:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                info = obj.get("info") or {}
                props = info.get("props") or {}
                nid = str(obj.get("id"))
                dev_id = str(props.get("device.id", ""))
                if str(props.get("api.alsa.soft-mixer", "")).lower() == "true" or dev_id in soft_mixer_devices:
                    soft_mixer_nodes.add(nid)
                # Extract live cubic->linear volume directly from Props when available (zero wpctl forks!)
                for p in (info.get("params") or {}).get("Props") or ():
                    if not isinstance(p, dict):
                        continue
                    cvols = p.get("channelVolumes")
                    if isinstance(cvols, list) and cvols:
                        avg_c = sum(max(0.0, float(v)) for v in cvols) / len(cvols)
                        node_linear_vols[nid] = avg_c ** (1.0 / 3.0)
                        break
                    if p.get("volume") is not None:
                        node_linear_vols[nid] = max(0.0, float(p["volume"])) ** (1.0 / 3.0)
                        break
                if need_fallback_scan:
                    n_name = props.get("node.name", "").lower()
                    media_class = props.get("media.class", "")
                    is_alsa = props.get("device.api") == "alsa" or n_name.startswith("alsa_")
                    is_elgato_hw = is_alsa and ("elgato" in n_name or "0fd9" in n_name or any(k in n_name for k in ("wave_xlr", "wave:3", "wave:1", "wave_neo")))
                    if is_elgato_hw:
                        if excl_out and media_class == "Audio/Sink":
                            out_node_ids.add(nid)
                        elif excl_mic and (media_class == "Audio/Source" or "source" in media_class.lower()):
                            in_node_ids.add(nid)
        except Exception:
            pass

        def _enforce_unity_node(nid_str: str):
            vol_val = node_linear_vols.get(nid_str)
            if vol_val is None:
                out = subprocess.check_output(["wpctl", "get-volume", nid_str], text=True, stderr=subprocess.DEVNULL).strip()
                m = re.search(r'Volume:\s*([\d\.]+)', out)
                if m:
                    vol_val = float(m.group(1))
            if vol_val is not None and abs(vol_val - 1.0) > 0.005:
                subprocess.run(["wpctl", "set-volume", nid_str, "1.0"], stderr=subprocess.DEVNULL)

        # Enforce Output Sink Lock (100% unity software volume if exclusive_output_lock & soft-mixer are active)
        if excl_out:
            for sink_id in out_node_ids:
                if str(sink_id) not in soft_mixer_nodes:
                    if not getattr(self, "_warned_hw_mixer_guard", False):
                        self._warned_hw_mixer_guard = True
                        log.warning("[WaveController.PipeWire] Skipping wpctl 1.0 lock on Elgato ALSA node (api.alsa.soft-mixer not active yet; restart wireplumber)")
                    continue
                try:
                    _enforce_unity_node(str(sink_id))
                except Exception:
                    pass

        # Enforce Mic Capture Lock (100% unity software volume if exclusive_mic_lock & soft-mixer are active)
        if excl_mic:
            for src_id in in_node_ids:
                if str(src_id) not in soft_mixer_nodes:
                    if not getattr(self, "_warned_hw_mixer_guard", False):
                        self._warned_hw_mixer_guard = True
                        log.warning("[WaveController.PipeWire] Skipping wpctl 1.0 lock on Elgato ALSA node (api.alsa.soft-mixer not active yet; restart wireplumber)")
                    continue
                try:
                    _enforce_unity_node(str(src_id))
                except Exception:
                    pass

    def _ensure_mix_sinks_unmuted(self):
        """Enforces unmuted state on PipeWire virtual null-sinks so audio always passes to physical outputs."""
        if getattr(self, "_is_sleeping", False) or getattr(self, "_resume_mute_shield", False):
            return
        try:
            data = safe_pw_dump()
            active_sink_ids = set()
            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                n_name = props.get("node.name", "")
                if n_name.startswith("WaveController_") and n_name.endswith("_Sink"):
                    obj_id = obj.get("id")
                    if obj_id:
                        active_sink_ids.add(obj_id)
                        m_id = n_name.replace("WaveController_", "").replace("_Sink", "")
                        mix_muted = self.mix_states.get(m_id, {}).get("muted", False)
                        if mix_muted:
                            self._unmuted_mix_sink_ids.discard(obj_id)
                        elif obj_id not in self._unmuted_mix_sink_ids:
                            try:
                                subprocess.run(["wpctl", "set-mute", str(obj_id), "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                self._unmuted_mix_sink_ids.add(obj_id)
                            except Exception:
                                pass
            self._unmuted_mix_sink_ids.intersection_update(active_sink_ids)
        except Exception:
            pass

    def _ensure_client_streams_unity_volume(self):
        """Ensures that client playback streams (Discord, Chrome, Spotify) are at 1.00 unity volume and unmuted."""
        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    media_class = props.get("media.class", "")
                    n_name = props.get("node.name", "")
                    if media_class == "Stream/Output/Audio" and not n_name.startswith("output.WaveController_"):
                        nid = str(obj["id"])
                        try:
                            v_out = subprocess.check_output(["wpctl", "get-volume", nid], text=True, stderr=subprocess.DEVNULL).strip()
                            if "[MUTED]" in v_out or "Volume: 0.00" in v_out or "Volume: 0.0" in v_out:
                                self._dispatch_node_volume(nid, 1.00, False)
                        except Exception:
                            pass
        except Exception:
            pass

    def _get_match_tokens(self, name_or_id: str) -> set:
        """Generates normalized matching tokens for any application, process binary, or audio device."""
        return get_match_tokens(name_or_id)

    def _get_active_port_metadata_map(self) -> dict:
        """Extracts live process binary, application name, and node information for all PipeWire ports."""
        return get_active_port_metadata_map()

    def _port_matches_tokens(self, port_name: str, tokens: set, port_meta: dict = None) -> bool:
        """Checks if a PipeWire port belongs to an application or device matching any token."""
        return port_matches_tokens(port_name, tokens, port_meta)

    def _build_playback_port_owner_map(self, candidate_ports: list, channels: list, port_meta: dict = None) -> dict:
        """
        Builds an exclusive port ownership mapping (port identifier -> channel_id)
        for application output ports based on specificity scoring to prevent audio bleed.
        """
        port_owner_map = {}
        for p in candidate_ports:
            p_clean = re.sub(r'^\s*\d+\s+', '', p).strip()
            if p_clean.startswith(("output.WaveController_", "input.WaveController_", "WaveController_", "wave_", "v4l2_", "libcamera_")):
                continue
            if ":output_" not in p_clean:
                continue
            p_id_str = p.strip().split()[0] if p.strip() and p.strip().split()[0].isdigit() else None

            best_ch_id = None
            best_score = 0
            for cand_ch in channels:
                c_id = cand_ch.get("id")
                c_type = cand_ch.get("type", "sink")
                c_is_src = (c_type == "source") or (c_type not in ("app", "sink", "group", "virtual") and any(k in str(c_id).lower() for k in ("mic", "fefine", "fifine", "microphone", "elgato_wave_xlr", "input", "capture")))
                if c_is_src:
                    continue
                cand_assigned = self.get_assigned_apps(c_id)
                if not cand_assigned:
                    continue
                score = score_port_match(p, cand_assigned, c_id, port_meta)
                if score > best_score:
                    best_score = score
                    best_ch_id = c_id

            if best_ch_id and best_score > 0:
                port_owner_map[p_clean] = best_ch_id
                if p_id_str:
                    port_owner_map[p_id_str] = best_ch_id
                port_owner_map[p] = best_ch_id

        return port_owner_map

    def _node_matches_tokens(self, props: dict, tokens: set) -> bool:
        """Checks if a PipeWire node's metadata matches target application tokens, prioritizing process binary."""
        if not props or not tokens:
            return False
        n_app = str(props.get("application.name", "")).lower().strip()
        n_bin = str(props.get("application.process.binary", "")).lower().strip()
        n_name = str(props.get("node.name", "")).lower().strip()
        n_desc = str(props.get("node.description", "")).lower().strip()
        n_media = str(props.get("media.name", "")).lower().strip()
        n_id = str(props.get("application.id", "") or props.get("pipewire.access.portal.app_id", "")).lower().strip()

        pid = props.get("application.process.id") or props.get("pipewire.sec.pid")
        pid_meta = resolve_pid_game_metadata(pid) if pid else {}
        exe_name = str(pid_meta.get("exe_name", "")).lower().strip()
        steam_game = str(pid_meta.get("steam_game_name", "")).lower().strip()

        bin_file = n_bin.split("/")[-1].split("\\")[-1] if n_bin else ""
        if bin_file:
            matches_binary = any(_word_match(t, bin_file) or _word_match(t, n_bin) for t in tokens if len(t) >= 3)
            if matches_binary:
                return True

        if exe_name:
            if any(_word_match(t, exe_name) for t in tokens if len(t) >= 3):
                return True

        if steam_game:
            if any(_word_match(t, steam_game) for t in tokens if len(t) >= 3):
                return True

        if bin_file and bin_file in DEDICATED_NON_GAME_BINARIES and not steam_game and not exe_name:
            return False

        if n_app and n_app not in ("chromium", "playback", "webrtc voiceengine", "webrtc_audio_sink"):
            if any(_word_match(t, n_app) for t in tokens if len(t) >= 3):
                return True

        for candidate in (n_name, n_desc, n_media, n_id):
            if candidate:
                if any(_word_match(t, candidate) for t in tokens if len(t) >= 3):
                    return True

        return False

    @staticmethod
    def _build_route_guard_tokens(assigned_apps: list) -> list:
        """
        Builds a high-specificity, conservative list of application/binary/app_id tokens
        for the proactive WirePlumber Lua route guard. Intentionally avoids broad single
        words (e.g. 'music', 'chromium', 'webrtc') to prevent false-positive interception
        of unassigned desktop apps or browser tabs.
        """
        tokens = set()
        if not assigned_apps:
            return []

        for raw_app in assigned_apps:
            raw = str(raw_app or "").strip().lower()
            if len(raw) < 3:
                continue
            explicit_chromium = raw in ("chromium", "org.chromium.chromium")

            no_punct = re.sub(r"[:'\"!?,®™©]+", "", raw).strip()
            no_punct = re.sub(r"\s+", " ", no_punct)
            candidates = {raw, no_punct}
            for base in list(candidates):
                for ext in (".exe", ".x86_64", ".x86", ".bin", ".sh"):
                    if base.endswith(ext) and len(base) > len(ext) + 2:
                        candidates.add(base[:-len(ext)].strip())

            for cand in list(candidates):
                if len(cand) < 3:
                    continue
                for variant in (cand, cand.replace(" ", "-"), cand.replace(" ", "_")):
                    if len(variant) >= 3 and (explicit_chromium or variant not in _ROUTE_GUARD_GENERIC_TOKENS):
                        tokens.add(variant)

            for bin_key, (disp, alt) in KNOWN_AUDIO_BINARIES.items():
                bin_low = bin_key.lower()
                disp_low = disp.lower()
                alt_low = alt.lower()
                if raw in (bin_low, disp_low, alt_low) or no_punct in (bin_low, disp_low, alt_low):
                    for extra in (bin_low, disp_low, alt_low):
                        if len(extra) >= 3 and (explicit_chromium or extra not in _ROUTE_GUARD_GENERIC_TOKENS):
                            tokens.add(extra)

        return sorted(tokens)

    def _build_route_guard_payload(self) -> dict:
        """Constructs the JSON payload for WirePlumber's proactive route-guard hook."""
        with self._lock:
            channels = list(self.channels)
            mixes = list(self.mixes)
            assigned_map = {k: list(v) for k, v in self.assigned_apps.items()}
            channel_states = {
                ch_id: {m_id: dict(st) for m_id, st in m_map.items()}
                for ch_id, m_map in getattr(self, "channel_states", {}).items()
            }

        has_active_sink_mix = any(
            m.get("type") == "sink" or m.get("id") in ("personal", "personal_mix")
            for m in mixes
        )
        if not has_active_sink_mix:
            return {"active": False, "channels": []}

        ordered_mixes = sorted(
            mixes,
            key=lambda m: (
                0 if m.get("id") in ("personal", "personal_mix") else (1 if m.get("type") == "sink" else 2),
            ),
        )

        entries = []
        for ch in channels:
            ch_id = ch.get("id")
            if not ch_id:
                continue
            ch_type = ch.get("type", "sink")
            is_source = (ch_type == "source") or (
                ch_type not in ("app", "sink", "group", "virtual")
                and any(k in str(ch_id).lower() for k in ("mic", "fefine", "fifine", "microphone", "elgato_wave_xlr", "input", "capture"))
            )
            if is_source:
                continue

            assigned = assigned_map.get(ch_id, [])
            if not assigned:
                continue

            tokens = self._build_route_guard_tokens(assigned)
            if not tokens:
                continue

            if ch.get("expose_sink", False):
                target_sink = f"WaveController_Channel_{ch_id}"
                target_nodes = [target_sink]
            else:
                target_sink = None
                ch_mix_states = channel_states.get(ch_id, {})
                target_nodes = []
                for m in ordered_mixes:
                    m_id = m.get("id")
                    if not m_id:
                        continue
                    st = ch_mix_states.get(m_id, {})
                    if st.get("enabled", False) and not st.get("muted", False):
                        target_nodes.append(f"input.WaveController_submix_{ch_id}_{m_id}")

            entries.append({
                "id": ch_id,
                "tokens": tokens,
                "target_sink": target_sink,
                "target_nodes": target_nodes,
            })

        return {"active": bool(entries), "channels": entries}

    def _publish_wireplumber_route_guard(self, force: bool = False):
        """Publishes current assigned-app guard rules to PipeWire `default` metadata."""
        try:
            payload = self._build_route_guard_payload()
            payload_json = json.dumps(payload, separators=(",", ":"), sort_keys=True)
            guard_lock = getattr(self, "_route_guard_lock", None)
            if guard_lock is None:
                guard_lock = threading.Lock()
                self._route_guard_lock = guard_lock
            with guard_lock:
                if not force and getattr(self, "_last_route_guard_json", None) == payload_json:
                    return
                if pw_control.is_connected():
                    ok = pw_control.set_metadata(
                        "default",
                        0,
                        ROUTE_GUARD_METADATA_KEY,
                        payload_json,
                        value_type="Spa:String:JSON",
                        timeout=2.0,
                    )
                    if ok:
                        self._last_route_guard_json = payload_json
                else:
                    res = subprocess.run(
                        ["pw-metadata", "-n", "default", "0", ROUTE_GUARD_METADATA_KEY, payload_json, "Spa:String:JSON"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2,
                    )
                    if res.returncode == 0:
                        self._last_route_guard_json = payload_json
        except Exception:
            pass

    def _clear_wireplumber_route_guard(self):
        """Removes WaveController's proactive route-guard metadata so WirePlumber routes normally."""
        def _do_clear():
            self._last_route_guard_json = None
            if pw_control.is_connected():
                pw_control.delete_metadata("default", 0, ROUTE_GUARD_METADATA_KEY, timeout=2.0)
            else:
                subprocess.run(
                    ["pw-metadata", "-n", "default", "-d", "0", ROUTE_GUARD_METADATA_KEY],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )

        try:
            guard_lock = getattr(self, "_route_guard_lock", None)
            if guard_lock is not None:
                with guard_lock:
                    _do_clear()
            else:
                _do_clear()
        except Exception:
            pass

    def _bind_app_to_wireplumber_target(self, app_name: str, channel_id: str):
        """Notifies WirePlumber via PipeWire metadata that an application belongs to its dedicated channel sink."""
        try:
            if channel_id.startswith("WaveController_"):
                target_sink = channel_id
            elif self.is_channel_sink_exposed(channel_id):
                target_sink = f"WaveController_Channel_{channel_id}"
            else:
                target_sink = None
            data = safe_pw_dump()
            tokens = self._get_match_tokens(app_name)
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    if props.get("media.class") == "Stream/Output/Audio":
                        if self._node_matches_tokens(props, tokens):
                            nid = obj["id"]
                            if nid not in self._bound_stream_nodes:
                                if target_sink:
                                    pw_set_metadata("default", nid, "target.object", target_sink)
                                else:
                                    # Clear stale target bindings without setting target.node=-1 (which causes
                                    # WirePlumber/pipewire-pulse to unlink and pause/cork non-exposed game streams).
                                    pw_delete_metadata("default", nid, "target.object")
                                    pw_delete_metadata("default", nid, "target.node")
                                self._bound_stream_nodes.add(nid)
                                self._bound_unassigned_nodes.discard(nid)
        except Exception:
            pass

    def _unbind_app_from_wireplumber_target(self, app_name: str, channel_id: str = None):
        """Clears WirePlumber target.object and target.node metadata for an application stream, resetting to unity volume."""
        try:
            data = safe_pw_dump()
            tokens = self._get_match_tokens(app_name)
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    if props.get("media.class") == "Stream/Output/Audio":
                        if self._node_matches_tokens(props, tokens):
                            nid = obj["id"]
                            self._bound_stream_nodes.discard(nid)
                            pw_delete_metadata("default", nid, "target.object")
                            pw_delete_metadata("default", nid, "target.node")
                            self._bound_unassigned_nodes.discard(nid)
                            # Ensure stream is audible at unity gain
                            subprocess.run(["wpctl", "set-volume", str(nid), "1.00"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            subprocess.run(["wpctl", "set-mute", str(nid), "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    def _release_all_apps_to_system_default(self):
        """Releases all application streams from WaveController and routes them directly to the system-wide physical default sink."""
        self._clear_wireplumber_route_guard()
        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    if props.get("media.class") == "Stream/Output/Audio":
                        nid = str(obj["id"])
                        self._bound_stream_nodes.discard(obj["id"])
                        self._bound_unassigned_nodes.discard(obj["id"])
                        pw_delete_metadata("default", nid, "target.object")
                        pw_delete_metadata("default", nid, "target.node")
                        subprocess.run(["wpctl", "set-volume", nid, "1.00"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        subprocess.run(["wpctl", "set-mute", nid, "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            fallback_in = self._get_default_sink_playback_ports()
            if fallback_in:
                out_ports = pw_list_ports("out", with_ids=False)
                app_ports = []
                for p in out_ports:
                    if p.startswith("WaveController_") or p.startswith("output.WaveController_") or p.startswith("alsa_") or p.startswith("wave_"):
                        continue
                    if ":output_" in p:
                        app_ports.append(p)
                if app_ports:
                    self._link_stereo_ports(app_ports, fallback_in, unlink=False)
        except Exception:
            pass

    def _get_system_default_sink_name(self) -> str:
        """Returns the system default audio sink node name configured in PipeWire/WirePlumber."""
        try:
            val_str = pw_get_metadata("default", 0, "default.audio.sink")
            if val_str:
                parsed = json.loads(val_str)
                if isinstance(parsed, dict) and parsed.get("name"):
                    return parsed["name"]
        except Exception:
            pass
        return ""

    def _get_default_sink_playback_ports(self) -> list:
        """Finds input/playback ports for fallback/unassigned audio routing (System Default Physical Sink)."""
        sys_def = self._get_system_default_sink_name()
        try:
            in_ports = pw_list_ports("in", with_ids=False)
            if sys_def:
                sys_matched = [p for p in in_ports if p.startswith(f"{sys_def}:") and (":playback_" in p or ":input_" in p)]
                if sys_matched:
                    return sys_matched[:2]

            from wavecontroller.engine.graph.stream_resolver import (
                device_target_matches,
                is_physical_output_port,
                normalize_device_target,
            )
            target_device = getattr(self, "selected_monitor_device", None) or ""
            clean_target = normalize_device_target(target_device)
            if clean_target and clean_target != "none" and "wavecontroller" not in clean_target:
                phys_matched = [
                    p for p in in_ports
                    if is_physical_output_port(p)
                    and (":playback_" in p or ":input_" in p)
                    and device_target_matches(clean_target, p)
                ]
                if phys_matched:
                    return phys_matched[:2]

            return [p for p in in_ports if is_physical_output_port(p) and (":playback_" in p or ":input_" in p)][:2]
        except Exception:
            return []

    def _get_selected_virtual_output_node_name(self) -> str:
        """Returns the configured virtual output node, if system-default management is active."""
        if not config_manager.get("system_defaults_enabled", False):
            return ""
        selected_id = config_manager.get("default_output_channel_id", "")
        with self._lock:
            channel = next(
                (
                    ch for ch in self.channels
                    if ch.get("id") == selected_id
                    and ch.get("type") == "virtual"
                    and ch.get("expose_sink", False)
                ),
                None,
            )
        return f"WaveController_Channel_{selected_id}" if channel else ""

    def _sync_unassigned_app_streams(self, out_ports=None, in_ports=None, links_map=None, port_meta=None):
        """Routes unassigned application streams to the selected virtual or physical fallback.

        An 'unassigned' stream is any Stream/Output/Audio PipeWire node that does NOT belong
        to any channel's assigned_apps list. If a virtual channel is selected as the system
        output, it is the fallback; otherwise streams are released to physical hardware while
        respecting any stream the user/app explicitly routed to an exposed WaveController sink.
        """
        sync_lock = getattr(self, "_unassigned_sync_lock", None)
        if sync_lock is not None and not sync_lock.acquire(blocking=False):
            return
        try:
            # 1. Build the complete set of match tokens for ALL assigned apps across ALL channels
            #    and snapshot all currently exposed WaveController virtual channel sinks.
            with self._lock:
                all_assigned_apps = []
                for apps in self.assigned_apps.values():
                    all_assigned_apps.extend(apps)
                exposed_channel_sinks = {
                    f"WaveController_Channel_{ch['id']}"
                    for ch in self.channels
                    if ch.get("expose_sink", False)
                }

            assigned_tokens_list = [self._get_match_tokens(a) for a in all_assigned_apps]

            # 2. Resolve the selected virtual channel, or physical hardware when none is selected.
            target_node_name = self._get_selected_virtual_output_node_name()
            enforcing_virtual_default = bool(target_node_name)
            all_in_ports = in_ports
            if all_in_ports is None:
                all_in_ports = pw_list_ports("in", with_ids=True)

            if out_ports is None:
                out_ports = pw_list_ports("out", with_ids=True)

            if links_map is None:
                links_map = self._get_pw_links_map()
            if port_meta is None:
                port_meta = self._get_active_port_metadata_map()

            if target_node_name:
                target_ports = [
                    port for port in all_in_ports
                    if re.sub(r'^\d+\s+', '', port).strip().startswith(f"{target_node_name}:")
                    and (":playback_" in port or ":input_" in port)
                ]
                if not target_ports:
                    return
            else:
                from wavecontroller.engine.graph.stream_resolver import is_physical_output_port
                target_ports = self._get_default_sink_playback_ports()
                target_node_name = next(
                    (
                        clean_port.rsplit(":", 1)[0]
                        for port in target_ports
                        for clean_port in [re.sub(r'^\d+\s+', '', port).strip()]
                        if is_physical_output_port(clean_port) and ":" in clean_port
                    ),
                    "",
                )
                if not target_node_name:
                    return
                target_ports = [
                    port for port in all_in_ports
                    if re.sub(r'^\d+\s+', '', port).strip().startswith(f"{target_node_name}:")
                    and ":playback_" in port
                ] or target_ports

            tgt_port_names = [p.split(":")[-1].lower() if ":" in p else p.lower() for p in target_ports]
            tgt_zero_idx, tgt_aux_zero_idx = self._detect_port_indexing(tgt_port_names)
            target_fl = []
            target_fr = []
            for p in target_ports:
                p_suf = p.split(":")[-1].lower() if ":" in p else p.lower()
                is_fl, is_fr, _ = self._classify_stereo_port(
                    p_suf,
                    zero_indexed=tgt_zero_idx,
                    aux_zero_indexed=tgt_aux_zero_idx,
                    single_port=(len(target_ports) == 1),
                )
                if is_fl:
                    target_fl.append(p)
                if is_fr:
                    target_fr.append(p)

            # 3. Enumerate all live Stream/Output/Audio nodes from pw-dump
            pw_data = safe_pw_dump()
            if not pw_data:
                return

            if not hasattr(self, "_bound_unassigned_nodes"):
                self._bound_unassigned_nodes = set()

            # Known system/compositor/ephemeral binaries that should NOT be forcibly routed
            _SYSTEM_STREAM_SKIP = frozenset({
                "mutter", "gnome-shell", "gnome-session", "gnome-settings-daemon",
                "pulseaudio", "pipewire-pulse", "pipewire-media-session", "wireplumber",
                "pavucontrol", "easyeffects", "carla", "qjackctl",
                "gst-launch", "gst-plugin-scanner",
                "libcanberra", "canberra-gtk-play", "pw-play", "paplay",
            })

            cur_links = links_map or {}

            for obj in pw_data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                if props.get("media.class") != "Stream/Output/Audio":
                    continue

                node_name = props.get("node.name", "")
                app_name = props.get("application.name", "")
                binary = props.get("application.process.binary", "")

                # Skip unnamed/ephemeral notification & probe streams with no app or binary identity
                if not app_name and not binary:
                    continue

                # Skip all WaveController-internal nodes
                if (node_name.startswith("WaveController_") or
                        node_name.startswith("output.WaveController_") or
                        node_name.startswith("input.WaveController_") or
                        node_name.startswith("wave_")):
                    continue

                # Skip known system/compositor/ephemeral streams that should not be force-routed
                binary_low = binary.lower() if binary else ""
                node_low = node_name.lower()
                app_low = app_name.lower() if app_name else ""
                if any(s in binary_low or s in node_low or s in app_low for s in _SYSTEM_STREAM_SKIP):
                    continue

                # Skip streams with system-level media roles (notification, event, etc.)
                media_role = props.get("media.role", "").lower()
                if media_role in ("event", "notification", "phone", "animation", "a11y"):
                    continue

                nid = obj["id"]

                # 4. Check if this node matches any assigned app
                is_assigned = False
                for tok_set in assigned_tokens_list:
                    if self._node_matches_tokens(props, tok_set):
                        is_assigned = True
                        break

                if is_assigned:
                    # If the app is now assigned, remove it from unassigned tracking and clear metadata fallback
                    if nid in self._bound_unassigned_nodes:
                        pw_delete_metadata("default", nid, "target.object")
                    self._bound_unassigned_nodes.discard(nid)
                    continue

                # Resolve this stream's live output ports before deciding whether to bind/re-link
                matched_stream_ports = []
                if out_ports:
                    for p in out_ports:
                        clean_p = re.sub(r'^\d+\s+', '', p).strip()
                        if clean_p.startswith("WaveController_") or clean_p.startswith("output.WaveController_") or clean_p.startswith("wave_") or clean_p.startswith("alsa_"):
                            continue
                        p_id_str = p.split()[0] if p and p.split()[0].isdigit() else None
                        meta_p = (port_meta.get(p_id_str) if (port_meta and p_id_str) else None) if port_meta else None
                        if meta_p and meta_p.get("node_id") is not None:
                            if meta_p.get("node_id") != nid:
                                continue
                        elif not (clean_p.startswith(f"{node_name}:") or (app_name and clean_p.startswith(f"{app_name}:"))):
                            continue
                        p_target = p_id_str if p_id_str else clean_p
                        matched_stream_ports.append((p_target, clean_p))

                # 4b. Respect user/app-chosen WaveController virtual sinks when WaveController is NOT
                #     managing system defaults (system_defaults_enabled is False or no virtual default).
                if not enforcing_virtual_default and exposed_channel_sinks:
                    explicit_target = str(props.get("target.object") or props.get("node.target") or "").strip()
                    routed_to_exposed_sink = explicit_target in exposed_channel_sinks
                    if not routed_to_exposed_sink:
                        for src_target, src_clean in matched_stream_ports:
                            if str(src_target).isdigit():
                                raw_dests = set(cur_links.get(src_target, set())) | set(cur_links.get(f"{src_target} {src_clean}", set()))
                            else:
                                raw_dests = set(cur_links.get(src_target, set())) | set(cur_links.get(src_clean, set()))
                            for d in raw_dests:
                                d_clean = re.sub(r'^\d+\s+', '', str(d)).strip()
                                if ":" in d_clean and d_clean.split(":", 1)[0] in exposed_channel_sinks:
                                    routed_to_exposed_sink = True
                                    break
                            if routed_to_exposed_sink:
                                break
                    if routed_to_exposed_sink:
                        self._bound_unassigned_nodes.discard(nid)
                        continue

                # 5. This is a genuinely unassigned stream — bind it to the selected fallback
                if nid not in self._bound_unassigned_nodes:
                    pw_set_metadata("default", nid, "target.object", target_node_name)
                    self._bound_unassigned_nodes.add(nid)
                    log.info(f"[WaveController.PipeWire] Unassigned stream '{app_name or node_name}' (id={nid}) "
                             f"bound to fallback output '{target_node_name}'.")

                # 6. Belt-and-suspenders: also pw-link directly to target FL/FR ports
                app_fl_ports = []
                app_fr_ports = []
                if matched_stream_ports:
                    stream_port_names = [clean_p.rsplit(":", 1)[-1].lower() for _, clean_p in matched_stream_ports]
                    s_zero_idx, s_aux_zero_idx = self._detect_port_indexing(stream_port_names)
                    is_single = len(matched_stream_ports) == 1
                    for p_target, clean_p in matched_stream_ports:
                        p_low = clean_p.rsplit(":", 1)[-1].lower()
                        is_fl, is_fr, is_mono = self._classify_stereo_port(
                            p_low,
                            zero_indexed=s_zero_idx,
                            aux_zero_indexed=s_aux_zero_idx,
                            single_port=is_single,
                        )
                        if is_mono:
                            app_fl_ports.append((p_target, clean_p))
                            app_fr_ports.append((p_target, clean_p))
                        else:
                            if is_fl:
                                app_fl_ports.append((p_target, clean_p))
                            if is_fr:
                                app_fr_ports.append((p_target, clean_p))

                # Resolve current links for these ports by specific numeric port ID when available
                # so multi-stream apps sharing the same node/port name (e.g. Halo's 4 streams)
                # each get individually verified and linked to the fallback output.
                for src_target, src_clean in app_fl_ports:
                    if str(src_target).isdigit():
                        raw_dests = set(cur_links.get(src_target, set())) | set(cur_links.get(f"{src_target} {src_clean}", set()))
                    else:
                        raw_dests = set(cur_links.get(src_target, set())) | set(cur_links.get(src_clean, set()))
                    existing_dests = {re.sub(r'^\d+\s+', '', str(d)).strip() for d in raw_dests if not str(d).strip().isdigit()}
                    for d in raw_dests:
                        d_str = str(d).strip()
                        if d_str.isdigit():
                            continue
                        stale_clean = re.sub(r'^\d+\s+', '', d_str).strip()
                        stale_target = d_str.split()[0] if d_str.split()[0].isdigit() else stale_clean
                        if stale_clean.startswith(("alsa_output.", "bluez_output.", "WaveController_Channel_", "WaveController_personal_Sink:", "input.WaveController_submix_")) and not stale_clean.startswith(f"{target_node_name}:"):
                            pw_unlink_ports(src_target, stale_target)
                    for dest in target_fl:
                        clean_dest = re.sub(r'^\d+\s+', '', dest).strip()
                        dest_target = dest.split()[0] if dest and dest.split()[0].isdigit() else clean_dest
                        if clean_dest not in existing_dests:
                            pw_link_ports(src_target, dest_target)

                for src_target, src_clean in app_fr_ports:
                    if str(src_target).isdigit():
                        raw_dests = set(cur_links.get(src_target, set())) | set(cur_links.get(f"{src_target} {src_clean}", set()))
                    else:
                        raw_dests = set(cur_links.get(src_target, set())) | set(cur_links.get(src_clean, set()))
                    existing_dests = {re.sub(r'^\d+\s+', '', str(d)).strip() for d in raw_dests if not str(d).strip().isdigit()}
                    for d in raw_dests:
                        d_str = str(d).strip()
                        if d_str.isdigit():
                            continue
                        stale_clean = re.sub(r'^\d+\s+', '', d_str).strip()
                        stale_target = d_str.split()[0] if d_str.split()[0].isdigit() else stale_clean
                        if stale_clean.startswith(("alsa_output.", "bluez_output.", "WaveController_Channel_", "WaveController_personal_Sink:", "input.WaveController_submix_")) and not stale_clean.startswith(f"{target_node_name}:"):
                            pw_unlink_ports(src_target, stale_target)
                    for dest in target_fr:
                        clean_dest = re.sub(r'^\d+\s+', '', dest).strip()
                        dest_target = dest.split()[0] if dest and dest.split()[0].isdigit() else clean_dest
                        if clean_dest not in existing_dests:
                            pw_link_ports(src_target, dest_target)

        except Exception:
            pass
        finally:
            if sync_lock is not None:
                sync_lock.release()

    def _reconcile_app_streams_fast(self):
        """Ultra-fast reactive stream interceptor ensuring assigned apps
        are immediately attached to their active submix faders and severed from default mix leaks."""
        with self._lock:
            has_assigned = any(bool(apps) for apps in self.assigned_apps.values())
        if not has_assigned:
            return

        try:
            out_ports = pw_list_ports("out", with_ids=True)

            # Quick filter for candidate non-WaveController application output ports
            app_ports = []
            for p in out_ports:
                clean_p = re.sub(r'^\d+\s+', '', p).strip()
                if clean_p.startswith(("WaveController_", "output.WaveController_", "alsa_", "bluez_", "wave_")):
                    continue
                if ":output_" in clean_p or ":playback_" in clean_p or ":monitor_" in clean_p:
                    app_ports.append(p)

            if not app_ports:
                return

            with self._lock:
                channels_copy = list(self.channels)
                mixes_copy = list(self.mixes)
                channel_states_copy = {
                    ch_id: {m_id: dict(st) for m_id, st in m_map.items()}
                    for ch_id, m_map in getattr(self, "channel_states", {}).items()
                }

            links_map = self._get_pw_links_map()
            port_meta = self._get_active_port_metadata_map()
            in_ports = None  # fetched lazily below only if a channel actually needs a resync

            reconciled_any = False
            needs_meter_refresh = False
            port_owner_map = self._build_playback_port_owner_map(app_ports, channels_copy, port_meta)
            has_active_sink_mix = any(m.get("type") == "sink" or m.get("id") in ("personal", "personal_mix") for m in mixes_copy)
            for ch in channels_copy:
                if ch.get("type") == "source":
                    continue
                ch_id = ch["id"]
                assigned = self.get_assigned_apps(ch_id)
                if not assigned:
                    continue

                matched_ports = [
                    p for p in app_ports
                    if (port_owner_map.get(re.sub(r'^\s*\d+\s+', '', p).strip()) == ch_id
                        or port_owner_map.get(p.strip().split()[0] if p.strip() and p.strip().split()[0].isdigit() else None) == ch_id
                        or port_owner_map.get(p) == ch_id)
                    and ":output_" in p
                ]
                if not matched_ports:
                    continue

                need_sync = False
                channel_sink_prefix = f"WaveController_Channel_{ch_id}:"
                submix_prefix = f"input.WaveController_submix_{ch_id}_"
                is_exposed = self.is_channel_sink_exposed(ch_id)
                ch_mix_states = channel_states_copy.get(ch_id, {})
                expected_submix_prefixes = [] if is_exposed else [
                    f"input.WaveController_submix_{ch_id}_{m['id']}:"
                    for m in mixes_copy
                    if self.is_channel_mix_enabled(ch_id, m["id"])
                    and not ch_mix_states.get(m["id"], {}).get("muted", False)
                ]
                for sp in matched_ports:
                    clean_sp = re.sub(r'^\d+\s+', '', sp).strip()
                    sp_id = sp.split()[0] if sp and sp.split()[0].isdigit() else None
                    if sp_id:
                        connected_dests = set(links_map.get(sp, set())) | set(links_map.get(sp_id, set()))
                    else:
                        connected_dests = set(links_map.get(sp, set())) | set(links_map.get(clean_sp, set()))

                    sp_target = sp_id if sp_id else clean_sp
                    clean_dests = []
                    # 1. Immediately sever direct leaks to physical hardware or unauthorized mix sinks
                    for dp in connected_dests:
                        dp_clean = re.sub(r'^\d+\s+', '', dp).strip()
                        if not dp_clean or dp_clean.isdigit():
                            continue
                        clean_dests.append(dp_clean)
                        is_auth = dp_clean.startswith(channel_sink_prefix) or dp_clean.startswith(submix_prefix) or dp_clean.startswith("wave_meter_") or dp_clean.startswith("WaveController_fx_") or dp_clean.startswith("input.WaveController_fx_") or (not has_active_sink_mix and dp_clean.startswith(("alsa_output.", "bluez_output.")))
                        if not is_auth:
                            dp_target = dp.split()[0] if dp and dp.split()[0].isdigit() else dp
                            pw_unlink_ports(sp_target, dp_target)
                            need_sync = True

                    # 2. Verify app is cleanly attached to its pre-fader channel ingestion sink or ALL active submixes
                    if is_exposed:
                        if not any(dc.startswith(channel_sink_prefix) for dc in clean_dests):
                            need_sync = True
                    elif expected_submix_prefixes:
                        has_fx = any(dc.startswith(("WaveController_fx_", "input.WaveController_fx_")) for dc in clean_dests)
                        if not has_fx:
                            for exp_pref in expected_submix_prefixes:
                                if not any(dc.startswith(exp_pref) for dc in clean_dests):
                                    need_sync = True
                                    break

                    # 3. Ensure pre-fader app telemetry meter attaches promptly even when WirePlumber
                    # already linked the sole submix directly (so need_sync remained False).
                    if not any(dc.startswith("wave_meter_") for dc in clean_dests):
                        needs_meter_refresh = True

                if need_sync:
                    if in_ports is None:
                        in_ports = pw_list_ports("in", with_ids=True)
                    self._sync_channel_audio_routing(channel_id=ch_id, out_ports=out_ports, in_ports=in_ports, links_map=links_map, port_meta=port_meta)
                    for app in assigned:
                        self._bind_app_to_wireplumber_target(app, ch_id)
                    reconciled_any = True

            if reconciled_any:
                self._notify_peak_monitor_refresh()
            else:
                if needs_meter_refresh:
                    self._notify_peak_monitor_refresh()
                # Reconcile unassigned application streams when _sync_channel_audio_routing didn't already run it
                self._sync_unassigned_app_streams(out_ports=out_ports, links_map=links_map, port_meta=port_meta)
        except Exception:
            pass

    def refresh_devices(self):
        """Discovers available physical output sinks and input sources from PipeWire."""
        try:
            out = subprocess.check_output(["wpctl", "status"], text=True, stderr=subprocess.DEVNULL)
            sinks = []
            sources = []
            
            in_sinks = False
            in_sources = False
            
            for line in out.splitlines():
                if "Sinks:" in line:
                    in_sinks = True
                    in_sources = False
                    continue
                elif "Sources:" in line:
                    in_sinks = False
                    in_sources = True
                    continue
                elif "Filters:" in line or "Streams:" in line or "Video" in line:
                    in_sinks = False
                    in_sources = False
                    continue
                
                line_str = line.strip()
                if not line_str or line_str.startswith("├") or line_str.startswith("└") or line_str.startswith("│"):
                    is_def = "*" in line_str
                    parts = line_str.replace("├─", "").replace("└─", "").replace("│", "").replace("*", "").strip()
                    if parts and parts[0].isdigit():
                        tokens = parts.split(".", 1)
                        if len(tokens) == 2:
                            node_id = tokens[0].strip()
                            name_part = tokens[1].split("[")[0].strip()
                            name_lower = name_part.lower()
                            if any(x in name_lower for x in ["facecam", "cam", "video", "virtual", "null", "wavecontroller", "submix", "loopback", "wave_sink", "wave_mic"]):
                                continue
                            if in_sinks:
                                sinks.append({"id": node_id, "name": name_part, "is_default": is_def})
                            elif in_sources:
                                sources.append({"id": node_id, "name": name_part, "is_default": is_def})
            
            with self._lock:
                self.output_devices = sinks
                if sinks and (not self.selected_monitor_device or "wavecontroller" in str(self.selected_monitor_device).lower()):
                    for s in sinks:
                        if any(k in s["name"].lower() for k in ("wave", "elgato")):
                            self.selected_monitor_device = s["name"]
                            break
                    if not self.selected_monitor_device or "wavecontroller" in str(self.selected_monitor_device).lower():
                        for s in sinks:
                            if s.get("is_default"):
                                self.selected_monitor_device = s["name"]
                                break
                    if (not self.selected_monitor_device or "wavecontroller" in str(self.selected_monitor_device).lower()) and sinks:
                        self.selected_monitor_device = sinks[0]["name"]
        except Exception:
            pass

    def _refresh_node_cache(self):
        """Scans PipeWire graph and caches active playback stream Node IDs."""
        cache = {}
        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                media_class = props.get("media.class", "")
                
                # Client Application Stream Isolation: NEVER index client playback streams for volume adjustments
                if media_class == "Stream/Output/Audio" and not props.get("node.name", "").startswith("output.WaveController_submix_"):
                    continue

                if "Stream/Output/Audio" in media_class or media_class.startswith("Audio/"):
                    node_id = str(obj["id"])
                    names = [
                        props.get("application.name", "").lower(),
                        props.get("application.process.binary", "").lower(),
                        props.get("node.name", "").lower(),
                        props.get("node.description", "").lower()
                    ]
                    for n in names:
                        if n:
                            if n not in cache:
                                cache[n] = []
                            if node_id not in cache[n]:
                                cache[n].append(node_id)
        except Exception:
            pass

        with self._lock:
            self._node_cache = cache
            self._last_cache_time = time.monotonic()

    KNOWN_AUDIO_BINARIES = KNOWN_AUDIO_BINARIES

    def get_active_application_streams(self) -> list:
        """Discovers running audio applications from active PipeWire streams and desktop processes."""
        apps = []
        seen = set()

        # 1. Active PipeWire Audio Streams
        try:
            data = safe_pw_dump()
            clients = {
                obj["id"]: (obj.get("info") or {}).get("props") or {}
                for obj in data
                if isinstance(obj, dict) and obj.get("type") == "PipeWire:Interface:Client"
            }
            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                media_class = props.get("media.class", "")
                node_name = props.get("node.name", "")
                app_id = props.get("application.id", "")
                portal_app_id = props.get("pipewire.access.portal.app_id") or props.get("application.id") or ""
                
                # Only include genuine client audio playback streams (not sinks, sources, DSP nodes, or internal loopbacks)
                media_role = props.get("media.role", "")
                if media_class == "Stream/Output/Audio" and media_role != "DSP":
                    client_id = props.get("client.id")
                    c_props = clients.get(client_id, {}) if client_id is not None else {}

                    name = props.get("application.name") or props.get("node.description") or props.get("media.name") or node_name
                    binary = props.get("application.process.binary", "") or c_props.get("application.process.binary", "")
                    icon = props.get("application.icon-name") or props.get("application.icon_name") or c_props.get("application.icon-name") or c_props.get("application.icon_name")
                    node_id = obj.get("id")

                    if not portal_app_id:
                        portal_app_id = c_props.get("pipewire.access.portal.app_id") or c_props.get("application.id") or ""
                    if not app_id:
                        app_id = c_props.get("application.id", "")
                    
                    if not name:
                        continue

                    # Unwrap PipeWire ALSA and ALSA playback wrappers
                    m_alsa = re.match(r"^(?:PipeWire\s+ALSA|ALSA\s+Playback)\s*\[(.*?)\]", name, re.IGNORECASE)
                    if m_alsa:
                        unwrapped = m_alsa.group(1).strip()
                        if unwrapped:
                            name = unwrapped
                            if not binary:
                                binary = unwrapped

                    if name.lower() in ("alsa playback", "pipewire alsa") and node_name.startswith("alsa_playback."):
                        extracted = node_name[len("alsa_playback."):].strip()
                        if extracted:
                            name = extracted
                            if not binary:
                                binary = extracted

                    # Strip trailing [Playback] qualifier e.g. "feishin [Playback]" -> "feishin"
                    name_stripped = re.sub(r"\s*\[Playback\]\s*$", "", name, flags=re.IGNORECASE).strip()
                    if name_stripped:
                        name = name_stripped

                    name_low = str(name).lower().strip()
                    bin_low = str(binary).lower().strip()
                    node_low = str(node_name).lower().strip()
                    app_id_low = str(app_id).lower().strip()
                    portal_low = str(portal_app_id).lower().strip()
                    bin_file = bin_low.split("/")[-1].split("\\")[-1] if bin_low else ""

                    # Exclude PipeWire daemon / internal processes without discarding PipeWire ALSA clients
                    if bin_file in ("pipewire", "pipewire-pulse") or node_low in ("pipewire", "pipewire-pulse") or name_low in ("pipewire", "pipewire-pulse") or node_low.startswith("pipewire-"):
                        continue
                    
                    # Exclude internal virtual submixes, loopbacks, meters, and system utilities
                    internal_keywords = [
                        "wavecontroller", "submix", "loopback", "wave_sink", "wave_mic",
                        "vcp_monitor", "pw-record", "parecord", "wireplumber",
                        "easyeffects", "wpctl", "system_capture", "system capture",
                        "speech-dispatcher", "null-sink", "pw-loopback", "monitor",
                        "pavucontrol", "org.pulseaudio.pavucontrol", "libremidi", "midi-bridge", "bluez_midi"
                    ]
                    if any(kw in name_low or kw in bin_low or kw in node_low or kw in app_id_low or kw in portal_low for kw in internal_keywords):
                        continue

                    # For Electron, Flatpak, WebRTC, and Steam/Proton streams, map process binary, app id, or PID metadata to human-readable application name
                    known_apps = get_known_audio_applications()
                    pid = props.get("application.process.id") or props.get("pipewire.sec.pid") or c_props.get("application.process.id") or c_props.get("pipewire.sec.pid")
                    pid_meta = resolve_pid_game_metadata(pid) if pid else {}
                    steam_game_name = pid_meta.get("steam_game_name", "")
                    exe_name = pid_meta.get("exe_name", "")
                    matched_entry = None

                    if bin_file in known_apps and not steam_game_name and not exe_name:
                        matched_entry = known_apps[bin_file]
                    elif portal_low in known_apps and not steam_game_name:
                        matched_entry = known_apps[portal_low]
                    elif app_id_low in known_apps and not steam_game_name:
                        matched_entry = known_apps[app_id_low]
                    elif name_low in known_apps and not steam_game_name:
                        matched_entry = known_apps[name_low]
                    elif any(d in portal_low or d in bin_low or d in app_id_low for d in ("discord", "vesktop", "webcord")):
                        matched_entry = ("Discord", "discord")
                    elif any(s in portal_low or s in bin_low or s in app_id_low for s in ("spotify",)):
                        matched_entry = ("Spotify", "spotify")

                    generic_stream_names = (
                        "chromium", "webrtc voiceengine", "webrtc", "electron", "playback",
                        "chromium input", "chromium output", "wine64-preloader", "wine-preloader",
                        "wine", "wine64", "fmod ex app", "fmod", "sdl application", "wwise",
                        "openal soft", "reaper", "pressure-vessel-adverb", "pv-adverb", "audio stream"
                    )

                    if matched_entry:
                        known_name, known_icon = matched_entry
                        if name_low in generic_stream_names or not name or name_low == bin_file or name_low == portal_low or name_low in known_apps:
                            name = known_name
                        icon = known_icon
                    elif steam_game_name and (name_low in generic_stream_names or name_low.endswith(".exe") or name_low == bin_file):
                        name = steam_game_name
                        steam_ic = resolve_steam_game_icon(name, pid_meta.get("steam_app_id"))
                        if steam_ic:
                            icon = steam_ic
                        elif not icon:
                            icon = "input-gaming-symbolic"
                    elif exe_name and name_low in generic_stream_names:
                        name = re.sub(r"\.exe$", "", exe_name, flags=re.IGNORECASE)
                        steam_ic = resolve_steam_game_icon(name, pid_meta.get("steam_app_id"))
                        if steam_ic:
                            icon = steam_ic
                        elif not icon:
                            icon = "input-gaming-symbolic"

                    if steam_game_name or pid_meta.get("steam_app_id"):
                        if not icon or icon in ("input-gaming-symbolic", "audio-x-generic-symbolic", "audio-x-generic", "application-default-icon", "steam"):
                            steam_ic = resolve_steam_game_icon(name or steam_game_name, pid_meta.get("steam_app_id"))
                            if steam_ic:
                                icon = steam_ic

                    # If icon is missing or generic (e.g. chromium on Electron apps), resolve from app name, portal ID, and binary
                    if not icon or (icon in ("chromium", "google-chrome", "audio-x-generic", "audio-x-generic-symbolic", "application-default-icon") and "chrome" not in name_low and "chromium" not in name_low):
                        if portal_app_id:
                            resolved_portal = self.resolve_icon_for_app(portal_app_id)
                            if resolved_portal and resolved_portal not in ("audio-x-generic-symbolic", "audio-card-symbolic"):
                                icon = resolved_portal
                        if not icon or icon in ("audio-x-generic-symbolic", "audio-card-symbolic"):
                            resolved = self.resolve_icon_for_app(name)
                            if resolved and resolved not in ("audio-x-generic-symbolic", "audio-card-symbolic"):
                                icon = resolved
                            elif bin_file:
                                resolved_bin = self.resolve_icon_for_app(bin_file)
                                if resolved_bin and resolved_bin not in ("audio-x-generic-symbolic", "audio-card-symbolic"):
                                    icon = resolved_bin

                    if name not in seen and name.lower() not in seen:
                        seen.add(name)
                        seen.add(name.lower())
                        effective_bin = binary or name.lower()
                        if exe_name and (not binary or bin_file in GENERIC_COMPATIBILITY_RUNNERS):
                            effective_bin = exe_name
                        resolved_ic = icon or self.resolve_icon_for_app(name)
                        s_aid = pid_meta.get("steam_app_id", "") or resolve_steam_app_id(name or steam_game_name)
                        is_game = is_game_app_or_channel(
                            name=name,
                            binary=effective_bin,
                            exe_name=exe_name,
                            steam_app_id=s_aid,
                            steam_game_name=steam_game_name,
                            media_role=media_role,
                            icon=resolved_ic,
                        )
                        apps.append({
                            "id": node_id,
                            "name": name,
                            "binary": effective_bin,
                            "exe_name": exe_name,
                            "steam_game_name": steam_game_name,
                            "steam_app_id": s_aid,
                            "is_game": is_game,
                            "running": True,
                            "icon": resolved_ic
                        })
        except Exception:
            pass

        # 2. Running desktop applications that are audio-capable, but not generic non-audio
        # 2. Discover running desktop applications from /proc so idle apps can be pre-assigned
        # Strictly exclude background helper sub-processes and non-audio messaging/notification
        # utilities such as Signal or browser renderer workers.
        now_ts = time.monotonic()
        cached_proc_ts = getattr(self, "_proc_apps_cache_ts", 0.0)
        cached_proc_apps = getattr(self, "_proc_apps_cache", [])
        if (now_ts - cached_proc_ts) < 2.0 and cached_proc_apps:
            for p_app in cached_proc_apps:
                app_title = p_app["name"]
                if app_title not in seen and app_title.lower() not in seen:
                    seen.add(app_title)
                    seen.add(app_title.lower())
                    apps.append(dict(p_app))
            return apps

        non_audio_hints = (
            "--type=renderer", "--type=gpu-process", "--type=zygote", "gpu-process",
            "chrome-sandbox", "crashpad", "plugin-container", "sandboxed", "renderer-process",
            "signal-desktop", "signal"
        )
        from wavecontroller.engine.graph.process_classifier import is_generic_desktop_interpreter
        discovered_proc_apps = []
        proc_seen = set()
        known_apps = get_known_audio_applications()
        self_pid = str(os.getpid())
        try:
            for proc_entry in os.listdir("/proc"):
                if not proc_entry.isdigit() or proc_entry == self_pid:
                    continue
                try:
                    comm_file = os.path.join("/proc", proc_entry, "comm")
                    with open(comm_file, "r", encoding="utf-8", errors="ignore") as f:
                        comm = f.read().strip().lower()
                    if not comm or comm in ("signal-desktop", "signal", "wavecontroller"):
                        continue

                    cmd_file = os.path.join("/proc", proc_entry, "cmdline")
                    with open(cmd_file, "rb") as f:
                        cmdline = f.read().replace(b'\x00', b' ').decode('utf-8', errors='ignore').lower()

                    if "wavecontroller" in cmdline or any(token in cmdline for token in non_audio_hints):
                        continue

                    matched_key = None
                    if comm in known_apps and not is_generic_desktop_interpreter(comm):
                        matched_key = comm
                    else:
                        for k in known_apps:
                            if is_generic_desktop_interpreter(k):
                                continue
                            if len(k) >= 4 and (
                                f"/{k}" in cmdline or f"app/{k}" in cmdline or f"bin/{k}" in cmdline or
                                k in comm or f" {k}" in cmdline or f"{k} " in cmdline
                            ):
                                matched_key = k
                                break

                    if matched_key is None:
                        continue

                    app_title, app_icon = known_apps[matched_key]
                    title_low = app_title.lower()
                    if title_low in proc_seen or title_low == "signal" or any(kw in title_low for kw in ("wavecontroller", "pavucontrol", "volume control", "qpwgraph", "easyeffects", "wireplumber")):
                        continue

                    proc_seen.add(app_title.lower())
                    bin_name = matched_key
                    if comm and comm not in ("bwrap", "flatpak-spawn"):
                        bin_name = comm
                    if cmdline:
                        for token in cmdline.split():
                            t_clean = token.split("/")[-1].split("\\")[-1]
                            if t_clean in known_apps:
                                bin_name = t_clean
                                break
                    item = {
                        "id": None,
                        "name": app_title,
                        "binary": bin_name,
                        "icon": app_icon or self.resolve_icon_for_app(app_title)
                    }
                    discovered_proc_apps.append(item)
                    if app_title not in seen and app_title.lower() not in seen:
                        seen.add(app_title)
                        seen.add(app_title.lower())
                        apps.append(dict(item))
                except Exception:
                    pass
            self._proc_apps_cache = discovered_proc_apps
            self._proc_apps_cache_ts = now_ts
        except Exception:
            pass

        return apps

    def get_detected_apps(self) -> list:
        """Discovers running audio applications from active PipeWire streams and desktop processes."""
        return self.get_active_application_streams()

    def get_discoverable_games(self) -> list:
        """
        Returns a combined list of currently running games (pinned first) and installed Steam games
        (when 'scan_steam_games' is enabled), with their resolved game icons.
        """
        if not config_manager.get("enable_game_channels", True):
            return []

        games = []
        seen_names = set()
        seen_appids = set()

        running_streams = self.get_active_application_streams()
        for app_info in running_streams:
            if app_info.get("is_game") or is_game_app_or_channel(
                name=app_info.get("name", ""),
                binary=app_info.get("binary", ""),
                exe_name=app_info.get("exe_name", ""),
                steam_app_id=app_info.get("steam_app_id", ""),
                steam_game_name=app_info.get("steam_game_name", ""),
                icon=app_info.get("icon", ""),
            ):
                nm = app_info.get("name", "")
                aid = str(app_info.get("steam_app_id", "") or resolve_steam_app_id(nm)).strip()
                seen_names.add(nm.lower())
                if aid:
                    seen_appids.add(aid)
                ic = app_info.get("icon", "")
                if not ic or ic in ("audio-x-generic-symbolic", "audio-card-symbolic", "applications-multimedia-symbolic"):
                    ic = resolve_steam_game_icon(nm, aid) or "input-gaming-symbolic"
                item = dict(app_info)
                item["steam_app_id"] = aid
                item["is_game"] = True
                item["running"] = True
                item["icon"] = ic
                games.append(item)

        if config_manager.get("scan_steam_games", True):
            manifests = _get_steam_manifests_map()
            for aid, info in sorted(manifests.items(), key=lambda kv: kv[1].get("name", "").lower()):
                gname = info.get("name", "").strip()
                if not gname or gname.lower() in seen_names or aid in seen_appids:
                    continue
                seen_names.add(gname.lower())
                seen_appids.add(aid)
                ic = resolve_steam_game_icon(gname, aid) or "input-gaming-symbolic"
                games.append({
                    "id": None,
                    "name": gname,
                    "binary": info.get("installdir", gname),
                    "exe_name": "",
                    "steam_game_name": gname,
                    "steam_app_id": aid,
                    "is_game": True,
                    "running": False,
                    "icon": ic,
                })

        return games

    def is_channel_game(self, channel_info_or_id) -> bool:
        """Determines whether a channel represents a game channel (explicitly or via smart detection)."""
        ch_info = None
        if isinstance(channel_info_or_id, dict):
            ch_info = channel_info_or_id
        else:
            ch_id_str = str(channel_info_or_id or "")
            for c in self.channels:
                if c.get("id") == ch_id_str:
                    ch_info = c
                    break
        if not ch_info:
            return False

        ch_type = str(ch_info.get("type", "")).lower()
        if ch_type in ("source", "virtual", "group"):
            return False

        if str(ch_info.get("category", "")).lower() == "game":
            return True

        ch_id = ch_info.get("id", "")
        ch_name = ch_info.get("name", "")
        ch_icon = ch_info.get("icon", "")
        s_aid = str(ch_info.get("steam_app_id", "")).strip()

        if is_game_app_or_channel(name=ch_name, steam_app_id=s_aid, icon=ch_icon):
            ch_info["category"] = "game"
            if not s_aid:
                ch_info["steam_app_id"] = resolve_steam_app_id(ch_name)
            return True

        for assigned_app in self.assigned_apps.get(ch_id, []):
            if is_game_app_or_channel(name=assigned_app):
                ch_info["category"] = "game"
                if not s_aid:
                    ch_info["steam_app_id"] = resolve_steam_app_id(assigned_app)
                return True

        return False

    def set_channel_banner_config(
        self,
        channel_id: str,
        banner_enabled: bool = None,
        custom_banner_path: str = None,
        hide_title_overlay: bool = None
    ):
        """Updates per-channel banner artwork settings and persists them to config.json."""
        with self._lock:
            for ch in self.channels:
                if ch.get("id") == channel_id:
                    if banner_enabled is not None:
                        ch["banner_enabled"] = bool(banner_enabled)
                    if custom_banner_path is not None:
                        if custom_banner_path:
                            ch["custom_banner_path"] = str(custom_banner_path)
                        else:
                            ch.pop("custom_banner_path", None)
                    if hide_title_overlay is not None:
                        ch["hide_title_overlay"] = bool(hide_title_overlay)
                    break
            self._save_state_to_config(immediate=True)

    def assign_app_to_channel(self, channel_id: str, app_name: str, app_binary: str = ""):
        with self._lock:
            for ch, apps in self.assigned_apps.items():
                if app_name in apps:
                    apps.remove(app_name)
                if app_binary and app_binary in apps:
                    apps.remove(app_binary)
            if channel_id in self.assigned_apps:
                if app_name not in self.assigned_apps[channel_id]:
                    self.assigned_apps[channel_id].append(app_name)
                if app_binary and app_binary.lower() != app_name.lower() and app_binary not in self.assigned_apps[channel_id]:
                    self.assigned_apps[channel_id].append(app_binary)
            else:
                self.assigned_apps[channel_id] = [app_name]
                if app_binary and app_binary.lower() != app_name.lower():
                    self.assigned_apps[channel_id].append(app_binary)
                
            self._save_state_to_config(immediate=True)
            self._refresh_node_cache()
            self._notify_peak_monitor_refresh()

        def _bg():
            self._publish_wireplumber_route_guard()
            # 0. Force-unmute the application and clear any drawer volume overrides
            canon_app = str(app_name).lower().strip()
            with self._lock:
                if hasattr(self, "_app_volume_overrides"):
                    self._app_volume_overrides.pop(canon_app, None)
                    if app_binary:
                        self._app_volume_overrides.pop(str(app_binary).lower().strip(), None)
            try:
                tokens = self._get_match_tokens(app_name)
                if app_binary:
                    tokens.update(self._get_match_tokens(app_binary))
                data = safe_pw_dump()
                for obj in data:
                    if obj.get("type") == "PipeWire:Interface:Node":
                        props = obj.get("info", {}).get("props", {})
                        if self._node_matches_tokens(props, tokens):
                            nid = str(obj["id"])
                            self._dispatch_node_volume(nid, 1.00, False)
            except Exception:
                pass

            # Sever any existing links from this app to Fallback or direct mix sinks
            try:
                tokens = self._get_match_tokens(app_name)
                if app_binary:
                    tokens.update(self._get_match_tokens(app_binary))
                port_meta = self._get_active_port_metadata_map()
                links_map = self._get_pw_links_map()
                for src_p, dests in links_map.items():
                    if ":output_" in src_p and self._port_matches_tokens(src_p, tokens, port_meta):
                        src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
                        for dest_p in dests:
                            dest_clean = re.sub(r'^\d+\s+', '', dest_p).strip()
                            dest_target = dest_p.split()[0] if dest_p and dest_p.split()[0].isdigit() else dest_p
                            if (
                                dest_clean.startswith("WaveController_Fallback_Sink:")
                                or "WaveController_fallback" in dest_clean
                                or dest_clean.startswith("WaveController_personal_mix_Sink:")
                                or (
                                    dest_clean.startswith("WaveController_Channel_")
                                    and not dest_clean.startswith(f"WaveController_Channel_{channel_id}:")
                                )
                            ):
                                pw_unlink_ports(src_target, dest_target)
            except Exception:
                pass

            self._sync_channel_audio_routing(channel_id=channel_id)
            self._bind_app_to_wireplumber_target(app_name, channel_id)
            self._notify_peak_monitor_refresh()

        threading.Thread(target=_bg, daemon=True).start()

    def unassign_app_from_channel(self, channel_id: str, app_name: str):
        with self._lock:
            if channel_id in self.assigned_apps:
                if app_name in self.assigned_apps[channel_id]:
                    self.assigned_apps[channel_id].remove(app_name)
            self._save_state_to_config(immediate=True)
            self._refresh_node_cache()
            self._notify_peak_monitor_refresh()

        # Synchronous fast sever to prevent UI race conditions with get_channel_all_apps
        app_out_ports = []
        try:
            tokens = self._get_match_tokens(app_name)
            port_meta = self._get_active_port_metadata_map()
            links_map = self._get_pw_links_map()
            for src_p, dests in links_map.items():
                if ":output_" in src_p and self._port_matches_tokens(src_p, tokens, port_meta):
                    app_out_ports.append(src_p)
                    src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
                    for dest_p in dests:
                        dest_clean = re.sub(r'^\d+\s+', '', dest_p).strip()
                        dest_target = dest_p.split()[0] if dest_p and dest_p.split()[0].isdigit() else dest_p
                        if (
                            f"input.WaveController_submix_{channel_id}_" in dest_clean or
                            dest_clean.startswith(f"WaveController_Channel_{channel_id}:") or
                            dest_clean.startswith("WaveController_personal_mix_Sink:")
                        ):
                            pw_unlink_ports(src_target, dest_target)
        except Exception:
            pass

        def _bg():
            self._publish_wireplumber_route_guard()
            # 0. Force-unmute the application and clear any drawer volume overrides
            canon_app = str(app_name).lower().strip()
            with self._lock:
                if hasattr(self, "_app_volume_overrides"):
                    self._app_volume_overrides.pop(canon_app, None)
            try:
                tokens = self._get_match_tokens(app_name)
                data = safe_pw_dump()
                for obj in data:
                    if obj.get("type") == "PipeWire:Interface:Node":
                        props = obj.get("info", {}).get("props", {})
                        if self._node_matches_tokens(props, tokens):
                            nid = str(obj["id"])
                            self._dispatch_node_volume(nid, 1.00, False)
            except Exception:
                pass

            # 1. Clear WirePlumber target binding for this channel
            self._unbind_app_from_wireplumber_target(app_name, channel_id)

            # 2. Resync channel routing
            self._sync_channel_audio_routing(channel_id=channel_id)

            # 3. Immediately route this app to the physical fallback output — do not wait for
            #    the next reconcile cycle.  Without this, WirePlumber re-asserts target.node=-1
            #    and the stream floats silently until the watchdog fires.
            self._sync_unassigned_app_streams()
            self._notify_peak_monitor_refresh()

        threading.Thread(target=_bg, daemon=True).start()

    def is_channel_sink_exposed(self, channel_id: str) -> bool:
        with self._lock:
            ch = next((c for c in self.channels if c["id"] == channel_id), None)
            return bool(ch.get("expose_sink", False)) if ch else False

    def set_channel_sink_exposed(self, channel_id: str, exposed: bool):
        with self._lock:
            ch = next((c for c in self.channels if c["id"] == channel_id), None)
            if ch:
                ch["expose_sink"] = bool(exposed)
                self._save_state_to_config(immediate=True)
                self._notify_peak_monitor_refresh()

        def _bg():
            self._ensure_virtual_mix_nodes()
            self._publish_wireplumber_route_guard()
            self._refresh_node_cache()
            self._sync_channel_audio_routing(channel_id=channel_id)
            self._notify_peak_monitor_refresh()

        threading.Thread(target=_bg, daemon=True).start()

    def get_channel_connected_apps(self, channel_id: str) -> list:
        """
        Returns all live audio client streams actively linked to this channel's virtual ingestion sink.
        Excludes WaveController internal nodes, submix loopbacks, and telemetry taps.
        """
        if not self.is_channel_sink_exposed(channel_id):
            return []

        connected_apps = []
        try:
            links_map = self._get_pw_links_map()
            port_meta = self._get_active_port_metadata_map()
            target_prefix = f"WaveController_Channel_{channel_id}:playback_"
            
            # Seed seen set with manually assigned apps to avoid duplicate entries
            manually_assigned = {str(a).strip().lower() for a in self.get_assigned_apps(channel_id)}
            seen_app_names = set(manually_assigned)

            for src_port, dests in links_map.items():
                # 1. Skip pure numeric port IDs (e.g. "121", "90")
                if not src_port or src_port.isdigit():
                    continue

                # 2. Strip numeric prefix from pw-link -I output (e.g. "121 Shortwave:output_FL" -> "Shortwave:output_FL")
                clean_src = re.sub(r'^\d+\s+', '', src_port.strip())
                if not clean_src or clean_src.isdigit():
                    continue

                if any(d.startswith(target_prefix) or re.sub(r'^\d+\s+', '', d.strip()).startswith(target_prefix) for d in dests):
                    if clean_src.startswith("WaveController_") or clean_src.startswith("output.WaveController_") or clean_src.startswith("wave_"):
                        continue

                    meta = port_meta.get(clean_src) or port_meta.get(clean_src.lower()) or port_meta.get(src_port) or {}
                    app_name = meta.get("steam_game_name") or meta.get("app_name")
                    if not app_name:
                        bin_raw = meta.get("exe_name") or meta.get("binary", "")
                        known_apps = get_known_audio_applications()
                        if bin_raw:
                            bin_file = bin_raw.split("/")[-1].split("\\")[-1]
                            if bin_file in known_apps:
                                app_name = known_apps[bin_file][0]
                            else:
                                app_name = bin_file
                    if not app_name:
                        node_raw = meta.get("node_name") or clean_src.rsplit(":", 1)[0]
                        node_clean = re.sub(r'^\d+\s+', '', node_raw.strip())
                        known_apps = get_known_audio_applications()
                        if node_clean.lower() in known_apps:
                            app_name = known_apps[node_clean.lower()][0]
                        else:
                            app_name = node_clean

                    # Do not include raw numeric strings or hardware ALSA ports
                    if not app_name or app_name.isdigit() or app_name.lower().startswith("alsa_"):
                        continue

                    canon = str(app_name).strip().lower()
                    if canon and canon not in seen_app_names:
                        seen_app_names.add(canon)
                        connected_apps.append({
                            "name": app_name,
                            "binary": canon,
                            "icon": self.resolve_icon_for_app(app_name),
                            "source": "virtual_sink"
                        })
        except Exception:
            pass
        return connected_apps

    def get_channel_all_apps(self, channel_id: str) -> list:
        """
        Returns all applications assigned to this channel (both manually assigned in UI and
        dynamically connected via the system virtual sink).
        """
        all_apps = []
        seen = set()

        # 1. Manually assigned apps in WaveController
        assigned = self.get_assigned_apps(channel_id)
        for app in assigned:
            app_clean = str(app).strip()
            if app_clean and not app_clean.isdigit() and app_clean.lower() not in seen and not app_clean.startswith("usb-") and not app_clean.startswith("alsa_card.") and not app_clean.startswith("alsa_"):
                seen.add(app_clean.lower())
                all_apps.append({
                    "name": app_clean,
                    "binary": app_clean.lower(),
                    "icon": self.resolve_icon_for_app(app_clean),
                    "source": "manual"
                })

        # 2. Dynamically connected apps through virtual sink (Way 2)
        if self.is_channel_sink_exposed(channel_id):
            connected = self.get_channel_connected_apps(channel_id)
            for c in connected:
                c_name = str(c.get("name", "")).strip()
                if not c_name or c_name.isdigit():
                    continue
                c_name_low = c_name.lower()
                if c_name_low not in seen:
                    seen.add(c_name_low)
                    all_apps.append(c)

        return all_apps

    def get_assigned_apps(self, channel_id: str) -> list:
        with self._lock:
            if not any(c.get("id") == channel_id for c in self.channels):
                return []
            return list(self.assigned_apps.get(channel_id, []))

    # -------------------------------------------------------------
    # Channel Master Gain / Stream Volume (1:1 with Volume Controller Plus)
    # -------------------------------------------------------------
    def is_channel_linked(self, channel_id: str) -> bool:
        """Returns True if the channel has multi-mix linking enabled."""
        with self._lock:
            states = self.channel_states.get(channel_id, {})
            if not states:
                return True
            return any(s.get("linked", True) for s in states.values())

    def set_channel_linked(self, channel_id: str, linked: bool):
        """Sets the linking state for a channel across all mixes."""
        with self._lock:
            if channel_id not in self.channel_states:
                self.channel_states[channel_id] = {}
            for mx in getattr(self, "mixes", []):
                mx_id = mx.get("id")
                if mx_id not in self.channel_states[channel_id]:
                    self.channel_states[channel_id][mx_id] = {
                        "volume": 100,
                        "muted": False,
                        "linked": linked,
                        "enabled": True
                    }
            master_vol = self.get_channel_master_volume(channel_id)
            master_muted = self.get_channel_master_mute(channel_id)
            for m_id in self.channel_states[channel_id]:
                self.channel_states[channel_id][m_id]["linked"] = linked
                if linked:
                    self.channel_states[channel_id][m_id]["volume"] = master_vol
                    self.channel_states[channel_id][m_id]["muted"] = master_muted
            self._save_state_to_config(immediate=True)
            self._sync_channel_audio_routing(channel_id)

    def get_channel_master_volume(self, channel_id: str) -> int:
        with self._lock:
            if hasattr(self, "hardware_mgr") and self.hardware_mgr:
                ch_obj = next((c for c in self.channels if c["id"] == channel_id), None)
                is_mic = (
                    channel_id in ("mic", "elgato_wave_xlr") or
                    (ch_obj and ch_obj.get("type") in ("source", "hardware")) or
                    any(k in channel_id.lower() for k in ("mic", "fefine", "fifine", "wave", "elgato", "capture", "input"))
                )
                if is_mic and getattr(self.hardware_mgr, "is_elgato", False):
                    gain_db = getattr(self.hardware_mgr, "hardware_gain_db", None)
                    if gain_db is not None:
                        max_gain = float(self.hardware_mgr.get_max_gain_db()) if hasattr(self.hardware_mgr, "get_max_gain_db") else 75.0
                        return max(0, min(100, int(round((gain_db / max(1.0, max_gain)) * 100))))
            st = self.channel_master_states.get(channel_id, {})
            return st.get("volume", 80)

    def get_channel_master_mute(self, channel_id: str) -> bool:
        with self._lock:
            st = self.channel_master_states.get(channel_id, {})
            return st.get("muted", False)

    def set_channel_master_volume(self, channel_id: str, volume: int):
        with self._lock:
            if channel_id not in self.channel_master_states:
                self.channel_master_states[channel_id] = {"volume": 80, "muted": False}
            old_vol = self.channel_master_states[channel_id].get("volume", 80)
            vol = max(0, min(100, volume))
            diff = vol - old_vol
            self.channel_master_states[channel_id]["volume"] = vol
            is_muted = self.channel_master_states[channel_id].get("muted", False)

            ch_obj = next((c for c in self.channels if c["id"] == channel_id), None)
            is_mic = bool(ch_obj and ch_obj.get("type") in ("source", "hardware") or channel_id in ("mic", "elgato_wave_xlr"))

            # If Channel Link is enabled: sync master volume directly to all compatible mix send faders
            if self.is_channel_linked(channel_id):
                for mx in self.mixes:
                    mx_id = mx["id"]
                    if self.is_channel_mix_compatible(channel_id, mx_id):
                        if channel_id in self.channel_states and mx_id in self.channel_states[channel_id]:
                            self.channel_states[channel_id][mx_id]["volume"] = vol
                            self._submix_volume_queue[(channel_id, mx_id)] = (vol, is_muted)
            elif not self.is_channel_sink_exposed(channel_id):
                # For non-exposed app channels when unlinked, master volume scales submix loopbacks
                # while keeping raw application stream at unity (1.00) for pre-fader VU metering
                for mx in self.mixes:
                    mx_id = mx["id"]
                    if self.is_channel_mix_compatible(channel_id, mx_id):
                        if channel_id in self.channel_states and mx_id in self.channel_states[channel_id]:
                            sub_v = self.channel_states[channel_id][mx_id].get("volume", vol)
                            sub_m = self.channel_states[channel_id][mx_id].get("muted", is_muted)
                            self._submix_volume_queue[(channel_id, mx_id)] = (sub_v, sub_m)

            # Enqueue physical stream volume dispatch
            self._volume_queue[channel_id] = (vol, is_muted)
            self._volume_event.set()
            self._save_state_to_config(immediate=False)

    def set_channel_master_mute(self, channel_id: str, muted: bool):
        with self._lock:
            if channel_id not in self.channel_master_states:
                self.channel_master_states[channel_id] = {"volume": 80, "muted": False}
            self.channel_master_states[channel_id]["muted"] = muted
            vol = self.channel_master_states[channel_id].get("volume", 80)

            # Master Channel Mute cascades to ALL compatible submixes unconditionally
            for mx in self.mixes:
                mx_id = mx["id"]
                if self.is_channel_mix_compatible(channel_id, mx_id):
                    if channel_id in self.channel_states and mx_id in self.channel_states[channel_id]:
                        self.channel_states[channel_id][mx_id]["muted"] = muted
                        sub_v = self.channel_states[channel_id][mx_id].get("volume", vol)
                        self._submix_volume_queue[(channel_id, mx_id)] = (sub_v, muted)

            # Enqueue physical stream volume dispatch
            self._volume_queue[channel_id] = (vol, muted)
            self._volume_event.set()
            self._save_state_to_config(immediate=False)
            self._sync_channel_audio_routing(channel_id)

            # Sync physical Elgato hardware mute if this is a genuine hardware mic channel
            ch_obj = next((c for c in self.channels if c["id"] == channel_id), None)
            is_hw_mic = bool(ch_obj and ch_obj.get("type") in ("source", "hardware") and (
                channel_id in ("mic", "elgato_wave_xlr") or
                channel_id.startswith("elgato_wave") or
                "wave_xlr" in channel_id.lower() or
                "wave_3" in channel_id.lower() or
                "wave_1" in channel_id.lower() or
                "wave_neo" in channel_id.lower()
            ))
            if self.hardware_mgr and is_hw_mic:
                self.hardware_mgr.set_mode_mute("gain", muted, transient=True)

    def toggle_channel_master_mute(self, channel_id: str) -> bool:
        with self._lock:
            if channel_id not in self.channel_master_states:
                self.channel_master_states[channel_id] = {"volume": 80, "muted": False}
            curr = self.channel_master_states[channel_id].get("muted", False)
            new_mute = not curr
            self.channel_master_states[channel_id]["muted"] = new_mute
            vol = self.channel_master_states[channel_id].get("volume", 80)

            # Master Channel Mute cascades to ALL compatible submixes unconditionally
            for mx in self.mixes:
                mx_id = mx["id"]
                if self.is_channel_mix_compatible(channel_id, mx_id):
                    if channel_id in self.channel_states and mx_id in self.channel_states[channel_id]:
                        self.channel_states[channel_id][mx_id]["muted"] = new_mute

            self._volume_queue[channel_id] = (vol, new_mute)
            self._volume_event.set()
            self._save_state_to_config(immediate=False)

            # Determine hardware mic status while holding lock
            ch_obj = next((c for c in self.channels if c["id"] == channel_id), None)
            is_hw_mic = bool(ch_obj and ch_obj.get("type") in ("source", "hardware") and (
                channel_id in ("mic", "elgato_wave_xlr") or
                channel_id.startswith("elgato_wave") or
                "wave_xlr" in channel_id.lower() or
                "wave_3" in channel_id.lower() or
                "wave_1" in channel_id.lower() or
                "wave_neo" in channel_id.lower()
            ))

        # Heavy operations run outside the lock in a background thread to avoid blocking UI
        def _bg_sync():
            self._sync_channel_audio_routing(channel_id)
            # Sync physical Elgato hardware mute if this is a genuine hardware mic channel
            if self.hardware_mgr and is_hw_mic:
                self.hardware_mgr.set_mode_mute("gain", new_mute, transient=True)

        threading.Thread(target=_bg_sync, daemon=True).start()

        return new_mute

    # -------------------------------------------------------------
    # Mix Master Bus Control (for Discord, OBS, Headphones, etc.)
    # -------------------------------------------------------------
    def _match_mix_id(self, mix_id: str) -> str:
        if not mix_id:
            with self._lock:
                return self.mixes[0]["id"] if self.mixes else "personal_mix"
        target_low = str(mix_id).lower().strip()
        with self._lock:
            # 1. Exact match
            for m in self.mixes:
                if m["id"].lower() == target_low or m["name"].lower() == target_low:
                    return m["id"]
            # 2. Suffix/prefix match (e.g. "personal" -> "personal_mix")
            for m in self.mixes:
                m_id_low = m["id"].lower()
                m_name_low = m["name"].lower()
                if target_low in m_id_low or m_id_low in target_low:
                    return m["id"]
                if target_low in m_name_low or m_name_low in target_low:
                    return m["id"]
        return target_low

    @staticmethod
    def _pct_to_pipewire_gain(vol_pct: int) -> float:
        """
        Converts 0-100% volume slider percentage to quadratic broadcast fader gain.
        Formula: (vol_pct / 100.0) ** 2
        Provides silky-smooth, 1:1 acoustic linearity matching human hearing (50% = -12 dB / half perceived loudness).
        """
        frac = max(0.0, min(1.5, float(vol_pct) / 100.0))
        return frac ** 2

    def _get_mix_node_ids(self, mix_id: str) -> list:
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            cached = self._mix_node_ids_cache.get(canon_mix)
            if cached:
                return list(cached)

        ids = []
        target_sink = f"wavecontroller_{canon_mix.lower()}_sink"
        target_src = f"wavecontroller_{canon_mix.lower()}_source"
        with self._lock:
            mix_obj = next((m for m in self.mixes if m["id"] == canon_mix), None)
            target_dev = mix_obj.get("target_device") if mix_obj else None
            m_type = mix_obj.get("type", "source") if mix_obj else "source"

        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    n_name = props.get("node.name", "").lower()
                    media_class = props.get("media.class", "")
                    obj_id = str(obj["id"])
                    
                    # 1. Physical Hardware Sink Mix (e.g. Fifine, Mobo, USB DAC, Bluetooth headset, etc.)
                    if (m_type == "sink" or "personal" in canon_mix) and target_dev and target_dev not in ("none", ""):
                        if "elgato" not in target_dev.lower() and "wave" not in target_dev.lower():
                            from wavecontroller.engine.graph.stream_resolver import device_target_matches
                            if media_class == "Audio/Sink" and not n_name.startswith("bluez_output_internal.") and (
                                device_target_matches(target_dev, n_name)
                                or device_target_matches(target_dev, props.get("node.description", ""))
                            ):
                                ids.append(obj_id)

                    # 2. Virtual Broadcast Source Mixes (e.g. Stream Mix, Chat Mix) or fallback when no physical dev assigned
                    if not ids:
                        if target_src in n_name or target_sink in n_name:
                            ids.append(obj_id)
        except Exception:
            pass

        if not ids:
            self._refresh_node_cache()
            with self._lock:
                for name, node_ids in self._node_cache.items():
                    if target_sink in name or target_src in name:
                        ids.extend(node_ids)

        unique_ids = list(set(ids))
        if unique_ids:
            with self._lock:
                self._mix_node_ids_cache[canon_mix] = unique_ids
        return unique_ids

    def get_mix_master_volume(self, mix_id: str) -> int:
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            return self.mix_states.get(canon_mix, {}).get("volume", 100)

    def get_mix_master_mute(self, mix_id: str) -> bool:
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            return self.mix_states.get(canon_mix, {}).get("muted", False)

    def set_mix_master_volume(self, mix_id: str, volume: int):
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            if canon_mix not in self.mix_states:
                self.mix_states[canon_mix] = {"volume": 100, "muted": False}
            vol = max(0, min(100, volume))
            self.mix_states[canon_mix]["volume"] = vol
            self._mix_volume_queue[canon_mix] = (vol, self.mix_states[canon_mix].get("muted", False))
            self._volume_event.set()
            self._save_state_to_config(immediate=False)

    def set_mix_master_mute(self, mix_id: str, muted: bool):
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            if canon_mix not in self.mix_states:
                self.mix_states[canon_mix] = {"volume": 100, "muted": False}
            self.mix_states[canon_mix]["muted"] = muted
            self._mix_volume_queue[canon_mix] = (self.mix_states[canon_mix].get("volume", 100), muted)
            self._volume_event.set()
            self._save_state_to_config(immediate=False)
        threading.Thread(target=self._sync_mix_physical_output_routing, args=(canon_mix,), daemon=True).start()

    def toggle_mix_master_mute(self, mix_id: str) -> bool:
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            if canon_mix not in self.mix_states:
                self.mix_states[canon_mix] = {"volume": 100, "muted": False}
            curr = self.mix_states[canon_mix].get("muted", False)
            new_mute = not curr
            self.mix_states[canon_mix]["muted"] = new_mute
            self._mix_volume_queue[canon_mix] = (self.mix_states[canon_mix].get("volume", 100), new_mute)
            self._volume_event.set()
            self._save_state_to_config(immediate=False)
        threading.Thread(target=self._sync_mix_physical_output_routing, args=(canon_mix,), daemon=True).start()
        return new_mute

    def _dispatch_node_volume(self, node_id: str, gain: float, is_muted: bool):
        """
        Dispatches volume to a PipeWire node with strict single in-flight queuing and state deduplication.
        Prevents WirePlumber process backlog during high-speed mouse dragging (60-120 FPS) and background syncs.
        """
        n_id_str = str(node_id)
        quantized = (round(float(gain), 4), bool(is_muted))
        with self._lock:
            if self._last_dispatched_node_vol.get(n_id_str) == quantized and n_id_str not in self._pending_node_dispatches:
                return
            self._pending_node_dispatches[n_id_str] = (gain, is_muted)
            if n_id_str in self._in_flight_nodes:
                return
            self._in_flight_nodes.add(n_id_str)

        def _worker(nid: str):
            while True:
                with self._lock:
                    target = self._pending_node_dispatches.pop(nid, None)
                    if target is None:
                        self._in_flight_nodes.discard(nid)
                        break
                g_val, m_val = target
                try:
                    with self._lock:
                        prev = self._last_dispatched_node_vol.get(nid)
                    prev_g = prev[0] if prev is not None else None
                    prev_m = prev[1] if prev is not None else None
                    q_g = round(float(g_val), 4)
                    q_m = bool(m_val)
                    if prev_g is None or prev_g != q_g:
                        subprocess.run(["wpctl", "set-volume", nid, f"{g_val:.4f}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if prev_m is None or prev_m != q_m:
                        subprocess.run(["wpctl", "set-mute", nid, "1" if q_m else "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    with self._lock:
                        self._last_dispatched_node_vol[nid] = (q_g, q_m)
                except Exception:
                    pass

        threading.Thread(target=_worker, args=(n_id_str,), daemon=True).start()

    def set_ducking_multiplier(self, ch_id: str, mix_id: str, scale: float):
        """Applies a non-destructive runtime ducking attenuation multiplier without mutating saved fader state."""
        canon_mix = self._match_mix_id(mix_id)
        key = (ch_id, canon_mix)
        clamped = max(0.02, min(1.0, float(scale)))
        with self._lock:
            prev = self._ducking_multipliers.get(key, 1.0)
            if abs(prev - clamped) < 0.008 and not (clamped >= 0.999 and prev < 0.999):
                return
            if clamped >= 0.999:
                self._ducking_multipliers.pop(key, None)
            else:
                self._ducking_multipliers[key] = clamped
            if not self.is_channel_mix_enabled(ch_id, canon_mix):
                return
            st = self.channel_states.get(ch_id, {}).get(canon_mix, {})
            vol_pct = st.get("volume", 80)
            is_muted = st.get("muted", False)
            self._submix_volume_queue[key] = (vol_pct, is_muted)
            self._volume_event.set()

    def clear_ducking_multipliers(self):
        """Releases all active ducking attenuation multipliers back to unity (1.0) cleanly."""
        with self._lock:
            keys = list(self._ducking_multipliers.keys())
            self._ducking_multipliers.clear()
            for ch_id, canon_mix in keys:
                if self.is_channel_mix_enabled(ch_id, canon_mix):
                    st = self.channel_states.get(ch_id, {}).get(canon_mix, {})
                    self._submix_volume_queue[(ch_id, canon_mix)] = (st.get("volume", 80), st.get("muted", False))
            if keys:
                self._volume_event.set()

    def apply_profile_state(self, mixer_data: dict):
        """Atomically applies a Named Profile mixer snapshot without blanket process kills."""
        import copy as _copy
        if not isinstance(mixer_data, dict):
            return

        obsolete_keys = []
        with self._lock:
            if "channels" in mixer_data:
                self.channels = _copy.deepcopy(mixer_data["channels"])
            if "mixes" in mixer_data:
                self.mixes = _copy.deepcopy(mixer_data["mixes"])
            if "assigned_apps" in mixer_data:
                self.assigned_apps = _copy.deepcopy(mixer_data["assigned_apps"])
            if "channel_states" in mixer_data:
                self.channel_states = _copy.deepcopy(mixer_data["channel_states"])
            if "channel_master_states" in mixer_data:
                self.channel_master_states = _copy.deepcopy(mixer_data["channel_master_states"])
            if "mix_states" in mixer_data:
                self.mix_states = _copy.deepcopy(mixer_data["mix_states"])

            self._init_default_states()
            self._ducking_multipliers.clear()
            self._mix_node_ids_cache.clear()

            # Compute active (ch_id, mix_id) pairs so only removed submix loopbacks are stopped granularly
            valid_ch_ids = {c.get("id") for c in self.channels if c.get("id")}
            valid_mix_ids = {m.get("id") for m in self.mixes if m.get("id")}
            for pair in list(self._submix_procs.keys()):
                ch_id, m_id = pair
                if ch_id not in valid_ch_ids or m_id not in valid_mix_ids or not self.is_channel_mix_enabled(ch_id, m_id):
                    obsolete_keys.append(pair)

        for ch_id, m_id in obsolete_keys:
            try:
                self._stop_submix_loopback(ch_id, m_id)
            except Exception:
                pass

        # Re-sync virtual mix nodes, DSP FX chains, routing, and volumes in background if engine is running
        if self.running:
            def _sync_after_profile():
                try:
                    self._ensure_virtual_mix_nodes()
                    self.reload_channel_fx()
                    self._refresh_node_cache()
                    self._sync_channel_audio_routing()
                    self._notify_peak_monitor_refresh()
                    with self._lock:
                        for ch in self.channels:
                            ch_id = ch["id"]
                            for mx_id, st in self.channel_states.get(ch_id, {}).items():
                                if self.is_channel_mix_enabled(ch_id, mx_id):
                                    self._submix_volume_queue[(ch_id, mx_id)] = (st.get("volume", 80), st.get("muted", False))
                        for mx in self.mixes:
                            mx_id = mx["id"]
                            st = self.mix_states.get(mx_id, {})
                            self._mix_volume_queue[mx_id] = (st.get("volume", 100), st.get("muted", False))
                        self._volume_event.set()
                except Exception as e:
                    log.warning(f"[WaveController.PipeWire] Profile sync error: {e}")

            threading.Thread(target=_sync_after_profile, daemon=True, name="WaveController-ProfileSync").start()

        self.dispatch_external_change("profile", None, None)

    def _apply_submix_gain(self, ch_id: str, m_id: str, vol_pct: int, is_muted: bool):
        """Applies independent sub-mix attenuation to dedicated PipeWire loopback stream node using broadcast fader curve."""
        canon_mix = self._match_mix_id(m_id)
        key = (ch_id, canon_mix)
        node_name = f"WaveController_submix_{ch_id}_{canon_mix}"
        gain = self._pct_to_pipewire_gain(vol_pct)
        if not self.is_channel_linked(ch_id) and not self.is_channel_sink_exposed(ch_id):
            ch_obj = next((c for c in self.channels if c.get("id") == ch_id), None)
            if ch_obj and ch_obj.get("type") in ("app", "sink"):
                master_vol = self.get_channel_master_volume(ch_id)
                master_mute = self.get_channel_master_mute(ch_id)
                gain = gain * self._pct_to_pipewire_gain(master_vol)
                is_muted = is_muted or master_mute
        duck_scale = self._ducking_multipliers.get(key, 1.0)
        if duck_scale < 0.999:
            gain = gain * duck_scale
        
        node_ids = self._submix_node_ids.get(key, [])
        if not node_ids:
            try:
                data = safe_pw_dump()
                found = []
                for obj in data:
                    if obj.get("type") == "PipeWire:Interface:Node":
                        props = obj.get("info", {}).get("props", {})
                        n_name = props.get("node.name", "").lower()
                        if node_name.lower() in n_name:
                            # Target strictly the playback output stream to avoid double attenuation with capture input
                            if n_name.startswith("output.") or props.get("media.class") == "Stream/Output/Audio":
                                found.append(str(obj["id"]))
                            elif n_name.startswith("input.") or props.get("media.class") == "Stream/Input/Audio":
                                try:
                                    self._dispatch_node_volume(str(obj["id"]), 1.00, False)
                                except Exception:
                                    pass
                if not found:
                    for obj in data:
                        if obj.get("type") == "PipeWire:Interface:Node":
                            props = obj.get("info", {}).get("props", {})
                            n_name = props.get("node.name", "").lower()
                            if node_name.lower() in n_name:
                                found.append(str(obj["id"]))
                                break
                if found:
                    self._submix_node_ids[key] = found
                    node_ids = found
            except Exception:
                pass

        for n_id in node_ids:
            self._dispatch_node_volume(n_id, gain, is_muted)

    def _ensure_submix_loopback(self, ch_id: str, m_id: str, vol_pct: int, is_muted: bool):
        """Provisions an isolated, ultra-low latency sub-mix loopback stream with independent hardware DSP gain."""
        canon_mix = self._match_mix_id(m_id)
        key = (ch_id, canon_mix)
        node_name = f"WaveController_submix_{ch_id}_{canon_mix}"
        spawned_new = False
        with self._lock:
            proc = self._submix_procs.get(key)
            if proc is None or proc.poll() is not None:
                old_ids = self._submix_node_ids.pop(key, [])
                for oid in old_ids:
                    self._last_dispatched_node_vol.pop(str(oid), None)
                is_source = (ch_id in ("mic", "elgato_wave_xlr")) or any(c.get("id") == ch_id and c.get("type") == "source" for c in self.channels)
                target_lat = "1" if is_source else "5"
                cmd = [
                    "pw-loopback",
                    "--capture-props={ node.autoconnect=false application.id=org.PulseAudio.pavucontrol media.role=volume-control }",
                    "--playback-props={ node.autoconnect=false }",
                    "-n", node_name,
                    f"--latency={target_lat}"
                ]
                try:
                    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._submix_procs[key] = p
                    spawned_new = True
                except Exception:
                    pass
        if spawned_new:
            time.sleep(0.01)
            invalidate_pw_dump_cache()
        self._apply_submix_gain(ch_id, canon_mix, vol_pct, is_muted)

    def _stop_submix_loopback(self, ch_id: str, m_id: str):
        """Tears down the sub-mix loopback stream process cleanly."""
        canon_mix = self._match_mix_id(m_id)
        key = (ch_id, canon_mix)
        with self._lock:
            old_ids = self._submix_node_ids.pop(key, [])
            for oid in old_ids:
                self._last_dispatched_node_vol.pop(str(oid), None)
            proc = self._submix_procs.pop(key, None)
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

    def set_channel_volume(self, channel_id: str, mix_id: str, volume: int):
        """Sets the sub-mix send level into a specific virtual mix bus."""
        canon_mix = self._match_mix_id(mix_id)
        vol = max(0, min(100, volume))
        is_linked = self.is_channel_linked(channel_id)

        with self._lock:
            if channel_id in self.channel_states:
                if is_linked:
                    for m_id in self.channel_states[channel_id]:
                        self.channel_states[channel_id][m_id]["volume"] = vol
                    if channel_id in self.channel_master_states:
                        self.channel_master_states[channel_id]["volume"] = vol
                else:
                    if canon_mix in self.channel_states[channel_id]:
                        self.channel_states[channel_id][canon_mix]["volume"] = vol
                    else:
                        # Fallback for dynamically created mix state
                        self.channel_states[channel_id][canon_mix] = {
                            "volume": vol,
                            "muted": False,
                            "linked": False,
                            "enabled": True
                        }
                self._save_state_to_config(immediate=False)

        if is_linked:
            self.set_channel_master_volume(channel_id, vol)
        else:
            is_muted = self.channel_states.get(channel_id, {}).get(canon_mix, {}).get("muted", False)
            with self._lock:
                self._submix_volume_queue[(channel_id, canon_mix)] = (vol, is_muted)
                self._volume_event.set()

    def set_channel_mute(self, channel_id: str, mix_id: str, muted: bool):
        """Mutes or unmutes a channel within a specific virtual mix bus (independent per-mix mute)."""
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            if channel_id in self.channel_states and canon_mix in self.channel_states[channel_id]:
                self.channel_states[channel_id][canon_mix]["muted"] = muted
            vol = self.get_channel_volume(channel_id, canon_mix)
            self._submix_volume_queue[(channel_id, canon_mix)] = (vol, muted)
            self._volume_event.set()
            self._save_state_to_config(immediate=False)

    def toggle_channel_mute(self, channel_id: str, mix_id: str) -> bool:
        """Toggles mute state within a specific virtual mix bus."""
        canon_mix = self._match_mix_id(mix_id)
        curr = self.channel_states.get(channel_id, {}).get(canon_mix, {}).get("muted", False)
        new_mute = not curr
        self.set_channel_mute(channel_id, canon_mix, new_mute)
        return new_mute

    def _volume_worker_loop(self):
        """Persistent worker thread dispatching coalesced volume updates with single in-flight zero drag latency."""
        while self.running:
            self._volume_event.wait(timeout=0.5)
            self._volume_event.clear()

            if time.monotonic() - self._last_cache_time > 5.0:
                self._refresh_node_cache()

            with self._lock:
                pending_master = dict(self._volume_queue)
                self._volume_queue.clear()
                pending_submix = dict(self._submix_volume_queue)
                self._submix_volume_queue.clear()
                pending_mix = dict(self._mix_volume_queue)
                self._mix_volume_queue.clear()

            # 1. Process Master Channel Volume Dispatches
            for channel_id, (volume_pct, is_muted) in pending_master.items():
                gain = self._pct_to_pipewire_gain(volume_pct)

                ch_obj = None
                with self._lock:
                    ch_obj = next((c for c in self.channels if c["id"] == channel_id), None)
                ch_name = ch_obj.get("name", "") if ch_obj else ""

                is_mic_channel = (
                    channel_id in ("mic", "elgato_wave_xlr") or
                    channel_id.startswith("elgato_wave") or
                    "wave_xlr" in channel_id.lower() or
                    (ch_obj and ch_obj.get("type") in ("source", "hardware")) or
                    any(k in channel_id.lower() for k in ("mic", "fefine", "microphone"))
                )

                if is_mic_channel:
                    from wavecontroller.engine.graph.stream_resolver import (
                        device_target_matches,
                        is_external_input_port,
                        is_physical_input_port,
                        normalize_device_target,
                    )
                    from .elgato_wave import is_elgato_audio_hint
                    linear_frac = max(0.0, min(1.0, float(volume_pct) / 100.0))
                    if not hasattr(self, "_last_mic_dispatch_by_channel"):
                        self._last_mic_dispatch_by_channel = {}
                    last_v, last_m = self._last_mic_dispatch_by_channel.get(channel_id, (-1.0, None))
                    if abs(last_v - linear_frac) > 0.001 or last_m != is_muted:
                        self._last_mic_dispatch_by_channel[channel_id] = (linear_frac, is_muted)
                        target_source_id = "@DEFAULT_AUDIO_SOURCE@"
                        target_source_name = ""
                        assigned_for_ch = self.get_assigned_apps(channel_id)
                        def_in = getattr(self, "default_input_device", "") if not assigned_for_ch else ""
                        clean_def = normalize_device_target(def_in)
                        ch_tokens = self._get_match_tokens(channel_id)
                        if ch_obj:
                            ch_tokens.update(self._get_match_tokens(ch_obj.get("name", "")))
                        for a in assigned_for_ch:
                            ch_tokens.update(self._get_match_tokens(a))

                        try:
                            data = safe_pw_dump()
                            for obj in data:
                                if obj.get("type") == "PipeWire:Interface:Node":
                                    props = obj.get("info", {}).get("props", {})
                                    m_class = props.get("media.class", "")
                                    n_name = props.get("node.name", "")
                                    n_name_low = n_name.lower()
                                    d_name = props.get("node.description", "").lower()
                                    is_phys_src = m_class == "Audio/Source" and (is_physical_input_port(n_name) or props.get("device.api") in ("alsa", "bluez5"))
                                    is_ext_virt_src = m_class in ("Audio/Source", "Audio/Source/Virtual") and is_external_input_port(n_name)
                                    if is_phys_src or is_ext_virt_src:
                                        if assigned_for_ch and any(device_target_matches(a, n_name) or device_target_matches(a, d_name) for a in assigned_for_ch):
                                            target_source_id = str(obj["id"])
                                            target_source_name = n_name
                                            break
                                        if clean_def and device_target_matches(clean_def, n_name):
                                            target_source_id = str(obj["id"])
                                            target_source_name = n_name
                                            break
                                        if any(t in n_name_low or t in d_name for t in ch_tokens if t not in ("mic", "microphone", "input", "source")):
                                            target_source_id = str(obj["id"])
                                            target_source_name = n_name
                                            break
                        except Exception:
                            pass
                        ch_is_elgato = (
                            is_elgato_audio_hint(target_source_name)
                            or any(is_elgato_audio_hint(a) for a in assigned_for_ch)
                            or (not assigned_for_ch and hasattr(self, "hardware_mgr") and getattr(self.hardware_mgr, "is_elgato", False))
                        )
                        dispatch_vol = 1.00 if ch_is_elgato else linear_frac
                        self._dispatch_node_volume(target_source_id, dispatch_vol, is_muted)
                    continue

                assigned_app_names = self.get_assigned_apps(channel_id)

                # Virtual playback sinks (WaveController_Channel_<ch>):
                # - When linked: virtual ingestion sink remains at unity (1.00) while submix loopback faders scale in lockstep.
                # - When unlinked: apply master channel volume directly to the virtual ingestion sink as pre-fader channel attenuation.
                is_virtual_sink = self.is_channel_sink_exposed(channel_id)
                target_node_ids = set()
                ch_sink_name = f"wavecontroller_channel_{channel_id}".lower()

                if is_virtual_sink:
                    sink_node_ids = set()
                    with self._lock:
                        if ch_sink_name in self._node_cache:
                            sink_node_ids.update(self._node_cache[ch_sink_name])

                    if not sink_node_ids:
                        self._refresh_node_cache()
                        with self._lock:
                            if ch_sink_name in self._node_cache:
                                sink_node_ids.update(self._node_cache[ch_sink_name])

                    sink_gain = 1.00 if self.is_channel_linked(channel_id) else gain
                    for s_id in sink_node_ids:
                        self._dispatch_node_volume(str(s_id), sink_gain, is_muted)
                    continue
                elif ch_obj and ch_obj.get("type") in ("app", "sink"):
                    # Non-exposed application channels route directly to submix loopbacks;
                    # submix loopbacks handle both linked and unlinked master volume scaling.
                    continue

                # Priority 1: Direct volume dispatch to the channel's dedicated virtual sink adapter
                with self._lock:
                    if ch_sink_name in self._node_cache:
                        target_node_ids.update(self._node_cache[ch_sink_name])

                if not target_node_ids:
                    self._refresh_node_cache()
                    with self._lock:
                        if ch_sink_name in self._node_cache:
                            target_node_ids.update(self._node_cache[ch_sink_name])

                # Priority 2: For hardware input capture sources (e.g. Fifine Mic, Mobo Mic) that don't use virtual playback sinks
                if not target_node_ids:
                    ch_type = ch_obj.get("type", "source") if ch_obj else "source"
                    is_source = (ch_type == "source") or (ch_type not in ("app", "sink", "group", "virtual") and any(k in channel_id.lower() for k in ("mic", "fefine", "fifine", "microphone", "input", "capture", "mobo")))
                    if is_source:
                        hw_search = set([channel_id.lower()])
                        if "fefine" in hw_search:
                            hw_search.add("fifine")
                        if "mobo" in hw_search or "motherboard" in hw_search:
                            hw_search.update(["starship", "matisse", "pci-0000_14_00.4"])
                        with self._lock:
                            for sk in hw_search:
                                for cached_name, node_ids in self._node_cache.items():
                                    if "elgato" in cached_name or "wave_xlr" in cached_name:
                                        continue
                                    if sk in cached_name:
                                        target_node_ids.update(node_ids)

                for node_id in target_node_ids:
                    self._dispatch_node_volume(str(node_id), gain, is_muted)

            # 2. Process Independent Sub-Mix Gain Dispatches
            for (ch_id, m_id), (volume_pct, is_muted) in pending_submix.items():
                self._apply_submix_gain(ch_id, m_id, volume_pct, is_muted)

            # 3. Process Mix Master Bus Output Volume Dispatches
            for mix_id, (volume_pct, is_muted) in pending_mix.items():
                mix_gain = self._pct_to_pipewire_gain(volume_pct)
                node_ids = self._get_mix_node_ids(mix_id)
                effective_mute = True if getattr(self, "_resume_mute_shield", False) else is_muted
                for n_id in node_ids:
                    self._dispatch_node_volume(str(n_id), mix_gain, effective_mute)

    def is_channel_mix_compatible(self, channel_id: str, mix_id: str) -> bool:
        """Returns True since any audio channel can be routed to any mix bus."""
        return True

    def is_channel_mix_enabled(self, channel_id: str, mix_id: str) -> bool:
        """Returns True if the channel is actively routed into this mix."""
        if not self.is_channel_mix_compatible(channel_id, mix_id):
            return False
        with self._lock:
            st = self.channel_states.get(channel_id, {}).get(mix_id, {})
            return st.get("enabled", False)

    def set_channel_mix_enabled(self, channel_id: str, mix_id: str, enabled: bool):
        """Enables or disables routing of a channel into a specific mix bus."""
        if enabled and not self.is_channel_mix_compatible(channel_id, mix_id):
            return
        with self._lock:
            if channel_id not in self.channel_states:
                self.channel_states[channel_id] = {}
            if mix_id not in self.channel_states[channel_id]:
                master_vol = self.get_channel_master_volume(channel_id)
                self.channel_states[channel_id][mix_id] = {
                    "volume": master_vol,
                    "muted": False,
                    "linked": True,
                    "enabled": enabled
                }
            else:
                self.channel_states[channel_id][mix_id]["enabled"] = enabled
            
            if enabled:
                st = self.channel_states[channel_id][mix_id]
                self._submix_volume_queue[(channel_id, mix_id)] = (st.get("volume", 80), st.get("muted", False))
                self._volume_event.set()

            self._save_state_to_config(immediate=True)
        threading.Thread(
            target=self._sync_channel_audio_routing,
            kwargs={"channel_id": channel_id},
            daemon=True,
        ).start()

    @staticmethod
    def _detect_port_indexing(port_names: list) -> tuple:
        """Detects 0-based numeric (`_0`) and 0-based AUX (`aux0` / `_aux0`) port conventions."""
        zero_indexed = any(p.endswith("_0") for p in port_names)
        aux_zero_indexed = any(bool(re.search(r'(?:^|_)aux0$', p)) for p in port_names)
        return zero_indexed, aux_zero_indexed

    @staticmethod
    def _classify_stereo_port(
        port_name: str,
        zero_indexed: bool = False,
        aux_zero_indexed: bool = True,
        single_port: bool = False,
    ) -> tuple:
        """Classifies a lowercase PipeWire port suffix into `(is_fl, is_fr, is_pure_mono)`.

        Supports standard stereo (`_fl`/`_fr`), 0/1-indexed numeric (`_0`/`_1`/`_2`),
        short L/R (`_l`/`_r`), mono (`_mono`), and multi-input Pro Audio interfaces
        exposing `capture_AUX0`/`capture_AUX1` (or `aux0`/`aux1`, `aux1`/`aux2`).
        """
        is_aux0 = bool(re.search(r'(?:^|_)aux0$', port_name))
        is_aux1 = bool(re.search(r'(?:^|_)aux1$', port_name))
        is_aux2 = bool(re.search(r'(?:^|_)aux2$', port_name))

        is_fl = (
            "_fl" in port_name
            or port_name.endswith("_0")
            or (port_name.endswith("_1") and not zero_indexed)
            or is_aux0
            or (is_aux1 and not aux_zero_indexed)
            or "_mono" in port_name
            or port_name.endswith("_l")
            or port_name in ("playback_l", "capture_l", "input_l", "output_l")
        )
        is_fr = (
            "_fr" in port_name
            or port_name.endswith("_2")
            or (port_name.endswith("_1") and zero_indexed)
            or (is_aux1 and aux_zero_indexed)
            or (is_aux2 and not aux_zero_indexed)
            or port_name.endswith("_r")
            or port_name in ("playback_r", "capture_r", "input_r", "output_r")
        )
        is_pure_mono = (
            single_port
            or ("_mono" in port_name)
            or (port_name in ("capture_mono", "playback_mono", "input_mono", "output_mono"))
        )
        return is_fl, is_fr, is_pure_mono

    @staticmethod
    def _filter_ucm_capture_ports(matched_ports: list, port_meta: dict = None, explicit_tokens: set = None) -> list:
        """
        Prevents hardware loopback & raw multi-channel parent duplication when matching
        capture ports on ALSA UCM split-PCM interfaces (such as Focusrite Scarlett 4th Gen,
        which splits one USB card into HiFi__Mic1__source, HiFi__Mic2__source, HiFi__Line2__source
        [hardware loopback], and a raw parent node).

        Single-node microphones (Elgato Wave XLR/3, Fifine, pro-audio cards, etc.) pass through untouched.
        """
        if not matched_ports:
            return []

        meta_map = port_meta or {}
        tokens = {str(t).strip().lower() for t in (explicit_tokens or set()) if t}
        wants_loopback = any(
            t in ("loopback", "line2", "hifi__line2__source", "snd_aloop") or "loopback" in t
            for t in tokens
        )
        wants_instrument = any(
            t in ("instrument", "mic1", "hifi__mic1__source", "line1") or "instrument" in t
            for t in tokens
        )

        def _inspect(p: str):
            p_str = str(p).strip()
            pid = p_str.split()[0] if p_str and p_str.split()[0].isdigit() else None
            p_clean = re.sub(r'^\s*\d+\s+', '', p_str).strip()
            node = p_clean.rsplit(':', 1)[0]
            node_low = node.lower()
            meta = (meta_map.get(pid) if pid else None) or meta_map.get(p_clean) or meta_map.get(p_clean.lower()) or {}
            desc = " ".join(
                str(meta.get(k, "") or "")
                for k in ("desc", "node_description", "description", "nick", "app_name")
            ).lower()
            stem = ""
            if node_low.startswith("alsa_input."):
                stem = node_low[len("alsa_input."):].split(".", 1)[0].strip()
            is_loopback = (
                "loopback" in node_low
                or "loopback" in desc
                or "snd_aloop" in node_low
                or (".hifi__line" in node_low and "__source" in node_low and "mic" not in desc)
            )
            return node, node_low, desc, stem, is_loopback

        inspected = [(p, *_inspect(p)) for p in matched_ports]

        # Drop standalone kernel snd_aloop / explicit Loopback devices unless explicitly requested
        if not wants_loopback:
            non_aloop = [item for item in inspected if "snd_aloop" not in item[2] and not (item[4] == "" and item[5])]
            if non_aloop:
                inspected = non_aloop

        # Group by ALSA card stem so multi-node UCM cards are disambiguated per card
        by_stem = {}
        passthrough = []
        for item in inspected:
            stem = item[4]
            if stem:
                by_stem.setdefault(stem, []).append(item)
            else:
                passthrough.append(item[0])

        result = list(passthrough)
        for stem, items in by_stem.items():
            distinct_nodes = {it[1] for it in items}
            if len(distinct_nodes) <= 1:
                result.extend(it[0] for it in items)
                continue

            # 1. Exclude hardware loopback split nodes (e.g. HiFi__Line2__source) when real capture nodes exist
            if not wants_loopback:
                non_lb = [it for it in items if not it[5]]
                if non_lb:
                    items = non_lb

            # 2. Exclude raw multi-channel parent node when UCM HiFi__Mic*__source split nodes exist
            ucm_mics = [it for it in items if ".hifi__mic" in it[2]]
            if ucm_mics:
                items = ucm_mics

                # 3. If both Instrument (Mic1) and Microphone (Mic2) UCM nodes exist on this card,
                #    prefer the actual Microphone node unless Instrument was explicitly requested.
                if not wants_instrument:
                    explicit_mics = [it for it in items if "microphone" in it[3] and "instrument" not in it[3]]
                    if explicit_mics:
                        items = explicit_mics
                    else:
                        non_inst = [it for it in items if "instrument" not in it[3]]
                        if non_inst:
                            items = non_inst

            result.extend(it[0] for it in items)

        return result

    def _link_stereo_ports(self, src_ports: list, dst_ports: list, unlink: bool = False, links_map: dict = None):
        """Helper to establish or destroy stereo/mono PipeWire link connections accurately using port names or integer IDs."""
        if not src_ports or not dst_ports:
            return
        src_port_names = [s.split(":")[-1].lower() if ":" in s else s.lower() for s in src_ports]
        dst_port_names = [d.split(":")[-1].lower() if ":" in d else d.lower() for d in dst_ports]
        src_zero_indexed, src_aux_zero_indexed = self._detect_port_indexing(src_port_names)
        dst_zero_indexed, dst_aux_zero_indexed = self._detect_port_indexing(dst_port_names)

        for src_p in src_ports:
            port_name = src_p.split(":")[-1].lower() if ":" in src_p else src_p.lower()
            is_fl, is_fr, is_pure_mono = self._classify_stereo_port(
                port_name,
                zero_indexed=src_zero_indexed,
                aux_zero_indexed=src_aux_zero_indexed,
                single_port=(len(src_ports) == 1),
            )

            src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
            src_clean = re.sub(r'^\d+\s+', '', src_p).strip()
            for dst_p in dst_ports:
                dst_port_name = dst_p.split(":")[-1].lower() if ":" in dst_p else dst_p.lower()
                dst_fl, dst_fr, _ = self._classify_stereo_port(
                    dst_port_name,
                    zero_indexed=dst_zero_indexed,
                    aux_zero_indexed=dst_aux_zero_indexed,
                    single_port=(len(dst_ports) == 1),
                )

                match = False
                if is_pure_mono:
                    match = True
                elif is_fl and dst_fl:
                    match = True
                elif is_fr and dst_fr:
                    match = True


                if match:
                    dst_target = dst_p.split()[0] if dst_p and dst_p.split()[0].isdigit() else dst_p
                    dst_clean = re.sub(r'^\d+\s+', '', dst_p).strip()
                    if links_map is not None:
                        if src_target.isdigit():
                            existing_dests = links_map.get(src_p, set()) | links_map.get(src_target, set())
                        else:
                            existing_dests = (
                                links_map.get(src_p, set())
                                | links_map.get(src_target, set())
                                | links_map.get(src_clean, set())
                            )
                        if dst_target.isdigit():
                            already_linked = dst_p in existing_dests or dst_target in existing_dests
                        else:
                            already_linked = (
                                dst_p in existing_dests
                                or dst_target in existing_dests
                                or dst_clean in existing_dests
                            )
                        if not unlink and already_linked:
                            continue
                        if unlink and not already_linked:
                            continue
                    if unlink:
                        if "submix_" in port_name and ("_sink:playback_" in dst_port_name or "_source:input_" in dst_port_name):
                            log.warning(f"[WaveController.PipeWire] _link_stereo_ports UNLINKING submix output -> mix input: {src_p} -x-> {dst_p}")
                        pw_unlink_ports(src_target, dst_target)
                    else:
                        pw_link_ports(src_target, dst_target)
                    self.invalidate_pw_links_cache()

    @staticmethod
    def _get_playback_channel_output_ports(exposed: bool, app_ports: list, sink_monitor_ports: list) -> list:
        """Selects the pre-fader audio source for a playback channel."""
        return sink_monitor_ports if exposed else app_ports

    def _sync_channel_audio_routing(self, channel_id: str = None, mix_id: str = None,
                                     out_ports: list = None, in_ports: list = None,
                                     links_map: dict = None, port_meta: dict = None,
                                     notify_peak_monitor: bool = True):
        """
        Synchronizes real PipeWire port attachments (pw-link) for all channels and mixes.
        When a channel is enabled for a mix, creates real-time patch links visible in qpwgraph.
        When unrouted/disabled, destroys the links in real-time.

        Callers that already fetched a fresh port/link snapshot this tick (e.g. the real-time
        stream watcher's reconcile pass) may pass it through via out_ports/in_ports/links_map/
        port_meta to skip redundant subprocess round-trips and shave reaction latency.
        """
        if out_ports is None:
            out_ports = pw_list_ports("out", with_ids=True)

        if in_ports is None:
            in_ports = pw_list_ports("in", with_ids=True)

        with self._lock:
            channels_copy = list(self.channels)
            mixes_copy = list(self.mixes)

        channels_to_sync = [c for c in channels_copy if channel_id is None or c["id"] == channel_id]
        mixes_to_sync = [m for m in mixes_copy if mix_id is None or m["id"] == mix_id]
        if links_map is None:
            links_map = self._get_pw_links_map()
        if port_meta is None:
            port_meta = self._get_active_port_metadata_map()

        # Precompute the live (output-port-id, input-port-id) pairs ONCE for this whole sync
        # pass, instead of re-querying pw-dump per channel x mix (was up to N x M redundant
        # subprocess calls) in the Stage-2 verification/retry step below.
        active_port_pairs = set()
        try:
            live_links_data = safe_pw_dump()
            for _obj in live_links_data:
                if _obj.get("type") == "PipeWire:Interface:Link":
                    _info = _obj.get("info", {})
                    if _info.get("state") in ("active", "paused", "allocating", "init"):
                        active_port_pairs.add((_info.get("output-port-id"), _info.get("input-port-id")))
        except Exception:
            pass

        # Build exclusive single-owner playback port ownership map to prevent audio bleed
        port_owner_map = self._build_playback_port_owner_map(out_ports, channels_copy, port_meta)

        # Build reverse incoming-links lookup ONCE per sync pass (O(all_links) instead of O(ch x mix x ports x links))
        incoming_by_dest = {}
        for _src_p, _dests in links_map.items():
            for _d in _dests:
                incoming_by_dest.setdefault(_d, []).append(_src_p)

        for ch in channels_to_sync:
            ch_id = ch["id"]
            ch_type = ch.get("type", "sink")
            is_source_channel = (ch_type == "source") or (ch_type not in ("app", "sink", "group", "virtual") and any(k in ch_id.lower() for k in ("mic", "fefine", "fifine", "microphone", "elgato_wave_xlr", "input", "capture")))
            
            # Find output ports for this channel
            ch_out_ports = []
            app_out_ports = []
            if is_source_channel:
                ch_name = str(ch.get("name", ""))
                assigned_devs = self.get_assigned_apps(ch_id)

                # Build matching tokens strictly from the channel's display name and its
                # explicitly assigned device(s) - NEVER from the raw channel_id. get_match_tokens()
                # always seeds the whole input string as a token (e.g. "mic"), and "mic" is a
                # substring of "microphone", so tokenizing generic ids like "mic" would fuzzy-match
                # ANY other connected device whose description contains that word (e.g. a second,
                # unrelated USB microphone), silently pulling its audio into this channel's submix.
                input_tokens = self._get_match_tokens(ch_name)
                for dev in assigned_devs:
                    input_tokens.update(self._get_match_tokens(dev))

                # Only fall back to hardware_mgr input devices when this channel has NO explicit
                # assigned device(s). Merging every tracked secondary input device (e.g. Bluetooth
                # headset mic, Fifine USB mic, webcam) into an already-assigned primary mic channel
                # causes cross-mic leakage and triggers WirePlumber Bluetooth HFP mono switching.
                if not assigned_devs:
                    def_in_key = str(getattr(self, "default_input_device", "") or "").strip()
                    if def_in_key:
                        input_tokens.update(self._get_match_tokens(def_in_key))
                    if self.hardware_mgr and getattr(self.hardware_mgr, "device_name", None):
                        input_tokens.update(self._get_match_tokens(self.hardware_mgr.device_name))
                    if not input_tokens and self.hardware_mgr and getattr(self.hardware_mgr, "input_devices", None):
                        for in_dev in self.hardware_mgr.input_devices:
                            dev_name = in_dev.get("name") or in_dev.get("description")
                            if dev_name:
                                input_tokens.update(self._get_match_tokens(dev_name))

                from wavecontroller.engine.graph.stream_resolver import device_target_matches, is_external_input_port
                matched_ports = []
                for p in out_ports:
                    p_clean = re.sub(r'^\s*\d+\s+', '', p).strip()
                    if not is_external_input_port(p_clean):
                        continue
                    if ":capture_" in p_clean:
                        if assigned_devs and any(device_target_matches(dev, p_clean) for dev in assigned_devs):
                            matched_ports.append(p)
                        elif self._port_matches_tokens(p, input_tokens, port_meta):
                            matched_ports.append(p)

                # Direct hardware fallback: if primary mic channel still has no matched ports,
                # bind directly to active physical Elgato/Wave capture ports
                if not matched_ports and ch_id in ("mic", "elgato_wave_xlr", "microphone"):
                    for p in out_ports:
                        p_clean = re.sub(r'^\s*\d+\s+', '', p).strip()
                        if p_clean.startswith(("output.WaveController_", "WaveController_", "v4l2_", "libcamera_")) or ":monitor_" in p_clean:
                            continue
                        if ":capture_" in p_clean:
                            from .elgato_wave import is_elgato_audio_hint
                            if is_elgato_audio_hint(p_clean):
                                matched_ports.append(p)

                ch_out_ports = self._filter_ucm_capture_ports(matched_ports, port_meta, input_tokens)
            else:
                # Direct Submix Ingestion: Find actual application output ports via exclusive ownership
                app_out_ports = [
                    p for p in out_ports
                    if (port_owner_map.get(re.sub(r'^\s*\d+\s+', '', p).strip()) == ch_id
                        or port_owner_map.get(p.strip().split()[0] if p.strip() and p.strip().split()[0].isdigit() else None) == ch_id
                        or port_owner_map.get(p) == ch_id)
                    and ":output_" in p
                ]

                sink_node = f"WaveController_Channel_{ch_id}"
                sink_play_ports = [p for p in in_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(f"{sink_node}:")]
                sink_mon_ports = [p for p in out_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(f"{sink_node}:")]

                # Exposed channels always ingest from their sink monitor. Virtual channels
                # receive system-default audio here even though they have no assigned apps.
                if ch.get("expose_sink", False):
                    if app_out_ports and sink_play_ports:
                        self._link_stereo_ports(app_out_ports, sink_play_ports, unlink=False, links_map=links_map)
                ch_out_ports = self._get_playback_channel_output_ports(
                    ch.get("expose_sink", False),
                    app_out_ports,
                    sink_mon_ports,
                )

            if not is_source_channel and app_out_ports:
                has_active_sink_mix = any(m.get("type") == "sink" or m.get("id") in ("personal", "personal_mix") for m in mixes_copy)
                if has_active_sink_mix:
                    # When WaveController sink mixes are active, ensure assigned apps don't directly play out to physical hardware sinks (bypass isolation)
                    for src_p in app_out_ports:
                        src_links = links_map.get(src_p, set())
                        src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
                        for linked_dest in list(src_links):
                            dest_clean = re.sub(r'^\d+\s+', '', linked_dest).strip()
                            dest_target = linked_dest.split()[0] if linked_dest and linked_dest.split()[0].isdigit() else linked_dest
                            if dest_clean.startswith(("alsa_output.", "bluez_output.")) and not dest_clean.startswith("bluez_output_internal.") and ":playback_" in dest_clean:
                                pw_unlink_ports(src_target, dest_target)
                            # Also sever direct links to mix sinks (prevent unattenuated bypass leaks)
                            elif (
                                dest_clean.startswith("WaveController_")
                                and not dest_clean.startswith("input.WaveController_submix_")
                                and not dest_clean.startswith("WaveController_fx_")
                                and not dest_clean.startswith(f"WaveController_Channel_{ch_id}:")
                            ):
                                pw_unlink_ports(src_target, dest_target)
                else:
                    # When NO sink mixes exist (all devices removed / clean slate), ensure assigned apps route directly to physical system default output
                    fallback_in = self._get_default_sink_playback_ports()
                    if fallback_in:
                        self._link_stereo_ports(app_out_ports, fallback_in, unlink=False)

            # Proactively sever ANY existing links from this channel to mixes where it is disabled
            for src_p in ch_out_ports:
                src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
                for linked_dest in list(links_map.get(src_p, set())):
                    dest_clean = re.sub(r'^\d+\s+', '', linked_dest).strip()
                    dest_target = linked_dest.split()[0] if linked_dest and linked_dest.split()[0].isdigit() else linked_dest
                    if dest_clean.startswith("WaveController_") and (":playback_" in dest_clean or ":input_" in dest_clean):
                        for m in self.mixes:
                            m_pref_sink = f"WaveController_{m['id']}_Sink:playback_"
                            m_pref_source = f"WaveController_{m['id']}_Source:input_"
                            if dest_clean.startswith(m_pref_sink) or dest_clean.startswith(m_pref_source):
                                if not self.is_channel_mix_enabled(ch_id, m["id"]):
                                    pw_unlink_ports(src_target, dest_target)

            # Pre-Fader FX Processing Pipeline (WaveController Real-Time DSP)
            effective_ch_out_ports = ch_out_ports
            fx_mgr = getattr(self, "fx_manager", fx_manager)
            fx_chain = fx_mgr.get_chain(ch_id)
            if is_source_channel and ch_out_ports and fx_mgr.is_fx_enabled(ch_id) and fx_mgr.has_active_effects(ch_id):
                if fx_mgr.ensure_fx_node(ch_id):
                    fx_in_prefix = fx_chain.input_prefix
                    fx_out_prefix = fx_chain.output_prefix
                    fx_in_ports = [p for p in in_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(fx_in_prefix)]
                    fx_out_ports = [p for p in out_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(fx_out_prefix)]
                    if not fx_in_ports or not fx_out_ports:
                        for _ in range(15):
                            time.sleep(0.02)
                            try:
                                out_ports = pw_list_ports("out", with_ids=True)
                                in_ports = pw_list_ports("in", with_ids=True)
                                fx_in_ports = [p for p in in_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(fx_in_prefix)]
                                fx_out_ports = [p for p in out_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(fx_out_prefix)]
                                if fx_in_ports and fx_out_ports:
                                    break
                            except Exception:
                                pass
                    if fx_in_ports and fx_out_ports:
                        # Route raw channel capture into pre-fader FX processing input
                        self._link_stereo_ports(ch_out_ports, fx_in_ports, unlink=False)
                        # Processed FX output becomes the source feeding all submix loopbacks
                        effective_ch_out_ports = fx_out_ports
            else:
                # If FX is not active for this channel, clean up any stale FX links
                fx_in_prefix = fx_chain.input_prefix
                fx_in_ports = [p for p in in_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(fx_in_prefix)]
                if fx_in_ports:
                    self._link_stereo_ports(ch_out_ports, fx_in_ports, unlink=True)
                if fx_chain.is_running:
                    fx_mgr.stop_fx_node(ch_id)

            for m in mixes_to_sync:
                m_id = m["id"]
                target_prefixes = [
                    f"WaveController_{m_id}_Sink:playback_",
                    f"WaveController_{m_id}_Source:playback_",
                    f"WaveController_{m_id}_Source:input_",
                ]
                target_in_ports = []
                for p in in_ports:
                    p_clean = re.sub(r'^\d+\s+', '', p).strip()
                    for pref in target_prefixes:
                        if p_clean.startswith(pref):
                            target_in_ports.append(p)

                is_enabled = self.is_channel_mix_enabled(ch_id, m_id)
                st = self.channel_states.get(ch_id, {}).get(m_id, {})
                vol_pct = st.get("volume", 80)
                is_muted = st.get("muted", False)

                # Use dedicated submix loopback faders with real-time attenuation for all active mixes
                # 1. Sever any direct unattenuated link between channel output and mix target
                self._link_stereo_ports(effective_ch_out_ports, target_in_ports, unlink=True, links_map=links_map)

                if is_enabled and not is_muted:
                    self._ensure_submix_loopback(ch_id, m_id, vol_pct, is_muted=False)
                    
                    loopback_in_prefix = f"input.WaveController_submix_{ch_id}_{m_id}:input_"
                    loopback_out_prefix = f"output.WaveController_submix_{ch_id}_{m_id}:output_"
                    
                    lb_in_ports = [p for p in in_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(loopback_in_prefix)]
                    lb_out_ports = [p for p in out_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(loopback_out_prefix)]

                    if not target_in_ports or not lb_in_ports or not lb_out_ports:
                        for _ in range(20):
                            time.sleep(0.01)
                            try:
                                out_ports = pw_list_ports("out", with_ids=True)
                                in_ports = pw_list_ports("in", with_ids=True)
                                lb_in_ports = [p for p in in_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(loopback_in_prefix)]
                                lb_out_ports = [p for p in out_ports if re.sub(r'^\d+\s+', '', p).strip().startswith(loopback_out_prefix)]
                                if lb_in_ports and lb_out_ports:
                                    target_in_ports = [p for p in in_ports if any(re.sub(r'^\d+\s+', '', p).strip().startswith(pref) for pref in target_prefixes)]
                                    break
                            except Exception:
                                pass
                        if lb_in_ports and lb_out_ports:
                            self._apply_submix_gain(ch_id, m_id, vol_pct, is_muted=False)

                    # Ingestion Audit: Sever any incoming links to lb_in_ports that are NOT in effective_ch_out_ports
                    clean_ch_ports = {re.sub(r'^\d+\s+', '', c).strip() for c in effective_ch_out_ports} | {c.split()[0] for c in effective_ch_out_ports if c} | set(effective_ch_out_ports)
                    for dest_p in lb_in_ports:
                        dest_target = dest_p.split()[0] if dest_p and dest_p.split()[0].isdigit() else dest_p
                        dest_clean = re.sub(r'^\d+\s+', '', dest_p).strip()
                        seen_srcs = set()
                        for key_d in (dest_p, dest_target, dest_clean):
                            for src_p in incoming_by_dest.get(key_d, ()):
                                if src_p in seen_srcs:
                                    continue
                                seen_srcs.add(src_p)
                                src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
                                src_clean = re.sub(r'^\d+\s+', '', src_p).strip()
                                src_in_ch = (src_p in clean_ch_ports or src_target in clean_ch_ports or src_clean in clean_ch_ports)
                                if not src_in_ch:
                                    pw_unlink_ports(src_target, dest_target)

                    # Link Stage 1: Effective Channel Output (processed FX or raw) -> Loopback Input
                    if effective_ch_out_ports:
                        self._link_stereo_ports(effective_ch_out_ports, lb_in_ports, unlink=False, links_map=links_map)
                    else:
                        self._link_stereo_ports(effective_ch_out_ports, lb_in_ports, unlink=True, links_map=links_map)

                    # Link Stage 1 — Verification & Retry: ensure every effective_ch_out_port is linked to lb_in_ports
                    if effective_ch_out_ports and lb_in_ports:
                        try:
                            ch_port_names = [p.split(":")[-1].lower() if ":" in p else p.lower() for p in effective_ch_out_ports]
                            ch_zero_indexed, ch_aux_zero_indexed = self._detect_port_indexing(ch_port_names)
                            for ch_p in effective_ch_out_ports:
                                ch_id_str = ch_p.split()[0] if ch_p.split()[0].isdigit() else None
                                if not ch_id_str:
                                    continue
                                ch_p_id = int(ch_id_str)
                                ch_clean = re.sub(r'^\d+\s+', '', ch_p).strip()
                                ch_suf = ch_clean.split(":")[-1].lower()
                                is_ch_fl, is_ch_fr, is_ch_mono = self._classify_stereo_port(
                                    ch_suf,
                                    zero_indexed=ch_zero_indexed,
                                    aux_zero_indexed=ch_aux_zero_indexed,
                                    single_port=(len(effective_ch_out_ports) == 1),
                                )

                                for lbi_p in lb_in_ports:
                                    lbi_id_str = lbi_p.split()[0] if lbi_p.split()[0].isdigit() else None
                                    if not lbi_id_str:
                                        continue
                                    lbi_id = int(lbi_id_str)
                                    lbi_clean = re.sub(r'^\d+\s+', '', lbi_p).strip()
                                    lbi_suf = lbi_clean.split(":")[-1].lower()
                                    is_lbi_fl = "_fl" in lbi_suf
                                    is_lbi_fr = "_fr" in lbi_suf

                                    if not (is_ch_mono or (is_ch_fl and is_lbi_fl) or (is_ch_fr and is_lbi_fr)):
                                        continue

                                    ch_dests = links_map.get(ch_id_str, set()) | links_map.get(ch_p, set())
                                    already_linked_s1 = (
                                        (ch_p_id, lbi_id) in active_port_pairs
                                        or lbi_id_str in ch_dests
                                        or lbi_p in ch_dests
                                    )
                                    if not already_linked_s1:
                                        pw_link_ports(ch_id_str, lbi_id_str, timeout=3.0)
                        except Exception:
                            pass

                    # Link Stage 2: Loopback Output -> Mix Target Input
                    self._link_stereo_ports(lb_out_ports, target_in_ports, unlink=False, links_map=links_map)

                    # Link Stage 2 — Verification & Retry: pw-link sometimes silently drops FR links
                    # due to port ID ordering or graph state. Verify each lb_out port has a live
                    # link to the corresponding target_in port using the active_port_pairs snapshot
                    # and links_map, then re-issue pw-link by numeric ID only if truly missing.
                    try:
                        for lb_p in lb_out_ports:
                            lb_id_str = lb_p.split()[0] if lb_p.split()[0].isdigit() else None
                            if not lb_id_str:
                                continue
                            lb_id = int(lb_id_str)
                            lb_clean = re.sub(r'^\d+\s+', '', lb_p).strip()
                            suffix_low = lb_clean.split(":")[-1].lower()
                            is_lb_fr = "_fr" in suffix_low
                            is_lb_fl = "_fl" in suffix_low

                            for tgt_p in target_in_ports:
                                tgt_id_str = tgt_p.split()[0] if tgt_p.split()[0].isdigit() else None
                                if not tgt_id_str:
                                    continue
                                tgt_id = int(tgt_id_str)
                                tgt_clean = re.sub(r'^\d+\s+', '', tgt_p).strip()
                                tgt_suf_low = tgt_clean.split(":")[-1].lower()
                                is_tgt_fr = "_fr" in tgt_suf_low
                                is_tgt_fl = "_fl" in tgt_suf_low

                                if not ((is_lb_fl and is_tgt_fl) or (is_lb_fr and is_tgt_fr)):
                                    continue

                                lb_dests = links_map.get(lb_id_str, set()) | links_map.get(lb_clean, set()) | links_map.get(lb_p, set())
                                already_linked_s2 = (
                                    (lb_id, tgt_id) in active_port_pairs
                                    or tgt_id_str in lb_dests
                                    or tgt_clean in lb_dests
                                    or tgt_p in lb_dests
                                )
                                if not already_linked_s2:
                                    # Link is missing — re-issue by numeric ID
                                    pw_link_ports(lb_id_str, tgt_id_str, timeout=3.0)
                                    log.info(f"[WaveController.PipeWire] Submix link re-issued: port {lb_id} -> {tgt_id} ({lb_clean} -> {tgt_clean})")
                    except Exception:
                        pass
                else:
                    self._stop_submix_loopback(ch_id, m_id)
                    self._link_stereo_ports(ch_out_ports, target_in_ports, unlink=True, links_map=links_map)

        # Keep WirePlumber proactive route-guard metadata aligned (deduplicated; no-op when unchanged)
        self._publish_wireplumber_route_guard()

        # Synchronize physical output target devices for all Sink mixes
        self._sync_mix_physical_output_routing(mix_id, out_ports, in_ports, links_map=links_map)

        # Strict Channel-to-Mix Isolation: Ensure that applications actively assigned to a channel strip
        # do NOT bypass their channel's faders by linking directly to mix sinks.
        # Unassigned desktop applications (using the system default device) are allowed to feed Personal Mix.
        try:
            assigned_tokens = set()
            with self._lock:
                for apps in self.assigned_apps.values():
                    for a in apps:
                        assigned_tokens.update(self._get_match_tokens(a))

            fresh_links = self._get_pw_links_map()
            port_meta = self._get_active_port_metadata_map()
            for m in mixes_copy:
                m_id = m["id"]
                target_prefixes = (
                    f"WaveController_{m_id}_Sink:playback_",
                    f"WaveController_{m_id}_Source:playback_",
                    f"WaveController_{m_id}_Source:input_",
                )
                for src_p, dests in fresh_links.items():
                    if src_p.strip().isdigit():
                        continue
                    src_clean = re.sub(r'^\d+\s+', '', src_p).strip()
                    if not src_clean.startswith(("output.WaveController_submix_", "input.WaveController_submix_")):
                        # If the source belongs to an actively assigned channel or channel sink, sever the direct bypass link
                        is_assigned_src = (
                            src_clean.startswith("WaveController_Channel_") or
                            src_clean.startswith("output.WaveController_Channel_") or
                            (assigned_tokens and self._port_matches_tokens(src_p, assigned_tokens, port_meta))
                        )
                        if is_assigned_src:
                            src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_p
                            for dest_p in dests:
                                dest_clean = re.sub(r'^\d+\s+', '', dest_p).strip()
                                dest_target = dest_p.split()[0] if dest_p and dest_p.split()[0].isdigit() else dest_p
                                if any(dest_clean.startswith(pref) for pref in target_prefixes):
                                    pw_unlink_ports(src_target, dest_target)

            self._sync_unassigned_app_streams(out_ports=out_ports, in_ports=in_ports, links_map=fresh_links, port_meta=port_meta)
            if notify_peak_monitor:
                self._notify_peak_monitor_refresh()
        except Exception:
            pass

    def invalidate_pw_links_cache(self):
        """Forces immediate invalidation of cached pw-link map after graph links are modified."""
        lock = getattr(self, "_pw_links_lock", None)
        if lock:
            with lock:
                self._pw_links_cache_ts = 0.0

    def _get_pw_links_map(self, force_refresh: bool = False, max_age_s: float = 0.4) -> dict:
        """Returns a dict mapping source_port -> set(destination_ports) from PipeWire with both string names and numeric port IDs.
        Employs a thread-safe 0.4s TTL cache to eliminate redundant pw-link subprocess forks."""
        now = time.monotonic()
        if not force_refresh:
            lock = getattr(self, "_pw_links_lock", None)
            if lock:
                with lock:
                    if getattr(self, "_pw_links_cache", None) and (now - getattr(self, "_pw_links_cache_ts", 0.0)) < max_age_s:
                        return {k: set(v) for k, v in self._pw_links_cache.items()}

        try:
            links = pw_list_links_map()
            lock = getattr(self, "_pw_links_lock", None)
            if lock:
                with lock:
                    self._pw_links_cache = links
                    self._pw_links_cache_ts = time.monotonic()
            return links
        except Exception:
            return {}

    def _sync_mix_physical_output_routing(self, mix_id: str = None, out_ports: list = None, in_ports: list = None, links_map: dict = None):
        """
        Routes WaveController Sink mixes (e.g. Personal Mix, Guest Mix)
        to their designated physical output target devices via pw-link.
        Also unlinks any obsolete or unassigned physical connections.
        """
        if hasattr(self, "sink_manager") and self.sink_manager:
            with self._lock:
                mixes_copy = list(self.mixes)
            if links_map is None:
                links_map = self._get_pw_links_map()
            self.sink_manager.sync_physical_output_routing(
                mixes_copy,
                mix_id=mix_id,
                out_ports=out_ports,
                in_ports=in_ports,
                get_mix_mute_fn=self.get_mix_master_mute,
                links_map=links_map
            )

    def get_channel_state(self, channel_id: str, mix_id: str) -> dict:
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            st = self.channel_states.get(channel_id, {}).get(canon_mix, {})
            return {
                "volume": st.get("volume", 80),
                "muted": st.get("muted", False),
                "linked": st.get("linked", True),
                "enabled": st.get("enabled", True)
            }

    def get_channel_mute(self, channel_id: str, mix_id: str) -> bool:
        return self.get_channel_state(channel_id, mix_id).get("muted", False)

    def get_channel_volume(self, channel_id: str, mix_id: str) -> int:
        return self.get_channel_state(channel_id, mix_id).get("volume", 80)

    def add_channel(self, name: str, icon: str = None, ch_type: str = "sink", assigned_apps: list = None, sync_meter: bool = False, expose_sink: bool = False, category: str = None, steam_app_id: str = None, subtitle: str = None, color: str = "#3584e4") -> dict:
        with self._lock:
            clean_subtitle = str(subtitle or "").strip()
            id_seed = f"{name}_{clean_subtitle}" if clean_subtitle else name
            base_id = re.sub(r'[^a-z0-9_]+', '_', id_seed.lower()).strip('_') or f"ch_{len(self.channels)}"
            ch_id = base_id
            existing_ids = {c["id"] for c in self.channels}
            suffix_idx = 2
            while ch_id in existing_ids:
                ch_id = f"{base_id}_{suffix_idx}"
                suffix_idx += 1

            resolved_icon = icon or self.resolve_icon_for_app(name)
            s_aid = str(steam_app_id or "").strip() or resolve_steam_app_id(name)
            if not s_aid and str(resolved_icon).startswith("steam_icon_"):
                s_aid = str(resolved_icon).replace("steam_icon_", "").strip()

            is_game = bool(
                category == "game"
                or (
                    ch_type in ("app", "sink")
                    and is_game_app_or_channel(name=name, steam_app_id=s_aid, category=category or "", icon=resolved_icon)
                )
            )
            if is_game and resolved_icon in ("", None, "audio-x-generic-symbolic", "audio-card-symbolic", "applications-multimedia-symbolic"):
                resolved_icon = resolve_steam_game_icon(name, s_aid) or "input-gaming-symbolic"

            default_vol = 80
            new_ch = {
                "id": ch_id,
                "name": name,
                "type": ch_type,
                "icon": resolved_icon,
                "color": color,
                "default_vol": default_vol,
                "sync_meter": sync_meter,
                "expose_sink": bool(expose_sink)
            }
            if clean_subtitle:
                new_ch["subtitle"] = clean_subtitle
            if is_game:
                new_ch["category"] = "game"
                if s_aid:
                    new_ch["steam_app_id"] = s_aid
            self.channels.append(new_ch)
            self.channel_master_states[ch_id] = {
                "volume": default_vol,
                "muted": False
            }
            self.channel_states[ch_id] = {}
            self.assigned_apps[ch_id] = assigned_apps if assigned_apps is not None else ([name] if ch_type in ("sink", "app") else [])
            for mx in self.mixes:
                self.channel_states[ch_id][mx["id"]] = {
                    "volume": default_vol,
                    "muted": False,
                    "linked": True,
                    "enabled": False
                }

            self._save_state_to_config(immediate=True)
            self._volume_queue[ch_id] = (default_vol, False)
            self._volume_event.set()

        def _bg_provision():
            self._publish_wireplumber_route_guard()
            for app in (assigned_apps or []):
                self._bind_app_to_wireplumber_target(app, ch_id)
            self._ensure_virtual_mix_nodes()
            self._refresh_node_cache()
            self._sync_channel_audio_routing(channel_id=ch_id)
            self._notify_peak_monitor_refresh()

        threading.Thread(target=_bg_provision, daemon=True).start()
        return new_ch

    def ensure_desktop_audio_channel(self, select_default: bool = False) -> dict:
        """Ensures the managed Desktop Audio channel exists and feeds Personal Mix."""
        with self._lock:
            channel = next(
                (
                    ch for ch in self.channels
                    if ch.get("id") == "desktop_audio" and ch.get("type") == "virtual"
                ),
                None,
            )

        if channel is None:
            channel = self.add_channel(
                "Desktop Audio",
                icon="audio-card-symbolic",
                ch_type="virtual",
                assigned_apps=[],
                expose_sink=True,
            )

        with self._lock:
            channel["name"] = "Desktop Audio"
            channel["type"] = "virtual"
            channel["icon"] = "audio-card-symbolic"
            channel["expose_sink"] = True
            self.assigned_apps.setdefault(channel["id"], [])
            states = self.channel_states.setdefault(channel["id"], {})
            for mix in self.mixes:
                mix_id = mix["id"]
                state = states.setdefault(
                    mix_id,
                    {"volume": channel.get("default_vol", 80), "muted": False, "linked": True, "enabled": False},
                )
                if mix_id in ("personal", "personal_mix"):
                    state["enabled"] = True
            self._save_state_to_config(immediate=True)

        if select_default:
            selected_id = config_manager.get("default_output_channel_id", "")
            if not selected_id or not self.is_channel_system_default(selected_id):
                self.set_channel_system_default(channel["id"], True)

        return channel

    def remove_channel(self, channel_id: str) -> bool:
        with self._lock:
            target_ch = next((c for c in self.channels if c["id"] == channel_id), None)
            if not target_ch:
                return False

            # Purge any downloaded SteamGridDB art and composed banners associated with this channel
            try:
                from wavecontroller.utils.game_artwork import purge_channel_artwork
                purge_channel_artwork(
                    channel_id=channel_id,
                    steam_app_id=target_ch.get("steam_app_id", ""),
                    game_name=target_ch.get("name", "")
                )
            except Exception as e:
                log.debug(f"Artwork purge skipped during channel removal: {e}")

            was_system_default = config_manager.get("default_output_channel_id", "") == channel_id

            assigned = list(self.assigned_apps.get(channel_id, []))
            self.channels = [c for c in self.channels if c["id"] != channel_id]
            self.channel_states.pop(channel_id, None)
            if hasattr(self, "channel_master_states") and isinstance(self.channel_master_states, dict):
                self.channel_master_states.pop(channel_id, None)
            self.assigned_apps.pop(channel_id, None)
            if was_system_default:
                config_manager.set("default_output_channel_id", "", immediate=True)
                self._bound_unassigned_nodes.clear()

            procs_to_terminate = []
            keys_to_remove = [k for k in list(self._submix_procs.keys()) if k[0] == channel_id]
            for k in keys_to_remove:
                proc = self._submix_procs.pop(k, None)
                if proc:
                    procs_to_terminate.append(proc)
                self._submix_node_ids.pop(k, None)
                self._submix_volume_queue.pop(k, None)

            self._save_state_to_config(immediate=True)
            self._notify_peak_monitor_refresh()

        def _bg_teardown():
            self._publish_wireplumber_route_guard()
            for proc in procs_to_terminate:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.1)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

            # Stop any lingering pre-fader FX filter-chain node (not covered by the
            # submix-loopback cleanup above, since FX runs on the channel's raw capture).
            try:
                self.fx_manager.stop_fx_node(channel_id)
            except Exception:
                pass

            # Granularly reap only exact loopbacks for this channel_id (never prefix-collide e.g. mic vs mic_2)
            try:
                with self._lock:
                    mix_ids_snap = [m["id"] for m in self.mixes]
                for m_id in mix_ids_snap:
                    pat = f"WaveController_submix_{re.escape(channel_id)}_{re.escape(m_id)}( |$)"
                    subprocess.run(["pkill", "-f", pat], stderr=subprocess.DEVNULL)
            except Exception:
                pass

            try:
                links_map = pw_list_links_map()
                ch_prefixes = (
                    f"WaveController_Channel_{channel_id}:",
                    f"input.WaveController_submix_{channel_id}_",
                    f"output.WaveController_submix_{channel_id}_"
                )
                seen_pairs = set()
                for src_k, dests in links_map.items():
                    if src_k.strip().isdigit():
                        continue
                    src_clean = re.sub(r'^\d+\s+', '', src_k).strip()
                    src_target = src_k.split()[0] if src_k.split()[0].isdigit() else src_clean
                    for dest_k in dests:
                        if str(dest_k).strip().isdigit():
                            continue
                        dest_clean = re.sub(r'^\d+\s+', '', str(dest_k)).strip()
                        dest_target = str(dest_k).split()[0] if str(dest_k).split()[0].isdigit() else dest_clean
                        if (src_clean, dest_clean) in seen_pairs:
                            continue
                        if any(src_clean.startswith(pref) or dest_clean.startswith(pref) for pref in ch_prefixes):
                            seen_pairs.add((src_clean, dest_clean))
                            pw_unlink_ports(src_target, dest_target)
            except Exception:
                pass

            if assigned:
                for app in assigned:
                    canon_app = str(app).lower().strip()
                    with self._lock:
                        if hasattr(self, "_app_volume_overrides"):
                            self._app_volume_overrides.pop(canon_app, None)
                    try:
                        tokens = self._get_match_tokens(app)
                        data = safe_pw_dump()
                        for obj in data:
                            if obj.get("type") == "PipeWire:Interface:Node":
                                props = obj.get("info", {}).get("props", {})
                                if self._node_matches_tokens(props, tokens):
                                    nid = str(obj["id"])
                                    self._dispatch_node_volume(nid, 1.00, False)
                    except Exception:
                        pass

                    self._unbind_app_from_wireplumber_target(app, channel_id)

                try:
                    links_map = self._get_pw_links_map()
                    port_meta = self._get_active_port_metadata_map()
                    removed_prefixes = (
                        f"WaveController_Channel_{channel_id}:",
                        f"input.WaveController_submix_{channel_id}_",
                        f"output.WaveController_submix_{channel_id}_"
                    )
                    for app in assigned:
                        tokens = self._get_match_tokens(app)
                        for src_p, dests in links_map.items():
                            if src_p.strip().isdigit():
                                continue
                            src_clean = re.sub(r'^\d+\s+', '', src_p).strip()
                            if src_clean.startswith(("output.WaveController_", "WaveController_")):
                                continue
                            if ":output_" in src_clean and self._port_matches_tokens(src_p, tokens, port_meta):
                                src_target = src_p.split()[0] if src_p and src_p.split()[0].isdigit() else src_clean
                                for dest_p in dests:
                                    if str(dest_p).strip().isdigit():
                                        continue
                                    dest_clean = re.sub(r'^\d+\s+', '', str(dest_p)).strip()
                                    dest_target = str(dest_p).split()[0] if str(dest_p).split()[0].isdigit() else dest_clean
                                    if any(dest_clean.startswith(pref) for pref in removed_prefixes):
                                        pw_unlink_ports(src_target, dest_target)
                except Exception:
                    pass

            self._refresh_node_cache()
            self._ensure_virtual_mix_nodes(sync_routing=False)
            if was_system_default and config_manager.get("system_defaults_enabled", False):
                self._restore_physical_system_default("sink")
            self._sync_channel_audio_routing()
            self._notify_peak_monitor_refresh()

        threading.Thread(target=_bg_teardown, daemon=True).start()
        return True

    def rename_channel(self, channel_id: str, new_name: str) -> bool:
        with self._lock:
            for ch in self.channels:
                if ch["id"] == channel_id:
                    ch["name"] = new_name
                    self._save_state_to_config(immediate=True)
                    return True
            return False

    def set_channel_sync_meter(self, channel_id: str, sync: bool):
        with self._lock:
            for ch in self.channels:
                if ch["id"] == channel_id:
                    ch["sync_meter"] = sync
                    self._save_state_to_config(immediate=True)
                    break

    def get_channel_sync_meter(self, channel_id: str) -> bool:
        with self._lock:
            for ch in self.channels:
                if ch["id"] == channel_id:
                    return ch.get("sync_meter", False)
            return False

    def reorder_channels_by_id(self, src_channel_id: str, dest_channel_id: str) -> bool:
        """Reorders channels by moving src_channel_id to the position of dest_channel_id."""
        with self._lock:
            src_idx = next((i for i, c in enumerate(self.channels) if c["id"] == src_channel_id), -1)
            dest_idx = next((i for i, c in enumerate(self.channels) if c["id"] == dest_channel_id), -1)
            if src_idx >= 0 and dest_idx >= 0 and src_idx != dest_idx:
                item = self.channels.pop(src_idx)
                self.channels.insert(dest_idx, item)
                self._save_state_to_config(immediate=True)
                return True
        return False

    def move_mix_left(self, mix_id: str) -> bool:
        """Moves a mix column left by one position in the mixer matrix."""
        with self._lock:
            idx = next((i for i, m in enumerate(self.mixes) if m["id"] == mix_id), -1)
            if idx > 0:
                self.mixes[idx - 1], self.mixes[idx] = self.mixes[idx], self.mixes[idx - 1]
                self._save_state_to_config(immediate=True)
                return True
        return False

    def move_mix_right(self, mix_id: str) -> bool:
        """Moves a mix column right by one position in the mixer matrix."""
        with self._lock:
            idx = next((i for i, m in enumerate(self.mixes) if m["id"] == mix_id), -1)
            if 0 <= idx < len(self.mixes) - 1:
                self.mixes[idx + 1], self.mixes[idx] = self.mixes[idx], self.mixes[idx + 1]
                self._save_state_to_config(immediate=True)
                return True
        return False

    def reorder_mixes_by_id(self, src_mix_id: str, dest_mix_id: str) -> bool:
        """Reorders mixes by moving src_mix_id to the position of dest_mix_id."""
        with self._lock:
            src_idx = next((i for i, m in enumerate(self.mixes) if m["id"] == src_mix_id), -1)
            dest_idx = next((i for i, m in enumerate(self.mixes) if m["id"] == dest_mix_id), -1)
            if src_idx >= 0 and dest_idx >= 0 and src_idx != dest_idx:
                item = self.mixes.pop(src_idx)
                self.mixes.insert(dest_idx, item)
                self._save_state_to_config(immediate=True)
                return True
        return False

    @staticmethod
    def resolve_smart_mix_icon(name: str, mix_type: str = "source") -> str:
        """Auto-resolves a minimal symbolic icon based on the mix name and intended use case."""
        n = name.lower()
        if any(k in n for k in ["record", "podcast", "track", "capture"]):
            return "media-record-symbolic"
        elif any(k in n for k in ["chat", "discord", "voice", "talk", "comms", "zoom", "teams", "skype"]):
            return "user-available-symbolic"
        elif any(k in n for k in ["stream", "obs", "broadcast", "twitch", "youtube", "live"]):
            return "camera-web-symbolic"
        elif any(k in n for k in ["game", "gaming", "play"]):
            return "input-gaming-symbolic"
        elif any(k in n for k in ["music", "spotify", "media", "song", "soundtrack"]):
            return "applications-multimedia-symbolic"
        elif any(k in n for k in ["headphone", "personal", "monitor", "ear", "iem"]):
            return "audio-headphones-symbolic"
        elif any(k in n for k in ["speaker", "studio", "main", "desk", "soundbar"]):
            return "audio-speakers-symbolic"
        elif any(k in n for k in ["browser", "web", "chrome", "firefox", "video"]):
            return "applications-internet-symbolic"
        elif any(k in n for k in ["system", "alert", "sfx", "notification", "soundboard"]):
            return "preferences-system-symbolic"
        elif mix_type == "sink":
            return "audio-headphones-symbolic"
        else:
            return "audio-input-microphone-symbolic"

    def add_mix(self, name: str, subtitle: str = "Custom Mix", mix_type: str = "source", icon: str = None, color: str = "#3584e4", target_device: str = "none", target_devices: list = None) -> dict:
        with self._lock:
            mix_id = re.sub(r'[^a-z0-9_]+', '_', name.lower()).strip('_') or f"mix_{len(self.mixes)}"
            existing_ids = [m["id"] for m in self.mixes]
            if mix_id in existing_ids:
                mix_id = f"{mix_id}_{len(self.mixes)}"
            
            if not icon:
                icon = self.resolve_smart_mix_icon(name, mix_type)
            
            # Resolve target_devices list
            if target_devices is not None:
                td_list = list(target_devices)
            elif target_device:
                td_list = [target_device]
            else:
                td_list = ["none"] if mix_type == "sink" else []
            
            new_mix = {
                "id": mix_id,
                "name": name,
                "subtitle": subtitle,
                "type": mix_type,
                "icon": icon,
                "color": color,
                "target_device": td_list[0] if td_list else "none",
                "target_devices": td_list,
            }
            self.mixes.append(new_mix)
            self.mix_states[mix_id] = {"volume": 100, "muted": False}
            for ch in self.channels:
                ch_id = ch["id"]
                ch_type = ch.get("type", "sink")
                master_vol = self.get_channel_master_volume(ch_id)
                if ch_id not in self.channel_states:
                    self.channel_states[ch_id] = {}
                self.channel_states[ch_id][mix_id] = {
                    "volume": master_vol,
                    "muted": False,
                    "linked": True,
                    "enabled": False
                }
            self._save_state_to_config(immediate=True)
            self._mix_volume_queue[mix_id] = (100, False)
            self._volume_event.set()

        def _bg_mix_provision():
            self._ensure_virtual_mix_nodes(sync_routing=False)
            self._publish_wireplumber_route_guard()
            self._refresh_node_cache()
            self._sync_channel_audio_routing(mix_id=mix_id)

        threading.Thread(target=_bg_mix_provision, daemon=True).start()
        return new_mix

    def update_mix(self, mix_id: str, name: str = None, subtitle: str = None, color: str = None, icon: str = None, target_device: str = None, target_devices: list = None) -> bool:
        """Updates metadata (name, subtitle, color, icon, target_device) of a configured mix and syncs PipeWire node descriptions."""
        with self._lock:
            for m in self.mixes:
                if m["id"] == mix_id:
                    if name:
                        m["name"] = name.strip()
                    if subtitle is not None:
                        m["subtitle"] = subtitle.strip()
                    if color:
                        m["color"] = color
                    if icon:
                        m["icon"] = icon
                    if target_devices is not None:
                        m["target_devices"] = list(target_devices)
                        m["target_device"] = target_devices[0] if target_devices else "none"
                    elif target_device is not None:
                        m["target_device"] = target_device
                        m["target_devices"] = [target_device]
                    self._mix_node_ids_cache.pop(mix_id, None)
                    self._save_state_to_config(immediate=True)

                    def _bg_mix_update():
                        self._ensure_virtual_mix_nodes(sync_routing=False)
                        self._refresh_node_cache()
                        self._sync_channel_audio_routing(mix_id=mix_id)

                    threading.Thread(target=_bg_mix_update, daemon=True).start()
                    return True
        return False

    def is_mix_system_default(self, mix_id: str) -> bool:
        """Returns True if mix_id is currently configured as the system default audio sink or source."""
        canon_mix = self._match_mix_id(mix_id)
        with self._lock:
            for m in self.mixes:
                if m.get("id") in (mix_id, canon_mix):
                    m_type = m.get("type", "source" if m.get("id") != "personal" else "sink")
                    if m_type != "source":
                        return False
                    if m.get("is_default", False):
                        return True
                    if m_type == "source" and m.get("id") in ("chat_mix", "chat"):
                        has_explicit = any(
                            other.get("is_default", False)
                            for other in self.mixes
                            if other.get("type", "source" if other.get("id") != "personal" else "sink") == "source"
                        )
                        return not has_explicit
        return False

    def _apply_configured_system_defaults(self):
        """Applies the selected virtual output channel and source mix after opt-in."""
        if not config_manager.get("system_defaults_enabled", False):
            return

        output_channel_id = config_manager.get("default_output_channel_id", "")
        output_applied = bool(output_channel_id) and self.set_channel_system_default(output_channel_id, True)
        if not output_applied:
            config_manager.set("default_output_channel_id", "", immediate=True)
            with self._lock:
                self._bound_unassigned_nodes.clear()
                for mix in self.mixes:
                    mix_type = mix.get("type", "source" if mix.get("id") != "personal" else "sink")
                    if mix_type == "sink" or mix.get("id") in ("personal", "personal_mix"):
                        mix["is_default"] = False
                self._save_state_to_config(immediate=True)
            self._restore_physical_system_default("sink")

        for mix in list(self.mixes):
            mix_type = mix.get("type", "source" if mix.get("id") != "personal" else "sink")
            if mix_type == "source" and self.is_mix_system_default(mix["id"]):
                self.set_mix_system_default(mix["id"], True)
                break

    def is_channel_system_default(self, channel_id: str) -> bool:
        """Returns whether an exposed virtual channel is selected as the system output."""
        selected_id = config_manager.get("default_output_channel_id", "")
        with self._lock:
            return selected_id == channel_id and any(
                ch.get("id") == channel_id
                and ch.get("type") == "virtual"
                and ch.get("expose_sink", False)
                for ch in self.channels
            )

    def set_channel_system_default(self, channel_id: str = None, is_default: bool = True) -> bool:
        """Selects an exposed virtual channel as the system playback default."""
        target_node_name = None
        with self._lock:
            if is_default:
                channel = next(
                    (
                        ch for ch in self.channels
                        if ch.get("id") == channel_id
                        and ch.get("type") == "virtual"
                        and ch.get("expose_sink", False)
                    ),
                    None,
                )
                if not channel:
                    return False
                target_node_name = f"WaveController_Channel_{channel_id}"
                config_manager.set("default_output_channel_id", channel_id, immediate=True)
            else:
                selected_id = config_manager.get("default_output_channel_id", "")
                if channel_id and selected_id != channel_id:
                    return False
                config_manager.set("default_output_channel_id", "", immediate=True)

            self._bound_unassigned_nodes.clear()
            for mix in self.mixes:
                mix_type = mix.get("type", "source" if mix.get("id") != "personal" else "sink")
                if mix_type == "sink" or mix.get("id") in ("personal", "personal_mix"):
                    mix["is_default"] = False
            self._save_state_to_config(immediate=True)

        if not config_manager.get("system_defaults_enabled", False):
            return True

        if target_node_name:
            def _apply_default_node():
                for attempt in range(20):
                    try:
                        data = safe_pw_dump()
                        node_id = next(
                            (
                                str(obj["id"])
                                for obj in data
                                if obj.get("type") == "PipeWire:Interface:Node"
                                and obj.get("info", {}).get("props", {}).get("node.name") == target_node_name
                            ),
                            None,
                        )
                        if node_id:
                            node_json = json.dumps({"name": target_node_name})
                            pw_set_metadata("default", 0, "default.audio.sink", node_json)
                            pw_set_metadata("default", 0, "default.configured.audio.sink", node_json)
                            subprocess.run(["wpctl", "set-default", node_id], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            self._sync_unassigned_app_streams()
                            return
                    except Exception as exc:
                        if attempt == 19:
                            log.warning(f"[WaveController.PipeWire] Failed to set virtual default output: {exc}")
                    time.sleep(0.1)
                log.warning(f"[WaveController.PipeWire] Selected virtual output '{target_node_name}' is not available")

            threading.Thread(target=_apply_default_node, daemon=True).start()
        else:
            self._restore_physical_system_default("sink")

        return True

    def set_mix_system_default(self, mix_id: str, is_default: bool = True) -> bool:
        """Sets or unsets a source mix as the system default audio input."""
        canon_mix = self._match_mix_id(mix_id)
        defaults_enabled = config_manager.get("system_defaults_enabled", False)
        target_node_name = None
        m_type = "sink"
        with self._lock:
            target_mix = next((m for m in self.mixes if m.get("id") in (mix_id, canon_mix)), None)
            if not target_mix:
                return False
            m_type = target_mix.get("type", "source" if target_mix.get("id") != "personal" else "sink")
            if m_type != "source":
                target_mix["is_default"] = False
                self._save_state_to_config(immediate=True)
                return False
            for m in self.mixes:
                curr_type = m.get("type", "source" if m.get("id") != "personal" else "sink")
                if curr_type == m_type:
                    if m.get("id") in (mix_id, canon_mix):
                        m["is_default"] = is_default
                    else:
                        m["is_default"] = False

            if is_default:
                if m_type == "sink" or target_mix.get("id") == "personal":
                    target_node_name = f"WaveController_{target_mix['id']}_Sink"
                else:
                    target_node_name = f"WaveController_{target_mix['id']}_Source"

            self._save_state_to_config(immediate=True)

        if target_node_name and defaults_enabled:
            def _apply_default_node():
                for attempt in range(20):
                    try:
                        data = safe_pw_dump()
                        node_id = None
                        for obj in data:
                            if obj.get("type") == "PipeWire:Interface:Node":
                                props = obj.get("info", {}).get("props", {})
                                if props.get("node.name") == target_node_name:
                                    node_id = str(obj["id"])
                                    break
                        if node_id:
                            default_key = "default.audio.source" if m_type == "source" else "default.audio.sink"
                            # NOTE: do not naively prefix default_key here - it already contains "default.",
                            # which would double up (e.g. "default.configured.default.audio.source").
                            configured_key = "default.configured.audio.source" if m_type == "source" else "default.configured.audio.sink"
                            node_json = json.dumps({"name": target_node_name})
                            metadata_ok = pw_set_metadata("default", 0, default_key, node_json)
                            # Our virtual "_Source" mixes are Audio/Source/Virtual nodes, which `wpctl set-default`
                            # refuses ("not a device node"), so write the persisted GNOME/PulseAudio-visible
                            # key directly instead of relying on wpctl for it.
                            configured_ok = pw_set_metadata("default", 0, configured_key, node_json)
                            if m_type != "source":
                                subprocess.run(
                                    ["wpctl", "set-default", node_id],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL
                                )
                            if metadata_ok and configured_ok:
                                log.info(f"[WaveController.PipeWire] Set system default {m_type} to '{target_node_name}' (node_id={node_id})")
                                return
                    except Exception as e:
                        if attempt == 19:
                            log.warning(f"[WaveController.PipeWire] Failed to set system default {m_type}: {e}")
                    time.sleep(0.1)
                log.warning(f"[WaveController.PipeWire] Selected system default node '{target_node_name}' is not available")

            threading.Thread(target=_apply_default_node, daemon=True).start()
        elif not is_default and defaults_enabled:
            self._restore_physical_system_default("source")

        return True

    def _restore_physical_system_default(self, media_type: str) -> bool:
        """Restores the requested system default to the first available physical device."""
        media_class = "Audio/Source" if media_type == "source" else "Audio/Sink"
        node_prefix = "alsa_input." if media_type == "source" else "alsa_output."
        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") != "PipeWire:Interface:Node":
                    continue
                props = obj.get("info", {}).get("props", {})
                node_name = props.get("node.name", "")
                if props.get("media.class") == media_class and (node_name.startswith(node_prefix) or props.get("device.api") == "alsa"):
                    subprocess.run(["wpctl", "set-default", str(obj["id"])], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    log.info(f"[WaveController.PipeWire] Restored system default {media_type} to '{node_name}' (id={obj['id']})")
                    return True
        except Exception as exc:
            log.warning(f"[WaveController.PipeWire] Failed to restore physical {media_type} default: {exc}")
        return False

    def remove_mix(self, mix_id: str):
        """Removes a mix and tears down its PipeWire virtual audio device and all associated submix loopbacks."""
        canon_mix = self._match_mix_id(mix_id)
        fallback_default_mix_id = None
        was_default = False
        m_type = "sink"
        with self._lock:
            target_mix = next((m for m in self.mixes if m.get("id") in (mix_id, canon_mix)), None)
            if target_mix:
                m_type = target_mix.get("type", "source" if target_mix.get("id") != "personal" else "sink")
                was_default = m_type == "source" and bool(target_mix.get("is_default", False))

            self.mixes = [m for m in self.mixes if m["id"] != mix_id and m["id"] != canon_mix]
            for ch_id in self.channel_states:
                self.channel_states[ch_id].pop(mix_id, None)
                self.channel_states[ch_id].pop(canon_mix, None)
            if hasattr(self, "mix_states"):
                self.mix_states.pop(mix_id, None)
                self.mix_states.pop(canon_mix, None)

            procs_to_terminate = []
            keys_to_remove = [k for k in list(self._submix_procs.keys()) if k[1] == mix_id or k[1] == canon_mix]
            for k in keys_to_remove:
                proc = self._submix_procs.pop(k, None)
                if proc:
                    procs_to_terminate.append(proc)
                self._submix_node_ids.pop(k, None)
                self._submix_volume_queue.pop(k, None)

            # If the deleted input mix was the system default, choose another source mix.
            if was_default:
                fallback_default = next((m for m in self.mixes if m.get("id") == "chat_mix" or m.get("type") == "source"), None)
                if fallback_default:
                    fallback_default["is_default"] = True
                    fallback_default_mix_id = fallback_default["id"]

            self._save_state_to_config(immediate=True)

        if fallback_default_mix_id:
            self.set_mix_system_default(fallback_default_mix_id, True)

        def _bg_mix_teardown():
            self._publish_wireplumber_route_guard()
            for proc in procs_to_terminate:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.1)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

            # Granularly reap only exact loopbacks for this mix_id (never prefix-collide e.g. chat vs chat_mix)
            try:
                pat = f"WaveController_submix_.*_{re.escape(mix_id)}( |$)"
                subprocess.run(["pkill", "-f", pat], stderr=subprocess.DEVNULL)
                if canon_mix != mix_id:
                    pat_c = f"WaveController_submix_.*_{re.escape(canon_mix)}( |$)"
                    subprocess.run(["pkill", "-f", pat_c], stderr=subprocess.DEVNULL)
            except Exception:
                pass

            try:
                links_map = pw_list_links_map()
                mix_prefixes = [f"WaveController_{mix_id}_Sink", f"WaveController_{mix_id}_Source",
                                f"WaveController_{canon_mix}_Sink", f"WaveController_{canon_mix}_Source"]
                seen_pairs = set()
                for src_k, dests in links_map.items():
                    if src_k.strip().isdigit():
                        continue
                    src_clean = re.sub(r'^\d+\s+', '', src_k).strip()
                    src_target = src_k.split()[0] if src_k.split()[0].isdigit() else src_clean
                    for dest_k in dests:
                        if str(dest_k).strip().isdigit():
                            continue
                        dest_clean = re.sub(r'^\d+\s+', '', str(dest_k)).strip()
                        dest_target = str(dest_k).split()[0] if str(dest_k).split()[0].isdigit() else dest_clean
                        if (src_clean, dest_clean) in seen_pairs:
                            continue
                        if any(mp in src_clean or mp in dest_clean for mp in mix_prefixes):
                            seen_pairs.add((src_clean, dest_clean))
                            pw_unlink_ports(src_target, dest_target)
            except Exception:
                pass

            try:
                data = safe_pw_dump()
                for obj in data:
                    props = obj.get("info", {}).get("props", {})
                    n_name = props.get("node.name", "")
                    if n_name in (f"WaveController_{mix_id}_Sink", f"WaveController_{mix_id}_Source",
                                f"WaveController_{canon_mix}_Sink", f"WaveController_{canon_mix}_Source"):
                        obj_id = obj.get("id")
                        if obj_id:
                            pw_destroy_global(obj_id)
            except Exception:
                pass

            self._ensure_virtual_mix_nodes()
            self._refresh_node_cache()

        threading.Thread(target=_bg_mix_teardown, daemon=True).start()

    _ICON_RESOLUTION_CACHE = {}
    _ICON_NEGATIVE_CACHE = {}

    @staticmethod
    def resolve_icon_for_app(app_name: str) -> str:
        """Determines the best GTK/Freedesktop icon name for a given application or device string."""
        if not app_name:
            return "audio-x-generic-symbolic"

        app_str = str(app_name).strip()
        app_low = app_str.lower()

        cached = PipeWireManager._ICON_RESOLUTION_CACHE.get(app_low)
        if cached and cached != "audio-x-generic-symbolic":
            return cached
        neg_ts = PipeWireManager._ICON_NEGATIVE_CACHE.get(app_low)
        if neg_ts is not None and (time.monotonic() - neg_ts) < 30.0:
            return "audio-x-generic-symbolic"
        if len(PipeWireManager._ICON_RESOLUTION_CACHE) > 512:
            PipeWireManager._ICON_RESOLUTION_CACHE.clear()
        if len(PipeWireManager._ICON_NEGATIVE_CACHE) > 512:
            PipeWireManager._ICON_NEGATIVE_CACHE.clear()

        # 1. Exact / Known application mappings
        res = None
        if "spotify" in app_low:
            res = "spotify"
        elif "discord" in app_low:
            res = "discord"
        elif "shortwave" in app_low:
            res = "de.haeckerfelix.Shortwave"
        elif app_low in ("steam", "steamwebhelper"):
            res = "steam"
        elif "firefox" in app_low:
            res = "firefox"
        elif "google-chrome" in app_low or "google chrome" in app_low or app_low == "chrome":
            res = "google-chrome"
        elif "chromium" in app_low:
            res = "chromium"
        elif "brave" in app_low:
            res = "brave-browser"
        elif "edge" in app_low or "msedge" in app_low:
            res = "microsoft-edge"
        elif "vlc" in app_low:
            res = "vlc"
        elif "obs" in app_low:
            res = "com.obsproject.Studio"
        elif "slack" in app_low:
            res = "slack"
        elif "teams" in app_low:
            res = "teams"
        elif app_low in ("mic", "microphone", "input"):
            res = "audio-input-microphone-symbolic"
        else:
            from .elgato_wave import identify_elgato_profile
            elg_prof = identify_elgato_profile(app_low)
            if elg_prof is not None:
                res = elg_prof.symbolic_icon
            elif app_low.startswith("elgato wave"):
                res = "elgato-wave-xlr-symbolic"

        if res:
            PipeWireManager._ICON_RESOLUTION_CACHE[app_low] = res
            return res

        # 1b. Steam Game Icon Cache Resolution (appcache/librarycache & steam/games/*.ico)
        steam_ic = resolve_steam_game_icon(app_str)
        if steam_ic:
            PipeWireManager._ICON_RESOLUTION_CACHE[app_low] = steam_ic
            return steam_ic

        # 2. Dynamic GTK Icon Theme Lookup
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk, Gdk
            display = Gdk.Display.get_default()
            if display:
                theme = Gtk.IconTheme.get_for_display(display)
                candidates = [
                    app_str,
                    app_low,
                    app_low.replace(" ", "-"),
                    app_low.replace(" ", "_"),
                    f"{app_str}-symbolic",
                    f"{app_low}-symbolic",
                    f"de.haeckerfelix.{app_str}",
                    f"org.gnome.{app_str}",
                    f"com.google.{app_str}",
                    f"org.{app_str}",
                    f"com.{app_str}"
                ]
                for cand in candidates:
                    if theme.has_icon(cand):
                        PipeWireManager._ICON_RESOLUTION_CACHE[app_low] = cand
                        return cand
        except Exception:
            pass

        # 3. Search Desktop Entry files for Icon=
        for d in (
            "/var/lib/flatpak/exports/share/applications",
            os.path.expanduser("~/.local/share/flatpak/exports/share/applications"),
            "/usr/share/applications",
            os.path.expanduser("~/.local/share/applications")
        ):
            if os.path.isdir(d):
                try:
                    for fname in os.listdir(d):
                        if fname.endswith(".desktop") and (app_low in fname.lower() or app_str in fname):
                            full_p = os.path.join(d, fname)
                            try:
                                with open(full_p, "r", encoding="utf-8", errors="ignore") as f:
                                    for line in f:
                                        if line.startswith("Icon="):
                                            ic = line.strip().split("=", 1)[1]
                                            if ic:
                                                PipeWireManager._ICON_RESOLUTION_CACHE[app_low] = ic
                                                return ic
                            except Exception:
                                pass
                except Exception:
                    pass

        PipeWireManager._ICON_NEGATIVE_CACHE[app_low] = time.monotonic()
        return "audio-x-generic-symbolic"

    def get_app_volume(self, app_name: str) -> int:
        """Returns the cached or assigned volume percentage of an individual application stream."""
        canon_app = str(app_name).lower().strip()
        with self._lock:
            if hasattr(self, "_app_volume_overrides") and canon_app in self._app_volume_overrides:
                return self._app_volume_overrides[canon_app].get("volume", 80)
        return 80

    def set_app_volume(self, app_name: str, volume_pct: int):
        """Sets the volume percentage of an individual application stream."""
        canon_app = str(app_name).lower().strip()
        vol = max(0, min(100, int(volume_pct)))
        with self._lock:
            if not hasattr(self, "_app_volume_overrides"):
                self._app_volume_overrides = {}
            if canon_app not in self._app_volume_overrides:
                self._app_volume_overrides[canon_app] = {}
            self._app_volume_overrides[canon_app]["volume"] = vol
        
        tokens = self._get_match_tokens(app_name)
        g_val = self._pct_to_pipewire_gain(vol)
        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    if self._node_matches_tokens(props, tokens):
                        nid = str(obj["id"])
                        self._dispatch_node_volume(nid, g_val, self.get_app_mute(app_name))
        except Exception:
            pass

    def get_app_mute(self, app_name: str) -> bool:
        """Returns the mute state of an individual application stream."""
        canon_app = str(app_name).lower().strip()
        with self._lock:
            if hasattr(self, "_app_volume_overrides") and canon_app in self._app_volume_overrides:
                return self._app_volume_overrides[canon_app].get("muted", False)
        return False

    def set_app_mute(self, app_name: str, is_muted: bool):
        """Sets the mute state of an individual application stream."""
        canon_app = str(app_name).lower().strip()
        with self._lock:
            if not hasattr(self, "_app_volume_overrides"):
                self._app_volume_overrides = {}
            if canon_app not in self._app_volume_overrides:
                self._app_volume_overrides[canon_app] = {}
            self._app_volume_overrides[canon_app]["muted"] = bool(is_muted)
        
        tokens = self._get_match_tokens(app_name)
        vol = self.get_app_volume(app_name)
        g_val = self._pct_to_pipewire_gain(vol)
        try:
            data = safe_pw_dump()
            for obj in data:
                if obj.get("type") == "PipeWire:Interface:Node":
                    props = obj.get("info", {}).get("props", {})
                    if self._node_matches_tokens(props, tokens):
                        nid = str(obj["id"])
                        self._dispatch_node_volume(nid, g_val, is_muted)
        except Exception:
            pass

    def get_app_peaks(self, app_name: str) -> tuple:
        """Returns the live (peak_left, peak_right) stereo telemetry levels for an application stream."""
        if hasattr(self, "peak_monitor") and self.peak_monitor:
            tokens = self._get_match_tokens(app_name)
            for t in tokens:
                p = self.peak_monitor.get_app_stereo_peaks(t)
                if p != (0.0, 0.0):
                    return p
            p = self.peak_monitor.get_app_stereo_peaks(app_name)
            if p != (0.0, 0.0):
                return p
            try:
                with self.peak_monitor._lock:
                    app_low = str(app_name).lower().strip()
                    for k, peak_data in getattr(self.peak_monitor, "_channel_peaks", {}).items():
                        if k == app_low:
                            return peak_data.get("left", 0.0), peak_data.get("right", 0.0)
            except Exception:
                pass
        return 0.0, 0.0

    def provision_default_device_channels_and_mix(self, device_key: str, device_name: str = None, is_input: bool = True, is_output: bool = True):
        """Creates or rebinds the primary Personal Mix (Sink), Chat Mix (Source), and Microphone channel for default devices."""
        if not device_key:
            return

        name = device_name or "Microphone"
        log.info(f"[WaveController.PipeWire] provision_default_device_channels_and_mix for '{name}' (key='{device_key}', is_in={is_input}, is_out={is_output})")
        with self._lock:
            # 1. Output / Personal Mix (Sink Mix)
            if is_output:
                self.selected_monitor_device = device_key
                personal_mix = next((m for m in self.mixes if m.get("id") in ("personal", "personal_mix") or m.get("type") == "sink"), None)
                if personal_mix:
                    personal_mix["target_device"] = device_key
                else:
                    new_mix = {
                        "id": "personal",
                        "name": "Personal Mix",
                        "subtitle": "1 output",
                        "icon": "audio-headphones-symbolic",
                        "color": "#3db356",
                        "type": "sink",
                        "target_device": device_key
                    }
                    self.mixes.insert(0, new_mix)
                    if not hasattr(self, "mix_states") or not isinstance(self.mix_states, dict):
                        self.mix_states = {}
                    self.mix_states["personal"] = {"volume": 100, "muted": False}

            # 2. Chat Mix (Source Mix) - Virtual Input Mix for Discord, Voice Chat & OBS
            chat_mix = next((m for m in self.mixes if m.get("id") in ("chat_mix", "chat")), None)
            if not chat_mix:
                new_chat_mix = {
                    "id": "chat_mix",
                    "name": "Chat Mix",
                    "subtitle": "Virtual Input",
                    "icon": "audio-input-microphone-symbolic",
                    "color": "#9146ff",
                    "type": "source"
                }
                self.mixes.append(new_chat_mix)
                if not hasattr(self, "mix_states") or not isinstance(self.mix_states, dict):
                    self.mix_states = {}
                self.mix_states["chat_mix"] = {"volume": 100, "muted": False}

            # 3. Input / Microphone Channel
            if is_input:
                self.default_input_device = device_key
                mic_ch = next((c for c in self.channels if c.get("type") == "source" or c.get("id") in ("mic", "elgato_wave_xlr")), None)
                if mic_ch:
                    if not mic_ch.get("name") or mic_ch.get("name") in ("Microphone", "Channel"):
                        mic_ch["name"] = device_name or mic_ch.get("name") or "Microphone"
                    ch_id = mic_ch["id"]
                    effective_name = mic_ch.get("name") or name
                    self.assigned_apps[ch_id] = [effective_name, device_key]
                    if ch_id not in self.channel_states:
                        self.channel_states[ch_id] = {}
                    for mx in self.mixes:
                        mx_id = mx["id"]
                        if mx_id not in self.channel_states[ch_id]:
                            self.channel_states[ch_id][mx_id] = {
                                "volume": 80,
                                "muted": False,
                                "linked": True,
                                "enabled": (mx_id in ("chat_mix", "chat"))
                            }
                        elif mx_id in ("chat_mix", "chat") and not self.channel_states[ch_id][mx_id].get("enabled", False):
                            # Ensure mic is enabled in Chat Mix
                            self.channel_states[ch_id][mx_id]["enabled"] = True
                else:
                    new_ch = {
                        "id": "mic",
                        "name": name,
                        "type": "source",
                        "icon": "audio-input-microphone-symbolic",
                        "default_vol": 80,
                        "sync_meter": False
                    }
                    self.channels.insert(0, new_ch)
                    self.assigned_apps["mic"] = [name, device_key]
                    if not hasattr(self, "channel_master_states") or not isinstance(self.channel_master_states, dict):
                        self.channel_master_states = {}
                    self.channel_master_states["mic"] = {"volume": 80, "muted": False}
                    if "mic" not in self.channel_states:
                        self.channel_states["mic"] = {}
                    for mx in self.mixes:
                        mx_id = mx["id"]
                        self.channel_states["mic"][mx_id] = {
                            "volume": 80,
                            "muted": False,
                            "linked": True,
                            "enabled": (mx_id in ("chat_mix", "chat"))
                        }

            # Ensure all other channels have state initialized for all active mixes
            for ch in self.channels:
                ch_id = ch["id"]
                if ch_id not in self.channel_states:
                    self.channel_states[ch_id] = {}
                for mx in self.mixes:
                    mx_id = mx["id"]
                    if mx_id not in self.channel_states[ch_id]:
                        master_v = self.get_channel_master_volume(ch_id)
                        self.channel_states[ch_id][mx_id] = {
                            "volume": master_v,
                            "muted": False,
                            "linked": True,
                            "enabled": False
                        }

            self._save_state_to_config(immediate=True)
            self._notify_peak_monitor_refresh()

        def _bg_provision():
            with self._virtual_nodes_lock:
                self._synchronize_virtual_mix_nodes()
                self._refresh_node_cache()
                self._sync_channel_audio_routing()

        threading.Thread(target=_bg_provision, daemon=True).start()

    def remove_device_associated_channels_and_mixes(self, device_key: str):
        """Removes any source channels and sink mixes explicitly associated with the specified device."""
        if not device_key:
            return
        dev_k_low = str(device_key).lower().strip()
        dev_name = ""
        if self.hardware_mgr and hasattr(self.hardware_mgr, "get_device_display_name"):
            dev_name = str(self.hardware_mgr.get_device_display_name(device_key)).lower().strip()

        # 1. Identify associated source channels (e.g. mic channel)
        to_remove_ch = []
        for ch in list(self.channels):
            if ch.get("type") == "source":
                ch_id = ch["id"]
                ch_name_low = str(ch.get("name", "")).lower().strip()
                assigned = [str(a).lower() for a in self.assigned_apps.get(ch_id, [])]
                if dev_k_low in assigned or any(dev_k_low in a for a in assigned) or (dev_name and dev_name in ch_name_low) or (ch_id in ("mic", "elgato_wave_xlr") and ("elgato" in dev_k_low or "wave" in dev_k_low)):
                    to_remove_ch.append(ch_id)

        for ch_id in to_remove_ch:
            log.info(f"[WaveController.PipeWire] Removing source channel '{ch_id}' tied to removed device '{device_key}'")
            self.remove_channel(ch_id)

        # 2. Unassign (do NOT delete!) custom sink mixes targeting this secondary device
        # Only auto-provisioned primary personal mixes tied to a removed primary device are deleted
        # (handled by remove_default_device_channels_and_mix). Custom mixes like OBS Mix keep all
        # their submix faders and routing intact with target_device reset to "none".
        unassigned_mixes = []
        with self._lock:
            for mx in self.mixes:
                if mx.get("type") == "sink":
                    m_id = mx["id"]
                    tgt = str(mx.get("target_device", "")).lower().strip()
                    if tgt and tgt not in ("none", "default") and (dev_k_low in tgt or tgt in dev_k_low or (dev_name and dev_name in tgt)):
                        mx["target_device"] = "none"
                        self._mix_node_ids_cache.pop(m_id, None)
                        unassigned_mixes.append(m_id)

        for m_id in unassigned_mixes:
            log.info(f"[WaveController.PipeWire] Unassigned target_device on sink mix '{m_id}' after secondary device '{device_key}' was removed (preserving mix)")

        with self._lock:
            if dev_k_low in str(self.default_input_device).lower():
                self.default_input_device = ""
            if dev_k_low in str(self.selected_monitor_device).lower():
                self.selected_monitor_device = ""
            self._save_state_to_config(immediate=True)
            self._notify_peak_monitor_refresh()

        def _bg_cleanup():
            self._ensure_virtual_mix_nodes()
            self._refresh_node_cache()
            self._sync_channel_audio_routing()

        threading.Thread(target=_bg_cleanup, daemon=True).start()

    def remove_default_device_channels_and_mix(self):
        """Removes the primary Personal Mix, Chat Mix, and physical Microphone channel from the graph and config."""
        mic_ids = [c["id"] for c in list(self.channels) if c.get("type") == "source" or c.get("id") in ("mic", "elgato_wave_xlr")]
        for ch_id in mic_ids:
            self.remove_channel(ch_id)

        # Chat Mix is a source-type mix, so it isn't caught by the sink-type sweep below;
        # it must be swept explicitly or it survives with no channel feeding it.
        mix_ids = [
            m["id"] for m in list(self.mixes)
            if m.get("id") in ("personal", "personal_mix", "chat_mix", "chat") or m.get("type") == "sink"
        ]
        for m_id in mix_ids:
            self.remove_mix(m_id)

        with self._lock:
            self.default_input_device = ""
            self.selected_monitor_device = ""
            config_manager.set("primary_device_key", "", immediate=False)
            config_manager.set("default_input_device", "", immediate=False)
            config_manager.set("default_output_device", "", immediate=False)
            self._save_state_to_config(immediate=True)
            self._notify_peak_monitor_refresh()

        def _bg_cleanup():
            self._release_all_apps_to_system_default()
            self._ensure_virtual_mix_nodes()
            self._refresh_node_cache()
            self._sync_channel_audio_routing()

        threading.Thread(target=_bg_cleanup, daemon=True).start()

    def reload_channel_fx(self, channel_id: str = None):
        """
        Dynamically restarts or updates the pre-fader real-time PipeWire filter-chain
        for the specified channel and reconnects its routing without dropouts.

        Serialized and coalesced per channel so rapid back-to-back FX toggles never
        spawn racing filter-chain restarts for the same channel.
        """
        target_ids = []
        known_ids = {ch["id"] for ch in self.channels}
        if channel_id and channel_id != "default" and channel_id in known_ids:
            # Concrete, currently-registered channel id: always honor it directly,
            # even if it happens to literally be named "mic".
            target_ids.append(channel_id)
        else:
            # No (or unrecognized) channel_id given: auto-detect all active source/microphone channels
            with self._lock:
                for ch in self.channels:
                    c_id = ch["id"]
                    ch_type = ch.get("type", "sink")
                    if (ch_type == "source") or any(k in c_id.lower() for k in ("mic", "elgato_wave_xlr", "microphone", "input", "capture")):
                        target_ids.append(c_id)
            if not target_ids:
                target_ids = ["elgato_wave_xlr", "mic"]

        if not hasattr(self, "_fx_reload_guard"):
            self._fx_reload_guard = threading.Lock()
            self._fx_reload_active = set()
            self._fx_reload_pending = set()
        debounce_sec = float(getattr(self, "_fx_reload_debounce_sec", 0.12))

        for c_id in target_ids:
            with self._fx_reload_guard:
                self._fx_reload_pending.add(c_id)
                if c_id in self._fx_reload_active:
                    # Existing per-channel worker will pick up the coalesced reload pass
                    continue
                self._fx_reload_active.add(c_id)

            def _bg_reload_channel(ch_target=c_id):
                try:
                    while True:
                        if debounce_sec > 0:
                            time.sleep(debounce_sec)
                        with self._fx_reload_guard:
                            if ch_target not in self._fx_reload_pending:
                                return
                            self._fx_reload_pending.discard(ch_target)
                        try:
                            if self.fx_manager.is_fx_enabled(ch_target) and self.fx_manager.has_active_effects(ch_target):
                                self.fx_manager.get_chain(ch_target).start()
                            else:
                                self.fx_manager.stop_fx_node(ch_target)
                            self._sync_channel_audio_routing(channel_id=ch_target)
                        except Exception:
                            log.exception(f"reload_channel_fx failed for channel '{ch_target}'")
                        with self._fx_reload_guard:
                            if ch_target not in self._fx_reload_pending:
                                return
                finally:
                    with self._fx_reload_guard:
                        self._fx_reload_active.discard(ch_target)

            threading.Thread(
                target=_bg_reload_channel,
                name=f"WaveController-ReloadFX-{c_id}",
                daemon=True,
            ).start()
