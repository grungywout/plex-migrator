"""Ephemeral key setup for the direct modes, run against real local shells (HOME pointed at a temp dir)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from plex_migrator.migrator import MigrationJob, PlexMigrator
from plex_migrator.models import HostConfig, MigrationOptions
from plex_migrator.ssh_client import CommandResult, SSHError


class LocalShell:
    """Runs commands in a local sh with its own HOME, like an SSH session on another machine."""

    def __init__(self, home: str, host_keys: str = "") -> None:
        self.home = home
        self.host_keys = host_keys
        self.commands = []

    def run(self, command, sudo=False, timeout=60, stdin_data=None, check=False):
        self.commands.append(command)
        if command.startswith("cat /etc/ssh/ssh_host_"):
            return CommandResult(0, self.host_keys, "", command)
        p = subprocess.run(["sh", "-c", command], input=stdin_data, capture_output=True, text=True,
                           env=dict(os.environ, HOME=self.home), timeout=timeout)
        res = CommandResult(p.returncode, p.stdout, p.stderr, command)
        if check and p.returncode != 0:
            raise SSHError(f"exit {p.returncode}: {p.stderr}")
        return res

    def resolved_endpoint(self):
        return "plex", "10.0.0.5", 2222


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class TestEphemeralKey(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src_home = os.path.join(self.tmp, "src")
        self.dst_home = os.path.join(self.tmp, "dst")
        os.makedirs(self.src_home)
        os.makedirs(self.dst_home)
        job_id = "k" + os.urandom(4).hex()
        self.job = MigrationJob(job_id, HostConfig(host="old"), HostConfig(host="new-alias"), MigrationOptions())
        self.m = PlexMigrator(self.job)
        self.auth = Path(self.dst_home, ".ssh", "authorized_keys")

    def _run(self, dst, fn):
        return self.m._with_ephemeral_target_key(LocalShell(self.src_home), dst, fn)

    def test_only_key_in_authorized_keys_is_removed(self) -> None:
        # Regression: grep -v exits 1 when nothing is left, which used to skip the mv and keep the key.
        seen = {}

        def fn(ssh_cmd, dest):
            seen["auth"] = self.auth.read_text()
            seen["ssh_cmd"], seen["dest"] = ssh_cmd, dest
            return 1

        self._run(LocalShell(self.dst_home), fn)
        self.assertIn(f"plex-migrator-temp-{self.job.job_id}", seen["auth"])
        self.assertEqual(self.auth.read_text(), "")
        self.assertEqual(seen["dest"], "plex@10.0.0.5")
        self.assertIn("-p 2222", seen["ssh_cmd"])
        self.assertFalse(os.path.exists(f"/tmp/.pm_key_{self.job.job_id}"))
        self.assertFalse(os.path.exists(f"/tmp/.pm_known_{self.job.job_id}"))

    def test_other_keys_are_kept_and_cleanup_runs_on_failure(self) -> None:
        self.auth.parent.mkdir(mode=0o700)
        self.auth.write_text("ssh-ed25519 AAAAexisting wouter@laptop\n")

        def fn(ssh_cmd, dest):
            raise SSHError("rsync died")

        with self.assertRaises(SSHError):
            self._run(LocalShell(self.dst_home), fn)
        self.assertEqual(self.auth.read_text(), "ssh-ed25519 AAAAexisting wouter@laptop\n")

    def test_host_keys_are_pinned(self) -> None:
        seen = {}

        def fn(ssh_cmd, dest):
            seen["ssh_cmd"] = ssh_cmd
            seen["known"] = Path(f"/tmp/.pm_known_{self.job.job_id}").read_text()
            seen["key_mode"] = oct(os.stat(f"/tmp/.pm_key_{self.job.job_id}").st_mode & 0o777)
            return 1

        dst = LocalShell(self.dst_home, host_keys="ssh-ed25519 AAAAHOSTKEY root@new\nnot a key\n")
        self._run(dst, fn)
        self.assertIn("StrictHostKeyChecking=yes", seen["ssh_cmd"])
        self.assertIn(f"HostKeyAlias=pm-target-{self.job.job_id}", seen["ssh_cmd"])
        self.assertEqual(seen["known"], f"pm-target-{self.job.job_id} ssh-ed25519 AAAAHOSTKEY\n")
        self.assertEqual(seen["key_mode"], "0o600")


if __name__ == "__main__":
    unittest.main()


class TestResolvedEndpoint(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_plain_host_user_and_port(self) -> None:
        from plex_migrator.ssh_client import SSHClient
        c = SSHClient(HostConfig(host="plex.example.org", user="u", port=2200))
        self.addCleanup(c.close)
        self.assertEqual(c.resolved_endpoint(), ("u", "plex.example.org", 2200))
