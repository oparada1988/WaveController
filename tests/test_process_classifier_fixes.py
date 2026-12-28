"""Tests for desktop interpreter collision prevention and Game Channel tooltip safety."""

import ast
import os
from pathlib import Path
from unittest import mock

from wavecontroller.engine.graph import process_classifier
from wavecontroller.engine.pipewire_manager import PipeWireManager


def test_dynamic_desktop_registry_ignores_generic_interpreters(tmp_path):
    desktop_dir = tmp_path / "applications"
    desktop_dir.mkdir()

    # Interpreter-launched app with generic main.py (like MPRIS OBS Overlay)
    (desktop_dir / "mpris-obs-overlay.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=MPRIS OBS Overlay\n"
        'Exec=/usr/bin/python3 "/home/user/Github Projects/MPRIS-OBS-Overlay/main.py"\n'
        "Icon=audio-x-generic\n"
        "Categories=AudioVideo;Utility;\n",
        encoding="utf-8",
    )
    # Interpreter-launched app with distinctive script name
    (desktop_dir / "custom-synth.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Custom Synth\n"
        "Exec=/usr/bin/python3.14 /opt/synth/mysynth_app.py\n"
        "Icon=audio-card\n"
        "Categories=Audio;\n",
        encoding="utf-8",
    )
    # Native binary app (must still register its binary key)
    (desktop_dir / "org.example.Audacious.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Audacious\n"
        "Exec=/usr/bin/audacious %U\n"
        "Icon=audacious\n"
        "Categories=AudioVideo;Player;\n",
        encoding="utf-8",
    )

    # Reset cache and point discovery strictly to our temporary desktop dir
    process_classifier._DYNAMIC_DESKTOP_REGISTRY = {}
    process_classifier._DYNAMIC_DESKTOP_REGISTRY_TS = 0.0

    with mock.patch("os.path.expanduser", side_effect=lambda p: str(desktop_dir) if "applications" in p else p), \
         mock.patch("os.path.isdir", side_effect=lambda d: d == str(desktop_dir)):
        reg = process_classifier.get_dynamic_audio_desktop_registry(max_age_s=0.0)

    # Generic interpreters & generic main.py MUST NEVER be registered
    assert "python3" not in reg
    assert "python3.14" not in reg
    assert "main" not in reg
    assert "main.py" not in reg

    # Unique desktop IDs, distinctive scripts, and native binaries ARE registered
    assert reg["mpris-obs-overlay"] == ("MPRIS OBS Overlay", "audio-x-generic")
    assert reg["mysynth_app"] == ("Custom Synth", "audio-card")
    assert reg["audacious"] == ("Audacious", "audacious")


def test_proc_scanner_skips_wavecontroller_and_unrelated_python_processes(tmp_path):
    fake_proc = {
        "1001": ("python3", b"/usr/bin/python3\x00/usr/bin/networkd-dispatcher\x00"),
        "1002": ("python3", b"/usr/bin/python3\x00/home/oscar/.local/share/wavecontroller/main.py\x00"),
        "1003": ("python3", b"/usr/bin/python3\x00/home/oscar/Github Projects/MPRIS-OBS-Overlay/main.py\x00"),
    }

    pm = PipeWireManager.__new__(PipeWireManager)
    pm._proc_apps_cache_ts = 0.0
    pm._proc_apps_cache = []
    pm.resolve_icon_for_app = lambda name: "audio-x-generic-symbolic"

    known = {
        "mpris-obs-overlay": ("MPRIS OBS Overlay", "audio-x-generic"),
        "python3": ("Should Never Match", "audio-x-generic"),
    }

    real_open = open

    def fake_open(path, mode="r", *args, **kwargs):
        s = str(path)
        if s.startswith("/proc/"):
            parts = s.split("/")
            pid, leaf = parts[2], parts[3]
            comm, cmdline = fake_proc[pid]
            import io
            if leaf == "comm":
                return io.StringIO(comm + "\n")
            if leaf == "cmdline":
                return io.BytesIO(cmdline)
        return real_open(path, mode, *args, **kwargs)

    # 1. With only networkd-dispatcher & WaveController running (MPRIS OBS Overlay NOT running)
    only_system = {"1001": fake_proc["1001"], "1002": fake_proc["1002"]}
    with mock.patch("wavecontroller.engine.pipewire_manager.safe_pw_dump", return_value=[]), \
         mock.patch("wavecontroller.engine.pipewire_manager.get_known_audio_applications", return_value=known), \
         mock.patch("os.listdir", return_value=list(only_system.keys())), \
         mock.patch("builtins.open", side_effect=fake_open):
        apps_without_mpris = pm.get_active_application_streams()

    assert [a["name"] for a in apps_without_mpris] == []

    # 2. When MPRIS OBS Overlay IS actually running, its path matches `mpris-obs-overlay`
    pm._proc_apps_cache_ts = 0.0
    with mock.patch("wavecontroller.engine.pipewire_manager.safe_pw_dump", return_value=[]), \
         mock.patch("wavecontroller.engine.pipewire_manager.get_known_audio_applications", return_value=known), \
         mock.patch("os.listdir", return_value=list(fake_proc.keys())), \
         mock.patch("builtins.open", side_effect=fake_open):
        apps_with_mpris = pm.get_active_application_streams()

    assert [a["name"] for a in apps_with_mpris] == ["MPRIS OBS Overlay"]


def test_populate_game_rows_has_no_undefined_app_name_or_app_bin():
    src = Path("/home/oscar/Github Projects/WaveController/wavecontroller/views/mixer_matrix.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    found = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "populate_game_rows":
            found = True
            loaded_names = {
                n.id for n in ast.walk(node)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            }
            assert "app_name" not in loaded_names
            assert "app_bin" not in loaded_names
            assert "game_name" in loaded_names
            assert "game_bin" in loaded_names
    assert found
