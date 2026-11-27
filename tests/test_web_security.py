"""The local Web UI must not be drivable by other websites open in the same browser."""

from __future__ import annotations

import http.client
import json
import threading
import unittest
from unittest.mock import patch

from plex_migrator.web import JobRegistry, _host_without_port, create_server


class TestWebSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = JobRegistry()
        self.server = create_server(host="127.0.0.1", port=0, registry=self.registry)
        self.port = self.server.server_address[1]
        self.token = self.server.api_token
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _req(self, method: str, path: str, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def _post_migrate(self, headers):
        body = json.dumps({"source": {"host": "my-alias"}, "target": {"host": "evil.example"}, "options": {"dry_run": True}})
        with patch("plex_migrator.web.PlexMigrator") as mig:
            status, _ = self._req("POST", "/api/migrate", body, headers)
        return status, mig

    def test_cross_site_simple_post_is_rejected(self) -> None:
        # What a malicious page can send without a CORS preflight: text/plain, no token.
        status, mig = self._post_migrate({"Content-Type": "text/plain", "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        mig.assert_not_called()
        self.assertEqual(self.registry.list_jobs(), [])

    def test_post_without_token_is_rejected(self) -> None:
        status, mig = self._post_migrate({"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        mig.assert_not_called()

    def test_post_with_wrong_token_is_rejected(self) -> None:
        status, _ = self._post_migrate({"Content-Type": "application/json", "X-PM-Token": "nope"})
        self.assertEqual(status, 403)

    def test_text_plain_with_token_is_rejected(self) -> None:
        status, _ = self._post_migrate({"Content-Type": "text/plain", "X-PM-Token": self.token})
        self.assertEqual(status, 415)

    def test_valid_request_is_accepted(self) -> None:
        status, mig = self._post_migrate({
            "Content-Type": "application/json",
            "X-PM-Token": self.token,
            "Origin": f"http://127.0.0.1:{self.port}",
        })
        self.assertEqual(status, 202)
        self.assertEqual(len(self.registry.list_jobs()), 1)

    def test_get_endpoints_need_token(self) -> None:
        for path in ("/api/jobs", "/api/ssh-hosts", "/api/jobs/abc"):
            with self.subTest(path=path):
                status, _ = self._req("GET", path)
                self.assertEqual(status, 403)
        status, _ = self._req("GET", "/api/jobs", headers={"X-PM-Token": self.token})
        self.assertEqual(status, 200)

    def test_event_stream_accepts_token_in_query(self) -> None:
        status, _ = self._req("GET", "/api/jobs/missing/events")
        self.assertEqual(status, 403)
        status, _ = self._req("GET", f"/api/jobs/missing/events?token={self.token}")
        self.assertEqual(status, 404)

    def test_dns_rebinding_host_is_rejected(self) -> None:
        # A rebinding attack reaches us with the attacker's hostname in Host; even the page itself is refused,
        # so the token cannot be read from it.
        status, data = self._req("GET", "/", headers={"Host": f"evil.example:{self.port}"})
        self.assertEqual(status, 403)
        self.assertNotIn(self.token.encode(), data)

    def test_health_stays_open(self) -> None:
        status, _ = self._req("GET", "/api/health")
        self.assertEqual(status, 200)

    def test_token_is_random_per_server(self) -> None:
        other = create_server(host="127.0.0.1", port=0)
        self.addCleanup(other.server_close)
        self.assertNotEqual(other.api_token, self.token)
        self.assertGreaterEqual(len(self.token), 32)

    def test_host_parsing(self) -> None:
        self.assertEqual(_host_without_port("127.0.0.1:8765"), "127.0.0.1")
        self.assertEqual(_host_without_port("[::1]:8765"), "::1")
        self.assertEqual(_host_without_port("LOCALHOST"), "localhost")


if __name__ == "__main__":
    unittest.main()
