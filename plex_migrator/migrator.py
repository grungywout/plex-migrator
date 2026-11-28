"""End-to-end Plex Media Server migration orchestrator over SSH."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .discovery import _df_free_bytes, _du_bytes, discover_plex
from .models import (
    HostConfig,
    MigrationOptions,
    PathMapping,
    PlexInstallation,
    StepStatus,
)
from .plex_config import (
    merge_macos_plist_into_preferences,
    remap_database_paths_local,
    transform_preferences_xml,
)
from .checks import (
    autostart_disable_cmd,
    compare_versions,
    container_path_map,
    run_media_check,
    summarize_media_check,
)
from .failsafe import (
    MARKER_NAME,
    JobJournal,
    arm_watchdog,
    disarm_watchdog,
    heartbeat,
    remove_watchdog,
    target_rollback_script,
    watchdog_dir,
)
from .compose import (
    BIND_MODE,
    _under,
    ComposeEditError,
    ComposeTarget,
    add_volumes_to_compose,
    apply_compose_binds,
    binds_for,
    compose_target,
    docker_run_hint,
    map_library_path,
    uncovered_paths,
)
from .mounts import MountPlanner
from .newdocker import (
    NewDockerPlan,
    compose_digest,
    install_docker,
    parse_kv,
    parse_version_str,
    plan_binds,
    render_compose,
    resolve_image,
    source_full_version,
    source_uses_hw_transcoding,
    target_probe_cmd,
    validate_settings,
    write_compose,
)
from .ssh_client import (
    SSHClient,
    SSHError,
    kill_tagged_script,
    pipefail_command,
    stream_pipe_transfer,
    tag_command,
)

HEARTBEAT_INTERVAL_S = 30


@contextlib.contextmanager
def _termination_signals_ignored():
    """Keep a second Ctrl+C / SIGTERM / SIGHUP from interrupting a rollback halfway (main thread only)."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    sigs = [signal.SIGINT, signal.SIGTERM] + ([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])
    old = {}
    for s in sigs:
        try:
            old[s] = signal.signal(s, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
    try:
        yield
    finally:
        for s, h in old.items():
            try:
                signal.signal(s, h)
            except (ValueError, OSError):
                pass


REMOTE_SQLITE_REMAP_AND_CHECK_SCRIPT = r"""
import json, re, shutil, sqlite3, sys

db_path = sys.argv[1]
mappings = json.loads(sys.argv[2])
do_check = sys.argv[3] == "1"

def _natural_cmp(a, b):
    def _tokens(s):
        return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s or "")]
    ta, tb = _tokens(a), _tokens(b)
    return (ta > tb) - (ta < tb)

conn = sqlite3.connect(db_path)
conn.create_collation("naturalsort", _natural_cmp)
conn.create_collation("icu_root", lambda a, b: ((a or "").lower() > (b or "").lower()) - ((a or "").lower() < (b or "").lower()))
conn.create_collation("NOCASE_UTF8", lambda a, b: ((a or "").lower() > (b or "").lower()) - ((a or "").lower() < (b or "").lower()))

counts = {"section_locations": 0, "directories": 0, "media_parts": 0}
integrity = "skipped"

try:
    cur = conn.cursor()
    cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if mappings:
        shutil.copy2(db_path, db_path + ".pre-remap.bak")
        sorted_maps = sorted(mappings, key=lambda m: len(m["source_prefix"].rstrip("/") or "/"), reverse=True)
        # Each row is rewritten at most once (by its most specific mapping), so chained/swapped mappings don't cascade
        remapped = {"section_locations": set(), "directories": set(), "media_parts": set()}
        for m in sorted_maps:
            src = "/" if m["source_prefix"] == "/" else m["source_prefix"].rstrip("/")
            dst = "/" if m["target_prefix"] == "/" else m["target_prefix"].rstrip("/")
            if not src or src == dst:
                continue
            for table, col in (("section_locations", "root_path"), ("directories", "path"), ("media_parts", "file")):
                cur.execute(f"SELECT id, {col} FROM {table} WHERE {col} = ? OR {col} LIKE ?", (src, src + "/%"))
                updates = []
                for rid, val in cur.fetchall():
                    if rid in remapped[table]:
                        continue
                    if val == src:
                        new_val = dst
                    elif val.startswith(src + "/"):
                        new_val = dst + val[len(src):]
                    else:
                        continue
                    updates.append((new_val, rid))
                    remapped[table].add(rid)
                if updates:
                    cur.executemany(f"UPDATE {table} SET {col} = ? WHERE id = ?", updates)
                    counts[table] += len(updates)
        conn.commit()
        cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if do_check:
        row = cur.execute("PRAGMA integrity_check").fetchone()
        integrity = str(row[0]) if row else "unknown"
finally:
    conn.close()

print(json.dumps({"counts": counts, "integrity": integrity}))
"""


@dataclass
class MigrationJob:
    """Tracks live state, logs, progress, and results for a migration execution."""

    job_id: str
    source_config: HostConfig
    target_config: HostConfig
    options: MigrationOptions
    status: str = "queued"  # queued | running | completed | failed | cancelled
    steps: List[StepStatus] = field(default_factory=list)
    logs: List[Dict[str, Any]] = field(default_factory=list)
    source_info: Optional[PlexInstallation] = None
    target_info: Optional[PlexInstallation] = None
    bytes_transferred: int = 0
    estimated_bytes: int = 0
    speed_bps: float = 0.0
    error: str = ""
    summary: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    # Asked before a new Docker Plex is created, with (compose text, confirmation code); None = not interactive
    confirm: Optional[Callable[[str, str], bool]] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _listeners: List[Callable[[Dict[str, Any]], None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.steps:
            self.steps = [
                StepStatus("preflight", "Preflight & Discovery"),
                StepStatus("prepare_mounts", "Recreate Media Mounts on Target"),
                StepStatus("backup_target", "Prepare Target (staging & full backup)"),
                StepStatus("stop_services", "Stop Plex Media Server"),
                StepStatus("transfer_data", "Transfer Plex Data"),
                StepStatus("configure_target", "Configure Preferences & Paths"),
                StepStatus("verify_media", "Verify Media Paths on Target"),
                StepStatus("fix_ownership", "Fix File Ownership"),
                StepStatus("start_and_verify", "Start & Verify Target Plex"),
            ]

    def add_listener(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def _emit(self, event_type: str, payload: Dict[str, Any]) -> None:
        event = {"type": event_type, "job_id": self.job_id, "ts": time.time(), **payload}
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event)
            except Exception:
                pass

    def log(self, message: str, level: str = "info") -> None:
        entry = {"ts": time.time(), "level": level, "message": message}
        with self._lock:
            self.logs.append(entry)
        self._emit("log", entry)

    def set_step(self, step_id: str, status: str, detail: str = "") -> None:
        with self._lock:
            for s in self.steps:
                if s.id == step_id:
                    s.status = status
                    if detail:
                        s.detail = detail
                    if status == "running" and s.started_at is None:
                        s.started_at = time.time()
                    elif status in ("completed", "skipped", "failed"):
                        s.finished_at = time.time()
                    break
        self._emit("step", {"step_id": step_id, "status": status, "detail": detail})

    def update_transfer_progress(self, transferred: int, speed_bps: float) -> None:
        with self._lock:
            self.bytes_transferred = transferred
            self.speed_bps = speed_bps
            est = max(self.estimated_bytes, 1)
            pct = min(99.0, (transferred / est) * 100.0) if self.estimated_bytes > 0 else 0.0
        self._emit(
            "progress",
            {
                "bytes_transferred": transferred,
                "estimated_bytes": self.estimated_bytes,
                "speed_bps": speed_bps,
                "percent": round(pct, 1),
            },
        )

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            pct = 100.0 if self.status == "completed" else (
                min(99.0, (self.bytes_transferred / self.estimated_bytes) * 100.0)
                if self.estimated_bytes > 0 and self.bytes_transferred > 0
                else 0.0
            )
            return {
                "job_id": self.job_id,
                "status": self.status,
                "source_config": self.source_config.to_safe_dict(),
                "target_config": self.target_config.to_safe_dict(),
                "options": self.options.to_dict(),
                "steps": [s.to_dict() for s in self.steps],
                "logs": list(self.logs),
                "source_info": self.source_info.to_dict() if self.source_info else None,
                "target_info": self.target_info.to_dict() if self.target_info else None,
                "bytes_transferred": self.bytes_transferred,
                "estimated_bytes": self.estimated_bytes,
                "speed_bps": self.speed_bps,
                "percent": round(pct, 1),
                "error": self.error,
                "summary": dict(self.summary),
                "created_at": self.created_at,
                "finished_at": self.finished_at,
            }


def _human_bytes(n: int) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{n} B"


def _service_control_cmd(inst: PlexInstallation, action: str) -> Optional[str]:
    """Build shell command to stop or start Plex Media Server."""
    if action not in ("stop", "start"):
        raise ValueError(f"Unsupported action: {action}")

    if inst.install_type == "systemd" and inst.service_name:
        return f"systemctl {action} {shlex.quote(inst.service_name)}"

    if inst.install_type in ("docker", "podman") and inst.container_name:
        rt = inst.container_runtime or inst.install_type
        if action == "stop":
            return f"{rt} stop -t 30 {shlex.quote(inst.container_name)}"
        return f"{rt} start {shlex.quote(inst.container_name)}"

    if inst.install_type == "synology":
        return f"synopkg {action} PlexMediaServer"

    if inst.install_type == "macos" or inst.os_type == "darwin":
        if action == "stop":
            return (
                "osascript -e 'quit app \"Plex Media Server\"' 2>/dev/null || true; "
                "sleep 2; "
                "pkill -TERM -x 'Plex Media Server' 2>/dev/null || true"
            )
        return "open -a 'Plex Media Server'"

    if action == "stop":
        # "[P]lex" keeps pkill from matching (and killing) the remote shell running this command
        return "pkill -TERM -f '[P]lex Media Server' 2>/dev/null || true"
    return None


def _wait_until_stopped(client: SSHClient, inst: PlexInstallation, sudo: bool, timeout_s: int = 20) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if inst.install_type in ("docker", "podman") and inst.container_name:
            rt = inst.container_runtime or inst.install_type
            res = client.run(f"{rt} inspect -f '{{{{.State.Running}}}}' {shlex.quote(inst.container_name)} 2>/dev/null", sudo=sudo, timeout=10)
            if res.stdout.strip().lower() != "true":
                return True
        else:
            # "[P]lex" keeps pgrep from matching the remote shell whose command line contains this pattern
            res = client.run("pgrep -f '[P]lex Media Server' >/dev/null 2>&1 && echo running || echo stopped", sudo=sudo, timeout=10)
            if res.stdout.strip() == "stopped":
                return True
        time.sleep(1)
    return False


HEALTH_PROBE = (
    "if command -v curl >/dev/null 2>&1; then curl -fsS --max-time 3 http://127.0.0.1:32400/identity; "
    "elif command -v python3 >/dev/null 2>&1; then python3 -c \"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:32400/identity', timeout=3).read().decode())\"; "
    "elif command -v wget >/dev/null 2>&1; then wget -qO- --timeout=3 http://127.0.0.1:32400/identity; fi"
)


def wait_until_healthy(
    client: SSHClient,
    expected_id: str,
    timeout_s: int,
    log: Callable[..., None],
    check_cancel: Callable[[], None] = lambda: None,
    role: str = "target",
) -> bool:
    """Poll :32400/identity on a host. With expected_id, a server with another machineIdentifier does not count."""
    warned_id = False
    for _ in range(max(1, int(timeout_s) // 2)):
        check_cancel()
        res = client.run(HEALTH_PROBE, sudo=False, timeout=10)
        if res.returncode == 0 and "MediaContainer" in res.stdout:
            m = re.search(r"""machineIdentifier=["']([^"']*)["']""", res.stdout)
            if expected_id and m and m.group(1) != expected_id:
                if not warned_id:
                    warned_id = True
                    log(f"The server answering on the {role} has machineIdentifier {m.group(1)}, expected {expected_id}.",
                        level="warn")
            else:
                return True
        time.sleep(2)
    return False


def _choose_compression(options: MigrationOptions, src: PlexInstallation, dst: PlexInstallation) -> str:
    if options.compression in ("zstd", "gzip", "none"):
        if options.compression == "zstd" and not (src.tools.get("zstd") and dst.tools.get("zstd")):
            return "gzip" if (src.tools.get("gzip") and dst.tools.get("gzip")) else "none"
        if options.compression == "gzip" and not (src.tools.get("gzip") and dst.tools.get("gzip")):
            return "none"
        return options.compression

    if src.tools.get("zstd") and dst.tools.get("zstd"):
        return "zstd"
    if src.tools.get("gzip") and dst.tools.get("gzip"):
        return "gzip"
    return "none"


def _compression_stages(compression: str) -> tuple[List[str], List[str]]:
    """Return (compress stages for the source, decompress stages for the target)."""
    if compression == "zstd":
        return ["zstd -T0 -3 -c"], ["zstd -d -c"]
    if compression == "gzip":
        return ["gzip -1 -c"], ["gzip -d -c"]
    return [], []


def _build_tar_excludes(options: MigrationOptions) -> List[str]:
    excludes = [
        "./Updates",
        "./Crash Reports",
        "./*.pid",
        "./plexmediaserver.pid",
        f"./{MARKER_NAME}",  # never copy a marker along: it would make the copy look like one of our jobs
    ]
    if options.exclude_cache:
        excludes.append("./Cache")
    if options.exclude_logs:
        excludes.append("./Logs")
    return excludes


class PlexMigrator:
    """Executes a MigrationJob cleanly over SSH."""

    def __init__(self, job: MigrationJob) -> None:
        self.job = job
        # Bookkeeping for rollback when a step fails halfway.
        self._stopped_source = False
        self._stopped_target = False
        self._staging_dir = ""  # fresh dir the data is transferred into
        self._backup_dir = ""  # where the existing target data dir is moved to, whole
        self._old_target_moved = False
        self._swapped = False
        self._target_start_issued = False
        self._transfer_started = False
        self._failed_dir = ""
        self._tag = f"pm-run-{job.job_id}"
        # Fail-safes: state journal and dead man's switches (role -> watchdog dir on that host)
        self._journal = JobJournal()
        self._journal_active = False
        self._journal_warned = False
        self._state_status = "running"
        self._current_step = ""
        self._watchdogs: Dict[str, str] = {}
        self._wd_fired: Dict[str, str] = {}
        self._wd_claimed: set = set()
        self._hb_stop = threading.Event()
        self._hb_thread: Optional[threading.Thread] = None
        # docker compose file we edited to map media into the container (None if untouched)
        self._compose: Optional[ComposeTarget] = None
        self._container_recreated = False
        # New Docker Plex this job creates on a target without Plex (None otherwise)
        self._new_docker: Optional[NewDockerPlan] = None
        self._new_docker_text = ""
        # Dry run: problems that would stop a real run, collected so the dry run shows all of them at once
        self._dry_problems: List[tuple] = []  # (step id, message)

    # ------------------------------------------------------------------ fail-safe plumbing --

    def _state(self) -> Dict[str, Any]:
        job = self.job
        return {
            "status": self._state_status,
            "created_at": job.created_at,
            "current_step": self._current_step,
            "error": job.error,
            "source_config": job.source_config.to_safe_dict(),
            "target_config": job.target_config.to_safe_dict(),
            "options": job.options.to_dict(),
            "source_info": job.source_info.to_dict() if job.source_info else None,
            "target_info": job.target_info.to_dict() if job.target_info else None,
            "stopped_source": self._stopped_source,
            "stopped_target": self._stopped_target,
            "transfer_started": self._transfer_started,
            "staging_dir": self._staging_dir,
            "backup_dir": self._backup_dir,
            "failed_dir": self._failed_dir,
            "old_target_moved": self._old_target_moved,
            "swapped": self._swapped,
            "target_start_issued": self._target_start_issued,
            "watchdogs": dict(self._watchdogs),
            "compose": self._compose.to_dict() if self._compose else None,
            "container_recreated": self._container_recreated,
            "new_docker": self._new_docker.to_dict() if self._new_docker else None,
        }

    def _save_state(self, status: Optional[str] = None, strict: bool = False) -> None:
        """Write the journal. strict=True (before anything is changed) aborts the migration if it cannot be written."""
        if self.job.options.dry_run:
            return
        if status:
            self._state_status = status
        self._journal_active = True
        try:
            self._journal.save(self.job.job_id, self._state())
        except Exception as exc:
            if strict:
                raise SSHError(
                    f"Cannot write the recovery journal in {self._journal.dir} ({exc}); refusing to change anything "
                    "without it. Set PLEX_MIGRATOR_STATE_DIR to a writable directory."
                )
            if not self._journal_warned:
                self._journal_warned = True
                self.job.log(f"Warning: could not update the recovery journal: {exc}", level="warn")

    def _client_for(self, role: str, src_client: SSHClient, dst_client: SSHClient) -> tuple:
        if role == "source":
            return src_client, self.job.source_config.use_sudo
        return dst_client, self.job.target_config.use_sudo

    def _arm_watchdogs(
        self, src_client: SSHClient, src_info: PlexInstallation, dst_client: SSHClient, dst_info: PlexInstallation
    ) -> None:
        """Install a dead man's switch on both hosts before anything is stopped."""
        job = self.job
        minutes = int(job.options.failsafe_minutes or 0)
        if minutes <= 0:
            job.log("Failsafe (dead man's switch) is turned off.", level="warn")
            return
        grace = minutes * 60
        script = target_rollback_script(
            dst_info.data_dir, self._staging_dir, self._backup_dir, self._failed_dir, job.job_id
        )
        tgt_action = f"( {script} )"
        if self._compose:
            tgt_action += f" && {self._compose.restore_cmd()}"
        # The container is never recreated before the switch is disarmed, so a plain start is right here.
        tgt_start = _service_control_cmd(dst_info, "start") if dst_info.is_running else None
        if tgt_start:
            tgt_action += f" && {tgt_start}"
        actions = [("target", dst_client, job.target_config.use_sudo, tgt_action)]
        src_start = _service_control_cmd(src_info, "start") if (job.options.stop_source and src_info.is_running) else None
        if src_start:
            actions.append(("source", src_client, job.source_config.use_sudo, src_start))
        for role, client, sudo, action in actions:
            wd = watchdog_dir(job.job_id, role)
            arm_watchdog(client, sudo, wd, grace, action)
            self._watchdogs[role] = wd
            self._save_state()
        job.log(
            f"Failsafe armed on {' and '.join(r for r, *_ in actions)}: if this tool goes silent for {minutes} minutes "
            "(crash, closed laptop, lost network), each host puts itself back the way it was."
        )
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop, args=(src_client, dst_client), daemon=True, name=f"pm-hb-{job.job_id}"
        )
        self._hb_thread.start()

    def _heartbeat_loop(self, src_client: SSHClient, dst_client: SSHClient) -> None:
        while not self._hb_stop.wait(HEARTBEAT_INTERVAL_S):
            for role, wd in list(self._watchdogs.items()):
                if role in self._wd_claimed:
                    continue
                client, sudo = self._client_for(role, src_client, dst_client)
                try:
                    state = heartbeat(client, sudo, wd)
                except Exception:
                    continue  # unreachable for now; the watchdog there decides on its own
                if state and "disarmed" not in state:
                    self._wd_fired[role] = state

    def _stop_heartbeats(self) -> None:
        self._hb_stop.set()
        t = self._hb_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=25)

    def _disarm_watchdogs(self, src_client: SSHClient, dst_client: SSHClient) -> None:
        """Right before Plex starts on the target: no host may restore itself after this point."""
        if not self._watchdogs:
            return
        fired = []
        for role in ("source", "target"):
            wd = self._watchdogs.get(role)
            if not wd:
                continue
            client, sudo = self._client_for(role, src_client, dst_client)
            if disarm_watchdog(client, sudo, wd):
                self._wd_claimed.add(role)
                try:
                    remove_watchdog(client, sudo, wd)
                except Exception:
                    pass
                del self._watchdogs[role]
                self._wd_claimed.discard(role)
            else:
                fired.append(role)
                self._wd_fired.setdefault(role, "fired")
            self._save_state()
        if fired:
            raise SSHError(
                f"The failsafe on the {' and '.join(fired)} already fired (this tool was out of touch for longer than "
                f"{self.job.options.failsafe_minutes} minutes), so that host has put itself back. The migration is aborted."
            )
        self._stop_heartbeats()

    def _await_fired(self, role: str, client: SSHClient, sudo: bool) -> str:
        """Wait for a watchdog that fired to finish. Returns 'ok', 'failed' or 'unknown'."""
        wd = self._watchdogs.get(role) or watchdog_dir(self.job.job_id, role)
        q = shlex.quote(wd)
        for _ in range(20):
            try:
                state = client.run(f"cat {q}/state 2>/dev/null; true", sudo=sudo, timeout=20).stdout
            except Exception:
                state = ""
            m = re.search(r"action exit (\d+)", state)
            if m:
                return "ok" if m.group(1) == "0" else "failed"
            time.sleep(3)
        return "unknown"

    def _target_start_cmd(self, dst_info: PlexInstallation, recreate: bool) -> Optional[str]:
        """`docker start` normally; `compose up -d` when the container must pick up a changed compose file."""
        if self._compose and recreate:
            return self._compose.up_cmd()
        return _service_control_cmd(dst_info, "start")

    def _run_long(self, client: SSHClient, command: str, sudo: bool) -> Any:
        """Run a long transfer command tagged (so a rollback can kill it) and cancellable."""
        tagged = tag_command(command, self._tag)
        fn = getattr(client, "run_cancellable", None)
        if callable(fn):
            return fn(tagged, sudo=sudo, cancel_event=self.job.cancel_event, check=True)
        return client.run(tagged, sudo=sudo, timeout=None, check=True)

    def run(self) -> MigrationJob:
        job = self.job
        job.status = "running"
        dry = job.options.dry_run
        job.log(
            f"Starting Plex migration ({'DRY RUN' if dry else 'LIVE'}): "
            f"{job.source_config.host} -> {job.target_config.host} [mode={job.options.transfer_mode}]"
        )

        src_client = SSHClient(job.source_config)
        dst_client = SSHClient(job.target_config)
        current_step = "preflight"
        if job.options.deferred_paths and not job.options.disable_auto_empty_trash:
            job.options.disable_auto_empty_trash = True
            job.log("Automatic trash emptying is turned off in Plex anyway: some library folders move later, and "
                    "Plex would otherwise delete their items.", level="warn")

        try:
            # 1. Preflight & Discovery
            job.set_step("preflight", "running")
            src_info, dst_info, est_bytes, compression = self._step_preflight(src_client, dst_client)
            job.source_info = src_info
            job.target_info = dst_info
            job.estimated_bytes = est_bytes
            job.set_step(
                "preflight",
                "completed",
                f"Source: {src_info.server_name or src_info.data_dir} ({_human_bytes(est_bytes)}) -> Target: {dst_info.data_dir}",
            )
            # From here on changes can happen: without a journal there is no recovery after a crash.
            self._save_state("running", strict=True)

            # 1b. Media mounts the user confirmed (before anything is stopped, so a failing
            #     test mount costs no downtime)
            current_step = self._current_step = "prepare_mounts"
            job.set_step("prepare_mounts", "running")
            mount_detail = self._step_prepare_mounts(src_client, src_info, dst_client, dst_info)
            job.set_step("prepare_mounts", "skipped" if not mount_detail else "completed", mount_detail)

            # 2. Backup target
            current_step = self._current_step = "backup_target"
            job.set_step("backup_target", "running")
            self._step_backup_target(dst_client, dst_info)
            self._save_state()
            job.set_step("backup_target", "completed")

            # 3. Stop services
            current_step = self._current_step = "stop_services"
            job.set_step("stop_services", "running")
            self._step_stop_services(src_client, src_info, dst_client, dst_info)
            job.set_step("stop_services", "completed")

            # 4. Transfer Plex AppData (+ optional media files)
            current_step = self._current_step = "transfer_data"
            job.set_step("transfer_data", "running")
            transferred = self._step_transfer_data(src_client, src_info, dst_client, dst_info, compression)
            self._swap_in_staging(dst_client, dst_info)
            job.set_step("transfer_data", "completed", f"Transferred {_human_bytes(transferred)}")

            # 5. Configure Preferences.xml & Remap SQLite DB paths & Integrity Check
            current_step = self._current_step = "configure_target"
            job.set_step("configure_target", "running")
            remap_counts, integrity = self._step_configure_target(src_client, src_info, dst_client, dst_info)
            job.set_step("configure_target", "completed", f"DB integrity: {integrity}")

            # 5b. Library folders and sample media files reachable by the Plex user on the target
            current_step = self._current_step = "verify_media"
            job.set_step("verify_media", "running")
            media_detail = self._step_verify_media(dst_client, dst_info)
            job.set_step("verify_media", "skipped" if media_detail.startswith("Skipped") else "completed", media_detail)

            # 6. Fix ownership
            current_step = self._current_step = "fix_ownership"
            job.set_step("fix_ownership", "running")
            self._step_fix_ownership(dst_client, dst_info)
            job.set_step("fix_ownership", "completed")

            # 7. Start Target & Verify
            current_step = self._current_step = "start_and_verify"
            job.set_step("start_and_verify", "running")
            healthy = self._step_start_and_verify(src_client, src_info, dst_client, dst_info)
            job.set_step("start_and_verify", "completed", "Plex :32400/identity healthy" if healthy else "Started (HTTP check pending)")
            self._remove_marker(dst_client, dst_info)
            if dry:
                pass
            elif self._new_docker:
                job.log(f"Plex now runs in the new container '{self._new_docker.container_name}' "
                        f"({self._new_docker.image}); its compose file is {self._new_docker.compose_file}.")
            elif self._compose:
                job.log(f"The original docker compose file is kept at {self._compose.backup}.")
            self._finish_backup(dst_client, healthy)
            if job.options.stop_source and job.options.clone_identity:
                self._disable_source_autostart(src_client, src_info)

            if self._dry_problems:
                for step_id, m in self._dry_problems:
                    job.set_step(step_id, "failed", m)
                current_step = self._dry_problems[-1][0]
                n = len(self._dry_problems)
                raise SSHError(f"The dry run found {n} problem(s) that would stop a real run: "
                               + " | ".join(m for _, m in self._dry_problems))
            self._deferred_instructions()
            job.status = "completed"
            job.finished_at = time.time()
            job.summary = {
                "dry_run": dry,
                "bytes_transferred": transferred,
                "compression": compression,
                "remap_counts": remap_counts,
                "db_integrity": integrity,
                "target_healthy": healthy,
                "target_data_dir": dst_info.data_dir,
                "target_backup_dir": self._backup_dir if self._old_target_moved else "",
                "deferred_paths": list(job.options.deferred_paths),
            }
            if self._new_docker:
                job.summary.update({"docker_compose": self._new_docker_text,
                                    "docker_compose_code": compose_digest(self._new_docker_text),
                                    "docker_compose_file": self._new_docker.compose_file,
                                    "docker_image": self._new_docker.image})
            self._save_state("completed")
            job.log("Migration completed successfully!", level="success")
            job._emit("done", {"status": "completed", "summary": job.summary})

        except BaseException as exc:
            # BaseException too: Ctrl+C, SIGTERM/SIGHUP (turned into KeyboardInterrupt by the CLI) and
            # SystemExit must roll back exactly like an error does. They are re-raised afterwards.
            interrupted = not isinstance(exc, Exception)
            if isinstance(exc, KeyboardInterrupt):
                job.cancel_event.set()
                msg = "Interrupted (Ctrl+C or a termination signal)"
            else:
                msg = str(exc) or type(exc).__name__
            job.error = msg
            job.status = "cancelled" if job.cancel_event.is_set() else "failed"
            job.finished_at = time.time()
            job.set_step(current_step, "failed", msg)
            job.log(f"Migration failed during {current_step}: {msg}", level="error")
            if not dry and self._journal_active:
                self._save_state("rolling_back")
                self._rollback(src_client, job.source_info, dst_client, job.target_info)
            job._emit("done", {"status": job.status, "error": msg})
            if interrupted:
                raise
        finally:
            self._stop_heartbeats()
            src_client.close()
            dst_client.close()
            # Do not keep secrets around in the job registry once they are no longer needed.
            for cfg in (job.source_config, job.target_config):
                cfg.password = ""
                cfg.sudo_password = ""

        return job

    def _check_cancel(self) -> None:
        if self._wd_fired:
            roles = " and ".join(sorted(self._wd_fired))
            raise SSHError(
                f"The failsafe on the {roles} fired (this tool was out of touch for longer than "
                f"{self.job.options.failsafe_minutes} minutes), so that host has put itself back. The migration is aborted."
            )
        if self.job.cancel_event.is_set():
            raise SSHError("Migration cancelled by user")

    def _step_preflight(
        self, src_client: SSHClient, dst_client: SSHClient
    ) -> tuple[PlexInstallation, PlexInstallation, int, str]:
        job = self.job
        self._check_cancel()

        job.log(f"Testing SSH connection to source ({job.source_config.host})...")
        src_client.test_connection()
        job.log(f"Testing SSH connection to target ({job.target_config.host})...")
        dst_client.test_connection()

        job.log("Discovering source Plex Media Server installation...")
        src_info = discover_plex(src_client, job.source_config, role="source")
        job.log(
            f"Source detected: {src_info.install_type} ({src_info.os_name}) at {src_info.data_dir} "
            f"[server='{src_info.server_name or 'unknown'}', size={_human_bytes(src_info.total_size_bytes)}]"
        )

        if not src_info.data_dir_exists:
            raise SSHError(f"Source Plex data directory does not exist: {src_info.data_dir}")

        job.log("Discovering target Plex Media Server installation...")
        dst_info = discover_plex(dst_client, job.target_config, role="target")
        if job.options.docker_create:
            dst_info = self._plan_new_docker(src_client, src_info, dst_client, dst_info)
        job.log(
            f"Target detected: {dst_info.install_type} ({dst_info.os_name}) at {dst_info.data_dir} "
            f"[free={_human_bytes(dst_info.free_space_bytes)}]"
        )

        est_bytes = src_info.total_size_bytes
        if job.options.exclude_cache:
            est_bytes = max(0, est_bytes - src_info.cache_size_bytes)
        if job.options.exclude_logs:
            est_bytes = max(0, est_bytes - src_info.logs_size_bytes)

        if dst_info.free_space_bytes > 0 and est_bytes > 0:
            required = int(est_bytes * 1.05)
            if dst_info.free_space_bytes < required:
                raise SSHError(
                    f"Insufficient free space on target: {_human_bytes(dst_info.free_space_bytes)} available, "
                    f"need ~{_human_bytes(required)}"
                )

        for m in job.options.path_mappings:
            if not m.migrate_media_files:
                continue
            media_bytes = _du_bytes(src_client, m.source_prefix, src_info.os_type, sudo=job.source_config.use_sudo)
            media_free = _df_free_bytes(dst_client, m.target_prefix, sudo=job.target_config.use_sudo)
            if media_bytes > 0 and media_free > 0 and media_free < int(media_bytes * 1.02):
                raise SSHError(
                    f"Insufficient free space for media {m.source_prefix} -> {m.target_prefix}: "
                    f"{_human_bytes(media_free)} available, need ~{_human_bytes(int(media_bytes * 1.02))}"
                )
            job.log(f"Media to copy from {m.source_prefix}: {_human_bytes(media_bytes)} "
                    f"(free at {m.target_prefix}: {_human_bytes(media_free)})")

        if job.options.transfer_mode == "direct_rsync":
            if not (src_info.tools.get("rsync") and dst_info.tools.get("rsync")):
                raise SSHError("direct_rsync requires 'rsync' installed on both source and target hosts")
        else:
            if not (src_info.tools.get("tar") and dst_info.tools.get("tar")):
                raise SSHError("Transfer requires 'tar' installed on both source and target hosts")

        if job.options.transfer_mode in ("direct_rsync", "direct_tar") and job.target_config.use_sudo:
            probe = dst_client.run("sudo -n true", sudo=False, timeout=15)
            if probe.returncode != 0:
                raise SSHError(
                    f"{job.options.transfer_mode} needs passwordless sudo (NOPASSWD) on the target, because the "
                    "source connects to it without a terminal. Use relay mode, or allow `sudo -n` for this user."
                )

        verdict, msg = compare_versions(src_info.plex_version, dst_info.plex_version)
        if verdict == "older":
            if job.options.allow_older_target_version:
                job.log(f"Warning: {msg} Continuing because allow_older_target_version is set.", level="warn")
            else:
                raise SSHError(msg)
        elif verdict == "unknown":
            job.log(f"Warning: {msg} Make sure the target runs the same or a newer Plex version.", level="warn")
        else:
            job.log(msg)

        compression = _choose_compression(job.options, src_info, dst_info)
        job.log(
            f"Estimated transfer payload: {_human_bytes(est_bytes)} "
            f"(compression={compression}, exclude_cache={job.options.exclude_cache}, exclude_logs={job.options.exclude_logs})"
        )
        return src_info, dst_info, est_bytes, compression

    def _step_backup_target(self, dst_client: SSHClient, dst_info: PlexInstallation) -> None:
        """Plan the staging and backup paths next to the target data dir.

        Data is transferred into a fresh staging dir, never on top of the existing
        data dir, so stale files (old -wal/-shm journals, old metadata) cannot mix
        with the migrated ones. After the transfer, the existing data dir is moved
        aside whole (a rename on the same filesystem, so it costs no extra space)
        and the staging dir takes its place. On failure this is undone.
        """
        job = self.job
        self._check_cancel()
        base = dst_info.data_dir.rstrip("/")
        ts = time.strftime("%Y%m%d-%H%M%S")
        self._staging_dir = f"{base}.pm-incoming-{job.job_id}"
        self._backup_dir = f"{base}.pm-backup-{ts}"
        self._failed_dir = f"{base}.pm-failed-{job.job_id}"

        if job.options.dry_run:
            job.log(f"[DRY RUN] Would transfer into staging dir {self._staging_dir}")
            if dst_info.data_dir_exists:
                job.log(f"[DRY RUN] Would move existing target data dir to {self._backup_dir} before switching")
            return

        q_stage, q_bak = shlex.quote(self._staging_dir), shlex.quote(self._backup_dir)
        res = dst_client.run(
            f"for p in {q_stage} {q_bak}; do [ -e \"$p\" ] && echo \"EXISTS:$p\"; done; true",
            sudo=job.target_config.use_sudo,
            timeout=15,
        )
        if "EXISTS:" in res.stdout:
            raise SSHError(f"Refusing to continue, path already exists on target: {res.stdout.strip()}")
        if dst_info.data_dir_exists:
            job.log(f"Existing target data dir will be kept, whole, at {self._backup_dir}")
        else:
            job.log("Target data directory does not exist yet; nothing to back up.")

    def _step_stop_services(
        self,
        src_client: SSHClient,
        src_info: PlexInstallation,
        dst_client: SSHClient,
        dst_info: PlexInstallation,
    ) -> None:
        job = self.job
        self._check_cancel()
        if not job.options.dry_run:
            self._arm_watchdogs(src_client, src_info, dst_client, dst_info)

        if dst_info.is_running:
            cmd = _service_control_cmd(dst_info, "stop")
            if cmd:
                if job.options.dry_run:
                    job.log(f"[DRY RUN] Would stop target Plex ({dst_info.install_type}): {cmd}")
                else:
                    job.log(f"Stopping target Plex ({dst_info.install_type})...")
                    self._stopped_target = True  # set first: a stop that times out may still have stopped it
                    self._save_state()
                    dst_client.run(cmd, sudo=job.target_config.use_sudo, timeout=60)
                    if not _wait_until_stopped(dst_client, dst_info, sudo=job.target_config.use_sudo):
                        raise SSHError("Target Plex is still running after stop; aborting so its data dir is not changed underneath it.")
        else:
            job.log("Target Plex is already stopped.")

        if job.options.stop_source:
            if src_info.is_running:
                cmd = _service_control_cmd(src_info, "stop")
                if cmd:
                    if job.options.dry_run:
                        job.log(f"[DRY RUN] Would stop source Plex ({src_info.install_type}): {cmd}")
                    else:
                        job.log(f"Stopping source Plex ({src_info.install_type}) for SQLite consistency...")
                        self._stopped_source = True
                        self._save_state()
                        src_client.run(cmd, sudo=job.source_config.use_sudo, timeout=60)
                        if not _wait_until_stopped(src_client, src_info, sudo=job.source_config.use_sudo):
                            raise SSHError("Source Plex failed to stop cleanly; aborting to avoid DB corruption.")
            else:
                job.log("Source Plex is already stopped.")

            # Checkpoint SQLite WAL on source if python3 or sqlite3 exists
            if not job.options.dry_run and src_info.has_database:
                db_file = f"{src_info.data_dir}/Plug-in Support/Databases/com.plexapp.plugins.library.db"
                ck = None
                if src_info.tools.get("python3"):
                    ck = src_client.run_python(
                        "import sqlite3, sys; c=sqlite3.connect(sys.argv[1]); c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()",
                        args=[db_file],
                        sudo=job.source_config.use_sudo,
                        timeout=30,
                    )
                elif src_info.tools.get("sqlite3"):
                    ck = src_client.run(
                        f"sqlite3 {shlex.quote(db_file)} 'PRAGMA wal_checkpoint(TRUNCATE);'",
                        sudo=job.source_config.use_sudo,
                        timeout=30,
                    )
                if ck is not None:
                    if ck.returncode == 0:
                        job.log("Checkpointed source SQLite WAL journal.")
                    else:
                        job.log(
                            f"Warning: WAL checkpoint on source failed (exit {ck.returncode}): {ck.stderr.strip()[:300]}. "
                            "The -wal file is transferred along with the database.",
                            level="warn",
                        )
        else:
            job.log("Warning: stop_source is disabled; transferring live DB may risk WAL inconsistency.", level="warn")

    def _step_transfer_data(
        self,
        src_client: SSHClient,
        src_info: PlexInstallation,
        dst_client: SSHClient,
        dst_info: PlexInstallation,
        compression: str,
    ) -> int:
        job = self.job
        self._check_cancel()
        excludes = _build_tar_excludes(job.options)

        if job.options.dry_run:
            job.log(
                f"[DRY RUN] Would create staging directory {self._staging_dir or dst_info.data_dir} and transfer Plex data "
                f"via {job.options.transfer_mode} (compression={compression}, excludes={excludes})"
            )
            for m in job.options.path_mappings:
                if m.migrate_media_files:
                    job.log(f"[DRY RUN] Would transfer media files: {m.source_prefix} -> {m.target_prefix}")
            return 0

        staging = self._staging_dir or dst_info.data_dir
        self._transfer_started = True
        self._save_state()
        dst_client.run(f"mkdir -p {shlex.quote(staging)}", sudo=job.target_config.use_sudo, timeout=20, check=True)
        if self._staging_dir:
            # The marker lets the rollback script (and the failsafe on the host) recognise our own copy.
            dst_client.run(
                f"printf '%s\\n' {shlex.quote(job.job_id)} > {shlex.quote(staging + '/' + MARKER_NAME)}",
                sudo=job.target_config.use_sudo, timeout=20, check=True,
            )

        if job.options.transfer_mode == "relay":
            transferred = self._transfer_via_relay(
                src_client,
                src_info.data_dir,
                dst_client,
                staging,
                excludes,
                compression,
                src_os=src_info.os_type,
            )
        elif job.options.transfer_mode == "direct_rsync":
            transferred = self._transfer_direct_rsync(src_client, src_info.data_dir, dst_client, staging, excludes)
        elif job.options.transfer_mode == "direct_tar":
            transferred = self._transfer_direct_tar(src_client, src_info.data_dir, dst_client, staging, excludes, compression, src_info.os_type)
        else:
            raise SSHError(f"Unknown transfer_mode: {job.options.transfer_mode}")

        # Optional media directory transfers
        for m in job.options.path_mappings:
            if not m.migrate_media_files:
                continue
            self._check_cancel()
            job.log(f"Migrating media files: {m.source_prefix} -> {m.target_prefix}...")
            dst_client.run(f"mkdir -p {shlex.quote(m.target_prefix)}", sudo=job.target_config.use_sudo, timeout=20, check=True)
            if job.options.transfer_mode == "direct_rsync":
                self._transfer_direct_rsync(src_client, m.source_prefix, dst_client, m.target_prefix, excludes=[])
            else:
                self._transfer_via_relay(
                    src_client,
                    m.source_prefix,
                    dst_client,
                    m.target_prefix,
                    excludes=[],
                    compression=compression,
                    src_os=src_info.os_type,
                )

        return transferred

    def _transfer_via_relay(
        self,
        src_client: SSHClient,
        src_dir: str,
        dst_client: SSHClient,
        dst_dir: str,
        excludes: List[str],
        compression: str,
        src_os: str = "linux",
    ) -> int:
        job = self.job
        excl_flags = " ".join(f"--exclude={shlex.quote(e)}" for e in excludes)
        env_prefix = "COPYFILE_DISABLE=1 " if src_os == "darwin" else ""

        compress, decompress = _compression_stages(compression)
        tar_create = f"{env_prefix}tar -C {shlex.quote(src_dir)} {excl_flags} -cf - ."
        tar_extract = f"tar -C {shlex.quote(dst_dir)} -xf -"
        # pipefail_command: a tar that fails halfway must fail the step, not be hidden behind zstd's exit 0
        # Tagged, so a rollback can find and kill them if the local side dies or is interrupted.
        src_cmd = tag_command(pipefail_command([tar_create] + compress), self._tag)
        dst_cmd = tag_command(pipefail_command(decompress + [tar_extract]), self._tag)

        job.log(f"Streaming Plex archive via local relay (compression={compression})...")
        return stream_pipe_transfer(
            source_client=src_client,
            source_cmd=src_cmd,
            target_client=dst_client,
            target_cmd=dst_cmd,
            source_sudo=job.source_config.use_sudo,
            target_sudo=job.target_config.use_sudo,
            on_progress=job.update_transfer_progress,
            cancel_event=job.cancel_event,
        )

    def _with_ephemeral_target_key(
        self, src_client: SSHClient, dst_client: SSHClient, fn: Callable[[str, str], int]
    ) -> int:
        """Set up source->target SSH with an ephemeral ed25519 key, call fn(ssh_cmd, dest), always clean up.

        - The target is addressed by its resolved hostname/port/user (`ssh -G`), since the
          source does not know aliases from the local ~/.ssh/config.
        - The target's host keys are read over the already trusted connection and pinned in
          a private known_hosts file on the source (no StrictHostKeyChecking=no).
        - Cleanup errors are logged, not swallowed.
        """
        job = self.job
        tag = f"plex-migrator-temp-{job.job_id}"
        alias = f"pm-target-{job.job_id}"
        src_key_path = f"/tmp/.pm_key_{job.job_id}"
        src_known_path = f"/tmp/.pm_known_{job.job_id}"

        resolve = getattr(dst_client, "resolved_endpoint", None)
        if callable(resolve):
            user, host, port = resolve()
        else:
            user, host, port = job.target_config.user, job.target_config.host, int(job.target_config.port or 22)
        dest = f"{user}@{host}" if user else host

        with tempfile.TemporaryDirectory(prefix="pm-ekey-") as tmp:
            priv_local = os.path.join(tmp, "id_ed25519")
            pub_local = priv_local + ".pub"
            subprocess.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-C", tag, "-f", priv_local],
                check=True,
                capture_output=True,
            )
            pub_key = Path(pub_local).read_text(encoding="utf-8").strip()
            priv_key = Path(priv_local).read_text(encoding="utf-8")

        host_keys = []
        hk = dst_client.run("cat /etc/ssh/ssh_host_*_key.pub 2>/dev/null; true", sudo=False, timeout=15)
        for line in hk.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and (parts[0].startswith("ssh-") or parts[0].startswith("ecdsa-")):
                host_keys.append(f"{alias} {parts[0]} {parts[1]}")

        ssh_cmd = (
            f"ssh -i {shlex.quote(src_key_path)} -o IdentitiesOnly=yes -o BatchMode=yes "
            f"-o UserKnownHostsFile={shlex.quote(src_known_path)} -o HostKeyAlias={alias} "
        )
        if host_keys:
            ssh_cmd += "-o StrictHostKeyChecking=yes"
        else:
            job.log(
                "Warning: could not read the target's SSH host keys; the source will trust the key it first sees "
                "for this one transfer. Use relay mode if that is not acceptable.",
                level="warn",
            )
            ssh_cmd += "-o StrictHostKeyChecking=accept-new"
        if port != 22:
            ssh_cmd += f" -p {int(port)}"

        cleanup_needed = False
        try:
            # Authorize key on target
            dst_client.run(
                f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
                f"printf '%s\\n' {shlex.quote(pub_key)} >> ~/.ssh/authorized_keys",
                sudo=False,
                timeout=15,
                check=True,
            )
            cleanup_needed = True

            # Put temporary private key and pinned host keys on source
            src_client.run(
                f"umask 077 && cat > {shlex.quote(src_key_path)}",
                sudo=False,
                stdin_data=priv_key,
                timeout=15,
                check=True,
            )
            src_client.run(
                f"umask 077 && cat > {shlex.quote(src_known_path)}",
                sudo=False,
                stdin_data="".join(k + "\n" for k in host_keys),
                timeout=15,
                check=True,
            )
            return fn(ssh_cmd, dest)
        finally:
            try:
                src_client.run(f"rm -f {shlex.quote(src_key_path)} {shlex.quote(src_known_path)}",
                               sudo=False, timeout=10, check=True)
            except Exception as exc:
                job.log(f"Warning: could not remove temporary key {src_key_path} on source: {exc}", level="warn")
            if cleanup_needed:
                try:
                    # grep exits 1 when no lines remain (the temp key was the only one); that is still a success.
                    dst_client.run(
                        f"if [ -f ~/.ssh/authorized_keys ]; then "
                        f"grep -v -F {shlex.quote(tag)} ~/.ssh/authorized_keys > ~/.ssh/authorized_keys.pm_tmp; "
                        f"rc=$?; if [ $rc -gt 1 ]; then rm -f ~/.ssh/authorized_keys.pm_tmp; exit $rc; fi; "
                        f"mv ~/.ssh/authorized_keys.pm_tmp ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys; fi",
                        sudo=False,
                        timeout=15,
                        check=True,
                    )
                except Exception as exc:
                    job.log(
                        f"Warning: could not remove the temporary key ({tag}) from ~/.ssh/authorized_keys on the target; "
                        f"remove that line by hand: {exc}",
                        level="error",
                    )

    def _transfer_direct_rsync(
        self,
        src_client: SSHClient,
        src_dir: str,
        dst_client: SSHClient,
        dst_dir: str,
        excludes: List[str],
    ) -> int:
        job = self.job
        job.log("Setting up direct server-to-server rsync via ephemeral SSH key...")

        def _run_rsync(ssh_cmd: str, dest: str) -> int:
            # Anchor excludes at the transfer root ("./Updates" -> "/Updates"), as tar does.
            excl_flags = " ".join(
                f"--exclude={shlex.quote('/' + e[2:] if e.startswith('./') else e)}" for e in excludes
            )
            rsync_path_flag = "--rsync-path='sudo -n rsync'" if job.target_config.use_sudo else ""

            # --stats instead of --info=stats2: the latter needs rsync >= 3.1 (macOS ships 2.6.9 / openrsync)
            cmd = (
                f"rsync -aH --numeric-ids --stats {excl_flags} {rsync_path_flag} "
                f"-e {shlex.quote(ssh_cmd)} "
                f"{shlex.quote(src_dir.rstrip('/') + '/')} "
                f"{shlex.quote(dest + ':' + dst_dir.rstrip('/') + '/')}"
            )
            res = self._run_long(src_client, cmd, job.source_config.use_sudo)
            # Parse total transferred size if reported
            for line in res.stdout.splitlines():
                if "Total transferred file size:" in line or "Total file size:" in line:
                    digits = "".join(ch for ch in line.split(":", 1)[1] if ch.isdigit())
                    if digits:
                        return int(digits)
            return job.estimated_bytes

        return self._with_ephemeral_target_key(src_client, dst_client, _run_rsync)

    def _transfer_direct_tar(
        self,
        src_client: SSHClient,
        src_dir: str,
        dst_client: SSHClient,
        dst_dir: str,
        excludes: List[str],
        compression: str,
        src_os: str,
    ) -> int:
        job = self.job
        job.log(f"Setting up direct server-to-server tar stream (compression={compression})...")

        def _run_tar(ssh_cmd: str, dest: str) -> int:
            excl_flags = " ".join(f"--exclude={shlex.quote(e)}" for e in excludes)
            env_prefix = "COPYFILE_DISABLE=1 " if src_os == "darwin" else ""
            compress, decompress = _compression_stages(compression)

            remote_extract = pipefail_command(decompress + [f"tar -C {shlex.quote(dst_dir)} -xf -"])
            if job.target_config.use_sudo:
                remote_extract = f"sudo -n sh -c {shlex.quote(remote_extract)}"

            cmd = pipefail_command(
                [f"{env_prefix}tar -C {shlex.quote(src_dir)} {excl_flags} -cf - ."]
                + compress
                + [f"{ssh_cmd} {shlex.quote(dest)} {shlex.quote(remote_extract)}"]
            )
            self._run_long(src_client, cmd, job.source_config.use_sudo)
            return job.estimated_bytes

        return self._with_ephemeral_target_key(src_client, dst_client, _run_tar)

    def _step_prepare_mounts(
        self,
        src_client: SSHClient,
        src_info: PlexInstallation,
        dst_client: SSHClient,
        dst_info: PlexInstallation,
    ) -> str:
        job = self.job
        self._check_cancel()
        is_container = dst_info.install_type in ("docker", "podman") and bool(dst_info.container_name)
        if not job.options.apply_mounts and not is_container:
            return ""
        planner = MountPlanner(src_client, src_info, job.source_config.use_sudo,
                               dst_client, dst_info, job.target_config.use_sudo)
        details = []
        if job.options.apply_mounts:
            planner.plan()
            for w in planner.warnings:
                job.log(f"Mounts: {w}", level="warn")
            done = planner.apply(job.options.apply_mounts, lambda m, lvl="info": job.log(m, level=lvl),
                                 dry_run=job.options.dry_run, on_problem=self._problem)
            details.append(f"Dry run: {len(job.options.apply_mounts)} mount(s) tested" if job.options.dry_run
                           else f"{len(done)} mount(s) ready: {', '.join(done)}")
        if self._new_docker:
            details.append(self._step_new_docker(dst_client))
        elif is_container:
            details.append(self._step_container_paths(dst_client, dst_info, planner))
        return "; ".join(d for d in details if d)

    def _is_deferred(self, path: str) -> bool:
        return any(_under(path, d) for d in self.job.options.deferred_paths)

    def _problem(self, msg: str) -> str:
        """A problem that stops a real run. A dry run notes it and carries on, to show every problem at once."""
        if not self.job.options.dry_run:
            raise SSHError(msg)
        self._dry_problems.append((self._current_step or "preflight", msg))
        self.job.log(f"Problem (a real run would stop here): {msg}", level="error")
        return "Problem found (see log)"

    def _log_deferred(self, deferred: List[str], container: bool) -> None:
        if not deferred:
            return
        job = self.job
        job.log(f"{len(deferred)} library folder(s) are marked to move later and are not checked: "
                + ", ".join(deferred) + ". Plex shows their items as unavailable until then; automatic trash "
                "emptying stays off, so nothing is removed.", level="warn")

    def _deferred_instructions(self) -> None:
        job = self.job
        ds = job.options.deferred_paths
        if not ds:
            return
        container = self._new_docker or (job.target_info and job.target_info.install_type in ("docker", "podman"))
        compose = (self._new_docker.compose_file if self._new_docker else self._compose.file if self._compose else "")
        lines = ["Folders to move later: " + ", ".join(ds) + "."]
        lines.append("Same path: once the disk/share is on the target, mount it at that path on the host"
                     + (", add it to the container (" + ", ".join(f'"{d}:{d}:ro,rslave"' for d in ds) + " under volumes"
                        + (f" in {compose}" if compose else "") + ", then docker compose up -d)" if container else "")
                     + " and scan the library in Plex: the items come back with their watch history.")
        lines.append("Another path: add the new folder to the library in Plex first, scan, then remove the old folder, "
                     "and only then empty the trash; Plex matches the moved files and keeps their history.")
        lines.append("Keep 'Empty trash automatically after every scan' off in Plex until all folders are back.")
        for l in lines:
            job.log(l, level="warn")

    def _absent_bind_sources(self, dst_client: SSHClient, binds: List[str], mountpoints: List[str]) -> List[str]:
        """Bind sources that do not exist on the target host (Docker would create empty root-owned folders).

        Folders on a mount this job sets up are fine: they appear once it is mounted.
        """
        coming = list(self.job.options.apply_mounts)
        check = [b for b in binds if not any(_under(b, m) for m in coming)]
        if not check:
            return []
        script = "; ".join(f"[ -d {shlex.quote(b)} ] || echo {shlex.quote('ABSENT:' + b)}" for b in check) + "; true"
        res = dst_client.run(script, sudo=self.job.target_config.use_sudo, timeout=30)
        return [l[len("ABSENT:"):] for l in res.stdout.splitlines() if l.startswith("ABSENT:")]

    def _absent_msg(self, absent: List[str]) -> str:
        return (f"{len(absent)} media folder(s) do not exist on the target host: {', '.join(absent)}. Mapping them into "
                "the container would make Docker create empty folders there. Copy or mount them first, or mark them "
                "as moving later (" + " ".join(f"--later {shlex.quote(a)}" for a in absent) + ").")

    def _library_roots(self, src_info: Optional[PlexInstallation]) -> List[str]:
        """The source's library folders, as Plex on the target sees them (after path mappings)."""
        roots: List[str] = []
        for sec in (src_info.library_sections if src_info else []):
            for rp in sec.root_paths:
                mapped = map_library_path(rp, self.job.options.path_mappings)
                if rp and mapped not in roots:
                    roots.append(mapped)
        return roots

    def _step_container_paths(self, dst_client: SSHClient, dst_info: PlexInstallation, planner: MountPlanner) -> str:
        """Every library folder must be visible inside the Plex container, at the path in the database."""
        job = self.job
        sudo = job.target_config.use_sudo
        all_roots = self._library_roots(job.source_info)
        roots = [r for r in all_roots if not self._is_deferred(r)]
        self._log_deferred([r for r in all_roots if self._is_deferred(r)], container=True)
        if not all_roots:
            job.log("Could not list the source's library folders (needs python3 on the source), so it is not "
                    "checked whether they are visible inside the target container.", level="warn")
            return ""
        pairs = container_path_map(dst_client, dst_info, sudo)
        missing = uncovered_paths(roots, pairs)
        name = dst_info.container_name
        if not missing:
            if not roots:
                return "Only folders marked to move later"
            job.log(f"All {len(roots)} library folder(s) are mapped into container {name}.")
            return f"{len(roots)} library folder(s) visible in the container"
        if not planner.items:
            try:
                planner.plan()
            except Exception:
                pass
        mountpoints = [i.mountpoint for i in planner.items if i.kind in ("nfs", "cifs")]
        binds = binds_for(missing, mountpoints)
        what = (f"{len(missing)} library folder(s) are not visible inside container {name}: {', '.join(missing[:8])}"
                + (" ..." if len(missing) > 8 else ""))

        def refuse(msg: str) -> str:
            if job.options.verify_media_paths:
                return self._problem(msg + " If some of them move later, mark them as such ('--later PATH').")
            job.log(msg + " (continuing because 'Verify media paths' is off)", level="warn")
            return "Library folders not mapped into the container (check disabled)"

        if not job.options.docker_add_mounts:
            return refuse(f"{what}. Turn on 'Add media mounts to the Docker container', or map them yourself: "
                          f"{docker_run_hint(binds)}")
        absent = self._absent_bind_sources(dst_client, binds, mountpoints)
        if absent:
            return self._problem(self._absent_msg(absent))
        ct = compose_target(dst_client, dst_info, sudo) if dst_info.install_type == "docker" else None
        if ct is None:
            return refuse(f"{what}. The container was not created with docker compose, so the tool cannot add "
                          f"them. Recreate it with these extra options: {docker_run_hint(binds)}")
        if job.options.dry_run:
            # Read-only check that the file can be edited, so the dry run shows real problems.
            problems = []
            for f in ct.config_files or []:
                res = dst_client.run(f"cat {shlex.quote(f)}", sudo=sudo, timeout=20)
                try:
                    add_volumes_to_compose(res.stdout, ct.service, binds)
                    problems = []
                    break
                except ComposeEditError as exc:
                    problems.append(f"{f}: {exc}")
            if problems or not ct.config_files or not ct.compose_cmd:
                return self._problem("The compose file cannot be edited automatically: "
                                     + ("; ".join(problems) or "compose file or 'docker compose' not found"))
            job.log(f"[DRY RUN] Would add to service '{ct.service}' in {', '.join(ct.config_files)} (Plex picks them up "
                    "when its container is recreated at the start, after the transfer): "
                    + ", ".join(f"{b}:{b}:{BIND_MODE}" for b in binds))
            self._compose = ct  # so the dry run shows the real start command (compose up), not docker start
            return f"Dry run: {len(binds)} container mount(s) planned"
        apply_compose_binds(dst_client, ct, binds, sudo, job.job_id,
                            lambda m, lvl="info": job.log(m, level=lvl))
        self._compose = ct
        self._save_state()
        return f"{len(binds)} mount(s) added to the container (takes effect at start)"

    # ------------------------------------------------------------------ new Docker Plex --

    def _plan_new_docker(
        self, src_client: SSHClient, src_info: PlexInstallation, dst_client: SSHClient, dst_info: PlexInstallation
    ) -> PlexInstallation:
        """Plan a new Docker Plex on a target without Plex; nothing on the target changes here."""
        job = self.job
        opts = job.options
        sudo = job.target_config.use_sudo
        base = (opts.docker_create_dir or "/opt/plex").rstrip("/")
        name = opts.docker_create_name or "plex"
        validate_settings(base, name, opts.docker_create_image)
        existing = [c for c in dst_info.candidates if c.get("running") or c.get("has_database")]
        if dst_info.is_running or dst_info.has_database or existing:
            where = dst_info.container_name or dst_info.service_name or dst_info.data_dir
            raise SSHError(f"The target already has a Plex installation ({dst_info.install_type}: {where}). "
                           "Migrate into that one (turn off 'Create a new Docker Plex'), or remove it first.")
        if job.target_config.plex_data_dir_override:
            job.log("The target data folder you set is ignored: the new Docker Plex keeps its data in "
                    f"{base}/config.", level="warn")

        kv = parse_kv(dst_client.run(target_probe_cmd(base, name), sudo=sudo, timeout=60).stdout)
        if kv.get("container_exists"):
            raise SSHError(f"A container named '{name}' already exists on the target; choose another name.")
        if kv.get("project_exists"):
            raise SSHError("The target already has containers of the docker compose project 'plex-migrated' "
                           "(from an earlier run?). Remove them first: docker compose -p plex-migrated down")
        if kv.get("port_busy"):
            raise SSHError("Something on the target already listens on port 32400, so the new Plex (host "
                           "network) cannot start there. Stop that first.")
        plan = NewDockerPlan(base_dir=base, container_name=name, source_host=job.source_config.host)
        if kv.get("docker") != "1":
            if not opts.docker_install:
                raise SSHError("Docker is not installed on the target. Allow the tool to install it ('Install "
                               "Docker if missing'), or install Docker with the compose plugin yourself.")
            plan.install_docker = True
        elif not kv.get("compose"):
            if not (opts.docker_install and kv.get("apt")):
                raise SSHError("Docker is installed on the target, but docker compose is not. Install the compose "
                               "plugin (apt install docker-compose-plugin), or allow the tool to install it.")
            plan.install_compose_plugin = True
        else:
            plan.compose_cmd = kv["compose"]

        # Image: exactly the source's version.
        if opts.docker_create_image:
            plan.image = opts.docker_create_image
            want, got = parse_version_str(src_info.plex_version), parse_version_str(plan.image.rsplit(":", 1)[-1])
            if want and got and tuple(map(int, got.split("."))) < tuple(map(int, want.split("."))):
                raise SSHError(f"Image {plan.image} is older than Plex {want} on the source; an older Plex cannot "
                               "reliably open a newer database.")
            if not got:
                job.log(f"Image {plan.image} has no version in its tag; make sure it is not older than the "
                        f"source's Plex {src_info.plex_version or '(unknown)'}.", level="warn")
        else:
            full = source_full_version(src_client, src_info, job.source_config.use_sudo)
            plan.image = resolve_image(dst_client, full, src_info.plex_version, sudo,
                                       lambda m, lvl="info": job.log(m, level=lvl))

        # Owner of the data: the source's Plex user, so files on shared storage keep their owner.
        if src_info.plex_uid not in (None, 0) and src_info.plex_gid not in (None, 0):
            plan.uid, plan.gid = int(src_info.plex_uid), int(src_info.plex_gid)
        else:
            job.log("The source's Plex user is unknown (or root); the new container runs Plex as 1000:1000.",
                    level="warn")
        plan.tz = kv.get("tz", "") if re.match(r"^[A-Za-z0-9_+/-]+$", kv.get("tz", "")) else ""
        if kv.get("dri") and source_uses_hw_transcoding(src_client, src_info, job.source_config.use_sudo):
            plan.devices = ["/dev/dri"]
            if kv.get("render_gid", "").isdigit():
                plan.group_add = [kv["render_gid"]]

        # The target now looks like a stopped Docker Plex with an empty data folder.
        dst_info.install_type, dst_info.container_runtime, dst_info.container_name = "docker", "docker", name
        dst_info.service_name = ""
        dst_info.data_dir = plan.data_dir
        dst_info.data_dir_exists = dst_info.has_database = dst_info.has_preferences_xml = False
        dst_info.is_running = False
        dst_info.plex_uid, dst_info.plex_gid = plan.uid, plan.gid
        dst_info.plex_version = parse_version_str(plan.version) or src_info.plex_version
        dst_info.tools["docker"] = True
        dst_info.warnings = [w for w in dst_info.warnings if "No existing Plex" not in w]
        if kv.get("free", "").isdigit():
            dst_info.free_space_bytes = int(kv["free"])

        # Library folders, bound at the same path (a folder on an NFS/SMB mount binds the whole mount).
        all_roots = self._library_roots(src_info)
        roots = [r for r in all_roots if not self._is_deferred(r)]
        self._log_deferred([r for r in all_roots if self._is_deferred(r)], container=True)
        mountpoints: List[str] = []
        try:
            planner = MountPlanner(src_client, src_info, job.source_config.use_sudo, dst_client, dst_info, sudo)
            planner.plan()
            mountpoints = [i.mountpoint for i in planner.items if i.kind in ("nfs", "cifs")]
        except Exception as exc:
            job.log(f"Could not read the source's mounts ({exc}); binding the library folders themselves.", level="warn")
        if not all_roots:
            roots = list(opts.apply_mounts) + [m.target_prefix for m in opts.path_mappings]
            job.log("Could not list the source's library folders (needs python3 on the source); binding "
                    + (", ".join(roots) if roots else "no media folders") + ".", level="warn")
        plan.binds = plan_binds(roots, mountpoints)

        self._new_docker = plan
        self._new_docker_text = text = render_compose(plan)
        code = compose_digest(text)
        job.log(f"New Docker Plex planned on the target: {plan.image} in {base} (container '{name}', Plex runs as "
                f"{plan.uid}:{plan.gid}, {len(plan.binds)} media folder(s) read-only"
                + (", hardware transcoding via /dev/dri" if plan.devices else "") + ").")
        job.log(f"Compose file {plan.compose_file} (confirmation code {code}):\n{text}")
        if plan.install_docker:
            job.log("Docker is not installed on the target; it will be installed from get.docker.com first.", level="warn")
        elif plan.install_compose_plugin:
            job.log("The docker compose plugin will be installed on the target first.", level="warn")
        if not opts.clone_identity:
            job.log("Fresh identity: claim the new server afterwards at http://<target>:32400/web.", level="warn")
        if not opts.dry_run:
            self._confirm_new_docker(text, code)
        return dst_info

    def _confirm_new_docker(self, text: str, code: str) -> None:
        job = self.job
        if job.options.docker_create_confirm:
            if job.options.docker_create_confirm.strip() == code:
                job.log(f"Compose file confirmed (code {code}).")
                return
            raise SSHError(f"The compose file differs from the one you confirmed (code "
                           f"{job.options.docker_create_confirm.strip()}, now {code}). Check it above and confirm again.")
        if job.confirm is not None and job.confirm(text, code):
            job.log(f"Compose file confirmed (code {code}).")
            return
        raise SSHError(f"Confirm the new Docker Plex first: check the compose file above, then confirm it (code {code}). "
                       "A dry run shows it too. Nothing was changed.")

    def _step_new_docker(self, dst_client: SSHClient) -> str:
        """Install Docker if allowed, write and validate the compose file, pull the image. Before any downtime."""
        job = self.job
        plan = self._new_docker
        assert plan is not None
        self._check_cancel()
        sudo = job.target_config.use_sudo
        log = lambda m, lvl="info": job.log(m, level=lvl)  # noqa: E731
        absent = self._absent_bind_sources(dst_client, plan.binds, [])
        if absent:
            return self._problem(self._absent_msg(absent))
        if job.options.dry_run:
            self._compose = plan.compose_target()  # so the dry run shows the real start command
            if plan.install_docker:
                job.log("[DRY RUN] Would install Docker on the target (get.docker.com)")
            elif plan.install_compose_plugin:
                job.log("[DRY RUN] Would install the docker compose plugin on the target")
            job.log(f"[DRY RUN] Would write {plan.compose_file}, validate it and pull {plan.image}")
            return f"Dry run: new Docker Plex {plan.version} planned"
        if plan.install_docker or plan.install_compose_plugin:
            install_docker(dst_client, plan, sudo, log)
            self._new_docker_text = render_compose(plan) if plan.compose_cmd != "docker compose" else self._new_docker_text
        write_compose(dst_client, plan, self._new_docker_text, sudo, log)
        self._compose = plan.compose_target()
        self._save_state()
        return f"New Docker Plex {plan.version} ready (created at the start)"

    def _step_verify_media(self, dst_client: SSHClient, dst_info: PlexInstallation) -> str:
        """Fail before Plex starts if libraries or sampled media files are missing or unreadable."""
        job = self.job
        self._check_cancel()
        if not job.options.verify_media_paths:
            return "Skipped (disabled)"
        if job.options.dry_run:
            job.log("[DRY RUN] Would check library folders and sample media files on the target as the Plex user")
            return "Skipped (dry run)"
        if not dst_info.tools.get("python3"):
            job.log("Warning: target has no python3, so media paths could not be checked. Check your libraries after the start.", level="warn")
            return "Skipped (no python3 on target)"
        db_remote = f"{dst_info.data_dir}/Plug-in Support/Databases/com.plexapp.plugins.library.db"
        if self._new_docker:
            # The container does not exist yet; these are exactly the mounts it gets.
            pairs = self._new_docker.container_pairs()
        else:
            pairs = container_path_map(dst_client, dst_info, sudo=job.target_config.use_sudo)
        if dst_info.install_type in ("docker", "podman") and not pairs:
            job.log("Warning: could not read the container's volume mappings; checking library paths as host paths.", level="warn")
        result = run_media_check(dst_client, db_remote, dst_info.plex_uid, dst_info.plex_gid, pairs,
                                 sudo=job.target_config.use_sudo)
        if result.get("error"):
            job.log(f"Warning: media path check could not run: {result['error']}", level="warn")
            return "Skipped (check failed to run)"
        later = [it for it in (result.get("items") or []) if self._is_deferred(str(it.get("path") or ""))]
        if later:
            result = dict(result, items=[it for it in result["items"] if it not in later])
            bad = sum(1 for it in later if not (it.get("exists") and it.get("readable")))
            job.log(f"Media check: {len(later)} folder(s)/file(s) in folders marked to move later were not counted"
                    + (f" ({bad} not reachable yet, as expected)" if bad else "") + ".", level="warn")
        problems, checked = summarize_media_check(result)
        if problems:
            for p in problems[:15]:
                job.log(f"Media check: {p}", level="error")
            more = f" (+{len(problems) - 15} more)" if len(problems) > 15 else ""
            raise SSHError(
                f"{len(problems)} of {checked} library folders/media files are missing or unreadable on the target{more}. "
                "Mount the media (or fix the path mapping / permissions) and run the migration again, "
                "or turn off 'Verify media paths' if this is expected."
            )
        job.log(f"Media check passed: {checked} library folders and sample files are readable by the Plex user.")
        return f"{checked} folders/files verified"

    def _disable_source_autostart(self, src_client: SSHClient, src_info: PlexInstallation) -> None:
        """A stopped clone can come back after a reboot and fight the target for the same identity."""
        job = self.job
        if not job.options.disable_source_autostart:
            job.log("Warning: source autostart left as is; if the source reboots, Plex there may start again "
                    "with the same identity as the target.", level="warn")
            return
        cmd, undo, note = autostart_disable_cmd(src_info)
        if job.options.dry_run:
            job.log(f"[DRY RUN] Would disable Plex autostart on the source: {cmd or note}")
            return
        if cmd:
            try:
                src_client.run(cmd, sudo=job.source_config.use_sudo, timeout=60, check=True)
                job.log(f"Disabled Plex autostart on the source ({cmd}).")
            except Exception as exc:
                job.log(f"Warning: could not disable Plex autostart on the source ({cmd}): {exc}", level="warn")
        if note:
            job.log(f"Source autostart: {note}", level="warn" if not cmd else "info")
        if undo:
            job.log(f"To switch back to the source later: stop Plex on the target, then run on the source: {undo}")

    def _swap_in_staging(self, dst_client: SSHClient, dst_info: PlexInstallation) -> None:
        """Move the existing target data dir aside and put the staging dir in its place."""
        job = self.job
        if job.options.dry_run or not self._staging_dir:
            return
        self._check_cancel()
        q_data = shlex.quote(dst_info.data_dir.rstrip("/"))
        q_stage, q_bak = shlex.quote(self._staging_dir), shlex.quote(self._backup_dir)
        sudo = job.target_config.use_sudo
        res = dst_client.run(f"if [ -e {q_data} ]; then mv {q_data} {q_bak} && echo MOVED; else echo NONE; fi",
                             sudo=sudo, timeout=60, check=True)
        self._old_target_moved = "MOVED" in res.stdout
        self._save_state()
        dst_client.run(f"mv {q_stage} {q_data}", sudo=sudo, timeout=60, check=True)
        self._swapped = True
        self._save_state()
        if self._old_target_moved:
            job.log(f"Switched to migrated data; previous target data dir kept at {self._backup_dir}")
        else:
            job.log("Moved migrated data into place.")

    def _finish_backup(self, dst_client: SSHClient, healthy: bool) -> None:
        """Honour backup_target=False only once the new server is known to be healthy."""
        job = self.job
        if job.options.dry_run or not self._old_target_moved:
            return
        if job.options.backup_target:
            job.log(f"Previous target data kept at {self._backup_dir}; delete it once you are happy with the migration.")
            return
        if not healthy:
            job.log(f"Target not confirmed healthy, so the previous data at {self._backup_dir} is kept despite backup_target=False.", level="warn")
            return
        try:
            dst_client.run(f"rm -rf {shlex.quote(self._backup_dir)}", sudo=job.target_config.use_sudo, timeout=600, check=True)
            job.log(f"Removed previous target data at {self._backup_dir} (backup_target=False).")
        except Exception as exc:
            job.log(f"Could not remove previous target data at {self._backup_dir}: {exc}", level="warn")

    def _remove_marker(self, dst_client: SSHClient, dst_info: PlexInstallation) -> None:
        """Success: the data dir is no longer "ours to undo", so drop the job marker."""
        if self.job.options.dry_run or not self._swapped:
            return
        marker = f"{dst_info.data_dir.rstrip('/')}/{MARKER_NAME}"
        try:
            dst_client.run(f"rm -f {shlex.quote(marker)}", sudo=self.job.target_config.use_sudo, timeout=20, check=True)
        except Exception as exc:
            self.job.log(f"Warning: could not remove {marker}: {exc}. It is harmless; delete it by hand.", level="warn")

    def _restore_target(self, dst_client: SSHClient, dst_info: PlexInstallation) -> bool:
        """Run the idempotent target restore script. True when the target is back in its old state."""
        job = self.job
        script = target_rollback_script(
            dst_info.data_dir, self._staging_dir, self._backup_dir,
            self._failed_dir or f"{dst_info.data_dir.rstrip('/')}.pm-failed-{job.job_id}", job.job_id,
        )
        for i in range(3):
            if i:
                time.sleep(5 * i)
            try:
                res = dst_client.run(script, sudo=job.target_config.use_sudo, timeout=600)
            except Exception as exc:
                job.log(f"Rollback: restoring the target data failed (try {i + 1}/3): {exc}", level="error")
                continue
            if res.returncode == 0 and "ROLLBACK_OK" in res.stdout:
                for line in res.stdout.splitlines():
                    if line.startswith("MOVED_ASIDE:"):
                        job.log(f"Rollback: moved the migrated data aside to {line.split(':', 1)[1]} (kept, not deleted).", level="warn")
                    elif line == "REMOVED_STAGING":
                        job.log("Rollback: removed the partial transfer.", level="warn")
                    elif line == "RESTORED":
                        job.log(f"Rollback: put the previous target data back from {self._backup_dir}.", level="warn")
                job.log("Rollback: target data is back in its previous state.", level="warn")
                return True
            job.log(
                f"Rollback: restoring the target data failed (try {i + 1}/3, exit {res.returncode}): "
                f"{(res.stderr or res.stdout).strip()[:300]}",
                level="error",
            )
        return False

    def _rollback(
        self,
        src_client: SSHClient,
        src_info: Optional[PlexInstallation],
        dst_client: SSHClient,
        dst_info: Optional[PlexInstallation],
    ) -> bool:
        """Put the target back as it was and restart what we stopped. Never raises; True when complete.

        Termination signals are ignored meanwhile, so a second Ctrl+C cannot leave things half restored.
        """
        with _termination_signals_ignored():
            try:
                complete = self._do_rollback(src_client, src_info, dst_client, dst_info)
            except Exception as exc:  # defensive: a rollback must never raise
                self.job.log(f"Rollback: unexpected error: {exc}", level="error")
                complete = False
            if not complete:
                self.job.log(
                    f"Rollback is NOT complete. When both hosts are reachable, finish it with: plex-migrate rollback {self.job.job_id}",
                    level="error",
                )
            self._save_state("rolled_back" if complete else "rollback_incomplete")
            return complete

    def _do_rollback(
        self,
        src_client: SSHClient,
        src_info: Optional[PlexInstallation],
        dst_client: SSHClient,
        dst_info: Optional[PlexInstallation],
    ) -> bool:
        job = self.job
        sudo_s, sudo_d = job.source_config.use_sudo, job.target_config.use_sudo

        def attempt(desc: str, fn: Callable[[], Any], tries: int = 1) -> bool:
            for i in range(tries):
                if i:
                    time.sleep(5 * i)
                try:
                    fn()
                    job.log(f"Rollback: {desc}.", level="warn")
                    return True
                except Exception as exc:
                    suffix = f" (try {i + 1}/{tries})" if tries > 1 else ""
                    job.log(f"Rollback: could not {desc}{suffix}: {exc}", level="error")
            return False

        # 1. Leftover transfer processes (a relay/rsync/tar whose local side died) must not keep writing.
        if self._transfer_started:
            kill = kill_tagged_script(self._tag)
            attempt("stopped leftover transfer processes on the source",
                    lambda: src_client.run(kill, sudo=sudo_s, timeout=30))
            attempt("stopped leftover transfer processes on the target",
                    lambda: dst_client.run(kill, sudo=sudo_d, timeout=30))

        # 2. Plex was already started on the target: stop it before touching its data.
        if self._target_start_issued and dst_info is not None:
            # A container this job created is removed again (its files stay), so nothing can start it.
            stop = self._new_docker.down_cmd() if self._new_docker else _service_control_cmd(dst_info, "stop")
            what = "stopped and removed the new Plex container" if self._new_docker else "stopped target Plex"
            stopped = bool(stop) and attempt(
                what, lambda: dst_client.run(stop, sudo=sudo_d, timeout=120, check=True), tries=3
            )
            if not (stopped and _wait_until_stopped(dst_client, dst_info, sudo=sudo_d)):
                keep_source_down = job.options.clone_identity and self._stopped_source
                job.log(
                    "Rollback: target Plex is still running (or could not be confirmed stopped), so its data is left as is"
                    + (", and the source is NOT restarted: two servers with the same identity would fight over your "
                       "Plex account" if keep_source_down else "")
                    + ". Stop Plex on the target yourself, then run: plex-migrate rollback " + job.job_id,
                    level="error",
                )
                if not keep_source_down and self._stopped_source and src_info is not None:
                    self._restart_source(src_client, src_info, attempt)
                return False

        # 3. Target data back to its previous state, then restart the target if we stopped it.
        target_ok = True
        compose_ok = True
        if self._compose and self._compose.backup:
            ct = self._compose
            compose_ok = attempt(f"restored the docker compose file {ct.file} from {ct.backup}",
                                 lambda: dst_client.run(ct.restore_cmd(), sudo=sudo_d, timeout=30, check=True), tries=3)
        if dst_info is not None and self._staging_dir:
            restore = True
            if "target" in self._wd_fired:
                verdict = self._await_fired("target", dst_client, sudo_d)
                if verdict == "ok":
                    job.log("Rollback: the failsafe on the target already put it back (and restarted Plex there if it was running).", level="warn")
                    restore = False
                elif verdict == "unknown":
                    job.log(
                        f"Rollback: the failsafe on the target fired but has not reported back; check "
                        f"{watchdog_dir(job.job_id, 'target')}/action.log on the target.",
                        level="error",
                    )
                    target_ok = restore = False
            if restore:
                target_ok = self._restore_target(dst_client, dst_info) and compose_ok
                if target_ok and self._stopped_target:
                    # A container we recreated with new mounts is recreated again from the restored file.
                    start = self._target_start_cmd(dst_info, recreate=self._container_recreated)
                    if start:
                        target_ok = attempt("restarted target Plex",
                                            lambda: dst_client.run(start, sudo=sudo_d, timeout=60, check=True), tries=3)
        elif self._stopped_target and dst_info is not None and compose_ok:
            start = self._target_start_cmd(dst_info, recreate=self._container_recreated)
            if start:
                target_ok = attempt("restarted target Plex",
                                    lambda: dst_client.run(start, sudo=sudo_d, timeout=60, check=True), tries=3)

        target_ok = target_ok and compose_ok

        # 4. Source back up.
        source_ok = True
        if self._stopped_source and src_info is not None:
            if "source" in self._wd_fired:
                verdict = self._await_fired("source", src_client, sudo_s)
                if verdict == "ok":
                    job.log("Rollback: the failsafe on the source already started Plex there again.", level="warn")
                else:
                    source_ok = self._restart_source(src_client, src_info, attempt)
            else:
                source_ok = self._restart_source(src_client, src_info, attempt)

        # 5. Dead man's switches: remove where we restored the host ourselves; leave armed where we could not,
        #    so that host still restores itself once the heartbeats stop.
        self._stop_heartbeats()
        minutes = int(job.options.failsafe_minutes or 0)
        for role, ok, client, sudo in (("target", target_ok, dst_client, sudo_d), ("source", source_ok, src_client, sudo_s)):
            wd = self._watchdogs.get(role)
            if not wd:
                if not ok:
                    job.log(f"Rollback: there is no failsafe armed on the {role} to fall back on.", level="error")
                continue
            if ok:
                try:
                    disarm_watchdog(client, sudo, wd)
                    remove_watchdog(client, sudo, wd)
                    del self._watchdogs[role]
                except Exception as exc:
                    job.log(f"Rollback: could not remove the failsafe in {wd} on the {role}: {exc}", level="warn")
            elif role in self._wd_claimed or role in self._wd_fired:
                job.log(f"Rollback: the failsafe on the {role} is no longer armed; see {wd} on that host.", level="error")
            else:
                job.log(
                    f"Failsafe: the {role} could not be restored from here. Its failsafe stays armed and puts it back by "
                    f"itself about {minutes} minutes after the last contact (also after the network returns, as long as "
                    "the host itself is up).",
                    level="warn",
                )
        return target_ok and source_ok

    def _restart_source(self, src_client: SSHClient, src_info: PlexInstallation, attempt: Callable[..., bool]) -> bool:
        cmd = _service_control_cmd(src_info, "start")
        if not cmd:
            self.job.log("Rollback: no known service manager on the source; start Plex there by hand.", level="error")
            return False
        return attempt("restarted source Plex",
                       lambda: src_client.run(cmd, sudo=self.job.source_config.use_sudo, timeout=60, check=True), tries=4)

    @classmethod
    def rollback_from_state(
        cls,
        state: Dict[str, Any],
        source_config: HostConfig,
        target_config: HostConfig,
        on_log: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> MigrationJob:
        """Finish an interrupted job from its journal (after a crash, a killed process or a lost network)."""
        job = MigrationJob(state["job_id"], source_config, target_config,
                           MigrationOptions.from_dict(state.get("options") or {}))
        job.status = "rolling_back"
        if on_log:
            job.add_listener(on_log)
        if state.get("source_info"):
            job.source_info = PlexInstallation.from_dict(state["source_info"])
        if state.get("target_info"):
            job.target_info = PlexInstallation.from_dict(state["target_info"])
        if state.get("created_at"):
            job.created_at = float(state["created_at"])
        m = cls(job)
        m._stopped_source = bool(state.get("stopped_source"))
        m._stopped_target = bool(state.get("stopped_target"))
        m._transfer_started = bool(state.get("transfer_started"))
        m._staging_dir = str(state.get("staging_dir") or "")
        m._backup_dir = str(state.get("backup_dir") or "")
        m._failed_dir = str(state.get("failed_dir") or "")
        m._old_target_moved = bool(state.get("old_target_moved"))
        m._swapped = bool(state.get("swapped"))
        m._target_start_issued = bool(state.get("target_start_issued"))
        m._watchdogs = {str(k): str(v) for k, v in (state.get("watchdogs") or {}).items()}
        m._compose = ComposeTarget.from_dict(state["compose"]) if state.get("compose") else None
        m._container_recreated = bool(state.get("container_recreated"))
        m._new_docker = NewDockerPlan.from_dict(state["new_docker"]) if state.get("new_docker") else None
        m._current_step = str(state.get("current_step") or "")
        m._state_status = "rolling_back"
        m._journal_active = True

        src_client = SSHClient(source_config)
        dst_client = SSHClient(target_config)
        try:
            with _termination_signals_ignored():
                job.log(f"Rolling back job {job.job_id} ({source_config.host} -> {target_config.host})...")
                # Claim each failsafe first, so it cannot act at the same moment as we do.
                for role, wd in list(m._watchdogs.items()):
                    client, sudo = m._client_for(role, src_client, dst_client)
                    try:
                        if disarm_watchdog(client, sudo, wd):
                            m._wd_claimed.add(role)
                        else:
                            m._wd_fired[role] = "fired"
                            job.log(f"The failsafe on the {role} already fired earlier.", level="warn")
                    except Exception as exc:
                        job.log(f"Could not reach the failsafe on the {role}: {exc}", level="warn")
                # Anything a fired failsafe could not finish is done again: the restore is idempotent.
                for role in list(m._wd_fired):
                    client, sudo = m._client_for(role, src_client, dst_client)
                    if m._await_fired(role, client, sudo) != "ok":
                        del m._wd_fired[role]
                complete = m._rollback(src_client, job.source_info, dst_client, job.target_info)
            job.status = "rolled_back" if complete else "rollback_incomplete"
            job.finished_at = time.time()
        finally:
            src_client.close()
            dst_client.close()
            for cfg in (source_config, target_config):
                cfg.password = ""
                cfg.sudo_password = ""
        return job

    def _step_configure_target(
        self,
        src_client: SSHClient,
        src_info: PlexInstallation,
        dst_client: SSHClient,
        dst_info: PlexInstallation,
    ) -> tuple[Dict[str, int], str]:
        job = self.job
        self._check_cancel()
        remap_counts = {"section_locations": 0, "directories": 0, "media_parts": 0}
        integrity = "skipped"

        if job.options.dry_run:
            job.log(
                f"[DRY RUN] Would update Preferences.xml (clone_identity={job.options.clone_identity}, "
                f"disable_auto_empty_trash={job.options.disable_auto_empty_trash})"
            )
            if job.options.path_mappings:
                job.log(f"[DRY RUN] Would remap {len(job.options.path_mappings)} media path prefix(es) in SQLite DB")
            if job.options.verify_db_integrity:
                job.log("[DRY RUN] Would run PRAGMA integrity_check on target SQLite DB")
            return remap_counts, "dry-run"

        # 1. Transform Preferences.xml
        prefs_remote = f"{dst_info.data_dir}/Preferences.xml"
        prefs_res = dst_client.run(f"cat {shlex.quote(prefs_remote)} 2>/dev/null || true", sudo=job.target_config.use_sudo, timeout=15)
        prefs_xml = prefs_res.stdout

        # If migrating off macOS, merge macOS plist preferences if needed
        if src_info.os_type == "darwin" and src_info.has_macos_plist:
            plist_res = src_client.run(
                "plutil -convert xml1 -o - \"$HOME/Library/Preferences/com.plexapp.plexmediaserver.plist\" 2>/dev/null || true",
                # Not via sudo: under sudo $HOME can point at root, and the plist belongs to the SSH user running Plex.
                sudo=False,
                timeout=15,
            )
            if plist_res.stdout.strip():
                try:
                    prefs_xml = merge_macos_plist_into_preferences(prefs_xml, plist_res.stdout.encode("utf-8"))
                    job.log("Merged macOS plist settings into target Preferences.xml.")
                except Exception as exc:
                    job.log(f"Warning: failed merging macOS plist: {exc}", level="warn")

        if prefs_xml.strip():
            new_xml = transform_preferences_xml(
                prefs_xml,
                clone_identity=job.options.clone_identity,
                disable_auto_empty_trash=job.options.disable_auto_empty_trash,
            )
            # Write to a temp file and rename, so a failure halfway never leaves a truncated Preferences.xml
            # (which Plex would treat as a brand new server identity).
            q_prefs, q_tmp = shlex.quote(prefs_remote), shlex.quote(prefs_remote + ".pm_tmp")
            dst_client.run(
                f"cat > {q_tmp} && mv {q_tmp} {q_prefs}",
                sudo=job.target_config.use_sudo,
                stdin_data=new_xml,
                timeout=15,
                check=True,
            )
            job.log(
                f"Updated Preferences.xml (clone_identity={job.options.clone_identity}, "
                f"autoEmptyTrash={'0' if job.options.disable_auto_empty_trash else 'unchanged'})."
            )

        # 2. Path remapping & DB integrity check
        db_remote = f"{dst_info.data_dir}/Plug-in Support/Databases/com.plexapp.plugins.library.db"
        has_db = dst_client.run(f"[ -f {shlex.quote(db_remote)} ] && echo 1 || echo 0", sudo=job.target_config.use_sudo, timeout=10).stdout.strip() == "1"

        if has_db and (job.options.path_mappings or job.options.verify_db_integrity):
            if dst_info.tools.get("python3"):
                mappings_payload = json.dumps([
                    {"source_prefix": m.source_prefix, "target_prefix": m.target_prefix}
                    for m in job.options.path_mappings
                ])
                res = dst_client.run_python(
                    REMOTE_SQLITE_REMAP_AND_CHECK_SCRIPT,
                    args=[db_remote, mappings_payload, "1" if job.options.verify_db_integrity else "0"],
                    sudo=job.target_config.use_sudo,
                    timeout=180,
                )
                if res.returncode != 0:
                    raise SSHError(f"Remote SQLite operation failed: {res.stderr.strip()}")
                parsed = json.loads(res.stdout.strip())
                remap_counts = parsed.get("counts", remap_counts)
                integrity = parsed.get("integrity", "unknown")
            else:
                # Fallback: download DB locally, remap/check with local Python sqlite3, re-upload
                job.log("Target lacks python3; performing SQLite remap/check locally...")
                with tempfile.TemporaryDirectory(prefix="pm-db-") as tmp:
                    local_db = os.path.join(tmp, "com.plexapp.plugins.library.db")
                    dst_client.copy_to_local(db_remote, local_db, sudo=job.target_config.use_sudo)
                    if job.options.path_mappings:
                        remap_counts = remap_database_paths_local(local_db, job.options.path_mappings)
                        dst_client.copy_from_local(local_db, db_remote, sudo=job.target_config.use_sudo)
                    if job.options.verify_db_integrity:
                        from .plex_config import check_database_integrity_local
                        ok, integrity = check_database_integrity_local(local_db)
                        if not ok:
                            raise SSHError(f"SQLite integrity check failed: {integrity}")

            if job.options.path_mappings:
                job.log(f"Remapped DB paths: {remap_counts}")
            if job.options.verify_db_integrity:
                if integrity.lower() != "ok":
                    raise SSHError(f"Database integrity check returned: {integrity}")
                job.log(f"Verified target Plex database integrity: {integrity}")

        return remap_counts, integrity

    def _step_fix_ownership(self, dst_client: SSHClient, dst_info: PlexInstallation) -> None:
        job = self.job
        self._check_cancel()
        if not job.options.fix_ownership:
            job.log("Ownership fix skipped by user.")
            return
        if dst_info.plex_uid is None or dst_info.plex_gid is None:
            job.log("Target Plex UID/GID unknown; skipping chown.", level="warn")
            return
        if job.options.dry_run:
            job.log(f"[DRY RUN] Would run chown -R {dst_info.plex_uid}:{dst_info.plex_gid} {dst_info.data_dir}")
            return

        dst_client.run(
            f"chown -R {int(dst_info.plex_uid)}:{int(dst_info.plex_gid)} {shlex.quote(dst_info.data_dir)}",
            sudo=job.target_config.use_sudo,
            timeout=180,
            check=True,
        )
        job.log(f"Set ownership of {dst_info.data_dir} to {dst_info.plex_uid}:{dst_info.plex_gid}")

    def _step_start_and_verify(
        self,
        src_client: SSHClient,
        src_info: PlexInstallation,
        dst_client: SSHClient,
        dst_info: PlexInstallation,
    ) -> bool:
        job = self.job
        self._check_cancel()
        if not job.options.dry_run:
            # From here on the hosts must not restore themselves: the target is about to run the migrated data.
            self._disarm_watchdogs(src_client, dst_client)

        if not job.options.start_target:
            job.log("start_target disabled by user; leaving target Plex stopped.")
            return False

        cmd = self._target_start_cmd(dst_info, recreate=True)
        if not cmd:
            job.log("No known service manager for target Plex; start it manually.", level="warn")
            return False

        if job.options.dry_run:
            how = (" by creating its new container" if self._new_docker else
                   " by recreating its container with the media mounts" if self._compose else "")
            job.log(f"[DRY RUN] Would start target Plex ({dst_info.install_type}){how}: {cmd}")
            return True

        how = (" by creating its new container" if self._new_docker else
               " by recreating its container with the media mounts" if self._compose else "")
        job.log(f"Starting target Plex ({dst_info.install_type}){how}...")
        self._target_start_issued = True
        if self._compose:
            self._container_recreated = True
        self._save_state()
        dst_client.run(cmd, sudo=job.target_config.use_sudo, timeout=60, check=True)

        timeout_s = max(2, int(job.options.health_timeout_seconds or 300))
        # With a cloned identity, the answer must come from *this* server (same machineIdentifier), not from
        # some other Plex that happens to listen on that port.
        expected_id = src_info.machine_identifier if job.options.clone_identity else ""
        healthy = wait_until_healthy(dst_client, expected_id, timeout_s, job.log, self._check_cancel, role="target")

        if healthy:
            job.log("Target Plex Media Server is up and responding on :32400/identity!")
        elif job.options.rollback_if_target_unhealthy:
            raise SSHError(
                f"Target Plex did not become healthy within {timeout_s}s; rolling back so your users keep the old server."
            )
        else:
            job.log(f"Target Plex started, though :32400/identity did not respond within {timeout_s}s "
                    "(it may still be initializing).", level="warn")

        if job.options.stop_source and not job.options.keep_source_stopped and not job.options.clone_identity:
            src_start = _service_control_cmd(src_info, "start")
            if src_start:
                src_client.run(src_start, sudo=job.source_config.use_sudo, timeout=60)
                job.log("Restarted source Plex (fresh identity mode).")
        elif job.options.stop_source and job.options.clone_identity:
            job.log("Source Plex kept stopped to prevent MachineIdentifier conflict on your Plex account.")

        return healthy
