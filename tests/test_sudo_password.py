"""Sudo with a password: the wrapper must hand sudo the exact password without leaking it or eating stdin.

The generated remote command is run in a local shell, with a fake `sudo` on PATH that
calls $SUDO_ASKPASS the way real `sudo -A` does and records what it got.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from plex_migrator.models import HostConfig
from plex_migrator.ssh_client import SSHClient

FAKE_SUDO = r"""#!/bin/sh
# Minimal stand-in for sudo: -n fails (password required), -A asks $SUDO_ASKPASS.
out="$PM_TEST_OUT"
use_askpass=0
while [ $# -gt 0 ]; do
  case "$1" in
    -n) exit 1 ;;
    -A) use_askpass=1; shift ;;
    -p) shift 2 ;;
    *) break ;;
  esac
done
if [ "$use_askpass" = 1 ]; then
  printf '%s' "$SUDO_ASKPASS" > "$out/askpass_path"
  "$SUDO_ASKPASS" "Password:" > "$out/password"
fi
exec "$@"
"""

PASSWORDS = ["secret", "p@ss word'1", "100%s %d", 'q"uo$te`s\\', "  leading and trailing  ", "-n"]


class TestSudoPasswordWrapper(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        sudo = os.path.join(self.bin, "sudo")
        with open(sudo, "w") as f:
            f.write(FAKE_SUDO)
        os.chmod(sudo, 0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", PM_TEST_OUT=self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _client(self, pw: str) -> SSHClient:
        c = SSHClient(HostConfig(host="nas", use_sudo=True, sudo_password=pw))
        c._sudo_nopasswd = False  # as if `sudo -n true` failed on the host
        self.addCleanup(c.close)
        return c

    def _run_wrapped(self, pw: str, command: str, stdin_data: str = "") -> subprocess.CompletedProcess:
        wrapped, prefix = self._client(pw).wrap_sudo(command)
        self.assertNotIn(pw, wrapped, "password must not be on the command line")
        return subprocess.run(["sh", "-c", wrapped], input=(prefix or "") + stdin_data,
                              capture_output=True, text=True, env=self.env, timeout=10)

    def test_askpass_returns_exact_password(self) -> None:
        for pw in PASSWORDS:
            with self.subTest(pw=pw):
                res = self._run_wrapped(pw, "echo ok")
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout, "ok\n")
                with open(os.path.join(self.tmp, "password")) as f:
                    self.assertEqual(f.read(), pw + "\n")

    def test_stdin_after_password_reaches_command(self) -> None:
        payload = "line one\n%s and 'quotes'\nlast line without newline"
        res = self._run_wrapped("p@ss word'1", "cat", payload)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, payload)

    def test_command_with_percent_s_is_not_altered(self) -> None:
        res = self._run_wrapped("secret", "printf '%s-%s\\n' a b")
        self.assertEqual(res.stdout, "a-b\n")

    def test_exit_code_is_passed_through_and_temp_dir_removed(self) -> None:
        res = self._run_wrapped("secret", "exit 7")
        self.assertEqual(res.returncode, 7)
        with open(os.path.join(self.tmp, "askpass_path")) as f:
            askpass = f.read()
        self.assertTrue(askpass.startswith("/tmp/pm_sap."))
        self.assertFalse(os.path.exists(os.path.dirname(askpass)))

    def test_passwordless_sudo_uses_sudo_n_without_password(self) -> None:
        c = SSHClient(HostConfig(host="nas", use_sudo=True, sudo_password="secret"))
        self.addCleanup(c.close)
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch("plex_migrator.ssh_client.subprocess.run", return_value=ok) as run:
            c.run("cat > /etc/file", sudo=True, stdin_data="PAYLOAD")
            c.run("ls", sudo=True)
        # one `sudo -n true` probe, cached, then the two commands
        self.assertEqual(run.call_args_list[0].args[0][-1], "sudo -n true")
        self.assertEqual(len(run.call_args_list), 3)
        self.assertEqual(run.call_args.args[0][-1], "sudo -n sh -c ls")
        self.assertEqual(run.call_args_list[1].kwargs["input"], "PAYLOAD")

    def test_run_sends_password_line_before_stdin(self) -> None:
        c = self._client("secret")
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch("plex_migrator.ssh_client.subprocess.run", return_value=ok) as run:
            c.run("cat > /etc/file", sudo=True, stdin_data="PAYLOAD")
        self.assertEqual(run.call_args.kwargs["input"], "secret\nPAYLOAD")
        self.assertIn("sudo -A", run.call_args.args[0][-1])
        self.assertNotIn("secret", run.call_args.args[0][-1])

    def test_failing_command_is_not_run_twice(self) -> None:
        marker = os.path.join(self.tmp, "count")
        res = self._run_wrapped("secret", f"echo x >> {marker}; exit 1")
        self.assertEqual(res.returncode, 1)
        with open(marker) as f:
            self.assertEqual(f.read(), "x\n")

    def test_popen_stream_writes_password_then_stream(self) -> None:
        c = self._client("p@ss word'1")
        out = os.path.join(self.tmp, "streamed")
        real_popen = subprocess.Popen

        def local_popen(cmd, **kw):
            kw["env"] = self.env
            return real_popen(["sh", "-c", cmd[-1]], **kw)

        with patch("plex_migrator.ssh_client.subprocess.Popen", side_effect=local_popen):
            p = c.popen_stream(f"cat > {out}", sudo=True, mode="stdin")
            _, err = p.communicate(b"\x00binary\xffdata", timeout=10)
            self.assertEqual(p.returncode, 0, err)
            with open(out, "rb") as f:
                self.assertEqual(f.read(), b"\x00binary\xffdata")

            p = c.popen_stream("printf streamed-out", sudo=True, mode="stdout")
            stdout, _ = p.communicate(timeout=10)
            self.assertEqual(stdout, b"streamed-out")
            self.assertEqual(p.returncode, 0)

    def test_newline_in_password_is_rejected(self) -> None:
        with self.assertRaises(Exception):
            self._client("a\nb").wrap_sudo("ls")


if __name__ == "__main__":
    unittest.main()
