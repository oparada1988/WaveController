"""
Stream Resolver & Multi-Instance Router
========================================
Dedicated routing resolver for handling multi-stream processes (Chromium, Electron, multi-tab browsers)
and robust token-based physical device target matching.
Maintains 100% architectural isolation from core volume, mute, and state loops.
"""

import re
from wavecontroller.engine.graph.process_classifier import get_match_tokens, port_matches_tokens
from wavecontroller.utils.pipewire_utils import pw_list_ports

def classify_stereo_playback_ports(ports: list) -> tuple:
    """
    Classifies a list of physical playback ports into `(desired_fl, desired_fr)` sets.
    Supports standard stereo (`playback_FL`/`playback_FR`, `_L`/`_R`),
    Pro Audio / multi-channel AUX (`playback_AUX0`/`playback_AUX1` or 1-indexed `AUX1`/`AUX2`),
    and numeric playback indices (`playback_0`/`playback_1` or `playback_1`/`playback_2`).
    """
    desired_fl = set()
    desired_fr = set()
    if not ports:
        return desired_fl, desired_fr

    # Detect 0-indexed vs 1-indexed numbering per node prefix so multi-device lists stay accurate
    by_node: dict[str, list[str]] = {}
    for p in ports:
        node_key = p.split(":")[0] if ":" in p else ""
        by_node.setdefault(node_key, []).append(p)

    for node_ports in by_node.values():
        suffixes = [p.split(":")[-1].lower() if ":" in p else p.lower() for p in node_ports]
        has_aux0 = any(s.endswith("_aux0") or s == "aux0" for s in suffixes)
        has_zero_num = any(s == "playback_0" or s.endswith("_0") for s in suffixes)

        for p, suffix in zip(node_ports, suffixes):
            if "_fl" in suffix or suffix.endswith("_l"):
                desired_fl.add(p)
            elif "_fr" in suffix or suffix.endswith("_r"):
                desired_fr.add(p)
            elif suffix.endswith("_aux0") or suffix == "aux0":
                desired_fl.add(p)
            elif suffix.endswith("_aux1") or suffix == "aux1":
                if has_aux0:
                    desired_fr.add(p)
                else:
                    desired_fl.add(p)
            elif (suffix.endswith("_aux2") or suffix == "aux2") and not has_aux0:
                desired_fr.add(p)
            elif has_zero_num and (suffix == "playback_0" or suffix.endswith("_0")):
                desired_fl.add(p)
            elif has_zero_num and (suffix == "playback_1" or suffix.endswith("_1")):
                desired_fr.add(p)
            elif not has_zero_num and suffix.endswith("_1"):
                desired_fl.add(p)
            elif not has_zero_num and suffix.endswith("_2"):
                desired_fr.add(p)

    return desired_fl, desired_fr


def resolve_physical_device_ports(target_device: str, in_ports: list = None) -> tuple:
    """
    Resolves human-readable device names (e.g. 'Elgato Wave XLR Analog Stereo')
    or ALSA device strings to their corresponding physical playback ports.
    Returns (desired_fl_set, desired_fr_set).
    """
    if in_ports is None:
        in_ports = pw_list_ports("in", with_ids=True)

    clean_in_ports = [re.sub(r"^\d+\s+", "", p).strip() for p in in_ports]
    if not target_device or target_device == "none":
        return set(), set()

    clean_target = str(target_device).replace("alsa_card.", "").replace("alsa_output.", "").replace("alsa_input.", "").strip().lower()
    if clean_target in ("default", "none") or "wavecontroller" in clean_target:
        wave_ports = [p for p in clean_in_ports if ("wave" in p.lower() or "elgato" in p.lower()) and ":playback_" in p and p.startswith("alsa_output.")]
        if wave_ports:
            clean_target = wave_ports[0].split(":")[0].replace("alsa_output.", "").strip().lower()
        else:
            first_alsa = [p.split(":")[0] for p in clean_in_ports if p.startswith("alsa_output.") and ":playback_" in p]
            if first_alsa:
                clean_target = first_alsa[0].replace("alsa_output.", "").strip().lower()

    dev_tokens = get_match_tokens(clean_target) if clean_target else set()

    matched_ports = []
    for p in clean_in_ports:
        if p.startswith("WaveController_") or p.startswith("output.WaveController_") or p.startswith("input.WaveController_"):
            continue
        if ":playback_" not in p or not p.startswith("alsa_output."):
            continue

        p_low = p.lower()
        matched = False
        if clean_target and clean_target != "default":
            if clean_target in p_low:
                matched = True
            elif dev_tokens and port_matches_tokens(p, dev_tokens):
                matched = True
        elif clean_target == "default":
            first_alsa = [p_clean.split(":")[0] for p_clean in clean_in_ports if p_clean.startswith("alsa_output.") and ":playback_" in p_clean]
            if first_alsa and p.startswith(f"{first_alsa[0]}:"):
                matched = True

        if matched:
            matched_ports.append(p)

    return classify_stereo_playback_ports(matched_ports)
