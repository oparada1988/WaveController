"""
WaveController Enclosed 4-Stage Self-Updater Modal UI.

Matches Ballista's enclosed `Adw.Dialog` updater experience:
  1. `available`:   Update available / WaveController X.Y.Z.W / Read the change log /
                    Don't show this again / Close & Update (or Download Package on .deb/.rpm)
  2. `downloading`: Downloading + smooth thin accent progress bar
  3. `installing`:  Installing + smooth thin accent progress bar
  4. `complete`:    Update complete + Restart WaveController
  5. `error`:       Update failed + concise message + View Log / Retry / Close
"""

from __future__ import annotations

import queue
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk, Pango

from ..engine.config_manager import config_manager
from ..engine.updater import (
    InstallMode,
    ManualCheckKind,
    ManualCheckStatus,
    UpdateResult,
    apply_system_files_via_pkexec,
    changelog_web_url,
    check_remote_system_files_changed,
    default_install_dir,
    default_installed_binary_path,
    describe_system_files,
    detect_install_mode,
    fetch_remote_version,
    is_newer_version,
    releases_web_url,
    resolve_local_version,
    resolve_repo,
    run_update_pipeline,
    spawn_detached_restart_handoff,
    updater_log_path,
)
from ..utils.logger import get_logger

log = get_logger("UpdaterDialog")

_ACTIVE_DIALOG = None
_AUTO_UPDATE_CHECK_IN_FLIGHT = False
_DISMISSED_VERSIONS_SESSION: set[str] = set()


def reset_updater_session_state() -> None:
    """Resets in-flight and per-session dismissed version state (primarily for tests)."""
    global _ACTIVE_DIALOG, _AUTO_UPDATE_CHECK_IN_FLIGHT
    _ACTIVE_DIALOG = None
    _AUTO_UPDATE_CHECK_IN_FLIGHT = False
    _DISMISSED_VERSIONS_SESSION.clear()


def _open_external_url(url: str, parent_win: Optional[Gtk.Window] = None) -> None:
    if hasattr(Gtk, "UriLauncher"):
        try:
            Gtk.UriLauncher.new(url).launch(parent_win, None, None)
            return
        except Exception:
            pass
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log.warning("Failed to open URL %s: %s", url, e)


def _open_local_file(path: Path, parent_win: Optional[Gtk.Window] = None) -> None:
    if hasattr(Gtk, "FileLauncher"):
        try:
            Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(
                parent_win, None, None
            )
            return
        except Exception:
            pass
    try:
        subprocess.Popen(
            ["xdg-open", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log.warning("Failed to open log file %s: %s", path, e)


def _resolve_parent_window(widget: Optional[Gtk.Widget]) -> Optional[Gtk.Window]:
    if isinstance(widget, Gtk.Window):
        return widget
    if widget is not None:
        root = widget.get_root()
        if isinstance(root, Gtk.Window):
            return root
    return None


def _request_clean_restart_quit(parent_win: Optional[Gtk.Window]) -> None:
    """Triggers WaveController's clean shutdown (`do_shutdown`) without close-to-tray interception."""
    app = parent_win.get_application() if parent_win is not None else None
    if app is not None and hasattr(app, "_on_tray_quit"):
        app._on_tray_quit()
        return
    if app is not None:
        try:
            app.release()
        except Exception:
            pass
        app.quit()


def check_for_update_on_startup(parent: Gtk.Widget) -> None:
    """
    Automatic silent startup/restore update check: fetches the remote `version` file off-thread
    and presents the enclosed updater modal only when a strictly newer release exists.
    """
    check_for_update_with_local_version(parent, resolve_local_version())


def check_for_update_with_local_version(
    parent: Gtk.Widget,
    local_ver: str,
    force: bool = False,
) -> None:
    """
    Runs an automatic update check against a specific local version string (also used by
    `--fake-version` testing). Safe to invoke repeatedly (e.g. when restoring from system tray):
    deduplicates in-flight checks, avoids stacking multiple modals, and skips re-opening a
    version already dismissed in the current session.
    """
    global _AUTO_UPDATE_CHECK_IN_FLIGHT
    if _ACTIVE_DIALOG is not None or _AUTO_UPDATE_CHECK_IN_FLIGHT:
        return
    _AUTO_UPDATE_CHECK_IN_FLIGHT = True

    import os

    force_test_check = force or bool(os.environ.get("WAVECONTROLLER_FAKE_VERSION", "").strip())
    repo = resolve_repo()

    def _worker():
        try:
            remote_ver = fetch_remote_version(repo)
        except Exception as e:
            log.debug("Automatic update check skipped (%s): %s", repo, e)
            GLib.idle_add(_clear_in_flight)
            return

        if not is_newer_version(remote_ver, local_ver):
            log.info(
                "WaveController is up to date (local=%s, remote=%s, repo=%s)",
                local_ver,
                remote_ver,
                repo,
            )
            GLib.idle_add(_clear_in_flight)
            return

        log.info(
            "WaveController update available: %s -> %s (repo=%s)",
            local_ver,
            remote_ver,
            repo,
        )
        mode = detect_install_mode()
        changed_sys = ()
        if mode != InstallMode.SYSTEM_PACKAGE:
            changed_sys = check_remote_system_files_changed(repo, remote_version=remote_ver)
        GLib.idle_add(
            _present_from_idle,
            parent,
            repo,
            local_ver,
            remote_ver,
            changed_sys,
            force_test_check,
        )

    threading.Thread(target=_worker, name="wc-startup-update-check", daemon=True).start()


def _clear_in_flight() -> bool:
    global _AUTO_UPDATE_CHECK_IN_FLIGHT
    _AUTO_UPDATE_CHECK_IN_FLIGHT = False
    return False


def _present_from_idle(
    parent: Gtk.Widget,
    repo: str,
    local_ver: str,
    remote_ver: str,
    changed_system_files: tuple[str, ...] = (),
    force_test_check: bool = False,
) -> bool:
    global _AUTO_UPDATE_CHECK_IN_FLIGHT
    _AUTO_UPDATE_CHECK_IN_FLIGHT = False
    if _ACTIVE_DIALOG is not None:
        return False
    if (not force_test_check) and (remote_ver in _DISMISSED_VERSIONS_SESSION):
        return False
    parent_win = _resolve_parent_window(parent)
    if parent_win is not None and not parent_win.get_visible():
        return False
    show_updater_dialog(
        parent,
        repo,
        local_ver,
        remote_ver,
        changed_system_files=changed_system_files,
    )
    return False


def _resolve_visible_parent(parent: Gtk.Widget) -> Gtk.Widget:
    """Falls back to any visible toplevel window if `parent` closed mid-network-request."""
    parent_win = _resolve_parent_window(parent)
    if parent_win is not None and parent_win.get_visible():
        return parent
    try:
        toplevels = Gtk.Window.get_toplevels()
        for idx in range(toplevels.get_n_items()):
            win = toplevels.get_item(idx)
            if isinstance(win, Gtk.Window) and win.get_visible():
                return win
    except Exception:
        pass
    return parent


def check_for_update_interactive(
    parent: Gtk.Widget,
    on_status: Callable[[ManualCheckStatus], None],
) -> None:
    """
    User-triggered update check (Settings -> Software Updates -> Check for Updates).
    Opens the enclosed updater modal if a newer release exists, or reports UpToDate / Error.
    """
    repo = resolve_repo()
    local_ver = resolve_local_version()

    def _worker():
        try:
            remote_ver = fetch_remote_version(repo)
        except Exception as e:
            err_msg = str(e).strip() or "Unable to reach GitHub update server."
            log.warning("Manual update check failed: %s", err_msg)
            GLib.idle_add(_deliver_manual_error, on_status, err_msg)
            return

        if is_newer_version(remote_ver, local_ver):
            log.info(
                "Manual check found WaveController update: %s -> %s (repo=%s)",
                local_ver,
                remote_ver,
                repo,
            )
            mode = detect_install_mode()
            changed_sys = ()
            if mode != InstallMode.SYSTEM_PACKAGE:
                changed_sys = check_remote_system_files_changed(repo, remote_version=remote_ver)
            GLib.idle_add(
                _deliver_manual_available, parent, on_status, repo, local_ver, remote_ver, changed_sys
            )
        else:
            log.info(
                "Manual check: WaveController is up to date (local=%s, remote=%s)",
                local_ver,
                remote_ver,
            )
            GLib.idle_add(_deliver_manual_uptodate, on_status, local_ver)

    threading.Thread(target=_worker, name="wc-manual-update-check", daemon=True).start()


def _deliver_manual_available(
    parent: Gtk.Widget,
    on_status: Callable[[ManualCheckStatus], None],
    repo: str,
    local_ver: str,
    remote_ver: str,
    changed_system_files: tuple[str, ...] = (),
) -> bool:
    on_status(ManualCheckStatus(ManualCheckKind.UPDATE_AVAILABLE, remote_ver))
    target_parent = _resolve_visible_parent(parent)
    show_updater_dialog(
        target_parent,
        repo,
        local_ver,
        remote_ver,
        changed_system_files=changed_system_files,
    )
    return False


def _deliver_manual_uptodate(
    on_status: Callable[[ManualCheckStatus], None], local_ver: str
) -> bool:
    on_status(ManualCheckStatus(ManualCheckKind.UP_TO_DATE, local_ver))
    return False


def _deliver_manual_error(
    on_status: Callable[[ManualCheckStatus], None], message: str
) -> bool:
    on_status(ManualCheckStatus(ManualCheckKind.ERROR, message))
    return False


def _show_system_files_details_dialog(
    parent: Gtk.Widget, repo: str, changed_rel_paths: tuple[str, ...]
) -> None:
    """Shows a clear, transparent breakdown of which root-owned system files changed and why."""
    specs = describe_system_files(changed_rel_paths)
    lines = [
        "This update modifies root-owned system configuration files outside your home folder:",
        "",
    ]
    for spec in specs:
        lines.append(f"• {spec.label}\n  {spec.system_dest}\n  {spec.reason}")
    lines.extend([
        "",
        "Your WaveController app files will install first without requiring a password.",
        "Once complete, you can click 'Update System Files (Admin)' to apply these changes "
        "via your desktop administrator prompt (pkexec), or skip and run './install.sh --upgrade' later.",
    ])

    parent_win = _resolve_parent_window(parent)
    msg = Adw.MessageDialog(
        transient_for=parent_win,
        heading="Root-Owned System Updates",
        body="\n".join(lines),
    )
    msg.add_response("changelog", "Open Change Log")
    msg.add_response("ok", "Got It")
    msg.set_default_response("ok")
    msg.set_close_response("ok")

    def _on_resp(_d, resp):
        if resp == "changelog":
            _open_external_url(changelog_web_url(repo), parent_win)

    msg.connect("response", _on_resp)
    msg.present()


def show_updater_dialog(
    parent: Gtk.Widget,
    repo: str,
    local_version: str,
    remote_version: str,
    install_mode: Optional[InstallMode] = None,
    changed_system_files: tuple[str, ...] = (),
) -> None:
    """Presents the enclosed 4-stage WaveController Updater modal (`Adw.Dialog`)."""
    global _ACTIVE_DIALOG
    if _ACTIVE_DIALOG is not None:
        return

    mode = install_mode or detect_install_mode()
    is_sys_pkg = mode == InstallMode.SYSTEM_PACKAGE
    has_sys_warn = (not is_sys_pkg) and bool(changed_system_files)
    parent_win = _resolve_parent_window(parent)

    dlg_w = 400 if has_sys_warn else (380 if is_sys_pkg else 360)
    dlg_h = 286 if has_sys_warn else (236 if is_sys_pkg else 216)

    use_adw_dialog = hasattr(Adw, "Dialog")
    if use_adw_dialog:
        dialog = Adw.Dialog(
            content_width=dlg_w,
            content_height=dlg_h,
            can_close=True,
        )
        dialog.add_css_class("wave-updater-dialog")
    else:
        dialog = Adw.Window(
            transient_for=parent_win,
            modal=True,
            resizable=False,
            default_width=dlg_w,
            default_height=dlg_h,
        )
        dialog.add_css_class("wave-updater-dialog")

    if not config_manager.get("use_system_theme", False):
        dialog.add_css_class("theme-midnight")

    _ACTIVE_DIALOG = dialog

    def _clear_active(*_args):
        global _ACTIVE_DIALOG
        if _ACTIVE_DIALOG is dialog:
            _ACTIVE_DIALOG = None
        if stack.get_visible_child_name() == "available":
            _DISMISSED_VERSIONS_SESSION.add(remote_version)

    if use_adw_dialog:
        dialog.connect("closed", _clear_active)
    else:
        dialog.connect("destroy", _clear_active)

    def _close_dialog():
        if use_adw_dialog:
            dialog.close()
        else:
            dialog.destroy()

    def _set_closable(can_close: bool):
        if use_adw_dialog:
            dialog.set_can_close(can_close)
        else:
            dialog.set_deletable(can_close)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    root.add_css_class("updater-dialog-root")
    root.set_vexpand(True)
    root.set_hexpand(True)

    stack = Gtk.Stack()
    stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
    stack.set_transition_duration(180)
    stack.set_vhomogeneous(True)
    stack.set_hhomogeneous(True)
    stack.set_vexpand(True)
    stack.set_hexpand(True)

    # =========================================================================
    # Stage 1: Update Available
    # =========================================================================
    avail_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    avail_page.set_valign(Gtk.Align.CENTER)
    avail_page.set_halign(Gtk.Align.FILL)

    avail_title = Gtk.Label(label="Update available")
    avail_title.add_css_class("updater-title")
    avail_title.set_halign(Gtk.Align.CENTER)

    avail_version = Gtk.Label(label=f"WaveController {remote_version}")
    avail_version.add_css_class("updater-version")
    avail_version.set_halign(Gtk.Align.CENTER)
    avail_version.set_margin_top(2)

    changelog_url = changelog_web_url(repo)
    changelog_btn = Gtk.Button(label="Read the change log")
    changelog_btn.add_css_class("flat")
    changelog_btn.add_css_class("updater-changelog-link")
    changelog_btn.set_halign(Gtk.Align.CENTER)
    changelog_btn.set_margin_top(4)
    changelog_btn.set_margin_bottom(6 if is_sys_pkg else 8)
    changelog_btn.set_cursor_from_name("pointer")
    changelog_btn.set_tooltip_text(changelog_url)
    changelog_btn.connect(
        "clicked", lambda _b: _open_external_url(changelog_url, _resolve_parent_window(parent))
    )

    avail_page.append(avail_title)
    avail_page.append(avail_version)
    avail_page.append(changelog_btn)

    if is_sys_pkg:
        pkg_hint = Gtk.Label(label="Installed via system package (.deb / .rpm)")
        pkg_hint.add_css_class("updater-hint")
        pkg_hint.set_halign(Gtk.Align.CENTER)
        pkg_hint.set_margin_bottom(6)
        avail_page.append(pkg_hint)
    elif has_sys_warn:
        warn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        warn_box.add_css_class("updater-sys-warning")
        warn_box.set_halign(Gtk.Align.FILL)
        warn_box.set_margin_start(14)
        warn_box.set_margin_end(14)
        warn_box.set_margin_bottom(8)

        warn_lbl = Gtk.Label(label="This update includes root-owned system updates.")
        warn_lbl.add_css_class("updater-sys-warning-text")
        warn_lbl.set_halign(Gtk.Align.CENTER)
        warn_lbl.set_justify(Gtk.Justification.CENTER)
        warn_lbl.set_wrap(True)

        details_btn = Gtk.Button(label="Read here for more details")
        details_btn.add_css_class("flat")
        details_btn.add_css_class("updater-changelog-link")
        details_btn.set_halign(Gtk.Align.CENTER)
        details_btn.set_cursor_from_name("pointer")
        details_btn.connect(
            "clicked",
            lambda _b: _show_system_files_details_dialog(parent, repo, changed_system_files),
        )
        warn_box.append(warn_lbl)
        warn_box.append(details_btn)
        avail_page.append(warn_box)

    dont_show_cb = Gtk.CheckButton(label="Don't show this again")
    dont_show_cb.add_css_class("updater-checkbox")
    dont_show_cb.set_halign(Gtk.Align.CENTER)
    dont_show_cb.set_margin_bottom(14)

    btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
    btn_row.set_halign(Gtk.Align.CENTER)
    btn_row.set_homogeneous(not is_sys_pkg)

    close_btn = Gtk.Button(label="Close")
    close_btn.add_css_class("updater-btn-secondary")

    primary_label = "Download Package" if is_sys_pkg else "Update"
    update_btn = Gtk.Button(label=primary_label)
    update_btn.add_css_class("updater-btn-primary")

    btn_row.append(close_btn)
    btn_row.append(update_btn)

    avail_page.append(dont_show_cb)
    avail_page.append(btn_row)
    stack.add_named(avail_page, "available")

    # =========================================================================
    # Stage 2: Downloading
    # =========================================================================
    dl_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
    dl_page.set_valign(Gtk.Align.CENTER)
    dl_page.set_halign(Gtk.Align.FILL)

    dl_title = Gtk.Label(label="Downloading")
    dl_title.add_css_class("updater-stage-title")
    dl_title.set_halign(Gtk.Align.CENTER)

    dl_bar = Gtk.ProgressBar()
    dl_bar.add_css_class("updater-progress")
    dl_bar.set_hexpand(True)
    dl_bar.set_fraction(0.0)

    dl_page.append(dl_title)
    dl_page.append(dl_bar)
    stack.add_named(dl_page, "downloading")

    # =========================================================================
    # Stage 3: Installing
    # =========================================================================
    inst_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
    inst_page.set_valign(Gtk.Align.CENTER)
    inst_page.set_halign(Gtk.Align.FILL)

    inst_title = Gtk.Label(label="Installing")
    inst_title.add_css_class("updater-stage-title")
    inst_title.set_halign(Gtk.Align.CENTER)

    inst_bar = Gtk.ProgressBar()
    inst_bar.add_css_class("updater-progress")
    inst_bar.set_hexpand(True)
    inst_bar.set_fraction(0.0)

    inst_page.append(inst_title)
    inst_page.append(inst_bar)
    stack.add_named(inst_page, "installing")

    # =========================================================================
    # Stage 4: Update Complete
    # =========================================================================
    done_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    done_page.set_valign(Gtk.Align.CENTER)
    done_page.set_halign(Gtk.Align.FILL)

    done_title = Gtk.Label(label="Update complete")
    done_title.add_css_class("updater-stage-title")
    done_title.set_halign(Gtk.Align.CENTER)

    sys_apply_btn = Gtk.Button(label="Update System Files (Admin)")
    sys_apply_btn.add_css_class("updater-btn-secondary")
    sys_apply_btn.set_halign(Gtk.Align.CENTER)
    sys_apply_btn.set_visible(False)

    restart_btn = Gtk.Button(label="Restart WaveController")
    restart_btn.add_css_class("updater-btn-primary")
    restart_btn.add_css_class("updater-restart-btn")
    restart_btn.set_halign(Gtk.Align.CENTER)

    sys_note_lbl = Gtk.Label(
        label="System udev & systemd files also changed — apply now or run ./install.sh --upgrade later."
    )
    sys_note_lbl.add_css_class("updater-hint")
    sys_note_lbl.set_halign(Gtk.Align.CENTER)
    sys_note_lbl.set_justify(Gtk.Justification.CENTER)
    sys_note_lbl.set_wrap(True)
    sys_note_lbl.set_margin_start(14)
    sys_note_lbl.set_margin_end(14)
    sys_note_lbl.set_visible(False)

    done_page.append(done_title)
    done_page.append(sys_apply_btn)
    done_page.append(restart_btn)
    done_page.append(sys_note_lbl)
    stack.add_named(done_page, "complete")

    # =========================================================================
    # Safety Net Stage 5: Error Recovery
    # =========================================================================
    err_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    err_page.set_valign(Gtk.Align.CENTER)
    err_page.set_halign(Gtk.Align.FILL)

    err_title = Gtk.Label(label="Update failed")
    err_title.add_css_class("updater-title")
    err_title.set_halign(Gtk.Align.CENTER)

    err_msg = Gtk.Label(label="Could not complete update.")
    err_msg.add_css_class("updater-error-msg")
    err_msg.set_halign(Gtk.Align.CENTER)
    err_msg.set_justify(Gtk.Justification.CENTER)
    err_msg.set_wrap(True)
    err_msg.set_lines(2)
    err_msg.set_ellipsize(Pango.EllipsizeMode.END)

    err_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    err_btn_row.set_halign(Gtk.Align.CENTER)
    err_btn_row.set_margin_top(6)

    err_log_btn = Gtk.Button(label="View Log")
    err_log_btn.add_css_class("updater-btn-secondary")
    err_log_btn.add_css_class("updater-btn-compact")

    err_retry_btn = Gtk.Button(label="Retry")
    err_retry_btn.add_css_class("updater-btn-primary")
    err_retry_btn.add_css_class("updater-btn-compact")

    err_close_btn = Gtk.Button(label="Close")
    err_close_btn.add_css_class("updater-btn-secondary")
    err_close_btn.add_css_class("updater-btn-compact")

    err_btn_row.append(err_log_btn)
    err_btn_row.append(err_retry_btn)
    err_btn_row.append(err_close_btn)

    err_page.append(err_title)
    err_page.append(err_msg)
    err_page.append(err_btn_row)
    stack.add_named(err_page, "error")

    stack.set_visible_child_name("available")
    root.append(stack)
    if use_adw_dialog:
        dialog.set_child(root)
    else:
        dialog.set_content(root)

    # Mutable state for the active update run
    state = {
        "result": None,  # Optional[UpdateResult]
        "last_log_path": updater_log_path(),
    }

    def _persist_dont_show() -> None:
        if dont_show_cb.get_active():
            config_manager.set("auto_update_check", False, immediate=True)
            win = _resolve_parent_window(parent)
            if (
                win is not None
                and hasattr(win, "settings_view")
                and hasattr(win.settings_view, "sync_auto_update_switch")
            ):
                win.settings_view.sync_auto_update_switch(False)

    def _start_update() -> None:
        _set_closable(False)
        dl_bar.set_fraction(0.02)
        inst_bar.set_fraction(0.0)
        sys_note_lbl.set_visible(False)
        stack.set_visible_child_name("downloading")

        ev_queue: queue.SimpleQueue = queue.SimpleQueue()
        anim = {
            "stage": 1,  # 1=downloading, 2=installing, 0=done
            "target_dl": 0.04,
            "cur_dl": 0.02,
            "target_inst": 0.0,
            "cur_inst": 0.0,
        }

        def _bg_worker():
            run_update_pipeline(
                repo=repo,
                local_version=local_version,
                remote_version=remote_version,
                on_event=lambda kind, payload: ev_queue.put((kind, payload)),
            )

        threading.Thread(target=_bg_worker, name="wc-updater-pipeline", daemon=True).start()

        def _on_tick() -> bool:
            # Drain all pending worker events first
            while True:
                try:
                    kind, payload = ev_queue.get_nowait()
                except queue.Empty:
                    break

                if kind == "stage_downloading":
                    anim["stage"] = 1
                    stack.set_visible_child_name("downloading")
                elif kind == "download_progress":
                    clamped = max(0.02, min(1.0, float(payload)))
                    if clamped > anim["target_dl"]:
                        anim["target_dl"] = clamped
                elif kind == "stage_installing":
                    dl_bar.set_fraction(1.0)
                    anim["stage"] = 2
                    anim["target_inst"] = 0.06
                    stack.set_visible_child_name("installing")
                elif kind == "install_progress":
                    clamped = max(0.0, min(1.0, float(payload)))
                    if clamped > anim["target_inst"]:
                        anim["target_inst"] = clamped
                elif kind == "complete":
                    res: UpdateResult = payload
                    anim["target_inst"] = 1.0
                    inst_bar.set_fraction(1.0)
                    anim["stage"] = 0
                    state["result"] = res
                    has_changed_sys = bool(res.system_files_changed and res.changed_system_files)
                    sys_apply_btn.set_visible(has_changed_sys)
                    sys_apply_btn.set_sensitive(has_changed_sys)
                    sys_note_lbl.set_visible(bool(res.system_files_changed))
                    _set_closable(True)
                    GLib.timeout_add(220, lambda: (stack.set_visible_child_name("complete"), False)[1])
                    return False
                elif kind == "failed":
                    err_text, log_p = payload
                    anim["stage"] = 0
                    state["last_log_path"] = log_p
                    err_msg.set_text(err_text)
                    _set_closable(True)
                    stack.set_visible_child_name("error")
                    return False

            # Smooth 30 FPS easing + gentle asymptotic crawl during optional Rust linking
            if anim["stage"] == 1:
                nxt = anim["cur_dl"] + (anim["target_dl"] - anim["cur_dl"]) * 0.22
                if abs(nxt - anim["cur_dl"]) >= 1e-4:
                    anim["cur_dl"] = nxt
                    dl_bar.set_fraction(max(0.0, min(1.0, nxt)))
                return True
            if anim["stage"] == 2:
                target = anim["target_inst"]
                if 0.16 <= target < 0.80:
                    target += (0.80 - target) * 0.0025
                    anim["target_inst"] = target
                nxt = anim["cur_inst"] + (target - anim["cur_inst"]) * 0.18
                if abs(nxt - anim["cur_inst"]) >= 1e-4:
                    anim["cur_inst"] = nxt
                    inst_bar.set_fraction(max(0.0, min(1.0, nxt)))
                return True
            return False

        GLib.timeout_add(33, _on_tick)

    # Wire Stage 1 buttons
    def _on_close_clicked(_btn):
        _persist_dont_show()
        _close_dialog()

    def _on_update_clicked(_btn):
        if is_sys_pkg:
            _open_external_url(releases_web_url(repo), _resolve_parent_window(parent))
            _close_dialog()
        else:
            _start_update()

    close_btn.connect("clicked", _on_close_clicked)
    update_btn.connect("clicked", _on_update_clicked)

    # Wire Stage 4 optional pkexec System Files button (only shown when root-owned files changed)
    def _on_apply_sys_clicked(_btn):
        res: Optional[UpdateResult] = state.get("result")
        changed_paths = res.changed_system_files if res is not None else ()
        if not changed_paths:
            sys_apply_btn.set_visible(False)
            return
        sys_apply_btn.set_sensitive(False)
        restart_btn.set_sensitive(False)
        sys_note_lbl.set_text("Waiting for administrator approval…")
        sys_note_lbl.set_visible(True)

        def _pk_worker():
            ok, msg = apply_system_files_via_pkexec(default_install_dir(), changed_paths)

            def _finish():
                restart_btn.set_sensitive(True)
                sys_note_lbl.set_text(msg)
                sys_note_lbl.set_visible(True)
                if ok:
                    sys_apply_btn.set_visible(False)
                else:
                    sys_apply_btn.set_sensitive(True)
                return False

            GLib.idle_add(_finish)

        threading.Thread(target=_pk_worker, name="wc-updater-pkexec", daemon=True).start()

    sys_apply_btn.connect("clicked", _on_apply_sys_clicked)

    # Wire Stage 4 Restart button
    def _on_restart_clicked(_btn):
        restart_btn.set_sensitive(False)
        res: Optional[UpdateResult] = state.get("result")
        target_bin = res.installed_bin if res is not None else default_installed_binary_path()
        wp_changed = bool(res.wireplumber_changed) if res is not None else False
        log.info("User requested WaveController restart -> %s", target_bin)
        spawn_detached_restart_handoff(target_bin, wireplumber_changed=wp_changed)
        _request_clean_restart_quit(_resolve_parent_window(parent))

    restart_btn.connect("clicked", _on_restart_clicked)

    # Wire Error Stage buttons
    err_log_btn.connect(
        "clicked",
        lambda _b: _open_local_file(state["last_log_path"], _resolve_parent_window(parent)),
    )
    err_retry_btn.connect("clicked", lambda _b: _start_update())
    err_close_btn.connect("clicked", lambda _b: _close_dialog())

    if use_adw_dialog:
        dialog.present(parent)
    else:
        dialog.present()
