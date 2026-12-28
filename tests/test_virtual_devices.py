"""Offline tests for virtual PipeWire audio device discovery, routing, volume dispatch, and VU metering."""

import time
from unittest import mock

from wavecontroller.engine.config_manager import config_manager
from wavecontroller.engine.elgato_wave import NON_ELGATO_CAPABILITIES
from wavecontroller.engine.graph.stream_resolver import (
    is_external_input_port,
    is_external_output_port,
    resolve_physical_device_ports,
)
from wavecontroller.engine.metering import capture_driver
from wavecontroller.engine.peak_monitor import MultiChannelPeakMonitor
from wavecontroller.engine.pipewire_manager import PipeWireManager
from wavecontroller.engine.routing.sink_manager import SubmixSinkManager
from wavecontroller.engine.usb_hardware import USBHardwareManager


def _sample_pw_dump_with_virtual_devices():
    return [
        {
            "id": 40,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "media.class": "Audio/Device",
                    "device.api": "alsa",
                    "device.bus": "usb",
                    "device.name": "alsa_card.usb-Elgato_Elgato_Wave_XLR-00",
                    "device.bus-id": "usb-Elgato_Elgato_Wave_XLR-00",
                    "device.description": "Elgato Wave XLR",
                    "device.vendor.id": "0x0fd9",
                },
                "params": {},
            },
        },
        {
            "id": 41,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": "alsa_input.usb-Elgato_Elgato_Wave_XLR-00.mono-fallback",
                    "node.description": "Elgato Wave XLR Mic",
                    "device.id": 40,
                }
            },
        },
        {
            "id": 42,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo",
                    "node.description": "Elgato Wave XLR Headphones",
                    "device.id": 40,
                }
            },
        },
        # Card-attached virtual source (must attach to card["sources"], not be dropped)
        {
            "id": 43,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source/Virtual",
                    "node.name": "alsa_input.usb-Elgato_Elgato_Wave_XLR-00.virtual-aux",
                    "node.description": "Elgato Virtual Aux",
                    "device.id": 40,
                }
            },
        },
        # PipeWire 1.4+ BlueZ card with public smart-loopback AND internal sink nodes
        {
            "id": 50,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "media.class": "Audio/Device",
                    "device.api": "bluez5",
                    "device.bus": "bluetooth",
                    "device.name": "bluez_card.00_A4_1C_17_2D_6B",
                    "device.description": "WH-CH720N",
                    "api.bluez5.address": "00:A4:1C:17:2D:6B",
                },
                "params": {},
            },
        },
        {
            "id": 51,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "bluez_output.00:A4:1C:17:2D:6B",
                    "node.description": "WH-CH720N",
                    "device.id": 50,
                }
            },
        },
        {
            "id": 52,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink/Internal",
                    "node.name": "bluez_output.00_A4_1C_17_2D_6B.1",
                    "node.description": "WH-CH720N Internal",
                    "device.id": 50,
                }
            },
        },
        {
            "id": 53,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "bluez_output_internal.00_A4_1C_17_2D_6B",
                    "node.description": "WH-CH720N Loopback Internal",
                    "api.bluez5.internal": True,
                    "device.id": 50,
                }
            },
        },
        # Public virtual devices (Easy Effects + RNNoise filter-chain)
        {
            "id": 101,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source/Virtual",
                    "node.name": "easyeffects_source",
                    "node.description": "Easy Effects Source",
                }
            },
        },
        {
            "id": 102,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "easyeffects_sink",
                    "node.description": "Easy Effects Sink",
                }
            },
        },
        {
            "id": 103,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": "rnnoise_source",
                    "node.description": "Noise Canceling Source",
                }
            },
        },
        # Internal/noise nodes that MUST stay hidden
        {
            "id": 201,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source/Internal",
                    "node.name": "wireplumber_internal_source",
                    "node.description": "Internal Source",
                }
            },
        },
        {
            "id": 202,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "ee_soe_output_level",
                    "node.description": "Easy Effects Output Level",
                }
            },
        },
        {
            "id": 203,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source/Virtual",
                    "node.name": "WaveController_chat_mix_Source",
                    "node.description": "WaveController Chat Mix",
                }
            },
        },
        {
            "id": 204,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": "auto_null",
                    "node.description": "Dummy Output",
                }
            },
        },
        {
            "id": 205,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source/Virtual",
                    "node.name": "wave_meter_spotify",
                    "node.description": "wave_meter_spotify",
                }
            },
        },
    ]


def test_detect_connected_hardware_discovers_virtual_devices_and_blocks_internal_nodes():
    hw = USBHardwareManager.__new__(USBHardwareManager)
    hw.discovered_devices = {}
    hw.inactive_devices = {}
    hw.input_devices = []
    hw.device_name = ""
    hw.device_type = "generic"
    hw._live_card_profiles = {}
    hw._profile_enforced_cards = set()
    hw._elgato_initialized = True

    dump = _sample_pw_dump_with_virtual_devices()
    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=dump), \
         mock.patch.object(config_manager, "set"), \
         mock.patch("wavecontroller.engine.usb_hardware.elgato_manager") as mock_em:
        mock_em.get_device.return_value = None
        mock_em.active_connected_device = None
        hw.detect_connected_hardware()

    # Public virtual devices discovered
    assert "easyeffects_source" in hw.discovered_devices
    ee_src = hw.discovered_devices["easyeffects_source"]
    assert ee_src["type"] == "input"
    assert ee_src["is_virtual"] is True
    assert ee_src["is_elgato"] is False
    assert ee_src["primary_source_id"] == 101
    assert ee_src["bus"] == "virtual"
    assert [s["name"] for s in ee_src["sources"]] == ["easyeffects_source"]

    assert "easyeffects_sink" in hw.discovered_devices
    ee_snk = hw.discovered_devices["easyeffects_sink"]
    assert ee_snk["type"] == "output"
    assert ee_snk["is_virtual"] is True
    assert ee_snk["is_elgato"] is False
    assert ee_snk["primary_sink_id"] == 102
    assert [s["name"] for s in ee_snk["sinks"]] == ["easyeffects_sink"]

    assert "rnnoise_source" in hw.discovered_devices
    assert hw.discovered_devices["rnnoise_source"]["type"] == "input"

    # Card-attached Audio/Source/Virtual attached cleanly to card
    elgato_dev = hw.discovered_devices["usb-Elgato_Elgato_Wave_XLR-00"]
    elgato_src_names = [s["name"] for s in elgato_dev["sources"]]
    assert "alsa_input.usb-Elgato_Elgato_Wave_XLR-00.virtual-aux" in elgato_src_names

    # BlueZ card has ONLY its public smart-loopback sink (Audio/Sink/Internal blocked)
    bt_dev = hw.discovered_devices["bluez_card.00_A4_1C_17_2D_6B"]
    assert [s["name"] for s in bt_dev["sinks"]] == ["bluez_output.00:A4:1C:17:2D:6B"]

    # Internal/noise nodes strictly hidden
    for hidden in (
        "bluez_output.00_A4_1C_17_2D_6B.1",
        "bluez_output_internal.00_A4_1C_17_2D_6B",
        "wireplumber_internal_source",
        "ee_soe_output_level",
        "WaveController_chat_mix_Source",
        "auto_null",
        "wave_meter_spotify",
    ):
        assert hidden not in hw.discovered_devices

    # Non-Elgato capability gating and virtual hardware info card
    assert hw.get_device_capabilities("easyeffects_source") == NON_ELGATO_CAPABILITIES
    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=dump):
        diag = hw.get_device_diagnostics("easyeffects_source")
    assert diag["category"] == "virtual"
    assert diag["node_name"] == "easyeffects_source"
    assert diag["media_class"] == "Audio/Source/Virtual"

    # Sink/source node ID resolution works even via fallback safe_pw_dump scan
    hw.discovered_devices = {}
    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=dump), \
         mock.patch.object(hw, "detect_connected_hardware"):
        assert hw._resolve_source_node_id("easyeffects_source") == "101"
        assert hw._resolve_sink_node_id("easyeffects_sink") == "102"


def test_stream_resolver_routes_explicit_virtual_sink_while_keeping_default_physical():
    in_ports = [
        "10 alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FL",
        "11 alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FR",
        "20 easyeffects_sink:playback_FL",
        "21 easyeffects_sink:playback_FR",
        "30 WaveController_personal_mix_Sink:playback_FL",
        "31 WaveController_personal_mix_Sink:playback_FR",
        "40 wave_sink_monitor:input_FL",
        "41 wave_sink_monitor:input_FR",
        "50 OBS:input_FL",
        "51 OBS:input_FR",
    ]

    # Explicit virtual sink resolves cleanly
    fl, fr = resolve_physical_device_ports("easyeffects_sink", in_ports)
    assert fl == {"easyeffects_sink:playback_FL"}
    assert fr == {"easyeffects_sink:playback_FR"}

    # Default / Personal Mix fallback remains strictly physical ALSA/BlueZ
    def_fl, def_fr = resolve_physical_device_ports("default", in_ports)
    assert def_fl == {"alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FL"}
    assert def_fr == {"alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FR"}

    # Even with NO physical sinks present, "default" never grabs a virtual sink
    only_virtual = ["20 easyeffects_sink:playback_FL", "21 easyeffects_sink:playback_FR"]
    assert resolve_physical_device_ports("default", only_virtual) == (set(), set())

    # Port classification safety checks
    assert is_external_output_port("easyeffects_sink:playback_FL") is True
    assert is_external_output_port("wave_sink_monitor:input_FL") is False
    assert is_external_output_port("OBS:input_FL") is False
    assert is_external_output_port("WaveController_personal_mix_Sink:playback_FL") is False
    assert is_external_output_port("ee_soe_output_level:playback_FL") is False

    assert is_external_input_port("easyeffects_source:capture_FL") is True
    assert is_external_input_port("easyeffects_sink:monitor_FL") is False
    assert is_external_input_port("WaveController_chat_mix_Source:capture_FL") is False
    assert is_external_input_port("ee_sie_input_level:capture_FL") is False
    assert is_external_input_port("v4l2_camera:capture_FL") is False


def test_sink_manager_links_and_unlinks_virtual_sink_without_touching_monitors_or_recorders():
    mgr = SubmixSinkManager(pipewire_mgr=None)
    out_ports = [
        "100 WaveController_obs_mix_Sink:monitor_FL",
        "101 WaveController_obs_mix_Sink:monitor_FR",
    ]
    in_ports = [
        "10 alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FL",
        "11 alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FR",
        "20 easyeffects_sink:playback_FL",
        "21 easyeffects_sink:playback_FR",
    ]

    # Step 1: Link obs_mix to easyeffects_sink
    linked = []
    unlinked = []
    mixes = [{"id": "obs_mix", "type": "sink", "target_device": "easyeffects_sink"}]
    with mock.patch("wavecontroller.engine.routing.sink_manager.pw_link_ports", side_effect=lambda s, d: linked.append((s, d))), \
         mock.patch("wavecontroller.engine.routing.sink_manager.pw_unlink_ports", side_effect=lambda s, d: unlinked.append((s, d))):
        mgr.sync_physical_output_routing(mixes, out_ports=out_ports, in_ports=in_ports, links_map={})

    assert ("WaveController_obs_mix_Sink:monitor_FL", "easyeffects_sink:playback_FL") in linked
    assert ("WaveController_obs_mix_Sink:monitor_FR", "easyeffects_sink:playback_FR") in linked
    assert unlinked == []

    # Step 2: Switch obs_mix from easyeffects_sink to Elgato while wave_sink_monitor and OBS are also listening
    linked.clear()
    unlinked.clear()
    links_map = {
        "WaveController_obs_mix_Sink:monitor_FL": {
            "easyeffects_sink:playback_FL",
            "wave_sink_monitor:input_FL",
            "OBS:input_FL",
        },
        "WaveController_obs_mix_Sink:monitor_FR": {
            "easyeffects_sink:playback_FR",
            "wave_sink_monitor:input_FR",
            "OBS:input_FR",
        },
    }
    mixes[0]["target_device"] = "alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo"
    with mock.patch("wavecontroller.engine.routing.sink_manager.pw_link_ports", side_effect=lambda s, d: linked.append((s, d))), \
         mock.patch("wavecontroller.engine.routing.sink_manager.pw_unlink_ports", side_effect=lambda s, d: unlinked.append((s, d))):
        mgr.sync_physical_output_routing(mixes, out_ports=out_ports, in_ports=in_ports, links_map=links_map)

    assert ("WaveController_obs_mix_Sink:monitor_FL", "easyeffects_sink:playback_FL") in unlinked
    assert ("WaveController_obs_mix_Sink:monitor_FR", "easyeffects_sink:playback_FR") in unlinked
    # Never unlink wave_sink_monitor or external recording streams
    assert not any("wave_sink_monitor" in d or "OBS:" in d for _, d in unlinked)
    assert ("WaveController_obs_mix_Sink:monitor_FL", "alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FL") in linked
    assert ("WaveController_obs_mix_Sink:monitor_FR", "alsa_output.usb-Elgato_Elgato_Wave_XLR-00.analog-stereo:playback_FR") in linked


def test_capture_driver_and_peak_monitor_meter_virtual_source_with_zero_bleed():
    # 1. capture_driver passes --target for easyeffects_source, NOT for app streams
    launched_cmds = []

    class _FakeProc:
        def __init__(self):
            self.stdout = mock.Mock()
            self.stdout.fileno.return_value = 99
            self.stderr = []

        def poll(self):
            return None

    with mock.patch("wavecontroller.engine.metering.capture_driver.subprocess.Popen", side_effect=lambda cmd, **kw: (launched_cmds.append(cmd), _FakeProc())[1]), \
         mock.patch("wavecontroller.engine.metering.capture_driver.fcntl.fcntl", return_value=0):
        capture_driver.open_pw_record("wave_meter_easyeffects_source", target="easyeffects_source", channels=2, is_sink=False)
        capture_driver.open_pw_record("wave_meter_spotify", target="Spotify", channels=2, is_sink=False)

    assert "--target" in launched_cmds[0] and "easyeffects_source" in launched_cmds[0]
    assert "stream.capture.sink=true" not in launched_cmds[0]
    assert "--target" not in launched_cmds[1]

    # 2. PeakMonitor syncs a Source Channel assigned to easyeffects_source and leaves quiet channel at 0.0
    pw_mgr = mock.Mock()
    pw_mgr.channels = [
        {"id": "ee_mic", "name": "Easy Effects Mic", "type": "source"},
        {"id": "quiet_mic", "name": "Quiet Mic", "type": "source"},
    ]
    pw_mgr.get_assigned_apps.side_effect = lambda cid: ["easyeffects_source"] if cid == "ee_mic" else ["missing_mic"]
    pw_mgr.is_channel_sink_exposed.return_value = False
    pw_mgr.default_input_device = ""

    hw_mgr = mock.Mock()
    hw_mgr.discovered_devices = {
        "easyeffects_source": {
            "connected": True,
            "sources": [{"id": 101, "name": "easyeffects_source", "description": "Easy Effects Source"}],
        }
    }

    mon = MultiChannelPeakMonitor(pipewire_mgr=pw_mgr, hardware_mgr=hw_mgr)
    spawned = []
    linked = []
    mon._open_pw_record = lambda _n, target=None, channels=2, is_sink=False: (spawned.append((target, channels, is_sink)), mock.Mock(poll=lambda: None))[1]

    all_ports = [
        "301 easyeffects_source:capture_FL",
        "302 easyeffects_source:capture_FR",
    ]
    with mock.patch("wavecontroller.engine.peak_monitor.pw_list_ports", return_value=all_ports), \
         mock.patch("wavecontroller.engine.peak_monitor.pw_list_incoming_links", return_value={}), \
         mock.patch("wavecontroller.engine.peak_monitor.pw_link_ports", side_effect=lambda s, d: linked.append((s, d))), \
         mock.patch("wavecontroller.engine.peak_monitor.pw_unlink_ports"):
        mon._refresh_channel_monitors()

    assert spawned == [("easyeffects_source", 2, False)]
    assert "ee_mic" in mon._target_keys["easyeffects_source"]
    assert "easyeffects_source" in mon._target_keys["easyeffects_source"]
    assert ("301", "wave_meter_easyeffects_source:input_FL") in linked
    assert ("302", "wave_meter_easyeffects_source:input_FR") in linked
    # Quiet unassigned source channel stays strictly 0.0 (zero-bleed contract)
    assert mon.peaks["quiet_mic"] == {"left": 0.0, "right": 0.0, "peak": 0.0}


def test_pipewire_manager_source_volume_dispatch_targets_virtual_source():
    pm = PipeWireManager.__new__(PipeWireManager)
    pm._lock = mock.MagicMock()
    pm.channels = [{"id": "ee_mic", "name": "Easy Effects Mic", "type": "source"}]
    pm.mixes = []
    pm.assigned_apps = {"ee_mic": ["easyeffects_source"]}
    pm.default_input_device = ""
    pm.hardware_mgr = None
    pm._volume_queue = {"ee_mic": (75, False)}
    pm._last_mic_dispatch_by_channel = {}
    pm._submix_volume_queue = {}
    pm._mix_volume_queue = {}
    pm._node_cache = {}
    pm._mix_node_ids_cache = {}
    pm._submix_node_ids = {}
    pm._last_dispatched_node_vol = {}
    pm._ducking_multipliers = {}
    pm._unmuted_mix_sink_ids = set()
    pm._last_cache_time = time.monotonic()

    dispatched = []
    pm._dispatch_node_volume = lambda nid, vol, mute: dispatched.append((nid, vol, mute))

    dump = _sample_pw_dump_with_virtual_devices()
    with mock.patch("wavecontroller.engine.pipewire_manager.safe_pw_dump", return_value=dump):
        pm.running = True
        pm._volume_event = mock.Mock()

        def _stop_after_wait(timeout=None):
            pm.running = False

        pm._volume_event.wait.side_effect = _stop_after_wait
        pm._volume_worker_loop()

    assert dispatched == [("101", 0.75, False)]
