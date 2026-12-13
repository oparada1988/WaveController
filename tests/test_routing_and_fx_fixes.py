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
    urls = updater.prebuilt_sidecar_release_urls("oparada1988/WaveController", "0.1.0.0")
    assert urls[0][0].endswith("/releases/download/v0.1.0.0/wavecontroller-native-linux-x86_64.tar.gz")
    assert urls[1][0].endswith("/releases/latest/download/wavecontroller-native-linux-x86_64.tar.gz")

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
