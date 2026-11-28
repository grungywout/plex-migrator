"""Library folders that move later, missing bind sources, and a dry run that shows every problem at once.

Wouter's case: 9 NFS shares (recreated on the target) and 3 local disks on the source (/mnt/data2/tv,
/mnt/data/stash, /mnt/data2/stash) that move later.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import yaml

from plex_migrator import cli
from plex_migrator.models import LibrarySection, MigrationOptions
from plex_migrator.ssh_client import CommandResult, SSHError
from tests.test_compose import COMPOSE_FILE, DockerFlow, docker_target, vols
from tests.test_compose import TestDryRunTestMount as _MountCase
from tests.test_migrator_flows import FakeSSH, _inst
from tests.test_newdocker import NewDockerFlow

LOCAL = ["/mnt/data2/tv", "/mnt/data/stash", "/mnt/data2/stash"]


class FakeItem:
    def __init__(self, mp, kind="nfs"):
        self.mountpoint, self.kind = mp, kind


class FakePlanner:
    """Planner with the NFS mounts on the source; apply() records what it was asked."""
    fail = ""

    def __init__(self, *a, **k):
        self.warnings = []
        self.items = [FakeItem("/mnt/movies1"), FakeItem("/mnt/tv3")]

    def plan(self):
        return self.items

    def apply(self, mps, log, dry_run=False, on_problem=None):
        if self.fail:
            if dry_run and on_problem:
                on_problem(self.fail)
            else:
                raise SSHError(self.fail)
        return [] if dry_run else list(mps)


def wouter_source():
    s = _inst("src")
    s.library_sections = [LibrarySection(1, "Movies", 1, ["/mnt/movies1/Films"]),
                          LibrarySection(2, "TV", 2, ["/mnt/tv3", "/mnt/data2/tv"]),
                          LibrarySection(3, "Stash", 1, ["/mnt/data/stash", "/mnt/data2/stash"])]
    return s


def absent_locals(c: FakeSSH) -> None:
    """On the target host the local folders do not exist (yet)."""
    def answer(cmd):
        return CommandResult(0, "".join(f"ABSENT:{p}\n" for p in LOCAL if f"[ -d {p} ]" in cmd), "", cmd)
    c.rules.insert(0, ("|| echo ABSENT:", answer))


class Flow(DockerFlow):
    def setUp(self) -> None:
        super().setUp()
        FakePlanner.fail = ""
        p = patch("plex_migrator.migrator.MountPlanner", FakePlanner)
        p.start()
        self.addCleanup(p.stop)

    def rules(self, extra=None):
        base = self.docker_rules()

        def cfg(c):
            base(c)
            if c.config.host == "new":
                absent_locals(c)
                targets = ["/config", "/mnt/movies1", "/mnt/tv3"] + LOCAL
                c.rules.insert(0, ("config --format json", CommandResult(0, json.dumps(
                    {"services": {"plex": {"volumes": [{"target": t} for t in targets]}}}), "", "")))
                if extra:
                    extra(c)
        return cfg

    def run_w(self, **opts):
        o = dict(docker_add_mounts=True, apply_mounts=["/mnt/movies1", "/mnt/tv3"])
        o.update(opts)
        return self.run_job(MigrationOptions(**o), src_inst=wouter_source(), dst_inst=docker_target())

    def logs(self, job) -> str:
        return "\n".join(l["message"] for l in job.logs)


class TestWithoutLater(Flow):
    def test_missing_local_folders_are_a_problem_not_empty_bind_mounts(self) -> None:
        self.configure = self.rules()
        job = self.run_w()
        self.assertEqual(job.status, "failed")
        for p in LOCAL:
            self.assertIn(f"--later {p}", job.error)
        self.assertIn("create empty folders", job.error)
        self.assertFalse(any(c.startswith(f"cp -p {COMPOSE_FILE}") for c in self.dst.commands))  # compose untouched
        self.assertNotIn("systemctl stop plexmediaserver", self.src.commands)
        # folders on the NFS mounts this job sets up are not checked: they appear once mounted
        probe = next(c for c in self.dst.commands if "|| echo ABSENT:" in c)
        self.assertNotIn("/mnt/movies1", probe)

    def test_dry_run_keeps_going_and_lists_every_problem(self) -> None:
        FakePlanner.fail = "Test mount of /mnt/movies1 failed: access denied. Check that the NFS export allows the target's IP address."
        self.configure = self.rules()
        job = self.run_w(dry_run=True)
        self.assertEqual(job.status, "failed")
        self.assertIn("found 2 problem(s)", job.error)
        self.assertIn("access denied", job.error)
        self.assertIn("--later /mnt/data2/tv", job.error)
        logs = self.logs(job)
        self.assertIn("[DRY RUN] Would stop source Plex", logs)  # it went on after the first problem
        self.assertIn("[DRY RUN] Would run PRAGMA integrity_check", logs)
        self.assertEqual(self.step(job, "prepare_mounts"), "failed")
        self.assertEqual(self.step(job, "transfer_data"), "completed")

    def test_live_run_still_stops_at_the_first_problem(self) -> None:
        FakePlanner.fail = "Test mount failed"
        self.configure = self.rules()
        job = self.run_w()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, "Test mount failed")


class TestLater(Flow):
    def test_dry_run_passes_and_says_how_plex_starts(self) -> None:
        self.configure = self.rules()
        job = self.run_w(dry_run=True, deferred_paths=LOCAL)
        self.assertEqual(job.status, "completed", job.error)
        logs = self.logs(job)
        self.assertIn("marked to move later", logs)
        # the start is the compose recreate, after the transfer, never a plain start of the old container
        start = next(l for l in job.logs if "[DRY RUN] Would start target Plex" in l["message"])["message"]
        self.assertIn("up -d --no-deps plex", start)
        self.assertNotIn("docker start", logs)
        i_start = [l["message"] for l in job.logs].index(start)
        i_transfer = next(i for i, l in enumerate(job.logs) if "transfer Plex data" in l["message"])
        self.assertLess(i_transfer, i_start)
        add = next(l["message"] for l in job.logs if "Would add to service" in l["message"])
        self.assertNotIn("/mnt/data2/tv", add)
        self.assertIn("/mnt/tv3:/mnt/tv3:ro,rslave", add)
        self.assertIn("Folders to move later", logs)
        self.assertEqual(job.summary["deferred_paths"], LOCAL)
        self.assertFalse(any(c.startswith("cp -p") or "cat >" in c for c in self.dst.commands))

    def test_live_run_leaves_them_out_and_keeps_trash(self) -> None:
        def media(c):
            # the media check finds the NFS folders fine and the local ones missing
            c.python_result = lambda args: CommandResult(0, json.dumps({"items": [
                {"section": "TV", "kind": "folder", "path": "/mnt/tv3", "exists": True, "readable": True},
                {"section": "TV", "kind": "folder", "path": "/mnt/data2/tv", "exists": False, "readable": False},
                {"section": "Stash", "kind": "file", "path": "/mnt/data/stash/a.mkv", "exists": False, "readable": False},
            ]}) if args and str(args[0]).endswith(".db") and "translate" in str(args[-1]) else json.dumps(
                {"counts": {"section_locations": 0, "directories": 0, "media_parts": 0}, "integrity": "ok"}), "", "")
        self.configure = self.rules(media)
        job = self.run_w(deferred_paths=LOCAL, disable_auto_empty_trash=False)
        self.assertEqual(job.status, "completed", job.error)
        i = next(i for i, c in enumerate(self.dst.commands) if c.startswith(f"cp -p {COMPOSE_FILE} ") and "cat >" in c)
        added = vols(self.dst.stdin[i])
        self.assertIn("/mnt/tv3:/mnt/tv3:ro,rslave", added)
        self.assertFalse(any("/mnt/data" in str(v) for v in added))
        prefs = next(s for c, s in zip(self.dst.commands, self.dst.stdin) if "Preferences.xml.pm_tmp" in c)
        self.assertIn('autoEmptyTrash="0"', prefs)  # forced off, although the option said otherwise
        logs = self.logs(job)
        self.assertIn("Automatic trash emptying is turned off", logs)
        self.assertIn("2 not reachable yet, as expected", logs)
        self.assertIn('"/mnt/data2/tv:/mnt/data2/tv:ro,rslave"', logs)  # how to add it later

    def test_without_later_the_media_check_fails(self) -> None:
        def media(c):
            c.python_result = lambda args: CommandResult(0, json.dumps({"items": [
                {"section": "TV", "kind": "folder", "path": "/mnt/data2/tv", "exists": False, "readable": False}]})
                if "translate" in str(args[-1]) else json.dumps({"counts": {}, "integrity": "ok"}), "", "")
        self.configure = self.rules(lambda c: (media(c), c.rules.insert(0, ("|| echo ABSENT:", CommandResult(0, "", "", "")))))
        job = self.run_w()
        self.assertEqual(job.status, "failed")
        self.assertIn("missing or unreadable", job.error)

    def test_options(self) -> None:
        o = MigrationOptions.from_dict({"deferred_paths": "/mnt/data2/tv/\n\n relative\n/\n/mnt/data/stash\n/mnt/data2/tv"})
        self.assertEqual(o.deferred_paths, ["/mnt/data2/tv", "/mnt/data/stash"])
        args = cli.build_parser().parse_args(["migrate", "--source", "a", "--target", "b", "--later", "/mnt/x/", "--later", "/y"])
        self.assertEqual(args.later, ["/mnt/x/", "/y"])


class TestNewDockerLater(NewDockerFlow):
    def test_later_folders_are_not_bound(self) -> None:
        base = self.rules()

        def cfg(c):
            base(c)
            if c.config.host == "new":
                absent_locals(c)
        self.configure = cfg
        src = wouter_source()
        with patch("tests.test_newdocker.source", return_value=src):
            job = self.run_new(dry_run=True, deferred_paths=LOCAL)
        self.assertEqual(job.status, "completed", job.error)
        svc = yaml.safe_load(job.summary["docker_compose"])["services"]["plex"]
        self.assertFalse(any("/mnt/data" in v for v in svc["volumes"]))
        start = next(l["message"] for l in job.logs if "[DRY RUN] Would start target Plex" in l["message"])
        self.assertIn("by creating its new container", start)
        self.assertIn("up -d --no-deps plex", start)

    def test_absent_folder_without_later_is_a_problem(self) -> None:
        base = self.rules()

        def cfg(c):
            base(c)
            if c.config.host == "new":
                absent_locals(c)
        self.configure = cfg
        with patch("tests.test_newdocker.source", return_value=wouter_source()):
            job = self.run_new(dry_run=True)
        self.assertEqual(job.status, "failed")
        self.assertIn("--later /mnt/data2/tv", job.error)


class TestPlannerCollects(_MountCase):
    def test_dry_run_passes_each_problem_on(self) -> None:
        p, _ = self.planner([("mktemp -d", CommandResult(1, "", "mount.nfs: access denied by server", ""))])
        seen = []
        p.apply(["/mnt/movies1", "/mnt/nope"], lambda *a: None, dry_run=True, on_problem=seen.append)
        self.assertEqual(len(seen), 2)
        self.assertIn("not used by any Plex library", seen[0])
        self.assertIn("allows the target's IP", seen[1])
        with self.assertRaises(SSHError):  # without a collector, or in a real run, the first one is raised
            p.apply(["/mnt/nope"], lambda *a: None, dry_run=False, on_problem=seen.append)


if __name__ == "__main__":
    unittest.main()
