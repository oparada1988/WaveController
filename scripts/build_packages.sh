#!/usr/bin/env bash
# ==============================================================================
# WaveController Package Builder (.deb and .rpm)
# ==============================================================================
set -eo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DIST_DIR="${REPO_DIR}/dist"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Extract version from wavecontroller/__init__.py
VERSION=$(python3 -c "import re; f=open('${REPO_DIR}/wavecontroller/__init__.py').read(); print(re.search(r'__version__\s*=\s*[\"\']([^\"\']+)[\"\']', f).group(1))" 2>/dev/null || echo "0.0.4.1")

echo -e "${CYAN}${BOLD}"
echo "=================================================================="
echo "          WaveController System Package Builder                   "
echo "          Version: ${VERSION}                                     "
echo "=================================================================="
echo -e "${NC}"

BUILD_DEB=false
BUILD_RPM=false

if [ "$#" -eq 0 ]; then
    BUILD_DEB=true
    if command -v rpmbuild &>/dev/null; then
        BUILD_RPM=true
    fi
else
    for arg in "$@"; do
        case "$arg" in
            --deb) BUILD_DEB=true ;;
            --rpm) BUILD_RPM=true ;;
            --all) BUILD_DEB=true; BUILD_RPM=true ;;
            *)
                echo -e "${RED}Unknown argument: $arg${NC}"
                echo "Usage: ./scripts/build_packages.sh [--deb] [--rpm] [--all]"
                exit 1
                ;;
        esac
    done
fi

mkdir -p "${DIST_DIR}"

# ------------------------------------------------------------------------------
# Build Debian (.deb) Package
# ------------------------------------------------------------------------------
if [ "${BUILD_DEB}" = true ]; then
    echo -e "${BLUE}>>> Building Debian package (.deb)...${NC}"
    if ! command -v dpkg-deb &>/dev/null; then
        echo -e "${RED}[ERROR] dpkg-deb not found. Please install dpkg (sudo apt install dpkg).${NC}"
        exit 1
    fi

    # Resolve optional prebuilt native Rust sidecars (staged by CI or local release build)
    PW_CTRL_BIN=""
    DSP_HOST_BIN=""
    for cand in \
        "${REPO_DIR}/packaging/prebuilt/wavecontroller-pw-control" \
        "${REPO_DIR}/native/pw-control/target/release/wavecontroller-pw-control"; do
        if [ -x "${cand}" ]; then
            PW_CTRL_BIN="${cand}"
            break
        fi
    done
    for cand in \
        "${REPO_DIR}/packaging/prebuilt/wavecontroller-dsp-host" \
        "${REPO_DIR}/native/dsp-host/target/release/wavecontroller-dsp-host"; do
        if [ -x "${cand}" ]; then
            DSP_HOST_BIN="${cand}"
            break
        fi
    done

    DEB_ARCH="all"
    if [ -n "${PW_CTRL_BIN}" ] || [ -n "${DSP_HOST_BIN}" ]; then
        DEB_ARCH="$(dpkg --print-architecture 2>/dev/null || echo amd64)"
    fi

    PKG_NAME="wavecontroller_${VERSION}_${DEB_ARCH}"
    STAGE_DIR="${REPO_DIR}/build/deb/${PKG_NAME}"
    rm -rf "${STAGE_DIR}"
    mkdir -p "${STAGE_DIR}"

    # Standard FHS tree
    mkdir -p "${STAGE_DIR}/DEBIAN"
    mkdir -p "${STAGE_DIR}/usr/bin"
    mkdir -p "${STAGE_DIR}/usr/lib/wavecontroller"
    mkdir -p "${STAGE_DIR}/usr/share/wavecontroller"
    mkdir -p "${STAGE_DIR}/usr/share/applications"
    mkdir -p "${STAGE_DIR}/usr/share/icons/hicolor/512x512/apps"
    mkdir -p "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps"
    mkdir -p "${STAGE_DIR}/usr/share/icons/hicolor/symbolic/apps"
    mkdir -p "${STAGE_DIR}/usr/lib/udev/rules.d"
    mkdir -p "${STAGE_DIR}/usr/lib/systemd/system"
    mkdir -p "${STAGE_DIR}/usr/lib/systemd/user"
    mkdir -p "${STAGE_DIR}/usr/share/wireplumber/wireplumber.conf.d"
    mkdir -p "${STAGE_DIR}/usr/share/wireplumber/scripts/linking"
    mkdir -p "${STAGE_DIR}/usr/lib/ladspa"

    # Control files
    sed -e "s/^Version: .*/Version: ${VERSION}/" \
        -e "s/^Architecture: .*/Architecture: ${DEB_ARCH}/" \
        "${REPO_DIR}/packaging/debian/control" > "${STAGE_DIR}/DEBIAN/control"
    cp "${REPO_DIR}/packaging/debian/postinst" "${STAGE_DIR}/DEBIAN/postinst"
    cp "${REPO_DIR}/packaging/debian/postrm" "${STAGE_DIR}/DEBIAN/postrm"
    chmod 0755 "${STAGE_DIR}/DEBIAN/postinst" "${STAGE_DIR}/DEBIAN/postrm"

    # Application Files
    rsync -a --exclude '__pycache__' --exclude '*.pyc' \
        "${REPO_DIR}/main.py" \
        "${REPO_DIR}/requirements.txt" \
        "${REPO_DIR}/wavecontroller" \
        "${REPO_DIR}/assets" \
        "${REPO_DIR}/data" \
        "${STAGE_DIR}/usr/share/wavecontroller/"
    if [ -f "${REPO_DIR}/version" ]; then
        install -m 0644 "${REPO_DIR}/version" "${STAGE_DIR}/usr/share/wavecontroller/version"
    fi

    # Native Rust sidecars (wavecontroller-pw-control & wavecontroller-dsp-host)
    if [ -n "${PW_CTRL_BIN}" ]; then
        install -m 0755 "${PW_CTRL_BIN}" "${STAGE_DIR}/usr/lib/wavecontroller/wavecontroller-pw-control"
        echo -e "${GREEN}[OK] Bundled native sidecar: wavecontroller-pw-control${NC}"
    fi
    if [ -n "${DSP_HOST_BIN}" ]; then
        install -m 0755 "${DSP_HOST_BIN}" "${STAGE_DIR}/usr/lib/wavecontroller/wavecontroller-dsp-host"
        echo -e "${GREEN}[OK] Bundled native sidecar: wavecontroller-dsp-host${NC}"
    fi

    # Executable Launcher Wrapper
    cat << 'EOF' > "${STAGE_DIR}/usr/bin/wavecontroller"
#!/bin/sh
exec /usr/bin/python3 /usr/share/wavecontroller/main.py "$@"
EOF
    chmod 0755 "${STAGE_DIR}/usr/bin/wavecontroller"

    # Hardware Init Helper
    install -m 0755 "${REPO_DIR}/scripts/wavecontroller_hw_init.py" "${STAGE_DIR}/usr/bin/wavecontroller-hw-init"

    # Desktop Launcher
    install -m 0644 "${REPO_DIR}/packaging/common/com.oparada.WaveController.desktop" "${STAGE_DIR}/usr/share/applications/"

    # Icons
    if [ -f "${REPO_DIR}/assets/icons/com.oparada.WaveController.png" ]; then
        install -m 0644 "${REPO_DIR}/assets/icons/com.oparada.WaveController.png" "${STAGE_DIR}/usr/share/icons/hicolor/512x512/apps/com.oparada.WaveController.png"
    fi
    for f in "${REPO_DIR}"/assets/icons/*-symbolic.svg; do
        [ -f "$f" ] && install -m 0644 "$f" "${STAGE_DIR}/usr/share/icons/hicolor/symbolic/apps/"
    done
    for f in "${REPO_DIR}"/assets/icons/*.svg; do
        [ -f "$f" ] && install -m 0644 "$f" "${STAGE_DIR}/usr/share/icons/hicolor/scalable/apps/"
    done

    # Udev Rules
    install -m 0644 "${REPO_DIR}/packaging/common/99-elgato-wave.rules" "${STAGE_DIR}/usr/lib/udev/rules.d/99-elgato-wave.rules"

    # Systemd System Boot Pre-Init Unit & User Unit
    install -m 0644 "${REPO_DIR}/packaging/common/wavecontroller-boot.service" "${STAGE_DIR}/usr/lib/systemd/system/wavecontroller-boot.service"
    install -m 0644 "${REPO_DIR}/packaging/common/wavecontroller.service" "${STAGE_DIR}/usr/lib/systemd/user/wavecontroller.service"

    # WirePlumber Configuration & Proactive Route Guard
    install -m 0644 "${REPO_DIR}/data/51-wavecontroller-wave-xlr.conf" "${STAGE_DIR}/usr/share/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf"
    install -m 0644 "${REPO_DIR}/data/52-wavecontroller-routing.conf" "${STAGE_DIR}/usr/share/wireplumber/wireplumber.conf.d/52-wavecontroller-routing.conf"
    install -m 0644 "${REPO_DIR}/data/wireplumber/wavecontroller-route-guard.lua" "${STAGE_DIR}/usr/share/wireplumber/scripts/linking/wavecontroller-route-guard.lua"

    # LADSPA Plugins
    if [ -d "${REPO_DIR}/wavecontroller/assets/plugins" ]; then
        install -m 0755 "${REPO_DIR}/wavecontroller/assets/plugins"/*.so "${STAGE_DIR}/usr/lib/ladspa/" 2>/dev/null || true
    fi

    # Build package with dpkg-deb
    dpkg-deb --build --root-owner-group "${STAGE_DIR}" "${DIST_DIR}/${PKG_NAME}.deb"
    echo -e "${GREEN}[OK] Debian package created: ${DIST_DIR}/${PKG_NAME}.deb${NC}"
fi

# ------------------------------------------------------------------------------
# Build Red Hat / Fedora (.rpm) Package
# ------------------------------------------------------------------------------
if [ "${BUILD_RPM}" = true ]; then
    echo -e "${BLUE}>>> Building RPM package (.rpm)...${NC}"
    if ! command -v rpmbuild &>/dev/null; then
        echo -e "${RED}[ERROR] rpmbuild not found. Install rpm-build (Fedora: sudo dnf install rpm-build, Ubuntu: sudo apt install rpm).${NC}"
        exit 1
    fi

    RPM_TOPDIR="${REPO_DIR}/build/rpm"
    rm -rf "${RPM_TOPDIR}"
    mkdir -p "${RPM_TOPDIR}"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}

    # Stage source tree (excluding giant Cargo target/ dirs while bundling prebuilt native binaries)
    RPM_SRC_STAGE="${RPM_TOPDIR}/STAGE/wavecontroller-${VERSION}"
    rm -rf "${RPM_SRC_STAGE}"
    mkdir -p "${RPM_SRC_STAGE}"
    rsync -a \
        --exclude '.git' \
        --exclude 'build' \
        --exclude 'dist' \
        --exclude '__pycache__' \
        --exclude 'native/pw-control/target' \
        --exclude 'native/dsp-host/target' \
        "${REPO_DIR}/" "${RPM_SRC_STAGE}/"

    mkdir -p "${RPM_SRC_STAGE}/packaging/prebuilt"
    for spec_pair in \
        "wavecontroller-pw-control:${REPO_DIR}/native/pw-control/target/release/wavecontroller-pw-control" \
        "wavecontroller-dsp-host:${REPO_DIR}/native/dsp-host/target/release/wavecontroller-dsp-host"; do
        bname="${spec_pair%%:*}"
        bpath="${spec_pair#*:}"
        if [ ! -x "${RPM_SRC_STAGE}/packaging/prebuilt/${bname}" ] && [ -x "${bpath}" ]; then
            install -m 0755 "${bpath}" "${RPM_SRC_STAGE}/packaging/prebuilt/${bname}"
        fi
    done

    # Prepare tarball
    SOURCE_TAR="${RPM_TOPDIR}/SOURCES/wavecontroller-${VERSION}.tar.gz"
    tar -czf "${SOURCE_TAR}" -C "${RPM_TOPDIR}/STAGE" "wavecontroller-${VERSION}"

    # Prepare spec file
    SPEC_FILE="${RPM_TOPDIR}/SPECS/wavecontroller.spec"
    sed "s/^Version: .*/Version: ${VERSION}/" "${REPO_DIR}/packaging/rpm/wavecontroller.spec" > "${SPEC_FILE}"

    # Build RPM
    rpmbuild --define "_topdir ${RPM_TOPDIR}" -bb "${SPEC_FILE}"
    find "${RPM_TOPDIR}/RPMS" -name "*.rpm" -exec cp {} "${DIST_DIR}/" \;
    echo -e "${GREEN}[OK] RPM package created in ${DIST_DIR}/${NC}"
fi

# ------------------------------------------------------------------------------
# Checksums
# ------------------------------------------------------------------------------
cd "${DIST_DIR}"
sha256sum wavecontroller*.* > SHA256SUMS.txt 2>/dev/null || true

echo ""
echo -e "${GREEN}${BOLD}Packaging complete! Artifacts in ${DIST_DIR}:${NC}"
ls -lh "${DIST_DIR}"
