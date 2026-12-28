from datetime import datetime
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, Gio, GLib

from ..engine.config_manager import config_manager
from ..engine.profile_manager import profile_manager as default_profile_manager
from ..engine.updater import ManualCheckKind
from ..views.updater_dialog import check_for_update_interactive
from ..utils.logger import get_log_file_path, get_log_dir_path, get_log_size_str, export_logs_to, clear_logs
from ..utils.autostart import is_autostart_enabled, set_autostart_enabled
from ..utils.gtk_helpers import blocked_handler
from .. import __version__, __github__, __issues__

class SettingsView(Gtk.Box):
    """
    Application & Audio Engine Preferences.
    """
    def __init__(self, hardware_mgr, pipewire_mgr=None, profile_mgr=None, ducking_engine=None, on_theme_changed=None, on_hw_defaults_changed=None, on_game_settings_changed=None, on_profile_changed=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.hardware_mgr = hardware_mgr
        self.pipewire_mgr = pipewire_mgr
        self.profile_mgr = profile_mgr if profile_mgr is not None else default_profile_manager
        self.ducking_engine = ducking_engine if ducking_engine is not None else getattr(pipewire_mgr, "ducking_engine", None)
        self.on_theme_changed = on_theme_changed
        self.on_hw_defaults_changed = on_hw_defaults_changed
        self.on_game_settings_changed = on_game_settings_changed
        self.on_profile_changed = on_profile_changed
        self._profile_rows = []

        self.set_margin_top(20)
        self.set_margin_bottom(20)
        self.set_margin_start(24)
        self.set_margin_end(24)

        # Title
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title_lbl = Gtk.Label(label="Preferences")
        title_lbl.add_css_class("wave-main-title")
        title_box.append(title_lbl)
        self.append(title_box)

        pref_page = Adw.PreferencesPage()

        # Group 0: Opt-in system defaults
        grp_hw = Adw.PreferencesGroup(title="System Default")
        self.system_defaults_switch = Adw.SwitchRow(
            title="Allow WaveController to set system input and output defaults?",
            subtitle="When disabled, WaveController leaves system defaults unchanged"
        )
        self.system_defaults_switch.set_active(config_manager.get("system_defaults_enabled", False))
        grp_hw.add(self.system_defaults_switch)

        # System Default Output Channel
        self.default_output_mix_combo = Adw.ComboRow(
            title="System Default Output Channel",
            subtitle="Unassigned applications will route to this virtual channel"
        )
        # System Default Input Mix
        self.default_input_mix_combo = Adw.ComboRow(
            title="System Default Input Mix",
            subtitle="OS applications will capture audio from this mix by default"
        )

        self._output_channel_ids = []
        self._input_mix_ids = []
        self._refreshing_mix_combos = False
        self._output_mix_handler_id = None
        self._input_mix_handler_id = None

        def _refresh_mix_combos():
            self._refreshing_mix_combos = True
            try:
                with blocked_handler(self.default_output_mix_combo, self._output_mix_handler_id), \
                     blocked_handler(self.default_input_mix_combo, self._input_mix_handler_id):
                    if not self.pipewire_mgr:
                        return

                    output_channel_opts = [("", "Not configured")]
                    input_mix_opts = []
                    mixes = list(self.pipewire_mgr.mixes)

                    for channel in self.pipewire_mgr.channels:
                        if channel.get("type") == "virtual" and channel.get("expose_sink", False):
                            output_channel_opts.append((channel["id"], channel.get("name", channel["id"])))

                    for m in mixes:
                        m_type = m.get("type", "source" if m.get("id") != "personal" else "sink")
                        if m_type == "source":
                            input_mix_opts.append((m["id"], m.get("name", m["id"])))

                    if not input_mix_opts:
                        input_mix_opts = [("chat_mix", "Chat Mix")]

                    self._output_channel_ids = [opt[0] for opt in output_channel_opts]
                    self.default_output_mix_combo.set_model(Gtk.StringList.new([opt[1] for opt in output_channel_opts]))

                    sel_out = 0
                    for idx, channel_id in enumerate(self._output_channel_ids):
                        if channel_id and self.pipewire_mgr.is_channel_system_default(channel_id):
                            sel_out = idx
                            break
                    self.default_output_mix_combo.set_selected(sel_out)

                    self._input_mix_ids = [opt[0] for opt in input_mix_opts]
                    self.default_input_mix_combo.set_model(Gtk.StringList.new([opt[1] for opt in input_mix_opts]))

                    # Select the current default input mix
                    sel_in = 0
                    for idx, mid in enumerate(self._input_mix_ids):
                        if self.pipewire_mgr.is_mix_system_default(mid):
                            sel_in = idx
                            break
                    self.default_input_mix_combo.set_selected(sel_in)
            finally:
                self._refreshing_mix_combos = False

        self.refresh_mix_defaults = _refresh_mix_combos
        _refresh_mix_combos()

        def _on_output_mix_default_changed(row, param):
            if self._refreshing_mix_combos:
                return
            idx = row.get_selected()
            if 0 <= idx < len(self._output_channel_ids):
                channel_id = self._output_channel_ids[idx]
                if self.pipewire_mgr:
                    self.pipewire_mgr.set_channel_system_default(channel_id or None, bool(channel_id))
                if self.on_hw_defaults_changed:
                    self.on_hw_defaults_changed()

        def _on_input_mix_default_changed(row, param):
            if self._refreshing_mix_combos:
                return
            idx = row.get_selected()
            if 0 <= idx < len(self._input_mix_ids):
                mix_id = self._input_mix_ids[idx]
                if self.pipewire_mgr:
                    self.pipewire_mgr.set_mix_system_default(mix_id, True)
                if self.on_hw_defaults_changed:
                    self.on_hw_defaults_changed()

        self._output_mix_handler_id = self.default_output_mix_combo.connect("notify::selected", _on_output_mix_default_changed)
        self._input_mix_handler_id = self.default_input_mix_combo.connect("notify::selected", _on_input_mix_default_changed)

        self.refresh_device_list = _refresh_mix_combos

        grp_hw.add(self.default_output_mix_combo)
        grp_hw.add(self.default_input_mix_combo)

        def _on_system_defaults_changed(row, param):
            enabled = row.get_active()
            config_manager.set("system_defaults_enabled", enabled, immediate=True)
            if enabled and self.pipewire_mgr:
                self.pipewire_mgr.ensure_desktop_audio_channel(select_default=True)
                self.pipewire_mgr._apply_configured_system_defaults()
            if self.on_hw_defaults_changed:
                self.on_hw_defaults_changed()

        self.system_defaults_switch.connect("notify::active", _on_system_defaults_changed)
        pref_page.add(grp_hw)

        # Group 0b: Named Studio Profiles
        self.grp_profiles = Adw.PreferencesGroup(
            title="Named Studio Profiles",
            description="Save and switch complete presets covering mixer layout, faders, DSP FX racks, Audio Ducking, and Elgato hardware settings."
        )
        prof_actions_row = Adw.ActionRow(
            title="Create or Import Profile",
            subtitle="Profiles can also be switched from the header bar or via Stream Deck / Ballista IPC"
        )
        prof_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        prof_btn_box.set_valign(Gtk.Align.CENTER)

        import_prof_btn = Gtk.Button(label="Import...")
        import_prof_btn.set_icon_name("document-open-symbolic")
        import_prof_btn.add_css_class("flat")
        import_prof_btn.connect("clicked", self._on_import_profile_clicked)
        prof_btn_box.append(import_prof_btn)

        save_prof_btn = Gtk.Button(label="Save Current As...")
        save_prof_btn.set_icon_name("list-add-symbolic")
        save_prof_btn.add_css_class("suggested-action")
        save_prof_btn.connect("clicked", self._on_save_new_profile_clicked)
        prof_btn_box.append(save_prof_btn)

        prof_actions_row.add_suffix(prof_btn_box)
        self.grp_profiles.add(prof_actions_row)
        pref_page.add(self.grp_profiles)
        self.refresh_profiles_list()

        # Group 1: Appearance & Theme
        grp_theme = Adw.PreferencesGroup(title="Appearance &amp; Theme")

        self.theme_row = Adw.SwitchRow(
            title="Use System Theme",
            subtitle="Follow system GTK4 / Libadwaita theme instead of Midnight Dark"
        )
        use_sys = config_manager.get("use_system_theme", False)
        self.theme_row.set_active(use_sys)
        self.theme_row.connect("notify::active", self._on_theme_toggled)
        grp_theme.add(self.theme_row)

        pref_page.add(grp_theme)

        # Group 2: General
        grp_gen = Adw.PreferencesGroup(title="General")

        autostart_row = Adw.SwitchRow(title="Enable Background Service (systemd)", subtitle="Auto-restarts on crash and starts after PipeWire is ready")
        autostart_row.set_active(is_autostart_enabled())
        autostart_row.connect("notify::active", lambda r, p: set_autostart_enabled(r.get_active()))
        grp_gen.add(autostart_row)

        tray_active = config_manager.get("close_to_tray", True)
        tray_row = Adw.SwitchRow(title="Close to System Tray", subtitle="Keep sub-mixing engine active in background")
        tray_row.set_active(tray_active)
        tray_row.connect("notify::active", lambda r, p: config_manager.set("close_to_tray", r.get_active(), immediate=True))
        grp_gen.add(tray_row)

        pref_page.add(grp_gen)

        # Group 2b: Gaming
        grp_games = Adw.PreferencesGroup(title="Gaming")

        games_cat_active = config_manager.get("enable_game_channels", True)
        self.enable_games_row = Adw.SwitchRow(
            title="Enable game channel category",
            subtitle="Enable dedicated Game audio channels, Steam game discovery, and artwork"
        )
        self.enable_games_row.set_active(games_cat_active)

        def _sync_game_rows_sensitivity(active: bool):
            self.scan_steam_row.set_sensitive(active)
            self.game_banners_row.set_sensitive(active)
            self.sgdb_key_row.set_sensitive(active)

        def _on_enable_games_toggled(row, param):
            enabled = row.get_active()
            config_manager.set("enable_game_channels", enabled, immediate=True)
            _sync_game_rows_sensitivity(enabled)
            if enabled and self.scan_steam_row.get_active():
                try:
                    from ..engine.graph.process_classifier import sync_installed_steam_icons_async
                    sync_installed_steam_icons_async(on_complete=self.on_game_settings_changed)
                except Exception:
                    pass
            if callable(self.on_game_settings_changed):
                self.on_game_settings_changed()

        self.enable_games_row.connect("notify::active", _on_enable_games_toggled)
        grp_games.add(self.enable_games_row)

        self.scan_steam_row = Adw.SwitchRow(
            title="Scan for Steam Games",
            subtitle="Discover installed Steam games and pre-cache their icons for Game channels"
        )
        self.scan_steam_row.set_active(config_manager.get("scan_steam_games", True))

        def _on_scan_steam_toggled(row, param):
            enabled = row.get_active()
            config_manager.set("scan_steam_games", enabled, immediate=True)
            if enabled:
                try:
                    from ..engine.graph.process_classifier import sync_installed_steam_icons_async
                    sync_installed_steam_icons_async(on_complete=self.on_game_settings_changed)
                except Exception:
                    pass
            if callable(self.on_game_settings_changed):
                self.on_game_settings_changed()

        self.scan_steam_row.connect("notify::active", _on_scan_steam_toggled)
        grp_games.add(self.scan_steam_row)

        self.game_banners_row = Adw.SwitchRow(
            title="Enable Game Channel Banner Art",
            subtitle="Display wide hero/banner artwork on game channels with automatic text &amp; icon contrast"
        )
        self.game_banners_row.set_active(config_manager.get("enable_game_banners", False))

        def _on_game_banners_toggled(row, param):
            enabled = row.get_active()
            config_manager.set("enable_game_banners", enabled, immediate=True)
            if callable(self.on_game_settings_changed):
                self.on_game_settings_changed()

        self.game_banners_row.connect("notify::active", _on_game_banners_toggled)
        grp_games.add(self.game_banners_row)

        self.sgdb_key_row = Adw.PasswordEntryRow(
            title="SteamGridDB API Key (Optional)"
        )
        self.sgdb_key_row.set_text(config_manager.get("steamgriddb_api_key", "") or "")
        self.sgdb_key_row.set_show_apply_button(True)

        sgdb_debounce = {"id": None}

        def _on_sgdb_key_applied(row):
            if sgdb_debounce["id"] is not None:
                GLib.source_remove(sgdb_debounce["id"])
                sgdb_debounce["id"] = None
            val = row.get_text().strip()
            config_manager.set("steamgriddb_api_key", val, immediate=True)
            if callable(self.on_game_settings_changed):
                self.on_game_settings_changed()

        def _on_sgdb_key_changed(row):
            val = row.get_text().strip()
            config_manager.set("steamgriddb_api_key", val, immediate=False)
            if sgdb_debounce["id"] is not None:
                GLib.source_remove(sgdb_debounce["id"])

            def _fire_refresh():
                sgdb_debounce["id"] = None
                if callable(self.on_game_settings_changed):
                    self.on_game_settings_changed()
                return False

            sgdb_debounce["id"] = GLib.timeout_add(450, _fire_refresh)

        self.sgdb_key_row.connect("apply", _on_sgdb_key_applied)
        self.sgdb_key_row.connect("changed", _on_sgdb_key_changed)
        grp_games.add(self.sgdb_key_row)

        _sync_game_rows_sensitivity(games_cat_active)

        pref_page.add(grp_games)

        # Group 2: Stream Deck & Integration
        grp_sd = Adw.PreferencesGroup(title="Stream Deck &amp; Volume Controller Plus Integration")

        ipc_row = Adw.ActionRow(title="Volume Controller Plus IPC Server", subtitle="Unix Socket active at ~/.config/WaveController/wavecontroller.sock")
        ipc_status = Gtk.Label(label="Connected")
        ipc_status.add_css_class("wave-icon-btn")
        ipc_status.add_css_class("active")
        ipc_row.add_suffix(ipc_status)
        grp_sd.add(ipc_row)

        pref_page.add(grp_sd)

        # Group 3: Audio Engine
        grp_audio = Adw.PreferencesGroup(title="PipeWire Audio Engine")

        rate_row = Adw.ComboRow(title="Sample Rate", subtitle="Engine processing frequency")
        rate_row.set_model(Gtk.StringList.new(["48,000 Hz (Broadcast standard)", "44,100 Hz", "96,000 Hz (Hi-Res)"]))
        rate_row.set_selected(0)
        grp_audio.add(rate_row)

        buffer_row = Adw.ComboRow(title="Buffer Size / Latency", subtitle="Lower values reduce monitoring latency")
        buffer_values = [64, 128, 256, 512, 1024]
        buffer_row.set_model(Gtk.StringList.new([
            "64 frames (1.3 ms - Ultra-fast / Live monitoring)",
            "128 frames (2.7 ms - Ultra-low latency)",
            "256 frames (5.3 ms - Low latency)",
            "512 frames (10.7 ms - Recommended)",
            "1024 frames (21.3 ms - Maximum stability)",
        ]))
        configured_quantum = config_manager.get("pipewire_quantum", 512)
        buffer_row.set_selected(buffer_values.index(configured_quantum) if configured_quantum in buffer_values else 3)

        def _on_buffer_changed(row, param):
            quantum = buffer_values[row.get_selected()]
            config_manager.set("pipewire_quantum", quantum, immediate=True)
            if self.pipewire_mgr:
                self.pipewire_mgr.apply_pipewire_quantum(quantum)

        buffer_row.connect("notify::selected", _on_buffer_changed)
        grp_audio.add(buffer_row)

        pref_page.add(grp_audio)

        # Group 4: Diagnostics & Troubleshooting
        grp_diag = Adw.PreferencesGroup(title="Diagnostics &amp; Troubleshooting")

        # Row 1: Active Log File Info + Open Folder
        self.log_info_row = Adw.ActionRow(
            title="Application Log",
            subtitle=f"{get_log_file_path()} ({get_log_size_str()})"
        )
        
        open_folder_btn = Gtk.Button(label="Open Folder")
        open_folder_btn.set_icon_name("folder-open-symbolic")
        open_folder_btn.add_css_class("flat")
        open_folder_btn.set_valign(Gtk.Align.CENTER)
        
        def on_open_folder_clicked(btn):
            log_dir = get_log_dir_path()
            try:
                Gio.AppInfo.launch_default_for_uri(f"file://{log_dir}", None)
            except Exception:
                import subprocess
                subprocess.Popen(["xdg-open", log_dir])

        open_folder_btn.connect("clicked", on_open_folder_clicked)
        self.log_info_row.add_suffix(open_folder_btn)
        grp_diag.add(self.log_info_row)

        # Row 2: Export Logs
        export_row = Adw.ActionRow(
            title="Export Diagnostics &amp; Logs",
            subtitle="Save active log file to disk for troubleshooting or bug reporting"
        )
        
        export_btn = Gtk.Button(label="Export Logs...")
        export_btn.set_icon_name("document-save-symbolic")
        export_btn.add_css_class("suggested-action")
        export_btn.set_valign(Gtk.Align.CENTER)

        def on_export_clicked(btn):
            dialog = Gtk.FileChooserNative.new(
                "Export Diagnostics & Logs",
                self.get_root() if hasattr(self, "get_root") else None,
                Gtk.FileChooserAction.SAVE,
                "_Save",
                "_Cancel"
            )
            import time
            dialog.set_current_name(f"wavecontroller-diagnostics-{time.strftime('%Y%m%d-%H%M%S')}.log")

            def on_response(dlg, response_id):
                if response_id == Gtk.ResponseType.ACCEPT:
                    target_file = dlg.get_file()
                    if target_file:
                        dest_path = target_file.get_path()
                        if export_logs_to(dest_path):
                            export_btn.set_label("Exported!")
                            GLib.timeout_add(2000, lambda: (export_btn.set_label("Export Logs..."), False)[1])
                dlg.destroy()

            dialog.connect("response", on_response)
            dialog.show()

        export_btn.connect("clicked", on_export_clicked)
        export_row.add_suffix(export_btn)
        grp_diag.add(export_row)

        # Row 3: Clear Logs
        clear_row = Adw.ActionRow(
            title="Clear Active Log",
            subtitle="Truncates the log file to reclaim disk space"
        )
        
        clear_btn = Gtk.Button(label="Clear Log")
        clear_btn.set_icon_name("user-trash-symbolic")
        clear_btn.add_css_class("destructive-action")
        clear_btn.set_valign(Gtk.Align.CENTER)

        def on_clear_clicked(btn):
            clear_logs()
            self._update_log_info()
            clear_btn.set_label("Cleared!")
            GLib.timeout_add(1500, lambda: (clear_btn.set_label("Clear Log"), False)[1])

        clear_btn.connect("clicked", on_clear_clicked)
        clear_row.add_suffix(clear_btn)
        grp_diag.add(clear_row)

        pref_page.add(grp_diag)

        # Group 5: Configuration Backup & Data Management
        grp_backup = Adw.PreferencesGroup(title="Configuration Backup &amp; Data Management")

        # Row 1: Export Backup
        backup_export_row = Adw.ActionRow(
            title="Export Configuration Backup",
            subtitle="Save your channels, mixes, hardware parameters, and LED colors to a JSON file"
        )
        backup_export_btn = Gtk.Button(label="Export Backup...")
        backup_export_btn.set_icon_name("document-save-as-symbolic")
        backup_export_btn.add_css_class("suggested-action")
        backup_export_btn.set_valign(Gtk.Align.CENTER)

        def on_backup_export_clicked(btn):
            dialog = Gtk.FileChooserNative.new(
                "Export Configuration Backup",
                self.get_root(),
                Gtk.FileChooserAction.SAVE,
                "Export",
                "Cancel"
            )
            date_str = datetime.now().strftime("%Y-%m-%d")
            dialog.set_current_name(f"WaveController_Backup_{date_str}.json")
            
            # JSON Filter
            json_filter = Gtk.FileFilter()
            json_filter.set_name("JSON Configuration (*.json)")
            json_filter.add_pattern("*.json")
            dialog.add_filter(json_filter)

            def on_export_resp(dlg, response_id):
                if response_id == Gtk.ResponseType.ACCEPT:
                    target_file = dlg.get_file()
                    if target_file:
                        dest_path = target_file.get_path()
                        if config_manager.export_backup(dest_path):
                            backup_export_btn.set_label("Exported!")
                            GLib.timeout_add(2000, lambda: (backup_export_btn.set_label("Export Backup..."), False)[1])
                dlg.destroy()

            dialog.connect("response", on_export_resp)
            dialog.show()

        backup_export_btn.connect("clicked", on_backup_export_clicked)
        backup_export_row.add_suffix(backup_export_btn)
        grp_backup.add(backup_export_row)

        # Row 2: Import Backup
        backup_import_row = Adw.ActionRow(
            title="Restore from Backup",
            subtitle="Import a previously saved WaveController backup JSON file"
        )
        backup_import_btn = Gtk.Button(label="Restore Backup...")
        backup_import_btn.set_icon_name("document-open-symbolic")
        backup_import_btn.add_css_class("flat")
        backup_import_btn.set_valign(Gtk.Align.CENTER)

        def on_backup_import_clicked(btn):
            dialog = Gtk.FileChooserNative.new(
                "Restore Configuration from Backup",
                self.get_root(),
                Gtk.FileChooserAction.OPEN,
                "Restore",
                "Cancel"
            )
            json_filter = Gtk.FileFilter()
            json_filter.set_name("JSON Configuration (*.json)")
            json_filter.add_pattern("*.json")
            dialog.add_filter(json_filter)

            def on_import_resp(dlg, response_id):
                if response_id == Gtk.ResponseType.ACCEPT:
                    src_file = dlg.get_file()
                    if src_file:
                        src_path = src_file.get_path()
                        if config_manager.import_backup(src_path):
                            backup_import_btn.set_label("Restored!")
                            GLib.timeout_add(2000, lambda: (backup_import_btn.set_label("Restore Backup..."), False)[1])
                dlg.destroy()

            dialog.connect("response", on_import_resp)
            dialog.show()

        backup_import_btn.connect("clicked", on_backup_import_clicked)
        backup_import_row.add_suffix(backup_import_btn)
        grp_backup.add(backup_import_row)

        # Row 3: Factory Reset
        reset_row = Adw.ActionRow(
            title="Reset to Factory Defaults",
            subtitle="Restore all channel assignments, mixes, and hardware settings to defaults"
        )
        reset_btn = Gtk.Button(label="Reset Defaults")
        reset_btn.set_icon_name("edit-clear-all-symbolic")
        reset_btn.add_css_class("destructive-action")
        reset_btn.set_valign(Gtk.Align.CENTER)

        def on_reset_clicked(btn):
            if config_manager.reset_to_defaults():
                reset_btn.set_label("Reset!")
                GLib.timeout_add(2000, lambda: (reset_btn.set_label("Reset Defaults"), False)[1])

        reset_btn.connect("clicked", on_reset_clicked)
        reset_row.add_suffix(reset_btn)
        grp_backup.add(reset_row)

        pref_page.add(grp_backup)

        # Software Updates (mirrors Ballista enclosed updater controls)
        grp_updates = Adw.PreferencesGroup(title="Software Updates")

        self.auto_update_row = Adw.SwitchRow(
            title="Automatically Check for Updates",
            subtitle="Check GitHub on startup and notify when a newer WaveController release is available"
        )
        self.auto_update_row.set_active(config_manager.get("auto_update_check", True))
        self._auto_update_handler_id = self.auto_update_row.connect(
            "notify::active",
            lambda r, _p: config_manager.set("auto_update_check", r.get_active(), immediate=True),
        )
        grp_updates.add(self.auto_update_row)

        self.update_row = Adw.ActionRow(
            title="Check for Updates",
            subtitle="Check GitHub for newer WaveController releases",
            icon_name="software-update-available-symbolic",
        )
        update_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        update_box.set_valign(Gtk.Align.CENTER)
        update_spinner = Gtk.Spinner()
        update_spinner.set_visible(False)
        check_updates_btn = Gtk.Button(label="Check for Updates")
        check_updates_btn.add_css_class("flat")
        update_box.append(update_spinner)
        update_box.append(check_updates_btn)
        self.update_row.add_suffix(update_box)

        def _on_check_updates_clicked(_btn):
            check_updates_btn.set_sensitive(False)
            update_spinner.set_visible(True)
            update_spinner.start()
            self.update_row.set_subtitle("Checking for updates...")

            parent_root = self.get_root() or self

            def _on_status(status):
                update_spinner.stop()
                update_spinner.set_visible(False)
                check_updates_btn.set_sensitive(True)
                win = self.get_root()
                if status.kind == ManualCheckKind.UPDATE_AVAILABLE:
                    self.update_row.set_subtitle(f"WaveController {status.value} is available")
                elif status.kind == ManualCheckKind.UP_TO_DATE:
                    msg = f"WaveController {status.value} is already up to date"
                    self.update_row.set_subtitle(msg)
                    if win is not None and hasattr(win, "add_toast"):
                        win.add_toast(msg)
                else:
                    self.update_row.set_subtitle(status.value)
                    if win is not None and hasattr(win, "add_toast"):
                        win.add_toast(status.value)

            check_for_update_interactive(parent_root, _on_status)

        check_updates_btn.connect("clicked", _on_check_updates_clicked)
        grp_updates.add(self.update_row)

        pref_page.add(grp_updates)

        # Center-Aligned About Footer (Zero emojis, clean typography & links)
        grp_about = Adw.PreferencesGroup()
        about_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        about_box.set_halign(Gtk.Align.CENTER)
        about_box.set_margin_top(12)
        about_box.set_margin_bottom(24)

        app_title_lbl = Gtk.Label(label=f"WaveController v{__version__}")
        app_title_lbl.add_css_class("heading")
        app_title_lbl.set_halign(Gtk.Align.CENTER)
        about_box.append(app_title_lbl)

        github_link = Gtk.LinkButton(
            uri=__github__,
            label="GitHub"
        )
        github_link.add_css_class("flat")
        github_link.set_halign(Gtk.Align.CENTER)
        about_box.append(github_link)

        issues_link = Gtk.LinkButton(
            uri=__issues__,
            label="Submit Issue"
        )
        issues_link.add_css_class("flat")
        issues_link.set_halign(Gtk.Align.CENTER)
        about_box.append(issues_link)

        grp_about.add(about_box)
        pref_page.add(grp_about)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        scrolled.set_child(pref_page)
        self.append(scrolled)

    def sync_auto_update_switch(self, active: bool):
        """Syncs the Automatic Update Checks toggle when changed from the updater modal."""
        if hasattr(self, "auto_update_row") and hasattr(self, "_auto_update_handler_id"):
            with blocked_handler(self.auto_update_row, self._auto_update_handler_id):
                self.auto_update_row.set_active(bool(active))

    def _update_log_info(self):
        self.log_info_row.set_subtitle(f"{get_log_file_path()} ({get_log_size_str()})")

    def _on_theme_toggled(self, row, *args):
        is_sys = row.get_active()
        config_manager.set("use_system_theme", is_sys, immediate=True)
        if self.on_theme_changed:
            self.on_theme_changed()

    # --- Named Profiles Management ---
    def refresh_profiles_list(self):
        if not hasattr(self, "grp_profiles"):
            return
        for row in self._profile_rows:
            try:
                self.grp_profiles.remove(row)
            except Exception:
                pass
        self._profile_rows.clear()

        profiles = self.profile_mgr.list_profiles() if self.profile_mgr else []
        if not profiles:
            empty_row = Adw.ActionRow(
                title="No Saved Profiles",
                subtitle="Click 'Save Current As...' above to snapshot your current studio configuration"
            )
            self.grp_profiles.add(empty_row)
            self._profile_rows.append(empty_row)
            return

        for prof in profiles:
            pname = prof["name"]
            is_active = bool(prof.get("is_active", False))
            sub = f"{prof.get('channel_count', 0)} channels • {prof.get('mix_count', 0)} mixes"
            if is_active:
                sub = f"Active Profile • {sub}"

            row = Adw.ActionRow(title=pname, subtitle=sub)
            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            actions.set_valign(Gtk.Align.CENTER)

            if is_active:
                upd_btn = Gtk.Button(label="Update")
                upd_btn.set_tooltip_text(f"Overwrite '{pname}' with current mixer & hardware settings")
                upd_btn.add_css_class("flat")
                upd_btn.connect("clicked", lambda b, n=pname: self._on_update_profile_clicked(n))
                actions.append(upd_btn)
            else:
                load_btn = Gtk.Button(label="Load")
                load_btn.add_css_class("suggested-action")
                load_btn.connect("clicked", lambda b, n=pname: self._on_load_profile_clicked(n))
                actions.append(load_btn)

            ren_btn = Gtk.Button(icon_name="document-edit-symbolic")
            ren_btn.add_css_class("flat")
            ren_btn.set_tooltip_text(f"Rename '{pname}'")
            ren_btn.connect("clicked", lambda b, n=pname: self._on_rename_profile_clicked(n))
            actions.append(ren_btn)

            exp_btn = Gtk.Button(icon_name="document-save-as-symbolic")
            exp_btn.add_css_class("flat")
            exp_btn.set_tooltip_text(f"Export '{pname}' to JSON")
            exp_btn.connect("clicked", lambda b, n=pname: self._on_export_profile_clicked(n))
            actions.append(exp_btn)

            del_btn = Gtk.Button(icon_name="user-trash-symbolic")
            del_btn.add_css_class("flat")
            del_btn.add_css_class("destructive-action")
            del_btn.set_tooltip_text(f"Delete '{pname}'")
            del_btn.connect("clicked", lambda b, n=pname: self._on_delete_profile_clicked(n))
            actions.append(del_btn)

            row.add_suffix(actions)
            self.grp_profiles.add(row)
            self._profile_rows.append(row)

    def _on_save_new_profile_clicked(self, _btn):
        root = self.get_root() if isinstance(self.get_root(), Gtk.Window) else None
        dialog = Adw.MessageDialog(
            transient_for=root,
            heading="Save New Studio Profile",
            body="Enter a name for this mixer, DSP FX, Audio Ducking, and hardware preset."
        )
        entry = Gtk.Entry()
        entry.set_placeholder_text("e.g. Streaming, Podcast, Gaming, Work")
        entry.set_activates_default(True)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save Profile")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("save")

        def _on_resp(d, resp):
            if resp == "save":
                pname = entry.get_text().strip()
                if pname and self.profile_mgr:
                    self.profile_mgr.save_profile(
                        pname,
                        pipewire_mgr=self.pipewire_mgr,
                        hardware_mgr=self.hardware_mgr,
                        ducking_engine=self.ducking_engine,
                    )
                    self.refresh_profiles_list()
                    if callable(self.on_profile_changed):
                        self.on_profile_changed()

        dialog.connect("response", _on_resp)
        dialog.present()

    def _on_load_profile_clicked(self, name: str):
        if not self.profile_mgr:
            return
        ok, _msg = self.profile_mgr.load_profile(
            name,
            pipewire_mgr=self.pipewire_mgr,
            hardware_mgr=self.hardware_mgr,
            ducking_engine=self.ducking_engine,
        )
        self.refresh_profiles_list()
        if ok and callable(self.on_profile_changed):
            self.on_profile_changed()

    def _on_update_profile_clicked(self, name: str):
        if not self.profile_mgr:
            return
        self.profile_mgr.save_profile(
            name,
            pipewire_mgr=self.pipewire_mgr,
            hardware_mgr=self.hardware_mgr,
            ducking_engine=self.ducking_engine,
        )
        self.refresh_profiles_list()

    def _on_rename_profile_clicked(self, old_name: str):
        root = self.get_root() if isinstance(self.get_root(), Gtk.Window) else None
        dialog = Adw.MessageDialog(
            transient_for=root,
            heading=f"Rename Profile '{old_name}'",
            body="Enter a new name for this profile."
        )
        entry = Gtk.Entry()
        entry.set_text(old_name)
        entry.set_activates_default(True)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("rename", "Rename")
        dialog.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("rename")

        def _on_resp(d, resp):
            if resp == "rename":
                new_name = entry.get_text().strip()
                if new_name and self.profile_mgr:
                    self.profile_mgr.rename_profile(old_name, new_name)
                    self.refresh_profiles_list()

        dialog.connect("response", _on_resp)
        dialog.present()

    def _on_delete_profile_clicked(self, name: str):
        root = self.get_root() if isinstance(self.get_root(), Gtk.Window) else None
        dialog = Adw.MessageDialog(
            transient_for=root,
            heading=f"Delete Profile '{name}'?",
            body="This permanently deletes the saved profile snapshot. Your current live mixer setup is not changed."
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def _on_resp(d, resp):
            if resp == "delete" and self.profile_mgr:
                self.profile_mgr.delete_profile(name)
                self.refresh_profiles_list()

        dialog.connect("response", _on_resp)
        dialog.present()

    def _on_export_profile_clicked(self, name: str):
        dialog = Gtk.FileChooserNative.new(
            f"Export Profile '{name}'",
            self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
            Gtk.FileChooserAction.SAVE,
            "Export",
            "Cancel"
        )
        dialog.set_current_name(f"WaveController_Profile_{name.replace(' ', '_')}.json")
        json_filter = Gtk.FileFilter()
        json_filter.set_name("WaveController Profile (*.json)")
        json_filter.add_pattern("*.json")
        dialog.add_filter(json_filter)

        def _on_resp(dlg, response_id):
            if response_id == Gtk.ResponseType.ACCEPT and self.profile_mgr:
                target_file = dlg.get_file()
                if target_file:
                    self.profile_mgr.export_profile(name, target_file.get_path())
            dlg.destroy()

        dialog.connect("response", _on_resp)
        dialog.show()

    def _on_import_profile_clicked(self, _btn):
        dialog = Gtk.FileChooserNative.new(
            "Import Studio Profile",
            self.get_root() if isinstance(self.get_root(), Gtk.Window) else None,
            Gtk.FileChooserAction.OPEN,
            "Import",
            "Cancel"
        )
        json_filter = Gtk.FileFilter()
        json_filter.set_name("WaveController Profile (*.json)")
        json_filter.add_pattern("*.json")
        dialog.add_filter(json_filter)

        def _on_resp(dlg, response_id):
            if response_id == Gtk.ResponseType.ACCEPT and self.profile_mgr:
                src_file = dlg.get_file()
                if src_file:
                    self.profile_mgr.import_profile(src_file.get_path())
                    self.refresh_profiles_list()
            dlg.destroy()

        dialog.connect("response", _on_resp)
        dialog.show()
