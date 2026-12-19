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


def test_list_and_remote_system_file_diff_detection(monkeypatch, tmp_path):
    src = tmp_path / "src"
    sys_dir = tmp_path / "etc"
    (src / "data").mkdir(parents=True)
    sys_dir.mkdir(parents=True)

    src_rules = src / "data" / "99-elgato-wave.rules"
    dst_rules = sys_dir / "99-elgato-wave.rules"
    src_rules.write_text("# updated v2\n", encoding="utf-8")
    dst_rules.write_text("# old v1\n", encoding="utf-8")

    src_wp = src / "data" / "51-wavecontroller-wave-xlr.conf"
    dst_wp = sys_dir / "51-wavecontroller-wave-xlr.conf"
    src_wp.write_text("# identical\n", encoding="utf-8")
    dst_wp.write_text("# identical\n", encoding="utf-8")

    specs = (
        updater.SystemFileSpec("data/99-elgato-wave.rules", dst_rules, 0o644, "udev", "udev reason"),
        updater.SystemFileSpec("data/51-wavecontroller-wave-xlr.conf", dst_wp, 0o644, "wp", "wp reason"),
    )

    # Local diff detects only the changed file
    assert updater.list_changed_system_files(src, specs=specs) == ("data/99-elgato-wave.rules",)

    # Remote pre-download SHA-256 check matches the same changed file
    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=6.0):
        url = req.full_url
        if url.endswith("data/99-elgato-wave.rules"):
            return _FakeResp(b"# updated v2\n")
        return _FakeResp(b"# identical\n")

    monkeypatch.setattr(updater.urllib.request, "urlopen", _fake_urlopen)
    assert updater.check_remote_system_files_changed("oparada1988/WaveController", specs=specs) == (
        "data/99-elgato-wave.rules",
    )


def test_apply_system_files_via_pkexec_strictly_gated_and_handles_cancel(monkeypatch, tmp_path):
    install_dir = tmp_path / "inst"
    (install_dir / "data").mkdir(parents=True)
    src_rules = install_dir / "data" / "99-elgato-wave.rules"
    src_rules.write_text("# new rules\n", encoding="utf-8")
    dst_rules = tmp_path / "etc" / "99-elgato-wave.rules"

    specs = (
        updater.SystemFileSpec("data/99-elgato-wave.rules", dst_rules, 0o644, "udev", "udev reason"),
    )

    # Empty changed list must NEVER invoke pkexec
    called = []
    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/pkexec" if name == "pkexec" else None)
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **kw: called.append(a))
    ok, _msg = updater.apply_system_files_via_pkexec(install_dir, (), specs=specs)
    assert ok is True
    assert called == []

    # Missing pkexec fails gracefully without raising
    monkeypatch.setattr(updater.shutil, "which", lambda name: None)
    ok, msg = updater.apply_system_files_via_pkexec(install_dir, ("data/99-elgato-wave.rules",), specs=specs)
    assert ok is False
    assert "pkexec" in msg

    # User dismisses polkit prompt (rc=126) -> graceful cancellation message
    class _FakeRes:
        def __init__(self, rc, stderr=""):
            self.returncode = rc
            self.stderr = stderr
            self.stdout = ""

    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/pkexec" if name == "pkexec" else None)
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **kw: _FakeRes(126))
    ok, msg = updater.apply_system_files_via_pkexec(install_dir, ("data/99-elgato-wave.rules",), specs=specs)
    assert ok is False
    assert "cancelled" in msg.lower()

    # Approved polkit run (rc=0) passes install + udevadm reload
    captured_cmd = []
    def _fake_ok(cmd, **kw):
        captured_cmd.extend(cmd)
        return _FakeRes(0)

    monkeypatch.setattr(updater.subprocess, "run", _fake_ok)
    ok, msg = updater.apply_system_files_via_pkexec(install_dir, ("data/99-elgato-wave.rules",), specs=specs)
    assert ok is True
    assert captured_cmd[0] == "/usr/bin/pkexec"
    assert "install -D -m 0644" in captured_cmd[3]
    assert "udevadm control --reload-rules" in captured_cmd[3]


def test_fetch_remote_version_prefers_dist_branch_and_falls_back_on_404(monkeypatch):
    class _FakeResp:
        def __init__(self, body: bytes):
            self._body = body
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    seen_urls: list[str] = []

    def _dist_present(req, timeout=12.0):
        seen_urls.append(req.full_url)
        if "/refs/heads/dist/version" in req.full_url:
            return _FakeResp(b"0.1.1.1\n")
        return _FakeResp(b"0.9.9.9\n")

    monkeypatch.setattr(updater.urllib.request, "urlopen", _dist_present)
    assert updater.fetch_remote_version("oparada1988/WaveController") == "0.1.1.1"
    assert seen_urls == ["https://raw.githubusercontent.com/oparada1988/WaveController/refs/heads/dist/version"]

    # When dist/version is 404, cleanly fall back to main/version
    seen_urls.clear()

    def _dist_missing(req, timeout=12.0):
        seen_urls.append(req.full_url)
        if "/refs/heads/dist/version" in req.full_url:
            raise updater.urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        return _FakeResp(b"0.1.0.2\n")

    monkeypatch.setattr(updater.urllib.request, "urlopen", _dist_missing)
    assert updater.fetch_remote_version("oparada1988/WaveController") == "0.1.0.2"
    assert len(seen_urls) == 2
    assert seen_urls[0].endswith("/refs/heads/dist/version")
    assert seen_urls[1].endswith("/refs/heads/main/version")


def test_update_pipeline_rejects_stale_archive_version(monkeypatch, tmp_path):
    # Build a valid signed zip that still contains the OLD version 0.1.0.1
    stale_zip = tmp_path / "stale.zip"
    with zipfile.ZipFile(stale_zip, "w") as zf:
        zf.writestr("WaveController-main/main.py", "print('ok')\n")
        zf.writestr("WaveController-main/version", "0.1.0.1\n")
        zf.writestr("WaveController-main/wavecontroller/__init__.py", '__version__ = "0.1.0.1"\n')
    stale_bytes = stale_zip.read_bytes()
    stale_sha = hashlib.sha256(stale_bytes).hexdigest()

    def _fake_download(url, dest, on_progress, ulog, timeout=300.0):
        assert "?v=0.1.0.2" in url
        dest.write_bytes(stale_bytes)
        on_progress(0.88)
        return len(stale_bytes)

    monkeypatch.setattr(updater, "_download_with_progress", _fake_download)
    monkeypatch.setattr(updater, "_fetch_remote_sha256", lambda url, timeout=20.0: stale_sha)

    events: list[tuple[str, object]] = []
    ulog = updater.UpdaterLogger(tmp_path / "updater.log")
    try:
        with pytest.raises(RuntimeError, match="still publishing"):
            updater._run_update_pipeline_inner(
                repo="oparada1988/WaveController",
                local_version="0.1.0.1",
                remote_version="0.1.0.2",
                on_event=lambda k, v: events.append((k, v)),
                ulog=ulog,
            )
    finally:
        ulog.close()


def test_read_extracted_version_prefers_init_py(tmp_path):
    src = tmp_path / "src"
    (src / "wavecontroller").mkdir(parents=True)
    (src / "version").write_text("0.1.0.2\n", encoding="utf-8")
    (src / "wavecontroller" / "__init__.py").write_text('__version__ = "0.1.1.1"\n', encoding="utf-8")
    assert updater.read_extracted_version(src) == "0.1.1.1"
