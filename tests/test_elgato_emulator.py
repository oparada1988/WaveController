"""
Offline end-to-end tests for the Standalone Elgato Hardware Emulator
(`tools/elgato_emulator`) and the Bluetooth HFP autoswitch coordination fix.

Runs real WaveController USB drivers (`ElgatoWaveDevice`, `ElgatoWaveFxMk2Device`,
`ElgatoManager`) against the Unix-socket register simulator across ALL 9 Elgato models
without touching real USB hardware, live PipeWire, or `~/.config/WaveController`.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.elgato_emulator.protocol_sim import ElgatoProtocolSimulator
from tools.elgato_emulator.server import ElgatoEmulatorServer
from wavecontroller.engine.elgato_wave import (
    ELGATO_PROFILES,
    ElgatoManager,
)
from wavecontroller.engine.metering import capture_driver
from wavecontroller.engine import usb_hardware as uh
from wavecontroller.utils.pipewire_utils import safe_pw_dump


def test_capture_driver_passes_target_for_bluez_input_sources():
    captured_cmd = []

    def fake_popen(cmd, **kwargs):
        captured_cmd.extend(cmd)
        proc = mock.Mock()
        proc.stdout = mock.Mock()
        proc.stdout.fileno.return_value = 99
        proc.stderr = None
        return proc

    with mock.patch("wavecontroller.engine.metering.capture_driver.subprocess.Popen", side_effect=fake_popen), \
         mock.patch("wavecontroller.engine.metering.capture_driver.fcntl.fcntl", return_value=0):
        proc = capture_driver.open_pw_record(
            "wave_meter_bluez_test",
            target="bluez_input.00:A4:1C:17:2D:6B",
            channels=1,
            is_sink=False,
        )
    assert proc is not None
    assert "--target" in captured_cmd
    idx = captured_cmd.index("--target")
    assert captured_cmd[idx + 1] == "bluez_input.00:A4:1C:17:2D:6B"
    assert "--channels=1" in captured_cmd


def test_bluetooth_hfp_switch_coordinates_capture_before_wpctl_and_releases_before_a2dp():
    mgr = uh.USBHardwareManager()
    bt_key = "bluez_card.00_A4_1C_17_2D_6B"
    events = []

    pw_mgr = mock.Mock()
    pw_mgr._notify_peak_monitor_refresh.side_effect = lambda: events.append(
        ("refresh_pm", mgr.is_bluetooth_hfp_active(bt_key))
    )
    mgr.pipewire_mgr = pw_mgr

    card_rec = {
        "device_id": 282,
        "device_key": bt_key,
        "is_bluetooth": True,
        "is_elgato": False,
        "active_profile": {"index": 131076, "name": "a2dp-sink"},
        "profiles": [
            {"index": 131076, "name": "a2dp-sink", "description": "A2DP AAC"},
            {"index": 196865, "name": "headset-head-unit", "description": "HFP MSBC"},
        ],
    }

    def fake_wpctl(args, **kwargs):
        events.append(("wpctl", list(args), mgr.is_bluetooth_hfp_active(bt_key)))
        if args == ["set-profile", "282", "196865"]:
            card_rec["active_profile"] = {"index": 196865, "name": "headset-head-unit"}
        elif args == ["set-profile", "282", "131076"]:
            card_rec["active_profile"] = {"index": 131076, "name": "a2dp-sink"}
        return True, ""

    mgr.discovered_devices = {bt_key: card_rec}
    with mock.patch.object(mgr, "_find_card_record", return_value=card_rec), \
         mock.patch.object(mgr, "detect_connected_hardware"), \
         mock.patch.object(mgr, "_query_live_card_profile", side_effect=lambda _cid: (dict(card_rec["active_profile"]), list(card_rec["profiles"]))), \
         mock.patch.object(mgr, "_run_wpctl", side_effect=fake_wpctl), \
         mock.patch("wavecontroller.engine.usb_hardware.time.sleep"):
        # 1. Switch A2DP -> HFP: is_bluetooth_hfp_active MUST be True at refresh_pm BEFORE wpctl set-profile
        assert mgr.set_device_profile(bt_key, 196865) is True
        assert events[0] == ("refresh_pm", True)
        assert events[1] == ("wpctl", ["set-profile", "282", "196865"], True)
        assert mgr.is_bluetooth_hfp_active(bt_key) is True

        # 2. Return HFP -> A2DP: is_bluetooth_hfp_active MUST already be False at refresh_pm BEFORE wpctl set-profile
        # (even though card_rec["active_profile"] is still "headset-head-unit" until wpctl runs!)
        events.clear()
        assert mgr.set_device_profile(bt_key, 131076) is True
        assert events[0] == ("refresh_pm", False)
        assert events[1] == ("wpctl", ["set-profile", "282", "131076"], False)
        assert mgr.is_bluetooth_hfp_active(bt_key) is False


def test_elgato_emulator_round_trip_across_all_nine_models():
    """
    Tests every single Elgato model in ELGATO_PROFILES over the real Unix-socket
    protocol simulator using WaveController's real ElgatoManager & device drivers.
    """
    with tempfile.TemporaryDirectory(prefix="wc-emu-test-") as tmpdir:
        sock_path = os.path.join(tmpdir, "emu.sock")
        sim = ElgatoProtocolSimulator(profile_key="xlr_dock_mk2")
        srv = ElgatoEmulatorServer(sim, sock_path=sock_path)
        srv.start()
        try:
            env = {
                "WAVECONTROLLER_EMU_SOCK": sock_path,
                "WAVECONTROLLER_EMU_SANDBOX": "1",
            }
            with mock.patch.dict(os.environ, env):
                for profile in ELGATO_PROFILES:
                    assert sim.select_model(profile.key) is True
                    mgr = ElgatoManager()
                    # Avoid spawning background 40Hz threads in tight unit tests
                    mgr._start_sync_loop = lambda: None
                    dev = mgr.detect_device()
                    assert dev is not None, f"Failed to detect emulated {profile.display_name}"
                    assert dev.profile.key == profile.key
                    assert dev.is_connected() is True

                    # Test Gain read/write within model range
                    target_gain = min(26, int(profile.gain_max_db))
                    dev.set_gain_db(target_gain)
                    st = dev.get_all_state()
                    assert st["connected"] is True
                    assert int(round(st["gain_db"])) == target_gain

                    # Test Headphone volume read/write
                    dev.set_headphone_volume_pct(55)
                    st = dev.get_all_state()
                    assert abs(st["hp_volume_pct"] - 55) <= 2

                    # Test MK.2 onboard Wave FX DSP & Wave:3 MK.2 low-cut bit
                    if profile.protocol == "mk2_wavefx":
                        dev.set_expander(True)
                        dev.set_compressor(True)
                        dev.set_voice_tune(True)
                        dev.set_voice_tune_strength(65)
                        dev.set_low_cut("80Hz")
                        st2 = dev.get_all_state()
                        assert st2["expander"] is True
                        assert st2["compressor"] is True
                        assert st2["voice_tune"] is True
                        assert st2["voice_tune_strength"] == 65
                        assert st2["low_cut"] == "80Hz"
                        if profile.key == "wave3_mk2":
                            assert st2["phantom_power"] is False
                            assert st2["low_impedance"] is False
                    elif profile.off_phantom is not None:
                        dev.set_phantom_power(True)
                        assert dev.get_all_state()["phantom_power"] is True

                    # Verify sandboxed safe_pw_dump() exposes matching virtual PipeWire card & nodes
                    pw_objs = safe_pw_dump(force_refresh=True)
                    expected_nodes = 1 + max(1, len(profile.input_bus_labels)) + max(1, len(profile.output_bus_labels))
                    assert len(pw_objs) == expected_nodes
                    card_props = pw_objs[0]["info"]["props"]
                    assert card_props["device.product.id"] == f"0x{profile.pid:04x}"

                    dev.disconnect()
        finally:
            srv.stop()


def test_elgato_emulator_fw_legacy_probe_unplug_and_fixture_round_trip():
    with tempfile.TemporaryDirectory(prefix="wc-emu-test2-") as tmpdir:
        sock_path = os.path.join(tmpdir, "emu.sock")
        # Legacy FW 1.0.0 uses wIndex=0x0103 and legacy ClipGuard bit 0x04
        sim = ElgatoProtocolSimulator(profile_key="wave_xlr_mk2", fw_version="1.0.0")
        srv = ElgatoEmulatorServer(sim, sock_path=sock_path)
        srv.start()
        try:
            env = {
                "WAVECONTROLLER_EMU_SOCK": sock_path,
                "WAVECONTROLLER_EMU_SANDBOX": "1",
            }
            with mock.patch.dict(os.environ, env):
                mgr = ElgatoManager()
                mgr._start_sync_loop = lambda: None
                dev = mgr.detect_device()
                assert dev is not None
                assert dev._active_windex == 0x0103
                assert dev._limiter_mode is False
                dev.set_gain_db(62)
                dev.set_clipguard(False)
                assert dev.get_all_state()["clipguard"] is False

                # Fixture export & reload reproduces exact state
                snap = sim.export_fixture()
                sim.set_control("gain_db", 10)
                assert sim.get_decoded_state()["gain_db"] == 10
                assert sim.load_fixture(snap) is True
                assert sim.get_decoded_state()["gain_db"] == 62

                # Unplugging USB causes live transfer error & disconnects cleanly
                sim.set_plugged(False)
                assert safe_pw_dump(force_refresh=True) == []
                assert dev.get_all_state()["connected"] is False
                assert dev.is_connected() is False

                # Replugging MK.2 retains flash gain (62 dB)!
                sim.set_plugged(True)
                dev2 = mgr.detect_device()
                assert dev2 is not None
                assert int(round(dev2.get_all_state()["gain_db"])) == 62
                dev2.disconnect()

                # Gen 1 (mk1) fixture export & reload round-trip
                sim.select_model("wave3")
                sim.set_control("gain_db", 31)
                snap_g1 = sim.export_fixture()
                sim.set_control("gain_db", 5)
                assert sim.load_fixture(snap_g1) is True
                assert int(round(sim.get_decoded_state()["gain_db"])) == 31
        finally:
            srv.stop()


def test_real_world_specs_hero_artwork_and_wave_xlr_pro_multi_endpoints():
    from wavecontroller.engine.elgato_wave import PROFILE_WAVE_NEO, PROFILE_WAVE_XLR_PRO
    from wavecontroller.views.device_settings import mix_routes_to_device

    # 1. Every Elgato profile + Wave Go + Corsair Voxara has its dedicated hero PNG on disk
    icons_dir = REPO_ROOT / "assets" / "icons"
    for prof in ELGATO_PROFILES:
        assert (icons_dir / prof.icon_name).is_file(), f"Missing hero PNG for {prof.key}: {prof.icon_name}"
    assert (icons_dir / "ElgatoWaveGo.png").is_file()
    assert (icons_dir / "CorsairVoxara.png").is_file()

    # 2. Wave Neo spec accuracy: no Monitor Mix, no Clipguard, no Low-Cut, 30 dB max
    neo_caps = PROFILE_WAVE_NEO.capabilities
    assert neo_caps["gain_max_db"] == 30.0
    assert neo_caps["has_monitor_mix"] is False
    assert neo_caps["has_clipguard"] is False
    assert neo_caps["has_low_cut"] is False
    assert neo_caps["has_phantom"] is False

    # 3. Wave XLR Pro spec accuracy: MK.2 Wave FX + 4 inputs + 4 outputs
    pro_caps = PROFILE_WAVE_XLR_PRO.capabilities
    assert PROFILE_WAVE_XLR_PRO.protocol == "mk2_wavefx"
    assert pro_caps["has_wave_fx_dsp"] is True
    assert pro_caps["input_channels"] == 2
    assert pro_caps["output_channels"] == 4
    assert len(pro_caps["input_bus_labels"]) == 4
    assert len(pro_caps["output_bus_labels"]) == 4

    # 4. Multi-endpoint expansion in USBHardwareManager for Wave XLR Pro (4 in / 4 out)
    sim = ElgatoProtocolSimulator(profile_key="wave_xlr_pro")
    dump_objs = sim.get_pw_dump_objects()
    bus_id = sim.get_device_bus_id()

    mgr = uh.USBHardwareManager()
    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=dump_objs), \
         mock.patch.object(uh.config_manager, "get", side_effect=lambda k, d=None: [bus_id] if k == "tracked_devices" else ({} if "meta" in k or "alias" in k or "icon" in k or "mix" in k else d)), \
         mock.patch.object(uh.config_manager, "set"):
        in_eps = mgr.get_tracked_input_endpoints()
        out_eps = mgr.get_tracked_output_endpoints()

        assert len(in_eps) == 4
        assert len(out_eps) == 4
        assert all(ep["is_multi"] is True for ep in in_eps)
        assert all(ep["is_multi"] is True for ep in out_eps)
        assert any("Microphone 1" in ep["display_name"] for ep in in_eps)
        assert any("Microphone 2" in ep["display_name"] for ep in in_eps)
        assert any("Line Input" in ep["display_name"] for ep in in_eps)
        assert any("Aux Input" in ep["display_name"] for ep in in_eps)
        assert any("Headphone 1" in ep["display_name"] for ep in out_eps)
        assert any("Headphone 2" in ep["display_name"] for ep in out_eps)
        assert any("Line Output" in ep["display_name"] for ep in out_eps)
        assert any("Aux Output" in ep["display_name"] for ep in out_eps)

        # Verify Routed Output Mixes strictly isolates Headphone 1 vs Headphone 2
        hp1 = out_eps[0]["endpoint_key"]
        hp2 = out_eps[1]["endpoint_key"]
        mix_hp2 = {"id": "guest_mix", "type": "sink", "target_device": hp2}
        assert mix_routes_to_device(mix_hp2, bus_id, mgr, endpoint_key=hp1, is_primary_endpoint=True) == (False, False)
        assert mix_routes_to_device(mix_hp2, bus_id, mgr, endpoint_key=hp2, is_primary_endpoint=False) == (True, False)


def test_compact_bus_labels_subtitles_and_personal_mix_formatting():
    import json
    from tools.elgato_emulator.app import build_sandbox_config
    from wavecontroller.engine.pipewire_manager import PipeWireManager
    from wavecontroller.views.channel_card import ChannelCard
    from wavecontroller.views.mix_header import MixHeaderCard

    # 1. Compact label mapping for Wave XLR Pro + generic studio interfaces
    assert uh.compact_bus_label("Microphone 1 (XLR)") == "Input 1"
    assert uh.compact_bus_label("Microphone 2 (XLR)") == "Input 2"
    assert uh.compact_bus_label("Line Input (3.5mm)") == "Line In"
    assert uh.compact_bus_label("Aux Input (USB-C)") == "Aux In"
    assert uh.compact_bus_label("Headphone 1") == "HP 1"
    assert uh.compact_bus_label("Headphone 2") == "HP 2"
    assert uh.compact_bus_label("Line Output (3.5mm)") == "Line Out"
    assert uh.compact_bus_label("Aux Output (USB-C)") == "Aux Out"
    assert uh.compact_bus_label("Analog Input 1 (TRS)") == "Analog Input 1"

    # 2. Multi-endpoint metadata carries card_name + compact_label
    sim = ElgatoProtocolSimulator(profile_key="wave_xlr_pro")
    dump_objs = sim.get_pw_dump_objects()
    bus_id = sim.get_device_bus_id()

    mgr = uh.USBHardwareManager()
    with mock.patch("wavecontroller.engine.usb_hardware.safe_pw_dump", return_value=dump_objs), \
         mock.patch.object(uh.config_manager, "get", side_effect=lambda k, d=None: [bus_id] if k == "tracked_devices" else ({} if "meta" in k or "alias" in k or "icon" in k or "mix" in k else d)), \
         mock.patch.object(uh.config_manager, "set"):
        in_eps = mgr.get_tracked_input_endpoints()
        out_eps = mgr.get_tracked_output_endpoints()

        assert in_eps[0]["compact_label"] == "Input 1"
        assert set(ep["compact_label"] for ep in in_eps) == {"Input 1", "Input 2", "Line In", "Aux In"}
        assert all(ep["card_name"] == "Elgato Wave XLR Pro" for ep in in_eps)
        assert out_eps[0]["compact_label"] == "HP 1"
        assert set(ep["compact_label"] for ep in out_eps) == {"HP 1", "HP 2", "Line Out", "Aux Out"}
        assert set(MixHeaderCard._format_output_endpoint_subtitle(ep) for ep in out_eps) == {
            "Wave XLR Pro • HP 1",
            "Wave XLR Pro • HP 2",
            "Wave XLR Pro • Line Out",
            "Wave XLR Pro • Aux Out",
        }

    # 3. ChannelCard title/subtitle resolution handles explicit subtitle AND legacy "Card — Bus" names
    from types import SimpleNamespace
    stub_card = SimpleNamespace(is_mic_channel=True, channel_info={"name": "Elgato Wave XLR Pro", "subtitle": "Input 1"})
    assert ChannelCard._resolve_title_and_bus_subtitle(stub_card) == ("Elgato Wave XLR Pro", "Input 1")
    stub_card.channel_info = {"name": "Elgato Wave XLR Pro — Line Input (3.5mm)"}
    assert ChannelCard._resolve_title_and_bus_subtitle(stub_card) == ("Elgato Wave XLR Pro", "Line In")
    stub_card.channel_info = {"name": "Elgato XLR Dock MK.2"}
    assert ChannelCard._resolve_title_and_bus_subtitle(stub_card) == ("Elgato XLR Dock MK.2", "")

    # 3. Sandbox config seeds compact title + "Input 1" subtitle + "Wave XLR Pro • HP 1"
    with tempfile.TemporaryDirectory() as tmpdir:
        cfg_file = build_sandbox_config(sim, tmpdir)
        cfg = json.loads(Path(cfg_file).read_text(encoding="utf-8"))
        assert cfg["channels"][0]["name"] == "Elgato Wave XLR Pro"
        assert cfg["channels"][0]["subtitle"] == "Input 1"
        assert cfg["mixes"][0]["subtitle"] == "Wave XLR Pro • HP 1"

    # 4. PipeWireManager.add_channel generates unique IDs and persists subtitle
    pwm = object.__new__(PipeWireManager)
    pwm._lock = __import__("threading").RLock()
    pwm.channels = [{"id": "mic", "name": "Elgato Wave XLR Pro", "subtitle": "Input 1", "type": "source"}]
    pwm.mixes = [{"id": "personal_mix", "name": "Personal Mix", "type": "sink"}]
    pwm.channel_master_states = {"mic": {"volume": 80, "muted": False}}
    pwm.channel_states = {"mic": {"personal_mix": {"volume": 80, "muted": False, "linked": True, "enabled": True}}}
    pwm.assigned_apps = {"mic": ["alsa_input.usb-Elgato_Wave_XLR_Pro.mic-1"]}
    pwm._volume_queue = {}
    pwm._volume_event = __import__("threading").Event()
    pwm._save_state_to_config = mock.Mock()
    pwm.resolve_icon_for_app = mock.Mock(return_value="elgato-wave-xlr-pro-symbolic")
    pwm._publish_wireplumber_route_guard = mock.Mock()
    pwm._bind_app_to_wireplumber_target = mock.Mock()
    pwm._ensure_virtual_mix_nodes = mock.Mock()
    pwm._refresh_node_cache = mock.Mock()
    pwm._sync_channel_audio_routing = mock.Mock()
    pwm._notify_peak_monitor_refresh = mock.Mock()

    with mock.patch("wavecontroller.engine.pipewire_manager.threading.Thread") as mock_thread:
        ch2 = pwm.add_channel(
            "Elgato Wave XLR Pro",
            icon="elgato-wave-xlr-pro-symbolic",
            ch_type="source",
            assigned_apps=["alsa_input.usb-Elgato_Wave_XLR_Pro.mic-2"],
            subtitle="Input 2",
        )
        ch3 = pwm.add_channel(
            "Elgato Wave XLR Pro",
            icon="elgato-wave-xlr-pro-symbolic",
            ch_type="source",
            assigned_apps=["alsa_input.usb-Elgato_Wave_XLR_Pro.line-in"],
            subtitle="Line In",
        )
        assert mock_thread.call_count == 2
        assert ch2["id"] == "elgato_wave_xlr_pro_input_2"
        assert ch2["name"] == "Elgato Wave XLR Pro"
        assert ch2["subtitle"] == "Input 2"
        assert ch3["id"] == "elgato_wave_xlr_pro_line_in"
        assert ch3["subtitle"] == "Line In"


def test_wave_xlr_pro_per_input_phantom_power_gain_and_dsp_isolation():
    """Verifies Wave XLR Pro Input 1 & Input 2 have completely independent 48V, Gain, and Wave FX DSP."""
    from wavecontroller.engine import elgato_wave as ew
    # 1. Input index resolver accurately separates XLR Input 1, XLR Input 2, and non-XLR Line/Aux buses
    assert uh.USBHardwareManager.resolve_elgato_input_index(subtitle="Input 1") == 0
    assert uh.USBHardwareManager.resolve_elgato_input_index(hint="Elgato Wave XLR Pro — Microphone 1 (XLR)") == 0
    assert uh.USBHardwareManager.resolve_elgato_input_index(subtitle="Input 2") == 1
    assert uh.USBHardwareManager.resolve_elgato_input_index(hint="Elgato Wave XLR Pro — Microphone 2 (XLR)") == 1
    assert uh.USBHardwareManager.resolve_elgato_input_index(subtitle="Line In") is None
    assert uh.USBHardwareManager.resolve_elgato_input_index(hint="Elgato Wave XLR Pro — Line Input (3.5mm)") is None
    assert uh.USBHardwareManager.resolve_elgato_input_index(subtitle="Aux In") is None
    assert uh.USBHardwareManager.resolve_elgato_input_index(
        assigned_apps=["alsa_input.usb-Elgato_Wave_XLR_Pro.aux_input__usb_c"]
    ) is None

    # 2. Full register-level roundtrip via Unix RPC socket + ElgatoWaveFxMk2Device
    with tempfile.TemporaryDirectory() as tmpdir:
        sock = os.path.join(tmpdir, "emu-pro-ch.sock")
        sim = ElgatoProtocolSimulator(profile_key="wave_xlr_pro", fw_version="1.0.15")
        srv = ElgatoEmulatorServer(sim, sock_path=sock)
        srv.start()
        try:
            with mock.patch.dict(os.environ, {"WAVECONTROLLER_EMU_SOCK": sock}):
                dev = ew.ElgatoWaveFxMk2Device(ew.PROFILE_WAVE_XLR_PRO)
                assert dev.connect() is True

                # Toggle 48V on Input 1 ONLY -> Input 2 stays False
                dev.set_phantom_power(True, input_idx=0)
                st = dev.get_all_state()
                assert st["phantom_power"] is True
                assert st["input_channels"][0]["phantom_power"] is True
                assert st["input_channels"][1]["phantom_power"] is False

                # Flip: Input 1 OFF, Input 2 ON
                dev.set_phantom_power(False, input_idx=0)
                dev.set_phantom_power(True, input_idx=1)
                dev.set_gain_db(68, input_idx=0)
                dev.set_gain_db(24, input_idx=1)
                dev.set_expander(True, input_idx=1)
                dev.set_clipguard(False, input_idx=1)

                st2 = dev.get_all_state()
                assert st2["phantom_power"] is False
                assert st2["input_channels"][0]["phantom_power"] is False
                assert st2["input_channels"][1]["phantom_power"] is True
                assert st2["input_channels"][0]["gain_db"] == 68.0
                assert st2["input_channels"][1]["gain_db"] == 24.0
                assert st2["input_channels"][0]["expander"] is False
                assert st2["input_channels"][1]["expander"] is True
                assert st2["input_channels"][0]["clipguard"] is True
                assert st2["input_channels"][1]["clipguard"] is False

                # 3. USBHardwareManager per-input API isolation
                mgr = uh.USBHardwareManager()
                mgr.device_type = "elgato"
                mgr.device_name = "Elgato Wave XLR Pro"
                with mock.patch.object(uh.elgato_manager, "get_device", return_value=dev), \
                     mock.patch.object(uh.config_manager, "set"):
                    mgr.set_phantom_power(False, input_idx=0)
                    mgr.set_phantom_power(True, input_idx=1)
                    assert mgr.get_phantom_power(0) is False
                    assert mgr.phantom_power_48v is False
                    assert mgr.get_phantom_power(1) is True

                    mgr.set_gain(55, source_id_or_key="Elgato Wave XLR Pro", input_idx=0)
                    mgr.set_gain(18, source_id_or_key="Elgato Wave XLR Pro", input_idx=1)
                    assert mgr.get_gain_db(0) == 55
                    assert mgr.hardware_gain_db == 55
                    assert mgr.get_gain_db(1) == 18

                    mgr.set_compressor(True, input_idx=1)
                    assert "Compressor" not in mgr.get_active_wave_fx_names(0)
                    assert "Compressor" in mgr.get_active_wave_fx_names(1)

                    # 4. Per-input dynamics parameters & 4-Band EQ isolation
                    mgr.set_low_cut("80Hz", input_idx=0)
                    mgr.set_low_cut("Off", input_idx=1)
                    assert mgr.get_input_channel_state(0)["low_cut"] == "80Hz"
                    assert mgr.get_input_channel_state(1)["low_cut"] == "Off"

                    mgr.set_voice_tune(False, input_idx=0)
                    mgr.set_voice_tune(True, input_idx=1)
                    mgr.set_voice_tune_strength(72, input_idx=1)
                    assert mgr.get_input_channel_state(0)["voice_tune"] is False
                    assert mgr.get_input_channel_state(1)["voice_tune"] is True
                    assert mgr.get_input_channel_state(1)["voice_tune_strength"] == 72

                    mgr.set_hw_expander_params({"threshold_db": -44}, input_idx=0)
                    mgr.set_hw_expander_params({"threshold_db": -30}, input_idx=1)
                    mgr.set_hw_compressor_params({"makeup_db": 6}, input_idx=0)
                    mgr.set_hw_compressor_params({"makeup_db": 14}, input_idx=1)
                    assert mgr.get_input_channel_state(0)["hw_expander_params"]["threshold_db"] == -44
                    assert mgr.get_input_channel_state(1)["hw_expander_params"]["threshold_db"] == -30
                    assert mgr.get_input_channel_state(0)["hw_compressor_params"]["makeup_db"] == 6
                    assert mgr.get_input_channel_state(1)["hw_compressor_params"]["makeup_db"] == 14

                    mgr.set_hw_eq(enabled=False, input_idx=0)
                    ch2_bands = [
                        {"index": 0, "enabled": True, "type": 0, "gain_db": 0.0, "freq_hz": 90, "q": 0.70},
                        {"index": 1, "enabled": True, "type": 2, "gain_db": 4.5, "freq_hz": 250, "q": 1.10},
                        {"index": 2, "enabled": True, "type": 2, "gain_db": -2.0, "freq_hz": 1200, "q": 1.00},
                        {"index": 3, "enabled": True, "type": 4, "gain_db": 3.0, "freq_hz": 9000, "q": 0.70},
                    ]
                    mgr.set_hw_eq(enabled=True, bands=ch2_bands, input_idx=1)
                    assert mgr.get_input_channel_state(0)["hw_eq_enabled"] is False
                    assert mgr.get_input_channel_state(1)["hw_eq_enabled"] is True
                    assert mgr.get_input_channel_state(1)["hw_eq_bands"][1]["gain_db"] == 4.5
                    # Verify register roundtrip on the simulated hardware banks too
                    hw_st = dev.get_all_state()
                    assert hw_st["input_channels"][0]["hw_eq_enabled"] is False
                    assert hw_st["input_channels"][1]["hw_eq_enabled"] is True
                    assert hw_st["input_channels"][1]["voice_tune_strength"] == 72
                    assert hw_st["input_channels"][1]["hw_expander_params"]["threshold_db"] == -30
                    assert hw_st["input_channels"][1]["hw_compressor_params"]["makeup_db"] == 14

                    # 5. FXSidebar resolves Input 1 -> 0, Input 2 -> 1, and Line In / Aux In -> None (no HW FX)
                    from types import SimpleNamespace
                    from wavecontroller.views.fx_sidebar import FXSidebar

                    dummy_pw = SimpleNamespace(get_assigned_apps=lambda cid: {
                        "mic": ["alsa_input.usb-Elgato_Wave_XLR_Pro.microphone_1__xlr"],
                        "elgato_wave_xlr_pro_input_2": ["alsa_input.usb-Elgato_Wave_XLR_Pro.microphone_2__xlr"],
                        "elgato_wave_xlr_pro_line_in": ["alsa_input.usb-Elgato_Wave_XLR_Pro.line_input__3_5mm"],
                        "elgato_wave_xlr_pro_aux_in": ["alsa_input.usb-Elgato_Wave_XLR_Pro.aux_input__usb_c"],
                    }.get(cid, []))
                    sb = SimpleNamespace(hardware_mgr=mgr, pipewire_mgr=dummy_pw, channel_info=None)

                    sb.channel_info = {"id": "mic", "name": "Elgato Wave XLR Pro", "subtitle": "Input 1", "type": "source"}
                    assert FXSidebar._resolve_wave_fx_input_index(sb) == 0

                    sb.channel_info = {"id": "elgato_wave_xlr_pro_input_2", "name": "Elgato Wave XLR Pro", "subtitle": "Input 2", "type": "source"}
                    assert FXSidebar._resolve_wave_fx_input_index(sb) == 1

                    sb.channel_info = {"id": "elgato_wave_xlr_pro_line_in", "name": "Elgato Wave XLR Pro", "subtitle": "Line In", "type": "source"}
                    assert FXSidebar._resolve_wave_fx_input_index(sb) is None

                    sb.channel_info = {"id": "elgato_wave_xlr_pro_aux_in", "name": "Elgato Wave XLR Pro", "subtitle": "Aux In", "type": "source"}
                    assert FXSidebar._resolve_wave_fx_input_index(sb) is None

                dev.disconnect()
        finally:
            srv.stop()


def test_wave_xlr_mk2_bgrw_and_brightness_helpers():
    from wavecontroller.engine.elgato_wave import (
        MK2_LED_FACTORY_DEFAULT_61,
        decode_mk2_bgrw,
        decode_mk2_led_block,
        encode_mk2_bgrw,
        mk2_brightness_byte_to_pct,
        mk2_brightness_pct_to_byte,
    )

    # Pure White & neutral grayscale use the dedicated White LED die (0, 0, 0, W)
    assert encode_mk2_bgrw("#FFFFFF") == bytes([0x00, 0x00, 0x00, 0xFF])
    assert decode_mk2_bgrw(bytes([0x00, 0x00, 0x00, 0xFF])) == "#FFFFFF"
    assert encode_mk2_bgrw("#000000") == bytes([0x00, 0x00, 0x00, 0x00])
    assert decode_mk2_bgrw(bytes([0x00, 0x00, 0x00, 0x00])) == "#000000"

    # Hardware-verified BGRW channel order (Cyan=FF FF 00 00, Magenta=FF 00 FF 00, Red=00 00 FF 00, Green=00 FF 00 00)
    assert encode_mk2_bgrw("#00FFFF") == bytes([0xFF, 0xFF, 0x00, 0x00])
    assert decode_mk2_bgrw(bytes([0xFF, 0xFF, 0x00, 0x00])) == "#00FFFF"
    assert encode_mk2_bgrw("#FF00FF") == bytes([0xFF, 0x00, 0xFF, 0x00])
    assert decode_mk2_bgrw(bytes([0xFF, 0x00, 0xFF, 0x00])) == "#FF00FF"
    assert encode_mk2_bgrw("#FF0000") == bytes([0x00, 0x00, 0xFF, 0x00])
    assert encode_mk2_bgrw("#00FF00") == bytes([0x00, 0xFF, 0x00, 0x00])
    assert encode_mk2_bgrw("#FFBF0F") == bytes([0x0F, 0xBF, 0xFF, 0x00])

    # Brightness 5..100% <-> 0x08..0xFF clamping & monotonicity
    assert mk2_brightness_pct_to_byte(100) == 0xFF
    assert mk2_brightness_pct_to_byte(5) == 0x08
    assert mk2_brightness_pct_to_byte(0) == 0x08
    assert mk2_brightness_byte_to_pct(0xFF) == 100
    assert mk2_brightness_byte_to_pct(0x08) == 5
    assert mk2_brightness_byte_to_pct(0x00) == 5
    assert 20 <= mk2_brightness_byte_to_pct(0x40) <= 30

    # Factory 61-byte dump decodes cleanly (including independent outer/inner slots & brightness)
    assert len(MK2_LED_FACTORY_DEFAULT_61) == 61
    dec = decode_mk2_led_block(MK2_LED_FACTORY_DEFAULT_61)
    assert dec["led_brightness_pct"] == 100
    assert dec["led_inner_brightness_pct"] == 100
    assert dec["dial_mode"] == "gain"
    assert dec["led_colors"] == {
        "mute": "#FF0000",
        "gain": "#FFFFFF",
        "gain_inner": "#00FF00",
        "hp": "#FFFFFF",
        "hp_inner": "#00FF00",
        "mix": "#FFFFFF",
        "voice_tune": "#FFBF0F",
        "voice_tune_end": "#FF2B00",
    }


def test_wave_xlr_mk2_led_block_fw1015_fw100_dial_sync_and_mute_isolation():
    """
    End-to-end register verification of Wave XLR MK.2 Block 0x0016 across:
      - FW 1.0.15 (61 bytes): BGRW mode slots, brightness, dial mode (1..4), factory reset, unowned byte preservation
      - FW 1.0.0 (51 bytes): 51-byte boundary safety & Voice Tune gating
      - Dial-mode poll safety (never calls Gen-1 read_config() on MK.2)
      - MK.2 hardware mute sync always mutes Mic (never Headphones even in HP/Mix/Voice Tune dial mode)
      - XLR Dock MK.2 remains strictly has_rgb_led=False with no Block 0x0016 reads
    """
    from wavecontroller.engine import elgato_wave as ew

    with tempfile.TemporaryDirectory(prefix="wc-mk2-led-") as tmpdir:
        sock = os.path.join(tmpdir, "emu-mk2-led.sock")
        sim = ElgatoProtocolSimulator(profile_key="wave_xlr_mk2", fw_version="1.0.15")
        srv = ElgatoEmulatorServer(sim, sock_path=sock)
        srv.start()
        try:
            with mock.patch.dict(os.environ, {"WAVECONTROLLER_EMU_SOCK": sock}):
                dev = ew.ElgatoWaveFxMk2Device(ew.PROFILE_WAVE_XLR_MK2)
                assert dev.connect() is True
                assert dev._has_led_block is True
                assert dev._led_len == 61

                st0 = dev.get_all_state()
                assert st0["capabilities"]["has_rgb_led"] is True
                assert st0["capabilities"]["has_dual_led_rings"] is True
                assert st0["capabilities"]["has_led_brightness"] is True
                assert st0["capabilities"]["has_voice_tune_led"] is True
                assert st0["capabilities"]["has_custom_mute_led"] is True
                assert st0["dial_mode"] == "gain"
                assert st0["led_brightness_pct"] == 100
                assert st0["led_inner_brightness_pct"] == 100
                assert st0["led_colors"]["mute"] == "#FF0000"
                assert st0["led_colors"]["gain"] == "#FFFFFF"
                assert st0["led_colors"]["gain_inner"] == "#00FF00"
                assert st0["led_colors"]["hp"] == "#FFFFFF"
                assert st0["led_colors"]["hp_inner"] == "#00FF00"
                assert st0["led_colors"]["voice_tune"] == "#FFBF0F"
                assert st0["led_colors"]["voice_tune_end"] == "#FF2B00"

                factory_before = bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])

                # 1. Updating ONLY outer "gain" must NOT touch inner "gain_inner" (or any other slot!)
                dev.set_led_colors({"gain": "#00E5FF"})
                blk = bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])
                assert blk[11:15] == ew.encode_mk2_bgrw("#00E5FF")
                assert blk[15:19] == factory_before[15:19]  # Gain inner factory green untouched
                assert blk[19:27] == factory_before[19:27]  # HP outer & inner untouched
                assert blk[51:59] == factory_before[51:59]  # Voice Tune untouched

                # 2. Customize every outer/inner zone independently + independent outer & inner brightness
                dev.set_led_colors({
                    "gain": "#2ECC71",
                    "gain_inner": "#00E5FF",
                    "voice_tune": "#9146FF",
                    "voice_tune_end": "#F72585",
                    "hp": "#FFB703",
                    "hp_inner": "#FF7800",
                    "mix": "#00E5FF",
                    "mute": "#F72585",
                })
                dev.set_led_brightness_pct(25)
                dev.set_led_inner_brightness_pct(60)

                blk = bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])
                assert len(blk) == 61
                # Outer brightness writes BOTH byte[0] and byte[1]; Inner writes BOTH byte[2] and byte[59]
                expected_outer_b = ew.mk2_brightness_pct_to_byte(25)
                expected_inner_b = ew.mk2_brightness_pct_to_byte(60)
                assert blk[0] == expected_outer_b
                assert blk[1] == expected_outer_b
                assert blk[2] == expected_inner_b
                assert blk[59] == expected_inner_b

                assert blk[3:7] == ew.encode_mk2_bgrw("#F72585")
                assert blk[11:15] == ew.encode_mk2_bgrw("#2ECC71")
                assert blk[15:19] == ew.encode_mk2_bgrw("#00E5FF")
                assert blk[19:23] == ew.encode_mk2_bgrw("#FFB703")
                assert blk[23:27] == ew.encode_mk2_bgrw("#FF7800")
                assert blk[27:31] == ew.encode_mk2_bgrw("#00E5FF")
                assert blk[51:55] == ew.encode_mk2_bgrw("#9146FF")
                assert blk[55:59] == ew.encode_mk2_bgrw("#F72585")

                # Unowned firmware bytes (7..10 peak/clip, 31..50 system) MUST remain bit-for-bit identical!
                assert blk[7:11] == factory_before[7:11]
                assert blk[31:51] == factory_before[31:51]

                st1 = dev.get_all_state()
                assert st1["led_brightness_pct"] == 25
                assert st1["led_inner_brightness_pct"] == 60
                assert st1["led_colors"] == {
                    "mute": "#F72585",
                    "gain": "#2ECC71",
                    "gain_inner": "#00E5FF",
                    "hp": "#FFB703",
                    "hp_inner": "#FF7800",
                    "mix": "#00E5FF",
                    "voice_tune": "#9146FF",
                    "voice_tune_end": "#F72585",
                }

                # 3. Live dial mode round-trip across all 4 hardware modes (0x01..0x04)
                for mode_name, expected_byte in (
                    ("voice_tune", 0x02),
                    ("hp", 0x03),
                    ("mix", 0x04),
                    ("gain", 0x01),
                ):
                    dev.set_dial_mode(mode_name)
                    assert sim._mk2_blocks[ew.MK2_BLOCK_LED][60] == expected_byte
                    assert dev.get_dial_mode() == mode_name
                    assert dev.get_all_state()["dial_mode"] == mode_name

                # Hardware-initiated dial switch reflected immediately in get_all_state()
                sim.set_control("dial_mode", "hp")
                assert dev.get_all_state()["dial_mode"] == "hp"

                # Verify ElgatoManager._poll_loop handles MK.2 dial_mode changes without calling Gen-1 read_config()
                poll_mgr = ew.ElgatoManager()
                poll_mgr.active_device = dev
                poll_events = []
                poll_mgr.on_state_changed = lambda c, ch: poll_events.append(dict(ch))
                calls = [0]

                def _controlled_sleep(_sec):
                    calls[0] += 1
                    if calls[0] == 2:
                        sim.set_control("dial_mode", "voice_tune")
                    elif calls[0] >= 3:
                        poll_mgr._stop_poll = True

                with mock.patch("wavecontroller.engine.elgato_wave.time.sleep", side_effect=_controlled_sleep), \
                     mock.patch.object(dev, "read_config", side_effect=AssertionError("Gen-1 read_config must NEVER run on MK.2!")):
                    poll_mgr._poll_loop()
                assert any(ev.get("dial_mode") == "voice_tune" for ev in poll_events)
                assert dev._steady_dial_mode == "voice_tune"

                # 4. Reset LED defaults restores exact factory colors + 100% brightness while preserving dial mode (voice_tune)
                dev.reset_led_defaults()
                blk_reset = bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])
                assert blk_reset[:60] == factory_before[:60]
                assert blk_reset[60] == 0x02  # active dial_mode "voice_tune" preserved!

                # 5. USBHardwareManager integration: custom mute allowed on MK.2, hardware mute in HP mode mutes MIC only
                mgr = uh.USBHardwareManager()
                mgr.device_type = "elgato"
                mgr.device_name = "Elgato Wave XLR MK.2"
                pw_mock = mock.Mock()
                mgr.pipewire_mgr = pw_mock
                with mock.patch.object(uh.elgato_manager, "get_device", return_value=dev), \
                     mock.patch.object(uh.config_manager, "set"), \
                     mock.patch("wavecontroller.engine.usb_hardware.subprocess.run"):
                    mgr.set_led_color("mute", "#9146FF")
                    assert mgr.get_led_color("mute") == "#9146FF"
                    assert bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])[3:7] == ew.encode_mk2_bgrw("#9146FF")

                    # Simulate hardware mute tap while dial is in "hp" mode on MK.2 -> MUST mute mic, NOT output mix!
                    curr_state = dev.get_all_state()
                    curr_state["dial_mode"] = "hp"
                    curr_state["mute"] = True
                    mgr._on_elgato_hardware_sync(curr_state, {"mute": True})
                    assert pw_mock.set_channel_master_mute.called
                    assert not pw_mock.set_mix_master_mute.called

                dev.disconnect()

                # 6. Legacy FW 1.0.0 (51-byte Block 0x0016): safe 51B writes & Voice Tune LED gated off
                assert sim.select_model("wave_xlr_mk2", fw_version="1.0.0") is True
                dev_old = ew.ElgatoWaveFxMk2Device(ew.PROFILE_WAVE_XLR_MK2)
                assert dev_old.connect() is True
                assert dev_old._has_led_block is True
                assert dev_old._led_len == 51
                st_old = dev_old.get_all_state()
                assert st_old["capabilities"]["has_rgb_led"] is True
                assert st_old["capabilities"]["has_led_brightness"] is True
                assert st_old["capabilities"]["has_voice_tune_led"] is False

                dev_old.set_led_colors({"gain": "#00E5FF", "gain_inner": "#FF00FF", "voice_tune": "#9146FF"})
                dev_old.set_led_brightness_pct(50)
                dev_old.set_led_inner_brightness_pct(35)
                dev_old.set_dial_mode("hp")  # Safe no-op on 51B firmware
                assert len(sim._mk2_blocks[ew.MK2_BLOCK_LED]) == 51
                assert bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])[0] == ew.mk2_brightness_pct_to_byte(50)
                assert bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])[1] == ew.mk2_brightness_pct_to_byte(50)
                assert bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])[2] == ew.mk2_brightness_pct_to_byte(35)
                assert bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])[11:15] == ew.encode_mk2_bgrw("#00E5FF")
                assert bytes(sim._mk2_blocks[ew.MK2_BLOCK_LED])[15:19] == ew.encode_mk2_bgrw("#FF00FF")
                st_old2 = dev_old.get_all_state()
                assert st_old2["led_brightness_pct"] == 50
                assert st_old2["led_inner_brightness_pct"] == 35
                dev_old.disconnect()

                # 7. XLR Dock MK.2 must NOT touch Block 0x0016 and must report has_rgb_led=False
                assert sim.select_model("xlr_dock_mk2", fw_version="1.0.15") is True
                assert ew.MK2_BLOCK_LED not in sim._mk2_blocks
                dev_dock = ew.ElgatoWaveFxMk2Device(ew.PROFILE_XLR_DOCK_MK2)
                assert dev_dock.connect() is True
                assert dev_dock._has_led_block is False
                st_dock = dev_dock.get_all_state()
                assert st_dock["capabilities"]["has_rgb_led"] is False
                assert st_dock["capabilities"]["has_dual_led_rings"] is False
                assert st_dock["capabilities"]["has_led_brightness"] is False
                dev_dock.disconnect()
        finally:
            srv.stop()


def test_audio_flow_preserves_canonical_device_key_and_matches_legacy_sanitized_targets():
    """Verifies Audio Flow uses canonical device_key (not mangled underscores) and matches legacy underscore keys."""
    from types import SimpleNamespace
    from wavecontroller.views.audio_flow_view import build_live_graph

    real_key = "usb-Elgato_Elgato_Wave_XLR_MK.2_AAY4I62512ZC2Y-00"
    legacy_mangled_key = "usb_Elgato_Elgato_Wave_XLR_MK_2_AAY4I62512ZC2Y_00"

    pw = SimpleNamespace(
        channels=[{"id": "mic", "name": "Elgato Wave XLR MK.2", "type": "source", "icon": "elgato-wave-xlr-mk2-symbolic"}],
        mixes=[
            {"id": "speaker_mix", "name": "Speaker Mix", "type": "sink", "target_device": legacy_mangled_key, "color": "#3584e4"},
        ],
        channel_states={"mic": {"speaker_mix": {"enabled": True, "muted": False, "volume": 100}}},
        channel_master_states={"mic": {"muted": False, "volume": 100}},
        mix_states={"speaker_mix": {"muted": False, "volume": 80}},
        assigned_apps={"mic": [real_key]},
        is_channel_mix_enabled=lambda _c, _m: True,
    )
    hw = SimpleNamespace(
        get_tracked_devices=lambda: [
            {"device_key": "usb-0c76_Fosi_Audio_K5_Pro-00", "name": "Fosi Audio K5 Pro", "display_name": "Fosi Audio K5 Pro", "type": "output", "is_elgato": False},
            {"device_key": real_key, "name": "Elgato Wave XLR MK.2", "display_name": "Elgato Wave XLR MK.2", "type": "duplex", "is_elgato": True},
        ]
    )

    nodes, conns = build_live_graph(pw, hw)
    out_node = nodes[f"out_{real_key}".replace(" ", "_").replace("-", "_").replace(".", "_")]
    assert out_node.device_key == real_key

    # Legacy underscore-mangled target_device MUST still route to the Wave XLR MK.2 output node (not Fosi!)
    mix_out_conns = [c for c in conns if c.src_port.node.node_id == "mix_speaker_mix" and c.category == "mix_to_out"]
    assert mix_out_conns
    assert all(c.dst_port.node.node_id == out_node.node_id for c in mix_out_conns)
