"""
WaveController Enclosed Self-Updater Engine.

Mirrors Ballista's 4-stage update pipeline while respecting WaveController's
Python + optional Rust sidecars + WirePlumber + systemd user service layout:
  1. Lightweight remote version check (raw.githubusercontent.com, zero API limits)
  2. Streaming download of `dist/source.zip` with strict SHA256 verification
  3. 100% user-space, passwordless atomic install into `~/.local/share/wavecontroller`
     (+ incremental cached Cargo rebuild of optional `wavecontroller-pw-control` &
      `wavecontroller-dsp-host` sidecars when `cargo` + `libpipewire-0.3` exist)
  4. Detached restart handoff via `systemd-run --user --no-block --collect`
     (with `setsid` fallback) after clean PipeWire shutdown
"""

from __future__ import annotations

import filecmp
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from .. import __version__
from ..utils.logger import get_log_dir_path, get_logger

log = get_logger("Updater")

APP_ID = "com.oparada.WaveController"
DEFAULT_REPO = "oparada1988/WaveController"
SERVICE_NAME = "wavecontroller.service"
USER_AGENT = "WaveController-Updater"


class InstallMode(str, Enum):
    USER_INSTALL = "user_install"
    SYSTEM_PACKAGE = "system_package"
    DEV_CHECKOUT = "dev_checkout"


class ManualCheckKind(str, Enum):
    UPDATE_AVAILABLE = "update_available"
    UP_TO_DATE = "up_to_date"
    ERROR = "error"


@dataclass(frozen=True)
class ManualCheckStatus:
    kind: ManualCheckKind
    value: str


@dataclass(frozen=True)
class SystemFileSpec:
    rel_path: str
    system_dest: Path
    mode: int
    label: str
    reason: str


SYSTEM_FILE_SPECS: tuple[SystemFileSpec, ...] = (
    SystemFileSpec(
        rel_path="data/99-elgato-wave.rules",
        system_dest=Path("/etc/udev/rules.d/99-elgato-wave.rules"),
        mode=0o644,
        label="Elgato USB udev rules",
        reason="Updates user-space USB device permissions and hotplug rules for Elgato Wave & XLR Dock hardware.",
    ),
    SystemFileSpec(
        rel_path="scripts/wavecontroller_hw_init.py",
        system_dest=Path("/usr/local/bin/wavecontroller-hw-init"),
        mode=0o755,
        label="Hardware boot pre-init helper",
        reason="Restores saved Elgato preamp gain and DSP settings cleanly on boot and USB hotplug.",
    ),
    SystemFileSpec(
        rel_path="data/wavecontroller-boot.service",
        system_dest=Path("/etc/systemd/system/wavecontroller-boot.service"),
        mode=0o644,
        label="Boot pre-init systemd unit",
        reason="Ensures Elgato hardware pre-initialization runs before desktop login.",
    ),
    SystemFileSpec(
        rel_path="data/51-wavecontroller-wave-xlr.conf",
        system_dest=Path("/etc/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf"),
        mode=0o644,
        label="System WirePlumber studio profile",
        reason="Applies 48 kHz lock, zero idle-suspend, and ALSA soft-mixer rules across all Elgato Wave & XLR Dock models.",
    ),
)


@dataclass(frozen=True)
class UpdateResult:
    installed_bin: Path
    remote_version: str
    wireplumber_changed: bool = False
    system_files_changed: bool = False
    changed_system_files: tuple[str, ...] = ()
    sidecars_built: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Path & Environment Helpers
# ---------------------------------------------------------------------------

def home_dir() -> Path:
    return Path(os.path.expanduser("~"))


def user_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return Path(xdg) if xdg else home_dir() / ".local" / "share"


def user_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return Path(xdg) if xdg else home_dir() / ".config"


def user_cache_dir() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    return Path(xdg) if xdg else home_dir() / ".cache"


def default_install_dir() -> Path:
    return user_data_dir() / "wavecontroller"


def default_installed_binary_path() -> Path:
    return home_dir() / ".local" / "bin" / "wavecontroller"


def updater_log_path() -> Path:
    log_dir = Path(get_log_dir_path())
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "updater.log"


def augmented_path_env() -> str:
    """Guarantees `$HOME/.cargo/bin` and `$HOME/.local/bin` are on PATH."""
    cargo_bin = str(home_dir() / ".cargo" / "bin")
    local_bin = str(home_dir() / ".local" / "bin")
    current = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    existing = current.split(":") if current else []
    prefix = [p for p in (cargo_bin, local_bin) if p not in existing]
    parts = prefix + ([current] if current else [])
    return ":".join(parts)


def find_cargo_binary() -> Optional[Path]:
    home_cargo = home_dir() / ".cargo" / "bin" / "cargo"
    if home_cargo.is_file():
        return home_cargo
    for entry in augmented_path_env().split(":"):
        if not entry:
            continue
        candidate = Path(entry) / "cargo"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def has_libpipewire_dev(path_env: str) -> bool:
    env = dict(os.environ)
    env["PATH"] = path_env
    try:
        res = subprocess.run(
            ["pkg-config", "--exists", "libpipewire-0.3"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=10,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Install Mode, Repo & Version Logic
# ---------------------------------------------------------------------------

def detect_install_mode(module_file: Optional[str | Path] = None) -> InstallMode:
    """
    Classifies how WaveController was installed:
      - SYSTEM_PACKAGE: `/usr/share/wavecontroller` (`.deb` / `.rpm`)
      - USER_INSTALL:   `~/.local/share/wavecontroller` (`install.sh` / updater)
      - DEV_CHECKOUT:   git repository working tree or other custom path
    """
    resolved = Path(os.path.realpath(str(module_file or __file__)))
    resolved_str = str(resolved)

    if (
        resolved_str.startswith("/usr/share/wavecontroller/")
        or resolved_str.startswith("/usr/lib/")
        or resolved_str.startswith("/opt/wavecontroller/")
    ):
        return InstallMode.SYSTEM_PACKAGE

    user_install_root = Path(os.path.realpath(str(default_install_dir())))
    try:
        resolved.relative_to(user_install_root)
        return InstallMode.USER_INSTALL
    except ValueError:
        pass

    return InstallMode.DEV_CHECKOUT


def resolve_repo() -> str:
    env_repo = os.environ.get("WAVECONTROLLER_UPDATE_REPO", "").strip()
    if env_repo:
        return env_repo

    candidates = [
        default_install_dir() / "repo",
        Path(__file__).resolve().parents[2] / "repo",
    ]
    for path in candidates:
        try:
            if path.is_file():
                val = path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        except OSError:
            pass

    return DEFAULT_REPO


def resolve_local_version() -> str:
    fake = os.environ.get("WAVECONTROLLER_FAKE_VERSION", "").strip()
    if fake:
        return fake
    return __version__


def parse_version_parts(raw: str) -> Optional[tuple[int, ...]]:
    """Parses dotted numeric version strings (e.g. `0.1.0.0`, `v0.2.4`) into int tuples."""
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip().lstrip("vV")
    if not trimmed:
        return None
    core = re.split(r"[-+]", trimmed, maxsplit=1)[0]
    if not core:
        return None
    parts = []
    for seg in core.split("."):
        if not seg.isdigit():
            return None
        parts.append(int(seg))
    return tuple(parts) if parts else None


def is_newer_version(remote: str, local: str) -> bool:
    """
    Returns True strictly when `remote` is a newer version than `local`.
    Supports both 3-part SemVer and WaveController's 4-part `public.beta.alpha.pre-alpha`.
    Equal, older, empty, or malformed versions always return False.
    """
    r_parts = parse_version_parts(remote)
    l_parts = parse_version_parts(local)
    if r_parts is None or l_parts is None:
        return False

    length = max(len(r_parts), len(l_parts))
    for idx in range(length):
        rv = r_parts[idx] if idx < len(r_parts) else 0
        lv = l_parts[idx] if idx < len(l_parts) else 0
        if rv != lv:
            return rv > lv
    return False


def changelog_web_url(repo: str) -> str:
    return f"https://github.com/{repo}/blob/main/CHANGELOG.md"


def releases_web_url(repo: str) -> str:
    return f"https://github.com/{repo}/releases"


def dist_version_url(repo: str) -> str:
    """Returns the atomic `dist` branch version URL published alongside release artifacts."""
    return f"https://raw.githubusercontent.com/{repo}/refs/heads/dist/version"


def dist_artifact_url(repo: str, filename: str, version_tag: str = "") -> str:
    """
    Returns a cache-busted `dist` branch artifact URL keyed to `version_tag` so
    GitHub Raw edge caches cannot serve stale archives or binaries from an earlier release.
    """
    ver = urllib.parse.quote(version_tag.strip(), safe="") if version_tag else ""
    base = f"https://raw.githubusercontent.com/{repo}/refs/heads/dist/{filename}"
    return f"{base}?v={ver}" if ver else base


def detect_rust_target() -> Optional[str]:
    """
    Detects the host architecture + C library tuple for pre-built native sidecar selection
    (e.g. `x86_64-gnu`, `aarch64-gnu`, `x86_64-musl`, `aarch64-musl`), or None if unsupported.
    """
    arch = platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        arch_short = "x86_64"
    elif arch in ("aarch64", "arm64"):
        arch_short = "aarch64"
    else:
        return None

    is_musl = False
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        res = subprocess.run(
            ["ldd", "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=5,
            check=False,
        )
        combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
        is_musl = "musl" in combined
    except Exception:
        is_musl = False

    libc = "musl" if is_musl else "gnu"
    return f"{arch_short}-{libc}"


def is_ldd_output_compatible(exit_ok: bool, stdout: str, stderr: str) -> bool:
    """
    Evaluates `LC_ALL=C ldd -r` output for runtime compatibility.
    On glibc Linux, `ldd` can exit 0 even when printing `=> not found` or
    `version 'GLIBC_2.39' not found`, so output text must be checked strictly.
    """
    if not exit_ok:
        return False
    combined = f"{stdout}\n{stderr}".lower()
    return (
        "not found" not in combined
        and "undefined symbol" not in combined
        and "not a dynamic executable" not in combined
    )


def check_binary_runtime_compatibility(binary_path: Path, ulog: UpdaterLogger) -> bool:
    """
    Runs `LC_ALL=C ldd -r` against a candidate pre-built sidecar binary to verify all
    shared libraries (`libpipewire-0.3`, `GLIBC_*`, etc.) and symbols resolve cleanly.
    """
    try:
        os.chmod(binary_path, 0o755)
    except OSError:
        pass
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        res = subprocess.run(
            ["ldd", "-r", str(binary_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            timeout=15,
            check=False,
        )
    except Exception as e:
        ulog.line(
            f"[WaveController Updater] Could not run ldd compatibility check on "
            f"{binary_path.name} ({e}); falling back to source build."
        )
        return False

    stdout = res.stdout or ""
    stderr = res.stderr or ""
    if is_ldd_output_compatible(res.returncode == 0, stdout, stderr):
        return True

    diag = [
        line.strip()
        for line in (stdout.splitlines() + stderr.splitlines())
        if any(
            tok in line.lower()
            for tok in ("not found", "undefined symbol", "not a dynamic executable")
        )
    ][:5]
    detail = " | ".join(diag) if diag else stderr.strip()
    ulog.line(
        f"[WaveController Updater] Pre-built {binary_path.name} failed runtime compatibility check "
        f"(exit={res.returncode}): {detail}"
    )
    return False


def fetch_remote_version(repo: str, timeout: float = 12.0) -> str:
    """
    Fetches the latest published updater version atomically from
    `raw.githubusercontent.com/{repo}/refs/heads/dist/version` so clients never
    advertise a version before `dist/source.zip` + `.sha256` have finished publishing.

    Falls back cleanly on HTTP 404 to `refs/heads/main/version` and then
    `refs/heads/main/wavecontroller/__init__.py` for repositories that have not
    published `dist/version` yet.
    """
    headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}
    for version_url in (
        dist_version_url(repo),
        f"https://raw.githubusercontent.com/{repo}/refs/heads/main/version",
    ):
        try:
            req = urllib.request.Request(version_url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ver = resp.read().decode("utf-8", errors="replace").strip()
                if ver and parse_version_parts(ver) is not None:
                    return ver
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise RuntimeError("Unable to reach GitHub update server.") from e
        except Exception as e:
            raise RuntimeError("Unable to reach GitHub update server.") from e

    # Graceful fallback for repositories before `version` file exists on dist/main
    init_url = f"https://raw.githubusercontent.com/{repo}/refs/heads/main/wavecontroller/__init__.py"
    try:
        req = urllib.request.Request(init_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise RuntimeError("Unable to reach GitHub update server.") from e

    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    if not match:
        raise RuntimeError("Update server returned an empty version.")
    ver = match.group(1).strip()
    if parse_version_parts(ver) is None:
        raise RuntimeError("Update server returned an invalid version.")
    return ver


def read_extracted_version(content_root: Path) -> Optional[str]:
    """
    Reads the actual WaveController version contained inside an extracted source tree.
    Prefers `wavecontroller/__init__.py` (`__version__`, which is what the app reports
    at runtime via `resolve_local_version()`) and falls back to root `version`.
    """
    init_py = content_root / "wavecontroller" / "__init__.py"
    if init_py.is_file():
        try:
            text = init_py.read_text(encoding="utf-8", errors="replace")
            match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
            if match:
                ver = match.group(1).strip()
                if parse_version_parts(ver) is not None:
                    return ver
        except OSError:
            pass

    ver_file = content_root / "version"
    if ver_file.is_file():
        try:
            ver = ver_file.read_text(encoding="utf-8", errors="replace").strip()
            if ver and parse_version_parts(ver) is not None:
                return ver
        except OSError:
            pass

    return None


# ---------------------------------------------------------------------------
# Logger & Verification Primitives
# ---------------------------------------------------------------------------

class UpdaterLogger:
    """Dedicated per-run updater log writer (`~/.config/WaveController/logs/updater.log`)."""

    def __init__(self, path: Optional[Path] = None):
        self.path = path or updater_log_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fp = None
        try:
            self._fp = open(self.path, "w", encoding="utf-8")
        except OSError:
            self._fp = None

    def line(self, msg: str) -> None:
        clean = str(msg).rstrip("\r\n")
        if self._fp is not None:
            try:
                self._fp.write(f"{clean}\n")
                self._fp.flush()
            except OSError:
                pass

    def close(self) -> None:
        if self._fp is not None:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None


def compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def parse_sha256_text(raw: str) -> Optional[str]:
    token = raw.strip().split()[0].lower() if raw and raw.strip() else ""
    if len(token) == 64 and all(c in "0123456789abcdef" for c in token):
        return token
    return None


def verify_file_sha256(file_path: Path, expected_sha_text: str) -> bool:
    expected = parse_sha256_text(expected_sha_text)
    if not expected:
        return False
    actual = compute_file_sha256(file_path)
    return actual == expected


def extract_zip_safely(zip_path: Path, extract_dir: Path) -> Path:
    """Extracts a zip archive while defending against Zip Slip path traversal."""
    extract_dir.mkdir(parents=True, exist_ok=True)
    target_root = extract_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            dest_path = (target_root / member.filename).resolve()
            if target_root != dest_path and target_root not in dest_path.parents:
                raise RuntimeError("Update archive contains unsafe file paths.")
        zf.extractall(target_root)
    return find_extracted_root(target_root)


def find_extracted_root(extract_dir: Path) -> Path:
    entries = list(extract_dir.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


def extract_tar_safely(tar_path: Path, extract_dir: Path) -> Path:
    """Extracts a tar.gz archive while blocking path traversal and unsafe links."""
    extract_dir.mkdir(parents=True, exist_ok=True)
    target_root = extract_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise RuntimeError("Native sidecar archive contains disallowed links.")
            dest_path = (target_root / member.name).resolve()
            if target_root != dest_path and target_root not in dest_path.parents:
                raise RuntimeError("Native sidecar archive contains unsafe file paths.")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(target_root, filter="data")
        else:
            tf.extractall(target_root)
    return target_root


def prebuilt_sidecar_release_urls(
    repo: str,
    remote_version: str,
    rust_target: Optional[str] = None,
) -> list[tuple[str, str]]:
    """
    Returns ordered candidate `(tarball_url, sha256_url)` pairs for pre-built native sidecars:
      1. Atomic `dist` branch archive matching `rust_target` (cache-busted by `remote_version`),
      2. Backwards-compatible GitHub Releases fallback on `x86_64-gnu`.
    """
    clean_ver = remote_version.strip().lstrip("vV")
    target = rust_target if rust_target is not None else detect_rust_target()
    urls: list[tuple[str, str]] = []

    if target:
        dist_archive = f"wavecontroller-native-{target}.tar.gz"
        urls.append(
            (
                dist_artifact_url(repo, dist_archive, clean_ver),
                dist_artifact_url(repo, f"{dist_archive}.sha256", clean_ver),
            )
        )

    if target in (None, "x86_64-gnu"):
        asset = "wavecontroller-native-linux-x86_64.tar.gz"
        if clean_ver:
            base = f"https://github.com/{repo}/releases/download/v{clean_ver}/{asset}"
            urls.append((base, f"{base}.sha256"))
        latest = f"https://github.com/{repo}/releases/latest/download/{asset}"
        urls.append((latest, f"{latest}.sha256"))

    return urls


def download_prebuilt_sidecars(
    repo: str,
    remote_version: str,
    dest_dir: Path,
    needed_binaries: tuple[str, ...],
    on_install_progress: Callable[[float], None],
    ulog: UpdaterLogger,
    rust_target: Optional[str] = None,
) -> dict[str, Path]:
    """
    Downloads, SHA256-verifies, safely extracts, and `ldd -r`-checks pre-built native sidecars
    (`wavecontroller-pw-control`, `wavecontroller-dsp-host`) from the `dist` branch (with
    GitHub Releases fallback). Always non-fatal; any missing or incompatible binary falls back
    cleanly to local Cargo compilation or standard CLI/filter-chain fallbacks.
    """
    if not needed_binaries:
        return {}

    target = rust_target if rust_target is not None else detect_rust_target()
    if not target:
        ulog.line(
            f"[WaveController Updater] Unsupported architecture '{platform.machine()}'; "
            "skipping pre-built native sidecars."
        )
        return {}

    ulog.line(f"[WaveController Updater] Checking pre-built native sidecars for target '{target}'...")
    dest_dir.mkdir(parents=True, exist_ok=True)
    for idx, (tar_url, sha_url) in enumerate(
        prebuilt_sidecar_release_urls(repo, remote_version, rust_target=target)
    ):
        tar_path = dest_dir / f"native-sidecars-{idx}.tar.gz"
        out_dir = dest_dir / f"extracted-{idx}"
        try:
            remote_sha = _fetch_remote_sha256(sha_url, timeout=15.0)
            req = urllib.request.Request(
                tar_url,
                headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
            )
            with urllib.request.urlopen(req, timeout=90.0) as resp:
                expected = resp.headers.get("Content-Length")
                total_len = int(expected.strip()) if expected and expected.strip().isdigit() else 0
                read_bytes = 0
                with open(tar_path, "wb") as fp:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fp.write(chunk)
                        read_bytes += len(chunk)
                        if total_len > 0:
                            on_install_progress(0.18 + 0.50 * min(1.0, read_bytes / total_len))
            if compute_file_sha256(tar_path) != remote_sha:
                ulog.line(
                    f"[WaveController Updater] WARN: Pre-built sidecar SHA256 mismatch for {tar_url}; skipping."
                )
                tar_path.unlink(missing_ok=True)
                continue

            extract_tar_safely(tar_path, out_dir)
            found: dict[str, Path] = {}
            for name in needed_binaries:
                cand = out_dir / name
                if cand.is_file():
                    if check_binary_runtime_compatibility(cand, ulog):
                        found[name] = cand
                    else:
                        ulog.line(
                            f"[WaveController Updater] Rejecting incompatible pre-built {name}; "
                            "will fall back to source build if toolchain is available."
                        )
            if found:
                ulog.line(
                    f"[WaveController Updater] Verified & accepted pre-built sidecars ({target}): "
                    f"{', '.join(found.keys())}"
                )
                return found
        except Exception as e:
            ulog.line(
                f"[WaveController Updater] Pre-built sidecars unavailable at {tar_url} ({e})."
            )
            tar_path.unlink(missing_ok=True)
    return {}


# ---------------------------------------------------------------------------
# Background Update Pipeline (Download -> SHA256 -> Optional Sidecars -> Install)
# ---------------------------------------------------------------------------

def _download_with_progress(
    url: str,
    dest: Path,
    on_progress: Callable[[float], None],
    ulog: UpdaterLogger,
    timeout: float = 300.0,
) -> int:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_length_hdr = resp.headers.get("Content-Length")
            expected_bytes = (
                int(content_length_hdr.strip())
                if content_length_hdr and content_length_hdr.strip().isdigit()
                else 0
            )
            ulog.line(
                f"[WaveController Updater] Downloading {url} (expected_bytes={expected_bytes or 'unknown'})"
            )
            total_read = 0
            fallback_pct = 0.08
            with open(dest, "wb") as out_fp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out_fp.write(chunk)
                    total_read += len(chunk)
                    if expected_bytes > 0:
                        pct = 0.04 + 0.84 * min(1.0, total_read / expected_bytes)
                    else:
                        fallback_pct += (0.86 - fallback_pct) * 0.04
                        pct = fallback_pct
                    on_progress(pct)
            return total_read
    except Exception as e:
        ulog.line(f"[WaveController Updater] Download error: {e}")
        raise RuntimeError("Failed to download update package from GitHub.") from e


def _fetch_remote_sha256(url: str, timeout: float = 20.0) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except Exception as e:
        raise RuntimeError("Could not verify update integrity (SHA256 fetch failed).") from e

    parsed = parse_sha256_text(raw)
    if not parsed:
        raise RuntimeError("Could not verify update integrity (invalid SHA256 hash).")
    return parsed


def _copy_tree_excluding(src: Path, dst: Path, exclude_names: set[str]) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for entry in src.iterdir():
        if entry.name in exclude_names:
            continue
        target = dst / entry.name
        if entry.is_symlink():
            if target.exists() or target.is_symlink():
                target.unlink()
            os.symlink(os.readlink(entry), target)
        elif entry.is_dir():
            _copy_tree_excluding(entry, target, exclude_names)
        else:
            shutil.copy2(entry, target)


def _sync_source_cache(src: Path, cache_dir: Path, ulog: UpdaterLogger) -> None:
    """Syncs extracted source into `~/.cache/wavecontroller/updater-src` preserving Cargo `target/`."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    rsync = shutil.which("rsync")
    if rsync:
        res = subprocess.run(
            [
                rsync,
                "-a",
                "--delete",
                "--exclude=target",
                "--exclude=.git",
                "--exclude=__pycache__",
                f"{src}/",
                f"{cache_dir}/",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            return
        ulog.line(
            f"[WaveController Updater] rsync exited with {res.returncode}; falling back to Python sync."
        )

    # Pure-Python fallback preserving native/*/target
    for item in list(cache_dir.iterdir()):
        if item.name in {".git", "target"}:
            continue
        if item.name == "native" and item.is_dir():
            for crate_dir in list(item.iterdir()):
                if not crate_dir.is_dir():
                    crate_dir.unlink(missing_ok=True)
                    continue
                for sub in list(crate_dir.iterdir()):
                    if sub.name == "target":
                        continue
                    if sub.is_dir() and not sub.is_symlink():
                        shutil.rmtree(sub, ignore_errors=True)
                    else:
                        sub.unlink(missing_ok=True)
        elif item.is_dir() and not item.is_symlink():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)

    _copy_tree_excluding(src, cache_dir, {"target", ".git", "__pycache__"})


def _build_optional_rust_sidecar(
    crate_dir: Path,
    binary_name: str,
    cargo_bin: Path,
    path_env: str,
    progress_start: float,
    progress_end: float,
    on_install_progress: Callable[[float], None],
    ulog: UpdaterLogger,
) -> Optional[Path]:
    """
    Compiles an optional WaveController Rust sidecar (`wavecontroller-pw-control` or
    `wavecontroller-dsp-host`). Returns built binary path on success, or None on failure
    (never aborts the overall Python update).
    """
    if not (crate_dir / "Cargo.toml").is_file():
        return None

    warm_cache = (crate_dir / "target" / "release" / "deps").is_dir()
    ulog.line(
        f"[WaveController Updater] Building optional native sidecar {binary_name} "
        f"(warm_cache={warm_cache})..."
    )

    env = dict(os.environ)
    env["PATH"] = path_env
    # Mirror native/*/build.sh: inject GCC builtin include dir so bindgen finds stddef.h/stdarg.h
    if not env.get("BINDGEN_EXTRA_CLANG_ARGS") and shutil.which("gcc"):
        try:
            gcc_inc = subprocess.check_output(
                ["gcc", "-print-file-name=include"],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).strip()
            if gcc_inc and os.path.isdir(gcc_inc):
                env["BINDGEN_EXTRA_CLANG_ARGS"] = f"-isystem {gcc_inc}"
        except Exception:
            pass

    try:
        proc = subprocess.Popen(
            [str(cargo_bin), "build", "--release", "--message-format=json-render-diagnostics"],
            cwd=str(crate_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except Exception as e:
        ulog.line(f"[WaveController Updater] Failed to spawn cargo for {binary_name}: {e}")
        return None

    stderr_lines: list[str] = []

    def _drain_stderr():
        if proc.stderr is None:
            return
        for line in proc.stderr:
            stderr_lines.append(line.rstrip("\r\n"))

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    compiled_fresh = 0
    total_artifacts = 0
    estimated_total = 10.0 if warm_cache else 95.0
    span = max(0.01, progress_end - progress_start)

    if proc.stdout is not None:
        for line in proc.stdout:
            try:
                val = json.loads(line)
            except Exception:
                continue
            reason = val.get("reason", "")
            if reason == "compiler-artifact":
                total_artifacts += 1
                if not val.get("fresh", False):
                    compiled_fresh += 1
                count = max(1, compiled_fresh) if warm_cache else total_artifacts
                ratio = min(0.98, count / estimated_total)
                on_install_progress(progress_start + span * ratio)
            elif reason == "build-finished":
                on_install_progress(progress_end)

    returncode = proc.wait()
    stderr_thread.join(timeout=5.0)
    for err_line in stderr_lines:
        ulog.line(err_line)

    built_bin = crate_dir / "target" / "release" / binary_name
    if returncode != 0 or not built_bin.is_file():
        ulog.line(
            f"[WaveController Updater] WARN: Optional sidecar {binary_name} build failed "
            f"(exit={returncode}); keeping existing binary/fallback."
        )
        return None

    ulog.line(
        f"[WaveController Updater] Built {binary_name} successfully "
        f"(artifacts={total_artifacts}, compiled={compiled_fresh})."
    )
    return built_bin


def _atomic_copy_file(src: Path, dst: Path, mode: Optional[int] = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    tmp = dst.parent / f".{dst.name}.new.{pid}"
    try:
        shutil.copy2(src, tmp)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_text(dst: Path, content: str, mode: int = 0o644) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    tmp = dst.parent / f".{dst.name}.new.{pid}"
    try:
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_swap_dir(src: Path, dst: Path, exclude_names: set[str]) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    new_dir = dst.parent / f".{dst.name}.new.{pid}"
    old_dir = dst.parent / f".{dst.name}.old.{pid}"
    shutil.rmtree(new_dir, ignore_errors=True)
    shutil.rmtree(old_dir, ignore_errors=True)

    _copy_tree_excluding(src, new_dir, exclude_names)
    had_old = dst.exists()
    if had_old:
        os.replace(dst, old_dir)
    try:
        os.replace(new_dir, dst)
    except Exception:
        if had_old and old_dir.exists():
            try:
                os.replace(old_dir, dst)
            except OSError:
                pass
        shutil.rmtree(new_dir, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(old_dir, ignore_errors=True)


_IMMUTABLE_HW_INIT_REWRITE_FILES = frozenset({
    "data/99-elgato-wave.rules",
    "data/wavecontroller-boot.service",
})


def is_immutable_os() -> bool:
    """
    Detects immutable Linux distributions (Bazzite, Fedora Silverblue/Kinoite/Aurora/Bluefin,
    openSUSE Aeon/Kalpa/MicroOS, SteamOS, NixOS, or any system with a read-only /usr mount).
    """
    if Path("/run/ostree-booted").exists() or Path("/etc/NIXOS").exists():
        return True
    for marker_bin in ("rpm-ostree", "transactional-update", "steamos-readonly"):
        if shutil.which(marker_bin):
            return True
    try:
        mounts = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
        for line in mounts.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1] == "/usr":
                if "ro" in parts[3].split(","):
                    return True
    except OSError:
        pass
    return False


def _compute_comparable_system_file_sha256(path: Path, rel_path: str, immutable: bool) -> str:
    """
    Computes a SHA-256 digest of a locally installed root-owned system file.
    On immutable OSes where udev/boot files point to `/usr/local/bin/wavecontroller-hw-init`,
    normalizes that path back to `/usr/bin/wavecontroller-hw-init` in memory so hashes
    match `dist/system-files.sha256` with zero false positives.
    """
    raw = path.read_bytes()
    if immutable and rel_path in _IMMUTABLE_HW_INIT_REWRITE_FILES:
        raw = raw.replace(b"/usr/local/bin/wavecontroller-hw-init", b"/usr/bin/wavecontroller-hw-init")
    return hashlib.sha256(raw).hexdigest().lower()


def list_changed_system_files(
    source_root: Path, specs: tuple[SystemFileSpec, ...] = SYSTEM_FILE_SPECS
) -> tuple[str, ...]:
    """
    Read-only check returning relative paths of root-owned system files that
    exist locally and differ from `source_root`, without ever invoking sudo.
    """
    immutable = is_immutable_os()
    changed: list[str] = []
    for spec in specs:
        src = source_root / spec.rel_path
        dst = spec.system_dest
        if src.is_file() and dst.is_file():
            try:
                src_sha = compute_file_sha256(src)
                dst_sha = _compute_comparable_system_file_sha256(dst, spec.rel_path, immutable)
                if src_sha != dst_sha:
                    changed.append(spec.rel_path)
            except OSError:
                pass
    return tuple(changed)


def parse_system_files_manifest(raw: str) -> dict[str, str]:
    """Parses `dist/system-files.sha256` (`<sha256>  <rel_path>`) into `{rel_path: sha256}`."""
    manifest: dict[str, str] = {}
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            continue
        sha = parse_sha256_text(parts[0])
        rel = parts[1].strip().lstrip("*")
        if sha and rel:
            manifest[rel] = sha
    return manifest


def check_remote_system_files_changed(
    repo: str,
    timeout: float = 6.0,
    specs: tuple[SystemFileSpec, ...] = SYSTEM_FILE_SPECS,
    remote_version: str = "",
) -> tuple[str, ...]:
    """
    Lightweight pre-download check for Stage 1 ('Update available'):
    prefers the atomic single-file `dist/system-files.sha256` manifest (zero race
    against `main`) and falls back gracefully on HTTP 404 to comparing each locally
    present root-owned system file against `main`. Fails open cleanly on network errors.
    """
    headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}
    immutable = is_immutable_os()
    local_hashes: dict[str, str] = {}
    for spec in specs:
        if not spec.system_dest.is_file():
            continue
        try:
            local_hashes[spec.rel_path] = _compute_comparable_system_file_sha256(
                spec.system_dest, spec.rel_path, immutable
            )
        except OSError:
            continue

    if not local_hashes:
        return ()

    # Preferred atomic `dist` manifest (1 single HTTP request, strictly matches `dist/source.zip`)
    manifest_url = dist_artifact_url(repo, "system-files.sha256", remote_version)
    try:
        req = urllib.request.Request(manifest_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            manifest_raw = resp.read().decode("utf-8", errors="replace")
        remote_manifest = parse_system_files_manifest(manifest_raw)
        if remote_manifest:
            changed = [
                spec.rel_path
                for spec in specs
                if spec.rel_path in local_hashes
                and spec.rel_path in remote_manifest
                and remote_manifest[spec.rel_path] != local_hashes[spec.rel_path]
            ]
            return tuple(changed)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return ()
    except Exception:
        return ()

    # Legacy fallback (before `dist/system-files.sha256` exists)
    changed_legacy: list[str] = []
    for spec in specs:
        local_sha = local_hashes.get(spec.rel_path)
        if not local_sha:
            continue
        raw_url = f"https://raw.githubusercontent.com/{repo}/refs/heads/main/{spec.rel_path}"
        try:
            req = urllib.request.Request(raw_url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                remote_bytes = resp.read()
            remote_sha = hashlib.sha256(remote_bytes).hexdigest().lower()
            if remote_sha != local_sha:
                changed_legacy.append(spec.rel_path)
        except Exception:
            continue
    return tuple(changed_legacy)


def describe_system_files(
    rel_paths: tuple[str, ...], specs: tuple[SystemFileSpec, ...] = SYSTEM_FILE_SPECS
) -> list[SystemFileSpec]:
    """Maps changed relative paths to their human-readable SystemFileSpec entries."""
    by_rel = {s.rel_path: s for s in specs}
    return [by_rel[p] for p in rel_paths if p in by_rel]


def apply_system_files_via_pkexec(
    install_dir: Path,
    changed_rel_paths: tuple[str, ...],
    specs: tuple[SystemFileSpec, ...] = SYSTEM_FILE_SPECS,
) -> tuple[bool, str]:
    """
    Updates ONLY the specified changed root-owned system files from the verified
    user-space `install_dir` using native PolicyKit elevation (`pkexec`).
    Never runs unless `changed_rel_paths` is non-empty.
    """
    if not changed_rel_paths:
        return True, "System files are already up to date."

    pkexec_bin = shutil.which("pkexec")
    if not pkexec_bin:
        return False, "PolicyKit (pkexec) is not available — run ./install.sh --upgrade in a terminal."

    by_rel = {s.rel_path: s for s in specs}
    immutable = is_immutable_os()
    steps: list[str] = []
    reload_udev = False
    reload_systemd = False

    for rel in changed_rel_paths:
        spec = by_rel.get(rel)
        if spec is None:
            continue
        src = (install_dir / spec.rel_path).resolve()
        if not src.is_file():
            continue
        mode_str = f"{spec.mode:04o}"
        q_src = shlex.quote(str(src))
        q_dst = shlex.quote(str(spec.system_dest))
        if immutable and spec.rel_path in _IMMUTABLE_HW_INIT_REWRITE_FILES:
            steps.append(
                f"tmpf=$(mktemp) && sed 's|/usr/bin/wavecontroller-hw-init|/usr/local/bin/wavecontroller-hw-init|g' "
                f"{q_src} > \"$tmpf\" && install -D -m {mode_str} \"$tmpf\" {q_dst} && rm -f \"$tmpf\""
            )
        else:
            steps.append(f"install -D -m {mode_str} {q_src} {q_dst}")
        if spec.rel_path == "scripts/wavecontroller_hw_init.py" and not immutable:
            steps.append(
                f"if [ -w /usr/bin ]; then ln -sf {q_dst} /usr/bin/wavecontroller-hw-init; fi"
            )
        elif spec.rel_path == "data/99-elgato-wave.rules":
            reload_udev = True
        elif spec.rel_path == "data/wavecontroller-boot.service":
            reload_systemd = True

    if not steps:
        return True, "No updated system files found to apply."

    if reload_udev:
        steps.append("udevadm control --reload-rules || true")
        steps.append("udevadm trigger --subsystem-match=usb --attr-match=idVendor=0fd9 || true")
    if reload_systemd:
        steps.append("systemctl daemon-reload || true")

    cmd_script = "set -e\n" + "\n".join(steps) + "\n"
    try:
        res = subprocess.run(
            [pkexec_bin, "/bin/sh", "-c", cmd_script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "Administrator prompt timed out — run ./install.sh --upgrade when convenient."
    except Exception as e:
        return False, f"Failed to launch administrator prompt: {e}"

    if res.returncode == 0:
        return True, "System boot/udev/WirePlumber files updated successfully."
    if res.returncode in (126, 127):
        return False, "Administrator approval cancelled — run ./install.sh --upgrade when convenient."
    err_detail = (res.stderr or res.stdout or "").strip().splitlines()
    msg = err_detail[-1] if err_detail else f"Exited with status {res.returncode}"
    if "read-only file system" in msg.lower():
        return (
            False,
            "System directories are read-only on this immutable OS — user-space update succeeded; "
            "apply udev/boot rules via your distro's overlay/layer workflow if needed.",
        )
    return False, f"System file update failed ({msg}) — you can still run ./install.sh --upgrade."


def _install_desktop_icons(install_dir: Path, data_home: Path, ulog: UpdaterLogger) -> None:
    hicolor = data_home / "icons" / "hicolor"
    # Clean legacy scalable app icon paths (matching install.sh)
    for legacy in (
        hicolor / "scalable" / "apps" / "com.oparada.WaveController.svg",
        hicolor / "scalable" / "apps" / "WaveController.svg",
    ):
        legacy.unlink(missing_ok=True)

    icons_src_dir = install_dir / "assets" / "icons"
    if not icons_src_dir.is_dir():
        return

    src_png = icons_src_dir / "com.oparada.WaveController.png"
    if not src_png.is_file():
        src_png = icons_src_dir / "WaveController.png"

    if src_png.is_file():
        pil_image = None
        try:
            from PIL import Image
            pil_image = Image.open(src_png)
        except Exception:
            pil_image = None

        try:
            for res in (48, 64, 128, 256, 512):
                res_dir = hicolor / f"{res}x{res}" / "apps"
                res_dir.mkdir(parents=True, exist_ok=True)
                primary_dst = res_dir / "com.oparada.WaveController.png"
                alias_dst = res_dir / "WaveController.png"
                if pil_image is not None:
                    try:
                        resized = pil_image.resize((res, res), Image.Resampling.LANCZOS)
                        resized.save(primary_dst)
                        shutil.copy2(primary_dst, alias_dst)
                        continue
                    except Exception:
                        pass
                shutil.copy2(src_png, primary_dst)
                shutil.copy2(src_png, alias_dst)
        finally:
            if pil_image is not None:
                try:
                    pil_image.close()
                except Exception:
                    pass

    subdirs = [
        hicolor / "scalable" / "apps",
        hicolor / "symbolic" / "apps",
        hicolor / "scalable" / "status",
        hicolor / "symbolic" / "status",
        hicolor / "scalable" / "panel",
        hicolor / "22x22" / "status",
    ]
    for d in subdirs:
        d.mkdir(parents=True, exist_ok=True)

    for sym_file in icons_src_dir.glob("*-symbolic.svg"):
        for target_dir in (
            hicolor / "scalable" / "apps",
            hicolor / "symbolic" / "apps",
            hicolor / "scalable" / "status",
            hicolor / "symbolic" / "status",
        ):
            shutil.copy2(sym_file, target_dir / sym_file.name)

    for svg_file in icons_src_dir.glob("*.svg"):
        if svg_file.name not in ("WaveController.svg", "com.oparada.WaveController.svg"):
            shutil.copy2(svg_file, hicolor / "scalable" / "apps" / svg_file.name)

    for tray_file in icons_src_dir.glob("*tray*"):
        if tray_file.is_file():
            for target_dir in (
                hicolor / "scalable" / "status",
                hicolor / "symbolic" / "status",
                hicolor / "scalable" / "panel",
                hicolor / "22x22" / "status",
            ):
                try:
                    shutil.copy2(tray_file, target_dir / tray_file.name)
                except OSError:
                    pass

    for cmd in (
        ["gtk-update-icon-cache", "-f", "-t", str(hicolor)],
        ["kbuildsycoca6", "--noincremental"],
    ):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except Exception as e:
                ulog.line(f"[WaveController Updater] Non-fatal icon cache warning: {e}")


def install_user_artifacts(
    source_root: Path,
    built_sidecars: dict[str, Path],
    remote_version: str,
    on_install_progress: Callable[[float], None],
    ulog: UpdaterLogger,
) -> UpdateResult:
    """
    Atomically installs WaveController user-space artifacts without requiring sudo.
    Preserves `~/.config/WaveController/` completely untouched.
    """
    home = home_dir()
    data_home = user_data_dir()
    config_home = user_config_dir()
    install_dir = default_install_dir()
    bin_dir = home / ".local" / "bin"
    apps_dir = data_home / "applications"
    ladspa_dir = home / ".ladspa"
    wp_conf_dir = config_home / "wireplumber" / "wireplumber.conf.d"
    wp_scripts_dir = data_home / "wireplumber" / "scripts" / "linking"
    systemd_user_dir = config_home / "systemd" / "user"

    install_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    apps_dir.mkdir(parents=True, exist_ok=True)
    ladspa_dir.mkdir(parents=True, exist_ok=True)

    # 1. Atomically swap core application directories (preserving bin/ and user config)
    ulog.line(f"[WaveController Updater] Installing application files -> {install_dir}")
    for dirname in ("wavecontroller", "assets", "data", "scripts"):
        src_dir = source_root / dirname
        if src_dir.is_dir():
            _atomic_swap_dir(src_dir, install_dir / dirname, {"__pycache__"})

    for filename, mode in (
        ("main.py", 0o755),
        ("requirements.txt", 0o644),
        ("repo", 0o644),
        ("updater.sh", 0o755),
    ):
        src_file = source_root / filename
        if src_file.is_file():
            _atomic_copy_file(src_file, install_dir / filename, mode=mode)

    if not (install_dir / "repo").is_file():
        _atomic_write_text(install_dir / "repo", f"{resolve_repo()}\n", mode=0o644)

    installed_version = read_extracted_version(source_root) or remote_version
    _atomic_write_text(install_dir / "version", f"{installed_version}\n", mode=0o644)
    on_install_progress(0.84)

    # 2. Install bundled LADSPA .so plugins (non-destructive)
    bundled_plugins = source_root / "wavecontroller" / "assets" / "plugins"
    if bundled_plugins.is_dir():
        for so_file in bundled_plugins.glob("*.so"):
            dst_so = ladspa_dir / so_file.name
            if not dst_so.exists():
                try:
                    _atomic_copy_file(so_file, dst_so)
                except OSError as e:
                    ulog.line(f"[WaveController Updater] Note: skipped LADSPA plugin {so_file.name}: {e}")

    # 3. Atomically install any rebuilt native Rust sidecars
    installed_sidecars: list[str] = []
    if built_sidecars:
        sidecar_bin_dir = install_dir / "bin"
        sidecar_bin_dir.mkdir(parents=True, exist_ok=True)
        for name, built_path in built_sidecars.items():
            if built_path.is_file():
                dst_bin = sidecar_bin_dir / name
                ulog.line(f"[WaveController Updater] Installing native sidecar -> {dst_bin}")
                _atomic_copy_file(built_path, dst_bin, mode=0o755)
                installed_sidecars.append(name)
    on_install_progress(0.89)

    # 4. Refresh CLI wrapper in ~/.local/bin/wavecontroller (portable across standard distros & NixOS)
    dest_bin = bin_dir / "wavecontroller"
    wrapper_content = (
        "#!/usr/bin/env bash\n"
        'export PATH="${HOME}/.local/bin:${PATH}"\n'
        'PY_BIN="/usr/bin/python3"\n'
        '[ -x "${PY_BIN}" ] || PY_BIN="$(command -v python3)"\n'
        'exec "${PY_BIN}" "${HOME}/.local/share/wavecontroller/main.py" "$@"\n'
    )
    _atomic_write_text(dest_bin, wrapper_content, mode=0o755)

    # 5. Refresh icons & desktop entry
    _install_desktop_icons(install_dir, data_home, ulog)
    desktop_content = (
        "[Desktop Entry]\n"
        "Name=WaveController\n"
        "GenericName=Audio Mixer\n"
        "Comment=Elgato Wave Link & Advanced Multi-Track Virtual Mixer for Linux\n"
        f"Exec={dest_bin}\n"
        "Icon=com.oparada.WaveController\n"
        "Terminal=false\n"
        "Type=Application\n"
        "Categories=AudioVideo;Audio;Mixer;GTK;\n"
        "StartupWMClass=com.oparada.WaveController\n"
        "Keywords=audio;mixer;wave;elgato;pipewire;volume;\n"
    )
    _atomic_write_text(apps_dir / f"{APP_ID}.desktop", desktop_content, mode=0o755)
    if shutil.which("update-desktop-database"):
        try:
            subprocess.run(
                ["update-desktop-database", str(apps_dir)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except Exception:
            pass
    on_install_progress(0.94)

    # 6. Sync user-space WirePlumber studio configs (defer restart until app Restart Handoff!)
    wireplumber_changed = False
    wp_files = [
        (
            install_dir / "data" / "51-wavecontroller-wave-xlr.conf",
            wp_conf_dir / "51-wavecontroller-wave-xlr.conf",
        ),
        (
            install_dir / "data" / "52-wavecontroller-routing.conf",
            wp_conf_dir / "52-wavecontroller-routing.conf",
        ),
        (
            install_dir / "data" / "wireplumber" / "wavecontroller-route-guard.lua",
            wp_scripts_dir / "wavecontroller-route-guard.lua",
        ),
    ]
    for src_wp, dst_wp in wp_files:
        if src_wp.is_file():
            dst_wp.parent.mkdir(parents=True, exist_ok=True)
            if not dst_wp.is_file() or not filecmp.cmp(str(src_wp), str(dst_wp), shallow=False):
                _atomic_copy_file(src_wp, dst_wp, mode=0o644)
                wireplumber_changed = True
                ulog.line(f"[WaveController Updater] Updated user WirePlumber config: {dst_wp}")

    # 7. Refresh systemd user unit if already present
    service_file = systemd_user_dir / SERVICE_NAME
    if service_file.is_file():
        unit_content = (
            "[Unit]\n"
            "Description=WaveController Audio Routing Daemon\n"
            "Documentation=https://github.com/oparada1988/WaveController\n"
            "After=graphical-session.target pipewire.service wireplumber.service\n"
            "Wants=pipewire.service wireplumber.service\n"
            "PartOf=graphical-session.target\n"
            "\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart={dest_bin} --daemon\n"
            "Restart=on-failure\n"
            "RestartSec=3\n"
            "StandardOutput=journal\n"
            "StandardError=journal\n"
            "\n"
            "[Install]\n"
            "WantedBy=graphical-session.target\n"
        )
        try:
            if service_file.read_text(encoding="utf-8") != unit_content:
                _atomic_write_text(service_file, unit_content, mode=0o644)
                if shutil.which("systemctl"):
                    subprocess.run(
                        ["systemctl", "--user", "daemon-reload"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
        except OSError:
            pass

    changed_system_files = list_changed_system_files(source_root)
    system_files_changed = bool(changed_system_files)
    if system_files_changed:
        ulog.line(
            "[WaveController Updater] Note: root-owned system files differ from installed copies "
            f"({', '.join(changed_system_files)}); optional pkexec update will be offered on completion."
        )

    on_install_progress(1.0)
    return UpdateResult(
        installed_bin=dest_bin,
        remote_version=installed_version,
        wireplumber_changed=wireplumber_changed,
        system_files_changed=system_files_changed,
        changed_system_files=changed_system_files,
        sidecars_built=tuple(installed_sidecars),
    )


def run_update_pipeline(
    repo: str,
    local_version: str,
    remote_version: str,
    on_event: Callable[[str, object], None],
) -> None:
    """
    Executes the full update pipeline off the GTK main thread.
    Emits events via `on_event(kind, payload)`:
      - ("stage_downloading", None)
      - ("download_progress", float)
      - ("stage_installing", None)
      - ("install_progress", float)
      - ("complete", UpdateResult)
      - ("failed", (message: str, log_path: Path))
    """
    ulog = UpdaterLogger()
    ulog.line(
        f"[WaveController Updater] Starting in-app update: "
        f"{local_version} -> {remote_version} (repo={repo})"
    )

    try:
        result = _run_update_pipeline_inner(repo, local_version, remote_version, on_event, ulog)
        ulog.line(
            f"[WaveController Updater] Update complete! Installed v{result.remote_version} "
            f"(launcher: {result.installed_bin})"
        )
        log.info(
            "WaveController in-app update to %s succeeded (%s)",
            result.remote_version,
            result.installed_bin,
        )
        on_event("complete", result)
    except Exception as exc:
        msg = str(exc).strip() or "Could not complete update."
        ulog.line(f"[WaveController Updater] ERROR: {msg}")
        log.error("WaveController in-app update failed: %s", msg)
        on_event("failed", (msg, ulog.path))
    finally:
        ulog.close()


def _run_update_pipeline_inner(
    repo: str,
    local_version: str,
    remote_version: str,
    on_event: Callable[[str, object], None],
    ulog: UpdaterLogger,
) -> UpdateResult:
    on_event("stage_downloading", None)

    zip_url = dist_artifact_url(repo, "source.zip", remote_version)
    sha_url = dist_artifact_url(repo, "source.zip.sha256", remote_version)

    with tempfile.TemporaryDirectory(prefix=f"wavecontroller-update-{os.getpid()}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        zip_path = tmp_dir / "source.zip"

        # 1. Stream source.zip with live byte progress
        downloaded_size = _download_with_progress(
            zip_url,
            zip_path,
            on_progress=lambda p: on_event("download_progress", p),
            ulog=ulog,
        )
        if downloaded_size <= 0 or not zip_path.is_file():
            raise RuntimeError("Downloaded update package was empty.")
        ulog.line(f"[WaveController Updater] Downloaded source.zip ({downloaded_size} bytes).")
        on_event("download_progress", 0.90)

        # 2. Strictly verify SHA256 integrity
        ulog.line(f"[WaveController Updater] Fetching SHA256 from {sha_url}...")
        remote_sha = _fetch_remote_sha256(sha_url)
        local_sha = compute_file_sha256(zip_path)
        if local_sha != remote_sha:
            ulog.line(
                f"[WaveController Updater] SHA256 mismatch! expected={remote_sha}, got={local_sha}"
            )
            raise RuntimeError("Update checksum mismatch — installation aborted.")
        ulog.line("[WaveController Updater] SHA256 verified successfully.")
        on_event("download_progress", 1.0)

        # =====================================================================
        # Transition to Stage 3: Installing
        # =====================================================================
        on_event("stage_installing", None)
        on_event("install_progress", 0.08)

        # 3. Extract archive safely
        extract_dir = tmp_dir / "extract"
        ulog.line("[WaveController Updater] Extracting update archive...")
        content_root = extract_zip_safely(zip_path, extract_dir)
        if not (content_root / "main.py").is_file() or not (
            content_root / "wavecontroller" / "__init__.py"
        ).is_file():
            raise RuntimeError("Update package is missing WaveController source files.")

        extracted_version = read_extracted_version(content_root)
        if not extracted_version:
            raise RuntimeError("Update package does not contain a valid WaveController version.")
        ulog.line(
            f"[WaveController Updater] Extracted archive version: {extracted_version} "
            f"(local={local_version}, expected={remote_version})"
        )
        if not is_newer_version(extracted_version, local_version) or is_newer_version(
            remote_version, extracted_version
        ):
            raise RuntimeError(
                f"Update package on GitHub is still publishing (archive is v{extracted_version}, "
                f"expected v{remote_version}). Please wait a minute and try again."
            )
        on_event("install_progress", 0.16)

        # 4. Pre-Built-First Native Sidecars (`dist` + SHA256 + `ldd -r`), with Cargo Source Fallback
        built_sidecars: dict[str, Path] = {}
        sidecar_specs = (
            ("pw-control", "wavecontroller-pw-control"),
            ("dsp-host", "wavecontroller-dsp-host"),
        )
        all_sidecar_names = tuple(bin_name for _, bin_name in sidecar_specs)

        # 4a. Try SHA256 + `ldd -r` verified pre-built sidecars FIRST (2-3s total update!)
        prebuilt = download_prebuilt_sidecars(
            repo=repo,
            remote_version=extracted_version,
            dest_dir=tmp_dir / "prebuilt-sidecars",
            needed_binaries=all_sidecar_names,
            on_install_progress=lambda p: on_event("install_progress", p),
            ulog=ulog,
        )
        built_sidecars.update(prebuilt)

        # 4b. Compile from source ONLY for sidecars that were unavailable or failed `ldd -r`
        missing_specs = [
            (folder, bin_name)
            for folder, bin_name in sidecar_specs
            if bin_name not in built_sidecars
        ]
        if missing_specs:
            cargo_bin = find_cargo_binary()
            path_env = augmented_path_env()
            has_pw_dev = has_libpipewire_dev(path_env) if cargo_bin else False

            if cargo_bin and has_pw_dev:
                cache_src_dir = user_cache_dir() / "wavecontroller" / "updater-src"
                ulog.line(
                    f"[WaveController Updater] Building remaining native sidecars from source "
                    f"({', '.join(b for _, b in missing_specs)}) -> {cache_src_dir}"
                )
                _sync_source_cache(content_root, cache_src_dir, ulog)
                on_event("install_progress", 0.30)

                span = 0.48 / len(missing_specs)
                for idx, (folder, bin_name) in enumerate(missing_specs):
                    p_start = 0.30 + idx * span
                    p_end = p_start + span
                    crate_dir = cache_src_dir / "native" / folder
                    built = _build_optional_rust_sidecar(
                        crate_dir=crate_dir,
                        binary_name=bin_name,
                        cargo_bin=cargo_bin,
                        path_env=path_env,
                        progress_start=p_start,
                        progress_end=p_end,
                        on_install_progress=lambda p: on_event("install_progress", p),
                        ulog=ulog,
                    )
                    if built is not None:
                        built_sidecars[bin_name] = built
            else:
                ulog.line(
                    "[WaveController Updater] Pre-built sidecars unavailable/incompatible and "
                    "Rust/libpipewire-0.3-dev not detected; preserving existing binaries / fallbacks."
                )
        else:
            ulog.line(
                "[WaveController Updater] All native sidecars satisfied by verified pre-built "
                "binaries (skipping Cargo build)."
            )
        on_event("install_progress", 0.78)

        # 5. Atomically install Python files, assets, icons, launcher, and user WirePlumber configs
        return install_user_artifacts(
            source_root=content_root,
            built_sidecars=built_sidecars,
            remote_version=extracted_version,
            on_install_progress=lambda p: on_event("install_progress", p),
            ulog=ulog,
        )


# ---------------------------------------------------------------------------
# Detached Restart Handoff (Safe for both Direct Launch & systemd service)
# ---------------------------------------------------------------------------

def is_systemd_user_service_active() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", SERVICE_NAME],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def build_restart_handoff_script(via_systemd: bool, wireplumber_changed: bool = False) -> str:
    wp_block = ""
    if wireplumber_changed:
        wp_block = (
            "if systemctl --user is-active --quiet wireplumber.service 2>/dev/null; then\n"
            "    systemctl --user restart wireplumber.service 2>/dev/null || true\n"
            "    sleep 1.2\n"
            "fi\n"
        )

    wait_block = (
        "i=0\n"
        'while kill -0 "$1" 2>/dev/null && [ "$i" -lt 160 ]; do\n'
        "    sleep 0.05\n"
        "    i=$((i + 1))\n"
        "done\n"
    )

    if via_systemd:
        return (
            wait_block
            + wp_block
            + f"systemctl --user restart {SERVICE_NAME} 2>/dev/null "
            + f"|| systemctl --user start {SERVICE_NAME} 2>/dev/null || true\n"
            + "j=0\n"
            + 'while [ "$j" -lt 60 ]; do\n'
            + f"    if busctl --user status {APP_ID} >/dev/null 2>&1; then\n"
            + "        break\n"
            + "    fi\n"
            + "    sleep 0.1\n"
            + "    j=$((j + 1))\n"
            + "done\n"
            + 'exec "$2"\n'
        )
    return wait_block + wp_block + 'exec "$2"\n'


def spawn_detached_restart_handoff(
    new_bin: Path,
    wireplumber_changed: bool = False,
) -> None:
    """
    Spawns a detached helper outside WaveController's cgroup that:
      1. Waits until the current WaveController PID finishes clean PipeWire shutdown,
      2. Restarts WirePlumber only if user WirePlumber configs changed during update,
      3. If `wavecontroller.service` was active, restarts it, waits for D-Bus readiness,
         and invokes `~/.local/bin/wavecontroller` to present the GUI window;
         otherwise directly `exec`s the new launcher.
    """
    pid_str = str(os.getpid())
    bin_str = str(new_bin)
    via_systemd = is_systemd_user_service_active()
    script = build_restart_handoff_script(
        via_systemd=via_systemd,
        wireplumber_changed=wireplumber_changed,
    )

    if shutil.which("systemd-run"):
        cmd = ["systemd-run", "--user", "--no-block", "--collect", "--quiet"]
        for var in (
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_CURRENT_DESKTOP",
            "XDG_DATA_HOME",
            "XDG_CONFIG_HOME",
            "XDG_CACHE_HOME",
            "HOME",
            "PATH",
        ):
            val = os.environ.get(var)
            if val is not None:
                cmd.append(f"--setenv={var}={val}")
        cmd.extend(["--", "sh", "-c", script, "wavecontroller-restart", pid_str, bin_str])
        try:
            res = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            if res.returncode == 0:
                log.info(
                    "Scheduled detached WaveController restart via systemd-run "
                    "(systemd_service=%s, wireplumber_changed=%s)",
                    via_systemd,
                    wireplumber_changed,
                )
                return
        except Exception as e:
            log.warning("systemd-run handoff failed (%s); falling back to setsid", e)

    try:
        subprocess.Popen(
            ["setsid", "sh", "-c", script, "wavecontroller-restart", pid_str, bin_str],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        log.info("Scheduled detached WaveController restart via setsid fallback")
    except Exception as e:
        log.error("Failed to schedule WaveController restart handoff: %s", e)
