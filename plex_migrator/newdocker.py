"""Create a new Docker Plex on a target that has no Plex yet.

The target gets a docker compose project with the official `plexinc/pms-docker` image:

- pinned to the exact Plex version the source runs (an older Plex cannot open a newer database, and a
  newer one would upgrade it, so the same version is the safe choice);
- `network_mode: host`, so clients find it on :32400 just like before;
- PLEX_UID/PLEX_GID set to the owner of the migrated data (the source's Plex user, so files on NFS
  keep the same owner);
- `/config` in a folder on the host (the migrated data goes there), and every library folder bound
  at the *same* path, read-only (`rslave`, so later NFS automounts show up too), so the database
  needs no path changes;
- `/dev/dri` passed in when the source uses hardware transcoding and the target has a GPU device;
- no PLEX_CLAIM token when the identity is cloned: the migrated Preferences.xml already holds it.

Nothing is created before the user confirmed the exact compose file (by its confirmation code, which
the dry run shows, or interactively in the CLI). Docker itself is only installed when that was
allowed. The container is only created when Plex is started at the end; a rollback removes it again
(`compose down`, the files stay), and switch-back stops it and turns its autostart off.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from .checks import parse_plex_version, plex_version_probe
from .compose import BIND_MODE, ComposeTarget, binds_for, validate_compose
from .models import PlexInstallation
from .ssh_client import SSHClient, SSHError

IMAGE = "plexinc/pms-docker"
PROJECT = "plex-migrated"
SERVICE = "plex"
HUB_TAGS = "https://hub.docker.com/v2/repositories/plexinc/pms-docker/tags"
# The official convenience script; only run when the user allowed installing Docker.
DOCKER_INSTALL_CMD = (
    "command -v curl >/dev/null 2>&1 || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl); "
    "curl -fsSL https://get.docker.com -o /tmp/pm-get-docker.sh && sh /tmp/pm-get-docker.sh; rc=$?; "
    "rm -f /tmp/pm-get-docker.sh; [ $rc -eq 0 ] && (systemctl enable --now docker >/dev/null 2>&1 || true); exit $rc"
)
COMPOSE_PLUGIN_INSTALL_CMD = (
    "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker-compose-plugin 2>/dev/null "
    "|| DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker-compose-v2"
)

_FULL_VERSION_RE = re.compile(r"(\d+\.\d+\.\d+\.\d+-[0-9a-f]{7,})")
_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_SAFE_DIR_RE = re.compile(r"^/[A-Za-z0-9_./ @+-]*$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


@dataclass
class NewDockerPlan:
    base_dir: str = "/opt/plex"
    container_name: str = "plex"
    image: str = ""  # image:tag
    uid: int = 1000
    gid: int = 1000
    tz: str = ""
    devices: List[str] = field(default_factory=list)
    group_add: List[str] = field(default_factory=list)
    binds: List[str] = field(default_factory=list)
    compose_cmd: str = "docker compose"
    source_host: str = ""
    install_docker: bool = False  # Docker (or its compose plugin) is missing and will be installed
    install_compose_plugin: bool = False

    @property
    def compose_file(self) -> str:
        return f"{self.base_dir.rstrip('/')}/docker-compose.yml"

    @property
    def config_dir(self) -> str:
        return f"{self.base_dir.rstrip('/')}/config"

    @property
    def transcode_dir(self) -> str:
        return f"{self.base_dir.rstrip('/')}/transcode"

    @property
    def data_dir(self) -> str:
        return f"{self.config_dir}/Library/Application Support/Plex Media Server"

    @property
    def version(self) -> str:
        return self.image.rsplit(":", 1)[-1] if ":" in self.image else ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "NewDockerPlan":
        return cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})  # type: ignore[attr-defined]

    def compose_target(self) -> ComposeTarget:
        return ComposeTarget(project=PROJECT, service=SERVICE, working_dir=self.base_dir,
                             config_files=[self.compose_file], file=self.compose_file, backup="",
                             compose_cmd=self.compose_cmd)

    def down_cmd(self) -> str:
        # Removes the container (not the files): nothing can start it again by itself.
        return f"{self.compose_target().base_cmd()} down"

    def container_pairs(self) -> List[tuple]:
        """(container_path, host_path) pairs, as checks.container_path_map would report them once it runs."""
        return [("/config", self.config_dir), ("/transcode", self.transcode_dir)] + [(b, b) for b in self.binds]


def _q(s: str) -> str:
    """A YAML double-quoted scalar."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_compose(plan: NewDockerPlan) -> str:
    lines = [
        f"# Created by plex-migrator: Plex migrated from {plan.source_host or 'the source'}.",
        f"# The image is pinned to the Plex version the source ran ({plan.version or 'unknown'}).",
        "# To update Plex later, change the tag (or use :latest) and run: docker compose pull && docker compose up -d",
    ]
    if plan.compose_cmd == "docker compose":
        lines.append(f"name: {PROJECT}")
    lines += [
        "services:",
        f"  {SERVICE}:",
        f"    image: {_q(plan.image)}",
        f"    container_name: {_q(plan.container_name)}",
        "    network_mode: host",
        "    restart: unless-stopped",
        "    environment:",
        f"      - {_q(f'PLEX_UID={plan.uid}')}",
        f"      - {_q(f'PLEX_GID={plan.gid}')}",
    ]
    if plan.tz:
        lines.append(f"      - {_q(f'TZ={plan.tz}')}")
    lines += [
        "    volumes:",
        f"      - {_q(f'{plan.config_dir}:/config')}",
        f"      - {_q(f'{plan.transcode_dir}:/transcode')}",
    ]
    lines += [f"      - {_q(f'{b}:{b}:{BIND_MODE}')}" for b in plan.binds]
    if plan.devices:
        lines.append("    devices:")
        lines += [f"      - {_q(f'{d}:{d}')}" for d in plan.devices]
    if plan.group_add:
        lines.append("    group_add:")
        lines += [f"      - {_q(g)}" for g in plan.group_add]
    return "\n".join(lines) + "\n"


def compose_digest(text: str) -> str:
    """Short code that confirms exactly this compose file (shown by the dry run)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def validate_settings(base_dir: str, name: str, image: str) -> None:
    if not base_dir or not _SAFE_DIR_RE.match(base_dir) or ".." in base_dir.split("/") or ":" in base_dir \
            or base_dir.rstrip("/") in ("", "/", "/etc", "/usr", "/var", "/home", "/root", "/opt", "/mnt", "/srv"):
        raise SSHError(f"Unsuitable folder for the new Docker Plex: {base_dir!r}. Use a dedicated folder such as /opt/plex.")
    if not name or not _SAFE_NAME_RE.match(name):
        raise SSHError(f"Unsuitable container name: {name!r}.")
    if image:
        repo, _, tag = image.rpartition(":")
        if not repo or not tag or not _TAG_RE.match(tag) or not re.match(r"^[a-z0-9][a-z0-9._/-]*$", repo):
            raise SSHError(f"Unsuitable image {image!r}; use the form plexinc/pms-docker:<tag>.")


# ------------------------------------------------------------------ probes ---------

def target_probe_cmd(base_dir: str, name: str) -> str:
    qb, qn, qf = shlex.quote(base_dir), shlex.quote(name), shlex.quote(f"{base_dir.rstrip('/')}/docker-compose.yml")
    return "; ".join([
        "command -v docker >/dev/null 2>&1 && echo docker=1 || echo docker=0",
        "if docker compose version >/dev/null 2>&1; then echo 'compose=docker compose'; "
        "elif command -v docker-compose >/dev/null 2>&1; then echo compose=docker-compose; fi",
        "command -v curl >/dev/null 2>&1 && echo curl=1",
        "command -v apt-get >/dev/null 2>&1 && echo apt=1",
        "[ -d /dev/dri ] && echo dri=1",
        "for d in /dev/dri/renderD*; do [ -e \"$d\" ] && echo \"render_gid=$(stat -c %g \"$d\")\" && break; done",
        "tz=$(cat /etc/timezone 2>/dev/null || readlink /etc/localtime 2>/dev/null | sed 's#.*/zoneinfo/##'); "
        "[ -n \"$tz\" ] && echo \"tz=$tz\"",
        f"docker inspect {qn} >/dev/null 2>&1 && echo container_exists=1",
        f"[ -n \"$(docker ps -aq --filter label=com.docker.compose.project={PROJECT} 2>/dev/null)\" ] && echo project_exists=1",
        f"[ -e {qf} ] && echo compose_exists=1",
        f"[ -d {qb} ] && [ -n \"$(ls -A {qb} 2>/dev/null)\" ] && echo base_nonempty=1",
        "( (ss -ltn 2>/dev/null || netstat -ltn 2>/dev/null) | grep -q '[:.]32400 ' ) && echo port_busy=1",
        f"p={qb}; while [ ! -e \"$p\" ]; do p=$(dirname \"$p\"); done; "
        "echo \"free=$(df -Pk \"$p\" 2>/dev/null | awk 'NR==2{print $4*1024}')\"",
        "true",
    ])


def parse_kv(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        k, sep, v = line.partition("=")
        if sep and k.strip() and k.strip() not in out:
            out[k.strip()] = v.strip()
    return out


def source_full_version(client: SSHClient, inst: PlexInstallation, sudo: bool) -> str:
    """'1.41.3.9314-a0bfb8370' (the image tag format), or '' when only the numbers are known."""
    try:
        res = client.run(plex_version_probe(inst), sudo=sudo, timeout=30)
    except Exception:
        return ""
    m = _FULL_VERSION_RE.search(res.stdout or "")
    if m and parse_plex_version(m.group(1)) == parse_plex_version(inst.plex_version or m.group(1)):
        return m.group(1)
    return ""


def source_uses_hw_transcoding(client: SSHClient, inst: PlexInstallation, sudo: bool) -> bool:
    """True unless the source turned hardware acceleration off (Plex's default is on)."""
    prefs = shlex.quote(f"{inst.data_dir}/Preferences.xml")
    try:
        res = client.run(f"grep -o 'HardwareAcceleratedCodecs=\"[01]\"' {prefs} 2>/dev/null; true", sudo=sudo, timeout=15)
    except Exception:
        return True
    return 'HardwareAcceleratedCodecs="0"' not in (res.stdout or "")


def hub_tags_cmd(query: str) -> str:
    return (f"curl -fsS --max-time 20 {shlex.quote(HUB_TAGS + '?page_size=100&name=' + query)} 2>/dev/null "
            f"|| wget -qO- --timeout=20 {shlex.quote(HUB_TAGS + '?page_size=100&name=' + query)} 2>/dev/null; true")


def tags_from_hub(output: str) -> List[str]:
    try:
        data = json.loads(output[output.index("{"):]) if "{" in (output or "") else {}
    except ValueError:
        return []
    return [str(r.get("name", "")) for r in (data.get("results") or []) if isinstance(r, dict) and r.get("name")]


def resolve_image(dst_client: SSHClient, full_version: str, plain_version: str, sudo: bool,
                  log: Callable[[str, str], None]) -> str:
    """The pms-docker image for the source's version, checked against Docker Hub where reachable."""
    want = full_version or plain_version
    if not want or not parse_plex_version(want):
        raise SSHError("The Plex version on the source is unknown, so the image cannot be pinned to it. "
                       "Choose the image yourself (e.g. --docker-image plexinc/pms-docker:1.41.3.9314-a0bfb8370).")
    res = dst_client.run(hub_tags_cmd(parse_version_str(want)), sudo=False, timeout=40)
    tags = tags_from_hub(res.stdout)
    if not tags and not res.stdout.strip():
        if full_version:
            log(f"Docker Hub could not be reached from the target to check tag {full_version}; "
                "the image is pulled (and so checked) before anything is stopped.", "warn")
            return f"{IMAGE}:{full_version}"
        raise SSHError(f"Docker Hub could not be reached from the target, and the source only reports version "
                       f"{plain_version} (without the build suffix the image tag needs). Choose the image yourself "
                       "with --docker-image.")
    if full_version and full_version in tags:
        return f"{IMAGE}:{full_version}"
    plain = parse_version_str(want)
    match = sorted(t for t in tags if t.startswith(plain + "-"))
    if match:
        return f"{IMAGE}:{match[0]}"
    raise SSHError(f"Docker Hub has no {IMAGE} image for Plex {want} (beta builds are not published there). "
                   "Choose a tag with the same or a newer version yourself with --docker-image; never an older one.")


def parse_version_str(v: str) -> str:
    t = parse_plex_version(v)
    return ".".join(str(x) for x in t) if t else ""


# ------------------------------------------------------------------ apply ----------

def install_docker(client: SSHClient, plan: NewDockerPlan, sudo: bool, log: Callable[[str, str], None]) -> None:
    if plan.install_docker:
        log("Installing Docker on the target (get.docker.com)...", "info")
        res = client.run(DOCKER_INSTALL_CMD, sudo=sudo, timeout=900)
        if res.returncode != 0:
            raise SSHError(f"Installing Docker failed: {(res.stderr or res.stdout).strip()[-300:]}")
    elif plan.install_compose_plugin:
        log("Installing the docker compose plugin on the target...", "info")
        res = client.run(COMPOSE_PLUGIN_INSTALL_CMD, sudo=sudo, timeout=600)
        if res.returncode != 0:
            raise SSHError(f"Installing the docker compose plugin failed: {(res.stderr or res.stdout).strip()[-300:]}")
    v = client.run("if docker compose version >/dev/null 2>&1; then echo 'docker compose'; "
                   "elif command -v docker-compose >/dev/null 2>&1; then echo docker-compose; fi", sudo=sudo, timeout=30)
    found = v.stdout.strip().splitlines()[-1] if v.stdout.strip() else ""
    if not found:
        raise SSHError("Docker compose is still not available on the target after the installation.")
    plan.compose_cmd = found
    log(f"Docker is ready on the target ({found}).", "info")


def write_compose(client: SSHClient, plan: NewDockerPlan, text: str, sudo: bool,
                  log: Callable[[str, str], None]) -> None:
    """Folders, compose file (never over an existing one), validation and image pull. Before any downtime."""
    qf, qt = shlex.quote(plan.compose_file), shlex.quote(plan.compose_file + ".pm_tmp")
    parent = plan.data_dir.rsplit("/", 1)[0]
    exists = client.run(f"[ -e {qf} ] && echo EXISTS; true", sudo=sudo, timeout=15)
    if "EXISTS" in exists.stdout:
        cur = client.run(f"cat {qf}", sudo=sudo, timeout=15)
        if cur.stdout != text:
            raise SSHError(f"{plan.compose_file} already exists with other contents; not overwriting it.")
    client.run(f"mkdir -p {shlex.quote(parent)} {shlex.quote(plan.transcode_dir)} && "
               f"chown -R {int(plan.uid)}:{int(plan.gid)} {shlex.quote(plan.config_dir)} {shlex.quote(plan.transcode_dir)}",
               sudo=sudo, timeout=30, check=True)
    client.run(f"cat > {qt} && chmod 644 {qt} && mv {qt} {qf}", sudo=sudo, timeout=20, stdin_data=text, check=True)
    ct = plan.compose_target()
    problem = validate_compose(client, ct, ["/config"] + list(plan.binds), sudo)
    if problem:
        raise SSHError(f"The generated compose file did not validate: {problem}")
    log(f"Wrote {plan.compose_file} for the new Docker Plex; pulling {plan.image}...", "info")
    res = client.run(f"docker pull {shlex.quote(plan.image)}", sudo=sudo, timeout=1800)
    if res.returncode != 0:
        raise SSHError(f"Could not pull {plan.image}: {(res.stderr or res.stdout).strip()[-300:]}")
    log(f"Image {plan.image} is ready on the target.", "info")


def plan_binds(roots: Sequence[str], host_mountpoints: Sequence[str]) -> List[str]:
    return [b for b in binds_for(list(roots), list(host_mountpoints)) if b not in ("/", "/config", "/transcode")]
