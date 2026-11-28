"""Make media folders visible inside a Docker Plex container on the target.

Plex in a container only sees host folders that are mapped into it. After the source's NFS/SMB
mounts are recreated on the target host (mounts.py), the library folders exist on the host but
not inside the container. This module:

- finds library folders that no container mount covers (a pre-flight check for every Docker target);
- for a container started with docker compose (found through its com.docker.compose.* labels), adds
  read-only bind mounts with the *same* path inside the container, so the Plex database needs no
  path changes. The edit is textual, so comments and layout stay; it is validated with
  `docker compose config` before anything is stopped, and the original file is kept as a backup;
- for `docker run` containers, explains exactly which -v options to add.

Mounts use `rslave` propagation, so NFS automounts that appear on the host later (x-systemd.automount)
also appear inside the container.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .checks import translate_path
from .models import PathMapping, PlexInstallation
from .ssh_client import SSHClient, SSHError

BIND_MODE = "ro,rslave"


# ------------------------------------------------------------------ paths -----------

def map_library_path(path: str, mappings: Sequence[PathMapping]) -> str:
    """Where a source library folder ends up for Plex on the target (most specific mapping wins)."""
    pairs = [(m.source_prefix, m.target_prefix) for m in mappings if m.source_prefix and m.target_prefix]
    return translate_path(path, pairs) if pairs else path


def _under(path: str, prefix: str) -> bool:
    p = prefix.rstrip("/") or "/"
    return p == "/" or path == p or path.startswith(p + "/")


def uncovered_paths(container_paths: Sequence[str], pairs: Sequence[Tuple[str, str]]) -> List[str]:
    """Library folders (as Plex sees them) that no container mount (destination, source) covers."""
    out = []
    for p in container_paths:
        if not any(_under(p, dest) for dest, _src in pairs) and p not in out:
            out.append(p)
    return out


def binds_for(paths: Sequence[str], host_mountpoints: Sequence[str]) -> List[str]:
    """Host folders to bind into the container at the same path.

    A library inside a mount (e.g. /mnt/movies1/Films under /mnt/movies1) binds the whole mount, so
    later libraries on it work too. Nested results are dropped.
    """
    chosen: List[str] = []
    mps = sorted({m.rstrip("/") for m in host_mountpoints if m and m.rstrip("/")}, key=len, reverse=True)
    for p in paths:
        mp = next((m for m in mps if _under(p, m)), None)
        cand = mp or p.rstrip("/") or "/"
        if cand not in chosen:
            chosen.append(cand)
    chosen.sort(key=len)
    result: List[str] = []
    for c in chosen:
        if not any(_under(c, r) for r in result):
            result.append(c)
    return result


def docker_run_hint(binds: Sequence[str]) -> str:
    return " ".join(f"-v {shlex.quote(f'{b}:{b}:{BIND_MODE}')}" for b in binds)


# ------------------------------------------------------------------ compose YAML ----

class ComposeEditError(Exception):
    pass


_KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_.\-\"']+)\s*:(.*)$")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    s = line.strip()
    return not s or s.startswith("#")


def _unquote(key: str) -> str:
    return key[1:-1] if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'" else key


def _yaml_item(bind: str) -> str:
    entry = f"{bind}:{bind}:{BIND_MODE}"
    return '"' + entry.replace("\\", "\\\\").replace('"', '\\"') + '"'


def add_volumes_to_compose(text: str, service: str, binds: Sequence[str]) -> str:
    """Add `- "/x:/x:ro,rslave"` entries to services.<service>.volumes, keeping everything else as is.

    Raises ComposeEditError for layouts it cannot edit safely (tabs, flow-style lists, anchors...).
    """
    for b in binds:
        if ":" in b or "\n" in b or not b.startswith("/"):
            raise ComposeEditError(f"Path {b!r} cannot be written as a compose volume.")
    if "\t" in text:
        raise ComposeEditError("The compose file uses tabs for indentation.")
    lines = text.split("\n")

    # services: at top level
    try:
        s_idx = next(i for i, l in enumerate(lines) if re.match(r"^services\s*:\s*(#.*)?$", l))
    except StopIteration:
        raise ComposeEditError("No top-level 'services:' key.")
    # the service key, one level deeper
    svc_idx, svc_indent = None, None
    child_indent = None
    for i in range(s_idx + 1, len(lines)):
        l = lines[i]
        if _is_blank_or_comment(l):
            continue
        ind = _indent(l)
        if ind == 0:
            break
        if child_indent is None:
            child_indent = ind
        if ind != child_indent:
            continue
        m = _KEY_RE.match(l)
        if m and _unquote(m.group(2)) == service:
            if m.group(3).strip() and not m.group(3).strip().startswith("#"):
                raise ComposeEditError(f"Service '{service}' is not written as a block.")
            svc_idx, svc_indent = i, ind
            break
    if svc_idx is None:
        raise ComposeEditError(f"Service '{service}' not found in this file.")

    # extent of the service block
    end = len(lines)
    key_indent = None
    for i in range(svc_idx + 1, len(lines)):
        l = lines[i]
        if _is_blank_or_comment(l):
            continue
        if _indent(l) <= svc_indent:
            end = i
            break
        if key_indent is None:
            key_indent = _indent(l)
    if key_indent is None:
        raise ComposeEditError(f"Service '{service}' is empty.")
    # drop trailing blank/comment lines from the block
    last = end - 1
    while last > svc_idx and _is_blank_or_comment(lines[last]):
        last -= 1

    # existing volumes key?
    vol_idx = None
    for i in range(svc_idx + 1, last + 1):
        l = lines[i]
        if _is_blank_or_comment(l) or _indent(l) != key_indent:
            continue
        m = _KEY_RE.match(l)
        if m and _unquote(m.group(2)) == "volumes":
            rest = m.group(3).strip()
            if rest and not rest.startswith("#"):
                raise ComposeEditError("The service's volumes are not a block list (e.g. '[...]' or an alias).")
            vol_idx = i
            break

    existing = set()
    if vol_idx is not None:
        item_indent = None
        last_item_line = vol_idx
        for i in range(vol_idx + 1, last + 1):
            l = lines[i]
            if _is_blank_or_comment(l):
                continue
            ind = _indent(l)
            stripped = l.strip()
            if stripped.startswith("-") and ind >= key_indent and (item_indent is None or ind == item_indent):
                item_indent = ind
                last_item_line = i
                entry = re.split(r"\s+#", stripped[1:], maxsplit=1)[0].strip()
                existing.add(entry.strip("\"'").replace('\\"', '"').replace("\\\\", "\\"))
            elif item_indent is not None and ind > item_indent:
                last_item_line = i  # continuation of a long-syntax item
            else:
                break
        if item_indent is None:
            item_indent = key_indent + 2
        new = [" " * item_indent + "- " + _yaml_item(b) + "  # added by plex-migrator"
               for b in binds if f"{b}:{b}:{BIND_MODE}" not in existing]
        lines[last_item_line + 1:last_item_line + 1] = new
    else:
        new = [" " * key_indent + "volumes:  # added by plex-migrator"] + \
              [" " * (key_indent + 2) + "- " + _yaml_item(b) for b in binds]
        lines[last + 1:last + 1] = new
    return "\n".join(lines)


# ------------------------------------------------------------------ remote ----------

@dataclass
class ComposeTarget:
    project: str = ""
    service: str = ""
    working_dir: str = ""
    config_files: List[str] = field(default_factory=list)
    file: str = ""  # the file that defines the service (the one we edit)
    backup: str = ""
    compose_cmd: str = ""  # "docker compose" or "docker-compose"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ComposeTarget":
        return cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})  # type: ignore[attr-defined]

    def base_cmd(self) -> str:
        files = " ".join(f"-f {shlex.quote(f)}" for f in self.config_files)
        cd = f"cd {shlex.quote(self.working_dir)} && " if self.working_dir else ""
        return f"{cd}{self.compose_cmd} -p {shlex.quote(self.project)} {files}"

    def up_cmd(self) -> str:
        # --no-deps: only (re)create Plex, leave other services in the project alone.
        return f"{self.base_cmd()} up -d --no-deps {shlex.quote(self.service)}"

    def restore_cmd(self) -> str:
        return f"cp -p {shlex.quote(self.backup)} {shlex.quote(self.file)}"


def compose_target(client: SSHClient, inst: PlexInstallation, sudo: bool) -> Optional[ComposeTarget]:
    """Compose project/service/files of the Plex container from its labels, or None for `docker run`."""
    if inst.install_type != "docker" or not inst.container_name:
        return None
    res = client.run(f"docker inspect -f '{{{{json .Config.Labels}}}}' {shlex.quote(inst.container_name)}",
                     sudo=sudo, timeout=20)
    try:
        labels = json.loads(res.stdout.strip() or "{}") or {}
    except ValueError:
        return None
    project = labels.get("com.docker.compose.project", "")
    service = labels.get("com.docker.compose.service", "")
    if not project or not service:
        return None
    files = [f.strip() for f in str(labels.get("com.docker.compose.project.config_files", "")).split(",") if f.strip()]
    ct = ComposeTarget(project=project, service=service,
                       working_dir=labels.get("com.docker.compose.project.working_dir", ""), config_files=files)
    v = client.run("if docker compose version >/dev/null 2>&1; then echo 'docker compose'; "
                   "elif command -v docker-compose >/dev/null 2>&1; then echo docker-compose; fi",
                   sudo=sudo, timeout=20)
    ct.compose_cmd = v.stdout.strip().splitlines()[-1] if v.stdout.strip() else ""
    return ct


def validate_compose(client: SSHClient, ct: ComposeTarget, binds: Sequence[str], sudo: bool) -> Optional[str]:
    """None when `compose config` accepts the files and the service has every bind; else the problem."""
    res = client.run(f"{ct.base_cmd()} config --format json 2>&1", sudo=sudo, timeout=60)
    targets: Optional[List[str]] = None
    if res.returncode == 0:
        try:
            cfg = json.loads(res.stdout[res.stdout.index("{"):])
            vols = ((cfg.get("services") or {}).get(ct.service) or {}).get("volumes") or []
            targets = [str(v.get("target", "")) if isinstance(v, dict) else str(v).split(":")[1] for v in vols]
        except (ValueError, IndexError, AttributeError):
            targets = None
    if targets is None:
        # Older compose without --format json: check the normalized YAML instead.
        res = client.run(f"{ct.base_cmd()} config 2>&1", sudo=sudo, timeout=60)
        if res.returncode != 0:
            return (res.stdout or res.stderr).strip()[-400:] or f"exit {res.returncode}"
        out = res.stdout
        missing = [b for b in binds if f"target: {b}\n" not in out and f":{b}:" not in out]
        return f"compose config does not show these mounts: {', '.join(missing)}" if missing else None
    missing = [b for b in binds if b not in targets]
    return f"compose config does not show these mounts for '{ct.service}': {', '.join(missing)}" if missing else None


def apply_compose_binds(client: SSHClient, ct: ComposeTarget, binds: Sequence[str], sudo: bool,
                        backup_suffix: str, log) -> None:
    """Edit the compose file that defines the service, validate it, keep a backup. Restores on failure."""
    if not ct.compose_cmd:
        raise SSHError("Neither 'docker compose' nor 'docker-compose' is available on the target.")
    if not ct.config_files:
        raise SSHError("The container's labels do not say which compose file created it.")
    chosen, text, new = "", "", ""
    errors = []
    for f in ct.config_files:
        res = client.run(f"cat {shlex.quote(f)}", sudo=sudo, timeout=20)
        if res.returncode != 0:
            errors.append(f"{f}: cannot be read ({res.stderr.strip()[:120]})")
            continue
        try:
            new = add_volumes_to_compose(res.stdout, ct.service, binds)
        except ComposeEditError as exc:
            errors.append(f"{f}: {exc}")
            continue
        chosen, text = f, res.stdout
        break
    if not chosen:
        raise SSHError("Could not add the mounts to the compose file: " + "; ".join(errors))
    ct.file = chosen
    ct.backup = f"{chosen}.pm-backup-{backup_suffix}"
    q, qb, qt = shlex.quote(chosen), shlex.quote(ct.backup), shlex.quote(chosen + ".pm_tmp")
    exists = client.run(f"[ -e {qb} ] && echo EXISTS; true", sudo=sudo, timeout=15)
    if "EXISTS" in exists.stdout:
        raise SSHError(f"Backup path {ct.backup} already exists; not overwriting it.")
    client.run(f"cp -p {q} {qb}", sudo=sudo, timeout=20, check=True)
    try:
        # cp -p first keeps owner and mode; the new content replaces the old one atomically.
        client.run(f"cp -p {q} {qt} && cat > {qt} && mv {qt} {q}", sudo=sudo, timeout=20, stdin_data=new, check=True)
        problem = validate_compose(client, ct, binds, sudo)
        if problem:
            raise SSHError(f"The edited compose file did not validate: {problem}")
    except BaseException:
        client.run(ct.restore_cmd(), sudo=sudo, timeout=20)
        raise
    log(f"Added {len(binds)} media mount(s) to service '{ct.service}' in {chosen} (backup: {ct.backup}).", "info")
