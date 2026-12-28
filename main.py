#!/usr/bin/env python3
import sys
import os

# Ensure package path is in sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Set process name for system monitors (Resources, top, ps, GNOME System Monitor)
try:
    import ctypes
    libc = ctypes.CDLL(None)
    libc.prctl(15, b"wavecontroller", 0, 0, 0)
except Exception:
    pass

try:
    import setproctitle
    setproctitle.setproctitle("wavecontroller")
except Exception:
    pass

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk

GLib.set_prgname("com.oparada.WaveController")
GLib.set_application_name("WaveController")
Gtk.Window.set_default_icon_name("com.oparada.WaveController")

from wavecontroller.utils.logger import setup_logging, get_logger
from wavecontroller.app import WaveControllerApp

def main():
    setup_logging()
    logger = get_logger("Main")

    # Verify PyGObject Cairo foreign struct bindings (required for GTK4 DrawingArea VU meters & Audio Flow)
    try:
        gi.require_foreign("cairo")
    except ImportError as exc:
        logger.error(
            "Missing PyGObject Cairo bindings (%s). VU meters, sliders, and Audio Flow cannot render. "
            "Install 'python3-gi-cairo' (Ubuntu/Debian), 'python3-gobject' (Fedora), or 'python-gobject' + 'python-cairo' (Arch).",
            exc,
        )
    
    is_daemon = False
    fake_version = None
    clean_argv = [sys.argv[0]]
    raw_args = sys.argv[1:]
    idx = 0
    while idx < len(raw_args):
        arg = raw_args[idx]
        if arg in ("--daemon", "--service", "-d"):
            is_daemon = True
            clean_argv.append(arg)
        elif arg == "--fake-version" and (idx + 1) < len(raw_args):
            fake_version = raw_args[idx + 1].strip()
            clean_argv.extend([arg, fake_version])
            idx += 1
        elif arg.startswith("--fake-version="):
            fake_version = arg.split("=", 1)[1].strip()
            clean_argv.append(arg)
        else:
            clean_argv.append(arg)
        idx += 1

    if fake_version:
        os.environ["WAVECONTROLLER_FAKE_VERSION"] = fake_version
        logger.info("Using --fake-version=%s for live updater verification.", fake_version)

    if is_daemon:
        logger.info("Starting WaveController Background Daemon...")
    else:
        logger.info("Starting WaveController Application...")

    try:
        app = WaveControllerApp(is_daemon=is_daemon)
        return app.run(clean_argv)
    except KeyboardInterrupt:
        logger.info("WaveController process terminated gracefully by user (SIGINT).")
        return 0

if __name__ == "__main__":
    sys.exit(main())
