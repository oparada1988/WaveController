"""
Offline unit tests for WaveController's Ballista-style self-updater engine.
Zero live PipeWire, USB hardware, or network calls.
"""

from __future__ import annotations

import hashlib
import os
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from wavecontroller import __version__
from wavecontroller.engine import updater


def test_root_version_file_matches_package_version():
    version_file = REPO_ROOT / "version"
    assert version_file.is_file(), "Root `version` file must exist for Ballista-style update checks"
    assert version_file.read_text(encoding="utf-8").strip() == __version__


def test_semver_four_segment_and_three_segment_comparisons():
    # WaveController 4-part versioning (public.beta.alpha.pre-alpha)
    assert updater.is_newer_version("0.1.0.1", "0.1.0.0")
    assert updater.is_newer_version("0.1.1.0", "0.1.0.9")
    assert updater.is_newer_version("0.2.0.0", "0.1.9.9")
    assert updater.is_newer_version("1.0.0.0", "0.9.9.9")
    assert updater.is_newer_version("v0.1.0.1", "0.1.0.0")
    assert updater.is_newer_version("0.1.0.1", "0.1.0")

    # Standard 3-part SemVer compatibility
    assert updater.is_newer_version("0.2.4", "0.2.3")
    assert updater.is_newer_version("1.0.0", "0.9.9")

    # Equal, older, empty, or malformed remote versions must NEVER prompt a downgrade
    assert not updater.is_newer_version("0.1.0.0", "0.1.0.0")
    assert not updater.is_newer_version("0.1.0", "0.1.0.0")
    assert not updater.is_newer_version("0.0.9.9", "0.1.0.0")
    assert not updater.is_newer_version("0.0.9.0", "0.1.0.0")
    assert not updater.is_newer_version("", "0.1.0.0")
    assert not updater.is_newer_version("not-a-version", "0.1.0.0")
    assert not updater.is_newer_version("0.1.x.0", "0.1.0.0")


def test_urls_match_wavecontroller_repository():
    assert (
        updater.changelog_web_url("oparada1988/WaveController")
        == "https://github.com/oparada1988/WaveController/blob/main/CHANGELOG.md"
    )
    assert (
        updater.releases_web_url("oparada1988/WaveController")
        == "https://github.com/oparada1988/WaveController/releases"
    )


def test_detect_install_mode_classifies_system_user_and_dev(monkeypatch, tmp_path):
    fake_data_home = tmp_path / "share"
    user_install_file = fake_data_home / "wavecontroller" / "wavecontroller" / "engine" / "updater.py"
    user_install_file.parent.mkdir(parents=True)
    user_install_file.write_text("# user install\n", encoding="utf-8")

    monkeypatch.setenv("XDG_DATA_HOME", str(fake_data_home))

    assert updater.detect_install_mode(user_install_file) == updater.InstallMode.USER_INSTALL
    assert (
        updater.detect_install_mode("/usr/share/wavecontroller/wavecontroller/engine/updater.py")
        == updater.InstallMode.SYSTEM_PACKAGE
    )
    assert updater.detect_install_mode(REPO_ROOT / "wavecontroller" / "engine" / "updater.py") == (
        updater.InstallMode.DEV_CHECKOUT
    )


def test_sha256_verification_and_safe_zip_extraction(tmp_path):
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("WaveController-main/main.py", "print('ok')\n")
        zf.writestr("WaveController-main/wavecontroller/__init__.py", '__version__ = "0.1.0.1"\n')

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert updater.verify_file_sha256(archive, f"{digest}  source.zip\n")
    assert updater.verify_file_sha256(archive, digest.upper())
    assert not updater.verify_file_sha256(archive, "0" * 64)
    assert not updater.verify_file_sha256(archive, "invalid-sha")

    extracted_root = updater.extract_zip_safely(archive, tmp_path / "out")
    assert extracted_root.name == "WaveController-main"
    assert (extracted_root / "main.py").is_file()
    assert (extracted_root / "wavecontroller" / "__init__.py").is_file()


def test_extract_zip_safely_blocks_zip_slip(tmp_path):
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "nope")

    with pytest.raises(RuntimeError, match="unsafe file paths"):
        updater.extract_zip_safely(bad_zip, tmp_path / "extract")


def test_restart_handoff_script_handles_systemd_and_wireplumber():
    script_sd = updater.build_restart_handoff_script(via_systemd=True, wireplumber_changed=True)
    assert "systemctl --user restart wireplumber.service" in script_sd
    assert "systemctl --user restart wavecontroller.service" in script_sd
    assert "busctl --user status com.oparada.WaveController" in script_sd
    assert 'exec "$2"' in script_sd

    script_direct = updater.build_restart_handoff_script(via_systemd=False, wireplumber_changed=False)
    assert "wireplumber.service" not in script_direct
    assert "wavecontroller.service" not in script_direct
    assert 'exec "$2"' in script_direct


def test_install_user_artifacts_isolated_to_temp_home(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(fake_home / ".cache"))

    # Create a pre-existing user config file to ensure updates NEVER touch it
    user_cfg = fake_home / ".config" / "WaveController" / "config.json"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text('{"custom_user_setting": true}\n', encoding="utf-8")

    # Build a synthetic source tree
    src = tmp_path / "src"
    (src / "wavecontroller" / "assets" / "plugins").mkdir(parents=True)
    (src / "assets" / "icons").mkdir(parents=True)
    (src / "data" / "wireplumber").mkdir(parents=True)
    (src / "main.py").write_text("# main\n", encoding="utf-8")
    (src / "requirements.txt").write_text("Pillow\n", encoding="utf-8")
    (src / "wavecontroller" / "__init__.py").write_text('__version__ = "0.1.0.1"\n', encoding="utf-8")
    (src / "data" / "51-wavecontroller-wave-xlr.conf").write_text("# wp\n", encoding="utf-8")
    (src / "data" / "52-wavecontroller-routing.conf").write_text("# route\n", encoding="utf-8")
    (src / "data" / "wireplumber" / "wavecontroller-route-guard.lua").write_text("-- lua\n", encoding="utf-8")

    # Fake built sidecar binary
    fake_sidecar = tmp_path / "wavecontroller-pw-control"
    fake_sidecar.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    progress_values: list[float] = []
    ulog = updater.UpdaterLogger(tmp_path / "updater.log")
    try:
        res = updater.install_user_artifacts(
            source_root=src,
            built_sidecars={"wavecontroller-pw-control": fake_sidecar},
            remote_version="0.1.0.1",
            on_install_progress=progress_values.append,
            ulog=ulog,
        )
    finally:
        ulog.close()

    assert res.remote_version == "0.1.0.1"
    assert res.installed_bin == fake_home / ".local" / "bin" / "wavecontroller"
    assert res.installed_bin.is_file()
    assert os.access(res.installed_bin, os.X_OK)
    assert res.wireplumber_changed is True
    assert res.sidecars_built == ("wavecontroller-pw-control",)

    installed_sidecar = (
        fake_home / ".local" / "share" / "wavecontroller" / "bin" / "wavecontroller-pw-control"
    )
    assert installed_sidecar.is_file()
    assert os.access(installed_sidecar, os.X_OK)

    installed_ver = fake_home / ".local" / "share" / "wavecontroller" / "version"
    assert installed_ver.read_text(encoding="utf-8").strip() == "0.1.0.1"

    desktop_file = fake_home / ".local" / "share" / "applications" / "com.oparada.WaveController.desktop"
    assert desktop_file.is_file()
    assert f"Exec={res.installed_bin}" in desktop_file.read_text(encoding="utf-8")

    # Verify user config was preserved untouched
    assert user_cfg.read_text(encoding="utf-8") == '{"custom_user_setting": true}\n'
    assert progress_values and progress_values[-1] == 1.0


def test_resolve_local_version_supports_fake_env(monkeypatch):
    monkeypatch.delenv("WAVECONTROLLER_FAKE_VERSION", raising=False)
    assert updater.resolve_local_version() == __version__
    monkeypatch.setenv("WAVECONTROLLER_FAKE_VERSION", "0.0.1.0")
    assert updater.resolve_local_version() == "0.0.1.0"
