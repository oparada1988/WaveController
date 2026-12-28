import os
import time
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, Gdk, Pango, GLib

from .views.mixer_matrix import MixerMatrixView
from .views.device_settings import UnifiedDeviceSettingsView, AddDeviceDialog, SelectDefaultDeviceDialog
from .views.effects_view import EffectsView
from .views.audio_flow_view import AudioFlowView
from .views.settings_view import SettingsView
from .views.setup_wizard import SetupWizardDialog
from .views.compact_mixer import CompactMixerWindow
from .views.shortcuts_dialog import ShortcutsManager
from .views.updater_dialog import check_for_update_on_startup
from .engine.config_manager import config_manager
from .engine.profile_manager import profile_manager as default_profile_manager
from .utils.logger import get_logger

log = get_logger("Window")

class WaveMainWindow(Adw.ApplicationWindow):
    """
    Main WaveController Desktop Window with unified Adw.HeaderBar, compact resizable sidebar,
    user-curated Audio Devices Hub (Duplex/Input/Output), and multi-mix matrix sub-mixing layout.
    """
    SIDEBAR_MIN_WIDTH = 68
    SIDEBAR_MAX_WIDTH = 295
    SIDEBAR_DEFAULT_WIDTH = 295
    SIDEBAR_COLLAPSE_ENTER = 115
    SIDEBAR_COLLAPSE_EXIT = 130
    SIDEBAR_BADGE_HIDE_WIDTH = 215

    def __init__(self, app, pipewire_mgr, peak_monitor, hardware_mgr, profile_mgr=None, ducking_engine=None, **kwargs):
        super().__init__(application=app, title="WaveController", **kwargs)
        self.pipewire_mgr = pipewire_mgr
        self.peak_monitor = peak_monitor
        self.hardware_mgr = hardware_mgr
        self.profile_mgr = profile_mgr if profile_mgr is not None else default_profile_manager
        self.ducking_engine = ducking_engine if ducking_engine is not None else getattr(pipewire_mgr, "ducking_engine", None)
        if self.hardware_mgr and self.pipewire_mgr:
            self.hardware_mgr.pipewire_mgr = self.pipewire_mgr
            self.pipewire_mgr.hardware_mgr = self.hardware_mgr

        self.compact_window = None
        self._shortcuts_mgr = ShortcutsManager(self)
        self.device_views = {}
        self.device_buttons = {}
        self._sidebar_text_widgets = []
        self._sidebar_badge_widgets = []
        self._sidebar_row_boxes = []
        self._sidebar_collapsed = bool(config_manager.get("sidebar_collapsed", False))
        saved_sb_w = int(config_manager.get("sidebar_width", self.SIDEBAR_DEFAULT_WIDTH) or self.SIDEBAR_DEFAULT_WIDTH)
        self._sidebar_expanded_width = max(self.SIDEBAR_COLLAPSE_EXIT, min(self.SIDEBAR_MAX_WIDTH, saved_sb_w))
        self._sidebar_current_width = self.SIDEBAR_MIN_WIDTH if self._sidebar_collapsed else self._sidebar_expanded_width
        self._sidebar_icon_only = self._sidebar_collapsed

        # Restore saved window size & maximized state
        win_state = config_manager.get("window_state", {"width": 1280, "height": 780, "maximized": False})
        saved_w = max(int(win_state.get("width", 1280)), 800)
        saved_h = max(int(win_state.get("height", 780)), 500)
        self._last_unmaximized_width = saved_w
        self._last_unmaximized_height = saved_h

        self.set_default_size(saved_w, saved_h)
        if win_state.get("maximized", False):
            self.maximize()

        self.add_css_class("wave-window")
        self.set_icon_name("com.oparada.WaveController")
        self._apply_theme()
        self.connect("close-request", self._on_close_request)
        self.connect("notify::default-width", self._on_window_size_changed)
        self.connect("notify::default-height", self._on_window_size_changed)
        self.connect("notify::maximized", self._on_window_size_changed)
        self.connect("notify::visible", self._on_window_visibility_changed)
        self._last_auto_update_check_ts = 0.0
        self._auto_update_cooldown_s = 60.0
        self._restoring_from_compact = False

        # Load Custom CSS
        css_path = os.path.join(os.path.dirname(__file__), "utils", "style.css")
        if os.path.exists(css_path):
            provider = Gtk.CssProvider()
            provider.load_from_path(css_path)
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        # ToolbarView providing standard title bar + window controls (Minimize, Maximize, Close)
        toolbar_view = Adw.ToolbarView()

        # Top HeaderBar
        header_bar = Adw.HeaderBar()
        header_bar.set_show_title(True)
        
        # Window Title Widget (Text only, no icon)
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        app_lbl = Gtk.Label(label="WaveController")
        app_lbl.add_css_class("wave-sidebar-title")
        title_box.append(app_lbl)
        header_bar.set_title_widget(title_box)

        toolbar_view.add_top_bar(header_bar)

        # Main Split Box (Sidebar + Resize Handle + Content View)
        main_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        
        # 1. Left Compact Resizable Sidebar
        sidebar = self._build_sidebar()
        self.sidebar = sidebar
        main_box.append(sidebar)

        # Interactive Resize Sash (68px min collapsed <-> 295px max expanded)
        resize_handle = self._build_sidebar_resize_handle(main_box, sidebar)
        main_box.append(resize_handle)

        sidebar_toggle = Gtk.Button.new_from_icon_name("sidebar-show-symbolic")
        sidebar_toggle.add_css_class("flat")
        sidebar_toggle.add_css_class("wave-icon-btn")
        sidebar_toggle.set_tooltip_text("Collapse Sidebar (Ctrl+B)")
        sidebar_toggle.connect("clicked", lambda btn: self._toggle_sidebar(btn, sidebar))
        header_bar.pack_start(sidebar_toggle)
        self._sidebar_toggle_btn = sidebar_toggle
        self._apply_sidebar_state(sidebar)

        # Compact Mode Launcher Button (Right side of the title bar)
        compact_btn = Gtk.Button.new_from_icon_name("compact-mode-symbolic")
        compact_btn.add_css_class("flat")
        compact_btn.add_css_class("wave-icon-btn")
        compact_btn.set_tooltip_text("Compact Mode (Ctrl+M)")
        compact_btn.connect("clicked", lambda btn: self._enter_compact_mode())
        header_bar.pack_end(compact_btn)
        self.compact_btn = compact_btn

        # Named Profiles Quick Switcher (Header Bar)
        self.profile_btn = Gtk.MenuButton()
        self.profile_btn.add_css_class("flat")
        self.profile_btn.set_tooltip_text("Switch or Save Studio Profile")
        prof_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        prof_icon = Gtk.Image.new_from_icon_name("folder-bookmarks-symbolic")
        prof_icon.set_pixel_size(16)
        self.profile_btn_lbl = Gtk.Label(label=self._get_profile_button_label())
        self.profile_btn_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.profile_btn_lbl.set_max_width_chars(18)
        prof_btn_box.append(prof_icon)
        prof_btn_box.append(self.profile_btn_lbl)
        self.profile_btn.set_child(prof_btn_box)
        self._profile_popover = Gtk.Popover()
        self._profile_popover.add_css_class("wave-popover")
        self._profile_popover.set_autohide(True)
        self._profile_popover.connect("show", lambda *a: self._rebuild_profile_popover())
        self.profile_btn.set_popover(self._profile_popover)
        header_bar.pack_end(self.profile_btn)

        # Live Audio Ducking Status Pill (shown when ducking is enabled/active)
        self.ducking_pill_btn = Gtk.Button()
        self.ducking_pill_btn.add_css_class("flat")
        self.ducking_pill_btn.set_tooltip_text("Audio Ducking status — click to open Audio Ducking controls")
        duck_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        duck_icon = Gtk.Image.new_from_icon_name("audio-volume-low-symbolic")
        duck_icon.set_pixel_size(14)
        self.ducking_pill_lbl = Gtk.Label(label="Ducking")
        self.ducking_pill_lbl.add_css_class("caption")
        duck_box.append(duck_icon)
        duck_box.append(self.ducking_pill_lbl)
        self.ducking_pill_btn.set_child(duck_box)
        self.ducking_pill_btn.connect("clicked", lambda b: self._switch_view("effects", self.fx_btn))
        self.ducking_pill_btn.set_visible(False)
        header_bar.pack_end(self.ducking_pill_btn)

        # 2. Main Content Stack
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        self.mixer_view = MixerMatrixView(
            self.pipewire_mgr,
            self.peak_monitor,
            self.hardware_mgr,
            on_mix_list_changed=self._on_mix_list_changed
        )
        self.stack.add_named(self.mixer_view, "mixes")

        self.effects_view = EffectsView(
            pipewire_mgr=self.pipewire_mgr,
            ducking_engine=self.ducking_engine,
            on_global_fx_changed_callback=self._on_global_fx_changed
        )
        self.stack.add_named(self.effects_view, "effects")

        def _on_audio_flow_topology_changed():
            self._on_mix_list_changed()
            if hasattr(self, "mixer_view") and hasattr(self.mixer_view, "_rebuild_grid"):
                GLib.idle_add(self.mixer_view._rebuild_grid)

        self.audio_flow_view = AudioFlowView(
            pipewire_mgr=self.pipewire_mgr,
            hardware_mgr=self.hardware_mgr,
            peak_monitor=self.peak_monitor,
            mixer_view=self.mixer_view,
            on_topology_changed=_on_audio_flow_topology_changed
        )
        self.stack.add_named(self.audio_flow_view, "audio_flow")

        self.settings_view = SettingsView(
            self.hardware_mgr,
            pipewire_mgr=self.pipewire_mgr,
            profile_mgr=self.profile_mgr,
            ducking_engine=self.ducking_engine,
            on_theme_changed=self._apply_theme,
            on_hw_defaults_changed=self._on_system_defaults_changed,
            on_game_settings_changed=lambda: GLib.idle_add(self.mixer_view.refresh_device_names) if hasattr(self, "mixer_view") else None,
            on_profile_changed=lambda: GLib.idle_add(self.refresh_after_profile_change),
        )
        self.stack.add_named(self.settings_view, "settings")

        main_box.append(self.stack)

        toolbar_view.set_content(main_box)
        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)

        # Populate dynamic device views and sidebar list
        self._rebuild_device_views()

        self.hardware_mgr.on_device_renamed_callback = lambda *a: GLib.idle_add(self._on_device_renamed)
        self.hardware_mgr.on_devices_changed_callback = lambda *a: GLib.idle_add(self._on_devices_changed)
        self.hardware_mgr.on_device_disconnected_callback = lambda device_key: GLib.idle_add(self._on_device_disconnected, device_key)
        self.hardware_mgr.on_new_device_detected_callback = lambda dev_info: GLib.idle_add(self._on_new_device_detected, dev_info)

        # Check for first-time OOBE setup
        GLib.timeout_add(300, self._check_first_run_setup)

        # Check for untracked connected devices (such as Wave XLR) on launch
        GLib.timeout_add(800, self._check_initial_untracked_devices)

        # Register desktop keyboard accelerators
        self._setup_keyboard_shortcuts()

        # Subscribe to profile and ducking live status notifications
        if self.profile_mgr:
            self._profile_listener_cb = lambda *a: GLib.idle_add(self._refresh_profile_header_label)
            self.profile_mgr.add_listener(self._profile_listener_cb)
        if self.ducking_engine:
            self._ducking_listener_cb = lambda st: GLib.idle_add(self._update_ducking_pill, st)
            self.ducking_engine.add_listener(self._ducking_listener_cb)
            self._update_ducking_pill(self.ducking_engine.get_live_status())

    def _setup_keyboard_shortcuts(self):
        """Registers desktop keyboard accelerators for seamless navigation and mode switching."""
        ctrl = Gtk.ShortcutController.new()
        ctrl.set_scope(Gtk.ShortcutScope.LOCAL)

        def _action_wrap(cb):
            return Gtk.CallbackAction.new(lambda *a: (cb(), True)[1])

        shortcuts = [
            ("<Control>m", lambda: self._enter_compact_mode()),
            ("<Control>b", lambda: self._toggle_sidebar(self._sidebar_toggle_btn, self.sidebar)),
            ("<Control>1", lambda: self._switch_view("mixes", self.mixes_btn)),
            ("<Control>2", lambda: self._switch_view("effects", self.fx_btn)),
            ("<Control>3", lambda: self._switch_view("audio_flow", self.audio_flow_btn)),
            ("<Control>4", lambda: self._switch_view("settings", self.settings_btn)),
            ("<Control>q", lambda: self.close()),
            ("<Control>w", lambda: self.close()),
            ("F1", lambda: self.show_shortcuts_window()),
            ("<Control>question", lambda: self.show_shortcuts_window()),
            ("<Control>slash", lambda: self.show_shortcuts_window()),
            ("Escape", lambda: self._on_escape_pressed()),
        ]

        for trigger_str, cb in shortcuts:
            trigger = Gtk.ShortcutTrigger.parse_string(trigger_str)
            if trigger:
                shortcut = Gtk.Shortcut.new(trigger, _action_wrap(cb))
                ctrl.add_shortcut(shortcut)

        self.add_controller(ctrl)

    def _on_escape_pressed(self):
        """Contextually dismisses active transient UI layers (FX Sidebar or Audio Flow node selection)."""
        if hasattr(self, "mixer_view") and hasattr(self.mixer_view, "fx_revealer"):
            if self.mixer_view.fx_revealer.get_reveal_child():
                self.mixer_view._hide_fx_sidebar()
                return
        if hasattr(self, "audio_flow_view") and hasattr(self.audio_flow_view, "canvas"):
            if getattr(self.audio_flow_view.canvas, "selected_node", None) is not None:
                self.audio_flow_view.canvas.select_node(None)
                return

    def show_shortcuts_window(self):
        """Displays the native GTK4/Libadwaita Keyboard Shortcuts overview dialog."""
        self._shortcuts_mgr.show(transient_parent=self)

    def _apply_theme(self):
        """Applies either the default Midnight Dark theme or follows standard GTK/Libadwaita system theme."""
        use_sys = config_manager.get("use_system_theme", False)
        if use_sys:
            self.remove_css_class("theme-midnight")
        else:
            self.add_css_class("theme-midnight")

    def save_window_state(self, immediate: bool = False):
        """Persists current window geometry, unmaximized bounds, and maximized status."""
        is_max = self.is_maximized()
        w = self.get_width()
        h = self.get_height()
        if not is_max and w >= 400 and h >= 300:
            self._last_unmaximized_width = w
            self._last_unmaximized_height = h

        target_w = self._last_unmaximized_width or 1280
        target_h = self._last_unmaximized_height or 780

        config_manager.set("window_state", {
            "width": target_w,
            "height": target_h,
            "maximized": is_max
        }, immediate=immediate)

    def _on_window_size_changed(self, *args):
        # Debounced: avoids a disk write on every pixel during a live resize drag
        self.save_window_state()

    def _on_window_visibility_changed(self, *args):
        self.save_window_state()
        if not self.get_visible():
            return
        if self._restoring_from_compact:
            self._restoring_from_compact = False
            return
        # Mirrors Ballista: re-check for updates on tray restore / first show after --daemon
        # with a 60s cooldown and zero background polling while hidden in tray.
        fake_override = bool(os.environ.get("WAVECONTROLLER_FAKE_VERSION", "").strip())
        if not fake_override:
            if not config_manager.get("first_run_completed", False):
                return
            if not config_manager.get("auto_update_check", True):
                return
            now = time.monotonic()
            if self._last_auto_update_check_ts > 0.0 and (now - self._last_auto_update_check_ts) < self._auto_update_cooldown_s:
                return
        self._last_auto_update_check_ts = time.monotonic()
        GLib.timeout_add(600, self._check_for_updates_on_startup)

    def _on_close_request(self, win):
        # Immediate: ensures the final geometry isn't lost if the app quits before the debounce timer fires
        self.save_window_state(immediate=True)
        if hasattr(self, "audio_flow_view") and hasattr(self.audio_flow_view, "cleanup"):
            self.audio_flow_view.cleanup()
        if self.compact_window:
            self.compact_window.set_visible(False)
        close_to_tray = config_manager.get("close_to_tray", True)
        if close_to_tray:
            self.set_visible(False)
            return True  # Prevents default destruction and keeps daemon running
        self._cleanup_on_destroy()
        if self.compact_window:
            self.compact_window.destroy()
            self.compact_window = None
        return False

    def _cleanup_on_destroy(self):
        """Detaches engine listeners, child view timers, and shortcuts dialog on permanent window destroy."""
        if getattr(self, "_profile_listener_cb", None) and self.profile_mgr and hasattr(self.profile_mgr, "remove_listener"):
            self.profile_mgr.remove_listener(self._profile_listener_cb)
            self._profile_listener_cb = None
        if getattr(self, "_ducking_listener_cb", None) and self.ducking_engine and hasattr(self.ducking_engine, "remove_listener"):
            self.ducking_engine.remove_listener(self._ducking_listener_cb)
            self._ducking_listener_cb = None
        if hasattr(self, "_teardown_device_views"):
            self._teardown_device_views()
        if hasattr(self, "mixer_view") and hasattr(self.mixer_view, "cleanup"):
            self.mixer_view.cleanup()
        if hasattr(self, "effects_view") and hasattr(self.effects_view, "cleanup"):
            self.effects_view.cleanup()
        if hasattr(self, "_shortcuts_mgr") and hasattr(self._shortcuts_mgr, "destroy"):
            self._shortcuts_mgr.destroy()

    def _style_sidebar_label(self, lbl: Gtk.Label):
        """Configures a sidebar label to ellipsize cleanly without blocking sidebar shrink."""
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_width_chars(0)
        lbl.set_max_width_chars(1)
        lbl.set_xalign(0.0)
        lbl.set_halign(Gtk.Align.FILL)
        lbl.set_hexpand(True)

    def _build_sidebar(self) -> Gtk.Box:
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sidebar.add_css_class("wave-sidebar")
        sidebar.set_overflow(Gtk.Overflow.HIDDEN)
        sidebar.set_size_request(self._sidebar_current_width, -1)
        sidebar.set_hexpand(False)

        # Section 1: Mixes & Effects (Top / 1st Position)
        sec1_lbl = Gtk.Label(label="Mixes & Effects")
        sec1_lbl.add_css_class("wave-sidebar-section-title")
        self._style_sidebar_label(sec1_lbl)
        self._register_sidebar_text(sec1_lbl)
        sidebar.append(sec1_lbl)

        self.mixes_btn = Gtk.Button()
        self.mixes_btn.add_css_class("flat")
        self.mixes_btn.add_css_class("wave-sidebar-row")
        self.mixes_btn.add_css_class("selected")
        self.mixes_btn.set_tooltip_text("Mixes (Ctrl+1)")
        
        mix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._sidebar_row_boxes.append(mix_box)
        mix_icon = Gtk.Image.new_from_icon_name("view-grid-symbolic")
        mix_icon.set_pixel_size(24)
        mix_lbl = Gtk.Label(label="Mixes")
        self._style_sidebar_label(mix_lbl)
        self._register_sidebar_text(mix_lbl)
        mix_box.append(mix_icon)
        mix_box.append(mix_lbl)
        self.mixes_btn.set_child(mix_box)
        self.mixes_btn.connect("clicked", lambda b: self._switch_view("mixes", self.mixes_btn))
        sidebar.append(self.mixes_btn)

        self.fx_btn = Gtk.Button()
        self.fx_btn.add_css_class("flat")
        self.fx_btn.add_css_class("wave-sidebar-row")
        self.fx_btn.set_tooltip_text("Effects Manager (Ctrl+2)")
        
        fx_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._sidebar_row_boxes.append(fx_box)
        fx_icon = Gtk.Image.new_from_icon_name("system-run-symbolic")
        fx_icon.set_pixel_size(24)
        fx_lbl = Gtk.Label(label="Effects Manager")
        self._style_sidebar_label(fx_lbl)
        self._register_sidebar_text(fx_lbl)
        fx_box.append(fx_icon)
        fx_box.append(fx_lbl)
        self.fx_btn.set_child(fx_box)
        self.fx_btn.connect("clicked", lambda b: self._switch_view("effects", self.fx_btn))
        sidebar.append(self.fx_btn)

        self.audio_flow_btn = Gtk.Button()
        self.audio_flow_btn.add_css_class("flat")
        self.audio_flow_btn.add_css_class("wave-sidebar-row")
        self.audio_flow_btn.set_tooltip_text("Audio Flow (Ctrl+3)")

        flow_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._sidebar_row_boxes.append(flow_box)
        flow_icon = Gtk.Image.new_from_icon_name("audio-flow-symbolic")
        flow_icon.set_pixel_size(24)
        flow_lbl = Gtk.Label(label="Audio Flow")
        self._style_sidebar_label(flow_lbl)
        self._register_sidebar_text(flow_lbl)
        flow_box.append(flow_icon)
        flow_box.append(flow_lbl)
        self.audio_flow_btn.set_child(flow_box)
        self.audio_flow_btn.connect("clicked", lambda b: self._switch_view("audio_flow", self.audio_flow_btn))
        sidebar.append(self.audio_flow_btn)

        # Section 2: Audio Hardware Devices Header with [+] button (2nd Position)
        sec2_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sec2_box.add_css_class("wave-sidebar-devices-header")
        sec2_box.set_margin_start(16)
        sec2_box.set_margin_end(12)
        sec2_box.set_margin_top(14)
        sec2_box.set_margin_bottom(6)
        self._sidebar_devices_header = sec2_box

        sec2_dev_lbl = Gtk.Label(label="Audio Devices")
        sec2_dev_lbl.add_css_class("wave-sidebar-section-title")
        self._style_sidebar_label(sec2_dev_lbl)
        self._register_sidebar_text(sec2_dev_lbl)
        sec2_dev_lbl.set_margin_start(0)
        sec2_dev_lbl.set_margin_end(0)
        sec2_dev_lbl.set_margin_top(0)
        sec2_dev_lbl.set_margin_bottom(0)
        sec2_box.append(sec2_dev_lbl)

        add_header_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        add_header_btn.add_css_class("flat")
        add_header_btn.add_css_class("wave-icon-btn")
        add_header_btn.set_tooltip_text("Add Audio Device")
        add_header_btn.connect("clicked", lambda b: self._open_add_device_dialog())
        self._sidebar_add_dev_btn = add_header_btn
        sec2_box.append(add_header_btn)
        sidebar.append(sec2_box)

        # Container for tracked device list rows
        self.device_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        sidebar.append(self.device_list_box)

        sidebar.append(Gtk.Box(vexpand=True)) # Spacer

        # Bottom Footer Navigation: Settings
        self.settings_btn = Gtk.Button()
        self.settings_btn.add_css_class("flat")
        self.settings_btn.add_css_class("wave-sidebar-row")
        self.settings_btn.set_tooltip_text("Settings (Ctrl+4)")
        
        set_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._sidebar_row_boxes.append(set_box)
        set_icon = Gtk.Image.new_from_icon_name("emblem-system-symbolic")
        set_icon.set_pixel_size(24)
        set_lbl = Gtk.Label(label="Settings")
        self._style_sidebar_label(set_lbl)
        self._register_sidebar_text(set_lbl)
        set_box.append(set_icon)
        set_box.append(set_lbl)
        self.settings_btn.set_child(set_box)
        self.settings_btn.connect("clicked", lambda b: self._switch_view("settings", self.settings_btn))
        sidebar.append(self.settings_btn)

        sidebar.set_margin_bottom(12)
        return sidebar

    def _build_sidebar_resize_handle(self, main_box: Gtk.Box, sidebar: Gtk.Box) -> Gtk.Box:
        """Builds a thin draggable vertical sash between the sidebar and main content."""
        handle = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        handle.add_css_class("wave-sidebar-resize-handle")
        handle.set_size_request(6, -1)
        handle.set_hexpand(False)
        handle.set_vexpand(True)
        handle.set_tooltip_text("Drag to resize sidebar (double-click to toggle)")
        try:
            handle.set_cursor(Gdk.Cursor.new_from_name("col-resize", None))
        except Exception:
            pass

        drag_state = {"active": False, "start_main_x": 0.0, "start_w": self._sidebar_current_width, "start_x": 0.0, "start_y": 0.0}
        drag = Gtk.GestureDrag.new()

        def on_drag_begin(_g, sx, sy):
            if getattr(self, "_sidebar_animation", None):
                self._sidebar_animation.pause()
            res = handle.translate_coordinates(main_box, sx, sy)
            main_x = float(res[0]) if res else float(sx)
            drag_state["active"] = True
            drag_state["start_main_x"] = main_x
            drag_state["start_w"] = int(sidebar.get_width() or self._sidebar_current_width)
            drag_state["start_x"] = float(sx)
            drag_state["start_y"] = float(sy)
            handle.add_css_class("dragging")

        def on_drag_update(_g, dx, dy):
            if not drag_state["active"]:
                return
            res = handle.translate_coordinates(main_box, drag_state["start_x"] + dx, drag_state["start_y"] + dy)
            if not res:
                return
            delta_x = float(res[0]) - drag_state["start_main_x"]
            new_w = max(self.SIDEBAR_MIN_WIDTH, min(self.SIDEBAR_MAX_WIDTH, int(round(drag_state["start_w"] + delta_x))))
            self._apply_sidebar_width(sidebar, new_w, from_drag=True)

        def on_drag_end(_g, _dx, _dy):
            if not drag_state["active"]:
                return
            drag_state["active"] = False
            handle.remove_css_class("dragging")
            if self._sidebar_current_width <= self.SIDEBAR_COLLAPSE_ENTER:
                self._sidebar_collapsed = True
                config_manager.set("sidebar_collapsed", True, immediate=True)
                self._animate_sidebar_to_width(sidebar, self.SIDEBAR_MIN_WIDTH, collapsed=True)
            else:
                self._sidebar_collapsed = False
                self._sidebar_expanded_width = max(self.SIDEBAR_COLLAPSE_EXIT, min(self.SIDEBAR_MAX_WIDTH, self._sidebar_current_width))
                config_manager.set("sidebar_collapsed", False, immediate=False)
                config_manager.set("sidebar_width", self._sidebar_expanded_width, immediate=True)
                self._apply_sidebar_width(sidebar, self._sidebar_expanded_width, from_drag=False)

        drag.connect("drag-begin", on_drag_begin)
        drag.connect("drag-update", on_drag_update)
        drag.connect("drag-end", on_drag_end)
        handle.add_controller(drag)

        dbl = Gtk.GestureClick.new()
        dbl.connect("pressed", lambda _g, n, _x, _y: self._toggle_sidebar(self._sidebar_toggle_btn, sidebar) if n == 2 else None)
        handle.add_controller(dbl)
        return handle

    def _register_sidebar_text(self, widget):
        self._sidebar_text_widgets.append(widget)

    def _register_sidebar_badge(self, widget):
        self._sidebar_badge_widgets.append(widget)

    def _apply_sidebar_width(self, sidebar: Gtk.Box, width: int, from_drag: bool = False):
        """Updates sidebar width and responsive icon/label/badge visibility cleanly."""
        w = max(self.SIDEBAR_MIN_WIDTH, min(self.SIDEBAR_MAX_WIDTH, int(round(width))))
        self._sidebar_current_width = w
        sidebar.set_size_request(w, -1)

        # Hysteresis prevents flicker when dragging across the icon-only threshold
        if self._sidebar_icon_only:
            icon_only = w < self.SIDEBAR_COLLAPSE_EXIT
        else:
            icon_only = w <= self.SIDEBAR_COLLAPSE_ENTER
        self._sidebar_icon_only = icon_only

        show_badges = (not icon_only) and (w >= self.SIDEBAR_BADGE_HIDE_WIDTH)

        for widget in self._sidebar_text_widgets:
            if widget.get_parent() is not None:
                widget.set_visible(not icon_only)
        for badge in self._sidebar_badge_widgets:
            if badge.get_parent() is not None:
                badge.set_visible(show_badges)
        for rbox in self._sidebar_row_boxes:
            if rbox.get_parent() is not None:
                rbox.set_halign(Gtk.Align.CENTER if icon_only else Gtk.Align.FILL)
                rbox.set_spacing(0 if icon_only else 10)

        if hasattr(self, "_sidebar_devices_header") and hasattr(self, "_sidebar_add_dev_btn"):
            if icon_only:
                self._sidebar_devices_header.set_margin_start(0)
                self._sidebar_devices_header.set_margin_end(0)
                self._sidebar_devices_header.set_halign(Gtk.Align.CENTER)
            else:
                self._sidebar_devices_header.set_margin_start(16)
                self._sidebar_devices_header.set_margin_end(12)
                self._sidebar_devices_header.set_halign(Gtk.Align.FILL)

        if icon_only:
            sidebar.add_css_class("sidebar-collapsed")
        else:
            sidebar.remove_css_class("sidebar-collapsed")

        self._update_sidebar_toggle_button(icon_only)

    def _toggle_sidebar(self, button, sidebar):
        self._sidebar_collapsed = not self._sidebar_collapsed
        config_manager.set("sidebar_collapsed", self._sidebar_collapsed, immediate=True)
        target_w = self.SIDEBAR_MIN_WIDTH if self._sidebar_collapsed else self._sidebar_expanded_width
        self._animate_sidebar_to_width(sidebar, target_w, collapsed=self._sidebar_collapsed)

    def _apply_sidebar_state(self, sidebar):
        """Instantly apply the collapsed/expanded width & responsive state (used on initial build)."""
        target_w = self.SIDEBAR_MIN_WIDTH if self._sidebar_collapsed else self._sidebar_expanded_width
        self._sidebar_icon_only = self._sidebar_collapsed
        self._apply_sidebar_width(sidebar, target_w, from_drag=False)

    def _update_sidebar_toggle_button(self, collapsed):
        if hasattr(self, "_sidebar_toggle_btn"):
            self._sidebar_toggle_btn.set_icon_name("sidebar-show-symbolic")
            self._sidebar_toggle_btn.set_tooltip_text(
                "Expand Sidebar (Ctrl+B)" if collapsed else "Collapse Sidebar (Ctrl+B)"
            )

    def _animate_sidebar_to_width(self, sidebar: Gtk.Box, target_width: int, collapsed: bool):
        """Animates the sidebar width smoothly between collapsed and custom expanded widths."""
        target_width = max(self.SIDEBAR_MIN_WIDTH, min(self.SIDEBAR_MAX_WIDTH, int(round(target_width))))
        start_width = sidebar.get_width() or self._sidebar_current_width

        if abs(start_width - target_width) <= 1:
            self._sidebar_icon_only = collapsed
            self._apply_sidebar_width(sidebar, target_width, from_drag=False)
            return

        if collapsed:
            # Hide labels immediately so they don't flash while shrinking
            self._sidebar_icon_only = True
            self._apply_sidebar_width(sidebar, start_width, from_drag=False)

        def on_tick(value):
            w = int(round(value))
            self._sidebar_current_width = w
            sidebar.set_size_request(w, -1)

        def on_done(*_args):
            self._sidebar_icon_only = collapsed
            self._apply_sidebar_width(sidebar, target_width, from_drag=False)

        if getattr(self, "_sidebar_animation", None):
            self._sidebar_animation.pause()

        target = Adw.CallbackAnimationTarget.new(on_tick)
        animation = Adw.TimedAnimation.new(sidebar, start_width, target_width, 200, target)
        animation.set_easing(Adw.Easing.EASE_OUT_CUBIC)
        animation.connect("done", on_done)
        self._sidebar_animation = animation
        animation.play()

    def _teardown_device_views(self):
        """Removes all cached device views from the stack and unregisters their hardware listeners."""
        for v_name, v in list(self.device_views.items()):
            if self.stack.get_child_by_name(v_name):
                self.stack.remove(v)
            if hasattr(v, "cleanup"):
                v.cleanup()
        self.device_views.clear()

    def _rebuild_device_views(self, select_device_key: str = None):
        """Rebuilds the sidebar device buttons and views stack for all tracked devices."""
        # 1. Capture the currently active view name BEFORE tearing down views
        target_view = None
        if select_device_key:
            target_view = f"device_{select_device_key}"
        else:
            curr_visible = self.stack.get_visible_child_name()
            if curr_visible:
                target_view = curr_visible

        # Clear previous dynamic buttons & prune detached sidebar text/badge refs
        while True:
            child = self.device_list_box.get_first_child()
            if not child:
                break
            self.device_list_box.remove(child)

        self._sidebar_text_widgets = [w for w in self._sidebar_text_widgets if w.get_parent() is not None]
        self._sidebar_badge_widgets = [w for w in self._sidebar_badge_widgets if w.get_parent() is not None]
        self._sidebar_row_boxes = [b for b in self._sidebar_row_boxes if b.get_parent() is not None]
        self.device_buttons.clear()

        tracked_devices = self.hardware_mgr.get_tracked_devices()
        tracked_view_names = set()

        for dev in tracked_devices:
            key = dev["device_key"]
            view_name = f"device_{key}"
            tracked_view_names.add(view_name)

            # In-place view reuse: update existing view unless capability/profile topology changed
            # (e.g. Bluetooth A2DP output <-> HFP duplex, or Profile Off <-> active)
            existing_view = self.device_views.get(view_name)
            new_type = dev.get("type", "duplex")
            new_prof_off = bool(dev.get("profile_off", False)) or new_type == "inactive"
            if existing_view is not None and (
                getattr(existing_view, "device_type", None) != new_type
                or getattr(existing_view, "is_profile_off", False) != new_prof_off
            ):
                if self.stack.get_child_by_name(view_name):
                    self.stack.remove(existing_view)
                if hasattr(existing_view, "cleanup"):
                    existing_view.cleanup()
                self.device_views.pop(view_name, None)
                existing_view = None

            if existing_view is not None:
                view = existing_view
                if hasattr(view, "update_device_info"):
                    view.update_device_info(dev)
            else:
                view = UnifiedDeviceSettingsView(
                    device_info=dev,
                    hardware_mgr=self.hardware_mgr,
                    peak_monitor=self.peak_monitor,
                    pipewire_mgr=self.pipewire_mgr,
                    on_device_renamed=self._refresh_sidebar_device_names,
                    on_device_removed=self._on_device_removed,
                    on_make_default=self._on_make_device_default,
                )
                self.device_views[view_name] = view
                self.stack.add_named(view, view_name)

            # Create Sidebar Row Button
            disp_name = dev.get("display_name", dev.get("name", "Device"))
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.add_css_class("wave-sidebar-row")
            btn.set_tooltip_text(disp_name)

            row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0 if self._sidebar_icon_only else 10)
            row_box.set_halign(Gtk.Align.CENTER if self._sidebar_icon_only else Gtk.Align.FILL)
            self._sidebar_row_boxes.append(row_box)

            is_connected = dev.get("connected", True)
            icon_name = dev.get("icon", "audio-headset-symbolic")
            icon_img = Gtk.Image.new_from_icon_name(icon_name)
            icon_img.set_pixel_size(24)
            if not is_connected:
                icon_img.set_opacity(0.55)
            row_box.append(icon_img)

            lbl = Gtk.Label(label=disp_name)
            self._style_sidebar_label(lbl)
            self._register_sidebar_text(lbl)
            lbl.set_visible(not self._sidebar_icon_only)
            row_box.append(lbl)

            dtype = dev.get("type", "duplex")
            is_prof_off = bool(dev.get("profile_off", False)) or dtype == "inactive"
            if not is_connected and not is_prof_off:
                badge_text = "Offline"
            elif is_prof_off:
                badge_text = "Profile Off"
            elif dtype == "input":
                badge_text = "Input"
            elif dtype == "output":
                badge_text = "Output"
            else:
                badge_text = "In / Out"

            badge_lbl = Gtk.Label(label=badge_text)
            badge_lbl.add_css_class("device-badge")
            self._register_sidebar_badge(badge_lbl)
            show_badges = (not self._sidebar_icon_only) and (self._sidebar_current_width >= self.SIDEBAR_BADGE_HIDE_WIDTH)
            badge_lbl.set_visible(show_badges)
            
            if (not is_connected) or is_prof_off:
                badge_lbl.add_css_class("offline")
            elif dtype == "duplex":
                badge_lbl.add_css_class("duplex")
            elif dtype == "input":
                badge_lbl.add_css_class("input")
            elif dtype == "output":
                badge_lbl.add_css_class("output")
            row_box.append(badge_lbl)

            btn.set_child(row_box)
            btn.connect("clicked", lambda b, vn=view_name, bt=btn: self._switch_view(vn, bt))

            # Right-click context menu
            click_gesture = Gtk.GestureClick()
            click_gesture.set_button(3) # Secondary / Right-click
            click_gesture.connect("pressed", lambda g, n, x, y, k=key, b=btn: self._show_device_context_menu(b, k))
            btn.add_controller(click_gesture)

            self.device_list_box.append(btn)
            self.device_buttons[view_name] = btn

        # Remove only deleted device views from stack
        for old_view_name in list(self.device_views.keys()):
            if old_view_name not in tracked_view_names:
                old_view = self.device_views.pop(old_view_name)
                if self.stack.get_child_by_name(old_view_name):
                    self.stack.remove(old_view)
                if hasattr(old_view, "cleanup"):
                    old_view.cleanup()

        # Handle View Selection & Persistence
        if target_view and target_view in self.device_buttons:
            self._switch_view(target_view, self.device_buttons[target_view])
        elif target_view in ("mixes", "settings", "effects", "audio_flow"):
            if target_view == "mixes":
                btn = self.mixes_btn
            elif target_view == "effects":
                btn = self.fx_btn
            elif target_view == "audio_flow":
                btn = getattr(self, "audio_flow_btn", self.mixes_btn)
            else:
                btn = self.settings_btn
            self._switch_view(target_view, btn)
        else:
            self._switch_view("mixes", self.mixes_btn)

        if hasattr(self, "mixer_view") and self.mixer_view:
            self.mixer_view.refresh_device_names()

    def _show_device_context_menu(self, widget, device_key: str):
        pop = Gtk.Popover()
        pop.set_parent(widget)
        pop.set_autohide(True)
        pop.set_cascade_popdown(True)
        pop.add_css_class("wave-popover")
        pop.connect("closed", lambda p: p.unparent())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        display_name = self.hardware_mgr.get_device_display_name(device_key)

        # Open Settings Option
        open_btn = Gtk.Button(label=f"Configure {display_name}")
        open_btn.set_icon_name("emblem-system-symbolic")
        open_btn.add_css_class("flat")
        open_btn.connect("clicked", lambda b: (pop.popdown(), self._switch_view(f"device_{device_key}", self.device_buttons.get(f"device_{device_key}"))))
        box.append(open_btn)

        # Remove Device Option
        rem_btn = Gtk.Button(label="Remove from WaveController")
        rem_btn.set_icon_name("user-trash-symbolic")
        rem_btn.add_css_class("flat")
        rem_btn.add_css_class("destructive-action")
        rem_btn.connect("clicked", lambda b: (pop.popdown(), self.hardware_mgr.remove_tracked_device(device_key), self._on_device_removed(device_key)))
        box.append(rem_btn)

        pop.set_child(box)
        pop.popup()

    def _open_add_device_dialog(self):
        dialog = AddDeviceDialog(self.hardware_mgr, on_device_added_callback=self._on_device_added)
        dialog.set_transient_for(self)
        dialog.present()

    def _on_make_device_default(self, device_key: str):
        """Promotes a device to primary default, provisions Mic channel & Personal Mix, and rebuilds views."""
        log.info(f"[WaveController.Window] _on_make_device_default invoked for device '{device_key}'")
        config_manager.set("default_selection_dismissed", False, immediate=True)

        if self.hardware_mgr:
            self.hardware_mgr.set_primary_default_device(device_key)
            dev_name = self.hardware_mgr.get_device_display_name(device_key)
            dev_info = self.hardware_mgr.discovered_devices.get(device_key, {})
            dtype = dev_info.get("type", "duplex")
            has_in = dtype in ("input", "duplex") or bool(dev_info.get("sources") or dev_info.get("primary_source_id"))
            has_out = dtype in ("output", "duplex") or bool(dev_info.get("sinks") or dev_info.get("primary_sink_id"))
            log.info(f"[WaveController.Window] Device '{device_key}' ({dev_name}): type={dtype}, has_in={has_in}, has_out={has_out}")

            if self.pipewire_mgr:
                log.info(f"[WaveController.Window] Dispatching provision_default_device_channels_and_mix for '{dev_name}' (device_key={device_key})")
                self.pipewire_mgr.provision_default_device_channels_and_mix(
                    device_key=device_key,
                    device_name=dev_name,
                    is_input=has_in,
                    is_output=has_out
                )

        # Destroy cached views to recreate them with updated default state
        self._teardown_device_views()

        self._rebuild_device_views()
        if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
            self.settings_view.refresh_device_list()
        if hasattr(self, "mixer_view") and self.mixer_view:
            self.mixer_view.rebuild_matrix()
        self._switch_view("mixes", self.mixes_btn)

    def _on_device_added(self, device_key: str):
        has_default = self.hardware_mgr.has_default_device() if self.hardware_mgr else False
        tracked = config_manager.get("tracked_devices", []) or []
        should_offer_default = not has_default and len(tracked) <= 1
        log.info(f"[WaveController.Window] _on_device_added '{device_key}': has_default={has_default}, tracked={len(tracked)}")

        if should_offer_default:
            dev_name = self.hardware_mgr.get_device_display_name(device_key) if self.hardware_mgr else "Audio Device"
            log.info(f"[WaveController.Window] Presenting Make Default dialog for '{dev_name}' ({device_key})")
            dialog = Adw.MessageDialog(
                transient_for=self,
                heading=f"Make '{dev_name}' Default Device?",
                body=f"Would you like to set '{dev_name}' as your primary default device? This will create a dedicated Microphone channel and Personal Mix for this device."
            )
            dialog.add_response("secondary", "Add as Secondary")
            dialog.add_response("default", "Make Default")
            dialog.set_response_appearance("default", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("default")

            def _on_resp(d, resp):
                log.info(f"[WaveController.Window] Make Default dialog response: '{resp}' for '{device_key}'")
                if resp == "default":
                    GLib.idle_add(lambda: self._on_make_device_default(device_key))
                else:
                    self._rebuild_device_views(select_device_key=device_key)
                    if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
                        self.settings_view.refresh_device_list()
                    if hasattr(self, "mixer_view") and self.mixer_view:
                        self.mixer_view.refresh_device_names()
                    self._switch_view("mixes", self.mixes_btn)

            dialog.connect("response", _on_resp)
            dialog.present()
        else:
            log.info(f"[WaveController.Window] Default device already active. Adding '{device_key}' as secondary device.")
            self._rebuild_device_views(select_device_key=device_key)
            if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
                self.settings_view.refresh_device_list()
            if hasattr(self, "mixer_view") and self.mixer_view:
                self.mixer_view.refresh_device_names()
            self._switch_view("mixes", self.mixes_btn)

    def _on_device_removed(self, device_key: str):
        is_default = self.hardware_mgr.is_default_device(device_key) if self.hardware_mgr and hasattr(self.hardware_mgr, "is_default_device") else False
        log.info(f"[WaveController.Window] _on_device_removed '{device_key}': is_default={is_default}")

        if not is_default:
            # Secondary/tertiary device removed: remove any channels and mixes associated with this secondary device
            log.info(f"[WaveController.Window] Secondary device '{device_key}' removed. Removing tied channels/mixes and keeping remaining configuration.")
            if self.pipewire_mgr:
                self.pipewire_mgr.remove_device_associated_channels_and_mixes(device_key)

            self._teardown_device_views()

            self._rebuild_device_views()
            if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
                self.settings_view.refresh_device_list()
            if hasattr(self, "mixer_view") and self.mixer_view:
                self.mixer_view.rebuild_matrix()
            self._switch_view("mixes", self.mixes_btn)
            return

        # Default device was removed:
        remaining_tracked = self.hardware_mgr.get_remaining_tracked_devices(device_key) if self.hardware_mgr else []
        log.info(f"[WaveController.Window] Default device '{device_key}' removed. Remaining tracked: {len(remaining_tracked)} devices.")

        if not remaining_tracked:
            # Case 1: Zero remaining devices -> remove Personal Mix & Microphone channel
            log.info("[WaveController.Window] Zero devices remaining. Removing default Personal Mix and Mic channel.")
            if self.pipewire_mgr:
                self.pipewire_mgr.remove_default_device_channels_and_mix()
            config_manager.set("default_input_device", "", immediate=False)
            config_manager.set("default_output_device", "", immediate=False)
            config_manager.set("primary_device_key", "", immediate=False)
            config_manager.set("default_selection_dismissed", False, immediate=True)

            self._teardown_device_views()

            self._rebuild_device_views()
            if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
                self.settings_view.refresh_device_list()
            if hasattr(self, "mixer_view") and self.mixer_view:
                self.mixer_view.rebuild_matrix()
            self._switch_view("mixes", self.mixes_btn)
        else:
            # Case 2: Remaining devices exist -> prompt user to pick the new default device
            log.info(f"[WaveController.Window] Presenting SelectDefaultDeviceDialog for remaining devices: {[d.get('name') for d in remaining_tracked]}")
            def _on_new_default_selected(new_dev_key: str):
                log.info(f"[WaveController.Window] New default device selected from modal: '{new_dev_key}'")
                if self.pipewire_mgr:
                    self.pipewire_mgr.remove_default_device_channels_and_mix()
                GLib.idle_add(lambda: self._on_make_device_default(new_dev_key))

            def _on_default_selection_cancelled():
                log.info("[WaveController.Window] Default device selection modal cancelled. Preserving configured channels and mixes.")
                config_manager.set("default_selection_dismissed", True, immediate=True)

                # Recreate device views so "Make Default" button appears on remaining devices
                self._teardown_device_views()

                self._rebuild_device_views()
                if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
                    self.settings_view.refresh_device_list()
                if hasattr(self, "mixer_view") and self.mixer_view:
                    self.mixer_view.rebuild_matrix()
                self._switch_view("mixes", self.mixes_btn)

            dialog = SelectDefaultDeviceDialog(
                self.hardware_mgr,
                remaining_devices=remaining_tracked,
                on_selected_callback=_on_new_default_selected,
                on_cancel_callback=_on_default_selection_cancelled
            )
            dialog.set_transient_for(self)
            dialog.present()

    def _switch_view(self, name: str, active_btn=None):
        if self.stack.get_child_by_name(name):
            self.stack.set_visible_child_name(name)
        
        # Clear selected styling from all buttons
        for btn in self.device_buttons.values():
            btn.remove_css_class("selected")
        self.mixes_btn.remove_css_class("selected")
        self.fx_btn.remove_css_class("selected")
        if hasattr(self, "audio_flow_btn"):
            self.audio_flow_btn.remove_css_class("selected")
        self.settings_btn.remove_css_class("selected")

        # 1. Update button selection styling
        if active_btn:
            active_btn.add_css_class("selected")
        elif name in self.device_buttons:
            self.device_buttons[name].add_css_class("selected")
        elif name == "mixes":
            self.mixes_btn.add_css_class("selected")
        elif name == "effects":
            self.fx_btn.add_css_class("selected")
        elif name == "audio_flow" and hasattr(self, "audio_flow_btn"):
            self.audio_flow_btn.add_css_class("selected")
        elif name == "settings":
            self.settings_btn.add_css_class("selected")

        # 2. View activation & dynamic refresh hooks (avoid double refresh on audio_flow map & needless grid rebuild)
        if name == "mixes":
            if hasattr(self, "mixer_view") and hasattr(self.mixer_view, "refresh_all_faders"):
                self.mixer_view.refresh_all_faders()
        elif name == "settings":
            if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
                self.settings_view.refresh_device_list()
            if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_profiles_list"):
                self.settings_view.refresh_profiles_list()
        elif name == "effects":
            if hasattr(self, "effects_view") and hasattr(self.effects_view, "refresh_ducking_channels"):
                self.effects_view.refresh_ducking_channels()
        elif name.startswith("device_") and name in self.device_views:
            dev_view = self.device_views[name]
            if hasattr(dev_view, "refresh_live_state"):
                dev_view.refresh_live_state()

    # --- Named Profiles & Audio Ducking Header Integration ---
    def _get_profile_button_label(self) -> str:
        active = self.profile_mgr.get_active_profile() if self.profile_mgr else ""
        return active if active else "Profiles"

    def _refresh_profile_header_label(self):
        if hasattr(self, "profile_btn_lbl"):
            self.profile_btn_lbl.set_text(self._get_profile_button_label())
        if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_profiles_list"):
            self.settings_view.refresh_profiles_list()
        return False

    def _update_ducking_pill(self, status: dict):
        if not hasattr(self, "ducking_pill_btn"):
            return False
        enabled = bool((status or {}).get("enabled", False))
        is_ducking = bool((status or {}).get("is_ducking", False))
        red_db = float((status or {}).get("current_reduction_db", 0.0))
        self.ducking_pill_btn.set_visible(enabled)
        if is_ducking:
            self.ducking_pill_lbl.set_text(f"Ducking {red_db:.0f} dB")
            self.ducking_pill_btn.add_css_class("suggested-action")
        else:
            self.ducking_pill_lbl.set_text("Ducking Armed")
            self.ducking_pill_btn.remove_css_class("suggested-action")
        return False

    def _rebuild_profile_popover(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(8)
        box.set_margin_end(8)
        box.set_size_request(240, -1)

        hdr = Gtk.Label(label="Studio Profiles")
        hdr.add_css_class("heading")
        hdr.set_halign(Gtk.Align.START)
        hdr.set_margin_start(6)
        hdr.set_margin_bottom(4)
        box.append(hdr)

        profiles = self.profile_mgr.list_profiles() if self.profile_mgr else []
        active_name = self.profile_mgr.get_active_profile() if self.profile_mgr else ""

        if not profiles:
            empty_lbl = Gtk.Label(label="No saved profiles yet")
            empty_lbl.add_css_class("dim-label")
            empty_lbl.add_css_class("caption")
            empty_lbl.set_halign(Gtk.Align.START)
            empty_lbl.set_margin_start(6)
            empty_lbl.set_margin_bottom(4)
            box.append(empty_lbl)
        else:
            for prof in profiles:
                p_name = prof["name"]
                is_act = prof.get("is_active", False)
                row_btn = Gtk.Button()
                row_btn.add_css_class("flat")
                rbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                icon_name = "object-select-symbolic" if is_act else "folder-bookmarks-symbolic"
                ic = Gtk.Image.new_from_icon_name(icon_name)
                ic.set_pixel_size(16)
                lbl = Gtk.Label(label=p_name)
                lbl.set_halign(Gtk.Align.START)
                lbl.set_hexpand(True)
                lbl.set_ellipsize(Pango.EllipsizeMode.END)
                meta = Gtk.Label(label=f"{prof.get('channel_count', 0)}ch")
                meta.add_css_class("caption")
                meta.add_css_class("dim-label")
                rbox.append(ic)
                rbox.append(lbl)
                rbox.append(meta)
                row_btn.set_child(rbox)
                row_btn.connect("clicked", lambda b, n=p_name: self._on_switch_profile_clicked(n))
                box.append(row_btn)

        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        if active_name:
            upd_btn = Gtk.Button(label=f"Update '{active_name}'")
            upd_btn.set_icon_name("document-save-symbolic")
            upd_btn.add_css_class("flat")
            upd_btn.connect("clicked", lambda b, n=active_name: self._on_update_active_profile(n))
            box.append(upd_btn)

        save_new_btn = Gtk.Button(label="Save Current as New Profile...")
        save_new_btn.set_icon_name("list-add-symbolic")
        save_new_btn.add_css_class("flat")
        save_new_btn.connect("clicked", lambda b: self._prompt_save_new_profile())
        box.append(save_new_btn)

        manage_btn = Gtk.Button(label="Manage Profiles in Settings")
        manage_btn.set_icon_name("emblem-system-symbolic")
        manage_btn.add_css_class("flat")
        manage_btn.connect("clicked", lambda b: (self._profile_popover.popdown(), self._switch_view("settings", self.settings_btn)))
        box.append(manage_btn)

        self._profile_popover.set_child(box)

    def _on_switch_profile_clicked(self, name: str):
        self._profile_popover.popdown()
        if not self.profile_mgr:
            return
        ok, _msg = self.profile_mgr.load_profile(
            name,
            pipewire_mgr=self.pipewire_mgr,
            hardware_mgr=self.hardware_mgr,
            ducking_engine=self.ducking_engine,
        )
        if ok:
            self.refresh_after_profile_change()

    def _on_update_active_profile(self, name: str):
        self._profile_popover.popdown()
        if not self.profile_mgr:
            return
        self.profile_mgr.save_profile(
            name,
            pipewire_mgr=self.pipewire_mgr,
            hardware_mgr=self.hardware_mgr,
            ducking_engine=self.ducking_engine,
        )
        self._refresh_profile_header_label()

    def _prompt_save_new_profile(self):
        self._profile_popover.popdown()
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Save New Studio Profile",
            body="Saves all current channels, mixes, faders, DSP effects, Audio Ducking rules, and Elgato hardware settings."
        )
        entry = Gtk.Entry()
        entry.set_placeholder_text("e.g. Streaming, Podcast, Gaming, Work Calls")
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
                    self._refresh_profile_header_label()

        dialog.connect("response", _on_resp)
        dialog.present()

    def refresh_after_profile_change(self):
        """Rebuilds active views seamlessly after switching a Named Profile."""
        self._refresh_profile_header_label()
        if hasattr(self, "mixer_view") and self.mixer_view:
            self.mixer_view.rebuild_matrix()
            self.mixer_view.refresh_all_faders()
        if hasattr(self, "effects_view") and hasattr(self.effects_view, "refresh_from_config"):
            self.effects_view.refresh_from_config()
        if hasattr(self, "audio_flow_view") and self.audio_flow_view.get_mapped() and hasattr(self.audio_flow_view, "refresh"):
            self.audio_flow_view.refresh()
        if hasattr(self, "settings_view"):
            if hasattr(self.settings_view, "refresh_mix_defaults"):
                self.settings_view.refresh_mix_defaults()
            if hasattr(self.settings_view, "refresh_profiles_list"):
                self.settings_view.refresh_profiles_list()
        if self.compact_window and self.compact_window.get_visible():
            self.compact_window.refresh()
            self.compact_window.sync_all_faders()
        if self.ducking_engine:
            self._update_ducking_pill(self.ducking_engine.get_live_status())
        return False

    def _refresh_sidebar_device_names(self):
        for view in self.device_views.values():
            view.refresh_device_names()
        if hasattr(self, "mixer_view") and self.mixer_view:
            self.mixer_view.refresh_device_names()
        self._rebuild_device_views()

    def _on_devices_changed(self):
        self._rebuild_device_views()
        if hasattr(self, "mixer_view") and self.mixer_view:
            self.mixer_view.refresh_device_names()
            self.mixer_view.refresh_all_faders()
        if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_device_list"):
            self.settings_view.refresh_device_list()
        if self.compact_window and self.compact_window.get_visible():
            self.compact_window.refresh()
            self.compact_window.sync_all_faders()

    def _on_device_disconnected(self, device_key: str):
        """Keep configured virtual mixes alive during a temporary hardware loss."""
        log.warning(f"[WaveController.Window] Physical device temporarily unavailable: '{device_key}'. Preserving virtual mixes.")
        if self.pipewire_mgr:
            self.pipewire_mgr._ensure_virtual_mix_nodes()
            self.pipewire_mgr._refresh_node_cache()
            self.pipewire_mgr._sync_channel_audio_routing()

    def _on_system_defaults_changed(self):
        if hasattr(self, "mixer_view") and self.mixer_view:
            self.mixer_view.rebuild_matrix()
            self.mixer_view.refresh_all_faders()
        if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_mix_defaults"):
            self.settings_view.refresh_mix_defaults()
        if self.compact_window and self.compact_window.get_visible():
            self.compact_window.refresh()
            self.compact_window.sync_all_faders()

    def _on_mix_list_changed(self):
        if hasattr(self, "mixer_view") and self.mixer_view:
            for mh in list(getattr(self.mixer_view, "mix_headers", {}).values()):
                if hasattr(mh, "refresh_device_targets"):
                    mh.refresh_device_targets()
        if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_mix_defaults"):
            self.settings_view.refresh_mix_defaults()
        if hasattr(self, "effects_view") and hasattr(self.effects_view, "refresh_ducking_channels"):
            self.effects_view.refresh_ducking_channels()
        if hasattr(self, "audio_flow_view") and self.audio_flow_view.get_mapped() and hasattr(self.audio_flow_view, "refresh"):
            self.audio_flow_view.refresh()
        if self.compact_window and self.compact_window.get_visible():
            self.compact_window.refresh()

    def _enter_compact_mode(self):
        log.info("[WaveController.Window] Switching to Compact Mode")
        self.save_window_state(immediate=True)
        self.set_visible(False)
        if not self.compact_window:
            self.compact_window = CompactMixerWindow(
                pipewire_mgr=self.pipewire_mgr,
                peak_monitor=self.peak_monitor,
                hardware_mgr=self.hardware_mgr,
                restore_callback=self._restore_from_compact
            )
        else:
            self.compact_window.refresh()
        self.compact_window.set_visible(True)
        self.compact_window.present()

    def _restore_from_compact(self, target_view: str = None):
        log.info("[WaveController.Window] Restoring to Full Mode")
        self._restoring_from_compact = True
        if self.compact_window:
            self.compact_window.set_visible(False)
        self.set_visible(True)
        self.present()
        if target_view and hasattr(self, "_switch_view"):
            self._switch_view(target_view)
        if hasattr(self, "mixer_view") and hasattr(self.mixer_view, "refresh_all_faders"):
            self.mixer_view.refresh_all_faders()

    def _on_global_fx_changed(self):
        """Live-refreshes per-channel FX popovers after global DSP or plugin library changes."""
        if hasattr(self, "mixer_view") and self.mixer_view:
            for card in self.mixer_view.channel_cards.values():
                if hasattr(card, "refresh_fx_effect_visibility"):
                    card.refresh_fx_effect_visibility()

    def _on_device_renamed(self, *a):
        self._refresh_sidebar_device_names()

    def _check_initial_untracked_devices(self) -> bool:
        if not config_manager.get("first_run_completed", False):
            return False
        untracked = self.hardware_mgr.get_available_untracked_devices()
        for dev in untracked:
            if dev.get("is_elgato"):
                self.show_device_detected_dialog(dev)
                break
        return False

    def _on_new_device_detected(self, dev_info: dict):
        if not self.get_visible() or not config_manager.get("first_run_completed", False):
            return
        self.show_device_detected_dialog(dev_info)

    def show_device_detected_dialog(self, dev_info: dict):
        device_name = dev_info.get("name", "Wave XLR")
        device_key = dev_info.get("device_key", "")

        tracked = config_manager.get("tracked_devices", [])
        if device_key in tracked:
            return

        if not hasattr(self, "_prompted_devices"):
            self._prompted_devices = set()
        if device_key in self._prompted_devices:
            return
        self._prompted_devices.add(device_key)

        dialog = Adw.MessageDialog(
            transient_for=self,
            heading=f"{device_name} Detected",
            body=f"{device_name} Detected, would you like to add the device to WaveController?"
        )
        dialog.add_response("dismiss", "Dismiss")
        dialog.add_response("add", "Add")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("add")
        dialog.set_close_response("dismiss")

        def _on_response(d, response_id):
            if response_id == "add":
                log.info(f"[WaveController.Window] Auto-detection dialog confirmed: Adding device '{device_key}'")
                self.hardware_mgr.add_tracked_device(device_key)
                self._on_device_added(device_key)

        dialog.connect("response", _on_response)
        dialog.present()

    def add_toast(self, message: str):
        """Displays a brief Libadwaita toast notification over the main window."""
        if hasattr(self, "toast_overlay") and self.toast_overlay is not None:
            self.toast_overlay.add_toast(Adw.Toast.new(message))

    def _check_for_updates_on_startup(self) -> bool:
        if not self.get_visible():
            return False
        fake_override = bool(os.environ.get("WAVECONTROLLER_FAKE_VERSION", "").strip())
        if not fake_override:
            if not config_manager.get("first_run_completed", False):
                return False
            if not config_manager.get("auto_update_check", True):
                return False
        self._last_auto_update_check_ts = time.monotonic()
        check_for_update_on_startup(self)
        return False

    def _check_first_run_setup(self):
        first_run_done = config_manager.get("first_run_completed", False)
        if not first_run_done:
            wizard = SetupWizardDialog(
                parent_window=self,
                hardware_mgr=self.hardware_mgr,
                pipewire_mgr=self.pipewire_mgr,
                on_complete_callback=self._on_setup_wizard_completed
            )
            wizard.present()
        return False

    def _on_setup_wizard_completed(self):
        self._rebuild_device_views()
        if hasattr(self, "mixer_view"):
            self.mixer_view.rebuild_matrix()
        if hasattr(self, "settings_view") and hasattr(self.settings_view, "refresh_mix_defaults"):
            self.settings_view.refresh_mix_defaults()


