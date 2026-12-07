import json
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


class RouteGuardMetadataTests(unittest.TestCase):
    def _make_manager(self, channels, mixes, assigned_apps, channel_states=None):
        from wavecontroller.engine import pipewire_manager as pm_mod

        mgr = pm_mod.PipeWireManager.__new__(pm_mod.PipeWireManager)
        mgr._lock = threading.RLock()
        mgr._route_guard_lock = threading.Lock()
        mgr._last_route_guard_json = None
        mgr.channels = channels
        mgr.mixes = mixes
        mgr.assigned_apps = assigned_apps
        mgr.channel_states = channel_states or {}
        return pm_mod, mgr

    def test_route_guard_tokens_include_known_aliases_and_exclude_generic_words(self):
        from wavecontroller.engine.pipewire_manager import PipeWireManager

        spotify_tokens = PipeWireManager._build_route_guard_tokens(["Spotify"])
        self.assertIn("spotify", spotify_tokens)
        self.assertIn("com.spotify.client", spotify_tokens)
        self.assertNotIn("music", spotify_tokens)

        discord_tokens = PipeWireManager._build_route_guard_tokens(["Discord"])
        self.assertIn("discord", discord_tokens)
        self.assertIn("com.discordapp.discord", discord_tokens)
        self.assertNotIn("chromium", discord_tokens)
        self.assertNotIn("webrtc", discord_tokens)
        self.assertNotIn("webrtc voiceengine", discord_tokens)

        ma_tokens = PipeWireManager._build_route_guard_tokens(["Music Assistant", "music-assistant-companion"])
        self.assertIn("music assistant", ma_tokens)
        self.assertIn("music-assistant-companion", ma_tokens)
        self.assertNotIn("music", ma_tokens)
        self.assertNotIn("assistant", ma_tokens)

        # Explicit chromium assignment is allowed
        chromium_tokens = PipeWireManager._build_route_guard_tokens(["Chromium"])
        self.assertIn("chromium", chromium_tokens)

    def test_route_guard_payload_builds_app_and_exposed_channels_and_skips_sources(self):
        _, mgr = self._make_manager(
            channels=[
                {"id": "mic", "name": "Wave XLR", "type": "source", "expose_sink": False},
                {"id": "desktop_audio", "name": "Desktop Audio", "type": "virtual", "expose_sink": True},
                {"id": "spotify", "name": "Spotify", "type": "app", "expose_sink": False},
                {"id": "media_group", "name": "Media Group", "type": "group", "expose_sink": True},
            ],
            mixes=[
                {"id": "obs_music", "type": "sink"},
                {"id": "personal", "type": "sink"},
                {"id": "muted_mix", "type": "sink"},
            ],
            assigned_apps={
                "mic": ["Microphone"],
                "desktop_audio": [],
                "spotify": ["Spotify"],
                "media_group": ["VLC"],
            },
            channel_states={
                "spotify": {
                    "obs_music": {"enabled": True, "muted": False, "volume": 80},
                    "personal": {"enabled": True, "muted": False, "volume": 80},
                    "muted_mix": {"enabled": True, "muted": True, "volume": 80},
                },
            },
        )

        payload = mgr._build_route_guard_payload()
        self.assertTrue(payload["active"])
        by_id = {entry["id"]: entry for entry in payload["channels"]}
        self.assertEqual(set(by_id.keys()), {"spotify", "media_group"})
        self.assertIsNone(by_id["spotify"]["target_sink"])
        self.assertEqual(
            by_id["spotify"]["target_nodes"],
            [
                "input.WaveController_submix_spotify_personal",
                "input.WaveController_submix_spotify_obs_music",
            ],
        )
        self.assertIn("spotify", by_id["spotify"]["tokens"])
        self.assertEqual(by_id["media_group"]["target_sink"], "WaveController_Channel_media_group")
        self.assertEqual(by_id["media_group"]["target_nodes"], ["WaveController_Channel_media_group"])

    def test_route_guard_disarms_when_no_sink_mixes_exist(self):
        _, mgr = self._make_manager(
            channels=[{"id": "spotify", "name": "Spotify", "type": "app", "expose_sink": False}],
            mixes=[{"id": "chat_mix", "type": "source"}],
            assigned_apps={"spotify": ["Spotify"]},
        )
        payload = mgr._build_route_guard_payload()
        self.assertFalse(payload["active"])
        self.assertEqual(payload["channels"], [])

    def test_publish_deduplicates_and_clear_deletes_metadata(self):
        pm_mod, mgr = self._make_manager(
            channels=[{"id": "spotify", "name": "Spotify", "type": "app", "expose_sink": False}],
            mixes=[{"id": "personal", "type": "sink"}],
            assigned_apps={"spotify": ["Spotify"]},
            channel_states={"spotify": {"personal": {"enabled": True, "muted": False, "volume": 80}}},
        )

        fake_ok = mock.Mock(returncode=0)
        with mock.patch.object(pm_mod.subprocess, "run", return_value=fake_ok) as mock_run:
            mgr._publish_wireplumber_route_guard()
            mgr._publish_wireplumber_route_guard()  # deduplicated
            self.assertEqual(mock_run.call_count, 1)

            cmd = mock_run.call_args.args[0]
            self.assertEqual(cmd[:5], ["pw-metadata", "-n", "default", "0", "wavecontroller.route_guard"])
            parsed = json.loads(cmd[5])
            self.assertTrue(parsed["active"])
            self.assertEqual(parsed["channels"][0]["id"], "spotify")
            self.assertEqual(
                parsed["channels"][0]["target_nodes"],
                ["input.WaveController_submix_spotify_personal"],
            )

            mgr._publish_wireplumber_route_guard(force=True)
            self.assertEqual(mock_run.call_count, 2)

            mgr._clear_wireplumber_route_guard()
            self.assertEqual(mock_run.call_count, 3)
            self.assertEqual(
                mock_run.call_args.args[0],
                ["pw-metadata", "-n", "default", "-d", "0", "wavecontroller.route_guard"],
            )


class RouteGuardPackagingContractTests(unittest.TestCase):
    def test_wireplumber_route_guard_files_and_contracts(self):
        conf = (REPO_ROOT / "data" / "52-wavecontroller-routing.conf").read_text(encoding="utf-8")
        lua = (REPO_ROOT / "data" / "wireplumber" / "wavecontroller-route-guard.lua").read_text(encoding="utf-8")

        self.assertIn("name = linking/wavecontroller-route-guard.lua", conf)
        self.assertIn("type = script/lua", conf)
        self.assertIn("provides = policy.linking.standard", conf)
        self.assertIn("wants = [ hooks.linking.target.wavecontroller-route-guard ]", conf)

        self.assertIn('name = "linking/wavecontroller-route-guard"', lua)
        self.assertIn('name = "linking/wavecontroller-route-guard-rescan"', lua)
        self.assertIn('before = "linking/find-defined-target"', lua)
        self.assertIn('local METADATA_KEY = "wavecontroller.route_guard"', lua)
        self.assertIn("matched.target_nodes", lua)
        self.assertIn("has_external_link_to_any", lua)
        self.assertIn('source:call ("schedule-rescan", "linking")', lua)
        self.assertIn("event:stop_processing ()", lua)
        self.assertIn("is_wavecontroller_live", lua)

    def test_installer_and_packages_include_route_guard(self):
        install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        build_sh = (REPO_ROOT / "scripts" / "build_packages.sh").read_text(encoding="utf-8")
        spec = (REPO_ROOT / "packaging" / "rpm" / "wavecontroller.spec").read_text(encoding="utf-8")

        for content in (install_sh, build_sh, spec):
            self.assertIn("52-wavecontroller-routing.conf", content)
            self.assertIn("wavecontroller-route-guard.lua", content)


if __name__ == "__main__":
    unittest.main()
