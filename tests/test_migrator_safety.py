"""Safety behaviour added after the code review: atomic prefs write, secrets cleared, media space check."""

from __future__ import annotations

import unittest

from plex_migrator.models import HostConfig, MigrationOptions, PathMapping
from plex_migrator.ssh_client import CommandResult
from tests.test_migrator_flows import DATA_DIR, FlowTestCase


class TestSafety(FlowTestCase):
    def test_preferences_written_atomically(self) -> None:
        job = self.run_job(MigrationOptions())
        self.assertEqual(job.status, "completed", job.error)
        write = next(c for c in self.dst.commands if "Preferences.xml.pm_tmp" in c)
        self.assertTrue(write.startswith("cat > "))
        self.assertIn(" && mv ", write)

    def test_passwords_cleared_after_run(self) -> None:
        job = self.run_job(MigrationOptions(),
                           src_cfg=HostConfig(host="old", password="pw1", sudo_password="s1", use_sudo=True),
                           dst_cfg=HostConfig(host="new", password="pw2", use_sudo=True))
        for cfg in (job.source_config, job.target_config):
            self.assertEqual(cfg.password, "")
            self.assertEqual(cfg.sudo_password, "")

    def test_media_copy_checks_free_space(self) -> None:
        def cfg(c) -> None:
            c.rules.insert(0, ("du -sb /mnt/movies", CommandResult(0, "5000000000\n", "", "")))
            c.rules.insert(0, ("_p=/data/movies;", CommandResult(0, "1000\n", "", "")))
        self.configure = cfg
        job = self.run_job(MigrationOptions(path_mappings=[PathMapping("/mnt/movies", "/data/movies", True)]))
        self.assertEqual(job.status, "failed")
        self.assertIn("Insufficient free space for media", job.error)
        self.stream_mock.assert_not_called()

    def test_direct_mode_requires_passwordless_sudo_on_target(self) -> None:
        self.configure = lambda c: c.rules.insert(0, ("sudo -n true", CommandResult(1, "", "a password is required", "")))
        job = self.run_job(MigrationOptions(transfer_mode="direct_tar"))
        self.assertEqual(job.status, "failed")
        self.assertIn("NOPASSWD", job.error)
        self.assertNotIn("mkdir -p '" + DATA_DIR, self.dst.joined())


if __name__ == "__main__":
    unittest.main()
