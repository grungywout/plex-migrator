"""A new Docker Plex on a target without Plex: plan, confirmation, creation at the start, rollback."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

from plex_migrator import cli
from plex_migrator.failsafe import JobJournal
from plex_migrator.migrator import MigrationJob, PlexMigrator
from plex_migrator.models import HostConfig, LibrarySection, MigrationOptions
from plex_migrator.newdocker import (
    NewDockerPlan,
    compose_digest,
    parse_kv,
    plan_binds,
    render_compose,
    resolve_image,
    tags_from_hub,
    target_probe_cmd,
    validate_settings,
)
from plex_migrator.compose import validate_compose
from plex_migrator.ssh_client import CommandResult, SSHError
from plex_migrator.switchback import new_switch_back_job, run_switch_back
from tests.test_failsafe import FailsafeFlow, _LocalShell
from tests.test_migrator_flows import FakeSSH, _inst

HAVE_COMPOSE = shutil.which("docker") is not None and subprocess.run(
    ["docker", "compose", "version"], capture_output=True).returncode == 0

TAG = "1.41.3.9314-a0bfb8370"
DATA = "/opt/plex/config/Library/Application Support/Plex Media Server"
HUB = json.dumps({"results": [{"name": TAG}, {"name": "1.41.3.9314-a0bfb8370-arm64"}]})


def plan(**kw) -> NewDockerPlan:
    d = dict(image=f"plexinc/pms-docker:{TAG}", uid=999, gid=998, tz="Europe/Brussels", binds=["/mnt/movies1", "/mnt/tv3"],
             source_host="old")
    d.update(kw)
    return NewDockerPlan(**d)


class TestRender(unittest.TestCase):
    def test_compose_has_everything_and_parses(self) -> None:
        text = render_compose(plan(devices=["/dev/dri"], group_add=["109"]))
        doc = yaml.safe_load(text)
        svc = doc["services"]["plex"]
        self.assertEqual(doc["name"], "plex-migrated")
        self.assertEqual(svc["image"], f"plexinc/pms-docker:{TAG}")
        self.assertEqual(svc["network_mode"], "host")
        self.assertEqual(svc["restart"], "unless-stopped")
        self.assertEqual(svc["environment"], ["PLEX_UID=999", "PLEX_GID=998", "TZ=Europe/Brussels"])
        self.assertEqual(svc["volumes"], ["/opt/plex/config:/config", "/opt/plex/transcode:/transcode",
                                          "/mnt/movies1:/mnt/movies1:ro,rslave", "/mnt/tv3:/mnt/tv3:ro,rslave"])
        self.assertEqual(svc["devices"], ["/dev/dri:/dev/dri"])
        self.assertEqual(svc["group_add"], ["109"])
        self.assertNotIn("PLEX_CLAIM", text)  # the cloned Preferences.xml holds the token

    def test_paths_with_spaces_and_quotes_survive(self) -> None:
        text = render_compose(plan(binds=['/mnt/My "Films"'], devices=[], tz=""))
        svc = yaml.safe_load(text)["services"]["plex"]
        self.assertIn('/mnt/My "Films":/mnt/My "Films":ro,rslave', svc["volumes"])
        self.assertNotIn("devices", svc)
        self.assertEqual(len(svc["environment"]), 2)

    def test_old_docker_compose_gets_no_name_key(self) -> None:
        self.assertNotIn("\nname:", render_compose(plan(compose_cmd="docker-compose")))
        self.assertIn("\nname: plex-migrated\n", render_compose(plan()))

    def test_code_follows_the_contents(self) -> None:
        a, b = render_compose(plan()), render_compose(plan(uid=1000))
        self.assertEqual(compose_digest(a), compose_digest(render_compose(plan())))
        self.assertNotEqual(compose_digest(a), compose_digest(b))

    def test_paths(self) -> None:
        p = plan()
        self.assertEqual(p.data_dir, DATA)
        self.assertEqual(p.compose_file, "/opt/plex/docker-compose.yml")
        self.assertIn(("/config", "/opt/plex/config"), p.container_pairs())
        self.assertIn(("/mnt/tv3", "/mnt/tv3"), p.container_pairs())
        self.assertIn("down", p.down_cmd())
        self.assertIn("-p plex-migrated -f /opt/plex/docker-compose.yml", p.down_cmd())

    def test_binds(self) -> None:
        self.assertEqual(plan_binds(["/mnt/movies1/Films", "/mnt/movies1/Kids", "/srv/tv"], ["/mnt/movies1"]),
                         ["/srv/tv", "/mnt/movies1"])
        self.assertEqual(plan_binds(["/"], []), [])

    def test_settings_are_checked(self) -> None:
        validate_settings("/opt/plex", "plex", "")
        validate_settings("/srv/docker/plex", "plex-1", "plexinc/pms-docker:latest")
        for d in ("", "/", "/opt", "/opt/../etc", "relative", "/opt/pl;ex", "/opt/a:b"):
            with self.assertRaises(SSHError, msg=d):
                validate_settings(d, "plex", "")
        for n in ("", "-x", "a b", "a;b"):
            with self.assertRaises(SSHError, msg=n):
                validate_settings("/opt/plex", n, "")
        for img in ("nothing", "plexinc/pms-docker:", "plexinc/pms-docker:x;y", "Bad/Repo:1"):
            with self.assertRaises(SSHError, msg=img):
                validate_settings("/opt/plex", "plex", img)


@unittest.skipUnless(HAVE_COMPOSE, "docker compose not installed")
class TestWithRealDockerCompose(unittest.TestCase):
    def test_generated_file_validates(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        p = plan(base_dir=tmp, devices=["/dev/dri"], group_add=["109"], binds=["/mnt/with space", "/mnt/tv3"])
        Path(p.compose_file).write_text(render_compose(p))
        self.assertIsNone(validate_compose(_LocalShell(), p.compose_target(), ["/config"] + p.binds, False))


class TestProbeScript(unittest.TestCase):
    def test_runs_in_a_real_shell(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        out = subprocess.run(["sh", "-c", target_probe_cmd(os.path.join(tmp, "new", "plex"), "pm-test-nothing")],
                             capture_output=True, text=True, timeout=60).stdout
        kv = parse_kv(out)
        self.assertIn(kv["docker"], ("0", "1"))
        self.assertTrue(kv["free"].isdigit() and int(kv["free"]) > 0, out)
        self.assertNotIn("container_exists", kv)
        self.assertNotIn("compose_exists", kv)


class _Shell(FakeSSH):
    pass


class TestResolveImage(unittest.TestCase):
    def client(self, hub_out: str) -> FakeSSH:
        c = FakeSSH(HostConfig(host="new"))
        c.rules.insert(0, ("hub.docker.com", CommandResult(0, hub_out, "", "")))
        return c

    def test_choices(self) -> None:
        logs = []
        log = lambda m, lvl="info": logs.append((lvl, m))  # noqa: E731
        self.assertEqual(resolve_image(self.client(HUB), TAG, "1.41.3.9314", False, log), f"plexinc/pms-docker:{TAG}")
        # only the numbers known: the published tag with that version
        self.assertEqual(resolve_image(self.client(HUB), "", "1.41.3.9314", False, log), f"plexinc/pms-docker:{TAG}")
        # hub unreachable but the full version is known: pulled (and so checked) before downtime
        self.assertEqual(resolve_image(self.client(""), TAG, "1.41.3.9314", False, log), f"plexinc/pms-docker:{TAG}")
        self.assertTrue(any(l == "warn" for l, _ in logs))
        with self.assertRaises(SSHError):
            resolve_image(self.client(""), "", "1.41.3.9314", False, log)
        with self.assertRaisesRegex(SSHError, "beta"):
            resolve_image(self.client(json.dumps({"results": []})), "1.42.0.1-abcdef12", "1.42.0.1", False, log)
        with self.assertRaisesRegex(SSHError, "unknown"):
            resolve_image(self.client(HUB), "", "", False, log)

    def test_hub_parsing(self) -> None:
        self.assertEqual(tags_from_hub("garbage"), [])
        self.assertEqual(tags_from_hub('{"results": [{"name": "a"}, {"x": 1}]}'), ["a"])


# ------------------------------------------------------------------ flows -----------

PROBE_OK = "docker=1\ncompose=docker compose\ncurl=1\napt=1\ndri=1\nrender_gid=109\ntz=Europe/Brussels\nfree=500000000000\n"


def empty_target(**kw):
    d = dict(install_type="manual", service_name="", is_running=False, has_database=False, has_preferences_xml=False,
             data_dir_exists=False, plex_version="", plex_uid=None, plex_gid=None)
    d.update(kw)
    return _inst("dst", **d)


def source():
    s = _inst("src", plex_version="1.41.3.9314", machine_identifier="abc123")
    s.library_sections = [LibrarySection(1, "Movies", 1, ["/mnt/movies1/Films"]),
                          LibrarySection(2, "TV", 2, ["/mnt/tv3"])]
    return s


class NewDockerFlow(FailsafeFlow):
    def rules(self, probe=PROBE_OK, hub=HUB, healthy=True):
        def cfg(c: FakeSSH) -> None:
            if c.config.host == "old":
                c.rules[:0] = [("grep -o 'version=", CommandResult(0, f'version="{TAG}"\n', "", ""))]
                return
            c.rules[:0] = [
                ("command -v docker >/dev/null 2>&1 && echo docker=1", CommandResult(0, probe, "", "")),
                ("hub.docker.com", CommandResult(0, hub, "", "")),
                ("docker compose version", CommandResult(0, "docker compose\n", "", "")),
                ("config --format json", CommandResult(0, json.dumps({"services": {"plex": {"volumes": [
                    {"target": "/config"}, {"target": "/transcode"}, {"target": "/mnt/movies1/Films"},
                    {"target": "/mnt/tv3"}]}}}), "", "")),
                ("{{.State.Running}}", CommandResult(0, "false\n", "", "")),
            ]
            if healthy:
                c.rules.insert(0, ("32400/identity", CommandResult(0, '<MediaContainer machineIdentifier="abc123"/>', "", "")))
            else:
                c.rules.insert(0, ("32400/identity", CommandResult(7, "", "refused", "")))
        return cfg

    def run_new(self, dst_inst=None, confirm=None, stream=7_000_000, **opts):
        o = dict(docker_create=True)
        o.update(opts)
        job = MigrationJob("jobX", HostConfig(host="old", use_sudo=True), HostConfig(host="new", use_sudo=True),
                           MigrationOptions(**o))
        job.confirm = confirm
        kw = {"side_effect": stream} if isinstance(stream, BaseException) else {"return_value": stream}
        with patch("plex_migrator.migrator.discover_plex", side_effect=[source(), dst_inst or empty_target()]), \
             patch("plex_migrator.migrator.stream_pipe_transfer", **kw):
            PlexMigrator(job).run()
        return job

    def code(self) -> str:
        """What the user confirms: the code the dry run shows."""
        self.configure = self.rules()
        dry = self.run_new(dry_run=True)
        self.assertEqual(dry.status, "completed", dry.error)
        self.clients.clear()
        return dry.summary["docker_compose_code"]

    def written(self) -> str:
        i = next(i for i, c in enumerate(self.dst.commands) if "cat > /opt/plex/docker-compose.yml.pm_tmp" in c)
        return self.dst.stdin[i]


class TestDryRun(NewDockerFlow):
    def test_shows_the_whole_plan_and_changes_nothing(self) -> None:
        self.configure = self.rules()
        job = self.run_new(dry_run=True)
        self.assertEqual(job.status, "completed", job.error)
        logs = "\n".join(l["message"] for l in job.logs)
        self.assertIn(f"image: \"plexinc/pms-docker:{TAG}\"", logs)
        self.assertIn("/mnt/movies1/Films:/mnt/movies1/Films:ro,rslave", logs)
        self.assertIn("/dev/dri", logs)
        self.assertIn("[DRY RUN] Would write /opt/plex/docker-compose.yml", logs)
        self.assertIn("up -d --no-deps plex", logs)
        self.assertEqual(job.summary["docker_image"], f"plexinc/pms-docker:{TAG}")
        self.assertEqual(job.summary["docker_compose_code"], compose_digest(job.summary["docker_compose"]))
        self.assertEqual(job.summary["target_data_dir"], DATA)
        for c in self.dst.commands:
            self.assertFalse(c.startswith(("mkdir", "docker pull", "chown")) or "cat >" in c or "up -d" in c, c)

    def test_docker_install_only_in_the_plan(self) -> None:
        self.configure = self.rules(probe="docker=0\ncurl=1\napt=1\nfree=1000000000000\n")
        job = self.run_new(dry_run=True, docker_install=True)
        self.assertEqual(job.status, "completed", job.error)
        self.assertIn("[DRY RUN] Would install Docker", " ".join(l["message"] for l in job.logs))
        self.assertFalse(any("get.docker.com" in c for c in self.dst.commands))


class TestRefusals(NewDockerFlow):
    def refused(self, job, text):
        self.assertEqual(job.status, "failed")
        self.assertIn(text, job.error)
        self.assertEqual(self.step(job, "preflight"), "failed")
        self.assertFalse(any(c.startswith(("systemctl stop", "docker pull", "mkdir")) or "cat >" in c
                             for c in self.src.commands + self.dst.commands))

    def test_live_without_confirmation(self) -> None:
        self.configure = self.rules()
        job = self.run_new()
        self.refused(job, "Confirm the new Docker Plex first")

    def test_different_compose_than_confirmed(self) -> None:
        self.configure = self.rules()
        job = self.run_new(docker_create_confirm="0123456789")
        self.refused(job, "differs from the one you confirmed")

    def test_interactive_no(self) -> None:
        self.configure = self.rules()
        seen = []
        job = self.run_new(confirm=lambda text, code: seen.append((text, code)) or False)
        self.refused(job, "Confirm the new Docker Plex first")
        self.assertIn("plexinc/pms-docker", seen[0][0])

    def test_target_with_plex(self) -> None:
        self.configure = self.rules()
        self.refused(self.run_new(dst_inst=_inst("dst"), docker_create_confirm="x"), "already has a Plex installation")

    def test_port_busy_existing_container_and_project(self) -> None:
        for extra, text in (("port_busy=1\n", "port 32400"), ("container_exists=1\n", "already exists"),
                            ("project_exists=1\n", "plex-migrated")):
            self.clients.clear()
            self.configure = self.rules(probe=extra + PROBE_OK)
            self.refused(self.run_new(dry_run=True), text)

    def test_no_docker_and_not_allowed(self) -> None:
        self.configure = self.rules(probe="docker=0\nfree=1000000000000\n")
        self.refused(self.run_new(dry_run=True), "Docker is not installed")
        self.clients.clear()
        self.configure = self.rules(probe="docker=1\nfree=1000000000000\n")
        self.refused(self.run_new(dry_run=True), "docker compose is not")

    def test_older_image_and_unpublished_version(self) -> None:
        self.configure = self.rules()
        self.refused(self.run_new(dry_run=True, docker_create_image="plexinc/pms-docker:1.40.0.1-abcdef12"), "older")
        self.clients.clear()
        self.configure = self.rules(hub=json.dumps({"results": [{"name": "1.40.0.1-abcdef12"}]}))
        self.refused(self.run_new(dry_run=True), "no plexinc/pms-docker image")

    def test_not_enough_space(self) -> None:
        self.configure = self.rules(probe=PROBE_OK.replace("free=500000000000", "free=1000"))
        self.refused(self.run_new(dry_run=True), "Insufficient free space")


class TestLive(NewDockerFlow):
    def test_created_before_downtime_and_started_at_the_end(self) -> None:
        code = self.code()
        self.configure = self.rules()
        job = self.run_new(docker_create_confirm=code)
        self.assertEqual(job.status, "completed", job.error)
        d, s = self.dst.commands, self.src.commands
        write = next(i for i, c in enumerate(d) if "cat > /opt/plex/docker-compose.yml.pm_tmp" in c)
        pull = d.index(f"docker pull plexinc/pms-docker:{TAG}")
        up = next(i for i, c in enumerate(d) if "up -d --no-deps plex" in c)
        self.assertLess(write, pull)
        self.assertLess(pull, up)
        self.assertIn("systemctl stop plexmediaserver", s)
        self.assertEqual(compose_digest(self.written()), code)  # exactly the file that was confirmed
        svc = yaml.safe_load(self.written())["services"]["plex"]
        self.assertEqual(svc["environment"][:2], ["PLEX_UID=999", "PLEX_GID=999"])  # the source's Plex user
        self.assertEqual(svc["group_add"], ["109"])
        self.assertTrue(any(c.startswith("chown -R 999:999 ") and DATA in c for c in d))
        self.assertFalse(any(c.startswith("docker stop") for c in d))  # nothing ran there before
        self.assertFalse(any("systemctl" in c for c in d))
        self.assertEqual(self.journal()["new_docker"]["image"], f"plexinc/pms-docker:{TAG}")
        self.assertEqual(job.summary["docker_compose_file"], "/opt/plex/docker-compose.yml")

    def test_media_check_uses_the_planned_mounts(self) -> None:
        from plex_migrator import migrator as mig
        seen = []
        real = mig.run_media_check

        def spy(client, db, uid, gid, pairs, sudo):
            seen.append(pairs)
            return real(client, db, uid, gid, pairs, sudo=sudo)
        self.configure = self.rules()
        with patch("plex_migrator.migrator.run_media_check", side_effect=spy):
            job = self.run_new(confirm=lambda t, c: True)
        self.assertEqual(job.status, "completed", job.error)
        self.assertIn(("/mnt/tv3", "/mnt/tv3"), seen[0])
        self.assertIn(("/config", "/opt/plex/config"), seen[0])
        self.assertFalse(any(l["level"] == "warn" and "volume mappings" in l["message"] for l in job.logs))

    def test_interactive_yes(self) -> None:
        self.configure = self.rules()
        job = self.run_new(confirm=lambda text, code: True)
        self.assertEqual(job.status, "completed", job.error)

    def test_docker_installed_first_when_allowed(self) -> None:
        self.configure = self.rules(probe="docker=0\ncurl=1\napt=1\nfree=1000000000000\n")
        job = self.run_new(confirm=lambda t, c: True, docker_install=True)
        self.assertEqual(job.status, "completed", job.error)
        d = self.dst.commands
        inst = next(i for i, c in enumerate(d) if "get.docker.com" in c)
        write = next(i for i, c in enumerate(d) if "cat > /opt/plex/docker-compose.yml.pm_tmp" in c)
        self.assertLess(inst, write)
        self.assertIn("systemctl stop plexmediaserver", self.src.commands)

    def test_failed_pull_stops_before_any_downtime(self) -> None:
        base = self.rules()

        def cfg(c):
            base(c)
            if c.config.host == "new":
                c.rules.insert(0, ("docker pull", CommandResult(1, "", "manifest unknown", "")))
        self.configure = cfg
        job = self.run_new(confirm=lambda t, c: True)
        self.assertEqual(job.status, "failed")
        self.assertIn("Could not pull", job.error)
        self.assertNotIn("systemctl stop plexmediaserver", self.src.commands)

    def test_unhealthy_removes_the_container_and_restarts_the_source(self) -> None:
        self.configure = self.rules(healthy=False)
        job = self.run_new(confirm=lambda t, c: True, health_timeout_seconds=10)
        self.assertEqual(job.status, "failed")
        d = self.dst.commands
        up = next(i for i, c in enumerate(d) if "up -d --no-deps plex" in c)
        down = next(i for i, c in enumerate(d) if c.endswith(" down") and "plex-migrated" in c)
        self.assertLess(up, down)
        self.assertFalse(any(c.startswith("docker start") for c in d))
        self.assertIn("systemctl start plexmediaserver", self.src.commands)
        self.assertEqual(self.journal()["status"], "rolled_back")

    def test_failure_before_start_never_creates_the_container(self) -> None:
        self.configure = self.rules()
        job = self.run_new(confirm=lambda t, c: True, stream=SSHError("Source stream failed (exit 2): tar: boom"))
        self.assertEqual(job.status, "failed")
        self.assertFalse(any("up -d" in c or c.startswith("docker start") for c in self.dst.commands))
        self.assertIn("systemctl start plexmediaserver", self.src.commands)

    def test_rollback_from_the_journal_removes_the_container(self) -> None:
        self.configure = self.rules(healthy=False)
        with patch.object(PlexMigrator, "_rollback", return_value=True):  # as if the tool died before rolling back
            self.run_new(confirm=lambda t, c: True, health_timeout_seconds=10)
        state = JobJournal().load("jobX")
        self.assertTrue(state["target_start_issued"])
        self.clients.clear()
        PlexMigrator.rollback_from_state(state, HostConfig(host="old", use_sudo=True), HostConfig(host="new", use_sudo=True))
        self.assertTrue(any(c.endswith(" down") and "plex-migrated" in c for c in self.clients[1].commands))

    def test_switch_back_stops_and_disables_the_new_container(self) -> None:
        self.configure = self.rules()
        job = self.run_new(confirm=lambda t, c: True)
        self.assertEqual(job.status, "completed", job.error)
        state = JobJournal().load("jobX")
        clients = []

        def factory(cfg, **kw):
            c = FakeSSH(cfg)
            self.rules()(c)
            if cfg.host == "old":
                c.rules.insert(0, ("32400/identity", CommandResult(0, '<MediaContainer machineIdentifier="abc123"/>', "", "")))
            clients.append(c)
            return c
        with patch("plex_migrator.switchback.SSHClient", side_effect=factory):
            sb = run_switch_back(state, new_switch_back_job(state, HostConfig(host="old", use_sudo=True),
                                                            HostConfig(host="new", use_sudo=True)))
        self.assertEqual(sb.status, "completed", sb.error)
        self.assertIn("docker stop -t 30 plex", clients[1].commands)
        self.assertIn("docker update --restart=no plex", clients[1].commands)


class TestCLI(unittest.TestCase):
    def test_options_and_prompt(self) -> None:
        args = cli.build_parser().parse_args(["migrate", "--source", "old", "--target", "new", "--docker-create", "--docker-dir", "/srv/plex",
                                              "--docker-install", "--docker-confirm", "abc"])
        self.assertTrue(args.docker_create and args.docker_install)
        self.assertEqual((args.docker_dir, args.docker_confirm, args.docker_name), ("/srv/plex", "abc", "plex"))
        out = io.StringIO()
        with redirect_stdout(out), patch("builtins.input", return_value="ja"):
            self.assertTrue(cli._confirm_compose("services: {}\n", "c0de"))
        self.assertIn("services: {}", out.getvalue())
        with redirect_stdout(io.StringIO()), patch("builtins.input", return_value=""):
            self.assertFalse(cli._confirm_compose("x", "c0de"))
        with redirect_stdout(io.StringIO()), patch("builtins.input", side_effect=EOFError):
            self.assertFalse(cli._confirm_compose("x", "c0de"))

    def test_options_round_trip(self) -> None:
        o = MigrationOptions.from_dict({"docker_create": True, "docker_create_dir": " /srv/plex ", "docker_install": 1})
        self.assertEqual((o.docker_create, o.docker_create_dir, o.docker_create_name, o.docker_install),
                         (True, "/srv/plex", "plex", True))
        self.assertEqual(MigrationOptions.from_dict(o.to_dict()), o)


if __name__ == "__main__":
    unittest.main()
