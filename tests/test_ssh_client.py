"""SSHClient command building and stream_pipe_transfer, exercised with local processes instead of ssh."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from plex_migrator.models import HostConfig
from plex_migrator.ssh_client import SSHClient, SSHError, parse_ssh_config_hosts, stream_pipe_transfer


class _LocalStreamClient:
    """popen_stream runs the command in a local shell, so the relay logic is tested end to end."""

    def popen_stream(self, command: str, sudo: bool = False, mode: str = "stdout") -> subprocess.Popen:
        return subprocess.Popen(
            ["sh", "-c", command],
            stdin=subprocess.PIPE if mode == "stdin" else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


PY = sys.executable


class TestStreamPipeTransfer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.out = os.path.join(self.tmp, "out.bin")
        self.client = _LocalStreamClient()

    def tearDown(self) -> None:
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_streams_all_bytes_and_reports_progress(self) -> None:
        size = 3 * 1024 * 1024 + 17
        progress = []
        total = stream_pipe_transfer(
            self.client, f"{PY} -c \"import sys; sys.stdout.buffer.write(b'x' * {size})\"",
            self.client, f"cat > '{self.out}'",
            on_progress=lambda n, bps: progress.append(n),
        )
        self.assertEqual(total, size)
        self.assertEqual(os.path.getsize(self.out), size)
        self.assertEqual(progress[-1], size)

    def test_real_tar_roundtrip(self) -> None:
        src = os.path.join(self.tmp, "src")
        dst = os.path.join(self.tmp, "dst")
        os.makedirs(os.path.join(src, "Plug-in Support", "Databases"))
        os.makedirs(os.path.join(src, "Cache"))
        os.makedirs(dst)
        Path(src, "Preferences.xml").write_text("<Preferences/>")
        Path(src, "Plug-in Support", "Databases", "lib.db").write_bytes(os.urandom(4096))
        Path(src, "Cache", "junk").write_text("x")

        stream_pipe_transfer(
            self.client, f"tar -C '{src}' --exclude=./Cache -cf - . | gzip -1 -c",
            self.client, f"gzip -d -c | tar -C '{dst}' -xf -",
        )
        self.assertEqual(Path(dst, "Preferences.xml").read_text(), "<Preferences/>")
        self.assertEqual(Path(dst, "Plug-in Support", "Databases", "lib.db").read_bytes(),
                         Path(src, "Plug-in Support", "Databases", "lib.db").read_bytes())
        self.assertFalse(Path(dst, "Cache").exists())

    def test_source_failure_raises(self) -> None:
        with self.assertRaises(SSHError) as ctx:
            stream_pipe_transfer(self.client, "echo 'tar: Permission denied' >&2; exit 2",
                                 self.client, f"cat > '{self.out}'")
        self.assertIn("Source stream failed (exit 2)", str(ctx.exception))
        self.assertIn("Permission denied", str(ctx.exception))

    def test_target_failure_raises(self) -> None:
        with self.assertRaises(SSHError) as ctx:
            stream_pipe_transfer(self.client, "printf hello",
                                 self.client, "cat >/dev/null; echo 'No space left' >&2; exit 1")
        self.assertIn("Target stream failed (exit 1)", str(ctx.exception))

    def test_cancel_kills_both_processes(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(SSHError) as ctx:
            stream_pipe_transfer(self.client, "yes", self.client, "cat >/dev/null", cancel_event=cancel)
        self.assertIn("cancelled", str(ctx.exception))


class TestSSHClientCommandBuilding(unittest.TestCase):
    def _client(self, **kw) -> SSHClient:
        c = SSHClient(HostConfig(host="nas", **kw))
        self.addCleanup(c.close)
        return c

    def test_target_spec(self) -> None:
        self.assertEqual(self._client().target_spec(), "nas")
        self.assertEqual(self._client(user="wouter").target_spec(), "wouter@nas")

    def test_base_args_port_key_and_batchmode(self) -> None:
        args = self._client(port=2222, key_path="~/.ssh/id_test").base_ssh_args()
        self.assertIn("-p", args)
        self.assertEqual(args[args.index("-p") + 1], "2222")
        self.assertEqual(args[args.index("-i") + 1], os.path.expanduser("~/.ssh/id_test"))
        self.assertIn("BatchMode=yes", args)

    def test_password_auth_uses_askpass_not_batchmode(self) -> None:
        c = self._client(password="Pw-s3cret!", auth_method="password")
        args = c.base_ssh_args()
        self.assertNotIn("BatchMode=yes", args)
        self.assertIn("PubkeyAuthentication=no", args)
        env = c._build_env()
        self.assertEqual(env["PLEX_MIGRATOR_SSH_PW"], "Pw-s3cret!")
        self.assertTrue(os.access(env["SSH_ASKPASS"], os.X_OK))
        # (a short password like "pw" also matched the random ControlPath temp dir name now and then)
        self.assertNotIn("Pw-s3cret!", " ".join(args))

    def test_wrap_sudo(self) -> None:
        self.assertEqual(self._client().wrap_sudo("ls"), ("ls", None))
        cmd, stdin = self._client(use_sudo=True).wrap_sudo("ls /root")
        self.assertEqual(cmd, "sudo -n sh -c 'ls /root'")
        self.assertIsNone(stdin)
        c = self._client(use_sudo=True, sudo_password="s3cret")
        c._sudo_nopasswd = False  # host asks for a password
        cmd, stdin = c.wrap_sudo("ls")
        self.assertIn("sudo -A", cmd)
        self.assertEqual(stdin, "s3cret\n")
        self.assertNotIn("s3cret", cmd)

    def test_run_check_raises_on_nonzero(self) -> None:
        c = self._client()
        fake = subprocess.CompletedProcess([], 3, stdout="", stderr="boom")
        with patch("plex_migrator.ssh_client.subprocess.run", return_value=fake) as run:
            res = c.run("false")
            self.assertEqual(res.returncode, 3)
            with self.assertRaises(SSHError) as ctx:
                c.run("false", check=True)
        self.assertIn("exit 3", str(ctx.exception))
        self.assertEqual(run.call_args.args[0][-2:], ["nas", "false"])

    def test_run_timeout_becomes_ssh_error(self) -> None:
        c = self._client()
        with patch("plex_migrator.ssh_client.subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 5)):
            with self.assertRaises(SSHError):
                c.run("sleep 100", timeout=5)

    def test_sudo_password_with_stdin_does_not_mix_streams(self) -> None:
        # Password goes first on stdin, then the payload; see tests/test_sudo_password.py
        # for the end-to-end check that the remote wrapper splits them correctly.
        c = self._client(use_sudo=True, sudo_password="s3cret")
        c._sudo_nopasswd = False
        fake = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch("plex_migrator.ssh_client.subprocess.run", return_value=fake) as run:
            c.run("cat > /etc/file", sudo=True, stdin_data="PAYLOAD")
        self.assertEqual(run.call_args.kwargs["input"], "s3cret\nPAYLOAD")
        self.assertIn("sudo -A", run.call_args.args[0][-1])
        self.assertNotIn("s3cret", run.call_args.args[0][-1])

    def test_closed_client_refuses_commands(self) -> None:
        c = self._client()
        c.close()
        with self.assertRaises(SSHError):
            c.run("true")
        self.assertFalse(os.path.exists(c._tmp_dir))


class TestParseSshConfig(unittest.TestCase):
    def test_parses_hosts_and_skips_wildcards(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix="config", delete=False) as f:
            f.write(
                "Host *\n  ServerAliveInterval 30\n\n"
                "# old box\nHost old-plex oldie\n  HostName 192.168.1.10\n  User wouter\n  Port 2222\n\n"
                "Host new-plex\n  HostName nas.local\n"
            )
        self.addCleanup(os.unlink, f.name)
        hosts = parse_ssh_config_hosts(Path(f.name))
        self.assertEqual([h["alias"] for h in hosts], ["old-plex", "new-plex"])
        self.assertEqual(hosts[0], {"alias": "old-plex", "hostname": "192.168.1.10", "user": "wouter", "port": "2222"})
        self.assertEqual(hosts[1]["port"], "22")

    def test_missing_file(self) -> None:
        self.assertEqual(parse_ssh_config_hosts(Path("/nonexistent/ssh/config")), [])


if __name__ == "__main__":
    unittest.main()
