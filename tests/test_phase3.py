import copy
import importlib.util
import json
import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


class _MemoryConfigManager:
    """Hermetic in-memory ConfigManager stand-in for unit tests."""

    def __init__(self, initial=None, config_dir="/tmp"):
        self.config_dir = config_dir
        self._data = copy.deepcopy(initial or {})

    def get(self, key, default=None):
        return copy.deepcopy(self._data.get(key, default))

    def set(self, key, value, immediate=False):
        self._data[key] = copy.deepcopy(value)

    def update(self, mapping, immediate=False):
        for k, v in mapping.items():
            self._data[k] = copy.deepcopy(v)


class ElgatoHardwareBackendTests(unittest.TestCase):
    def test_all_seven_verified_elgato_profiles_and_capabilities(self):
        from wavecontroller.engine.elgato_wave import (
            ELGATO_PROFILES,
            ELGATO_PROFILES_BY_PID,
            PROFILE_WAVE_XLR,
            PROFILE_WAVE_XLR_MK2,
            PROFILE_WAVE_XLR_PRO,
            PROFILE_WAVE_3,
            PROFILE_WAVE_1,
            PROFILE_XLR_DOCK,
            PROFILE_XLR_DOCK_MK2,
        )

        self.assertEqual(len(ELGATO_PROFILES), 7)
        expected = {
            0x007D: ("wave_xlr", 75.0, True, True, True, 1),
            0x00B6: ("wave_xlr_mk2", 80.0, True, True, True, 1),
            0x00B4: ("wave_xlr_pro", 80.0, True, True, True, 2),
            0x0070: ("wave3", 40.0, False, False, False, 1),
            0x0088: ("wave1", 40.0, False, False, False, 1),
            0x008F: ("xlr_dock", 75.0, True, True, False, 1),
            0x00C7: ("xlr_dock_mk2", 80.0, True, True, False, 1),
        }
        for pid, (key, gain_max, has_48v, has_lz, has_rgb, inputs) in expected.items():
            prof = ELGATO_PROFILES_BY_PID[pid]
            caps = prof.capabilities
            self.assertEqual(prof.key, key)
            self.assertEqual(caps["gain_max_db"], gain_max)
            self.assertEqual(caps["has_phantom"], has_48v)
            self.assertEqual(caps["has_low_z"], has_lz)
            self.assertEqual(caps["has_rgb_led"], has_rgb)
            self.assertEqual(caps["input_channels"], inputs)

        # Ensure Wave XLR MK1 remains untouched at 75 dB / 0x4B00 / wIndex 0x3303
        self.assertEqual(PROFILE_WAVE_XLR.gain_max_db, 75.0)
        self.assertEqual(PROFILE_WAVE_XLR.gain_raw_max, 0x4B00)
        self.assertEqual(PROFILE_WAVE_XLR.windex, 0x3303)
        self.assertTrue(PROFILE_WAVE_XLR_MK2.supports_hw_dsp)
        self.assertTrue(PROFILE_WAVE_XLR_PRO.supports_hw_dsp)
        self.assertTrue(PROFILE_XLR_DOCK_MK2.supports_hw_dsp)
        self.assertIsNone(PROFILE_WAVE_1.off_vol_select)
        self.assertIsNotNone(PROFILE_WAVE_3.off_vol_select)

    def test_get_all_state_preserves_canonical_keys_across_models(self):
        from wavecontroller.engine.elgato_wave import (
            ElgatoWaveDevice,
            PROFILE_WAVE_XLR,
            PROFILE_WAVE_XLR_MK2,
            PROFILE_WAVE_XLR_PRO,
            PROFILE_WAVE_3,
            PROFILE_WAVE_1,
        )

        for prof, test_gain in [
            (PROFILE_WAVE_XLR, 52.0),
            (PROFILE_WAVE_XLR_MK2, 78.0),
            (PROFILE_WAVE_XLR_PRO, 80.0),
            (PROFILE_WAVE_3, 35.0),
            (PROFILE_WAVE_1, 28.0),
        ]:
            dev = ElgatoWaveDevice(prof)
            cfg = bytearray(prof.config_len)
            struct.pack_into("<H", cfg, prof.off_gain, int(round(test_gain * 256.0)))
            cfg[prof.off_mute] = 0
            if prof.off_phantom is not None:
                cfg[prof.off_phantom] = 1
            if prof.off_clipguard is not None:
                cfg[prof.off_clipguard] = 1
            if prof.off_low_cut is not None:
                cfg[prof.off_low_cut] = 1
            hp_raw = int(((75 / 100.0 * 60.0) - 60.0) * 256.0)
            struct.pack_into(prof.hp_fmt, cfg, prof.off_hp_vol, hp_raw)
            if prof.off_monitor_mix is not None:
                struct.pack_into("<H", cfg, prof.off_monitor_mix, (100 - 60) << 8)
            if prof.off_vol_select is not None:
                cfg[prof.off_vol_select] = 0x02
            if prof.off_low_z is not None:
                cfg[prof.off_low_z] = 1

            with mock.patch.object(dev, "read_config", return_value=cfg):
                st = dev.get_all_state()

            self.assertTrue(st["connected"])
            # Strict canonical hardware state key parity
            for canonical_key in ("hp_volume_pct", "monitor_mix_pct", "gain_db", "dial_mode", "mute"):
                self.assertIn(canonical_key, st)
            self.assertAlmostEqual(st["gain_db"], test_gain, delta=0.2)
            self.assertEqual(st["hp_volume_pct"], 75)
            self.assertEqual(st["monitor_mix_pct"], 60)
            self.assertEqual(st["profile_key"], prof.key)
            self.assertEqual(st["gain_max_db"], prof.gain_max_db)
            self.assertEqual(st["capabilities"]["pid"], f"0x{prof.pid:04X}")

    def test_udev_and_hw_init_include_expanded_elgato_pids(self):
        data_rules = (REPO_ROOT / "data" / "99-elgato-wave.rules").read_text(encoding="utf-8")
        pkg_rules = (REPO_ROOT / "packaging" / "common" / "99-elgato-wave.rules").read_text(encoding="utf-8")
        self.assertEqual(data_rules, pkg_rules)
        for pid in ("007d", "00b6", "00b4", "0070", "0088", "008f", "00c7"):
            self.assertIn(f'ATTRS{{idProduct}}=="{pid}"', data_rules)

        spec = importlib.util.spec_from_file_location(
            "wavecontroller_hw_init",
            REPO_ROOT / "scripts" / "wavecontroller_hw_init.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        pids = {p["pid"] for p in mod.PROFILES}
        self.assertTrue({0x007D, 0x00B6, 0x00B4, 0x0070, 0x0088, 0x008F, 0x00C7}.issubset(pids))
        self.assertEqual(mod.ALSA_WAVE_USBIDS["0fd9:00b6"]["gain_max_db"], 80.0)
        self.assertEqual(mod.ALSA_WAVE_USBIDS["0fd9:00b4"]["gain_max_db"], 80.0)

    def test_usb_hardware_max_gain_adapts_by_model(self):
        from wavecontroller.engine.usb_hardware import USBHardwareManager
        from wavecontroller.engine import usb_hardware as uh_mod

        mgr = USBHardwareManager.__new__(USBHardwareManager)
        mgr.device_name = "Elgato Wave XLR Pro"
        with mock.patch.object(uh_mod.elgato_manager, "get_device", return_value=None):
            self.assertEqual(mgr.get_max_gain_db("alsa_card.usb-Elgato_Wave_XLR_Pro_00b4"), 80)
            self.assertEqual(mgr.get_max_gain_db("alsa_card.usb-Elgato_Wave_3_0070"), 40)
            self.assertEqual(mgr.get_max_gain_db("alsa_card.usb-Elgato_Wave_XLR_007d"), 75)


class NamedProfileManagerTests(unittest.TestCase):
    def test_save_load_rename_duplicate_delete_and_export_import(self):
        from wavecontroller.engine.profile_manager import ProfileManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _MemoryConfigManager(
                initial={
                    "channels": [
                        {"id": "mic", "name": "Microphone", "type": "source"},
                        {"id": "spotify", "name": "Spotify", "type": "app"},
                    ],
                    "mixes": [{"id": "personal", "name": "Personal Mix", "type": "sink"}],
                    "assigned_apps": {"mic": ["Wave XLR"], "spotify": ["spotify"]},
                    "channel_states": {
                        "mic": {"personal": {"volume": 85, "muted": False, "enabled": True}},
                        "spotify": {"personal": {"volume": 65, "muted": False, "enabled": True}},
                    },
                    "channel_master_states": {"mic": {"volume": 85, "muted": False}},
                    "mix_states": {"personal": {"volume": 72, "muted": False}},
                    "channel_fx": {"mic": {"enabled": True, "dsp_noise_suppression": True}},
                    "dsp_noise_engine": "deepfilter",
                    "audio_ducking": {"enabled": True, "duck_amount_db": -14.0},
                    "hardware_settings": {
                        "gain_db": 48,
                        "headphone_volume": 72,
                        "monitor_mix": 60,
                        "phantom_power": True,
                        "clipguard": True,
                        "low_cut": "80Hz",
                        "low_impedance": False,
                        "exclusive_mic_lock": True,
                        "led_colors": {"gain": "#00FFAA", "hp": "#2ECC71", "mix": "#FF9500", "mute": "#FF0000"},
                    },
                },
                config_dir=tmp,
            )
            pm = ProfileManager(profiles_dir=os.path.join(tmp, "profiles"), cfg_mgr=cfg)

            # Save "Streaming"
            ok, _ = pm.save_profile("Streaming", description="Live Twitch preset")
            self.assertTrue(ok)
            self.assertEqual(pm.get_active_profile(), "Streaming")

            # Mutate live config as if switching to a different setup ("Gaming")
            cfg.set("channel_states", {"spotify": {"personal": {"volume": 95, "muted": False, "enabled": True}}})
            cfg.set("dsp_noise_engine", "rnnoise")
            hw = cfg.get("hardware_settings")
            hw["gain_db"] = 32
            hw["led_colors"]["gain"] = "#FFFFFF"
            cfg.set("hardware_settings", hw)

            ok, _ = pm.save_profile("Gaming")
            self.assertTrue(ok)
            self.assertEqual(len(pm.list_profiles()), 2)

            # Switch back to Streaming and verify live managers receive the restored state
            fake_pw = mock.Mock()
            fake_hw = mock.Mock(
                hardware_gain_db=32,
                headphone_volume=50,
                monitor_mix=50,
                phantom_power_48v=False,
                clipguard_enabled=False,
                low_cut_filter="Off",
                low_impedance_mode=False,
                led_colors={},
            )
            fake_duck = mock.Mock()

            ok, _ = pm.load_profile("Streaming", pipewire_mgr=fake_pw, hardware_mgr=fake_hw, ducking_engine=fake_duck)
            self.assertTrue(ok)
            self.assertEqual(pm.get_active_profile(), "Streaming")
            self.assertEqual(cfg.get("dsp_noise_engine"), "deepfilter")
            self.assertEqual(cfg.get("channel_states")["spotify"]["personal"]["volume"], 65)
            # Non-profile hardware keys (like exclusive_mic_lock) must be preserved
            self.assertTrue(cfg.get("hardware_settings")["exclusive_mic_lock"])
            self.assertEqual(fake_hw.hardware_gain_db, 48)
            self.assertEqual(fake_hw.led_colors["gain"], "#00FFAA")
            fake_pw.apply_profile_state.assert_called_once()
            fake_hw.apply_saved_hardware_settings.assert_called_once()
            fake_duck.reload_from_config.assert_called_once()

            # Duplicate, rename, export, delete, and re-import
            ok, _ = pm.duplicate_profile("Streaming", "Podcast")
            self.assertTrue(ok)
            ok, _ = pm.rename_profile("Podcast", "Podcast Studio")
            self.assertTrue(ok)
            export_path = os.path.join(tmp, "exported.json")
            self.assertTrue(pm.export_profile("Podcast Studio", export_path))
            ok, _ = pm.delete_profile("Podcast Studio")
            self.assertTrue(ok)
            self.assertFalse(pm.profile_exists("Podcast Studio"))
            ok, _ = pm.import_profile(export_path)
            self.assertTrue(ok)
            self.assertTrue(pm.profile_exists("Podcast Studio"))


class AudioDuckingEngineTests(unittest.TestCase):
    def test_envelope_attack_hold_release_math(self):
        from wavecontroller.engine.ducking_engine import compute_ducking_step, db_to_gain, peak_to_db

        self.assertEqual(peak_to_db(0.0), -96.0)
        self.assertAlmostEqual(peak_to_db(1.0), 0.0, places=3)
        self.assertAlmostEqual(db_to_gain(-12.0), 0.2512, places=3)
        self.assertEqual(db_to_gain(0.0), 1.0)

        # Attack phase: signal at -18 dB >= threshold -32 dB -> ramps down toward -12 dB
        red, hold = 0.0, 0.0
        for _ in range(10):
            red, hold = compute_ducking_step(
                trigger_db=-18.0,
                threshold_db=-32.0,
                duck_amount_db=-12.0,
                current_reduction_db=red,
                hold_remaining_ms=hold,
                dt_ms=40.0,
                attack_ms=40.0,
                hold_ms=300.0,
                release_ms=400.0,
            )
        self.assertAlmostEqual(red, -12.0, delta=0.15)
        self.assertEqual(hold, 300.0)

        # Hold phase: signal drops below threshold -> stays ducked while hold > 0
        held_red, hold = compute_ducking_step(
            trigger_db=-60.0,
            threshold_db=-32.0,
            duck_amount_db=-12.0,
            current_reduction_db=red,
            hold_remaining_ms=hold,
            dt_ms=100.0,
            attack_ms=40.0,
            hold_ms=300.0,
            release_ms=400.0,
        )
        self.assertEqual(held_red, red)
        self.assertEqual(hold, 200.0)

        # Release phase: after hold expires, smoothly returns strictly to 0.0 dB
        for _ in range(80):
            held_red, hold = compute_ducking_step(
                trigger_db=-60.0,
                threshold_db=-32.0,
                duck_amount_db=-12.0,
                current_reduction_db=held_red,
                hold_remaining_ms=hold,
                dt_ms=40.0,
                attack_ms=40.0,
                hold_ms=300.0,
                release_ms=200.0,
            )
        self.assertEqual(held_red, 0.0)
        self.assertEqual(hold, 0.0)

    def test_ducking_never_mutates_saved_faders_and_respects_zero_bleed(self):
        from wavecontroller.engine.ducking_engine import AudioDuckingEngine
        from wavecontroller.engine.pipewire_manager import PipeWireManager

        # Construct lightweight PipeWireManager instance without starting PipeWire threads
        pw = PipeWireManager.__new__(PipeWireManager)
        pw._lock = threading.RLock()
        pw._volume_event = threading.Event()
        pw._submix_volume_queue = {}
        pw._ducking_multipliers = {}
        pw._submix_node_ids = {("spotify", "personal"): ["901"]}
        pw._last_dispatched_node_vol = {}
        pw._pending_node_dispatches = {}
        pw._in_flight_nodes = set()
        pw.channels = [
            {"id": "mic", "name": "Microphone", "type": "source"},
            {"id": "spotify", "name": "Spotify", "type": "app"},
        ]
        pw.mixes = [
            {"id": "personal", "name": "Personal Mix", "type": "sink"},
            {"id": "obs_mix", "name": "Stream Mix", "type": "source"},
        ]
        pw.channel_states = {
            "mic": {"personal": {"volume": 80, "muted": False, "enabled": True}},
            "spotify": {
                "personal": {"volume": 80, "muted": False, "enabled": True},
                "obs_mix": {"volume": 80, "muted": False, "enabled": False},  # disabled -> zero-bleed!
            },
        }
        pw.channel_master_states = {
            "mic": {"volume": 80, "muted": False, "linked": True},
            "spotify": {"volume": 80, "muted": False, "linked": True},
        }

        peak_val = {"mic": 0.75}  # ~ -13.5 dB -> clearly above -32 dB threshold
        fake_peak = mock.Mock(get_channel_peak=lambda cid: peak_val.get(cid, 0.0))

        cfg = _MemoryConfigManager(
            initial={
                "audio_ducking": {
                    "enabled": True,
                    "trigger_channel_id": "mic",
                    "target_channel_ids": ["mic", "spotify"],  # mic must be stripped (no self-duck)
                    "target_mix_ids": ["personal", "obs_mix"],
                    "threshold_db": -32.0,
                    "duck_amount_db": -12.0,
                    "attack_ms": 20,
                    "hold_ms": 100,
                    "release_ms": 100,
                }
            }
        )

        engine = AudioDuckingEngine(pipewire_mgr=pw, peak_monitor=fake_peak, cfg_mgr=cfg)
        self.assertEqual(engine.get_config()["target_channel_ids"], ["spotify"])

        # Step through attack
        for _ in range(6):
            scale = engine.step_once(40.0)
        self.assertLess(scale, 0.35)

        # Saved fader state MUST be 100% untouched!
        self.assertEqual(pw.channel_states["spotify"]["personal"]["volume"], 80)
        # Active target pair is ducked; disabled mix pair is NOT touched (zero-bleed)
        self.assertIn(("spotify", "personal"), pw._ducking_multipliers)
        self.assertNotIn(("spotify", "obs_mix"), pw._ducking_multipliers)

        # Verify _apply_submix_gain multiplies gain by duck_scale
        dispatched = []
        with mock.patch.object(pw, "_dispatch_node_volume", side_effect=lambda nid, g, m: dispatched.append((nid, g, m))):
            pw._apply_submix_gain("spotify", "personal", 80, False)
        base_gain = pw._pct_to_pipewire_gain(80)
        self.assertEqual(len(dispatched), 1)
        self.assertAlmostEqual(dispatched[0][1], base_gain * pw._ducking_multipliers[("spotify", "personal")], places=4)

        # Disabling ducking immediately restores unity gain (1.0)
        engine.set_enabled(False)
        self.assertEqual(pw._ducking_multipliers, {})
        self.assertEqual(pw.channel_states["spotify"]["personal"]["volume"], 80)

    def test_ipc_profile_and_ducking_commands(self):
        from wavecontroller.engine.ipc_server import IPCServer
        from wavecontroller.engine.profile_manager import ProfileManager
        from wavecontroller.engine.ducking_engine import AudioDuckingEngine

        with tempfile.TemporaryDirectory() as tmp:
            cfg = _MemoryConfigManager(config_dir=tmp)
            pm = ProfileManager(profiles_dir=os.path.join(tmp, "profiles"), cfg_mgr=cfg)
            pw = mock.Mock(_lock=threading.RLock(), channels=[], mixes=[], channel_states={}, channel_master_states={}, mix_states={}, assigned_apps={})
            hw = mock.Mock(
                hardware_gain_db=45,
                headphone_volume=70,
                monitor_mix=50,
                phantom_power_48v=False,
                clipguard_enabled=True,
                low_cut_filter="80Hz",
                low_impedance_mode=False,
                led_colors={"gain": "#FFFFFF", "hp": "#2ECC71", "mix": "#FF9500", "mute": "#FF0000"},
                get_max_gain_db=lambda: 80,
            )
            duck = AudioDuckingEngine(pipewire_mgr=pw, peak_monitor=None, cfg_mgr=cfg)
            ipc = IPCServer(pw, None, hw, profile_mgr=pm, ducking_engine=duck)

            r_save = ipc._process_command({"command": "save_profile", "name": "Broadcast"})
            self.assertEqual(r_save["status"], "ok")
            self.assertEqual(r_save["active_profile"], "Broadcast")

            r_list = ipc._process_command({"command": "list_profiles"})
            self.assertEqual(len(r_list["profiles"]), 1)
            self.assertEqual(r_list["profiles"][0]["name"], "Broadcast")

            r_duck = ipc._process_command({"command": "set_ducking_enabled", "enabled": True})
            self.assertTrue(r_duck["ducking"]["enabled"])
            r_tog = ipc._process_command({"command": "toggle_ducking"})
            self.assertFalse(r_tog["ducking"]["enabled"])
            r_upd = ipc._process_command({"command": "update_ducking_config", "duck_amount_db": -18.0, "threshold_db": -28.0})
            self.assertEqual(r_upd["ducking"]["duck_amount_db"], -18.0)
            self.assertEqual(r_upd["ducking"]["threshold_db"], -28.0)

            r_del = ipc._process_command({"command": "delete_profile", "name": "Broadcast"})
            self.assertEqual(r_del["status"], "ok")
            self.assertEqual(ipc._process_command({"command": "list_profiles"})["profiles"], [])


if __name__ == "__main__":
    unittest.main()
