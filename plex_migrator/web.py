"""Lightweight ThreadingHTTPServer backend with REST API and SSE live streaming."""

from __future__ import annotations

import hmac
import json
import mimetypes
import queue
import secrets
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .discovery import discover_plex
from .checks import compare_versions
from .migrator import MigrationJob, PlexMigrator
from .mounts import MountPlanner, plan_to_dict
from .models import HostConfig, MigrationOptions
from .ssh_client import SSHClient, parse_ssh_config_hosts

STATIC_DIR = Path(__file__).resolve().parent / "static"
TOKEN_PLACEHOLDER = "__PM_API_TOKEN__"
TOKEN_HEADER = "X-PM-Token"
LOOPBACK_NAMES = {"127.0.0.1", "localhost", "::1"}
MAX_BODY_BYTES = 1024 * 1024


def _host_without_port(host_header: str) -> str:
    """'127.0.0.1:8765' -> '127.0.0.1', '[::1]:8765' -> '::1'."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else h
    return h.rsplit(":", 1)[0] if h.count(":") == 1 else h


class JobRegistry:
    """Thread-safe in-memory registry of migration jobs."""

    def __init__(self) -> None:
        self._jobs: Dict[str, MigrationJob] = {}
        self._threads: Dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def create(self, source: HostConfig, target: HostConfig, options: MigrationOptions) -> MigrationJob:
        job_id = uuid.uuid4().hex[:10]
        job = MigrationJob(
            job_id=job_id,
            source_config=source,
            target_config=target,
            options=options,
        )
        with self._lock:
            self._jobs[job_id] = job
        return job

    def add(self, job: MigrationJob) -> MigrationJob:
        with self._lock:
            self._jobs[job.job_id] = job
        return job

    def start(self, job: MigrationJob, fn: Callable[[], Any]) -> threading.Thread:
        """Run fn in a tracked thread so shutdown can cancel the job and wait for its rollback."""
        t = threading.Thread(target=fn, daemon=True, name=f"plex-mig-{job.job_id}")
        with self._lock:
            self._threads[job.job_id] = t
        t.start()
        return t

    def cancel_all_and_wait(self, timeout: float = 600.0) -> list[str]:
        """Cancel every running job and wait until each has finished its rollback.

        Returns the ids of jobs that were still running when the timeout passed.
        """
        with self._lock:
            pending = [(jid, t) for jid, t in self._threads.items() if t.is_alive()]
        for jid, _ in pending:
            job = self.get(jid)
            if job is not None:
                job.cancel_event.set()
        deadline = time.monotonic() + timeout
        for _, t in pending:
            t.join(max(0.0, deadline - time.monotonic()))
        return [jid for jid, t in pending if t.is_alive()]

    def running_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._threads.values() if t.is_alive())

    def get(self, job_id: str) -> Optional[MigrationJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[Dict[str, Any]]:
        with self._lock:
            return [j.to_dict() for j in sorted(self._jobs.values(), key=lambda x: x.created_at, reverse=True)]


def _merge_credentials(saved: Dict[str, Any], given: Dict[str, Any]) -> HostConfig:
    cfg = HostConfig.from_dict(saved)
    for key in ("password", "sudo_password", "key_path"):
        val = str(given.get(key) or "")
        if val:
            setattr(cfg, key, val.strip() if key == "key_path" else val)
    return cfg


def make_handler(
    registry: JobRegistry,
    api_token: Optional[str] = None,
    loopback_only: bool = True,
) -> type[BaseHTTPRequestHandler]:
    """Create a request handler class bound to a JobRegistry.

    Every /api/ call except /api/health must carry the per-run token (header
    X-PM-Token, or ?token= for EventSource, which cannot set headers). The token
    is only handed out inside index.html. When bound to loopback, requests whose
    Host header is not a loopback name are refused, which blocks DNS rebinding;
    a cross-site Origin is refused too. Together this stops a web page in the same
    browser from starting a migration or reading job data.
    """
    token = api_token or secrets.token_urlsafe(32)

    class PlexMigratorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal output clean; errors still surface via logs/responses
            return

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _origin_allowed(self) -> bool:
            host_header = self.headers.get("Host", "")
            if loopback_only and _host_without_port(host_header) not in LOOPBACK_NAMES:
                return False
            origin = self.headers.get("Origin")
            if origin and origin != "null":
                o = urlparse(origin)
                if o.scheme != "http" or o.netloc.lower() != host_header.strip().lower():
                    return False
            elif origin == "null":
                return False
            return True

        def _token_ok(self, query: str = "") -> bool:
            supplied = self.headers.get(TOKEN_HEADER) or ""
            if not supplied and query:
                supplied = (parse_qs(query).get("token") or [""])[0]
            return bool(supplied) and hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))

        def _reject(self, status: int, error: str) -> bool:
            # Do not read an untrusted body; close the connection so it is not parsed as a next request.
            self.close_connection = True
            body = json.dumps({"ok": False, "error": error}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return False

        def _guard(self, path: str, query: str, is_post: bool) -> bool:
            """Return True if the request may proceed; otherwise send an error."""
            if not self._origin_allowed():
                return self._reject(HTTPStatus.FORBIDDEN, "Forbidden host or origin")
            if path.startswith("/api/") and path != "/api/health":
                if not self._token_ok(query):
                    return self._reject(HTTPStatus.FORBIDDEN, "Missing or invalid API token")
                if is_post:
                    ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if ctype != "application/json":
                        return self._reject(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json")
            return True

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > MAX_BODY_BYTES:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def _serve_static(self, rel_path: str) -> None:
            safe = rel_path.lstrip("/")
            if not safe or safe == "/":
                safe = "index.html"
            target = (STATIC_DIR / safe).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            if target.name == "index.html":
                data = data.replace(TOKEN_PLACEHOLDER.encode("ascii"), token.encode("ascii"))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store" if target.name == "index.html" else "no-cache")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._guard(path, parsed.query, is_post=False):
                return

            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return

            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return

            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            if path == "/api/ssh-hosts":
                self._send_json(HTTPStatus.OK, {"hosts": parse_ssh_config_hosts()})
                return

            if path == "/api/jobs":
                self._send_json(HTTPStatus.OK, {"jobs": registry.list_jobs()})
                return

            if path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    job = registry.get(parts[2])
                    if not job:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                        return
                    self._send_json(HTTPStatus.OK, job.to_dict())
                    return
                if len(parts) == 4 and parts[3] == "events":
                    job = registry.get(parts[2])
                    if not job:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Job not found"})
                        return
                    self._stream_sse(job)
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if not self._guard(path, parsed.query, is_post=True):
                return

            try:
                body = self._read_json()
            except Exception as exc:
                self._reject(HTTPStatus.BAD_REQUEST, f"Invalid JSON: {exc}")
                return

            if path == "/api/discover":
                cfg_data = body.get("config") or {}
                role = str(body.get("role") or "source")
                cfg = HostConfig.from_dict(cfg_data)
                if not cfg.host:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Host is required"})
                    return
                try:
                    with SSHClient(cfg) as client:
                        client.test_connection()
                        inst = discover_plex(client, cfg, role=role)
                    self._send_json(HTTPStatus.OK, {"ok": True, "installation": inst.to_dict()})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return

            if path == "/api/mounts/plan":
                src_cfg = HostConfig.from_dict(body.get("source") or {})
                dst_cfg = HostConfig.from_dict(body.get("target") or {})
                if not src_cfg.host or not dst_cfg.host:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Both source and target hosts are required"})
                    return
                try:
                    with SSHClient(src_cfg) as sc, SSHClient(dst_cfg) as dc:
                        sc.test_connection()
                        dc.test_connection()
                        src_inst = discover_plex(sc, src_cfg, role="source")
                        dst_inst = discover_plex(dc, dst_cfg, role="target")
                        planner = MountPlanner(sc, src_inst, src_cfg.use_sudo, dc, dst_inst, dst_cfg.use_sudo)
                        planner.plan()
                    verdict, version_msg = compare_versions(src_inst.plex_version, dst_inst.plex_version)
                    payload = plan_to_dict(planner)
                    payload.update({"ok": True, "version_verdict": verdict, "version_message": version_msg})
                    self._send_json(HTTPStatus.OK, payload)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": str(exc)})
                return

            if path == "/api/migrate":
                src_cfg = HostConfig.from_dict(body.get("source") or {})
                dst_cfg = HostConfig.from_dict(body.get("target") or {})
                opts = MigrationOptions.from_dict(body.get("options") or {})

                if not src_cfg.host or not dst_cfg.host:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Both source and target hosts are required"})
                    return

                job = registry.create(src_cfg, dst_cfg, opts)
                registry.start(job, PlexMigrator(job).run)
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "job_id": job.job_id})
                return

            if path.startswith("/api/jobs/") and path.endswith("/switch-back"):
                parts = path.strip("/").split("/")
                if len(parts) != 4:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Endpoint not found"})
                    return
                from .failsafe import JobJournal
                from .switchback import check_switchable, new_switch_back_job, run_switch_back

                job_id = parts[2]
                if not job_id.replace("-", "").isalnum():
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid job id"})
                    return
                journal = JobJournal()
                try:
                    state = journal.load(job_id)
                except (OSError, ValueError):
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"No journal for job {job_id}"})
                    return
                reason = check_switchable(state)
                if reason:
                    self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": reason})
                    return
                # Hosts come from the journal (what was migrated); credentials from the form, never stored.
                src_cfg = _merge_credentials(state.get("source_config") or {}, body.get("source") or {})
                dst_cfg = _merge_credentials(state.get("target_config") or {}, body.get("target") or {})
                sb_job = registry.add(new_switch_back_job(state, src_cfg, dst_cfg,
                                                          job_id=f"{job_id}-back-{uuid.uuid4().hex[:4]}"))
                registry.start(sb_job, lambda: run_switch_back(state, sb_job, journal))
                self._send_json(HTTPStatus.ACCEPTED, {"ok": True, "job_id": sb_job.job_id})
                return

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    job = registry.get(parts[2])
                    if not job:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Job not found"})
                        return
                    job.cancel_event.set()
                    job.log("Cancellation requested by user...", level="warn")
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Endpoint not found"})

        def _stream_sse(self, job: MigrationJob) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()

            def on_event(ev: Dict[str, Any]) -> None:
                q.put(ev)

            job.add_listener(on_event)
            try:
                snap = json.dumps(job.to_dict())
                self.wfile.write(f"event: snapshot\ndata: {snap}\n\n".encode("utf-8"))
                self.wfile.flush()

                if job.status in ("completed", "failed", "cancelled"):
                    return

                while True:
                    try:
                        ev = q.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        if job.status in ("completed", "failed", "cancelled"):
                            break
                        continue

                    if ev is None:
                        break
                    ev_type = ev.get("type", "message")
                    data = json.dumps(ev)
                    self.wfile.write(f"event: {ev_type}\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    if ev_type == "done":
                        break
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                job.remove_listener(on_event)

    return PlexMigratorHandler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    registry: Optional[JobRegistry] = None,
    api_token: Optional[str] = None,
) -> ThreadingHTTPServer:
    """Create configured ThreadingHTTPServer instance.

    The API token is random per run unless given; it is exposed as server.api_token.
    """
    reg = registry or JobRegistry()
    token = api_token or secrets.token_urlsafe(32)
    loopback_only = host in LOOPBACK_NAMES
    server = ThreadingHTTPServer((host, port), make_handler(reg, api_token=token, loopback_only=loopback_only))
    server.api_token = token  # type: ignore[attr-defined]
    server.registry = reg  # type: ignore[attr-defined]
    return server
