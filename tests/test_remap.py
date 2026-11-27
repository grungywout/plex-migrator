"""Path remapping in the Plex SQLite DB: local implementation and the remote script must agree."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from plex_migrator.migrator import REMOTE_SQLITE_REMAP_AND_CHECK_SCRIPT
from plex_migrator.models import PathMapping
from plex_migrator.plex_config import remap_database_paths_local


def _make_db(path: str, parts) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE library_sections (id INTEGER PRIMARY KEY, name TEXT, section_type INTEGER);
        CREATE TABLE section_locations (id INTEGER PRIMARY KEY, library_section_id INTEGER, root_path TEXT);
        CREATE TABLE directories (id INTEGER PRIMARY KEY, path TEXT);
        CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT);
        """
    )
    conn.executemany("INSERT INTO media_parts (id, file) VALUES (?, ?)", list(enumerate(parts, start=1)))
    conn.executemany("INSERT INTO section_locations (id, library_section_id, root_path) VALUES (?, 1, ?)",
                     [(i, os.path.dirname(p)) for i, p in enumerate(parts, start=1)])
    conn.commit()
    conn.close()


def _parts(path: str):
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute("SELECT file FROM media_parts ORDER BY id")]
    finally:
        conn.close()


def _run_remote_script(db_path: str, mappings, check: bool = True) -> dict:
    payload = json.dumps([{"source_prefix": m.source_prefix, "target_prefix": m.target_prefix} for m in mappings])
    proc = subprocess.run(
        [sys.executable, "-", db_path, payload, "1" if check else "0"],
        input=REMOTE_SQLITE_REMAP_AND_CHECK_SCRIPT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"remote script failed: {proc.stderr}")
    return json.loads(proc.stdout.strip())


# (description, mappings, input files, expected output files)
CASES = [
    (
        "chained mappings must not cascade",
        [PathMapping("/mnt/a", "/mnt/b"), PathMapping("/mnt/b", "/mnt/c")],
        ["/mnt/a/x.mkv", "/mnt/b/y.mkv"],
        ["/mnt/b/x.mkv", "/mnt/c/y.mkv"],
    ),
    (
        "swapped mappings",
        [PathMapping("/media/one", "/media/two"), PathMapping("/media/two", "/media/one")],
        ["/media/one/a.mkv", "/media/two/b.mkv"],
        ["/media/two/a.mkv", "/media/one/b.mkv"],
    ),
    (
        "target nested inside source",
        [PathMapping("/data", "/data/old")],
        ["/data/x.mkv"],
        ["/data/old/x.mkv"],
    ),
    (
        "most specific mapping wins",
        [PathMapping("/mnt/media", "/data"), PathMapping("/mnt/media/4k", "/fast")],
        ["/mnt/media/4k/a.mkv", "/mnt/media/hd/b.mkv"],
        ["/fast/a.mkv", "/data/hd/b.mkv"],
    ),
    (
        "sibling prefix is not matched",
        [PathMapping("/mnt/media", "/data")],
        ["/mnt/media2/a.mkv", "/mnt/media/b.mkv"],
        ["/mnt/media2/a.mkv", "/data/b.mkv"],
    ),
    (
        "trailing slashes are normalised",
        [PathMapping("/mnt/media/", "/data/")],
        ["/mnt/media/a.mkv"],
        ["/data/a.mkv"],
    ),
    (
        "LIKE wildcards in the prefix are literal",
        [PathMapping("/mnt/my_media", "/data")],
        ["/mnt/myXmedia/a.mkv", "/mnt/my_media/b.mkv"],
        ["/mnt/myXmedia/a.mkv", "/data/b.mkv"],
    ),
    (
        "case differences are not matched",
        [PathMapping("/mnt/Media", "/data")],
        ["/mnt/media/a.mkv"],
        ["/mnt/media/a.mkv"],
    ),
]


class TestRemapLocalAndRemote(unittest.TestCase):
    def test_cases_local(self) -> None:
        for desc, mappings, before, after in CASES:
            with self.subTest(desc), tempfile.TemporaryDirectory() as tmp:
                db = os.path.join(tmp, "lib.db")
                _make_db(db, before)
                remap_database_paths_local(db, mappings)
                self.assertEqual(_parts(db), after)

    def test_cases_remote_script(self) -> None:
        for desc, mappings, before, after in CASES:
            with self.subTest(desc), tempfile.TemporaryDirectory() as tmp:
                db = os.path.join(tmp, "lib.db")
                _make_db(db, before)
                out = _run_remote_script(db, mappings)
                self.assertEqual(_parts(db), after)
                self.assertEqual(out["integrity"], "ok")

    def test_local_and_remote_report_same_counts(self) -> None:
        mappings = [PathMapping("/mnt/a", "/mnt/b"), PathMapping("/mnt/b", "/mnt/c")]
        files = ["/mnt/a/x.mkv", "/mnt/b/y.mkv", "/other/z.mkv"]
        with tempfile.TemporaryDirectory() as tmp:
            db1, db2 = os.path.join(tmp, "l.db"), os.path.join(tmp, "r.db")
            _make_db(db1, files)
            _make_db(db2, files)
            local_counts = remap_database_paths_local(db1, mappings)
            remote_counts = _run_remote_script(db2, mappings)["counts"]
            self.assertEqual(local_counts, remote_counts)
            self.assertEqual(local_counts["media_parts"], 2)
            self.assertEqual(local_counts["section_locations"], 2)

    def test_remote_script_writes_backup_only_when_remapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "lib.db")
            _make_db(db, ["/mnt/a/x.mkv"])
            out = _run_remote_script(db, [], check=False)
            self.assertEqual(out["integrity"], "skipped")
            self.assertFalse(os.path.exists(db + ".pre-remap.bak"))

            _run_remote_script(db, [PathMapping("/mnt/a", "/mnt/b")])
            self.assertTrue(os.path.exists(db + ".pre-remap.bak"))
            self.assertEqual(_parts(db + ".pre-remap.bak"), ["/mnt/a/x.mkv"])

    def test_no_mappings_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "lib.db")
            _make_db(db, ["/mnt/a/x.mkv"])
            self.assertEqual(remap_database_paths_local(db, []),
                             {"section_locations": 0, "directories": 0, "media_parts": 0})
            self.assertEqual(_parts(db), ["/mnt/a/x.mkv"])


if __name__ == "__main__":
    unittest.main()
