"""Data models for Plex Migrator."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class HostConfig:
    """SSH connection configuration for a source or target host."""

    host: str
    port: int = 22
    user: str = ""
    auth_method: str = "auto"  # auto | key | password | agent
    key_path: str = ""
    password: str = ""
    sudo_password: str = ""
    use_sudo: bool = False
    plex_data_dir_override: str = ""
    docker_container_override: str = ""

    def to_safe_dict(self) -> Dict[str, Any]:
        """Return dict representation without secret passwords."""
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "auth_method": self.auth_method,
            "key_path": self.key_path,
            "use_sudo": self.use_sudo,
            "has_password": bool(self.password),
            "has_sudo_password": bool(self.sudo_password),
            "plex_data_dir_override": self.plex_data_dir_override,
            "docker_container_override": self.docker_container_override,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> HostConfig:
        return cls(
            host=str(data.get("host", "")).strip(),
            port=int(data.get("port") or 22),
            user=str(data.get("user", "")).strip(),
            auth_method=str(data.get("auth_method", "auto")).strip() or "auto",
            key_path=str(data.get("key_path", "")).strip(),
            password=str(data.get("password", "")),
            sudo_password=str(data.get("sudo_password", "")),
            use_sudo=bool(data.get("use_sudo", False)),
            plex_data_dir_override=str(data.get("plex_data_dir_override", "")).strip(),
            docker_container_override=str(data.get("docker_container_override", "")).strip(),
        )


@dataclass
class LibrarySection:
    """Represents a Plex library section discovered from SQLite."""

    id: int
    name: str
    section_type: int
    root_paths: List[str] = field(default_factory=list)
    item_count: int = 0


@dataclass
class PlexInstallation:
    """Discovered Plex Media Server installation details on a remote host."""

    os_type: str = "unknown"  # linux | darwin | synology | unknown
    os_name: str = ""
    arch: str = ""
    install_type: str = "unknown"  # systemd | docker | podman | macos | synology | manual | unknown
    service_name: str = ""
    container_name: str = ""
    container_runtime: str = ""  # docker | podman | ""
    data_dir: str = ""
    data_dir_exists: bool = False
    is_running: bool = False
    plex_user: str = ""
    plex_uid: Optional[int] = None
    plex_gid: Optional[int] = None
    total_size_bytes: int = 0
    cache_size_bytes: int = 0
    logs_size_bytes: int = 0
    db_size_bytes: int = 0
    free_space_bytes: int = 0
    server_name: str = ""
    machine_identifier: str = ""
    plex_account: str = ""
    has_preferences_xml: bool = False
    has_macos_plist: bool = False
    has_database: bool = False
    plex_sqlite_path: str = ""
    plex_version: str = ""  # e.g. "1.40.2.8395", empty when it could not be determined
    tools: Dict[str, bool] = field(default_factory=dict)
    library_sections: List[LibrarySection] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    candidates: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PlexInstallation":
        """Rebuild from to_dict() output (e.g. the state journal); unknown keys are ignored."""
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kw = {k: v for k, v in (data or {}).items() if k in known and k not in ("library_sections", "candidates")}
        return cls(**kw)


@dataclass
class PathMapping:
    """Optional media path prefix mapping applied during migration."""

    source_prefix: str
    target_prefix: str
    migrate_media_files: bool = False

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> PathMapping:
        return cls(
            source_prefix=str(data.get("source_prefix", "")).strip(),
            target_prefix=str(data.get("target_prefix", "")).strip(),
            migrate_media_files=bool(data.get("migrate_media_files", False)),
        )


def _clean_paths(value: Any) -> List[str]:
    if isinstance(value, str):
        value = value.splitlines()
    out: List[str] = []
    for v in value or []:
        p = str(v).strip()
        p = p.rstrip("/") or p
        if p.startswith("/") and p != "/" and p not in out:
            out.append(p)
    return out


@dataclass
class MigrationOptions:
    """User-configurable options for a Plex migration run."""

    transfer_mode: str = "relay"  # relay | direct_rsync | direct_tar
    compression: str = "auto"  # auto | zstd | gzip | none
    exclude_cache: bool = True
    exclude_logs: bool = True
    backup_target: bool = True
    clone_identity: bool = True  # Preserve MachineIdentifier & PlexOnlineToken
    disable_auto_empty_trash: bool = True
    stop_source: bool = True
    keep_source_stopped: bool = True
    start_target: bool = True
    fix_ownership: bool = True
    verify_db_integrity: bool = True
    dry_run: bool = False
    disable_source_autostart: bool = True  # keep a cloned-identity source from coming back after a reboot
    verify_media_paths: bool = True  # check library folders and sample files on target before starting Plex
    allow_older_target_version: bool = False
    apply_mounts: List[str] = field(default_factory=list)  # source mountpoints the user confirmed to recreate on target
    # Dead man's switch: each host restores itself if the tool is silent for this long (0 = off).
    failsafe_minutes: int = 15
    health_timeout_seconds: int = 300  # how long the target may take to answer on :32400 after its start
    rollback_if_target_unhealthy: bool = True  # stop the target and restore everything if it never becomes healthy
    # Docker target: add the library folders to the container's docker compose file (same path, read-only)
    docker_add_mounts: bool = False
    # Target without Plex: create a new Docker Plex (plexinc/pms-docker at the source's version) in this folder
    docker_create: bool = False
    docker_create_dir: str = "/opt/plex"
    docker_create_name: str = "plex"
    docker_create_image: str = ""  # override, e.g. plexinc/pms-docker:1.41.3.9314-a0bfb8370 (never older than the source)
    docker_create_confirm: str = ""  # confirmation code of the compose file the user checked (shown by the dry run)
    docker_install: bool = False  # allow installing Docker (get.docker.com) or its compose plugin on the target
    # Library folders (as Plex on the target sees them) that are moved later: their absence is only a
    # warning, and Plex's automatic trash emptying stays off so their items are kept (shown as unavailable).
    deferred_paths: List[str] = field(default_factory=list)
    path_mappings: List[PathMapping] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> MigrationOptions:
        mappings = [
            PathMapping.from_dict(m)
            for m in (data.get("path_mappings") or [])
            if m.get("source_prefix") and m.get("target_prefix")
        ]
        return cls(
            transfer_mode=str(data.get("transfer_mode", "relay")),
            compression=str(data.get("compression", "auto")),
            exclude_cache=bool(data.get("exclude_cache", True)),
            exclude_logs=bool(data.get("exclude_logs", True)),
            backup_target=bool(data.get("backup_target", True)),
            clone_identity=bool(data.get("clone_identity", True)),
            disable_auto_empty_trash=bool(data.get("disable_auto_empty_trash", True)),
            stop_source=bool(data.get("stop_source", True)),
            keep_source_stopped=bool(data.get("keep_source_stopped", True)),
            start_target=bool(data.get("start_target", True)),
            fix_ownership=bool(data.get("fix_ownership", True)),
            verify_db_integrity=bool(data.get("verify_db_integrity", True)),
            dry_run=bool(data.get("dry_run", False)),
            disable_source_autostart=bool(data.get("disable_source_autostart", True)),
            verify_media_paths=bool(data.get("verify_media_paths", True)),
            allow_older_target_version=bool(data.get("allow_older_target_version", False)),
            apply_mounts=[str(m) for m in (data.get("apply_mounts") or []) if str(m).strip()],
            failsafe_minutes=max(0, int(data.get("failsafe_minutes", 15) if data.get("failsafe_minutes") is not None else 15)),
            health_timeout_seconds=max(10, int(data.get("health_timeout_seconds") or 300)),
            rollback_if_target_unhealthy=bool(data.get("rollback_if_target_unhealthy", True)),
            docker_add_mounts=bool(data.get("docker_add_mounts", False)),
            docker_create=bool(data.get("docker_create", False)),
            docker_create_dir=str(data.get("docker_create_dir") or "/opt/plex").strip(),
            docker_create_name=str(data.get("docker_create_name") or "plex").strip(),
            docker_create_image=str(data.get("docker_create_image") or "").strip(),
            docker_create_confirm=str(data.get("docker_create_confirm") or "").strip(),
            docker_install=bool(data.get("docker_install", False)),
            deferred_paths=_clean_paths(data.get("deferred_paths")),
            path_mappings=mappings,
        )


@dataclass
class StepStatus:
    """Progress of a single migration step."""

    id: str
    title: str
    status: str = "pending"  # pending | running | completed | skipped | failed
    detail: str = ""
    started_at: Optional[float] = None
    finished_at: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
