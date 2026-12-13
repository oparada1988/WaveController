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

    def test_lv2_scanner_parses_lsp_prefixed_multi_plugin_bundle_and_nested_dirs(self):
        import tempfile
        from wavecontroller.engine.plugins.scanner import PluginScanner

        with tempfile.TemporaryDirectory() as tmpdir:
            nested_lv2 = Path(tmpdir) / "lv2" / "lsp-plugins.lv2"
            nested_lv2.mkdir(parents=True)
            (nested_lv2 / "manifest.ttl").write_text(
                """
@prefix lv2:  <http://lv2plug.in/ns/lv2core#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix plug: <http://lsp-plug.in/plugins/lv2/> .

plug:autogain_mono
    a lv2:Plugin, lv2:DynamicsPlugin ;
    lv2:binary <lsp-plugins-lv2.so> ;
    rdfs:seeAlso <autogain_mono.ttl> .

plug:autogain_stereo
    a lv2:Plugin, lv2:DynamicsPlugin ;
    lv2:binary <lsp-plugins-lv2.so> ;
    rdfs:seeAlso <autogain_stereo.ttl> .
""",
                encoding="utf-8",
            )
            (nested_lv2 / "autogain_mono.ttl").write_text(
                """
@prefix doap: <http://usefulinc.com/ns/doap#> .
@prefix lv2:  <http://lv2plug.in/ns/lv2core#> .
@prefix plug: <http://lsp-plug.in/plugins/lv2/> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

plug:autogain_mono
    a lv2:DynamicsPlugin, lv2:Plugin ;
    doap:name "LSP Autogain Mono" ;
    lv2:port [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 0 ;
        lv2:symbol "in" ;
        lv2:name "Input" ;
    ] , [
        a lv2:OutputPort, lv2:AudioPort ;
        lv2:index 1 ;
        lv2:symbol "out" ;
        lv2:name "Output" ;
    ] , [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 2 ;
        lv2:symbol "sc" ;
        lv2:name "Sidechain input" ;
        lv2:portProperty lv2:connectionOptional ;
    ] , [
        a lv2:InputPort, lv2:ControlPort ;
        lv2:index 3 ;
        lv2:symbol "target" ;
        lv2:name "Target loudness" ;
        lv2:minimum -36.0 ;
        lv2:maximum 0.0 ;
        lv2:default -18.0 ;
        lv2:scalePoint [ rdfs:label "-18 LUFS" ; rdf:value -18.0 ] ;
    ] .
""",
                encoding="utf-8",
            )
            (nested_lv2 / "autogain_stereo.ttl").write_text(
                """
@prefix doap: <http://usefulinc.com/ns/doap#> .
@prefix lv2:  <http://lv2plug.in/ns/lv2core#> .
@prefix plug: <http://lsp-plug.in/plugins/lv2/> .

plug:autogain_stereo
    a lv2:DynamicsPlugin, lv2:Plugin ;
    doap:name "LSP Autogain Stereo" ;
    lv2:port [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 0 ;
        lv2:symbol "in_l" ;
        lv2:name "Input L" ;
    ] , [
        a lv2:InputPort, lv2:AudioPort ;
        lv2:index 1 ;
        lv2:symbol "in_r" ;
        lv2:name "Input R" ;
    ] , [
        a lv2:OutputPort, lv2:AudioPort ;
        lv2:index 2 ;
        lv2:symbol "out_l" ;
        lv2:name "Output L" ;
    ] , [
        a lv2:OutputPort, lv2:AudioPort ;
        lv2:index 3 ;
        lv2:symbol "out_r" ;
        lv2:name "Output R" ;
    ] .
""",
                encoding="utf-8",
            )

            scanner = PluginScanner()
            found = scanner._scan_lv2_directory(tmpdir)
            self.assertEqual(len(found), 2)
            by_uri = {p.plugin_uri: p for p in found}
            mono = by_uri["http://lsp-plug.in/plugins/lv2/autogain_mono"]
            stereo = by_uri["http://lsp-plug.in/plugins/lv2/autogain_stereo"]

            self.assertEqual(mono.name, "LSP Autogain Mono")
            self.assertEqual(mono.vendor, "LSP Plugins")
            self.assertEqual(mono.audio_input_ports, ["in"])
            self.assertEqual(mono.audio_output_ports, ["out"])
            self.assertTrue(any(param.id == "target" and param.default_value == -18.0 for param in mono.parameters))

            self.assertEqual(stereo.name, "LSP Autogain Stereo")
            self.assertEqual(stereo.audio_input_ports, ["in_l", "in_r"])
            self.assertEqual(stereo.audio_output_ports, ["out_l", "out_r"])

    def test_multi_format_archive_root_narrows_to_lv2_but_preserves_mixed_folders(self):
        import tempfile
        from wavecontroller.engine.plugins.scanner import PluginScanner

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir) / "lsp-plugins-1.2.37-Linux-x86_64"
            lv2_bundle = root / "LV2" / "lsp-plugins.lv2"
            vst3_bundle = root / "VST3" / "lsp-plugins.vst3" / "Contents" / "x86_64-linux"
            lv2_bundle.mkdir(parents=True)
            vst3_bundle.mkdir(parents=True)
            (lv2_bundle / "manifest.ttl").write_text("", encoding="utf-8")
            (vst3_bundle / "lsp-plugins.so").write_bytes(b"")

            scanner = PluginScanner.__new__(PluginScanner)
            resolved, note = scanner.normalize_custom_scan_path(str(root))
            self.assertEqual(resolved, str(root / "LV2"))
            self.assertIsNotNone(note)

            installable = scanner._find_installable_bundles(str(root))
            self.assertEqual(len(installable), 1)
            self.assertEqual(installable[0][0], str(lv2_bundle))

            # Adding a unique VST3 plugin not covered by LV2 turns it into a mixed library
            unique_vst3 = root / "VST3" / "UniqueEffect.vst3" / "Contents" / "x86_64-linux"
            unique_vst3.mkdir(parents=True)
            (unique_vst3 / "UniqueEffect.so").write_bytes(b"")
            resolved_mixed, note_mixed = scanner.normalize_custom_scan_path(str(root))
            self.assertEqual(resolved_mixed, str(root))
            self.assertIsNone(note_mixed)

    def test_lv2_disambiguation_appends_mono_stereo_for_duplicate_titles(self):
        from wavecontroller.engine.plugins.models import AudioPlugin, PluginCategory, PluginFormat
        from wavecontroller.engine.plugins.scanner import PluginScanner

        mono = AudioPlugin(
            id="lv2.rnnoise_mono",
            name="RNNoise suppression for voice",
            format=PluginFormat.LV2,
            category=PluginCategory.NOISE_REDUCTION,
            path="/home/test/.lv2/rnnoise_mono.lv2",
            plugin_uri="https://example.org/rnnoise#mono",
            audio_input_ports=["in"],
            audio_output_ports=["out"],
        )
        stereo = AudioPlugin(
            id="lv2.rnnoise_stereo",
            name="RNNoise suppression for voice",
            format=PluginFormat.LV2,
            category=PluginCategory.NOISE_REDUCTION,
            path="/home/test/.lv2/rnnoise_stereo.lv2",
            plugin_uri="https://example.org/rnnoise#stereo",
            audio_input_ports=["in_l", "in_r"],
            audio_output_ports=["out_l", "out_r"],
        )
        discovered = {mono.id: mono, stereo.id: stereo}
        PluginScanner._disambiguate_lv2_names(discovered)
        self.assertEqual(mono.name, "RNNoise suppression for voice (Mono)")
        self.assertEqual(stereo.name, "RNNoise suppression for voice (Stereo)")

    def test_cross_format_dedup_multibus_filter_and_large_pack_defaults(self):
        from wavecontroller.engine.plugins.fx_chain import FXChainManager
        from wavecontroller.engine.plugins.models import AudioPlugin, PluginCategory, PluginFormat

        # Multi-bus LV2 (>2 in or >2 out) is filtered out; mono/stereo/mono->stereo pass
        mono_lv2 = AudioPlugin(
            id="lv2.autogain_mono",
            name="LSP Autogain Mono",
            format=PluginFormat.LV2,
            category=PluginCategory.UTILITY,
            path="/opt/lsp-plugins.lv2",
            plugin_uri="http://lsp-plug.in/plugins/lv2/autogain_mono",
            audio_input_ports=["in"],
            audio_output_ports=["out"],
        )
        multibus_lv2 = AudioPlugin(
            id="lv2.mixer_x16",
            name="LSP Mixer x16 Stereo",
            format=PluginFormat.LV2,
            category=PluginCategory.UTILITY,
            path="/opt/lsp-plugins.lv2",
            plugin_uri="http://lsp-plug.in/plugins/lv2/mixer_x16_stereo",
            audio_input_ports=[f"in_{i}" for i in range(34)],
            audio_output_ports=["out_l", "out_r"],
        )
        with mock.patch("wavecontroller.engine.plugins.fx_chain.find_dsp_host_binary", return_value="/bin/true"):
            self.assertTrue(FXChainManager.is_plugin_hostable(mono_lv2))
            self.assertFalse(FXChainManager.is_plugin_hostable(multibus_lv2))

            # Cross-format dedup prefers LV2 over VST3 while preserving VST3-only and active keep_ids
            df_lv2 = AudioPlugin(
                id="lv2.dragonfly_hall",
                name="Dragonfly Hall Reverb",
                format=PluginFormat.LV2,
                category=PluginCategory.SPATIAL,
                path="/home/test/.lv2/DragonflyHallReverb.lv2",
                plugin_uri="https://example.org/df/hall",
                audio_input_ports=["in_l", "in_r"],
                audio_output_ports=["out_l", "out_r"],
            )
            df_vst3 = AudioPlugin(
                id="vst3.dragonflyhallreverb",
                name="DragonflyHallReverb",
                format=PluginFormat.VST3,
                category=PluginCategory.SPATIAL,
                path="/home/test/.vst3/DragonflyHallReverb.vst3",
            )
            rn_mono = AudioPlugin(
                id="lv2.rnnoise_mono",
                name="RNNoise suppression for voice (Mono)",
                format=PluginFormat.LV2,
                category=PluginCategory.NOISE_REDUCTION,
                path="/home/test/.lv2/rnnoise_mono.lv2",
                plugin_uri="https://example.org/rnnoise#mono",
                audio_input_ports=["in"],
                audio_output_ports=["out"],
            )
            rn_vst3 = AudioPlugin(
                id="vst3.rnnoise",
                name="rnnoise",
                format=PluginFormat.VST3,
                category=PluginCategory.NOISE_REDUCTION,
                path="/home/test/.vst3/rnnoise.vst3",
            )
            lsp_vst3 = AudioPlugin(
                id="vst3.lsp-plugins",
                name="lsp-plugins",
                format=PluginFormat.VST3,
                category=PluginCategory.OTHER,
                path="/opt/VST3/lsp-plugins.vst3",
            )
            vst3_only = AudioPlugin(
                id="vst3.valhalla",
                name="Valhalla Supermassive",
                format=PluginFormat.VST3,
                category=PluginCategory.SPATIAL,
                path="/home/test/.vst3/ValhallaSupermassive.vst3",
            )

            all_items = [df_vst3, df_lv2, rn_vst3, rn_mono, lsp_vst3, mono_lv2, vst3_only]
            deduped, hidden = FXChainManager.deduplicate_external_plugins(all_items)
            deduped_ids = {p.id for p in deduped}
            self.assertEqual(hidden, 3)
            self.assertEqual(deduped_ids, {"lv2.dragonfly_hall", "lv2.rnnoise_mono", "lv2.autogain_mono", "vst3.valhalla"})

            # Active channel plugin is preserved even if a higher-priority format exists
            deduped_keep, hidden_keep = FXChainManager.deduplicate_external_plugins(
                all_items, keep_ids={"vst3.dragonflyhallreverb"}
            )
            self.assertEqual(hidden_keep, 2)
            self.assertIn("vst3.dragonflyhallreverb", {p.id for p in deduped_keep})

            # Large pack (>8 plugins in one bundle) defaults OFF unless explicitly enabled or active
            pack = [
                AudioPlugin(
                    id=f"lv2.pack_{i}",
                    name=f"Pack Plugin {i}",
                    format=PluginFormat.LV2,
                    category=PluginCategory.UTILITY,
                    path="/opt/big-pack.lv2",
                    plugin_uri=f"http://example.org/pack/{i}",
                    audio_input_ports=["in"],
                    audio_output_ports=["out"],
                )
                for i in range(10)
            ]
            counts = FXChainManager.get_bundle_plugin_counts(pack + [df_lv2])
            self.assertTrue(
                FXChainManager.is_plugin_globally_enabled(
                    df_lv2, globally_enabled={}, bundle_counts=counts, active_channel_ids=set()
                )
            )
            self.assertFalse(
                FXChainManager.is_plugin_globally_enabled(
                    pack[0], globally_enabled={}, bundle_counts=counts, active_channel_ids=set()
                )
            )
            self.assertTrue(
                FXChainManager.is_plugin_globally_enabled(
                    pack[0], globally_enabled={"lv2.pack_0": True}, bundle_counts=counts, active_channel_ids=set()
                )
            )
            self.assertTrue(
                FXChainManager.is_plugin_globally_enabled(
                    pack[1], globally_enabled={}, bundle_counts=counts, active_channel_ids={"lv2.pack_1"}
                )
            )


if __name__ == "__main__":
    unittest.main()
