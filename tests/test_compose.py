"""Media folders inside a Docker Plex container: pre-flight check, compose edit, start, rollback."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from plex_migrator.compose import (
    ComposeEditError,
    ComposeTarget,
    add_volumes_to_compose,
    apply_compose_binds,
    binds_for,
    map_library_path,
    uncovered_paths,
)
from plex_migrator.failsafe import JobJournal
from plex_migrator.models import HostConfig, LibrarySection, MigrationOptions, PathMapping
from plex_migrator.ssh_client import CommandResult, SSHError
from plex_migrator.switchback import new_switch_back_job, run_switch_back
from tests.test_failsafe import FailsafeFlow, _LocalShell
from tests.test_migrator_flows import FakeSSH, _inst

HAVE_COMPOSE = shutil.which("docker") is not None and subprocess.run(
    ["docker", "compose", "version"], capture_output=True).returncode == 0

WOUTER = """# Plex on the new box
services:
  plex:
    image: lscr.io/linuxserver/plex:latest   # pinned below
    network_mode: host
    environment:
      - PUID=1000
      - PGID=1000
    volumes:
      - /opt/plex/config:/config
      - type: bind
        source: /opt/plex/transcode
        target: /transcode
    restart: unless-stopped

  other:
    image: busybox
    volumes:
      - /srv/x:/x
"""


def vols(text: str, svc: str = "plex") -> list:
    return yaml.safe_load(text)["services"][svc].get("volumes")


class TestPaths(unittest.TestCase):
    def test_mapping_uncovered_and_binds(self) -> None:
        self.assertEqual(map_library_path("/mnt/movies1/Films", [PathMapping("/mnt/movies1", "/data/m")]), "/data/m/Films")
        pairs = [("/config", "/opt/plex/config"), ("/data", "/srv/data")]
        self.assertEqual(uncovered_paths(["/data/tv", "/mnt/movies1/Films", "/mnt/stash"], pairs),
                         ["/mnt/movies1/Films", "/mnt/stash"])
        # a library inside a mount binds the whole mount; nested results collapse
        self.assertEqual(binds_for(["/mnt/movies1/Films", "/mnt/movies1/Kids", "/mnt/stash", "/srv/a/b"],
                                   ["/mnt/movies1", "/mnt/stash", "/"]),
                         ["/srv/a/b", "/mnt/stash", "/mnt/movies1"])


class TestComposeEdit(unittest.TestCase):
    def test_appends_to_existing_list_and_keeps_everything_else(self) -> None:
        out = add_volumes_to_compose(WOUTER, "plex", ["/mnt/movies1", "/mnt/tv3"])
        v = vols(out)
        self.assertEqual(v[:2], ["/opt/plex/config:/config", {"type": "bind", "source": "/opt/plex/transcode", "target": "/transcode"}])
        self.assertEqual(v[2:], ["/mnt/movies1:/mnt/movies1:ro,rslave", "/mnt/tv3:/mnt/tv3:ro,rslave"])
        self.assertEqual(vols(out, "other"), ["/srv/x:/x"])  # other services untouched
        self.assertIn("# Plex on the new box", out)
        self.assertIn("# pinned below", out)
        self.assertEqual(yaml.safe_load(out)["services"]["plex"]["restart"], "unless-stopped")

    def test_adds_volumes_key_when_missing(self) -> None:
        text = "services:\n  plex:\n    image: plexinc/pms-docker\n    network_mode: host\n\nvolumes:\n  data: {}\n"
        out = add_volumes_to_compose(text, "plex", ["/mnt/stash"])
        self.assertEqual(vols(out), ["/mnt/stash:/mnt/stash:ro,rslave"])
        self.assertEqual(yaml.safe_load(out)["volumes"], {"data": {}})

    def test_four_space_indent_quoted_key_and_dash_at_key_level(self) -> None:
        text = 'services:\n    "plex":\n        image: x\n        volumes:\n        - /c:/config\n'
        self.assertEqual(vols(add_volumes_to_compose(text, "plex", ["/mnt/a"])), ["/c:/config", "/mnt/a:/mnt/a:ro,rslave"])

    def test_is_idempotent(self) -> None:
        once = add_volumes_to_compose(WOUTER, "plex", ["/mnt/movies1"])
        self.assertEqual(vols(add_volumes_to_compose(once, "plex", ["/mnt/movies1"])), vols(once))

    def test_refuses_what_it_cannot_edit_safely(self) -> None:
        for text, svc in (("services:\n  plex:\n    volumes: [/c:/config]\n", "plex"),
                          ("services:\n\tplex:\n\t\timage: x\n", "plex"),
                          ("services:\n  plex: *base\n", "plex"),
                          (WOUTER, "nope"),
                          ("version: '3'\n", "plex")):
            with self.assertRaises(ComposeEditError):
                add_volumes_to_compose(text, svc, ["/mnt/a"])
        with self.assertRaises(ComposeEditError):
            add_volumes_to_compose(WOUTER, "plex", ["/mnt/a:b"])


@unittest.skipUnless(HAVE_COMPOSE, "docker compose CLI not available")
class TestWithRealDockerCompose(unittest.TestCase):
    """apply_compose_binds against real files, validated by the real `docker compose config`."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = os.path.join(self.tmp, "docker-compose.yml")
        Path(self.file).write_text(WOUTER)
        os.chmod(self.file, 0o640)
        self.ct = ComposeTarget(project="plex", service="plex", working_dir=self.tmp,
                                config_files=[self.file], compose_cmd="docker compose")
        self.logs = []

    def test_edit_validates_keeps_mode_and_backup(self) -> None:
        apply_compose_binds(_LocalShell(), self.ct, ["/mnt/movies1", "/mnt/stash"], False, "job1",
                            lambda m, l="info": self.logs.append(m))
        cfg = json.loads(subprocess.run(["docker", "compose", "-f", self.file, "config", "--format", "json"],
                                        capture_output=True, text=True, cwd=self.tmp, check=True).stdout)
        targets = {v["target"]: v for v in cfg["services"]["plex"]["volumes"]}
        self.assertTrue(targets["/mnt/movies1"]["read_only"])
        self.assertEqual(targets["/mnt/movies1"]["source"], "/mnt/movies1")
        self.assertEqual(targets["/mnt/stash"]["bind"]["propagation"], "rslave")
        self.assertEqual(Path(self.ct.backup).read_text(), WOUTER)
        self.assertEqual(oct(os.stat(self.file).st_mode & 0o777), "0o640")
        self.assertIn("up -d --no-deps plex", self.ct.up_cmd())
        # the restore command really puts the original back
        subprocess.run(["sh", "-c", self.ct.restore_cmd()], check=True)
        self.assertEqual(Path(self.file).read_text(), WOUTER)

    def test_invalid_result_is_rolled_back(self) -> None:
        # An extra file that breaks the project: validation fails, the original file is restored.
        bad = os.path.join(self.tmp, "override.yml")
        Path(bad).write_text("services:\n  plex:\n    volumes: 12\n")
        self.ct.config_files = [self.file, bad]
        with self.assertRaises(SSHError):
            apply_compose_binds(_LocalShell(), self.ct, ["/mnt/movies1"], False, "job2", lambda *a: None)
        self.assertEqual(Path(self.file).read_text(), WOUTER)

    def test_existing_backup_is_never_overwritten(self) -> None:
        Path(self.file + ".pm-backup-job3").write_text("keep me")
        with self.assertRaises(SSHError):
            apply_compose_binds(_LocalShell(), self.ct, ["/mnt/movies1"], False, "job3", lambda *a: None)
        self.assertEqual(Path(self.file + ".pm-backup-job3").read_text(), "keep me")
        self.assertEqual(Path(self.file).read_text(), WOUTER)


COMPOSE_FILE = "/opt/plex/docker-compose.yml"
LABELS = json.dumps({"com.docker.compose.project": "plex", "com.docker.compose.service": "plex",
                     "com.docker.compose.project.working_dir": "/opt/plex",
                     "com.docker.compose.project.config_files": COMPOSE_FILE})


def docker_target(**kw):
    return _inst("dst", install_type="docker", container_name="plex-plex-1", container_runtime="docker", **kw)


def source_with_libraries():
    s = _inst("src")
    s.library_sections = [LibrarySection(1, "Movies", 1, ["/mnt/movies1/Films"]),
                          LibrarySection(2, "TV", 2, ["/mnt/tv3"])]
    return s


class DockerFlow(FailsafeFlow):
    def docker_rules(self, labels=LABELS, config_ok=True):
        def cfg(c: FakeSSH) -> None:
            if c.config.host != "new":
                return
            c.rules[:0] = [
                ("{{range .Mounts}}", CommandResult(0, "/config|/opt/plex/config\n", "", "")),
                ("json .Config.Labels", CommandResult(0, labels + "\n", "", "")),
                ("docker compose version", CommandResult(0, "docker compose\n", "", "")),
                (f"cat {COMPOSE_FILE}", CommandResult(0, WOUTER, "", "")),
                ("config --format json", CommandResult(0, json.dumps({"services": {"plex": {"volumes": [
                    {"target": "/config"}, {"target": "/mnt/movies1/Films"}, {"target": "/mnt/tv3"}]}}}), "", "")
                 if config_ok else CommandResult(1, "yaml: line 3: did not find expected key", "", "")),
            ]
        return cfg

    def run_docker(self, opts: MigrationOptions, **kw):
        return self.run_job(opts, src_inst=source_with_libraries(), dst_inst=docker_target(), **kw)


class TestPreflight(DockerFlow):
    def test_unmapped_libraries_stop_the_migration_before_any_downtime(self) -> None:
        self.configure = self.docker_rules()
        job = self.run_docker(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertIn("not visible inside container plex-plex-1", job.error)
        self.assertIn("-v /mnt/movies1/Films:/mnt/movies1/Films:ro,rslave", job.error)
        self.assertEqual(self.step(job, "prepare_mounts"), "failed")
        self.assertFalse(any(c.startswith(("docker stop", "systemctl stop")) for c in self.src.commands + self.dst.commands))

    def test_mapped_libraries_pass(self) -> None:
        def cfg(c):
            if c.config.host == "new":
                c.rules.insert(0, ("{{range .Mounts}}", CommandResult(0, "/config|/opt/plex/config\n/mnt|/mnt\n", "", "")))
        self.configure = cfg
        job = self.run_docker(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        self.assertFalse(any("up -d" in c for c in self.dst.commands))
        self.assertIn("docker start plex-plex-1", self.dst.commands)

    def test_docker_run_container_gets_instructions(self) -> None:
        self.configure = self.docker_rules(labels="{}")
        job = self.run_docker(MigrationOptions(docker_add_mounts=True))
        self.assertEqual(job.status, "failed")
        self.assertIn("not created with docker compose", job.error)
        self.assertIn("-v /mnt/tv3:/mnt/tv3:ro,rslave", job.error)

    def test_check_off_only_warns(self) -> None:
        self.configure = self.docker_rules()
        job = self.run_docker(MigrationOptions(verify_media_paths=False))
        self.assertEqual(job.status, "completed", job.error)
        self.assertTrue(any("not visible inside container" in l["message"] and l["level"] == "warn" for l in job.logs))


class TestComposeInFlow(DockerFlow):
    def written_compose(self) -> str:
        i = next(i for i, c in enumerate(self.dst.commands) if c.startswith(f"cp -p {COMPOSE_FILE} ") and "cat >" in c)
        return self.dst.stdin[i]

    def test_edit_before_downtime_then_recreate_at_start(self) -> None:
        self.configure = self.docker_rules()
        job = self.run_docker(MigrationOptions(docker_add_mounts=True))
        self.assertEqual(job.status, "completed", job.error)
        d = self.dst.commands
        backup = next(i for i, c in enumerate(d) if c == f"cp -p {COMPOSE_FILE} {COMPOSE_FILE}.pm-backup-jobX")
        stop = d.index("docker stop -t 30 plex-plex-1")
        up = next(i for i, c in enumerate(d) if "up -d --no-deps plex" in c)
        self.assertLess(backup, stop)
        self.assertLess(stop, up)
        self.assertNotIn("docker start plex-plex-1", d)
        self.assertEqual(sorted(vols(self.written_compose())[-2:]),
                         ["/mnt/movies1/Films:/mnt/movies1/Films:ro,rslave", "/mnt/tv3:/mnt/tv3:ro,rslave"])
        self.assertEqual(self.journal()["compose"]["backup"], f"{COMPOSE_FILE}.pm-backup-jobX")
        # the dead man's switch on the target also puts the compose file back
        arm = next(i for i, c in enumerate(d) if "pm-wd-jobX-target" in c and "wd.sh" in c)
        self.assertIn(f"cp -p {COMPOSE_FILE}.pm-backup-jobX {COMPOSE_FILE}", self.dst.stdin[arm])

    def test_failed_validation_restores_file_and_stops_nothing(self) -> None:
        self.configure = self.docker_rules(config_ok=False)
        job = self.run_docker(MigrationOptions(docker_add_mounts=True))
        self.assertEqual(job.status, "failed")
        self.assertIn("did not validate", job.error)
        self.assertIn(f"cp -p {COMPOSE_FILE}.pm-backup-jobX {COMPOSE_FILE}", self.dst.commands)
        self.assertFalse(any(c.startswith("docker stop") for c in self.dst.commands))

    def test_unhealthy_after_recreate_rolls_back_compose_and_recreates_again(self) -> None:
        base = self.docker_rules()

        def cfg(c):
            base(c)
            if c.config.host == "new":
                c.rules.insert(0, ("32400/identity", CommandResult(7, "", "refused", "")))
        self.configure = cfg
        job = self.run_docker(MigrationOptions(docker_add_mounts=True, health_timeout_seconds=10))
        self.assertEqual(job.status, "failed")
        d = self.dst.commands
        first_up = next(i for i, c in enumerate(d) if "up -d --no-deps plex" in c)
        restore = next(i for i, c in enumerate(d) if c == f"cp -p {COMPOSE_FILE}.pm-backup-jobX {COMPOSE_FILE}")
        second_up = max(i for i, c in enumerate(d) if "up -d --no-deps plex" in c)
        self.assertLess(first_up, restore)
        self.assertLess(restore, second_up)  # recreated from the original file, without the new mounts
        self.assertEqual(self.journal()["status"], "rolled_back")

    def test_failure_before_start_restores_compose_and_uses_plain_start(self) -> None:
        self.configure = self.docker_rules()
        job = self.run_docker(MigrationOptions(docker_add_mounts=True),
                              stream=SSHError("Source stream failed (exit 2): tar: boom"))
        self.assertEqual(job.status, "failed")
        self.assertIn(f"cp -p {COMPOSE_FILE}.pm-backup-jobX {COMPOSE_FILE}", self.dst.commands)
        self.assertFalse(any("up -d" in c for c in self.dst.commands))
        self.assertIn("docker start plex-plex-1", self.dst.commands)

    def test_dry_run_changes_nothing(self) -> None:
        self.configure = self.docker_rules()
        job = self.run_docker(MigrationOptions(docker_add_mounts=True, dry_run=True))
        self.assertEqual(job.status, "completed", job.error)
        self.assertFalse(any(c.startswith("cp -p") or "cat >" in c or "up -d" in c for c in self.dst.commands))
        logs = " ".join(l["message"] for l in job.logs)
        self.assertIn("[DRY RUN] Would add to service 'plex'", logs)
        self.assertIn("up -d --no-deps plex", logs)


class TestSwitchBackRestoresCompose(unittest.TestCase):
    def test_restore(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        clients = []

        def factory(cfg, **kw):
            c = FakeSSH(cfg)
            if cfg.host == "old":
                c.rules.insert(0, ("32400/identity", CommandResult(0, "<MediaContainer/>", "", "")))
            clients.append(c)
            return c

        state = {"job_id": "j", "status": "completed",
                 "source_config": HostConfig(host="old").to_safe_dict(), "target_config": HostConfig(host="new").to_safe_dict(),
                 "options": MigrationOptions(health_timeout_seconds=10).to_dict(),
                 "source_info": _inst("src").to_dict(), "target_info": docker_target().to_dict(),
                 "compose": {"file": COMPOSE_FILE, "backup": COMPOSE_FILE + ".pm-backup-j"}}
        with patch("plex_migrator.switchback.SSHClient", side_effect=factory), \
             patch("plex_migrator.migrator.time.sleep", return_value=None):
            job = run_switch_back(state, new_switch_back_job(state, HostConfig(host="old"), HostConfig(host="new")),
                                  JobJournal(tmp))
        self.assertEqual(job.status, "completed", job.error)
        d = clients[1].commands
        stop = d.index("docker stop -t 30 plex-plex-1")
        restore = next(i for i, c in enumerate(d) if f"cp -p '{COMPOSE_FILE}.pm-backup-j' '{COMPOSE_FILE}'" in c
                       or f"cp -p {COMPOSE_FILE}.pm-backup-j {COMPOSE_FILE}" in c)
        self.assertLess(stop, restore)
        self.assertFalse(any("up -d" in c for c in d))  # not recreated: the target stays stopped


class TestDryRunTestMount(unittest.TestCase):
    """The dry run test-mounts NFS shares read-only in a temp folder: an export that refuses the target shows up now."""

    def planner(self, rules):
        from plex_migrator.mounts import MountPlanItem, MountPlanner, _Secret
        dst = FakeSSH(HostConfig(host="new"))
        dst.rules = rules
        p = MountPlanner(FakeSSH(HostConfig(host="old")), _inst("src"), False, dst, _inst("dst"), False)
        item = MountPlanItem(mountpoint="/mnt/movies1", spec="192.168.1.53:/nfs/Movies", fstype="nfs", kind="nfs",
                             options_display="defaults", libraries=["/mnt/movies1/Films"],
                             library_host_paths=["/mnt/movies1/Films"], portable=True, target_status="missing",
                             proposed_line="x")
        p.items = [item]
        p._secrets["/mnt/movies1"] = _Secret(options="nofail,_netdev,x-systemd.automount")
        return p, dst

    def test_refused_export_fails_the_dry_run(self) -> None:
        p, dst = self.planner([("mktemp -d", CommandResult(1, "", "mount.nfs: access denied by server", ""))])
        with self.assertRaises(SSHError) as ctx:
            p.apply(["/mnt/movies1"], lambda *a: None, dry_run=True)
        self.assertIn("allows the target's IP", str(ctx.exception))
        i = next(i for i, c in enumerate(dst.commands) if "mktemp -d" in c)
        self.assertEqual(dst.stdin[i], "ro\n")  # read-only, no fstab-only options
        self.assertFalse(any("fstab" in c for c in dst.commands))

    def test_missing_library_folder_on_the_share(self) -> None:
        p, _ = self.planner([("mktemp -d", CommandResult(0, "MISSING:/Films\n", "", ""))])
        with self.assertRaises(SSHError) as ctx:
            p.apply(["/mnt/movies1"], lambda *a: None, dry_run=True)
        self.assertIn("/mnt/movies1/Films", str(ctx.exception))

    def test_no_helper_installed_skips_with_a_note(self) -> None:
        p, dst = self.planner([("command -v mount.nfs", CommandResult(1, "", "", ""))])
        logs = []
        p.apply(["/mnt/movies1"], lambda m, l="info": logs.append((l, m)), dry_run=True)
        self.assertTrue(any(l == "warn" and "could not be test-mounted" in m for l, m in logs))
        self.assertFalse(any("mktemp" in c or "apt-get" in c for c in dst.commands))

    def test_script_really_runs(self) -> None:
        # Without root the mount itself fails, but the script must be valid shell and clean up its temp dir.
        p, _ = self.planner([])
        cmd_holder = {}

        class Capture(FakeSSH):
            def run(self_, command, sudo=False, timeout=60, stdin_data=None, check=False):
                if "mktemp -d" in command:
                    cmd_holder["cmd"], cmd_holder["stdin"] = command, stdin_data
                    return CommandResult(1, "", "", command)
                return super().run(command, sudo, timeout, stdin_data, check)

        p.dst_client = Capture(HostConfig(host="new"))
        with self.assertRaises(SSHError):
            p.apply(["/mnt/movies1"], lambda *a: None, dry_run=True)
        before = set(Path("/tmp").glob("pm-testmount.*"))
        res = subprocess.run(["sh", "-c", cmd_holder["cmd"].replace("mount -t", "false && mount -t")],
                             input=cmd_holder["stdin"], capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 1)
        self.assertEqual(set(Path("/tmp").glob("pm-testmount.*")), before)  # temp dir removed


if __name__ == "__main__":
    unittest.main()
