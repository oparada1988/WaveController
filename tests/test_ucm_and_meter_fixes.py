"""
Offline unit tests for ALSA UCM split-PCM interfaces (e.g. Focusrite Scarlett Solo 4th Gen),
collision-free `wave_meter_*` node naming, mono/AUX0-AUX1 port selection, and mic loopback filtering.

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
from wavecontroller.engine.usb_hardware import USBHardwareManager


SCARLETT_STEM = "usb-Focusrite_Scarlett_Solo_4th_Gen_S1EJ0KK54ABDE5-00"
SCARLETT_MIC1 = f"alsa_input.{SCARLETT_STEM}.HiFi__Mic1__source"
SCARLETT_MIC2 = f"alsa_input.{SCARLETT_STEM}.HiFi__Mic2__source"
SCARLETT_LINE2 = f"alsa_input.{SCARLETT_STEM}.HiFi__Line2__source"
SCARLETT_RAW = f"alsa_input.{SCARLETT_STEM}.pro-input-0"
SCARLETT_SINK = f"alsa_output.{SCARLETT_STEM}.HiFi__Line1__sink"


def test_build_meter_node_name_prevents_collisions_across_ucm_split_sources():
    m1 = pm.build_meter_node_name(SCARLETT_MIC1)
    m2 = pm.build_meter_node_name(SCARLETT_MIC2)
    l2 = pm.build_meter_node_name(SCARLETT_LINE2)

    assert m1.startswith("wave_meter_")
    assert m2.startswith("wave_meter_")
    assert l2.startswith("wave_meter_")
    assert len({m1, m2, l2}) == 3, f"Expected 3 unique meter names, got {(m1, m2, l2)}"

    # Short channel targets preserve readable legacy names
    assert pm.build_meter_node_name("WaveController_Channel_game") == "wave_meter_WaveController_Channel_game"
    assert pm.build_meter_node_name("spotify") == "wave_meter_spotify"


def test_select_stereo_capture_ports_handles_aux0_aux1_and_standard_ports():
    # 0-indexed pro-audio ports must map AUX0 -> left, AUX1 -> right (never skip AUX0)
    fl, fr = pm.select_stereo_capture_ports([
        f"{SCARLETT_RAW}:capture_AUX0",
        f"{SCARLETT_RAW}:capture_AUX1",
        f"{SCARLETT_RAW}:capture_AUX2",
    ])
    assert fl.endswith(":capture_AUX0")
    assert fr.endswith(":capture_AUX1")

    # Standard FL/FR
    fl, fr = pm.select_stereo_capture_ports([
        "alsa_input.usb-Elgato:capture_FR",
        "alsa_input.usb-Elgato:capture_FL",
    ])
    assert fl.endswith(":capture_FL")
    assert fr.endswith(":capture_FR")

    # 1-indexed ports
    fl, fr = pm.select_stereo_capture_ports([
        "alsa_input.usb-Generic:capture_1",
        "alsa_input.usb-Generic:capture_2",
    ])
    assert fl.endswith(":capture_1")
    assert fr.endswith(":capture_2")


def test_detect_connected_hardware_reparents_ucm_split_sources_and_prioritizes_mic():
    pw_objects = [
        {
            "id": 108,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "device.name": f"alsa_card.{SCARLETT_STEM}",
                    "device.bus-id": f"usb-{SCARLETT_STEM}",
                    "device.nick": "Scarlett Solo 4th Gen",
                    "device.description": "Scarlett Solo 4th Gen",
                    "device.bus": "usb",
                }
            },
        },
        {
            "id": 207,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Sink",
                    "node.name": SCARLETT_SINK,
                    "node.description": "Scarlett Solo 4th Gen Headphones / Line 1-2",
                    "device.id": 108,
                }
            },
        },
        {
            "id": 236,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": SCARLETT_RAW,
                    "node.description": "Scarlett Solo 4th Gen 0",
                    "device.id": 108,
                }
            },
        },
        # WirePlumber UCM split-PCM filter nodes (no device.id matching 108)
        {
            "id": 233,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": SCARLETT_LINE2,
                    "node.description": "Scarlett Solo Loopback",
                }
            },
        },
        {
            "id": 153,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": SCARLETT_MIC1,
                    "node.description": "Scarlett Solo Instrument/Input (Line 1)",
                }
            },
        },
        {
            "id": 238,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Audio/Source",
                    "node.name": SCARLETT_MIC2,
                    "node.description": "Scarlett Solo Microphone (Line 2)",
                }
            },
        },
    ]

    hw_mgr = USBHardwareManager.__new__(USBHardwareManager)
    hw_mgr.discovered_devices = {}
    hw_mgr.input_devices = []
    hw_mgr.device_name = ""
    hw_mgr.device_type = "generic"
    hw_mgr._elgato_initialized = False

    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=pw_objects), \
         mock.patch("wavecontroller.engine.usb_hardware.elgato_manager.get_device", return_value=None), \
         mock.patch("wavecontroller.engine.usb_hardware.config_manager") as mock_cfg:
        mock_cfg.get.return_value = []
        hw_mgr.detect_connected_hardware()
        hw_map = hw_mgr.discovered_devices

    # All 3 UCM split sources must be attached to parent device 108 — zero orphaned Scarlett cards
    assert len(hw_map) == 1
    dev = next(iter(hw_map.values()))
    assert dev["device_id"] == 108
    assert dev["type"] == "duplex"
    assert dev["primary_source_id"] == 238
    assert dev["sources"][0]["name"] == SCARLETT_MIC2


def test_detect_connected_hardware_wakes_off_profile_elgato_card():
    pw_objects = [
        # Video/Device Elgato webcam (v4l2) must NOT trigger ALSA audio profile recovery
        {
            "id": 54,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "media.class": "Video/Device",
                    "device.api": "v4l2",
                    "device.name": "v4l2_device.pci-0000_07_00.0-usb-0_1_1.0",
                    "device.vendor.id": "0x0fd9",
                    "device.description": "Elgato Facecam",
                }
            },
        },
        {
            "id": 99,
            "type": "PipeWire:Interface:Device",
            "info": {
                "props": {
                    "media.class": "Audio/Device",
                    "device.api": "alsa",
                    "device.name": "alsa_card.usb-Elgato_Wave_XLR-00",
                    "device.bus-id": "usb-0fd9-007d",
                    "device.vendor.id": "0x0fd9",
                    "device.nick": "Wave XLR",
                    "device.description": "Elgato Wave XLR",
                }
            },
        },
    ]

    hw_mgr = USBHardwareManager.__new__(USBHardwareManager)
    hw_mgr.discovered_devices = {}
    hw_mgr.input_devices = []
    hw_mgr.device_name = ""
    hw_mgr.device_type = "generic"
    hw_mgr._elgato_initialized = False
    hw_mgr._ensure_elgato_card_profile = mock.Mock()

    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=pw_objects), \
         mock.patch("wavecontroller.engine.usb_hardware.elgato_manager.get_device", return_value=None), \
         mock.patch("wavecontroller.engine.usb_hardware.config_manager") as mock_cfg:
        mock_cfg.get.return_value = []
        hw_mgr.detect_connected_hardware()

    hw_mgr._ensure_elgato_card_profile.assert_called_once_with(99, objects=pw_objects)


def test_filter_ucm_capture_ports_excludes_hardware_loopback_and_raw_parent():
    matched = [
        f"153 {SCARLETT_MIC1}:capture_MONO",
        f"238 {SCARLETT_MIC2}:capture_MONO",
        f"233 {SCARLETT_LINE2}:capture_FL",
        f"234 {SCARLETT_LINE2}:capture_FR",
        f"236 {SCARLETT_RAW}:capture_AUX0",
        f"237 {SCARLETT_RAW}:capture_AUX1",
    ]
    port_meta = {
        "153": {"desc": "Scarlett Solo Instrument/Input (Line 1)"},
        "238": {"desc": "Scarlett Solo Microphone (Line 2)"},
        "233": {"desc": "Scarlett Solo Loopback"},
        "234": {"desc": "Scarlett Solo Loopback"},
        "236": {"desc": "Scarlett Solo 4th Gen 0"},
        "237": {"desc": "Scarlett Solo 4th Gen 0"},
    }

    # Normal voice mic matching -> selects ONLY Scarlett Solo Microphone (Line 2)
    filtered = pwm.PipeWireManager._filter_ucm_capture_ports(
        matched, port_meta=port_meta, explicit_tokens={"scarlett", "solo", "microphone"}
    )
    assert filtered == [f"238 {SCARLETT_MIC2}:capture_MONO"]

    # Explicit instrument request -> allows Instrument (Mic1) while still excluding Loopback
    filtered_inst = pwm.PipeWireManager._filter_ucm_capture_ports(
        matched, port_meta=port_meta, explicit_tokens={"scarlett", "instrument"}
    )
    assert f"153 {SCARLETT_MIC1}:capture_MONO" in filtered_inst
    assert not any("Line2" in p for p in filtered_inst)

    # Single-node Elgato mic passes through completely untouched
    elgato = ["44 alsa_input.usb-Elgato_Wave_XLR-00.mono-fallback:capture_MONO"]
    assert pwm.PipeWireManager._filter_ucm_capture_ports(elgato, {}, {"elgato", "wave"}) == elgato


def test_peak_monitor_spawns_unique_mono_meters_and_skips_ucm_loopback():
    mon = pm.MultiChannelPeakMonitor.__new__(pm.MultiChannelPeakMonitor)
    mon._lock = threading.Lock()
    mon._refresh_event = threading.Event()
    mon._channel_procs = {}
    mon._channel_proc_channels = {}
    mon._channel_peaks = {}
    mon._target_keys = {}
    mon._target_peaks = {}
    mon.peaks = {}
    mon.pipewire_mgr = None

    hw_mgr = mock.Mock()
    hw_mgr.discovered_devices = {
        "usb-scarlett-108": {
            "connected": True,
            "sources": [
                {"id": 238, "name": SCARLETT_MIC2, "description": "Scarlett Solo Microphone (Line 2)"},
                {"id": 153, "name": SCARLETT_MIC1, "description": "Scarlett Solo Instrument/Input (Line 1)"},
                {"id": 236, "name": SCARLETT_RAW, "description": "Scarlett Solo 4th Gen 0"},
                {"id": 233, "name": SCARLETT_LINE2, "description": "Scarlett Solo Loopback"},
            ],
        }
    }
    mon.hardware_mgr = hw_mgr

    spawned = []

    def fake_open(node_name, target=None, channels=2, is_sink=False):
        spawned.append((node_name, target, channels, is_sink))
        proc = mock.Mock()
        proc.poll.return_value = None
        return proc

    mon._open_pw_record = fake_open
    mon._link_and_audit_channel_monitors = mock.Mock()

    all_ports = [
        f"238 {SCARLETT_MIC2}:capture_MONO",
        f"153 {SCARLETT_MIC1}:capture_MONO",
        f"236 {SCARLETT_RAW}:capture_AUX0",
        f"233 {SCARLETT_LINE2}:capture_FL",
    ]

    with mock.patch("wavecontroller.engine.peak_monitor.pw_list_ports", return_value=all_ports), \
         mock.patch("wavecontroller.engine.peak_monitor.time.sleep"):
        mon._refresh_channel_monitors()

    # Must spawn distinct 1-channel (MONO) meters for Mic2 and Mic1, and SKIP Line2 loopback & raw parent
    assert len(spawned) == 2
    names = [s[0] for s in spawned]
    targets = {s[1] for s in spawned}
    channels_set = {s[2] for s in spawned}
    assert len(set(names)) == 2
    assert targets == {SCARLETT_MIC2, SCARLETT_MIC1}
    assert channels_set == {1}


def test_elgato_gain_writes_coalesce_asynchronously_without_blocking_ui():
    import time as _time

    hw_mgr = USBHardwareManager.__new__(USBHardwareManager)
    hw_mgr._hardware_listeners = []
    hw_mgr.hardware_gain_db = 40
    hw_mgr._is_target_elgato = lambda _k=None: True
    hw_mgr.get_max_gain_db = lambda _k=None: 80

    written = []
    first_started = threading.Event()
    release_first = threading.Event()

    fake_dev = mock.Mock()

    def slow_set_gain(val, transient=False):
        written.append((val, transient))
        if len(written) == 1:
            first_started.set()
            release_first.wait(timeout=1.0)

    fake_dev.set_gain_db.side_effect = slow_set_gain

    t0 = _time.monotonic()
    with mock.patch("wavecontroller.engine.usb_hardware.elgato_manager.get_device", return_value=fake_dev), \
         mock.patch("wavecontroller.engine.usb_hardware.config_manager") as mock_cfg:
        mock_cfg.get.return_value = {}
        hw_mgr.set_gain(41, transient=True)
        assert first_started.wait(timeout=0.5)
        for g in range(42, 73):
            hw_mgr.set_gain(g, transient=True)
        elapsed = _time.monotonic() - t0
        release_first.set()

    # Wait for coalesced worker to drain final pending value
    deadline = _time.monotonic() + 1.0
    while _time.monotonic() < deadline and (not written or written[-1][0] != 72):
        _time.sleep(0.01)

    assert elapsed < 0.25, f"set_gain blocked UI thread for {elapsed:.3f}s"
    assert hw_mgr.hardware_gain_db == 72
    assert len(written) < 10, f"Expected coalesced writes, got {len(written)}"
    assert written[-1] == (72, True)


def test_hardware_poll_suppresses_stale_gain_echo_during_recent_drag():
    import time as _time

    hw_mgr = USBHardwareManager.__new__(USBHardwareManager)
    hw_mgr._hardware_listeners = []
    hw_mgr.hardware_gain_db = 60
    hw_mgr._last_gain_set_time = _time.time()
    hw_mgr._is_sleeping = False
    hw_mgr.pipewire_mgr = None

    received = []
    hw_mgr.notify_hardware_listeners = lambda curr, changed: received.append((dict(curr), dict(changed)))

    with mock.patch("wavecontroller.engine.usb_hardware.config_manager") as mock_cfg:
        mock_cfg.get.return_value = {}
        # Stale gain_db poll alongside a real hp_volume_pct change: gain_db must be stripped, hp_volume_pct kept
        hw_mgr._on_elgato_hardware_sync(
            {"gain_db": 45, "hp_volume_pct": 82},
            {"gain_db": 45, "hp_volume_pct": 82},
        )

    assert hw_mgr.hardware_gain_db == 60
    assert len(received) == 1
    assert "gain_db" not in received[0][1]
    assert received[0][1]["hp_volume_pct"] == 82


def test_elgato_output_volume_coalesces_async_and_suppresses_stale_hp_poll():
    import time as _time

    hw_mgr = USBHardwareManager.__new__(USBHardwareManager)
    hw_mgr._hardware_listeners = []
    hw_mgr.headphone_volume = 80
    hw_mgr._is_target_elgato = lambda _k=None: True
    hw_mgr._is_sleeping = False
    hw_mgr.pipewire_mgr = None

    written = []
    first_started = threading.Event()
    release_first = threading.Event()
    fake_dev = mock.Mock()

    def slow_hp(val, transient=False):
        written.append((val, transient))
        if len(written) == 1:
            first_started.set()
            release_first.wait(timeout=1.0)

    fake_dev.set_headphone_volume_pct.side_effect = slow_hp

    t0 = _time.monotonic()
    with mock.patch("wavecontroller.engine.usb_hardware.elgato_manager.get_device", return_value=fake_dev), \
         mock.patch("wavecontroller.engine.usb_hardware.config_manager") as mock_cfg:
        mock_cfg.get.return_value = {}
        hw_mgr.set_output_volume(volume_pct=78, transient=True)
        assert first_started.wait(timeout=0.5)
        for v in range(76, 49, -2):
            hw_mgr.set_output_volume(volume_pct=v, transient=True)
        elapsed = _time.monotonic() - t0
        release_first.set()

    deadline = _time.monotonic() + 1.0
    while _time.monotonic() < deadline and (not written or written[-1][0] != 50):
        _time.sleep(0.01)

    assert elapsed < 0.25
    assert hw_mgr.headphone_volume == 50
    assert len(written) < 8
    assert written[-1] == (50, True)

    # Stale hardware HP poll right after IPC write must be suppressed
    received = []
    hw_mgr.notify_hardware_listeners = lambda curr, changed: received.append((dict(curr), dict(changed)))
    with mock.patch("wavecontroller.engine.usb_hardware.config_manager") as mock_cfg:
        mock_cfg.get.return_value = {}
        hw_mgr._on_elgato_hardware_sync({"hp_volume_pct": 78}, {"hp_volume_pct": 78})
    assert hw_mgr.headphone_volume == 50
    assert received == []


