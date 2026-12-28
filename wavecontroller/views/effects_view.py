import os
import subprocess
import threading
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib, Gdk

from ..engine.config_manager import config_manager
from ..engine.plugins import plugin_scanner, fx_manager, PluginFormat, AudioPlugin
from ..engine.ducking_engine import DEFAULT_DUCKING_CONFIG, normalize_ducking_config
from ..utils.gtk_helpers import blocked_handler
from ..utils.logger import get_logger

log = get_logger("EffectsView")

# Bundled LADSPA binaries copied to ~/.ladspa by install.sh to power WaveController's own
# Built-in DSP chain. The generic LADSPA scanner re-discovers these as raw plugins; hide that
# duplicate from the user-facing plugin list since they already appear as Built-in toggles above.
_BUNDLED_INTERNAL_LADSPA_FILES = {
    "fast_lookahead_limiter_1913.so",
    "gate_1410.so",
    "librnnoise_ladspa.so",
    "sc4m_1916.so",
}


def _is_hostable_external_plugin(plugin: AudioPlugin) -> bool:
    return fx_manager.is_plugin_hostable(plugin)


def _plugin_display_key(plugin: AudioPlugin) -> str:
    return "".join(ch for ch in plugin.name.lower() if ch.isalnum())


class EffectsView(Gtk.Box):
    """
    Audio Effects & VST/LV2 Plugin Rack for WaveController.
    Provides controls for native PipeWire vocal DSP chain and indexes
    external VST3, LV2, and CLAP plugins.
    """
    def __init__(self, pipewire_mgr=None, ducking_engine=None, on_global_fx_changed_callback=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.pipewire_mgr = pipewire_mgr
        self.ducking_engine = ducking_engine if ducking_engine is not None else getattr(pipewire_mgr, "ducking_engine", None)
        self.on_global_fx_changed_callback = on_global_fx_changed_callback

        self.set_margin_top(20)
        self.set_margin_bottom(20)
        self.set_margin_start(24)
        self.set_margin_end(24)

        self._plugin_rows = []
        self._dsp_switch_rows = {}
        self._engine_row = None
        self._syncing_ui = False
        self._syncing_plugin_switches = False
        self._duck_target_ch_rows = []
        self._duck_target_mx_rows = []
        self._duck_trigger_ids = []
        self._duck_meter_timer_id = None
        self._duck_save_debounce_id = None
        self._last_duck_pill_state = None

        # Title & Header
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_lbl = Gtk.Label(label="Effects Manager")
        title_lbl.add_css_class("wave-main-title")
        title_box.append(title_lbl)
        self.append(title_box)

        # Scrolled container for settings
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        pref_page = Adw.PreferencesPage()

        # Group 1: Native Microphone Vocal DSP Chain
        native_avail = fx_manager.is_native_host_available()
        if not native_avail:
            fallback_banner = Adw.Banner(
                title="Native DSP host (wavecontroller-dsp-host) not installed — using legacy PipeWire Filter-Chain (LV2 + RNNoise only)."
            )
            fallback_banner.set_revealed(True)
            self.append(fallback_banner)

        grp_fx = Adw.PreferencesGroup(
            title="Microphone DSP Chain (Native RT Host)" if native_avail else "Microphone DSP Chain (Legacy PipeWire Filter-Chain)",
            description=(
                "Real-time vocal processing with DeepFilterNet 3, LV2, VST3, and CLAP insert hosting, "
                "crash-isolated auto-bypass, and live latency reporting."
                if native_avail
                else "Running in legacy PipeWire filter-chain fallback mode (LV2 + RNNoise). Install wavecontroller-dsp-host for DeepFilterNet 3, VST3, and CLAP hosting."
            ),
        )

        def _on_toggle(key, r):
            if self._syncing_ui:
                return
            config_manager.set(key, r.get_active(), immediate=True)
            if self.pipewire_mgr:
                self.pipewire_mgr.reload_channel_fx()
            # Rebuild per-channel FX popovers so their effect list reflects this
            # global toggle immediately, without recreating channels or restarting.
            if self.on_global_fx_changed_callback:
                GLib.idle_add(self.on_global_fx_changed_callback)

        # Low-Cut / High-Pass Filter (80 Hz)
        highpass_row = Adw.SwitchRow(
            title="Low-Cut / High-Pass Filter (80 Hz)",
            subtitle="Filters out low-frequency mechanical rumble, desk thumps, and handling noise"
        )
        highpass_row.set_active(config_manager.get("dsp_highpass", True))
        highpass_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_highpass", r))
        self._dsp_switch_rows["dsp_highpass"] = (highpass_row, True)
        grp_fx.add(highpass_row)

        # AI Noise Suppression
        noise_row = Adw.SwitchRow(
            title="AI Noise Suppression",
            subtitle="Eliminates background keyboard clicks, fans, and room noise"
        )
        noise_row.set_active(config_manager.get("dsp_noise_suppression", True))
        noise_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_noise_suppression", r))
        self._dsp_switch_rows["dsp_noise_suppression"] = (noise_row, True)
        grp_fx.add(noise_row)

        # AI Denoiser Engine Selector (DeepFilterNet 3 vs RNNoise)
        if native_avail:
            engine_options = Gtk.StringList.new([
                "DeepFilterNet 3 (Studio Neural — Recommended)",
                "RNNoise (Ultra-Low Latency — ~10 ms)",
            ])
            engine_row = Adw.ComboRow(
                title="AI Noise Suppression Engine",
                subtitle="DeepFilterNet 3 preserves natural vocal fidelity; RNNoise minimizes latency",
                model=engine_options,
            )
            cur_engine = str(config_manager.get("dsp_noise_engine", "deepfilter")).strip().lower()
            engine_row.set_selected(1 if cur_engine == "rnnoise" else 0)

            def _on_engine_changed(row, _param):
                if self._syncing_ui:
                    return
                val = "rnnoise" if row.get_selected() == 1 else "deepfilter"
                config_manager.set("dsp_noise_engine", val, immediate=True)
                if self.pipewire_mgr:
                    self.pipewire_mgr.reload_channel_fx()
                if self.on_global_fx_changed_callback:
                    GLib.idle_add(self.on_global_fx_changed_callback)

            engine_row.connect("notify::selected", _on_engine_changed)
            self._engine_row = engine_row
            grp_fx.add(engine_row)

        # Broadcast Noise Gate
        gate_row = Adw.SwitchRow(
            title="Broadcast Noise Gate",
            subtitle="Mutes microphone when below speech volume threshold"
        )
        gate_row.set_active(config_manager.get("dsp_noise_gate", False))
        gate_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_noise_gate", r))
        self._dsp_switch_rows["dsp_noise_gate"] = (gate_row, False)
        grp_fx.add(gate_row)

        # Parametric EQ
        eq_row = Adw.SwitchRow(
            title="Parametric Vocal Equalizer",
            subtitle="3-Band broadcast tone shaping (Bass warmth, Presence, Vocal Air)"
        )
        eq_row.set_active(config_manager.get("dsp_equalizer", True))
        eq_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_equalizer", r))
        self._dsp_switch_rows["dsp_equalizer"] = (eq_row, True)
        grp_fx.add(eq_row)

        # Studio Compressor
        comp_row = Adw.SwitchRow(
            title="Broadcast Vocal Compressor",
            subtitle="Smooths dynamic volume spikes, elevates quiet whispers, and boosts broadcast presence"
        )
        comp_row.set_active(config_manager.get("dsp_compressor", True))
        comp_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_compressor", r))
        self._dsp_switch_rows["dsp_compressor"] = (comp_row, True)
        grp_fx.add(comp_row)

        # De-Esser
        deess_row = Adw.SwitchRow(
            title="Vocal De-Esser",
            subtitle="Attenuates harsh high-frequency sibilance ('s' and 't' sounds)"
        )
        deess_row.set_active(config_manager.get("dsp_deesser", False))
        deess_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_deesser", r))
        self._dsp_switch_rows["dsp_deesser"] = (deess_row, False)
        grp_fx.add(deess_row)

        # Brickwall Limiter
        limit_row = Adw.SwitchRow(
            title="Broadcast Peak Limiter",
            subtitle="Prevents digital clipping and overs on sudden vocal peaks (-0.5 dBFS ceiling guard)"
        )
        limit_row.set_active(config_manager.get("dsp_limiter", True))
        limit_row.connect("notify::active", lambda r, *a: _on_toggle("dsp_limiter", r))
        self._dsp_switch_rows["dsp_limiter"] = (limit_row, True)
        grp_fx.add(limit_row)

        pref_page.add(grp_fx)

        # Group 1b: Sidechain Audio Ducking
        self._build_ducking_group(pref_page)

        # Group 2: External VST3, LV2 & CLAP Plugin Management
        self.grp_vst = Adw.PreferencesGroup(
            title="External VST3, LV2 &amp; CLAP Plugin Directory",
            description="Scans standard user directories (~/.vst3, ~/.lv2, ~/.clap) and system directories (/usr/lib/vst3, /usr/lib/lv2, /usr/lib/clap)"
        )

        # Action row with Install, Scan, and Open Folder buttons
        self.vst_scan_row = Adw.ActionRow(
            title="Plugin Scanner &amp; Indexer",
            subtitle="Discover installed audio plugins across system directories"
        )

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)

        # Open ~/.vst3 folder button
        open_folder_btn = Gtk.Button(icon_name="folder-open-symbolic")
        open_folder_btn.set_tooltip_text("Open ~/.vst3 plugin folder in file manager")
        open_folder_btn.connect("clicked", self._on_open_plugin_folder)
        btn_box.append(open_folder_btn)

        # Install Effect button (VST3/LV2 bundle folder picker)
        install_btn = Gtk.Button(label="Install Effect")
        install_btn.set_tooltip_text("Select a .vst3 or .lv2 plugin bundle folder to install")
        install_btn.connect("clicked", self._on_install_effect_clicked)
        btn_box.append(install_btn)

        # Scan button & spinner
        self.scan_spinner = Gtk.Spinner()
        self.scan_spinner.set_spinning(False)
        self.scan_spinner.set_visible(False)
        btn_box.append(self.scan_spinner)

        self.scan_btn = Gtk.Button(label="Scan Plugins")
        self.scan_btn.add_css_class("suggested-action")
        self.scan_btn.connect("clicked", self._on_scan_clicked)
        btn_box.append(self.scan_btn)

        self.vst_scan_row.add_suffix(btn_box)
        self.grp_vst.add(self.vst_scan_row)

        # Search filter entry row
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_hexpand(True)
        self.search_entry.set_placeholder_text("Filter plugins by name, format, category...")
        self.search_entry.connect("search-changed", self._on_search_changed)

        search_row = Adw.ActionRow(title="Search Indexed Plugins")
        search_row.add_suffix(self.search_entry)
        self.grp_vst.add(search_row)

        # Cross-format deduplication toggle (ON by default)
        self.hide_dups_row = Adw.SwitchRow(
            title="Hide Duplicate Formats",
            subtitle="Keep one canonical entry when a plugin is installed in multiple formats (prefers LV2 over CLAP/VST3)",
        )
        self.hide_dups_row.set_active(bool(config_manager.get("hide_duplicate_plugin_formats", True)))
        self.hide_dups_row.connect("notify::active", self._on_hide_duplicates_toggled)
        self.grp_vst.add(self.hide_dups_row)

        pref_page.add(self.grp_vst)

        # Group 2b: Custom Scan Paths
        self.grp_custom_paths = Adw.PreferencesGroup(
            title="Custom Scan Paths",
            description="Extra directories to search for VST3/LV2 bundles (tip: for multi-format packs like LSP, select the LV2 subfolder)"
        )
        self._custom_path_rows = []

        add_path_row = Adw.ActionRow(title="Add Scan Path")
        add_path_btn = Gtk.Button(icon_name="list-add-symbolic")
        add_path_btn.add_css_class("flat")
        add_path_btn.connect("clicked", self._on_add_custom_path_clicked)
        add_path_row.add_suffix(add_path_btn)
        self.grp_custom_paths.add(add_path_row)
        pref_page.add(self.grp_custom_paths)
        self._refresh_custom_paths_display()

        # Group 3: Discovered Plugins List
        self._base_plugins_list_desc = (
            "Installed LV2, VST3, and CLAP plugins run inside WaveController's crash-isolated native DSP host "
            "with automatic fault bypass and live latency reporting."
            if native_avail
            else "Installed stereo LV2 plugins can be enabled per channel from the FX popover. Build native DSP host to enable VST3/CLAP hosting."
        )
        self.grp_plugins_list = Adw.PreferencesGroup(
            title="Indexed Plugins Library",
            description=self._base_plugins_list_desc,
        )
        pref_page.add(self.grp_plugins_list)

        # Drag-and-drop install target over the plugins list
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_plugin_drop)
        self.grp_plugins_list.add_controller(drop_target)

        scroll.set_child(pref_page)
        self.append(scroll)

        # Populate initial plugins from scanner cache
        self._refresh_plugins_display()

    def _on_open_plugin_folder(self, _btn):
        vst_dir = os.path.expanduser("~/.vst3")
        os.makedirs(vst_dir, exist_ok=True)
        try:
            subprocess.Popen(["xdg-open", vst_dir])
        except Exception as e:
            log.warning(f"Failed to open {vst_dir}: {e}")

    def _on_install_effect_clicked(self, _btn):
        dialog = Gtk.FileChooserNative.new(
            "Select a VST3 or LV2 plugin bundle folder",
            self.get_root() if hasattr(self, "get_root") else None,
            Gtk.FileChooserAction.SELECT_FOLDER,
            "_Install",
            "_Cancel"
        )

        def _on_response(dlg, response_id):
            if response_id == Gtk.ResponseType.ACCEPT:
                folder = dlg.get_file()
                if folder:
                    self._install_plugin_from_path(folder.get_path())
            dlg.destroy()

        dialog.connect("response", _on_response)
        dialog.show()

    def _on_plugin_drop(self, drop_target, value, x, y):
        try:
            files = value.get_files()
        except Exception:
            return False
        for gfile in files:
            path = gfile.get_path()
            if path:
                self._install_plugin_from_path(path, silent=True)
        return True

    def _install_plugin_from_path(self, path: str, silent: bool = False) -> None:
        """Validates and installs a plugin bundle off the GTK main thread (bundle
        validation walks the folder tree, which could otherwise stutter the UI
        on large or deeply-nested bundles), then dispatches the result back."""
        def _bg():
            success, message = plugin_scanner.install_plugin_from_path(path)

            def _finish():
                self.vst_scan_row.set_subtitle(message)
                if success:
                    self._on_install_effect_rescan()
                return False

            GLib.idle_add(_finish)

        threading.Thread(target=_bg, daemon=True, name="WaveController-PluginInstall").start()

    def _on_install_effect_rescan(self):
        if plugin_scanner.is_scanning:
            return
        plugin_scanner.scan_async(self._on_scan_finished)

    def _on_remove_plugin_clicked(self, _btn, plugin_id: str):
        success, message = plugin_scanner.remove_installed_plugin(plugin_id)
        self.vst_scan_row.set_subtitle(message)
        if success:
            self._on_install_effect_rescan()

    def _on_hide_duplicates_toggled(self, row, _gparam):
        config_manager.set("hide_duplicate_plugin_formats", row.get_active(), immediate=True)
        self._refresh_plugins_display()
        if self.on_global_fx_changed_callback:
            GLib.idle_add(self.on_global_fx_changed_callback)

    def _on_external_plugin_enabled_toggled(self, row, _gparam, plugin_id: str, on_after_toggle=None):
        if self._syncing_plugin_switches:
            return
        states = dict(config_manager.get("external_plugin_enabled", {}))
        states[plugin_id] = row.get_active()
        config_manager.set("external_plugin_enabled", states, immediate=True)
        if on_after_toggle:
            on_after_toggle()
        if self.pipewire_mgr:
            self.pipewire_mgr.reload_channel_fx()
        if self.on_global_fx_changed_callback:
            GLib.idle_add(self.on_global_fx_changed_callback)

    def _on_add_custom_path_clicked(self, _btn):
        dialog = Gtk.FileChooserNative.new(
            "Select an additional plugin scan directory",
            self.get_root() if hasattr(self, "get_root") else None,
            Gtk.FileChooserAction.SELECT_FOLDER,
            "_Add",
            "_Cancel"
        )

        def _on_response(dlg, response_id):
            if response_id == Gtk.ResponseType.ACCEPT:
                folder = dlg.get_file()
                if folder:
                    raw_path = folder.get_path()
                    _, note = plugin_scanner.normalize_custom_scan_path(raw_path)
                    if plugin_scanner.add_custom_scan_path(raw_path):
                        if note:
                            self.vst_scan_row.set_subtitle(note)
                        self._refresh_custom_paths_display()
                        self._on_install_effect_rescan()
            dlg.destroy()

        dialog.connect("response", _on_response)
        dialog.show()

    def _on_remove_custom_path_clicked(self, _btn, path: str):
        plugin_scanner.remove_custom_scan_path(path)
        self._refresh_custom_paths_display()
        self._on_install_effect_rescan()

    def _refresh_custom_paths_display(self):
        for row in self._custom_path_rows:
            self.grp_custom_paths.remove(row)
        self._custom_path_rows.clear()

        for path in config_manager.get("custom_plugin_paths", []):
            row = Adw.ActionRow(title=path)
            remove_btn = Gtk.Button(icon_name="user-trash-symbolic")
            remove_btn.add_css_class("flat")
            remove_btn.set_tooltip_text("Remove this scan path")
            remove_btn.connect("clicked", self._on_remove_custom_path_clicked, path)
            row.add_suffix(remove_btn)
            self.grp_custom_paths.add(row)
            self._custom_path_rows.append(row)

    def _on_scan_clicked(self, _btn):
        if plugin_scanner.is_scanning:
            return

        self.scan_btn.set_sensitive(False)
        self.scan_spinner.set_visible(True)
        self.scan_spinner.set_spinning(True)
        self.vst_scan_row.set_subtitle("Scanning system directories for VST3 and LV2 plugins...")

        plugin_scanner.scan_async(self._on_scan_finished)

    def _on_scan_finished(self, plugins):
        self.scan_spinner.set_spinning(False)
        self.scan_spinner.set_visible(False)
        self.scan_btn.set_sensitive(True)

        vst_count = len([p for p in plugins if p.format == PluginFormat.VST3])
        lv2_count = len([p for p in plugins if p.format == PluginFormat.LV2])
        clap_count = len([p for p in plugins if p.format == PluginFormat.CLAP])
        builtin_count = len([p for p in plugins if p.format == PluginFormat.BUILTIN])
        total = len(plugins)

        status_msg = f"Indexed {total} plugins ({vst_count} VST3, {lv2_count} LV2, {clap_count} CLAP, {builtin_count} Built-in)"
        self.vst_scan_row.set_subtitle(status_msg)
        self._refresh_plugins_display()
        if self.on_global_fx_changed_callback:
            GLib.idle_add(self.on_global_fx_changed_callback)

    def _refresh_plugins_display(self):
        # Clear existing rows
        for row in self._plugin_rows:
            self.grp_plugins_list.remove(row)
        self._plugin_rows.clear()

        query = self.search_entry.get_text().strip().lower() if hasattr(self, "search_entry") else ""
        plugins = plugin_scanner.get_all_plugins()

        # Update scanner subtitle if not currently scanning
        if not plugin_scanner.is_scanning:
            vst_count = len([p for p in plugins if p.format == PluginFormat.VST3])
            lv2_count = len([p for p in plugins if p.format == PluginFormat.LV2])
            clap_count = len([p for p in plugins if p.format == PluginFormat.CLAP])
            builtin_count = len([p for p in plugins if p.format == PluginFormat.BUILTIN])
            self.vst_scan_row.set_subtitle(
                f"Indexed {len(plugins)} plugins ({vst_count} VST3, {lv2_count} LV2, {clap_count} CLAP, {builtin_count} Built-in)"
            )

        # Sort: VST3 first, then CLAP, then LV2, alphabetical (Built-ins are shown as toggles above)
        def _sort_key(p: AudioPlugin):
            fmt_order = {PluginFormat.VST3: 0, PluginFormat.CLAP: 1, PluginFormat.LV2: 2}
            return (fmt_order.get(p.format, 3), p.name.lower())

        def _is_internal(p: AudioPlugin) -> bool:
            if p.is_builtin:
                return True
            if p.format == PluginFormat.LADSPA and not p.is_user_installed:
                binary_name = os.path.basename(p.binary_path or p.path or "")
                if binary_name in _BUNDLED_INTERNAL_LADSPA_FILES:
                    return True
            return False

        visible_candidates = [p for p in plugins if not _is_internal(p)]
        hostable_keys = {_plugin_display_key(p) for p in visible_candidates if _is_hostable_external_plugin(p)}

        def _should_show(p: AudioPlugin) -> bool:
            if _is_hostable_external_plugin(p):
                return True
            if not p.is_user_installed:
                return False
            return _plugin_display_key(p) not in hostable_keys

        eligible_plugins = [p for p in visible_candidates if _should_show(p)]
        hide_dups = bool(config_manager.get("hide_duplicate_plugin_formats", True))
        active_ch_ids = fx_manager.get_active_channel_external_plugin_ids()
        deduped_plugins, hidden_dups = fx_manager.deduplicate_external_plugins(
            eligible_plugins, keep_ids=active_ch_ids, hide_duplicates=hide_dups
        )
        if hidden_dups > 0:
            plural = "copy" if hidden_dups == 1 else "copies"
            self.grp_plugins_list.set_description(
                f"{self._base_plugins_list_desc} ({hidden_dups} duplicate format {plural} hidden)"
            )
        else:
            self.grp_plugins_list.set_description(self._base_plugins_list_desc)

        sorted_plugins = sorted(deduped_plugins, key=_sort_key)
        bundle_counts = fx_manager.get_bundle_plugin_counts(plugins)
        states = config_manager.get("external_plugin_enabled", {})
        if not isinstance(states, dict):
            states = {}

        def _matches_query(p: AudioPlugin) -> bool:
            if not query:
                return True
            search_str = f"{p.name} {p.vendor} {p.format.value} {p.category.value} {os.path.basename(p.path or '')}".lower()
            return query in search_str

        def _make_plugin_row(p: AudioPlugin, include_remove: bool = True, on_after_toggle=None, current_states=None):
            sub = f"{p.category.value} • {p.vendor} • v{p.version}"
            if p.path:
                sub += f" ({os.path.basename(p.path)})"

            eff_states = states if current_states is None else current_states
            title_markup = GLib.markup_escape_text(p.name)
            sub_markup = GLib.markup_escape_text(sub)
            if _is_hostable_external_plugin(p):
                row = Adw.SwitchRow(title=title_markup, subtitle=sub_markup)
                is_on = fx_manager.is_plugin_globally_enabled(
                    p, globally_enabled=eff_states, bundle_counts=bundle_counts, active_channel_ids=active_ch_ids
                )
                row.set_active(is_on)
                row.connect("notify::active", self._on_external_plugin_enabled_toggled, p.id, on_after_toggle)
            else:
                row = Adw.ActionRow(title=title_markup, subtitle=sub_markup)

            badge_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            badge_box.set_valign(Gtk.Align.CENTER)

            cat_lbl = Gtk.Label(label=p.category.value)
            cat_lbl.add_css_class("caption")
            cat_lbl.add_css_class("dim-label")
            badge_box.append(cat_lbl)

            fmt_lbl = Gtk.Label(label=p.format.value)
            fmt_lbl.add_css_class("caption")
            if p.format == PluginFormat.BUILTIN:
                fmt_lbl.add_css_class("accent")
            else:
                fmt_lbl.add_css_class("success")
            badge_box.append(fmt_lbl)

            row.add_suffix(badge_box)

            if include_remove and p.is_user_installed:
                remove_btn = Gtk.Button(icon_name="user-trash-symbolic")
                remove_btn.add_css_class("flat")
                remove_btn.set_valign(Gtk.Align.CENTER)
                remove_btn.set_tooltip_text(f"Remove '{p.name}' (installed via WaveController)")
                remove_btn.connect("clicked", self._on_remove_plugin_clicked, p.id)
                row.add_suffix(remove_btn)
            return row

        # Group multi-plugin bundles (> 4 plugins sharing one bundle path, e.g. lsp-plugins.lv2)
        # into clean collapsible Adw.ExpanderRow packs so large suites don't flood the list.
        by_bundle: dict = {}
        for p in sorted_plugins:
            bpath = (p.path or "").rstrip("/")
            if bpath:
                by_bundle.setdefault(bpath, []).append(p)

        multi_bundles = {bp for bp, plist in by_bundle.items() if len(plist) > 4}
        rendered_bundles = set()

        for p in sorted_plugins:
            bpath = (p.path or "").rstrip("/")
            if bpath in multi_bundles:
                if bpath in rendered_bundles:
                    continue
                rendered_bundles.add(bpath)

                pack_all = sorted(by_bundle[bpath], key=lambda item: item.name.lower())
                pack_visible = [item for item in pack_all if _matches_query(item)]
                if not pack_visible:
                    continue

                bundle_name = os.path.basename(bpath)
                vendors = {item.vendor for item in pack_all if item.vendor and item.vendor.lower() != "unknown"}
                pack_title = next(iter(vendors)) if len(vendors) == 1 else os.path.splitext(bundle_name)[0]
                fmt_label = pack_all[0].format.value
                hostable_pack = [item for item in pack_all if _is_hostable_external_plugin(item)]

                exp = Adw.ExpanderRow(title=pack_title)
                child_switches: dict = {}

                def _count_enabled(pack_items=hostable_pack) -> int:
                    cur_states = config_manager.get("external_plugin_enabled", {})
                    if not isinstance(cur_states, dict):
                        cur_states = {}
                    return sum(
                        1
                        for item in pack_items
                        if fx_manager.is_plugin_globally_enabled(
                            item,
                            globally_enabled=cur_states,
                            bundle_counts=bundle_counts,
                            active_channel_ids=active_ch_ids,
                        )
                    )

                toggle_all_btn = Gtk.Button()
                toggle_all_btn.add_css_class("flat")
                toggle_all_btn.set_valign(Gtk.Align.CENTER)

                def _refresh_pack_header(
                    exp_row=exp,
                    btn=toggle_all_btn,
                    all_items=pack_all,
                    vis_items=pack_visible,
                    h_items=hostable_pack,
                    f_lbl=fmt_label,
                    b_name=bundle_name,
                    has_q=bool(query),
                ):
                    en_cnt = _count_enabled(h_items)
                    if has_q and len(vis_items) != len(all_items):
                        exp_row.set_subtitle(
                            f"Showing {len(vis_items)} of {len(all_items)} plugins ({en_cnt} enabled) • {f_lbl} • {b_name}"
                        )
                    else:
                        exp_row.set_subtitle(
                            f"{len(all_items)} plugins ({en_cnt} enabled) • {f_lbl} • {b_name}"
                        )
                    btn.set_label("Disable All" if en_cnt > 0 else "Enable All")
                    btn.set_tooltip_text(
                        "Disable all plugins in this pack" if en_cnt > 0 else "Enable all plugins in this pack"
                    )

                _refresh_pack_header()

                def _on_pack_toggle_all(
                    _btn,
                    h_items=hostable_pack,
                    switches=child_switches,
                    refresh_hdr=_refresh_pack_header,
                ):
                    target = _count_enabled(h_items) == 0
                    cur_states = dict(config_manager.get("external_plugin_enabled", {}))
                    for item in h_items:
                        cur_states[item.id] = target
                    config_manager.set("external_plugin_enabled", cur_states, immediate=True)
                    self._syncing_plugin_switches = True
                    try:
                        for pid, sw_row in switches.items():
                            sw_row.set_active(target)
                    finally:
                        self._syncing_plugin_switches = False
                    refresh_hdr()
                    if self.pipewire_mgr:
                        self.pipewire_mgr.reload_channel_fx()
                    if self.on_global_fx_changed_callback:
                        GLib.idle_add(self.on_global_fx_changed_callback)

                if hostable_pack:
                    toggle_all_btn.connect("clicked", _on_pack_toggle_all)
                    exp.add_suffix(toggle_all_btn)

                fmt_pill = Gtk.Label(label=fmt_label)
                fmt_pill.add_css_class("caption")
                fmt_pill.add_css_class("success")
                fmt_pill.set_valign(Gtk.Align.CENTER)
                exp.add_suffix(fmt_pill)

                if any(item.is_user_installed for item in pack_all):
                    remove_pack_btn = Gtk.Button(icon_name="user-trash-symbolic")
                    remove_pack_btn.add_css_class("flat")
                    remove_pack_btn.set_valign(Gtk.Align.CENTER)
                    remove_pack_btn.set_tooltip_text(f"Remove '{pack_title}' bundle ({bundle_name})")
                    remove_pack_btn.connect("clicked", self._on_remove_plugin_clicked, pack_all[0].id)
                    exp.add_suffix(remove_pack_btn)

                # Populate immediately when searching (small subset) or lazily on first expand
                # when collapsed, keeping Effects Manager snappy for 170+ plugin suites.
                populated = {"done": False, "placeholder": None}

                def _populate_children(
                    exp_row=exp,
                    vis_items=pack_visible,
                    switches=child_switches,
                    pop_state=populated,
                    refresh_hdr=_refresh_pack_header,
                ):
                    if pop_state["done"]:
                        return
                    pop_state["done"] = True
                    if pop_state["placeholder"] is not None:
                        exp_row.remove(pop_state["placeholder"])
                        pop_state["placeholder"] = None
                    cur_states = config_manager.get("external_plugin_enabled", {})
                    if not isinstance(cur_states, dict):
                        cur_states = {}
                    for item in vis_items:
                        child_row = _make_plugin_row(
                            item,
                            include_remove=False,
                            on_after_toggle=refresh_hdr,
                            current_states=cur_states,
                        )
                        if isinstance(child_row, Adw.SwitchRow):
                            switches[item.id] = child_row
                        exp_row.add_row(child_row)

                if query:
                    _populate_children()
                    exp.set_expanded(True)
                else:
                    placeholder = Adw.ActionRow(title="Loading plugins...")
                    populated["placeholder"] = placeholder
                    exp.add_row(placeholder)
                    exp.connect(
                        "notify::expanded",
                        lambda r, _p, pop_fn=_populate_children: pop_fn() if r.get_expanded() else None,
                    )

                self.grp_plugins_list.add(exp)
                self._plugin_rows.append(exp)
                continue

            if not _matches_query(p):
                continue

            row = _make_plugin_row(p, include_remove=True)
            self.grp_plugins_list.add(row)
            self._plugin_rows.append(row)

    def _on_search_changed(self, _entry):
        self._refresh_plugins_display()

    # --- Audio Ducking (Sidechain) UI ---
    def _get_ducking_cfg(self) -> dict:
        if self.ducking_engine and hasattr(self.ducking_engine, "get_config"):
            return self.ducking_engine.get_config()
        return normalize_ducking_config(config_manager.get("audio_ducking", DEFAULT_DUCKING_CONFIG))

    def _update_ducking_cfg(self, partial: dict, debounce_save: bool = False):
        if self.ducking_engine and hasattr(self.ducking_engine, "update_config"):
            if debounce_save:
                self.ducking_engine.update_config(partial, save=False)
                if self._duck_save_debounce_id is not None:
                    GLib.source_remove(self._duck_save_debounce_id)

                def _commit_save():
                    self._duck_save_debounce_id = None
                    if self.ducking_engine and hasattr(self.ducking_engine, "get_config"):
                        config_manager.set("audio_ducking", self.ducking_engine.get_config(), immediate=False)
                    return False

                self._duck_save_debounce_id = GLib.timeout_add(300, _commit_save)
            else:
                self.ducking_engine.update_config(partial, save=True)
        else:
            cur = self._get_ducking_cfg()
            cur.update(partial)
            config_manager.set("audio_ducking", normalize_ducking_config(cur), immediate=not debounce_save)

    def _build_ducking_group(self, pref_page: Adw.PreferencesPage):
        cfg = self._get_ducking_cfg()
        self.grp_ducking = Adw.PreferencesGroup(
            title="Audio Ducking (Auto-Sidechain)",
            description="Automatically lowers music or background channels smoothly when your microphone (or trigger channel) is active — without moving your saved fader positions."
        )

        # Enable switch + live gain-reduction readout badge
        self.duck_enable_row = Adw.SwitchRow(
            title="Enable Audio Ducking",
            subtitle="Idle — enable to automatically attenuate selected target channels on speech"
        )
        self.duck_enable_row.set_active(bool(cfg.get("enabled", False)))
        self.duck_status_pill = Gtk.Label(label="Off")
        self.duck_status_pill.add_css_class("caption")
        self.duck_status_pill.add_css_class("dim-label")
        self.duck_status_pill.set_valign(Gtk.Align.CENTER)
        self.duck_enable_row.add_suffix(self.duck_status_pill)
        self.duck_enable_row.connect("notify::active", self._on_duck_enabled_toggled)
        self.grp_ducking.add(self.duck_enable_row)

        # Trigger Channel selector
        self.duck_trigger_row = Adw.ComboRow(
            title="Trigger Channel (Sidechain Source)",
            subtitle="Channel monitored pre-fader to trigger ducking (typically Microphone)"
        )
        self._duck_trigger_handler_id = self.duck_trigger_row.connect("notify::selected", self._on_duck_trigger_changed)
        self.grp_ducking.add(self.duck_trigger_row)

        # Target Channels multi-toggle expander
        self.duck_targets_expander = Adw.ExpanderRow(
            title="Target Channels to Duck",
            subtitle="Select which channels smoothly lower when the trigger channel speaks"
        )
        self.grp_ducking.add(self.duck_targets_expander)

        # Target Mixes multi-toggle expander
        self.duck_mixes_expander = Adw.ExpanderRow(
            title="Target Output Mixes",
            subtitle="Choose specific mixes to duck (leave all unchecked to duck every enabled mix)"
        )
        self.grp_ducking.add(self.duck_mixes_expander)

        # Trigger Threshold slider (-54 to -6 dB)
        self.duck_thresh_row = Adw.ActionRow(
            title="Trigger Threshold",
            subtitle=f"{cfg.get('threshold_db', -32.0):.0f} dB (lower = triggers on softer speech)"
        )
        self.duck_thresh_adj = Gtk.Adjustment(value=float(cfg.get("threshold_db", -32.0)), lower=-54.0, upper=-6.0, step_increment=1.0, page_increment=5.0)
        self.duck_thresh_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.duck_thresh_adj)
        self.duck_thresh_scale.set_size_request(180, -1)
        self.duck_thresh_scale.set_valign(Gtk.Align.CENTER)
        self.duck_thresh_scale.set_draw_value(False)
        self.duck_thresh_scale.connect("value-changed", self._on_duck_thresh_changed)
        self.duck_thresh_row.add_suffix(self.duck_thresh_scale)
        self.grp_ducking.add(self.duck_thresh_row)

        # Duck Depth slider (-30 to -3 dB)
        self.duck_depth_row = Adw.ActionRow(
            title="Duck Depth (Attenuation)",
            subtitle=f"{cfg.get('duck_amount_db', -12.0):.0f} dB reduction when active"
        )
        self.duck_depth_adj = Gtk.Adjustment(value=float(cfg.get("duck_amount_db", -12.0)), lower=-30.0, upper=-3.0, step_increment=1.0, page_increment=3.0)
        self.duck_depth_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.duck_depth_adj)
        self.duck_depth_scale.set_size_request(180, -1)
        self.duck_depth_scale.set_valign(Gtk.Align.CENTER)
        self.duck_depth_scale.set_draw_value(False)
        self.duck_depth_scale.connect("value-changed", self._on_duck_depth_changed)
        self.duck_depth_row.add_suffix(self.duck_depth_scale)
        self.grp_ducking.add(self.duck_depth_row)

        # Envelope Timing (Attack / Hold / Release)
        timing_exp = Adw.ExpanderRow(
            title="Envelope Timing (Attack / Hold / Release)",
            subtitle=f"Attack {cfg.get('attack_ms', 40)} ms • Hold {cfg.get('hold_ms', 350)} ms • Release {cfg.get('release_ms', 450)} ms"
        )
        self.duck_timing_expander = timing_exp

        # Attack
        self.duck_attack_row = Adw.ActionRow(title="Attack Time", subtitle=f"{cfg.get('attack_ms', 40)} ms")
        self.duck_attack_adj = Gtk.Adjustment(value=float(cfg.get("attack_ms", 40)), lower=10.0, upper=500.0, step_increment=10.0, page_increment=50.0)
        attack_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.duck_attack_adj)
        attack_scale.set_size_request(160, -1)
        attack_scale.set_valign(Gtk.Align.CENTER)
        attack_scale.set_draw_value(False)
        attack_scale.connect("value-changed", self._on_duck_timing_changed)
        self.duck_attack_row.add_suffix(attack_scale)
        timing_exp.add_row(self.duck_attack_row)

        # Hold
        self.duck_hold_row = Adw.ActionRow(title="Hold Time", subtitle=f"{cfg.get('hold_ms', 350)} ms")
        self.duck_hold_adj = Gtk.Adjustment(value=float(cfg.get("hold_ms", 350)), lower=0.0, upper=2000.0, step_increment=25.0, page_increment=100.0)
        hold_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.duck_hold_adj)
        hold_scale.set_size_request(160, -1)
        hold_scale.set_valign(Gtk.Align.CENTER)
        hold_scale.set_draw_value(False)
        hold_scale.connect("value-changed", self._on_duck_timing_changed)
        self.duck_hold_row.add_suffix(hold_scale)
        timing_exp.add_row(self.duck_hold_row)

        # Release
        self.duck_release_row = Adw.ActionRow(title="Release Time", subtitle=f"{cfg.get('release_ms', 450)} ms")
        self.duck_release_adj = Gtk.Adjustment(value=float(cfg.get("release_ms", 450)), lower=50.0, upper=2000.0, step_increment=25.0, page_increment=100.0)
        release_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.duck_release_adj)
        release_scale.set_size_request(160, -1)
        release_scale.set_valign(Gtk.Align.CENTER)
        release_scale.set_draw_value(False)
        release_scale.connect("value-changed", self._on_duck_timing_changed)
        self.duck_release_row.add_suffix(release_scale)
        timing_exp.add_row(self.duck_release_row)

        self.grp_ducking.add(timing_exp)
        pref_page.add(self.grp_ducking)

        self.refresh_ducking_channels()
        self.connect("map", lambda _w: self._start_duck_timer())
        self.connect("unmap", lambda _w: self._stop_duck_timer())
        if self.get_mapped():
            self._start_duck_timer()

    def _start_duck_timer(self):
        if self._duck_meter_timer_id is None:
            self._duck_meter_timer_id = GLib.timeout_add(120, self._on_duck_status_tick)
        self._on_duck_status_tick()

    def _stop_duck_timer(self):
        if self._duck_meter_timer_id is not None:
            GLib.source_remove(self._duck_meter_timer_id)
            self._duck_meter_timer_id = None

    def cleanup(self):
        self._stop_duck_timer()
        if self._duck_save_debounce_id is not None:
            GLib.source_remove(self._duck_save_debounce_id)
            self._duck_save_debounce_id = None

    def refresh_ducking_channels(self):
        """Rebuilds trigger combo, target channel switches, and target mix switches from PipeWireManager."""
        if not hasattr(self, "duck_trigger_row"):
            return
        cfg = self._get_ducking_cfg()
        channels = list(getattr(self.pipewire_mgr, "channels", [])) if self.pipewire_mgr else []
        mixes = list(getattr(self.pipewire_mgr, "mixes", [])) if self.pipewire_mgr else []

        self._syncing_ui = True
        try:
            # 1. Trigger channel ComboRow
            trig_opts = [(c["id"], c.get("name", c["id"])) for c in channels if c.get("id")]
            if not trig_opts:
                trig_opts = [("mic", "Microphone")]
            self._duck_trigger_ids = [o[0] for o in trig_opts]
            with blocked_handler(self.duck_trigger_row, self._duck_trigger_handler_id):
                self.duck_trigger_row.set_model(Gtk.StringList.new([o[1] for o in trig_opts]))
                cur_trig = str(cfg.get("trigger_channel_id", "mic"))
                sel_idx = 0
                for idx, cid in enumerate(self._duck_trigger_ids):
                    if cid == cur_trig:
                        sel_idx = idx
                        break
                self.duck_trigger_row.set_selected(sel_idx)

            # 2. Target channels list
            for row in self._duck_target_ch_rows:
                try:
                    self.duck_targets_expander.remove(row)
                except Exception:
                    pass
            self._duck_target_ch_rows.clear()

            selected_targets = set(cfg.get("target_channel_ids") or [])
            selected_names = []
            cur_trig_low = str(cfg.get("trigger_channel_id", "mic")).lower()
            for ch in channels:
                cid = ch.get("id", "")
                if not cid or cid.lower() == cur_trig_low:
                    continue
                cname = ch.get("name", cid)
                sw = Adw.SwitchRow(title=cname)
                active = cid in selected_targets
                sw.set_active(active)
                if active:
                    selected_names.append(cname)
                sw.connect("notify::active", self._on_duck_target_channel_toggled, cid)
                self.duck_targets_expander.add_row(sw)
                self._duck_target_ch_rows.append(sw)

            self.duck_targets_expander.set_subtitle(
                ", ".join(selected_names) if selected_names else "No target channels selected"
            )

            # 3. Target mixes list
            for row in self._duck_target_mx_rows:
                try:
                    self.duck_mixes_expander.remove(row)
                except Exception:
                    pass
            self._duck_target_mx_rows.clear()

            selected_mixes = set(cfg.get("target_mix_ids") or [])
            selected_mix_names = []
            for mx in mixes:
                mid = mx.get("id", "")
                if not mid:
                    continue
                mname = mx.get("name", mid)
                sw = Adw.SwitchRow(title=mname)
                active = mid in selected_mixes
                sw.set_active(active)
                if active:
                    selected_mix_names.append(mname)
                sw.connect("notify::active", self._on_duck_target_mix_toggled, mid)
                self.duck_mixes_expander.add_row(sw)
                self._duck_target_mx_rows.append(sw)

            self.duck_mixes_expander.set_subtitle(
                ", ".join(selected_mix_names) if selected_mix_names else "All enabled mixes"
            )
        finally:
            self._syncing_ui = False

    def refresh_from_config(self):
        """Syncs all DSP toggles, AI engine selector, and Audio Ducking controls from config (e.g. after Profile switch)."""
        self._syncing_ui = True
        try:
            for key, (row, default_val) in self._dsp_switch_rows.items():
                row.set_active(bool(config_manager.get(key, default_val)))
            if self._engine_row is not None:
                cur_engine = str(config_manager.get("dsp_noise_engine", "deepfilter")).strip().lower()
                self._engine_row.set_selected(1 if cur_engine == "rnnoise" else 0)

            cfg = self._get_ducking_cfg()
            if hasattr(self, "duck_enable_row"):
                self.duck_enable_row.set_active(bool(cfg.get("enabled", False)))
                self.duck_thresh_adj.set_value(float(cfg.get("threshold_db", -32.0)))
                self.duck_thresh_row.set_subtitle(f"{cfg.get('threshold_db', -32.0):.0f} dB (lower = triggers on softer speech)")
                self.duck_depth_adj.set_value(float(cfg.get("duck_amount_db", -12.0)))
                self.duck_depth_row.set_subtitle(f"{cfg.get('duck_amount_db', -12.0):.0f} dB reduction when active")
                self.duck_attack_adj.set_value(float(cfg.get("attack_ms", 40)))
                self.duck_hold_adj.set_value(float(cfg.get("hold_ms", 350)))
                self.duck_release_adj.set_value(float(cfg.get("release_ms", 450)))
                self._update_duck_timing_labels(cfg)
        finally:
            self._syncing_ui = False
        self.refresh_ducking_channels()
        self._refresh_plugins_display()

    def _update_duck_timing_labels(self, cfg: dict):
        atk = int(cfg.get("attack_ms", 40))
        hld = int(cfg.get("hold_ms", 350))
        rel = int(cfg.get("release_ms", 450))
        self.duck_attack_row.set_subtitle(f"{atk} ms")
        self.duck_hold_row.set_subtitle(f"{hld} ms")
        self.duck_release_row.set_subtitle(f"{rel} ms")
        self.duck_timing_expander.set_subtitle(f"Attack {atk} ms • Hold {hld} ms • Release {rel} ms")

    def _on_duck_enabled_toggled(self, row, _param):
        if self._syncing_ui:
            return
        self._update_ducking_cfg({"enabled": bool(row.get_active())})

    def _on_duck_trigger_changed(self, row, _param):
        if self._syncing_ui:
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._duck_trigger_ids):
            self._update_ducking_cfg({"trigger_channel_id": self._duck_trigger_ids[idx]})
            self.refresh_ducking_channels()

    def _on_duck_target_channel_toggled(self, row, _param, ch_id: str):
        if self._syncing_ui:
            return
        cfg = self._get_ducking_cfg()
        targets = list(cfg.get("target_channel_ids") or [])
        if row.get_active():
            if ch_id not in targets:
                targets.append(ch_id)
        else:
            targets = [t for t in targets if t != ch_id]
        self._update_ducking_cfg({"target_channel_ids": targets})
        # Update expander subtitle without tearing down open rows
        channels = {c.get("id"): c.get("name", c.get("id")) for c in (getattr(self.pipewire_mgr, "channels", []) if self.pipewire_mgr else [])}
        names = [channels.get(t, t) for t in targets]
        self.duck_targets_expander.set_subtitle(", ".join(names) if names else "No target channels selected")

    def _on_duck_target_mix_toggled(self, row, _param, mix_id: str):
        if self._syncing_ui:
            return
        cfg = self._get_ducking_cfg()
        mixes = list(cfg.get("target_mix_ids") or [])
        if row.get_active():
            if mix_id not in mixes:
                mixes.append(mix_id)
        else:
            mixes = [m for m in mixes if m != mix_id]
        self._update_ducking_cfg({"target_mix_ids": mixes})
        mix_map = {m.get("id"): m.get("name", m.get("id")) for m in (getattr(self.pipewire_mgr, "mixes", []) if self.pipewire_mgr else [])}
        names = [mix_map.get(m, m) for m in mixes]
        self.duck_mixes_expander.set_subtitle(", ".join(names) if names else "All enabled mixes")

    def _on_duck_thresh_changed(self, _scale):
        if self._syncing_ui:
            return
        val = round(float(self.duck_thresh_adj.get_value()), 1)
        self.duck_thresh_row.set_subtitle(f"{val:.0f} dB (lower = triggers on softer speech)")
        self._update_ducking_cfg({"threshold_db": val}, debounce_save=True)

    def _on_duck_depth_changed(self, _scale):
        if self._syncing_ui:
            return
        val = round(float(self.duck_depth_adj.get_value()), 1)
        self.duck_depth_row.set_subtitle(f"{val:.0f} dB reduction when active")
        self._update_ducking_cfg({"duck_amount_db": val}, debounce_save=True)

    def _on_duck_timing_changed(self, _scale):
        if self._syncing_ui:
            return
        atk = int(round(self.duck_attack_adj.get_value()))
        hld = int(round(self.duck_hold_adj.get_value()))
        rel = int(round(self.duck_release_adj.get_value()))
        updates = {"attack_ms": atk, "hold_ms": hld, "release_ms": rel}
        self._update_duck_timing_labels(updates)
        self._update_ducking_cfg(updates, debounce_save=True)

    def _on_duck_status_tick(self) -> bool:
        if not self.get_mapped():
            self._duck_meter_timer_id = None
            return False
        if not hasattr(self, "duck_status_pill"):
            return True
        if self.ducking_engine and hasattr(self.ducking_engine, "get_live_status"):
            st = self.ducking_engine.get_live_status()
            if not st.get("enabled", False):
                state_key = "off"
                pill_text = "Off"
                subtitle = "Off — enable to automatically attenuate selected target channels on speech"
            elif st.get("is_ducking", False):
                red = float(st.get("current_reduction_db", 0.0))
                state_key = "ducking"
                pill_text = f"Ducking {red:.1f} dB"
                subtitle = f"Active — trigger {st.get('trigger_db', -96.0):.1f} dB ≥ threshold {st.get('threshold_db', -32.0):.0f} dB"
            else:
                state_key = "armed"
                pill_text = "Armed"
                subtitle = f"Armed — listening on '{st.get('trigger_channel_id', 'mic')}' ({st.get('trigger_db', -96.0):.1f} dB)"

            new_disp = (state_key, pill_text, subtitle)
            if self._last_duck_pill_state != new_disp:
                prev_key = self._last_duck_pill_state[0] if self._last_duck_pill_state else None
                self._last_duck_pill_state = new_disp
                self.duck_status_pill.set_text(pill_text)
                if prev_key != state_key:
                    if state_key == "ducking":
                        self.duck_status_pill.remove_css_class("dim-label")
                        self.duck_status_pill.add_css_class("accent")
                    else:
                        self.duck_status_pill.remove_css_class("accent")
                        self.duck_status_pill.add_css_class("dim-label")
                self.duck_enable_row.set_subtitle(subtitle)
        return True
