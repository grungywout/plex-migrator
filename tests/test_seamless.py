"""Features that keep the migration invisible to Plex users:
version check, disabling source autostart, media path verification, recreating media mounts."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple
from unittest.mock import patch

from plex_migrator import cli
from plex_migrator.checks import (
    REMOTE_MEDIA_CHECK_SCRIPT,
    autostart_disable_cmd,
    compare_versions,
    detect_plex_version,
    parse_plex_version,
    plex_version_probe,
    summarize_media_check,
    translate_path,
)
from plex_migrator.models import LibrarySection, MigrationOptions, PlexInstallation
from plex_migrator.mounts import (
    MountPlanner,
    classify,
    escape_mount_field,
    parse_mount_table,
    redact_options,
)
from plex_migrator.ssh_client import CommandResult, SSHError
from tests.test_migrator_flows import DATA_DIR, FlowTestCase, _inst


class Recorder:
    """Fake SSH client: first matching (substring, result) rule wins; records commands and stdin."""

    def __init__(self, rules: Optional[List[Tuple[str, CommandResult]]] = None) -> None:
        self.rules = rules or []
        self.calls: List[Tuple[str, Optional[str]]] = []

    def run(self, command, sudo=False, timeout=60, stdin_data=None, check=False):
        self.calls.append((command, stdin_data))
        res = CommandResult(0, "", "", command)
        for sub, out in self.rules:
            if sub in command:
                res = out
                break
        if check and res.returncode != 0:
            raise SSHError(f"exit {res.returncode}: {res.stderr}")
        return res

    @property
    def commands(self) -> List[str]:
        return [c for c, _ in self.calls]


def ok(out: str = "") -> CommandResult:
    return CommandResult(0, out, "", "")


def fail(err: str = "boom", rc: int = 32) -> CommandResult:
    return CommandResult(rc, "", err, "")


# ---------------------------------------------------------------- version -----

class TestPlexVersion(unittest.TestCase):
    def test_parse(self) -> None:
        self.assertEqual(parse_plex_version("1.40.2.8395-c67dce28e"), (1, 40, 2, 8395))
        self.assertEqual(parse_plex_version('version="1.41.0.8992-8463ad060"'), (1, 41, 0, 8992))
        self.assertEqual(parse_plex_version("Linuxserver.io version:- 1.40.2.8395-c67dce28e-ls200"), (1, 40, 2, 8395))
        self.assertIsNone(parse_plex_version("not installed"))

    def test_compare(self) -> None:
        self.assertEqual(compare_versions("1.40.2.8395", "1.41.0.8992")[0], "ok")
        self.assertEqual(compare_versions("1.40.2.8395", "1.40.2.8395")[0], "ok")
        verdict, msg = compare_versions("1.41.0.8992", "1.40.2.8395")
        self.assertEqual(verdict, "older")
        self.assertIn("older than source", msg)
        verdict, msg = compare_versions("1.41.0.8992", "")
        self.assertEqual(verdict, "unknown")
        self.assertIn("target", msg)

    def test_probe_per_install_type(self) -> None:
        self.assertIn("dpkg-query", plex_version_probe(PlexInstallation(install_type="systemd", os_type="linux")))
        docker = plex_version_probe(PlexInstallation(install_type="docker", container_name="plex", container_runtime="docker"))
        self.assertIn("docker exec plex dpkg-query", docker)
        self.assertIn("docker inspect", docker)
        self.assertIn("synopkg version", plex_version_probe(PlexInstallation(install_type="synology")))
        self.assertIn("PlistBuddy", plex_version_probe(PlexInstallation(install_type="macos", os_type="darwin")))
        for p in (plex_version_probe(PlexInstallation(install_type=t)) for t in ("systemd", "snap", "manual")):
            self.assertIn("32400/identity", p)

    def test_probe_runs_in_a_real_shell(self) -> None:
        # Nothing installed here: must exit 0 and print nothing that parses as a version.
        res = subprocess.run(["sh", "-c", plex_version_probe(PlexInstallation(install_type="systemd"))],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 0)

    def test_detect_uses_first_version_found(self) -> None:
        c = Recorder([("32400", ok('\nversion="1.41.1.9057-af5eaea7a"\n1.30.0.1\n'))])
        self.assertEqual(detect_plex_version(c, PlexInstallation(install_type="systemd"), sudo=False), "1.41.1.9057")
        self.assertEqual(detect_plex_version(Recorder(), PlexInstallation(), sudo=False), "")


# ---------------------------------------------------------------- autostart ---

class TestAutostart(unittest.TestCase):
    def test_commands(self) -> None:
        cmd, undo, _ = autostart_disable_cmd(PlexInstallation(install_type="systemd", service_name="plexmediaserver"))
        self.assertEqual(cmd, "systemctl disable plexmediaserver")
        self.assertIn("enable --now", undo)
        cmd, undo, note = autostart_disable_cmd(PlexInstallation(install_type="docker", container_name="plex", container_runtime="docker"))
        self.assertEqual(cmd, "docker update --restart=no plex")
        self.assertIn("compose", note)
        self.assertEqual(autostart_disable_cmd(PlexInstallation(install_type="snap"))[0], "snap stop --disable plexmediaserver")
        cmd, _, note = autostart_disable_cmd(PlexInstallation(install_type="macos", os_type="darwin"))
        self.assertIsNone(cmd)
        self.assertIn("Login Items", note)


# ---------------------------------------------------------------- media check -

class TestMediaCheckScript(unittest.TestCase):
    """Runs the real remote script locally against a small Plex-shaped database."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.chmod(self.tmp, 0o755)
        self.media = Path(self.tmp, "media")
        (self.media / "Movies").mkdir(parents=True)
        (self.media / "Movies" / "Alien (1979).mkv").write_text("x")
        (self.media / "Movies" / "Heat.mkv").write_text("x")
        self.db = os.path.join(self.tmp, "lib.db")
        c = sqlite3.connect(self.db)
        c.executescript("""
            CREATE TABLE library_sections(id INTEGER PRIMARY KEY, name TEXT, section_type INT);
            CREATE TABLE section_locations(id INTEGER PRIMARY KEY, library_section_id INT, root_path TEXT);
            CREATE TABLE media_items(id INTEGER PRIMARY KEY, library_section_id INT, deleted_at INT);
            CREATE TABLE media_parts(id INTEGER PRIMARY KEY, media_item_id INT, file TEXT);
        """)
        c.execute("INSERT INTO library_sections VALUES (1,'Movies',1),(2,'TV',2)")
        c.execute("INSERT INTO section_locations VALUES (1,1,?),(2,2,?)",
                  (f"{self.media}/Movies", f"{self.media}/TV"))
        c.execute("INSERT INTO media_items VALUES (1,1,NULL),(2,1,NULL),(3,1,NULL),(4,1,123)")
        c.execute("INSERT INTO media_parts VALUES (1,1,?),(2,2,?),(3,3,?),(4,4,?)", (
            f"{self.media}/Movies/Alien (1979).mkv",
            f"{self.media}/movies/Heat.mkv",          # wrong capitalisation (macOS -> Linux)
            f"{self.media}/Movies/Gone.mkv",          # missing
            f"{self.media}/Movies/Deleted.mkv",       # deleted item: not sampled
        ))
        c.commit()
        c.close()

    def _run(self, cfg) -> dict:
        res = subprocess.run([sys.executable, "-", self.db, json.dumps(cfg)], input=REMOTE_MEDIA_CHECK_SCRIPT,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_finds_missing_folder_files_and_case_mismatch(self) -> None:
        out = self._run({"uid": None, "gid": None, "translate": [], "samples_per_section": 10})
        self.assertEqual(out["error"], "")
        problems, checked = summarize_media_check(out)
        self.assertEqual(checked, 5)  # 2 roots + 3 non-deleted files
        text = "\n".join(problems)
        self.assertIn("folder missing: [TV]", text)
        self.assertIn("Gone.mkv", text)
        self.assertIn("different capitalisation exists", text)
        self.assertNotIn("Alien", text)
        self.assertNotIn("Deleted.mkv", text)

    def test_translates_container_paths(self) -> None:
        # Plex in Docker sees /data/...; on the host that is <tmp>/media/...
        c = sqlite3.connect(self.db)
        c.execute("UPDATE section_locations SET root_path = '/data/Movies' WHERE id = 1")
        c.execute("UPDATE media_parts SET file = '/data/Movies/Alien (1979).mkv' WHERE id = 1")
        c.commit()
        c.close()
        out = self._run({"translate": [["/data", str(self.media)]], "samples_per_section": 10})
        movies_root = next(i for i in out["items"] if i["path"] == "/data/Movies")
        self.assertTrue(movies_root["exists"] and movies_root["readable"])
        self.assertEqual(movies_root["host_path"], f"{self.media}/Movies")

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "needs root to test as another user")
    def test_readability_is_checked_as_plex_user(self) -> None:
        secret = self.media / "Movies" / "Alien (1979).mkv"
        os.chmod(secret, 0o600)  # owned by root, unreadable for uid 65534
        os.chmod(self.media / "Movies", 0o755)
        os.chmod(self.media, 0o755)
        out = self._run({"uid": 65534, "gid": 65534, "translate": [], "samples_per_section": 10})
        alien = next(i for i in out["items"] if i["path"].endswith("Alien (1979).mkv"))
        self.assertTrue(alien["exists"])
        self.assertFalse(alien["readable"])
        self.assertIn("not readable by the Plex user", "\n".join(summarize_media_check(out)[0]))


class TestTranslatePath(unittest.TestCase):
    def test_longest_prefix(self) -> None:
        pairs = [("/data", "/mnt/nas"), ("/data/movies", "/srv/m")]
        self.assertEqual(translate_path("/data/movies/a.mkv", pairs), "/srv/m/a.mkv")
        self.assertEqual(translate_path("/data/tv/b.mkv", pairs), "/mnt/nas/tv/b.mkv")
        self.assertEqual(translate_path("/database/x", pairs), "/database/x")
        self.assertEqual(translate_path("/data", [("/data", "/mnt/nas/")]), "/mnt/nas")


# ---------------------------------------------------------------- migrator ----

class TestMigratorSeamless(FlowTestCase):
    def test_older_target_version_stops_before_anything_changes(self) -> None:
        job = self.run_job(MigrationOptions(), src_inst=_inst("src", plex_version="1.41.0.8992"),
                           dst_inst=_inst("dst", plex_version="1.40.2.8395"))
        self.assertEqual(job.status, "failed")
        self.assertIn("older than source", job.error)
        self.assertNotIn("systemctl stop", self.src.joined() + self.dst.joined())
        self.stream_mock.assert_not_called()

    def test_older_target_allowed_with_flag(self) -> None:
        job = self.run_job(MigrationOptions(allow_older_target_version=True),
                           src_inst=_inst("src", plex_version="1.41.0.8992"),
                           dst_inst=_inst("dst", plex_version="1.40.2.8395"))
        self.assertEqual(job.status, "completed", job.error)

    def test_unknown_version_only_warns(self) -> None:
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        self.assertTrue(any("Could not determine the Plex version" in l["message"] for l in job.logs))

    def test_source_autostart_disabled_after_clone(self) -> None:
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        self.assertIn("systemctl disable plexmediaserver", self.src.joined())
        self.assertTrue(any("switch back" in l["message"] for l in job.logs))

    def test_source_autostart_untouched_for_fresh_identity_or_opt_out(self) -> None:
        self.run_job(MigrationOptions(clone_identity=False))
        self.assertNotIn("systemctl disable", self.src.joined())
        self.clients.clear()
        self.run_job(MigrationOptions(disable_source_autostart=False))
        self.assertNotIn("systemctl disable", self.src.joined())

    def test_media_problems_abort_before_start_and_roll_back(self) -> None:
        bad = {"items": [{"path": "/mnt/media/Movies", "section": "Movies", "kind": "folder", "exists": False,
                          "readable": False, "host_path": "/mnt/media/Movies", "case_hint": ""}], "error": ""}

        def cfg(c) -> None:
            base = c.python_result
            c.python_result = lambda args: (CommandResult(0, json.dumps(bad), "", "python")
                                            if len(args) == 2 and '"samples_per_section"' in args[1] else base(args))
            c.rules.insert(0, ("then mv '", CommandResult(0, "MOVED\n", "", "")))
        self.configure = cfg
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertEqual(self.step(job, "verify_media"), "failed")
        self.assertIn("missing or unreadable", job.error)
        self.assertEqual(self.step(job, "start_and_verify"), "pending")
        self.assertIn(".pm-failed-jobX", self.dst.joined())   # migrated data moved aside
        self.assertIn("systemctl start", self.src.joined())   # source back up for users

    def test_media_check_can_be_disabled(self) -> None:
        job = self.run_job(MigrationOptions(verify_media_paths=False))
        self.assertEqual(self.step(job, "verify_media"), "skipped")

    def test_no_mounts_requested_skips_step(self) -> None:
        job = self.run_job(MigrationOptions())
        self.assertEqual(self.step(job, "prepare_mounts"), "skipped")

    def test_requested_mount_is_applied_before_services_stop(self) -> None:
        calls = []

        class FakePlanner:
            def __init__(self, *a, **k):
                self.warnings = []

            def plan(self):
                calls.append("plan")

            def apply(self, mps, log, dry_run=False, **kw):
                calls.append(("apply", tuple(mps), dry_run))
                return list(mps)

        with patch("plex_migrator.migrator.MountPlanner", FakePlanner):
            job = self.run_job(MigrationOptions(apply_mounts=["/mnt/media"]))
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(calls, ["plan", ("apply", ("/mnt/media",), False)])
        self.assertEqual(self.step(job, "prepare_mounts"), "completed")

    def test_failing_mount_aborts_without_stopping_anything(self) -> None:
        class BadPlanner:
            def __init__(self, *a, **k):
                self.warnings = []

            def plan(self):
                pass

            def apply(self, *a, **k):
                raise SSHError("Test mount of nas:/media on /mnt/media failed: access denied")

        with patch("plex_migrator.migrator.MountPlanner", BadPlanner):
            job = self.run_job(MigrationOptions(apply_mounts=["/mnt/media"]))
        self.assertEqual(job.status, "failed")
        self.assertIn("access denied", job.error)
        self.assertNotIn("systemctl stop", self.src.joined() + self.dst.joined())


# ---------------------------------------------------------------- mounts ------

PROC_MOUNTS_SRC = """\
/dev/sda2 / ext4 rw,relatime 0 0
nas:/export/media /mnt/media nfs4 rw,relatime,vers=4.2,addr=10.0.0.2 0 0
//nas/tv /mnt/tv cifs rw,relatime,vers=3.0,username=plex,uid=999,gid=999 0 0
/dev/sdb1 /srv/local\\040disk ext4 rw 0 0
nas:/export/music /mnt/music nfs rw 0 0
mergerfs /mnt/pool fuse.mergerfs rw 0 0
"""
FSTAB_SRC = """\
# /etc/fstab
UUID=abcd / ext4 defaults 0 1
nas:/export/media /mnt/media nfs4 defaults,vers=4.2 0 0
//nas/tv /mnt/tv cifs credentials=/root/.smbcred,uid=999,gid=999,password=s3cr3t 0 0
UUID=1234 /srv/local\\040disk ext4 defaults 0 2
"""


def _lib_inst(os_type="linux", **kw) -> PlexInstallation:
    inst = PlexInstallation(os_type=os_type, install_type="systemd", plex_uid=999, plex_gid=999,
                            tools={"systemctl": True}, **kw)
    inst.library_sections = [
        LibrarySection(1, "Movies", 1, ["/mnt/media/Movies"]),
        LibrarySection(2, "TV", 2, ["/mnt/tv"]),
        LibrarySection(3, "Home", 1, ["/srv/local disk/home"]),
        LibrarySection(4, "Music", 8, ["/mnt/music"]),
        LibrarySection(5, "Pool", 1, ["/mnt/pool/x"]),
        LibrarySection(6, "Root", 1, ["/home/plex/films"]),
    ]
    return inst


class TestMountParsing(unittest.TestCase):
    def test_parse_and_escape(self) -> None:
        rows = parse_mount_table(FSTAB_SRC)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[3]["mountpoint"], "/srv/local disk")
        self.assertEqual(escape_mount_field("/srv/local disk"), "/srv/local\\040disk")

    def test_classify_and_redact(self) -> None:
        self.assertEqual(classify("nas:/x", "nfs4"), "nfs")
        self.assertEqual(classify("//nas/x", "cifs"), "cifs")
        self.assertEqual(classify("UUID=1", "ext4"), "local")
        self.assertEqual(classify("mergerfs", "fuse.mergerfs"), "other")
        self.assertEqual(redact_options("credentials=/c,password=hunter2,uid=1"), "credentials=/c,password=***,uid=1")


class TestMountPlanner(unittest.TestCase):
    def _planner(self, dst_mounts="", dst_fstab="", dst_os="linux", dst_uid=1000):
        src = Recorder([("cat /proc/mounts", ok(PROC_MOUNTS_SRC)), ("cat /etc/fstab", ok(FSTAB_SRC))])
        dst = Recorder([("cat /proc/mounts", ok(dst_mounts)), ("cat /etc/fstab", ok(dst_fstab))])
        dst_inst = PlexInstallation(os_type=dst_os, install_type="systemd", plex_uid=dst_uid, plex_gid=dst_uid,
                                    tools={"systemctl": True})
        p = MountPlanner(src, _lib_inst(), True, dst, dst_inst, True)
        p.plan()
        return p, src, dst

    def item(self, p, mp):
        return next(i for i in p.items if i.mountpoint == mp)

    def test_classification(self) -> None:
        p, _, _ = self._planner()
        self.assertTrue(self.item(p, "/mnt/media").portable)
        self.assertTrue(self.item(p, "/mnt/tv").portable)
        self.assertFalse(self.item(p, "/srv/local disk").portable)
        self.assertIn("Local disk", " ".join(self.item(p, "/srv/local disk").notes))
        music = self.item(p, "/mnt/music")
        self.assertFalse(music.portable)
        self.assertIn("Not in /etc/fstab", " ".join(music.notes))
        self.assertFalse(self.item(p, "/mnt/pool").portable)
        self.assertFalse(self.item(p, "/").portable)
        self.assertEqual(self.item(p, "/mnt/media").target_status, "missing")

    def test_proposed_lines(self) -> None:
        p, _, _ = self._planner()
        nfs = self.item(p, "/mnt/media")
        self.assertEqual(nfs.proposed_line, "nas:/export/media /mnt/media nfs4 defaults,vers=4.2,nofail,_netdev,x-systemd.automount 0 0")
        self.assertIn("exports", " ".join(nfs.notes))
        smb = self.item(p, "/mnt/tv")
        self.assertEqual(smb.credentials_file, "/root/.smbcred")
        self.assertIn("uid=1000,gid=1000", smb.proposed_line)  # follows the target's Plex user
        dumped = json.dumps([i.to_dict() for i in p.items])
        self.assertNotIn("s3cr3t", dumped)
        self.assertIn("password=***", smb.proposed_line)

    def test_target_state(self) -> None:
        p, _, _ = self._planner(dst_mounts="nas:/export/media /mnt/media nfs4 rw 0 0\n//other/tv /mnt/tv cifs rw 0 0\n")
        self.assertEqual(self.item(p, "/mnt/media").target_status, "already_mounted")
        tv = self.item(p, "/mnt/tv")
        self.assertEqual(tv.target_status, "conflict")
        self.assertFalse(tv.portable)

    def test_non_linux_target_is_manual(self) -> None:
        p, _, _ = self._planner(dst_os="darwin")
        self.assertFalse(self.item(p, "/mnt/media").portable)

    def test_macos_source_is_not_planned(self) -> None:
        src = Recorder()
        p = MountPlanner(src, _lib_inst(os_type="darwin"), False, Recorder(), PlexInstallation(os_type="linux"), False)
        self.assertEqual(p.plan(), [])
        self.assertIn("macOS", p.warnings[0])

    # -- apply --

    def _apply(self, mp, extra_dst_rules=(), dry_run=False):
        p, src, dst = self._planner()
        src.rules.insert(0, ("cat /root/.smbcred", ok("username=plex\npassword=smbpass\n")))
        dst.rules[:0] = list(extra_dst_rules) + [
            ("mountpoint -q", fail("", 1)),
            ("[ -f /root/.smbcred ]", fail("", 1)),
        ]
        logs = []
        done = p.apply([mp], lambda m, lvl="info": logs.append(m), dry_run=dry_run)
        return done, dst, logs

    def test_apply_nfs_order_and_fstab(self) -> None:
        done, dst, logs = self._apply("/mnt/media")
        self.assertEqual(done, ["/mnt/media"])
        cmds = dst.commands
        idx = lambda sub: next(i for i, c in enumerate(cmds) if sub in c)
        self.assertLess(idx("command -v mount.nfs"), idx("mkdir -p /mnt/media"))
        test_mount = idx("mount -t nfs4")
        self.assertEqual(dst.calls[test_mount][1], "defaults,vers=4.2\n")
        self.assertLess(test_mount, idx("[ -d /mnt/media/Movies ]"))
        self.assertLess(idx("umount /mnt/media"), idx("cp -p /etc/fstab /etc/fstab.pm-backup-"))
        self.assertLess(idx("cp -p /etc/fstab"), idx("findmnt --verify"))
        append = idx("cat >> /etc/fstab")
        self.assertIn("nas:/export/media /mnt/media nfs4 defaults,vers=4.2,nofail,_netdev,x-systemd.automount 0 0",
                      dst.calls[append][1])
        self.assertLess(append, cmds.index("mount /mnt/media"))

    def test_apply_cifs_keeps_secrets_off_command_lines(self) -> None:
        done, dst, logs = self._apply("/mnt/tv")
        everything = "\n".join(dst.commands) + "\n".join(logs)
        self.assertNotIn("s3cr3t", everything)
        self.assertNotIn("smbpass", everything)
        cred = next(s for c, s in dst.calls if "/root/.smbcred.pm_tmp" in c)
        self.assertEqual(cred, "username=plex\npassword=smbpass\n")
        test_opts = next(s for c, s in dst.calls if c.startswith("IFS= read -r o; mount -t cifs"))
        self.assertIn("password=s3cr3t", test_opts)
        appended = next(s for c, s in dst.calls if c == "cat >> /etc/fstab")
        self.assertIn("password=s3cr3t", appended)

    def test_failed_test_mount_leaves_fstab_alone(self) -> None:
        with self.assertRaises(SSHError) as ctx:
            self._apply("/mnt/media", extra_dst_rules=[("mount -t nfs4", fail("mount.nfs4: access denied by server"))])
        self.assertIn("access denied", str(ctx.exception))
        self.assertIn("allows the target's IP", str(ctx.exception))

    def test_library_folder_missing_on_share_fails(self) -> None:
        p, src, dst = self._planner()
        dst.rules[:0] = [("mountpoint -q", fail("", 1)), ("[ -d /mnt/media/Movies ]", fail("", 1))]
        with self.assertRaises(SSHError) as ctx:
            p.apply(["/mnt/media"], lambda m, lvl="info": None)
        self.assertIn("not on it", str(ctx.exception))
        self.assertFalse(any("fstab" in c and "cp -p /etc/fstab /etc/fstab.pm" in c for c in dst.commands))

    def test_mount_from_fstab_failure_restores_backup(self) -> None:
        p, src, dst = self._planner()
        dst.rules[:0] = [("mountpoint -q", fail("", 1)), ("mount /mnt/media", fail("bad option"))]
        with self.assertRaises(SSHError) as ctx:
            p.apply(["/mnt/media"], lambda m, lvl="info": None)
        self.assertIn("fstab restored", str(ctx.exception))
        restore = [c for c in dst.commands if c.startswith("cp -p '/etc/fstab.pm-backup-") or
                   (c.startswith("cp -p /etc/fstab.pm-backup-") and c.endswith(" /etc/fstab"))]
        self.assertTrue(restore, dst.commands)

    def test_findmnt_rejection_does_not_touch_fstab(self) -> None:
        with self.assertRaises(SSHError):
            self._apply("/mnt/media", extra_dst_rules=[("findmnt --verify", CommandResult(1, "[E] parse error", "", ""))])

    def test_missing_helper_is_installed(self) -> None:
        done, dst, _ = self._apply("/mnt/media", extra_dst_rules=[("command -v mount.nfs", fail("", 1))])
        self.assertTrue(any("apt-get install -y nfs-common" in c for c in dst.commands))

    def test_unconfirmable_mounts_rejected(self) -> None:
        p, _, _ = self._planner()
        with self.assertRaises(SSHError):
            p.apply(["/srv/local disk"], lambda m, lvl="info": None)
        with self.assertRaises(SSHError):
            p.apply(["/not/used"], lambda m, lvl="info": None)

    def test_dry_run_changes_nothing(self) -> None:
        done, dst, logs = self._apply("/mnt/media", dry_run=True)
        self.assertEqual(done, [])
        self.assertFalse(any(c.startswith(("mount", "mkdir", "cp ", "cat >>")) for c in dst.commands))
        self.assertTrue(any("[DRY RUN]" in l for l in logs))

    def test_findmnt_accepts_the_generated_line(self) -> None:
        if not shutil.which("findmnt"):
            self.skipTest("findmnt not installed")
        p, _, _ = self._planner()
        from plex_migrator.mounts import _fstab_line
        tab = tempfile.NamedTemporaryFile("w", delete=False, suffix=".fstab")
        os.makedirs("/tmp/pm-mnt-test", exist_ok=True)
        tab.write(_fstab_line("nas:/export/media", "/tmp/pm-mnt-test", "nfs4", "vers=4.2,nofail,_netdev,x-systemd.automount") + "\n")
        tab.close()
        self.addCleanup(os.unlink, tab.name)
        res = subprocess.run(["findmnt", "--verify", "--tab-file", tab.name], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


# ---------------------------------------------------------------- CLI / API ---

class TestCliOptions(unittest.TestCase):
    def test_new_flags_reach_options(self) -> None:
        captured = {}

        class FakeMigrator:
            def __init__(self, job):
                captured["opts"] = job.options
                self.job = job

            def run(self):
                self.job.status = "completed"

        with patch("plex_migrator.cli.PlexMigrator", FakeMigrator):
            rc = cli.main(["migrate", "--source", "a", "--target", "b", "--apply-mount", "/mnt/media",
                           "--apply-mount", "/mnt/tv", "--skip-media-check", "--keep-source-autostart",
                           "--allow-older-target"])
        self.assertEqual(rc, 0)
        o = captured["opts"]
        self.assertEqual(o.apply_mounts, ["/mnt/media", "/mnt/tv"])
        self.assertFalse(o.verify_media_paths)
        self.assertFalse(o.disable_source_autostart)
        self.assertTrue(o.allow_older_target_version)

    def test_defaults_are_safe(self) -> None:
        o = MigrationOptions.from_dict({})
        self.assertTrue(o.verify_media_paths and o.disable_source_autostart)
        self.assertFalse(o.allow_older_target_version)
        self.assertEqual(o.apply_mounts, [])
        self.assertEqual(MigrationOptions.from_dict({"apply_mounts": ["/m", " "]}).apply_mounts, ["/m"])


if __name__ == "__main__":
    unittest.main()
