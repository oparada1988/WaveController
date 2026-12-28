"""
Microphone & Physical Source Ingestion Manager
===============================================
Dedicated manager for physical microphone inputs (Elgato Wave XLR, USB microphones, ALSA capture).
Completely isolated from desktop application playback streams and loopback matrices.
"""

import json
import subprocess
from wavecontroller.utils.logger import get_logger
from wavecontroller.utils.pipewire_utils import pw_get_metadata, safe_pw_dump

log = get_logger("MicrophoneSourceManager")

class MicrophoneSourceManager:
    """
    Manages physical microphone capture ports, hardware input discovery,
    and voice stream feeding into Chat Mix (Virtual Input) and Personal Mix (Sidetone).
    """
    def __init__(self, pipewire_mgr=None, hardware_mgr=None):
        pass

    def get_system_source_status(self) -> tuple:
        """Queries system default audio source volume and mute status (native PipeWire first, wpctl fallback)."""
        try:
            from wavecontroller.engine.pw_control_client import pw_control
            if pw_control.is_connected():
                raw_def = pw_get_metadata("default", 0, "default.audio.source", timeout=1.0)
                target_name = None
                if raw_def:
                    try:
                        parsed = json.loads(raw_def)
                        if isinstance(parsed, dict):
                            target_name = parsed.get("name")
                    except Exception:
                        target_name = str(raw_def).strip()
                if target_name:
                    for obj in safe_pw_dump(timeout=2):
                        if not isinstance(obj, dict) or obj.get("type") != "PipeWire:Interface:Node":
                            continue
                        info = obj.get("info") or {}
                        props = info.get("props") or {}
                        if props.get("node.name") != target_name:
                            continue
                        params_props = (info.get("params") or {}).get("Props") or []
                        for p in params_props:
                            if not isinstance(p, dict):
                                continue
                            cvols = p.get("channelVolumes")
                            if isinstance(cvols, list) and cvols:
                                avg_cubic = sum(max(0.0, float(v)) for v in cvols) / len(cvols)
                                vol = int(round((avg_cubic ** (1.0 / 3.0)) * 100.0))
                                muted = bool(p.get("mute", False))
                                return vol, muted
                            if "volume" in p and p.get("volume") is not None:
                                v_raw = max(0.0, float(p["volume"]))
                                vol = int(round((v_raw ** (1.0 / 3.0)) * 100.0))
                                muted = bool(p.get("mute", False))
                                return vol, muted
        except Exception:
            pass

        try:
            out = subprocess.check_output(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"], text=True, stderr=subprocess.DEVNULL, timeout=3).strip()
            parts = out.split()
            if len(parts) >= 2:
                vol = int(round(float(parts[1]) * 100))
                muted = "[MUTED]" in out
                return vol, muted
        except Exception:
            pass
        return None, None
