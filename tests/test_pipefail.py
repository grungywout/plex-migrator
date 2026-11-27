"""pipefail_command: a failing stage anywhere in the pipeline must fail the whole command."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from plex_migrator.ssh_client import pipefail_command


def sh(cmd: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", cmd], input=stdin, capture_output=True, timeout=20)


class TestPipefail(unittest.TestCase):
    def test_all_ok(self) -> None:
        res = sh(pipefail_command(["printf hello", "tr a-z A-Z", "cat"]))
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b"HELLO")

    def test_first_stage_failure_is_reported(self) -> None:
        # The classic bug: `tar | zstd` exits 0 although tar failed.
        self.assertEqual(sh("sh -c 'echo partial; exit 2' | cat").returncode, 0)
        res = sh(pipefail_command(["echo partial; exit 2", "cat"]))
        self.assertEqual(res.returncode, 2)
        self.assertIn(b"stage 0 failed (exit 2)", res.stderr)

    def test_middle_stage_failure_is_reported(self) -> None:
        res = sh(pipefail_command(["printf x", "cat >/dev/null; exit 3", "cat"]))
        self.assertEqual(res.returncode, 3)

    def test_last_stage_failure_wins(self) -> None:
        res = sh(pipefail_command(["yes", "head -c 10; exit 4"]))
        self.assertEqual(res.returncode, 4)

    def test_single_stage_is_unchanged(self) -> None:
        self.assertEqual(pipefail_command(["tar -xf -"]), "tar -xf -")

    def test_stdin_flows_into_first_stage_and_temp_dir_is_removed(self) -> None:
        before = set(p for p in os.listdir("/tmp") if p.startswith("pm_pipe."))
        res = sh(pipefail_command(["cat", "wc -c"]), stdin=b"12345")
        self.assertEqual(res.stdout.strip(), b"5")
        after = set(p for p in os.listdir("/tmp") if p.startswith("pm_pipe."))
        self.assertEqual(before, after)

    def test_real_tar_error_fails_the_pipeline(self) -> None:
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        src = Path(tmp, "src")
        src.mkdir()
        Path(src, "ok.txt").write_text("ok")
        # A member that vanished mid-run (or cannot be read) makes tar exit non-zero; gzip still exits 0.
        broken = f"tar -C '{src}' -cf - ok.txt missing.db"
        self.assertEqual(sh(f"{broken} | gzip -1 -c > /dev/null").returncode, 0)
        res = sh(pipefail_command([broken, "gzip -1 -c"]) + " > /dev/null")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(b"stage 0 failed", res.stderr)


if __name__ == "__main__":
    unittest.main()


class TestRelayCommandsForReal(unittest.TestCase):
    """Run the exact relay commands the migrator builds, with local shells instead of ssh."""

    class _Local:
        def popen_stream(self, command, sudo=False, mode="stdout"):
            return subprocess.Popen(["sh", "-c", command],
                                    stdin=subprocess.PIPE if mode == "stdin" else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _migrator(self):
        from plex_migrator.migrator import MigrationJob, PlexMigrator
        from plex_migrator.models import HostConfig, MigrationOptions
        return PlexMigrator(MigrationJob("t", HostConfig(host="a"), HostConfig(host="b"), MigrationOptions()))

    def test_roundtrip_and_failure(self) -> None:
        from plex_migrator.ssh_client import SSHError
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        src, dst = Path(tmp, "src dir"), Path(tmp, "dst dir")
        (src / "Plug-in Support" / "Databases").mkdir(parents=True)
        (src / "Cache").mkdir()
        dst.mkdir()
        (src / "Preferences.xml").write_text("<Preferences/>")
        (src / "Plug-in Support" / "Databases" / "lib.db").write_bytes(os.urandom(50_000))
        (src / "Cache" / "x").write_text("x")
        m = self._migrator()
        local = self._Local()
        compressions = ["gzip", "none"] + (["zstd"] if shutil.which("zstd") else [])
        for comp in compressions:
            with self.subTest(compression=comp):
                shutil.rmtree(dst)
                dst.mkdir()
                m._transfer_via_relay(local, str(src), local, str(dst), ["./Cache"], comp)
                self.assertEqual((dst / "Plug-in Support" / "Databases" / "lib.db").read_bytes(),
                                 (src / "Plug-in Support" / "Databases" / "lib.db").read_bytes())
                self.assertFalse((dst / "Cache").exists())
        # A source dir that does not exist: tar fails, and that must surface even though gzip succeeds.
        with self.assertRaises(SSHError) as ctx:
            m._transfer_via_relay(local, str(Path(tmp, "missing")), local, str(dst), [], "gzip")
        self.assertIn("Source stream failed", str(ctx.exception))
