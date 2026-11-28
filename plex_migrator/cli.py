"""CLI and Web UI launcher for Plex Migrator."""

from __future__ import annotations

import argparse
import getpass
import json
import shlex
import signal
import sys
import threading
import time
import uuid
import webbrowser
from typing import List, Optional

from .discovery import discover_plex
from .failsafe import JobJournal
from .migrator import MigrationJob, PlexMigrator
from .models import HostConfig, MigrationOptions, PathMapping
from .ssh_client import SSHClient
from .web import create_server


def _parse_host_spec(spec: str, port: int = 22, key: str = "", use_sudo: bool = False, ask_pw: bool = False) -> HostConfig:
    user = ""
    host = spec.strip()
    if "@" in host:
        user, host = host.split("@", 1)
    password = getpass.getpass(f"SSH password for {spec}: ") if ask_pw else ""
    return HostConfig(
        host=host,
        port=port,
        user=user,
        key_path=key,
        password=password,
        use_sudo=use_sudo,
    )


def install_signal_handlers() -> None:
    """SIGTERM and SIGHUP (closed terminal, `kill`, system shutdown) roll back exactly like Ctrl+C does."""

    def _raise(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt(f"signal {signum}")

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _raise)
            except (ValueError, OSError):  # not the main thread, or not supported here
                pass


def _warn_unfinished() -> None:
    try:
        jobs = JobJournal().list_unfinished()
    except Exception:
        return
    for j in jobs:
        print(
            f"WARNING: job {j.get('job_id')} ({(j.get('source_config') or {}).get('host')} -> "
            f"{(j.get('target_config') or {}).get('host')}) did not finish (status: {j.get('status')}). "
            f"Run 'plex-migrate rollback {j.get('job_id')}' to restore both hosts.",
            file=sys.stderr,
        )


def _print_event(ev: dict) -> None:
    if ev["type"] == "log":
        lvl = ev.get("level", "info").upper()
        print(f"[{lvl}] {ev['message']}", flush=True)


def cmd_ui(args: argparse.Namespace) -> int:
    server = create_server(host=args.bind, port=args.port)
    url = f"http://{args.bind}:{server.server_address[1]}"
    print(f"Plex Migrator Web UI running at {url}")
    if args.bind not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"WARNING: bound to {args.bind}, so other machines can reach this UI. API calls still need the token "
            "embedded in the page, but anyone who can load the page gets it. Prefer the default 127.0.0.1.",
            file=sys.stderr,
        )
    print("Press Ctrl+C to stop.")
    install_signal_handlers()
    _warn_unfinished()
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    left: List[str] = []
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()
        registry = getattr(server, "registry", None)
        if registry is not None and registry.running_count():
            print("A migration is still running: cancelling it and waiting for its rollback to finish...", flush=True)
            # Ignore further Ctrl+C / SIGTERM while the rollback runs in its thread.
            old = {}
            for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", None)):
                if sig is not None:
                    try:
                        old[sig] = signal.signal(sig, signal.SIG_IGN)
                    except (ValueError, OSError):
                        pass
            try:
                left = registry.cancel_all_and_wait(timeout=1800)
            finally:
                for sig, h in old.items():
                    signal.signal(sig, h)
            for jid in left:
                print(f"Job {jid} did not finish its rollback in time. Run 'plex-migrate rollback {jid}'.", file=sys.stderr)
    return 1 if left else 0


def cmd_discover(args: argparse.Namespace) -> int:
    cfg = _parse_host_spec(args.target, port=args.port, key=args.key, use_sudo=args.sudo, ask_pw=args.password_prompt)
    if args.data_dir:
        cfg.plex_data_dir_override = args.data_dir
    with SSHClient(cfg) as client:
        client.test_connection()
        inst = discover_plex(client, cfg, role="source")
    print(json.dumps(inst.to_dict(), indent=2))
    return 0


def cmd_mounts(args: argparse.Namespace) -> int:
    """Show which source mounts hold Plex libraries and whether they can be recreated on the target."""
    from .checks import compare_versions
    from .mounts import MountPlanner, plan_to_dict

    src_cfg = _parse_host_spec(args.source, port=args.source_port, key=args.source_key, use_sudo=args.sudo, ask_pw=args.password_prompt)
    dst_cfg = _parse_host_spec(args.target, port=args.target_port, key=args.target_key, use_sudo=args.sudo, ask_pw=args.password_prompt)
    with SSHClient(src_cfg) as sc, SSHClient(dst_cfg) as dc:
        sc.test_connection()
        dc.test_connection()
        src_inst = discover_plex(sc, src_cfg, role="source")
        dst_inst = discover_plex(dc, dst_cfg, role="target")
        planner = MountPlanner(sc, src_inst, src_cfg.use_sudo, dc, dst_inst, dst_cfg.use_sudo)
        planner.plan()
    _, version_msg = compare_versions(src_inst.plex_version, dst_inst.plex_version)
    if args.json:
        out = plan_to_dict(planner)
        out["version_message"] = version_msg
        print(json.dumps(out, indent=2))
        return 0
    print(version_msg)
    for w in planner.warnings:
        print(f"! {w}")
    if not planner.items:
        print("No mounts found under the Plex library folders.")
    for it in planner.items:
        flag = "can be recreated" if it.portable else "manual"
        print(f"\n{it.mountpoint}  [{it.kind}, {flag}, target: {it.target_status}]")
        print(f"  source: {it.spec}  ({it.fstype}, {it.options_display})")
        print(f"  libraries: {', '.join(it.libraries)}")
        if it.proposed_line:
            print(f"  target fstab: {it.proposed_line}")
        for n in it.notes:
            print(f"  note: {n}")
    portable = [it.mountpoint for it in planner.items if it.portable and it.target_status != "already_mounted"]
    if portable:
        print("\nTo recreate these during migration, add: " + " ".join(f"--apply-mount {shlex.quote(m)}" for m in portable))
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    src_cfg = _parse_host_spec(args.source, port=args.source_port, key=args.source_key, use_sudo=args.sudo, ask_pw=args.password_prompt)
    dst_cfg = _parse_host_spec(args.target, port=args.target_port, key=args.target_key, use_sudo=args.sudo, ask_pw=args.password_prompt)
    if args.source_data_dir:
        src_cfg.plex_data_dir_override = args.source_data_dir
    if args.target_data_dir:
        dst_cfg.plex_data_dir_override = args.target_data_dir

    mappings: List[PathMapping] = []
    for item in args.remap or []:
        if "=" not in item:
            print(f"Invalid --remap format (expected SRC=DST): {item}", file=sys.stderr)
            return 2
        src_p, dst_p = item.split("=", 1)
        mappings.append(PathMapping(source_prefix=src_p, target_prefix=dst_p, migrate_media_files=args.migrate_media))

    opts = MigrationOptions(
        transfer_mode=args.mode,
        compression=args.compression,
        exclude_cache=not args.include_cache,
        exclude_logs=not args.include_logs,
        backup_target=not args.no_backup,
        clone_identity=not args.fresh_identity,
        disable_auto_empty_trash=not args.keep_auto_empty_trash,
        stop_source=not args.no_stop_source,
        keep_source_stopped=not args.restart_source,
        start_target=not args.no_start_target,
        fix_ownership=not args.no_chown,
        verify_db_integrity=not args.skip_db_check,
        dry_run=args.dry_run,
        disable_source_autostart=not args.keep_source_autostart,
        verify_media_paths=not args.skip_media_check,
        allow_older_target_version=args.allow_older_target,
        apply_mounts=list(args.apply_mount or []),
        failsafe_minutes=max(0, args.failsafe_minutes),
        health_timeout_seconds=max(10, args.health_timeout),
        rollback_if_target_unhealthy=not args.keep_unhealthy_target,
        docker_add_mounts=args.docker_add_mounts,
        docker_create=args.docker_create,
        deferred_paths=[p.rstrip("/") or p for p in (args.later or [])],
        docker_create_dir=args.docker_dir,
        docker_create_name=args.docker_name,
        docker_create_image=args.docker_image,
        docker_create_confirm=args.docker_confirm,
        docker_install=args.docker_install,
        path_mappings=mappings,
    )

    job = MigrationJob(
        job_id=uuid.uuid4().hex[:10],
        source_config=src_cfg,
        target_config=dst_cfg,
        options=opts,
    )

    job.add_listener(_print_event)
    if args.docker_create and not args.dry_run and not args.docker_confirm:
        job.confirm = _confirm_compose
    install_signal_handlers()
    _warn_unfinished()
    try:
        PlexMigrator(job).run()
    except KeyboardInterrupt:
        # The migrator already rolled back before re-raising.
        print("Migration interrupted; see the rollback messages above.", file=sys.stderr)
        return 130
    return 0 if job.status == "completed" else 1


def _confirm_compose(text: str, code: str) -> bool:
    """Show the generated compose file and ask before anything is created on the target."""
    print("\nThe new Docker Plex on the target gets this docker-compose.yml:\n")
    print(text)
    try:
        answer = input(f"Create this Plex container (code {code}) and migrate into it? [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes", "j", "ja")


def cmd_jobs(args: argparse.Namespace) -> int:
    jobs = JobJournal().list_all() if getattr(args, "all", False) else JobJournal().list_unfinished()
    if not jobs:
        print("No migrations found." if getattr(args, "all", False) else "No unfinished migrations.")
        return 0
    for j in jobs:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(j.get("updated_at") or 0))
        print(
            f"{j.get('job_id')}  {j.get('status')}  {(j.get('source_config') or {}).get('host')} -> "
            f"{(j.get('target_config') or {}).get('host')}  (step: {j.get('current_step') or '-'}, last update {when})"
        )
    print("Unfinished: plex-migrate rollback <job id>.  Completed, back to the source: plex-migrate switch-back <job id>")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    journal = JobJournal()
    try:
        state = journal.load(args.job_id)
    except FileNotFoundError:
        print(f"No journal for job {args.job_id} in {journal.dir}. See 'plex-migrate jobs'.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Journal for job {args.job_id} is unreadable: {exc}", file=sys.stderr)
        return 2
    if state.get("status") in ("completed", "switched_back"):
        print(
            f"Job {args.job_id} completed, so there is nothing to roll back. To go back to the source server, use: "
            f"plex-migrate switch-back {args.job_id}",
            file=sys.stderr,
        )
        return 2

    src_cfg, dst_cfg = _configs_from_state(state, args)
    install_signal_handlers()
    job = PlexMigrator.rollback_from_state(state, src_cfg, dst_cfg, on_log=_print_event)
    if job.status == "rolled_back":
        print(f"Job {args.job_id} rolled back: both hosts are back in their previous state.")
        return 0
    print(f"Job {args.job_id}: rollback still incomplete; fix what is reported above and run this again.", file=sys.stderr)
    return 1


def _configs_from_state(state: dict, args: argparse.Namespace) -> tuple:
    def cfg_for(role: str, key: str, port: int) -> HostConfig:
        cfg = HostConfig.from_dict(state.get(f"{role}_config") or {})
        if key:
            cfg.key_path = key
        if port:
            cfg.port = port
        saved = state.get(f"{role}_config") or {}
        if args.password_prompt or saved.get("has_password"):
            cfg.password = getpass.getpass(f"SSH password for {role} {cfg.host}: ")
        if cfg.use_sudo and (args.password_prompt or saved.get("has_sudo_password")):
            cfg.sudo_password = getpass.getpass(f"sudo password for {role} {cfg.host} (empty = same as SSH): ")
        return cfg

    return cfg_for("source", args.source_key, args.source_port), cfg_for("target", args.target_key, args.target_port)


def cmd_switch_back(args: argparse.Namespace) -> int:
    from .switchback import check_switchable, new_switch_back_job, run_switch_back

    journal = JobJournal()
    try:
        state = journal.load(args.job_id)
    except FileNotFoundError:
        print(f"No journal for job {args.job_id} in {journal.dir}. See 'plex-migrate jobs --all'.", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Journal for job {args.job_id} is unreadable: {exc}", file=sys.stderr)
        return 2
    reason = check_switchable(state)
    if reason:
        print(reason, file=sys.stderr)
        return 2
    src_host = (state.get("source_config") or {}).get("host")
    dst_host = (state.get("target_config") or {}).get("host")
    if not args.yes:
        print(f"This stops Plex on the target ({dst_host}) and disables its autostart, then re-enables autostart and "
              f"starts Plex on the source ({src_host}). Changes made on the target since the migration are not copied back.")
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes", "j", "ja"):
            print("Nothing changed.")
            return 1
    src_cfg, dst_cfg = _configs_from_state(state, args)
    job = new_switch_back_job(state, src_cfg, dst_cfg)
    job.add_listener(_print_event)
    run_switch_back(state, job, journal)
    return 0 if job.status == "completed" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="plex-migrate", description="Automatic Plex Media Server migration over SSH")
    sub = parser.add_subparsers(dest="command")

    p_ui = sub.add_parser("ui", help="Launch the interactive Web UI (default)")
    p_ui.add_argument("--bind", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not automatically open browser")

    p_disc = sub.add_parser("discover", help="Inspect a remote Plex installation over SSH")
    p_disc.add_argument("target", help="[user@]host or SSH config alias")
    p_disc.add_argument("--port", type=int, default=22)
    p_disc.add_argument("--key", default="")
    p_disc.add_argument("--sudo", action="store_true")
    p_disc.add_argument("--password-prompt", action="store_true")
    p_disc.add_argument("--data-dir", default="")

    p_mig = sub.add_parser("migrate", help="Migrate Plex Media Server from source to target over SSH")
    p_mig.add_argument("--source", required=True, help="Source [user@]host or SSH alias")
    p_mig.add_argument("--target", required=True, help="Target [user@]host or SSH alias")
    p_mig.add_argument("--source-port", type=int, default=22)
    p_mig.add_argument("--target-port", type=int, default=22)
    p_mig.add_argument("--source-key", default="")
    p_mig.add_argument("--target-key", default="")
    p_mig.add_argument("--source-data-dir", default="")
    p_mig.add_argument("--target-data-dir", default="")
    p_mig.add_argument("--sudo", action="store_true", help="Use sudo on both hosts")
    p_mig.add_argument("--password-prompt", action="store_true", help="Prompt for SSH passwords")
    p_mig.add_argument("--mode", choices=["relay", "direct_rsync", "direct_tar"], default="relay")
    p_mig.add_argument("--compression", choices=["auto", "zstd", "gzip", "none"], default="auto")
    p_mig.add_argument("--include-cache", action="store_true")
    p_mig.add_argument("--include-logs", action="store_true")
    p_mig.add_argument("--no-backup", action="store_true")
    p_mig.add_argument("--fresh-identity", action="store_true")
    p_mig.add_argument("--keep-auto-empty-trash", action="store_true")
    p_mig.add_argument("--no-stop-source", action="store_true")
    p_mig.add_argument("--restart-source", action="store_true")
    p_mig.add_argument("--no-start-target", action="store_true")
    p_mig.add_argument("--no-chown", action="store_true")
    p_mig.add_argument("--skip-db-check", action="store_true")
    p_mig.add_argument("--remap", action="append", help="Remap media path SRC=DST (repeatable)")
    p_mig.add_argument("--migrate-media", action="store_true", help="Also copy media files for --remap paths")
    p_mig.add_argument("--dry-run", action="store_true", help="Simulate without modifying either host")
    p_mig.add_argument("--apply-mount", action="append", metavar="MOUNTPOINT",
                       help="Recreate this source mount (NFS/SMB from /etc/fstab) on the target; see the 'mounts' command (repeatable)")
    p_mig.add_argument("--skip-media-check", action="store_true", help="Do not check library folders/media files on the target before starting Plex")
    p_mig.add_argument("--keep-source-autostart", action="store_true", help="Do not disable Plex autostart on the source")
    p_mig.add_argument("--allow-older-target", action="store_true", help="Continue even if the target runs an older Plex version")
    p_mig.add_argument("--failsafe-minutes", type=int, default=15,
                       help="Each host restores itself if this tool is silent this long (0 = off, default 15)")
    p_mig.add_argument("--health-timeout", type=int, default=300,
                       help="Seconds the target Plex may take to answer after its start (default 300)")
    p_mig.add_argument("--docker-add-mounts", action="store_true",
                       help="Docker target: add the library folders to the container's docker compose file "
                            "(same path, read-only) and recreate the container at the start")
    p_mig.add_argument("--later", action="append", metavar="PATH",
                       help="Library folder (as on the target) that moves later: not checked, its items stay in Plex "
                            "as unavailable, and automatic trash emptying stays off (repeatable)")
    p_mig.add_argument("--docker-create", action="store_true",
                       help="Target without Plex: create a new Docker Plex (plexinc/pms-docker, pinned to the source's "
                            "version, with the media folders mapped) and migrate into it")
    p_mig.add_argument("--docker-dir", default="/opt/plex",
                       help="Folder on the target for the new Docker Plex (compose file + config; default /opt/plex)")
    p_mig.add_argument("--docker-name", default="plex", help="Container name for the new Docker Plex (default plex)")
    p_mig.add_argument("--docker-image", default="",
                       help="Use this image instead of the source's version (never an older Plex)")
    p_mig.add_argument("--docker-install", action="store_true",
                       help="Install Docker (get.docker.com) or its compose plugin on the target if missing")
    p_mig.add_argument("--docker-confirm", default="", metavar="CODE",
                       help="Confirmation code of the compose file (shown by the dry run); without it you are asked")
    p_mig.add_argument("--keep-unhealthy-target", action="store_true",
                       help="Do not roll back when the target Plex does not become healthy in time")

    p_rb = sub.add_parser("rollback", help="Finish the rollback of an interrupted migration (see 'jobs')")
    p_rb.add_argument("job_id")
    p_rb.add_argument("--source-key", default="")
    p_rb.add_argument("--target-key", default="")
    p_rb.add_argument("--source-port", type=int, default=0)
    p_rb.add_argument("--target-port", type=int, default=0)
    p_rb.add_argument("--password-prompt", action="store_true", help="Prompt for SSH (and sudo) passwords")

    p_sb = sub.add_parser("switch-back", help="After a completed migration: stop the target, go back to the source")
    p_sb.add_argument("job_id")
    p_sb.add_argument("--source-key", default="")
    p_sb.add_argument("--target-key", default="")
    p_sb.add_argument("--source-port", type=int, default=0)
    p_sb.add_argument("--target-port", type=int, default=0)
    p_sb.add_argument("--password-prompt", action="store_true", help="Prompt for SSH (and sudo) passwords")
    p_sb.add_argument("--yes", "-y", action="store_true", help="Do not ask for confirmation")

    p_jobs = sub.add_parser("jobs", help="List migrations that did not finish (and can be rolled back)")
    p_jobs.add_argument("--all", action="store_true", help="Also list completed migrations (for switch-back)")

    p_mnt = sub.add_parser("mounts", help="Show source media mounts and whether they can be recreated on the target")
    p_mnt.add_argument("--source", required=True)
    p_mnt.add_argument("--target", required=True)
    p_mnt.add_argument("--source-port", type=int, default=22)
    p_mnt.add_argument("--target-port", type=int, default=22)
    p_mnt.add_argument("--source-key", default="")
    p_mnt.add_argument("--target-key", default="")
    p_mnt.add_argument("--sudo", action="store_true")
    p_mnt.add_argument("--password-prompt", action="store_true")
    p_mnt.add_argument("--json", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        # Default to launching Web UI
        args = parser.parse_args(["ui"])
    if args.command == "ui":
        return cmd_ui(args)
    if args.command == "discover":
        return cmd_discover(args)
    if args.command == "migrate":
        return cmd_migrate(args)
    if args.command == "mounts":
        return cmd_mounts(args)
    if args.command == "rollback":
        return cmd_rollback(args)
    if args.command == "jobs":
        return cmd_jobs(args)
    if args.command == "switch-back":
        return cmd_switch_back(args)
    parser.print_help()
    return 1
