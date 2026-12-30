"""Standard-library checks. No database credentials, ports or running services."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "deploy/scripts/redundancy_lab.py"
spec = importlib.util.spec_from_file_location("redundancy_lab", SCRIPT)
lab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lab)


class RedundancyLabTests(unittest.TestCase):
    def test_clean_process_environment(self):
        with patch.dict("os.environ", {"PGHOST": "example.invalid", "PGDATA": "/do-not-use",
                                       "PGUSER": "ignore", "PGSERVICE": "foreign",
                                       "REDIS_URL": "ignore", "DJANGO_SETTINGS_MODULE": "ignored"}):
            env = lab.isolated_env(Path("/tmp/my-lab"))
        self.assertEqual(set(env), {"HOME", "TMPDIR", "PATH", "LC_ALL", "TZ",
                                    "PGCONNECT_TIMEOUT", "PGTZ"})
        self.assertEqual(env["HOME"], "/tmp/my-lab")

    def test_no_implicit_execution_or_custom_target(self):
        for argv in ([], ["--sim"], ["--simulate", "--host", "example.invalid"],
                     ["--simulate", "--pgdata", "/tmp/other"]):
            with self.subTest(argv=argv):
                result = subprocess.run([sys.executable, "-IB", SCRIPT, *argv],
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2)

    def test_active_writer_prevents_promotion(self):
        primary, reserve = Mock(), Mock()
        primary.stopped.return_value = False
        with self.assertRaises(lab.WriterActive):
            lab.Node.promote_after(reserve, primary, "0/12")
        reserve.replayed.assert_not_called()
        reserve.call.assert_not_called()

    def test_unconfirmed_replay_prevents_promotion(self):
        primary, reserve = Mock(), Mock()
        primary.stopped.return_value = True
        reserve.replayed.return_value = False
        with self.assertRaises(lab.ReplicaNotReady):
            lab.Node.promote_after(reserve, primary, "0/12")
        reserve.call.assert_not_called()

    def test_old_socket_prevents_confirmation(self):
        with tempfile.TemporaryDirectory() as work, patch.object(lab, "pg16"):
            node = lab.Node(Path(work), "a")
            node.call = Mock(return_value=Mock(returncode=3))
            self.assertTrue(node.stopped())
            (node.sock / ".s.PGSQL.5432").touch()
            self.assertFalse(node.stopped())

    def test_root_rejected_before_start(self):
        with patch.object(lab.os, "geteuid", return_value=0), patch.object(lab, "Node") as node:
            with self.assertRaises(lab.LabError):
                lab.run()
            node.assert_not_called()

    def test_error_stops_all_nodes_and_cleans_private_directory(self):
        with patch.object(lab.os, "geteuid", return_value=1000), patch.object(lab, "pg16"), \
                patch.object(lab, "exercise", side_effect=lab.LabError("exercise failed")) as run, \
                patch.object(lab.Node, "stop", autospec=True) as stop, \
                patch.object(lab.shutil, "disk_usage", return_value=Mock(free=1024**3)):
            with self.assertRaisesRegex(lab.LabError, "exercise failed"):
                lab.run()
        self.assertEqual([c.args[0].name for c in stop.call_args_list], ["c", "b", "a"])
        self.assertFalse(run.call_args.args[0].root.exists())

    def test_uncertain_shutdown_keeps_directory(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="mb39_test_") as folder:
            scratch = Path(folder)
            with patch.object(lab.os, "geteuid", return_value=1000), patch.object(lab, "pg16"), \
                    patch.object(lab.tempfile, "mkdtemp", return_value=str(scratch)), \
                    patch.object(lab, "exercise"), \
                    patch.object(lab.Node, "stop", side_effect=lab.LabError("busy")), \
                    patch.object(lab.shutil, "disk_usage", return_value=Mock(free=1024**3)):
                with self.assertRaisesRegex(lab.LabError, "Revisar laboratorio"):
                    lab.run()
            self.assertTrue(scratch.exists())


if __name__ == "__main__":
    unittest.main()
