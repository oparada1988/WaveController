import re
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk, Gdk

_installed_palette_prefixes = set()
_HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")


def normalize_hex_color(hex_str: str, default: str = "#3584e4") -> str:
    """Validates and normalizes a CSS hex color string to lowercase '#rrggbb'."""
    s = str(hex_str or "").strip()
    if not _HEX_COLOR_RE.match(s):
        return default
    h = s.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return f"#{h.lower()}"


def hex_to_rgb_ints(hex_str: str, default: str = "#3584e4") -> tuple:
    """Safely converts a hex color string to an (r, g, b) tuple in 0..255."""
    clean = normalize_hex_color(hex_str, default=default).lstrip("#")
    return (int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16))


def hex_to_rgb_floats(hex_str: str, default: str = "#3584e4") -> tuple:
    """Safely converts a hex color string to an (r, g, b) float tuple in 0.0..1.0."""
    r, g, b = hex_to_rgb_ints(hex_str, default=default)
    return (r / 255.0, g / 255.0, b / 255.0)


def default_channel_color(channel_info: dict) -> str:
    """Returns a balanced default accent color for a channel when no custom color is saved."""
    if isinstance(channel_info, dict):
        saved = channel_info.get("color")
        if saved and _HEX_COLOR_RE.match(str(saved).strip()):
            return normalize_hex_color(saved)
        ch_type = str(channel_info.get("type", "") or "").lower()
        if ch_type in ("source", "hardware"):
            return "#3db356"
        if ch_type == "virtual":
            return "#9146ff"
    return "#3584e4"


def install_palette_css(palette, css_prefix: str, radius_px: int, extra_css: str = ""):
    """Installs one solid-color CSS class per (hex, label) pair in palette, once per css_prefix."""
    if css_prefix in _installed_palette_prefixes:
        return
    css_rules = [
        f".{css_prefix}{hex_c.replace('#', '')} {{ background-color: {hex_c}; border-radius: {radius_px}px;{extra_css} }}"
        for hex_c, _ in palette
    ]
    full_css = "\n".join(css_rules)
    prov = Gtk.CssProvider()
    if hasattr(prov, "load_from_string"):
        prov.load_from_string(full_css)
    else:
        prov.load_from_data(full_css.encode())
    display = Gdk.Display.get_default()
    if display:
        Gtk.StyleContext.add_provider_for_display(display, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _installed_palette_prefixes.add(css_prefix)
