"""Tests for remote Plex discovery parsing across Linux systemd, Docker, and macOS."""

from __future__ import annotations

import json
import plistlib
import unittest

from plex_migrator.discovery import discover_plex
from plex_migrator.models import HostConfig
from plex_migrator.ssh_client import CommandResult


class FakeSSHClient:
    """Minimal fake SSHClient returning scripted command outputs."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def run(self, command: str, sudo: bool = False, timeout=60, stdin_data=None, check: bool = False) -> CommandResult:
        self.calls.append(command)
        for substr, out in self.responses:
            if substr in command:
                if callable(out):
                    return out(command)
                return CommandResult(returncode=0, stdout=out, stderr="", command=command)
        return CommandResult(returncode=0, stdout="", stderr="", command=command)

    def run_python(self, script: str, args=None, sudo: bool = False, timeout: int = 60) -> CommandResult:
        self.calls.append(f"python:{args}")
        for substr, out in self.responses:
            if substr == "DB_INSPECT":
                return CommandResult(returncode=0, stdout=out, stderr="", command="python")
        return CommandResult(returncode=0, stdout="{}", stderr="", command="python")


class TestDiscovery(unittest.TestCase):
    def test_discover_docker_plex(self) -> None:
        probe_out = """===META===
uname=Linux
arch=x86_64
os_name=Ubuntu 24.04 LTS
is_synology=0
ssh_user=wouter
ssh_uid=1000
ssh_gid=1000
home=/home/wouter
===TOOLS===
tar=1
rsync=1
zstd=1
gzip=1
sqlite3=0
python3=1
docker=1
podman=0
systemctl=1
synopkg=0
===SYSTEMD===
===CONTAINERS===
docker\tplex\tlscr.io/linuxserver/plex:latest\trunning\t/opt/appdata/plex\t1001\t1002
===SYNOLOGY===
===PROCESSES===
pms_running=1
===CANDIDATES===
===PLEXUSER===
===PLEXSQLITE===
"""
        db_json = json.dumps({
            "sections": [
                {"id": 1, "name": "Movies", "section_type": 1, "root_paths": ["/movies"], "item_count": 420}
            ],
            "error": "",
        })
        fake = FakeSSHClient([
            ("===META===", probe_out),
            ("EXISTS=1", "EXISTS=1\nSTAT=1001:1002:1001\nPREFS=1\nDB=1\n"),
            ("df -Pk", "53687091200\n"),
            ("du -sb '/opt/appdata/plex/Library/Application Support/Plex Media Server'", "1073741824\n"),
            ("/Cache", "268435456\n"),
            ("/Logs", "10485760\n"),
            ("com.plexapp.plugins.library.db'", "52428800\n"),
            ("Preferences.xml", '<Preferences FriendlyName="DockerPlex" MachineIdentifier="mach-99" PlexOnlineUsername="alice" PlexOnlineToken="secret"/>'),
            ("DB_INSPECT", db_json),
        ])

        inst = discover_plex(fake, HostConfig(host="nas.local", use_sudo=True), role="source")
        self.assertEqual(inst.install_type, "docker")
        self.assertEqual(inst.container_name, "plex")
        self.assertTrue(inst.is_running)
        self.assertEqual(inst.data_dir, "/opt/appdata/plex/Library/Application Support/Plex Media Server")
        self.assertEqual(inst.plex_uid, 1001)
        self.assertEqual(inst.plex_gid, 1002)
        self.assertEqual(inst.server_name, "DockerPlex")
        self.assertEqual(inst.plex_account, "alice")
        self.assertEqual(len(inst.library_sections), 1)
        self.assertEqual(inst.library_sections[0].item_count, 420)

    def test_discover_macos_plex_with_plist(self) -> None:
        probe_out = """===META===
uname=Darwin
arch=arm64
os_name=Darwin
is_synology=0
ssh_user=wouter
ssh_uid=501
ssh_gid=20
home=/Users/wouter
===TOOLS===
tar=1
rsync=1
zstd=1
gzip=1
sqlite3=1
python3=1
docker=0
podman=0
systemctl=0
synopkg=0
===SYSTEMD===
===CONTAINERS===
===SYNOLOGY===
===PROCESSES===
macos_running=1
===CANDIDATES===
macos|1|/Users/wouter/Library/Application Support/Plex Media Server
===PLEXUSER===
===PLEXSQLITE===
/Applications/Plex Media Server.app/Contents/MacOS/Plex SQLite
"""
        plist_xml = plistlib.dumps({
            "FriendlyName": "MacMiniPlex",
            "MachineIdentifier": "mac-uuid-1",
            "PlexOnlineUsername": "wouter",
        }).decode("utf-8")

        fake = FakeSSHClient([
            ("===META===", probe_out),
            ("EXISTS=1", "EXISTS=1\nSTAT=501:20:wouter\nPREFS=0\nDB=1\n"),
            ("df -Pk", "107374182400\n"),
            ("du -sk '/Users/wouter/Library/Application Support/Plex Media Server'", "204800\n"),
            ("/Cache", "1024\n"),
            ("/Logs", "512\n"),
            ("com.plexapp.plugins.library.db'", "4096\n"),
            ("plutil -convert xml1", plist_xml),
            ("DB_INSPECT", '{"sections": [], "error": ""}'),
        ])

        inst = discover_plex(fake, HostConfig(host="macmini.local"), role="source")
        self.assertEqual(inst.os_type, "darwin")
        self.assertEqual(inst.install_type, "macos")
        self.assertTrue(inst.has_macos_plist)
        self.assertEqual(inst.server_name, "MacMiniPlex")
        self.assertEqual(inst.machine_identifier, "mac-uuid-1")
        self.assertEqual(inst.plex_sqlite_path, "/Applications/Plex Media Server.app/Contents/MacOS/Plex SQLite")


if __name__ == "__main__":
    unittest.main()
