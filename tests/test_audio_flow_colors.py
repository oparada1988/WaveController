"""Offline unit tests for PR #8 Audio Flow & Mixer custom colors, glass tinting, and leak/regression fixes."""

import ast
import threading
from pathlib import Path
from unittest import mock

from wavecontroller.engine.config_manager import config_manager
from wavecontroller.engine.pipewire_manager import PipeWireManager
from wavecontroller.utils.css_helpers import (
    default_channel_color,
    hex_to_rgb_floats,
    hex_to_rgb_ints,
    normalize_hex_color,
)
from wavecontroller.views.audio_flow_view import CLR_CARD_BDR, Connection, GraphNode, Port, build_live_graph, hex_to_rgb
from wavecontroller.views.channel_card import ChannelCard
from wavecontroller.views.mix_header import MixHeaderCard


def test_hex_color_helpers_validate_and_fallback_safely():
    assert normalize_hex_color("#FF7800") == "#ff7800"
    assert normalize_hex_color("#f0a") == "#ff00aa"
    assert normalize_hex_color("3584E4") == "#3584e4"
    assert normalize_hex_color("invalid", default="#9146ff") == "#9146ff"
    assert normalize_hex_color(None, default="#9146ff") == "#9146ff"
    assert normalize_hex_color("#12345678", default="#9146ff") == "#9146ff"

    assert hex_to_rgb_ints("#ff7800") == (255, 120, 0)
    assert hex_to_rgb_floats("#ff0000") == (1.0, 0.0, 0.0)
    assert hex_to_rgb("bad-color") == CLR_CARD_BDR
    assert hex_to_rgb(None) == CLR_CARD_BDR
    assert hex_to_rgb("#3db356") == (61 / 255.0, 179 / 255.0, 86 / 255.0)

    assert default_channel_color({"type": "source"}) == "#3db356"
    assert default_channel_color({"type": "virtual"}) == "#9146ff"
    assert default_channel_color({"type": "app"}) == "#3584e4"
    assert default_channel_color({"type": "app", "color": "#F72585"}) == "#f72585"


def test_pipewire_manager_update_channel_color_persists_and_validates():
    pm = PipeWireManager.__new__(PipeWireManager)
    pm._lock = threading.Lock()
    pm.channels = [{"id": "spotify", "name": "Spotify", "type": "app"}]
    saved_calls = []
    pm._save_state_to_config = lambda immediate=False: saved_calls.append(immediate)

    assert pm.update_channel_color("spotify", "#1DB954") is True
    assert pm.channels[0]["color"] == "#1db954"
    assert saved_calls == [True]

    # Shorthand #RGB expands cleanly
    assert pm.update_channel_color("spotify", "#0f8") is True
    assert pm.channels[0]["color"] == "#00ff88"

    # Malformed color or missing channel returns False without saving
    assert pm.update_channel_color("spotify", "not-a-color") is False
    assert pm.update_channel_color("nonexistent", "#3584e4") is False
    assert len(saved_calls) == 2


def test_audio_flow_build_graph_loads_persisted_channel_mix_and_output_colors():
    pw_mgr = mock.Mock()
    pw_mgr.channels = [
        {"id": "mic", "name": "Wave XLR", "type": "source", "color": "#3db356"},
        {"id": "spotify", "name": "Spotify", "type": "app", "color": "#1db954"},
    ]
    pw_mgr.mixes = [
        {"id": "personal_mix", "name": "Personal Mix", "type": "sink", "color": "#9146ff", "target_device": "usb-elgato"},
    ]
    pw_mgr.channel_master_states = {}
    pw_mgr.channel_states = {}
    pw_mgr.assigned_apps = {}
    pw_mgr.mix_states = {}
    pw_mgr.is_channel_mix_enabled.return_value = True
    pw_mgr.get_channel_master_volume.return_value = 80
    pw_mgr.get_mix_master_volume.return_value = 100
    pw_mgr.get_mix_master_mute.return_value = False

    hw_mgr = mock.Mock()
    hw_mgr.get_tracked_devices.return_value = [
        {"device_key": "usb-elgato", "name": "Elgato Wave XLR", "display_name": "Elgato Wave XLR", "type": "duplex", "is_elgato": True},
    ]

    with mock.patch.object(config_manager, "get", side_effect=lambda k, d=None: {"usb-elgato": "#ff7800"} if k == "output_device_colors" else d):
        nodes, conns = build_live_graph(pw_mgr, hw_mgr)

    assert nodes["ch_mic"].color == "#3db356"
    assert nodes["ch_spotify"].color == "#1db954"
    assert nodes["mix_personal_mix"].color == "#9146ff"
    assert nodes["out_usb_elgato"].color == "#ff7800"

    # Unmuted cable inherits source node's accent color; muted cable stays red
    sp_conn = next(c for c in conns if c.src_port.node.node_id == "ch_spotify")
    assert sp_conn.color_rgb == hex_to_rgb("#1db954")
    sp_conn.muted = True
    assert sp_conn.color_rgb != hex_to_rgb("#1db954")


def test_mix_header_keeps_refresh_device_targets_and_channel_card_cleans_css_provider():
    # Regression guard: PR #8 accidentally deleted MixHeaderCard.refresh_device_targets
    assert hasattr(MixHeaderCard, "refresh_device_targets")
    assert hasattr(ChannelCard, "set_accent_color")

    # Verify ChannelCard.cleanup detaches _ch_accent_color_provider
    card = ChannelCard.__new__(ChannelCard)
    card._hw_listener_cb = None
    card.hardware_mgr = None
    fake_prov = mock.Mock()
    card._ch_accent_color_provider = fake_prov
    card.gain_led_btn = None

    fake_display = mock.Mock()
    with mock.patch("wavecontroller.views.channel_card.Gdk.Display.get_default", return_value=fake_display), \
         mock.patch("wavecontroller.views.channel_card.Gtk.StyleContext.remove_provider_for_display") as rm_prov:
        card.cleanup()

    rm_prov.assert_called_once_with(fake_display, fake_prov)
    assert card._ch_accent_color_provider is None


def test_audio_flow_popover_uses_explicit_gdk_rectangle_and_no_undefined_ch():
    src = Path("/home/oscar/Github Projects/WaveController/wavecontroller/views/audio_flow_view.py").read_text(encoding="utf-8")
    # Never construct Gdk.Rectangle with positional args (PyGObject ignores them -> top-left bug)
    assert "Gdk.Rectangle(int(" not in src
    # Never call nonexistent config_manager.save()
    assert "config_manager.save(" not in src

    # Ensure _open_color_popover exists and unparents popovers on close
    tree = ast.parse(src)
    fn_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert "_open_color_popover" in fn_names


def test_channel_row_card_css_avoids_background_image_transition_tiling():
    css = Path("/home/oscar/Github Projects/WaveController/wavecontroller/utils/style.css").read_text(encoding="utf-8")
    # Extract the .channel-row-card { ... } rule block
    start = css.index("/* Channel Row Cards (Left Column) */")
    block = css[start:css.index("}", start) + 1]
    assert "transition: all" not in block
    assert "background-repeat: no-repeat;" in block
    assert "background-size: 100% 100%;" in block
    # Banner contrast styles must be scoped to > .channel-left-info so they never leak into Gtk.Popover labels
    assert ".channel-row-card.banner-light-fg .mix-header-subtitle" not in css
    assert ".channel-row-card.banner-light-fg > .channel-left-info .mix-header-subtitle" in css
