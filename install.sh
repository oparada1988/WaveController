#!/usr/bin/env bash
# ==============================================================================
# WaveController — Linux Multi-Track Mixer & Elgato Hardware Management
# Installation, Upgrade, and Uninstallation Script
# ==============================================================================

set -eo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m' # No Color

# Standard XDG Paths
INSTALL_DIR="${HOME}/.local/share/wavecontroller"
BIN_DIR="${HOME}/.local/bin"
DESKTOP_DIR="${HOME}/.local/share/applications"
ICON_PNG_DIR="${HOME}/.local/share/icons/hicolor/512x512/apps"
ICON_SVG_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
WIREPLUMBER_CONF_DIR="${HOME}/.config/wireplumber/wireplumber.conf.d"
WIREPLUMBER_SCRIPTS_DIR="${HOME}/.local/share/wireplumber/scripts/linking"
CONFIG_DIR="${HOME}/.config/WaveController"
AUTOSTART_DIR="${HOME}/.config/autostart"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || pwd)"
if [ -f "${SCRIPT_DIR}/main.py" ] && [ -d "${SCRIPT_DIR}/wavecontroller" ]; then
    REPO_DIR="${SCRIPT_DIR}"
elif [ -f "${SCRIPT_DIR}/../main.py" ] && [ -d "${SCRIPT_DIR}/../wavecontroller" ]; then
    REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
else
    REPO_DIR=""
fi

USER_ONLY=false
BUILD_FROM_SOURCE=false

# Detect immutable Linux distributions (Bazzite, Fedora Silverblue/Kinoite/Aurora/Bluefin,
# openSUSE Aeon/Kalpa/MicroOS, SteamOS, NixOS, or any system with a read-only /usr mount).
is_immutable_os() {
    if [ -e /run/ostree-booted ] \
        || [ -e /etc/NIXOS ] \
        || command -v rpm-ostree &>/dev/null \
        || command -v transactional-update &>/dev/null \
        || command -v steamos-readonly &>/dev/null; then
        return 0
    fi
    if [ ! -w /usr/bin ] && awk '$2 == "/usr" && $4 ~ /(^|,)ro(,|$)/ { found=1 } END { exit !found }' /proc/mounts 2>/dev/null; then
        return 0
    fi
    return 1
}

immutable_os_label() {
    if [ -e /run/ostree-booted ] || command -v rpm-ostree &>/dev/null; then
        local pretty=""
        if [ -f /etc/os-release ]; then
            pretty="$(. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-Fedora Atomic}" || echo "Fedora Atomic")"
        fi
        echo "${pretty:-Fedora Atomic} (ostree)"
    elif command -v transactional-update &>/dev/null; then
        echo "openSUSE Atomic (transactional-update)"
    elif command -v steamos-readonly &>/dev/null; then
        echo "SteamOS"
    elif [ -e /etc/NIXOS ]; then
        echo "NixOS"
    else
        echo "Immutable Linux (read-only /usr)"
    fi
}

can_sudo_write_dir() {
    local target_dir="$1"
    if [ "${EUID:-$(id -u)}" -eq 0 ]; then
        mkdir -p "${target_dir}" 2>/dev/null && [ -w "${target_dir}" ]
        return $?
    fi
    if ! command -v sudo &>/dev/null; then
        return 1
    fi
    sudo mkdir -p "${target_dir}" 2>/dev/null && sudo test -w "${target_dir}" 2>/dev/null
}

# Ensure repository source directory exists (auto-fetches from GitHub if running via curl | bash)
ensure_repo_dir() {
    if [ -n "${REPO_DIR}" ] && [ -f "${REPO_DIR}/main.py" ] && [ -d "${REPO_DIR}/wavecontroller" ]; then
        return 0
    fi

    echo -e "${BLUE}Downloading latest WaveController release from GitHub...${NC}"
    local temp_dir
    temp_dir="$(mktemp -d -t wavecontroller-install-XXXXXX)"

    # Clean up temporary directory upon script termination or completion
    trap 'rm -rf "${temp_dir}"' EXIT INT TERM

    if command -v git &>/dev/null; then
        git clone --depth 1 https://github.com/oparada1988/WaveController.git "${temp_dir}/WaveController" --quiet
        REPO_DIR="${temp_dir}/WaveController"
    else
        curl -fsSL https://github.com/oparada1988/WaveController/archive/refs/heads/main.tar.gz | tar -xz -C "${temp_dir}"
        REPO_DIR="${temp_dir}/WaveController-main"
    fi

    if [ ! -f "${REPO_DIR}/main.py" ] || [ ! -d "${REPO_DIR}/wavecontroller" ]; then
        echo -e "${RED}[ERROR] Failed to download and extract WaveController repository from GitHub.${NC}"
        exit 1
    fi
}

# Banner
print_banner() {
    echo -e "${CYAN}${BOLD}"
    echo "=================================================================="
    echo "       WaveController - Linux Audio Mixer & Hardware Manager      "
    echo "=================================================================="
    echo -e "${NC}"
}

# Help Menu
show_help() {
    print_banner
    echo -e "${BOLD}Usage:${NC} ./install.sh [OPTION]"
    echo ""
    echo -e "${BOLD}Options:${NC}"
    echo -e "  ${GREEN}--install, -i${NC}        Install WaveController, services, desktop launcher, icons, and udev rules (default)"
    echo -e "  ${BLUE}--upgrade, -u${NC}        Update WaveController to latest version while preserving settings"
    echo -e "  ${RED}--uninstall, -r${NC}      Remove WaveController, systemd service, desktop icons, and launcher wrapper"
    echo -e "  ${YELLOW}--autostart${NC}          Enable systemd user service for background launch on desktop login"
    echo -e "  ${YELLOW}--disable-autostart${NC}  Disable systemd background auto-start service"
    echo -e "  ${YELLOW}--user-only${NC}          Skip all sudo/root system file steps (install strictly into ~/.local & ~/.config)"
    echo -e "  ${YELLOW}--build-from-source${NC}  Prefer local Cargo compilation over prebuilt native sidecar downloads"
    echo -e "  ${CYAN}--help, -h${NC}             Show this help message and exit"
    echo ""
    echo -e "${BOLD}Installation Paths:${NC}"
    echo -e "  - Application:    ${INSTALL_DIR}"
    echo -e "  - CLI Launcher:   ${BIN_DIR}/wavecontroller"
    echo -e "  - Systemd Unit:   ${SYSTEMD_USER_DIR}/wavecontroller.service"
    echo -e "  - Boot Service:   /etc/systemd/system/wavecontroller-boot.service"
    echo -e "  - HW Pre-Init:    /usr/local/bin/wavecontroller-hw-init (symlinked at /usr/bin/wavecontroller-hw-init)"
    echo -e "  - WirePlumber:    ${WIREPLUMBER_CONF_DIR}/51-wavecontroller-wave-xlr.conf"
    echo -e "  - Route Guard:    ${WIREPLUMBER_CONF_DIR}/52-wavecontroller-routing.conf"
    echo -e "  - Sys WirePlumber:/etc/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf"
    echo -e "  - Desktop Entry:  ${DESKTOP_DIR}/com.oparada.WaveController.desktop"
    echo -e "  - Config State:   ${CONFIG_DIR}/config.json"
    echo ""
}

# Verify System & Python Dependencies
check_dependencies() {
    echo -e "${BLUE}[1/6] Checking system dependencies and Python environment...${NC}"
    local missing_bins=()
    local missing_py=()

    for bin_cmd in python3 pipewire wireplumber pw-link pw-loopback wpctl rsync udevadm; do
        if ! command -v "${bin_cmd}" &>/dev/null; then
            missing_bins+=("${bin_cmd}")
        fi
    done

    # Check Python version >= 3.10
    if command -v python3 &>/dev/null; then
        local py_ver_ok
        py_ver_ok=$(python3 -c "import sys; print(1 if sys.version_info >= (3, 10) else 0)" 2>/dev/null || echo 0)
        if [ "${py_ver_ok}" -ne 1 ]; then
            missing_bins+=("python3>=3.10")
        fi

        # Check Python GI, Gtk 4.0, Adw 1, PyGObject Cairo foreign bindings, and Pillow
        if ! python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); from gi.repository import Gtk, Adw, GLib, Gio" &>/dev/null; then
            missing_py+=("PyGObject / GTK4 / Libadwaita (gi, Gtk 4.0, Adw 1)")
        fi
        if ! python3 -c "import cairo, gi; gi.require_foreign('cairo')" &>/dev/null; then
            missing_py+=("PyGObject Cairo bindings (python3-gi-cairo / pycairo)")
        fi
        if ! python3 -c "import PIL" &>/dev/null; then
            missing_py+=("Pillow (PIL)")
        fi
    fi

    if [ ${#missing_bins[@]} -ne 0 ] || [ ${#missing_py[@]} -ne 0 ]; then
        echo -e "${RED}[ERROR] Missing required dependencies:${NC}"
        for b in "${missing_bins[@]}"; do
            echo -e "  - Binary: ${b}"
        done
        for p in "${missing_py[@]}"; do
            echo -e "  - Python: ${p}"
        done
        echo ""
        echo -e "${YELLOW}Please install the missing dependencies for your Linux distribution:${NC}"

        local distro=""
        if [ -f /etc/os-release ]; then
            distro=$(source /etc/os-release 2>/dev/null && echo "${ID} ${ID_LIKE}" || true)
        fi

        if [ -e /run/ostree-booted ] || command -v rpm-ostree &>/dev/null; then
            echo -e "${BOLD}Fedora Atomic / Bazzite / Silverblue / Kinoite (ostree):${NC}"
            echo "  rpm-ostree install python3-gobject gtk4 libadwaita python3-pillow pipewire wireplumber rsync"
            echo "  (Then reboot to apply the layered packages and re-run ./install.sh)"
        elif command -v transactional-update &>/dev/null; then
            echo -e "${BOLD}openSUSE Aeon / Kalpa / MicroOS:${NC}"
            echo "  sudo transactional-update pkg install python3-gobject gtk4 typelib-1_0-Adw-1 python3-Pillow pipewire wireplumber rsync"
            echo "  (Then reboot to apply the snapshot and re-run ./install.sh)"
        elif [ -e /etc/NIXOS ]; then
            echo -e "${BOLD}NixOS:${NC}"
            echo "  Add python3, pygobject3, gtk4, libadwaita, pillow, pipewire, wireplumber, and rsync to your Nix configuration or nix-shell."
        else
            case "${distro}" in
                *ubuntu*|*debian*|*pop*|*mint*)
                    echo -e "${BOLD}Ubuntu / Debian:${NC}"
                    echo "  sudo apt update && sudo apt install -y python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 python3-pil pipewire wireplumber pipewire-bin rsync"
                    ;;
                *fedora*|*rhel*|*centos*)
                    echo -e "${BOLD}Fedora / RHEL:${NC}"
                    echo "  sudo dnf install -y python3-gobject gtk4 libadwaita python3-pillow pipewire wireplumber rsync"
                    ;;
                *arch*|*manjaro*)
                    echo -e "${BOLD}Arch Linux:${NC}"
                    echo "  sudo pacman -S --needed python-gobject gtk4 libadwaita python-pillow pipewire wireplumber rsync"
                    ;;
                *suse*|*opensuse*)
                    echo -e "${BOLD}openSUSE:${NC}"
                    echo "  sudo zypper install -y python3-gobject gtk4 typelib-1_0-Adw-1 python3-Pillow pipewire wireplumber rsync"
                    ;;
                *)
                    echo -e "${BOLD}Required packages:${NC}"
                    echo "  Python 3 (>=3.10), PyGObject, GTK 4, Libadwaita 1, Pillow, PipeWire, WirePlumber, pipewire-tools (pw-link, pw-loopback), rsync"
                    ;;
            esac
        fi
        echo ""
        exit 1
    fi

    echo -e "${GREEN}[OK] All required system dependencies and Python libraries are available.${NC}"
}

# Install / Update Udev Rules, Boot Pre-Init Helper & System Boot Service
install_udev_rules() {
    ensure_repo_dir
    echo -e "${BLUE}[2/6] Checking hardware USB permissions, boot pre-init helper, and boot service...${NC}"

    if [ "${USER_ONLY}" = true ]; then
        echo -e "${YELLOW}[INFO] --user-only enabled; skipping root-owned udev rules, hw-init helper, and boot service.${NC}"
        return 0
    fi

    local udev_file="${REPO_DIR}/data/99-elgato-wave.rules"
    local udev_dest="/etc/udev/rules.d/99-elgato-wave.rules"
    local init_script="${REPO_DIR}/scripts/wavecontroller_hw_init.py"
    local init_dest="/usr/local/bin/wavecontroller-hw-init"
    local init_usr_link="/usr/bin/wavecontroller-hw-init"
    local boot_service_src="${REPO_DIR}/data/wavecontroller-boot.service"
    local boot_service_dest="/etc/systemd/system/wavecontroller-boot.service"

    local immutable=false
    if is_immutable_os; then
        immutable=true
        echo -e "${CYAN}[INFO] Immutable OS detected ($(immutable_os_label)) — installing helper under /usr/local/bin and rules under writable /etc (never modifying read-only /usr/bin).${NC}"
    fi

    local hw_init_installed=false
    if [ -f "${init_script}" ]; then
        if [ "${immutable}" = true ]; then
            if can_sudo_write_dir "/usr/local/bin"; then
                if [ -L "${init_dest}" ] || [ ! -f "${init_dest}" ] || ! cmp -s "${init_script}" "${init_dest}"; then
                    echo -e "${YELLOW}Installing WaveController hardware boot pre-init helper to ${init_dest} (sudo password required)...${NC}"
                    if [ -L "${init_dest}" ]; then
                        sudo rm -f "${init_dest}"
                    fi
                    sudo cp "${init_script}" "${init_dest}"
                    sudo chmod +x "${init_dest}"
                fi
                hw_init_installed=true
                echo -e "${GREEN}[OK] Hardware boot pre-init helper installed at ${init_dest} (immutable OS — skipped /usr/bin symlink).${NC}"
            else
                echo -e "${YELLOW}[WARN] /usr/local/bin is read-only on this immutable OS; skipping hardware boot pre-init helper.${NC}"
            fi
        else
            # Standard mutable OS: preserve exact existing install layout
            if [ -L "${init_dest}" ] || [ ! -f "${init_dest}" ] || ! cmp -s "${init_script}" "${init_dest}"; then
                echo -e "${YELLOW}Installing WaveController hardware boot pre-init helper (sudo password required)...${NC}"
                sudo mkdir -p "/usr/local/bin"
                if [ -L "${init_dest}" ]; then
                    sudo rm -f "${init_dest}"
                fi
                sudo cp "${init_script}" "${init_dest}"
                sudo chmod +x "${init_dest}"
            fi

            # Ensure /usr/bin/wavecontroller-hw-init resolves for udev rules & wavecontroller-boot.service
            if [ ! -e "${init_usr_link}" ] || { [ -L "${init_usr_link}" ] && [ "$(readlink "${init_usr_link}" 2>/dev/null || true)" != "${init_dest}" ]; }; then
                echo -e "${YELLOW}Linking ${init_usr_link} -> ${init_dest}...${NC}"
                sudo ln -sf "${init_dest}" "${init_usr_link}"
            fi
            hw_init_installed=true
        fi
    fi

    # Stage udev rules (rewriting /usr/bin/wavecontroller-hw-init -> /usr/local/bin/wavecontroller-hw-init on immutable OSes)
    local udev_staged=""
    local udev_tmp=""
    if [ -f "${udev_file}" ]; then
        udev_staged="${udev_file}"
    else
        udev_tmp="$(mktemp)"
        echo -e "${YELLOW}Downloading latest udev rules from GitHub...${NC}"
        curl -fsSL https://raw.githubusercontent.com/oparada1988/WaveController/main/data/99-elgato-wave.rules -o "${udev_tmp}"
        udev_staged="${udev_tmp}"
    fi

    if [ "${immutable}" = true ]; then
        local udev_imm_tmp
        udev_imm_tmp="$(mktemp)"
        sed "s|/usr/bin/wavecontroller-hw-init|${init_dest}|g" "${udev_staged}" > "${udev_imm_tmp}"
        if [ -n "${udev_tmp}" ]; then
            rm -f "${udev_tmp}"
        fi
        udev_tmp="${udev_imm_tmp}"
        udev_staged="${udev_imm_tmp}"
    fi

    if [ "${immutable}" = false ] || can_sudo_write_dir "/etc/udev/rules.d"; then
        if [ ! -f "${udev_dest}" ] || ! cmp -s "${udev_staged}" "${udev_dest}"; then
            echo -e "${YELLOW}Installing Elgato Wave hardware udev rules...${NC}"
            sudo mkdir -p "/etc/udev/rules.d"
            sudo cp "${udev_staged}" "${udev_dest}"
            sudo chmod 644 "${udev_dest}"
            sudo udevadm control --reload-rules || true
            sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=0fd9 || true
            echo -e "${GREEN}[OK] udev rules & boot pre-init helper installed and reloaded.${NC}"
        else
            echo -e "${GREEN}[OK] Hardware udev rules are up to date.${NC}"
        fi
    else
        echo -e "${YELLOW}[WARN] /etc/udev/rules.d is read-only on this immutable OS; skipping udev rules (user-space install will continue).${NC}"
    fi
    if [ -n "${udev_tmp}" ]; then
        rm -f "${udev_tmp}"
    fi

    # Install & enable system-level boot pre-init service (runs after alsa-restore.service, before display-manager)
    if command -v systemctl &>/dev/null; then
        if [ "${immutable}" = true ] && { [ "${hw_init_installed}" != true ] || ! can_sudo_write_dir "/etc/systemd/system"; }; then
            echo -e "${YELLOW}[WARN] Skipping wavecontroller-boot.service (requires writable /usr/local/bin and /etc/systemd/system).${NC}"
            return 0
        fi

        local boot_staged=""
        local boot_tmp=""
        if [ -f "${boot_service_src}" ]; then
            boot_staged="${boot_service_src}"
        else
            boot_tmp="$(mktemp)"
            echo -e "${YELLOW}Downloading wavecontroller-boot.service from GitHub...${NC}"
            curl -fsSL https://raw.githubusercontent.com/oparada1988/WaveController/main/data/wavecontroller-boot.service -o "${boot_tmp}"
            boot_staged="${boot_tmp}"
        fi

        if [ "${immutable}" = true ]; then
            local boot_imm_tmp
            boot_imm_tmp="$(mktemp)"
            sed "s|/usr/bin/wavecontroller-hw-init|${init_dest}|g" "${boot_staged}" > "${boot_imm_tmp}"
            if [ -n "${boot_tmp}" ]; then
                rm -f "${boot_tmp}"
            fi
            boot_tmp="${boot_imm_tmp}"
            boot_staged="${boot_imm_tmp}"
        fi

        local boot_unit_changed=false
        if [ -L "${boot_service_dest}" ] || [ ! -f "${boot_service_dest}" ] || ! cmp -s "${boot_staged}" "${boot_service_dest}"; then
            echo -e "${YELLOW}Installing wavecontroller-boot.service for early boot hardware restoration...${NC}"
            if [ -L "${boot_service_dest}" ]; then
                sudo rm -f "${boot_service_dest}"
            fi
            sudo cp "${boot_staged}" "${boot_service_dest}"
            sudo chmod 644 "${boot_service_dest}"
            boot_unit_changed=true
        fi
        if [ -n "${boot_tmp}" ]; then
            rm -f "${boot_tmp}"
        fi

        if [ "${boot_unit_changed}" = true ]; then
            sudo systemctl daemon-reload
            sudo systemctl enable wavecontroller-boot.service
            echo -e "${GREEN}[OK] wavecontroller-boot.service installed and enabled.${NC}"
        elif [ -f "${boot_service_dest}" ] && ! systemctl is-enabled wavecontroller-boot.service &>/dev/null; then
            echo -e "${YELLOW}Enabling wavecontroller-boot.service...${NC}"
            sudo systemctl enable wavecontroller-boot.service
            echo -e "${GREEN}[OK] wavecontroller-boot.service enabled.${NC}"
        else
            echo -e "${GREEN}[OK] wavecontroller-boot.service is up to date and enabled.${NC}"
        fi
    fi
}

# Install Core Files & Bundled DSP Plugins
install_core_files() {
    echo -e "${BLUE}[3/6] Installing application package to ${INSTALL_DIR}...${NC}"
    mkdir -p "${INSTALL_DIR}"
    mkdir -p "${BIN_DIR}"
    mkdir -p "${DESKTOP_DIR}"
    mkdir -p "${ICON_PNG_DIR}"
    mkdir -p "${ICON_SVG_DIR}"

    # Sync codebase
    if [ -d "${REPO_DIR}/wavecontroller" ]; then
        rsync -a --delete --exclude '__pycache__' --exclude '*.pyc' \
            "${REPO_DIR}/main.py" \
            "${REPO_DIR}/requirements.txt" \
            "${REPO_DIR}/wavecontroller" \
            "${REPO_DIR}/assets" \
            "${REPO_DIR}/data" \
            "${REPO_DIR}/scripts" \
            "${INSTALL_DIR}/"
        if [ -f "${REPO_DIR}/version" ]; then
            cp "${REPO_DIR}/version" "${INSTALL_DIR}/version"
        fi
        if [ -f "${REPO_DIR}/repo" ]; then
            cp "${REPO_DIR}/repo" "${INSTALL_DIR}/repo"
        else
            printf 'oparada1988/WaveController\n' > "${INSTALL_DIR}/repo"
        fi
        if [ -f "${REPO_DIR}/updater.sh" ]; then
            install -m 0755 "${REPO_DIR}/updater.sh" "${INSTALL_DIR}/updater.sh"
        fi

        # Install bundled core audio DSP plugins to ~/.ladspa
        mkdir -p "${HOME}/.ladspa"
        if [ -d "${REPO_DIR}/wavecontroller/assets/plugins" ]; then
            cp -n "${REPO_DIR}/wavecontroller/assets/plugins"/*.so "${HOME}/.ladspa/" 2>/dev/null || true
        fi

        # Provision native Rust sidecars (wavecontroller-pw-control & wavecontroller-dsp-host).
        # Strategy: Pre-Built-First (SHA256 + ldd -r verified) unless --build-from-source is passed,
        # falling back selectively to local Cargo compilation for any missing/incompatible binary.
        local need_prebuilt_pw=true
        local need_prebuilt_dsp=true
        local pw_bin_src="${REPO_DIR}/native/pw-control/target/release/wavecontroller-pw-control"
        local dsp_bin_src="${REPO_DIR}/native/dsp-host/target/release/wavecontroller-dsp-host"

        if [ "${BUILD_FROM_SOURCE}" != true ]; then
            # Use already-compiled local release binaries if present in the repo checkout
            if [ -x "${pw_bin_src}" ]; then
                mkdir -p "${INSTALL_DIR}/bin"
                install -m 0755 "${pw_bin_src}" "${INSTALL_DIR}/bin/wavecontroller-pw-control"
                need_prebuilt_pw=false
                echo -e "${GREEN}[OK] Local release wavecontroller-pw-control installed to ${INSTALL_DIR}/bin/wavecontroller-pw-control.${NC}"
            fi
            if [ -x "${dsp_bin_src}" ]; then
                mkdir -p "${INSTALL_DIR}/bin"
                install -m 0755 "${dsp_bin_src}" "${INSTALL_DIR}/bin/wavecontroller-dsp-host"
                need_prebuilt_dsp=false
                echo -e "${GREEN}[OK] Local release wavecontroller-dsp-host installed to ${INSTALL_DIR}/bin/wavecontroller-dsp-host.${NC}"
            fi

            # Pre-Built-First download (SHA256 + ldd -r verified) for x86_64 & aarch64
            local host_arch=""
            case "$(uname -m)" in
                x86_64|amd64) host_arch="x86_64" ;;
                aarch64|arm64) host_arch="aarch64" ;;
                *) host_arch="" ;;
            esac
            local host_libc="gnu"
            if [ -n "${host_arch}" ]; then
                local ldd_ver_out=""
                ldd_ver_out="$(LC_ALL=C ldd --version 2>&1 || true)"
                if printf '%s\n' "${ldd_ver_out}" | grep -qi "musl"; then
                    host_libc="musl"
                fi
            fi

            if { [ "${need_prebuilt_pw}" = true ] || [ "${need_prebuilt_dsp}" = true ]; } && [ -n "${host_arch}" ] && command -v curl &>/dev/null && command -v tar &>/dev/null; then
                echo -e "${BLUE}Checking prebuilt native sidecars (${host_arch}-${host_libc})...${NC}"
                local prebuilt_tmp=""
                prebuilt_tmp="$(mktemp -d)"
                local bundle_candidates=(
                    "https://raw.githubusercontent.com/oparada1988/WaveController/refs/heads/dist/wavecontroller-native-${host_arch}-${host_libc}.tar.gz"
                )
                if [ "${host_arch}-${host_libc}" = "x86_64-gnu" ]; then
                    bundle_candidates+=(
                        "https://github.com/oparada1988/WaveController/releases/latest/download/wavecontroller-native-linux-x86_64.tar.gz"
                    )
                fi
                for bundle_url in "${bundle_candidates[@]}"; do
                    local sha_url="${bundle_url}.sha256"
                    rm -f "${prebuilt_tmp}/native.tar.gz" "${prebuilt_tmp}/native.tar.gz.sha256"
                    rm -rf "${prebuilt_tmp}/ext"
                    if curl -fsSL --max-time 60 -H "Cache-Control: no-cache" -o "${prebuilt_tmp}/native.tar.gz" "${bundle_url}" 2>/dev/null \
                        && curl -fsSL --max-time 20 -H "Cache-Control: no-cache" -o "${prebuilt_tmp}/native.tar.gz.sha256" "${sha_url}" 2>/dev/null; then
                        local expected_sha=""
                        local actual_sha=""
                        expected_sha="$(awk '{print tolower($1)}' "${prebuilt_tmp}/native.tar.gz.sha256" 2>/dev/null || true)"
                        actual_sha="$(sha256sum "${prebuilt_tmp}/native.tar.gz" | awk '{print tolower($1)}' 2>/dev/null || true)"
                        if [ -n "${expected_sha}" ] && [ "${expected_sha}" = "${actual_sha}" ]; then
                            mkdir -p "${prebuilt_tmp}/ext"
                            if tar -xzf "${prebuilt_tmp}/native.tar.gz" -C "${prebuilt_tmp}/ext" 2>/dev/null; then
                                mkdir -p "${INSTALL_DIR}/bin"
                                if [ "${need_prebuilt_pw}" = true ] && [ -f "${prebuilt_tmp}/ext/wavecontroller-pw-control" ]; then
                                    chmod +x "${prebuilt_tmp}/ext/wavecontroller-pw-control"
                                    local ldd_pw=""
                                    if ldd_pw="$(LC_ALL=C ldd -r "${prebuilt_tmp}/ext/wavecontroller-pw-control" 2>&1)" \
                                        && ! printf '%s\n' "${ldd_pw}" | grep -Eqi "not found|undefined symbol|not a dynamic executable"; then
                                        install -m 0755 "${prebuilt_tmp}/ext/wavecontroller-pw-control" "${INSTALL_DIR}/bin/wavecontroller-pw-control"
                                        need_prebuilt_pw=false
                                        echo -e "${GREEN}[OK] Downloaded & verified prebuilt wavecontroller-pw-control.${NC}"
                                    else
                                        echo -e "${YELLOW}[WARN] Prebuilt wavecontroller-pw-control incompatible with host libraries; will fall back to source build if available.${NC}"
                                    fi
                                fi
                                if [ "${need_prebuilt_dsp}" = true ] && [ -f "${prebuilt_tmp}/ext/wavecontroller-dsp-host" ]; then
                                    chmod +x "${prebuilt_tmp}/ext/wavecontroller-dsp-host"
                                    local ldd_dsp=""
                                    if ldd_dsp="$(LC_ALL=C ldd -r "${prebuilt_tmp}/ext/wavecontroller-dsp-host" 2>&1)" \
                                        && ! printf '%s\n' "${ldd_dsp}" | grep -Eqi "not found|undefined symbol|not a dynamic executable"; then
                                        install -m 0755 "${prebuilt_tmp}/ext/wavecontroller-dsp-host" "${INSTALL_DIR}/bin/wavecontroller-dsp-host"
                                        need_prebuilt_dsp=false
                                        echo -e "${GREEN}[OK] Downloaded & verified prebuilt wavecontroller-dsp-host.${NC}"
                                    else
                                        echo -e "${YELLOW}[WARN] Prebuilt wavecontroller-dsp-host incompatible with host libraries; will fall back to source build if available.${NC}"
                                    fi
                                fi
                                if [ "${need_prebuilt_pw}" = false ] && [ "${need_prebuilt_dsp}" = false ]; then
                                    break
                                fi
                            fi
                        else
                            echo -e "${YELLOW}[WARN] Prebuilt native sidecar checksum mismatch; skipping download.${NC}"
                        fi
                    fi
                done
                rm -rf "${prebuilt_tmp}"
            fi
        fi

        # Selective Cargo source build fallback (or primary when --build-from-source is set)
        if [ "${need_prebuilt_pw}" = true ] && [ -f "${REPO_DIR}/native/pw-control/build.sh" ]; then
            if command -v cargo &>/dev/null && command -v pkg-config &>/dev/null && pkg-config --exists libpipewire-0.3 2>/dev/null; then
                echo -e "${BLUE}Building native libpipewire control plane daemon (wavecontroller-pw-control)...${NC}"
                if "${REPO_DIR}/native/pw-control/build.sh" release >/dev/null 2>&1 && [ -x "${pw_bin_src}" ]; then
                    mkdir -p "${INSTALL_DIR}/bin"
                    install -m 0755 "${pw_bin_src}" "${INSTALL_DIR}/bin/wavecontroller-pw-control"
                    need_prebuilt_pw=false
                    echo -e "${GREEN}[OK] Native libpipewire daemon built and installed.${NC}"
                else
                    echo -e "${YELLOW}[WARN] Native libpipewire daemon build failed.${NC}"
                fi
            fi
        fi

        if [ "${need_prebuilt_dsp}" = true ] && [ -f "${REPO_DIR}/native/dsp-host/build.sh" ]; then
            if command -v cargo &>/dev/null && command -v pkg-config &>/dev/null && pkg-config --exists libpipewire-0.3 2>/dev/null; then
                echo -e "${BLUE}Building native DSP insert host (wavecontroller-dsp-host: DeepFilterNet 3 + LV2/VST3/CLAP)...${NC}"
                if "${REPO_DIR}/native/dsp-host/build.sh" release >/dev/null 2>&1 && [ -x "${dsp_bin_src}" ]; then
                    mkdir -p "${INSTALL_DIR}/bin"
                    install -m 0755 "${dsp_bin_src}" "${INSTALL_DIR}/bin/wavecontroller-dsp-host"
                    need_prebuilt_dsp=false
                    echo -e "${GREEN}[OK] Native DSP insert host built and installed.${NC}"
                else
                    echo -e "${YELLOW}[WARN] Native DSP insert host build failed.${NC}"
                fi
            fi
        fi

        if [ "${need_prebuilt_pw}" = true ]; then
            echo -e "${YELLOW}[INFO] wavecontroller-pw-control unavailable; using standard pw-cli/pw-link/pw-mon control plane.${NC}"
        fi
        if [ "${need_prebuilt_dsp}" = true ]; then
            echo -e "${YELLOW}[INFO] wavecontroller-dsp-host unavailable; using legacy PipeWire filter-chain DSP fallback.${NC}"
        fi
    else
        echo -e "${RED}[ERROR] Repository source directory not found.${NC}"
        exit 1
    fi

    # Create CLI Wrapper in ~/.local/bin (prefers /usr/bin/python3 to avoid conda/pyenv gi shadowing, falls back to PATH python3 on NixOS/Guix)
    echo -e "${BLUE}Creating executable wrapper in ${BIN_DIR}/wavecontroller...${NC}"
    cat << 'EOF' > "${BIN_DIR}/wavecontroller"
#!/usr/bin/env bash
export PATH="${HOME}/.local/bin:${PATH}"
PY_BIN="/usr/bin/python3"
[ -x "${PY_BIN}" ] || PY_BIN="$(command -v python3)"
exec "${PY_BIN}" "${HOME}/.local/share/wavecontroller/main.py" "$@"
EOF
    chmod +x "${BIN_DIR}/wavecontroller"

    # Install Desktop Icons
    echo -e "${BLUE}Installing desktop application icons...${NC}"
    # Clean up legacy/broken scalable app icons
    rm -f "${HOME}/.local/share/icons/hicolor/scalable/apps/com.oparada.WaveController.svg"
    rm -f "${HOME}/.local/share/icons/hicolor/scalable/apps/WaveController.svg"

    src_png=""
    if [ -f "${INSTALL_DIR}/assets/icons/com.oparada.WaveController.png" ]; then
        src_png="${INSTALL_DIR}/assets/icons/com.oparada.WaveController.png"
    elif [ -f "${INSTALL_DIR}/assets/icons/WaveController.png" ]; then
        src_png="${INSTALL_DIR}/assets/icons/WaveController.png"
    fi

    if [ -n "${src_png}" ]; then
        for res in 48 64 128 256 512; do
            res_dir="${HOME}/.local/share/icons/hicolor/${res}x${res}/apps"
            mkdir -p "${res_dir}"
            python3 -c "from PIL import Image; img = Image.open('${src_png}').resize((${res}, ${res}), Image.Resampling.LANCZOS); img.save('${res_dir}/com.oparada.WaveController.png'); img.save('${res_dir}/WaveController.png')" 2>/dev/null || {
                cp "${src_png}" "${res_dir}/com.oparada.WaveController.png"
                cp "${src_png}" "${res_dir}/WaveController.png"
            }
        done
    fi

    mkdir -p "${HOME}/.local/share/icons/hicolor/scalable/apps"
    mkdir -p "${HOME}/.local/share/icons/hicolor/symbolic/apps"
    mkdir -p "${HOME}/.local/share/icons/hicolor/scalable/status"
    mkdir -p "${HOME}/.local/share/icons/hicolor/symbolic/status"
    mkdir -p "${HOME}/.local/share/icons/hicolor/scalable/panel"
    mkdir -p "${HOME}/.local/share/icons/hicolor/22x22/status"

    for sym_file in "${INSTALL_DIR}"/assets/icons/*-symbolic.svg; do
        if [ -f "${sym_file}" ]; then
            cp "${sym_file}" "${HOME}/.local/share/icons/hicolor/scalable/apps/"
            cp "${sym_file}" "${HOME}/.local/share/icons/hicolor/symbolic/apps/"
            cp "${sym_file}" "${HOME}/.local/share/icons/hicolor/scalable/status/"
            cp "${sym_file}" "${HOME}/.local/share/icons/hicolor/symbolic/status/"
        fi
    done
    for svg_file in "${INSTALL_DIR}"/assets/icons/*.svg; do
        if [ -f "${svg_file}" ]; then
            base_svg=$(basename "${svg_file}")
            if [ "${base_svg}" != "WaveController.svg" ] && [ "${base_svg}" != "com.oparada.WaveController.svg" ]; then
                cp "${svg_file}" "${HOME}/.local/share/icons/hicolor/scalable/apps/"
            fi
        fi
    done
    for tray_file in "${INSTALL_DIR}"/assets/icons/*tray*; do
        if [ -f "${tray_file}" ]; then
            cp "${tray_file}" "${HOME}/.local/share/icons/hicolor/scalable/status/" 2>/dev/null || true
            cp "${tray_file}" "${HOME}/.local/share/icons/hicolor/symbolic/status/" 2>/dev/null || true
            cp "${tray_file}" "${HOME}/.local/share/icons/hicolor/scalable/panel/" 2>/dev/null || true
            cp "${tray_file}" "${HOME}/.local/share/icons/hicolor/22x22/status/" 2>/dev/null || true
        fi
    done

    if command -v gtk-update-icon-cache &>/dev/null; then
        gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" 2>/dev/null || true
    fi
    if command -v kbuildsycoca6 &>/dev/null; then
        kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
    elif command -v kbuildsycoca5 &>/dev/null; then
        kbuildsycoca5 --noincremental >/dev/null 2>&1 || true
    fi

    # Create Desktop Launcher
    echo -e "${BLUE}Creating desktop menu launcher in ${DESKTOP_DIR}...${NC}"
    cat << EOF > "${DESKTOP_DIR}/com.oparada.WaveController.desktop"
[Desktop Entry]
Name=WaveController
GenericName=Audio Mixer
Comment=Elgato Wave Link & Advanced Multi-Track Virtual Mixer for Linux
Exec=${BIN_DIR}/wavecontroller
Icon=com.oparada.WaveController
Terminal=false
Type=Application
Categories=AudioVideo;Audio;Mixer;GTK;
StartupWMClass=com.oparada.WaveController
Keywords=audio;mixer;wave;elgato;pipewire;volume;
EOF
    chmod +x "${DESKTOP_DIR}/com.oparada.WaveController.desktop"

    # Refresh Desktop and Icon Databases
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "${DESKTOP_DIR}" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" >/dev/null 2>&1 || true
    fi
}

# Deploy WirePlumber Studio Audio Profile (anti-suspend, soft-mixer isolation, 48kHz clock pinning)
install_wireplumber_config() {
    echo -e "${BLUE}[4/6] Installing WirePlumber studio audio configuration (user + system-wide)...${NC}"
    mkdir -p "${WIREPLUMBER_CONF_DIR}"
    local wp_src=""
    if [ -f "${REPO_DIR}/data/51-wavecontroller-wave-xlr.conf" ]; then
        wp_src="${REPO_DIR}/data/51-wavecontroller-wave-xlr.conf"
    elif [ -f "${INSTALL_DIR}/data/51-wavecontroller-wave-xlr.conf" ]; then
        wp_src="${INSTALL_DIR}/data/51-wavecontroller-wave-xlr.conf"
    fi

    local user_wp_dest="${WIREPLUMBER_CONF_DIR}/51-wavecontroller-wave-xlr.conf"
    local sys_wp_dir="/etc/wireplumber/wireplumber.conf.d"
    local sys_wp_dest="${sys_wp_dir}/51-wavecontroller-wave-xlr.conf"
    local route_conf_src=""
    local route_lua_src=""
    if [ -f "${REPO_DIR}/data/52-wavecontroller-routing.conf" ]; then
        route_conf_src="${REPO_DIR}/data/52-wavecontroller-routing.conf"
    elif [ -f "${INSTALL_DIR}/data/52-wavecontroller-routing.conf" ]; then
        route_conf_src="${INSTALL_DIR}/data/52-wavecontroller-routing.conf"
    fi
    if [ -f "${REPO_DIR}/data/wireplumber/wavecontroller-route-guard.lua" ]; then
        route_lua_src="${REPO_DIR}/data/wireplumber/wavecontroller-route-guard.lua"
    elif [ -f "${INSTALL_DIR}/data/wireplumber/wavecontroller-route-guard.lua" ]; then
        route_lua_src="${INSTALL_DIR}/data/wireplumber/wavecontroller-route-guard.lua"
    fi
    local user_route_conf_dest="${WIREPLUMBER_CONF_DIR}/52-wavecontroller-routing.conf"
    local user_route_lua_dest="${WIREPLUMBER_SCRIPTS_DIR}/wavecontroller-route-guard.lua"
    local wp_changed=false

    if [ -n "${route_conf_src}" ] && [ -n "${route_lua_src}" ]; then
        mkdir -p "${WIREPLUMBER_SCRIPTS_DIR}"
        if [ ! -f "${user_route_lua_dest}" ] || ! cmp -s "${route_lua_src}" "${user_route_lua_dest}"; then
            cp "${route_lua_src}" "${user_route_lua_dest}"
            wp_changed=true
        fi
        if [ ! -f "${user_route_conf_dest}" ] || ! cmp -s "${route_conf_src}" "${user_route_conf_dest}"; then
            cp "${route_conf_src}" "${user_route_conf_dest}"
            wp_changed=true
        fi
        echo -e "${GREEN}[OK] WirePlumber proactive route guard installed.${NC}"
    fi

    if [ -n "${wp_src}" ]; then
        if [ ! -f "${user_wp_dest}" ] || ! cmp -s "${wp_src}" "${user_wp_dest}"; then
            cp "${wp_src}" "${user_wp_dest}"
            wp_changed=true
        fi
        # Install system-wide so GDM greeter and all sessions apply soft-mixer isolation on boot
        if [ "${USER_ONLY}" != true ]; then
            if ! is_immutable_os || can_sudo_write_dir "${sys_wp_dir}"; then
                if [ ! -f "${sys_wp_dest}" ] || ! cmp -s "${wp_src}" "${sys_wp_dest}"; then
                    echo -e "${YELLOW}Installing system-wide WirePlumber profile to ${sys_wp_dest} (for GDM & all sessions)...${NC}"
                    sudo mkdir -p "${sys_wp_dir}"
                    sudo cp "${wp_src}" "${sys_wp_dest}"
                    sudo chmod 644 "${sys_wp_dest}"
                    wp_changed=true
                fi
            else
                echo -e "${YELLOW}[WARN] ${sys_wp_dir} is read-only; relying on user WirePlumber profile in ${user_wp_dest}.${NC}"
            fi
        fi
        echo -e "${GREEN}[OK] WirePlumber studio & soft-mixer isolation profile installed.${NC}"

        # Reload WirePlumber before scrubbing ALSA state so soft-mixer isolation is active immediately
        local wc_was_active=false
        if [ "${wp_changed}" = true ] && command -v systemctl &>/dev/null; then
            if systemctl --user is-active wireplumber.service &>/dev/null; then
                if systemctl --user is-active wavecontroller.service &>/dev/null; then
                    wc_was_active=true
                fi
                echo -e "${YELLOW}Reloading WirePlumber to activate Wave soft-mixer isolation...${NC}"
                systemctl --user restart wireplumber.service || true
                sleep 1.5
            fi
        fi

        # Sync live ALSA UAC2 mixer controls & scrub /var/lib/alsa/asound.state to saved gain/HP
        if [ "${USER_ONLY}" != true ]; then
            local hw_init_bin=""
            if is_immutable_os && [ -x "/usr/local/bin/wavecontroller-hw-init" ]; then
                hw_init_bin="/usr/local/bin/wavecontroller-hw-init"
            elif [ -x "/usr/bin/wavecontroller-hw-init" ]; then
                hw_init_bin="/usr/bin/wavecontroller-hw-init"
            elif [ -x "/usr/local/bin/wavecontroller-hw-init" ]; then
                hw_init_bin="/usr/local/bin/wavecontroller-hw-init"
            fi
            if [ -n "${hw_init_bin}" ]; then
                echo -e "${YELLOW}Syncing ALSA mixer state & persisting safe boot levels...${NC}"
                sudo "${hw_init_bin}" --sync-alsa-only --persist-alsa-state || true
            fi
        fi

        # Restart WaveController daemon after WirePlumber & ALSA sync so exact USB DSP config is applied last
        if [ "${wc_was_active}" = true ]; then
            systemctl --user restart wavecontroller.service || true
        fi
    fi
}

# Install Systemd User Service Unit
install_systemd_service() {
    echo -e "${BLUE}[5/6] Installing background daemon systemd service unit...${NC}"
    # Remove leftover pre-systemd XDG autostart entry
    rm -f "${AUTOSTART_DIR}/com.oparada.WaveController.desktop"

    mkdir -p "${SYSTEMD_USER_DIR}"
    cat << EOF > "${SYSTEMD_USER_DIR}/wavecontroller.service"
[Unit]
Description=WaveController Audio Routing Daemon
Documentation=https://github.com/oparada1988/WaveController
After=graphical-session.target pipewire.service wireplumber.service
Wants=pipewire.service wireplumber.service
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=${BIN_DIR}/wavecontroller --daemon
Restart=on-failure
RestartSec=3
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=graphical-session.target
EOF
    systemctl --user daemon-reload 2>/dev/null || true
    echo -e "${GREEN}[OK] Systemd user service unit installed to ${SYSTEMD_USER_DIR}/wavecontroller.service.${NC}"
}

# Finalize Installation
finalize_install() {
    echo -e "${BLUE}[6/6] Finalizing installation...${NC}"
    echo ""
    echo -e "${GREEN}${BOLD}[OK] WaveController installed successfully!${NC}"
    echo -e "Launch it from your application menu or run: ${CYAN}wavecontroller${NC}"
    echo -e "To enable background startup on login, run: ${CYAN}./install.sh --autostart${NC}"
    echo ""
}

# Upgrade Installation
upgrade_app() {
    print_banner
    echo -e "${BLUE}Upgrading WaveController to latest version...${NC}"
    check_dependencies
    ensure_repo_dir

    # If inside git repo, pull latest and install pre-commit regression guard
    if [ -d "${REPO_DIR}/.git" ]; then
        echo -e "${CYAN}Pulling latest changes from git repository...${NC}"
        cd "${REPO_DIR}"
        git pull origin main
        if [ -f "${REPO_DIR}/scripts/pre-commit-hook.sh" ]; then
            mkdir -p "${REPO_DIR}/.git/hooks"
            cp "${REPO_DIR}/scripts/pre-commit-hook.sh" "${REPO_DIR}/.git/hooks/pre-commit"
            chmod +x "${REPO_DIR}/.git/hooks/pre-commit"
        fi
    fi

    install_udev_rules
    install_core_files
    install_wireplumber_config
    install_systemd_service
    echo -e "${GREEN}${BOLD}[OK] Upgrade complete! Saved configurations were preserved.${NC}"
}

# Autostart Management (user-space systemd unit, no sudo required)
enable_autostart() {
    install_systemd_service
    systemctl --user daemon-reload
    systemctl --user enable --now wavecontroller.service
    echo -e "${GREEN}[OK] WaveController background auto-start enabled via systemd user service.${NC}"
}

disable_autostart() {
    rm -f "${AUTOSTART_DIR}/com.oparada.WaveController.desktop"
    systemctl --user stop wavecontroller.service 2>/dev/null || true
    systemctl --user disable wavecontroller.service 2>/dev/null || true
    rm -f "${SYSTEMD_USER_DIR}/wavecontroller.service" 2>/dev/null || true
    systemctl --user daemon-reload 2>/dev/null || true
    echo -e "${YELLOW}[OK] WaveController background auto-start disabled.${NC}"
}

# Uninstallation
uninstall_app() {
    print_banner
    echo -e "${YELLOW}Uninstalling WaveController...${NC}"

    # 1. Terminate running processes
    pkill -f "python3.*wavecontroller/main.py" || true
    pkill -f "wavecontroller-pw-control" || true
    pkill -f "wavecontroller-dsp-host" || true
    pkill -f "pw-loopback.*WaveController" || true
    disable_autostart >/dev/null 2>&1 || true

    # 2. Remove files
    rm -rf "${INSTALL_DIR}"
    rm -f "${BIN_DIR}/wavecontroller"
    if [ -f "/etc/systemd/system/wavecontroller-boot.service" ]; then
        sudo systemctl disable wavecontroller-boot.service 2>/dev/null || true
        sudo rm -f "/etc/systemd/system/wavecontroller-boot.service" 2>/dev/null || true
        sudo systemctl daemon-reload 2>/dev/null || true
    fi
    if [ -L "/usr/bin/wavecontroller-hw-init" ] && ! is_immutable_os; then
        sudo rm -f "/usr/bin/wavecontroller-hw-init" 2>/dev/null || true
    fi
    if [ -e "/usr/local/bin/wavecontroller-hw-init" ] || [ -L "/usr/local/bin/wavecontroller-hw-init" ]; then
        sudo rm -f "/usr/local/bin/wavecontroller-hw-init" 2>/dev/null || true
    fi
    if [ -f "/etc/udev/rules.d/99-elgato-wave.rules" ]; then
        sudo rm -f "/etc/udev/rules.d/99-elgato-wave.rules" 2>/dev/null || true
        sudo udevadm control --reload-rules 2>/dev/null || true
    fi
    rm -f "${WIREPLUMBER_CONF_DIR}/51-wavecontroller-wave-xlr.conf"
    rm -f "${WIREPLUMBER_CONF_DIR}/52-wavecontroller-routing.conf"
    rm -f "${WIREPLUMBER_SCRIPTS_DIR}/wavecontroller-route-guard.lua"
    if [ -f "/etc/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf" ]; then
        sudo rm -f "/etc/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf" 2>/dev/null || true
    fi
    rm -f "${DESKTOP_DIR}/com.oparada.WaveController.desktop"
    rm -f "${AUTOSTART_DIR}/com.oparada.WaveController.desktop"
    rm -f "${ICON_PNG_DIR}/com.oparada.WaveController.png"
    rm -f "${ICON_SVG_DIR}/com.oparada.WaveController.svg"

    # Refresh caches
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "${DESKTOP_DIR}" >/dev/null 2>&1 || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "${HOME}/.local/share/icons/hicolor" >/dev/null 2>&1 || true
    fi

    echo -e "${GREEN}[OK] Application, systemd service, desktop entry, and icons removed.${NC}"

    # Prompt for configuration removal
    if [ -d "${CONFIG_DIR}" ]; then
        read -p "Do you also want to remove your saved settings (~/.config/WaveController)? [y/N]: " confirm
        if [[ "$confirm" =~ ^[Yy]$ ]]; then
            rm -rf "${CONFIG_DIR}"
            echo -e "${GREEN}[OK] User configuration purged.${NC}"
        else
            echo -e "${CYAN}Configuration files preserved at ${CONFIG_DIR}.${NC}"
        fi
    fi
    echo ""
    echo -e "${GREEN}${BOLD}[OK] Uninstallation complete.${NC}"
}

# Main Execution Routing (supports combining --user-only / --build-from-source with actions)
ACTION="install"
while [ $# -gt 0 ]; do
    case "$1" in
        --install|-i)
            ACTION="install"
            shift
            ;;
        --upgrade|-u)
            ACTION="upgrade"
            shift
            ;;
        --uninstall|-r)
            ACTION="uninstall"
            shift
            ;;
        --autostart)
            ACTION="autostart"
            shift
            ;;
        --disable-autostart)
            ACTION="disable-autostart"
            shift
            ;;
        --user-only|--skip-system)
            USER_ONLY=true
            shift
            ;;
        --build-from-source)
            BUILD_FROM_SOURCE=true
            shift
            ;;
        --help|-h)
            show_help
            exit 0
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            show_help
            exit 1
            ;;
    esac
done

case "${ACTION}" in
    install)
        print_banner
        check_dependencies
        ensure_repo_dir
        install_udev_rules
        install_core_files
        install_wireplumber_config
        install_systemd_service
        finalize_install
        ;;
    upgrade)
        upgrade_app
        ;;
    uninstall)
        uninstall_app
        ;;
    autostart)
        enable_autostart
        ;;
    disable-autostart)
        disable_autostart
        ;;
esac
