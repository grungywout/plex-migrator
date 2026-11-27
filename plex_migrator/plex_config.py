"""Preferences.xml, macOS plist, and Plex SQLite database inspection/transformation."""

from __future__ import annotations

import plistlib
import re
import sqlite3
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

from .models import LibrarySection, PathMapping

IDENTITY_ATTRS = (
    "MachineIdentifier",
    "ProcessedMachineIdentifier",
    "AnonymousMachineIdentifier",
    "PlexOnlineToken",
    "PlexOnlineUsername",
    "PlexOnlineMail",
    "PlexOnlineHome",
    "CertificateUUID",
    "CertificateVersion",
)

SECRET_ATTRS = {
    "PlexOnlineToken",
    "PlexOnlineMail",
    "CertificateUUID",
}


def parse_preferences_xml(xml_text: str) -> Dict[str, str]:
    """Parse Plex Preferences.xml attributes into a dictionary."""
    if not xml_text or not xml_text.strip():
        return {}
    root = ET.fromstring(xml_text.strip())
    return dict(root.attrib)


def redact_preferences(attrs: Dict[str, str]) -> Dict[str, str]:
    """Return a copy of Preferences attributes with sensitive tokens redacted."""
    out: Dict[str, str] = {}
    for k, v in attrs.items():
        if k in SECRET_ATTRS or "token" in k.lower() or "secret" in k.lower():
            out[k] = "***REDACTED***" if v else ""
        else:
            out[k] = v
    return out


def merge_macos_plist_into_preferences(xml_text: str, plist_bytes: bytes) -> str:
    """Merge Plex macOS plist keys into Preferences.xml when migrating off macOS.

    On macOS, Plex stores some preferences (including MachineIdentifier or tokens
    in older versions) in ~/Library/Preferences/com.plexapp.plexmediaserver.plist.
    """
    plist_data = plistlib.loads(plist_bytes)
    if xml_text and xml_text.strip():
        root = ET.fromstring(xml_text.strip())
    else:
        root = ET.Element("Preferences")

    for k, v in plist_data.items():
        if k not in root.attrib and isinstance(v, (str, int, float, bool)):
            if isinstance(v, bool):
                root.attrib[k] = "1" if v else "0"
            else:
                root.attrib[k] = str(v)

    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def transform_preferences_xml(
    xml_text: str,
    clone_identity: bool = True,
    disable_auto_empty_trash: bool = True,
    friendly_name: Optional[str] = None,
) -> str:
    """Transform Preferences.xml for target server deployment."""
    root = ET.fromstring(xml_text.strip())

    if not clone_identity:
        for attr in IDENTITY_ATTRS:
            root.attrib.pop(attr, None)

    if disable_auto_empty_trash:
        root.attrib["autoEmptyTrash"] = "0"

    if friendly_name:
        root.attrib["FriendlyName"] = friendly_name

    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def _register_plex_collations(conn: sqlite3.Connection) -> None:
    """Register fallback collations used by Plex's SQLite schema."""
    def _natural_cmp(a: str, b: str) -> int:
        def _tokens(s: str):
            return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]
        ta, tb = _tokens(a), _tokens(b)
        return (ta > tb) - (ta < tb)

    conn.create_collation("naturalsort", _natural_cmp)
    conn.create_collation("icu_root", lambda a, b: ((a or "").lower() > (b or "").lower()) - ((a or "").lower() < (b or "").lower()))
    conn.create_collation("NOCASE_UTF8", lambda a, b: ((a or "").lower() > (b or "").lower()) - ((a or "").lower() < (b or "").lower()))


def inspect_plex_database_local(db_path: str) -> Tuple[List[LibrarySection], List[str]]:
    """Inspect a local copy of com.plexapp.plugins.library.db (read-only)."""
    warnings: List[str] = []
    sections: List[LibrarySection] = []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    _register_plex_collations(conn)
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, name, section_type FROM library_sections ORDER BY id")
        sec_rows = cur.fetchall()

        loc_map: Dict[int, List[str]] = {}
        cur.execute("SELECT library_section_id, root_path FROM section_locations ORDER BY id")
        for sec_id, root_path in cur.fetchall():
            loc_map.setdefault(sec_id, []).append(root_path)

        count_map: Dict[int, int] = {}
        try:
            cur.execute("SELECT library_section_id, COUNT(*) FROM metadata_items GROUP BY library_section_id")
            for sec_id, cnt in cur.fetchall():
                count_map[sec_id] = int(cnt)
        except sqlite3.Error:
            pass

        for sec_id, name, sec_type in sec_rows:
            sections.append(
                LibrarySection(
                    id=int(sec_id),
                    name=str(name or ""),
                    section_type=int(sec_type or 0),
                    root_paths=loc_map.get(sec_id, []),
                    item_count=count_map.get(sec_id, 0),
                )
            )
    except sqlite3.Error as exc:
        warnings.append(f"Could not inspect Plex library database: {exc}")
    finally:
        conn.close()

    return sections, warnings


def normalize_prefix(path: str) -> str:
    """Normalize trailing slashes for path prefix matching (keeping '/' intact)."""
    if path == "/":
        return "/"
    return path.rstrip("/")


def remap_database_paths_local(db_path: str, mappings: List[PathMapping]) -> Dict[str, int]:
    """Rewrite media root paths in com.plexapp.plugins.library.db safely.

    Updates:
      - section_locations.root_path
      - directories.path
      - media_parts.file
    Returns counts of updated rows per table.
    """
    if not mappings:
        return {"section_locations": 0, "directories": 0, "media_parts": 0}

    # Sort longest source_prefix first so specific subpaths match before parents
    sorted_maps = sorted(
        mappings,
        key=lambda m: len(normalize_prefix(m.source_prefix)),
        reverse=True,
    )

    conn = sqlite3.connect(db_path)
    _register_plex_collations(conn)
    counts = {"section_locations": 0, "directories": 0, "media_parts": 0}
    # Each row is rewritten at most once (by its most specific mapping), so chained
    # or swapped mappings like /a->/b + /b->/a don't cascade into each other.
    remapped: Dict[str, set] = {t: set() for t in counts}

    try:
        cur = conn.cursor()
        # Flush any WAL state before modifying
        cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        for m in sorted_maps:
            src = normalize_prefix(m.source_prefix)
            dst = normalize_prefix(m.target_prefix)
            if not src or src == dst:
                continue

            # Update exact matches and prefix + '/' matches across the 3 path tables
            for table, col in (
                ("section_locations", "root_path"),
                ("directories", "path"),
                ("media_parts", "file"),
            ):
                cur.execute(f"SELECT id, {col} FROM {table} WHERE {col} = ? OR {col} LIKE ?", (src, src + "/%"))
                rows = cur.fetchall()
                updates: List[Tuple[str, int]] = []
                for row_id, val in rows:
                    if row_id in remapped[table]:
                        continue
                    if val == src:
                        new_val = dst
                    elif val.startswith(src + "/"):
                        new_val = dst + val[len(src):]
                    else:
                        continue
                    updates.append((new_val, row_id))
                    remapped[table].add(row_id)

                if updates:
                    cur.executemany(f"UPDATE {table} SET {col} = ? WHERE id = ?", updates)
                    counts[table] += len(updates)

        conn.commit()
        cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    return counts


def check_database_integrity_local(db_path: str) -> Tuple[bool, str]:
    """Run SQLite PRAGMA integrity_check on a local database file."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    _register_plex_collations(conn)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        result = str(row[0]) if row else "unknown"
        return result.lower() == "ok", result
    finally:
        conn.close()


# Remote Python script executed on Source during discovery to inspect SQLite cleanly
REMOTE_DB_INSPECT_SCRIPT = r"""
import json, sqlite3, sys

db_path = sys.argv[1]
out = {"sections": [], "error": ""}
try:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cur = conn.cursor()
    cur.execute("SELECT id, name, section_type FROM library_sections ORDER BY id")
    sec_rows = cur.fetchall()
    locs = {}
    cur.execute("SELECT library_section_id, root_path FROM section_locations ORDER BY id")
    for sid, rp in cur.fetchall():
        locs.setdefault(sid, []).append(rp)
    counts = {}
    try:
        cur.execute("SELECT library_section_id, COUNT(*) FROM metadata_items GROUP BY library_section_id")
        for sid, cnt in cur.fetchall():
            counts[sid] = int(cnt)
    except Exception:
        pass
    for sid, name, stype in sec_rows:
        out["sections"].append({
            "id": int(sid),
            "name": str(name or ""),
            "section_type": int(stype or 0),
            "root_paths": locs.get(sid, []),
            "item_count": counts.get(sid, 0),
        })
    conn.close()
except Exception as exc:
    out["error"] = str(exc)

print(json.dumps(out))
"""
