import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from wavecontroller.utils import pipewire_utils as pwu

REPO_ROOT = Path(__file__).resolve().parent.parent


class PipeWireUtilsNativeControlTests(unittest.TestCase):
    def setUp(self):
        pwu.invalidate_pw_dump_cache()

    def tearDown(self):
        pwu.invalidate_pw_dump_cache()

    def test_safe_pw_dump_uses_native_client_when_connected(self):
        fake_ctrl = mock.Mock()
        fake_ctrl.is_connected.return_value = True
        fake_ctrl.get_dump.return_value = [
            {"id": 42, "type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "WaveController_personal_Sink"}}}
        ]

        with mock.patch.object(pwu, "_get_pw_control", return_value=fake_ctrl), \
             mock.patch.object(pwu.subprocess, "check_output") as mock_cli:
            data = pwu.safe_pw_dump(force_refresh=True)

        mock_cli.assert_not_called()
        fake_ctrl.get_dump.assert_called_once()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], 42)
        self.assertEqual(data[0]["info"]["params"], {})

    def test_ports_links_and_incoming_links_use_native_client_without_subprocesses(self):
        fake_ctrl = mock.Mock()
        fake_ctrl.is_connected.return_value = True
        fake_ctrl.list_ports.return_value = ["101 Spotify:output_FL", "102 Spotify:output_FR"]
        fake_ctrl.list_links_map.return_value = {
            "101": {"201", "wave_meter_spotify:input_FL", "201 wave_meter_spotify:input_FL"},
            "Spotify:output_FL": {"201", "wave_meter_spotify:input_FL", "201 wave_meter_spotify:input_FL"},
            "101 Spotify:output_FL": {"201", "wave_meter_spotify:input_FL", "201 wave_meter_spotify:input_FL"},
        }
        fake_ctrl.link_ports.return_value = True
        fake_ctrl.unlink_ports.return_value = True

        with mock.patch.object(pwu, "_get_pw_control", return_value=fake_ctrl), \
             mock.patch.object(pwu.subprocess, "check_output") as mock_out, \
             mock.patch.object(pwu.subprocess, "run") as mock_run:
            ports = pwu.pw_list_ports("out", with_ids=True)
            links_map = pwu.pw_list_links_map()
            incoming_ids = pwu.pw_list_incoming_links(with_ids=True)
            incoming_clean = pwu.pw_list_incoming_links(with_ids=False)
            self.assertTrue(pwu.pw_link_ports("101", "201"))
            self.assertTrue(pwu.pw_unlink_ports("101", "201"))

        mock_out.assert_not_called()
        mock_run.assert_not_called()
        self.assertEqual(ports, ["101 Spotify:output_FL", "102 Spotify:output_FR"])
        self.assertIn("201", links_map["101"])
        self.assertEqual(incoming_ids, {"wave_meter_spotify:input_FL": {"101 Spotify:output_FL"}})
        self.assertEqual(incoming_clean, {"wave_meter_spotify:input_FL": {"Spotify:output_FL"}})

    def test_create_adapter_node_fallback_strictly_obeys_node_reference_contract(self):
        fake_ctrl = mock.Mock()
        fake_ctrl.is_connected.return_value = False
        fake_ok = mock.Mock(returncode=0)

        with mock.patch.object(pwu, "_get_pw_control", return_value=fake_ctrl), \
             mock.patch.object(pwu.subprocess, "run", return_value=fake_ok) as mock_run:
            ok = pwu.pw_create_adapter_node(
                node_name="WaveController_chat_Source",
                description="WaveController Chat Mix",
                media_class="Audio/Source/Virtual",
                node_hidden=False,
                extra_props={
                    "node.always-process": "true",
                    "node.passive": "true",
                },
            )

        self.assertTrue(ok)
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:3], ["pw-cli", "create-node", "adapter"])
        arg = cmd[3]
        self.assertIn("factory.name=support.null-audio-sink", arg)
        self.assertIn('node.name="WaveController_chat_Source"', arg)
        self.assertIn("media.class=Audio/Source/Virtual", arg)
        self.assertIn("object.linger=true", arg)
        self.assertNotIn("node.always-process", arg)
        self.assertNotIn("node.passive", arg)

    def test_metadata_helpers_route_natively_and_fall_back_when_offline(self):
        fake_ctrl = mock.Mock()
        fake_ctrl.is_connected.return_value = True
        fake_ctrl.set_metadata.return_value = True
        fake_ctrl.delete_metadata.return_value = True
        fake_ctrl.get_metadata.return_value = '{"name":"alsa_output.wave"}'

        with mock.patch.object(pwu, "_get_pw_control", return_value=fake_ctrl), \
             mock.patch.object(pwu.subprocess, "run") as mock_run, \
             mock.patch.object(pwu.subprocess, "check_output") as mock_out:
            self.assertTrue(pwu.pw_set_metadata("default", 0, "default.audio.source", '{"name":"x"}'))
            self.assertTrue(pwu.pw_delete_metadata("default", 99, "target.object"))
            self.assertEqual(pwu.pw_get_metadata("default", 0, "default.audio.sink"), '{"name":"alsa_output.wave"}')

        mock_run.assert_not_called()
        mock_out.assert_not_called()

        # Offline fallback
        fake_ctrl.is_connected.return_value = False
        with mock.patch.object(pwu, "_get_pw_control", return_value=fake_ctrl), \
             mock.patch.object(
                 pwu.subprocess,
                 "check_output",
                 return_value="Found \"default\" metadata 35\nupdate: id:0 key:'default.audio.sink' value:'{\"name\":\"alsa_output.wave\"}' type:'Spa:String:JSON'\n",
             ):
            self.assertEqual(pwu.pw_get_metadata("default", 0, "default.audio.sink"), '{"name":"alsa_output.wave"}')


class PipeWireManagerNativeEventTests(unittest.TestCase):
    def _make_manager(self):
        from wavecontroller.engine import pipewire_manager as pm_mod

        mgr = pm_mod.PipeWireManager.__new__(pm_mod.PipeWireManager)
        mgr.running = True
        mgr._is_sleeping = False
        mgr._lock = threading.RLock()
        mgr._route_guard_lock = threading.Lock()
        mgr._last_route_guard_json = None
        mgr.channels = [{"id": "spotify", "name": "Spotify", "type": "app", "expose_sink": False}]
        mgr.mixes = [{"id": "personal", "type": "sink"}]
        mgr.assigned_apps = {"spotify": ["Spotify"]}
        mgr.channel_states = {"spotify": {"personal": {"enabled": True, "muted": False, "volume": 80}}}
        return pm_mod, mgr

    def test_stream_events_schedule_reconcile(self):
        _, mgr = self._make_manager()
        mgr._schedule_stream_watch_reconcile = mock.Mock()

        for ev in ("stream_node_added", "stream_node_running", "stream_port_added"):
            mgr._on_pw_control_event(ev, {"event": ev, "id": 123})

        self.assertEqual(mgr._schedule_stream_watch_reconcile.call_count, 3)

    def test_route_guard_publish_and_clear_use_native_client_when_connected(self):
        pm_mod, mgr = self._make_manager()

        with mock.patch.object(pm_mod.pw_control, "is_connected", return_value=True), \
             mock.patch.object(pm_mod.pw_control, "set_metadata", return_value=True) as mock_set, \
             mock.patch.object(pm_mod.pw_control, "delete_metadata", return_value=True) as mock_del, \
             mock.patch.object(pm_mod.subprocess, "run") as mock_run:
            mgr._publish_wireplumber_route_guard()
            mgr._publish_wireplumber_route_guard()  # deduplicated
            self.assertEqual(mock_set.call_count, 1)
            args = mock_set.call_args.args
            self.assertEqual(args[:3], ("default", 0, "wavecontroller.route_guard"))
            parsed = json.loads(args[3])
            self.assertTrue(parsed["active"])
            self.assertEqual(mock_set.call_args.kwargs.get("value_type"), "Spa:String:JSON")

            mgr._clear_wireplumber_route_guard()
            mock_del.assert_called_once_with("default", 0, "wavecontroller.route_guard", timeout=2.0)
            mock_run.assert_not_called()

    def test_installer_provisions_native_pw_control_binary(self):
        install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        self.assertIn("native/pw-control/build.sh", install_sh)
        self.assertIn("${INSTALL_DIR}/bin/wavecontroller-pw-control", install_sh)


if __name__ == "__main__":
    unittest.main()
