# Changelog

All notable changes to WaveController are documented in this file.

## [Unreleased]

## [0.1.1.6] - 2026-12-31

### Added
- **Studio Split Device Settings Redesign & Custom Device Artwork (`device_settings.py`, `style.css`, `assets/icons/usb-audio-interface-symbolic.svg`)**:
  - Redesigned Device Settings with a Studio Split layout, adaptive tabbed sections, and custom user-selected device image support.
  - Added a desktop **USB Audio Interface** monochrome symbolic icon option (`usb-audio-interface-symbolic.svg`) for generic USB audio interfaces.
- **Wave XLR MK.2 RGBW Primary/Secondary LED Ring & 4-Mode Dial Sync (`elgato_wave.py`, `usb_hardware.py`, `device_settings.py`, `led_color_picker.py`, `channel_card.py`, `mix_header.py`, `profile_manager.py`, `ipc_server.py`, `tools/elgato_emulator/`)**:
  - Added full Wave XLR MK.2 RGBW **Primary & Secondary** LED ring color customization, brightness controls, and 4-mode dial synchronization across Device Settings, mixer headers, channel cards, profiles, IPC, and the standalone Elgato hardware emulator.
  - Aligned mode color picker columns, standardized LED terminology to Primary/Secondary, and streamlined LED tooltips and descriptions.
- **Customizable Audio Flow & Mixer Colors (`audio_flow_view.py`, `channel_card.py`, `mix_header.py`, `style.css`, PR #8)**:
  - Added per-channel and per-mix customizable accent colors with glass tinting across Audio Flow and the mixer matrix, plus refined accent styling and unit tests.
- **Strict Per-Device Capability Gating & Immutable OS Installer Support (`elgato_wave.py`, `usb_hardware.py`, `install.sh`, `updater.py`)**:
  - Enforced strict per-device hardware capability gating across the Elgato/Corsair lineup and improved installer support for immutable Linux distributions.
- **Virtual PipeWire Audio Device Support (`usb_hardware.py`, `pipewire_manager.py`, `device_settings.py`, PR #7)**:
  - Enabled discovery, downstream routing, volume dispatch, VU metering, and diagnostics for virtual PipeWire audio devices (such as Easy Effects sinks/sources) using explicit public `media.class` allowlists (`Audio/Sink`, `Audio/Sink/Virtual`, `Audio/Source`, `Audio/Source/Virtual`) while keeping `Audio/*/Internal` nodes hidden and preserving 1:1 `wave_sink_monitor` isolation.

### Fixed
- **UI Polish, Tooltip & Popover Fixes (`device_settings.py`, `fx_sidebar.py`, `led_color_picker.py`, `channel_card.py`, `mix_header.py`, `audio_flow_view.py`, `mixer_matrix.py`)**:
  - Fixed Audio Flow target key resolution, game banner CSS toggle & popover leaks, and a `NameError` in Game Channel tooltip rendering.
  - Removed the placeholder firmware update check button/dialog from Device Settings and formatted quarantined FX plugin tooltips cleanly on a single line.
- **Process Classifier Hardening (`stream_resolver.py`, `process_classifier`)**:
  - Excluded generic desktop interpreters (`python3`, `sh`, `bash`, `node`, etc.) from dynamic `.desktop` binary matching and skipped WaveController's own PID during `/proc` scanning.

## [0.1.1.5] - 2026-12-27

### Added
- **Full Elgato Wave & Corsair Hardware Lineup + Standalone Emulator (`elgato_wave.py`, `device_settings.py`, `assets/icons/`, `data/99-elgato-wave.rules`, `tools/elgato_emulator/`)**:
  - Added full hardware profiles, official hero artwork, monochrome symbolic sidebar icons, and udev rules for **Elgato Wave XLR Pro** (multi-input bus selector, compact 2-line input card, per-input 48V phantom power, and per-input onboard Wave FX management), **Wave:3 MK.2**, **Wave:1**, **Wave Neo**, **Wave Go**, and **Corsair Voxara**.
  - Built a standalone **Elgato Wave Hardware Emulator** (`tools/elgato_emulator/`) with real-world device specs and sandbox mode (`--emu-sandbox`) for testing every Elgato hardware model end-to-end without physical hardware.
- **Native PipeWire Card Profile Switching & Universal Audio Devices (`native/pw-control/src/pod.rs`, `usb_hardware.py`, `device_settings.py`, `mixer_matrix.py`)**:
  - Added native `Profile` and `EnumProfile` SPA POD decoding in `wavecontroller-pw-control` so all PipeWire devices (Elgato, Fifine/generic USB mics, Bluetooth headsets) display and switch their exact active PipeWire profile matching `pavucontrol`.
  - Added bidirectional **Bluetooth A2DP / HFP** switching, Bluetooth headset sink routing, and universal **Vocal Input Signal** metering across all USB and Bluetooth audio devices.
  - Streamlined output routing by moving target device selection cleanly into **Create Mix → Target** (using `get_tracked_output_endpoints()` with dynamic hover tooltips) and removing the redundant *Routed Output Mixes* section from Device Settings.
- **Ballista-Parity Multi-Arch Self-Updater (`updater.py`, `updater_dialog.py`, `updater.sh`, `install.sh`, `.github/workflows/build-zip.yml`)**:
  - Upgraded the `dist` updater pipeline to build pre-built `x86_64` and `aarch64` native sidecar bundles + atomic `system-files.sha256` manifests alongside `source.zip` and `version`.
  - Added Pre-Built-First sidecar installation with `LC_ALL=C ldd -r` ABI compatibility validation and selective Cargo source fallback, immutable-OS safety checks, tray-restore 60s-cooldown update checks with session dismissal, `--fake-version` CLI testing flag, and standalone `updater.sh` parity.

### Fixed & Optimized
- **Full 4-Domain Code Audit & Performance Pass**:
  - **Audio Engine & IPC (`ipc_server.py`, `pipewire_manager.py`, `peak_monitor.py`, `capture_driver.py`, `config_manager.py`, `ducking_engine.py`)**: Eliminated 30–120 synchronous USB HID transfers/sec on 30 FPS IPC polls (`use_cached=True`), added zero-cost silence short-circuit + optional `numpy` PCM fast path, cut PipeWire discovery queries 3× and `wpctl` volume forks 2×, fixed `pkill -f` prefix collisions and `DEFAULT_CONFIG` shallow-copy mutation, removed dead `app_tracker.py` and `WaveController_Fallback_Sink` remnants, and eliminated `BrokenPipeError` IPC log spam.
  - **Hardware, Plugins & Utils (`elgato_wave.py`, `usb_hardware.py`, `scanner.py`, `fx_chain.py`, `native_dsp_client.py`, `logger.py`, `game_artwork.py`)**: Fixed Wave XLR Pro Input 2 `set_clipguard()` clobbering `MK2_GAIN_LOCK_MASK`, added adaptive USB polling (40 Hz active / 12.5 Hz idle) and raw-bytes EQ cache, fixed `remove_installed_plugin()` resurrecting uninstalled plugins on reload, cached LV2 TTL indices & `dsp-host` lookups, capped crash-respawn loops, and fixed Python 3.10/3.11 f-string compatibility.
  - **GTK4 UI & CSS (`settings_view.py`, `device_settings.py`, `mixer_matrix.py`, `audio_flow_view.py`, `effects_view.py`, `window.py`, `compact_mixer.py`, `mix_header.py`, `led_color_picker.py`, `style.css`)**: Fixed 5 infinite `GLib.timeout_add` leaks, switched all live tickers to `map`/`unmap` lifecycle (near-zero wakeups while hidden in tray), cached Cairo grid patterns & gradients, escaped Pango markup `&` in plugin subtitles, fixed duplicate startup update checks, and removed dead CSS rules.
  - **Native Rust Sidecars (`native/dsp-host`, `native/pw-control`)**: Fixed VST3 `Drop` use-after-free, CLAP null-deref UB + main-thread latency caching, SPA `ProcessLatency` 8-byte alignment, and re-entrant link proxy self-drop; eliminated RT audio-thread allocations/locks (stage drops outside lock, pooled VST3 param queues, fused 3-band EQ, linear NoiseGate thresholds, biquad denormal flushing); compiled both binaries with `lto = "fat"` (+ `panic = "abort"` on `pw-control`), shrinking `wavecontroller-pw-control` by 21% and `wavecontroller-dsp-host` by 9%.
  - **CI Packaging (`build-packages.yml`, `build-zip.yml`, `discord_release_announce.yml`)**: Updated x86_64 CI runners from `ubuntu-22.04` to `ubuntu-24.04` so `libpipewire-0.3-dev` (>= 1.0.5) compiles `libspa 0.10.1` cleanly and publishes `.deb`, `.rpm`, prebuilt sidecars, and Discord release announcements reliably.

## [0.1.1.4] - 2026-12-21

### Added
- **Elgato XLR Dock (MK.1, `0fd9:00a6`) Full Hardware Support (`elgato_wave.py`, `device_settings.py`, `assets/icons/`)**:
  - Completed `PROFILE_XLR_DOCK` (`0fd9:00a6`) with full MK.1 34-byte control block capabilities: 0–75 dB preamp gain, mute, 48V phantom power, Clipguard (`off_clipguard=7`), Low-Cut filter (`off_low_cut=8`), headphone volume, Mic/PC monitor mix (`off_monitor_mix=12`), and Low-Impedance mode (`off_low_z=33`).
  - Added dedicated **XLR Dock MK.1** sidebar symbolic icon (`elgato-xlr-dock-symbolic.svg`) and transparent product hero images (`ElgatoXLRDock.png`, `ElgatoXLRDock_small.png`), plus added `Elgato XLR Dock` to the Device Settings icon picker.

### Fixed
- **Canonical Conflict-Free Elgato & Generic USB Device Identification (`elgato_wave.py`, `usb_hardware.py`, `device_settings.py`, `channel_card.py`, `pipewire_manager.py`, `peak_monitor.py`)**:
  - Replaced duplicated substring matchers across 5 modules with a single canonical `identify_elgato_profile()` / `is_elgato_audio_hint()` classifier enforcing vendor-scoped PID checks (`0fd9` / `elgato`) and strict most-specific → least-specific Elgato model matching so all 7 Elgato models (`00a6`, `00c7`, `007d`, `00b6`, `00b4`, `0070`, `0088`) and generic USB audio interfaces (e.g., Focusrite MK2, GoXLR, FIFINE XLR, Shure, Rode) never collide.
- **WirePlumber Soft-Mixer Protection for XLR Dock Hardware (`51-wavecontroller-wave-xlr.conf`)**:
  - Added `{ device.name = "~alsa_card.*Elgato.*XLR_Dock.*" }` to the WirePlumber ALSA soft-mixer rule so both XLR Dock MK.1 and MK.2 cards disable ALSA hardware mixer hijacking cleanly on boot and hotplug.

## [0.1.1.3] - 2026-12-19

### Fixed
- **ALSA UCM Split-PCM USB Interfaces & Focusrite Scarlett 4th Gen Metering/Loopback (`peak_monitor.py`, `usb_hardware.py`, `pipewire_manager.py`, `device_settings.py`)**:
  - Added deterministic SHA1-suffixed `wave_meter_*` node names (`build_meter_node_name()`) so multiple ALSA UCM split sources sharing a 28-character USB prefix (e.g. `HiFi__Mic1__source`, `HiFi__Mic2__source`, `HiFi__Line2__source`) no longer collide or get unlinked by the meter audit loop.
  - Re-parented WirePlumber UCM split-PCM filter `Audio/Source` nodes back onto their parent `PipeWire:Interface:Device` by ALSA card stem, prioritized real `Microphone` nodes (`HiFi__Mic2__source`) over Instrument/raw-parent/Loopback sources, added `:capture_MONO` & `capture_AUX0`/`AUX1` port detection, and excluded hardware loopback split nodes from auto-matching into `WaveController_submix_mic_*`.
  - Extended Device Settings VU meter lookups across attached non-loopback device sources and gated Elgato `"off"`-profile recovery strictly to ALSA `Audio/Device` cards (skipping `v4l2` `Video/Device` webcams).
- **Smooth Microphone & Hardware Output Slider Control (`usb_hardware.py`, `channel_card.py`, `mixer_matrix.py`, `audio_flow_view.py`)**:
  - Replaced hardcoded `75.0 dB` gain conversions with dynamic `get_max_gain_db()` parity (`80 dB` on Wave XLR Dock MK.2 / Wave XLR MK.2, `75 dB` on Wave XLR, `40 dB` on Wave 3) to eliminate 4–6% slider snapback and linked submix ping-pong.
  - Moved Elgato USB `set_gain`, `set_output_volume`, and `set_monitor_mix` writes onto a single latest-value coalescing background worker thread (`_schedule_elgato_write()`) so GTK drags and Ballista IPC calls never stall on synchronous USB I/O.
  - Added UI self-echo guards (`_source: "ui"`) and stale hardware-polled `gain_db` / `hp_volume_pct` / `monitor_mix_pct` suppression during active drags/adjustments while keeping physical hardware dial sync live.

## [0.1.1.2] - 2026-12-18

### Fixed
- **Elgato Wave Native Duplex Profile Enforcement (`usb_hardware.py`)**:
  - Added `"output:analog-stereo+input:analog-stereo"` as the top preferred duplex profile in `_ensure_elgato_card_profile()` and demoted `"pro-audio"` to a last-resort fallback so XLR Dock MK.2 / Wave XLR MK.2 cards never remain stuck on `pro-audio` (eliminating silent monitor routing and PipeWire `follower delay` resyncs), while keeping Wave XLR Gen 1 (`mono-fallback` / `iec958`) and other Wave devices untouched.
- **Pro-Audio & Multi-Channel `AUX` Playback Port Support (`stream_resolver.py`, `sink_manager.py`)**:
  - Added `classify_stereo_playback_ports()` handling `playback_AUX0`/`playback_AUX1` (0-indexed `pro-audio`) and `playback_AUX1`/`playback_AUX2` (1-indexed multi-channel USB interfaces) in both `resolve_physical_device_ports()` and the Personal Mix physical output fallback.

## [0.1.1.1] - 2026-12-18

### Fixed
- **In-App Updater Race Condition & Infinite Update Loop (`updater.py`, `build-zip.yml`)**:
  - Updated `.github/workflows/build-zip.yml` to publish `version` atomically alongside `source.zip` and `source.zip.sha256` on the `dist` branch, and updated `fetch_remote_version()` to read `refs/heads/dist/version` first (falling back to `main/version` on 404) so updates are never advertised before the matching `dist/source.zip` is live.
  - Added `?v=<remote_version>` cache-busting and `Cache-Control: no-cache` headers when fetching `dist/source.zip` and `dist/source.zip.sha256`.
  - Added post-extraction version verification (`read_extracted_version()`) to abort cleanly if the downloaded archive is stale, and ensured `install_user_artifacts()` always writes the verified extracted version to `~/.local/share/wavecontroller/version`.

### Changed
- **Device Settings Hero Artwork (`device_settings.py`)**:
  - Enlarged the Elgato device hero image in Device Settings by 1.5x (`88 px` → `132 px`) and prioritized full-resolution `920×920` artwork ahead of `_small.png` assets for crisp HiDPI rendering.

## [0.1.0.2] - 2026-12-18

### Added
- **Elgato Wave XLR Dock MK.2 (`0fd9:00c7`) & Wave FX MK.2 Protocol Support**:
  - Implemented the native MK.2 / Wave FX USB Vendor Control protocol (`0xC1`/`0x41`, `bRequest=0x01`, Interface 3 AltSetting 0, automatic `0x0203`/`0x0103` bank probing, `LIBUSB_ERROR_IO` single-retry recovery, and FW `>= 1.0.15` ClipGuard 2.0 + Hardware Gain Lock handling) for **XLR Dock MK.2 (`0fd9:00c7`)** and **Wave XLR MK.2 (`0fd9:00b6`)**.
  - Added full onboard **Hardware Wave FX (`HW • 0 ms`)** controls in **FXSidebar** and **Device Settings**: Hardware Low-Cut Filter, Expander (with Threshold/Ratio/Attack/Release/Range tuning), Voice Tune (+ Strength 0–100%), Compressor (with Threshold/Ratio/Attack/Release/Make-Up tuning), and an interactive **4-Band Hardware Parametric EQ** curve editor (`wave_fx_eq_dialog.py`) with draggable biquad nodes and vocal presets.
  - Added official **XLR Dock MK.2** hero artwork (`ElgatoXLRDockMK2.png`, `ElgatoXLRDockMK2_small.png`) and monochrome sidebar symbolic icon (`elgato-xlr-dock-mk2-symbolic.svg`).
- **Resizable Sidebar (`window.py`, `style.css`)**:
  - Added a smooth `6 px` draggable resize sash (`68 px` collapsed minimum ↔ `295 px` expanded maximum) with double-click toggle, persisted `sidebar_width`, responsive `In / Out` badge hiding, ellipsized labels, and automatic centered icon-only transition matching the collapsed sidebar.
- **Gated Root-Owned System File Updater (`updater.py`, `updater_dialog.py`)**:
  - Added lightweight pre-download SHA-256 detection for root-owned system files (`/etc/udev/rules.d/99-elgato-wave.rules`, `/usr/local/bin/wavecontroller-hw-init`, `/etc/systemd/system/wavecontroller-boot.service`, `/etc/wireplumber/wireplumber.conf.d/51-wavecontroller-wave-xlr.conf`).
  - Displays a transparent Stage 1 warning banner (*"This update includes root-owned system updates. Read here for more details"*) and offers an opt-in Stage 4 **"Update System Files (Admin)"** button via PolicyKit (`pkexec`) strictly when root-owned system files have changed.

### Fixed
- **Stream Deck XL V2 (`0fd9:008f`) PID Collision & USB Probe Backoff**:
  - Corrected Gen 1 XLR Dock USB PID from `0x008F` (Stream Deck XL V2) to `0x00A6` across `elgato_wave.py`, `usb_hardware.py`, `device_settings.py`, `99-elgato-wave.rules`, and `wavecontroller_hw_init.py`, and added per-PID exponential probe backoff to prevent log flooding.
- **`"MK.2"` Matching & WirePlumber Rules**:
  - Fixed `"mk.2"` (dot-separated) capability/icon/hero matching so XLR Dock MK.2 reports its true `0–80 dB` preamp range and hides non-existent rotary knob diagnostics, and broadened `51-wavecontroller-wave-xlr.conf` to match `usb-Elgato(_Systems)?_Elgato_Wave_.*` and `XLR_Dock`.
- **Generic USB Audio Device Controls (`usb_hardware.py`, `device_settings.py`, `pipewire_manager.py`)**:
  - Added numeric PipeWire node-ID resolvers (`_resolve_sink_node_id()`, `_resolve_source_node_id()`) with `pactl` fallback for `wpctl` volume/mute commands, added `get_input_volume()`, scoped Elgato state strictly to `is_elgato`, targeted `toggle_mic_monitoring()` and `_play_test_chime()` to the selected `device_key`, filtered **Assigned Output Mix** to output (`sink`) mixes, and invalidated `_mix_node_ids_cache` on `target_device` updates.

## [0.1.0.1] - 2026-12-13

### Added
- **Enclosed 4-Stage Self-Updater (Ballista Parity)**:
  - Added non-blocking startup update checks and **Settings → Software Updates** (**Automatically Check for Updates** toggle + **Check for Updates** button with spinner and toast feedback).
  - Implemented the enclosed 4-stage `Adw.Dialog` updater (`Update available` → `Downloading` → `Installing` → `Update complete` + `Error recovery` with `View Log`) using `dist/source.zip` + strict `SHA256` verification, 100% passwordless user-space atomic installation, optional cached Cargo sidecar rebuilds, `.deb`/`.rpm` system-package detection (**Download Package**), and detached `systemd-run` / `setsid` restart handoff.
  - Added `.github/workflows/build-zip.yml` and root `version` manifest to publish signed update archives to the `dist` branch on push to `main`.
- **Prebuilt Native Sidecar CI & Delivery**:
  - Extended `.github/workflows/build-packages.yml`, `scripts/build_packages.sh`, and `packaging/rpm/wavecontroller.spec` to compile and bundle `wavecontroller-pw-control` and `wavecontroller-dsp-host` into `.deb` / `.rpm` packages and publish a SHA256-verified `wavecontroller-native-linux-x86_64.tar.gz` release bundle.
  - Added automatic SHA256-verified prebuilt `x86_64` sidecar download fallback in `install.sh` and the in-app updater when Rust / `libpipewire-0.3-dev` are unavailable locally.
- **Visible Legacy DSP Fallback Banner**:
  - Added an `Adw.Banner` in **Effects Manager** clearly notifying users when `wavecontroller-dsp-host` is not installed and WaveController is running in legacy PipeWire filter-chain fallback mode (`LV2 + RNNoise`).

### Fixed
- **Respect User-Chosen Virtual Sinks (`_sync_unassigned_app_streams`)**:
  - Stopped unlinking or overriding `target.object` on unassigned apps that a user/app explicitly routed to an exposed `WaveController_Channel_*` virtual sink when *"Allow WaveController to set system defaults"* is disabled.
  - Added a concurrency lock to prevent duplicate concurrent stream bindings and filtered out unnamed/ephemeral notification streams (`libcanberra`, `pw-play`, `paplay`).
- **Multi-Input USB Interface `AUX0`/`AUX1` Linking**:
  - Added 0-based and 1-based `AUX` port suffix classification in `_link_stereo_ports()` and Stage-1 verification so Pro Audio / multi-input interfaces (such as Focusrite Scarlett `capture_AUX0`/`capture_AUX1`) map cleanly onto `FL`/`FR`.
- **Per-Channel Serialized FX Reloads**:
  - Serialized and coalesced `reload_channel_fx()` per channel with a 120 ms debounce so rapid FX toggles never spawn racing filter-chain restarts.
- **Audio Flow Muted-Link Feedback & Non-Elgato Startup Guard**:
  - Surfaced clear status bar and toast feedback when linking a muted channel → mix path in Audio Flow (preserving mute state to avoid accidental hot-mic).
  - Skipped the 10-second Elgato startup recovery polling loop and suppressed the false `"Elgato audio card was not available"` warning when no Elgato Wave hardware is connected or configured.

## [0.1.0.0] - 2026-12-07 (Beta 1)

### Added
- **Native Rust `libpipewire` Control-Plane Daemon (`native/pw-control` → `wavecontroller-pw-control`)**:
  - Replaced repeated shell `pw-dump`, `pw-link`, `pw-cli`, `pw-metadata`, and `pw-mon` calls with a persistent, 100%-safe Rust `libpipewire` control-plane daemon speaking line-delimited JSON over stdio (`wavecontroller/engine/pw_control_client.py`).
  - Delivers live in-memory PipeWire registry snapshots, idempotent port linking/unlinking, virtual node creation/destruction, metadata publishing/deletion, and push-based stream events with zero `pw-mon` processes and sharply reduced CPU and memory overhead.
- **Native Rust Real-Time DSP Insert Host (`native/dsp-host` → `wavecontroller-dsp-host`)**:
  - Built a native PipeWire real-time `pw_filter` DSP host supporting Built-in broadcast vocal DSP (High-Pass, Noise Gate, 3-band EQ, Compressor, De-Esser, Peak Limiter), embedded **DeepFilterNet 3** neural denoising (`deep-filter-rt`) plus ultra-low-latency **RNNoise** option, and native **LV2, VST3, CLAP, and LADSPA** insert hosting.
  - Added crash-isolated auto-bypass & plugin quarantine (catches panics, NaNs, and native host crashes, automatically quarantining faulting plugins while preserving live audio), live `SPA_PARAM_ProcessLatency` reporting to PipeWire, and UI latency & fault recovery banners in `EffectsView` and `FXSidebar`.
- **Expanded Verified Elgato USB Hardware Backends**:
  - Added capability-driven USB profiles in `elgato_wave.py`, `usb_hardware.py`, `device_settings.py`, `wavecontroller_hw_init.py`, and synced udev rules covering **Wave XLR** (`0fd9:007d`, 75 dB), **Wave XLR MK2** (`0fd9:00b6`, 80 dB), **Wave XLR Pro** (`0fd9:00b4`, 80 dB, dual XLR), **Wave:3** (`0fd9:0070`, 40 dB), **Wave:1** (`0fd9:0088`, 40 dB), **Stream Deck + XLR Dock** (`0fd9:008f`, 75 dB), and **XLR Dock MK2** (`0fd9:00c7`, 80 dB).
  - Dynamically adapted preamp gain ranges (40 / 75 / 80 dB), 48V phantom power, Low-Z IEM mode, and capability readouts in `UnifiedDeviceSettingsView`, Mixer Matrix, PipeWire Manager, and IPC.
- **Named Studio Profiles (`profile_manager.py`)**:
  - Added atomic JSON studio profile snapshots (`~/.config/WaveController/profiles/`) capturing channels, mixes, app assignments, faders/mutes, DSP FX racks, Audio Ducking rules, and Elgato hardware settings & LED ring colors.
  - Added Header Bar quick profile switcher, full Settings → Named Studio Profiles manager (Save, Switch, Update, Rename, Delete, Import/Export), granular dropout-free profile switching, and IPC commands (`list_profiles`, `get_active_profile`, `switch_profile`, `save_profile`, `delete_profile`).
- **Sidechain Audio Ducking (`ducking_engine.py`)**:
  - Added real-time 25 Hz pre-fader sidechain envelope follower (Threshold, Duck Depth, Attack/Hold/Release) applying smooth runtime gain multipliers to selected target channels and mixes without mutating saved fader positions or violating zero-bleed.
  - Added **Effects Manager → Audio Ducking** controls, Header Bar live status pill, and IPC commands (`get_ducking_state`, `set_ducking_enabled`, `toggle_ducking`, `update_ducking_config`).

### Fixed
- **Monitor Meter Strict 1:1 Pairing**: Fixed `wave_sink_monitor` FL/FR pairing so both stereo channels stay locked 1:1 to `WaveController_personal_Sink:monitor_FL/FR`.
- **Cold-Boot Microphone Capture Recovery**:
  - Verify both PCM delivery and nonzero microphone samples before considering startup capture healthy; reopen the existing duplex profile once when capture is missing or remains digitally zero, unless the capture source is muted in PipeWire (where digital silence is expected).
  - Preserve the active Wave XLR IEC958 duplex profile during recovery, report PipeWire capture-process errors, and distinguish missing PCM frames from frames containing only zero-valued samples.
  - Strip the Sun AU stream header that `pw-record` writes before PCM on a pipe, so the header is no longer analyzed as audio: meters no longer flash on capture start, and startup checks can no longer mistake header bytes for microphone signal.
  - Restrict the Elgato hardware initializer udev hook to USB-device add events, match the USB-device type using valid udev syntax, and avoid invoking the initializer for Stream Deck devices.
  - Report failed or incomplete libusb reads and writes from the boot hardware initializer.

## [0.0.5.0] - 2026-11-14 (Alpha 5)

### Added
- **Two-Zone ChannelCard Layout & Strict Vertical Control Alignment**:
  - Re-architected `ChannelCard.header_box` into two strictly isolated horizontal containers: `left_info_box` (flexible ~315px width) and `right_controls_box` (strictly fixed 195px width, pinned with `halign=END`).
  - Vertically locked the Settings Gear, Mute Button, Stereo Volume Slider (85px), and Link Button in identical horizontal columns across all channel cards, eliminating visual zigzagging across rows.
  - Pinned Group Channel expand/collapse chevron inside `left_info_box` so opening member applications never displaces right-side controls.
  - Implemented dynamic 3-tier font scaling for channel titles: standard 13.5px ($\le 13$ chars), compact 12.5px ($14 - 22$ chars), and extra-compact 11px ($> 22$ chars) with reduced letter spacing to prevent text clipping and dead space.
  - Relocated hardware microphone quick-action badges (`48V` Phantom Power and `FX` Audio Effects) into a dedicated center quick-actions row with 6px spacing.
  - Added multi-layer text shadows (`rgba(0, 0, 0, 0.95)`) and silver-white drag handle styling (`#F0F0FA`) to guarantee legibility over any background artwork.
- **1:1 Edge-Aligned Custom Artwork Engine & Game Banners**:
  - Added dedicated artwork processing pipeline in `wavecontroller/utils/game_artwork.py`.
  - Implemented 1:1 edge alignment (`left = 0`, zero left crop) for custom banners designed at $510 \times 54\text{px}$ (or $1019 \times 107\text{px}$ @ 2x), completely eliminating image clipping on character faces and left-aligned art.
  - Removed the 55% dark scrim overlay on custom artwork, restoring 100% true native brightness, warm lighting, and color vibrancy.
  - Softened right-side alpha fade to $x = 320\text{px} \dots 480\text{px}$ so character art and game logos remain crisp across the card, fading smoothly only behind the right controls.
  - Added **"Hide Title & Subtitle Overlay"** toggle switch in Channel Settings popover to hide plain system text for artwork featuring baked-in game logos, while preserving channel identification via header hover tooltip.
  - Added on-demand SteamGridDB lifecycle: instant local Steam librarycache banners by default, explicit **"Download from SteamGridDB"** and **"Remove SteamGridDB Art"** buttons in Channel Settings.
  - Added `purge_channel_artwork()` utility to automatically delete raw images and composed banner files upon channel deletion or artwork reset, ensuring zero orphaned disk clutter.
- **Game Channel Popover & Subtitle Cleanups**:
  - Restricted multi-app grouping ("Assigned Applications" and "+ Add Application to Group") strictly to Group Channels.
  - Removed "Expose as System Audio Device" toggle from Game channels in compliance with Rule 10 (*Virtual Sound Card Gating*).
  - Cleaned game channel subtitle text from internal executable tokens to a simple, elegant **"Game"** label.
- **Global Settings — Gaming Section**:
  - Added dedicated "Gaming" section in Settings view with an **"Enable game channel category"** toggle (`enable_game_channels`), allowing non-gamers to disable game channel scanning and conserve system/background resources.
  - Integrated SteamGridDB API key management and settings persistence.
- **Audio Flow Graph Polish**:
  - Standardized interactive patch graph node icons for all detected game streams to a dedicated controller icon (`input-gaming-symbolic`).
- **Hardware Support (Elgato Wave:3 & Wave XLR MK2)**:
  - Added dedicated `elgato-wave-3-symbolic.svg` and `elgato-wave-mic-symbolic.svg` icons.
  - Implemented deterministic USB PID matching (`0070` for Wave:3, `007d` for Wave XLR, `00b6` for Wave XLR MK2).
  - Recognized Wave:3 duplex ALSA profiles (`stereo-fallback`, `pro-audio`) and enforced card profile once per session to eliminate the 2-second re-initialization loop.

### Fixed
- **PipeWire Crash & JSON Parser Hardening**:
  - Implemented resilient `safe_pw_dump` using `json.JSONDecoder.raw_decode` in `pipewire_utils.py` to parse multi-document and concatenated JSON arrays without extra data errors.
  - Serialized virtual node provisioning with `_virtual_nodes_lock` in `pipewire_manager.py` to eliminate concurrent duplicate node race conditions.
  - Normalized `pw-dump` dictionaries to defend against `NoneType` info/props attributes across Cinnamon and other desktop environments.
- **Routing & Idle Subprocess Churn**:
  - Implemented short-TTL cache for `pw-dump` and optimized netlink hotplug idle polling.
  - Deduplicated node volume/mute dispatch to eliminate idle subprocess churn.
  - Excluded non-audio `v4l2`/`libcamera` capture ports from mic matching to prevent camera nodes from being hijacked as audio inputs.
  - Restored unassigned desktop audio routing on channel deletion.
  - Auto-bound physical Elgato Wave/USB mic capture ports and ensured `MultiChannelPeakMonitor` matches physical capture nodes for active VU telemetry.
- **Window Presentation on Launch**:
  - Hardened initial startup window lifecycle in `app.py` and `window.py` to ensure the main window appears properly focused on cold boot.

## [0.0.4.3] - 2026-10-27 (Pre-Alpha)

### Added
- **Native Keyboard Shortcuts Dialog & Desktop Accelerators**:
  - Integrated native GTK4/Libadwaita shortcuts window (`ShortcutsManager`) accessible via `F1`, `Ctrl+?`, or `Ctrl+/`.
  - Added global view switching accelerators: `Ctrl+1` (Mixes), `Ctrl+2` (Effects Rack), `Ctrl+3` (Audio Flow), and `Ctrl+4` (Settings).
  - Added window management shortcuts: `Ctrl+M` to toggle Compact Mode, `Ctrl+B` to toggle the left navigation sidebar, and `Escape` to exit Compact Mode.
- **Mixer Header Quality-of-Life Controls**:
  - Implemented mouse scroll wheel volume adjustments directly over `MixHeaderCard` headers for fast, precise volume trimming.
  - Added double-click reset to return mix master levels back to 100% instantly.
- **Compact Mode IPC Integration**:
  - Added IPC server endpoints (`get_compact_mode`, `toggle_compact_mode`, `set_compact_mode`) in `IPCServer` for programmatic control and Stream Deck plugin integration.
- **Comprehensive Documentation & Visual Showcases**:
  - Updated `README.md` with high-resolution visual guides for Audio Flow (patchbay routing graph) and Compact Mode (Horizontal & Vertical layouts).
  - Expanded the hardware compatibility and feature support matrix.

### Performance & Optimization
- **Port Metadata Caching & CPU Overhead Reduction**:
  - Added an 800ms thread-safe TTL cache in `get_active_port_metadata_map` to prevent repetitive `pw-dump` subprocess executions during audio graph changes, significantly reducing idle and active CPU usage.
- **Thread-Safe Debounced Configuration Saving**:
  - Hardened `ConfigManager.schedule_save` with mutex locking to prevent disk thrashing and race conditions during rapid volume fader movements.

## [0.0.4.2] - 2026-10-17 (Pre-Alpha)

### Added
- **Native Linux Packaging (.deb and .rpm)**:
  - Added complete Debian packaging infrastructure (`packaging/debian/control`, `postinst`, `postrm`) for Ubuntu/Debian distributions.
  - Added Red Hat / Fedora RPM packaging infrastructure (`packaging/rpm/wavecontroller.spec`) supporting `x86_64` architecture, systemd user service integration, and udev rule deployment.
  - Automated package creation via `scripts/build_packages.sh` for local builds.
  - Added GitHub Actions CI/CD workflow (`.github/workflows/build-packages.yml`) automatically building `.deb` and `.rpm` artifacts and attaching them along with SHA256 checksums to GitHub Releases.
- **Contextual Signal Strip in Audio Flow**:
  - Implemented an interactive `SignalStrip` property bar embedded in the Audio Flow toolbar for selected nodes.
  - Real-time controls for output target device selection, volume faders, mute toggles, and hardware microphone preamps (48V phantom power status badge & Clipguard toggle).
- **Embedded FX Rack Inspector in Audio Flow**:
  - Integrated slide-over `FXSidebar` into the Audio Flow graph view with quick-access DSP parameter sliders.
  - Added a reactive `.wave-fx-badge` to the toolbar that glows violet when channel effects are active and dims when bypassed.
- **Personal Mix Target Flexibility**:
  - Unlocked the output target selector dropdown in `MixHeaderCard` for the Personal Mix, allowing personal monitoring to be routed to any hardware audio sink.
  - Updated `SinkManager` to honor custom Personal Mix sink routing while preserving OOBE wizard defaults.
- **Bidirectional Matrix & Graph Synchronization**:
  - Connected mixer matrix cross-point cells directly to Audio Flow connection states so linking or severing channels in one view instantly updates the other in real time.

### Changed
- **Unified Toolbar Button Styling**:
  - Matched the `Add Channel` button style to the standard muted `Add Mix` button style.
  - Locked toolbar height to 46px to eliminate view jumping between Mixer Matrix and Audio Flow.
- **Repository Cleanup & Optimization**:
  - Removed deprecated scratch test scripts (`scripts/live_hardware_test.py`) and eliminated unused internal routing variables.

## [0.0.4.1] - 2026-10-17 (Pre-Alpha)

### Added
- **Audio Flow View (Patchbay Topology)**:
  - Added an interactive 3-stage visual audio routing graph (`[CHANNELS] -> [MIXES] -> [OUTPUTS]`).
  - Interactive Bézier connection cables with audio-reactive flow pulses reflecting live VU levels.
  - Node isolation, multi-selection, and persistent layout coordinate saving.
- **Wave Link Compact Mode**:
  - Added a dedicated compact mixer window with dual horizontal and vertical layouts.
  - Submix filtering to focus on specific audio mixes (e.g. Stream Mix, Personal Mix).
  - Dedicated submix master output strips with synchronized hardware dial control.
- **VolumeControllerPlus Bidirectional IPC Sync**:
  - Implemented a multi-listener IPC dispatcher in `PipeWireManager` enabling real-time volume, mute, and peak telemetry synchronization across external controllers and plugins.

### Performance & Optimization
- Eliminated 40 FPS VU meter timer leaks on view switching and destruction.
- Throttled Cairo canvas draw ticks when Audio Flow is hidden or unmapped.
- Cleaned up physical fallback routing logic to streamline PipeWire stream reconciliation.

## [0.0.4.0] - 2026-09-26 (Alpha 4)

### Added
- **Slide-out FX Inspector Sidebar**:
  - Added an interactive, collapsible FX sidebar in the mixer matrix with smooth slide-left animation (`Gtk.Revealer`, 240ms) and click-away background dismissal.
  - Quick, real-time toggling and intensity adjustments (0–100% sliders) for built-in DSP effects (Equalizer, Compressor, Noise Gate, RNNoise, De-Esser, Limiter, Highpass) and hostable external LV2 plugins.
- **Granular Stream Deck & IPC Effects Control**:
  - Added `get_fx_status` command over the Unix IPC socket, returning comprehensive rack state: master bypass, active built-in DSP toggles, and hostable external LV2 plugins.
  - Added `toggle_fx` for channel master rack bypass, and `toggle_channel_effect` / `set_channel_effect` for targeted per-effect control over individual DSP and LV2 modules.
  - Decoupled rack bypass logic: enabling any individual effect automatically awakens the master channel rack if it was bypassed.
- **Virtual System Output Device Exposure for App Channels**:
  - Single application channels can now be exposed as independent virtual sound cards (`Audio/Sink`) directly to the OS, allowing granular routing in external applications without requiring a group channel.
- **System Default Output Channel ("Desktop Audio")**:
  - WaveController can now automatically provision and manage a dedicated "Desktop Audio" virtual sink channel for unassigned application audio streams.
  - Updated Settings and the Setup Wizard to select the default virtual channel directly.

### Changed
- **OOBE Setup Wizard Modernization**:
  - Redesigned Page 5 to remove redundant primary device selectors in favor of automatic hardware mapping and unified system default toggles.
  - Added automatic provisioning of the Desktop Audio channel when enabling system defaults during initial setup.
- **Settings View Layout**:
  - Wrapped the Preferences page in an automatic `Gtk.ScrolledWindow` to prevent UI overflow or footer truncation on compact screen resolutions.

### Fixed
- **Wave Hardware Disconnect Shield**:
  - Added `_is_live_elgato_device` checks to prevent physical Wave XLR and Wave microphones from falsely transitioning to "Disconnected" while PipeWire dynamically reloads or switches audio profiles.
- **System Resume & Power Lifecycle Stability**:
  - Fixed a native segmentation fault on Linux system resume by declaring explicit 64-bit ctypes function signatures for `libusb_detach_kernel_driver` and `libusb_control_transfer.restype`.
  - Offloaded USB hardware reconnection routines to worker threads to eliminate UI freezes on wake.
  - Added hardware suspend awareness to blackout LED rings during sleep and prevent dial event dropouts.
- **Cross-Device Microphone Isolation**:
  - Fixed an audio routing edge case to prevent physical microphones or auxiliary inputs from linking or leaking across unrelated audio devices.
- **Capacitive Mute Hardware Sync**:
  - Restored visual capacitive mute styling on `MixHeaderCard` when hardware mute states change via physical touch.

## [0.0.3.4] - 2026-09-12

### Fixed
- **Application picker no longer shows stale browser / renderer noise.** The app list now filters to running audio-capable applications and excludes background Chrome renderer/GPU helpers, which previously made Chrome appear even when it was not producing audio.
- **Signal no longer appears as an available app.** The background non-audio utility filter removes Signal and similar non-audio helpers from the app picker while keeping real audio apps visible.
- **Idle audio-capable apps remain discoverable.** Spotify and similar apps can now be listed while they are running but not currently playing, without reintroducing the stale browser false positives.

### Changed
- Simplified the PipeWire app discovery hot path to reduce unnecessary process scanning and tighten the app filter for better responsiveness and snappier UI behavior.
- Trimmed dead variables and unnecessary work in the app list refresh path to keep the channel creation UI feeling lighter during app discovery.

### Internal / Maintenance
- Reduced redundant work in the app discovery and refresh pipeline.
- Removed leftover logic from the previous broad app-listing approach that had drifted away from the intended audio-only behavior.

## [0.0.3.3] - 2026-09-12

### Fixed
- **Chrome/new-tab routing now reacts in real time.** Added a `pw-mon`-backed stream watcher that immediately reconciles new application audio streams, removing the audible delay that could happen when Chrome or YouTube created a fresh playback stream before the periodic PipeWire poll noticed it.

### Internal / Maintenance
- Reused the fast reconcile path's existing PipeWire port/link snapshots when syncing channel audio routing, avoiding redundant subprocess round-trips during new-stream handling.
- Moved plugin bundle install validation off the GTK main thread so large VST3/LV2 folder installs do not stutter the Effects Manager UI.
- Removed unused imports from the plugin FX chain and Effects Manager modules.

## [0.0.3.2] - 2026-09-10

### Added
- **Per-effect intensity dial**: each DSP effect in the channel FX popover now has its own rotary dial (drag vertically, scroll wheel to nudge, double-click to reset) controlling how aggressively that effect is applied, in addition to its existing on/off toggle. Includes a 50% neutral-position marker and dims visually when its effect is disabled.
- **Plugin management ("Install Effect")**: Effects Manager can now install external VST3/LV2 plugin bundles via a folder picker or drag-and-drop. Installed plugins are symlinked into `~/.vst3`/`~/.lv2` and tracked in a manifest so they can be safely removed later — built-in effects, system-found plugins, and pre-existing user-directory plugins are never removable, only ones the app itself installed.
- **Custom plugin scan paths**: Effects Manager can now scan additional user-specified directories for VST3/LV2 bundles (e.g. Flatpak-sandboxed or DAW-bundled plugin folders).

### Changed
- **OOBE Page 5 redesigned**: replaced the redundant "Primary Input/Output Device" dropdowns with the same "Allow WaveController to set system input/output defaults?" toggle used in Settings. Primary device selection is now derived automatically from the hardware chosen on Page 4 instead of asking twice.
- **"Indexed Plugins Library" now hides internal duplicates**: Built-in effects (already shown as toggles in the DSP Chain section) and the raw LADSPA re-discovery of WaveController's own bundled engine files no longer clutter the plugin list — only genuinely external/user plugins are shown.

### Fixed
- **FX master enable/disable toggle didn't reliably stop the DSP chain.** `reload_channel_fx()` treated the literal channel id `"mic"` as a "no specific channel" sentinel and always re-derived the channel list via heuristics instead of trusting a real, currently-registered channel id — made the toggle's effective behavior fragile and hard to diagnose. Now resolves a known channel id directly.
- **Effects Manager's global per-effect toggles didn't actually disable effects for channels with a stale per-channel override.** An effect turned off globally could still run if a channel's saved FX record had that effect explicitly enabled. The global toggle is now a hard kill-switch (`enabled = global AND per-channel`), and per-channel FX popovers hide rows for globally-disabled effects, refreshing live the instant a global toggle changes (no restart or channel recreation needed).
- **Mic silence / audio routing drift after extended sessions**, root-caused to config state (mix/channel ids, per-channel FX flags) drifting out of sync with the live PipeWire graph over long-running sessions with lots of manual reconfiguration. Documented the recurring symptom and the reliable fix (full config wipe + reinstall) in repo memory for faster recovery; a lighter in-app "Reset Audio Routing" action was identified as a good follow-up but not built this session.

### Internal / Maintenance
- Removed 3 confirmed-dead functions with zero call sites anywhere in the repo: `reconcile_meter_ports()` (`stream_resolver.py`), `bind_app_to_target_sink()`/`unbind_app_from_target_sink()` (`app_tracker.py`), `sync_source_to_mixes()` (`source_manager.py`) — all abandoned duplicate/experimental routing paths superseded by the logic actually running in `pipewire_manager.py`.
- Removed unused legacy attributes `output_devices`/`connected_audio_devices` from `usb_hardware.py` (written but never read anywhere).
- Added timeouts to the hot-path PipeWire routing sync subprocess calls (`pw-link`, `pw-dump`, `wpctl`) so a hung call can no longer freeze the background sync thread indefinitely.
- Hoisted a redundant per-channel×mix `pw-dump` call in `_sync_channel_audio_routing()`'s link-verification step to run once per sync pass instead of once per channel/mix combination.
- Fixed two test-isolation bugs in `tests/test_fx_chain.py` that depended on the real, mutable `~/.config/WaveController/config.json` instead of mocking `config_manager` — these were exposed (not caused) by the FX kill-switch fix above.
- Updated `WaveController_PipeWire_Node_Reference.txt`: added the pre-fader FX chain node/routing section, live-verified the Group Channel contract against a real capture, documented the Discord-reports-as-"Chromium" PipeWire naming quirk, and recorded both bug fixes above.
- Full test suite passes (86/86) after every change this session.

## [0.0.3.1] - 2026-09-03

### Fixed
- **"Chat Mix" (and other input mixes) no longer appear as an Output device** in GNOME Settings and OBS. The virtual `_Source` node was created with `media.class=Audio/Duplex`, which exposes both playback and capture ports and is therefore listed under both Output and Input device pickers. It now uses `media.class=Audio/Source/Virtual`, which only ever appears under Sources/Inputs. Routing (submix loopback -> mix node) required no logic changes since the link-matching code already handled both port-naming contracts.
- **GNOME Input default silently failed to persist across reboots for input mixes.** `set_mix_system_default()` built the persisted PipeWire metadata key as `default.configured.default.audio.source` (a leftover double `"default."` prefix bug) instead of the correct `default.configured.audio.source`, so the actual key GNOME/WirePlumber reads for the saved Input default was never updated. Output/sink mixes were unaffected because `wpctl set-default` succeeds for sinks and updates that key itself. Fixed by writing the correct key name directly.

## [0.0.3.0] - 2026-09-03 (Alpha 3)

### Added
- **Sidebar slide animation**: collapsing/expanding the sidebar now smoothly animates its width (220ms, ease-out-cubic via `Adw.TimedAnimation`) instead of snapping instantly between 68px/225px. Labels hide immediately on collapse and reveal once the expand animation completes, avoiding text clipping mid-transition.
- **`wavecontroller/utils/css_helpers.py`**: shared `install_palette_css()` helper for installing solid-color CSS classes from a palette, used by both the LED ring color picker and mix accent color picker.
- **`wavecontroller/utils/gtk_helpers.py`**: shared `blocked_handler()` context manager for temporarily blocking a GTK signal handler while setting a widget's value programmatically (replaces ~13 duplicated `handler_block()`/`try`/`finally`/`handler_unblock()` blocks across `device_settings.py`, `mix_header.py`, and `settings_view.py`).
- **`led_color_picker.build_led_color_row()`**: shared builder for the "label + LED color button" row, used by both the microphone gain LED row (`channel_card.py`) and headphone LED row (`mix_header.py`).

### Changed
- **Background autostart consolidated to systemd user service**: the "Start Automatically on Login" toggle is now "Enable Background Service (systemd)" and drives `systemctl --user enable/disable --now wavecontroller.service` instead of writing an XDG `~/.config/autostart` desktop entry. The systemd unit provides crash auto-restart (`Restart=on-failure`) and waits for PipeWire/WirePlumber to be ready (`After=pipewire.service wireplumber.service`), and requires no `sudo` (user-space unit). Any leftover XDG autostart entry from older versions is automatically cleaned up.
- **Installer consolidation**: removed the stale, divergent `scripts/install.sh` duplicate. The root `install.sh` is now the single canonical installer; `README.md`'s curl bootstrap command has been updated to point at it. `install.sh --autostart` / `--disable-autostart` now manage the systemd unit to match its documented behavior.
- **Window geometry saves are now debounced**: resizing/maximizing the window no longer writes to disk on every single `notify::default-width`/`height` event during a live drag. The final state is still flushed immediately on window close so nothing is lost on quit.

### Fixed
- **Duplicate channel subtitle text**: channels auto-created for a single detected app (e.g. "Google Chrome", "Spotify") no longer show the same name twice (once as the title, once as the subtitle). The subtitle is now hidden when it would just repeat the title, and still shows normally for multi-app group channels.
- **Hardware listener leaks**: `ChannelCard`, `UnifiedDeviceSettingsView`, and `LEDColorButton` now store their `hardware_mgr` listener callback as a named reference and expose `cleanup()`, which is called at every real teardown point (channel deletion in `mixer_matrix.py`, and all 5 device-view teardown paths in `window.py`, now consolidated into one `_teardown_device_views()` helper). Previously, repeatedly removing/re-adding a hardware device would leave stale listener closures registered forever.
- **`NameError` risk in `channel_card.py`**: the hardware listener callback used `GLib.idle_add(...)` but `GLib` was never imported in the file, which would have raised `NameError` at runtime whenever the hardware sync callback fired.
- **Orphaned config `.tmp` files**: `ConfigManager.save_now()` now cleans up the temporary file if the atomic write fails partway through, instead of leaving it behind.
- **Unused dead import**: removed an unused `LEDColorButton` import from `device_settings.py` (it was never instantiated there).

### Internal / Maintenance
- Full audit of the codebase for dead code, duplicate logic, and UI/IO performance issues; most flagged concerns (40 FPS tick loop, grid rebuild cost, CSS provider recreation, subprocess polling frequency, signal-handler-in-rebuild-loop) were verified as already correctly implemented and did not require changes.
- All changes verified via the full audio invariant regression suite (73 tests passed, 2 skipped) and a full-file `get_errors` sweep after each change.

## [0.0.2.5] - 2026-09-02

### Changed
- Improved PipeWire defaults handling and sidebar controls.
- Synchronized mix defaults and header controls to stay consistent after external changes.
- Persisted default input/output device selection across reboots.

### Added
- Added Wave XLR MK2 hardware support and assets.

## [0.0.2.4] - 2026-08-31

### Added
- System default mix controls.
- Zero-bleed metering improvements.

### Fixed
- Port sanitization for mix nodes.
- Restored Audio/Source/Virtual properties for source mix nodes to fix missing input ports.
- Implemented unassigned app fallback routing and submix front-right link verification.

### Changed
- General UI performance optimizations.
