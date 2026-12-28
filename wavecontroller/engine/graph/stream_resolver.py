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

PHYSICAL_OUTPUT_PREFIXES = ("alsa_output.", "bluez_output.")
PHYSICAL_INPUT_PREFIXES = ("alsa_input.", "bluez_input.")
_NON_EXTERNAL_NODE_PREFIXES = (
    "wavecontroller_",
    "output.wavecontroller_",
    "input.wavecontroller_",
    "wave_",
    "output.wave_",
    "input.wave_",
    "bluez_output_internal.",
    "bluez_input_internal.",
    "bluez_capture_internal.",
    "v4l2_",
    "libcamera_",
    "ee_soe_",
    "ee_sie_",
    "auto_null",
    "dummy-driver",
    "freewheel-driver",
    "midi-bridge",
)
_BLUEZ_OUTPUT_NODE_RE = re.compile(
    r"^bluez_output\.([0-9a-f]{2}(?:[:_][0-9a-f]{2}){5})(?:\.(.+))?$",
    re.IGNORECASE,
)


def is_physical_output_port(port_or_node: str) -> bool:
    """Returns True for public physical playback nodes/ports (ALSA and BlueZ), excluding internal loopbacks."""
    s = str(port_or_node or "").strip()
    if not s or s.startswith("bluez_output_internal."):
        return False
    return s.startswith(PHYSICAL_OUTPUT_PREFIXES)


def deduplicate_bluez_output_ports(ports: list) -> list:
    """
    PipeWire 1.4+ / WirePlumber smart-loopback exposes TWO `bluez_output.*` nodes per headset:
      1. `bluez_output.XX:XX:XX:XX:XX:XX` (colon-separated, public `Audio/Sink` smart-loopback)
      2. `bluez_output.XX_XX_XX_XX_XX_XX.1` (underscore + `.N`, `Audio/Sink/Internal` target)
    When both exist for the same MAC, return ONLY the public colon-separated smart-loopback ports
    to guarantee strict 1:1 routing with zero duplicate signal summing.
    Legacy PipeWire setups that only expose `.a2dp-sink` / `.1` continue to work untouched.
    """
    if not ports:
        return []

    public_macs = set()
    parsed = []
    for p in ports:
        node = p.rsplit(":", 1)[0] if ":" in p else p
        m = _BLUEZ_OUTPUT_NODE_RE.match(node)
        if m:
            mac_raw = m.group(1)
            suffix = m.group(2)
            mac_canon = mac_raw.lower().replace(":", "_")
            is_public_loopback = (":" in mac_raw) and not suffix
            if is_public_loopback:
                public_macs.add(mac_canon)
            parsed.append((p, mac_canon, is_public_loopback))
        else:
            parsed.append((p, None, True))

    if not public_macs:
        return list(ports)

    return [
        p for (p, mac_canon, is_public_loopback) in parsed
        if mac_canon is None or mac_canon not in public_macs or is_public_loopback
    ]


def is_physical_input_port(port_or_node: str) -> bool:
    """Returns True for public physical capture nodes/ports (ALSA and BlueZ), excluding internal loopbacks."""
    s = str(port_or_node or "").strip()
    if not s or s.startswith("bluez_input_internal."):
        return False
    return s.startswith(PHYSICAL_INPUT_PREFIXES)


def is_external_output_port(port_or_node: str) -> bool:
    """
    Returns True for public external output sinks — both physical hardware (ALSA/BlueZ)
    and external virtual PipeWire sinks (e.g. Easy Effects Sink, JamesDSP, filter-chain sinks).
    Strictly excludes WaveController nodes, internal loopbacks, and recording streams (`:input_*`).
    """
    s = str(port_or_node or "").strip()
    if not s:
        return False
    if is_physical_output_port(s):
        return True
    s_low = s.lower()
    node_low = s_low.rsplit(":", 1)[0] if ":" in s_low else s_low
    if not node_low or "wavecontroller" in node_low or node_low.startswith(_NON_EXTERNAL_NODE_PREFIXES):
        return False
    if ":" in s_low:
        return ":playback_" in s_low
    return True


def is_external_input_port(port_or_node: str) -> bool:
    """
    Returns True for public external input sources — both physical hardware (ALSA/BlueZ)
    and external virtual PipeWire sources (e.g. Easy Effects Source, RNNoise virtual mics).
    Strictly excludes WaveController nodes, sink monitors (`:monitor_*`), internal loopbacks, and cameras.
    """
    s = str(port_or_node or "").strip()
    if not s:
        return False
    if is_physical_input_port(s):
        return True
    s_low = s.lower()
    if ":monitor_" in s_low:
        return False
    node_low = s_low.rsplit(":", 1)[0] if ":" in s_low else s_low
    if not node_low or "wavecontroller" in node_low or node_low.startswith(_NON_EXTERNAL_NODE_PREFIXES):
        return False
    if ":" in s_low:
        return ":capture_" in s_low
    return True


def normalize_device_target(target_device: str) -> str:
    """Strips ALSA/BlueZ card, sink, and source prefixes from a device identifier."""
    s = str(target_device or "").strip().lower()
    for prefix in (
        "alsa_card.",
        "alsa_output.",
        "alsa_input.",
        "bluez_card.",
        "bluez_output.",
        "bluez_input.",
    ):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return s.strip()


def device_target_matches(target_device: str, candidate: str) -> bool:
    """Case- and MAC-separator-insensitive target matcher (handles BlueZ '_' vs ':' addresses)."""
    clean_t = normalize_device_target(target_device)
    if not clean_t or clean_t in ("default", "none"):
        return False
    cand_low = str(candidate or "").strip().lower()
    if clean_t in cand_low:
        return True
    return clean_t.replace(":", "_") in cand_low.replace(":", "_")


def classify_stereo_playback_ports(ports: list) -> tuple:
    """
    Classifies a list of physical playback ports into `(desired_fl, desired_fr)` sets.
    Supports standard stereo (`playback_FL`/`playback_FR`, `_L`/`_R`),
    Pro Audio / multi-channel AUX (`playback_AUX0`/`playback_AUX1` or 1-indexed `AUX1`/`AUX2`),
    numeric playback indices (`playback_0`/`playback_1` or `playback_1`/`playback_2`),
    and mono-only physical outputs (`playback_MONO`).
    """
    desired_fl = set()
    desired_fr = set()
    if not ports:
        return desired_fl, desired_fr

    # Detect 0-indexed vs 1-indexed numbering per node prefix so multi-device lists stay accurate
    # Use rsplit(":", 1) so colon-containing Bluetooth MAC node names (bluez_output.00:A4:...) stay intact.
    by_node: dict[str, list[str]] = {}
    for p in ports:
        node_key = p.rsplit(":", 1)[0] if ":" in p else ""
        by_node.setdefault(node_key, []).append(p)

    for node_ports in by_node.values():
        suffixes = [p.rsplit(":", 1)[-1].lower() if ":" in p else p.lower() for p in node_ports]
        has_aux0 = any(s.endswith("_aux0") or s == "aux0" for s in suffixes)
        has_zero_num = any(s == "playback_0" or s.endswith("_0") for s in suffixes)
        mono_ports = []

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
            elif suffix == "playback_mono" or suffix.endswith("_mono"):
                mono_ports.append(p)

        if mono_ports and not desired_fl and not desired_fr:
            for p in mono_ports:
                desired_fl.add(p)
                desired_fr.add(p)

    return desired_fl, desired_fr


def resolve_physical_device_ports(target_device: str, in_ports: list = None) -> tuple:
    """
    Resolves human-readable device names (e.g. 'Elgato Wave XLR Analog Stereo'),
    ALSA device strings, or Bluetooth card IDs (e.g. 'bluez_card.00_A4_1C_17_2D_6B')
    to their corresponding physical playback ports.
    Returns (desired_fl_set, desired_fr_set).
    """
    if in_ports is None:
        in_ports = pw_list_ports("in", with_ids=True)

    clean_in_ports = [re.sub(r"^\d+\s+", "", p).strip() for p in in_ports]
    if not target_device or target_device == "none":
        return set(), set()

    clean_in_ports = deduplicate_bluez_output_ports(clean_in_ports)

    clean_target = normalize_device_target(target_device)
    is_default_request = clean_target in ("default", "none") or "wavecontroller" in clean_target
    if is_default_request:
        wave_ports = [
            p for p in clean_in_ports
            if ("wave" in p.lower() or "elgato" in p.lower())
            and ":playback_" in p
            and is_physical_output_port(p)
        ]
        if wave_ports:
            clean_target = normalize_device_target(wave_ports[0].rsplit(":", 1)[0])
        else:
            first_phys = [
                p.rsplit(":", 1)[0] for p in clean_in_ports
                if is_physical_output_port(p) and ":playback_" in p
            ]
            if first_phys:
                clean_target = normalize_device_target(first_phys[0])

    dev_tokens = get_match_tokens(clean_target) if clean_target else set()

    matched_ports = []
    for p in clean_in_ports:
        if p.startswith("WaveController_") or p.startswith("output.WaveController_") or p.startswith("input.WaveController_"):
            continue
        if ":playback_" not in p or not is_physical_output_port(p):
            continue

        matched = False
        if clean_target and clean_target != "default":
            if device_target_matches(clean_target, p):
                matched = True
            elif dev_tokens and port_matches_tokens(p, dev_tokens):
                matched = True
        elif clean_target == "default":
            first_phys = [
                p_clean.rsplit(":", 1)[0] for p_clean in clean_in_ports
                if is_physical_output_port(p_clean) and ":playback_" in p_clean
            ]
            if first_phys and p.startswith(f"{first_phys[0]}:"):
                matched = True

        if matched:
            matched_ports.append(p)

    # Explicit non-default virtual sink target (e.g. Easy Effects Sink, JamesDSP, filter-chain Audio/Sink).
    # Default/fallback routing remains strictly physical ALSA/BlueZ hardware above.
    if not matched_ports and not is_default_request and clean_target and clean_target != "default":
        for p in clean_in_ports:
            if ":playback_" not in p or is_physical_output_port(p) or not is_external_output_port(p):
                continue
            if device_target_matches(clean_target, p) or (dev_tokens and port_matches_tokens(p, dev_tokens)):
                matched_ports.append(p)

    return classify_stereo_playback_ports(matched_ports)
