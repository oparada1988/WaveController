"""
Submix & Sink Output Pipeline Manager
======================================
Dedicated manager for WaveController virtual null-sinks, matrix loopback faders,
and physical headphone DAC output routing.
Completely isolated from application discovery heuristics and microphone capture.
"""

import re
from wavecontroller.engine.graph.stream_resolver import (
    classify_stereo_playback_ports,
    deduplicate_bluez_output_ports,
    is_external_output_port,
    is_physical_output_port,
    resolve_physical_device_ports,
)
from wavecontroller.engine.config_manager import config_manager
from wavecontroller.utils.logger import get_logger
from wavecontroller.utils.pipewire_utils import (
    pw_link_ports,
    pw_list_links_map,
    pw_list_ports,
    pw_unlink_ports,
)

log = get_logger("SubmixSinkManager")

class SubmixSinkManager:
    """
    Manages virtual mix sinks (Personal Mix, Stream Mix), submix loopback processes,
    and bridges to physical DAC / headphone hardware outputs.
    """
    def __init__(self, pipewire_mgr=None):
        self.pipewire_mgr = pipewire_mgr

    def sync_physical_output_routing(self, mixes: list, mix_id: str = None, out_ports: list = None, in_ports: list = None, 
                                     get_mix_mute_fn = None, links_map: dict = None):
        """
        Routes WaveController Sink mixes (Personal Mix, etc.) to physical output DAC / headphones.
        """
        if out_ports is None:
            out_ports = pw_list_ports("out", with_ids=True)
        if in_ports is None:
            in_ports = pw_list_ports("in", with_ids=True)

        clean_out_ports = {re.sub(r"^\d+\s+", "", p).strip() for p in out_ports}
        clean_in_ports = [re.sub(r"^\d+\s+", "", p).strip() for p in in_ports]

        if links_map is None:
            links_map = pw_list_links_map()

        mixes_to_sync = [m for m in mixes if mix_id is None or m["id"] == mix_id]

        for m in mixes_to_sync:
            m_id = m["id"]
            m_type = m.get("type", "source")

            is_personal = m_id in ("personal", "personal_mix") or (m_type == "sink" and "personal" in m_id)
            if is_personal:
                target_dev = m.get("target_device") or getattr(self.pipewire_mgr, "selected_monitor_device", None) or config_manager.get("default_output_device", "") or "default"
                if not target_dev or "wavecontroller" in str(target_dev).lower():
                    target_dev = config_manager.get("default_output_device", "") or "default"
                    if "wavecontroller" in str(target_dev).lower():
                        target_dev = "default"
                m["target_device"] = target_dev
            else:
                target_dev = m.get("target_device", "none")

            if m_type != "sink" and not is_personal:
                continue

            mon_fl = f"WaveController_{m_id}_Sink:monitor_FL"
            mon_fr = f"WaveController_{m_id}_Sink:monitor_FR"

            is_mix_muted = get_mix_mute_fn(m_id) if callable(get_mix_mute_fn) else False
            desired_fl = set()
            desired_fr = set()

            if target_dev and target_dev != "none" and not is_mix_muted:
                desired_fl, desired_fr = resolve_physical_device_ports(target_dev, clean_in_ports)
                
                # Resilient fallback for Personal Mix to ensure headphones are NEVER left unlinked
                if is_personal and (not desired_fl or not desired_fr) and target_dev != "none":
                    phys_playback_ports = deduplicate_bluez_output_ports(
                        [p for p in clean_in_ports if is_physical_output_port(p) and ":playback_" in p]
                    )
                    wave_ports = [p for p in phys_playback_ports if "wave" in p.lower() or "elgato" in p.lower()]
                    alsa_ports = [p for p in phys_playback_ports if p.startswith("alsa_output.")]
                    candidate_ports = wave_ports or alsa_ports or phys_playback_ports
                    if candidate_ports:
                        first_node = candidate_ports[0].rsplit(":", 1)[0]
                        node_ports = [p for p in candidate_ports if p.startswith(f"{first_node}:")]
                        fb_fl, fb_fr = classify_stereo_playback_ports(node_ports)
                        if not desired_fl:
                            desired_fl.update(fb_fl)
                        if not desired_fr:
                            desired_fr.update(fb_fr)

            # Reconcile FL links
            raw_fl_links = links_map.get(mon_fl, set())
            clean_fl_links = {re.sub(r"^\d+\s+", "", d).strip() for d in raw_fl_links if not d.isdigit()}
            for linked_dest in list(clean_fl_links):
                if is_external_output_port(linked_dest) and linked_dest not in desired_fl:
                    pw_unlink_ports(mon_fl, linked_dest)
            if mon_fl in clean_out_ports:
                for dest in desired_fl:
                    if dest not in clean_fl_links:
                        pw_link_ports(mon_fl, dest)

            # Reconcile FR links
            raw_fr_links = links_map.get(mon_fr, set())
            clean_fr_links = {re.sub(r"^\d+\s+", "", d).strip() for d in raw_fr_links if not d.isdigit()}
            for linked_dest in list(clean_fr_links):
                if is_external_output_port(linked_dest) and linked_dest not in desired_fr:
                    pw_unlink_ports(mon_fr, linked_dest)
            if mon_fr in clean_out_ports:
                for dest in desired_fr:
                    if dest not in clean_fr_links:
                        pw_link_ports(mon_fr, dest)
