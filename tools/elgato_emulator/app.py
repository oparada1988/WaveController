#!/usr/bin/env python3
"""
Standalone Elgato Wave Hardware Simulator (GTK4 / Libadwaita + Headless CLI)
============================================================================
Lets developers test all 9 Elgato Wave / Stream Deck + XLR Dock models against
a completely sandboxed WaveController instance without touching live PipeWire
routing, live `~/.config/WaveController`, or any real connected USB hardware.

Usage:
    python3 tools/elgato_emulator/app.py
    python3 tools/elgato_emulator/app.py --model wave3_mk2 --fw 1.0.15
    python3 tools/elgato_emulator/app.py --headless --model wave_xlr_pro
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.elgato_emulator.protocol_sim import (
    DEFAULT_FIRMWARES,
    ElgatoProtocolSimulator,
    PROFILES_BY_KEY,
)
from tools.elgato_emulator.server import DEFAULT_EMU_SOCK, ElgatoEmulatorServer
from wavecontroller.engine.elgato_wave import ELGATO_PROFILES
from wavecontroller.engine.usb_hardware import compact_bus_label


def build_sandbox_config(sim: ElgatoProtocolSimulator, cfg_dir: str) -> str:
    """Seeds an isolated WaveController config.json pre-tracking the emulated Elgato model."""
    os.makedirs(cfg_dir, exist_ok=True)
    bus_id = sim.get_device_bus_id()
    disp = f"Elgato {sim.profile.display_name}"
    pw_objs = sim.get_pw_dump_objects()
    src_nodes = [
        o["info"]["props"]
        for o in pw_objs
        if o.get("type") == "PipeWire:Interface:Node" and o["info"]["props"].get("media.class") == "Audio/Source"
    ]
    sink_nodes = [
        o["info"]["props"]
        for o in pw_objs
        if o.get("type") == "PipeWire:Interface:Node" and o["info"]["props"].get("media.class") == "Audio/Sink"
    ]
    short_card = disp[7:].strip() if disp.lower().startswith("elgato ") else disp
    if len(src_nodes) > 1:
        first_in = src_nodes[0]
        mic_ch_name = disp
        mic_ch_subtitle = compact_bus_label(first_in.get("node.nick") or "Input 1")
        mic_assigned = [first_in["node.name"], first_in.get("node.description") or f"{disp} — {first_in.get('node.nick', 'Input 1')}"]
    else:
        mic_ch_name = disp
        mic_ch_subtitle = ""
        mic_assigned = [disp, bus_id]

    if len(sink_nodes) > 1:
        first_out = sink_nodes[0]
        personal_target = first_out["node.name"]
        out_compact = compact_bus_label(first_out.get("node.nick") or "HP 1")
        personal_sub = f"{short_card} • {out_compact}"
    else:
        personal_target = bus_id
        personal_sub = disp

    mic_channel_entry = {
        "id": "mic",
        "name": mic_ch_name,
        "type": "source",
        "icon": sim.profile.symbolic_icon,
        "default_vol": 80,
        "sync_meter": False,
    }
    if mic_ch_subtitle:
        mic_channel_entry["subtitle"] = mic_ch_subtitle

    cfg = {
        "version": 1,
        "first_run_completed": True,
        "auto_update_check": False,
        "tracked_devices": [bus_id],
        "primary_device_key": bus_id,
        "default_input_device": bus_id,
        "default_output_device": bus_id,
        "channels": [mic_channel_entry],
        "mixes": [
            {
                "id": "personal_mix",
                "name": "Personal Mix",
                "subtitle": personal_sub,
                "icon": "personal-symbolic",
                "color": "#3db356",
                "type": "sink",
                "target_device": personal_target,
            }
        ],
        "assigned_apps": {"mic": mic_assigned},
        "system_defaults_enabled": False,
        "hardware_settings": {
            "gain_db": int(round(sim.get_decoded_state().get("gain_db", 40))),
            "phantom_power": False,
            "clipguard": True,
            "low_cut": "80Hz",
            "headphone_volume": 70,
            "monitor_mix": 50,
            "low_impedance": False,
            "exclusive_mic_lock": True,
            "exclusive_output_lock": True,
        },
    }
    cfg_file = os.path.join(cfg_dir, "config.json")
    with open(cfg_file, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp, indent=2)
    return cfg_file


def _run_headless(model_key: str, fw_version: Optional[str], sock_path: str) -> int:
    sim = ElgatoProtocolSimulator(profile_key=model_key, fw_version=fw_version)
    srv = ElgatoEmulatorServer(sim, sock_path=sock_path)
    srv.start()
    st = sim.get_decoded_state()
    print(
        f"[ElgatoEmulator] Listening on {sock_path} — "
        f"Elgato {st['display_name']} ({st['vid']}:{st['pid']}, protocol={st['protocol']}, FW {st['fw_version']})"
    )
    print(
        f"[ElgatoEmulator] Launch sandboxed WaveController with:\n"
        f"  WAVECONTROLLER_EMU_SOCK={sock_path} WAVECONTROLLER_EMU_SANDBOX=1 "
        f"WAVECONTROLLER_DISABLE_NATIVE_PW_CONTROL=1 WAVECONTROLLER_CONFIG_DIR=/tmp/wc-emu-cfg "
        f"python3 \"{REPO_ROOT / 'main.py'}\""
    )
    stop_flag = False

    def _handle_sig(_signum, _frame):
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)
    try:
        while not stop_flag:
            time.sleep(0.25)
    finally:
        srv.stop()
    return 0


def _run_gui(model_key: str, fw_version: Optional[str], sock_path: str) -> int:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    class ElgatoSimulatorWindow(Adw.ApplicationWindow):
        def __init__(self, app: Adw.Application, sim: ElgatoProtocolSimulator, srv: ElgatoEmulatorServer):
            super().__init__(application=app, title="Elgato Wave Hardware Simulator")
            self.sim = sim
            self.srv = srv
            self._syncing_ui = False
            self._wc_proc: Optional[subprocess.Popen] = None
            self._wc_cfg_dir: Optional[str] = None
            self._last_traffic_count = -1

            self.set_default_size(860, 760)
            self.connect("close-request", self._on_close_request)

            # Register repo symbolic icons so device icons render cleanly
            display = Gdk.Display.get_default()
            if display:
                theme = Gtk.IconTheme.get_for_display(display)
                icons_dir = str(REPO_ROOT / "assets" / "icons")
                if os.path.isdir(icons_dir):
                    theme.add_search_path(icons_dir)

            toolbar_view = Adw.ToolbarView()
            header = Adw.HeaderBar()

            self.launch_btn = Gtk.Button(label="Launch Sandboxed WaveController")
            self.launch_btn.add_css_class("suggested-action")
            self.launch_btn.connect("clicked", self._on_toggle_sandbox_wc)
            header.pack_end(self.launch_btn)

            fixture_menu_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            export_btn = Gtk.Button(label="Export Fixture")
            export_btn.add_css_class("flat")
            export_btn.set_tooltip_text("Save current raw USB register banks to JSON fixture")
            export_btn.connect("clicked", self._on_export_fixture)
            fixture_menu_box.append(export_btn)

            import_btn = Gtk.Button(label="Load Fixture")
            import_btn.add_css_class("flat")
            import_btn.set_tooltip_text("Load a saved JSON register capture")
            import_btn.connect("clicked", self._on_import_fixture)
            fixture_menu_box.append(import_btn)
            header.pack_start(fixture_menu_box)

            toolbar_view.add_top_bar(header)

            self.toast_overlay = Adw.ToastOverlay()
            scrolled = Gtk.ScrolledWindow()
            scrolled.set_vexpand(True)
            scrolled.set_hexpand(True)

            page = Adw.PreferencesPage()

            # Group 1: Emulated Hardware Selection & USB Lifecycle
            grp_hw = Adw.PreferencesGroup(
                title="Emulated Elgato Silicon",
                description=f"Unix RPC socket: {self.srv.sock_path}",
            )

            self._model_profiles = list(ELGATO_PROFILES)
            model_labels = [
                f"Elgato {p.display_name}  (0x{p.pid:04X} • {'MK.2 Wave FX' if p.protocol == 'mk2_wavefx' else 'Gen 1 UAC'})"
                for p in self._model_profiles
            ]
            self.model_row = Adw.ComboRow(title="Hardware Model", subtitle="Select any supported Elgato Wave / XLR Dock")
            self.model_row.set_model(Gtk.StringList.new(model_labels))
            init_idx = next((i for i, p in enumerate(self._model_profiles) if p.key == self.sim.profile.key), 0)
            self.model_row.set_selected(init_idx)
            self.model_row.connect("notify::selected", self._on_model_selected)
            grp_hw.add(self.model_row)

            self._fw_options = ["1.0.15", "1.0.0", "1.3.2", "1.2.2", "1.0.10", "1.0.4"]
            self.fw_row = Adw.ComboRow(
                title="Simulated Firmware Version",
                subtitle="1.0.15 uses MK.2 limiter_mode (0x0203); 1.0.0 uses legacy bank (0x0103)",
            )
            self.fw_row.set_model(Gtk.StringList.new(self._fw_options))
            self.fw_row.connect("notify::selected", self._on_fw_selected)
            grp_hw.add(self.fw_row)

            self.plugged_row = Adw.SwitchRow(
                title="USB Cable Plugged In",
                subtitle="Toggle OFF to simulate USB disconnect (-4 LIBUSB_ERROR_NO_DEVICE)",
            )
            self.plugged_row.set_active(True)
            self.plugged_row.connect("notify::active", lambda r, *_: self._apply_sim_control("plugged", r.get_active()))
            grp_hw.add(self.plugged_row)

            self.ident_row = Adw.ActionRow(title="Active Hardware Identity", subtitle="")
            self.icon_preview = Gtk.Image.new_from_icon_name(self.sim.profile.symbolic_icon)
            self.icon_preview.set_pixel_size(28)
            self.ident_row.add_prefix(self.icon_preview)
            reset_btn = Gtk.Button(label="Simulate USB Reset")
            reset_btn.set_valign(Gtk.Align.CENTER)
            reset_btn.connect("clicked", lambda *_: (self.sim.simulate_usb_reset(), self._toast("Simulated USB reset")))
            self.ident_row.add_suffix(reset_btn)
            grp_hw.add(self.ident_row)

            page.add(grp_hw)

            # Group 2: Physical Front-Panel Controls (Rotary Dial, Mute, Mic Signal)
            grp_panel = Adw.PreferencesGroup(
                title="Physical Front-Panel Controls",
                description="Changes write directly into raw USB registers — WaveController polls them at 40 Hz",
            )

            self._active_input_idx = 0
            self.input_ch_row = Adw.ComboRow(
                title="Active XLR Input Channel",
                subtitle="Select which independent XLR preamp bank to inspect & control",
            )
            self.input_ch_row.set_model(Gtk.StringList.new(["Input 1 — Microphone 1 (XLR)", "Input 2 — Microphone 2 (XLR)"]))
            self.input_ch_row.set_selected(0)
            self.input_ch_row.connect("notify::selected", self._on_input_ch_selected)
            grp_panel.add(self.input_ch_row)

            self.gain_row = Adw.ActionRow(title="Rotary Dial: Preamp Gain", subtitle="0 dB")
            self.gain_adj = Gtk.Adjustment(value=40, lower=0, upper=80, step_increment=1, page_increment=5)
            self.gain_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.gain_adj)
            self.gain_scale.set_size_request(220, -1)
            self.gain_scale.set_valign(Gtk.Align.CENTER)
            self.gain_scale.connect("value-changed", lambda s: self._apply_sim_control("gain_db", int(round(s.get_value()))))
            self.gain_row.add_suffix(self.gain_scale)
            grp_panel.add(self.gain_row)

            self.hp_row = Adw.ActionRow(title="Rotary Dial: Headphone Volume", subtitle="70%")
            self.hp_adj = Gtk.Adjustment(value=70, lower=0, upper=100, step_increment=1, page_increment=5)
            self.hp_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.hp_adj)
            self.hp_scale.set_size_request(220, -1)
            self.hp_scale.set_valign(Gtk.Align.CENTER)
            self.hp_scale.connect("value-changed", lambda s: self._apply_sim_control("hp_volume_pct", int(round(s.get_value()))))
            self.hp_row.add_suffix(self.hp_scale)
            grp_panel.add(self.hp_row)

            self.mix_row = Adw.ActionRow(title="Rotary Dial: Monitor Mix (Mic ↔ PC)", subtitle="50%")
            self.mix_adj = Gtk.Adjustment(value=50, lower=0, upper=100, step_increment=1, page_increment=5)
            self.mix_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.mix_adj)
            self.mix_scale.set_size_request(220, -1)
            self.mix_scale.set_valign(Gtk.Align.CENTER)
            self.mix_scale.connect("value-changed", lambda s: self._apply_sim_control("monitor_mix_pct", int(round(s.get_value()))))
            self.mix_row.add_suffix(self.mix_scale)
            grp_panel.add(self.mix_row)

            self._dial_modes = ["gain", "voice_tune", "hp", "mix"]
            self.dial_mode_row = Adw.ComboRow(title="Rotary Knob Active Mode", subtitle="Click knob to cycle Gain / Voice Tune / Headphone / Mix")
            self.dial_mode_row.set_model(Gtk.StringList.new(["Gain", "Voice Tune", "Headphone", "Monitor Mix"]))
            self.dial_mode_row.connect(
                "notify::selected",
                lambda r, *_: self._apply_sim_control("dial_mode", self._dial_modes[r.get_selected()])
                if 0 <= r.get_selected() < len(self._dial_modes) else None,
            )
            grp_panel.add(self.dial_mode_row)

            self.mute_row = Adw.SwitchRow(title="Capacitive Touch Mute", subtitle="Tap top mute sensor on hardware")
            self.mute_row.connect("notify::active", lambda r, *_: self._apply_sim_control("mute", r.get_active()))
            grp_panel.add(self.mute_row)

            self.sim_vu_row = Adw.ActionRow(
                title="Simulated Vocal Input Level",
                subtitle="Drives Vocal Input Signal VU meter in sandboxed WaveController",
            )
            self.sim_vu_adj = Gtk.Adjustment(value=0, lower=0, upper=100, step_increment=1, page_increment=10)
            self.sim_vu_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.sim_vu_adj)
            self.sim_vu_scale.set_size_request(220, -1)
            self.sim_vu_scale.set_valign(Gtk.Align.CENTER)
            self.sim_vu_scale.connect("value-changed", lambda s: self._apply_sim_control("sim_mic_peak", s.get_value() / 100.0))
            self.sim_vu_row.add_suffix(self.sim_vu_scale)
            grp_panel.add(self.sim_vu_row)

            page.add(grp_panel)

            # Group 3: Hardware Features & Wave FX DSP
            grp_dsp = Adw.PreferencesGroup(title="Hardware Switches &amp; Onboard Wave FX DSP")

            self.phantom_row = Adw.SwitchRow(title="48V Phantom Power", subtitle="XLR interfaces only")
            self.phantom_row.connect("notify::active", lambda r, *_: self._apply_sim_control("phantom_power", r.get_active()))
            grp_dsp.add(self.phantom_row)

            self.clip_row = Adw.SwitchRow(title="Clipguard Protection", subtitle="Dual-stage hardware limiter")
            self.clip_row.connect("notify::active", lambda r, *_: self._apply_sim_control("clipguard", r.get_active()))
            grp_dsp.add(self.clip_row)

            self._lc_modes = ["Off", "80Hz", "120Hz"]
            self.low_cut_row = Adw.ComboRow(title="Low-Cut Filter", subtitle="Hardware high-pass filter")
            self.low_cut_row.set_model(Gtk.StringList.new(["Off", "80 Hz", "120 Hz"]))
            self.low_cut_row.connect(
                "notify::selected",
                lambda r, *_: self._apply_sim_control("low_cut", self._lc_modes[r.get_selected()])
                if 0 <= r.get_selected() < len(self._lc_modes) else None,
            )
            grp_dsp.add(self.low_cut_row)

            self.low_z_row = Adw.SwitchRow(title="Low-Impedance Headphone Mode (IEM)", subtitle="Wave XLR / XLR Dock models")
            self.low_z_row.connect("notify::active", lambda r, *_: self._apply_sim_control("low_impedance", r.get_active()))
            grp_dsp.add(self.low_z_row)

            self.exp_row = Adw.SwitchRow(title="Wave FX Expander", subtitle="MK.2 / Wave FX onboard noise gate")
            self.exp_row.connect("notify::active", lambda r, *_: self._apply_sim_control("expander", r.get_active()))
            grp_dsp.add(self.exp_row)

            self.vt_row = Adw.SwitchRow(title="Wave FX Voice Tune", subtitle="MK.2 / Wave FX onboard vocal tone")
            self.vt_row.connect("notify::active", lambda r, *_: self._apply_sim_control("voice_tune", r.get_active()))
            grp_dsp.add(self.vt_row)

            self.cmp_row = Adw.SwitchRow(title="Wave FX Compressor", subtitle="MK.2 / Wave FX onboard dynamics")
            self.cmp_row.connect("notify::active", lambda r, *_: self._apply_sim_control("compressor", r.get_active()))
            grp_dsp.add(self.cmp_row)

            self.eq_row = Adw.SwitchRow(title="Wave FX 4-Band Parametric EQ", subtitle="MK.2 / Wave FX onboard EQ")
            self.eq_row.connect("notify::active", lambda r, *_: self._apply_sim_control("hw_eq_enabled", r.get_active()))
            grp_dsp.add(self.eq_row)

            self.ring_row = Adw.ActionRow(title="LED Ring Color (Readback)", subtitle="#FFFFFF")
            grp_dsp.add(self.ring_row)

            page.add(grp_dsp)

            # Group 4: Live Raw USB Register Hex & Traffic Log
            grp_debug = Adw.PreferencesGroup(title="Live USB Register Banks &amp; Control Transfer Log")

            self.hex_view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            self.hex_view.set_size_request(-1, 120)
            hex_frame = Gtk.Frame(child=self.hex_view)
            grp_debug.add(hex_frame)

            self.log_view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE)
            log_scroll = Gtk.ScrolledWindow(child=self.log_view)
            log_scroll.set_size_request(-1, 150)
            log_frame = Gtk.Frame(child=log_scroll)
            grp_debug.add(log_frame)

            page.add(grp_debug)

            scrolled.set_child(page)
            self.toast_overlay.set_child(scrolled)
            toolbar_view.set_content(self.toast_overlay)
            self.set_content(toolbar_view)

            self.sim.add_listener(lambda: GLib.idle_add(self._refresh_from_sim))
            self._refresh_from_sim()
            self._tick_id = GLib.timeout_add(250, self._on_periodic_refresh)

        def _toast(self, msg: str):
            self.toast_overlay.add_toast(Adw.Toast.new(msg))

        def _apply_sim_control(self, control: str, value):
            if self._syncing_ui:
                return
            self.sim.set_control(control, value, input_idx=getattr(self, "_active_input_idx", 0))

        def _on_input_ch_selected(self, row, *_args):
            if self._syncing_ui:
                return
            self._active_input_idx = max(0, int(row.get_selected()))
            self._refresh_from_sim()

        def _on_model_selected(self, row, *_args):
            if self._syncing_ui:
                return
            idx = row.get_selected()
            if 0 <= idx < len(self._model_profiles):
                prof = self._model_profiles[idx]
                self._active_input_idx = 0
                self.sim.select_model(prof.key)
                self._refresh_from_sim()
                self._toast(f"Switched silicon to Elgato {prof.display_name}")

        def _on_fw_selected(self, row, *_args):
            if self._syncing_ui:
                return
            idx = row.get_selected()
            if 0 <= idx < len(self._fw_options):
                self.sim.set_firmware_version(self._fw_options[idx])
                self._refresh_from_sim()

        def _refresh_from_sim(self) -> bool:
            num_inputs = max(1, int(getattr(self.sim.profile, "input_channels", 1)))
            if getattr(self, "_active_input_idx", 0) >= num_inputs:
                self._active_input_idx = 0
            st = self.sim.get_decoded_state(input_idx=getattr(self, "_active_input_idx", 0))
            caps = st.get("capabilities") or {}
            self._syncing_ui = True
            try:
                self.input_ch_row.set_visible(num_inputs > 1)
                if num_inputs > 1:
                    self.input_ch_row.set_selected(self._active_input_idx)
                    ch_tag = f" (Input {self._active_input_idx + 1})"
                else:
                    ch_tag = ""
                self.phantom_row.set_title(f"48V Phantom Power{ch_tag}")
                self.icon_preview.set_from_icon_name(self.sim.profile.symbolic_icon)
                in_buses = caps.get("input_bus_labels") or []
                out_buses = caps.get("output_bus_labels") or []
                io_note = f" • {len(in_buses)} In / {len(out_buses)} Out" if (len(in_buses) > 1 or len(out_buses) > 1) else ""
                sr_note = f" • {caps.get('sample_rate_spec')}" if caps.get("sample_rate_spec") else ""
                self.ident_row.set_subtitle(
                    f"{st['vid']}:{st['pid']} • {st['protocol']} • wIndex {st['windex']} • FW v{st['fw_version']}{sr_note}{io_note}"
                )
                if st["fw_version"] in self._fw_options:
                    self.fw_row.set_selected(self._fw_options.index(st["fw_version"]))

                self.plugged_row.set_active(bool(st["plugged"]))

                gain_max = int(round(float(caps.get("gain_max_db", 75))))
                self.gain_adj.set_upper(gain_max)
                self.gain_adj.set_value(float(st["gain_db"]))
                self.gain_row.set_title(f"Rotary Dial: Preamp Gain (0–{gain_max} dB)")
                self.gain_row.set_subtitle(f"{st['gain_db']} dB")

                self.hp_adj.set_value(int(st["hp_volume_pct"]))
                self.hp_row.set_subtitle(f"{st['hp_volume_pct']}%")

                has_mix = bool(caps.get("has_monitor_mix", True))
                self.mix_row.set_visible(has_mix)
                self.mix_adj.set_value(int(st["monitor_mix_pct"]))
                self.mix_row.set_subtitle(f"{st['monitor_mix_pct']}%")

                self.dial_mode_row.set_visible(bool(caps.get("has_dial_modes", False)))
                if st.get("dial_mode") in self._dial_modes:
                    self.dial_mode_row.set_selected(self._dial_modes.index(st["dial_mode"]))

                self.mute_row.set_active(bool(st["mute"]))

                self.phantom_row.set_visible(bool(caps.get("has_phantom", False)))
                self.phantom_row.set_active(bool(st["phantom_power"]))

                self.clip_row.set_visible(bool(caps.get("has_clipguard", False)))
                self.clip_row.set_active(bool(st["clipguard"]))

                self.low_cut_row.set_visible(bool(caps.get("has_low_cut", False)))
                lc_str = str(st.get("low_cut", "Off"))
                self.low_cut_row.set_selected(1 if lc_str == "80Hz" else (2 if lc_str == "120Hz" else 0))

                self.low_z_row.set_visible(bool(caps.get("has_low_z", False)))
                self.low_z_row.set_active(bool(st["low_impedance"]))

                has_fx = bool(caps.get("has_wave_fx_dsp", False))
                self.exp_row.set_visible(has_fx)
                self.exp_row.set_active(bool(st["expander"]))
                self.vt_row.set_visible(has_fx)
                self.vt_row.set_active(bool(st["voice_tune"]))
                self.cmp_row.set_visible(has_fx)
                self.cmp_row.set_active(bool(st["compressor"]))
                self.eq_row.set_visible(has_fx)
                self.eq_row.set_active(bool(st["hw_eq_enabled"]))

                self.ring_row.set_visible(bool(caps.get("has_rgb_led", False)))
                if caps.get("has_led_brightness", False):
                    self.ring_row.set_subtitle(
                        f"Active Ring: {st.get('ring_color', '#FFFFFF')} • Outer: {st.get('led_brightness_pct', 100)}% • Inner: {st.get('led_inner_brightness_pct', 100)}%"
                    )
                else:
                    self.ring_row.set_subtitle(f"Active Ring Hex: {st.get('ring_color', '#FFFFFF')}")

                banks_text = "\n".join(f"{k}: {v}" for k, v in (st.get("raw_banks") or {}).items())
                self.hex_view.get_buffer().set_text(banks_text)
            finally:
                self._syncing_ui = False
            self._refresh_traffic_log()
            return False

        def _refresh_traffic_log(self):
            entries = list(self.sim.traffic_log)[-40:]
            if len(entries) == self._last_traffic_count and entries:
                return
            self._last_traffic_count = len(entries)
            lines = [
                f"{e['ts']} [{e['dir']:5s}] rt={e['rt']} req={e['req']} wVal={e['wvalue']} wIdx={e['windex']} ret={e['ret']:3d}  {e['hex']}"
                for e in reversed(entries)
            ]
            self.log_view.get_buffer().set_text("\n".join(lines))

        def _on_periodic_refresh(self) -> bool:
            if self._wc_proc is not None and self._wc_proc.poll() is not None:
                self._wc_proc = None
                self.launch_btn.set_label("Launch Sandboxed WaveController")
                self.launch_btn.add_css_class("suggested-action")
                self.launch_btn.remove_css_class("destructive-action")
            self._refresh_traffic_log()
            return True

        def _on_toggle_sandbox_wc(self, _btn):
            if self._wc_proc is not None and self._wc_proc.poll() is None:
                self._stop_sandbox_wc()
                self._toast("Stopped sandboxed WaveController")
                return

            self._cleanup_sandbox_dir()
            self._wc_cfg_dir = tempfile.mkdtemp(prefix="wavecontroller-emu-cfg-")
            build_sandbox_config(self.sim, self._wc_cfg_dir)

            env = dict(os.environ)
            env["WAVECONTROLLER_EMU_SOCK"] = self.srv.sock_path
            env["WAVECONTROLLER_EMU_SANDBOX"] = "1"
            env["WAVECONTROLLER_CONFIG_DIR"] = self._wc_cfg_dir
            env["WAVECONTROLLER_DISABLE_NATIVE_PW_CONTROL"] = "1"

            self._wc_proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "main.py")],
                cwd=str(REPO_ROOT),
                env=env,
            )
            self.launch_btn.set_label("Stop Sandboxed WaveController")
            self.launch_btn.remove_css_class("suggested-action")
            self.launch_btn.add_css_class("destructive-action")
            self._toast(f"Launched sandboxed WaveController for Elgato {self.sim.profile.display_name}")

        def _stop_sandbox_wc(self):
            proc = self._wc_proc
            self._wc_proc = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            self._cleanup_sandbox_dir()
            self.launch_btn.set_label("Launch Sandboxed WaveController")
            self.launch_btn.add_css_class("suggested-action")
            self.launch_btn.remove_css_class("destructive-action")

        def _cleanup_sandbox_dir(self):
            if self._wc_cfg_dir and os.path.isdir(self._wc_cfg_dir):
                shutil.rmtree(self._wc_cfg_dir, ignore_errors=True)
            self._wc_cfg_dir = None

        def _on_export_fixture(self, _btn):
            fixtures_dir = REPO_ROOT / "tools" / "elgato_emulator" / "fixtures"
            fixtures_dir.mkdir(parents=True, exist_ok=True)
            out_path = fixtures_dir / f"{self.sim.profile.key}_fw{self.sim.fw_tuple[0]}_{self.sim.fw_tuple[1]}_{self.sim.fw_tuple[2]}.json"
            with open(out_path, "w", encoding="utf-8") as fp:
                json.dump(self.sim.export_fixture(), fp, indent=2)
            self._toast(f"Saved fixture: {out_path.name}")

        def _on_import_fixture(self, _btn):
            dlg = Gtk.FileDialog(title="Load Elgato Register Fixture (JSON)")
            fixtures_dir = REPO_ROOT / "tools" / "elgato_emulator" / "fixtures"
            if fixtures_dir.is_dir():
                dlg.set_initial_folder(Gio.File.new_for_path(str(fixtures_dir)))

            def _on_chosen(d, res):
                try:
                    gfile = d.open_finish(res)
                    if not gfile:
                        return
                    path = gfile.get_path()
                    with open(path, "r", encoding="utf-8") as fp:
                        data = json.load(fp)
                    if self.sim.load_fixture(data):
                        idx = next((i for i, p in enumerate(self._model_profiles) if p.key == self.sim.profile.key), 0)
                        self._syncing_ui = True
                        self.model_row.set_selected(idx)
                        self._syncing_ui = False
                        self._refresh_from_sim()
                        self._toast(f"Loaded fixture: {os.path.basename(path)}")
                    else:
                        self._toast("Invalid fixture file")
                except Exception:
                    pass

            dlg.open(self, None, _on_chosen)

        def _on_close_request(self, *_args) -> bool:
            if getattr(self, "_tick_id", None) is not None:
                GLib.source_remove(self._tick_id)
                self._tick_id = None
            self._stop_sandbox_wc()
            self.srv.stop()
            return False

    class ElgatoSimulatorApp(Adw.Application):
        def __init__(self):
            super().__init__(
                application_id="com.oparada.WaveController.ElgatoSimulator",
                flags=Gio.ApplicationFlags.NON_UNIQUE,
            )
            self.sim = ElgatoProtocolSimulator(profile_key=model_key, fw_version=fw_version)
            self.srv = ElgatoEmulatorServer(self.sim, sock_path=sock_path)

        def do_activate(self):
            self.srv.start()
            win = self.props.active_window
            if not win:
                win = ElgatoSimulatorWindow(self, self.sim, self.srv)
            win.present()

    app = ElgatoSimulatorApp()
    return app.run([])


def main() -> int:
    parser = argparse.ArgumentParser(description="Standalone Elgato Wave Hardware Simulator")
    parser.add_argument(
        "--model",
        default="wave3_mk2",
        choices=sorted(PROFILES_BY_KEY.keys()),
        help="Initial Elgato Wave model to emulate",
    )
    parser.add_argument("--fw", default=None, help="Override simulated firmware version (e.g. 1.0.15 or 1.0.0)")
    parser.add_argument("--sock", default=DEFAULT_EMU_SOCK, help="Unix socket path for USB control RPC")
    parser.add_argument("--headless", action="store_true", help="Run RPC server without GTK4 UI")
    args = parser.parse_args()

    if args.headless:
        return _run_headless(args.model, args.fw, args.sock)
    return _run_gui(args.model, args.fw, args.sock)


if __name__ == "__main__":
    sys.exit(main())
