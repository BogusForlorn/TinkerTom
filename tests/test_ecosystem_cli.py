import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tinkertom.cli import main, parser


class FakeDashboard:
    instances = []

    def __init__(self, workspace, *, store, port, scheduler_interval):
        self.host, self.port = "127.0.0.1", 43210
        self.args = workspace, store, port, scheduler_interval
        self.closed = 0
        self.started = 0
        self.__class__.instances.append(self)

    def start(self):
        self.started += 1
        return self.host, self.port

    def close(self):
        self.closed += 1


class EcosystemCliTests(unittest.TestCase):
    def test_parser_shape_and_bounds(self):
        args = parser().parse_args(["-C", "/tmp", "radar", "register", "--interest", "python", "--interest", "rust"])
        self.assertEqual(args.radar_command, "register")
        self.assertEqual(args.interest, ["python", "rust"])
        self.assertEqual(parser().parse_args(["radar", "dashboard", "--port", "0", "--interval", "0"]).interval, 0)
        with self.assertRaises(SystemExit):
            parser().parse_args(["radar", "dashboard", "--port", "65536"])
        with self.assertRaises(SystemExit):
            parser().parse_args(["radar", "dashboard", "--interval", "59"])
        self.assertEqual(parser().parse_args(["radar", "send", "--github-id", "7"]).github_id, 7)
        for value in ("0", "-1", str(2**63), "not-an-id"):
            with self.assertRaises(SystemExit):
                parser().parse_args(["radar", "send", "--github-id", value])

    def test_register_and_status_are_stable_and_sanitized(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            with patch.dict("os.environ", {"TINKERTOM_RADAR_HOME": str(Path(temp) / "radar")}, clear=False):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["-C", str(workspace), "radar", "register", "--purpose", "build", "--interest", "python"]), 0)
                registered = json.loads(output.getvalue())
                self.assertTrue(registered["registered"])
                self.assertEqual(registered["annotations"]["interests"], ["python"])
                marker = (workspace / ".tinkertom/.project-id").read_text()
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["-C", str(workspace), "radar", "status"]), 0)
                status = json.loads(output.getvalue())
                self.assertEqual(status["projects"][0]["id"], marker)
                self.assertNotIn(str(workspace), output.getvalue())

    def test_run_forwards_store_home_and_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            with patch.dict("os.environ", {"TINKERTOM_RADAR_HOME": str(workspace / "radar")}, clear=False), \
                    patch("tinkertom.ecosystem_scheduler.run_radar_cycle", return_value={"status": "success"}) as cycle:
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["-C", str(workspace), "radar", "run"]), 0)
                self.assertEqual(json.loads(output.getvalue()), {"status": "success"})
                store = cycle.call_args.args[0]
                self.assertEqual(cycle.call_args.kwargs, {"radar_home": store.root})

    def test_send_selects_current_project_and_calls_delivery_once(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            with patch.dict("os.environ", {"TINKERTOM_RADAR_HOME": str(Path(temp) / "radar")}, clear=False):
                main(["-C", str(workspace), "radar", "register"])
                with patch("tinkertom.ecosystem_delivery.deliver_advisory",
                           return_value={"advisory_id": "adv-1", "status": "delivered"}) as deliver:
                    output = io.StringIO()
                    with redirect_stdout(output):
                        self.assertEqual(main(["-C", str(workspace), "radar", "send", "--github-id", "7"]), 0)
                self.assertEqual(json.loads(output.getvalue()), {"advisory_id": "adv-1", "status": "delivered"})
                self.assertEqual(deliver.call_count, 1)
                from tinkertom.ecosystem import RadarStore
                projects = RadarStore(Path(temp) / "radar").list_projects()
                self.assertEqual(deliver.call_args.args[1], projects[0]["id"])
                self.assertEqual(deliver.call_args.args[2], 7)

    def test_send_requires_registered_current_project(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            with patch.dict("os.environ", {"TINKERTOM_RADAR_HOME": str(workspace / "radar")}, clear=False), \
                patch("tinkertom.ecosystem_delivery.deliver_advisory") as deliver:
                with redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(main(["-C", str(workspace), "radar", "send", "--github-id", "7"]), 2)
                self.assertIn("not registered", error.getvalue())
                deliver.assert_not_called()

    def test_non_send_radar_paths_do_not_deliver(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            with patch.dict("os.environ", {"TINKERTOM_RADAR_HOME": str(workspace / "radar")}, clear=False), \
                    patch("tinkertom.ecosystem_delivery.deliver_advisory") as deliver, \
                    patch("tinkertom.ecosystem_scheduler.run_radar_cycle", return_value={"status": "success"}), \
                    patch("tinkertom.ecosystem_dashboard.DashboardServer", FakeDashboard), \
                    patch("tinkertom.cli.time.sleep", side_effect=KeyboardInterrupt):
                self.assertEqual(main(["-C", str(workspace), "radar", "status"]), 0)
                self.assertEqual(main(["-C", str(workspace), "radar", "run"]), 0)
                self.assertEqual(main(["-C", str(workspace), "radar", "dashboard", "--port", "0", "--interval", "0"]), 0)
                deliver.assert_not_called()

    def test_dashboard_startup_and_close_and_zero_interval(self):
        FakeDashboard.instances.clear()
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp)
            with patch.dict("os.environ", {"TINKERTOM_RADAR_HOME": str(workspace / "radar")}, clear=False), \
                    patch("tinkertom.ecosystem_dashboard.DashboardServer", FakeDashboard), \
                    patch("tinkertom.cli.time.sleep", side_effect=KeyboardInterrupt):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["-C", str(workspace), "radar", "dashboard", "--port", "0", "--interval", "0"]), 0)
                startup = json.loads(output.getvalue())
                self.assertEqual(startup["url"], "http://127.0.0.1:43210")
                self.assertEqual(startup["scheduler"], {"enabled": False, "interval": None})
                self.assertIn("no automatic integration", startup["advisory"])
                self.assertEqual(FakeDashboard.instances[0].closed, 1)
                self.assertEqual(FakeDashboard.instances[0].args[3], None)

    def test_invalid_bounds_return_cli_error(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(main(["radar", "dashboard", "--port", "-1"]), 2)


if __name__ == "__main__":
    unittest.main()
