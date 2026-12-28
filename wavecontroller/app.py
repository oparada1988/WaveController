import os
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, Gtk, Gdk, GLib

from .window import WaveMainWindow
from .views.updater_dialog import check_for_update_with_local_version
from .engine.pipewire_manager import PipeWireManager
from .engine.peak_monitor import MultiChannelPeakMonitor
from .engine.usb_hardware import USBHardwareManager
from .engine.ipc_server import IPCServer
from .engine.tray_manager import TrayManager
from .engine.profile_manager import profile_manager
from .engine.ducking_engine import AudioDuckingEngine
from .utils.logger import get_logger

log = get_logger("App")

class WaveControllerApp(Adw.Application):
    """
    WaveController Main Adw.Application.
    """
    def __init__(self, is_daemon: bool = False):
        self._emu_sandbox = os.environ.get("WAVECONTROLLER_EMU_SANDBOX") == "1" and bool(
            os.environ.get("WAVECONTROLLER_EMU_SOCK", "").strip()
        )
        base_flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE
        if self._emu_sandbox:
            base_flags |= Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(
            application_id="com.oparada.WaveController.Emu" if self._emu_sandbox else "com.oparada.WaveController",
            flags=base_flags,
        )
        self.is_daemon = is_daemon
        self._daemon_started = False
        self.hardware_mgr = None
        self.pipewire_mgr = None
        self.peak_monitor = None
        self.ducking_engine = None
        self.profile_manager = profile_manager
        self.ipc_server = None
        self.tray_mgr = None
        self._system_bus = None
        self._sleep_sub_id = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        if not self._emu_sandbox:
            self.hold() # Keep application process & PipeWire routing alive in background
        display = Gdk.Display.get_default()
        if display:
            theme = Gtk.IconTheme.get_for_display(display)
            icons_dir = os.path.join(os.path.dirname(__file__), "..", "assets", "icons")
            if os.path.exists(icons_dir):
                theme.add_search_path(icons_dir)
            wc_user_icons = os.path.expanduser("~/.config/WaveController/icons")
            os.makedirs(wc_user_icons, exist_ok=True)
            theme.add_search_path(wc_user_icons)
            hicolor_256 = os.path.expanduser("~/.local/share/icons/hicolor/256x256/apps")
            if os.path.exists(hicolor_256):
                theme.add_search_path(hicolor_256)

        self.hardware_mgr = USBHardwareManager()
        self.pipewire_mgr = PipeWireManager(hardware_mgr=self.hardware_mgr)
        self.hardware_mgr.set_pipewire_manager(self.pipewire_mgr)
        self.peak_monitor = MultiChannelPeakMonitor(pipewire_mgr=self.pipewire_mgr, hardware_mgr=self.hardware_mgr)
        self.pipewire_mgr.set_peak_monitor(self.peak_monitor)
        self.ducking_engine = AudioDuckingEngine(pipewire_mgr=self.pipewire_mgr, peak_monitor=self.peak_monitor)
        self.pipewire_mgr.ducking_engine = self.ducking_engine
        self.ipc_server = IPCServer(
            self.pipewire_mgr,
            self.peak_monitor,
            self.hardware_mgr,
            app=self,
            profile_mgr=self.profile_manager,
            ducking_engine=self.ducking_engine,
        )
        self.tray_mgr = TrayManager(
            on_activate=self._on_tray_activate,
            on_open_settings=self._on_tray_settings,
            on_quit=self._on_tray_quit,
        )

        if not self._emu_sandbox:
            self.pipewire_mgr.start()
            self.peak_monitor.start()
            self.ducking_engine.start()
            self.ipc_server.start()
            self.tray_mgr.start()
            self._setup_power_monitor()
        else:
            log.info("[WaveController.App] Emulator sandbox mode active — skipping live PipeWire/IPC/Tray hooks.")

    def do_command_line(self, command_line):
        raw_args = list(command_line.get_arguments() or [])[1:]
        req_daemon = False
        fake_ver = None
        idx = 0
        while idx < len(raw_args):
            arg = raw_args[idx]
            if arg in ("--daemon", "--service", "-d"):
                req_daemon = True
            elif arg == "--fake-version" and (idx + 1) < len(raw_args):
                fake_ver = raw_args[idx + 1].strip()
                idx += 1
            elif arg.startswith("--fake-version="):
                fake_ver = arg.split("=", 1)[1].strip()
            idx += 1

        if req_daemon and not self._daemon_started and not self.props.active_window:
            self._daemon_started = True
            return 0

        self.activate()
        if fake_ver:
            win = self.props.active_window
            if win is not None:
                GLib.timeout_add(
                    300,
                    lambda w=win, fv=fake_ver: (
                        check_for_update_with_local_version(w, fv, force=True),
                        False,
                    )[1],
                )
        return 0

    def do_activate(self):
        if self.is_daemon and not self._daemon_started:
            self._daemon_started = True
            return

        win = self.props.active_window
        if not win:
            try:
                win = WaveMainWindow(
                    self,
                    self.pipewire_mgr,
                    self.peak_monitor,
                    self.hardware_mgr,
                    profile_mgr=self.profile_manager,
                    ducking_engine=self.ducking_engine,
                )
            except Exception:
                log.exception("Failed to construct WaveMainWindow")
                raw_win = self.props.active_window
                if raw_win:
                    raw_win.destroy()
                return

        if self._emu_sandbox:
            win.set_title("WaveController (Hardware Simulator Sandbox)")
        win.set_visible(True)
        win.present()

    def _on_tray_activate(self):
        win = self.props.active_window
        if not win:
            self.activate()
        else:
            if win.is_visible():
                win.set_visible(False)
            else:
                win.set_visible(True)
                win.present()

    def _on_tray_settings(self):
        win = self.props.active_window
        if not win:
            self.activate()
            win = self.props.active_window
        if win:
            win.set_visible(True)
            win.present()
            if hasattr(win, "_switch_view") and hasattr(win, "settings_btn"):
                win._switch_view("settings", win.settings_btn)

    def _on_tray_quit(self):
        for win in self.get_windows():
            if hasattr(win, "save_window_state"):
                win.save_window_state()
            win.destroy()
        try:
            self.release()
        except Exception:
            pass
        self.quit()

    def _setup_power_monitor(self):
        """Subscribes to systemd-logind PrepareForSleep signal to handle sleep/resume lifecycle."""
        try:
            self._system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            if self._system_bus:
                self._sleep_sub_id = self._system_bus.signal_subscribe(
                    "org.freedesktop.login1",
                    "org.freedesktop.login1.Manager",
                    "PrepareForSleep",
                    "/org/freedesktop/login1",
                    None,
                    Gio.DBusSignalFlags.NONE,
                    self._on_prepare_for_sleep,
                    None
                )
                log.info("[WaveController.Power] Subscribed to systemd-logind PrepareForSleep signal")
        except Exception as e:
            log.warning(f"[WaveController.Power] Failed to subscribe to system power monitor: {e}")

    def _on_prepare_for_sleep(self, conn, sender, path, iface, signal, params, user_data):
        try:
            is_sleep = params.get_child_value(0).get_boolean()
        except Exception:
            return

        if is_sleep:
            log.info("[WaveController.Power] System preparing for sleep/suspend...")
            if hasattr(self, "hardware_mgr") and self.hardware_mgr:
                self.hardware_mgr.on_system_suspend()
            if hasattr(self, "ducking_engine") and self.ducking_engine:
                self.ducking_engine.on_system_suspend()
            if hasattr(self, "pipewire_mgr") and self.pipewire_mgr:
                self.pipewire_mgr.on_system_suspend()
            if hasattr(self, "peak_monitor") and self.peak_monitor:
                self.peak_monitor.on_system_suspend()
        else:
            log.info("[WaveController.Power] System resumed from sleep/suspend. Triggering immediate restoration...")
            # 1. Hardware restore starts IMMEDIATELY upon wake signal with fast-polling (no 1.2s delay)
            if hasattr(self, "hardware_mgr") and self.hardware_mgr:
                self.hardware_mgr.on_system_resume()

            # 2. PipeWire audio routing & UI refresh runs with a 1.5s settling window for daemon restart
            GLib.timeout_add(1500, self._on_system_resume_delayed)

    def _on_system_resume_delayed(self):
        try:
            log.info("[WaveController.Power] Restoring audio routing and UI following resume...")
            if hasattr(self, "pipewire_mgr") and self.pipewire_mgr:
                self.pipewire_mgr.on_system_resume()
                if hasattr(self.pipewire_mgr, "release_resume_mute_shield"):
                    self.pipewire_mgr.release_resume_mute_shield()
            if hasattr(self, "peak_monitor") and self.peak_monitor:
                self.peak_monitor.on_system_resume()
            if hasattr(self, "ducking_engine") and self.ducking_engine:
                self.ducking_engine.on_system_resume()

            # Refresh UI faders and rebuild sidebar device views if window is active
            win = self.props.active_window
            if win:
                if hasattr(win, "_rebuild_device_views"):
                    win._rebuild_device_views()
                view = getattr(win, "mixer_view", None)
                if view and hasattr(view, "refresh_all_faders"):
                    view.refresh_all_faders()
        except Exception as e:
            log.error(f"[WaveController.Power] Error during system resume restoration: {e}")

        # Schedule a secondary retry to catch late-arriving PipeWire nodes
        GLib.timeout_add(2500, self._on_system_resume_secondary)
        return False  # Run once in GLib main loop

    def _on_system_resume_secondary(self):
        """Secondary resume pass to catch PipeWire nodes that arrive late after wake."""
        try:
            log.info("[WaveController.Power] Secondary resume pass: re-syncing routing...")
            if hasattr(self, "pipewire_mgr") and self.pipewire_mgr:
                self.pipewire_mgr._refresh_node_cache()
                self.pipewire_mgr._sync_channel_audio_routing()
            if hasattr(self, "peak_monitor") and self.peak_monitor:
                self.peak_monitor.on_system_resume()
            if hasattr(self, "ducking_engine") and self.ducking_engine:
                self.ducking_engine.on_system_resume()
        except Exception as e:
            log.error(f"[WaveController.Power] Error during secondary resume: {e}")
        return False  # Run once in GLib main loop

    def do_shutdown(self):
        if self._sleep_sub_id and self._system_bus:
            try:
                self._system_bus.signal_unsubscribe(self._sleep_sub_id)
            except Exception:
                pass
        for win in self.get_windows():
            if hasattr(win, "save_window_state"):
                win.save_window_state()
        self.tray_mgr.stop()
        self.ipc_server.stop()
        if self.ducking_engine:
            self.ducking_engine.stop()
        self.peak_monitor.stop()
        self.pipewire_mgr.stop()
        Adw.Application.do_shutdown(self)
