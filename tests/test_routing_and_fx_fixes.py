"""
Offline unit tests for WaveController Phases 1-4 fixes:
  - Phase 1: _sync_unassigned_app_streams() virtual-sink respect, lock guard,
             ephemeral stream filter, and AUX0/AUX1 stereo port linking
  - Phase 2: Per-channel serialized & coalesced reload_channel_fx()
  - Phase 3: Smart Elgato startup recovery guard (skip when no Elgato device present)
  - Phase 4: Safe tar.gz extraction & prebuilt native sidecar release URLs

Strictly offline — zero live PipeWire, USB hardware, or network calls.
"""

from __future__ import annotations

import io
import sys
import tarfile
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from wavecontroller.engine import pipewire_manager as pwm
from wavecontroller.engine import updater
from wavecontroller.engine.usb_hardware import USBHardwareManager


def _make_bare_pw_manager() -> pwm.PipeWireManager:
    """Creates a PipeWireManager instance without invoking PipeWire startup threads."""
    mgr = pwm.PipeWireManager.__new__(pwm.PipeWireManager)
    mgr._lock = threading.RLock()
    mgr._unassigned_sync_lock = threading.Lock()
    mgr._fx_reload_guard = threading.Lock()
    mgr._fx_reload_active = set()
    mgr._fx_reload_pending = set()
    mgr._fx_reload_debounce_sec = 0.015
    mgr._bound_unassigned_nodes = set()
    mgr.assigned_apps = {}
    mgr.channels = [
        {"id": "mic", "name": "Microphone", "type": "source", "expose_sink": False},
        {"id": "desktop_audio", "name": "Desktop Audio", "type": "virtual", "expose_sink": True},
    ]
    mgr.mixes = []
    return mgr


# ---------------------------------------------------------------------------
# Phase 1A: _sync_unassigned_app_streams()
# ---------------------------------------------------------------------------

def test_unassigned_stream_on_exposed_virtual_sink_is_not_hijacked_when_defaults_disabled():
    mgr = _make_bare_pw_manager()

    pw_nodes = [
        {
            "id": 401,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Stream/Output/Audio",
                    "node.name": "Firefox",
                    "application.name": "Firefox",
                    "application.process.binary": "firefox",
                }
            },
        },
        # Stream explicitly targeting exposed sink via target.object
        {
            "id": 402,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Stream/Output/Audio",
                    "node.name": "Chromium",
                    "application.name": "Chromium",
                    "application.process.binary": "chrome",
                    "target.object": "WaveController_Channel_desktop_audio",
                }
            },
        },
        # Ephemeral / unnamed streams that must be skipped
        {
            "id": 403,
            "type": "PipeWire:Interface:Node",
            "info": {"props": {"media.class": "Stream/Output/Audio", "node.name": "unnamed-probe"}},
        },
        {
            "id": 404,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "media.class": "Stream/Output/Audio",
                    "node.name": "bell",
                    "application.name": "libcanberra",
                    "application.process.binary": "pw-play",
                }
            },
        },
    ]

    out_ports = [
        "501 Firefox:output_FL",
        "502 Firefox:output_FR",
        "503 Chromium:output_FL",
        "504 Chromium:output_FR",
    ]
    in_ports = [
        "601 alsa_output.pci-0000:playback_FL",
        "602 alsa_output.pci-0000:playback_FR",
        "603 WaveController_Channel_desktop_audio:playback_FL",
        "604 WaveController_Channel_desktop_audio:playback_FR",
    ]
    port_meta = {
        "501": {"node_id": 401},
        "502": {"node_id": 401},
        "503": {"node_id": 402},
        "504": {"node_id": 402},
    }
    # Firefox is already linked by the user to WaveController_Channel_desktop_audio
    links_map = {
        "501": {"603 WaveController_Channel_desktop_audio:playback_FL"},
        "502": {"604 WaveController_Channel_desktop_audio:playback_FR"},
    }

    with (
        mock.patch.object(pwm.config_manager, "get", side_effect=lambda k, d=None: False if k == "system_defaults_enabled" else d),
        mock.patch.object(mgr, "_get_default_sink_playback_ports", return_value=in_ports[:2]),
        mock.patch.object(pwm, "safe_pw_dump", return_value=pw_nodes),
        mock.patch.object(pwm, "pw_set_metadata") as mock_set_meta,
        mock.patch.object(pwm, "pw_unlink_ports") as mock_unlink,
        mock.patch.object(pwm, "pw_link_ports") as mock_link,
    ):
        mgr._sync_unassigned_app_streams(
            out_ports=out_ports,
            in_ports=in_ports,
            links_map=links_map,
            port_meta=port_meta,
        )

    mock_set_meta.assert_not_called()
    mock_unlink.assert_not_called()
    mock_link.assert_not_called()


def test_unassigned_stream_lock_prevents_concurrent_duplicate_bindings():
    mgr = _make_bare_pw_manager()
    entered = threading.Event()
    release = threading.Event()

    def _slow_dump():
        entered.set()
        release.wait(timeout=2.0)
        return []

    with (
        mock.patch.object(pwm.config_manager, "get", return_value=False),
        mock.patch.object(mgr, "_get_default_sink_playback_ports", return_value=["10 alsa_output.x:playback_FL"]),
        mock.patch.object(pwm, "safe_pw_dump", side_effect=_slow_dump) as mock_dump,
    ):
        t1 = threading.Thread(
            target=mgr._sync_unassigned_app_streams,
            kwargs={"out_ports": [], "in_ports": ["10 alsa_output.x:playback_FL"], "links_map": {}, "port_meta": {}},
        )
        t1.start()
        assert entered.wait(timeout=1.0)

        # Second concurrent invocation must immediately skip instead of racing
        mgr._sync_unassigned_app_streams(
            out_ports=[],
            in_ports=["10 alsa_output.x:playback_FL"],
            links_map={},
            port_meta={},
        )
        release.set()
        t1.join(timeout=2.0)

    assert mock_dump.call_count == 1


# ---------------------------------------------------------------------------
# Phase 1B: AUX0 / AUX1 Stereo Port Classification & Linking
# ---------------------------------------------------------------------------

def test_link_stereo_ports_supports_focusrite_aux0_aux1():
    mgr = _make_bare_pw_manager()
    src_ports = [
        "101 alsa_input.usb-Focusrite_Scarlett_2i2:capture_AUX0",
        "102 alsa_input.usb-Focusrite_Scarlett_2i2:capture_AUX1",
        "103 alsa_input.usb-Focusrite_Scarlett_2i2:capture_AUX2",
        "104 alsa_input.usb-Focusrite_Scarlett_2i2:capture_AUX10",
    ]
    dst_ports = [
        "201 input.WaveController_submix_mic_chat_mix:input_FL",
        "202 input.WaveController_submix_mic_chat_mix:input_FR",
    ]

    with mock.patch.object(pwm, "pw_link_ports") as mock_link:
        mgr._link_stereo_ports(src_ports, dst_ports, unlink=False, links_map={})

    linked_pairs = [(call.args[0], call.args[1]) for call in mock_link.call_args_list]
    assert linked_pairs == [("101", "201"), ("102", "202")]


def test_classify_stereo_port_supports_1_indexed_aux_and_single_mono_aux():
    zero_idx, aux_zero = pwm.PipeWireManager._detect_port_indexing(["capture_aux1", "capture_aux2"])
    assert not zero_idx and not aux_zero
    assert pwm.PipeWireManager._classify_stereo_port("capture_aux1", zero_idx, aux_zero, False) == (True, False, False)
    assert pwm.PipeWireManager._classify_stereo_port("capture_aux2", zero_idx, aux_zero, False) == (False, True, False)

    # Single mono AUX0 port links cleanly to both FL & FR
    z_m, a_m = pwm.PipeWireManager._detect_port_indexing(["capture_aux0"])
    is_fl, is_fr, is_mono = pwm.PipeWireManager._classify_stereo_port("capture_aux0", z_m, a_m, True)
    assert is_fl and not is_fr and is_mono


# ---------------------------------------------------------------------------
# Phase 2: Serialized & Coalesced reload_channel_fx()
# ---------------------------------------------------------------------------

def test_reload_channel_fx_serializes_and_coalesces_rapid_toggles():
    mgr = _make_bare_pw_manager()

    active_now = 0
    max_concurrent = 0
    start_calls = 0
    state_lock = threading.Lock()
    done_event = threading.Event()

    class _FakeChain:
        def start(self):
            nonlocal active_now, max_concurrent, start_calls
            with state_lock:
                active_now += 1
                max_concurrent = max(max_concurrent, active_now)
                start_calls += 1
            time.sleep(0.03)
            with state_lock:
                active_now -= 1

    class _FakeFXManager:
        def __init__(self):
            self._chain = _FakeChain()

        def is_fx_enabled(self, ch_id):
            return True

        def has_active_effects(self, ch_id):
            return True

        def get_chain(self, ch_id):
            return self._chain

        def stop_fx_node(self, ch_id):
            pass

    mgr.fx_manager = _FakeFXManager()

    def _fake_sync(channel_id=None):
        done_event.set()

    mgr._sync_channel_audio_routing = _fake_sync

    # Fire 5 rapid toggles on the same channel
    for _ in range(5):
        mgr.reload_channel_fx("mic")

    assert done_event.wait(timeout=2.0)
    # Wait briefly for worker thread to exit cleanly
    deadline = time.time() + 1.5
    while "mic" in mgr._fx_reload_active and time.time() < deadline:
        time.sleep(0.01)

    assert "mic" not in mgr._fx_reload_active
    assert max_concurrent == 1, "reload_channel_fx must never run concurrently for the same channel"
    assert 1 <= start_calls <= 2, f"Expected coalesced 1-2 reloads, got {start_calls}"


# ---------------------------------------------------------------------------
# Phase 3: Smart Elgato Startup Recovery Guard
# ---------------------------------------------------------------------------

def test_elgato_startup_recovery_skips_when_no_elgato_present():
    hw = USBHardwareManager.__new__(USBHardwareManager)
    hw._startup_capture_recovery_done = False
    hw.discovered_devices = {
        "focusrite_scarlett": {"name": "Scarlett 2i2", "is_elgato": False},
    }

    with (
        mock.patch.object(hw, "_has_elgato_hardware_or_config", return_value=False),
        mock.patch.object(hw, "detect_connected_hardware") as mock_detect,
        mock.patch("wavecontroller.engine.usb_hardware.log") as mock_log,
    ):
        hw._reset_elgato_capture_profile_after_startup()

    assert hw._startup_capture_recovery_done is True
    mock_detect.assert_not_called()
    mock_log.warning.assert_not_called()


# ---------------------------------------------------------------------------
# Phase 4: Safe tar.gz Extraction & Prebuilt Native Sidecar URLs
# ---------------------------------------------------------------------------

def test_prebuilt_sidecar_urls_and_safe_tar_extraction(tmp_path):
    urls = updater.prebuilt_sidecar_release_urls(
        "oparada1988/WaveController", "0.1.0.0", rust_target="x86_64-gnu"
    )
    assert urls[0][0].endswith("/refs/heads/dist/wavecontroller-native-x86_64-gnu.tar.gz?v=0.1.0.0")
    assert urls[1][0].endswith("/releases/download/v0.1.0.0/wavecontroller-native-linux-x86_64.tar.gz")
    assert urls[2][0].endswith("/releases/latest/download/wavecontroller-native-linux-x86_64.tar.gz")

    good_tar = tmp_path / "good.tar.gz"
    with tarfile.open(good_tar, "w:gz") as tf:
        data = b"#!/bin/sh\nexit 0\n"
        info = tarfile.TarInfo(name="wavecontroller-pw-control")
        info.size = len(data)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(data))

    out = updater.extract_tar_safely(good_tar, tmp_path / "extracted")
    assert (out / "wavecontroller-pw-control").is_file()

    # Path traversal must be rejected
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        data = b"nope"
        info = tarfile.TarInfo(name="../escape")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with pytest.raises(RuntimeError, match="unsafe file paths"):
        updater.extract_tar_safely(evil_tar, tmp_path / "evil_out")


# ---------------------------------------------------------------------------
# Phase 5: Elgato Native Duplex Profile & Pro-Audio AUX Playback Port Routing
# ---------------------------------------------------------------------------

def test_resolve_physical_device_ports_handles_aux_and_stereo():
    from wavecontroller.engine.graph.stream_resolver import resolve_physical_device_ports

    # 1. Pro-Audio 0-indexed AUX0/AUX1 on XLR Dock MK.2
    pro_ports = [
        "101 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX0",
        "102 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX1",
    ]
    fl, fr = resolve_physical_device_ports("Elgato Wave XLR Dock MK.2", pro_ports)
    assert fl == {"alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX0"}
    assert fr == {"alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX1"}

    # 2. 1-indexed multi-channel AUX1..AUX4 (e.g., Focusrite Scarlett) -> picks AUX1/AUX2 only
    scarlett_ports = [
        "201 alsa_output.usb-Focusrite_Scarlett_4i4-00.pro-output-0:playback_AUX1",
        "202 alsa_output.usb-Focusrite_Scarlett_4i4-00.pro-output-0:playback_AUX2",
        "203 alsa_output.usb-Focusrite_Scarlett_4i4-00.pro-output-0:playback_AUX3",
        "204 alsa_output.usb-Focusrite_Scarlett_4i4-00.pro-output-0:playback_AUX4",
    ]
    fl, fr = resolve_physical_device_ports("Focusrite Scarlett 4i4", scarlett_ports)
    assert fl == {"alsa_output.usb-Focusrite_Scarlett_4i4-00.pro-output-0:playback_AUX1"}
    assert fr == {"alsa_output.usb-Focusrite_Scarlett_4i4-00.pro-output-0:playback_AUX2"}

    # 3. Standard Analog Stereo FL/FR
    analog_ports = [
        "301 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo:playback_FL",
        "302 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo:playback_FR",
    ]
    fl, fr = resolve_physical_device_ports("Elgato Wave XLR Dock MK.2", analog_ports)
    assert fl == {"alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo:playback_FL"}
    assert fr == {"alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.analog-stereo:playback_FR"}


def test_sink_manager_personal_mix_fallback_links_pro_audio_aux_ports():
    from wavecontroller.engine.routing import sink_manager as sm_mod

    sm = sm_mod.SubmixSinkManager()
    linked = []

    out_ports = [
        "10 WaveController_personal_mix_Sink:monitor_FL",
        "11 WaveController_personal_mix_Sink:monitor_FR",
    ]
    in_ports = [
        "20 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX0",
        "21 alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX1",
    ]
    mixes = [{"id": "personal_mix", "type": "sink", "target_device": "NonExistentOldDevice"}]

    with (
        mock.patch.object(sm_mod, "pw_link_ports", side_effect=lambda s, d: linked.append((s, d))),
        mock.patch.object(sm_mod, "pw_unlink_ports"),
    ):
        sm.sync_physical_output_routing(
            mixes,
            out_ports=out_ports,
            in_ports=in_ports,
            get_mix_mute_fn=lambda _: False,
            links_map={},
        )

    assert (
        "WaveController_personal_mix_Sink:monitor_FL",
        "alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX0",
    ) in linked
    assert (
        "WaveController_personal_mix_Sink:monitor_FR",
        "alsa_output.usb-Elgato_Elgato_Wave_XLR_Dock_MK.2_AB2JI628122729-00.pro-output-0:playback_AUX1",
    ) in linked


def test_ensure_elgato_card_profile_prefers_analog_duplex_over_pro_audio():
    # 1. XLR Dock MK.2 stuck on pro-audio -> switches to output:analog-stereo+input:analog-stereo (index 1)
    hw = USBHardwareManager.__new__(USBHardwareManager)
    hw._profile_enforced_cards = set()
    mk2_objs = [{
        "id": 317,
        "info": {
            "params": {
                "Profile": [{"index": 9, "name": "pro-audio"}],
                "EnumProfile": [
                    {"index": 0, "name": "off"},
                    {"index": 1, "name": "output:analog-stereo+input:analog-stereo"},
                    {"index": 4, "name": "output:iec958-stereo+input:analog-stereo"},
                    {"index": 9, "name": "pro-audio"},
                ],
            }
        },
    }]
    ok_res = mock.MagicMock(returncode=0, stderr="")
    with mock.patch("wavecontroller.engine.usb_hardware.subprocess.run", return_value=ok_res) as mock_run:
        hw._ensure_elgato_card_profile(317, objects=mk2_objs)
    mock_run.assert_called_once()
    assert mock_run.call_args[0][0] == ["wpctl", "set-profile", "317", "1"]
    assert 317 in hw._profile_enforced_cards

    # 2. Wave XLR Gen 1 already on output:iec958-stereo+input:mono-fallback -> untouched
    hw_gen1 = USBHardwareManager.__new__(USBHardwareManager)
    hw_gen1._profile_enforced_cards = set()
    gen1_ok_objs = [{
        "id": 401,
        "info": {
            "params": {
                "Profile": [{"index": 2, "name": "output:iec958-stereo+input:mono-fallback"}],
                "EnumProfile": [
                    {"index": 1, "name": "output:analog-stereo+input:mono-fallback"},
                    {"index": 2, "name": "output:iec958-stereo+input:mono-fallback"},
                    {"index": 5, "name": "pro-audio"},
                ],
            }
        },
    }]
    with mock.patch("wavecontroller.engine.usb_hardware.subprocess.run", return_value=ok_res) as mock_run:
        hw_gen1._ensure_elgato_card_profile(401, objects=gen1_ok_objs)
    mock_run.assert_not_called()
    assert 401 in hw_gen1._profile_enforced_cards

    # 3. Wave XLR Gen 1 stuck on pro-audio -> switches to output:analog-stereo+input:mono-fallback (index 1)
    hw_gen1_pro = USBHardwareManager.__new__(USBHardwareManager)
    hw_gen1_pro._profile_enforced_cards = set()
    gen1_pro_objs = [{
        "id": 402,
        "info": {
            "params": {
                "Profile": [{"index": 5, "name": "pro-audio"}],
                "EnumProfile": [
                    {"index": 1, "name": "output:analog-stereo+input:mono-fallback"},
                    {"index": 2, "name": "output:iec958-stereo+input:mono-fallback"},
                    {"index": 5, "name": "pro-audio"},
                ],
            }
        },
    }]
    with mock.patch("wavecontroller.engine.usb_hardware.subprocess.run", return_value=ok_res) as mock_run:
        hw_gen1_pro._ensure_elgato_card_profile(402, objects=gen1_pro_objs)
    mock_run.assert_called_once()
    assert mock_run.call_args[0][0] == ["wpctl", "set-profile", "402", "1"]

    # 4. Card exposing ONLY pro-audio -> left cleanly on pro-audio
    hw_only_pro = USBHardwareManager.__new__(USBHardwareManager)
    hw_only_pro._profile_enforced_cards = set()
    only_pro_objs = [{
        "id": 403,
        "info": {
            "params": {
                "Profile": [{"index": 1, "name": "pro-audio"}],
                "EnumProfile": [
                    {"index": 0, "name": "off"},
                    {"index": 1, "name": "pro-audio"},
                ],
            }
        },
    }]
    with mock.patch("wavecontroller.engine.usb_hardware.subprocess.run", return_value=ok_res) as mock_run:
        hw_only_pro._ensure_elgato_card_profile(403, objects=only_pro_objs)
    mock_run.assert_not_called()
    assert 403 in hw_only_pro._profile_enforced_cards
