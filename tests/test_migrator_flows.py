"""Orchestration paths of PlexMigrator: failures, cancellation, backups, transfer modes, fallbacks."""

from __future__ import annotations

import json
import shlex
import os
import shutil
import sqlite3
import tempfile
import unittest
from typing import Callable, List, Optional
from unittest.mock import patch

from plex_migrator.migrator import MigrationJob, PlexMigrator
from plex_migrator.models import HostConfig, MigrationOptions, PathMapping, PlexInstallation
from plex_migrator.ssh_client import CommandResult, SSHError

DATA_DIR = "/var/lib/plexmediaserver/Library/Application Support/Plex Media Server"


def _inst(role: str, **overrides) -> PlexInstallation:
    kw = dict(
        os_type="linux",
        install_type="systemd",
        service_name="plexmediaserver",
        data_dir=DATA_DIR,
        data_dir_exists=True,
        is_running=True,
        plex_uid=999,
        plex_gid=999,
        total_size_bytes=10_000_000,
        cache_size_bytes=2_000_000,
        logs_size_bytes=500_000,
        free_space_bytes=100_000_000,
        server_name=f"Plex-{role}",
        has_preferences_xml=True,
        has_database=True,
        tools={"tar": True, "zstd": True, "gzip": True, "rsync": True, "python3": True},
    )
    kw.update(overrides)
    return PlexInstallation(**kw)


class FakeSSH:
    """Scriptable fake for SSHClient. `rules` is a list of (substring, CommandResult | callable)."""

    def __init__(self, config: HostConfig, **kwargs) -> None:
        self.config = config
        self.commands: List[str] = []
        self.stdin: List[Optional[str]] = []
        self.rules: list = []
        self.python_result: Callable[[list], CommandResult] = lambda args: CommandResult(
            0, json.dumps({"counts": {"section_locations": 0, "directories": 0, "media_parts": 0}, "integrity": "ok"}), "", "python"
        )
        self.closed = False

    def target_spec(self) -> str:
        return f"{self.config.user}@{self.config.host}" if self.config.user else self.config.host

    def test_connection(self) -> CommandResult:
        return CommandResult(0, "PLEX_MIGRATOR_OK", "", "test")

    def run(self, command: str, sudo: bool = False, timeout=60, stdin_data=None, check: bool = False) -> CommandResult:
        self.commands.append(command)
        self.stdin.append(stdin_data)
        res = None
        for substr, out in self.rules:
            if substr in command:
                res = out(command) if callable(out) else out
                break
        if res is None:
            if "echo running || echo stopped" in command:
                res = CommandResult(0, "stopped\n", "", command)
            elif "echo 1 || echo 0" in command:
                res = CommandResult(0, "1\n", "", command)
            elif command.startswith("cat ") and "Preferences.xml" in command:
                res = CommandResult(0, '<Preferences FriendlyName="T" MachineIdentifier="id1" PlexOnlineToken="tok"/>', "", command)
            elif "echo ARMED" in command:  # failsafe armed
                res = CommandResult(0, "ARMED\n", "", command)
            elif "echo ROLLBACK_OK" in command:  # the target restore script succeeding
                res = CommandResult(0, "ROLLBACK_OK\n", "", command)
            elif "32400/identity" in command:
                res = CommandResult(0, "<MediaContainer/>", "", command)
            else:
                res = CommandResult(0, "", "", command)
        if check and res.returncode != 0:
            raise SSHError(f"Remote command failed (exit {res.returncode}): {res.stderr}")
        return res

    def run_python(self, script: str, args=None, sudo: bool = False, timeout: int = 60) -> CommandResult:
        self.commands.append(f"python:{args}")
        self.stdin.append(script)
        return self.python_result(args or [])

    def close(self) -> None:
        self.closed = True

    def joined(self) -> str:
        return "\n".join(self.commands)


class FlowTestCase(unittest.TestCase):
    """Runs PlexMigrator with fake SSH clients; `self.src` / `self.dst` are the created fakes."""

    def setUp(self) -> None:
        self.clients: List[FakeSSH] = []
        self.configure: Callable[[FakeSSH], None] = lambda c: None

        def factory(cfg, **kw):
            c = FakeSSH(cfg)
            self.configure(c)
            self.clients.append(c)
            return c

        patches = [
            patch("plex_migrator.migrator.SSHClient", side_effect=factory),
            patch("plex_migrator.migrator.time.sleep", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    @property
    def src(self) -> FakeSSH:
        return self.clients[0]

    @property
    def dst(self) -> FakeSSH:
        return self.clients[1]

    def run_job(self, opts: MigrationOptions, src_inst=None, dst_inst=None,
                src_cfg: Optional[HostConfig] = None, dst_cfg: Optional[HostConfig] = None,
                stream=7_000_000) -> MigrationJob:
        job = MigrationJob("jobX", src_cfg or HostConfig(host="old", use_sudo=True),
                           dst_cfg or HostConfig(host="new", use_sudo=True), opts)
        stream_kw = {"side_effect": stream} if (callable(stream) or isinstance(stream, BaseException)) else {"return_value": stream}
        with patch("plex_migrator.migrator.discover_plex", side_effect=[src_inst or _inst("src"), dst_inst or _inst("dst")]), \
             patch("plex_migrator.migrator.stream_pipe_transfer", **stream_kw) as self.stream_mock:
            PlexMigrator(job).run()
        return job

    def step(self, job: MigrationJob, step_id: str) -> str:
        return next(s.status for s in job.steps if s.id == step_id)


class TestPreflightFailures(FlowTestCase):
    def test_missing_source_data_dir(self) -> None:
        job = self.run_job(MigrationOptions(), src_inst=_inst("src", data_dir_exists=False))
        self.assertEqual(job.status, "failed")
        self.assertIn("does not exist", job.error)
        self.assertEqual(self.step(job, "preflight"), "failed")

    def test_rsync_required_for_direct_rsync(self) -> None:
        tools = {"tar": True, "rsync": False}
        job = self.run_job(MigrationOptions(transfer_mode="direct_rsync"), dst_inst=_inst("dst", tools=tools))
        self.assertEqual(job.status, "failed")
        self.assertIn("rsync", job.error)

    def test_tar_required_for_relay(self) -> None:
        job = self.run_job(MigrationOptions(), src_inst=_inst("src", tools={"tar": False}))
        self.assertEqual(job.status, "failed")
        self.assertIn("tar", job.error)

    def test_excluded_cache_and_logs_reduce_space_estimate(self) -> None:
        # 10 MB total - 2 MB cache - 0.5 MB logs = 7.5 MB (*1.05 = 7.875 MB) fits in 8 MB free
        job = self.run_job(MigrationOptions(dry_run=True), dst_inst=_inst("dst", free_space_bytes=8_000_000))
        self.assertEqual(job.status, "completed")
        self.assertEqual(job.estimated_bytes, 7_500_000)

        job = self.run_job(MigrationOptions(dry_run=True, exclude_cache=False), dst_inst=_inst("dst", free_space_bytes=8_000_000))
        self.assertEqual(job.status, "failed")
        self.assertIn("Insufficient free space", job.error)

    def test_clients_are_always_closed(self) -> None:
        self.run_job(MigrationOptions(), src_inst=_inst("src", data_dir_exists=False))
        self.assertTrue(self.src.closed and self.dst.closed)


class TestFailuresMidMigration(FlowTestCase):
    def test_transfer_failure_marks_step_and_leaves_later_steps_pending(self) -> None:
        job = self.run_job(MigrationOptions(), stream=SSHError("Source stream failed (exit 2): tar: boom"))
        self.assertEqual(job.status, "failed")
        self.assertIn("tar: boom", job.error)
        self.assertEqual(self.step(job, "stop_services"), "completed")
        self.assertEqual(self.step(job, "transfer_data"), "failed")
        for later in ("configure_target", "fix_ownership", "start_and_verify"):
            self.assertEqual(self.step(job, later), "pending")
        # Rollback: the restore script removes the partial staging dir (only if it carries our marker),
        # target data untouched, both servers restarted.
        script = next(c for c in self.dst.commands if "echo ROLLBACK_OK" in c)
        self.assertIn("S='" + DATA_DIR + ".pm-incoming-jobX'", script)
        self.assertIn('rm -rf "$S"', script)
        self.assertNotIn("mv '" + DATA_DIR + "'", self.dst.joined())
        self.assertIn("systemctl start", self.src.joined())
        self.assertIn("systemctl start", self.dst.joined()[self.dst.joined().index("ROLLBACK_OK"):])

    def test_source_that_does_not_stop_aborts_before_transfer(self) -> None:
        self.configure = lambda c: c.rules.append(("echo running || echo stopped", CommandResult(0, "running\n", "", "")))
        with patch("plex_migrator.migrator._wait_until_stopped",
                   side_effect=lambda client, *a, **k: client is not self.src):
            job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertIn("failed to stop cleanly", job.error)
        self.stream_mock.assert_not_called()

    def test_target_that_does_not_stop_aborts_before_transfer(self) -> None:
        with patch("plex_migrator.migrator._wait_until_stopped",
                   side_effect=lambda client, *a, **k: client is not self.dst):
            job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertIn("Target Plex is still running", job.error)
        self.stream_mock.assert_not_called()

    def test_failure_after_swap_restores_previous_target_data(self) -> None:
        def cfg(c: FakeSSH) -> None:
            c.python_result = lambda args: CommandResult(0, json.dumps({"counts": {}, "integrity": "corrupt"}), "", "python")
            c.rules.insert(0, ("then mv '", CommandResult(0, "MOVED\n", "", "")))
        self.configure = cfg
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        cmds = self.dst.commands
        # One idempotent script: migrated copy aside to .pm-failed-<job>, then the previous data back.
        restore = next(i for i, c in enumerate(cmds) if "echo ROLLBACK_OK" in c)
        script = cmds[restore]
        self.assertIn(".pm-failed-jobX", script)
        self.assertIn(".pm-backup-", script)
        self.assertLess(script.index('mv "$D" "$F"'), script.index('mv "$B" "$D"'))
        self.assertIn("systemctl start", "\n".join(cmds[restore:]))

    def test_integrity_check_failure(self) -> None:
        def cfg(c: FakeSSH) -> None:
            c.python_result = lambda args: CommandResult(
                0, json.dumps({"counts": {}, "integrity": "*** in database main *** Page 12 is never used"}), "", "python")
        self.configure = cfg
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertEqual(self.step(job, "configure_target"), "failed")
        self.assertIn("Page 12", job.error)
        self.assertEqual(self.step(job, "start_and_verify"), "pending")

    def test_remote_sqlite_script_error(self) -> None:
        def cfg(c: FakeSSH) -> None:
            c.python_result = lambda args: CommandResult(1, "", "sqlite3.OperationalError: database is locked", "python")
        self.configure = cfg
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertIn("database is locked", job.error)

    def test_unknown_transfer_mode(self) -> None:
        job = self.run_job(MigrationOptions(transfer_mode="carrier_pigeon"))
        self.assertEqual(job.status, "failed")
        self.assertIn("Unknown transfer_mode", job.error)


class TestCancellation(FlowTestCase):
    def test_cancel_before_start(self) -> None:
        job = MigrationJob("c1", HostConfig(host="a"), HostConfig(host="b"), MigrationOptions())
        job.cancel_event.set()
        with patch("plex_migrator.migrator.discover_plex") as disc:
            PlexMigrator(job).run()
        self.assertEqual(job.status, "cancelled")
        disc.assert_not_called()

    def test_cancel_during_transfer(self) -> None:
        def stream(**kw):
            kw["cancel_event"].set()
            raise SSHError("Migration cancelled by user")

        job = self.run_job(MigrationOptions(), stream=stream)
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(self.step(job, "transfer_data"), "failed")


class TestBackupAndConfigure(FlowTestCase):
    def test_transfer_goes_to_staging_then_swaps_in(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("then mv '", CommandResult(0, "MOVED\n", "", "")))
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        staging = DATA_DIR + ".pm-incoming-jobX"
        self.assertIn("Plex Media Server.pm-incoming-jobX", self.stream_mock.call_args.kwargs["target_cmd"])
        cmds = self.dst.commands
        mkdir = cmds.index(f"mkdir -p '{staging}'")
        move_old = next(i for i, c in enumerate(cmds) if c.startswith(f"if [ -e '{DATA_DIR}' ]; then mv"))
        move_new = cmds.index(f"mv '{staging}' '{DATA_DIR}'")
        prefs = next(i for i, c in enumerate(cmds) if c.startswith("cat >") and "Preferences.xml" in c)
        self.assertLess(mkdir, move_old)
        self.assertLess(move_old, move_new)
        self.assertLess(move_new, prefs)
        self.assertIn(".pm-backup-", cmds[move_old])
        self.assertTrue(job.summary["target_backup_dir"].startswith(DATA_DIR + ".pm-backup-"))
        self.assertFalse([c for c in cmds if c.startswith("rm -rf") and DATA_DIR in c])

    def test_backup_removed_only_when_disabled_and_healthy(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("then mv '", CommandResult(0, "MOVED\n", "", "")))
        self.run_job(MigrationOptions(backup_target=False))
        self.assertIn("rm -rf '" + DATA_DIR + ".pm-backup-", self.dst.joined())
        self.clients.clear()

        def unhealthy(c: FakeSSH) -> None:
            c.rules.insert(0, ("then mv '", CommandResult(0, "MOVED\n", "", "")))
            c.rules.insert(0, ("32400/identity", CommandResult(7, "", "", "")))
        self.configure = unhealthy
        self.run_job(MigrationOptions(backup_target=False, rollback_if_target_unhealthy=False))
        self.assertNotIn(".pm-backup-", " ".join(c for c in self.dst.commands if c.startswith("rm -rf")))

    def test_existing_staging_path_aborts(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("EXISTS:", CommandResult(0, "EXISTS:/x.pm-incoming-jobX\n", "", "")))
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertIn("already exists", job.error)
        self.stream_mock.assert_not_called()

    def test_fresh_identity_strips_token_from_written_prefs(self) -> None:
        self.run_job(MigrationOptions(clone_identity=False))
        idx = next(i for i, c in enumerate(self.dst.commands) if c.startswith("cat >") and "Preferences.xml" in c)
        written = self.dst.stdin[idx]
        self.assertNotIn("PlexOnlineToken", written)
        self.assertNotIn("MachineIdentifier", written)
        self.assertIn('autoEmptyTrash="0"', written)

    def test_mappings_are_passed_to_remote_script(self) -> None:
        self.run_job(MigrationOptions(path_mappings=[PathMapping("/mnt/m", "/data/m")]))
        py = [c for c in self.dst.commands if c.startswith("python:") and "source_prefix" in c]
        self.assertEqual(len(py), 1)
        self.assertIn('"source_prefix": "/mnt/m"', py[0])

    def test_no_db_on_target_skips_sqlite_work(self) -> None:
        self.configure = lambda c: c.rules.append(("echo 1 || echo 0", CommandResult(0, "0\n", "", "")))
        job = self.run_job(MigrationOptions(path_mappings=[PathMapping("/a", "/b")]))
        self.assertEqual(job.status, "completed")
        self.assertEqual(job.summary["db_integrity"], "skipped")


class TestLocalSqliteFallback(FlowTestCase):
    """Target without python3: DB is downloaded, remapped locally, and uploaded again."""

    def test_fallback_remaps_and_uploads(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        remote_db = os.path.join(tmp, "remote.db")
        conn = sqlite3.connect(remote_db)
        conn.executescript("""
            CREATE TABLE section_locations (id INTEGER PRIMARY KEY, library_section_id INTEGER, root_path TEXT);
            CREATE TABLE directories (id INTEGER PRIMARY KEY, path TEXT);
            CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT);
            INSERT INTO media_parts VALUES (1, '/mnt/m/a.mkv');
        """)
        conn.commit()
        conn.close()
        uploads = []

        def cfg(c: FakeSSH) -> None:
            c.copy_to_local = lambda remote, local, sudo=False: shutil.copy(remote_db, local)
            c.copy_from_local = lambda local, remote, sudo=False: (uploads.append(remote), shutil.copy(local, remote_db))
        self.configure = cfg

        job = self.run_job(MigrationOptions(path_mappings=[PathMapping("/mnt/m", "/data/m")]),
                           dst_inst=_inst("dst", tools={"tar": True, "python3": False}))
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(job.summary["remap_counts"]["media_parts"], 1)
        self.assertEqual(job.summary["db_integrity"], "ok")
        self.assertEqual(len(uploads), 1)
        self.assertTrue(uploads[0].endswith("com.plexapp.plugins.library.db"))
        conn = sqlite3.connect(remote_db)
        files = [r[0] for r in conn.execute("SELECT file FROM media_parts")]
        conn.close()
        self.assertEqual(files, ["/data/m/a.mkv"])


class TestStartAndSourceRestart(FlowTestCase):
    def test_clone_identity_keeps_source_stopped(self) -> None:
        job = self.run_job(MigrationOptions(clone_identity=True, keep_source_stopped=False))
        self.assertEqual(job.status, "completed")
        self.assertNotIn("systemctl start", self.src.joined())

    def test_fresh_identity_restarts_source(self) -> None:
        self.run_job(MigrationOptions(clone_identity=False, keep_source_stopped=False))
        self.assertIn("systemctl start plexmediaserver", self.src.joined())

    def test_unhealthy_target_still_completes_with_warning(self) -> None:
        self.configure = lambda c: c.rules.append(("32400/identity", CommandResult(7, "", "connection refused", "")))
        job = self.run_job(MigrationOptions(rollback_if_target_unhealthy=False))
        self.assertEqual(job.status, "completed")
        self.assertFalse(job.summary["target_healthy"])
        self.assertTrue(any(l["level"] == "warn" and "32400" in l["message"] for l in job.logs))

    def test_start_target_disabled(self) -> None:
        job = self.run_job(MigrationOptions(start_target=False))
        self.assertFalse(job.summary["target_healthy"])
        self.assertNotIn("systemctl start", self.dst.joined())

    def test_ownership_skipped_when_uid_unknown(self) -> None:
        job = self.run_job(MigrationOptions(), dst_inst=_inst("dst", plex_uid=None))
        self.assertEqual(job.status, "completed")
        self.assertNotIn("chown", self.dst.joined())


class TestMediaFileTransfer(FlowTestCase):
    def test_relay_streams_media_dirs_too(self) -> None:
        opts = MigrationOptions(path_mappings=[PathMapping("/mnt/movies", "/data/movies", migrate_media_files=True),
                                               PathMapping("/mnt/tv", "/data/tv")])
        job = self.run_job(opts)
        self.assertEqual(job.status, "completed")
        self.assertEqual(self.stream_mock.call_count, 2)
        media_call = self.stream_mock.call_args_list[1].kwargs
        self.assertIn("tar -C /mnt/movies ", media_call["source_cmd"])
        self.assertIn("tar -C /data/movies ", media_call["target_cmd"])
        self.assertIn("mkdir -p /data/movies", self.dst.joined())

    def test_relay_command_shape(self) -> None:
        self.run_job(MigrationOptions(compression="gzip"), src_inst=_inst("src", os_type="darwin"))
        kw = self.stream_mock.call_args.kwargs
        # Both sides are wrapped by pipefail_command, so a failing tar cannot hide behind gzip.
        self.assertTrue(kw["source_cmd"].startswith("sh -c "))
        self.assertIn("COPYFILE_DISABLE=1 tar -C", kw["source_cmd"])
        self.assertIn("--exclude=./Cache", kw["source_cmd"])
        self.assertIn("gzip -1 -c", kw["source_cmd"])
        self.assertIn("pm_pipe", kw["source_cmd"])
        self.assertIn("gzip -d -c", kw["target_cmd"])
        self.assertIn("pm_pipe", kw["target_cmd"])


class _KeygenStub:
    """Stands in for subprocess.run(['ssh-keygen', ...]) by writing fake key files."""

    def __call__(self, args, **kw):
        priv = args[args.index("-f") + 1]
        with open(priv, "w") as f:
            f.write("PRIVATE-KEY\n")
        with open(priv + ".pub", "w") as f:
            f.write(f"ssh-ed25519 AAAA {args[args.index('-C') + 1]}\n")


class TestDirectTransfers(FlowTestCase):
    def setUp(self) -> None:
        super().setUp()
        p = patch("plex_migrator.migrator.subprocess.run", side_effect=_KeygenStub())
        p.start()
        self.addCleanup(p.stop)

    def _assert_key_cleanup(self) -> None:
        self.assertIn("rm -f /tmp/.pm_key_jobX", self.src.joined())
        self.assertIn("grep -v -F plex-migrator-temp-jobX", self.dst.joined())

    def test_direct_rsync(self) -> None:
        stats = "Number of files: 10\nTotal file size: 9,000 bytes\nTotal transferred file size: 1,234 bytes\n"
        self.configure = lambda c: c.rules.append(("rsync -aH", CommandResult(0, stats, "", "")))
        job = self.run_job(MigrationOptions(transfer_mode="direct_rsync"),
                           dst_cfg=HostConfig(host="new", user="plex", port=2222, use_sudo=True))
        self.assertEqual(job.status, "completed", job.error)
        tagged = next(c for c in self.src.commands if "rsync -aH" in c and "pm-run-jobX" in c)
        self.assertEqual(shlex.split(tagged)[-1], "pm-run-jobX")  # tagged, so a rollback can kill it
        rsync = shlex.split(tagged)[2]
        self.assertTrue(rsync.startswith("rsync -aH"))
        self.assertIn("-p 2222", rsync)
        self.assertIn("--rsync-path='sudo -n rsync'", rsync)
        self.assertIn("--exclude=/Cache", rsync)
        self.assertIn("UserKnownHostsFile=/tmp/.pm_known_jobX", rsync)
        self.assertNotIn("StrictHostKeyChecking=no", rsync)
        self.assertIn("plex@new:", rsync)
        # Public key authorised on target, private key piped to source over stdin (never on the command line)
        self.assertIn("plex-migrator-temp-jobX", self.dst.commands[[i for i, c in enumerate(self.dst.commands) if "authorized_keys" in c][0]])
        key_idx = next(i for i, c in enumerate(self.src.commands) if "/tmp/.pm_key_jobX" in c and c.startswith("umask 077"))
        self.assertEqual(self.src.stdin[key_idx], "PRIVATE-KEY\n")
        self.assertNotIn("PRIVATE-KEY", self.src.joined())
        self._assert_key_cleanup()
        self.stream_mock.assert_not_called()

    def test_direct_rsync_failure_still_removes_keys(self) -> None:
        self.configure = lambda c: c.rules.append(("rsync -aH", CommandResult(23, "", "rsync error: some files vanished", "")))
        job = self.run_job(MigrationOptions(transfer_mode="direct_rsync"))
        self.assertEqual(job.status, "failed")
        self.assertIn("some files vanished", job.error)
        self._assert_key_cleanup()

    def test_direct_tar_with_sudo_extract(self) -> None:
        job = self.run_job(MigrationOptions(transfer_mode="direct_tar"))
        self.assertEqual(job.status, "completed", job.error)
        tar = next(c for c in self.src.commands if "tar -C" in c and "ssh -i" in c)
        self.assertTrue(tar.startswith("sh -c "))
        self.assertIn("zstd -T0 -3 -c", tar)
        self.assertIn("sudo -n sh -c", tar)
        self._assert_key_cleanup()


if __name__ == "__main__":
    unittest.main()
