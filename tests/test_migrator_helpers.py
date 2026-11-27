"""Unit tests for small migrator helpers: service control, compression, excludes, stop detection."""

from __future__ import annotations

import re
import subprocess
import sys
import unittest
import uuid

from plex_migrator.discovery import PROBE_SCRIPT
from plex_migrator.migrator import (
    _build_tar_excludes,
    _choose_compression,
    _service_control_cmd,
    _wait_until_stopped,
)
from plex_migrator.models import MigrationOptions, PlexInstallation
from plex_migrator.ssh_client import CommandResult


class _LocalShellClient:
    """Runs 'remote' commands in a local bash, with the Plex process name swapped for a unique token.

    That lets us check whether a pgrep pattern matches its *own* shell, which is exactly
    what happens on the remote host when the command is sent through ssh.
    """

    def __init__(self, token: str) -> None:
        self.token = token
        self.commands = []

    def run(self, command: str, sudo: bool = False, timeout=60, stdin_data=None, check: bool = False) -> CommandResult:
        self.commands.append(command)
        local_cmd = command.replace("lex Media Server", f"lex-{self.token}")
        proc = subprocess.run(["bash", "-c", local_cmd], capture_output=True, text=True, timeout=timeout)
        return CommandResult(proc.returncode, proc.stdout, proc.stderr, command)


class TestWaitUntilStopped(unittest.TestCase):
    def setUp(self) -> None:
        self.token = uuid.uuid4().hex
        self.client = _LocalShellClient(self.token)
        self.inst = PlexInstallation(install_type="systemd", service_name="plexmediaserver")

    def test_reports_stopped_when_no_plex_process_runs(self) -> None:
        # Regression: pgrep -f used to match the remote shell running the check itself,
        # so this always reported "running" and every non-Docker migration aborted.
        self.assertTrue(_wait_until_stopped(self.client, self.inst, sudo=False, timeout_s=3))

    def test_reports_running_while_plex_process_exists(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"Plex-{self.token}"])
        try:
            self.assertFalse(_wait_until_stopped(self.client, self.inst, sudo=False, timeout_s=2))
        finally:
            proc.kill()
            proc.wait()

    def test_docker_uses_container_state(self) -> None:
        inst = PlexInstallation(install_type="docker", container_name="plex")

        class _Fake:
            def __init__(self):
                self.commands = []

            def run(self, command, **kw):
                self.commands.append(command)
                return CommandResult(0, "false\n", "", command)

        fake = _Fake()
        self.assertTrue(_wait_until_stopped(fake, inst, sudo=False, timeout_s=2))
        self.assertIn("docker inspect", fake.commands[0])


class TestProcessPatternsDoNotSelfMatch(unittest.TestCase):
    """Any `pgrep -f`/`pkill -f` sent over ssh must not literally contain the pattern it searches for."""

    def _assert_bracketed(self, text: str) -> None:
        for m in re.finditer(r"p(?:grep|kill)[^\n]*?-f\s+['\"]([^'\"]+)['\"]", text):
            self.assertTrue(m.group(1).startswith("[P]"), f"self-matching pattern: {m.group(0)}")

    def test_discovery_probe(self) -> None:
        self._assert_bracketed(PROBE_SCRIPT)

    def test_manual_install_stop_command(self) -> None:
        cmd = _service_control_cmd(PlexInstallation(install_type="manual"), "stop")
        self.assertIn("pkill", cmd)
        self._assert_bracketed(cmd)


class TestServiceControlCmd(unittest.TestCase):
    def test_variants(self) -> None:
        cases = [
            (PlexInstallation(install_type="systemd", service_name="plexmediaserver"), "stop", "systemctl stop plexmediaserver"),
            (PlexInstallation(install_type="systemd", service_name="plex media"), "start", "systemctl start 'plex media'"),
            (PlexInstallation(install_type="docker", container_name="plex"), "stop", "docker stop -t 30 plex"),
            (PlexInstallation(install_type="podman", container_name="plex"), "start", "podman start plex"),
            (PlexInstallation(install_type="docker", container_runtime="podman", container_name="plex"), "start", "podman start plex"),
            (PlexInstallation(install_type="synology"), "start", "synopkg start PlexMediaServer"),
            (PlexInstallation(install_type="macos", os_type="darwin"), "start", "open -a 'Plex Media Server'"),
        ]
        for inst, action, expected in cases:
            with self.subTest(inst.install_type, action=action):
                self.assertEqual(_service_control_cmd(inst, action), expected)

    def test_unknown_install_cannot_be_started(self) -> None:
        self.assertIsNone(_service_control_cmd(PlexInstallation(install_type="manual"), "start"))

    def test_rejects_unknown_action(self) -> None:
        with self.assertRaises(ValueError):
            _service_control_cmd(PlexInstallation(install_type="systemd", service_name="x"), "restart")


class TestChooseCompression(unittest.TestCase):
    def _inst(self, **tools) -> PlexInstallation:
        return PlexInstallation(tools=tools)

    def test_auto(self) -> None:
        opts = MigrationOptions(compression="auto")
        both = self._inst(zstd=True, gzip=True)
        self.assertEqual(_choose_compression(opts, both, both), "zstd")
        self.assertEqual(_choose_compression(opts, both, self._inst(gzip=True)), "gzip")
        self.assertEqual(_choose_compression(opts, both, self._inst()), "none")

    def test_explicit_choice_falls_back_when_tool_missing(self) -> None:
        both = self._inst(zstd=True, gzip=True)
        gz_only = self._inst(gzip=True)
        self.assertEqual(_choose_compression(MigrationOptions(compression="zstd"), both, both), "zstd")
        self.assertEqual(_choose_compression(MigrationOptions(compression="zstd"), both, gz_only), "gzip")
        self.assertEqual(_choose_compression(MigrationOptions(compression="gzip"), both, self._inst()), "none")
        self.assertEqual(_choose_compression(MigrationOptions(compression="none"), both, both), "none")


class TestTarExcludes(unittest.TestCase):
    def test_cache_and_logs_toggle(self) -> None:
        self.assertIn("./Cache", _build_tar_excludes(MigrationOptions(exclude_cache=True)))
        self.assertNotIn("./Cache", _build_tar_excludes(MigrationOptions(exclude_cache=False)))
        self.assertIn("./Logs", _build_tar_excludes(MigrationOptions(exclude_logs=True)))
        self.assertNotIn("./Logs", _build_tar_excludes(MigrationOptions(exclude_logs=False)))
        self.assertIn("./Updates", _build_tar_excludes(MigrationOptions(exclude_cache=False, exclude_logs=False)))


if __name__ == "__main__":
    unittest.main()
