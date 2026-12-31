import os
import re
import time
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from typing import Optional
from gi.repository import Gtk, Gdk, Gio, GObject, Adw, GLib, Pango

from .stereo_slider import StereoSlider
from ..engine.config_manager import config_manager
from ..engine.graph.process_classifier import resolve_steam_app_id
from ..engine.usb_hardware import compact_bus_label
from ..utils.game_artwork import (
    set_gtk_image_safe,
    find_local_steam_banner_source,
    compose_and_analyze_banner,
    fetch_steamgriddb_banner_async,
    has_steamgriddb_banner,
    get_steamgriddb_raw_path,
    purge_channel_artwork,
)
from ..utils.logger import get_logger
from ..utils.css_helpers import default_channel_color, normalize_hex_color

log = get_logger("ChannelCard")

class ChannelCard(Gtk.Box):
    """
    Channel identifier card displayed on the left column of the matrix.
    Contains the drag grip handle, hardware-accurate channel icon, title, settings popover,
    48V phantom power quick toggle badge, mute button, dual-track stereo volume slider
    with real-time VU meters, and link toggle.
    """
    def __init__(self, channel_info: dict, pipewire_mgr, hardware_mgr=None, on_link_toggle_callback=None, on_sync_meter_callback=None, on_channel_renamed_callback=None, on_channel_removed_callback=None, on_reorder_callback=None, on_hover_row_callback=None, on_fx_requested=None, on_channel_color_changed_callback=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.channel_info = channel_info
        self.pipewire_mgr = pipewire_mgr
        self.hardware_mgr = hardware_mgr
        self.on_link_toggle_callback = on_link_toggle_callback
        self.on_sync_meter_callback = on_sync_meter_callback
        self.on_channel_removed_callback = on_channel_removed_callback
        self.on_channel_renamed_callback = on_channel_renamed_callback
        self.on_reorder_callback = on_reorder_callback
        self.on_hover_row_callback = on_hover_row_callback
        self.on_fx_requested = on_fx_requested
        self.on_channel_color_changed_callback = on_channel_color_changed_callback

        self._rebuild_sgdb_actions = None
        self._rebuild_app_list = None
        self._banner_sw = None
        self._hide_title_sw = None
        
        self.set_valign(Gtk.Align.CENTER)
        self.set_hexpand(False)
        self.set_size_request(510, -1)

        # Header card containing standard strip controls
        self.header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        self.header_box.add_css_class("channel-row-card")
        self.header_box.set_valign(Gtk.Align.CENTER)
        self.header_box.set_hexpand(False)
        self.header_box.set_size_request(510, -1)

        # 1. Left Info Zone (Drag Handle, Icon, Title, Badges)
        self.left_info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.left_info_box.add_css_class("channel-left-info")
        self.left_info_box.set_hexpand(True)
        self.left_info_box.set_halign(Gtk.Align.START)
        self.left_info_box.set_valign(Gtk.Align.CENTER)
        self.header_box.append(self.left_info_box)

        # 2. Right Controls Zone (Strict 195px Fixed Width Container)
        self.right_controls_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.right_controls_box.add_css_class("channel-controls-box")
        self.right_controls_box.set_hexpand(False)
        self.right_controls_box.set_halign(Gtk.Align.END)
        self.right_controls_box.set_valign(Gtk.Align.CENTER)
        self.right_controls_box.set_size_request(195, -1)
        self.header_box.append(self.right_controls_box)

        # Resolve exact per-channel hardware capabilities via canonical profile lookup
        ch_id = str(channel_info.get("id", ""))
        ch_name = str(channel_info.get("name", "")).lower()
        ch_type = str(channel_info.get("type", "sink")).lower()
        is_source = ch_type in ("source", "hardware")
        assigned_apps = self.pipewire_mgr.get_assigned_apps(ch_id) if self.pipewire_mgr else []
        self.is_mic_channel = is_source or (ch_type != "virtual" and any(k in ch_id.lower() for k in ("mic", "fefine", "fifine", "capture", "input"))) or (ch_type not in ("sink", "app", "group", "virtual") and any(k in ch_name for k in ("mic", "fefine", "fifine", "capture", "input", "microphone")))

        card_title, bus_subtitle = self._resolve_title_and_bus_subtitle()

        self.device_caps = self._resolve_channel_device_capabilities(
            ch_id, ch_name, is_source, assigned_apps
        )
        self.is_wave_channel = bool(is_source and self.device_caps.get("is_elgato", False))

        # 48V Phantom Power & RGB Ring LEDs are strictly gated on real hardware capabilities
        # and active XLR/mic input buses (never Line In / Aux In or generic USB mics)
        _non_xlr_bus = any(
            tok in s
            for s in (
                bus_subtitle.lower(),
                ch_name,
                ch_id.lower(),
                *(str(a).lower() for a in assigned_apps),
            )
            for tok in ("line_in", "line in", "line input", "aux_in", "aux in", "aux input")
        )

        if self.is_wave_channel and self.hardware_mgr and hasattr(self.hardware_mgr, "resolve_elgato_input_index"):
            self.elgato_input_idx = self.hardware_mgr.resolve_elgato_input_index(
                hint=ch_name, subtitle=bus_subtitle, assigned_apps=assigned_apps
            )
        elif self.is_wave_channel:
            self.elgato_input_idx = None if _non_xlr_bus else 0
        else:
            self.elgato_input_idx = None

        self.supports_phantom_power = bool(
            self.is_wave_channel
            and not _non_xlr_bus
            and self.elgato_input_idx is not None
            and self.device_caps.get("has_phantom", False)
        )
        self.supports_rgb_led = bool(
            self.is_wave_channel
            and not _non_xlr_bus
            and self.elgato_input_idx is not None
            and self.device_caps.get("has_rgb_led", False)
        )

        # 1. Dedicated Vertical 6-Dots Drag Grip Handle (list-drag-handle-symbolic)
        self.drag_grip = Gtk.Image.new_from_icon_name("list-drag-handle-symbolic")
        self.drag_grip.set_pixel_size(16)
        self.drag_grip.add_css_class("channel-drag-handle")
        self.drag_grip.set_cursor_from_name("grab")
        self.drag_grip.set_tooltip_text("Click and hold to reorder channel vertically")
        self.left_info_box.append(self.drag_grip)

        # Determine if this is a group channel (bundles multiple apps and/or exposes a system device)
        self.is_group_channel = (
            not self.is_mic_channel and (
                channel_info.get("type") == "group" or
                channel_info.get("icon") == "folder-symbolic" or
                "group" in ch_id.lower() or
                "group" in ch_name
            )
        )
        self._banner_css_provider = None

        # 2. Channel icon (Auto-resolve from dedicated hardware or assigned apps)
        icon_name = self._resolve_icon()
        self.icon_img = Gtk.Image()
        set_gtk_image_safe(
            self.icon_img,
            icon_name,
            20,
            fallback_icon="input-gaming-symbolic" if self._is_game_channel() else "audio-card-symbolic"
        )
        self.left_info_box.append(self.icon_img)

        # 3. Channel Title + Subtitle / Offline Badge Box
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title_box.set_hexpand(not self.is_mic_channel)
        title_box.set_valign(Gtk.Align.CENTER)

        display_name = card_title

        self.title_lbl = Gtk.Label(label=display_name)
        self.title_lbl.add_css_class("channel-title")
        self.title_lbl.set_halign(Gtk.Align.START)
        self.title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.title_lbl.set_max_width_chars(24)
        self._apply_dynamic_title_font(display_name)
        full_tooltip = self._resolve_full_tooltip_text(display_name, bus_subtitle)
        self.title_lbl.set_tooltip_text(full_tooltip)
        title_box.append(self.title_lbl)

        self.is_offline = self._is_channel_offline()

        if self.is_mic_channel:
            # Physical Microphone: line 2 houses optional bus label (e.g. "Input 1") + [Online]/[Offline] badge
            self.status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.status_row.set_halign(Gtk.Align.START)
            self.status_row.set_valign(Gtk.Align.CENTER)

            self.bus_sub_lbl = Gtk.Label(label=bus_subtitle)
            self.bus_sub_lbl.add_css_class("mix-header-subtitle")
            self.bus_sub_lbl.set_halign(Gtk.Align.START)
            self.bus_sub_lbl.set_valign(Gtk.Align.CENTER)
            self.bus_sub_lbl.set_visible(bool(bus_subtitle))
            if bus_subtitle:
                self.bus_sub_lbl.set_tooltip_text(full_tooltip)
            self.status_row.append(self.bus_sub_lbl)

            self.badge_lbl = Gtk.Label(label="Offline" if self.is_offline else "Online")
            self.badge_lbl.add_css_class("device-badge")
            self.badge_lbl.add_css_class("offline" if self.is_offline else "online")
            self.badge_lbl.set_halign(Gtk.Align.START)
            self.badge_lbl.set_valign(Gtk.Align.CENTER)
            self.status_row.append(self.badge_lbl)
            title_box.append(self.status_row)

            if self.is_offline:
                self.icon_img.set_opacity(0.55)
            else:
                self.icon_img.set_opacity(1.0)

            # Middle Quick Action Buttons Box (48V Phantom Power and FX)
            self.mic_actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.mic_actions_box.set_valign(Gtk.Align.CENTER)
            self.mic_actions_box.set_halign(Gtk.Align.CENTER)
            self.mic_actions_box.set_hexpand(True)

            # 48V Phantom Power Quick Toggle inside middle action box
            if self.supports_phantom_power and self.hardware_mgr and hasattr(self.hardware_mgr, "phantom_power_48v"):
                self.phantom_btn = Gtk.Button(label="48V")
                self.phantom_btn.add_css_class("flat")
                self.phantom_btn.add_css_class("wave-48v-badge")
                self.phantom_btn.set_valign(Gtk.Align.CENTER)
                self.phantom_btn.connect("clicked", self._on_phantom_clicked)
                init_48v = (
                    self.hardware_mgr.get_phantom_power(self.elgato_input_idx or 0)
                    if hasattr(self.hardware_mgr, "get_phantom_power")
                    else self.hardware_mgr.phantom_power_48v
                )
                self.update_phantom_state(init_48v)
                self.mic_actions_box.append(self.phantom_btn)
            else:
                self.phantom_btn = None

            # Audio Effects (FX) Badge inside middle action box
            self.fx_btn = Gtk.Button(label="FX")
            self.fx_btn.add_css_class("flat")
            self.fx_btn.add_css_class("wave-fx-badge")
            self.fx_btn.set_valign(Gtk.Align.CENTER)
            fx_label_name = f"{display_name} ({bus_subtitle})" if bus_subtitle else display_name
            self.fx_btn.set_tooltip_text(f"Audio Effects for '{fx_label_name}'")
            self.fx_btn.connect("clicked", self._on_fx_clicked)
            self.mic_actions_box.append(self.fx_btn)

            self.sub_lbl = None
            self.default_output_badge = None
        else:
            self.status_row = None
            self.bus_sub_lbl = None
            self.mic_actions_box = None
            self.phantom_btn = None
            self.fx_btn = None

            sub_text = self._compute_subtitle_text()
            self.sub_lbl = Gtk.Label(label=sub_text)
            self.sub_lbl.add_css_class("mix-header-subtitle")
            self.sub_lbl.set_halign(Gtk.Align.START)
            self.sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            self.sub_lbl.set_visible(True)
            if "·" in sub_text or "(+" in sub_text:
                self.sub_lbl.set_tooltip_text(sub_text)
            title_box.append(self.sub_lbl)
            self.badge_lbl = None

            self.default_output_badge = Gtk.Label(label="Default Output")
            self.default_output_badge.add_css_class("device-badge")
            self.default_output_badge.add_css_class("online")
            self.default_output_badge.set_halign(Gtk.Align.START)
            self.default_output_badge.set_valign(Gtk.Align.CENTER)
            title_box.append(self.default_output_badge)
            self.refresh_default_output_badge()

        self.left_info_box.append(title_box)
        if self.is_mic_channel and self.mic_actions_box:
            self.left_info_box.append(self.mic_actions_box)

        # 4. Group Channel App Expand / Collapse Toggle Chevron (Kept in left info box so it never bumps right controls)
        if self.is_group_channel:
            self.expand_btn = Gtk.Button.new_from_icon_name("pan-down-symbolic")
            self.expand_btn.add_css_class("flat")
            self.expand_btn.add_css_class("wave-icon-btn")
            self.expand_btn.set_valign(Gtk.Align.CENTER)
            self.expand_btn.set_tooltip_text("Expand member applications")
            self.expand_btn.connect("clicked", self._on_toggle_drawer)
            self.left_info_box.append(self.expand_btn)
        else:
            self.expand_btn = None

        # 5. Right Controls: Channel settings gear popover button
        self.settings_btn = Gtk.MenuButton()
        self.settings_btn.set_icon_name("emblem-system-symbolic")
        self.settings_btn.add_css_class("flat")
        self.settings_btn.add_css_class("wave-icon-btn")
        self.settings_btn.set_tooltip_text(f"Configure '{display_name}'")
        self._setup_channel_popover()
        self.right_controls_box.append(self.settings_btn)

        # Apply crisp 3px left accent strip only (neutral card background & border)
        self._apply_ch_accent_color(default_channel_color(self.channel_info))

        # 6. Mute button
        self.mute_btn = Gtk.Button.new_from_icon_name("audio-volume-high-symbolic")
        self.mute_btn.add_css_class("flat")
        self.mute_btn.add_css_class("wave-icon-btn")
        self.mute_btn.set_tooltip_text("Mute master channel")
        self.mute_btn.set_valign(Gtk.Align.CENTER)
        self.mute_btn.connect("clicked", self._on_mute_clicked)
        self.right_controls_box.append(self.mute_btn)

        # 7. Stereo Split Volume Slider & VU Meter (Master Channel Gain)
        self._last_ui_gain_sent_ts = 0.0
        vol = self.pipewire_mgr.get_channel_master_volume(self.channel_info["id"])
        if self.is_wave_channel and self.elgato_input_idx is not None and self.hardware_mgr:
            max_gain = self._get_max_gain_db()
            curr_gain = (
                self.hardware_mgr.get_gain_db(self.elgato_input_idx)
                if hasattr(self.hardware_mgr, "get_gain_db")
                else self.hardware_mgr.hardware_gain_db
            )
            vol = max(0, min(100, int(round((curr_gain / max_gain) * 100))))
        muted = self.pipewire_mgr.get_channel_master_mute(self.channel_info["id"])
        is_synced = self.pipewire_mgr.get_channel_sync_meter(self.channel_info["id"])
        if muted:
            self.mute_btn.set_icon_name("audio-volume-muted-symbolic")
            self.mute_btn.add_css_class("muted")
            self.add_css_class("muted")
            self.header_box.add_css_class("muted")
        self.slider = StereoSlider(
            volume=vol,
            is_muted=muted,
            sync_peaks=is_synced,
            on_volume_changed=self._on_slider_volume_changed
        )
        self.slider.set_hexpand(False)
        self.slider.set_size_request(85, 20)
        self.right_controls_box.append(self.slider)

        # 8. Link/Unlink multi-mix toggle button
        self.link_btn = Gtk.Button.new_from_icon_name("insert-link-symbolic")
        self.link_btn.add_css_class("flat")
        self.link_btn.add_css_class("wave-icon-btn")
        self.link_btn.add_css_class("wave-link-btn")
        self.link_btn.set_tooltip_text("Link volume across mixes")
        self.link_btn.connect("clicked", self._on_link_clicked)
        self.right_controls_box.append(self.link_btn)

        # 9. Expandable Drawer for Group Channel Applications (Layered directly behind card)
        if self.is_group_channel:
            self.overlay = Gtk.Overlay()
            self.overlay.set_size_request(510, -1)

            self.base_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            self.top_spacer = Gtk.Box()
            self.top_spacer.set_size_request(510, 56)
            self.base_container.append(self.top_spacer)

            self.drawer_revealer = Gtk.Revealer()
            self.drawer_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
            self.drawer_revealer.set_transition_duration(200)
            self.drawer_revealer.set_reveal_child(False)

            self.drawer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            self.drawer_box.add_css_class("group-drawer-container")
            self.drawer_revealer.set_child(self.drawer_box)
            self.base_container.append(self.drawer_revealer)

            self.overlay.set_child(self.base_container)
            self.header_box.set_valign(Gtk.Align.START)
            self.overlay.add_overlay(self.header_box)
            self.append(self.overlay)
        else:
            self.append(self.header_box)

        self.app_sub_widgets = {}
        if self.is_group_channel:
            self._build_app_sub_strips()

        # Hook live state changes from physical hardware dial & mute
        self._hw_listener_cb = None
        if self.is_wave_channel and self.hardware_mgr and hasattr(self.hardware_mgr, "add_hardware_listener"):
            self._hw_listener_cb = lambda curr, changed: GLib.idle_add(self._on_hardware_synced, curr, changed)
            self.hardware_mgr.add_hardware_listener(self._hw_listener_cb)

        # -------------------------------------------------------------
        # Vertical Drag & Drop Controller Setup (Attached ONLY to Grip)
        # -------------------------------------------------------------
        self.drag_source = Gtk.DragSource.new()
        self.drag_source.set_actions(Gdk.DragAction.MOVE)

        def on_drag_prepare(src, x, y):
            return Gdk.ContentProvider.new_for_value(self.channel_info["id"])

        def on_drag_begin(src, drag):
            paintable = Gtk.WidgetPaintable.new(self)
            src.set_icon(paintable, 20, int(self.get_height() / 2))
            self.add_css_class("drag-source-active")

        def on_drag_end(src, drag, delete_data):
            self.remove_css_class("drag-source-active")
            if self.on_hover_row_callback:
                self.on_hover_row_callback(self.channel_info["id"], False)

        self.drag_source.connect("prepare", on_drag_prepare)
        self.drag_source.connect("drag-begin", on_drag_begin)
        self.drag_source.connect("drag-end", on_drag_end)
        self.drag_grip.add_controller(self.drag_source)

        self.drop_target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)

        def on_drop_enter(target, x, y):
            if self.on_hover_row_callback:
                self.on_hover_row_callback(self.channel_info["id"], True)
            return Gdk.DragAction.MOVE

        def on_drop_motion(target, x, y):
            if self.on_hover_row_callback:
                self.on_hover_row_callback(self.channel_info["id"], True)
            return Gdk.DragAction.MOVE

        def on_drop_leave(target):
            if self.on_hover_row_callback:
                self.on_hover_row_callback(self.channel_info["id"], False)

        def on_drop(target, value, x, y):
            if self.on_hover_row_callback:
                self.on_hover_row_callback(self.channel_info["id"], False)
            source_ch_id = value
            target_ch_id = self.channel_info["id"]
            if source_ch_id and source_ch_id != target_ch_id and self.on_reorder_callback:
                self.on_reorder_callback(source_ch_id, target_ch_id)
                return True
            return False

        self.drop_target.connect("enter", on_drop_enter)
        self.drop_target.connect("motion", on_drop_motion)
        self.drop_target.connect("leave", on_drop_leave)
        self.drop_target.connect("drop", on_drop)
        self.add_controller(self.drop_target)

        # Synchronize UI state on initialization (volume, link button, mute, FX badge)
        self.update_ui_state()
        self._update_banner_state()
        self._update_title_overlay_visibility()

    def _resolve_title_and_bus_subtitle(self) -> tuple:
        """
        Resolves the compact card title and optional hardware bus subtitle (e.g. 'Input 1', 'Line In').
        Handles both explicit `subtitle` metadata and legacy `'Card — Bus'` channel names gracefully.
        """
        raw_name = str(self.channel_info.get("name", "Channel") or "Channel").strip()
        explicit_sub = str(self.channel_info.get("subtitle", "") or "").strip()
        if explicit_sub:
            return raw_name, explicit_sub
        if getattr(self, "is_mic_channel", False) and " — " in raw_name:
            card_part, bus_part = raw_name.split(" — ", 1)
            card_part = card_part.strip()
            bus_sub = compact_bus_label(bus_part.strip())
            if card_part and bus_sub:
                return card_part, bus_sub
        return raw_name, ""

    def _resolve_full_tooltip_text(self, card_title: str, bus_subtitle: str) -> str:
        """Builds a descriptive hover tooltip showing full device and hardware endpoint names."""
        if self.pipewire_mgr:
            assigned = self.pipewire_mgr.get_assigned_apps(self.channel_info.get("id", "")) or []
            for item in assigned:
                s = str(item or "").strip()
                if " — " in s:
                    return s
        if bus_subtitle:
            return f"{card_title} — {bus_subtitle}"
        return card_title

    def _apply_dynamic_title_font(self, name: str):
        if not hasattr(self, "title_lbl") or not self.title_lbl:
            return
        self.title_lbl.remove_css_class("channel-title-sm")
        self.title_lbl.remove_css_class("channel-title-xs")
        n_len = len(str(name or "").strip())
        if n_len > 22:
            self.title_lbl.add_css_class("channel-title-xs")
        elif n_len > 13:
            self.title_lbl.add_css_class("channel-title-sm")

    def _is_game_channel(self) -> bool:
        if self.is_mic_channel or getattr(self, "is_group_channel", False):
            return False
        ch_type = str(self.channel_info.get("type", "sink")).lower()
        if ch_type in ("virtual", "source", "group"):
            return False
        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "is_channel_game"):
            return bool(self.pipewire_mgr.is_channel_game(self.channel_info))
        return str(self.channel_info.get("category", "")).lower() == "game"

    def _compute_subtitle_text(self) -> str:
        ch_id = self.channel_info.get("id", "")
        ch_type = str(self.channel_info.get("type", "sink")).lower()
        display_name = str(self.channel_info.get("name", "Channel")).strip()

        if ch_type == "virtual":
            is_system_default = bool(
                self.pipewire_mgr
                and hasattr(self.pipewire_mgr, "is_channel_system_default")
                and self.pipewire_mgr.is_channel_system_default(ch_id)
            )
            return "System Audio Device" if is_system_default else "Virtual Audio Device"

        if self._is_game_channel():
            return "Game"

        if getattr(self, "is_group_channel", False):
            all_apps = self.pipewire_mgr.get_channel_all_apps(ch_id) if (self.pipewire_mgr and hasattr(self.pipewire_mgr, "get_channel_all_apps")) else []
            if all_apps:
                app_names = [a["name"] for a in all_apps if a.get("name")]
            else:
                assigned = self.pipewire_mgr.get_assigned_apps(ch_id) if self.pipewire_mgr else []
                app_names = [a for a in assigned if not a.startswith("usb-") and not a.startswith("alsa_card.")]

            if len(app_names) > 2:
                return f"{', '.join(app_names[:2])} (+{len(app_names) - 2})"
            elif app_names:
                return ", ".join(app_names)
            elif self.pipewire_mgr and self.pipewire_mgr.is_channel_sink_exposed(ch_id):
                return "System Audio Device"
            return "No apps assigned"

        return "Application"

    def _is_banner_enabled(self) -> bool:
        if not self._is_game_channel():
            return False
        if self.is_mic_channel or getattr(self, "is_group_channel", False):
            return False
        if str(self.channel_info.get("type", "sink")).lower() == "virtual":
            return False
        explicit = self.channel_info.get("banner_enabled", None)
        if explicit is not None:
            return bool(explicit)
        if self.channel_info.get("custom_banner_path"):
            return True
        return bool(config_manager.get("enable_game_banners", False))

    def _update_title_overlay_visibility(self):
        hide = bool(self.channel_info.get("hide_title_overlay", False))
        if hasattr(self, "title_lbl") and self.title_lbl:
            self.title_lbl.set_visible(not hide)
        if hasattr(self, "sub_lbl") and self.sub_lbl:
            self.sub_lbl.set_visible(not hide)
        if hide:
            self.header_box.set_tooltip_text(self.channel_info.get("name", "Channel"))
        else:
            self.header_box.set_tooltip_text(None)

    def _clear_banner_style(self):
        self.header_box.remove_css_class("has-game-banner")
        self.header_box.remove_css_class("banner-light-fg")
        self.header_box.remove_css_class("banner-dark-fg")
        if self._banner_css_provider is not None:
            try:
                self.header_box.get_style_context().remove_provider(self._banner_css_provider)
            except Exception:
                pass
            self._banner_css_provider = None
        if hasattr(self, "icon_img") and self.icon_img:
            self.icon_img.set_visible(True)
        self._last_banner_sig = None
        self._update_title_overlay_visibility()

    def _apply_banner_from_source(self, src_path: str, is_custom: bool = False):
        sig = (src_path, bool(is_custom))
        if getattr(self, "_last_banner_sig", None) == sig and self._banner_css_provider is not None:
            self._update_title_overlay_visibility()
            return
        ch_id = self.channel_info.get("id", "channel")
        composed_png, contrast_mode = compose_and_analyze_banner(
            src_path, ch_id, is_custom=is_custom
        )
        if not composed_png or not os.path.isfile(composed_png):
            self._clear_banner_style()
            return

        if self._banner_css_provider is not None:
            try:
                self.header_box.get_style_context().remove_provider(self._banner_css_provider)
            except Exception:
                pass

        provider = Gtk.CssProvider()
        escaped_path = composed_png.replace("\\", "/").replace('"', '\\"')
        css_rule = (
            f".channel-row-card.has-game-banner {{"
            f" background-image: url(\"file://{escaped_path}\");"
            f" background-size: 100% 100%;"
            f" background-repeat: no-repeat;"
            f" background-position: left center;"
            f"}}"
        )
        try:
            provider.load_from_string(css_rule)
            self.header_box.get_style_context().add_provider(
                provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 20
            )
            self._banner_css_provider = provider
            self._last_banner_sig = sig
            self.header_box.add_css_class("has-game-banner")
            self.header_box.remove_css_class("banner-light-fg")
            self.header_box.remove_css_class("banner-dark-fg")
            if contrast_mode == "dark_fg":
                self.header_box.add_css_class("banner-dark-fg")
            else:
                self.header_box.add_css_class("banner-light-fg")
            if hasattr(self, "icon_img") and self.icon_img:
                self.icon_img.set_visible(False)
            self._update_title_overlay_visibility()
        except Exception as e:
            log.debug(f"Failed applying game banner CSS: {e}")
            self._clear_banner_style()

    def _update_banner_state(self):
        if not self._is_banner_enabled():
            self._clear_banner_style()
            return

        custom_path = self.channel_info.get("custom_banner_path", "")
        if custom_path and os.path.isfile(custom_path):
            self._apply_banner_from_source(custom_path, is_custom=True)
            self._update_title_overlay_visibility()
            return

        ch_name = self.channel_info.get("name", "")
        s_aid = str(self.channel_info.get("steam_app_id", "") or "").strip()
        if not s_aid:
            ic_val = str(self.channel_info.get("icon", ""))
            if ic_val.startswith("steam_icon_"):
                s_aid = ic_val.replace("steam_icon_", "").strip()
            else:
                s_aid = resolve_steam_app_id(ch_name)

        # 1. If user opted into SteamGridDB or downloaded SGDB art exists and is active
        sgdb_raw = get_steamgriddb_raw_path(s_aid, ch_name)
        use_sgdb = self.channel_info.get("use_sgdb", None)

        if (use_sgdb is True or (use_sgdb is None and has_steamgriddb_banner(s_aid, ch_name))) and os.path.isfile(sgdb_raw):
            self._apply_banner_from_source(sgdb_raw)
            return

        # 2. Local Steam librarycache banner for immediate zero-latency display
        local_steam_src = find_local_steam_banner_source(s_aid) if s_aid else None
        if local_steam_src:
            self._apply_banner_from_source(local_steam_src)
        else:
            self._clear_banner_style()

    def _is_channel_offline(self) -> bool:
        ch_id = str(self.channel_info.get("id", "")).lower()
        ch_type = self.channel_info.get("type", "sink")
        discovered = getattr(self.hardware_mgr, "discovered_devices", {}) or {}
        inactive = getattr(self.hardware_mgr, "inactive_devices", {}) or {}

        # Wave XLR primary hardware or default mic channel
        if self.is_wave_channel or ch_id in ("mic", "elgato_wave_xlr"):
            if not getattr(self.hardware_mgr, "is_connected", True):
                return True
            elgato_cards = [d for d in discovered.values() if d.get("is_elgato")]
            elgato_inactive = [d for d in inactive.values() if d.get("is_elgato")]
            if elgato_cards:
                return not any(bool(d.get("sources")) for d in elgato_cards)
            if elgato_inactive:
                return True
            return False

        # If it's a physical source or hardware input channel
        if ch_type == "source" or (ch_type != "virtual" and any(k in ch_id for k in ("mic", "fefine", "fifine", "capture", "input"))):
            assigned = self.pipewire_mgr.get_assigned_apps(self.channel_info["id"]) if self.pipewire_mgr else []

            for a in assigned:
                if a in discovered:
                    if discovered[a].get("sources"):
                        return False
                    continue
                for dev in discovered.values():
                    if any(str(s.get("name", "")) == str(a) for s in (dev.get("sources") or [])):
                        return False
            for dev_k, dev in discovered.items():
                if not dev.get("sources"):
                    continue
                d_name = dev.get("name", "").lower()
                if ch_id in dev_k.lower() or ch_id in d_name:
                    return False
                ch_name = str(self.channel_info.get("name", "")).lower()
                if len(ch_name) >= 3 and (ch_name in d_name or ch_name in dev_k.lower()):
                    return False
            return True

        return False

    def _resolve_icon(self) -> str:
        from ..engine.elgato_wave import identify_elgato_profile, ELGATO_SYMBOLIC_ICONS
        if self.is_wave_channel and self.hardware_mgr:
            dev_icon = self.hardware_mgr.get_device_icon(self.hardware_mgr.device_name)
            if dev_icon and dev_icon not in ("audio-input-microphone-symbolic", "network-offline-symbolic"):
                return dev_icon
            prof = identify_elgato_profile(str(getattr(self.hardware_mgr, "device_name", "")))
            return prof.symbolic_icon if prof is not None else "elgato-wave-xlr-symbolic"

        if str(self.channel_info.get("type", "")).lower() == "virtual":
            is_system_default = bool(
                self.pipewire_mgr
                and hasattr(self.pipewire_mgr, "is_channel_system_default")
                and self.pipewire_mgr.is_channel_system_default(self.channel_info["id"])
            )
            return "computer-symbolic" if is_system_default else "audio-card-symbolic"

        ch_icon = self.channel_info.get("icon")
        generic_fallbacks = (
            "network-offline-symbolic",
            *ELGATO_SYMBOLIC_ICONS,
            "audio-x-generic-symbolic",
            "audio-x-generic",
            "applications-multimedia-symbolic",
            "input-gaming-symbolic",
            "application-default-icon",
            "audio-card-symbolic",
        )
        elgato_icons = ELGATO_SYMBOLIC_ICONS
        if ch_icon and ch_icon not in generic_fallbacks:
            return ch_icon
        elif ch_icon in elgato_icons and self.is_wave_channel:
            return ch_icon

        assigned = self.pipewire_mgr.get_assigned_apps(self.channel_info["id"]) if self.pipewire_mgr else []
        primary_app = assigned[0] if assigned else self.channel_info.get("name", "")
        resolved = self.pipewire_mgr.resolve_icon_for_app(primary_app) if self.pipewire_mgr else None
        if not resolved or resolved in ("network-offline-symbolic", "audio-card-symbolic", "audio-x-generic-symbolic"):
            if ch_icon and ch_icon != "network-offline-symbolic" and (ch_icon not in elgato_icons or self.is_wave_channel):
                return ch_icon
            return "audio-input-microphone-symbolic" if self.channel_info.get("type") == "source" else "audio-card-symbolic"
        self.channel_info["icon"] = resolved
        return resolved

    def set_accent_color(self, hex_code: str):
        """Updates the channel's live 3px left accent strip."""
        clean_hex = normalize_hex_color(hex_code, default=default_channel_color(self.channel_info))
        self.channel_info["color"] = clean_hex
        self.selected_ch_color = clean_hex
        self._apply_ch_accent_color(clean_hex)

    def _apply_ch_accent_color(self, hex_code: str):
        """Applies a crisp 3px left accent strip to the channel card without tinting the card background."""
        clean_hex = normalize_hex_color(hex_code, default="#3584e4")
        if getattr(self, "_last_ch_accent_color", None) == clean_hex and getattr(self, "_ch_accent_color_provider", None):
            return
        self._last_ch_accent_color = clean_hex
        if not hasattr(self, "_ch_accent_color_provider") or not self._ch_accent_color_provider:
            self._ch_accent_color_provider = Gtk.CssProvider()
            display = Gdk.Display.get_default()
            if display:
                Gtk.StyleContext.add_provider_for_display(display, self._ch_accent_color_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 10)
        clean_id = re.sub(r"[^a-zA-Z0-9_]+", "_", str(self.channel_info.get("id", "default"))).strip("_") or "default"
        css_class = f"ch-accent-{clean_id}"
        css = (
            f"window .channel-row-card.{css_class}, .channel-row-card.{css_class} {{\n"
            f"    border-left: 3px solid {clean_hex};\n"
            f"}}\n"
        )
        if hasattr(self._ch_accent_color_provider, "load_from_string"):
            self._ch_accent_color_provider.load_from_string(css)
        else:
            self._ch_accent_color_provider.load_from_data(css.encode())
        self.header_box.add_css_class(css_class)

    def _on_phantom_clicked(self, btn):
        if not self.hardware_mgr or self.elgato_input_idx is None:
            return
        idx = int(self.elgato_input_idx)
        is_active = (
            self.hardware_mgr.get_phantom_power(idx)
            if hasattr(self.hardware_mgr, "get_phantom_power")
            else self.hardware_mgr.phantom_power_48v
        )
        _, bus_subtitle = self._resolve_title_and_bus_subtitle()
        if not is_active:
            root_win = self.get_root()
            if not isinstance(root_win, Gtk.Window):
                root_win = self.get_native() if isinstance(self.get_native(), Gtk.Window) else None
            heading = f"Enable 48V Phantom Power on {bus_subtitle}?" if bus_subtitle else "Enable 48V Phantom Power?"
            dialog = Adw.MessageDialog(
                transient_for=root_win,
                heading=heading,
                body="48V Phantom Power provides voltage to XLR condenser microphones. Ensure the microphone connected to this input requires 48V power. Do NOT enable 48V for ribbon microphones."
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("enable", "Enable 48V")
            dialog.set_response_appearance("enable", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")

            def _on_response(d, resp):
                if resp == "enable":
                    new_val = self.hardware_mgr.set_phantom_power(True, input_idx=idx)
                    self.update_phantom_state(new_val)

            dialog.connect("response", _on_response)
            dialog.present()
        else:
            new_val = self.hardware_mgr.set_phantom_power(False, input_idx=idx)
            self.update_phantom_state(new_val)

    def update_phantom_state(self, is_active: bool):
        if hasattr(self, "phantom_btn") and self.phantom_btn:
            _, bus_subtitle = self._resolve_title_and_bus_subtitle()
            bus_note = f" ({bus_subtitle})" if bus_subtitle else ""
            if is_active:
                self.phantom_btn.set_label("⚡48V")
                self.phantom_btn.add_css_class("active-48v")
                self.phantom_btn.remove_css_class("dimmed-48v")
                self.phantom_btn.set_tooltip_text(f"48V Phantom Power Active{bus_note} — Click to disable")
            else:
                self.phantom_btn.set_label("48V")
                self.phantom_btn.add_css_class("dimmed-48v")
                self.phantom_btn.remove_css_class("active-48v")
                self.phantom_btn.set_tooltip_text(f"Enable 48V Phantom Power{bus_note} for Condenser Mics")

    def update_fx_state(self, is_active: Optional[bool] = None):
        """Updates the FX badge button visuals to reflect active vs bypassed processing."""
        if hasattr(self, "fx_btn") and self.fx_btn:
            ch_id = self.channel_info.get("id", "")
            sw_active = False
            if is_active is None:
                if hasattr(self.pipewire_mgr, "fx_manager"):
                    sw_active = bool(self.pipewire_mgr.fx_manager.is_fx_enabled(ch_id))
            else:
                sw_active = bool(is_active)

            hw_fx_names = []
            if self.is_wave_channel and self.elgato_input_idx is not None and self.hardware_mgr and hasattr(self.hardware_mgr, "get_active_wave_fx_names"):
                hw_fx_names = self.hardware_mgr.get_active_wave_fx_names(input_idx=self.elgato_input_idx)

            effective_active = bool(sw_active or hw_fx_names)
            if effective_active:
                self.fx_btn.set_label("FX")
                self.fx_btn.add_css_class("active-fx")
                self.fx_btn.remove_css_class("dimmed-fx")
                parts = []
                if hw_fx_names:
                    parts.append(f"Hardware Wave FX: {', '.join(hw_fx_names)}")
                if sw_active:
                    parts.append("Software DSP Active")
                detail = " • ".join(parts) if parts else f"Audio Effects Active for '{self.channel_info.get('name')}'"
                self.fx_btn.set_tooltip_text(f"{detail} (Click to configure)")
            else:
                self.fx_btn.set_label("FX")
                self.fx_btn.add_css_class("dimmed-fx")
                self.fx_btn.remove_css_class("active-fx")
                self.fx_btn.set_tooltip_text(f"Audio Effects Bypassed for '{self.channel_info.get('name')}' (Click to configure)")

    def refresh_fx_effect_visibility(self):
        """Refreshes the FX badge after global DSP or plugin library changes."""
        self.update_fx_state()

    def _on_fx_clicked(self, _button):
        if self.on_fx_requested:
            self.on_fx_requested(self.channel_info)

    def _setup_channel_popover(self):
        popover = Gtk.Popover()
        popover.set_autohide(True)
        popover.set_cascade_popdown(True)
        popover.add_css_class("wave-popover")

        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        vbox.set_margin_top(8)
        vbox.set_margin_bottom(8)
        vbox.set_margin_start(8)
        vbox.set_margin_end(8)

        card_title, bus_subtitle = self._resolve_title_and_bus_subtitle()
        pop_title = f"{card_title} ({bus_subtitle})" if bus_subtitle else card_title
        lbl = Gtk.Label(label=f"Channel: {pop_title}")
        lbl.add_css_class("heading")
        lbl.set_halign(Gtk.Align.START)
        vbox.append(lbl)

        # Rename entry
        rename_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        entry = Gtk.Entry(text=card_title)
        entry.set_hexpand(True)
        rename_btn = Gtk.Button(label="Rename")
        rename_btn.add_css_class("suggested-action")
        
        def on_rename(b):
            new_name = entry.get_text().strip()
            if new_name:
                self.pipewire_mgr.rename_channel(self.channel_info["id"], new_name)
                self.refresh_name()
                if self.on_channel_renamed_callback:
                    self.on_channel_renamed_callback(self.channel_info["id"], new_name)
                popover.popdown()

        rename_btn.connect("clicked", on_rename)
        rename_box.append(entry)
        rename_box.append(rename_btn)
        vbox.append(rename_box)

        # Channel Accent Color
        from ..views.mix_header import AVAILABLE_MIX_COLORS, _ensure_swatch_css
        _ensure_swatch_css()
        self.selected_ch_color = default_channel_color(self.channel_info)
        ch_color_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        ch_color_box.set_margin_top(6)
        ch_color_lbl = Gtk.Label(label="Channel Color:")
        ch_color_lbl.add_css_class("mix-header-subtitle")
        ch_color_lbl.set_halign(Gtk.Align.START)
        ch_color_box.append(ch_color_lbl)

        ch_color_swatch_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ch_color_swatch_box.add_css_class("color-palette-grid")
        ch_color_buttons = {}

        def ch_select_color(hex_code):
            clean_hex = normalize_hex_color(hex_code, default=self.selected_ch_color)
            self.selected_ch_color = clean_hex
            self.channel_info["color"] = clean_hex
            self._apply_ch_accent_color(clean_hex)
            if self.pipewire_mgr and hasattr(self.pipewire_mgr, "update_channel_color"):
                self.pipewire_mgr.update_channel_color(self.channel_info["id"], clean_hex)
            if self.on_channel_color_changed_callback:
                self.on_channel_color_changed_callback()
            for c_hex, btn in ch_color_buttons.items():
                if c_hex.lower() == clean_hex.lower():
                    btn.add_css_class("selected")
                else:
                    btn.remove_css_class("selected")

        for ch_hex, ch_name in AVAILABLE_MIX_COLORS:
            c_btn = Gtk.Button()
            c_btn.add_css_class("flat")
            c_btn.add_css_class("color-palette-btn")
            c_btn.set_size_request(24, 24)
            c_btn.set_tooltip_text(ch_name)
            c_btn.add_css_class(f"mix-c-{ch_hex.replace('#', '')}")
            if ch_hex.lower() == self.selected_ch_color.lower():
                c_btn.add_css_class("selected")
            c_btn.connect("clicked", lambda b, h=ch_hex: ch_select_color(h))
            ch_color_buttons[ch_hex] = c_btn
            ch_color_swatch_box.append(c_btn)

        # Custom color picker button matching Mix Settings
        ch_custom_btn = Gtk.ColorDialogButton()
        ch_custom_dlg = Gtk.ColorDialog.new()
        ch_custom_dlg.set_title(f"Custom Color for '{self.channel_info.get('name', 'Channel')}'")
        ch_custom_dlg.set_with_alpha(False)
        ch_custom_btn.set_dialog(ch_custom_dlg)
        ch_custom_btn.add_css_class("flat")
        ch_custom_btn.add_css_class("color-palette-btn")
        ch_custom_btn.set_size_request(24, 24)
        ch_custom_btn.set_tooltip_text("Custom Color...")
        ch_init_rgba = Gdk.RGBA()
        ch_init_rgba.parse(self.selected_ch_color)
        ch_custom_btn.set_rgba(ch_init_rgba)

        def on_ch_custom_rgba(btn, *_args):
            rgba = btn.get_rgba()
            r = max(0, min(255, int(round(rgba.red * 255))))
            g = max(0, min(255, int(round(rgba.green * 255))))
            b = max(0, min(255, int(round(rgba.blue * 255))))
            ch_select_color(f"#{r:02x}{g:02x}{b:02x}")

        ch_custom_btn.connect("notify::rgba", on_ch_custom_rgba)
        ch_color_swatch_box.append(ch_custom_btn)

        ch_color_box.append(ch_color_swatch_box)
        vbox.append(ch_color_box)

        # Peak meter sync toggle switch
        sync_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sync_lbl = Gtk.Label(label="Mirror L/R Peak Meters", hexpand=True, halign=Gtk.Align.START)
        sync_switch = Gtk.Switch(active=self.pipewire_mgr.get_channel_sync_meter(self.channel_info["id"]))
        sync_switch.connect("state-set", self._on_sync_meter_toggled)
        sync_row.append(sync_lbl)
        sync_row.append(sync_switch)
        vbox.append(sync_row)

        # Virtual System Audio Device exposure: available strictly to Group Channels
        show_expose_toggle = self.is_group_channel and not self.is_mic_channel and not self._is_game_channel()
        if show_expose_toggle:
            vbox.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

            sink_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            sink_title = Gtk.Label(label="Expose as System Audio Device", hexpand=True, halign=Gtk.Align.START)
            sink_title.add_css_class("mix-header-subtitle")
            sink_switch = Gtk.Switch(active=self.pipewire_mgr.is_channel_sink_exposed(self.channel_info["id"]))

            def _on_sink_switch_toggled(sw, state):
                self.pipewire_mgr.set_channel_sink_exposed(self.channel_info["id"], state)
                self.refresh_apps()
                return False

            sink_switch.connect("state-set", _on_sink_switch_toggled)
            sink_row.append(sink_title)
            sink_row.append(sink_switch)
            vbox.append(sink_row)

        # Group Channels Option: Assigned Applications List (Exclusively for Group channels)
        if self.is_group_channel:
            # Assigned Applications List
            vbox.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            apps_head = Gtk.Label(label="Grouped Applications:" if self.is_group_channel else "Assigned Applications:")
            apps_head.add_css_class("heading")
            apps_head.set_halign(Gtk.Align.START)
            vbox.append(apps_head)

            assigned_scroll = Gtk.ScrolledWindow()
            assigned_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            assigned_scroll.set_propagate_natural_height(True)
            assigned_scroll.set_max_content_height(140)

            apps_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            assigned_scroll.set_child(apps_container)
            vbox.append(assigned_scroll)

            # Available apps expander section
            avail_section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            avail_section.set_visible(False)
            avail_section.set_margin_top(4)

            avail_head = Gtk.Label(label="Available Audio Applications:")
            avail_head.add_css_class("dim-label")
            avail_head.set_halign(Gtk.Align.START)
            avail_section.append(avail_head)

            avail_scroll = Gtk.ScrolledWindow()
            avail_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            avail_scroll.set_propagate_natural_height(True)
            avail_scroll.set_max_content_height(180) # Capped at ~5 apps

            avail_apps_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            avail_scroll.set_child(avail_apps_box)
            avail_section.append(avail_scroll)

            # Custom App Name Entry Box for adding unlisted apps (e.g. Discord, Spotify, Games)
            custom_app_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            custom_app_box.set_margin_top(4)
            custom_app_entry = Gtk.Entry(placeholder_text="Custom application name...")
            custom_app_entry.set_hexpand(True)
            custom_add_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
            custom_add_btn.add_css_class("suggested-action")
            custom_add_btn.set_tooltip_text("Add custom application to group")
            custom_app_box.append(custom_app_entry)
            custom_app_box.append(custom_add_btn)
            avail_section.append(custom_app_box)

            # Toggle button for inline app selector
            toggle_add_btn = Gtk.Button()
            toggle_add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            toggle_add_icon = Gtk.Image.new_from_icon_name("list-add-symbolic")
            toggle_add_icon.set_pixel_size(14)
            toggle_add_box.append(toggle_add_icon)
            toggle_add_lbl = Gtk.Label(label="Add Application to Group")
            toggle_add_box.append(toggle_add_lbl)
            toggle_add_arrow = Gtk.Image.new_from_icon_name("pan-down-symbolic")
            toggle_add_arrow.set_pixel_size(12)
            toggle_add_box.append(toggle_add_arrow)
            toggle_add_btn.set_child(toggle_add_box)
            toggle_add_btn.add_css_class("suggested-action")
            toggle_add_btn.set_margin_top(4)

            def refresh_available_apps():
                while avail_apps_box.get_first_child():
                    avail_apps_box.remove(avail_apps_box.get_first_child())

                ch_id = self.channel_info["id"]
                # Build set of ALL app names assigned to ANY channel (not just this one)
                all_assigned_names = set()
                for other_ch_id, apps in self.pipewire_mgr.assigned_apps.items():
                    for app in apps:
                        all_assigned_names.add(str(app).strip().lower())
                # Also include dynamically connected apps for this channel
                for a in self.pipewire_mgr.get_channel_all_apps(ch_id):
                    all_assigned_names.add(a["name"].lower())
                running_apps = self.pipewire_mgr.get_detected_apps()

                avail = [
                    a for a in running_apps
                    if a["name"].lower() not in all_assigned_names
                    and (not a.get("binary") or a["binary"].lower() not in all_assigned_names)
                ]
                if not avail:
                    none_lbl = Gtk.Label(label="No other active audio apps found")
                    none_lbl.add_css_class("dim-label")
                    avail_apps_box.append(none_lbl)
                else:
                    for app_info in avail:
                        aname = app_info["name"]
                        abin = app_info.get("binary", "")
                        ibtn = Gtk.Button()
                        ibtn.add_css_class("flat")
                        ibtn.add_css_class("wave-sidebar-row")

                        irow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                        i_icon = app_info.get("icon") or self.pipewire_mgr.resolve_icon_for_app(aname)
                        i_img = Gtk.Image()
                        set_gtk_image_safe(i_img, i_icon, 16, fallback_icon="applications-multimedia-symbolic")
                        irow.append(i_img)

                        ilbl = Gtk.Label(label=aname, hexpand=True, halign=Gtk.Align.START)
                        irow.append(ilbl)

                        plus_ic = Gtk.Image.new_from_icon_name("list-add-symbolic")
                        plus_ic.set_pixel_size(12)
                        irow.append(plus_ic)

                        ibtn.set_child(irow)

                        def make_assign(n, b=""):
                            def _assign(btn):
                                self.pipewire_mgr.assign_app_to_channel(ch_id, n, app_binary=b)
                                rebuild_app_list()
                                refresh_available_apps()
                                self.refresh_apps()
                            return _assign

                        ibtn.connect("clicked", make_assign(aname, abin))
                        avail_apps_box.append(ibtn)

            def rebuild_app_list():
                while apps_container.get_first_child():
                    apps_container.remove(apps_container.get_first_child())

                ch_id = self.channel_info["id"]
                current_apps = self.pipewire_mgr.get_channel_all_apps(ch_id)

                if not current_apps:
                    empty_lbl = Gtk.Label(label="No applications assigned yet")
                    empty_lbl.add_css_class("dim-label")
                    empty_lbl.set_halign(Gtk.Align.START)
                    apps_container.append(empty_lbl)
                else:
                    for app_dict in current_apps:
                        app_name = app_dict["name"]
                        app_src = app_dict.get("source", "manual")

                        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                        row.add_css_class("wave-app-row")

                        icon_name = app_dict.get("icon") or self.pipewire_mgr.resolve_icon_for_app(app_name)
                        ic = Gtk.Image()
                        set_gtk_image_safe(ic, icon_name, 16, fallback_icon="applications-multimedia-symbolic")
                        row.append(ic)

                        nlbl = Gtk.Label(label=app_name, hexpand=True, halign=Gtk.Align.START)
                        nlbl.set_ellipsize(Pango.EllipsizeMode.END)
                        row.append(nlbl)

                        if app_src == "sink":
                            badge = Gtk.Label(label="In-App")
                            badge.add_css_class("device-badge")
                            badge.add_css_class("online")
                            badge.set_tooltip_text("Connected via in-app output setting or Desktop Settings")
                            row.append(badge)

                        del_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
                        del_btn.add_css_class("flat")
                        del_btn.add_css_class("wave-icon-btn")
                        del_btn.set_tooltip_text(f"Remove '{app_name}' from this group")

                        def make_unassign(aname):
                            def _unassign(b):
                                self.pipewire_mgr.unassign_app_from_channel(ch_id, aname)
                                rebuild_app_list()
                                refresh_available_apps()
                                self.refresh_apps()
                            return _unassign

                        del_btn.connect("clicked", make_unassign(app_name))
                        row.append(del_btn)

                        apps_container.append(row)

            def on_toggle_add_clicked(b):
                is_vis = not avail_section.get_visible()
                avail_section.set_visible(is_vis)
                toggle_add_arrow.set_from_icon_name("pan-up-symbolic" if is_vis else "pan-down-symbolic")
                if is_vis:
                    refresh_available_apps()

            toggle_add_btn.connect("clicked", on_toggle_add_clicked)

            def on_custom_app_add(b=None):
                cname = custom_app_entry.get_text().strip()
                if cname:
                    ch_id = self.channel_info["id"]
                    self.pipewire_mgr.assign_app_to_channel(ch_id, cname)
                    custom_app_entry.set_text("")
                    rebuild_app_list()
                    refresh_available_apps()
                    self.refresh_apps()

            custom_add_btn.connect("clicked", on_custom_app_add)
            custom_app_entry.connect("activate", on_custom_app_add)
            self._rebuild_app_list = rebuild_app_list
            vbox.append(toggle_add_btn)
            vbox.append(avail_section)

        # Channel Banner Artwork Options (Available exclusively for Game channels)
        if self._is_game_channel():
            vbox.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            banner_head = Gtk.Label(label="Banner Artwork:")
            banner_head.add_css_class("heading")
            banner_head.set_halign(Gtk.Align.START)
            vbox.append(banner_head)

            banner_toggle_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            banner_toggle_lbl = Gtk.Label(label="Enable Wide Banner Art", hexpand=True, halign=Gtk.Align.START)
            banner_toggle_lbl.add_css_class("mix-header-subtitle")
            banner_sw = Gtk.Switch(active=self._is_banner_enabled())
            self._banner_sw = banner_sw

            def _on_banner_sw_toggled(sw, state):
                self.channel_info["banner_enabled"] = bool(state)
                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_channel_banner_config"):
                    self.pipewire_mgr.set_channel_banner_config(self.channel_info["id"], banner_enabled=bool(state))
                self._update_banner_state()
                return False

            banner_sw.connect("state-set", _on_banner_sw_toggled)
            banner_toggle_row.append(banner_toggle_lbl)
            banner_toggle_row.append(banner_sw)
            vbox.append(banner_toggle_row)

            # SteamGridDB On-Demand Actions
            sgdb_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            sgdb_box.set_margin_top(4)

            banner_btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            banner_btn_row.set_margin_top(4)
            choose_art_btn = Gtk.Button(label="Custom Image…")
            choose_art_btn.set_hexpand(True)
            choose_art_btn.set_tooltip_text("Select a custom background banner image (.png, .jpg, .webp)")

            reset_art_btn = Gtk.Button(label="Reset to Default")
            reset_art_btn.add_css_class("flat")
            reset_art_btn.set_tooltip_text("Reset to local Steam library banner")

            def _rebuild_sgdb_actions():
                while sgdb_box.get_first_child():
                    sgdb_box.remove(sgdb_box.get_first_child())

                cur_name = self.channel_info.get("name", "")
                cur_aid = str(self.channel_info.get("steam_app_id", "") or "").strip()
                if not cur_aid:
                    ic_val = str(self.channel_info.get("icon", ""))
                    if ic_val.startswith("steam_icon_"):
                        cur_aid = ic_val.replace("steam_icon_", "").strip()
                    else:
                        cur_aid = resolve_steam_app_id(cur_name) or ""

                cur_sgdb_key = (config_manager.get("steamgriddb_api_key", "") or "").strip()

                has_sgdb = has_steamgriddb_banner(cur_aid, cur_name)
                custom_set = bool(self.channel_info.get("custom_banner_path"))
                use_sgdb = bool(self.channel_info.get("use_sgdb", False) or (has_sgdb and not custom_set))

                if has_sgdb and use_sgdb:
                    remove_sgdb_btn = Gtk.Button(label="Remove SteamGridDB Art")
                    remove_sgdb_btn.add_css_class("destructive-action")
                    remove_sgdb_btn.set_tooltip_text("Delete downloaded SteamGridDB art from disk and revert to Steam default")

                    def _on_remove_sgdb(_b):
                        purge_channel_artwork(self.channel_info["id"], cur_aid, cur_name)
                        self.channel_info["use_sgdb"] = False
                        self.channel_info.pop("custom_banner_path", None)
                        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_channel_banner_config"):
                            self.pipewire_mgr.set_channel_banner_config(
                                self.channel_info["id"],
                                banner_enabled=True,
                                custom_banner_path=""
                            )
                        self._update_banner_state()
                        _rebuild_sgdb_actions()

                    remove_sgdb_btn.connect("clicked", _on_remove_sgdb)
                    sgdb_box.append(remove_sgdb_btn)
                elif cur_sgdb_key:
                    download_sgdb_btn = Gtk.Button(label="Download from SteamGridDB")
                    download_sgdb_btn.add_css_class("suggested-action")
                    download_sgdb_btn.set_tooltip_text("Fetch wide Hero / Grid artwork from SteamGridDB")

                    def _on_download_sgdb(_b):
                        download_sgdb_btn.set_sensitive(False)
                        download_sgdb_btn.set_label("Downloading...")

                        def _on_done(dl_path):
                            download_sgdb_btn.set_sensitive(True)
                            if dl_path and os.path.isfile(dl_path):
                                self.channel_info["use_sgdb"] = True
                                self.channel_info["banner_enabled"] = True
                                if self._banner_sw is not None:
                                    self._banner_sw.set_active(True)
                                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_channel_banner_config"):
                                    self.pipewire_mgr.set_channel_banner_config(
                                        self.channel_info["id"],
                                        banner_enabled=True,
                                        custom_banner_path=self.channel_info.get("custom_banner_path", ""),
                                    )
                                self._update_banner_state()
                                _rebuild_sgdb_actions()
                            else:
                                download_sgdb_btn.set_label("No SGDB Art Found")

                        active_key = (config_manager.get("steamgriddb_api_key", "") or "").strip()
                        fetch_steamgriddb_banner_async(active_key, cur_name, cur_aid, on_complete=_on_done)

                    download_sgdb_btn.connect("clicked", _on_download_sgdb)
                    sgdb_box.append(download_sgdb_btn)

            self._rebuild_sgdb_actions = _rebuild_sgdb_actions
            _rebuild_sgdb_actions()
            vbox.append(sgdb_box)

            def _on_choose_custom_art(_btn):
                popover.popdown()
                root_win = self.get_root()
                if not isinstance(root_win, Gtk.Window):
                    root_win = None
                dialog = Gtk.FileDialog.new()
                dialog.set_title(f"Select Banner Artwork for {self.channel_info.get('name', 'Channel')}")
                img_filter = Gtk.FileFilter()
                img_filter.set_name("Images (*.png, *.jpg, *.jpeg, *.webp)")
                for pat in ("*.png", "*.jpg", "*.jpeg", "*.webp"):
                    img_filter.add_pattern(pat)
                filters = Gio.ListStore.new(Gtk.FileFilter)
                filters.append(img_filter)
                dialog.set_filters(filters)

                def _on_file_chosen(dlg, res):
                    try:
                        gfile = dlg.open_finish(res)
                        if gfile:
                            chosen_path = gfile.get_path()
                            if chosen_path and os.path.isfile(chosen_path):
                                self.channel_info["custom_banner_path"] = chosen_path
                                self.channel_info["use_sgdb"] = False
                                self.channel_info["banner_enabled"] = True
                                if self._banner_sw is not None:
                                    self._banner_sw.set_active(True)
                                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_channel_banner_config"):
                                    self.pipewire_mgr.set_channel_banner_config(
                                        self.channel_info["id"],
                                        banner_enabled=True,
                                        custom_banner_path=chosen_path
                                    )
                                self._update_banner_state()
                                _rebuild_sgdb_actions()
                    except Exception:
                        pass

                dialog.open(root_win, None, _on_file_chosen)

            def _on_reset_art(_btn):
                self.channel_info.pop("custom_banner_path", None)
                self.channel_info["use_sgdb"] = False
                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_channel_banner_config"):
                    self.pipewire_mgr.set_channel_banner_config(
                        self.channel_info["id"],
                        custom_banner_path=""
                    )
                self._update_banner_state()
                _rebuild_sgdb_actions()

            choose_art_btn.connect("clicked", _on_choose_custom_art)
            reset_art_btn.connect("clicked", _on_reset_art)
            banner_btn_row.append(choose_art_btn)
            banner_btn_row.append(reset_art_btn)
            vbox.append(banner_btn_row)

            # Hide Title & Subtitle Overlay (useful when custom artwork already has the game logo)
            hide_title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hide_title_row.set_margin_top(6)
            hide_title_lbl_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            hide_title_lbl_box.set_hexpand(True)
            hide_title_lbl = Gtk.Label(label="Hide Title & Subtitle Overlay")
            hide_title_lbl.add_css_class("mix-header-subtitle")
            hide_title_lbl.set_halign(Gtk.Align.START)
            hide_title_sub = Gtk.Label(label="Hides channel name for artwork with built-in logos")
            hide_title_sub.add_css_class("dim-label")
            hide_title_sub.add_css_class("caption")
            hide_title_sub.set_halign(Gtk.Align.START)
            hide_title_lbl_box.append(hide_title_lbl)
            hide_title_lbl_box.append(hide_title_sub)
            hide_title_row.append(hide_title_lbl_box)

            hide_title_sw = Gtk.Switch(active=bool(self.channel_info.get("hide_title_overlay", False)))
            hide_title_sw.set_valign(Gtk.Align.CENTER)
            self._hide_title_sw = hide_title_sw

            def _on_hide_title_toggled(sw, state):
                self.channel_info["hide_title_overlay"] = bool(state)
                if self.pipewire_mgr and hasattr(self.pipewire_mgr, "set_channel_banner_config"):
                    self.pipewire_mgr.set_channel_banner_config(
                        self.channel_info["id"],
                        hide_title_overlay=bool(state)
                    )
                self._update_title_overlay_visibility()
                return False

            hide_title_sw.connect("state-set", _on_hide_title_toggled)
            hide_title_row.append(hide_title_sw)
            vbox.append(hide_title_row)

        # Hardware LED Controls strictly for Elgato devices with customizable RGB ring LEDs
        if self.supports_rgb_led and self.hardware_mgr:
            vbox.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            from .led_color_picker import build_dual_led_color_row, build_led_color_row

            for prev_btn in getattr(self, "_led_buttons", ()):
                if hasattr(prev_btn, "cleanup"):
                    prev_btn.cleanup()
            self._led_buttons = []

            if bool(self.device_caps.get("has_dual_led_rings", False)):
                gain_led_row, gain_led_btns = build_dual_led_color_row(
                    self.hardware_mgr,
                    "gain_inner",
                    "gain",
                    "Mic Gain LED Ring:",
                    "Mic Gain Primary LED",
                    "Mic Gain Secondary LED",
                    primary_chip="Primary",
                    secondary_chip="Secondary",
                    parent_popover=popover,
                )
                self.gain_led_btn = gain_led_btns[0]
                self._led_buttons = list(gain_led_btns)
                vbox.append(gain_led_row)
            else:
                gain_led_row, gain_led_btn = build_led_color_row(
                    self.hardware_mgr, "gain", "Mic Gain Mode Ring Color:", "Mic Gain LED", parent_popover=popover
                )
                self.gain_led_btn = gain_led_btn
                self._led_buttons = [gain_led_btn]
                vbox.append(gain_led_row)

        vbox.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Delete Channel button (Available for all custom and device channels)
        remove_btn = Gtk.Button(label="Delete Channel")
        remove_btn.add_css_class("destructive-action")
        remove_btn.connect("clicked", self._on_remove_clicked)
        vbox.append(remove_btn)

        popover.set_child(vbox)
        self.settings_btn.set_popover(popover)

        def _on_popover_notify_visible(pop, _pspec):
            if pop.get_visible():
                if callable(self._rebuild_app_list):
                    self._rebuild_app_list()
                if callable(self._rebuild_sgdb_actions):
                    self._rebuild_sgdb_actions()
                if self._banner_sw is not None:
                    self._banner_sw.set_active(self._is_banner_enabled())
                if self._hide_title_sw is not None:
                    self._hide_title_sw.set_active(bool(self.channel_info.get("hide_title_overlay", False)))

        popover.connect("notify::visible", _on_popover_notify_visible)

    def _on_sync_meter_toggled(self, switch, state):
        self.pipewire_mgr.set_channel_sync_meter(self.channel_info["id"], state)
        self.slider.sync_peaks = state
        if self.on_sync_meter_callback:
            self.on_sync_meter_callback(self.channel_info["id"], state)
        return False

    def _on_remove_clicked(self, btn):
        popover = self.settings_btn.get_popover()
        if popover:
            popover.popdown()

        card_title, bus_subtitle = self._resolve_title_and_bus_subtitle()
        ch_name = card_title
        if self.is_wave_channel and self.hardware_mgr and self.hardware_mgr.device_name:
            ch_name = self.hardware_mgr.get_device_display_name(self.hardware_mgr.device_name)
        if bus_subtitle:
            ch_name = f"{ch_name} ({bus_subtitle})"

        root_win = self.get_root()
        if not isinstance(root_win, Gtk.Window):
            root_win = self.get_native() if isinstance(self.get_native(), Gtk.Window) else None

        dialog = Adw.MessageDialog(
            transient_for=root_win,
            heading=f"Delete '{ch_name}' Channel?",
            body=f"Are you sure you want to delete the '{ch_name}' channel? This will remove its channel strip and tear down its virtual audio routing across all mixes."
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete Channel")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def _on_response(d, response):
            if response == "delete":
                if self.on_channel_removed_callback:
                    self.on_channel_removed_callback(self.channel_info["id"])

        dialog.connect("response", _on_response)
        dialog.present()

    def _resolve_channel_device_capabilities(self, ch_id: str, ch_name: str, is_source: bool, assigned_apps: list) -> dict:
        """Resolves exact hardware capabilities for this specific channel without bleeding across devices."""
        from ..engine.elgato_wave import NON_ELGATO_CAPABILITIES, identify_elgato_profile

        if not is_source:
            return dict(NON_ELGATO_CAPABILITIES)

        hw = self.hardware_mgr
        get_caps = getattr(hw, "get_device_capabilities", None) if hw else None

        def _lookup(token: str):
            if not token:
                return None
            if callable(get_caps):
                c = get_caps(token)
                if c.get("is_elgato"):
                    return c
            else:
                prof = identify_elgato_profile(token)
                if prof is not None:
                    return dict(prof.capabilities)
            return None

        # 1. Inspect explicit assigned device/source tokens first (never bleed onto generic USB mics)
        if assigned_apps:
            for app_tok in assigned_apps:
                c = _lookup(str(app_tok))
                if c is not None:
                    return c
            return dict(NON_ELGATO_CAPABILITIES)

        # 2. Unassigned legacy mic channel: match channel name directly first
        c = _lookup(ch_name)
        if c is not None:
            return c

        # 3. Default "mic" / "elgato_wave_xlr" slot falls back to active connected Elgato only
        # when its title hasn't been assigned to a different generic device
        if ch_id.lower() in ("mic", "elgato_wave_xlr") and callable(get_caps):
            active_caps = get_caps(None)
            if active_caps.get("is_elgato"):
                return active_caps

        return dict(NON_ELGATO_CAPABILITIES)

    def _get_max_gain_db(self) -> float:
        cap_gain = float((getattr(self, "device_caps", None) or {}).get("gain_max_db", 0.0))
        if cap_gain > 0.0:
            return cap_gain
        if self.hardware_mgr and hasattr(self.hardware_mgr, "get_max_gain_db"):
            try:
                return max(1.0, float(self.hardware_mgr.get_max_gain_db()))
            except Exception:
                pass
        return 75.0

    def _on_slider_volume_changed(self, new_vol):
        ch_id = self.channel_info["id"]
        self.pipewire_mgr.set_channel_master_volume(ch_id, new_vol)
        if self.is_wave_channel and self.elgato_input_idx is not None and self.hardware_mgr and getattr(self.hardware_mgr, "is_elgato", False):
            max_gain = self._get_max_gain_db()
            gain_db = int(round((new_vol / 100.0) * max_gain))
            self._last_ui_gain_sent_ts = time.monotonic()
            self.hardware_mgr.set_gain(
                gain_db,
                transient=bool(getattr(self.slider, "is_dragging", False)),
                input_idx=self.elgato_input_idx,
            )
        if self.pipewire_mgr.is_channel_linked(ch_id) and self.on_link_toggle_callback:
            self.on_link_toggle_callback(ch_id, True)

    def set_master_volume(self, volume: int, is_muted: bool = False):
        self.slider.set_volume(volume, is_muted)

    def set_muted(self, is_muted: bool):
        vol = self.pipewire_mgr.get_channel_master_volume(self.channel_info["id"])
        self.slider.set_volume(vol, is_muted)
        if getattr(self, "_last_mute_state", None) != is_muted:
            self._last_mute_state = is_muted
            if is_muted:
                self.mute_btn.set_icon_name("audio-volume-muted-symbolic")
                self.mute_btn.add_css_class("muted")
                self.add_css_class("muted")
                self.header_box.add_css_class("muted")
                self.mute_btn.set_tooltip_text("Unmute master channel")
            else:
                self.mute_btn.set_icon_name("audio-volume-high-symbolic")
                self.mute_btn.remove_css_class("muted")
                self.remove_css_class("muted")
                self.header_box.remove_css_class("muted")
                self.mute_btn.set_tooltip_text("Mute master channel")

    def _on_mute_clicked(self, btn):
        ch_id = self.channel_info["id"]
        is_muted = self.pipewire_mgr.toggle_channel_master_mute(ch_id)
        self.update_ui_state()
        if self.pipewire_mgr.is_channel_linked(ch_id) and self.on_link_toggle_callback:
            self.on_link_toggle_callback(ch_id, True)

    def _on_link_clicked(self, btn):
        ch_id = self.channel_info["id"]
        curr_linked = self.pipewire_mgr.is_channel_linked(ch_id)
        new_val = not curr_linked
        self.pipewire_mgr.set_channel_linked(ch_id, new_val)
        self.update_ui_state()
        if self.on_link_toggle_callback:
            self.on_link_toggle_callback(ch_id, new_val)

    def update_ui_state(self):
        ch_id = self.channel_info["id"]
        vol = self.pipewire_mgr.get_channel_master_volume(ch_id)
        muted = self.pipewire_mgr.get_channel_master_mute(ch_id)
        linked = self.pipewire_mgr.is_channel_linked(ch_id)

        self.slider.set_volume(vol, muted)

        if muted:
            self.mute_btn.set_icon_name("audio-volume-muted-symbolic")
            self.mute_btn.add_css_class("muted")
            self.add_css_class("muted")
            self.header_box.add_css_class("muted")
        else:
            self.mute_btn.set_icon_name("audio-volume-high-symbolic")
            self.mute_btn.remove_css_class("muted")
            self.remove_css_class("muted")
            self.header_box.remove_css_class("muted")

        if linked:
            self.link_btn.set_icon_name("insert-link-symbolic")
            self.link_btn.add_css_class("active-link")
            self.link_btn.add_css_class("active")
            self.link_btn.set_tooltip_text("Volume linked across mixes (Click to unlink)")
        else:
            self.link_btn.set_icon_name("mail-attachment-symbolic")
            self.link_btn.remove_css_class("active-link")
            self.link_btn.remove_css_class("active")
            self.link_btn.set_tooltip_text("Volume unlinked across mixes (Click to link)")

        if self.is_wave_channel and self.elgato_input_idx is not None and self.hardware_mgr:
            p48 = (
                self.hardware_mgr.get_phantom_power(self.elgato_input_idx)
                if hasattr(self.hardware_mgr, "get_phantom_power")
                else self.hardware_mgr.phantom_power_48v
            )
            self.update_phantom_state(p48)

        if hasattr(self, "fx_btn") and self.fx_btn:
            self.update_fx_state()

        self.refresh_default_output_badge()

    def refresh_default_output_badge(self):
        """Shows the system output badge only on the selected virtual channel."""
        if not getattr(self, "default_output_badge", None):
            return
        is_default = bool(
            self.pipewire_mgr
            and hasattr(self.pipewire_mgr, "is_channel_system_default")
            and self.pipewire_mgr.is_channel_system_default(self.channel_info["id"])
        )
        self.default_output_badge.set_visible(is_default)
        if str(self.channel_info.get("type", "")).lower() == "virtual" and hasattr(self, "icon_img"):
            self.icon_img.set_from_icon_name(self._resolve_icon())

    def _on_hardware_synced(self, curr: dict, changed: dict):
        if not (getattr(self, "is_mic_channel", False) or getattr(self, "is_wave_channel", False)):
            return
        if self.is_wave_channel and self.elgato_input_idx is None:
            return
        idx = int(self.elgato_input_idx) if self.elgato_input_idx is not None else 0
        dial_mode = curr.get("dial_mode", "gain")

        # Multi-input channel state isolation (Wave XLR Pro Input 1 vs Input 2)
        in_channels = curr.get("input_channels") if isinstance(curr.get("input_channels"), list) else None
        if in_channels is not None and idx < len(in_channels):
            ch_st = in_channels[idx]
            if not isinstance(ch_st, dict):
                return
            changed_idx = changed.get("_input_idx")
            if changed_idx is not None and int(changed_idx) != idx:
                return
            if "mute" in ch_st and "dial_mode" not in changed and dial_mode == "gain":
                if idx == 0 or "input_channels" in changed:
                    self.set_muted(bool(ch_st["mute"]))
            if "gain_db" in ch_st and self.hardware_mgr and dial_mode == "gain":
                if getattr(self.slider, "is_dragging", False):
                    pass
                elif changed.get("_source") == "ui" and (time.monotonic() - getattr(self, "_last_ui_gain_sent_ts", 0.0)) < 0.35:
                    pass
                else:
                    gain_db = float(ch_st["gain_db"])
                    max_gain = self._get_max_gain_db()
                    vol_pct = max(0, min(100, int(round((gain_db / max_gain) * 100))))
                    is_muted = self.pipewire_mgr.get_channel_master_mute(self.channel_info["id"])
                    if self.slider.volume != vol_pct or self.slider.is_muted != is_muted:
                        self.slider.set_volume(vol_pct, is_muted)
            if "phantom_power" in ch_st and hasattr(self, "phantom_btn"):
                self.update_phantom_state(bool(ch_st["phantom_power"]))
            if hasattr(self, "fx_btn") and self.fx_btn:
                self.update_fx_state()
            return

        if idx > 0:
            return
        if "mute" in changed and "dial_mode" not in changed and dial_mode == "gain":
            self.set_muted(bool(changed["mute"]))
        if "gain_db" in changed and self.hardware_mgr and dial_mode == "gain":
            # Never bounce our own slider drag back onto this card (prevents quantization jitter/snapback)
            if getattr(self.slider, "is_dragging", False):
                pass
            elif changed.get("_source") == "ui" and (time.monotonic() - getattr(self, "_last_ui_gain_sent_ts", 0.0)) < 0.35:
                pass
            else:
                gain_db = float(changed["gain_db"])
                max_gain = self._get_max_gain_db()
                vol_pct = max(0, min(100, int(round((gain_db / max_gain) * 100))))
                is_muted = self.pipewire_mgr.get_channel_master_mute(self.channel_info["id"])
                if self.slider.volume != vol_pct or self.slider.is_muted != is_muted:
                    self.slider.set_volume(vol_pct, is_muted)
        if "phantom_power" in changed and hasattr(self, "phantom_btn"):
            self.update_phantom_state(bool(changed["phantom_power"]))
        if hasattr(self, "fx_btn") and self.fx_btn:
            self.update_fx_state()

    def refresh_hardware_state(self):
        if not getattr(self, "is_mic_channel", False):
            return

        is_offline = self._is_channel_offline()
        if getattr(self, "_last_is_offline", None) == is_offline:
            return
        self._last_is_offline = is_offline
        self.is_offline = is_offline
        if is_offline:
            self.icon_img.set_opacity(0.55)
            if hasattr(self, "badge_lbl") and self.badge_lbl:
                self.badge_lbl.set_text("Offline")
                self.badge_lbl.remove_css_class("online")
                self.badge_lbl.add_css_class("offline")
        else:
            self.icon_img.set_opacity(1.0)
            if hasattr(self, "badge_lbl") and self.badge_lbl:
                self.badge_lbl.set_text("Online")
                self.badge_lbl.remove_css_class("offline")
                self.badge_lbl.add_css_class("online")

    def cleanup(self):
        """Unregisters hardware listeners and detaches display CSS providers on teardown."""
        if self._hw_listener_cb and self.hardware_mgr and hasattr(self.hardware_mgr, "remove_hardware_listener"):
            self.hardware_mgr.remove_hardware_listener(self._hw_listener_cb)
            self._hw_listener_cb = None
        accent_prov = getattr(self, "_ch_accent_color_provider", None)
        if accent_prov is not None:
            display = Gdk.Display.get_default()
            if display:
                try:
                    Gtk.StyleContext.remove_provider_for_display(display, accent_prov)
                except Exception:
                    pass
            self._ch_accent_color_provider = None
        for btn in getattr(self, "_led_buttons", ()):
            if btn is not None and hasattr(btn, "cleanup"):
                btn.cleanup()
        self._led_buttons = []
        if hasattr(self, "gain_led_btn") and self.gain_led_btn:
            self.gain_led_btn.cleanup()
            self.gain_led_btn = None

    def _on_toggle_drawer(self, btn):
        if not hasattr(self, "drawer_revealer"):
            return
        is_revealed = self.drawer_revealer.get_reveal_child()
        new_state = not is_revealed
        self.drawer_revealer.set_reveal_child(new_state)
        if hasattr(self, "expand_btn") and self.expand_btn:
            self.expand_btn.set_icon_name("pan-up-symbolic" if new_state else "pan-down-symbolic")
            self.expand_btn.set_tooltip_text("Collapse member applications" if new_state else "Expand member applications")

    def _resolve_app_icon_name(self, app_name: str) -> str:
        if self.pipewire_mgr and hasattr(self.pipewire_mgr, "resolve_icon_for_app"):
            return self.pipewire_mgr.resolve_icon_for_app(app_name)
        return "applications-multimedia-symbolic"

    def _resolve_app_classification(self, app_name: str) -> str:
        app_low = str(app_name).lower()
        if "chrome" in app_low or "firefox" in app_low or "browser" in app_low:
            return "Web Browser"
        elif "discord" in app_low or "teams" in app_low or "zoom" in app_low or "slack" in app_low:
            return "Voice & Communication"
        elif "spotify" in app_low or "music" in app_low or "vlc" in app_low:
            return "Media Playback"
        elif "steam" in app_low or "game" in app_low:
            return "Gaming Audio"
        return "Application Stream"

    def _build_app_sub_strips(self):
        if not hasattr(self, "drawer_box"):
            return

        ch_id = self.channel_info.get("id", "")
        assigned = self.pipewire_mgr.get_assigned_apps(ch_id) if self.pipewire_mgr else []
        clean_assigned = [a for a in assigned if not a.startswith("usb-") and not a.startswith("alsa_card.")]

        # If the member applications list hasn't changed, update volume/mute in-place without rebuilding DOM
        if tuple(clean_assigned) == getattr(self, "_last_clean_assigned", None) and getattr(self, "app_sub_widgets", None):
            for app_name, w in self.app_sub_widgets.items():
                app_vol = self.pipewire_mgr.get_app_volume(app_name) if hasattr(self.pipewire_mgr, "get_app_volume") else 80
                app_muted = self.pipewire_mgr.get_app_mute(app_name) if hasattr(self.pipewire_mgr, "get_app_mute") else False
                if "slider" in w and w["slider"]:
                    w["slider"].set_volume(app_vol, app_muted)
                if "mute_btn" in w and w["mute_btn"]:
                    if app_muted:
                        w["mute_btn"].set_icon_name("audio-volume-muted-symbolic")
                        w["mute_btn"].add_css_class("muted")
                    else:
                        w["mute_btn"].set_icon_name("audio-volume-high-symbolic")
                        w["mute_btn"].remove_css_class("muted")
            return

        self._last_clean_assigned = tuple(clean_assigned)

        while True:
            first = self.drawer_box.get_first_child()
            if not first:
                break
            self.drawer_box.remove(first)
        self.app_sub_widgets = {}

        if not clean_assigned:
            empty_lbl = Gtk.Label(label="No applications in this group")
            empty_lbl.add_css_class("dim-label")
            empty_lbl.set_margin_top(4)
            empty_lbl.set_margin_bottom(4)
            self.drawer_box.append(empty_lbl)
            return

        for app_name in clean_assigned:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.add_css_class("group-app-sub-row")
            row.set_size_request(510, 32)
            row.set_valign(Gtk.Align.CENTER)

            # Left spacer
            sp = Gtk.Box()
            sp.set_size_request(16, -1)
            row.append(sp)

            # App icon
            ic_name = self._resolve_app_icon_name(app_name)
            ic_img = Gtk.Image.new_from_icon_name(ic_name)
            ic_img.set_pixel_size(20)
            row.append(ic_img)

            # Title / Subtitle Box
            tb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            tb.set_hexpand(True)
            tb.set_size_request(96, -1)
            t_lbl = Gtk.Label(label=app_name)
            t_lbl.add_css_class("channel-title")
            t_lbl.set_halign(Gtk.Align.START)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            s_lbl = Gtk.Label(label=self._resolve_app_classification(app_name))
            s_lbl.add_css_class("mix-header-subtitle")
            s_lbl.set_halign(Gtk.Align.START)
            s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            tb.append(t_lbl)
            tb.append(s_lbl)
            row.append(tb)

            # App Mute Button
            app_muted = self.pipewire_mgr.get_app_mute(app_name) if hasattr(self.pipewire_mgr, "get_app_mute") else False
            m_btn = Gtk.Button.new_from_icon_name("audio-volume-muted-symbolic" if app_muted else "audio-volume-high-symbolic")
            m_btn.add_css_class("flat")
            m_btn.add_css_class("wave-icon-btn")
            if app_muted:
                m_btn.add_css_class("muted")
            m_btn.set_valign(Gtk.Align.CENTER)
            m_btn.set_tooltip_text(f"Mute {app_name}")

            # App Volume Slider & VU Meter
            app_vol = self.pipewire_mgr.get_app_volume(app_name) if hasattr(self.pipewire_mgr, "get_app_volume") else 80
            app_slider = StereoSlider(
                volume=app_vol,
                is_muted=app_muted,
                sync_peaks=True,
                on_volume_changed=lambda v, a=app_name: self.pipewire_mgr.set_app_volume(a, v) if hasattr(self.pipewire_mgr, "set_app_volume") else None
            )
            app_slider.set_hexpand(False)
            app_slider.set_size_request(85, 20)

            def make_app_mute_handler(a, btn, sldr):
                def _toggle(b):
                    curr_m = sldr.is_muted
                    new_m = not curr_m
                    if hasattr(self.pipewire_mgr, "set_app_mute"):
                        self.pipewire_mgr.set_app_mute(a, new_m)
                    if new_m:
                        btn.set_icon_name("audio-volume-muted-symbolic")
                        btn.add_css_class("muted")
                        btn.set_tooltip_text(f"Unmute {a}")
                    else:
                        btn.set_icon_name("audio-volume-high-symbolic")
                        btn.remove_css_class("muted")
                        btn.set_tooltip_text(f"Mute {a}")
                    sldr.set_volume(sldr.volume, new_m)
                return _toggle

            m_btn.connect("clicked", make_app_mute_handler(app_name, m_btn, app_slider))
            row.append(m_btn)
            row.append(app_slider)

            # End Spacer
            end_sp = Gtk.Box()
            end_sp.set_size_request(24, -1)
            row.append(end_sp)

            self.drawer_box.append(row)
            self.app_sub_widgets[app_name] = {"slider": app_slider, "mute_btn": m_btn}

    def refresh_apps(self):
        if getattr(self, "is_mic_channel", False):
            return
        if not hasattr(self, "sub_lbl") or self.sub_lbl is None:
            return

        sub_text = self._compute_subtitle_text()
        self.sub_lbl.set_label(sub_text)
        self.sub_lbl.set_visible(True)
        if "·" in sub_text or "(+" in sub_text:
            self.sub_lbl.set_tooltip_text(sub_text)
        else:
            self.sub_lbl.set_tooltip_text(None)
        if self.is_group_channel:
            self._build_app_sub_strips()
        self._update_banner_state()

    def refresh_name(self):
        display_name, bus_subtitle = self._resolve_title_and_bus_subtitle()
        full_tooltip = self._resolve_full_tooltip_text(display_name, bus_subtitle)
        self.title_lbl.set_text(display_name)
        self.title_lbl.set_tooltip_text(full_tooltip)
        self._apply_dynamic_title_font(display_name)
        if getattr(self, "bus_sub_lbl", None) is not None:
            self.bus_sub_lbl.set_text(bus_subtitle)
            self.bus_sub_lbl.set_visible(bool(bus_subtitle))
            self.bus_sub_lbl.set_tooltip_text(full_tooltip if bus_subtitle else None)
        set_gtk_image_safe(
            self.icon_img,
            self._resolve_icon(),
            20,
            fallback_icon="input-gaming-symbolic" if self._is_game_channel() else "audio-card-symbolic"
        )
        self.refresh_hardware_state()
        self.refresh_apps()
        if getattr(self, "is_mic_channel", False):
            self._update_banner_state()
        if callable(getattr(self, "_rebuild_sgdb_actions", None)):
            self._rebuild_sgdb_actions()

    def update_peaks(self, peak_l: float, peak_r: float):
        if hasattr(self, "slider") and self.slider:
            self.slider.set_peaks(peak_l, peak_r)
        if getattr(self, "is_group_channel", False) and getattr(self, "drawer_revealer", None) and self.drawer_revealer.get_reveal_child() and getattr(self, "app_sub_widgets", None):
            for app_name, w in self.app_sub_widgets.items():
                if "slider" in w and w["slider"]:
                    a_l, a_r = self.pipewire_mgr.get_app_peaks(app_name) if hasattr(self.pipewire_mgr, "get_app_peaks") else (0.0, 0.0)
                    w["slider"].set_peaks(a_l, a_r)
