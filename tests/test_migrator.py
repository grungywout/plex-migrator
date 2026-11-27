"""Tests for MigrationJob orchestration (dry-run, relay transfer, preflight checks)."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from plex_migrator.migrator import MigrationJob, PlexMigrator
from plex_migrator.models import HostConfig, MigrationOptions, PathMapping, PlexInstallation
from plex_migrator.ssh_client import CommandResult


def _make_inst(host_role: str, total_size: int = 10_000_000, free_space: int = 100_000_000) -> PlexInstallation:
    return PlexInstallation(
        os_type="linux",
        os_name="Ubuntu 24.04",
        install_type="systemd",
        service_name="plexmediaserver",
        data_dir="/var/lib/plexmediaserver/Library/Application Support/Plex Media Server",
        data_dir_exists=True,
        is_running=True,
        plex_uid=999,
        plex_gid=999,
        total_size_bytes=total_size,
        cache_size_bytes=2_000_000,
        logs_size_bytes=500_000,
        free_space_bytes=free_space,
        server_name=f"Plex-{host_role}",
        has_preferences_xml=True,
        has_database=True,
        tools={"tar": True, "zstd": True, "gzip": True, "rsync": True, "python3": True},
    )


class _DummySSH:
    def __init__(self, config: HostConfig, **kwargs) -> None:
        self.config = config
        self.commands = []

    def test_connection(self) -> CommandResult:
        return CommandResult(0, "PLEX_MIGRATOR_OK", "", "test")

    def run(self, command: str, sudo: bool = False, timeout=60, stdin_data=None, check: bool = False) -> CommandResult:
        self.commands.append(command)
        if "echo running || echo stopped" in command:
            return CommandResult(0, "stopped\n", "", command)
        if "echo 1 || echo 0" in command:
            return CommandResult(0, "1\n", "", command)
        if "echo ARMED" in command:  # failsafe armed
            return CommandResult(0, "ARMED\n", "", command)
        if "cat '/var/lib/plexmediaserver" in command:
            return CommandResult(0, '<Preferences FriendlyName="TestPlex" MachineIdentifier="id1" autoEmptyTrash="1"/>', "", command)
        if "127.0.0.1:32400/identity" in command:
            return CommandResult(0, "<MediaContainer machineIdentifier='id1'/>", "", command)
        return CommandResult(0, "", "", command)

    def run_python(self, script: str, args=None, sudo: bool = False, timeout: int = 60) -> CommandResult:
        self.commands.append(f"python:{args}")
        if args and len(args) >= 3:
            return CommandResult(0, json.dumps({"counts": {"section_locations": 1, "directories": 2, "media_parts": 5}, "integrity": "ok"}), "", "python")
        return CommandResult(0, "{}", "", "python")

    def close(self) -> None:
        pass


class TestMigrator(unittest.TestCase):
    def test_dry_run_migration(self) -> None:
        src = HostConfig(host="old-plex", use_sudo=True)
        dst = HostConfig(host="new-plex", use_sudo=True)
        opts = MigrationOptions(dry_run=True, path_mappings=[PathMapping("/old/media", "/new/media")])
        job = MigrationJob("job1", src, dst, opts)

        with patch("plex_migrator.migrator.SSHClient", _DummySSH), \
             patch("plex_migrator.migrator.discover_plex", side_effect=[_make_inst("src"), _make_inst("dst")]):
            PlexMigrator(job).run()

        self.assertEqual(job.status, "completed")
        self.assertTrue(job.summary["dry_run"])
        self.assertEqual(job.summary["db_integrity"], "dry-run")
        self.assertTrue(all(s.status in ("completed", "skipped") for s in job.steps))

    def test_live_relay_migration(self) -> None:
        src = HostConfig(host="old-plex", use_sudo=True)
        dst = HostConfig(host="new-plex", use_sudo=True)
        opts = MigrationOptions(dry_run=False, path_mappings=[PathMapping("/mnt/movies", "/data/movies")])
        job = MigrationJob("job2", src, dst, opts)

        created_clients = []

        def client_factory(cfg: HostConfig, **kw):
            c = _DummySSH(cfg)
            created_clients.append(c)
            return c

        with patch("plex_migrator.migrator.SSHClient", side_effect=client_factory), \
             patch("plex_migrator.migrator.discover_plex", side_effect=[_make_inst("src"), _make_inst("dst")]), \
             patch("plex_migrator.migrator.stream_pipe_transfer", return_value=7_500_000) as mock_stream:
            PlexMigrator(job).run()

        self.assertEqual(job.status, "completed")
        self.assertEqual(job.summary["bytes_transferred"], 7_500_000)
        self.assertEqual(job.summary["compression"], "zstd")
        self.assertEqual(job.summary["db_integrity"], "ok")
        self.assertTrue(job.summary["target_healthy"])
        mock_stream.assert_called_once()
        # Verify chown was executed on target client
        dst_cmds = "\n".join(created_clients[1].commands)
        self.assertIn("chown -R 999:999", dst_cmds)

    def test_insufficient_disk_space_fails_preflight(self) -> None:
        src = HostConfig(host="old-plex")
        dst = HostConfig(host="new-plex")
        job = MigrationJob("job3", src, dst, MigrationOptions())

        with patch("plex_migrator.migrator.SSHClient", _DummySSH), \
             patch("plex_migrator.migrator.discover_plex", side_effect=[_make_inst("src", total_size=50_000_000), _make_inst("dst", free_space=1_000_000)]):
            PlexMigrator(job).run()

        self.assertEqual(job.status, "failed")
        self.assertIn("Insufficient free space", job.error)
        self.assertEqual(job.steps[0].status, "failed")


if __name__ == "__main__":
    unittest.main()
