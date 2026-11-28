"""Switching back to the source after a completed migration: never two servers with the same identity."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from plex_migrator import cli
from plex_migrator.failsafe import JobJournal
from plex_migrator.models import HostConfig, MigrationOptions
from plex_migrator.ssh_client import CommandResult
from plex_migrator.switchback import check_switchable, new_switch_back_job, run_switch_back
from tests.test_migrator_flows import FakeSSH, FlowTestCase, _inst


class SwitchBackCase(unittest.TestCase):
    def setUp(self) -> None:
        self.state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        p = patch.dict(os.environ, {"PLEX_MIGRATOR_STATE_DIR": self.state_dir})
        p.start()
        self.addCleanup(p.stop)
        self.clients = []
        self.configure = lambda c: None

        def factory(cfg, **kw):
            c = FakeSSH(cfg)
            self.configure(c)
            self.clients.append(c)
            return c

        for p in (patch("plex_migrator.switchback.SSHClient", side_effect=factory),
                  patch("plex_migrator.migrator.time.sleep", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    @property
    def src(self) -> FakeSSH:
        return self.clients[0]

    @property
    def dst(self) -> FakeSSH:
        return self.clients[1]

    def state(self, status="completed", **over) -> dict:
        st = {
            "job_id": "jobX",
            "status": status,
            "source_config": HostConfig(host="old", use_sudo=True, password="pw-src").to_safe_dict(),
            "target_config": HostConfig(host="new", use_sudo=True).to_safe_dict(),
            "options": MigrationOptions(health_timeout_seconds=10).to_dict(),
            "source_info": _inst("src", machine_identifier="abc123").to_dict(),
            "target_info": _inst("dst").to_dict(),
        }
        st.update(over)
        JobJournal(self.state_dir).save("jobX", st)
        return JobJournal(self.state_dir).load("jobX")

    def run_sb(self, state: dict):
        job = new_switch_back_job(state, HostConfig(host="old", use_sudo=True, password="pw-src"),
                                  HostConfig(host="new", use_sudo=True))
        return run_switch_back(state, job, JobJournal(self.state_dir))

    @staticmethod
    def source_healthy(c: FakeSSH) -> None:
        if c.config.host == "old":
            c.rules.insert(0, ("32400/identity", CommandResult(0, '<MediaContainer machineIdentifier="abc123"/>', "", "")))


class TestSwitchBack(SwitchBackCase):
    def test_order_target_down_and_off_before_source_on(self) -> None:
        self.configure = self.source_healthy
        job = self.run_sb(self.state())
        self.assertEqual(job.status, "completed", job.error)
        d, s = self.dst.commands, self.src.commands
        stop = d.index("systemctl stop plexmediaserver")
        confirm = next(i for i, c in enumerate(d) if "echo running || echo stopped" in c)
        disable = d.index("systemctl disable plexmediaserver")
        self.assertLess(stop, confirm)
        self.assertLess(confirm, disable)
        self.assertIn("systemctl enable --now plexmediaserver", s)
        self.assertTrue(any("32400/identity" in c for c in s))
        self.assertFalse(any("systemctl start" in c or "enable" in c for c in d))
        self.assertEqual(JobJournal(self.state_dir).load("jobX")["status"], "switched_back")
        self.assertTrue(job.summary["switched_back"])
        self.assertNotIn("pw-src", Path(self.state_dir, "jobX.json").read_text())

    def test_target_that_does_not_stop_leaves_source_alone(self) -> None:
        with patch("plex_migrator.switchback._wait_until_stopped", return_value=False):
            job = self.run_sb(self.state())
        self.assertEqual(job.status, "failed")
        self.assertIn("NOT started", job.error)
        self.assertFalse(any("enable" in c or "start" in c for c in self.src.commands))
        self.assertEqual(JobJournal(self.state_dir).load("jobX")["status"], "completed")

    def test_target_stop_command_failing_leaves_source_alone(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("systemctl stop", CommandResult(255, "", "unreachable", ""))) \
            if c.config.host == "new" else None
        job = self.run_sb(self.state())
        self.assertEqual(job.status, "failed")
        self.assertFalse(any("enable" in c or "start" in c for c in self.src.commands))

    def test_target_autostart_failure_is_reported_but_source_still_comes_back(self) -> None:
        def cfg(c):
            self.source_healthy(c)
            if c.config.host == "new":
                c.rules.insert(0, ("systemctl disable", CommandResult(1, "", "denied", "")))
        self.configure = cfg
        job = self.run_sb(self.state())
        self.assertEqual(job.status, "completed", job.error)
        self.assertTrue(any(l["level"] == "error" and "autostart on the target" in l["message"] for l in job.logs))
        self.assertIn("systemctl enable --now plexmediaserver", self.src.commands)

    def test_source_start_is_retried_then_fails_cleanly(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("enable --now", CommandResult(1, "", "boom", ""))) \
            if c.config.host == "old" else None
        job = self.run_sb(self.state())
        self.assertEqual(job.status, "failed")
        self.assertEqual(len([c for c in self.src.commands if "enable --now" in c]), 4)
        self.assertFalse(any("systemctl start" in c for c in self.dst.commands))  # target stays stopped

    def test_wrong_server_on_source_counts_as_unhealthy(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("32400/identity", CommandResult(
            0, '<MediaContainer machineIdentifier="other"/>', "", "")))
        job = self.run_sb(self.state())
        self.assertEqual(job.status, "failed")
        self.assertIn("did not answer", job.error)

    def test_docker_hosts(self) -> None:
        self.configure = self.source_healthy
        dk = dict(install_type="docker", container_name="plex", container_runtime="docker")
        st = self.state(source_info=_inst("src", machine_identifier="abc123", **dk).to_dict(),
                        target_info=_inst("dst", **dk).to_dict())
        job = self.run_sb(st)
        self.assertEqual(job.status, "completed", job.error)
        self.assertIn("docker update --restart=no plex", self.dst.commands)
        self.assertIn("docker update --restart=unless-stopped plex && docker start plex", self.src.commands)

    def test_only_completed_jobs(self) -> None:
        self.assertIsNone(check_switchable(self.state("completed")))
        self.assertIsNone(check_switchable(self.state("switched_back")))
        self.assertIn("rollback", check_switchable(self.state("rollback_incomplete")))
        job = self.run_sb(self.state("running"))
        self.assertEqual(job.status, "failed")
        self.assertEqual(self.clients, [])  # nothing was contacted

    def test_passwords_are_cleared_afterwards(self) -> None:
        self.configure = self.source_healthy
        job = self.run_sb(self.state())
        self.assertEqual(job.source_config.password, "")


class TestSwitchBackCLI(SwitchBackCase):
    def test_cli_switch_back_and_jobs_all(self) -> None:
        self.configure = self.source_healthy
        self.state()
        with patch("builtins.input", return_value="y"), patch("getpass.getpass", return_value="pw-src") as gp:
            rc = cli.main(["switch-back", "jobX"])
        self.assertEqual(rc, 0)
        gp.assert_called()  # the journal says the source used a password, so it is asked for (never stored)
        self.assertIn("systemctl enable --now plexmediaserver", self.src.commands)
        self.assertEqual(cli.main(["jobs", "--all"]), 0)

    def test_cli_needs_confirmation(self) -> None:
        self.state()
        with patch("builtins.input", return_value="n"), patch("getpass.getpass", return_value="x"):
            self.assertEqual(cli.main(["switch-back", "jobX"]), 1)
        self.assertEqual(self.clients, [])

    def test_rollback_of_completed_job_points_to_switch_back(self) -> None:
        # Before, `rollback --force` on a completed job would have restarted the target next to the source.
        self.state()
        with patch("sys.stderr") as err:
            self.assertEqual(cli.main(["rollback", "jobX"]), 2)
        self.assertIn("switch-back", "".join(str(c.args[0]) for c in err.write.call_args_list))
        with self.assertRaises(SystemExit):
            cli.main(["rollback", "jobX", "--force"])


class TestSwitchBackAfterRealMigration(FlowTestCase):
    """The journal a real (faked) migration leaves behind is enough to switch back."""

    def test_end_to_end(self) -> None:
        state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state_dir, True)
        with patch.dict(os.environ, {"PLEX_MIGRATOR_STATE_DIR": state_dir}):
            job = self.run_job(MigrationOptions())
            self.assertEqual(job.status, "completed", job.error)
            self.assertIn("systemctl disable plexmediaserver", self.src.commands)
            self.clients.clear()
            with patch("plex_migrator.switchback.SSHClient", side_effect=lambda cfg, **kw: self._mk(cfg)):
                state = JobJournal().load("jobX")
                sb = run_switch_back(state, new_switch_back_job(state, HostConfig(host="old", use_sudo=True),
                                                                HostConfig(host="new", use_sudo=True)))
        self.assertEqual(sb.status, "completed", sb.error)
        self.assertIn("systemctl enable --now plexmediaserver", self.clients[0].commands)
        self.assertIn("systemctl disable plexmediaserver", self.clients[1].commands)

    def _mk(self, cfg):
        c = FakeSSH(cfg)
        self.clients.append(c)
        return c


class TestSwitchBackWeb(SwitchBackCase):
    def setUp(self) -> None:
        super().setUp()
        from plex_migrator.web import JobRegistry, create_server
        self.registry = JobRegistry()
        self.server = create_server(host="127.0.0.1", port=0, registry=self.registry)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path: str, body: dict):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-PM-Token": self.server.api_token})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_switch_back_endpoint(self) -> None:
        self.configure = self.source_healthy
        self.state()
        code, data = self.post("/api/jobs/jobX/switch-back", {"source": {"password": "pw-src"}, "target": {}})
        self.assertEqual(code, 202, data)
        job = self.registry.get(data["job_id"])
        end = time.time() + 10
        while job.status not in ("completed", "failed") and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(self.src.config.host, "old")  # hosts come from the journal, not the request
        self.assertEqual(self.clients[0].config.password, "")  # cleared afterwards

    def test_errors(self) -> None:
        self.assertEqual(self.post("/api/jobs/nope/switch-back", {})[0], 404)
        self.assertEqual(self.post("/api/jobs/..%2Fx/switch-back", {})[0], 400)
        self.state("rollback_incomplete")
        code, data = self.post("/api/jobs/jobX/switch-back", {})
        self.assertEqual(code, 409)
        self.assertIn("rollback", data["error"])


if __name__ == "__main__":
    unittest.main()
