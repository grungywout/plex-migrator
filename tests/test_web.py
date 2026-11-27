"""HTTP API and static asset tests for the Web UI backend."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from plex_migrator.models import PlexInstallation
from plex_migrator.web import JobRegistry, create_server


class TestWebAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = JobRegistry()
        self.server = create_server(host="127.0.0.1", port=0, registry=self.registry)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_static_and_health(self) -> None:
        with urllib.request.urlopen(f"{self.base_url}/") as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Plex Migrator", html)
            self.assertIn(self.server.api_token, html)
            self.assertNotIn("__PM_API_TOKEN__", html)

        with urllib.request.urlopen(f"{self.base_url}/static/app.js") as resp:
            js = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("/api/discover", js)

        with urllib.request.urlopen(f"{self.base_url}/api/health") as resp:
            data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])

    def test_discover_validation_and_success(self) -> None:
        req = urllib.request.Request(
            f"{self.base_url}/api/discover",
            data=json.dumps({"role": "source", "config": {"host": ""}}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-PM-Token": self.server.api_token},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400)

        fake_inst = PlexInstallation(os_type="linux", install_type="docker", server_name="MockPlex", data_dir="/config/Library/Application Support/Plex Media Server")
        with patch("plex_migrator.web.SSHClient") as mock_ssh_cls, \
             patch("plex_migrator.web.discover_plex", return_value=fake_inst):
            mock_ssh_cls.return_value.__enter__.return_value = mock_ssh_cls.return_value
            req2 = urllib.request.Request(
                f"{self.base_url}/api/discover",
                data=json.dumps({"role": "source", "config": {"host": "plex-src"}}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-PM-Token": self.server.api_token},
                method="POST",
            )
            with urllib.request.urlopen(req2) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["installation"]["server_name"], "MockPlex")


if __name__ == "__main__":
    unittest.main()
