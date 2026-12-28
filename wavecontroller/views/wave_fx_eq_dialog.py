"""
Interactive 4-Band Hardware Parametric EQ Editor for Elgato Wave FX MK.2 devices
(Wave XLR MK.2 0fd9:00b6, XLR Dock MK.2 0fd9:00c7).
Renders a live Cairo biquad frequency response curve (20 Hz – 20 kHz, ±12 dB)
with draggable band nodes, vocal presets, and debounced real-time USB DSP writes.
"""

import math
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib

from ..engine.elgato_wave import MK2_EQ_TYPES
from ..utils.gtk_helpers import blocked_handler


BAND_COLORS = [
    (0.35, 0.65, 1.00),  # Band 1: Blue
    (0.75, 0.45, 1.00),  # Band 2: Purple
    (0.22, 0.85, 0.72),  # Band 3: Teal
    (1.00, 0.72, 0.25),  # Band 4: Amber
]

EQ_PRESETS = {
    "Flat": [
        {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 60, "q": 0.70},
        {"index": 1, "enabled": True, "type": 1, "gain_db": 0.0, "freq_hz": 200, "q": 1.00},
        {"index": 2, "enabled": True, "type": 2, "gain_db": 0.0, "freq_hz": 1000, "q": 1.00},
        {"index": 3, "enabled": True, "type": 4, "gain_db": 0.0, "freq_hz": 8000, "q": 0.70},
    ],
    "Broadcast Warm": [
        {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 75, "q": 0.70},
        {"index": 1, "enabled": True, "type": 1, "gain_db": 3.0, "freq_hz": 160, "q": 0.90},
        {"index": 2, "enabled": True, "type": 2, "gain_db": -2.5, "freq_hz": 450, "q": 1.20},
        {"index": 3, "enabled": True, "type": 4, "gain_db": 2.5, "freq_hz": 6500, "q": 0.70},
    ],
    "Crisp Presence": [
        {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 80, "q": 0.70},
        {"index": 1, "enabled": True, "type": 2, "gain_db": -2.0, "freq_hz": 320, "q": 1.40},
        {"index": 2, "enabled": True, "type": 2, "gain_db": 3.5, "freq_hz": 3500, "q": 1.10},
        {"index": 3, "enabled": True, "type": 4, "gain_db": 2.0, "freq_hz": 10000, "q": 0.70},
    ],
    "De-Mud & Air": [
        {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 85, "q": 0.70},
        {"index": 1, "enabled": True, "type": 2, "gain_db": -3.5, "freq_hz": 280, "q": 1.30},
        {"index": 2, "enabled": True, "type": 2, "gain_db": -1.5, "freq_hz": 850, "q": 1.00},
        {"index": 3, "enabled": True, "type": 4, "gain_db": 3.0, "freq_hz": 9000, "q": 0.70},
    ],
    "Elgato Default": [
        {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 60, "q": 0.70},
        {"index": 1, "enabled": True, "type": 1, "gain_db": 3.25, "freq_hz": 227, "q": 1.00},
        {"index": 2, "enabled": True, "type": 2, "gain_db": -3.0, "freq_hz": 860, "q": 0.60},
        {"index": 3, "enabled": True, "type": 2, "gain_db": 1.75, "freq_hz": 10237, "q": 0.42},
    ],
}


def _biquad_coeffs(filter_type: int, freq_hz: float, gain_db: float, q: float, fs: float = 48000.0):
    """RBJ Audio EQ Cookbook digital biquad coefficients for curve visualization."""
    f0 = max(20.0, min(fs * 0.45, float(freq_hz)))
    q = max(0.1, min(10.0, float(q)))
    w0 = 2.0 * math.pi * f0 / fs
    cos_w0 = math.cos(w0)
    sin_w0 = math.sin(w0)
    alpha = sin_w0 / (2.0 * q)
    a_lin = 10.0 ** (float(gain_db) / 40.0)

    if filter_type == 0:  # High-Pass
        b0 = (1.0 + cos_w0) / 2.0
        b1 = -(1.0 + cos_w0)
        b2 = (1.0 + cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    elif filter_type == 1:  # Low Shelf
        sq = 2.0 * math.sqrt(a_lin) * alpha
        b0 = a_lin * ((a_lin + 1.0) - (a_lin - 1.0) * cos_w0 + sq)
        b1 = 2.0 * a_lin * ((a_lin - 1.0) - (a_lin + 1.0) * cos_w0)
        b2 = a_lin * ((a_lin + 1.0) - (a_lin - 1.0) * cos_w0 - sq)
        a0 = (a_lin + 1.0) + (a_lin - 1.0) * cos_w0 + sq
        a1 = -2.0 * ((a_lin - 1.0) + (a_lin + 1.0) * cos_w0)
        a2 = (a_lin + 1.0) + (a_lin - 1.0) * cos_w0 - sq
    elif filter_type == 2:  # Bell / Peaking
        b0 = 1.0 + alpha * a_lin
        b1 = -2.0 * cos_w0
        b2 = 1.0 - alpha * a_lin
        a0 = 1.0 + alpha / a_lin
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha / a_lin
    elif filter_type == 3:  # Notch
        b0 = 1.0
        b1 = -2.0 * cos_w0
        b2 = 1.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha
    elif filter_type == 4:  # High Shelf
        sq = 2.0 * math.sqrt(a_lin) * alpha
        b0 = a_lin * ((a_lin + 1.0) + (a_lin - 1.0) * cos_w0 + sq)
        b1 = -2.0 * a_lin * ((a_lin - 1.0) + (a_lin + 1.0) * cos_w0)
        b2 = a_lin * ((a_lin + 1.0) + (a_lin - 1.0) * cos_w0 - sq)
        a0 = (a_lin + 1.0) - (a_lin - 1.0) * cos_w0 + sq
        a1 = 2.0 * ((a_lin - 1.0) - (a_lin + 1.0) * cos_w0)
        a2 = (a_lin + 1.0) - (a_lin - 1.0) * cos_w0 - sq
    else:  # Low-Pass (5)
        b0 = (1.0 - cos_w0) / 2.0
        b1 = 1.0 - cos_w0
        b2 = (1.0 - cos_w0) / 2.0
        a0 = 1.0 + alpha
        a1 = -2.0 * cos_w0
        a2 = 1.0 - alpha

    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


def _biquad_mag_db(coeffs, freq_hz: float, fs: float = 48000.0) -> float:
    b0, b1, b2, a1, a2 = coeffs
    w = 2.0 * math.pi * freq_hz / fs
    c1, s1 = math.cos(w), math.sin(w)
    c2, s2 = math.cos(2.0 * w), math.sin(2.0 * w)
    num_re = b0 + b1 * c1 + b2 * c2
    num_im = -(b1 * s1 + b2 * s2)
    den_re = 1.0 + a1 * c1 + a2 * c2
    den_im = -(a1 * s1 + a2 * s2)
    num_sq = num_re * num_re + num_im * num_im
    den_sq = max(1e-18, den_re * den_re + den_im * den_im)
    mag = math.sqrt(max(1e-12, num_sq / den_sq))
    return max(-24.0, min(24.0, 20.0 * math.log10(mag)))


class WaveFxEqDialog(Adw.Window):
    """Modal window for editing the 4-band hardware parametric EQ on Wave FX MK.2 hardware."""

    MIN_FREQ = 20.0
    MAX_FREQ = 20000.0
    MIN_DB = -15.0
    MAX_DB = 15.0

    def __init__(self, hardware_mgr, on_changed=None, input_idx: int = 0, channel_label: str = "", **kwargs):
        title = f"Wave FX Hardware 4-Band EQ — {channel_label}" if channel_label else "Wave FX Hardware 4-Band EQ"
        super().__init__(title=title, modal=False, **kwargs)
        self.hardware_mgr = hardware_mgr
        self.on_changed = on_changed
        self.input_idx = max(0, int(input_idx or 0))
        self.channel_label = str(channel_label or "").strip()
        self.set_default_size(680, 560)

        ch_state = (
            hardware_mgr.get_input_channel_state(self.input_idx)
            if hasattr(hardware_mgr, "get_input_channel_state")
            else {}
        )
        self.eq_enabled = bool(ch_state.get("hw_eq_enabled", getattr(hardware_mgr, "hw_eq_enabled", False)))
        raw_bands = ch_state.get("hw_eq_bands") or getattr(hardware_mgr, "hw_eq_bands", None) or EQ_PRESETS["Flat"]
        self.bands = [dict(b) for b in raw_bands[:4]]
        while len(self.bands) < 4:
            self.bands.append(dict(EQ_PRESETS["Flat"][len(self.bands)]))

        self._selected_band = 0
        self._dragging_band = None
        self._debounce_id = None
        self._syncing = False
        self.connect("close-request", self._on_close_cleanup)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_title(True)

        # Master Hardware EQ Switch in HeaderBar
        sw_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sw_lbl = Gtk.Label(label="HW EQ")
        sw_lbl.add_css_class("caption")
        sw_lbl.add_css_class("dim-label")
        self.master_switch = Gtk.Switch(active=self.eq_enabled)
        self.master_switch.set_valign(Gtk.Align.CENTER)
        self._master_hid = self.master_switch.connect("notify::active", self._on_master_toggled)
        sw_box.append(sw_lbl)
        sw_box.append(self.master_switch)
        header.pack_start(sw_box)

        # Preset dropdown in HeaderBar
        self.preset_names = ["Presets…"] + list(EQ_PRESETS.keys())
        self.preset_dd = Gtk.DropDown.new_from_strings(self.preset_names)
        self.preset_dd.set_valign(Gtk.Align.CENTER)
        self.preset_dd.connect("notify::selected", self._on_preset_selected)
        header.pack_end(self.preset_dd)

        toolbar.add_top_bar(header)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        body.set_margin_top(14)
        body.set_margin_bottom(16)
        body.set_margin_start(18)
        body.set_margin_end(18)

        # 1. Interactive Cairo Frequency Response Canvas
        canvas_frame = Gtk.Frame()
        canvas_frame.add_css_class("view")
        self.canvas = Gtk.DrawingArea()
        self.canvas.set_size_request(620, 230)
        self.canvas.set_hexpand(True)
        self.canvas.set_vexpand(True)
        self.canvas.set_draw_func(self._draw_eq_curve)

        drag = Gtk.GestureDrag.new()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.canvas.add_controller(drag)

        canvas_frame.set_child(self.canvas)
        body.append(canvas_frame)

        # 2. Band Selector Pills
        band_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        band_bar.set_halign(Gtk.Align.CENTER)
        self.band_buttons = []
        first_btn = None
        for idx in range(4):
            btn = Gtk.ToggleButton(label=f"Band {idx + 1}")
            if first_btn is None:
                first_btn = btn
                btn.set_active(True)
            else:
                btn.set_group(first_btn)
            btn.connect("toggled", self._on_band_tab_toggled, idx)
            band_bar.append(btn)
            self.band_buttons.append(btn)
        body.append(band_bar)

        # 3. Selected Band Parameter Controls
        grp = Adw.PreferencesGroup(title="Selected Band Parameters")

        self.band_en_row = Adw.SwitchRow(title="Band Active", subtitle="Enable or bypass this filter band")
        self._band_en_hid = self.band_en_row.connect("notify::active", self._on_band_param_changed)
        grp.add(self.band_en_row)

        self.type_row = Adw.ComboRow(title="Filter Type", subtitle="Biquad filter shape")
        self.type_row.set_model(Gtk.StringList.new(list(MK2_EQ_TYPES)))
        self._type_hid = self.type_row.connect("notify::selected", self._on_band_param_changed)
        grp.add(self.type_row)

        # Frequency slider (logarithmic 0..1000 mapped to 20..20000 Hz)
        self.freq_row = Adw.ActionRow(title="Frequency", subtitle="1000 Hz")
        self.freq_adj = Gtk.Adjustment(value=500, lower=0, upper=1000, step_increment=1, page_increment=25)
        self.freq_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.freq_adj)
        self.freq_slider.set_size_request(240, -1)
        self.freq_slider.set_draw_value(False)
        self._freq_hid = self.freq_slider.connect("value-changed", self._on_band_param_changed)
        self.freq_row.add_suffix(self.freq_slider)
        grp.add(self.freq_row)

        # Gain slider (-12.0 to +12.0 dB in 0.25 dB steps)
        self.gain_row = Adw.ActionRow(title="Gain", subtitle="0.00 dB")
        self.gain_adj = Gtk.Adjustment(value=0.0, lower=-12.0, upper=12.0, step_increment=0.25, page_increment=1.0)
        self.gain_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.gain_adj)
        self.gain_slider.set_size_request(240, -1)
        self.gain_slider.set_draw_value(False)
        self.gain_slider.add_mark(0.0, Gtk.PositionType.BOTTOM, None)
        self._gain_hid = self.gain_slider.connect("value-changed", self._on_band_param_changed)
        self.gain_row.add_suffix(self.gain_slider)
        grp.add(self.gain_row)

        # Q slider (0.1 to 10.0 log-mapped 0..1000)
        self.q_row = Adw.ActionRow(title="Q Factor (Bandwidth)", subtitle="1.00")
        self.q_adj = Gtk.Adjustment(value=500, lower=0, upper=1000, step_increment=1, page_increment=25)
        self.q_slider = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.q_adj)
        self.q_slider.set_size_request(240, -1)
        self.q_slider.set_draw_value(False)
        self._q_hid = self.q_slider.connect("value-changed", self._on_band_param_changed)
        self.q_row.add_suffix(self.q_slider)
        grp.add(self.q_row)

        body.append(grp)
        toolbar.set_content(body)
        self.set_content(toolbar)

        self._load_selected_band_into_ui()

    def _freq_to_norm(self, freq_hz: float) -> float:
        f = max(self.MIN_FREQ, min(self.MAX_FREQ, float(freq_hz)))
        return math.log10(f / self.MIN_FREQ) / math.log10(self.MAX_FREQ / self.MIN_FREQ)

    def _norm_to_freq(self, norm: float) -> int:
        n = max(0.0, min(1.0, float(norm)))
        return max(20, min(20000, int(round(self.MIN_FREQ * ((self.MAX_FREQ / self.MIN_FREQ) ** n)))))

    def _q_to_norm(self, q: float) -> float:
        qv = max(0.1, min(10.0, float(q)))
        return (math.log10(qv) + 1.0) / 2.0

    def _norm_to_q(self, norm: float) -> float:
        n = max(0.0, min(1.0, float(norm)))
        return round(10.0 ** (n * 2.0 - 1.0), 2)

    def _load_selected_band_into_ui(self):
        b = self.bands[self._selected_band]
        self._syncing = True
        try:
            with blocked_handler(self.band_en_row, self._band_en_hid):
                self.band_en_row.set_active(bool(b.get("enabled", True)))
            b_type = int(b.get("type", 2))
            with blocked_handler(self.type_row, self._type_hid):
                self.type_row.set_selected(max(0, min(len(MK2_EQ_TYPES) - 1, b_type)))
            freq = int(b.get("freq_hz", 1000))
            with blocked_handler(self.freq_slider, self._freq_hid):
                self.freq_adj.set_value(self._freq_to_norm(freq) * 1000.0)
            self.freq_row.set_subtitle(f"{freq} Hz" if freq < 1000 else f"{freq / 1000.0:.2f} kHz")
            gain = float(b.get("gain_db", 0.0))
            with blocked_handler(self.gain_slider, self._gain_hid):
                self.gain_adj.set_value(gain)
            self.gain_row.set_subtitle(f"{gain:+.2f} dB")
            # High-Pass / Low-Pass / Notch do not use gain
            self.gain_slider.set_sensitive(b_type in (1, 2, 4))
            q_val = float(b.get("q", 1.0))
            with blocked_handler(self.q_slider, self._q_hid):
                self.q_adj.set_value(self._q_to_norm(q_val) * 1000.0)
            self.q_row.set_subtitle(f"{q_val:.2f}")
        finally:
            self._syncing = False
        self.canvas.queue_draw()

    def _on_band_tab_toggled(self, btn, idx: int):
        if btn.get_active():
            self._selected_band = idx
            self._load_selected_band_into_ui()

    def _on_master_toggled(self, switch, _param):
        self.eq_enabled = switch.get_active()
        self.canvas.queue_draw()
        self._schedule_hw_commit()

    def _on_preset_selected(self, dd, _param):
        idx = dd.get_selected()
        if idx <= 0 or idx >= len(self.preset_names):
            return
        name = self.preset_names[idx]
        preset = EQ_PRESETS.get(name)
        if preset:
            self.bands = [dict(b) for b in preset]
            if not self.eq_enabled and name != "Flat":
                self.eq_enabled = True
                with blocked_handler(self.master_switch, self._master_hid):
                    self.master_switch.set_active(True)
            self._load_selected_band_into_ui()
            self._schedule_hw_commit()
        dd.set_selected(0)

    def _on_band_param_changed(self, *_args):
        if self._syncing:
            return
        b = self.bands[self._selected_band]
        b["enabled"] = bool(self.band_en_row.get_active())
        b["type"] = int(self.type_row.get_selected())
        b["type_name"] = MK2_EQ_TYPES[b["type"]]
        b["freq_hz"] = self._norm_to_freq(self.freq_adj.get_value() / 1000.0)
        b["gain_db"] = round(self.gain_adj.get_value() * 4.0) / 4.0
        b["q"] = self._norm_to_q(self.q_adj.get_value() / 1000.0)

        freq = b["freq_hz"]
        self.freq_row.set_subtitle(f"{freq} Hz" if freq < 1000 else f"{freq / 1000.0:.2f} kHz")
        self.gain_row.set_subtitle(f"{b['gain_db']:+.2f} dB")
        self.gain_slider.set_sensitive(b["type"] in (1, 2, 4))
        self.q_row.set_subtitle(f"{b['q']:.2f}")
        self.canvas.queue_draw()
        self._schedule_hw_commit()

    def _schedule_hw_commit(self):
        if self._debounce_id is not None:
            GLib.source_remove(self._debounce_id)

        def _commit():
            self._debounce_id = None
            if self.input_idx == 0:
                self.hardware_mgr.set_hw_eq(enabled=self.eq_enabled, bands=self.bands)
            else:
                self.hardware_mgr.set_hw_eq(enabled=self.eq_enabled, bands=self.bands, input_idx=self.input_idx)
            if self.on_changed:
                self.on_changed()
            return False

        self._debounce_id = GLib.timeout_add(50, _commit)

    def _on_close_cleanup(self, _win):
        if self._debounce_id is not None:
            GLib.source_remove(self._debounce_id)
            self._debounce_id = None
        return False

    def _plot_rect(self, w: float, h: float):
        return 42.0, 14.0, max(10.0, w - 58.0), max(10.0, h - 38.0)

    def _band_xy(self, b: dict, px: float, py: float, pw: float, ph: float):
        nx = self._freq_to_norm(b.get("freq_hz", 1000))
        gain = float(b.get("gain_db", 0.0)) if int(b.get("type", 2)) in (1, 2, 4) else 0.0
        ny = (self.MAX_DB - gain) / (self.MAX_DB - self.MIN_DB)
        return px + nx * pw, py + ny * ph

    def _on_drag_begin(self, _gesture, x: float, y: float):
        self._drag_origin = (x, y)
        w = self.canvas.get_width()
        h = self.canvas.get_height()
        px, py, pw, ph = self._plot_rect(w, h)
        best_idx = None
        best_dist = 24.0
        for idx, b in enumerate(self.bands):
            bx, by = self._band_xy(b, px, py, pw, ph)
            dist = math.hypot(x - bx, y - by)
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx is not None:
            self._dragging_band = best_idx
            self._selected_band = best_idx
            self.band_buttons[best_idx].set_active(True)
            self._load_selected_band_into_ui()

    def _on_drag_update(self, _gesture, dx: float, dy: float):
        if self._dragging_band is None:
            return
        x = self._drag_origin[0] + dx
        y = self._drag_origin[1] + dy
        w = self.canvas.get_width()
        h = self.canvas.get_height()
        px, py, pw, ph = self._plot_rect(w, h)
        nx = max(0.0, min(1.0, (x - px) / pw))
        ny = max(0.0, min(1.0, (y - py) / ph))
        b = self.bands[self._dragging_band]
        b["freq_hz"] = self._norm_to_freq(nx)
        if int(b.get("type", 2)) in (1, 2, 4):
            raw_db = self.MAX_DB - ny * (self.MAX_DB - self.MIN_DB)
            b["gain_db"] = max(-12.0, min(12.0, round(raw_db * 4.0) / 4.0))
        self._load_selected_band_into_ui()
        self._schedule_hw_commit()

    def _on_drag_end(self, *_args):
        self._dragging_band = None

    def _draw_eq_curve(self, _area, cr, width, height):
        px, py, pw, ph = self._plot_rect(width, height)

        # Dark studio background
        cr.set_source_rgb(0.10, 0.10, 0.12)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        # Plot area subtle fill
        cr.set_source_rgb(0.13, 0.13, 0.16)
        cr.rectangle(px, py, pw, ph)
        cr.fill()

        # Horizontal dB grid lines
        cr.set_line_width(1.0)
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(10.0)
        for db in (-12, -6, 0, 6, 12):
            gy = py + ((self.MAX_DB - db) / (self.MAX_DB - self.MIN_DB)) * ph
            if db == 0:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.28)
            else:
                cr.set_source_rgba(1.0, 1.0, 1.0, 0.09)
            cr.move_to(px, gy)
            cr.line_to(px + pw, gy)
            cr.stroke()
            cr.set_source_rgba(0.78, 0.78, 0.84, 0.8)
            lbl = f"{db:+d}" if db != 0 else "0"
            cr.move_to(8, gy + 3.5)
            cr.show_text(lbl)

        # Vertical log frequency grid lines
        for freq, flbl in ((50, "50"), (100, "100"), (200, "200"), (500, "500"), (1000, "1k"), (2000, "2k"), (5000, "5k"), (10000, "10k"), (20000, "20k")):
            gx = px + self._freq_to_norm(freq) * pw
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.08)
            cr.move_to(gx, py)
            cr.line_to(gx, py + ph)
            cr.stroke()
            cr.set_source_rgba(0.75, 0.75, 0.82, 0.8)
            cr.move_to(gx - 10, py + ph + 15)
            cr.show_text(flbl)

        # Compute active band biquads
        active_coeffs = []
        for b in self.bands:
            if b.get("enabled", True):
                active_coeffs.append(_biquad_coeffs(int(b.get("type", 2)), b.get("freq_hz", 1000), b.get("gain_db", 0.0), b.get("q", 1.0)))

        # Draw composite response curve
        steps = max(120, int(pw // 2))
        y0 = py + (self.MAX_DB / (self.MAX_DB - self.MIN_DB)) * ph
        pts = []
        for i in range(steps + 1):
            norm = i / steps
            f = self.MIN_FREQ * ((self.MAX_FREQ / self.MIN_FREQ) ** norm)
            tot_db = sum(_biquad_mag_db(c, f) for c in active_coeffs)
            clamped = max(self.MIN_DB, min(self.MAX_DB, tot_db))
            x = px + norm * pw
            y = py + ((self.MAX_DB - clamped) / (self.MAX_DB - self.MIN_DB)) * ph
            pts.append((x, y))

        if pts:
            # Fill under curve
            cr.move_to(pts[0][0], y0)
            for x, y in pts:
                cr.line_to(x, y)
            cr.line_to(pts[-1][0], y0)
            cr.close_path()
            if self.eq_enabled:
                cr.set_source_rgba(0.68, 0.42, 1.0, 0.22)
            else:
                cr.set_source_rgba(0.55, 0.55, 0.62, 0.10)
            cr.fill()

            # Stroke curve
            cr.move_to(pts[0][0], pts[0][1])
            for x, y in pts[1:]:
                cr.line_to(x, y)
            cr.set_line_width(2.2)
            if self.eq_enabled:
                cr.set_source_rgba(0.76, 0.52, 1.0, 0.95)
            else:
                cr.set_source_rgba(0.60, 0.60, 0.68, 0.55)
            cr.stroke()

        # Draw draggable band nodes
        for idx, b in enumerate(self.bands):
            bx, by = self._band_xy(b, px, py, pw, ph)
            r, g, bl = BAND_COLORS[idx % len(BAND_COLORS)]
            is_sel = idx == self._selected_band
            is_on = bool(b.get("enabled", True)) and self.eq_enabled
            alpha = 0.95 if is_on else 0.40
            radius = 9.0 if is_sel else 7.0

            if is_sel:
                cr.set_source_rgba(r, g, bl, 0.30)
                cr.arc(bx, by, radius + 5.0, 0, 2.0 * math.pi)
                cr.fill()

            cr.set_source_rgba(r, g, bl, alpha)
            cr.arc(bx, by, radius, 0, 2.0 * math.pi)
            cr.fill()

            cr.set_source_rgba(0.08, 0.08, 0.10, 0.95)
            cr.set_font_size(9.5)
            cr.move_to(bx - 3.0, by + 3.5)
            cr.show_text(str(idx + 1))
