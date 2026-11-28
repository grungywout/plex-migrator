"""Fail-safes that keep the source (and the target's old state) recoverable whatever happens to the tool.

Three layers:

1. In-process rollback (migrator._rollback) for errors, Ctrl+C, SIGTERM and SIGHUP.
2. A state journal on the local disk, written at every state change, so `plex-migrate rollback <job>`
   can finish the job after a crash, a closed laptop or a killed process.
3. A dead man's switch on each host: a small detached shell loop that expects a heartbeat from the
   tool. If heartbeats stop for longer than the grace period (tool crashed, laptop asleep, network
   gone), the host restores itself: the source starts Plex again, the target puts its old data back.
   It is disarmed right before Plex is started on the target, so it can never bring the source back
   next to a running clone.

All target-side restore logic is one idempotent script (target_rollback_script) that decides from the
filesystem itself, using a marker file with the job id, so it is safe to run in any intermediate state
and to run more than once.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .ssh_client import SSHClient, SSHError

MARKER_NAME = ".plex-migrator-job"


# ------------------------------------------------------------------ target restore ----

def target_rollback_script(data_dir: str, staging_dir: str, backup_dir: str, failed_dir: str, job_id: str) -> str:
    """POSIX sh script that puts the target back the way it was. Idempotent.

    - DATA carries our marker  -> it is the migrated copy: move it aside to FAILED (never deleted).
    - STAGING carries our marker -> partial transfer: remove it.
    - DATA missing and BACKUP present -> move the original data back.
    Directories without our marker are never moved or removed.
    """
    q = shlex.quote
    d, s, b, f, j = q(data_dir.rstrip("/")), q(staging_dir), q(backup_dir), q(failed_dir), q(job_id)
    m = q(MARKER_NAME)
    return (
        "set -u\n"
        f"D={d}; S={s}; B={b}; F={f}; J={j}; M={m}\n"
        'ours() { [ -f "$1/$M" ] && [ "$(cat "$1/$M" 2>/dev/null)" = "$J" ]; }\n'
        'if ours "$D"; then\n'
        '  if [ -e "$F" ]; then F="$F.$(date +%s)"; fi\n'
        '  mv "$D" "$F" || exit 1\n'
        '  echo "MOVED_ASIDE:$F"\n'
        "fi\n"
        'if [ -d "$S" ] && ours "$S"; then rm -rf "$S" || exit 1; echo "REMOVED_STAGING"; fi\n'
        'if [ ! -e "$D" ] && [ -d "$B" ]; then mv "$B" "$D" || exit 1; echo "RESTORED"; fi\n'
        "echo ROLLBACK_OK\n"
    )


# ------------------------------------------------------------------ dead man's switch -

def watchdog_dir(job_id: str, role: str) -> str:
    return f"/tmp/pm-wd-{job_id}-{role}"


def watchdog_script(wd_dir: str, grace_s: int, action: str, interval_s: float = 20) -> str:
    """Detached loop: if $WD/hb (epoch seconds written by the tool) is older than grace, run action once.

    Firing and disarming race on `mkdir $WD/claimed`, which is atomic: whoever creates it wins, so the
    tool can tell for certain whether the host already restored itself.

    The tool writes hb atomically (temp file + mv). A heartbeat that cannot be read anyway (vanished,
    garbled) is not taken as "silent" right away: only after several such rounds in a row.
    """
    q = shlex.quote
    return (
        f"WD={q(wd_dir)}; GRACE={int(grace_s)}; INTERVAL={interval_s}; BAD=0\n"
        "while :; do\n"
        '  sleep "$INTERVAL"\n'
        '  [ -d "$WD" ] || exit 0\n'
        '  [ -d "$WD/claimed" ] && exit 0\n'
        '  now=$(date +%s); hb=$(cat "$WD/hb" 2>/dev/null)\n'
        '  case "$hb" in\n'
        '    ""|*[!0-9]*) BAD=$((BAD + 1)); [ "$BAD" -lt 3 ] && continue; hb=0 ;;\n'
        "    *) BAD=0 ;;\n"
        "  esac\n"
        '  if [ $((now - hb)) -gt "$GRACE" ]; then\n'
        '    if mkdir "$WD/claimed" 2>/dev/null; then\n'
        '      echo "fired $(date)" > "$WD/state"\n'
        f"      ( {action}\n"
        '      ) > "$WD/action.log" 2>&1\n'
        '      echo "action exit $?" >> "$WD/state"\n'
        "    fi\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
    )


def _write_hb(q_wd: str) -> str:
    """Shell snippet that refreshes the heartbeat atomically, so the loop never reads a half-written file."""
    return f"date +%s > {q_wd}/hb.tmp && mv -f {q_wd}/hb.tmp {q_wd}/hb"


def arm_watchdog(client: SSHClient, sudo: bool, wd_dir: str, grace_s: int, action: str, interval_s: float = 20) -> None:
    """Install and start the watchdog on a host. Raises if it cannot be started."""
    q = shlex.quote(wd_dir)
    script = watchdog_script(wd_dir, grace_s, action, interval_s)
    # mkdir without -p: refuse a pre-existing (possibly planted) dir. Every step must succeed before the
    # loop is started and ARMED is printed. Detach fully so the loop survives the SSH session.
    # As root on a systemd host the loop runs as its own transient unit, outside the SSH login session, so
    # logind (KillUserProcesses=yes) cannot kill it when the session ends. Otherwise setsid/nohup.
    unit = re.sub(r"[^A-Za-z0-9_-]", "-", os.path.basename(wd_dir.rstrip("/")))
    cmd = (
        f"umask 077 && mkdir {q} && {_write_hb(q)} && cat > {q}/wd.sh && {{ "
        f"if [ \"$(id -u)\" = 0 ] && [ -d /run/systemd/system ] && command -v systemd-run >/dev/null 2>&1 && "
        f"systemd-run --quiet --collect --unit={shlex.quote(unit)} sh {q}/wd.sh </dev/null >/dev/null 2>&1; then :; "
        f"elif command -v setsid >/dev/null 2>&1; then setsid nohup sh {q}/wd.sh </dev/null >/dev/null 2>&1 & "
        f"else nohup sh {q}/wd.sh </dev/null >/dev/null 2>&1 & fi; echo ARMED; }}"
    )
    res = client.run(cmd, sudo=sudo, timeout=30, stdin_data=script)
    if res.returncode != 0 or "ARMED" not in res.stdout:
        raise SSHError(
            f"Could not arm the failsafe in {wd_dir} (exit {res.returncode}): {(res.stderr or res.stdout).strip()[:300]}"
        )


def heartbeat(client: SSHClient, sudo: bool, wd_dir: str) -> str:
    """Refresh the heartbeat; returns the watchdog state text ('' while armed and quiet)."""
    q = shlex.quote(wd_dir)
    res = client.run(f"[ -d {q}/claimed ] || {{ {_write_hb(q)}; }}; cat {q}/state 2>/dev/null; true", sudo=sudo, timeout=20)
    return res.stdout.strip()


def disarm_watchdog(client: SSHClient, sudo: bool, wd_dir: str) -> bool:
    """True if we disarmed it in time; False if it had already fired (the host restored itself)."""
    q = shlex.quote(wd_dir)
    res = client.run(
        f"if mkdir {q}/claimed 2>/dev/null; then echo disarmed > {q}/state; echo DISARMED; "
        f"elif [ -d {q} ]; then cat {q}/state 2>/dev/null; exit 1; else echo GONE; fi",
        sudo=sudo, timeout=20,
    )
    return res.returncode == 0


def remove_watchdog(client: SSHClient, sudo: bool, wd_dir: str) -> None:
    # Safe even if the loop is still sleeping: it exits when the dir is gone, and mkdir under it fails.
    client.run(f"rm -rf {shlex.quote(wd_dir)}", sudo=sudo, timeout=20)


# ------------------------------------------------------------------ state journal -----

def default_state_dir() -> str:
    env = os.environ.get("PLEX_MIGRATOR_STATE_DIR")
    if env:
        return env
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "plex-migrator")


class JobJournal:
    """One JSON file per job, rewritten atomically (temp + rename), mode 600, never containing secrets."""

    FINAL = ("completed", "rolled_back", "dry_run", "switched_back")

    def __init__(self, state_dir: Optional[str] = None) -> None:
        self.dir = state_dir or default_state_dir()

    def path(self, job_id: str) -> str:
        return os.path.join(self.dir, f"{job_id}.json")

    def save(self, job_id: str, data: Dict[str, Any]) -> None:
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        data = dict(data, job_id=job_id, updated_at=time.time())
        fd, tmp = tempfile.mkstemp(prefix=f".{job_id}.", dir=self.dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path(job_id))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def load(self, job_id: str) -> Dict[str, Any]:
        return json.loads(Path(self.path(job_id)).read_text(encoding="utf-8"))

    def list_all(self) -> List[Dict[str, Any]]:
        out = []
        if not os.path.isdir(self.dir):
            return out
        for name in sorted(os.listdir(self.dir)):
            if name.endswith(".json"):
                try:
                    out.append(json.loads(Path(self.dir, name).read_text(encoding="utf-8")))
                except (OSError, ValueError):
                    continue
        return sorted(out, key=lambda d: d.get("updated_at") or 0)

    def list_unfinished(self) -> List[Dict[str, Any]]:
        out = []
        if not os.path.isdir(self.dir):
            return out
        for name in sorted(os.listdir(self.dir)):
            if not name.endswith(".json"):
                continue
            try:
                data = json.loads(Path(self.dir, name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if data.get("status") not in self.FINAL:
                out.append(data)
        return out
