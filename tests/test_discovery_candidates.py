"""Which Plex installation is the real one? (Debian showed a phantom '/var/lib/plexmediaserver/Plex Media Server'.)"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from plex_migrator.discovery import (
    DEFAULT_SYSTEMD_SUPPORT_DIR,
    _apply_inspection,
    _inspect_candidates_cmd,
    discover_plex,
    systemd_support_dir,
)
from plex_migrator.models import HostConfig
from tests.test_discovery import FakeSSHClient

DEB = "/var/lib/plexmediaserver/Library/Application Support/Plex Media Server"


def probe(systemd_lines: str, candidates: str = "", running: bool = True) -> str:
    return f"""===META===
uname=Linux
arch=x86_64
os_name=Debian GNU/Linux 12 (bookworm)
is_synology=0
ssh_user=wouter
ssh_uid=1000
ssh_gid=1000
home=/home/wouter
===TOOLS===
tar=1
python3=1
systemctl=1
===SYSTEMD===
unit=plexmediaserver
active={'active' if running else 'inactive'}
{systemd_lines}
===CONTAINERS===
===SYNOLOGY===
===PROCESSES===
pms_running={'1' if running else '0'}
===CANDIDATES===
{candidates}
===PLEXUSER===
uid=999
gid=999
===PLEXSQLITE===
"""


class TestSupportDir(unittest.TestCase):
    def test_systemd_quotes_a_value_with_spaces(self) -> None:
        # What `systemctl show -p Environment --value` prints for the Debian/Ubuntu package unit.
        raw = '"PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR=/var/lib/plexmediaserver/Library/Application Support" ' \
              'PLEX_MEDIA_SERVER_HOME=/usr/lib/plexmediaserver PLEX_MEDIA_SERVER_MAX_PLUGIN_PROCS=6'
        self.assertEqual(systemd_support_dir({"env_raw": raw}),
                         ("/var/lib/plexmediaserver/Library/Application Support", "service Environment"))

    def test_running_process_wins(self) -> None:
        kv = {"proc_env": "PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR=/srv/plex data",
              "env_raw": '"PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR=/var/lib/x"'}
        self.assertEqual(systemd_support_dir(kv), ("/srv/plex data", "running process"))

    def test_environment_file_and_unresolvable_values(self) -> None:
        self.assertEqual(systemd_support_dir({"envfile_line": 'export PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR="/data/plex"'})[0],
                         "/data/plex")
        # "${HOME}/..." cannot be resolved from here: use the next source / the package default.
        self.assertEqual(systemd_support_dir({"envfile_line": 'PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR="${HOME}/x"'}),
                         (DEFAULT_SYSTEMD_SUPPORT_DIR, "package default"))

    def test_nothing_set_uses_the_package_default_not_a_made_up_path(self) -> None:
        self.assertEqual(systemd_support_dir({}), (DEFAULT_SYSTEMD_SUPPORT_DIR, "package default"))


class TestInspectScriptInARealShell(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make(self, name: str, prefs=False, db=b"") -> str:
        d = Path(self.tmp, name, "Plex Media Server")
        d.mkdir(parents=True)
        if prefs:
            (d / "Preferences.xml").write_text("<Preferences/>")
        if db:
            (d / "Plug-in Support" / "Databases").mkdir(parents=True)
            (d / "Plug-in Support" / "Databases" / "com.plexapp.plugins.library.db").write_bytes(db)
        return str(d)

    def test_real_data_empty_missing_and_symlinks(self) -> None:
        real = self.make("Library/Application Support", prefs=True, db=b"x" * 4096)
        empty = self.make("old")
        missing = os.path.join(self.tmp, "nope", "Plex Media Server")
        link = os.path.join(self.tmp, "link")
        os.symlink(os.path.dirname(real), link)
        via_link = os.path.join(link, "Plex Media Server")
        cands = [
            {"install_type": "systemd", "service_name": "plexmediaserver", "data_dir": empty, "running": True},
            {"install_type": "manual", "data_dir": via_link, "running": False},
            {"install_type": "systemd", "data_dir": real, "running": False},
            {"install_type": "manual", "data_dir": missing, "running": False},
        ]
        out = subprocess.run(["sh", "-c", _inspect_candidates_cmd([c["data_dir"] for c in cands])],
                             capture_output=True, text=True, timeout=20).stdout
        kept = _apply_inspection(cands, out)
        self.assertEqual(len(kept), 1, kept)  # empty + missing dropped, symlinked duplicate merged
        self.assertEqual(os.path.realpath(kept[0]["data_dir"]), os.path.realpath(real))
        self.assertTrue(kept[0]["has_database"])
        self.assertEqual(kept[0]["db_size_bytes"], 4096)
        self.assertGreater(kept[0]["last_used"], 0)

    def test_fresh_host_keeps_one_place_to_put_data(self) -> None:
        empty = self.make("svc")
        cands = [{"install_type": "systemd", "data_dir": os.path.join(self.tmp, "x"), "running": False},
                 {"install_type": "systemd", "data_dir": empty, "running": False}]
        out = subprocess.run(["sh", "-c", _inspect_candidates_cmd([c["data_dir"] for c in cands])],
                             capture_output=True, text=True, timeout=20).stdout
        kept = _apply_inspection(cands, out)
        self.assertEqual([c["data_dir"] for c in kept], [empty])


class TestApplyInspection(unittest.TestCase):
    def test_two_real_installs_running_then_most_recent_first(self) -> None:
        cands = [{"data_dir": "/a", "running": False}, {"data_dir": "/b", "running": True},
                 {"data_dir": "/c", "running": False}]
        out = ("PMCAND|0|1|1|1|100|500|/a\nPMCAND|1|1|1|1|100|100|/b\nPMCAND|2|1|0|1|100|900|/c\n")
        self.assertEqual([c["data_dir"] for c in _apply_inspection(cands, out)], ["/b", "/c", "/a"])

    def test_unusable_output_changes_nothing(self) -> None:
        cands = [{"data_dir": "/a"}, {"data_dir": "/b"}]
        self.assertEqual(_apply_inspection(cands, "<Preferences/>"), cands)


class TestDebianDiscovery(unittest.TestCase):
    """The exact case from the screenshot: Debian package, data in Library/Application Support."""

    def test_only_the_real_folder_is_offered(self) -> None:
        env = 'env_raw="PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR=/var/lib/plexmediaserver/Library/Application Support" ' \
              'PLEX_MEDIA_SERVER_HOME=/usr/lib/plexmediaserver'
        fake = FakeSSHClient([
            ("===META===", probe(env, candidates=f"systemd|1|{DEB}")),
            ("pm_ci", f"PMCAND|0|1|1|1|52428800|1795800000|{DEB}\n"),
            ("EXISTS=1", "EXISTS=1\nSTAT=999:999:plex\nPREFS=1\nDB=1\n"),
        ])
        inst = discover_plex(fake, HostConfig(host="deb", use_sudo=True))
        self.assertEqual(inst.data_dir, DEB)
        self.assertEqual(inst.install_type, "systemd")
        self.assertEqual(len(inst.candidates), 1)
        self.assertNotIn("/var/lib/plexmediaserver/Plex Media Server", [c["data_dir"] for c in inst.candidates])

    def test_old_parsing_case_with_a_leftover_empty_folder(self) -> None:
        # Unit without the variable, plus an empty leftover folder: the real one is chosen, the empty one dropped.
        fake = FakeSSHClient([
            ("===META===", probe("env_raw=PLEX_MEDIA_SERVER_HOME=/usr/lib/plexmediaserver",
                                 candidates=f"systemd|1|{DEB}\nmanual|1|/var/lib/plexmediaserver/Plex Media Server")),
            ("pm_ci", f"PMCAND|0|1|1|1|52428800|1795800000|{DEB}\n"
                      "PMCAND|1|1|0|0|0|0|/var/lib/plexmediaserver/Plex Media Server\n"),
            ("EXISTS=1", "EXISTS=1\nSTAT=999:999:plex\nPREFS=1\nDB=1\n"),
        ])
        inst = discover_plex(fake, HostConfig(host="deb", use_sudo=True))
        self.assertEqual(inst.data_dir, DEB)
        self.assertEqual([c["data_dir"] for c in inst.candidates], [DEB])


if __name__ == "__main__":
    unittest.main()
