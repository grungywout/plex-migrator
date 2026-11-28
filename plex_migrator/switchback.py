"""Switch back to the source after a migration that completed (the "fallback" button).

Order matters, so that two servers with the same identity never run at the same time:

1. Stop Plex on the target and confirm it is down. If it does not stop, nothing on the source is touched.
2. Turn off autostart on the target, so a reboot there cannot bring the clone back.
3. Turn autostart on the source back on and start Plex there.
4. Check that the source answers on :32400 (with its own machineIdentifier).

The target's data dir is left as it is, so you can switch forward again later by running a new migration.
Changes made on the target since the migration (watch state, new items) are not copied back.
"""

from __future__ import annotations

import shlex
import time
from typing import Any, Callable, Dict, Optional

from .checks import autostart_disable_cmd
from .failsafe import JobJournal
from .migrator import (
    MigrationJob,
    _service_control_cmd,
    _termination_signals_ignored,
    _wait_until_stopped,
    wait_until_healthy,
)
from .models import HostConfig, MigrationOptions, PlexInstallation, StepStatus
from .ssh_client import SSHClient, SSHError

SWITCHABLE = ("completed", "switched_back")


def switch_back_steps() -> list:
    return [
        StepStatus("stop_target", "Stop Plex on Target"),
        StepStatus("disable_target_autostart", "Disable Plex Autostart on Target"),
        StepStatus("start_source", "Re-enable Autostart & Start Plex on Source"),
        StepStatus("verify_source", "Verify Source Plex"),
    ]


def check_switchable(state: Dict[str, Any]) -> Optional[str]:
    """None if this journal can be switched back, else the reason why not."""
    status = state.get("status")
    if status not in SWITCHABLE:
        if status in ("running", "rolling_back", "rollback_incomplete"):
            return (f"Job {state.get('job_id')} did not complete (status: {status}). "
                    f"Use 'plex-migrate rollback {state.get('job_id')}' instead.")
        return f"Job {state.get('job_id')} cannot be switched back (status: {status})."
    if not state.get("source_info") or not state.get("target_info"):
        return f"The journal of job {state.get('job_id')} lacks the server details needed to switch back."
    return None


def new_switch_back_job(state: Dict[str, Any], source_config: HostConfig, target_config: HostConfig,
                        job_id: Optional[str] = None) -> MigrationJob:
    opts = MigrationOptions.from_dict(state.get("options") or {})
    return MigrationJob(job_id or f"{state['job_id']}-back", source_config, target_config, opts,
                        steps=switch_back_steps())


def run_switch_back(state: Dict[str, Any], job: MigrationJob, journal: Optional[JobJournal] = None) -> MigrationJob:
    """Execute the switch back for a completed migration journal. Never raises for remote failures."""
    journal = journal or JobJournal()
    src_info = PlexInstallation.from_dict(state.get("source_info") or {})
    dst_info = PlexInstallation.from_dict(state.get("target_info") or {})
    src_cfg, dst_cfg = job.source_config, job.target_config
    job.status = "running"
    job.log(f"Switching back to the source: {dst_cfg.host} (target) -> {src_cfg.host} (source).")
    reason = check_switchable(state)
    current = "stop_target"
    final = "failed"
    src_client: Optional[SSHClient] = None
    dst_client: Optional[SSHClient] = None
    try:
        if reason:
            raise SSHError(reason)
        src_client = SSHClient(src_cfg)
        dst_client = SSHClient(dst_cfg)
        # Signals are ignored meanwhile: stopping halfway could leave both servers down.
        with _termination_signals_ignored():
            # 1. Target down, confirmed.
            job.set_step(current, "running")
            stop = _service_control_cmd(dst_info, "stop")
            if not stop:
                raise SSHError("No known way to stop Plex on the target; stop it by hand first.")
            dst_client.run(stop, sudo=dst_cfg.use_sudo, timeout=90, check=True)
            if not _wait_until_stopped(dst_client, dst_info, sudo=dst_cfg.use_sudo):
                raise SSHError("Plex on the target is still running, so the source is NOT started (two servers with "
                               "the same identity would fight over your Plex account). Stop it by hand and try again.")
            job.set_step(current, "completed", "Target Plex stopped")
            job.log("Plex on the target is stopped.")

            # 2. Target must not come back after a reboot.
            current = "disable_target_autostart"
            job.set_step(current, "running")
            t_cmd, _t_undo, t_note = autostart_disable_cmd(dst_info)
            detail = "Disabled"
            if t_cmd:
                try:
                    dst_client.run(t_cmd, sudo=dst_cfg.use_sudo, timeout=60, check=True)
                    job.log(f"Disabled Plex autostart on the target ({t_cmd}).")
                except Exception as exc:
                    detail = "Could not disable (see log)"
                    job.log(f"Could not disable Plex autostart on the target ({t_cmd}): {exc}. If the target reboots, "
                            "Plex there may start again next to the source: disable it by hand.", level="error")
            else:
                detail = "Manual step needed"
            if t_note:
                job.log(f"Target autostart: {t_note}", level="warn" if not t_cmd else "info")
            compose = state.get("compose") or {}
            if compose.get("backup") and compose.get("file"):
                # Put the docker compose file back as it was before the migration (the container stays stopped).
                q_file, q_bak = shlex.quote(compose["file"]), shlex.quote(compose["backup"])
                try:
                    dst_client.run(f"[ -f {q_bak} ] && cp -p {q_bak} {q_file}", sudo=dst_cfg.use_sudo, timeout=30, check=True)
                    job.log(f"Restored the docker compose file {compose['file']} from {compose['backup']}.")
                except Exception as exc:
                    job.log(f"Could not restore the docker compose file {compose['file']}: {exc}", level="warn")
            job.set_step(current, "completed", detail)

            # 3. Source autostart back on, and started.
            current = "start_source"
            job.set_step(current, "running")
            _s_cmd, s_undo, s_note = autostart_disable_cmd(src_info)
            start = s_undo or _service_control_cmd(src_info, "start")
            if not start:
                raise SSHError("No known way to start Plex on the source; start it (and its autostart) by hand.")
            last: Optional[Exception] = None
            for i in range(4):
                if i:
                    time.sleep(5 * i)
                try:
                    src_client.run(start, sudo=src_cfg.use_sudo, timeout=90, check=True)
                    last = None
                    break
                except Exception as exc:
                    last = exc
                    job.log(f"Starting Plex on the source failed (try {i + 1}/4): {exc}", level="error")
            if last is not None:
                raise SSHError(f"Could not start Plex on the source: {last}. The target is stopped; start Plex on the "
                               "source by hand, or start the target again.")
            job.log(f"Plex autostart re-enabled and Plex started on the source ({start}).")
            if s_note and not s_undo:
                job.log(f"Source autostart: {s_note}", level="warn")
            job.set_step(current, "completed", "Source Plex started")

            # 4. Source answering, as itself.
            current = "verify_source"
            job.set_step(current, "running")
            timeout_s = max(10, int(job.options.health_timeout_seconds or 300))
            if not wait_until_healthy(src_client, src_info.machine_identifier, timeout_s, job.log, role="source"):
                raise SSHError(f"Plex on the source did not answer on :32400 within {timeout_s}s. It was started; "
                               "check it on the source. The target stays stopped.")
            job.set_step(current, "completed", "Source Plex healthy on :32400")

        final = "completed"
        job.summary = {"switched_back": True, "source_host": src_cfg.host, "target_host": dst_cfg.host}
        job.log("Switched back: your users are on the source server again. The target's data is left in place; "
                "changes made there since the migration were not copied back.", level="success")
        try:
            journal.save(state["job_id"], dict(state, status="switched_back", switched_back_at=time.time()))
        except Exception as exc:
            job.log(f"Warning: could not update the journal: {exc}", level="warn")
    except Exception as exc:
        final = "failed"
        job.error = str(exc)
        job.set_step(current, "failed", str(exc))
        job.log(f"Switch back failed during {current}: {exc}", level="error")
    finally:
        job.finished_at = time.time()
        for c in (src_client, dst_client):
            if c is not None:
                c.close()
        for cfg in (src_cfg, dst_cfg):
            cfg.password = ""
            cfg.sudo_password = ""
        # Set last, so anyone waiting on the status sees a job that holds no secrets any more.
        job.status = final
        job._emit("done", {"status": job.status, "error": job.error, "summary": dict(job.summary)})
    return job
