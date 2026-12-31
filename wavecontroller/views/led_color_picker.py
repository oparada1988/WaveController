import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk, GLib
from ..utils.css_helpers import install_palette_css
from ..utils.gtk_helpers import blocked_handler

LED_PALETTE = [
    ("#FFFFFF", "White (Default)"),
    ("#00E5FF", "Cyber Cyan"),
    ("#9146FF", "Stream Purple"),
    ("#2ECC71", "Emerald Green"),
    ("#FFB703", "Amber Gold"),
    ("#FF7800", "Sunset Orange"),
    ("#FF0000", "Crimson Red"),
    ("#F72585", "Neon Pink"),
]

def _ensure_led_palette_css():
    install_palette_css(LED_PALETTE, "dot-", 7, extra_css=" border: 1px solid rgba(255,255,255,0.2);")

def _format_led_mode_label(mode_key: str) -> str:
    labels = {
        "gain_inner": "Mic Gain Primary",
        "gain": "Mic Gain Secondary",
        "voice_tune": "Voice Tune Primary",
        "voice_tune_end": "Voice Tune Secondary",
        "hp_inner": "Headphone Primary",
        "hp": "Headphone Secondary",
        "mix": "Monitor Mix",
        "mute": "Mute",
    }
    key = str(mode_key or "").strip().lower()
    return labels.get(key, key.replace("_", " ").title())


def _format_led_mode_subtitle(mode_key: str) -> str:
    subtitles = {
        "gain_inner": "Primary (inner) LED ring / live meter in Mic Gain mode",
        "gain": "Secondary (outer) LED ring in Mic Gain mode",
        "voice_tune": "Primary LED accent in Voice Tune mode",
        "voice_tune_end": "Secondary LED accent in Voice Tune mode",
        "hp_inner": "Primary (inner) LED ring in Headphone mode",
        "hp": "Secondary (outer) LED ring in Headphone mode",
        "mix": "Primary (inner) LED ring in Monitor Mix mode",
        "mute": "Primary (inner) LED ring while microphone is muted",
    }
    key = str(mode_key or "").strip().lower()
    return subtitles.get(key, f"Active when dial is in {_format_led_mode_label(key)} mode")


class LEDColorButton(Gtk.MenuButton):
    """
    Compact MenuButton with display-brightness-symbolic icon, live color dot,
    and optional short chip label (e.g. 'Primary', 'Secondary') or pill style,
    opening a popover with the 8-color palette + custom picker.
    """
    def __init__(
        self,
        hardware_mgr,
        mode_key: str,
        title: str = "Hardware LED Ring Color",
        parent_popover: Gtk.Popover = None,
        chip_label: str = "",
        pill_style: bool = False,
        subtitle: str = "",
    ):
        super().__init__()
        self.hardware_mgr = hardware_mgr
        self.mode_key = mode_key # "gain", "gain_inner", "voice_tune", "voice_tune_end", "hp", "hp_inner", "mix", "mute"
        self.title_text = title
        self.chip_label = str(chip_label or "").strip()
        self.pill_style = bool(pill_style)
        self._subtitle_text = str(subtitle or "").strip() or _format_led_mode_subtitle(mode_key)
        self.popover = None
        self._rgba_handler_id = None

        if self.pill_style:
            self.add_css_class("led-color-pill")
        else:
            self.add_css_class("flat")
            if not self.chip_label:
                self.add_css_class("wave-icon-btn")
        self.set_tooltip_text(f"{title}\n{self._subtitle_text}")

        # Button content: Light icon + color indicator dot (+ optional short Primary/Secondary label)
        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=7 if self.pill_style else 5,
        )
        btn_box.set_halign(Gtk.Align.CENTER)
        self.icon_img = Gtk.Image.new_from_icon_name("display-brightness-symbolic")
        self.icon_img.set_pixel_size(15)
        btn_box.append(self.icon_img)

        self.color_dot = Gtk.Box()
        dot_size = 10 if self.pill_style else 9
        self.color_dot.set_size_request(dot_size, dot_size)
        self.color_dot.set_valign(Gtk.Align.CENTER)
        self.color_dot.add_css_class("wave-color-dot")
        btn_box.append(self.color_dot)

        if self.chip_label:
            chip_lbl = Gtk.Label(label=self.chip_label)
            chip_lbl.add_css_class("caption")
            chip_lbl.set_valign(Gtk.Align.CENTER)
            btn_box.append(chip_lbl)

        self.set_child(btn_box)

        self._setup_popover()
        self.update_color_preview()

        self._hw_listener_cb = None
        if self.hardware_mgr and hasattr(self.hardware_mgr, "add_hardware_listener"):
            self._hw_listener_cb = lambda curr, changed: GLib.idle_add(self._on_hw_sync, curr, changed)
            self.hardware_mgr.add_hardware_listener(self._hw_listener_cb)

    def cleanup(self):
        """Unregisters the hardware listener and global display CSS provider on teardown."""
        if self._hw_listener_cb and self.hardware_mgr and hasattr(self.hardware_mgr, "remove_hardware_listener"):
            self.hardware_mgr.remove_hardware_listener(self._hw_listener_cb)
            self._hw_listener_cb = None
        prov = getattr(self, "_dot_provider", None)
        if prov is not None:
            display = Gdk.Display.get_default()
            if display:
                try:
                    Gtk.StyleContext.remove_provider_for_display(display, prov)
                except Exception:
                    pass
            self._dot_provider = None

    def _setup_popover(self):
        popover = Gtk.Popover()
        popover.set_autohide(True)
        popover.set_cascade_popdown(True)
        popover.add_css_class("wave-popover")
        self.popover = popover

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_size_request(200, -1)

        # Title
        t_lbl = Gtk.Label(label=self.title_text)
        t_lbl.add_css_class("mix-header-title")
        t_lbl.set_halign(Gtk.Align.START)
        box.append(t_lbl)

        sub_lbl = Gtk.Label(label=self._subtitle_text)
        sub_lbl.add_css_class("mix-header-subtitle")
        sub_lbl.set_halign(Gtk.Align.START)
        box.append(sub_lbl)

        _ensure_led_palette_css()

        # Palette list
        for hex_code, name in LED_PALETTE:
            item_btn = Gtk.Button()
            item_btn.add_css_class("flat")
            item_btn.add_css_class("wave-sidebar-row")

            row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            dot = Gtk.Box()
            dot.set_size_request(14, 14)
            dot.set_valign(Gtk.Align.CENTER)
            dot.add_css_class(f"dot-{hex_code.replace('#', '')}")
            row_box.append(dot)

            lbl = Gtk.Label(label=name)
            lbl.set_halign(Gtk.Align.START)
            lbl.set_hexpand(True)
            row_box.append(lbl)

            item_btn.set_child(row_box)

            def make_click_handler(c_hex):
                def handler(b):
                    self.hardware_mgr.set_led_color(self.mode_key, c_hex)
                    self.update_color_preview()
                    popover.popdown()
                return handler

            item_btn.connect("clicked", make_click_handler(hex_code))
            box.append(item_btn)

        # Custom Color Dialog
        box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        custom_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        c_lbl = Gtk.Label(label="Custom Color:")
        c_lbl.add_css_class("mix-header-subtitle")
        c_lbl.set_hexpand(True)
        c_lbl.set_halign(Gtk.Align.START)
        custom_row.append(c_lbl)

        color_dialog = Gtk.ColorDialog.new()
        color_dialog.set_with_alpha(False)
        color_dialog.set_title("Pick LED Color")
        self.color_dialog_btn = Gtk.ColorDialogButton.new(color_dialog)
        
        curr_hex = self.hardware_mgr.get_led_color(self.mode_key) if self.hardware_mgr else "#FFFFFF"
        rgba = Gdk.RGBA()
        rgba.parse(curr_hex)
        self.color_dialog_btn.set_rgba(rgba)
        self._rgba_handler_id = self.color_dialog_btn.connect("notify::rgba", self._on_custom_color_selected)
        custom_row.append(self.color_dialog_btn)
        box.append(custom_row)

        popover.set_child(box)
        self.set_popover(popover)

    def _on_custom_color_selected(self, btn, *args):
        rgba = btn.get_rgba()
        r = int(rgba.red * 255)
        g = int(rgba.green * 255)
        b = int(rgba.blue * 255)
        hex_code = f"#{r:02X}{g:02X}{b:02X}"
        if self.hardware_mgr:
            self.hardware_mgr.set_led_color(self.mode_key, hex_code)
        self.update_color_preview()

    def update_color_preview(self):
        curr_hex = self.hardware_mgr.get_led_color(self.mode_key) if self.hardware_mgr else "#FFFFFF"
        if not hasattr(self, "_dot_provider") or not self._dot_provider:
            self._dot_provider = Gtk.CssProvider()
            display = Gdk.Display.get_default()
            if display:
                Gtk.StyleContext.add_provider_for_display(display, self._dot_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        clean_key = self.mode_key.replace(" ", "_")
        css_cls = f"wave-color-dot-{clean_key}"
        dot_css = f".{css_cls} {{ background-color: {curr_hex}; border-radius: 50%; border: 1px solid rgba(255,255,255,0.3); }}"
        if hasattr(self._dot_provider, "load_from_string"):
            self._dot_provider.load_from_string(dot_css)
        else:
            self._dot_provider.load_from_data(dot_css.encode())
        self.color_dot.add_css_class(css_cls)

        if hasattr(self, "color_dialog_btn") and self.color_dialog_btn:
            rgba = Gdk.RGBA()
            rgba.parse(curr_hex)
            with blocked_handler(self.color_dialog_btn, getattr(self, "_rgba_handler_id", None)):
                self.color_dialog_btn.set_rgba(rgba)

    def _on_hw_sync(self, curr: dict, changed: dict):
        if "led_colors" in changed:
            self.update_color_preview()


def build_led_color_row(hardware_mgr, mode_key: str, label_text: str, led_title: str, parent_popover: Gtk.Popover = None):
    """Builds a labeled row pairing a subtitle Label with an LEDColorButton; returns (row, button)."""
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    lbl = Gtk.Label(label=label_text, hexpand=True, halign=Gtk.Align.START)
    lbl.add_css_class("mix-header-subtitle")
    mode_name = led_title.replace(" LED", "").strip()
    btn = LEDColorButton(
        hardware_mgr,
        mode_key,
        title=led_title,
        parent_popover=parent_popover,
        subtitle=f"LED ring color in {mode_name} mode",
    )
    row.append(lbl)
    row.append(btn)
    return row, btn


def build_dual_led_color_row(
    hardware_mgr,
    primary_mode: str,
    secondary_mode: str,
    label_text: str,
    primary_title: str,
    secondary_title: str,
    primary_chip: str = "Primary",
    secondary_chip: str = "Secondary",
    parent_popover: Gtk.Popover = None,
):
    """Builds a compact row pairing a subtitle Label with two side-by-side Primary/Secondary LEDColorButtons."""
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    lbl = Gtk.Label(label=label_text, hexpand=True, halign=Gtk.Align.START)
    lbl.add_css_class("mix-header-subtitle")
    btn_a = LEDColorButton(
        hardware_mgr, primary_mode, title=primary_title, parent_popover=parent_popover, chip_label=primary_chip
    )
    btn_b = LEDColorButton(
        hardware_mgr, secondary_mode, title=secondary_title, parent_popover=parent_popover, chip_label=secondary_chip
    )
    row.append(lbl)
    row.append(btn_a)
    row.append(btn_b)
    return row, [btn_a, btn_b]
