import hashlib
import re
import subprocess
import threading
import time
from wavecontroller.engine.metering.capture_driver import (
    drain_and_calc_peaks,
    drain_and_calc_peaks_with_activity,
    open_pw_record,
)
from wavecontroller.utils.logger import get_logger
from wavecontroller.utils.pipewire_utils import (
    pw_link_ports,
    pw_list_incoming_links,
    pw_list_ports,
    pw_unlink_ports,
)

log = get_logger("PeakMonitor")


def build_meter_node_name(target_node: str) -> str:
    """
    Generates a deterministic, collision-free PipeWire meter node name (`wave_meter_*`).
    Short targets preserve their legacy readable suffix; long hardware/UCM node names
    (e.g. Focusrite Scarlett HiFi__Mic1/Mic2/Line2__source sharing a 28-char prefix)
    append an 8-char SHA1 digest of the full target node so meters never collide.
    """
    raw = str(target_node or "")
    clean_tag = re.sub(
        r'[^a-zA-Z0-9_-]',
        '_',
        raw.replace("alsa_input.", "").replace("input.WaveController_submix_", ""),
    ).strip('_')
    if len(clean_tag) <= 28:
        return f"wave_meter_{clean_tag}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return f"wave_meter_{clean_tag[:19]}_{digest}"


def select_stereo_capture_ports(ports: list[str]) -> tuple[str | None, str | None]:
    """
    Selects (left, right) ports from a list of capture/source ports, handling:
      - standard FL/FR and _L/_R naming
      - 0-indexed pro-audio AUX0/AUX1 naming (never skipping AUX0)
      - 1-indexed _1/_2 naming
    """
    if not ports:
        return None, None
    clean_pairs = [(p, re.sub(r'^\d+\s+', '', p).strip().lower()) for p in ports]

    fl = next((p for p, c in clean_pairs if c.endswith("fl") or c.endswith("_l") or c.endswith(":capture_l")), None)
    fr = next((p for p, c in clean_pairs if c.endswith("fr") or c.endswith("_r") or c.endswith(":capture_r")), None)
    if fl or fr:
        fl = fl or ports[0]
        fr = fr or (next((p for p in ports if p != fl), fl))
        return fl, fr

    aux0 = next((p for p, c in clean_pairs if c.endswith("aux0") or c.endswith("_0")), None)
    aux1 = next((p for p, c in clean_pairs if c.endswith("aux1") or c.endswith("_1")), None)
    if aux0:
        return aux0, aux1 or (next((p for p in ports if p != aux0), aux0))

    p1 = next((p for p, c in clean_pairs if c.endswith("1")), None)
    p2 = next((p for p, c in clean_pairs if c.endswith("2")), None)
    if p1 or p2:
        p1 = p1 or ports[0]
        p2 = p2 or (next((p for p in ports if p != p1), p1))
        return p1, p2

    return ports[0], (ports[1] if len(ports) > 1 else ports[0])


def _is_loopback_ucm_source(src_name: str, src_desc: str = "") -> bool:
    """Identifies hardware loopback ALSA/UCM sources (e.g. Scarlett HiFi__Line2__source or snd-aloop)."""
    n = str(src_name or "").lower()
    d = str(src_desc or "").lower()
    if "loopback" in n or "loopback" in d or "snd_aloop" in n:
        return True
    # Focusrite / multi-channel ALSA UCM loopback nodes commonly expose HiFi__Line2__source
    if ".hifi__line" in n and "__source" in n and "mic" not in d:
        return True
    return False


def _filter_mic_candidate_ports(ports: list[str]) -> list[str]:
    """
    Prefers real physical microphone ports over hardware loopback ports and raw multi-channel
    parent nodes when ALSA UCM split HiFi__Mic*__source nodes exist on the same card.
    """
    if not ports:
        return []
    non_loopback = [p for p in ports if not _is_loopback_ucm_source(p.split(":", 1)[0])]
    pool = non_loopback or ports
    ucm_mic = [p for p in pool if ".hifi__mic" in p.lower()]
    if ucm_mic:
        # Prefer Mic2/Microphone over Instrument/Mic1 if both exist on a Scarlett Solo UCM card
        mic2 = [p for p in ucm_mic if "hifi__mic2__source" in p.lower()]
        return mic2 or ucm_mic
    return pool

class MultiChannelPeakMonitor:
    """
    Captures real-time stereo (Left and Right) audio peaks using pw-record
    with isolated node port names for physical microphones and playback audio.
    Per-channel ingestion sinks get dedicated monitor taps for isolated VU metering.
    """
    def __init__(self, pipewire_mgr=None, hardware_mgr=None):
        self.peaks = {} # {channel_id: {"left": float, "right": float}}
        self.running = False
        self.mic_proc = None
        self.sink_proc = None
        self.thread = None
        self._discovery_thread = None
        self._refresh_event = threading.Event()
        self._lock = threading.Lock()
        self.pipewire_mgr = pipewire_mgr
        self.hardware_mgr = hardware_mgr
        self._mic_last_data_time = None
        self._mic_last_signal_time = None
        self._mic_no_data_since = None
        self._mic_no_data_warning_emitted = False
        self._mic_data_seen = False
        # Per-channel isolated monitor processes and smoothed peak state
        self._channel_procs = {}  # {channel_id: subprocess.Popen}
        self._channel_proc_channels = {}  # {channel_id: int}
        self._channel_peaks = {}  # {channel_id: {"left": float, "right": float}}

    def set_pipewire_manager(self, pw_mgr):
        self.pipewire_mgr = pw_mgr

    def start(self):
        self.running = True
        self._refresh_event.clear()
        # Initial discovery before starting the loops
        self._do_refresh_discovery()

        # 1. Continuous 40 FPS real-time audio capture loop
        self.thread = threading.Thread(target=self._run_capture_loop, daemon=True)
        self.thread.start()

        # 2. Background asynchronous graph discovery & link auditing worker
        self._discovery_thread = threading.Thread(target=self._run_discovery_loop, daemon=True)
        self._discovery_thread.start()

    def trigger_refresh(self):
        """Signals the background discovery worker to immediately re-evaluate active audio channels and stream targets without blocking the capture loop."""
        self._refresh_event.set()

    def is_mic_capture_flowing(self, max_age: float = 1.5) -> bool:
        """Reports whether PCM frames recently arrived from the physical microphone source."""
        with self._lock:
            last_data_time = self._mic_last_data_time
        return last_data_time is not None and time.monotonic() - last_data_time <= max_age

    def is_mic_capture_signal_present(self, max_age: float = 1.5) -> bool:
        """Reports whether nonzero PCM samples recently arrived from the microphone."""
        with self._lock:
            last_signal_time = self._mic_last_signal_time
        return last_signal_time is not None and time.monotonic() - last_signal_time <= max_age

    def stop(self):
        self.running = False
        self._refresh_event.set()
        with self._lock:
            procs = [self.mic_proc, self.sink_proc] + list(self._channel_procs.values())
            self.mic_proc = None
            self.sink_proc = None
            self._channel_procs.clear()
            self._channel_proc_channels.clear()

        for p in procs:
            if p:
                try:
                    p.terminate()
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass

    def _discover_mic_target(self) -> tuple:
        """Finds active physical microphone target node name and channels, prioritizing default_input_device."""
        try:
            out_ports = pw_list_ports("out", with_ids=False)
            all_ports = [p for p in out_ports if p.startswith("alsa_input.") and ":capture_" in p]
            
            def_in = getattr(self.pipewire_mgr, "default_input_device", "") if self.pipewire_mgr else ""
            def_ports = []
            if isinstance(def_in, str) and def_in:
                clean_def = def_in.replace("alsa_card.", "").replace("alsa_input.", "").strip().lower()
                if clean_def:
                    def_ports = [p for p in all_ports if clean_def in p.lower()]

            elgato_ports = [p for p in all_ports if 'wave' in p.lower() or 'elgato' in p.lower()]
            usb_ports = [p for p in all_ports if 'usb' in p.lower() and p not in elgato_ports]
            other_ports = [p for p in all_ports if p not in elgato_ports and p not in usb_ports]
            
            selected = _filter_mic_candidate_ports(def_ports) or _filter_mic_candidate_ports(elgato_ports) or _filter_mic_candidate_ports(usb_ports) or _filter_mic_candidate_ports(other_ports)
            if not selected:
                return None, 1
            
            port = selected[0]
            node_name = port.split(':')[0]
            node_ports = [p for p in selected if p.split(':')[0] == node_name]
            is_mono = bool(node_ports) and all(p.lower().endswith("mono") or "mono" in p.lower() for p in node_ports)
            channels = 1 if is_mono else 2
            return node_name, channels
        except Exception:
            return None, 1

    def _discover_sink_target(self) -> str:
        """Finds active virtual mix sink or output playback device monitor target."""
        try:
            out_ports = pw_list_ports("out", with_ids=False)
            all_ports = [p for p in out_ports if ':monitor_' in p]
            
            personal_ports = [
                p for p in all_ports
                if 'personal_mix_sink' in p.lower() or 'personal_sink' in p.lower()
            ]
            if personal_ports:
                return personal_ports[0].split(':')[0]

            wc_ports = [p for p in all_ports if 'wavecontroller' in p.lower() and 'sink' in p.lower()]
            elgato_ports = [
                p for p in all_ports
                if ('wave' in p.lower() or 'elgato' in p.lower() or '0fd9' in p.lower())
                and 'wavecontroller_submix_' not in p.lower()
                and not p.lower().startswith(('wave_meter_', 'wave_mic_monitor:', 'wave_sink_monitor:'))
            ]
            other_ports = [
                p for p in all_ports
                if p not in wc_ports
                and p not in elgato_ports
                and 'source' not in p.lower()
                and 'wavecontroller_submix_' not in p.lower()
                and not p.lower().startswith(('wave_meter_', 'wave_mic_monitor:', 'wave_sink_monitor:'))
            ]
            
            selected = personal_ports or wc_ports or elgato_ports or other_ports
            if selected:
                return selected[0].split(':')[0]
        except Exception:
            pass
        return None

    def _open_pw_record(self, node_name: str, target: str = None, channels: int = 2, is_sink: bool = False):
        return open_pw_record(node_name, target=target, channels=channels, is_sink=is_sink)

    def _link_mic_monitor(self):
        """Discovers physical hardware microphone ports and links wave_mic_monitor to them directly."""
        try:
            current_links = set()
            try:
                incoming = pw_list_incoming_links(with_ids=False)
                for current_node, src_ports in incoming.items():
                    if 'wave_mic_monitor' not in current_node:
                        continue
                    for src_port in src_ports:
                        # Unlink if not an alsa_input physical hardware port or if it is a monitor port
                        if not src_port.startswith("alsa_input.") or "monitor" in src_port.lower():
                            pw_unlink_ports(src_port, current_node)
                        else:
                            current_links.add((src_port, current_node))
            except Exception:
                pass

            # 2. Discover physical alsa_input capture ports
            all_ports = [
                p for p in pw_list_ports("out", with_ids=False)
                if p.startswith("alsa_input.") and ":capture_" in p
            ]

            # Match default_input_device if configured, else prioritize USB mics / PCI
            def_in = getattr(self.pipewire_mgr, "default_input_device", "") if self.pipewire_mgr else ""
            def_ports = []
            if isinstance(def_in, str) and def_in:
                clean_def = def_in.replace("alsa_card.", "").replace("alsa_input.", "").strip().lower()
                if clean_def:
                    def_ports = [p for p in all_ports if clean_def in p.lower()]

            elgato_ports = [p for p in all_ports if 'wave' in p.lower() or 'elgato' in p.lower()]
            usb_ports = [p for p in all_ports if 'usb' in p.lower() and p not in elgato_ports]
            other_ports = [p for p in all_ports if p not in elgato_ports and p not in usb_ports]

            selected_ports = _filter_mic_candidate_ports(def_ports) or _filter_mic_candidate_ports(elgato_ports) or _filter_mic_candidate_ports(usb_ports) or _filter_mic_candidate_ports(other_ports)
            if not selected_ports:
                return

            # Restrict to a single primary physical capture node so ports from split UCM nodes never mix
            primary_node = selected_ports[0].split(':', 1)[0]
            selected_ports = [p for p in selected_ports if p.split(':', 1)[0] == primary_node]

            # Check for MONO capture (e.g. Wave XLR or Scarlett HiFi__Mic2 capture_MONO)
            mono_port = next((p for p in selected_ports if p.lower().endswith("mono") or "mono" in p.lower()), None)
            if mono_port:
                for dst_port in ('wave_mic_monitor:input_FL', 'wave_mic_monitor:input_FR', 'wave_mic_monitor:input_MONO'):
                    if (mono_port, dst_port) not in current_links:
                        pw_link_ports(mono_port, dst_port)
                return

            # Stereo capture (handles FL/FR, AUX0/AUX1, and _1/_2 cleanly)
            fl_port, fr_port = select_stereo_capture_ports(selected_ports)

            if fl_port and (fl_port, 'wave_mic_monitor:input_FL') not in current_links:
                pw_link_ports(fl_port, 'wave_mic_monitor:input_FL')
            if fr_port and (fr_port, 'wave_mic_monitor:input_FR') not in current_links:
                pw_link_ports(fr_port, 'wave_mic_monitor:input_FR')
        except Exception:
            pass

    def _link_sink_monitor(self):
        """Discovers active monitor output ports (virtual mix sinks + hardware outputs) and links wave_sink_monitor to them."""
        try:
            # 1. Discover active monitor output ports from virtual mixes and sound cards
            ports = pw_list_ports("out", with_ids=False)

            mon_fls = [p for p in ports if p.endswith(':monitor_FL')]
            mon_frs = [p for p in ports if p.endswith(':monitor_FR')]

            # Strict 1:1 invariant: prioritize WaveController_personal_Sink / WaveController_personal_mix_Sink
            # and guarantee both FL and FR come from the EXACT same sink node (never split L/R across mixes).
            primary_fl = None
            primary_fr = None

            for fl in mon_fls:
                fl_low = fl.lower()
                if 'personal_mix_sink:monitor_fl' in fl_low or 'personal_sink:monitor_fl' in fl_low:
                    primary_fl = fl
                    break
            if not primary_fl:
                for fl in mon_fls:
                    if 'wavecontroller' in fl.lower() and 'sink:monitor_fl' in fl.lower():
                        primary_fl = fl
                        break

            if primary_fl:
                target_fr = primary_fl.rsplit(':', 1)[0] + ':monitor_FR'
                if target_fr in mon_frs:
                    primary_fr = target_fr
            if not primary_fr:
                for fr in mon_frs:
                    fr_low = fr.lower()
                    if 'personal_mix_sink:monitor_fr' in fr_low or 'personal_sink:monitor_fr' in fr_low:
                        primary_fr = fr
                        break
            if not primary_fr:
                for fr in mon_frs:
                    if 'wavecontroller' in fr.lower() and 'sink:monitor_fr' in fr.lower():
                        primary_fr = fr
                        break

            # 2. Unlink any extraneous source ports from wave_sink_monitor (strict 1:1 isolation)
            existing_sink_links = set()
            try:
                incoming = pw_list_incoming_links(with_ids=False)
                for current_node, src_ports in incoming.items():
                    if 'wave_sink_monitor' not in current_node:
                        continue
                    for src_port in src_ports:
                        if current_node == 'wave_sink_monitor:input_FL' and src_port != primary_fl:
                            pw_unlink_ports(src_port, current_node)
                        elif current_node == 'wave_sink_monitor:input_FR' and src_port != primary_fr:
                            pw_unlink_ports(src_port, current_node)
                        elif 'input_mono' in current_node.lower():
                            pw_unlink_ports(src_port, current_node)
                        else:
                            existing_sink_links.add((src_port, current_node))
            except Exception:
                pass

            # 3. Check what input ports wave_sink_monitor has and establish strict 1:1 links
            in_ports = [
                p for p in pw_list_ports("in", with_ids=False)
                if p.startswith('wave_sink_monitor:')
            ]
            has_fl = any(':input_FL' in p for p in in_ports)
            has_fr = any(':input_FR' in p for p in in_ports)

            if has_fl and primary_fl and (primary_fl, 'wave_sink_monitor:input_FL') not in existing_sink_links:
                pw_link_ports(primary_fl, 'wave_sink_monitor:input_FL')
            if has_fr and primary_fr and (primary_fr, 'wave_sink_monitor:input_FR') not in existing_sink_links:
                pw_link_ports(primary_fr, 'wave_sink_monitor:input_FR')
        except Exception:
            pass

    def _drain_and_calc_peaks(self, proc, channels: int = 2):
        return drain_and_calc_peaks(proc, channels=channels)

    def _drain_mic_capture(self, proc, channels: int = 2) -> tuple[float, float, bool]:
        return drain_and_calc_peaks_with_activity(proc, channels=channels)

    def _refresh_channel_monitors(self):
        """Discovers active WaveController_Channel_* sinks and physical input sources, spawning/pruning per-channel pw-record processes."""
        if not hasattr(self, "_lock") or self._lock is None:
            self._lock = threading.Lock()
        if not hasattr(self, "_refresh_event") or self._refresh_event is None:
            self._refresh_event = threading.Event()
        if not hasattr(self, "_channel_procs"):
            self._channel_procs = {}
        if not hasattr(self, "_channel_proc_channels"):
            self._channel_proc_channels = {}
        if not hasattr(self, "_channel_peaks"):
            self._channel_peaks = {}
        if not hasattr(self, "_target_keys"):
            self._target_keys = {}
        if not hasattr(self, "_target_peaks"):
            self._target_peaks = {}
        if not hasattr(self, "peaks") or self.peaks is None:
            self.peaks = {}

        try:
            all_ports = pw_list_ports("out", with_ids=True)
        except Exception:
            return

        # Collect unique targets: target_node -> {"channels": int, "is_sink": bool, "keys": set()}
        target_map = {}

        # 1. Playback Channels (Permanent Direct Pre-Fader App Stream Monitoring or Exposed Virtual Sinks)
        if self.pipewire_mgr:
            port_meta = self.pipewire_mgr._get_active_port_metadata_map() if hasattr(self.pipewire_mgr, "_get_active_port_metadata_map") else {}
            for ch in getattr(self.pipewire_mgr, "channels", []):
                ch_id = ch.get("id", "")
                if ch.get("type") == "source" or not ch_id:
                    continue

                assigned = self.pipewire_mgr.get_assigned_apps(ch_id) if hasattr(self.pipewire_mgr, "get_assigned_apps") else []

                # 1A. Dedicated Pre-Fader Channel Virtual Ingestion Nodes (Permanent 0ms Metering)
                sink_node = f"WaveController_Channel_{ch_id}"
                has_mon = any(
                    re.sub(r'^\d+\s+', '', p).strip().startswith(
                        (f"{sink_node}:monitor_", f"{sink_node}:output_")
                    )
                    for p in all_ports
                )
                if has_mon:
                    if sink_node not in target_map:
                        target_map[sink_node] = {"channels": 2, "is_sink": True, "keys": set()}
                    target_map[sink_node]["keys"].add(ch_id)

                # 1B. Permanent Direct Pre-Fader Application Stream Monitoring (Raw App Output Ports)
                if assigned:
                    for app in assigned:
                        tokens = self.pipewire_mgr._get_match_tokens(app) if hasattr(self.pipewire_mgr, "_get_match_tokens") else set()
                        for p in all_ports:
                            clean_p = re.sub(r'^\d+\s+', '', p).strip()
                            if clean_p.startswith("output.WaveController_") or clean_p.startswith("WaveController_") or clean_p.startswith("wave_") or ":monitor_" in clean_p:
                                continue
                            if ":output_" in clean_p:
                                matches = False
                                if hasattr(self.pipewire_mgr, "_port_matches_tokens"):
                                    matches = self.pipewire_mgr._port_matches_tokens(p, tokens, port_meta)
                                else:
                                    p_low = clean_p.lower()
                                    matches = any(tok in p_low for tok in tokens if len(tok) >= 3)
                                if matches:
                                    app_node = clean_p.rsplit(":", 1)[0]
                                    if app_node not in target_map:
                                        target_map[app_node] = {"channels": 2, "is_sink": False, "keys": set(), "ports": set()}
                                    target_map[app_node].setdefault("ports", set()).add(p)
                                    target_map[app_node]["keys"].add(ch_id)
                                    target_map[app_node]["keys"].add(str(app).lower().strip())
                                    for tok in tokens:
                                        target_map[app_node]["keys"].add(str(tok).lower().strip())
                                    p_id_str = p.split()[0] if p and p.split()[0].isdigit() else None
                                    meta = (port_meta.get(p_id_str) if p_id_str else None) or port_meta.get(p) or port_meta.get(p.lower()) or port_meta.get(clean_p)
                                    if meta:
                                        bin_raw = str(meta.get("binary", "")).strip().lower()
                                        if bin_raw:
                                            bin_file = bin_raw.split("/")[-1].split("\\")[-1]
                                            target_map[app_node]["keys"].add(bin_file)
                                            target_map[app_node]["keys"].add(bin_raw)
                                        for extra_k in ("app_name", "steam_game_name", "exe_name"):
                                            extra_val = str(meta.get(extra_k, "")).strip().lower()
                                            if extra_val and extra_val not in ("chromium", "playback", "webrtc voiceengine"):
                                                target_map[app_node]["keys"].add(extra_val)

        # 2. Source Channels
        if self.pipewire_mgr:
            for ch in getattr(self.pipewire_mgr, "channels", []):
                if ch.get("type") == "source":
                    ch_id = ch.get("id", "")
                    ch_id_low = ch_id.lower()
                    ch_name_low = str(ch.get("name", "")).lower()
                    assigned_devs = [str(a).lower() for a in (self.pipewire_mgr.get_assigned_apps(ch_id) if hasattr(self.pipewire_mgr, "get_assigned_apps") else [])]

                    matched_node = None
                    is_mono = True
                    for p in all_ports:
                        clean_p = re.sub(r'^\d+\s+', '', p).strip()
                        if ":capture_" in clean_p and clean_p.startswith("alsa_input."):
                            p_low = clean_p.lower()
                            if ch_id in ("mic", "elgato_wave_xlr", "microphone") or "wave" in ch_id_low or "elgato" in ch_id_low or "xlr dock" in ch_name_low or "wave" in ch_name_low:
                                from .elgato_wave import is_elgato_audio_hint
                                if is_elgato_audio_hint(clean_p):
                                    matched_node = clean_p.rsplit(":", 1)[0]
                                    is_mono = "mono" in p_low
                                    break
                            elif "fefine" in ch_id_low or "fifine" in ch_id_low or "fefine" in ch_name_low or "fifine" in ch_name_low:
                                if "fifine" in p_low or "fefine" in p_low or "3142" in p_low:
                                    matched_node = clean_p.rsplit(":", 1)[0]
                                    is_mono = "mono" in p_low
                                    break
                            elif any(dev in p_low for dev in assigned_devs if len(dev) >= 3 and dev != "system capture"):
                                matched_node = clean_p.rsplit(":", 1)[0]
                                is_mono = "mono" in p_low
                                break
                            elif ch_id_low in p_low or (len(ch_name_low) >= 3 and ch_name_low in p_low):
                                matched_node = clean_p.rsplit(":", 1)[0]
                                is_mono = "mono" in p_low
                                break

                    if matched_node:
                        if matched_node not in target_map:
                            target_map[matched_node] = {"channels": 1 if is_mono else 2, "is_sink": False, "keys": set()}
                        target_map[matched_node]["keys"].add(ch_id)

        # 3. Direct Physical Hardware Input Device Capture
        if hasattr(self, "hardware_mgr") and self.hardware_mgr:
            clean_all_ports = [re.sub(r'^\d+\s+', '', p).strip() for p in all_ports]
            for dev_k, dev in getattr(self.hardware_mgr, "discovered_devices", {}).items():
                if dev.get("connected", True):
                    dev_sources = [s for s in dev.get("sources", []) if s.get("name")]
                    has_ucm_mic = any(".hifi__mic" in str(s.get("name", "")).lower() for s in dev_sources)
                    has_non_loopback = any(
                        not _is_loopback_ucm_source(s.get("name", ""), s.get("description", ""))
                        for s in dev_sources
                    )
                    for src in dev_sources:
                        src_name = src.get("name")
                        src_desc = src.get("description", "")
                        if not src_name:
                            continue
                        # Never let hardware loopback or raw multi-channel parent nodes pollute
                        # a device's Vocal Input Signal meter when dedicated UCM Mic sources exist.
                        if has_non_loopback and _is_loopback_ucm_source(src_name, src_desc):
                            continue
                        if has_ucm_mic and ".hifi__" not in src_name.lower():
                            continue

                        src_ports = [p.lower() for p in clean_all_ports if p.startswith(f"{src_name}:") and (":capture_" in p.lower() or ":output_" in p.lower())]
                        is_mono = ("mono" in src_name.lower()) or (
                            bool(src_ports) and all(p.endswith("_mono") or p.endswith(":capture_mono") for p in src_ports)
                        )
                        ch_cnt = 1 if is_mono else 2
                        if src_name not in target_map:
                            target_map[src_name] = {"channels": ch_cnt, "is_sink": False, "keys": set()}
                        target_map[src_name]["keys"].add(dev_k)
                        clean_k = dev_k.replace("alsa_card.", "").replace("usb-", "")
                        target_map[src_name]["keys"].add(clean_k)

        # Prune processes for targets no longer active
        with self._lock:
            for target_node in list(self._channel_procs.keys()):
                if target_node not in target_map:
                    proc = self._channel_procs.pop(target_node, None)
                    if proc:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    self._channel_proc_channels.pop(target_node, None)

            # Prune stale target peaks for targets no longer active
            for target_node in list(self._target_peaks.keys()):
                if target_node not in target_map:
                    self._target_peaks.pop(target_node, None)

            self._target_keys = {t: info["keys"] for t, info in target_map.items()}

            # For any channel in pipewire_mgr not mapped to any active target, reset its peaks immediately
            mapped_keys = set()
            for info in target_map.values():
                mapped_keys.update(info.get("keys", set()))

            if self.pipewire_mgr:
                for ch in getattr(self.pipewire_mgr, "channels", []):
                    cid = ch.get("id")
                    if cid and cid not in mapped_keys:
                        self._channel_peaks[cid] = {"left": 0.0, "right": 0.0, "peak": 0.0}
                        self.peaks[cid] = {"left": 0.0, "right": 0.0, "peak": 0.0}
                        self.peaks[f"wavecontroller_channel_{cid}"] = {"left": 0.0, "right": 0.0, "peak": 0.0}

        # Spawn processes for new unique target nodes (outside lock)
        new_nodes_spawned = False
        for target_node, info in target_map.items():
            with self._lock:
                proc = self._channel_procs.get(target_node)
                is_running = proc and proc.poll() is None
            if is_running:
                continue

            node_name = build_meter_node_name(target_node)
            new_proc = self._open_pw_record(node_name, target=target_node, channels=info["channels"], is_sink=info["is_sink"])
            if new_proc:
                new_nodes_spawned = True
                with self._lock:
                    self._channel_procs[target_node] = new_proc
                    self._channel_proc_channels[target_node] = info["channels"]
                    if target_node not in self._target_peaks:
                        self._target_peaks[target_node] = {"left": 0.0, "right": 0.0}

        if new_nodes_spawned:
            time.sleep(0.04) # Allow PipeWire adapter to register destination meter ports

        # Explicit 1:1 Patch Linking & Ingestion Audit (Sever WirePlumber fallbacks & rogue links)
        self._link_and_audit_channel_monitors(target_map, all_ports)

    def _link_and_audit_channel_monitors(self, target_map: dict, all_ports: list):
        """
        Explicitly links per-channel meters directly to their designated submix or source monitor ports,
        and severs any rogue or WirePlumber fallback links (e.g. from WaveController_personal_mix_Sink).
        """
        try:
            target_to_meter = {}
            authorized_sources = {}

            for target_node, info in target_map.items():
                node_name = build_meter_node_name(target_node)
                target_to_meter[target_node] = node_name

                src_ports = set(info.get("ports") or ())
                if not src_ports:
                    if info.get("is_sink", False):
                        for p in all_ports:
                            clean_p = re.sub(r'^\d+\s+', '', p).strip()
                            if clean_p.startswith(f"{target_node}:") and ":monitor_" in clean_p:
                                src_ports.add(p)
                    else:
                        for p in all_ports:
                            clean_p = re.sub(r'^\d+\s+', '', p).strip()
                            if clean_p.startswith(f"{target_node}:") and (":capture_" in clean_p or ":output_" in clean_p):
                                src_ports.add(p)

                authorized_sources[node_name] = src_ports

            # 1. Ingestion Audit: Check existing links and sever rogue ones
            existing_meter_links = {}
            try:
                incoming = pw_list_incoming_links(with_ids=True)
                for current_meter, raw_srcs in incoming.items():
                    if not current_meter.startswith("wave_meter_"):
                        continue
                    existing_meter_links.setdefault(current_meter, set())
                    dest_node = current_meter.split(':')[0]
                    valid_srcs = authorized_sources.get(dest_node, set())
                    valid_targets = {p.split()[0] for p in valid_srcs if p} | {
                        re.sub(r'^\d+\s+', '', p).strip() for p in valid_srcs if p
                    }
                    for raw_src in raw_srcs:
                        src_id = raw_src.split()[0] if raw_src and raw_src.split()[0].isdigit() else None
                        src_clean = re.sub(r'^\d+\s+', '', raw_src).strip()
                        src_target = src_id if src_id else src_clean
                        if raw_src not in valid_srcs and src_clean not in valid_targets and (not src_id or src_id not in valid_targets):
                            pw_unlink_ports(src_target, current_meter)
                        else:
                            existing_meter_links[current_meter].add(raw_src)
                            if src_id:
                                existing_meter_links[current_meter].add(src_id)
                            else:
                                existing_meter_links[current_meter].add(src_clean)
            except Exception:
                pass

            # 2. Establish explicit 1:1 patch links ONLY if not already established
            for target_node, info in target_map.items():
                node_name = target_to_meter.get(target_node)
                src_ports = authorized_sources.get(node_name, set())
                if not src_ports:
                    continue

                if info.get("channels", 2) == 1:
                    mono_srcs = [p for p in src_ports if "mono" in p.lower()] or list(src_ports)
                    for mono_src in mono_srcs:
                        dest_mono = f"{node_name}:input_MONO"
                        src_target = mono_src.split()[0] if mono_src and mono_src.split()[0].isdigit() else mono_src
                        if mono_src not in existing_meter_links.get(dest_mono, set()) and src_target not in existing_meter_links.get(dest_mono, set()):
                            pw_link_ports(src_target, dest_mono)
                            pw_link_ports(src_target, f"{node_name}:input_FL")
                            pw_link_ports(src_target, f"{node_name}:input_FR")
                else:
                    fl_srcs = [p for p in src_ports if p.lower().endswith("fl") or p.lower().endswith("aux0") or p.lower().endswith("_l")]
                    fr_srcs = [p for p in src_ports if p.lower().endswith("fr") or p.lower().endswith("aux1") or p.lower().endswith("_r")]
                    if not fl_srcs and not fr_srcs:
                        fl_srcs = [p for p in src_ports if p.endswith("1")]
                        fr_srcs = [p for p in src_ports if p.endswith("2")]

                    for fl_src in fl_srcs:
                        dest_fl = f"{node_name}:input_FL"
                        src_fl = fl_src.split()[0] if fl_src and fl_src.split()[0].isdigit() else fl_src
                        if fl_src not in existing_meter_links.get(dest_fl, set()) and src_fl not in existing_meter_links.get(dest_fl, set()):
                            pw_link_ports(src_fl, dest_fl)
                    for fr_src in fr_srcs:
                        dest_fr = f"{node_name}:input_FR"
                        src_fr = fr_src.split()[0] if fr_src and fr_src.split()[0].isdigit() else fr_src
                        if fr_src not in existing_meter_links.get(dest_fr, set()) and src_fr not in existing_meter_links.get(dest_fr, set()):
                            pw_link_ports(src_fr, dest_fr)
                    if not fl_srcs and not fr_srcs and src_ports:
                        for sp in src_ports:
                            dest_fl = f"{node_name}:input_FL"
                            dest_fr = f"{node_name}:input_FR"
                            sp_target = sp.split()[0] if sp and sp.split()[0].isdigit() else sp
                            if sp not in existing_meter_links.get(dest_fl, set()) and sp_target not in existing_meter_links.get(dest_fl, set()):
                                pw_link_ports(sp_target, dest_fl)
                            if sp not in existing_meter_links.get(dest_fr, set()) and sp_target not in existing_meter_links.get(dest_fr, set()):
                                pw_link_ports(sp_target, dest_fr)
        except Exception:
            pass

    def _run_discovery_loop(self):
        """Background asynchronous graph discovery worker that audits links and manages pw-record processes."""
        periodic_interval = 2.0
        triggered_min_interval = 0.12
        last_refresh_time = 0.0
        while self.running:
            triggered = self._refresh_event.wait(timeout=periodic_interval)
            if not self.running:
                break
            self._refresh_event.clear()
            min_interval = triggered_min_interval if triggered else periodic_interval
            remaining_delay = min_interval - (time.monotonic() - last_refresh_time)
            if remaining_delay > 0:
                if self._refresh_event.wait(timeout=remaining_delay):
                    self._refresh_event.clear()
                if not self.running:
                    break
            try:
                self._do_refresh_discovery()
                last_refresh_time = time.monotonic()
            except Exception:
                pass

    def _do_refresh_discovery(self):
        """Executes full PipeWire target discovery, process management, and link auditing in the background."""
        self._refresh_channel_monitors()

        curr_target, curr_ch = self._discover_mic_target()
        with self._lock:
            need_mic_restart = (curr_target != getattr(self, "mic_target", None) or not self.mic_proc or self.mic_proc.poll() is not None)
            old_mic_proc = self.mic_proc if need_mic_restart else None

        if need_mic_restart:
            if old_mic_proc:
                exit_status = old_mic_proc.poll()
                if exit_status is not None:
                    log.warning("Physical microphone capture process exited with status %s; restarting", exit_status)
                try:
                    old_mic_proc.terminate()
                except Exception:
                    pass
            new_mic_proc = (
                self._open_pw_record('wave_mic_monitor', target=curr_target, channels=curr_ch)
                if curr_target
                else None
            )
            with self._lock:
                self.mic_target = curr_target
                self.mic_channels = curr_ch
                self.mic_proc = new_mic_proc
                self._mic_last_data_time = None
                self._mic_last_signal_time = None
                self._mic_no_data_since = None
                self._mic_no_data_warning_emitted = False
                self._mic_data_seen = False

        curr_sink_target = self._discover_sink_target()
        with self._lock:
            need_sink_restart = (curr_sink_target != getattr(self, "sink_target", None) or not self.sink_proc or self.sink_proc.poll() is not None)
            old_sink_proc = self.sink_proc if need_sink_restart else None

        if need_sink_restart:
            if old_sink_proc:
                try:
                    old_sink_proc.terminate()
                except Exception:
                    pass
            new_sink_proc = self._open_pw_record('wave_sink_monitor', target=curr_sink_target, channels=2, is_sink=True)
            with self._lock:
                self.sink_target = curr_sink_target
                self.sink_proc = new_sink_proc

        self._link_mic_monitor()
        self._link_sink_monitor()

    def _run_capture_loop(self):
        """Pure real-time 40 FPS audio capture and peak calculation loop without blocking subprocess calls."""
        mic_l, mic_r = 0.0, 0.0
        sink_l, sink_r = 0.0, 0.0

        while self.running:
            if getattr(self, "_is_sleeping", False):
                time.sleep(0.1)
                continue
            try:
                with self._lock:
                    m_proc = self.mic_proc
                    m_ch = getattr(self, "mic_channels", 2)
                    s_proc = self.sink_proc
                    ch_items = list(self._channel_procs.items())

                raw_ml, raw_mr, mic_data_received, mic_signal_received = self._drain_mic_capture(
                    m_proc, channels=m_ch
                )
                if m_proc and m_proc.poll() is None:
                    now = time.monotonic()
                    if mic_data_received:
                        with self._lock:
                            self._mic_last_data_time = now
                            if mic_signal_received:
                                self._mic_last_signal_time = now
                            self._mic_no_data_since = None
                            self._mic_no_data_warning_emitted = False
                            first_data = not self._mic_data_seen
                            self._mic_data_seen = True
                        if first_data:
                            log.info("Physical microphone capture is delivering PCM frames")
                    else:
                        with self._lock:
                            if self._mic_no_data_since is None:
                                self._mic_no_data_since = now
                            stalled_for = now - self._mic_no_data_since
                            should_warn = stalled_for >= 5.0 and not self._mic_no_data_warning_emitted
                            if should_warn:
                                self._mic_no_data_warning_emitted = True
                        if should_warn:
                            log.warning(
                                "Physical microphone capture process is running but has delivered no PCM frames "
                                "for %.1f seconds; this indicates missing/stalled capture, not acoustic silence",
                                stalled_for,
                            )
                raw_sl, raw_sr = self._drain_and_calc_peaks(s_proc, channels=2)

                # Read per-channel monitor peaks for all active channel sinks
                for target_node, proc in ch_items:
                    if proc and proc.poll() is None:
                        proc_ch = self._channel_proc_channels.get(target_node, 2)
                        raw_cl, raw_cr = self._drain_and_calc_peaks(proc, channels=proc_ch)
                        cur = getattr(self, "_target_peaks", {}).get(target_node, {"left": 0.0, "right": 0.0})
                        cl = cur.get("left", 0.0)
                        cr = cur.get("right", 0.0)

                        if raw_cl > cl:
                            cl = cl + (raw_cl - cl) * 0.85
                        else:
                            cl = max(0.0, cl * 0.965 - 0.0008)

                        if raw_cr > cr:
                            cr = cr + (raw_cr - cr) * 0.85
                        else:
                            cr = max(0.0, cr * 0.965 - 0.0008)

                        val_l = 0.0 if cl < 0.002 else cl
                        val_r = 0.0 if cr < 0.002 else cr
                        peak_data = {"left": val_l, "right": val_r, "peak": max(val_l, val_r)}
                        if not hasattr(self, "_target_peaks"):
                            self._target_peaks = {}
                        self._target_peaks[target_node] = peak_data

                # Aggregate per-channel peaks across all monitored targets
                new_channel_peaks = {}
                for target_node, peak_data in getattr(self, "_target_peaks", {}).items():
                    assoc_keys = getattr(self, "_target_keys", {}).get(target_node, set())
                    for key in assoc_keys:
                        if key not in new_channel_peaks:
                            new_channel_peaks[key] = {"left": peak_data["left"], "right": peak_data["right"], "peak": peak_data["peak"]}
                        else:
                            new_channel_peaks[key]["left"] = max(new_channel_peaks[key]["left"], peak_data["left"])
                            new_channel_peaks[key]["right"] = max(new_channel_peaks[key]["right"], peak_data["right"])
                            new_channel_peaks[key]["peak"] = max(new_channel_peaks[key]["peak"], peak_data["peak"])
                    new_channel_peaks[target_node] = peak_data

                with self._lock:
                    self._channel_peaks = new_channel_peaks

                # Detect if any process exited unexpectedly and trigger background discovery
                proc_dead = any(proc and proc.poll() is not None for _, proc in ch_items)
                if proc_dead or (not m_proc or m_proc.poll() is not None) or (not s_proc or s_proc.poll() is not None):
                    self._refresh_event.set()

                # Fast attack (instant punch on rise) + smooth exponential release & graceful fade-down to 0
                if raw_ml > mic_l:
                    mic_l = mic_l + (raw_ml - mic_l) * 0.85
                else:
                    mic_l = max(0.0, mic_l * 0.965 - 0.0008)

                if raw_mr > mic_r:
                    mic_r = mic_r + (raw_mr - mic_r) * 0.85
                else:
                    mic_r = max(0.0, mic_r * 0.965 - 0.0008)

                if raw_sl > sink_l:
                    sink_l = sink_l + (raw_sl - sink_l) * 0.85
                else:
                    sink_l = max(0.0, sink_l * 0.965 - 0.0008)

                if raw_sr > sink_r:
                    sink_r = sink_r + (raw_sr - sink_r) * 0.85
                else:
                    sink_r = max(0.0, sink_r * 0.965 - 0.0008)

                m_l = 0.0 if mic_l < 0.002 else mic_l
                m_r = 0.0 if mic_r < 0.002 else mic_r
                s_l = 0.0 if sink_l < 0.002 else sink_l
                s_r = 0.0 if sink_r < 0.002 else sink_r

                with self._lock:
                    self._last_sink_peaks = {"left": s_l, "right": s_r, "peak": max(s_l, s_r)}
                    self._last_mic_peaks = {"left": m_l, "right": m_r, "peak": max(m_l, m_r)}

                    for channel_id in ["mic", "microphone", "elgato_wave_xlr", "wave_xlr", "input", "system_capture"]:
                        self.peaks[channel_id] = {"left": m_l, "right": m_r, "peak": max(m_l, m_r)}

                    personal_peak = {"left": s_l, "right": s_r, "peak": max(s_l, s_r)}
                    self.peaks["personal_mix"] = personal_peak
                    self.peaks["personal"] = personal_peak

                    if self.pipewire_mgr:
                        try:
                            mixes_list = getattr(self.pipewire_mgr, "mixes", [])
                            channels_list = getattr(self.pipewire_mgr, "channels", [])
                            ch_states = getattr(self.pipewire_mgr, "channel_states", {})
                            master_states = getattr(self.pipewire_mgr, "channel_master_states", {})
                            mx_states = getattr(self.pipewire_mgr, "mix_states", {})

                            for mix in mixes_list:
                                mix_id = mix.get("id", "")
                                if not mix_id or mix_id in ("personal", "personal_mix"):
                                    continue

                                mix_state = mx_states.get(mix_id, {})
                                if mix_state.get("muted", False):
                                    mix_peak = {"left": 0.0, "right": 0.0, "peak": 0.0}
                                    self.peaks[mix_id] = mix_peak
                                    self.peaks[mix_id.replace("_mix", "")] = mix_peak
                                    continue

                                mix_vol_frac = max(0.0, min(1.5, mix_state.get("volume", 100) / 100.0))
                                if mix_vol_frac <= 0.001:
                                    mix_peak = {"left": 0.0, "right": 0.0, "peak": 0.0}
                                    self.peaks[mix_id] = mix_peak
                                    self.peaks[mix_id.replace("_mix", "")] = mix_peak
                                    continue

                                mix_accum_l = 0.0
                                mix_accum_r = 0.0
                                for channel in channels_list:
                                    channel_id = channel.get("id", "")
                                    if not channel_id:
                                        continue
                                    state = ch_states.get(channel_id, {}).get(mix_id, {})
                                    if not state.get("enabled", True) or state.get("muted", False):
                                        continue
                                    master_state = master_states.get(channel_id, {})
                                    if master_state.get("muted", False):
                                        continue
                                    channel_scale = (
                                        max(0.0, min(1.5, state.get("volume", 80) / 100.0))
                                        * max(0.0, min(1.5, master_state.get("volume", 80) / 100.0))
                                        * mix_vol_frac
                                    )
                                    is_source = channel.get("type") == "source" or any(
                                        token in channel_id.lower()
                                        for token in ("mic", "microphone", "elgato_wave", "wave_xlr", "capture_mono")
                                    )
                                    if is_source:
                                        c_l, c_r = m_l, m_r
                                    else:
                                        channel_peak = self._channel_peaks.get(channel_id, {"left": 0.0, "right": 0.0})
                                        c_l = channel_peak.get("left", 0.0)
                                        c_r = channel_peak.get("right", 0.0)
                                    mix_accum_l = max(mix_accum_l, c_l * channel_scale)
                                    mix_accum_r = max(mix_accum_r, c_r * channel_scale)

                                mix_data = {"left": min(1.0, mix_accum_l), "right": min(1.0, mix_accum_r)}
                                mix_data["peak"] = max(mix_data["left"], mix_data["right"])
                                self.peaks[mix_id] = mix_data
                                short_name = mix_id.replace("_mix", "")
                                if short_name != mix_id:
                                    self.peaks[short_name] = mix_data
                        except Exception:
                            pass
                    else:
                        for non_personal in ["chat_mix", "chat", "mobo_mix", "mobo", "stream_mix", "stream"]:
                            self.peaks[non_personal] = {"left": 0.0, "right": 0.0, "peak": 0.0}

                    if self.pipewire_mgr:
                        for channel in getattr(self.pipewire_mgr, "channels", []):
                            channel_id = channel.get("id")
                            if not channel_id or channel.get("type") == "source":
                                continue
                            channel_peak = self._channel_peaks.get(channel_id, {"left": 0.0, "right": 0.0, "peak": 0.0})
                            self.peaks[channel_id] = channel_peak
                            self.peaks[f"wavecontroller_channel_{channel_id}"] = channel_peak
                    else:
                        for channel_id, channel_peak in self._channel_peaks.items():
                            self.peaks[channel_id] = channel_peak
                            self.peaks[f"wavecontroller_channel_{channel_id}"] = channel_peak
            except Exception:
                pass

            time.sleep(0.025) # 40 FPS

    def get_channel_stereo_peaks(self, channel_id: str) -> tuple:
        with self._lock:
            ch_low = str(channel_id).lower().strip()

            # 1. Primary Physical Microphone Channels & Source Channels
            if ch_low in ("mic", "elgato_wave_xlr", "wave_xlr", "microphone", "input", "system_capture"):
                mic_p = getattr(self, "_last_mic_peaks", {})
                if mic_p and (mic_p.get("left", 0.0) > 0.0 or mic_p.get("right", 0.0) > 0.0):
                    return mic_p.get("left", 0.0), mic_p.get("right", 0.0)

            if self.pipewire_mgr:
                for ch in getattr(self.pipewire_mgr, "channels", []):
                    if ch.get("id", "").lower() == ch_low and ch.get("type") == "source":
                        mic_p = getattr(self, "_last_mic_peaks", {})
                        if mic_p and (mic_p.get("left", 0.0) > 0.0 or mic_p.get("right", 0.0) > 0.0):
                            return mic_p.get("left", 0.0), mic_p.get("right", 0.0)

            # 2. Per-Channel Dedicated Isolated VU Meter Process Peaks
            if ch_low in self._channel_peaks:
                p = self._channel_peaks[ch_low]
                return p.get("left", 0.0), p.get("right", 0.0)

            # 3. Check assigned device tokens for source channels in _channel_peaks
            if self.pipewire_mgr:
                assigned_devs = self.pipewire_mgr.get_assigned_apps(channel_id)
                for dev in assigned_devs:
                    dev_low = str(dev).lower().strip()
                    if dev_low in self._channel_peaks:
                        p = self._channel_peaks[dev_low]
                        return p.get("left", 0.0), p.get("right", 0.0)
                    tokens = self.pipewire_mgr._get_match_tokens(dev) if hasattr(self.pipewire_mgr, "_get_match_tokens") else {dev_low}
                    for tok in tokens:
                        if tok in self._channel_peaks:
                            p = self._channel_peaks[tok]
                            return p.get("left", 0.0), p.get("right", 0.0)

            # 4. Fallback to _last_mic_peaks if source channel
            if ch_low in ("mic", "elgato_wave_xlr", "wave_xlr", "microphone", "input", "system_capture"):
                mic_p = getattr(self, "_last_mic_peaks", {})
                if mic_p:
                    return mic_p.get("left", 0.0), mic_p.get("right", 0.0)

            # Return 0.0 for quiet, unassigned, or secondary mics — Strict Zero Cross-Bleed!
            return 0.0, 0.0

    def get_app_stereo_peaks(self, app_token: str) -> tuple:
        with self._lock:
            a_low = str(app_token).lower().strip()
            if a_low in self._channel_peaks:
                p = self._channel_peaks[a_low]
                return p.get("left", 0.0), p.get("right", 0.0)
            tokens = self.pipewire_mgr._get_match_tokens(app_token) if (self.pipewire_mgr and hasattr(self.pipewire_mgr, "_get_match_tokens")) else {a_low}
            for tok in tokens:
                if tok in self._channel_peaks:
                    p = self._channel_peaks[tok]
                    return p.get("left", 0.0), p.get("right", 0.0)
            return 0.0, 0.0

    def get_channel_peak(self, channel_id: str) -> float:
        l, r = self.get_channel_stereo_peaks(channel_id)
        return max(l, r)

    def get_all_peaks(self) -> dict:
        with self._lock:
            return dict(self.peaks)

    def on_system_suspend(self):
        """Pauses peak monitor operations during system sleep."""
        self._is_sleeping = True

    def on_system_resume(self):
        """Refreshes peak monitor processes and re-links VU monitor streams after system wake."""
        self._is_sleeping = False
        self._refresh_event.set()

