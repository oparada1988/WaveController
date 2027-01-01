Name:           wavecontroller
Version:        0.1.1.6
Release:        1%{?dist}
Summary:        Elgato Wave Link & Advanced Multi-Track Virtual Mixer for Linux
License:        GPL-3.0-or-later
URL:            https://github.com/oparada1988/WaveController
Source0:        wavecontroller-%{version}.tar.gz
BuildArch:      x86_64

# Define systemd unit directories if not provided by macros
%{!?_unitdir: %global _unitdir %{_prefix}/lib/systemd/system}
%{!?_userunitdir: %global _userunitdir %{_prefix}/lib/systemd/user}

# Disable debuginfo package generation
%define debug_package %{nil}
%define _enable_debug_packages 0
%define __strip /bin/true

Requires:       python3 >= 3.10
Requires:       python3-gobject
Requires:       gtk4
Requires:       libadwaita
Requires:       python3-pillow
Requires:       libusb1
Requires:       pipewire
Requires:       pipewire-utils
Requires:       wireplumber
Requires:       systemd-udev

%description
WaveController provides hardware DSP control for Elgato Wave devices (Wave XLR,
Wave:3, Wave:1) and a full virtual multi-track audio routing mixer using
PipeWire and WirePlumber. Features include submixing, zero-latency monitoring,
rotary dial synchronization, and studio audio profiles.

%prep
%setup -q

%install
rm -rf %{buildroot}
mkdir -p %{buildroot}%{_bindir}
mkdir -p %{buildroot}%{_prefix}/lib/wavecontroller
mkdir -p %{buildroot}%{_datadir}/wavecontroller
mkdir -p %{buildroot}%{_datadir}/applications
mkdir -p %{buildroot}%{_datadir}/icons/hicolor/512x512/apps
mkdir -p %{buildroot}%{_datadir}/icons/hicolor/scalable/apps
mkdir -p %{buildroot}%{_datadir}/icons/hicolor/symbolic/apps
mkdir -p %{buildroot}%{_prefix}/lib/udev/rules.d
mkdir -p %{buildroot}%{_unitdir}
mkdir -p %{buildroot}%{_userunitdir}
mkdir -p %{buildroot}%{_datadir}/wireplumber/wireplumber.conf.d
mkdir -p %{buildroot}%{_datadir}/wireplumber/scripts/linking
mkdir -p %{buildroot}%{_prefix}/lib/ladspa

# Launcher wrapper
cat << 'EOF' > %{buildroot}%{_bindir}/wavecontroller
#!/bin/sh
exec /usr/bin/python3 /usr/share/wavecontroller/main.py "$@"
EOF
chmod 0755 %{buildroot}%{_bindir}/wavecontroller

# Hardware pre-init script
install -m 0755 scripts/wavecontroller_hw_init.py %{buildroot}%{_bindir}/wavecontroller-hw-init

# Core application files
cp -r main.py requirements.txt wavecontroller assets data %{buildroot}%{_datadir}/wavecontroller/
if [ -f version ]; then
    install -m 0644 version %{buildroot}%{_datadir}/wavecontroller/version
fi

# Optional prebuilt native Rust sidecars
: > native_bins.list
for native_bin in wavecontroller-pw-control wavecontroller-dsp-host; do
    if [ -x "packaging/prebuilt/${native_bin}" ]; then
        install -m 0755 "packaging/prebuilt/${native_bin}" "%{buildroot}%{_prefix}/lib/wavecontroller/${native_bin}"
        echo "%{_prefix}/lib/wavecontroller/${native_bin}" >> native_bins.list
    fi
done

# Bundled LADSPA plugins
if [ -d wavecontroller/assets/plugins ]; then
    install -m 0755 wavecontroller/assets/plugins/*.so %{buildroot}%{_prefix}/lib/ladspa/ 2>/dev/null || true
fi

# Desktop entry
install -m 0644 packaging/common/com.oparada.WaveController.desktop %{buildroot}%{_datadir}/applications/

# Desktop icons
if [ -f assets/icons/com.oparada.WaveController.png ]; then
    install -m 0644 assets/icons/com.oparada.WaveController.png %{buildroot}%{_datadir}/icons/hicolor/512x512/apps/com.oparada.WaveController.png
fi
for f in assets/icons/*-symbolic.svg; do
    [ -f "$f" ] && install -m 0644 "$f" %{buildroot}%{_datadir}/icons/hicolor/symbolic/apps/
done
for f in assets/icons/*.svg; do
    [ -f "$f" ] && install -m 0644 "$f" %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/
done

# Systemd system boot pre-init unit & user service unit
install -m 0644 packaging/common/wavecontroller-boot.service %{buildroot}%{_unitdir}/wavecontroller-boot.service
install -m 0644 packaging/common/wavecontroller.service %{buildroot}%{_userunitdir}/wavecontroller.service

# WirePlumber studio profile & proactive route guard
install -m 0644 data/51-wavecontroller-wave-xlr.conf %{buildroot}%{_datadir}/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf
install -m 0644 data/52-wavecontroller-routing.conf %{buildroot}%{_datadir}/wireplumber/wireplumber.conf.d/52-wavecontroller-routing.conf
install -m 0644 data/wireplumber/wavecontroller-route-guard.lua %{buildroot}%{_datadir}/wireplumber/scripts/linking/wavecontroller-route-guard.lua

# Udev rules
install -m 0644 packaging/common/99-elgato-wave.rules %{buildroot}%{_prefix}/lib/udev/rules.d/99-elgato-wave.rules

%post
if [ ! -e /usr/local/bin/wavecontroller-hw-init ] && [ -d /usr/local/bin ]; then
    ln -sf /usr/bin/wavecontroller-hw-init /usr/local/bin/wavecontroller-hw-init || true
fi
udevadm control --reload-rules 2>/dev/null || true
udevadm trigger --subsystem-match=usb 2>/dev/null || true
systemctl daemon-reload 2>/dev/null || true
systemctl enable wavecontroller-boot.service 2>/dev/null || true
touch --no-create %{_datadir}/icons/hicolor &>/dev/null || :
gtk-update-icon-cache %{_datadir}/icons/hicolor &>/dev/null || :
update-desktop-database &>/dev/null || :

%postun
if [ $1 -eq 0 ]; then
    if [ -L /usr/local/bin/wavecontroller-hw-init ]; then
        rm -f /usr/local/bin/wavecontroller-hw-init || true
    fi
    systemctl disable wavecontroller-boot.service 2>/dev/null || true
    systemctl daemon-reload 2>/dev/null || true
    udevadm control --reload-rules 2>/dev/null || true
    touch --no-create %{_datadir}/icons/hicolor &>/dev/null || :
    gtk-update-icon-cache %{_datadir}/icons/hicolor &>/dev/null || :
    update-desktop-database &>/dev/null || :
fi

%files -f native_bins.list
%{_bindir}/wavecontroller
%{_bindir}/wavecontroller-hw-init
%dir %{_prefix}/lib/wavecontroller
%{_datadir}/wavecontroller
%{_datadir}/applications/com.oparada.WaveController.desktop
%{_datadir}/icons/hicolor/*/apps/*
%{_unitdir}/wavecontroller-boot.service
%{_userunitdir}/wavecontroller.service
%{_datadir}/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf
%{_datadir}/wireplumber/wireplumber.conf.d/52-wavecontroller-routing.conf
%{_datadir}/wireplumber/scripts/linking/wavecontroller-route-guard.lua
%{_prefix}/lib/udev/rules.d/99-elgato-wave.rules
%{_prefix}/lib/ladspa/*.so

%changelog
* Thu Dec 31 2026 Oscar Parada <oparada1988@gmail.com> - 0.1.1.6-1
- Release v0.1.1.6: Studio Split Device Settings redesign with adaptive tabs, custom device images, and USB audio interface icon; Wave XLR MK.2 RGBW Primary/Secondary LED ring, brightness, and 4-mode dial sync; customizable Audio Flow & mixer colors with glass tinting; virtual PipeWire device discovery & routing (Easy Effects); strict per-device capability gating & immutable OS installer support; and UI/classifier/tooltip fixes

* Sun Dec 27 2026 Oscar Parada <oparada1988@gmail.com> - 0.1.1.5-1
- Release v0.1.1.5: Full Elgato Wave & Corsair lineup (Wave XLR Pro multi-input + per-input 48V/FX, Wave:3 MK.2, Wave:1, Wave Neo, Wave Go, Corsair Voxara) + standalone hardware emulator, native PipeWire card profile switching & Bluetooth A2DP/HFP support, universal USB mic metering, Ballista-parity multi-arch self-updater, and full 4-domain code audit & Rust fat-LTO performance optimizations

* Fri Dec 18 2026 Oscar Parada <oparada1988@gmail.com> - 0.1.0.2-1
- Release v0.1.0.2: Native Elgato Wave FX MK.2 USB protocol (Wave XLR MK.2 & XLR Dock MK.2 0fd9:00c7), onboard Hardware Wave FX rack & interactive 4-band parametric EQ curve editor, XLR Dock MK.2 artwork & symbolic icon, Stream Deck XL V2 (008f) PID collision fix, generic USB audio device control fixes, resizable sidebar, and gated pkexec system-file updater warning

* Sun Dec 13 2026 Oscar Parada <oparada1988@gmail.com> - 0.1.0.1-1
- Release v0.1.0.1: Enclosed 4-stage Ballista-style self-updater, user-routed virtual sink protection, Focusrite/Pro-Audio AUX0/AUX1 port linking, serialized per-channel FX reloads with DSP fallback banner, Audio Flow muted-link feedback, smart Elgato startup guard, and prebuilt x86_64 native sidecar delivery

* Mon Dec 07 2026 Oscar Parada <oparada1988@gmail.com> - 0.1.0.0-1
- Release v0.1.0.0 (Beta 1): Native Rust libpipewire control-plane daemon, native Rust RT DSP insert host (DeepFilterNet 3 + LV2/VST3/CLAP/LADSPA with crash-isolated auto-bypass & latency reporting), expanded Elgato Wave USB backends, Named Studio Profiles, and Sidechain Audio Ducking

* Sat Nov 14 2026 Oscar Parada <oparada1988@gmail.com> - 0.0.5.0-1
- Release v0.0.5.0 (Alpha 5): Two-zone card alignment, 1:1 custom artwork engine, gaming channel category, PipeWire resilience, and Elgato Wave:3 / Wave XLR MK2 support

* Tue Oct 27 2026 Oscar Parada <oparada1988@gmail.com> - 0.0.4.3-1
- Release v0.0.4.3 (Pre-Alpha): Keyboard shortcuts dialog, mixer QoL, IPC controls, CPU optimizations

* Sat Oct 17 2026 Oscar Parada <oparada1988@gmail.com> - 0.0.4.2-1
- Release v0.0.4.2 (Pre-Alpha): Audio Flow Signal Strip, embedded FX rack, and packaging
