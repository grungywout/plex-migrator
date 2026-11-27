"""Fail-safes: the source must come back, and the target must return to its old state, whatever goes wrong.

Covers: Ctrl+C / SIGTERM, a crash of the tool (state journal + `plex-migrate rollback`), an unreachable
source (retries + a dead man's switch on the hosts themselves), cancelling a long rsync/tar, a target that
fails after it was started, and shutting down the web UI while a migration runs.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from plex_migrator import cli
from plex_migrator.failsafe import (
    MARKER_NAME,
    JobJournal,
    arm_watchdog,
    disarm_watchdog,
    heartbeat,
    remove_watchdog,
    target_rollback_script,
    watchdog_script,
)
from plex_migrator.migrator import MigrationJob, PlexMigrator
from plex_migrator.models import HostConfig, MigrationOptions
from plex_migrator.ssh_client import (
    CommandResult,
    SSHClient,
    SSHError,
    kill_tagged_script,
    stream_pipe_transfer,
    tag_command,
)
from tests.test_migrator_flows import DATA_DIR, FlowTestCase, _inst

STAGING = DATA_DIR + ".pm-incoming-jobX"


def sh(script: str, timeout: float = 30, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout, **kw)


# ------------------------------------------------------------ target rollback script --

class TestTargetRollbackScript(unittest.TestCase):
    """The script that puts the target back. It must be safe in every intermediate state and when re-run."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = os.path.join(self.tmp, "Plex Media Server")
        self.staging = self.data + ".pm-incoming-j1"
        self.backup = self.data + ".pm-backup-20260101"
        self.failed = self.data + ".pm-failed-j1"
        self.script = target_rollback_script(self.data, self.staging, self.backup, self.failed, "j1")

    def _dir(self, path: str, content: str, marker: str = "") -> None:
        os.makedirs(path)
        Path(path, "Preferences.xml").write_text(content)
        if marker:
            Path(path, MARKER_NAME).write_text(marker + "\n")

    def _run_twice(self) -> None:
        for _ in range(2):
            res = sh(self.script)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_before_swap_removes_staging_and_keeps_old_data(self) -> None:
        self._dir(self.data, "old")
        self._dir(self.staging, "new", marker="j1")
        self._run_twice()
        self.assertEqual(Path(self.data, "Preferences.xml").read_text(), "old")
        self.assertFalse(os.path.exists(self.staging))

    def test_half_swapped_restores_backup(self) -> None:
        # old data already moved to backup, staging not yet moved into place
        self._dir(self.backup, "old")
        self._dir(self.staging, "new", marker="j1")
        self._run_twice()
        self.assertEqual(Path(self.data, "Preferences.xml").read_text(), "old")
        self.assertFalse(os.path.exists(self.backup))
        self.assertFalse(os.path.exists(self.staging))

    def test_fully_swapped_moves_new_aside_and_restores(self) -> None:
        self._dir(self.backup, "old")
        self._dir(self.data, "new", marker="j1")
        self._run_twice()
        self.assertEqual(Path(self.data, "Preferences.xml").read_text(), "old")
        self.assertEqual(Path(self.failed, "Preferences.xml").read_text(), "new")

    def test_fresh_target_ends_without_data_dir(self) -> None:
        self._dir(self.data, "new", marker="j1")
        self._run_twice()
        self.assertFalse(os.path.exists(self.data))
        self.assertTrue(os.path.exists(self.failed))

    def test_never_touches_data_from_another_job(self) -> None:
        self._dir(self.data, "someone else's", marker="other-job")
        self._dir(self.staging, "not ours")  # no marker: never rm -rf'd
        self._run_twice()
        self.assertEqual(Path(self.data, "Preferences.xml").read_text(), "someone else's")
        self.assertTrue(os.path.exists(self.staging))

    def test_existing_failed_dir_is_not_nested_into(self) -> None:
        os.makedirs(self.failed)
        self._dir(self.backup, "old")
        self._dir(self.data, "new", marker="j1")
        self._run_twice()
        self.assertFalse(os.path.exists(os.path.join(self.failed, "Plex Media Server")))
        self.assertEqual(Path(self.data, "Preferences.xml").read_text(), "old")

    def test_paths_with_quotes_and_spaces(self) -> None:
        data = os.path.join(self.tmp, "it's a \"dir\"", "Plex Media Server")
        os.makedirs(os.path.dirname(data))
        script = target_rollback_script(data, data + ".s", data + ".b", data + ".f", "j1")
        self._dir(data + ".b", "old")
        self._dir(data, "new", marker="j1")
        self.assertEqual(sh(script).returncode, 0)
        self.assertEqual(Path(data, "Preferences.xml").read_text(), "old")


# ------------------------------------------------------------ dead man's switch -------

class TestWatchdogScript(unittest.TestCase):
    """Runs on the host itself: if the tool stops sending heartbeats, the host restores itself."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.wd = os.path.join(self.tmp, "wd")
        os.makedirs(self.wd)
        self.flag = os.path.join(self.tmp, "action-ran")

    def _start(self, grace=1, interval=0.2) -> subprocess.Popen:
        Path(self.wd, "hb").write_text(str(int(time.time())))
        script = watchdog_script(self.wd, grace_s=grace, action=f"touch {self.flag}", interval_s=interval)
        p = subprocess.Popen(["sh", "-c", script])
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p

    def test_fires_when_heartbeats_stop(self) -> None:
        p = self._start()
        p.wait(timeout=15)
        self.assertTrue(os.path.exists(self.flag))
        self.assertIn("fired", Path(self.wd, "state").read_text())

    def test_heartbeats_keep_it_quiet(self) -> None:
        p = self._start(grace=2)
        for _ in range(12):
            Path(self.wd, "hb").write_text(str(int(time.time())))
            time.sleep(0.25)
        self.assertFalse(os.path.exists(self.flag))
        os.mkdir(os.path.join(self.wd, "claimed"))  # disarm
        p.wait(timeout=10)
        self.assertFalse(os.path.exists(self.flag))

    def test_disarm_after_fire_is_detectable(self) -> None:
        p = self._start()
        p.wait(timeout=15)
        # the tool's disarm (mkdir claimed) must fail, so it knows the host already restored itself
        self.assertNotEqual(sh(f"mkdir '{self.wd}/claimed'").returncode, 0)


# ------------------------------------------------------------ remote process cleanup --

class _LocalShell:
    """Runs commands in a local sh, with the same run() signature as SSHClient."""

    def run(self, command, sudo=False, timeout=60, stdin_data=None, check=False):
        p = subprocess.run(["sh", "-c", command], input=stdin_data, capture_output=True, text=True, timeout=timeout)
        res = CommandResult(p.returncode, p.stdout, p.stderr, command)
        if check and p.returncode != 0:
            raise SSHError(f"exit {p.returncode}: {p.stderr}")
        return res


class TestWatchdogEndToEnd(unittest.TestCase):
    """The real arm/heartbeat/disarm commands, detached like on a host, with the real restore script."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = os.path.join(self.tmp, "Plex Media Server")
        self.staging, self.backup = self.data + ".pm-incoming-j1", self.data + ".pm-backup-1"
        self.failed = self.data + ".pm-failed-j1"
        # State right after the swap: old data in BACKUP, migrated copy (with marker) in DATA.
        os.makedirs(self.backup)
        Path(self.backup, "old.txt").write_text("old")
        os.makedirs(self.data)
        Path(self.data, MARKER_NAME).write_text("j1\n")
        self.started = os.path.join(self.tmp, "started")
        self.action = (f"( {target_rollback_script(self.data, self.staging, self.backup, self.failed, 'j1')} ) "
                       f"&& echo yes > {shlex.quote(self.started)}")
        self.wd = os.path.join(self.tmp, "wd")
        self.addCleanup(lambda: shutil.rmtree(self.wd, True))  # makes a still-sleeping loop exit

    def wait_for(self, cond, timeout=15.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.2)
        return False

    def test_silent_tool_makes_the_host_restore_itself(self) -> None:
        sh_ = _LocalShell()
        arm_watchdog(sh_, False, self.wd, grace_s=1, action=self.action, interval_s=0.5)
        self.assertTrue(self.wait_for(lambda: os.path.exists(self.started)), "watchdog did not fire")
        self.assertEqual(Path(self.data, "old.txt").read_text(), "old")
        self.assertTrue(os.path.isfile(os.path.join(self.failed, MARKER_NAME)))
        self.assertFalse(disarm_watchdog(sh_, False, self.wd))  # the tool can tell it already fired
        self.assertIn("action exit 0", Path(self.wd, "state").read_text())

    def test_heartbeats_then_disarm_leave_everything_alone(self) -> None:
        sh_ = _LocalShell()
        arm_watchdog(sh_, False, self.wd, grace_s=2, action=self.action, interval_s=0.5)
        for _ in range(8):
            self.assertEqual(heartbeat(sh_, False, self.wd), "")
            time.sleep(0.5)
        self.assertTrue(disarm_watchdog(sh_, False, self.wd))
        time.sleep(3)
        self.assertFalse(os.path.exists(self.started))
        self.assertTrue(os.path.isfile(os.path.join(self.data, MARKER_NAME)))
        remove_watchdog(sh_, False, self.wd)
        self.assertFalse(os.path.exists(self.wd))

    def test_refuses_a_pre_existing_watchdog_dir(self) -> None:
        os.makedirs(self.wd)
        with self.assertRaises(SSHError):
            arm_watchdog(_LocalShell(), False, self.wd, grace_s=1, action="true", interval_s=0.5)


class TestKillTagged(unittest.TestCase):
    def test_kills_whole_tagged_tree_only(self) -> None:
        tag = "pm-run-test" + os.urandom(3).hex()
        tagged = subprocess.Popen(["sh", "-c", tag_command("sleep 300 & sleep 300; wait", tag)])
        other = subprocess.Popen(["sh", "-c", "sleep 300"])
        self.addCleanup(lambda: [p.kill() for p in (tagged, other) if p.poll() is None])
        time.sleep(0.5)
        def descendants(pid):
            kids = sh(f"pgrep -P {pid}").stdout.split()
            return kids + [d for k in kids for d in descendants(k)]
        children = descendants(tagged.pid)
        self.assertGreaterEqual(len(children), 2)
        res = sh(kill_tagged_script(tag))
        self.assertEqual(res.returncode, 0, res.stderr)
        tagged.wait(timeout=10)
        time.sleep(0.3)
        for pid in children:
            state = sh(f"ps -o stat= -p {pid}").stdout.strip()
            self.assertTrue(state == "" or state.startswith("Z"), f"child {pid} survived ({state})")
        self.assertIsNone(other.poll())


# ------------------------------------------------------------ cancellable long commands

class TestRunCancellable(unittest.TestCase):
    def _client(self) -> SSHClient:
        c = SSHClient(HostConfig(host="nas"))
        self.addCleanup(c.close)
        return c

    def _local_popen(self):
        real = subprocess.Popen

        def fake(cmd, **kw):
            return real(["sh", "-c", cmd[-1]], **kw)
        return patch("plex_migrator.ssh_client.subprocess.Popen", side_effect=fake)

    def test_cancel_stops_a_long_command_quickly(self) -> None:
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        t0 = time.monotonic()
        with self._local_popen(), self.assertRaises(SSHError) as ctx:
            self._client().run_cancellable("sleep 60", cancel_event=cancel)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn("cancelled", str(ctx.exception))

    def test_returns_output_and_checks_exit(self) -> None:
        with self._local_popen():
            res = self._client().run_cancellable("echo hi; echo err >&2", cancel_event=threading.Event())
            self.assertEqual(res.stdout, "hi\n")
            with self.assertRaises(SSHError):
                self._client().run_cancellable("exit 3", cancel_event=threading.Event())

    def test_keyboard_interrupt_kills_the_process(self) -> None:
        started = {}
        real = subprocess.Popen

        def fake(cmd, **kw):
            p = real(["sh", "-c", cmd[-1]], **kw)
            started["p"] = p
            threading.Timer(0.3, lambda: started.setdefault("go", True)).start()
            return p

        cancel = threading.Event()

        class Boom(threading.Event):
            def is_set(self_inner):
                if started.get("go"):
                    raise KeyboardInterrupt
                return False

        with patch("plex_migrator.ssh_client.subprocess.Popen", side_effect=fake):
            with self.assertRaises(KeyboardInterrupt):
                self._client().run_cancellable("sleep 60", cancel_event=Boom())
        started["p"].wait(timeout=5)


class TestStreamInterrupt(unittest.TestCase):
    def test_ctrl_c_during_stream_kills_both_sides(self) -> None:
        class Local:
            procs = []

            def popen_stream(self, command, sudo=False, mode="stdout"):
                p = subprocess.Popen(["sh", "-c", command],
                                     stdin=subprocess.PIPE if mode == "stdin" else subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                Local.procs.append(p)
                return p

        def progress(n, bps):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            stream_pipe_transfer(Local(), "yes", Local(), "cat >/dev/null", on_progress=progress)
        for p in Local.procs:
            self.assertIsNotNone(p.poll(), "process left running after Ctrl+C")


# ------------------------------------------------------------ migrator behaviour -------

class FailsafeFlow(FlowTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.state_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        p = patch.dict(os.environ, {"PLEX_MIGRATOR_STATE_DIR": self.state_dir})
        p.start()
        self.addCleanup(p.stop)

    def journal(self, job_id="jobX") -> dict:
        return json.loads(Path(self.state_dir, f"{job_id}.json").read_text())


class TestInterrupts(FailsafeFlow):
    def test_ctrl_c_during_transfer_rolls_back_then_reraises(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self.run_job(MigrationOptions(), stream=KeyboardInterrupt())
        job_status = self.journal()["status"]
        self.assertEqual(job_status, "rolled_back")
        self.assertIn("systemctl start plexmediaserver", self.src.joined())
        self.assertTrue(any(MARKER_NAME in c and "rm -rf" in c for c in self.dst.commands)
                        or any("pm-incoming-jobX" in c and "rm -rf" in c for c in self.dst.commands))

    def test_second_ctrl_c_cannot_interrupt_rollback(self) -> None:
        seen = []
        real = PlexMigrator._restore_target

        def spy(self_, *a, **k):
            seen.append(signal.getsignal(signal.SIGINT))
            return real(self_, *a, **k)

        with patch.object(PlexMigrator, "_restore_target", spy), self.assertRaises(KeyboardInterrupt):
            self.run_job(MigrationOptions(), stream=KeyboardInterrupt())
        self.assertEqual(seen, [signal.SIG_IGN])
        self.assertNotEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)  # restored afterwards

    def test_sigterm_and_sighup_become_keyboard_interrupt(self) -> None:
        old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])
        cli.install_signal_handlers()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.assertRaises(KeyboardInterrupt):
                os.kill(os.getpid(), sig)
                time.sleep(1)


class TestJournalAndRecovery(FailsafeFlow):
    def test_journal_tracks_progress_without_secrets(self) -> None:
        snapshots = []

        def stream(**kw):
            snapshots.append(self.journal())
            return 1000

        self.run_job(MigrationOptions(),
                     src_cfg=HostConfig(host="old", use_sudo=True, password="pw-src", sudo_password="sudo-src"),
                     dst_cfg=HostConfig(host="new", use_sudo=True, password="pw-dst"),
                     stream=stream)
        during = snapshots[0]
        self.assertTrue(during["stopped_source"] and during["stopped_target"])
        self.assertEqual(during["staging_dir"], STAGING)
        self.assertEqual(during["status"], "running")
        raw = Path(self.state_dir, "jobX.json").read_text()
        for secret in ("pw-src", "sudo-src", "pw-dst"):
            self.assertNotIn(secret, raw)
        self.assertEqual(self.journal()["status"], "completed")
        self.assertEqual(oct(os.stat(Path(self.state_dir, "jobX.json")).st_mode & 0o777), "0o600")

    def test_rollback_command_after_a_crash(self) -> None:
        # Simulate a crash right after the swap: the tool died, nothing was restored.
        def stream(**kw):
            return 1000

        def crash(*a, **k):
            raise SystemExit("tool killed")

        with patch.object(PlexMigrator, "_step_configure_target", crash), \
             patch.object(PlexMigrator, "_rollback", lambda *a, **k: None), self.assertRaises(SystemExit):
            self.run_job(MigrationOptions(), stream=stream)
        state = self.journal()
        self.assertTrue(state["swapped"])
        self.assertNotEqual(state["status"], "completed")
        self.assertIn("jobX", [j["job_id"] for j in JobJournal(self.state_dir).list_unfinished()])

        self.clients.clear()
        rc = cli.main(["rollback", "jobX"])
        self.assertEqual(rc, 0)
        src, dst = self.clients[0], self.clients[1]
        self.assertTrue(any(MARKER_NAME in c and ".pm-backup-" in c for c in dst.commands))
        self.assertIn("systemctl start plexmediaserver", src.joined())
        self.assertEqual(self.journal()["status"], "rolled_back")

    def test_marker_written_to_staging_excluded_and_removed(self) -> None:
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        self.assertTrue(any(c.startswith("printf") and MARKER_NAME in c and "pm-incoming-jobX" in c for c in self.dst.commands))
        self.assertIn(f"--exclude=./{MARKER_NAME}", self.stream_mock.call_args.kwargs["source_cmd"])
        self.assertTrue(any(c.startswith("rm -f") and MARKER_NAME in c for c in self.dst.commands))


class TestWatchdogsInFlow(FailsafeFlow):
    def test_armed_before_stop_and_disarmed_before_target_start(self) -> None:
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        s, d = self.src.commands, self.dst.commands
        arm_s = next(i for i, c in enumerate(s) if "pm-wd-jobX-source" in c and "wd.sh" in c)
        stop_s = next(i for i, c in enumerate(s) if c.startswith("systemctl stop"))
        self.assertLess(arm_s, stop_s)
        disarm_d = next(i for i, c in enumerate(d) if "pm-wd-jobX-target" in c and "claimed" in c and "mkdir" in c)
        start_d = next(i for i, c in enumerate(d) if c.startswith("systemctl start"))
        self.assertLess(disarm_d, start_d)
        self.assertTrue(any("pm-wd-jobX-source" in c and "claimed" in c for c in s))

    def test_failsafe_that_already_fired_aborts_and_skips_start(self) -> None:
        def cfg(c):
            c.rules.insert(0, ("claimed", CommandResult(1, "fired\n", "", "")))
        self.configure = cfg
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "failed")
        self.assertIn("failsafe", job.error.lower())
        self.assertFalse(any(c.startswith("systemctl start") for c in self.dst.commands))

    def test_failsafe_can_be_turned_off(self) -> None:
        self.run_job(MigrationOptions(failsafe_minutes=0))
        self.assertNotIn("pm-wd-", self.src.joined() + self.dst.joined())


class TestUnreachableSource(FailsafeFlow):
    def test_restart_is_retried_and_failsafe_is_mentioned(self) -> None:
        def cfg(c):
            if c.config.host == "old":
                c.rules.insert(0, ("systemctl start", CommandResult(255, "", "ssh: connect to host old: No route", "")))
        self.configure = cfg
        job = self.run_job(MigrationOptions(), stream=SSHError("Source stream failed (exit 255): connection lost"))
        self.assertEqual(job.status, "failed")
        tries = [c for c in self.src.commands if c.startswith("systemctl start")]
        self.assertGreaterEqual(len(tries), 3)
        msgs = " ".join(l["message"] for l in job.logs)
        self.assertIn("failsafe", msgs.lower())
        self.assertIn("plex-migrate rollback jobX", msgs)
        self.assertEqual(self.journal()["status"], "rollback_incomplete")


class TestCancelDirectModes(FailsafeFlow):
    def test_direct_rsync_runs_cancellable_and_tagged(self) -> None:
        captured = {}

        def fake_cancellable(self_, command, sudo=False, cancel_event=None, check=True):
            captured["cmd"], captured["cancel"] = command, cancel_event
            cancel_event.set()
            raise SSHError("Migration cancelled by user")

        with patch("plex_migrator.migrator.subprocess.run", side_effect=_KeygenStub()), \
             patch("tests.test_migrator_flows.FakeSSH.run_cancellable", fake_cancellable, create=True):
            job = self.run_job(MigrationOptions(transfer_mode="direct_rsync"))
        self.assertEqual(job.status, "cancelled")
        self.assertIn("pm-run-jobX", captured["cmd"])
        self.assertIs(captured["cancel"], job.cancel_event)
        # remote leftovers killed on both hosts during rollback
        # (the pattern is written as [p]m-run-jobX so the kill script never matches its own shell)
        self.assertIn(kill_tagged_script("pm-run-jobX"), self.src.commands)
        self.assertIn(kill_tagged_script("pm-run-jobX"), self.dst.commands)


class _KeygenStub:
    def __call__(self, args, **kw):
        priv = args[args.index("-f") + 1]
        Path(priv).write_text("PRIVATE-KEY\n")
        Path(priv + ".pub").write_text(f"ssh-ed25519 AAAA {args[args.index('-C') + 1]}\n")


class TestTargetFailsAfterStart(FailsafeFlow):
    def _unhealthy(self, c):
        c.rules.insert(0, ("32400/identity", CommandResult(7, "", "connection refused", "")))

    def test_unhealthy_target_is_stopped_then_everything_restored(self) -> None:
        self.configure = self._unhealthy
        job = self.run_job(MigrationOptions(health_timeout_seconds=10))
        self.assertEqual(job.status, "failed")
        self.assertIn("did not become healthy", job.error)
        d = self.dst.commands
        start = next(i for i, c in enumerate(d) if c.startswith("systemctl start"))
        stop_after = next(i for i, c in enumerate(d) if c.startswith("systemctl stop") and i > start)
        restore = next(i for i, c in enumerate(d) if MARKER_NAME in c and ".pm-backup-" in c)
        self.assertLess(stop_after, restore)
        self.assertIn("systemctl start plexmediaserver", self.src.joined())
        self.assertNotIn("systemctl disable", self.src.joined())

    def test_if_target_cannot_be_stopped_source_stays_down(self) -> None:
        self.configure = self._unhealthy
        with patch("plex_migrator.migrator._wait_until_stopped",
                   side_effect=lambda client, *a, **k: not (client is self.dst and any(
                       c.startswith("systemctl start") for c in self.dst.commands))):
            job = self.run_job(MigrationOptions(health_timeout_seconds=10))
        self.assertEqual(job.status, "failed")
        self.assertNotIn("systemctl start", self.src.joined())
        self.assertIn("still running", " ".join(l["message"] for l in job.logs))

    def test_option_off_keeps_old_behaviour(self) -> None:
        self.configure = self._unhealthy
        job = self.run_job(MigrationOptions(health_timeout_seconds=10, rollback_if_target_unhealthy=False))
        self.assertEqual(job.status, "completed", job.error)

    def test_wrong_server_answering_counts_as_unhealthy(self) -> None:
        def cfg(c):
            c.rules.insert(0, ("32400/identity", CommandResult(0, '<MediaContainer machineIdentifier="someone-else"/>', "", "")))
        self.configure = cfg
        job = self.run_job(MigrationOptions(health_timeout_seconds=4),
                           src_inst=_inst("src", machine_identifier="abc123"))
        self.assertEqual(job.status, "failed")


class TestWebShutdown(unittest.TestCase):
    def test_running_jobs_are_cancelled_and_awaited(self) -> None:
        from plex_migrator.web import JobRegistry
        reg = JobRegistry()
        job = reg.create(HostConfig(host="a"), HostConfig(host="b"), MigrationOptions())
        finished = threading.Event()

        def fake_run():
            job.status = "running"
            while not job.cancel_event.is_set():
                time.sleep(0.05)
            time.sleep(0.3)  # rollback takes a moment
            job.status = "cancelled"
            finished.set()

        reg.start(job, fake_run)
        time.sleep(0.2)
        left = reg.cancel_all_and_wait(timeout=10)
        self.assertEqual(left, [])
        self.assertTrue(finished.is_set())


if __name__ == "__main__":
    unittest.main()
