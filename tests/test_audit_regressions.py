"""Regression tests locking in critical fixes from the WaveController code audit."""

import copy
import fcntl
import json
import os
import struct
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

from wavecontroller.engine import usb_hardware
from wavecontroller.engine.config_manager import ConfigManager
from wavecontroller.engine.metering.capture_driver import drain_and_calc_peaks_with_activity
from wavecontroller.engine.plugins.scanner import PluginScanner
from wavecontroller.engine.usb_hardware import USBHardwareManager


def test_config_manager_does_not_mutate_default_config(tmp_path, monkeypatch):
    """ConfigManager._load and reset_to_defaults must deep-copy DEFAULT_CONFIG."""
    snapshot_before = copy.deepcopy(ConfigManager.DEFAULT_CONFIG)
    monkeypatch.setenv("WAVECONTROLLER_CONFIG_DIR", str(tmp_path))

    cm = ConfigManager()
    cm._data["mixes"].append({"id": "temp_test", "name": "Temp"})
    cm._data["hardware_settings"]["gain_db"] = 77

    assert ConfigManager.DEFAULT_CONFIG == snapshot_before

    cm.reset_to_defaults()
    cm._data["channels"].append({"id": "temp_ch", "name": "Temp Ch"})
    assert ConfigManager.DEFAULT_CONFIG == snapshot_before


def test_plugin_scanner_remove_installed_plugin_does_not_resurrect(tmp_path, monkeypatch):
    """Removing an installed plugin must delete its key from manifest.json on disk."""
    manifest_file = tmp_path / "manifest.json"
    keep_dir = tmp_path / "keep.lv2"
    remove_dir = tmp_path / "remove.lv2"
    keep_dir.mkdir()
    remove_dir.mkdir()
    monkeypatch.setattr(PluginScanner, "MANIFEST_FILE", str(manifest_file))

    scanner = PluginScanner.__new__(PluginScanner)
    scanner._lock = threading.RLock()
    scanner._plugins = {
        "lv2.remove": SimpleNamespace(
            id="lv2.remove",
            name="RemoveMe",
            path=str(remove_dir),
            is_user_installed=True,
        ),
    }
    scanner._manifest = {
        str(keep_dir): {"name": "KeepMe", "format": "LV2"},
        str(remove_dir): {"name": "RemoveMe", "format": "LV2"},
    }
    scanner._save_manifest(merge_existing=False)

    ok, msg = scanner.remove_installed_plugin("lv2.remove")
    assert ok is True, msg
    assert not remove_dir.exists()

    reloaded = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert str(keep_dir) in reloaded
    assert str(remove_dir) not in reloaded


def _make_pipe_proc(payload: bytes):
    r_fd, w_fd = os.pipe()
    flags = fcntl.fcntl(r_fd, fcntl.F_GETFL)
    fcntl.fcntl(r_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    os.write(w_fd, payload)
    os.close(w_fd)
    r_file = os.fdopen(r_fd, "rb", buffering=0)
    proc = SimpleNamespace(stdout=r_file, poll=lambda: None, _au_header_stripped=True)
    return proc, r_file


def test_capture_driver_silence_fast_path_and_stereo_peaks():
    """Zero bytes return exact 0.0 silence; active PCM returns accurate perceptual stereo peaks."""
    proc, r_file = _make_pipe_proc(b"\x00" * 1024)
    try:
        l, r, got_pcm, has_sig = drain_and_calc_peaks_with_activity(proc, channels=2)
        assert (l, r, got_pcm, has_sig) == (0.0, 0.0, True, False)
    finally:
        r_file.close()

    # Stereo s16le: L=+8192 (0.25), R=-32768 (1.0)
    frames = struct.pack("<hh", 8192, -32768) * 64
    proc2, r_file2 = _make_pipe_proc(frames)
    try:
        l2, r2, got_pcm2, has_sig2 = drain_and_calc_peaks_with_activity(proc2, channels=2)
        assert got_pcm2 is True
        assert has_sig2 is True
        assert 0.5 < l2 < r2 <= 1.0
        assert r2 == 1.0
    finally:
        r_file2.close()


def test_get_elgato_device_info_use_cached_skips_usb_io(monkeypatch):
    """IPC 30 FPS get_peaks path (use_cached=True) must never invoke synchronous USB reads."""
    hw = USBHardwareManager.__new__(USBHardwareManager)
    elg = MagicMock()
    dev = MagicMock()
    elg.active_connected_device = dev
    elg.last_state = {
        "connected": True,
        "gain_db": 40,
        "hp_volume_pct": 75,
        "monitor_mix_pct": 50,
        "dial_mode": 0,
        "mute": False,
        "phantom_48v": True,
        "clipguard": True,
        "lowcut": False,
    }
    monkeypatch.setattr(usb_hardware, "elgato_manager", elg)

    info = hw.get_elgato_device_info(use_cached=True)
    assert info["connected"] is True
    assert info["gain_db"] == 40
    assert info["hp_volume_pct"] == 75
    assert info["monitor_mix_pct"] == 50
    assert info["dial_mode"] == 0
    assert info["mute"] is False
    dev.get_all_state.assert_not_called()
    elg.get_device.assert_not_called()
