import importlib.util
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_hw_init_module():
    spec = importlib.util.spec_from_file_location(
        "wavecontroller_hw_init",
        REPO_ROOT / "scripts" / "wavecontroller_hw_init.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BootPackagingContractTests(unittest.TestCase):
    def test_udev_rules_are_synced_and_cover_usb_and_sound_nodes(self):
        data_rules = (REPO_ROOT / "data" / "99-elgato-wave.rules").read_text(encoding="utf-8")
        pkg_rules = (REPO_ROOT / "packaging" / "common" / "99-elgato-wave.rules").read_text(encoding="utf-8")
        self.assertEqual(data_rules, pkg_rules)

        run_targets = set(re.findall(r'RUN\+="(.*?)"', data_rules))
        self.assertEqual(run_targets, {"/usr/bin/wavecontroller-hw-init"})

        for pid in ("007d", "00b6", "00b4", "0070", "00ca", "006e", "0098", "00a6", "00c7"):
            self.assertRegex(
                data_rules,
                rf'ACTION=="add",\s*SUBSYSTEM=="usb".*ATTRS\{{idProduct\}}=="{pid}".*TEST=="/usr/bin/wavecontroller-hw-init".*RUN\+="/usr/bin/wavecontroller-hw-init"',
            )
            self.assertRegex(
                data_rules,
                rf'ACTION=="add",\s*SUBSYSTEM=="sound",\s*KERNEL=="controlC\*".*ATTRS\{{idProduct\}}=="{pid}".*TEST=="/usr/bin/wavecontroller-hw-init".*RUN\+="/usr/bin/wavecontroller-hw-init"',
            )

    def test_boot_service_units_are_synced_and_ordered_after_alsa_restore(self):
        data_unit = (REPO_ROOT / "data" / "wavecontroller-boot.service").read_text(encoding="utf-8")
        pkg_unit = (REPO_ROOT / "packaging" / "common" / "wavecontroller-boot.service").read_text(encoding="utf-8")
        self.assertEqual(data_unit, pkg_unit)

        self.assertIn("After=", data_unit)
        self.assertIn("alsa-restore.service", data_unit)
        self.assertIn("Before=display-manager.service", data_unit)
        self.assertIn("RemainAfterExit=yes", data_unit)
        self.assertIn("ExecStart=/usr/bin/wavecontroller-hw-init --persist-alsa-state", data_unit)
        self.assertIn("ExecStop=/usr/bin/wavecontroller-hw-init --sync-alsa-only", data_unit)
        self.assertIn("WantedBy=multi-user.target", data_unit)

    def test_wireplumber_profile_enables_soft_mixer_isolation_for_wave_cards(self):
        wp_conf = (REPO_ROOT / "data" / "51-wavecontroller-wave-xlr.conf").read_text(encoding="utf-8")
        self.assertIn('device.name = "~alsa_card.*Elgato.*Wave.*"', wp_conf)
        self.assertIn("api.alsa.soft-mixer = true", wp_conf)
        self.assertIn("api.alsa.disable-mixer-path = true", wp_conf)

    def test_install_sh_provisions_usr_bin_symlink_boot_service_and_system_wireplumber(self):
        install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn('init_dest="/usr/local/bin/wavecontroller-hw-init"', install_sh)
        self.assertIn('init_usr_link="/usr/bin/wavecontroller-hw-init"', install_sh)
        self.assertIn('sudo ln -sf "${init_dest}" "${init_usr_link}"', install_sh)
        self.assertIn('boot_service_dest="/etc/systemd/system/wavecontroller-boot.service"', install_sh)
        self.assertIn("systemctl enable wavecontroller-boot.service", install_sh)
        self.assertIn("systemctl disable wavecontroller-boot.service", install_sh)
        self.assertIn('/etc/wireplumber/wireplumber.conf.d', install_sh)
        self.assertIn('--sync-alsa-only --persist-alsa-state', install_sh)
        # Immutable OS support (Bazzite / Silverblue / Kinoite / Aeon / SteamOS / NixOS)
        self.assertIn("is_immutable_os()", install_sh)
        self.assertIn("/run/ostree-booted", install_sh)
        self.assertIn('sed "s|/usr/bin/wavecontroller-hw-init|${init_dest}|g"', install_sh)
        self.assertIn("--user-only", install_sh)

    def test_deb_and_rpm_packaging_include_boot_service(self):
        build_sh = (REPO_ROOT / "scripts" / "build_packages.sh").read_text(encoding="utf-8")
        postinst = (REPO_ROOT / "packaging" / "debian" / "postinst").read_text(encoding="utf-8")
        postrm = (REPO_ROOT / "packaging" / "debian" / "postrm").read_text(encoding="utf-8")
        spec = (REPO_ROOT / "packaging" / "rpm" / "wavecontroller.spec").read_text(encoding="utf-8")

        self.assertIn("/usr/lib/systemd/system/wavecontroller-boot.service", build_sh)
        self.assertIn("systemctl enable wavecontroller-boot.service", postinst)
        self.assertIn("systemctl disable wavecontroller-boot.service", postrm)
        self.assertIn("packaging/common/wavecontroller-boot.service", spec)
        self.assertIn("%{_unitdir}/wavecontroller-boot.service", spec)
        self.assertIn("systemctl enable wavecontroller-boot.service", spec)
        self.assertIn("systemctl disable wavecontroller-boot.service", spec)


class HardwareInitAlsaSyncTests(unittest.TestCase):
    def setUp(self):
        self.hw_init = _load_hw_init_module()

    def test_parse_amixer_cget_and_compute_steps_for_wave_xlr(self):
        mic_cget = (
            "numid=6,iface=MIXER,name='Mic Capture Volume'\n"
            "  ; type=INTEGER,access=rw---R--,values=1,min=0,max=150,step=0\n"
            "  : values=150\n"
            "  | dBminmax-min=0.00dB,max=75.00dB\n"
        )
        hp_cget = (
            "numid=4,iface=MIXER,name='PCM Playback Volume'\n"
            "  ; type=INTEGER,access=rw---R--,values=1,min=0,max=120,step=0\n"
            "  : values=120\n"
            "  | dBminmax-min=-60.00dB,max=0.00dB\n"
        )

        mic_meta = self.hw_init.parse_amixer_cget(mic_cget)
        self.assertEqual(mic_meta, {"values": 1, "min": 0, "max": 150, "db_min": 0.0, "db_max": 75.0})
        mic_step = self.hw_init.compute_alsa_step(
            target_db=34.0,
            target_fraction=34.0 / 75.0,
            raw_min=mic_meta["min"],
            raw_max=mic_meta["max"],
            db_min=mic_meta["db_min"],
            db_max=mic_meta["db_max"],
        )
        self.assertEqual(mic_step, 68)

        hp_meta = self.hw_init.parse_amixer_cget(hp_cget)
        self.assertEqual(hp_meta, {"values": 1, "min": 0, "max": 120, "db_min": -60.0, "db_max": 0.0})
        hp_db = (71 / 100.0 * 60.0) - 60.0
        hp_step = self.hw_init.compute_alsa_step(
            target_db=hp_db,
            target_fraction=0.71,
            raw_min=hp_meta["min"],
            raw_max=hp_meta["max"],
            db_min=hp_meta["db_min"],
            db_max=hp_meta["db_max"],
        )
        self.assertEqual(hp_step, 85)

    def test_find_wave_alsa_cards_filters_by_elgato_wave_usbid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "card0").mkdir()
            (root / "card0" / "usbid").write_text("345f:2131\n", encoding="utf-8")
            (root / "card1").mkdir()
            (root / "card1" / "usbid").write_text("0fd9:007d\n", encoding="utf-8")
            (root / "card2").mkdir()

            cards = self.hw_init.find_wave_alsa_cards(asound_root=str(root))
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0][0], "1")
            self.assertEqual(cards[0][1], "0fd9:007d")
            self.assertEqual(cards[0][2]["name"], "Wave XLR")

    def test_sync_alsa_mixer_writes_saved_gain_and_hp_steps(self):
        controls_out = (
            "numid=3,iface=MIXER,name='PCM Playback Switch'\n"
            "numid=4,iface=MIXER,name='PCM Playback Volume'\n"
            "numid=5,iface=MIXER,name='Mic Capture Switch'\n"
            "numid=6,iface=MIXER,name='Mic Capture Volume'\n"
        )
        cget_map = {
            "numid=3": "  ; type=BOOLEAN,access=rw------,values=1\n  : values=on\n",
            "numid=4": "  ; type=INTEGER,access=rw---R--,values=1,min=0,max=120,step=0\n  : values=120\n  | dBminmax-min=-60.00dB,max=0.00dB\n",
            "numid=5": "  ; type=BOOLEAN,access=rw------,values=1\n  : values=on\n",
            "numid=6": "  ; type=INTEGER,access=rw---R--,values=1,min=0,max=150,step=0\n  : values=150\n  | dBminmax-min=0.00dB,max=75.00dB\n",
        }

        def fake_check_output(cmd, **kwargs):
            if cmd[-1] == "controls":
                return controls_out
            if cmd[-2] == "cget":
                return cget_map[cmd[-1]]
            raise AssertionError(f"Unexpected check_output call: {cmd}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "card1").mkdir()
            (root / "card1" / "usbid").write_text("0fd9:007d\n", encoding="utf-8")

            with mock.patch.object(self.hw_init.shutil, "which", return_value="/usr/bin/amixer"), \
                 mock.patch.object(self.hw_init.subprocess, "check_output", side_effect=fake_check_output), \
                 mock.patch.object(self.hw_init.subprocess, "run") as mock_run:
                synced = self.hw_init.sync_alsa_mixer(gain_db=34.0, hp_pct=71, asound_root=str(root))

            self.assertEqual(synced, 1)
            cset_calls = [call.args[0] for call in mock_run.call_args_list]
            self.assertIn(["/usr/bin/amixer", "-c", "1", "-q", "cset", "numid=6", "--", "68"], cset_calls)
            self.assertIn(["/usr/bin/amixer", "-c", "1", "-q", "cset", "numid=4", "--", "85"], cset_calls)
            self.assertIn(["/usr/bin/amixer", "-c", "1", "-q", "cset", "numid=5", "--", "on"], cset_calls)
            self.assertIn(["/usr/bin/amixer", "-c", "1", "-q", "cset", "numid=3", "--", "on"], cset_calls)


class ExclusiveVolumeGuardSafetyTests(unittest.TestCase):
    def test_exclusive_volume_guard_skips_elgato_nodes_without_soft_mixer(self):
        from wavecontroller.engine import pipewire_manager as pm_mod

        mgr = pm_mod.PipeWireManager.__new__(pm_mod.PipeWireManager)
        mgr._is_sleeping = False
        mgr._resume_mute_shield = False
        mgr._warned_hw_mixer_guard = False
        mgr.hardware_mgr = mock.Mock(
            exclusive_output_lock=True,
            exclusive_mic_lock=True,
            discovered_devices={
                "wave_xlr": {
                    "is_elgato": True,
                    "name": "Elgato Wave XLR",
                    "primary_sink_id": "63",
                    "primary_source_id": "64",
                    "sinks": [],
                    "sources": [],
                }
            },
        )

        # Case 1: soft-mixer NOT active -> wpctl set-volume must NEVER be called
        dump_hw_mixer = [
            {"id": 54, "type": "PipeWire:Interface:Device", "info": {"props": {"api.alsa.use-acp": "true"}}},
            {"id": 63, "type": "PipeWire:Interface:Node", "info": {"props": {"device.id": "54", "media.class": "Audio/Sink"}}},
            {"id": 64, "type": "PipeWire:Interface:Node", "info": {"props": {"device.id": "54", "media.class": "Audio/Source"}}},
        ]
        with mock.patch.object(pm_mod, "safe_pw_dump", return_value=dump_hw_mixer), \
             mock.patch.object(pm_mod.subprocess, "check_output", return_value="Volume: 0.50\n"), \
             mock.patch.object(pm_mod.subprocess, "run") as mock_run:
            mgr._enforce_exclusive_volume_guard()
            mock_run.assert_not_called()

        # Case 2: soft-mixer active -> wpctl set-volume 1.0 IS allowed safely
        dump_soft_mixer = [
            {"id": 54, "type": "PipeWire:Interface:Device", "info": {"props": {"api.alsa.soft-mixer": "true"}}},
            {"id": 63, "type": "PipeWire:Interface:Node", "info": {"props": {"device.id": "54", "media.class": "Audio/Sink"}}},
            {"id": 64, "type": "PipeWire:Interface:Node", "info": {"props": {"device.id": "54", "media.class": "Audio/Source"}}},
        ]
        with mock.patch.object(pm_mod, "safe_pw_dump", return_value=dump_soft_mixer), \
             mock.patch.object(pm_mod.subprocess, "check_output", return_value="Volume: 0.50\n"), \
             mock.patch.object(pm_mod.subprocess, "run") as mock_run:
            mgr._enforce_exclusive_volume_guard()
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertIn(["wpctl", "set-volume", "63", "1.0"], cmds)
            self.assertIn(["wpctl", "set-volume", "64", "1.0"], cmds)


if __name__ == "__main__":
    unittest.main()
