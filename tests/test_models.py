"""Model parsing and MigrationJob bookkeeping."""

from __future__ import annotations

import unittest

from plex_migrator.migrator import MigrationJob
from plex_migrator.models import HostConfig, MigrationOptions


class TestModels(unittest.TestCase):
    def test_options_from_dict_defaults_and_mapping_filter(self) -> None:
        opts = MigrationOptions.from_dict({
            "transfer_mode": "direct_tar",
            "dry_run": True,
            "path_mappings": [
                {"source_prefix": " /mnt/a ", "target_prefix": "/b", "migrate_media_files": True},
                {"source_prefix": "/only-source", "target_prefix": ""},
                {"source_prefix": "", "target_prefix": "/only-target"},
            ],
        })
        self.assertEqual(opts.transfer_mode, "direct_tar")
        self.assertTrue(opts.dry_run)
        self.assertTrue(opts.clone_identity)
        self.assertTrue(opts.verify_db_integrity)
        self.assertEqual(len(opts.path_mappings), 1)
        self.assertEqual(opts.path_mappings[0].source_prefix, "/mnt/a")
        self.assertTrue(opts.path_mappings[0].migrate_media_files)

    def test_host_config_safe_dict_hides_secrets(self) -> None:
        cfg = HostConfig.from_dict({"host": " nas ", "port": "", "password": "pw", "sudo_password": "spw"})
        self.assertEqual(cfg.host, "nas")
        self.assertEqual(cfg.port, 22)
        safe = cfg.to_safe_dict()
        self.assertNotIn("pw", [v for v in safe.values() if isinstance(v, str)])
        self.assertNotIn("password", safe)
        self.assertTrue(safe["has_password"])
        self.assertTrue(safe["has_sudo_password"])


class TestMigrationJob(unittest.TestCase):
    def _job(self) -> MigrationJob:
        return MigrationJob("j", HostConfig(host="a", password="pw"), HostConfig(host="b"), MigrationOptions())

    def test_progress_is_capped_until_completed(self) -> None:
        job = self._job()
        events = []
        job.add_listener(events.append)
        job.estimated_bytes = 100
        job.update_transfer_progress(250, 10.0)
        self.assertEqual(events[-1]["percent"], 99.0)
        self.assertEqual(job.to_dict()["percent"], 99.0)
        job.status = "completed"
        self.assertEqual(job.to_dict()["percent"], 100.0)

    def test_broken_listener_does_not_break_job(self) -> None:
        job = self._job()
        seen = []

        def bad(_):
            raise RuntimeError("listener bug")

        job.add_listener(bad)
        job.add_listener(seen.append)
        job.log("hello")
        self.assertEqual(seen[-1]["message"], "hello")
        job.remove_listener(bad)
        job.remove_listener(bad)  # removing twice is harmless

    def test_set_step_timestamps(self) -> None:
        job = self._job()
        job.set_step("preflight", "running")
        s = job.steps[0]
        self.assertIsNotNone(s.started_at)
        self.assertIsNone(s.finished_at)
        job.set_step("preflight", "completed", "done")
        self.assertIsNotNone(s.finished_at)
        self.assertEqual(s.detail, "done")

    def test_to_dict_never_contains_password(self) -> None:
        self.assertNotIn("pw", str(self._job().to_dict()["source_config"].get("password", "")))
        self.assertNotIn("password", self._job().to_dict()["source_config"])


if __name__ == "__main__":
    unittest.main()
