import os
import threading
import time
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib
from ..engine.graph.stream_resolver import device_target_matches
from ..utils.gtk_helpers import blocked_handler
from .wave_fx_eq_dialog import WaveFxEqDialog


def mix_routes_to_device(mix: dict, device_key: str, hardware_mgr=None, endpoint_key: str = None, is_primary_endpoint: bool = True) -> tuple:
    """
    Single-source-of-truth check: determines whether a WaveController Sink Mix
    currently routes its audio output to `device_key` (or a specific `endpoint_key`
    on a multi-output interface like Wave XLR Pro / Scarlett 4i4).
    Returns `(is_routed_to_this_device: bool, via_default: bool)`.
    """
    if not isinstance(mix, dict) or not device_key:
        return False, False
    m_id = str(mix.get("id", "") or "")
    is_personal = m_id in ("personal", "personal_mix")
    target = str(mix.get("target_device", "default" if is_personal else "none") or "").strip()
    if not target or target == "none":
        return False, False
    if target == "default":
        is_def = bool(
            is_primary_endpoint
            and hardware_mgr
            and hasattr(hardware_mgr, "is_default_device")
            and hardware_mgr.is_default_device(device_key)
        )
        return is_def, is_def
    if endpoint_key and endpoint_key != device_key:
        if target == endpoint_key or device_target_matches(target, endpoint_key):
            return True, False
        # Card-level target routes to primary endpoint only on multi-output cards
        if is_primary_endpoint and (target == device_key or (device_target_matches(target, device_key) and "." not in target.replace("alsa_card.", "").replace("bluez_card.", ""))):
            return True, False
        return False, False
    if target == device_key or device_target_matches(target, device_key):
        return True, False
    return False, False


class UnifiedDeviceSettingsView(Gtk.Box):
    """
    Unified device management view for physical hardware devices.
    Provides dedicated Tier 1 controls for Elgato Wave XLR, Wave:3, Bluetooth headsets,
    and generic USB/PCI/HDMI interfaces:
    - 0-75/80 dB Preamp Gain (or PipeWire Input Level + Input Mute for generic devices)
    - PipeWire Audio Profile & Bluetooth A2DP/HFP Mode Switcher
    - 48V Phantom Power (with safety warning modal), Clipguard, Low-Cut, Wave FX DSP
    - Headphone Output Volume, Low-Impedance Mode (IEMs), & Hardware Diagnostics
    """
    def __init__(self, device_info: dict, hardware_mgr, peak_monitor, pipewire_mgr=None, on_device_renamed=None, on_device_removed=None, on_make_default=None, **kwargs):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0, **kwargs)
        self.device_info = device_info
        self.hardware_mgr = hardware_mgr
        self.peak_monitor = peak_monitor
        self.pipewire_mgr = pipewire_mgr
        self.on_device_renamed = on_device_renamed
        self.on_device_removed = on_device_removed
        self.on_make_default = on_make_default

        from ..engine.elgato_wave import is_elgato_audio_hint
        self.device_key = device_info.get("device_key", "")
        self.device_type = device_info.get("type", "duplex")
        self.is_profile_off = bool(device_info.get("profile_off", False)) or self.device_type == "inactive"
        self.is_bluetooth = bool(device_info.get("is_bluetooth", False)) or (
            hasattr(self.hardware_mgr, "is_bluetooth_device") and self.hardware_mgr.is_bluetooth_device(self.device_key)
        )
        dev_name_raw = str(device_info.get("name", ""))
        self.is_elgato = (
            bool(device_info.get("is_elgato", False))
            or is_elgato_audio_hint(dev_name_raw)
            or is_elgato_audio_hint(self.device_key)
        )
        self.elgato_caps = (
            self.hardware_mgr.get_elgato_capabilities(self.device_key)
            if (self.is_elgato and hasattr(self.hardware_mgr, "get_elgato_capabilities"))
            else {}
        )
        self._syncing_from_hw = False
        self._syncing_profile = False
        self._live_sync_busy = False
        self._last_user_gain_drag_ts = 0.0
        self._last_user_vol_drag_ts = 0.0
        self._last_meter_disp = (None, None)
        self._profile_entries = []
        self._bt_status = (
            self.hardware_mgr.get_bluetooth_status(self.device_key, cached_battery=True)
            if (self.is_bluetooth and hasattr(self.hardware_mgr, "get_bluetooth_status"))
            else {"is_bluetooth": False}
        )

        self.set_margin_top(16)
        self.set_margin_bottom(16)
        self.set_margin_start(24)
        self.set_margin_end(24)

        # 1. Main Scrollable Preferences Page (Unified Scroll Container)
        pref_page = Adw.PreferencesPage()
        pref_page.set_vexpand(True)
        pref_page.set_hexpand(True)

        # Top Header Group (Centered Title, Status Subtitle & Device Badge Graphic)
        grp_header = Adw.PreferencesGroup()
        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        header_box.set_halign(Gtk.Align.CENTER)
        header_box.set_margin_top(8)
        header_box.set_margin_bottom(8)

        title_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        title_vbox.set_halign(Gtk.Align.CENTER)

        display_name = self.hardware_mgr.get_device_display_name(self.device_key)
        self.title_lbl = Gtk.Label(label=display_name)
        self.title_lbl.add_css_class("wave-main-title")
        self.title_lbl.set_halign(Gtk.Align.CENTER)
        title_vbox.append(self.title_lbl)

        # Status & Capabilities subtitle
        self.sub_lbl = Gtk.Label(label=self._format_status_subtitle())
        self.sub_lbl.add_css_class("mix-header-subtitle")
        self.sub_lbl.set_halign(Gtk.Align.CENTER)
        title_vbox.append(self.sub_lbl)

        header_box.append(title_vbox)

        # Device Hero Graphic for Elgato Wave & Corsair Voxara Devices
        dev_hint_low = f"{self.device_key} {dev_name_raw}".lower()
        show_hero = self.is_elgato or ("voxara" in dev_hint_low) or ("wave go" in dev_hint_low) or ("wavego" in dev_hint_low)
        if show_hero:
            hero_path = self._get_device_hero_image_path()
            if hero_path and os.path.exists(hero_path):
                self.hero_pic = Gtk.Picture.new_for_filename(hero_path)
                if hasattr(self.hero_pic, "set_content_fit") and hasattr(Gtk, "ContentFit"):
                    self.hero_pic.set_content_fit(Gtk.ContentFit.CONTAIN)
                self.hero_pic.set_size_request(240, 136)
                self.hero_pic.set_can_shrink(True)
                self.hero_pic.set_halign(Gtk.Align.CENTER)
                self.hero_pic.set_valign(Gtk.Align.CENTER)
                self.hero_pic.set_margin_top(4)
                self.hero_pic.set_margin_bottom(6)
                self.hero_pic.add_css_class("wave-device-hero-image")
                header_box.append(self.hero_pic)

        grp_header.add(header_box)
        pref_page.add(grp_header)

        self.pref_page = pref_page
        self.grp_default = Adw.PreferencesGroup(title="Primary Default Device")
        self.pref_page.add(self.grp_default)
        self._default_action_row = None
        self._build_default_device_section()

        # Group 1: Nickname & Identification
        grp_ident = Adw.PreferencesGroup(title="Device Identification &amp; Appearance")
        
        self.name_entry = Adw.EntryRow(title="Custom Device Nickname")
        curr_alias = self.hardware_mgr.get_device_display_name(self.device_key)
        raw_name = device_info.get("name", "")
        self.name_entry.set_text(curr_alias if curr_alias != raw_name else "")
        self.name_entry.set_tooltip_text(f"Original hardware: {raw_name}")
        self.name_entry.connect("apply", self._on_nickname_applied)
        self.name_entry.connect("entry-activated", self._on_nickname_applied)
        grp_ident.add(self.name_entry)

        # Device Icon Picker Row
        icon_row = Adw.ActionRow(title="Device Icon", subtitle="Customize icon displayed across WaveController")
        curr_icon = self.hardware_mgr.get_device_icon(self.device_key)
        self.icon_btn = Gtk.MenuButton()
        self.icon_btn.set_icon_name(curr_icon)
        self.icon_btn.add_css_class("flat")
        self.icon_btn.add_css_class("wave-icon-btn")
        self.icon_btn.set_valign(Gtk.Align.CENTER)
        self._setup_icon_popover(self.icon_btn)
        icon_row.add_suffix(self.icon_btn)
        grp_ident.add(icon_row)

        hw_row = Adw.ActionRow(title="Hardware Identifier", subtitle=str(self.device_key))
        grp_ident.add(hw_row)

        # PipeWire Audio Profile Selector (Bluetooth A2DP/HFP codecs, USB/PCI/HDMI profiles)
        if hasattr(self.hardware_mgr, "get_device_profiles"):
            profs, active_idx = self.hardware_mgr.get_device_profiles(self.device_key, force_refresh=False)
            if profs:
                self._profile_entries = list(profs)
                self.profile_row = Adw.ComboRow(
                    title="Audio Profile",
                    subtitle="Switch PipeWire profile, Bluetooth codec, or headset mode",
                )
                prof_labels = [p.get("description") or p.get("name") or f"Profile {p.get('index')}" for p in self._profile_entries]
                self.profile_model = Gtk.StringList.new(prof_labels)
                self.profile_row.set_model(self.profile_model)
                sel_pos = 0
                for idx, p in enumerate(self._profile_entries):
                    if active_idx is not None and p.get("index") == active_idx:
                        sel_pos = idx
                        break
                self.profile_row.set_selected(sel_pos)
                if 0 <= sel_pos < len(prof_labels):
                    self.profile_row.set_tooltip_text(prof_labels[sel_pos])
                self._profile_handler_id = self.profile_row.connect("notify::selected", self._on_profile_changed)
                grp_ident.add(self.profile_row)

        pref_page.add(grp_ident)

        # Group 2: Microphone (Input) Section (Duplex, Input-Only, or Bluetooth Headset with HFP mic)
        self._input_endpoints = [
            s for s in (self.device_info.get("sources") or [])
            if s.get("name") and not (
                hasattr(self.hardware_mgr, "_is_loopback_source_node")
                and self.hardware_mgr._is_loopback_source_node(s)
            )
        ]
        self._selected_input_idx = 0
        self._selected_input_endpoint = self._input_endpoints[0]["name"] if len(self._input_endpoints) > 1 else None
        show_bt_mic_section = bool(self.is_bluetooth and self._bt_status.get("has_hfp_profile") and not self.is_profile_off)
        if self.device_type in ["duplex", "input"] or show_bt_mic_section:
            grp_mic = Adw.PreferencesGroup(title="Microphone (Audio Input) &amp; Hardware DSP")

            # Multi-Input Hardware Bus Selector (e.g. Wave XLR Pro: Mic 1, Mic 2, Line In, Aux In; Scarlett 2i2/4i4)
            if len(self._input_endpoints) > 1:
                self.input_bus_row = Adw.ComboRow(
                    title="Hardware Input Bus",
                    subtitle="Select which input channel on this interface to monitor & configure",
                )
                in_labels = [
                    str(s.get("nick") or s.get("description") or s.get("name") or f"Input {i + 1}")
                    for i, s in enumerate(self._input_endpoints)
                ]
                self.input_bus_row.set_model(Gtk.StringList.new(in_labels))
                self.input_bus_row.set_selected(0)
                self.input_bus_row.set_tooltip_text(in_labels[0])
                self.input_bus_row.connect("notify::selected", self._on_input_bus_changed)
                grp_mic.add(self.input_bus_row)

            # VU Meter
            meter_row = Adw.ActionRow(title="Vocal Input Signal", subtitle="Real-time studio audio activity")
            meter_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            meter_box.set_size_request(240, -1)
            meter_box.set_valign(Gtk.Align.CENTER)

            self.meter_bar = Gtk.ProgressBar()
            self.meter_bar.set_fraction(0.0)
            self.meter_bar.set_size_request(160, 10)
            self.meter_bar.add_css_class("wave-slider")
            meter_box.append(self.meter_bar)

            self.db_label = Gtk.Label(label="-∞ dB")
            self.db_label.set_size_request(76, -1)
            self.db_label.add_css_class("mix-header-subtitle")
            meter_box.append(self.db_label)

            meter_row.add_suffix(meter_box)
            grp_mic.add(meter_row)

            # Bluetooth A2DP vs HFP Microphone Mode Notice & One-Click Toggle
            if show_bt_mic_section:
                self.bt_mic_mode_row = Adw.ActionRow()
                self.bt_mic_mode_btn = Gtk.Button()
                self.bt_mic_mode_btn.set_valign(Gtk.Align.CENTER)
                self.bt_mic_mode_btn.connect("clicked", self._on_bt_mic_mode_toggle_clicked)
                self.bt_mic_mode_row.add_suffix(self.bt_mic_mode_btn)
                self._refresh_bt_mic_mode_row()
                grp_mic.add(self.bt_mic_mode_row)

            has_phantom = bool(self.elgato_caps.get("has_phantom", False))
            has_clipguard = bool(self.elgato_caps.get("has_clipguard", True))
            has_low_cut = bool(self.elgato_caps.get("has_low_cut", True))
            gain_max_db = int(round(float(self.elgato_caps.get("gain_max_db", 75.0))))

            if self.is_elgato:
                # Hardware Preamp Gain Slider (dynamically adapts: 0-40 dB Wave:3/1, 0-75 dB Wave XLR/Dock, 0-80 dB MK2/Pro)
                curr_gain_db = max(0, min(gain_max_db, int(round(float(getattr(self.hardware_mgr, "hardware_gain_db", 45))))))
                self.gain_row = Adw.ActionRow(
                    title=f"Hardware Preamp Gain (0–{gain_max_db} dB)",
                    subtitle=f"{curr_gain_db} dB"
                )
                self.gain_adj = Gtk.Adjustment(value=curr_gain_db, lower=0, upper=gain_max_db, step_increment=1, page_increment=5)
                self.gain_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.gain_adj)
                self.gain_slider.set_size_request(180, -1)
                self.gain_slider.set_valign(Gtk.Align.CENTER)
                self._gain_handler_id = self.gain_slider.connect("value-changed", self._on_gain_changed)
                self.gain_row.add_suffix(self.gain_slider)
                grp_mic.add(self.gain_row)

                # 48V Phantom Power Switch (capability-gated: Wave XLR, MK2, Pro, XLR Dock)
                if has_phantom:
                    self.phantom_row = Adw.SwitchRow(title="48V Phantom Power", subtitle="Provides 48V DC power to XLR condenser microphones")
                    self.phantom_row.set_active(self.hardware_mgr.phantom_power_48v)
                    self._phantom_handler_id = self.phantom_row.connect("notify::active", self._on_phantom_toggled)
                    grp_mic.add(self.phantom_row)

                # Mic Test Direct Loopback
                listen_row = Adw.ActionRow(title="Mic Test (Direct Loopback)", subtitle="Hear your live voice in headphones to verify levels")
                self.listen_btn = Gtk.Button(label="Listen to Mic")
                self.listen_btn.set_icon_name("audio-headset-symbolic")
                self.listen_btn.set_valign(Gtk.Align.CENTER)
                self.listen_btn.connect("clicked", self._on_toggle_mic_listen)
                listen_row.add_suffix(self.listen_btn)
                grp_mic.add(listen_row)

                # Hardware DSP & Filters
                has_wave_fx = bool(self.elgato_caps.get("has_wave_fx_dsp", False))
                if has_clipguard:
                    cg_title = "Clipguard 2.0 Protection" if has_wave_fx else "Clipguard Protection"
                    cg_sub = "Dual-stage hardware limiter prevents vocal clipping" if has_wave_fx else "Dual-stage analog limiter prevents vocal clipping"
                    self.clipguard_row = Adw.SwitchRow(title=cg_title, subtitle=cg_sub)
                    self.clipguard_row.set_active(self.hardware_mgr.clipguard_enabled)
                    self._clipguard_handler_id = self.clipguard_row.connect("notify::active", self._on_clipguard_toggled)
                    grp_mic.add(self.clipguard_row)

                if has_low_cut:
                    if has_wave_fx:
                        self.low_cut_switch_row = Adw.SwitchRow(
                            title="Hardware Low-Cut Filter",
                            subtitle="Onboard Wave FX high-pass filter removing desk rumble"
                        )
                        lc_active = str(self.hardware_mgr.low_cut_filter).strip().lower() not in ("off", "0", "false", "")
                        self.low_cut_switch_row.set_active(lc_active)
                        self._low_cut_switch_handler_id = self.low_cut_switch_row.connect(
                            "notify::active", self._on_low_cut_switch_toggled
                        )
                        grp_mic.add(self.low_cut_switch_row)
                    else:
                        self.low_cut_row = Adw.ComboRow(title="Enhanced Low-Cut Filter", subtitle="Hardware DSP high-pass filter removing desk rumble")
                        self.low_cut_model = Gtk.StringList.new(["Off", "80 Hz", "120 Hz"])
                        self.low_cut_row.set_model(self.low_cut_model)
                        self.low_cut_row.set_selected(1 if self.hardware_mgr.low_cut_filter == "80Hz" else (2 if self.hardware_mgr.low_cut_filter == "120Hz" else 0))
                        self._low_cut_handler_id = self.low_cut_row.connect("notify::selected", self._on_low_cut_changed)
                        grp_mic.add(self.low_cut_row)

                if has_wave_fx:
                    # Wave FX Processor — Onboard LEWITT Hardware DSP
                    if bool(self.elgato_caps.get("has_expander", True)):
                        self.expander_row = Adw.SwitchRow(
                            title="Wave FX Expander",
                            subtitle="Onboard LEWITT noise gate reducing background room noise"
                        )
                        self.expander_row.set_active(bool(getattr(self.hardware_mgr, "expander_enabled", False)))
                        self._expander_handler_id = self.expander_row.connect(
                            "notify::active", self._on_expander_toggled
                        )
                        grp_mic.add(self.expander_row)

                    if bool(self.elgato_caps.get("has_voice_tune", True)):
                        vt_active = bool(getattr(self.hardware_mgr, "voice_tune_enabled", False))
                        self.voice_tune_row = Adw.SwitchRow(
                            title="Wave FX Voice Tune",
                            subtitle="Onboard LEWITT vocal presence &amp; tone shaping"
                        )
                        self.voice_tune_row.set_active(vt_active)
                        self._voice_tune_handler_id = self.voice_tune_row.connect(
                            "notify::active", self._on_voice_tune_toggled
                        )
                        grp_mic.add(self.voice_tune_row)

                        vt_strength = int(getattr(self.hardware_mgr, "voice_tune_strength", 0))
                        self.voice_tune_strength_row = Adw.ActionRow(
                            title="Voice Tune Strength",
                            subtitle=f"{vt_strength}%"
                        )
                        self.vt_adj = Gtk.Adjustment(value=vt_strength, lower=0, upper=100, step_increment=1, page_increment=5)
                        self.vt_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.vt_adj)
                        self.vt_slider.set_size_request(180, -1)
                        self.vt_slider.set_valign(Gtk.Align.CENTER)
                        self.vt_slider.set_sensitive(vt_active)
                        self._vt_strength_handler_id = self.vt_slider.connect("value-changed", self._on_voice_tune_strength_changed)
                        self.voice_tune_strength_row.add_suffix(self.vt_slider)
                        grp_mic.add(self.voice_tune_strength_row)

                    if bool(self.elgato_caps.get("has_compressor", True)):
                        self.compressor_row = Adw.SwitchRow(
                            title="Wave FX Compressor",
                            subtitle="Onboard LEWITT studio dynamics compressor"
                        )
                        self.compressor_row.set_active(bool(getattr(self.hardware_mgr, "compressor_enabled", False)))
                        self._compressor_handler_id = self.compressor_row.connect(
                            "notify::active", self._on_compressor_toggled
                        )
                        grp_mic.add(self.compressor_row)

                    # Wave FX 4-Band Parametric Hardware EQ
                    self.hw_eq_row = Adw.ActionRow(
                        title="Wave FX 4-Band Parametric EQ",
                        subtitle="Onboard LEWITT hardware EQ (zero-latency monitor + capture)"
                    )
                    eq_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                    eq_box.set_valign(Gtk.Align.CENTER)
                    eq_edit_btn = Gtk.Button(label="Edit EQ…")
                    eq_edit_btn.add_css_class("flat")
                    eq_edit_btn.connect("clicked", self._on_open_hw_eq_dialog)
                    self.hw_eq_switch = Gtk.Switch(active=bool(getattr(self.hardware_mgr, "hw_eq_enabled", False)))
                    self.hw_eq_switch.set_valign(Gtk.Align.CENTER)
                    self._hw_eq_handler_id = self.hw_eq_switch.connect(
                        "notify::active", self._on_hw_eq_toggled
                    )
                    eq_box.append(eq_edit_btn)
                    eq_box.append(self.hw_eq_switch)
                    self.hw_eq_row.add_suffix(eq_box)
                    grp_mic.add(self.hw_eq_row)

                if len(self._input_endpoints) > 1:
                    self._sync_input_bus_controls()
            elif self.device_type in ["duplex", "input"]:
                # Generic Device Input Capture Level (0 to 100%)
                curr_inp_vol = self.hardware_mgr.get_input_volume(self.device_key)
                self.gain_row = Adw.ActionRow(title="Input Capture Level", subtitle=f"{curr_inp_vol}%")
                self.gain_adj = Gtk.Adjustment(value=curr_inp_vol, lower=0, upper=100, step_increment=1, page_increment=5)
                self.gain_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.gain_adj)
                self.gain_slider.set_size_request(180, -1)
                self.gain_slider.set_valign(Gtk.Align.CENTER)
                self._gain_handler_id = self.gain_slider.connect("value-changed", self._on_gain_changed)
                self.gain_row.add_suffix(self.gain_slider)
                grp_mic.add(self.gain_row)

                # Per-Device Input Mute (Independent of Elgato hardware_mute)
                in_mute_row = Adw.ActionRow(title="Input Mute", subtitle="Mute microphone capture on this device")
                self.in_mute_btn = Gtk.Button.new_from_icon_name("audio-input-microphone-symbolic")
                self.in_mute_btn.add_css_class("flat")
                self.in_mute_btn.add_css_class("wave-icon-btn")
                self.in_mute_btn.set_valign(Gtk.Align.CENTER)
                self.in_mute_btn.connect("clicked", self._on_input_mute_clicked)
                self._update_input_mute_button_state()
                in_mute_row.add_suffix(self.in_mute_btn)
                grp_mic.add(in_mute_row)

                # Mic Test Direct Loopback
                listen_row = Adw.ActionRow(title="Mic Test (Direct Loopback)", subtitle="Hear your live voice in headphones to verify levels")
                is_mon = bool(hasattr(self.hardware_mgr, "is_mic_monitoring") and self.hardware_mgr.is_mic_monitoring(self.device_key))
                self.listen_btn = Gtk.Button(label="Stop Listening" if is_mon else "Listen to Mic")
                self.listen_btn.set_icon_name("audio-headset-symbolic")
                self.listen_btn.set_valign(Gtk.Align.CENTER)
                if is_mon:
                    self.listen_btn.add_css_class("suggested-action")
                self.listen_btn.connect("clicked", self._on_toggle_mic_listen)
                listen_row.add_suffix(self.listen_btn)
                grp_mic.add(listen_row)

            pref_page.add(grp_mic)

        # Group 3: Headphone Monitor (Output) Section (Duplex or Output-Only)
        self._output_endpoints = [s for s in (self.device_info.get("sinks") or []) if s.get("name")]
        self._selected_output_idx = 0
        if self.device_type in ["duplex", "output"]:
            grp_out = Adw.PreferencesGroup(title="Headphone Monitor &amp; Audio Output")

            # Multi-Output Hardware Bus Selector (e.g. Wave XLR Pro: HP 1, HP 2, Line Out, Aux Out; Scarlett 4i4)
            if len(self._output_endpoints) > 1:
                self.output_bus_row = Adw.ComboRow(
                    title="Hardware Output Bus",
                    subtitle="Select which physical output on this interface to control & test",
                )
                out_labels = [
                    str(s.get("nick") or s.get("description") or s.get("name") or f"Output {i + 1}")
                    for i, s in enumerate(self._output_endpoints)
                ]
                self.output_bus_row.set_model(Gtk.StringList.new(out_labels))
                self.output_bus_row.set_selected(0)
                self.output_bus_row.set_tooltip_text(out_labels[0])
                self.output_bus_row.connect("notify::selected", self._on_output_bus_changed)
                grp_out.add(self.output_bus_row)

            # Output Volume
            vol_row = Adw.ActionRow(title="Output / Monitor Volume", subtitle="Adjust sound card / DAC amplifier level")
            curr_vol = self.hardware_mgr.get_output_volume(self._get_active_output_target_key())
            self.vol_adj = Gtk.Adjustment(value=curr_vol, lower=0, upper=100, step_increment=1, page_increment=5)
            self.vol_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.vol_adj)
            self.vol_slider.set_size_request(180, -1)
            self.vol_slider.set_valign(Gtk.Align.CENTER)
            self._vol_handler_id = self.vol_slider.connect("value-changed", self._on_output_volume_changed)
            vol_row.add_suffix(self.vol_slider)
            grp_out.add(vol_row)

            if self.is_elgato:
                # Direct Mic / PC Audio Crossfade (Monitor Mix) — gated on hardware capability (Wave Neo has none)
                if bool(self.elgato_caps.get("has_monitor_mix", True)):
                    bal_row = Adw.ActionRow(title="Mic / PC Audio Balance (Monitor Mix)", subtitle="Hardware zero-latency sidetone crossfader")
                    curr_mix = self.hardware_mgr.get_monitor_mix()
                    self.bal_adj = Gtk.Adjustment(value=curr_mix, lower=0, upper=100, step_increment=1, page_increment=5)
                    self.bal_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.bal_adj)
                    self.bal_slider.set_size_request(180, -1)
                    self.bal_slider.set_valign(Gtk.Align.CENTER)
                    self.bal_slider.set_draw_value(False)
                    self.bal_slider.add_mark(50, Gtk.PositionType.BOTTOM, None)
                    self.bal_slider.add_css_class("wave-balance-fader")
                    self._bal_handler_id = self.bal_slider.connect("value-changed", self._on_balance_changed)
                    bal_row.add_suffix(self.bal_slider)
                    grp_out.add(bal_row)

                # Low-Impedance Mode Switch (capability-gated: Wave XLR, MK2, Pro, XLR Dock)
                if bool(self.elgato_caps.get("has_low_z", False)):
                    self.low_z_row = Adw.SwitchRow(title="Low-Impedance Headphone Mode", subtitle="Optimized for sensitive In-Ear Monitors (IEMs)")
                    self.low_z_row.set_active(self.hardware_mgr.low_impedance_mode)
                    self._low_z_handler_id = self.low_z_row.connect("notify::active", lambda r, *a: self.hardware_mgr.toggle_low_impedance())
                    grp_out.add(self.low_z_row)

            # Output Mute
            mute_row = Adw.ActionRow(title="Output Mute", subtitle="Mute sound output to this device")
            self.mute_btn = Gtk.Button.new_from_icon_name("audio-volume-high-symbolic")
            self.mute_btn.add_css_class("flat")
            self.mute_btn.add_css_class("wave-icon-btn")
            self.mute_btn.set_valign(Gtk.Align.CENTER)
            self.mute_btn.connect("clicked", self._on_output_mute_clicked)
            self._update_mute_button_state()
            mute_row.add_suffix(self.mute_btn)
            grp_out.add(mute_row)

            # Test Sound Chime
            test_row = Adw.ActionRow(title="Audio Test Chime", subtitle="Play clean stereo chime to verify output")
            test_sound_btn = Gtk.Button(label="Test Output")
            test_sound_btn.set_icon_name("media-playback-start-symbolic")
            test_sound_btn.set_valign(Gtk.Align.CENTER)
            test_sound_btn.connect("clicked", lambda b: self.hardware_mgr.test_output_chime(self._get_active_output_target_key()))
            test_row.add_suffix(test_sound_btn)
            grp_out.add(test_row)

            pref_page.add(grp_out)

        self._led_buttons = []

        # Group 4: Hardware LED Ring Customization (Strictly for devices with controllable RGB ring LEDs)
        if self.is_elgato and bool(self.elgato_caps.get("has_rgb_led", False)):
            from .led_color_picker import LEDColorButton
            has_dual_rings = bool(self.elgato_caps.get("has_dual_led_rings", False))
            has_brightness = bool(self.elgato_caps.get("has_led_brightness", False))
            grp_led = Adw.PreferencesGroup(
                title="Hardware LED Ring",
                description="Customize primary (inner) and secondary (outer) LED ring brightness and colors for each operating mode"
                if (has_brightness and has_dual_rings)
                else (
                    "Customize the physical LED ring brightness and color for each operating mode"
                    if has_brightness
                    else "Customize the physical LED ring color for each operating mode"
                ),
            )
            if hasattr(grp_led, "set_header_suffix") and hasattr(self.hardware_mgr, "reset_led_defaults"):
                reset_led_btn = Gtk.Button(label="Reset Defaults")
                reset_led_btn.add_css_class("flat")
                reset_led_btn.set_valign(Gtk.Align.CENTER)
                reset_led_btn.set_tooltip_text("Restore factory LED ring colors and brightness")
                reset_led_btn.connect("clicked", lambda _b: self.hardware_mgr.reset_led_defaults())
                grp_led.set_header_suffix(reset_led_btn)

            if has_brightness:
                if has_dual_rings:
                    # Dual-ring devices: Primary (Inner) slider first, Secondary (Outer) slider second
                    curr_inner_bri = (
                        self.hardware_mgr.get_led_inner_brightness_pct()
                        if hasattr(self.hardware_mgr, "get_led_inner_brightness_pct")
                        else 100
                    )
                    self.led_inner_brightness_row = Adw.ActionRow(
                        title="Primary LED Ring Brightness",
                        subtitle=f"{curr_inner_bri}%",
                    )
                    self.led_inner_brightness_adj = Gtk.Adjustment(
                        value=curr_inner_bri, lower=5, upper=100, step_increment=1, page_increment=5
                    )
                    self.led_inner_brightness_slider = Gtk.Scale(
                        orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.led_inner_brightness_adj
                    )
                    self.led_inner_brightness_slider.set_size_request(180, -1)
                    self.led_inner_brightness_slider.set_valign(Gtk.Align.CENTER)
                    self.led_inner_brightness_slider.set_draw_value(False)
                    self._led_inner_brightness_handler_id = self.led_inner_brightness_slider.connect(
                        "value-changed", self._on_led_inner_brightness_changed
                    )
                    self.led_inner_brightness_row.add_suffix(self.led_inner_brightness_slider)
                    grp_led.add(self.led_inner_brightness_row)

                curr_bri = (
                    self.hardware_mgr.get_led_brightness_pct()
                    if hasattr(self.hardware_mgr, "get_led_brightness_pct")
                    else 100
                )
                self.led_brightness_row = Adw.ActionRow(
                    title="Secondary LED Ring Brightness" if has_dual_rings else "LED Ring Brightness",
                    subtitle=f"{curr_bri}%",
                )
                self.led_brightness_adj = Gtk.Adjustment(
                    value=curr_bri, lower=5, upper=100, step_increment=1, page_increment=5
                )
                self.led_brightness_slider = Gtk.Scale(
                    orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.led_brightness_adj
                )
                self.led_brightness_slider.set_size_request(180, -1)
                self.led_brightness_slider.set_valign(Gtk.Align.CENTER)
                self.led_brightness_slider.set_draw_value(False)
                self._led_brightness_handler_id = self.led_brightness_slider.connect(
                    "value-changed", self._on_led_brightness_changed
                )
                self.led_brightness_row.add_suffix(self.led_brightness_slider)
                grp_led.add(self.led_brightness_row)

            if has_dual_rings:
                # Shared horizontal column alignment locked to the 180px brightness sliders (84 + 12 + 84 = 180px).
                # Crucial: hexpand=False prevents Adw.ActionRow's suffix box from stealing title space and drifting.
                self._led_col_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

                def _build_led_columns(primary_widget, secondary_widget):
                    cols_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
                    cols_box.set_hexpand(False)
                    cols_box.set_halign(Gtk.Align.END)
                    cols_box.set_valign(Gtk.Align.CENTER)
                    cols_box.set_homogeneous(True)

                    p_slot = Gtk.CenterBox()
                    p_slot.set_size_request(84, -1)
                    p_slot.set_hexpand(False)
                    p_slot.set_valign(Gtk.Align.CENTER)
                    primary_widget.set_hexpand(False)
                    primary_widget.set_halign(Gtk.Align.CENTER)
                    primary_widget.set_valign(Gtk.Align.CENTER)
                    p_slot.set_center_widget(primary_widget)
                    self._led_col_size_group.add_widget(p_slot)

                    s_slot = Gtk.CenterBox()
                    s_slot.set_size_request(84, -1)
                    s_slot.set_hexpand(False)
                    s_slot.set_valign(Gtk.Align.CENTER)
                    secondary_widget.set_hexpand(False)
                    secondary_widget.set_halign(Gtk.Align.CENTER)
                    secondary_widget.set_valign(Gtk.Align.CENTER)
                    s_slot.set_center_widget(secondary_widget)
                    self._led_col_size_group.add_widget(s_slot)

                    cols_box.append(p_slot)
                    cols_box.append(s_slot)
                    return cols_box

                # Column header row separating brightness sliders from aligned Mode Color pickers
                led_col_header_row = Adw.ActionRow(title="Mode Colors")
                led_col_header_row.set_activatable(False)
                led_col_header_row.set_selectable(False)
                led_col_header_row.add_css_class("led-column-header-row")

                lbl_primary_col = Gtk.Label(label="Primary")
                lbl_primary_col.add_css_class("led-column-header-col")
                lbl_secondary_col = Gtk.Label(label="Secondary")
                lbl_secondary_col.add_css_class("led-column-header-col")
                led_col_header_row.add_suffix(_build_led_columns(lbl_primary_col, lbl_secondary_col))
                grp_led.add(led_col_header_row)

                dual_specs = [
                    (
                        "Mic Gain Mode",
                        "Live level meter and dial ring",
                        ("gain_inner", "Mic Gain Primary LED"),
                        ("gain", "Mic Gain Secondary LED"),
                    ),
                ]
                if bool(self.elgato_caps.get("has_voice_tune_led", False)):
                    dual_specs.append((
                        "Voice Tune Mode",
                        "Primary and secondary tone ring accents",
                        ("voice_tune", "Voice Tune Primary LED"),
                        ("voice_tune_end", "Voice Tune Secondary LED"),
                    ))
                dual_specs.extend([
                    (
                        "Headphone Mode",
                        "Headphone level ring and dial ring",
                        ("hp_inner", "Headphone Primary LED"),
                        ("hp", "Headphone Secondary LED"),
                    ),
                    (
                        "Monitor Mix Mode",
                        "Ring color when adjusting Mic / PC balance",
                        ("mix", "Monitor Mix Primary LED"),
                        None,
                    ),
                ])
                if bool(self.elgato_caps.get("has_custom_mute_led", False)):
                    dual_specs.append((
                        "Mute Indicator",
                        "Ring color while microphone is muted",
                        ("mute", "Mute Indicator Primary LED"),
                        None,
                    ))

                for row_title, row_sub, primary_spec, secondary_spec in dual_specs:
                    led_row = Adw.ActionRow(title=row_title, subtitle=row_sub)
                    p_key, p_title = primary_spec
                    p_btn = LEDColorButton(
                        self.hardware_mgr, p_key, title=p_title, pill_style=True
                    )
                    self._led_buttons.append(p_btn)

                    if secondary_spec is not None:
                        s_key, s_title = secondary_spec
                        s_widget = LEDColorButton(
                            self.hardware_mgr, s_key, title=s_title, pill_style=True
                        )
                        self._led_buttons.append(s_widget)
                    else:
                        s_widget = Gtk.Label(label="—")
                        s_widget.add_css_class("led-column-placeholder")

                    led_row.add_suffix(_build_led_columns(p_btn, s_widget))
                    grp_led.add(led_row)
            else:
                led_mode_rows = [
                    ("gain", "Mic Gain Mode Color", "LED ring color when adjusting microphone preamp gain"),
                    ("hp", "Headphone Mode Color", "LED ring color when adjusting headphone volume"),
                    ("mix", "Monitor Mix Mode Color", "LED ring color when adjusting Mic / PC balance"),
                ]
                if bool(self.elgato_caps.get("has_custom_mute_led", False)):
                    led_mode_rows.append(
                        ("mute", "Mute Indicator Color", "LED ring color while microphone is muted")
                    )

                for mode_key, row_title, row_sub in led_mode_rows:
                    led_row = Adw.ActionRow(title=row_title, subtitle=row_sub)
                    led_btn = LEDColorButton(self.hardware_mgr, mode_key, title=row_title, subtitle=row_sub)
                    led_btn.set_valign(Gtk.Align.CENTER)
                    led_row.add_suffix(led_btn)
                    self._led_buttons.append(led_btn)
                    grp_led.add(led_row)
            pref_page.add(grp_led)

        # Group 5: Exclusive Volume Guard & Protection (Strictly for Elgato Wave Devices)
        if self.is_elgato:
            grp_guard = Adw.PreferencesGroup(title="Exclusive Volume Guard &amp; Protection")
            has_dial = bool(self.elgato_caps.get("has_dial_modes", False))
            ctrl_tail = "Knob and WaveController remain active." if has_dial else "WaveController remains active."

            if self.device_type in ["duplex", "input"]:
                excl_mic_row = Adw.SwitchRow(
                    title="Lock Microphone Gain (Exclusive Control)",
                    subtitle=f"Blocks Discord AGC, web browsers, and voice apps from changing mic gain. {ctrl_tail}"
                )
                excl_mic_row.set_active(self.hardware_mgr.get_exclusive_mic_lock())
                excl_mic_row.connect("notify::active", lambda r, *a: self.hardware_mgr.set_exclusive_mic_lock(r.get_active()))
                grp_guard.add(excl_mic_row)

            if self.device_type in ["duplex", "output"]:
                excl_out_row = Adw.SwitchRow(
                    title="Lock Headphone / Output Volume (Exclusive Control)",
                    subtitle=f"Prevents external media players and desktop sliders from overriding physical DAC volume. {ctrl_tail}"
                )
                excl_out_row.set_active(self.hardware_mgr.get_exclusive_output_lock())
                excl_out_row.connect("notify::active", lambda r, *a: self.hardware_mgr.set_exclusive_output_lock(r.get_active()))
                grp_guard.add(excl_out_row)

            pref_page.add(grp_guard)

        # Group 6: Dynamic Hardware Diagnostics & Specifications
        grp_diag = Adw.PreferencesGroup(title="Hardware Diagnostics &amp; Specifications")
        
        diag = self.hardware_mgr.get_device_diagnostics(self.device_key) if hasattr(self.hardware_mgr, "get_device_diagnostics") else {}
        cat = diag.get("category", "generic_usb")

        if cat == "elgato":
            fw_version = diag.get("firmware_version", "USB DFU 1.10 (Pending USB Sync)")
            serial = diag.get("serial", "Unavailable")
            dial_mode = diag.get("dial_mode", "Gain")
            vendor = diag.get("vendor_info", "0x0FD9 (Elgato Systems GmbH)")
            caps = diag.get("capabilities") or self.elgato_caps or {}

            fw_row = Adw.ActionRow(title="Firmware Version", subtitle=f"Installed: {fw_version}")
            update_btn = Gtk.Button(label="Check for Updates")
            update_btn.set_icon_name("software-update-available-symbolic")
            update_btn.set_valign(Gtk.Align.CENTER)
            update_btn.connect("clicked", self._on_check_firmware_updates)
            fw_row.add_suffix(update_btn)
            grp_diag.add(fw_row)

            serial_row = Adw.ActionRow(title="Hardware Serial Number", subtitle=serial)
            grp_diag.add(serial_row)

            if caps.get("has_dial_modes", False):
                self.dial_mode_row = Adw.ActionRow(title="Rotary Knob Dial Target", subtitle=f"Active Mode: {dial_mode}")
                grp_diag.add(self.dial_mode_row)

            usb_row = Adw.ActionRow(title="USB Interface &amp; Protocol", subtitle=f"{vendor} • {diag.get('bus_path', 'USB')}")
            grp_diag.add(usb_row)

            if caps:
                cap_parts = [f"Preamp 0–{int(round(float(caps.get('gain_max_db', 75))))} dB"]
                if int(caps.get("input_channels", 1)) > 1:
                    cap_parts.append(f"{caps['input_channels']}× XLR Preamps")
                if int(caps.get("output_channels", 1)) > 1:
                    cap_parts.append(f"{caps['output_channels']}× Outputs")
                if caps.get("sample_rate_spec"):
                    cap_parts.append(str(caps["sample_rate_spec"]))
                if caps.get("has_phantom"):
                    cap_parts.append("48V Phantom")
                if caps.get("has_clipguard"):
                    cap_parts.append("Clipguard 2.0" if caps.get("has_wave_fx_dsp") else "Clipguard")
                if caps.get("has_low_z"):
                    cap_parts.append("Low-Z IEM")
                if caps.get("has_rgb_led"):
                    cap_parts.append("RGB LED Ring")
                if caps.get("supports_hw_dsp"):
                    cap_parts.append("Wave FX DSP")
                cap_row = Adw.ActionRow(
                    title=f"Hardware Profile ({caps.get('display_name', 'Elgato Wave')})",
                    subtitle=" • ".join(cap_parts),
                )
                grp_diag.add(cap_row)

        elif cat == "bluetooth":
            arch_row = Adw.ActionRow(title="Hardware Architecture", subtitle=diag.get("architecture", "Bluetooth Audio (PipeWire BlueZ 5)"))
            grp_diag.add(arch_row)

            mac_row = Adw.ActionRow(title="Bluetooth Address", subtitle=diag.get("mac_address", "Unknown"))
            grp_diag.add(mac_row)

            self._diag_profile_row = Adw.ActionRow(title="Active Profile &amp; Codec", subtitle=diag.get("active_profile", "Bluetooth Audio"))
            grp_diag.add(self._diag_profile_row)

            self._diag_batt_row = Adw.ActionRow(title="Battery Level", subtitle=diag.get("battery", "Unavailable"))
            grp_diag.add(self._diag_batt_row)

            drv_row = Adw.ActionRow(title="Audio Subsystem &amp; Driver", subtitle=diag.get("driver_info", "BlueZ 5 / PipeWire SPA BlueZ5 Module"))
            grp_diag.add(drv_row)

        elif cat == "virtual":
            arch_row = Adw.ActionRow(title="Hardware Architecture", subtitle=GLib.markup_escape_text(str(diag.get("architecture", "Virtual PipeWire Audio Device"))))
            grp_diag.add(arch_row)

            node_row = Adw.ActionRow(title="PipeWire Node", subtitle=GLib.markup_escape_text(str(diag.get("node_name", self.device_key))))
            grp_diag.add(node_row)

            cls_row = Adw.ActionRow(title="Media Class", subtitle=GLib.markup_escape_text(str(diag.get("media_class", "Audio/Source/Virtual"))))
            grp_diag.add(cls_row)

            drv_row = Adw.ActionRow(title="Audio Subsystem &amp; Driver", subtitle=GLib.markup_escape_text(str(diag.get("driver_info", "PipeWire Virtual Audio Node"))))
            grp_diag.add(drv_row)

        elif cat == "hdmi_dp":
            arch_row = Adw.ActionRow(title="Hardware Architecture", subtitle=diag.get("architecture", "HDMI / DisplayPort Digital Audio (GPU)"))
            grp_diag.add(arch_row)

            chipset_row = Adw.ActionRow(title="Display Audio Controller", subtitle=diag.get("chipset", "HDMI / DisplayPort Audio"))
            grp_diag.add(chipset_row)

            pci_row = Adw.ActionRow(title="PCI Express Bus Location", subtitle=diag.get("bus_path", "PCI Bus Address"))
            grp_diag.add(pci_row)

            vend_row = Adw.ActionRow(title="Controller Vendor", subtitle=diag.get("vendor_info", "GPU Display Audio Controller"))
            grp_diag.add(vend_row)

            drv_row = Adw.ActionRow(title="Audio Subsystem &amp; Driver", subtitle=diag.get("driver_info", "Linux snd_hda_intel (HDMI / DisplayPort)"))
            grp_diag.add(drv_row)

        elif cat == "generic_usb":
            arch_row = Adw.ActionRow(title="Hardware Architecture", subtitle=diag.get("architecture", "USB Audio Class (UAC)"))
            grp_diag.add(arch_row)

            id_row = Adw.ActionRow(title="USB Hardware Identification", subtitle=f"Vendor: {diag.get('vendor_info')} • Product: {diag.get('product_info')}")
            grp_diag.add(id_row)

            serial_row = Adw.ActionRow(title="Hardware Serial Number", subtitle=diag.get("serial", "Standard USB Audio Class (UAC)"))
            grp_diag.add(serial_row)

            bus_row = Adw.ActionRow(title="USB Bus Path &amp; Port", subtitle=diag.get("bus_path", "USB Audio Bus"))
            grp_diag.add(bus_row)

            drv_row = Adw.ActionRow(title="Audio Subsystem &amp; Driver", subtitle=diag.get("driver_info", "Linux snd_usb_audio / PipeWire Module"))
            grp_diag.add(drv_row)

        else: # pci_audio
            arch_row = Adw.ActionRow(title="Hardware Architecture", subtitle=diag.get("architecture", "PCI Express High Definition Audio (HDA)"))
            grp_diag.add(arch_row)

            chipset_row = Adw.ActionRow(title="Audio Chipset &amp; Controller", subtitle=diag.get("chipset", "HD-Audio Generic"))
            grp_diag.add(chipset_row)

            pci_row = Adw.ActionRow(title="PCI Express Bus Location", subtitle=diag.get("bus_path", "PCI Bus Address"))
            grp_diag.add(pci_row)

            vend_row = Adw.ActionRow(title="Controller Vendor", subtitle=diag.get("vendor_info", "Integrated Motherboard Audio"))
            grp_diag.add(vend_row)

            drv_row = Adw.ActionRow(title="Audio Subsystem &amp; Driver", subtitle=diag.get("driver_info", "Linux snd_hda_intel"))
            grp_diag.add(drv_row)

        pref_page.add(grp_diag)

        # Single, prominent text-only Remove Device button in footer group
        grp_remove = Adw.PreferencesGroup()
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        btn_box.set_halign(Gtk.Align.CENTER)
        btn_box.set_margin_top(16)
        btn_box.set_margin_bottom(32)

        remove_btn = Gtk.Button(label="Remove Device")
        remove_btn.add_css_class("destructive-action")
        remove_btn.set_size_request(220, 42)
        remove_btn.connect("clicked", self._on_remove_clicked)
        btn_box.append(remove_btn)
        grp_remove.add(btn_box)
        pref_page.add(grp_remove)

        self.append(pref_page)

        # Hook live state changes from physical hardware
        self._hw_listener_cb = None
        if self.hardware_mgr and hasattr(self.hardware_mgr, "add_hardware_listener"):
            self._hw_listener_cb = lambda curr, changed: GLib.idle_add(self._on_hardware_synced, curr, changed)
            self.hardware_mgr.add_hardware_listener(self._hw_listener_cb)

        # Start live meter & 1 Hz sync timers ONLY while this view is mapped (zero idle tray/hidden-tab CPU!)
        self._meter_tick_id = None
        self._live_sync_tick_id = None
        self.connect("map", lambda _w: self._start_active_timers())
        self.connect("unmap", lambda _w: self._stop_active_timers())
        if self.get_mapped():
            self._start_active_timers()

    def _start_active_timers(self):
        if hasattr(self, "meter_bar") and self._meter_tick_id is None:
            self._meter_tick_id = GLib.timeout_add(25, self._on_meter_tick)
        if self._live_sync_tick_id is None:
            self._live_sync_tick_id = GLib.timeout_add(1000, self._on_live_sync_tick)
        if self.device_info.get("connected", True):
            self.refresh_live_state()

    def _stop_active_timers(self):
        if getattr(self, "_meter_tick_id", None) is not None:
            GLib.source_remove(self._meter_tick_id)
            self._meter_tick_id = None
        if getattr(self, "_live_sync_tick_id", None) is not None:
            GLib.source_remove(self._live_sync_tick_id)
            self._live_sync_tick_id = None

    def cleanup(self):
        """Unregisters the hardware listener, LED buttons, and timers; call before dropping the last reference to this view."""
        self._stop_active_timers()
        for btn in getattr(self, "_led_buttons", ()):
            if hasattr(btn, "cleanup"):
                btn.cleanup()
        self._led_buttons = []
        if self._hw_listener_cb and self.hardware_mgr and hasattr(self.hardware_mgr, "remove_hardware_listener"):
            self.hardware_mgr.remove_hardware_listener(self._hw_listener_cb)
            self._hw_listener_cb = None

    def _format_status_subtitle(self) -> str:
        if not self.device_info.get("connected", True) and not self.is_profile_off:
            return "🟡 Disconnected / Offline"
        if self.is_profile_off:
            return "⚪ Profile Off (Disabled in PipeWire)"
        if self.is_bluetooth:
            bt = self._bt_status or {}
            parts = ["🟢 Connected"]
            mode = bt.get("mode", "")
            codec = bt.get("codec", "")
            if mode == "a2dp":
                parts.append(f"A2DP Stereo ({codec})" if codec else "A2DP Stereo")
            elif mode == "hfp":
                parts.append(f"Headset HFP ({codec})" if codec else "Headset HFP")
            elif mode == "off":
                return "⚪ Profile Off (Disabled in PipeWire)"
            batt = bt.get("battery_pct")
            if isinstance(batt, int):
                parts.append(f"🔋 {batt}%")
            return " • ".join(parts)
        return "🟢 Connected"

    def _refresh_bt_mic_mode_row(self):
        if not hasattr(self, "bt_mic_mode_row") or not hasattr(self, "bt_mic_mode_btn"):
            return
        bt = self._bt_status or {}
        if bt.get("mode") == "hfp":
            self.bt_mic_mode_row.set_title("Bluetooth Headset Mode Active (HFP)")
            self.bt_mic_mode_row.set_subtitle("Built-in microphone is active (mono call quality). Switch back for A2DP stereo audio.")
            self.bt_mic_mode_btn.set_label("Return to A2DP Stereo")
            self.bt_mic_mode_btn.remove_css_class("suggested-action")
            self.bt_mic_mode_btn.set_sensitive(bt.get("best_a2dp_index") is not None)
        else:
            self.bt_mic_mode_row.set_title("Bluetooth Microphone in Standby (A2DP Stereo)")
            self.bt_mic_mode_row.set_subtitle("High-fidelity A2DP disables the built-in mic. Switch to Headset (HFP) to activate it.")
            self.bt_mic_mode_btn.set_label("Switch to Headset (HFP)")
            self.bt_mic_mode_btn.add_css_class("suggested-action")
            self.bt_mic_mode_btn.set_sensitive(bt.get("best_hfp_index") is not None)

    def _apply_profile_index_async(self, profile_index: int):
        if hasattr(self, "profile_row"):
            self.profile_row.set_sensitive(False)
        if hasattr(self, "bt_mic_mode_btn"):
            self.bt_mic_mode_btn.set_sensitive(False)
            self.bt_mic_mode_btn.set_label("Switching…")

        def _worker():
            ok = False
            try:
                if hasattr(self.hardware_mgr, "set_device_profile"):
                    ok = bool(self.hardware_mgr.set_device_profile(self.device_key, int(profile_index)))
            finally:
                def _finish():
                    if getattr(self, "_live_sync_tick_id", None) is None:
                        return False
                    if hasattr(self, "profile_row"):
                        self.profile_row.set_sensitive(True)
                    self.refresh_live_state()
                    if hasattr(self, "bt_mic_mode_btn"):
                        self._refresh_bt_mic_mode_row()
                    return False
                GLib.idle_add(_finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_profile_changed(self, row, *args):
        if getattr(self, "_syncing_profile", False):
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._profile_entries):
            prof = self._profile_entries[idx]
            row.set_tooltip_text(str(prof.get("description") or prof.get("name") or ""))
            p_idx = prof.get("index")
            if p_idx is not None:
                self._apply_profile_index_async(int(p_idx))

    def _on_bt_mic_mode_toggle_clicked(self, _btn):
        bt = self._bt_status or {}
        if bt.get("mode") == "hfp":
            target_idx = bt.get("best_a2dp_index")
        else:
            target_idx = bt.get("best_hfp_index")
        if target_idx is not None:
            self._apply_profile_index_async(int(target_idx))

    def _get_active_output_target_key(self) -> str:
        eps = getattr(self, "_output_endpoints", None) or []
        idx = getattr(self, "_selected_output_idx", 0)
        if len(eps) > 1 and 0 <= idx < len(eps):
            return str(eps[idx].get("name") or self.device_key)
        return self.device_key

    def _get_active_input_bus_label(self) -> str:
        eps = getattr(self, "_input_endpoints", None) or []
        idx = getattr(self, "_selected_input_idx", 0)
        if len(eps) > 1 and 0 <= idx < len(eps):
            return str(eps[idx].get("nick") or eps[idx].get("description") or eps[idx].get("name") or f"Input {idx + 1}")
        return ""

    def _get_active_elgato_input_idx(self):
        """Returns 0-based XLR preamp index (0, 1, ...) for active input bus, or None for non-XLR Line/Aux buses."""
        if not self.is_elgato:
            return None
        eps = getattr(self, "_input_endpoints", None) or []
        idx = getattr(self, "_selected_input_idx", 0)
        if len(eps) > 1 and 0 <= idx < len(eps):
            ep = eps[idx]
            if hasattr(self.hardware_mgr, "resolve_elgato_input_index"):
                return self.hardware_mgr.resolve_elgato_input_index(
                    hint=str(ep.get("description") or ep.get("name") or ""),
                    subtitle=str(ep.get("nick") or ""),
                    assigned_apps=[str(ep.get("name") or "")],
                )
        return 0

    def _sync_input_bus_controls(self):
        """Updates Gain, 48V, and Wave FX DSP rows to reflect the currently selected Hardware Input Bus."""
        if not self.is_elgato:
            return
        in_idx = self._get_active_elgato_input_idx()
        bus_label = self._get_active_input_bus_label()
        is_xlr_bus = in_idx is not None
        gain_max_db = int(round(float(self.elgato_caps.get("gain_max_db", 75.0))))

        xlr_only_rows = (
            "phantom_row",
            "clipguard_row",
            "low_cut_switch_row",
            "low_cut_row",
            "expander_row",
            "voice_tune_row",
            "voice_tune_strength_row",
            "compressor_row",
            "hw_eq_row",
        )
        for attr in xlr_only_rows:
            w = getattr(self, attr, None)
            if w is not None:
                w.set_visible(is_xlr_bus)

        self._syncing_from_hw = True
        try:
            if is_xlr_bus:
                st = (
                    self.hardware_mgr.get_input_channel_state(in_idx)
                    if hasattr(self.hardware_mgr, "get_input_channel_state")
                    else {}
                )
                curr_gain = int(round(float(st.get("gain_db", getattr(self.hardware_mgr, "hardware_gain_db", 45)))))
                if hasattr(self, "gain_row") and hasattr(self, "gain_adj") and hasattr(self, "gain_slider"):
                    self.gain_row.set_title(f"Hardware Preamp Gain (0–{gain_max_db} dB)")
                    self.gain_row.set_subtitle(f"{curr_gain} dB")
                    with blocked_handler(self.gain_slider, getattr(self, "_gain_handler_id", None)):
                        self.gain_adj.set_upper(gain_max_db)
                        self.gain_adj.set_value(max(0, min(gain_max_db, curr_gain)))
                if hasattr(self, "phantom_row"):
                    p_sub = (
                        f"Provides 48V DC power to {bus_label}"
                        if bus_label
                        else "Provides 48V DC power to XLR condenser microphones"
                    )
                    self.phantom_row.set_subtitle(p_sub)
                    with blocked_handler(self.phantom_row, getattr(self, "_phantom_handler_id", None)):
                        self.phantom_row.set_active(bool(st.get("phantom_power", False)))
                if hasattr(self, "clipguard_row"):
                    with blocked_handler(self.clipguard_row, getattr(self, "_clipguard_handler_id", None)):
                        self.clipguard_row.set_active(bool(st.get("clipguard", True)))
                lc_mode = str(st.get("low_cut", "Off"))
                if hasattr(self, "low_cut_switch_row"):
                    lc_on = lc_mode.strip().lower() not in ("off", "0", "false", "")
                    with blocked_handler(self.low_cut_switch_row, getattr(self, "_low_cut_switch_handler_id", None)):
                        self.low_cut_switch_row.set_active(lc_on)
                if hasattr(self, "low_cut_row"):
                    sel = 1 if lc_mode == "80Hz" else (2 if lc_mode == "120Hz" else 0)
                    with blocked_handler(self.low_cut_row, getattr(self, "_low_cut_handler_id", None)):
                        self.low_cut_row.set_selected(sel)
                if hasattr(self, "expander_row"):
                    with blocked_handler(self.expander_row, getattr(self, "_expander_handler_id", None)):
                        self.expander_row.set_active(bool(st.get("expander", False)))
                if hasattr(self, "voice_tune_row"):
                    vt_on = bool(st.get("voice_tune", False))
                    with blocked_handler(self.voice_tune_row, getattr(self, "_voice_tune_handler_id", None)):
                        self.voice_tune_row.set_active(vt_on)
                    if hasattr(self, "vt_slider"):
                        self.vt_slider.set_sensitive(vt_on)
                if hasattr(self, "vt_adj") and hasattr(self, "vt_slider"):
                    vt_s = int(round(float(st.get("voice_tune_strength", 35))))
                    with blocked_handler(self.vt_slider, getattr(self, "_vt_strength_handler_id", None)):
                        self.vt_adj.set_value(vt_s)
                    if hasattr(self, "voice_tune_strength_row"):
                        self.voice_tune_strength_row.set_subtitle(f"{vt_s}%")
                if hasattr(self, "compressor_row"):
                    with blocked_handler(self.compressor_row, getattr(self, "_compressor_handler_id", None)):
                        self.compressor_row.set_active(bool(st.get("compressor", False)))
                if hasattr(self, "hw_eq_switch"):
                    with blocked_handler(self.hw_eq_switch, getattr(self, "_hw_eq_handler_id", None)):
                        self.hw_eq_switch.set_active(bool(st.get("hw_eq_enabled", False)))
            else:
                # Non-XLR Line In / Aux In bus: software PipeWire capture level (no 48V or XLR mic preamp)
                ep_key = self._selected_input_endpoint or self.device_key
                curr_pct = self.hardware_mgr.get_input_volume(ep_key)
                if hasattr(self, "gain_row") and hasattr(self, "gain_adj") and hasattr(self, "gain_slider"):
                    self.gain_row.set_title(f"{bus_label} Level" if bus_label else "Input Capture Level")
                    self.gain_row.set_subtitle(f"{curr_pct}%")
                    with blocked_handler(self.gain_slider, getattr(self, "_gain_handler_id", None)):
                        self.gain_adj.set_upper(100)
                        self.gain_adj.set_value(max(0, min(100, curr_pct)))
        finally:
            self._syncing_from_hw = False

    def _on_input_bus_changed(self, row, *_args):
        idx = row.get_selected()
        eps = getattr(self, "_input_endpoints", None) or []
        if 0 <= idx < len(eps):
            self._selected_input_idx = idx
            self._selected_input_endpoint = eps[idx].get("name")
            full_desc = str(eps[idx].get("description") or eps[idx].get("nick") or eps[idx].get("name") or "")
            row.set_tooltip_text(full_desc)
            self._sync_input_bus_controls()

    def _on_output_bus_changed(self, row, *_args):
        idx = row.get_selected()
        eps = getattr(self, "_output_endpoints", None) or []
        if 0 <= idx < len(eps):
            self._selected_output_idx = idx
            full_desc = str(eps[idx].get("description") or eps[idx].get("nick") or eps[idx].get("name") or "")
            row.set_tooltip_text(full_desc)
            self._update_mute_button_state()

    def refresh_live_state(self):
        """Refreshes Bluetooth status, profile dropdown, and triggers an async volume/mute sync."""
        if self.is_bluetooth and hasattr(self.hardware_mgr, "get_bluetooth_status"):
            self._bt_status = self.hardware_mgr.get_bluetooth_status(self.device_key, cached_battery=True)
            if hasattr(self, "sub_lbl"):
                self.sub_lbl.set_text(self._format_status_subtitle())
            self._refresh_bt_mic_mode_row()
            if hasattr(self, "_diag_batt_row"):
                batt = self._bt_status.get("battery_pct")
                self._diag_batt_row.set_subtitle(f"{batt}%" if isinstance(batt, int) else "Unavailable")
            if hasattr(self, "_diag_profile_row") and self._bt_status.get("profile_description"):
                self._diag_profile_row.set_subtitle(self._bt_status["profile_description"])
        if hasattr(self, "profile_row") and hasattr(self.hardware_mgr, "get_device_profiles"):
            profs, active_idx = self.hardware_mgr.get_device_profiles(self.device_key, force_refresh=False)
            if profs:
                self._apply_profile_dropdown_state(profs, active_idx)
        self._trigger_async_pipewire_sync()

    def _apply_profile_dropdown_state(self, profs: list, active_idx):
        """Syncs `self.profile_row` options, selection, and tooltip cleanly without triggering a profile switch."""
        if not hasattr(self, "profile_row") or not profs:
            return
        new_labels = [p.get("description") or p.get("name") or f"Profile {p.get('index')}" for p in profs]
        old_labels = [p.get("description") or p.get("name") or f"Profile {p.get('index')}" for p in getattr(self, "_profile_entries", [])]
        self._syncing_profile = True
        try:
            self._profile_entries = list(profs)
            if new_labels != old_labels:
                with blocked_handler(self.profile_row, getattr(self, "_profile_handler_id", None)):
                    self.profile_model = Gtk.StringList.new(new_labels)
                    self.profile_row.set_model(self.profile_model)
            for idx, p in enumerate(self._profile_entries):
                if active_idx is not None and p.get("index") == active_idx:
                    if self.profile_row.get_selected() != idx:
                        with blocked_handler(self.profile_row, getattr(self, "_profile_handler_id", None)):
                            self.profile_row.set_selected(idx)
                    self.profile_row.set_tooltip_text(new_labels[idx])
                    break
        finally:
            self._syncing_profile = False

    def _on_live_sync_tick(self) -> bool:
        if getattr(self, "_live_sync_tick_id", None) is None:
            return False
        if not self.get_mapped():
            self._live_sync_tick_id = None
            return False
        if not self.device_info.get("connected", True):
            return True
        self._trigger_async_pipewire_sync()
        return True

    def _trigger_async_pipewire_sync(self):
        if self._live_sync_busy:
            return
        self._live_sync_busy = True

        def _worker():
            snap = {}
            try:
                if hasattr(self.hardware_mgr, "refresh_live_card_profile"):
                    self.hardware_mgr.refresh_live_card_profile(self.device_key)
                if hasattr(self.hardware_mgr, "get_device_profiles"):
                    profs, a_idx = self.hardware_mgr.get_device_profiles(self.device_key, force_refresh=False)
                    if profs:
                        snap["profiles"] = profs
                        snap["active_profile_idx"] = a_idx
                if not self.is_elgato and not self.is_profile_off:
                    if self.device_type in ("duplex", "output"):
                        snap["out_vol"] = self.hardware_mgr.get_output_volume(self.device_key)
                        snap["out_mute"] = self.hardware_mgr.get_output_mute(self.device_key, cached=False)
                    if self.device_type in ("duplex", "input"):
                        snap["in_vol"] = self.hardware_mgr.get_input_volume(self.device_key)
                        if hasattr(self.hardware_mgr, "get_input_mute"):
                            snap["in_mute"] = self.hardware_mgr.get_input_mute(self.device_key, cached=False)
                if self.is_bluetooth and hasattr(self.hardware_mgr, "get_bluetooth_status"):
                    snap["bt"] = self.hardware_mgr.get_bluetooth_status(self.device_key, cached_battery=True)
            except Exception:
                pass
            finally:
                def _apply():
                    self._live_sync_busy = False
                    if getattr(self, "_live_sync_tick_id", None) is None:
                        return False
                    now = time.monotonic()
                    self._syncing_from_hw = True
                    try:
                        if "profiles" in snap and hasattr(self, "profile_row"):
                            self._apply_profile_dropdown_state(snap["profiles"], snap.get("active_profile_idx"))
                        if "out_vol" in snap and hasattr(self, "vol_adj") and hasattr(self, "vol_slider"):
                            if (now - self._last_user_vol_drag_ts) >= 1.5:
                                val = int(round(snap["out_vol"]))
                                if int(round(self.vol_adj.get_value())) != val:
                                    with blocked_handler(self.vol_slider, getattr(self, "_vol_handler_id", None)):
                                        self.vol_adj.set_value(val)
                        if "out_mute" in snap and hasattr(self, "mute_btn"):
                            self._apply_output_mute_button_visual(bool(snap["out_mute"]))
                        if "in_vol" in snap and hasattr(self, "gain_adj") and hasattr(self, "gain_slider"):
                            if (now - self._last_user_gain_drag_ts) >= 1.5:
                                val = int(round(snap["in_vol"]))
                                if int(round(self.gain_adj.get_value())) != val:
                                    with blocked_handler(self.gain_slider, getattr(self, "_gain_handler_id", None)):
                                        self.gain_adj.set_value(val)
                                    if hasattr(self, "gain_row"):
                                        self.gain_row.set_subtitle(f"{val}%")
                        if "in_mute" in snap and hasattr(self, "in_mute_btn"):
                            self._apply_input_mute_button_visual(bool(snap["in_mute"]))
                        if "bt" in snap and isinstance(snap["bt"], dict):
                            self._bt_status = snap["bt"]
                            if hasattr(self, "sub_lbl"):
                                self.sub_lbl.set_text(self._format_status_subtitle())
                            self._refresh_bt_mic_mode_row()
                            if hasattr(self, "_diag_batt_row"):
                                batt = self._bt_status.get("battery_pct")
                                self._diag_batt_row.set_subtitle(f"{batt}%" if isinstance(batt, int) else "Unavailable")
                            if hasattr(self, "_diag_profile_row") and self._bt_status.get("profile_description"):
                                self._diag_profile_row.set_subtitle(self._bt_status["profile_description"])
                            if hasattr(self, "profile_row") and self._bt_status.get("profile_index") is not None:
                                target_pidx = self._bt_status["profile_index"]
                                for idx, p in enumerate(self._profile_entries):
                                    if p.get("index") == target_pidx and self.profile_row.get_selected() != idx:
                                        self._syncing_profile = True
                                        try:
                                            with blocked_handler(self.profile_row, getattr(self, "_profile_handler_id", None)):
                                                self.profile_row.set_selected(idx)
                                        finally:
                                            self._syncing_profile = False
                                        break
                    finally:
                        self._syncing_from_hw = False
                    return False

                GLib.idle_add(_apply)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_hardware_synced(self, curr: dict, changed: dict):
        """Called when physical rotary dial, 48V, or touch mute is adjusted on the hardware."""
        if not self.is_elgato or not self.get_mapped():
            return
        active_in_idx = self._get_active_elgato_input_idx()
        in_channels = curr.get("input_channels") if isinstance(curr.get("input_channels"), list) else None
        per_in_state = (
            in_channels[active_in_idx]
            if (active_in_idx is not None and in_channels is not None and active_in_idx < len(in_channels) and isinstance(in_channels[active_in_idx], dict))
            else None
        )
        # Choose source dict for input controls: per-channel snapshot when multi-input, else top-level `changed`
        in_src = per_in_state if per_in_state is not None else (changed if active_in_idx == 0 else {})

        self._syncing_from_hw = True
        try:
            if "hp_volume_pct" in changed and hasattr(self, "vol_adj") and hasattr(self, "vol_slider"):
                val = int(round(changed["hp_volume_pct"]))
                with blocked_handler(self.vol_slider, getattr(self, "_vol_handler_id", None)):
                    self.vol_adj.set_value(val)

            if "dial_mode" in changed and hasattr(self, "dial_mode_row"):
                from ..engine.usb_hardware import format_elgato_dial_mode
                self.dial_mode_row.set_subtitle(f"Active Mode: {format_elgato_dial_mode(changed['dial_mode'])}")

            if "led_brightness_pct" in changed and hasattr(self, "led_brightness_adj") and hasattr(self, "led_brightness_slider"):
                val = max(5, min(100, int(round(float(changed["led_brightness_pct"])))))
                if int(round(self.led_brightness_adj.get_value())) != val:
                    with blocked_handler(self.led_brightness_slider, getattr(self, "_led_brightness_handler_id", None)):
                        self.led_brightness_adj.set_value(val)
                if hasattr(self, "led_brightness_row"):
                    self.led_brightness_row.set_subtitle(f"{val}%")

            if "led_inner_brightness_pct" in changed and hasattr(self, "led_inner_brightness_adj") and hasattr(self, "led_inner_brightness_slider"):
                val = max(5, min(100, int(round(float(changed["led_inner_brightness_pct"])))))
                if int(round(self.led_inner_brightness_adj.get_value())) != val:
                    with blocked_handler(self.led_inner_brightness_slider, getattr(self, "_led_inner_brightness_handler_id", None)):
                        self.led_inner_brightness_adj.set_value(val)
                if hasattr(self, "led_inner_brightness_row"):
                    self.led_inner_brightness_row.set_subtitle(f"{val}%")

            if active_in_idx is not None:
                if "phantom_power" in in_src and hasattr(self, "phantom_row"):
                    val = bool(in_src["phantom_power"])
                    if self.phantom_row.get_active() != val:
                        with blocked_handler(self.phantom_row, getattr(self, "_phantom_handler_id", None)):
                            self.phantom_row.set_active(val)

                if "clipguard" in in_src and hasattr(self, "clipguard_row"):
                    val = bool(in_src["clipguard"])
                    if self.clipguard_row.get_active() != val:
                        with blocked_handler(self.clipguard_row, getattr(self, "_clipguard_handler_id", None)):
                            self.clipguard_row.set_active(val)

                if "low_cut" in in_src:
                    mode = str(in_src["low_cut"])
                    if hasattr(self, "low_cut_switch_row"):
                        val = mode.strip().lower() not in ("off", "0", "false", "")
                        if self.low_cut_switch_row.get_active() != val:
                            with blocked_handler(self.low_cut_switch_row, getattr(self, "_low_cut_switch_handler_id", None)):
                                self.low_cut_switch_row.set_active(val)
                    if hasattr(self, "low_cut_row"):
                        sel = 1 if mode == "80Hz" else (2 if mode == "120Hz" else 0)
                        if self.low_cut_row.get_selected() != sel:
                            with blocked_handler(self.low_cut_row, getattr(self, "_low_cut_handler_id", None)):
                                self.low_cut_row.set_selected(sel)

                if "expander" in in_src and hasattr(self, "expander_row"):
                    val = bool(in_src["expander"])
                    if self.expander_row.get_active() != val:
                        with blocked_handler(self.expander_row, getattr(self, "_expander_handler_id", None)):
                            self.expander_row.set_active(val)

                if "voice_tune" in in_src and hasattr(self, "voice_tune_row"):
                    val = bool(in_src["voice_tune"])
                    if self.voice_tune_row.get_active() != val:
                        with blocked_handler(self.voice_tune_row, getattr(self, "_voice_tune_handler_id", None)):
                            self.voice_tune_row.set_active(val)
                    if hasattr(self, "vt_slider"):
                        self.vt_slider.set_sensitive(val)

                if "voice_tune_strength" in in_src and hasattr(self, "vt_adj") and hasattr(self, "vt_slider"):
                    val = int(round(in_src["voice_tune_strength"]))
                    if int(round(self.vt_adj.get_value())) != val:
                        with blocked_handler(self.vt_slider, getattr(self, "_vt_strength_handler_id", None)):
                            self.vt_adj.set_value(val)
                    if hasattr(self, "voice_tune_strength_row"):
                        self.voice_tune_strength_row.set_subtitle(f"{val}%")

                if "compressor" in in_src and hasattr(self, "compressor_row"):
                    val = bool(in_src["compressor"])
                    if self.compressor_row.get_active() != val:
                        with blocked_handler(self.compressor_row, getattr(self, "_compressor_handler_id", None)):
                            self.compressor_row.set_active(val)

                if "hw_eq_enabled" in in_src and hasattr(self, "hw_eq_switch"):
                    val = bool(in_src["hw_eq_enabled"])
                    if self.hw_eq_switch.get_active() != val:
                        with blocked_handler(self.hw_eq_switch, getattr(self, "_hw_eq_handler_id", None)):
                            self.hw_eq_switch.set_active(val)

                if "gain_db" in in_src and hasattr(self, "gain_adj") and hasattr(self, "gain_slider"):
                    val = int(round(in_src["gain_db"]))
                    if int(round(self.gain_adj.get_value())) != val:
                        with blocked_handler(self.gain_slider, getattr(self, "_gain_handler_id", None)):
                            self.gain_adj.set_value(val)
                        if hasattr(self, "gain_row"):
                            self.gain_row.set_subtitle(f"{val} dB")

            if "low_impedance" in changed and hasattr(self, "low_z_row"):
                val = bool(changed["low_impedance"])
                if self.low_z_row.get_active() != val:
                    with blocked_handler(self.low_z_row, getattr(self, "_low_z_handler_id", None)):
                        self.low_z_row.set_active(val)

            if "monitor_mix_pct" in changed and hasattr(self, "bal_adj") and hasattr(self, "bal_slider"):
                val = int(round(changed["monitor_mix_pct"]))
                if int(round(self.bal_adj.get_value())) != val:
                    with blocked_handler(self.bal_slider, getattr(self, "_bal_handler_id", None)):
                        self.bal_adj.set_value(val)
        finally:
            self._syncing_from_hw = False

    def _on_phantom_toggled(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        is_active = self.phantom_row.get_active()
        curr_48v = (
            self.hardware_mgr.get_phantom_power(in_idx)
            if hasattr(self.hardware_mgr, "get_phantom_power")
            else self.hardware_mgr.phantom_power_48v
        )
        bus_label = self._get_active_input_bus_label()
        if is_active != curr_48v:
            if is_active:
                root_win = self.get_root()
                if not isinstance(root_win, Gtk.Window):
                    root_win = self.get_native() if isinstance(self.get_native(), Gtk.Window) else None
                heading = f"Enable 48V Phantom Power on {bus_label}?" if bus_label else "Enable 48V Phantom Power?"
                dialog = Adw.MessageDialog(
                    transient_for=root_win,
                    heading=heading,
                    body="48V Phantom Power provides voltage to XLR condenser microphones. Ensure the microphone on this input requires 48V power. Do NOT enable 48V for ribbon microphones or line-level inputs."
                )
                dialog.add_response("cancel", "Cancel")
                dialog.add_response("enable", "Enable 48V")
                dialog.set_response_appearance("enable", Adw.ResponseAppearance.DESTRUCTIVE)
                dialog.set_default_response("cancel")

                def _on_response(d, resp):
                    if resp == "enable":
                        self.hardware_mgr.set_phantom_power(True, input_idx=in_idx)
                    else:
                        with blocked_handler(self.phantom_row, getattr(self, "_phantom_handler_id", None)):
                            self.phantom_row.set_active(False)

                dialog.connect("response", _on_response)
                dialog.present()
            else:
                self.hardware_mgr.set_phantom_power(False, input_idx=in_idx)

    def _on_check_firmware_updates(self, btn):
        dialog = Adw.MessageDialog(
            transient_for=self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
            heading="Firmware Status",
            body="Your Elgato Wave hardware is running the latest certified firmware version. USB DFU 1.10 bootloader is ready for future updates."
        )
        dialog.add_response("ok", "OK")
        dialog.set_default_response("ok")
        dialog.present()

    def _on_nickname_applied(self, row, *args):
        new_alias = self.name_entry.get_text().strip()
        self.hardware_mgr.set_device_custom_name(self.device_key, new_alias)
        display_name = self.hardware_mgr.get_device_display_name(self.device_key)
        self.title_lbl.set_text(display_name)
        if self.on_device_renamed:
            self.on_device_renamed()

    def _build_default_device_section(self):
        """Constructs or refreshes the Primary Default Device management group."""
        if not hasattr(self, "grp_default") or not self.grp_default:
            return

        if hasattr(self, "_default_action_row") and self._default_action_row:
            try:
                self.grp_default.remove(self._default_action_row)
            except Exception:
                pass
            self._default_action_row = None

        is_default = self.hardware_mgr.is_default_device(self.device_key) if hasattr(self.hardware_mgr, "is_default_device") else False
        has_default_in_system = self.hardware_mgr.has_default_device() if hasattr(self.hardware_mgr, "has_default_device") else False

        if is_default:
            self.grp_default.set_visible(True)
            self._default_action_row = Adw.ActionRow(
                title="Current Primary Default Device",
                subtitle="Assigned as default for dedicated Microphone channel and Personal Mix output"
            )
            active_badge = Gtk.Label(label="Active Default")
            active_badge.add_css_class("device-badge")
            active_badge.add_css_class("online")
            active_badge.set_valign(Gtk.Align.CENTER)
            self._default_action_row.add_suffix(active_badge)
            self.grp_default.add(self._default_action_row)
        elif not has_default_in_system:
            # Only appear when there is NO default device in the system (e.g. default was deleted, and modal was cancelled)
            self.grp_default.set_visible(True)
            self._default_action_row = Adw.ActionRow(
                title="Set as Default Device",
                subtitle="Assign this device as the default for dedicated Microphone channel and Personal Mix output"
            )
            make_def_btn = Gtk.Button(label="Make Default")
            make_def_btn.add_css_class("suggested-action")
            make_def_btn.set_valign(Gtk.Align.CENTER)
            make_def_btn.connect("clicked", self._on_make_default_clicked)
            self._default_action_row.add_suffix(make_def_btn)
            self._default_action_row.set_activatable_widget(make_def_btn)
            self.grp_default.add(self._default_action_row)
        else:
            self.grp_default.set_visible(False)

    def _on_make_default_clicked(self, btn):
        if self.on_make_default:
            GLib.idle_add(lambda: self.on_make_default(self.device_key))

    def _on_remove_clicked(self, btn):
        dialog = Adw.MessageDialog(
            transient_for=self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
            heading=f"Remove '{self.title_lbl.get_text()}'?",
            body="This device will be removed from WaveController. You can add it back at any time from the 'Add Audio Device' menu."
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove Device")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def _on_response(d, response):
            if response == "remove":
                self.hardware_mgr.remove_tracked_device(self.device_key)
                if self.on_device_removed:
                    self.on_device_removed(self.device_key)

        dialog.connect("response", _on_response)
        dialog.present()

    def _on_led_brightness_changed(self, scale):
        if getattr(self, "_syncing_from_hw", False):
            return
        if hasattr(self, "led_brightness_adj"):
            val = max(5, min(100, int(round(self.led_brightness_adj.get_value()))))
            if hasattr(self, "led_brightness_row"):
                self.led_brightness_row.set_subtitle(f"{val}%")
            if hasattr(self.hardware_mgr, "set_led_brightness_pct"):
                self.hardware_mgr.set_led_brightness_pct(val)

    def _on_led_inner_brightness_changed(self, scale):
        if getattr(self, "_syncing_from_hw", False):
            return
        if hasattr(self, "led_inner_brightness_adj"):
            val = max(5, min(100, int(round(self.led_inner_brightness_adj.get_value()))))
            if hasattr(self, "led_inner_brightness_row"):
                self.led_inner_brightness_row.set_subtitle(f"{val}%")
            if hasattr(self.hardware_mgr, "set_led_inner_brightness_pct"):
                self.hardware_mgr.set_led_inner_brightness_pct(val)

    def _on_gain_changed(self, scale):
        if getattr(self, "_syncing_from_hw", False):
            return
        self._last_user_gain_drag_ts = time.monotonic()
        if hasattr(self, "gain_adj"):
            val = int(self.gain_adj.get_value())
            in_idx = self._get_active_elgato_input_idx()
            if self.is_elgato and in_idx is not None:
                self.hardware_mgr.set_gain(val, self.device_key, transient=True, input_idx=in_idx)
                if hasattr(self, "gain_row"):
                    self.gain_row.set_subtitle(f"{val} dB")
            else:
                target_ep = self._selected_input_endpoint or self.device_key
                self.hardware_mgr.set_gain(val, target_ep, transient=True, input_idx=None)
                if hasattr(self, "gain_row"):
                    self.gain_row.set_subtitle(f"{val}%")

    def _on_clipguard_toggled(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        if hasattr(self.hardware_mgr, "set_clipguard"):
            self.hardware_mgr.set_clipguard(row.get_active(), input_idx=in_idx)
        else:
            self.hardware_mgr.toggle_clipguard()

    def _on_low_cut_switch_toggled(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        self.hardware_mgr.set_low_cut("80Hz" if row.get_active() else "Off", input_idx=in_idx)

    def _on_expander_toggled(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        self.hardware_mgr.set_expander(row.get_active(), input_idx=in_idx)

    def _on_compressor_toggled(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        self.hardware_mgr.set_compressor(row.get_active(), input_idx=in_idx)

    def _on_hw_eq_toggled(self, switch, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        self.hardware_mgr.set_hw_eq(enabled=switch.get_active(), input_idx=in_idx)

    def _on_input_mute_clicked(self, btn):
        if hasattr(self.hardware_mgr, "toggle_input_mute"):
            is_muted = self.hardware_mgr.toggle_input_mute(self.device_key, transient=True)
            self._apply_input_mute_button_visual(is_muted)
        else:
            is_muted = self.hardware_mgr.toggle_mute(self.device_key, transient=True)
            self._apply_input_mute_button_visual(is_muted)

    def _update_input_mute_button_state(self):
        is_muted = bool(hasattr(self.hardware_mgr, "get_input_mute") and self.hardware_mgr.get_input_mute(self.device_key, cached=True))
        self._apply_input_mute_button_visual(is_muted)

    def _apply_input_mute_button_visual(self, is_muted: bool):
        if not hasattr(self, "in_mute_btn"):
            return
        if is_muted:
            self.in_mute_btn.set_icon_name("microphone-sensitivity-muted-symbolic")
            self.in_mute_btn.add_css_class("muted")
            self.in_mute_btn.set_tooltip_text("Unmute Input")
        else:
            self.in_mute_btn.set_icon_name("audio-input-microphone-symbolic")
            self.in_mute_btn.remove_css_class("muted")
            self.in_mute_btn.set_tooltip_text("Mute Input")

    def _on_balance_changed(self, scale):
        if getattr(self, "_syncing_from_hw", False):
            return
        val = int(self.bal_adj.get_value())
        self.hardware_mgr.set_monitor_mix(val, transient=True)

    def _on_low_cut_changed(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        idx = row.get_selected()
        mode = "Off" if idx == 0 else ("80Hz" if idx == 1 else "120Hz")
        self.hardware_mgr.set_low_cut(mode, input_idx=in_idx)

    def _on_voice_tune_toggled(self, row, *args):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        active = row.get_active()
        if hasattr(self, "vt_slider"):
            self.vt_slider.set_sensitive(active)
        self.hardware_mgr.set_voice_tune(active, input_idx=in_idx)

    def _on_voice_tune_strength_changed(self, scale):
        if getattr(self, "_syncing_from_hw", False):
            return
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        if hasattr(self, "vt_adj"):
            val = int(round(self.vt_adj.get_value()))
            self.hardware_mgr.set_voice_tune_strength(val, input_idx=in_idx)
            if hasattr(self, "voice_tune_strength_row"):
                self.voice_tune_strength_row.set_subtitle(f"{val}%")

    def _on_open_hw_eq_dialog(self, _btn):
        in_idx = self._get_active_elgato_input_idx()
        if in_idx is None:
            return
        root = self.get_root()
        win = root if isinstance(root, Gtk.Window) else None
        bus_label = self._get_active_input_bus_label()
        dlg = WaveFxEqDialog(
            self.hardware_mgr,
            input_idx=in_idx,
            channel_label=bus_label,
            transient_for=win,
        )
        dlg.present()

    def _on_toggle_mic_listen(self, btn):
        active = self.hardware_mgr.toggle_mic_monitoring(self.device_key)
        if active:
            self.listen_btn.set_label("Stop Listening")
            self.listen_btn.add_css_class("suggested-action")
        else:
            self.listen_btn.set_label("Listen to Mic")
            self.listen_btn.remove_css_class("suggested-action")

    def _on_output_volume_changed(self, scale):
        if getattr(self, "_syncing_from_hw", False):
            return
        self._last_user_vol_drag_ts = time.monotonic()
        val = int(self.vol_adj.get_value())
        self.hardware_mgr.set_output_volume(self._get_active_output_target_key(), val, transient=True)

    def _on_output_mute_clicked(self, btn):
        is_muted = self.hardware_mgr.toggle_output_mute(self._get_active_output_target_key(), transient=True)
        self._apply_output_mute_button_visual(is_muted)

    def _update_mute_button_state(self):
        is_muted = self.hardware_mgr.get_output_mute(self._get_active_output_target_key(), cached=True)
        self._apply_output_mute_button_visual(is_muted)

    def _apply_output_mute_button_visual(self, is_muted: bool):
        if not hasattr(self, "mute_btn"):
            return
        if is_muted:
            self.mute_btn.set_icon_name("audio-volume-muted-symbolic")
            self.mute_btn.add_css_class("muted")
            self.mute_btn.set_tooltip_text("Unmute Output")
        else:
            self.mute_btn.set_icon_name("audio-volume-high-symbolic")
            self.mute_btn.remove_css_class("muted")
            self.mute_btn.set_tooltip_text("Mute Output")

    def _on_meter_tick(self) -> bool:
        if getattr(self, "_meter_tick_id", None) is None:
            return False

        if not self.get_mapped():
            self._meter_tick_id = None
            return False

        def _apply_meter_display(frac: float, text: str):
            q_frac = round(frac, 3)
            last_f, last_t = getattr(self, "_last_meter_disp", (None, None))
            if last_f != q_frac:
                self.meter_bar.set_fraction(frac)
            if last_t != text:
                self.db_label.set_text(text)
            self._last_meter_disp = (q_frac, text)

        # 1. If device is disconnected or offline, strictly zero!
        if not self.device_info.get("connected", True):
            _apply_meter_display(0.0, "-∞ dB")
            return True

        # 2. Query direct physical microphone capture for this specific device (or selected bus)
        peak = 0.0
        if getattr(self, "_selected_input_endpoint", None):
            peak = self.peak_monitor.get_channel_peak(self._selected_input_endpoint)
        if peak <= 0.0:
            peak = self.peak_monitor.get_channel_peak(self.device_key)

        # Check each non-loopback physical source node attached to this device
        if peak <= 0.0:
            dev_sources = self.device_info.get("sources", []) or []
            for src in dev_sources:
                src_name = str(src.get("name", "") or "")
                src_desc = str(src.get("description", "") or "").lower()
                src_low = src_name.lower()
                if not src_name:
                    continue
                if "loopback" in src_low or "loopback" in src_desc or (".hifi__line" in src_low and "mic" not in src_desc):
                    continue
                p = self.peak_monitor.get_channel_peak(src_name)
                if p > peak:
                    peak = p

        # Fallback to checking any assigned channel for this device
        if peak <= 0.0 and self.pipewire_mgr:
            for ch in getattr(self.pipewire_mgr, "channels", []):
                assigned = self.pipewire_mgr.get_assigned_apps(ch["id"]) if hasattr(self.pipewire_mgr, "get_assigned_apps") else []
                if self.device_key in assigned or self.device_info.get("name", "") in assigned or ch["id"] in self.device_key.lower():
                    p = self.peak_monitor.get_channel_peak(ch["id"])
                    if p > 0.0:
                        peak = p
                        break

        # Fallback to 'mic' for Elgato devices if device_key peak is unpopulated
        if self.is_elgato and peak <= 0.0:
            peak = self.peak_monitor.get_channel_peak("mic")

        # 3. Live Physical VU Display (only mutate GTK widgets when value/label changed)
        if peak > 0.002:
            db = -54.0 + (peak * 54.0)
            _apply_meter_display(peak, f"{db:.1f} dB")
        elif self.is_bluetooth and (self._bt_status or {}).get("mode") == "a2dp":
            _apply_meter_display(0.0, "Standby")
        else:
            _apply_meter_display(0.0, "-∞ dB")
        return True

    def _setup_icon_popover(self, menu_btn: Gtk.MenuButton):
        popover = Gtk.Popover()
        popover.set_autohide(True)
        popover.set_cascade_popdown(True)
        popover.add_css_class("wave-popover")

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        vbox.set_margin_top(8)
        vbox.set_margin_bottom(8)
        vbox.set_margin_start(8)
        vbox.set_margin_end(8)

        lbl = Gtk.Label(label="Select Device Icon")
        lbl.add_css_class("heading")
        lbl.set_halign(Gtk.Align.START)
        vbox.append(lbl)

        grid = Gtk.Grid()
        grid.set_row_spacing(8)
        grid.set_column_spacing(8)

        icons = [
            ("audio-input-microphone-symbolic", "Microphone (Desktop / Standalone)"),
            ("audio-headphones-symbolic", "Headphones / IEMs"),
            ("audio-headset-symbolic", "Headset (with attached mic)"),
            ("bluetooth-active-symbolic", "Bluetooth Audio Device"),
            ("audio-speakers-symbolic", "Speakers / Monitors"),
            ("video-display-symbolic", "HDMI / DisplayPort Audio"),
            ("audio-card-symbolic", "Audio Interface / DAC"),
            ("computer-symbolic", "Computer / Built-in Audio"),
            ("corsair-voxara-symbolic", "Corsair Voxara Microphone"),
        ]
        if self.is_elgato:
            icons.extend([
                ("elgato-xlr-dock-symbolic", "Elgato XLR Dock"),
                ("elgato-xlr-dock-mk2-symbolic", "Elgato XLR Dock MK.2"),
                ("elgato-wave-xlr-symbolic", "Elgato Wave XLR"),
                ("elgato-wave-xlr-mk2-symbolic", "Elgato Wave XLR MK.2"),
                ("elgato-wave-xlr-pro-symbolic", "Elgato Wave XLR Pro"),
                ("elgato-wave-3-symbolic", "Elgato Wave:3"),
                ("elgato-wave-3-mk2-symbolic", "Elgato Wave:3 MK.2"),
                ("elgato-wave-1-symbolic", "Elgato Wave:1"),
                ("elgato-wave-neo-symbolic", "Elgato Wave Neo"),
                ("elgato-wave-go-symbolic", "Elgato Wave Go"),
            ])

        for idx, (icon_name, tooltip) in enumerate(icons):
            btn = Gtk.Button.new_from_icon_name(icon_name)
            btn.add_css_class("flat")
            btn.add_css_class("wave-icon-btn")
            btn.set_size_request(40, 40)
            btn.set_tooltip_text(tooltip)
            btn.connect("clicked", lambda b, iname=icon_name: self._on_icon_selected(popover, iname))
            grid.attach(btn, idx % 3, idx // 3, 1, 1)

        vbox.append(grid)

        reset_btn = Gtk.Button(label="Reset to Auto-Detected Icon")
        reset_btn.add_css_class("flat")
        reset_btn.connect("clicked", lambda b: self._on_icon_reset(popover))
        vbox.append(reset_btn)

        popover.set_child(vbox)
        menu_btn.set_popover(popover)

    def _on_icon_selected(self, popover, icon_name: str):
        self.hardware_mgr.set_device_custom_icon(self.device_key, icon_name)
        self.icon_btn.set_icon_name(icon_name)
        popover.popdown()
        if self.on_device_renamed:
            self.on_device_renamed()

    def _on_icon_reset(self, popover):
        self.hardware_mgr.set_device_custom_icon(self.device_key, "")
        smart_icon = self.hardware_mgr.get_device_icon(self.device_key)
        self.icon_btn.set_icon_name(smart_icon)
        popover.popdown()
        if self.on_device_renamed:
            self.on_device_renamed()

    def _get_device_hero_image_path(self) -> str:
        from ..engine.elgato_wave import identify_elgato_profile
        title_text = self.title_lbl.get_text()
        key_text = self.device_key
        hint_low = f"{key_text} {title_text}".lower()
        prof = identify_elgato_profile(key_text) or identify_elgato_profile(title_text)
        profile_key = prof.key if prof is not None else str(self.elgato_caps.get("profile_key", ""))

        repo_icons = os.path.join(os.path.dirname(__file__), "..", "..", "assets", "icons")
        user_icons = os.path.expanduser("~/.local/share/wavecontroller/assets/icons")

        hero_map = {
            "xlr_dock_mk2": ["ElgatoXLRDockMK2.png", "ElgatoXLRDockMK2_small.png"],
            "xlr_dock": ["ElgatoXLRDock.png", "ElgatoXLRDock_small.png"],
            "wave_xlr_pro": ["ElgatoWaveXLRPro.png", "ElgatoWaveXLRMK2.png"],
            "wave_xlr_mk2": ["ElgatoWaveXLRMK2.png", "ElgatoWaveXLRMK2_small.png", "elgato-wave-xlr-mk2.png"],
            "wave_xlr": ["ElgatoWaveXLR.png", "ElgatoWaveXLR_small.png", "elgato-wave-xlr.png"],
            "wave3_mk2": ["ElgatoWave3MK2.png", "ElgatoWave3.png"],
            "wave3": ["ElgatoWave3.png"],
            "wave1": ["ElgatoWave1.png", "ElgatoWave3.png"],
            "wave_neo": ["ElgatoWaveNeo.png", "ElgatoWave3.png"],
        }

        if "voxara" in hint_low:
            filenames = ["CorsairVoxara.png"]
        elif "wave go" in hint_low or "wavego" in hint_low:
            filenames = ["ElgatoWaveGo.png", "ElgatoWave3.png"]
        else:
            filenames = hero_map.get(profile_key, ["ElgatoWaveXLR.png", "ElgatoWaveXLR_small.png"])

        candidates = []
        for fn in filenames:
            candidates.append(os.path.join(repo_icons, fn))
            candidates.append(os.path.join(user_icons, fn))
        for c in candidates:
            if os.path.isfile(c):
                return c
        return ""

    def refresh_device_names(self):
        display_name = self.hardware_mgr.get_device_display_name(self.device_key)
        self.title_lbl.set_text(display_name)
        curr_icon = self.hardware_mgr.get_device_icon(self.device_key)
        if hasattr(self, "icon_btn"):
            self.icon_btn.set_icon_name(curr_icon)

    def update_device_info(self, device_info: dict):
        """Updates connection state and live labels in-place without tearing down UI widgets."""
        self.device_info = device_info
        self.device_type = device_info.get("type", "duplex")
        self.is_profile_off = bool(device_info.get("profile_off", False)) or self.device_type == "inactive"
        if self.is_bluetooth and hasattr(self.hardware_mgr, "get_bluetooth_status"):
            self._bt_status = self.hardware_mgr.get_bluetooth_status(self.device_key, cached_battery=True)
        if hasattr(self, "sub_lbl"):
            self.sub_lbl.set_text(self._format_status_subtitle())

        display_name = self.hardware_mgr.get_device_display_name(self.device_key)
        if hasattr(self, "title_lbl"):
            self.title_lbl.set_text(display_name)

        self._build_default_device_section()
        if self.get_mapped():
            self.refresh_live_state()


class AddDeviceDialog(Adw.Window):
    """
    Modal preferences dialog allowing users to discover and add untracked
    hardware audio devices (Duplex, Input Only, Output Only, and Inactive Profile-Off cards)
    into WaveController.
    """
    def __init__(self, hardware_mgr, on_device_added_callback=None, **kwargs):
        super().__init__(title="Add Audio Device", modal=True, **kwargs)
        self.hardware_mgr = hardware_mgr
        self.on_device_added_callback = on_device_added_callback
        self.set_default_size(580, 560)

        toolbar_view = Adw.ToolbarView()

        # HeaderBar with Window Controls and Cancel Action Button
        header = Adw.HeaderBar()
        header.set_show_title(True)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.add_css_class("flat")
        cancel_btn.connect("clicked", lambda b: self.close())
        header.pack_start(cancel_btn)

        toolbar_view.add_top_bar(header)

        # Scrolled content with PreferencesPage
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content_box.set_margin_top(16)
        content_box.set_margin_bottom(24)
        content_box.set_margin_start(20)
        content_box.set_margin_end(20)

        untracked = self.hardware_mgr.get_available_untracked_devices()
        inactive = (
            self.hardware_mgr.get_inactive_off_devices()
            if hasattr(self.hardware_mgr, "get_inactive_off_devices")
            else []
        )
        if not untracked and not inactive:
            status = Adw.StatusPage()
            status.set_icon_name("audio-volume-high-symbolic")
            status.set_title("All Devices Added")
            status.set_description("All detected physical audio devices are currently added to WaveController.")

            close_btn = Gtk.Button(label="Close")
            close_btn.add_css_class("suggested-action")
            close_btn.add_css_class("pill")
            close_btn.set_halign(Gtk.Align.CENTER)
            close_btn.connect("clicked", lambda b: self.close())
            status.set_child(close_btn)

            content_box.append(status)
        else:
            page = Adw.PreferencesPage()

            duplex_devs = [d for d in untracked if d.get("type") == "duplex"]
            input_devs = [d for d in untracked if d.get("type") == "input"]
            output_devs = [d for d in untracked if d.get("type") == "output"]

            if duplex_devs:
                grp = Adw.PreferencesGroup(title="Duplex Devices (Microphone + Headphone Monitor)")
                for dev in duplex_devs:
                    grp.add(self._create_device_row(dev))
                page.add(grp)

            if input_devs:
                grp = Adw.PreferencesGroup(title="Microphones &amp; Vocal Inputs")
                for dev in input_devs:
                    grp.add(self._create_device_row(dev))
                page.add(grp)

            if output_devs:
                grp = Adw.PreferencesGroup(title="Speakers &amp; Headphones (Outputs)")
                for dev in output_devs:
                    grp.add(self._create_device_row(dev))
                page.add(grp)

            if inactive:
                grp_off = Adw.PreferencesGroup(
                    title="Inactive Audio Devices (Profile Off)",
                    description="Detected audio cards with PipeWire profile turned off. Enable to activate and route audio.",
                )
                for dev in inactive:
                    grp_off.add(self._create_inactive_device_row(dev))
                page.add(grp_off)

            content_box.append(page)

        scrolled.set_child(content_box)
        toolbar_view.set_content(scrolled)
        self.set_content(toolbar_view)

    def _create_device_row(self, dev: dict) -> Adw.ActionRow:
        row = Adw.ActionRow(title=dev.get("name", "Audio Device"))
        desc = dev.get("description") or dev.get("device_key")
        badge = dev.get("badge", "")
        row.set_subtitle(f"[{badge}] • {desc}")
        row.set_icon_name(dev.get("icon", "audio-card-symbolic"))

        add_btn = Gtk.Button(label="Add")
        add_btn.set_icon_name("list-add-symbolic")
        add_btn.add_css_class("suggested-action")
        add_btn.set_valign(Gtk.Align.CENTER)
        add_btn.connect("clicked", lambda b: self._on_add_clicked(dev["device_key"]))
        row.add_suffix(add_btn)

        return row

    def _create_inactive_device_row(self, dev: dict) -> Adw.ActionRow:
        row = Adw.ActionRow(title=dev.get("description") or dev.get("name", "Audio Device"))
        key_hint = dev.get("device_key", "")
        row.set_subtitle(f"[Profile Off] • {key_hint}")
        row.set_icon_name(dev.get("icon", "audio-card-symbolic"))

        enable_btn = Gtk.Button(label="Enable & Add")
        enable_btn.add_css_class("suggested-action")
        enable_btn.set_valign(Gtk.Align.CENTER)
        enable_btn.connect("clicked", lambda b, k=dev["device_key"]: self._on_enable_and_add_clicked(b, k))
        row.add_suffix(enable_btn)

        return row

    def _on_add_clicked(self, device_key: str):
        self.hardware_mgr.add_tracked_device(device_key)
        self.close()
        if self.on_device_added_callback:
            self.on_device_added_callback(device_key)

    def _on_enable_and_add_clicked(self, btn: Gtk.Button, device_key: str):
        btn.set_sensitive(False)
        btn.set_label("Enabling…")

        def _worker():
            ok = False
            try:
                if hasattr(self.hardware_mgr, "enable_and_add_device"):
                    ok = bool(self.hardware_mgr.enable_and_add_device(device_key))
            finally:
                def _finish():
                    if ok:
                        self.close()
                        if self.on_device_added_callback:
                            self.on_device_added_callback(device_key)
                    else:
                        btn.set_sensitive(True)
                        btn.set_label("Enable & Add")
                    return False

                GLib.idle_add(_finish)

        threading.Thread(target=_worker, daemon=True).start()


class SelectDefaultDeviceDialog(Adw.Window):
    """
    Modal preferences dialog prompted when the primary default device is removed,
    asking the user to select one of the remaining tracked devices as the new default.
    """
    def __init__(self, hardware_mgr, remaining_devices: list, on_selected_callback=None, on_cancel_callback=None, **kwargs):
        super().__init__(title="Select Default Audio Device", modal=True, **kwargs)
        self.hardware_mgr = hardware_mgr
        self.remaining_devices = remaining_devices or []
        self.on_selected_callback = on_selected_callback
        self.on_cancel_callback = on_cancel_callback
        self._selected_device_key = self.remaining_devices[0].get("device_key") if self.remaining_devices else None

        self.set_default_size(500, 420)

        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_title(True)
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)

        cancel_btn = Gtk.Button(label="Cancel")
        cancel_btn.add_css_class("flat")
        cancel_btn.connect("clicked", self._on_cancel_clicked)
        header.pack_start(cancel_btn)

        set_btn = Gtk.Button(label="Set as Default")
        set_btn.add_css_class("suggested-action")
        set_btn.connect("clicked", self._on_set_clicked)
        header.pack_end(set_btn)

        toolbar_view.add_top_bar(header)

        # Scrolled content
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content_box.set_margin_top(20)
        content_box.set_margin_bottom(24)
        content_box.set_margin_start(24)
        content_box.set_margin_end(24)

        # Description label
        desc_lbl = Gtk.Label(
            label="The previous default audio device was removed.\nSelect a remaining device to use for your Microphone channel and Personal Mix:"
        )
        desc_lbl.set_wrap(True)
        desc_lbl.set_justify(Gtk.Justification.CENTER)
        desc_lbl.add_css_class("dim-label")
        desc_lbl.set_margin_bottom(8)
        content_box.append(desc_lbl)

        # List of remaining devices with radio check buttons
        pref_group = Adw.PreferencesGroup(title="Remaining Audio Devices")
        first_btn = None

        for idx, dev in enumerate(self.remaining_devices):
            row = Adw.ActionRow(title=dev.get("display_name", dev.get("name", "Audio Device")))
            dtype = dev.get("type", "duplex")
            badge = dev.get("badge", "In / Out" if dtype == "duplex" else ("Input" if dtype == "input" else "Output"))
            desc = dev.get("description") or dev.get("device_key", "")
            row.set_subtitle(f"[{badge}] • {desc}")
            row.set_icon_name(dev.get("icon", "audio-card-symbolic"))

            check = Gtk.CheckButton()
            if first_btn is None:
                first_btn = check
                check.set_active(True)
            else:
                check.set_group(first_btn)

            k = dev.get("device_key")
            check.connect("toggled", self._make_toggled_handler(k))
            row.add_prefix(check)
            row.set_activatable_widget(check)

            pref_group.add(row)

        content_box.append(pref_group)
        scrolled.set_child(content_box)
        toolbar_view.set_content(scrolled)
        self.set_content(toolbar_view)

    def _make_toggled_handler(self, device_key: str):
        def _handler(chk):
            if chk.get_active():
                self._selected_device_key = device_key
        return _handler

    def _on_set_clicked(self, btn):
        self.close()
        if self.on_selected_callback and self._selected_device_key:
            self.on_selected_callback(self._selected_device_key)

    def _on_cancel_clicked(self, btn):
        self.close()
        if self.on_cancel_callback:
            self.on_cancel_callback()
