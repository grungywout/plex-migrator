"""Unit tests for Preferences.xml, macOS plist merging, and SQLite path remapping."""

from __future__ import annotations

import os
import plistlib
import sqlite3
import tempfile
import unittest

from plex_migrator.models import PathMapping
from plex_migrator.plex_config import (
    check_database_integrity_local,
    inspect_plex_database_local,
    merge_macos_plist_into_preferences,
    parse_preferences_xml,
    redact_preferences,
    remap_database_paths_local,
    transform_preferences_xml,
)


SAMPLE_PREFS = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<Preferences FriendlyName="HomePlex" MachineIdentifier="abc123" '
    'ProcessedMachineIdentifier="proc123" PlexOnlineUsername="wouter" '
    'PlexOnlineToken="super-secret-token" autoEmptyTrash="1" />\n'
)


class TestPlexConfig(unittest.TestCase):
    def test_parse_and_redact_preferences(self) -> None:
        attrs = parse_preferences_xml(SAMPLE_PREFS)
        self.assertEqual(attrs["FriendlyName"], "HomePlex")
        self.assertEqual(attrs["PlexOnlineToken"], "super-secret-token")

        redacted = redact_preferences(attrs)
        self.assertEqual(redacted["FriendlyName"], "HomePlex")
        self.assertEqual(redacted["PlexOnlineToken"], "***REDACTED***")

    def test_transform_preferences_clone_identity(self) -> None:
        out = transform_preferences_xml(SAMPLE_PREFS, clone_identity=True, disable_auto_empty_trash=True)
        attrs = parse_preferences_xml(out)
        self.assertEqual(attrs["MachineIdentifier"], "abc123")
        self.assertEqual(attrs["PlexOnlineToken"], "super-secret-token")
        self.assertEqual(attrs["autoEmptyTrash"], "0")

    def test_transform_preferences_fresh_identity(self) -> None:
        out = transform_preferences_xml(SAMPLE_PREFS, clone_identity=False, disable_auto_empty_trash=True, friendly_name="NewPlex")
        attrs = parse_preferences_xml(out)
        self.assertNotIn("MachineIdentifier", attrs)
        self.assertNotIn("ProcessedMachineIdentifier", attrs)
        self.assertNotIn("PlexOnlineToken", attrs)
        self.assertEqual(attrs["FriendlyName"], "NewPlex")
        self.assertEqual(attrs["autoEmptyTrash"], "0")

    def test_merge_macos_plist_into_preferences(self) -> None:
        plist_bytes = plistlib.dumps({
            "MachineIdentifier": "mac-id-999",
            "PlexOnlineToken": "mac-tok-111",
            "FriendlyName": "ShouldNotOverwrite",
            "ButlerStartHour": 3,
        })
        merged = merge_macos_plist_into_preferences(
            '<?xml version="1.0" encoding="utf-8"?><Preferences FriendlyName="KeepMe" />',
            plist_bytes,
        )
        attrs = parse_preferences_xml(merged)
        self.assertEqual(attrs["FriendlyName"], "KeepMe")
        self.assertEqual(attrs["MachineIdentifier"], "mac-id-999")
        self.assertEqual(attrs["PlexOnlineToken"], "mac-tok-111")
        self.assertEqual(attrs["ButlerStartHour"], "3")

    def test_sqlite_inspect_remap_and_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "com.plexapp.plugins.library.db")
            conn = sqlite3.connect(db_path)
            conn.create_collation("naturalsort", lambda a, b: ((a or "") > (b or "")) - ((a or "") < (b or "")))
            conn.executescript(
                """
                CREATE TABLE library_sections (id INTEGER PRIMARY KEY, name TEXT, section_type INTEGER);
                CREATE TABLE section_locations (id INTEGER PRIMARY KEY, library_section_id INTEGER, root_path TEXT);
                CREATE TABLE directories (id INTEGER PRIMARY KEY, path TEXT);
                CREATE TABLE media_parts (id INTEGER PRIMARY KEY, file TEXT);
                CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, library_section_id INTEGER, title_sort TEXT COLLATE naturalsort);

                INSERT INTO library_sections VALUES (1, 'Movies', 1), (2, 'TV Shows', 2);
                INSERT INTO section_locations VALUES
                    (1, 1, '/mnt/media/movies'),
                    (2, 2, '/mnt/media/tv'),
                    (3, 2, '/mnt/media2/tv');
                INSERT INTO directories VALUES
                    (1, '/mnt/media/movies/Inception (2010)'),
                    (2, '/mnt/media2/tv/Show');
                INSERT INTO media_parts VALUES
                    (1, '/mnt/media/movies/Inception (2010)/Inception.mkv'),
                    (2, '/mnt/media/movies/4k/Dune.mkv'),
                    (3, '/mnt/media2/tv/Show/ep1.mkv');
                INSERT INTO metadata_items VALUES (1, 1, 'Inception'), (2, 1, 'Dune'), (3, 2, 'Show');
                """
            )
            conn.commit()
            conn.close()

            sections, warns = inspect_plex_database_local(db_path)
            self.assertEqual(warns, [])
            self.assertEqual(len(sections), 2)
            self.assertEqual(sections[0].name, "Movies")
            self.assertEqual(sections[0].item_count, 2)

            counts = remap_database_paths_local(
                db_path,
                [
                    PathMapping(source_prefix="/mnt/media/", target_prefix="/data/"),
                    PathMapping(source_prefix="/mnt/media/movies/4k", target_prefix="/fast/4k"),
                ],
            )
            self.assertEqual(counts["section_locations"], 2)
            self.assertEqual(counts["directories"], 1)
            self.assertEqual(counts["media_parts"], 2)

            conn = sqlite3.connect(db_path)
            locs = [r[0] for r in conn.execute("SELECT root_path FROM section_locations ORDER BY id").fetchall()]
            parts = [r[0] for r in conn.execute("SELECT file FROM media_parts ORDER BY id").fetchall()]
            conn.close()

            self.assertEqual(locs, ["/data/movies", "/data/tv", "/mnt/media2/tv"])
            self.assertEqual(
                parts,
                [
                    "/data/movies/Inception (2010)/Inception.mkv",
                    "/fast/4k/Dune.mkv",
                    "/mnt/media2/tv/Show/ep1.mkv",
                ],
            )

            ok, res = check_database_integrity_local(db_path)
            self.assertTrue(ok)
            self.assertEqual(res.lower(), "ok")


if __name__ == "__main__":
    unittest.main()
