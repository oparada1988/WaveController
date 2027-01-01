import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, GLib, Pango

from ..engine.config_manager import config_manager
from ..engine.plugins import plugin_scanner, fx_manager
from ..utils.logger import get_logger
from .wave_fx_eq_dialog import WaveFxEqDialog

log = get_logger("FXSidebar")


class FXSidebar(Gtk.Box):
    """Right-side inspector for the selected microphone channel's effects."""

    EFFECTS = [
        ("dsp_noise_suppression", "AI Noise Suppression", "Neural background noise removal", True),
        ("dsp_noise_gate", "Noise Gate", "Eliminates room hiss and breath bleed", False),
        ("dsp_equalizer", "Parametric Equalizer", "3-band vocal tone shaping", True),
        ("dsp_compressor", "Vocal Compressor", "Smooth broadcast leveling", True),
        ("dsp_deesser", "Vocal De-Esser", "Harsh sibilance smoothing", False),
        ("dsp_limiter", "Peak Limiter", "Brickwall output guard", True),
        ("dsp_highpass", "Low-Cut Filter", "High-pass rumble guard", True),
    ]

    def __init__(self, pipewire_mgr, hardware_mgr=None, on_closed=None, on_fx_changed=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.pipewire_mgr = pipewire_mgr
        self.hardware_mgr = hardware_mgr
        self.on_closed = on_closed
        self.on_fx_changed = on_fx_changed
        self.channel_info = None
        self._eq_dialogs = {}
        self.add_css_class("fx-sidebar")
        self.set_size_request(280, -1)
        self.set_hexpand(False)
        self.set_halign(Gtk.Align.END)
        self.set_vexpand(True)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header.add_css_class("fx-sidebar-header")
        self.title_label = Gtk.Label(label="Audio Effects")
        self.title_label.add_css_class("wave-sidebar-title")
        self.title_label.set_halign(Gtk.Align.START)
        self.title_label.set_hexpand(True)
        header.append(self.title_label)
        close_button = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_button.add_css_class("flat")
        close_button.add_css_class("wave-icon-btn")
        close_button.set_tooltip_text("Close effects sidebar")
        close_button.connect("clicked", self._on_close_clicked)
        header.append(close_button)
        self.append(header)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.content.set_margin_start(14)
        self.content.set_margin_end(14)
        self.content.set_margin_bottom(16)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        scroll.set_child(self.content)
        self.append(scroll)

    def show_channel(self, channel_info: dict):
        self.channel_info = dict(channel_info)
        self._rebuild()

    def _on_close_clicked(self, _button):
        if self.on_closed:
            self.on_closed()

    def _channel_config(self):
        channel_id = self.channel_info["id"]
        channel_fx = config_manager.get("channel_fx", {})
        return dict(channel_fx.get(channel_id, {}))

    def _ensure_channel_config(self):
        channel_id = self.channel_info["id"]
        config = dict(config_manager.get("channel_fx", {}))
        if channel_id not in config:
            config[channel_id] = {
                "enabled": False,
                **{key: config_manager.get(key, default) for key, _, _, default in self.EFFECTS},
            }
        else:
            config[channel_id] = dict(config[channel_id])
        return config

    def _save_setting(self, key, value, reload_chain=True):
        config = self._ensure_channel_config()
        channel_id = self.channel_info["id"]
        config[channel_id][key] = value
        config_manager.set("channel_fx", config, immediate=True)
        if reload_chain and self.pipewire_mgr:
            self.pipewire_mgr.reload_channel_fx(channel_id)
        if self.on_fx_changed:
            self.on_fx_changed(channel_id)

    def _save_external_enabled(self, plugin_id, enabled):
        config = self._ensure_channel_config()
        channel_id = self.channel_info["id"]
        plugins = dict(config[channel_id].get("external_plugins", {}))
        plugins[plugin_id] = bool(enabled)
        config[channel_id]["external_plugins"] = plugins
        config_manager.set("channel_fx", config, immediate=True)
        if self.pipewire_mgr:
            self.pipewire_mgr.reload_channel_fx(channel_id)
        if self.on_fx_changed:
            self.on_fx_changed(channel_id)

    def _save_intensity(self, key, value, external=False):
        config = self._ensure_channel_config()
        channel_id = self.channel_info["id"]
        if external:
            intensity_map = dict(config[channel_id].get("external_plugin_intensity", {}))
            intensity_map[key] = int(value)
            config[channel_id]["external_plugin_intensity"] = intensity_map
        else:
            config[channel_id][f"{key}_intensity"] = int(value)
        config_manager.set("channel_fx", config, immediate=True)

    def _apply_intensity(self, key, value, external=False):
        channel_id = self.channel_info["id"]
        try:
            chain = self.pipewire_mgr.fx_manager.get_chain(channel_id)
            updated = (
                chain.update_external_plugin_intensity_live(key, value)
                if external else chain.update_builtin_intensity_live(key, value)
            )
            if not updated:
                self.pipewire_mgr.reload_channel_fx(channel_id)
        except Exception:
            log.exception("Failed to apply FX intensity for channel '%s'", channel_id)
            self.pipewire_mgr.reload_channel_fx(channel_id)

    def _hostable_external_plugins(self):
        globally_enabled = config_manager.get("external_plugin_enabled", {})
        if not isinstance(globally_enabled, dict):
            globally_enabled = {}
        all_plugins = plugin_scanner.get_all_plugins()
        hostable = [p for p in all_plugins if fx_manager.is_plugin_hostable(p)]
        active_ch_ids = fx_manager.get_active_channel_external_plugin_ids()
        hide_dups = bool(config_manager.get("hide_duplicate_plugin_formats", True))
        deduped, _ = fx_manager.deduplicate_external_plugins(
            hostable, keep_ids=active_ch_ids, hide_duplicates=hide_dups
        )
        bundle_counts = fx_manager.get_bundle_plugin_counts(all_plugins)
        return sorted(
            [
                plugin for plugin in deduped
                if fx_manager.is_plugin_globally_enabled(
                    plugin,
                    globally_enabled=globally_enabled,
                    bundle_counts=bundle_counts,
                    active_channel_ids=active_ch_ids,
                )
            ],
            key=lambda plugin: (plugin.format.value, plugin.name.lower()),
        )

    def _rebuild(self):
        while child := self.content.get_first_child():
            self.content.remove(child)

        channel_config = self._channel_config()
        channel_id = self.channel_info["id"]
        channel_name = str(self.channel_info.get("name", "Microphone") or "Microphone").strip()
        channel_sub = str(self.channel_info.get("subtitle", "") or "").strip()
        header_disp = f"{channel_name} • {channel_sub}" if channel_sub else channel_name
        full_tooltip = header_disp
        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "get_assigned_apps"):
            for item in (self.pipewire_mgr.get_assigned_apps(channel_id) or []):
                s = str(item or "").strip()
                if " — " in s:
                    full_tooltip = s
                    break
        subtitle = Gtk.Label(label=header_disp)
        subtitle.add_css_class("fx-sidebar-channel")
        subtitle.set_halign(Gtk.Align.START)
        subtitle.set_ellipsize(Pango.EllipsizeMode.END)
        subtitle.set_tooltip_text(full_tooltip)
        self.content.append(subtitle)

        # Onboard Hardware Wave FX Section (Elgato MK.2 / XLR Dock MK.2 / Wave XLR Pro XLR inputs — 0 ms DSP)
        hw_overlap_map = {}
        wave_fx_input_idx = self._resolve_wave_fx_input_index()
        if wave_fx_input_idx is not None:
            hw_overlap_map = self._append_hardware_wave_fx_section(channel_id, input_idx=wave_fx_input_idx)
            self.content.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Live DSP Host Telemetry & Latency Readout
        telemetry = {}
        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "fx_manager"):
            try:
                telemetry = self.pipewire_mgr.fx_manager.get_channel_telemetry(channel_id)
            except Exception:
                telemetry = {}

        if telemetry:
            lat_ms = float(telemetry.get("total_latency_ms", 0.0))
            lat_samples = int(telemetry.get("total_latency_samples", 0))
            backend = "Native DSP" if telemetry.get("backend") == "native" else "PipeWire Filter"
            is_running = bool(telemetry.get("running", False))
            status_text = (
                f"{backend} • Latency: {lat_ms:.1f} ms ({lat_samples} smp)"
                if is_running
                else f"{backend} • Idle (0.0 ms)"
            )
            status_lbl = Gtk.Label(label=status_text)
            status_lbl.add_css_class("dim-label")
            status_lbl.add_css_class("caption")
            status_lbl.set_halign(Gtk.Align.START)
            status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            self.content.append(status_lbl)

            quarantined = telemetry.get("quarantined") or {}
            if quarantined:
                warn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                warn_lbl = Gtk.Label(
                    label=f"Auto-bypassed {len(quarantined)} faulting plugin(s)"
                )
                warn_lbl.add_css_class("warning")
                warn_lbl.add_css_class("caption")
                warn_lbl.set_halign(Gtk.Align.START)
                warn_lbl.set_hexpand(True)
                warn_lbl.set_tooltip_text(
                    " • ".join(f"{k}: {v}" for k, v in quarantined.items())
                )
                retry_btn = Gtk.Button(label="Retry")
                retry_btn.add_css_class("flat")

                def _on_retry(_btn):
                    try:
                        self.pipewire_mgr.fx_manager.get_chain(channel_id).clear_quarantine()
                        self.pipewire_mgr.reload_channel_fx(channel_id)
                    except Exception:
                        pass
                    self._rebuild()

                retry_btn.connect("clicked", _on_retry)
                warn_box.append(warn_lbl)
                warn_box.append(retry_btn)
                self.content.append(warn_box)

        master_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        master_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        master_title = Gtk.Label(label="Enable Audio Effects")
        master_title.set_halign(Gtk.Align.START)
        master_title.add_css_class("bold")
        master_text.append(master_title)
        master_description = Gtk.Label(label="Enable processing for this channel")
        master_description.set_halign(Gtk.Align.START)
        master_description.add_css_class("dim-label")
        master_description.add_css_class("caption")
        master_text.append(master_description)
        master_text.set_hexpand(True)
        master_row.append(master_text)
        master_enabled = bool(channel_config.get("enabled", False))
        master_switch = Gtk.Switch(active=master_enabled)
        master_switch.set_valign(Gtk.Align.CENTER)
        master_row.append(master_switch)
        self.content.append(master_row)

        effects_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        effects_box.set_sensitive(master_enabled)
        self.content.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self.content.append(effects_box)

        def on_master_toggled(switch, _param):
            self._save_setting("enabled", switch.get_active())
            self._rebuild()

        master_switch.connect("notify::active", on_master_toggled)

        for effect_key, title, description, default in self.EFFECTS:
            if not config_manager.get(effect_key, default):
                continue
            active = bool(channel_config.get(effect_key, config_manager.get(effect_key, default)))
            intensity = channel_config.get(f"{effect_key}_intensity", 50)
            eff_desc = description
            if hw_overlap_map.get(effect_key):
                eff_desc = f"{description} • Active in Hardware DSP"
            self._append_effect_row(effects_box, effect_key, title, eff_desc, active, intensity)

        external_plugins = self._hostable_external_plugins()
        if external_plugins:
            effects_box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            external_title = Gtk.Label(
                label="External Plugins (LV2 / VST3 / CLAP)"
                if fx_manager.is_native_host_available()
                else "External LV2 Plugins"
            )
            external_title.add_css_class("wave-sidebar-section-title")
            external_title.set_halign(Gtk.Align.START)
            effects_box.append(external_title)
            enabled = channel_config.get("external_plugins", {})
            intensities = channel_config.get("external_plugin_intensity", {})
            quarantined = telemetry.get("quarantined") or {}
            stage_map = {
                s.get("id"): s for s in (telemetry.get("stages") or []) if isinstance(s, dict)
            }
            for plugin in external_plugins:
                detail = f"{plugin.category.value} • {plugin.format.value}"
                st_info = stage_map.get(plugin.id)
                if plugin.id in quarantined:
                    detail = f"Auto-bypassed: {quarantined[plugin.id]}"
                elif st_info and st_info.get("latency_ms", 0.0) > 0.0:
                    detail += f" • {st_info['latency_ms']:.1f} ms"
                self._append_effect_row(
                    effects_box,
                    plugin.id,
                    plugin.name,
                    detail,
                    bool(enabled.get(plugin.id, False)),
                    intensities.get(plugin.id, 50),
                    external=True,
                )

    def _append_effect_row(self, container, effect_key, title, description, active, intensity, external=False):
        row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        label = Gtk.Label(label=title)
        label.set_halign(Gtk.Align.START)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_hexpand(True)
        label.set_tooltip_text(title)
        title_row.append(label)
        toggle = Gtk.Switch(active=active)
        toggle.set_valign(Gtk.Align.CENTER)
        title_row.append(toggle)
        text.append(title_row)
        detail = Gtk.Label(label=description)
        detail.add_css_class("dim-label")
        detail.add_css_class("caption")
        detail.set_halign(Gtk.Align.START)
        detail.set_ellipsize(Pango.EllipsizeMode.END)
        detail.set_tooltip_text(description)
        text.append(detail)
        row.append(text)
        slider_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        slider = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        slider.set_value(intensity)
        slider.set_draw_value(False)
        slider.set_hexpand(True)
        slider.set_sensitive(active)
        slider.add_css_class("fx-intensity-slider")
        slider.set_tooltip_text(f"{title} Intensity: {intensity}%")
        slider_row.append(slider)
        value_label = Gtk.Label(label=f"{intensity}%")
        value_label.add_css_class("fx-intensity-value")
        value_label.set_size_request(34, -1)
        value_label.set_xalign(1.0)
        slider_row.append(value_label)
        row.append(slider_row)

        def on_toggle(switch, _param):
            slider.set_sensitive(switch.get_active())
            if external:
                self._save_external_enabled(effect_key, switch.get_active())
            else:
                self._save_setting(effect_key, switch.get_active())

        debounce = {"id": None}

        def on_intensity_changed(scale):
            value = int(round(scale.get_value()))
            value_label.set_label(f"{value}%")
            slider.set_tooltip_text(f"{title} Intensity: {value}%")

            def commit():
                debounce["id"] = None
                self._save_intensity(effect_key, value, external=external)
                self._apply_intensity(effect_key, value, external=external)
                return False
            if debounce["id"] is not None:
                GLib.source_remove(debounce["id"])
            debounce["id"] = GLib.timeout_add(120, commit)

        toggle.connect("notify::active", on_toggle)
        slider.connect("value-changed", on_intensity_changed)
        container.append(row)

    def _resolve_wave_fx_input_index(self):
        """
        Returns the 0-based hardware XLR/mic input index (`0` = Input 1, `1` = Input 2) if the open
        channel is backed by Elgato MK.2 / Wave FX onboard DSP, or `None` for non-Elgato channels
        (e.g. Fifine USB mic, Bluetooth HFP), Gen-1 Elgato models, and non-XLR buses (`Line In` / `Aux In`).
        """
        if not self.hardware_mgr or not self.channel_info:
            return None
        ch_id = str(self.channel_info.get("id", "")).lower()
        ch_type = str(self.channel_info.get("type", "")).lower()
        if ch_type not in ("source", "hardware", "input", "mic") and ch_id not in ("mic", "elgato_wave_xlr", "microphone"):
            return None
        ch_name = str(self.channel_info.get("name", "")).strip()
        ch_sub = str(self.channel_info.get("subtitle", "") or "").strip()
        assigned = (
            self.pipewire_mgr.get_assigned_apps(self.channel_info["id"])
            if (self.pipewire_mgr and hasattr(self.pipewire_mgr, "get_assigned_apps"))
            else []
        )

        get_caps = (
            getattr(self.hardware_mgr, "get_device_capabilities", None)
            or getattr(self.hardware_mgr, "get_elgato_capabilities", None)
        )
        if not callable(get_caps):
            return None

        # Resolve capabilities strictly for THIS channel's own backing device
        ch_caps = {}
        if assigned:
            for tok in assigned:
                c = get_caps(str(tok))
                if c.get("is_elgato"):
                    ch_caps = c
                    break
        else:
            c = get_caps(ch_name)
            if c.get("is_elgato"):
                ch_caps = c
            elif ch_id in ("mic", "elgato_wave_xlr", "microphone"):
                active_c = get_caps(None)
                if active_c.get("is_elgato"):
                    ch_caps = active_c

        if not (ch_caps.get("is_elgato") and ch_caps.get("has_wave_fx_dsp", False)):
            return None

        if hasattr(self.hardware_mgr, "resolve_elgato_input_index"):
            return self.hardware_mgr.resolve_elgato_input_index(
                hint=ch_name.lower(), subtitle=ch_sub, assigned_apps=assigned
            )
        return 0

    def _append_hardware_wave_fx_section(self, channel_id: str, input_idx: int = 0) -> dict:
        """Builds the zero-latency onboard Hardware Wave FX controls scoped strictly to `input_idx`."""
        hw = self.hardware_mgr
        caps = hw.get_elgato_capabilities()
        idx = max(0, int(input_idx or 0))
        num_inputs = max(1, int(caps.get("input_channels", 1)))
        ch_state = (
            hw.get_input_channel_state(idx)
            if hasattr(hw, "get_input_channel_state")
            else {}
        )
        bus_label = str(self.channel_info.get("subtitle", "") or "").strip() or (f"Input {idx + 1}" if num_inputs > 1 else "")

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sec_lbl = Gtk.Label(label="Hardware Wave FX")
        sec_lbl.add_css_class("wave-sidebar-section-title")
        sec_lbl.set_halign(Gtk.Align.START)
        sec_lbl.set_hexpand(True)
        hdr.append(sec_lbl)

        badge_text = f"HW • {bus_label} • 0 ms" if (num_inputs > 1 and bus_label) else "HW • 0 ms"
        badge = Gtk.Label(label=badge_text)
        badge.add_css_class("caption")
        badge.add_css_class("dim-label")
        badge.set_valign(Gtk.Align.CENTER)
        hdr.append(badge)
        self.content.append(hdr)

        sub = Gtk.Label(label="Onboard LEWITT DSP (zero-latency monitor + capture)")
        sub.add_css_class("dim-label")
        sub.add_css_class("caption")
        sub.set_halign(Gtk.Align.START)
        sub.set_wrap(True)
        self.content.append(sub)

        def _notify():
            if self.on_fx_changed:
                self.on_fx_changed(channel_id)

        def _make_hw_toggle(title: str, subtitle_text: str, initial: bool, on_change):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            lbl = Gtk.Label(label=title)
            lbl.set_halign(Gtk.Align.START)
            lbl.set_hexpand(True)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            lbl.set_tooltip_text(title)
            sw = Gtk.Switch(active=bool(initial))
            sw.set_valign(Gtk.Align.CENTER)
            sw.connect("notify::active", lambda s, _p: (on_change(s.get_active()), _notify()))
            top.append(lbl)
            top.append(sw)
            box.append(top)
            cap = Gtk.Label(label=subtitle_text)
            cap.add_css_class("dim-label")
            cap.add_css_class("caption")
            cap.set_halign(Gtk.Align.START)
            cap.set_ellipsize(Pango.EllipsizeMode.END)
            cap.set_tooltip_text(subtitle_text)
            box.append(cap)
            return box, sw

        def _make_param_slider(label_text: str, lo: float, hi: float, step: float, val: float, fmt_fn, commit_fn):
            pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            prow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            plbl = Gtk.Label(label=label_text)
            plbl.add_css_class("caption")
            plbl.add_css_class("dim-label")
            plbl.set_halign(Gtk.Align.START)
            plbl.set_hexpand(True)
            vlbl = Gtk.Label(label=fmt_fn(val))
            vlbl.add_css_class("fx-intensity-value")
            vlbl.set_xalign(1.0)
            prow.append(plbl)
            prow.append(vlbl)
            pbox.append(prow)

            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, lo, hi, step)
            scale.set_value(val)
            scale.set_draw_value(False)
            scale.add_css_class("fx-intensity-slider")
            deb = {"id": None}

            def _on_chg(s):
                v = s.get_value()
                vlbl.set_label(fmt_fn(v))
                if deb["id"] is not None:
                    GLib.source_remove(deb["id"])
                def _do():
                    deb["id"] = None
                    commit_fn(v)
                    return False
                deb["id"] = GLib.timeout_add(60, _do)

            scale.connect("value-changed", _on_chg)
            pbox.append(scale)
            return pbox

        # 1. Hardware Low-Cut Filter
        lc_val = ch_state.get("low_cut", getattr(hw, "low_cut_filter", "Off"))
        lc_on = str(lc_val).strip().lower() not in ("off", "0", "false", "")
        lc_box, _ = _make_hw_toggle(
            "Low-Cut Filter",
            "Onboard high-pass rumble removal",
            lc_on,
            lambda on: (hw.set_low_cut("80Hz" if on else "Off", input_idx=idx), self._rebuild()),
        )
        self.content.append(lc_box)

        # 2. Wave FX Expander + Expandable Parameters
        exp_on = bool(ch_state.get("expander", getattr(hw, "expander_enabled", False)))
        exp_box, _ = _make_hw_toggle(
            "Expander (Noise Gate)",
            "Reduces room hiss between phrases",
            exp_on,
            lambda on: (hw.set_expander(on, input_idx=idx), self._rebuild()),
        )
        self.content.append(exp_box)
        if caps.get("has_hw_dynamics_params", True):
            ep = dict(ch_state.get("hw_expander_params") or getattr(hw, "hw_expander_params", {}) or {})
            exp_drawer = Gtk.Expander(label="Tune Expander")
            exp_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            exp_inner.set_margin_top(4)
            exp_inner.set_margin_start(6)
            exp_inner.set_sensitive(exp_on)
            exp_inner.append(_make_param_slider("Threshold", -80, 0, 1, ep.get("threshold_db", -44), lambda v: f"{int(round(v))} dB", lambda v: hw.set_hw_expander_params({"threshold_db": int(round(v))}, input_idx=idx)))
            exp_inner.append(_make_param_slider("Ratio", 1.0, 10.0, 0.25, ep.get("ratio", 2.0), lambda v: f"{v:.1f}:1", lambda v: hw.set_hw_expander_params({"ratio": round(v, 2)}, input_idx=idx)))
            exp_inner.append(_make_param_slider("Attack", 1, 200, 1, ep.get("attack_ms", 10), lambda v: f"{int(round(v))} ms", lambda v: hw.set_hw_expander_params({"attack_ms": int(round(v))}, input_idx=idx)))
            exp_inner.append(_make_param_slider("Release", 10, 1000, 5, ep.get("release_ms", 200), lambda v: f"{int(round(v))} ms", lambda v: hw.set_hw_expander_params({"release_ms": int(round(v))}, input_idx=idx)))
            exp_inner.append(_make_param_slider("Range", 0, 60, 1, ep.get("range_db", 24), lambda v: f"{int(round(v))} dB", lambda v: hw.set_hw_expander_params({"range_db": int(round(v))}, input_idx=idx)))
            exp_drawer.set_child(exp_inner)
            self.content.append(exp_drawer)

        # 3. Wave FX Voice Tune + Strength
        vt_on = bool(ch_state.get("voice_tune", getattr(hw, "voice_tune_enabled", False)))
        vt_str = int(ch_state.get("voice_tune_strength", getattr(hw, "voice_tune_strength", 0)))
        vt_box, _ = _make_hw_toggle(
            "Voice Tune",
            "Onboard LEWITT vocal presence & tone",
            vt_on,
            lambda on: (hw.set_voice_tune(on, input_idx=idx), self._rebuild()),
        )
        self.content.append(vt_box)
        vt_slider_box = _make_param_slider("Strength", 0, 100, 1, vt_str, lambda v: f"{int(round(v))}%", lambda v: hw.set_voice_tune_strength(int(round(v)), input_idx=idx))
        vt_slider_box.set_sensitive(vt_on)
        self.content.append(vt_slider_box)

        # 4. Wave FX Compressor + Expandable Parameters
        cmp_on = bool(ch_state.get("compressor", getattr(hw, "compressor_enabled", False)))
        cmp_box, _ = _make_hw_toggle(
            "Compressor",
            "Onboard broadcast vocal leveling",
            cmp_on,
            lambda on: (hw.set_compressor(on, input_idx=idx), self._rebuild()),
        )
        self.content.append(cmp_box)
        if caps.get("has_hw_dynamics_params", True):
            cp = dict(ch_state.get("hw_compressor_params") or getattr(hw, "hw_compressor_params", {}) or {})
            cmp_drawer = Gtk.Expander(label="Tune Compressor")
            cmp_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            cmp_inner.set_margin_top(4)
            cmp_inner.set_margin_start(6)
            cmp_inner.set_sensitive(cmp_on)
            cmp_inner.append(_make_param_slider("Threshold", -60, 0, 1, cp.get("threshold_db", -12), lambda v: f"{int(round(v))} dB", lambda v: hw.set_hw_compressor_params({"threshold_db": int(round(v))}, input_idx=idx)))
            cmp_inner.append(_make_param_slider("Ratio", 1, 20, 1, cp.get("ratio", 4), lambda v: f"{int(round(v))}:1", lambda v: hw.set_hw_compressor_params({"ratio": int(round(v))}, input_idx=idx)))
            cmp_inner.append(_make_param_slider("Attack", 1, 200, 1, cp.get("attack_ms", 10), lambda v: f"{int(round(v))} ms", lambda v: hw.set_hw_compressor_params({"attack_ms": int(round(v))}, input_idx=idx)))
            cmp_inner.append(_make_param_slider("Release", 10, 1000, 5, cp.get("release_ms", 100), lambda v: f"{int(round(v))} ms", lambda v: hw.set_hw_compressor_params({"release_ms": int(round(v))}, input_idx=idx)))
            cmp_inner.append(_make_param_slider("Make-Up Gain", 0, 24, 1, cp.get("makeup_db", 6), lambda v: f"+{int(round(v))} dB", lambda v: hw.set_hw_compressor_params({"makeup_db": int(round(v))}, input_idx=idx)))
            cmp_drawer.set_child(cmp_inner)
            self.content.append(cmp_drawer)

        # 5. Wave FX 4-Band Parametric EQ + Interactive Curve Editor
        eq_on = bool(ch_state.get("hw_eq_enabled", getattr(hw, "hw_eq_enabled", False)))
        eq_box, _ = _make_hw_toggle(
            "4-Band Parametric EQ",
            "Onboard LEWITT hardware tonal curve",
            eq_on,
            lambda on: (hw.set_hw_eq(enabled=on, input_idx=idx), self._rebuild()),
        )
        self.content.append(eq_box)

        eq_btn = Gtk.Button(label="Edit Hardware EQ Curve…")
        eq_btn.add_css_class("pill")
        eq_btn.set_halign(Gtk.Align.FILL)

        def _open_eq(_b):
            existing = self._eq_dialogs.get(idx)
            if existing is not None:
                try:
                    existing.present()
                    return
                except Exception:
                    self._eq_dialogs.pop(idx, None)
            root = self.get_root()
            win = root if isinstance(root, Gtk.Window) else None
            dlg = WaveFxEqDialog(
                hw,
                on_changed=lambda: (_notify(), self._rebuild()),
                input_idx=idx,
                channel_label=bus_label,
                transient_for=win,
            )
            dlg.connect("close-request", lambda _d, i=idx: (self._eq_dialogs.pop(i, None), False)[1])
            self._eq_dialogs[idx] = dlg
            dlg.present()

        eq_btn.connect("clicked", _open_eq)
        self.content.append(eq_btn)

        return {
            "dsp_highpass": lc_on,
            "dsp_noise_gate": exp_on,
            "dsp_compressor": cmp_on,
            "dsp_equalizer": eq_on,
        }