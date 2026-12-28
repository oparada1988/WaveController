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
    repo_file = REPO_ROOT / "repo"
    assert repo_file.is_file(), "Root `repo` file must exist for updater & CLI fallback parity"
    assert repo_file.read_text(encoding="utf-8").strip() == "oparada1988/WaveController"
    updater_sh = REPO_ROOT / "updater.sh"
    assert updater_sh.is_file(), "Standalone CLI `updater.sh` fallback must exist"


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
    (src / "repo").write_text("oparada1988/WaveController\n", encoding="utf-8")
    (src / "updater.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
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
    installed_repo = fake_home / ".local" / "share" / "wavecontroller" / "repo"
    assert installed_repo.read_text(encoding="utf-8").strip() == "oparada1988/WaveController"
    installed_updater_sh = fake_home / ".local" / "share" / "wavecontroller" / "updater.sh"
    assert installed_updater_sh.is_file()
    assert os.access(installed_updater_sh, os.X_OK)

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
        if "system-files.sha256" in url:
            raise updater.urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if url.endswith("data/99-elgato-wave.rules"):
            return _FakeResp(b"# updated v2\n")
        return _FakeResp(b"# identical\n")

    monkeypatch.setattr(updater.urllib.request, "urlopen", _fake_urlopen)
    assert updater.check_remote_system_files_changed("oparada1988/WaveController", specs=specs) == (
        "data/99-elgato-wave.rules",
    )

    # Atomic single-request `dist/system-files.sha256` manifest path (zero race vs `main`)
    manifest_seen: list[str] = []
    new_rules_sha = hashlib.sha256(b"# updated v2\n").hexdigest()
    same_wp_sha = hashlib.sha256(b"# identical\n").hexdigest()
    manifest_body = (
        f"{new_rules_sha}  data/99-elgato-wave.rules\n"
        f"{same_wp_sha}  data/51-wavecontroller-wave-xlr.conf\n"
    ).encode("utf-8")

    def _fake_manifest_urlopen(req, timeout=6.0):
        manifest_seen.append(req.full_url)
        return _FakeResp(manifest_body)

    monkeypatch.setattr(updater.urllib.request, "urlopen", _fake_manifest_urlopen)
    assert updater.check_remote_system_files_changed(
        "oparada1988/WaveController", specs=specs, remote_version="0.1.0.3"
    ) == ("data/99-elgato-wave.rules",)
    assert manifest_seen == [
        "https://raw.githubusercontent.com/oparada1988/WaveController/refs/heads/dist/system-files.sha256?v=0.1.0.3"
    ]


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


def test_dist_urls_and_prebuilt_target_priority():
    assert (
        updater.dist_version_url("oparada1988/WaveController")
        == "https://raw.githubusercontent.com/oparada1988/WaveController/refs/heads/dist/version"
    )
    assert (
        updater.dist_artifact_url(
            "oparada1988/WaveController", "wavecontroller-native-x86_64-gnu.tar.gz", "0.1.1.2"
        )
        == "https://raw.githubusercontent.com/oparada1988/WaveController/refs/heads/dist/wavecontroller-native-x86_64-gnu.tar.gz?v=0.1.1.2"
    )
    assert (
        updater.dist_artifact_url("oparada1988/WaveController", "source.zip", "")
        == "https://raw.githubusercontent.com/oparada1988/WaveController/refs/heads/dist/source.zip"
    )

    x86_urls = updater.prebuilt_sidecar_release_urls(
        "oparada1988/WaveController", "0.1.1.2", rust_target="x86_64-gnu"
    )
    assert x86_urls[0][0].endswith("/refs/heads/dist/wavecontroller-native-x86_64-gnu.tar.gz?v=0.1.1.2")
    assert x86_urls[0][1].endswith("/refs/heads/dist/wavecontroller-native-x86_64-gnu.tar.gz.sha256?v=0.1.1.2")
    assert "/releases/download/v0.1.1.2/" in x86_urls[1][0]

    arm_urls = updater.prebuilt_sidecar_release_urls(
        "oparada1988/WaveController", "0.1.1.2", rust_target="aarch64-gnu"
    )
    assert len(arm_urls) == 1
    assert arm_urls[0][0].endswith("/refs/heads/dist/wavecontroller-native-aarch64-gnu.tar.gz?v=0.1.1.2")


def test_detect_rust_target_handles_arch_and_libc(monkeypatch):
    class _Proc:
        def __init__(self, stdout="", stderr="", rc=0):
            self.stdout = stdout
            self.stderr = stderr
            self.returncode = rc

    monkeypatch.setattr(updater.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **kw: _Proc(stdout="ldd (Ubuntu GLIBC 2.39) 2.39\n"))
    assert updater.detect_rust_target() == "x86_64-gnu"

    monkeypatch.setattr(updater.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **kw: _Proc(stderr="musl libc (aarch64)\n", rc=1))
    assert updater.detect_rust_target() == "aarch64-musl"

    monkeypatch.setattr(updater.platform, "machine", lambda: "riscv64")
    assert updater.detect_rust_target() is None


def test_ldd_compatibility_rejects_missing_libs_glibc_and_undefined_symbols():
    assert updater.is_ldd_output_compatible(
        True,
        "\tlibpipewire-0.3.so.0 => /usr/lib/x86_64-linux-gnu/libpipewire-0.3.so.0 (0x0)\n"
        "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x0)\n",
        "",
    )
    assert not updater.is_ldd_output_compatible(
        True, "\tlibpipewire-0.3.so.0 => not found\n", ""
    )
    assert not updater.is_ldd_output_compatible(
        True,
        "",
        "./wavecontroller-pw-control: /lib/x86_64-linux-gnu/libc.so.6: version `GLIBC_2.39' not found\n",
    )
    assert not updater.is_ldd_output_compatible(
        True, "", "undefined symbol: pw_context_new\t(./wavecontroller-pw-control)\n"
    )
    assert not updater.is_ldd_output_compatible(True, "", "not a dynamic executable\n")
    assert not updater.is_ldd_output_compatible(False, "", "")


def test_pipeline_prefers_prebuilt_sidecars_and_falls_back_selectively(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(fake_home / ".cache"))

    pkg_zip = tmp_path / "source.zip"
    with zipfile.ZipFile(pkg_zip, "w") as zf:
        zf.writestr("WaveController-main/main.py", "print('ok')\n")
        zf.writestr("WaveController-main/version", "0.1.0.2\n")
        zf.writestr("WaveController-main/repo", "oparada1988/WaveController\n")
        zf.writestr("WaveController-main/updater.sh", "#!/usr/bin/env bash\nexit 0\n")
        zf.writestr("WaveController-main/wavecontroller/__init__.py", '__version__ = "0.1.0.2"\n')
    pkg_bytes = pkg_zip.read_bytes()
    pkg_sha = hashlib.sha256(pkg_bytes).hexdigest()

    monkeypatch.setattr(
        updater,
        "_download_with_progress",
        lambda url, dest, on_progress, ulog, timeout=300.0: (dest.write_bytes(pkg_bytes), len(pkg_bytes))[1],
    )
    monkeypatch.setattr(updater, "_fetch_remote_sha256", lambda url, timeout=20.0: pkg_sha)

    pw_prebuilt = tmp_path / "prebuilt-pw"
    dsp_prebuilt = tmp_path / "prebuilt-dsp"
    pw_prebuilt.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    dsp_prebuilt.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    # Case 1: Both pre-built sidecars verified -> Cargo is NEVER invoked
    cargo_calls: list[str] = []
    monkeypatch.setattr(
        updater,
        "download_prebuilt_sidecars",
        lambda **kw: {
            "wavecontroller-pw-control": pw_prebuilt,
            "wavecontroller-dsp-host": dsp_prebuilt,
        },
    )
    monkeypatch.setattr(updater, "find_cargo_binary", lambda: Path("/usr/bin/cargo"))
    monkeypatch.setattr(updater, "has_libpipewire_dev", lambda _p: True)
    monkeypatch.setattr(
        updater,
        "_build_optional_rust_sidecar",
        lambda **kw: (cargo_calls.append(kw["binary_name"]), None)[1],
    )

    ulog = updater.UpdaterLogger(tmp_path / "u1.log")
    try:
        res = updater._run_update_pipeline_inner(
            repo="oparada1988/WaveController",
            local_version="0.1.0.1",
            remote_version="0.1.0.2",
            on_event=lambda _k, _v: None,
            ulog=ulog,
        )
    finally:
        ulog.close()

    assert cargo_calls == []
    assert set(res.sidecars_built) == {"wavecontroller-pw-control", "wavecontroller-dsp-host"}

    # Case 2: Only pw-control pre-built passes -> ONLY dsp-host falls back to Cargo
    cargo_calls.clear()
    monkeypatch.setattr(
        updater,
        "download_prebuilt_sidecars",
        lambda **kw: {"wavecontroller-pw-control": pw_prebuilt},
    )
    monkeypatch.setattr(
        updater,
        "_build_optional_rust_sidecar",
        lambda **kw: (cargo_calls.append(kw["binary_name"]), dsp_prebuilt)[1],
    )

    ulog2 = updater.UpdaterLogger(tmp_path / "u2.log")
    try:
        res2 = updater._run_update_pipeline_inner(
            repo="oparada1988/WaveController",
            local_version="0.1.0.1",
            remote_version="0.1.0.2",
            on_event=lambda _k, _v: None,
            ulog=ulog2,
        )
    finally:
        ulog2.close()

    assert cargo_calls == ["wavecontroller-dsp-host"]
    assert set(res2.sidecars_built) == {"wavecontroller-pw-control", "wavecontroller-dsp-host"}


def test_pkexec_handles_immutable_readonly_filesystem_and_usr_bin_guard(monkeypatch, tmp_path):
    install_dir = tmp_path / "inst"
    (install_dir / "scripts").mkdir(parents=True)
    (install_dir / "scripts" / "wavecontroller_hw_init.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    dst_init = tmp_path / "usr_local_bin" / "wavecontroller-hw-init"

    specs = (
        updater.SystemFileSpec(
            "scripts/wavecontroller_hw_init.py", dst_init, 0o755, "hw-init", "hw-init reason"
        ),
    )

    class _FakeRes:
        def __init__(self, rc, stderr=""):
            self.returncode = rc
            self.stderr = stderr
            self.stdout = ""

    captured = []
    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/pkexec" if name == "pkexec" else None)
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda cmd, **kw: (captured.extend(cmd), _FakeRes(1, "install: Read-only file system"))[1],
    )

    ok, msg = updater.apply_system_files_via_pkexec(
        install_dir, ("scripts/wavecontroller_hw_init.py",), specs=specs
    )
    assert ok is False
    assert "immutable" in msg.lower()
    assert "if [ -w /usr/bin ]; then" in captured[3]


def test_updater_dialog_session_dismissal_and_inflight_dedup(monkeypatch):
    from wavecontroller.views import updater_dialog

    updater_dialog.reset_updater_session_state()
    shown: list[str] = []
    monkeypatch.setattr(updater_dialog, "show_updater_dialog", lambda *a, **kw: shown.append(a[3]))

    # Dismissing v0.2.0.0 in the current session prevents repeat auto-popups on tray restore
    updater_dialog._DISMISSED_VERSIONS_SESSION.add("0.2.0.0")
    updater_dialog._present_from_idle(
        parent=None,
        repo="oparada1988/WaveController",
        local_ver="0.1.0.0",
        remote_ver="0.2.0.0",
        force_test_check=False,
    )
    assert shown == []

    # `--fake-version` / force=True still presents the dialog for explicit live testing
    updater_dialog._present_from_idle(
        parent=None,
        repo="oparada1988/WaveController",
        local_ver="0.1.0.0",
        remote_ver="0.2.0.0",
        force_test_check=True,
    )
    assert shown == ["0.2.0.0"]
    updater_dialog.reset_updater_session_state()


def test_immutable_os_system_file_hash_normalization_and_pkexec_rewrite(monkeypatch, tmp_path):
    """
    On immutable OSes (e.g. Bazzite / Fedora Silverblue / Aeon), udev rules and boot service
    installed under /etc reference /usr/local/bin/wavecontroller-hw-init instead of /usr/bin.
    Verify zero false-positive hash diffs AND that pkexec rewrites paths without touching /usr/bin.
    """
    src_root = tmp_path / "src"
    (src_root / "data").mkdir(parents=True)
    (src_root / "scripts").mkdir(parents=True)
    (src_root / "data" / "99-elgato-wave.rules").write_text(
        'ACTION=="add", TEST=="/usr/bin/wavecontroller-hw-init", RUN+="/usr/bin/wavecontroller-hw-init"\n',
        encoding="utf-8",
    )
    (src_root / "data" / "wavecontroller-boot.service").write_text(
        "ExecStart=/usr/bin/wavecontroller-hw-init --persist-alsa-state\n",
        encoding="utf-8",
    )
    (src_root / "scripts" / "wavecontroller_hw_init.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    # Local installed files on Bazzite have /usr/local/bin/wavecontroller-hw-init
    sys_rules = tmp_path / "etc_rules"
    sys_boot = tmp_path / "etc_boot"
    sys_hw = tmp_path / "usr_local_hw"
    sys_rules.write_text(
        'ACTION=="add", TEST=="/usr/local/bin/wavecontroller-hw-init", RUN+="/usr/local/bin/wavecontroller-hw-init"\n',
        encoding="utf-8",
    )
    sys_boot.write_text(
        "ExecStart=/usr/local/bin/wavecontroller-hw-init --persist-alsa-state\n",
        encoding="utf-8",
    )
    sys_hw.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    specs = (
        updater.SystemFileSpec("data/99-elgato-wave.rules", sys_rules, 0o644, "udev", "udev"),
        updater.SystemFileSpec("data/wavecontroller-boot.service", sys_boot, 0o644, "boot", "boot"),
        updater.SystemFileSpec("scripts/wavecontroller_hw_init.py", sys_hw, 0o755, "hw", "hw"),
    )

    # Immutable OS -> zero false positives when contents differ only by /usr/local/bin vs /usr/bin
    monkeypatch.setattr(updater, "is_immutable_os", lambda: True)
    assert updater.list_changed_system_files(src_root, specs=specs) == ()

    # Real content change in rules -> still detected cleanly
    (src_root / "data" / "99-elgato-wave.rules").write_text(
        'ACTION=="add", ATTRS{idProduct}=="00c7", RUN+="/usr/bin/wavecontroller-hw-init"\n',
        encoding="utf-8",
    )
    assert updater.list_changed_system_files(src_root, specs=specs) == ("data/99-elgato-wave.rules",)

    # Applying via pkexec on immutable OS rewrites /usr/bin -> /usr/local/bin and skips /usr/bin symlink
    class _FakeRes:
        returncode = 0
        stdout = ""
        stderr = ""

    captured: list[str] = []
    monkeypatch.setattr(updater.shutil, "which", lambda name: "/usr/bin/pkexec" if name == "pkexec" else None)
    monkeypatch.setattr(updater.subprocess, "run", lambda cmd, **kw: (captured.extend(cmd), _FakeRes())[1])

    ok, _msg = updater.apply_system_files_via_pkexec(
        src_root,
        ("data/99-elgato-wave.rules", "data/wavecontroller-boot.service", "scripts/wavecontroller_hw_init.py"),
        specs=specs,
    )
    assert ok is True
    script = captured[3]
    assert "sed 's|/usr/bin/wavecontroller-hw-init|/usr/local/bin/wavecontroller-hw-init|g'" in script
    assert "ln -sf" not in script
    assert "udevadm control --reload-rules" in script
    assert "systemctl daemon-reload" in script
