import os
import unittest
from pathlib import Path
from unittest import mock

from wavecontroller.engine.plugins.fx_chain import ChannelFXChain, FXChainManager
from wavecontroller.engine.plugins.models import AudioPlugin, PluginFormat
from wavecontroller.engine.plugins.native_dsp_client import (
    NativeChannelDSPClient,
    find_dsp_host_binary,
    probe_plugin,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class NativeDSPHostTests(unittest.TestCase):
    def test_installer_provisions_native_dsp_host_binary(self):
        install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("native/dsp-host/build.sh", install_sh)
        self.assertIn("${INSTALL_DIR}/bin/wavecontroller-dsp-host", install_sh)

    def test_hostable_formats_include_lv2_vst3_clap_when_native_binary_available(self):
        with mock.patch(
            "wavecontroller.engine.plugins.fx_chain.find_dsp_host_binary",
            return_value="/fake/wavecontroller-dsp-host",
        ):
            vst3 = AudioPlugin(id="vst3.test", name="Test", format=PluginFormat.VST3, path="/tmp/Test.vst3")
            clap = AudioPlugin(id="clap.test", name="Test", format=PluginFormat.CLAP, path="/tmp/Test.clap")
            lv2 = AudioPlugin(id="lv2.test", name="Test", format=PluginFormat.LV2, path="/tmp/Test.lv2", plugin_uri="urn:test")
            builtin = AudioPlugin(id="builtin.eq", name="EQ", format=PluginFormat.BUILTIN, is_builtin=True)

            self.assertTrue(FXChainManager.is_plugin_hostable(vst3))
            self.assertTrue(FXChainManager.is_plugin_hostable(clap))
            self.assertTrue(FXChainManager.is_plugin_hostable(lv2))
            self.assertFalse(FXChainManager.is_plugin_hostable(builtin))

    def test_build_native_stages_supports_deepfilternet3_rnnoise_and_external_plugins(self):
        vst3 = AudioPlugin(
            id="vst3.reverb",
            name="Dragonfly Room",
            format=PluginFormat.VST3,
            path="/tmp/DragonflyRoomReverb.vst3",
        )
        clap = AudioPlugin(
            id="clap.comp",
            name="CLAP Comp",
            format=PluginFormat.CLAP,
            path="/tmp/Comp.clap",
        )

        cfg = {
            "channel_fx": {
                "mic": {
                    "enabled": True,
                    "dsp_highpass": True,
                    "dsp_noise_suppression": True,
                    "dsp_noise_suppression_intensity": 70,
                    "dsp_noise_gate": False,
                    "dsp_equalizer": True,
                    "dsp_compressor": True,
                    "dsp_deesser": True,
                    "dsp_limiter": True,
                    "external_plugins": {"vst3.reverb": True, "clap.comp": True},
                    "external_plugin_intensity": {"vst3.reverb": 65, "clap.comp": 40},
                }
            },
            "dsp_noise_engine": "deepfilter",
            "dsp_highpass": True,
            "dsp_noise_suppression": True,
            "dsp_noise_gate": False,
            "dsp_equalizer": True,
            "dsp_compressor": True,
            "dsp_deesser": True,
            "dsp_limiter": True,
            "external_plugin_enabled": {"vst3.reverb": True, "clap.comp": True},
        }

        def fake_get(key, default=None):
            return cfg.get(key, default)

        def fake_get_plugin(pid):
            return {"vst3.reverb": vst3, "clap.comp": clap}.get(pid)

        with mock.patch("wavecontroller.engine.plugins.fx_chain.config_manager.get", side_effect=fake_get), \
             mock.patch("wavecontroller.engine.plugins.fx_chain.plugin_scanner.get_plugin", side_effect=fake_get_plugin), \
             mock.patch("wavecontroller.engine.plugins.fx_chain.find_dsp_host_binary", return_value="/fake/bin"):
            chain = ChannelFXChain("mic")
            stages = chain._build_native_stages()
            self.assertIsNotNone(stages)
            ids = [s["id"] for s in stages]
            self.assertEqual(ids[0], "dsp_highpass")
            self.assertEqual(ids[-1], "dsp_limiter")  # Limiter always last safety guard
            ns_stage = next(s for s in stages if s["id"] == "dsp_noise_suppression")
            self.assertEqual(ns_stage["kind"], "deepfilter")
            self.assertEqual(ns_stage["intensity"], 70.0)
            self.assertIn("vst3.reverb", ids)
            self.assertIn("clap.comp", ids)

            # Switch engine to rnnoise
            cfg["dsp_noise_engine"] = "rnnoise"
            with mock.patch.object(chain, "_find_rnnoise_plugin", return_value="/usr/lib/ladspa/librnnoise_ladspa.so"):
                stages_rn = chain._build_native_stages()
                ns_rn = next(s for s in stages_rn if s["id"] == "dsp_noise_suppression")
                self.assertEqual(ns_rn["kind"], "rnnoise")
                self.assertEqual(ns_rn["label"], "noise_suppressor_mono")

    def test_crash_isolated_supervisor_quarantines_external_plugin_and_recovers(self):
        recovered = []
        client = NativeChannelDSPClient(
            channel_id="mic",
            on_recovery_callback=lambda cid: recovered.append(cid),
        )
        client._last_specs = [
            {"id": "dsp_highpass", "kind": "builtin", "builtin": "highpass", "enabled": True},
            {"id": "vst3.buggy", "kind": "vst3", "path": "/tmp/Buggy.vst3", "enabled": True},
        ]

        with mock.patch("wavecontroller.engine.plugins.native_dsp_client.find_dsp_host_binary", return_value="/fake/bin"), \
             mock.patch.object(client, "_spawn_process", return_value=True) as mock_spawn, \
             mock.patch.object(client, "configure_chain", return_value={"running": True}) as mock_cfg:
            client._handle_unexpected_crash(-11)  # SIGSEGV

        mock_spawn.assert_called_once()
        mock_cfg.assert_called_once()
        self.assertIn("vst3.buggy", client.get_quarantined_plugins())
        self.assertIn("signal 11", client.get_quarantined_plugins()["vst3.buggy"])
        passed_specs = mock_cfg.call_args.args[0]
        buggy = next(s for s in passed_specs if s["id"] == "vst3.buggy")
        self.assertFalse(buggy["enabled"])
        hpf = next(s for s in passed_specs if s["id"] == "dsp_highpass")
        self.assertTrue(hpf["enabled"])
        self.assertEqual(recovered, ["mic"])

    def test_native_probe_on_installed_plugins_when_present(self):
        if not find_dsp_host_binary():
            self.skipTest("wavecontroller-dsp-host binary not compiled")

        home = Path.home()
        vst3_reverb = home / ".vst3" / "DragonflyRoomReverb.vst3"
        if vst3_reverb.exists():
            res = probe_plugin("vst3", str(vst3_reverb))
            self.assertIsNotNone(res)
            self.assertTrue(res["ok"], res.get("error"))
            self.assertGreaterEqual(res["inputs"], 2)
            self.assertGreater(len(res["parameters"]), 0)

        lv2_reverb = home / ".lv2" / "DragonflyRoomReverb.lv2"
        if lv2_reverb.exists():
            res = probe_plugin("lv2", str(lv2_reverb))
            self.assertIsNotNone(res)
            self.assertTrue(res["ok"], res.get("error"))
            self.assertGreaterEqual(res["inputs"], 2)
            self.assertGreater(len(res["parameters"]), 0)

        rnnoise_ladspa = home / ".ladspa" / "librnnoise_ladspa.so"
        if rnnoise_ladspa.exists():
            res = probe_plugin("ladspa", str(rnnoise_ladspa), label="noise_suppressor_mono")
            self.assertIsNotNone(res)
            self.assertTrue(res["ok"], res.get("error"))
            self.assertEqual(res["latency_samples"], 480)


if __name__ == "__main__":
    unittest.main()
