#!/usr/bin/env bash
# ==============================================================================
# WaveController CLI Self-Updater (Standalone Fallback)
#
# Mirrors Ballista's standalone updater.sh:
#   1. Checks GitHub `dist/version` for a newer WaveController release
#   2. Downloads & SHA256-verifies `dist/source.zip` (+ verifies archive version)
#   3. Tries pre-built native sidecars (`wavecontroller-pw-control` &
#      `wavecontroller-dsp-host`) for the detected arch+libc FIRST, verifying
#      SHA256 + `LC_ALL=C ldd -r` runtime compatibility, with automatic Cargo
#      source build fallback for any unavailable/incompatible binary
#   4. Installs user-space files atomically into `~/.local/share/wavecontroller`
#      without touching `~/.config/WaveController/` or requiring sudo
#   5. Cleanly restarts WirePlumber (only if user configs changed) and
#      `wavecontroller.service` / `wavecontroller-gui.service` if active
#
# Usage:
#   ./updater.sh              # normal automatic check & update
#   ./updater.sh --check      # check for updates only (no changes)
#   ./updater.sh -v 0.0.1.0   # force a fake local version (for testing)
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/wavecontroller"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}"
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/wavecontroller/updater-src"
BIN_DIR="$HOME/.local/bin"

find_file() {
    local name="$1"
    local candidates=(
        "$SCRIPT_DIR/$name"
        "$PWD/$name"
        "$DATA_DIR/$name"
    )
    for f in "${candidates[@]}"; do
        if [[ -f "$f" ]]; then
            echo "$f"
            return 0
        fi
    done
    return 1
}

REPO_PATH="$(find_file "repo" || true)"
VERSION_PATH="$(find_file "version" || true)"

REPO="${WAVECONTROLLER_UPDATE_REPO:-}"
if [[ -z "$REPO" && -n "$REPO_PATH" ]]; then
    REPO="$(tr -d '[:space:]' < "$REPO_PATH" 2>/dev/null || true)"
fi
if [[ -z "$REPO" ]]; then
    REPO="oparada1988/WaveController"
fi

FAKE_VERSION="${WAVECONTROLLER_FAKE_VERSION:-}"
CHECK_ONLY=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        -v|--fake-version)
            FAKE_VERSION="${2:-}"
            shift 2
            ;;
        --fake-version=*)
            FAKE_VERSION="${1#*=}"
            shift
            ;;
        --check|-c)
            CHECK_ONLY=true
            shift
            ;;
        *)
            shift
            ;;
    esac
done

info() { echo "[WaveController Updater] $*"; }
err()  { echo "[WaveController Updater] $*" >&2; }
warn() { echo "[WaveController Updater] WARNING: $*" >&2; }

# Ensure cargo and ~/.local/bin are discoverable even under minimal systemd/cron PATH
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"

# Compare dotted numeric versions (supports both 3-part SemVer and WaveController 4-part)
is_remote_newer() {
    python3 - "$1" "$2" <<'PY'
import re, sys

def parse(raw):
    s = (raw or "").strip().lstrip("vV")
    if not s:
        return None
    core = re.split(r"[-+]", s, maxsplit=1)[0]
    parts = core.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return [int(p) for p in parts]

r, l = parse(sys.argv[1]), parse(sys.argv[2])
if r is None or l is None:
    sys.exit(1)
n = max(len(r), len(l))
r += [0] * (n - len(r))
l += [0] * (n - len(l))
sys.exit(0 if r > l else 1)
PY
}

versions_equal() {
    python3 - "$1" "$2" <<'PY'
import re, sys

def parse(raw):
    s = (raw or "").strip().lstrip("vV")
    if not s:
        return None
    core = re.split(r"[-+]", s, maxsplit=1)[0]
    parts = core.split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return [int(p) for p in parts]

a, b = parse(sys.argv[1]), parse(sys.argv[2])
if a is None or b is None:
    sys.exit(1)
n = max(len(a), len(b))
a += [0] * (n - len(a))
b += [0] * (n - len(b))
sys.exit(0 if a == b else 1)
PY
}

# Verify pre-built ELF resolves all shared libraries and GLIBC/PipeWire symbols via `ldd -r`
check_binary_compat() {
    local bin="$1"
    chmod +x "$bin" 2>/dev/null || true
    local ldd_out
    if ! ldd_out="$(LC_ALL=C ldd -r "$bin" 2>&1)"; then
        warn "ldd -r failed for $(basename "$bin"): $(printf '%s\n' "$ldd_out" | head -n 3 | tr '\n' ' ')"
        return 1
    fi
    if printf '%s\n' "$ldd_out" | grep -Eqi "not found|undefined symbol|not a dynamic executable"; then
        warn "Pre-built $(basename "$bin") incompatible with system libraries: $(printf '%s\n' "$ldd_out" | grep -Ei "not found|undefined symbol|not a dynamic executable" | head -n 3 | tr '\n' ' ')"
        return 1
    fi
    return 0
}

read_local_version() {
    if [[ -n "$FAKE_VERSION" ]]; then
        echo "$FAKE_VERSION"
        return 0
    fi
    if [[ -n "$VERSION_PATH" && -f "$VERSION_PATH" ]]; then
        local v
        v="$(tr -d '[:space:]' < "$VERSION_PATH" 2>/dev/null || true)"
        if [[ -n "$v" ]]; then
            echo "$v"
            return 0
        fi
    fi
    local init_py=""
    for candidate in "$DATA_DIR/wavecontroller/__init__.py" "$SCRIPT_DIR/wavecontroller/__init__.py"; do
        if [[ -f "$candidate" ]]; then
            init_py="$candidate"
            break
        fi
    done
    if [[ -n "$init_py" ]]; then
        python3 -c '
import pathlib, re, sys
txt = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
m = re.search(r"__version__\s*=\s*[\"\x27]([^\"\x27]+)[\"\x27]", txt)
if m:
    print(m.group(1).strip())
' "$init_py" 2>/dev/null || true
    fi
}

TMP_DIR=""
cleanup() {
    [[ -n "$TMP_DIR" ]] && rm -rf "$TMP_DIR" 2>/dev/null || true
}
trap cleanup EXIT

LOCAL_VERSION="$(read_local_version)"
info "Local version: ${LOCAL_VERSION:-<none>} (repo: $REPO)"

REMOTE_VERSION_URL="https://raw.githubusercontent.com/${REPO}/refs/heads/dist/version"
REMOTE_VERSION="$(curl -sSL --fail --max-time 15 -H "User-Agent: WaveController-Updater" -H "Cache-Control: no-cache" "$REMOTE_VERSION_URL" 2>/dev/null | tr -d '[:space:]' || true)"
if [[ -z "$REMOTE_VERSION" ]]; then
    info "Offline or cannot reach the update server. Skipping update check."
    exit 0
fi

if [[ -n "$LOCAL_VERSION" ]] && ! is_remote_newer "$REMOTE_VERSION" "$LOCAL_VERSION"; then
    info "Already up to date (local=$LOCAL_VERSION, remote=$REMOTE_VERSION)."
    exit 0
fi

info "Update available: ${LOCAL_VERSION:-<none>} -> $REMOTE_VERSION"
if [[ "$CHECK_ONLY" == true ]]; then
    exit 0
fi

TMP_DIR="$(mktemp -d)"
ZIP_PATH="$TMP_DIR/source.zip"
EXTRACT_DIR="$TMP_DIR/extract"
SOURCE_ZIP_URL="https://raw.githubusercontent.com/${REPO}/refs/heads/dist/source.zip?v=${REMOTE_VERSION}"
SHA256_URL="https://raw.githubusercontent.com/${REPO}/refs/heads/dist/source.zip.sha256?v=${REMOTE_VERSION}"

# 1. Download & SHA256-verify source.zip
info "Downloading source package..."
curl -sSL --fail --max-time 300 -H "User-Agent: WaveController-Updater" -H "Cache-Control: no-cache" -o "$ZIP_PATH" "$SOURCE_ZIP_URL"
if [[ ! -s "$ZIP_PATH" ]]; then
    err "Downloaded source.zip is empty. Aborting."
    exit 1
fi

info "Verifying source.zip SHA256 checksum..."
REMOTE_SHA="$(curl -sSL --fail --max-time 15 -H "User-Agent: WaveController-Updater" -H "Cache-Control: no-cache" "$SHA256_URL" 2>/dev/null | awk '{print $1}' | tr '[:upper:]' '[:lower:]' || true)"
if [[ ! "$REMOTE_SHA" =~ ^[0-9a-f]{64}$ ]]; then
    err "SHA256 hash is empty or invalid — aborting to protect installation."
    exit 1
fi
LOCAL_SHA="$(sha256sum "$ZIP_PATH" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')"
if [[ "$LOCAL_SHA" != "$REMOTE_SHA" ]]; then
    err "SHA256 mismatch! Expected $REMOTE_SHA, got $LOCAL_SHA"
    exit 1
fi
info "source.zip SHA256 verified."

# 2. Extract safely & verify packaged version matches REMOTE_VERSION
mkdir -p "$EXTRACT_DIR"
python3 - "$ZIP_PATH" "$EXTRACT_DIR" <<'PY'
import pathlib, sys, zipfile
zip_path = pathlib.Path(sys.argv[1])
out_dir = pathlib.Path(sys.argv[2]).resolve()
with zipfile.ZipFile(zip_path, "r") as zf:
    for info in zf.infolist():
        dest = (out_dir / info.filename).resolve()
        if dest != out_dir and out_dir not in dest.parents:
            sys.exit("Update archive contains unsafe file paths.")
    zf.extractall(out_dir)
PY

CONTENT_ROOT="$EXTRACT_DIR"
TOP_ENTRIES=("$EXTRACT_DIR"/*)
if [[ ${#TOP_ENTRIES[@]} -eq 1 && -d "${TOP_ENTRIES[0]}" ]]; then
    CONTENT_ROOT="${TOP_ENTRIES[0]}"
fi

if [[ ! -f "$CONTENT_ROOT/main.py" || ! -f "$CONTENT_ROOT/wavecontroller/__init__.py" ]]; then
    err "Extracted source archive is missing WaveController source files. Aborting."
    exit 1
fi

PACKAGED_VER="$(python3 -c '
import pathlib, re, sys
root = pathlib.Path(sys.argv[1])
init_py = root / "wavecontroller" / "__init__.py"
m = re.search(r"__version__\s*=\s*[\"\x27]([^\"\x27]+)[\"\x27]", init_py.read_text(encoding="utf-8", errors="replace"))
if m:
    print(m.group(1).strip())
elif (root / "version").is_file():
    print((root / "version").read_text(encoding="utf-8", errors="replace").strip())
' "$CONTENT_ROOT")"

if [[ -z "$PACKAGED_VER" ]] || ! versions_equal "$PACKAGED_VER" "$REMOTE_VERSION"; then
    err "Update package version mismatch (expected $REMOTE_VERSION, got ${PACKAGED_VER:-<empty>}). Please retry in a moment."
    exit 1
fi

# 3. Detect arch + libc and try pre-built native sidecars FIRST
ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|amd64) RUST_ARCH="x86_64" ;;
    aarch64|arm64) RUST_ARCH="aarch64" ;;
    *) RUST_ARCH="" ;;
esac

LIBC="gnu"
if [[ -n "$RUST_ARCH" ]]; then
    # Capture output first because musl's `ldd --version` exits non-zero under pipefail
    LDD_VER_OUT="$(LC_ALL=C ldd --version 2>&1 || true)"
    if printf '%s\n' "$LDD_VER_OUT" | grep -qi "musl"; then
        LIBC="musl"
    fi
fi

RUST_TARGET=""
if [[ -n "$RUST_ARCH" ]]; then
    RUST_TARGET="${RUST_ARCH}-${LIBC}"
fi
info "Detected native sidecar target: ${RUST_TARGET:-<unsupported>}"

STAGED_BIN_DIR="$TMP_DIR/staged-sidecars"
mkdir -p "$STAGED_BIN_DIR"
HAVE_PW_CONTROL=false
HAVE_DSP_HOST=false

if [[ -n "$RUST_TARGET" ]]; then
    CANDIDATE_URLS=(
        "https://raw.githubusercontent.com/${REPO}/refs/heads/dist/wavecontroller-native-${RUST_TARGET}.tar.gz?v=${REMOTE_VERSION}|https://raw.githubusercontent.com/${REPO}/refs/heads/dist/wavecontroller-native-${RUST_TARGET}.tar.gz.sha256?v=${REMOTE_VERSION}"
    )
    if [[ "$RUST_TARGET" == "x86_64-gnu" ]]; then
        CANDIDATE_URLS+=(
            "https://github.com/${REPO}/releases/download/v${REMOTE_VERSION#v}/wavecontroller-native-linux-x86_64.tar.gz|https://github.com/${REPO}/releases/download/v${REMOTE_VERSION#v}/wavecontroller-native-linux-x86_64.tar.gz.sha256"
            "https://github.com/${REPO}/releases/latest/download/wavecontroller-native-linux-x86_64.tar.gz|https://github.com/${REPO}/releases/latest/download/wavecontroller-native-linux-x86_64.tar.gz.sha256"
        )
    fi

    attempt_idx=0
    for pair in "${CANDIDATE_URLS[@]}"; do
        tar_url="${pair%%|*}"
        sha_url="${pair##*|}"
        tar_path="$TMP_DIR/native-${attempt_idx}.tar.gz"
        bin_extract="$TMP_DIR/native-extract-${attempt_idx}"
        attempt_idx=$((attempt_idx + 1))

        info "Checking pre-built native sidecars ($tar_url)..."
        if curl -sSL --fail --max-time 90 -H "User-Agent: WaveController-Updater" -H "Cache-Control: no-cache" -o "$tar_path" "$tar_url" 2>/dev/null && [[ -s "$tar_path" ]]; then
            r_sha="$(curl -sSL --fail --max-time 15 -H "User-Agent: WaveController-Updater" -H "Cache-Control: no-cache" "$sha_url" 2>/dev/null | awk '{print $1}' | tr '[:upper:]' '[:lower:]' || true)"
            l_sha="$(sha256sum "$tar_path" | awk '{print $1}' | tr '[:upper:]' '[:lower:]')"
            if [[ "$r_sha" =~ ^[0-9a-f]{64}$ && "$l_sha" == "$r_sha" ]]; then
                mkdir -p "$bin_extract"
                if tar -xzf "$tar_path" -C "$bin_extract" 2>/dev/null; then
                    if [[ "$HAVE_PW_CONTROL" == false && -f "$bin_extract/wavecontroller-pw-control" ]]; then
                        if check_binary_compat "$bin_extract/wavecontroller-pw-control"; then
                            install -m 0755 "$bin_extract/wavecontroller-pw-control" "$STAGED_BIN_DIR/wavecontroller-pw-control"
                            HAVE_PW_CONTROL=true
                            info "Verified pre-built wavecontroller-pw-control ($RUST_TARGET)."
                        fi
                    fi
                    if [[ "$HAVE_DSP_HOST" == false && -f "$bin_extract/wavecontroller-dsp-host" ]]; then
                        if check_binary_compat "$bin_extract/wavecontroller-dsp-host"; then
                            install -m 0755 "$bin_extract/wavecontroller-dsp-host" "$STAGED_BIN_DIR/wavecontroller-dsp-host"
                            HAVE_DSP_HOST=true
                            info "Verified pre-built wavecontroller-dsp-host ($RUST_TARGET)."
                        fi
                    fi
                    if [[ "$HAVE_PW_CONTROL" == true && "$HAVE_DSP_HOST" == true ]]; then
                        break
                    fi
                fi
            else
                warn "Pre-built native sidecars SHA256 mismatch; skipping $tar_url."
            fi
        fi
    done
fi

# 4. Selective Cargo source build fallback for any missing/incompatible native sidecar
if [[ "$HAVE_PW_CONTROL" == false || "$HAVE_DSP_HOST" == false ]]; then
    if command -v cargo >/dev/null 2>&1 && command -v pkg-config >/dev/null 2>&1 && pkg-config --exists libpipewire-0.3 2>/dev/null; then
        info "Building remaining native sidecars from source in $CACHE_DIR..."
        mkdir -p "$CACHE_DIR"
        if command -v rsync >/dev/null 2>&1; then
            rsync -a --delete --exclude='target' --exclude='.git' --exclude='__pycache__' "$CONTENT_ROOT/" "$CACHE_DIR/"
        else
            find "$CACHE_DIR" -mindepth 1 -maxdepth 1 ! -name 'native' ! -name '.git' -exec rm -rf {} +
            cp -a "$CONTENT_ROOT"/. "$CACHE_DIR/"
        fi

        if [[ -z "${BINDGEN_EXTRA_CLANG_ARGS:-}" ]] && command -v gcc >/dev/null 2>&1; then
            GCC_INC="$(gcc -print-file-name=include 2>/dev/null || true)"
            if [[ -n "$GCC_INC" && -d "$GCC_INC" ]]; then
                export BINDGEN_EXTRA_CLANG_ARGS="-isystem ${GCC_INC}"
            fi
        fi

        if [[ "$HAVE_PW_CONTROL" == false && -f "$CACHE_DIR/native/pw-control/Cargo.toml" ]]; then
            if (cd "$CACHE_DIR/native/pw-control" && cargo build --release) && [[ -f "$CACHE_DIR/native/pw-control/target/release/wavecontroller-pw-control" ]]; then
                install -m 0755 "$CACHE_DIR/native/pw-control/target/release/wavecontroller-pw-control" "$STAGED_BIN_DIR/wavecontroller-pw-control"
                HAVE_PW_CONTROL=true
                info "Built wavecontroller-pw-control from source."
            else
                warn "wavecontroller-pw-control source build failed; preserving existing binary/fallback."
            fi
        fi

        if [[ "$HAVE_DSP_HOST" == false && -f "$CACHE_DIR/native/dsp-host/Cargo.toml" ]]; then
            if (cd "$CACHE_DIR/native/dsp-host" && cargo build --release) && [[ -f "$CACHE_DIR/native/dsp-host/target/release/wavecontroller-dsp-host" ]]; then
                install -m 0755 "$CACHE_DIR/native/dsp-host/target/release/wavecontroller-dsp-host" "$STAGED_BIN_DIR/wavecontroller-dsp-host"
                HAVE_DSP_HOST=true
                info "Built wavecontroller-dsp-host from source."
            else
                warn "wavecontroller-dsp-host source build failed; preserving existing binary/fallback."
            fi
        fi
    else
        info "Rust/libpipewire-0.3-dev not found for source fallback; keeping existing sidecars / standard fallbacks."
    fi
fi

# 5. Atomically install user-space artifacts using WaveController's own verified installer routine
info "Installing WaveController $PACKAGED_VER atomically to $DATA_DIR..."
INSTALL_RESULT="$(python3 - "$CONTENT_ROOT" "$STAGED_BIN_DIR" "$PACKAGED_VER" <<'PY'
import json, pathlib, sys
content_root = pathlib.Path(sys.argv[1])
staged_bin_dir = pathlib.Path(sys.argv[2])
remote_ver = sys.argv[3]
sys.path.insert(0, str(content_root))
from wavecontroller.engine import updater

sidecars = {}
for name in ("wavecontroller-pw-control", "wavecontroller-dsp-host"):
    cand = staged_bin_dir / name
    if cand.is_file():
        sidecars[name] = cand

ulog = updater.UpdaterLogger()
try:
    res = updater.install_user_artifacts(
        source_root=content_root,
        built_sidecars=sidecars,
        remote_version=remote_ver,
        on_install_progress=lambda _p: None,
        ulog=ulog,
    )
finally:
    ulog.close()

print(json.dumps({
    "remote_version": res.remote_version,
    "wireplumber_changed": res.wireplumber_changed,
    "system_files_changed": res.system_files_changed,
    "changed_system_files": list(res.changed_system_files),
    "sidecars_built": list(res.sidecars_built),
}))
PY
)"

WP_CHANGED="$(python3 -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("wireplumber_changed") else "0")' "$INSTALL_RESULT")"
SYS_CHANGED="$(python3 -c 'import json,sys; print(",".join(json.loads(sys.argv[1]).get("changed_system_files") or []))' "$INSTALL_RESULT")"
SIDECARS_INSTALLED="$(python3 -c 'import json,sys; print(", ".join(json.loads(sys.argv[1]).get("sidecars_built") or []))' "$INSTALL_RESULT")"

if [[ -n "$SIDECARS_INSTALLED" ]]; then
    info "Installed native sidecars: $SIDECARS_INSTALLED"
fi

if [[ -n "$SYS_CHANGED" ]]; then
    warn "System udev & systemd files also changed ($SYS_CHANGED). Run './install.sh --upgrade' if you want to update /etc & boot rules."
fi

# 6. Restart WirePlumber (only if user WP configs changed) and active WaveController services
if [[ "$WP_CHANGED" == "1" ]] && command -v systemctl >/dev/null 2>&1; then
    if systemctl --user is-active --quiet wireplumber.service 2>/dev/null; then
        info "Restarting WirePlumber to apply updated studio audio configs..."
        systemctl --user restart wireplumber.service 2>/dev/null || true
        sleep 1
    fi
fi

if command -v systemctl >/dev/null 2>&1; then
    if systemctl --user is-active --quiet wavecontroller.service 2>/dev/null; then
        info "Restarting wavecontroller.service..."
        systemctl --user restart wavecontroller.service 2>/dev/null || true
    fi
    if systemctl --user is-active --quiet wavecontroller-gui.service 2>/dev/null; then
        info "Restarting wavecontroller-gui.service..."
        systemctl --user restart wavecontroller-gui.service 2>/dev/null || true
    fi
fi

info "Update complete (WaveController $PACKAGED_VER)!"
exit 0
