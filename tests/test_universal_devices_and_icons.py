"""
Offline unit tests for universal USB/PCI/Bluetooth routing, universal PeakMonitor
case-normalized isolated metering, non-destructive secondary device removal,
expanded Elgato Wave profiles, and symbolic sidebar SVG icons.

Strictly offline — zero live PipeWire, USB hardware, or network calls.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from wavecontroller.engine import peak_monitor as pm
from wavecontroller.engine import pipewire_manager as pwm
from wavecontroller.engine.elgato_wave import (
    ELGATO_PROFILES,
    ELGATO_SYMBOLIC_ICONS,
    ElgatoWaveFxMk2Device,
    MK2_FLAG_PHANTOM,
    MK2_SETTINGS_LEN,
    PROFILE_WAVE_1,
    PROFILE_WAVE_3,
    PROFILE_WAVE_3_MK2,
    PROFILE_WAVE_NEO,
    PROFILE_WAVE_XLR_PRO,
    identify_elgato_profile,
    identify_elgato_symbolic_icon,
)
from wavecontroller.engine.graph.stream_resolver import (
    device_target_matches,
    is_physical_input_port,
    is_physical_output_port,
    resolve_physical_device_ports,
)
from wavecontroller.engine.routing.sink_manager import SubmixSinkManager


def test_bluetooth_card_target_resolves_colon_sink_and_excludes_internal_loopback():
    in_ports = [
        "101 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo:playback_FL",
        "102 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo:playback_FR",
        "290 bluez_output.00:A4:1C:17:2D:6B:playback_FL",
        "291 bluez_output.00:A4:1C:17:2D:6B:playback_FR",
        "292 bluez_output_internal.00_A4_1C_17_2D_6B.1:playback_MONO",
    ]
    assert is_physical_output_port("bluez_output.00:A4:1C:17:2D:6B:playback_FL")
    assert not is_physical_output_port("bluez_output_internal.00_A4_1C_17_2D_6B.1:playback_MONO")
    assert is_physical_input_port("bluez_input.00:A4:1C:17:2D:6B:capture_MONO")
    assert not is_physical_input_port("bluez_input_internal.00_A4_1C_17_2D_6B.0:capture_MONO")
    assert device_target_matches("bluez_card.00_A4_1C_17_2D_6B", "bluez_output.00:A4:1C:17:2D:6B:playback_FL")

    fl, fr = resolve_physical_device_ports("bluez_card.00_A4_1C_17_2D_6B", in_ports)
    assert fl == {"bluez_output.00:A4:1C:17:2D:6B:playback_FL"}
    assert fr == {"bluez_output.00:A4:1C:17:2D:6B:playback_FR"}


def test_bluetooth_mono_only_sink_routes_both_channels_cleanly():
    in_ports = [
        "310 bluez_output.11:22:33:44:55:66:playback_MONO",
        "311 bluez_output_internal.11_22_33_44_55_66.1:playback_MONO",
    ]
    fl, fr = resolve_physical_device_ports("bluez_card.11_22_33_44_55_66", in_ports)
    assert fl == {"bluez_output.11:22:33:44:55:66:playback_MONO"}
    assert fr == {"bluez_output.11:22:33:44:55:66:playback_MONO"}


def test_sink_manager_links_and_unlinks_bluetooth_outputs():
    sm = SubmixSinkManager(pipewire_mgr=None)
    mixes = [
        {"id": "obs_mix", "type": "sink", "target_device": "bluez_card.00_A4_1C_17_2D_6B"},
    ]
    out_ports = [
        "84 WaveController_obs_mix_Sink:monitor_FL",
        "85 WaveController_obs_mix_Sink:monitor_FR",
    ]
    in_ports = [
        "290 bluez_output.00:A4:1C:17:2D:6B:playback_FL",
        "291 bluez_output.00:A4:1C:17:2D:6B:playback_FR",
    ]

    linked = []
    unlinked = []
    with mock.patch("wavecontroller.engine.routing.sink_manager.pw_link_ports", side_effect=lambda s, d: linked.append((s, d))), \
         mock.patch("wavecontroller.engine.routing.sink_manager.pw_unlink_ports", side_effect=lambda s, d: unlinked.append((s, d))):
        sm.sync_physical_output_routing(
            mixes=mixes,
            out_ports=out_ports,
            in_ports=in_ports,
            get_mix_mute_fn=lambda _m: False,
            links_map={},
        )
    assert ("WaveController_obs_mix_Sink:monitor_FL", "bluez_output.00:A4:1C:17:2D:6B:playback_FL") in linked
    assert ("WaveController_obs_mix_Sink:monitor_FR", "bluez_output.00:A4:1C:17:2D:6B:playback_FR") in linked
    assert unlinked == []

    # Switching target_device to "none" must unlink the Bluetooth output cleanly
    mixes[0]["target_device"] = "none"
    existing = {
        "WaveController_obs_mix_Sink:monitor_FL": {"bluez_output.00:A4:1C:17:2D:6B:playback_FL"},
        "WaveController_obs_mix_Sink:monitor_FR": {"bluez_output.00:A4:1C:17:2D:6B:playback_FR"},
    }
    with mock.patch("wavecontroller.engine.routing.sink_manager.pw_link_ports", side_effect=lambda s, d: linked.append((s, d))), \
         mock.patch("wavecontroller.engine.routing.sink_manager.pw_unlink_ports", side_effect=lambda s, d: unlinked.append((s, d))):
        sm.sync_physical_output_routing(
            mixes=mixes,
            out_ports=out_ports,
            in_ports=in_ports,
            get_mix_mute_fn=lambda _m: False,
            links_map=existing,
        )
    assert ("WaveController_obs_mix_Sink:monitor_FL", "bluez_output.00:A4:1C:17:2D:6B:playback_FL") in unlinked
    assert ("WaveController_obs_mix_Sink:monitor_FR", "bluez_output.00:A4:1C:17:2D:6B:playback_FR") in unlinked


def test_peak_monitor_universal_usb_devices_case_insensitive_and_strictly_isolated():
    """
    Verifies that ANY USB microphone with mixed-case device_key or node.name (Fifine,
    Blue Yeti, Shure MV7, Focusrite, etc.) stores normalized lowercase keys, reports live
    isolated Vocal Input Signal peaks, and NEVER suffers cross-bleed from the primary mic.
    """
    mon = pm.MultiChannelPeakMonitor.__new__(pm.MultiChannelPeakMonitor)
    mon._lock = threading.Lock()
    mon._refresh_event = threading.Event()
    mon._channel_procs = {}
    mon._channel_proc_channels = {}
    mon._channel_peaks = {}
    mon._target_keys = {}
    mon._target_peaks = {}
    mon._last_mic_peaks = {"left": 0.92, "right": 0.92, "peak": 0.92}  # Loud primary Elgato mic
    mon.peaks = {}
    mon.pipewire_mgr = mock.Mock()
    mon.pipewire_mgr.channels = [
        {"id": "mic", "type": "source", "name": "Elgato Wave XLR Dock MK.2"},
        {"id": "yeti_mic", "type": "source", "name": "Blue Yeti"},
    ]
    mon.pipewire_mgr.get_assigned_apps.side_effect = lambda cid: (
        ["usb-Elgato_Wave_XLR_Dock_MK.2-00"] if cid == "mic" else ["usb-Blue_Microphones_Yeti_Stereo_Microphone-00"]
    )
    mon.pipewire_mgr.is_channel_sink_exposed.return_value = False
    mon.pipewire_mgr._get_match_tokens = lambda s: {str(s).lower()}

    fifine_src = "alsa_input.usb-3142_fifine_Microphone-00.analog-stereo"
    yeti_src = "alsa_input.usb-Blue_Microphones_Yeti_Stereo_Microphone-00.analog-stereo"
    bt_src = "bluez_input.00:A4:1C:17:2D:6B"

    hw_mgr = mock.Mock()
    hw_mgr.is_bluetooth_hfp_active.return_value = False
    hw_mgr.discovered_devices = {
        "usb-3142_fifine_Microphone-00": {
            "connected": True,
            "sources": [{"id": 273, "name": fifine_src, "description": "fifine Microphone Analog Stereo"}],
        },
        "usb-Blue_Microphones_Yeti_Stereo_Microphone-00": {
            "connected": True,
            "sources": [{"id": 301, "name": yeti_src, "description": "Blue Yeti Stereo Microphone"}],
        },
        "bluez_card.00_A4_1C_17_2D_6B": {
            "connected": True,
            "sources": [{"id": 284, "name": bt_src, "description": "WH-CH720N"}],
        },
    }
    mon.hardware_mgr = hw_mgr

    spawned_targets = []

    def fake_open(node_name, target=None, channels=2, is_sink=False):
        spawned_targets.append(target)
        proc = mock.Mock()
        proc.poll.return_value = None
        return proc

    mon._open_pw_record = fake_open
    mon._link_and_audit_channel_monitors = mock.Mock()

    all_ports = [
        f"273 {fifine_src}:capture_FL",
        f"274 {fifine_src}:capture_FR",
        f"301 {yeti_src}:capture_FL",
        f"302 {yeti_src}:capture_FR",
        f"284 {bt_src}:capture_MONO",
    ]
    with mock.patch("wavecontroller.engine.peak_monitor.pw_list_ports", return_value=all_ports), \
         mock.patch("wavecontroller.engine.peak_monitor.time.sleep"):
        mon._refresh_channel_monitors()

    # Both generic USB mics are metered; unassigned Bluetooth headset mic is NOT captured (keeps A2DP stereo!)
    assert fifine_src in spawned_targets
    assert yeti_src in spawned_targets
    assert bt_src not in spawned_targets

    # Simulate live capture peaks (Fifine active at 0.55, Blue Yeti silent at 0.0)
    mon._target_peaks = {
        fifine_src: {"left": 0.55, "right": 0.51, "peak": 0.55},
        yeti_src: {"left": 0.0, "right": 0.0, "peak": 0.0},
    }
    new_channel_peaks = {}
    for target_node, peak_data in mon._target_peaks.items():
        for key in mon._target_keys.get(target_node, set()):
            new_channel_peaks[str(key).lower().strip()] = dict(peak_data)
        new_channel_peaks[target_node.lower().strip()] = dict(peak_data)
    mon._channel_peaks = new_channel_peaks

    # Mixed-case device_key AND node.name lookups MUST work for EVERY USB microphone!
    assert mon.get_channel_peak("usb-3142_fifine_Microphone-00") == 0.55
    assert mon.get_channel_peak(fifine_src) == 0.55
    assert mon.get_channel_peak("3142_fifine_Microphone-00") == 0.55

    # Quiet secondary USB mic channel MUST report 0.0 — zero cross-bleed from primary 0.92 Elgato mic!
    assert mon.get_channel_peak("yeti_mic") == 0.0
    assert mon.get_channel_peak("usb-Blue_Microphones_Yeti_Stereo_Microphone-00") == 0.0
    assert mon.get_channel_peak(yeti_src) == 0.0

    # Primary Elgato mic alias still reads _last_mic_peaks fallback cleanly
    assert mon.get_channel_peak("mic") == 0.92


def test_removing_secondary_device_preserves_custom_mixes():
    mgr = pwm.PipeWireManager.__new__(pwm.PipeWireManager)
    mgr._lock = threading.RLock()
    mgr.channels = [
        {"id": "mic", "name": "Elgato Wave XLR Dock MK.2", "type": "source"},
        {"id": "spotify", "name": "Spotify", "type": "app"},
    ]
    mgr.assigned_apps = {
        "mic": ["Elgato Wave XLR Dock MK.2", "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2-00"],
        "spotify": ["Spotify"],
    }
    mgr.mixes = [
        {"id": "personal_mix", "name": "Personal Mix", "type": "sink", "target_device": "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2-00"},
        {"id": "obs_mix", "name": "OBS Mix", "type": "sink", "target_device": "bluez_card.00_A4_1C_17_2D_6B"},
    ]
    mgr._mix_node_ids_cache = {"obs_mix": ["84"]}
    mgr.default_input_device = "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2-00"
    mgr.selected_monitor_device = "usb-Elgato_Elgato_Wave_XLR_Dock_MK.2-00"
    mgr.hardware_mgr = mock.Mock(get_device_display_name=lambda _k: "WH-CH720N")
    mgr.remove_channel = mock.Mock()
    mgr.remove_mix = mock.Mock()
    mgr._save_state_to_config = mock.Mock()
    mgr._notify_peak_monitor_refresh = mock.Mock()
    mgr._ensure_virtual_mix_nodes = mock.Mock()
    mgr._refresh_node_cache = mock.Mock()
    mgr._sync_channel_audio_routing = mock.Mock()

    with mock.patch("wavecontroller.engine.pipewire_manager.threading.Thread") as mock_thread:
        mgr.remove_device_associated_channels_and_mixes("bluez_card.00_A4_1C_17_2D_6B")
        mock_thread.assert_called_once()

    # OBS Mix must NOT be deleted; its target_device is safely reset to "none"
    mgr.remove_mix.assert_not_called()
    mgr.remove_channel.assert_not_called()
    obs_mix = next(m for m in mgr.mixes if m["id"] == "obs_mix")
    assert obs_mix["target_device"] == "none"
    assert "obs_mix" not in mgr._mix_node_ids_cache


def test_expanded_elgato_profiles_wave3_mk2_lowcut_and_symbolic_icons_exist():
    assert identify_elgato_profile("Elgato Wave:3 MK.2") is PROFILE_WAVE_3_MK2
    assert identify_elgato_profile("usb-Elgato_Wave_3_MK2", pid=0x00CA) is PROFILE_WAVE_3_MK2
    assert identify_elgato_profile("Elgato Wave:3") is PROFILE_WAVE_3
    assert identify_elgato_profile("Elgato Wave:1", pid=0x006E) is PROFILE_WAVE_1
    assert identify_elgato_profile("Elgato Wave Neo", pid=0x0098) is PROFILE_WAVE_NEO
    assert identify_elgato_profile("Elgato Wave XLR Pro", pid=0x00B4) is PROFILE_WAVE_XLR_PRO

    assert identify_elgato_symbolic_icon("Elgato Wave XLR Pro") == "elgato-wave-xlr-pro-symbolic"
    assert identify_elgato_symbolic_icon("Elgato Wave:3 MK.2") == "elgato-wave-3-mk2-symbolic"
    assert identify_elgato_symbolic_icon("Elgato Wave:1") == "elgato-wave-1-symbolic"
    assert identify_elgato_symbolic_icon("Elgato Wave Neo") == "elgato-wave-neo-symbolic"
    assert identify_elgato_symbolic_icon("Elgato Wave Go") == "elgato-wave-go-symbolic"
    assert identify_elgato_symbolic_icon("Corsair Voxara") == "corsair-voxara-symbolic"

    # Wave:3 MK.2 uses bit 0x02 (MK2_FLAG_PHANTOM) for low-cut and ignores phantom power
    w3_mk2 = ElgatoWaveFxMk2Device(PROFILE_WAVE_3_MK2)
    assert w3_mk2._low_cut_flag() == MK2_FLAG_PHANTOM
    assert w3_mk2.get_phantom_power() is False
    fake_block = bytearray(MK2_SETTINGS_LEN)
    fake_block[0] = 28
    fake_block[1] = MK2_FLAG_PHANTOM  # low-cut ON on Wave:3 MK.2
    with mock.patch.object(w3_mk2, "_read_block", side_effect=[fake_block, bytearray([120, 0]), bytearray([100, 0, 0, 0, 0, 0])]):
        st = w3_mk2.get_all_state()
    assert st["connected"] is True
    assert st["gain_db"] == 28.0
    assert st["low_cut"] == "80Hz"
    assert st["phantom_power"] is False
    assert st["low_impedance"] is False

    # Every declared symbolic icon (all Elgato models + Wave Go + Corsair Voxara + Desktop USB Interface) must exist & use currentColor
    icons_dir = REPO_ROOT / "assets" / "icons"
    all_required = (
        set(ELGATO_SYMBOLIC_ICONS)
        | {p.symbolic_icon for p in ELGATO_PROFILES}
        | {"corsair-voxara-symbolic", "usb-audio-interface-symbolic"}
    )
    for icon_name in sorted(all_required):
        svg_path = icons_dir / f"{icon_name}.svg"
        assert svg_path.is_file(), f"Missing symbolic icon SVG: {svg_path}"
        content = svg_path.read_text(encoding="utf-8")
        assert 'fill="currentColor"' in content or "fill:currentColor" in content


def test_bluetooth_a2dp_smart_loopback_deduplication_strict_1_to_1():
    """
    PipeWire 1.6 A2DP exposes both `bluez_output.00:A4:1C:17:2D:6B` (public Audio/Sink)
    and `bluez_output.00_A4_1C_17_2D_6B.1` (internal loopback target).
    Verify strict 1:1 routing to the colon-form node only, auto-unlinking stale `.1` links,
    while preserving legacy `.a2dp-sink` routing when no smart-loopback node exists.
    """
    pw16_ports = [
        "290 bluez_output.00:A4:1C:17:2D:6B:playback_FL",
        "291 bluez_output.00:A4:1C:17:2D:6B:playback_FR",
        "192 bluez_output.00_A4_1C_17_2D_6B.1:playback_FL",
        "193 bluez_output.00_A4_1C_17_2D_6B.1:playback_FR",
    ]
    fl, fr = resolve_physical_device_ports("bluez_card.00_A4_1C_17_2D_6B", pw16_ports)
    assert fl == {"bluez_output.00:A4:1C:17:2D:6B:playback_FL"}
    assert fr == {"bluez_output.00:A4:1C:17:2D:6B:playback_FR"}

    sm = SubmixSinkManager(pipewire_mgr=None)
    mixes = [{"id": "bluetooth", "type": "sink", "target_device": "bluez_card.00_A4_1C_17_2D_6B"}]
    out_ports = ["84 WaveController_bluetooth_Sink:monitor_FL", "85 WaveController_bluetooth_Sink:monitor_FR"]
    stale_links = {
        "WaveController_bluetooth_Sink:monitor_FL": {
            "bluez_output.00:A4:1C:17:2D:6B:playback_FL",
            "bluez_output.00_A4_1C_17_2D_6B.1:playback_FL",
        },
        "WaveController_bluetooth_Sink:monitor_FR": {
            "bluez_output.00:A4:1C:17:2D:6B:playback_FR",
            "bluez_output.00_A4_1C_17_2D_6B.1:playback_FR",
        },
    }
    linked, unlinked = [], []
    with mock.patch("wavecontroller.engine.routing.sink_manager.pw_link_ports", side_effect=lambda s, d: linked.append((s, d))), \
         mock.patch("wavecontroller.engine.routing.sink_manager.pw_unlink_ports", side_effect=lambda s, d: unlinked.append((s, d))):
        sm.sync_physical_output_routing(
            mixes=mixes,
            out_ports=out_ports,
            in_ports=pw16_ports,
            get_mix_mute_fn=lambda _m: False,
            links_map=stale_links,
        )
    assert linked == []
    assert ("WaveController_bluetooth_Sink:monitor_FL", "bluez_output.00_A4_1C_17_2D_6B.1:playback_FL") in unlinked
    assert ("WaveController_bluetooth_Sink:monitor_FR", "bluez_output.00_A4_1C_17_2D_6B.1:playback_FR") in unlinked

    # Legacy PipeWire (no smart-loopback colon node) still routes cleanly
    legacy_ports = [
        "192 bluez_output.00_A4_1C_17_2D_6B.a2dp-sink:playback_FL",
        "193 bluez_output.00_A4_1C_17_2D_6B.a2dp-sink:playback_FR",
    ]
    l_fl, l_fr = resolve_physical_device_ports("bluez_card.00_A4_1C_17_2D_6B", legacy_ports)
    assert l_fl == {"bluez_output.00_A4_1C_17_2D_6B.a2dp-sink:playback_FL"}
    assert l_fr == {"bluez_output.00_A4_1C_17_2D_6B.a2dp-sink:playback_FR"}


def test_bluetooth_hfp_auto_metering_vs_a2dp_stereo_protection():
    mon = pm.MultiChannelPeakMonitor.__new__(pm.MultiChannelPeakMonitor)
    mon._lock = threading.Lock()
    mon._refresh_event = threading.Event()
    mon._channel_procs = {}
    mon._channel_proc_channels = {}
    mon._channel_peaks = {}
    mon._target_keys = {}
    mon._target_peaks = {}
    mon.peaks = {}
    mon.pipewire_mgr = mock.Mock(channels=[])
    bt_src = "bluez_input.00:A4:1C:17:2D:6B"

    hw_mgr = mock.Mock()
    hw_mgr.is_bluetooth_hfp_active.return_value = False
    hw_mgr.discovered_devices = {
        "bluez_card.00_A4_1C_17_2D_6B": {
            "connected": True,
            "sources": [{"id": 262, "name": bt_src, "description": "WH-CH720N"}],
        }
    }
    mon.hardware_mgr = hw_mgr
    spawned = []
    mon._open_pw_record = lambda _n, target=None, channels=2, is_sink=False: (spawned.append(target), mock.Mock(poll=lambda: None))[1]
    mon._link_and_audit_channel_monitors = mock.Mock()
    ports = [f"262 {bt_src}:capture_MONO"]

    # 1. A2DP Stereo -> must NOT capture bluez_input.*
    hw_mgr.is_bluetooth_hfp_active.return_value = False
    with mock.patch("wavecontroller.engine.peak_monitor.pw_list_ports", return_value=ports), \
         mock.patch("wavecontroller.engine.peak_monitor.time.sleep"):
        mon._refresh_channel_monitors()
    assert bt_src not in spawned

    # 2. HFP Headset -> MUST auto-capture bluez_input.* so Vocal Input Signal works
    hw_mgr.is_bluetooth_hfp_active.return_value = True
    with mock.patch("wavecontroller.engine.peak_monitor.pw_list_ports", return_value=ports), \
         mock.patch("wavecontroller.engine.peak_monitor.time.sleep"):
        mon._refresh_channel_monitors()
    assert bt_src in spawned


def test_routed_output_mixes_single_source_of_truth():
    from wavecontroller.views.device_settings import mix_routes_to_device

    hw = mock.Mock()
    hw.is_default_device.side_effect = lambda k: k == "usb-Elgato_XLR_Dock_MK2-00"

    personal_mix = {"id": "personal_mix", "type": "sink", "target_device": "default"}
    game_mix = {"id": "game_mix", "type": "sink", "target_device": "usb-Elgato_XLR_Dock_MK2-00"}
    bt_mix = {"id": "bluetooth", "type": "sink", "target_device": "bluez_card.00_A4_1C_17_2D_6B"}
    virtual_mix = {"id": "obs_mix", "type": "sink", "target_device": "none"}

    # Fifine (unassigned to all output mixes) -> strictly False for all mixes!
    fifine = "usb-3142_fifine_Microphone-00"
    assert mix_routes_to_device(personal_mix, fifine, hw) == (False, False)
    assert mix_routes_to_device(game_mix, fifine, hw) == (False, False)
    assert mix_routes_to_device(bt_mix, fifine, hw) == (False, False)
    assert mix_routes_to_device(virtual_mix, fifine, hw) == (False, False)

    # WH-CH720N -> ONLY bluetooth mix is ON (not Personal Mix!)
    bt = "bluez_card.00_A4_1C_17_2D_6B"
    assert mix_routes_to_device(personal_mix, bt, hw) == (False, False)
    assert mix_routes_to_device(bt_mix, bt, hw) == (True, False)

    # Default Elgato device -> BOTH Personal Mix (via default) and Game Mix (explicit) are ON
    elg = "usb-Elgato_XLR_Dock_MK2-00"
    assert mix_routes_to_device(personal_mix, elg, hw) == (True, True)
    assert mix_routes_to_device(game_mix, elg, hw) == (True, False)
    assert mix_routes_to_device(bt_mix, elg, hw) == (False, False)


def test_profile_off_discovery_bluetooth_hdmi_diagnostics_and_per_device_controls():
    from wavecontroller.engine import usb_hardware as uh

    sample_dump = [
        {
            "id": 51,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "device.name": "alsa_card.pci-0000_12_00.1",
                    "device.api": "alsa",
                    "device.bus": "pci",
                    "device.bus-path": "pci-0000:12:00.1",
                    "media.class": "Audio/Device",
                    "device.description": "Navi 31 HDMI/DP Audio",
                    "device.nick": "HDA ATI HDMI",
                    "device.vendor.name": "AMD",
                },
                "params": {
                    "Profile": [{"index": 0, "name": "off", "description": "Off"}],
                    "EnumProfile": [
                        {"index": 0, "name": "off", "description": "Off", "priority": 0},
                        {"index": 1, "name": "output:hdmi-stereo", "description": "Digital Stereo (HDMI) Output", "priority": 5900},
                        {"index": 13, "name": "pro-audio", "description": "Pro Audio", "priority": 1},
                    ],
                },
            },
        },
        {
            "id": 282,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "device.name": "bluez_card.00_A4_1C_17_2D_6B",
                    "device.api": "bluez5",
                    "device.bus": "bluetooth",
                    "media.class": "Audio/Device",
                    "device.description": "WH-CH720N",
                    "device.form-factor": "headset",
                    "device.icon-name": "audio-headset-bluetooth",
                    "api.bluez5.address": "00:A4:1C:17:2D:6B",
                    "api.bluez5.connection": "connected",
                    "api.bluez5.path": "/org/bluez/hci0/dev_00_A4_1C_17_2D_6B",
                },
                "params": {
                    "Profile": [{"index": 131076, "name": "a2dp-sink", "description": "High Fidelity Playback (A2DP Sink, codec AAC)"}],
                    "EnumProfile": [
                        {"index": 0, "name": "off", "description": "Off", "priority": 0},
                        {"index": 131076, "name": "a2dp-sink", "description": "High Fidelity Playback (A2DP Sink, codec AAC)", "priority": 133},
                        {"index": 196865, "name": "headset-head-unit", "description": "Headset Head Unit (HSP/HFP, codec MSBC)", "priority": 6},
                    ],
                },
            },
        },
        {
            "id": 291,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "node.name": "bluez_output.00:A4:1C:17:2D:6B",
                    "node.description": "WH-CH720N",
                    "media.class": "Audio/Sink",
                    "device.id": 282,
                },
            },
        },
        {
            "id": 191,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "node.name": "bluez_output.00_A4_1C_17_2D_6B.1",
                    "media.class": "Audio/Sink/Internal",
                    "api.bluez5.internal": True,
                    "device.id": 282,
                },
            },
        },
        {
            "id": 135,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "device.name": "alsa_card.usb-3142_fifine_Microphone-00",
                    "device.bus-id": "usb-3142_fifine_Microphone-00",
                    "device.api": "alsa",
                    "device.bus": "usb",
                    "media.class": "Audio/Device",
                    "device.description": "fifine Microphone",
                    "device.form-factor": "microphone",
                },
                "params": {"Profile": [], "EnumProfile": []},
            },
        },
        {
            "id": 273,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "node.name": "alsa_input.usb-3142_fifine_Microphone-00.analog-stereo",
                    "node.description": "fifine Microphone",
                    "media.class": "Audio/Source",
                    "device.id": 135,
                },
            },
        },
    ]

    mgr = uh.USBHardwareManager()
    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=sample_dump), \
         mock.patch.object(uh.config_manager, "get", side_effect=lambda k, d=None: [] if k == "tracked_devices" else ({} if "meta" in k else d)), \
         mock.patch.object(uh.config_manager, "set"):
        mgr.detect_connected_hardware()

        # Inactive HDMI card discovered cleanly with smart icon and best non-pro-audio profile selected
        assert "alsa_card.pci-0000_12_00.1" in mgr.inactive_devices
        hdmi_card = mgr.inactive_devices["alsa_card.pci-0000_12_00.1"]
        assert hdmi_card["icon"] == "video-display-symbolic"
        best = mgr.select_best_activation_profile(hdmi_card["profiles"], is_bluetooth=False)
        assert best is not None and best["index"] == 1 and best["name"] == "output:hdmi-stereo"

        # Bluetooth card discovered with accurate status, codec, HFP detection, and diagnostics
        assert "bluez_card.00_A4_1C_17_2D_6B" in mgr.discovered_devices
        assert mgr.is_bluetooth_device("bluez_card.00_A4_1C_17_2D_6B") is True
        assert mgr.is_bluetooth_hfp_active("bluez_card.00_A4_1C_17_2D_6B") is False
        mgr._bt_battery_cache["00:A4:1C:17:2D:6B"] = (50, 9e12)
        bt_status = mgr.get_bluetooth_status("bluez_card.00_A4_1C_17_2D_6B", cached_battery=True)
        assert bt_status["mode"] == "a2dp"
        assert bt_status["codec"] == "AAC"
        assert bt_status["battery_pct"] == 50
        assert bt_status["best_hfp_index"] == 196865
        assert bt_status["best_a2dp_index"] == 131076

        bt_diag = mgr.get_device_diagnostics("bluez_card.00_A4_1C_17_2D_6B")
        assert bt_diag["category"] == "bluetooth"
        assert bt_diag["mac_address"] == "00:A4:1C:17:2D:6B"
        assert bt_diag["battery"] == "50%"

        hdmi_diag = mgr.get_device_diagnostics("alsa_card.pci-0000_12_00.1")
        assert hdmi_diag["category"] == "hdmi_dp"

        # Per-device input mute on Fifine must NOT mutate Elgato's self.hardware_mute
        mgr.hardware_mute = False
        with mock.patch.object(mgr, "_run_wpctl", side_effect=[(True, ""), (True, "Volume: 1.00 [MUTED]")]) as mock_wp:
            muted = mgr.toggle_input_mute("usb-3142_fifine_Microphone-00")
        assert muted is True
        assert mgr.hardware_mute is False
        assert mock_wp.call_args_list[0][0][0] == ["set-mute", "273", "toggle"]

        # Per-device Mic Test loopback isolation & cleanup on removal
        proc_a = mock.Mock(poll=lambda: None)
        proc_b = mock.Mock(poll=lambda: None)
        with mock.patch("wavecontroller.engine.usb_hardware.subprocess.Popen", side_effect=[proc_a, proc_b]):
            assert mgr.toggle_mic_monitoring("usb-3142_fifine_Microphone-00") is True
            assert mgr.toggle_mic_monitoring("bluez_card.00_A4_1C_17_2D_6B") is True
        assert mgr.is_mic_monitoring("usb-3142_fifine_Microphone-00") is True
        assert mgr.is_mic_monitoring("bluez_card.00_A4_1C_17_2D_6B") is True
        mgr.stop_mic_monitoring("usb-3142_fifine_Microphone-00")
        proc_a.terminate.assert_called_once()
        proc_b.terminate.assert_not_called()
        assert mgr.is_mic_monitoring("usb-3142_fifine_Microphone-00") is False
        assert mgr.is_mic_monitoring("bluez_card.00_A4_1C_17_2D_6B") is True
