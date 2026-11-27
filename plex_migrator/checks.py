"""Checks that keep a migration invisible to Plex users.

- Plex version on source and target (an older target cannot open a newer database).
- Disabling autostart of a cloned-identity source, so it never comes back next to the target.
- Library folders and a sample of media files must exist and be readable on the target
  before Plex starts there; otherwise users see "unavailable" items or empty libraries.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from .models import PlexInstallation
from .ssh_client import SSHClient

_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)\.(\d+)")


def parse_plex_version(text: str) -> Optional[Tuple[int, int, int, int]]:
    """Extract (major, minor, patch, build) from strings like '1.40.2.8395-c67dce28e'."""
    m = _VERSION_RE.search(text or "")
    if not m:
        return None
    return tuple(int(x) for x in m.groups())  # type: ignore[return-value]


def format_version(v: Optional[Tuple[int, ...]]) -> str:
    return ".".join(str(x) for x in v) if v else ""


def plex_version_probe(inst: PlexInstallation) -> str:
    """Shell snippet that prints whatever version strings it can find, most reliable first."""
    probes: List[str] = [
        # A running server reports its own version.
        "(curl -fsS --max-time 3 http://127.0.0.1:32400/identity 2>/dev/null"
        " || wget -qO- --timeout=3 http://127.0.0.1:32400/identity 2>/dev/null)"
        " | grep -o 'version=\"[^\"]*\"'",
    ]
    if inst.install_type in ("docker", "podman") and inst.container_name:
        rt = inst.container_runtime or inst.install_type
        q = shlex.quote(inst.container_name)
        probes.append(f"{rt} exec {q} dpkg-query -W -f='${{Version}}' plexmediaserver 2>/dev/null")
        # linuxserver/plex and plexinc/pms-docker put the version in image labels or env.
        probes.append(f"{rt} inspect -f '{{{{json .Config.Labels}}}} {{{{json .Config.Env}}}}' {q} 2>/dev/null")
    elif inst.install_type == "synology" or inst.os_type == "synology":
        probes.append("synopkg version PlexMediaServer 2>/dev/null")
    elif inst.install_type == "snap":
        probes.append("snap list plexmediaserver 2>/dev/null | awk 'NR==2{print $2}'")
    elif inst.install_type == "macos" or inst.os_type == "darwin":
        probes.append(
            "/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' "
            "'/Applications/Plex Media Server.app/Contents/Info.plist' 2>/dev/null"
        )
    else:
        probes.append("dpkg-query -W -f='${Version}' plexmediaserver 2>/dev/null")
        probes.append("rpm -q --qf '%{VERSION}' plexmediaserver 2>/dev/null")
    return "; ".join(f"{p}; echo" for p in probes) + "; true"


def detect_plex_version(client: SSHClient, inst: PlexInstallation, sudo: bool) -> str:
    """Best-effort Plex Media Server version on a host, '' if unknown or not installed."""
    try:
        res = client.run(plex_version_probe(inst), sudo=sudo, timeout=30)
    except Exception:
        return ""
    for line in res.stdout.splitlines():
        v = parse_plex_version(line)
        if v:
            return format_version(v)
    return ""


def compare_versions(source: str, target: str) -> Tuple[str, str]:
    """Return (verdict, message). verdict: ok | older | unknown."""
    sv, tv = parse_plex_version(source), parse_plex_version(target)
    if not sv or not tv:
        missing = " and ".join(n for n, v in (("source", sv), ("target", tv)) if not v)
        return "unknown", f"Could not determine the Plex version on the {missing}."
    if tv < sv:
        return "older", (
            f"Target Plex {format_version(tv)} is older than source Plex {format_version(sv)}. "
            "An older Plex cannot reliably open a database written by a newer one. Update Plex on the target first."
        )
    return "ok", f"Plex version source {format_version(sv)} -> target {format_version(tv)}."


def autostart_disable_cmd(inst: PlexInstallation) -> Tuple[Optional[str], Optional[str], str]:
    """(disable_cmd, undo_cmd, note) to keep the source Plex from starting again after a reboot."""
    if inst.install_type == "systemd" and inst.service_name:
        q = shlex.quote(inst.service_name)
        return f"systemctl disable {q}", f"systemctl enable --now {q}", ""
    if inst.install_type in ("docker", "podman") and inst.container_name:
        rt = inst.container_runtime or inst.install_type
        q = shlex.quote(inst.container_name)
        return (
            f"{rt} update --restart=no {q}",
            f"{rt} update --restart=unless-stopped {q} && {rt} start {q}",
            "If this container is managed by docker compose or a NAS app, also set restart: \"no\" there.",
        )
    if inst.install_type == "snap":
        return "snap stop --disable plexmediaserver", "snap start --enable plexmediaserver", ""
    if inst.install_type == "synology":
        return None, "synopkg start PlexMediaServer", "DSM keeps a manually stopped package stopped after a reboot."
    if inst.install_type == "macos" or inst.os_type == "darwin":
        return None, "open -a 'Plex Media Server'", (
            "Remove Plex Media Server from Login Items on the source Mac (and untick 'Start at login' in Plex)."
        )
    return None, None, "Unknown service manager: make sure Plex on the source does not start automatically."


def container_path_map(client: SSHClient, inst: PlexInstallation, sudo: bool) -> List[Tuple[str, str]]:
    """(container_path, host_path) pairs for a Docker/Podman install; [] for anything else."""
    if inst.install_type not in ("docker", "podman") or not inst.container_name:
        return []
    rt = inst.container_runtime or inst.install_type
    fmt = '{{range .Mounts}}{{.Destination}}|{{.Source}}{{"\\n"}}{{end}}'
    res = client.run(f"{rt} inspect -f {shlex.quote(fmt)} {shlex.quote(inst.container_name)} 2>/dev/null",
                     sudo=sudo, timeout=20)
    pairs = []
    for line in res.stdout.splitlines():
        dest, _, src = line.partition("|")
        if dest.strip() and src.strip():
            pairs.append((dest.strip(), src.strip()))
    return pairs


def translate_path(path: str, pairs: List[Tuple[str, str]]) -> str:
    """Map a path through the longest matching (from_prefix, to_prefix) pair."""
    best: Optional[Tuple[str, str]] = None
    for frm, to in pairs:
        f = frm.rstrip("/") or "/"
        if path == f or f == "/" or path.startswith(f + "/"):
            if best is None or len(f) > len(best[0]):
                best = (f, to)
    if best is None:
        return path
    f, to = best
    rest = path if f == "/" else path[len(f):]
    return (to.rstrip("/") + rest) or "/"


# Runs on the target with python3. Reads the (already remapped) library DB read-only, picks a few
# media files per library, and checks folders/files exist and are readable *as the Plex user*.
REMOTE_MEDIA_CHECK_SCRIPT = r"""
import json, os, sqlite3, sys

db_path = sys.argv[1]
cfg = json.loads(sys.argv[2])
uid, gid = cfg.get("uid"), cfg.get("gid")
pairs = sorted(cfg.get("translate") or [], key=lambda p: len(p[0]), reverse=True)
per_section = int(cfg.get("samples_per_section", 5))

def host_path(p):
    for frm, to in pairs:
        f = frm.rstrip("/") or "/"
        if p == f or f == "/" or p.startswith(f + "/"):
            rest = p if f == "/" else p[len(f):]
            return to.rstrip("/") + rest
    return p

def can_access(path, want_dir):
    mode = os.R_OK | (os.X_OK if want_dir else 0)
    if os.geteuid() == 0 and uid not in (None, 0):
        pid = os.fork()
        if pid == 0:
            try:
                try:
                    import pwd
                    os.initgroups(pwd.getpwuid(uid).pw_name, gid)
                except Exception:
                    os.setgroups([])
                os.setgid(gid)
                os.setuid(uid)
                os._exit(0 if os.access(path, mode) else 1)
            except Exception:
                os._exit(2)
        _, status = os.waitpid(pid, 0)
        return os.WEXITSTATUS(status) == 0
    return os.access(path, mode)

def case_hint(path):
    # On a missing path, look for the first missing component with different capitalisation.
    parts = path.split("/")
    cur = "/"
    for comp in parts[1:]:
        nxt = os.path.join(cur, comp)
        if not os.path.exists(nxt):
            try:
                for name in os.listdir(cur):
                    if name.lower() == comp.lower():
                        return os.path.join(cur, name)
            except OSError:
                pass
            return ""
        cur = nxt
    return ""

def check(path, section, want_dir):
    hp = host_path(path)
    exists = os.path.isdir(hp) if want_dir else os.path.isfile(hp)
    item = {"path": path, "host_path": hp, "section": section, "kind": "folder" if want_dir else "file",
            "exists": exists, "readable": exists and can_access(hp, want_dir)}
    if not exists:
        item["case_hint"] = case_hint(hp)
    return item

out = {"items": [], "error": ""}
try:
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
        conn.execute("SELECT 1 FROM library_sections LIMIT 1").fetchall()
    except sqlite3.Error:
        conn = sqlite3.connect("file:%s?immutable=1" % db_path, uri=True)
    roots = conn.execute(
        "SELECT ls.id, ls.name, sl.root_path FROM section_locations sl "
        "JOIN library_sections ls ON ls.id = sl.library_section_id ORDER BY ls.id"
    ).fetchall()
    names = {}
    for sid, name, root in roots:
        names[sid] = name
        out["items"].append(check(root, name, True))
    for sid, name in names.items():
        rows = conn.execute(
            "SELECT mp.file FROM media_parts mp JOIN media_items mi ON mi.id = mp.media_item_id "
            "WHERE mi.library_section_id = ? AND mp.file IS NOT NULL AND mp.file != '' "
            "AND mi.deleted_at IS NULL ORDER BY RANDOM() LIMIT ?",
            (sid, per_section),
        ).fetchall()
        for (f,) in rows:
            out["items"].append(check(f, name, False))
    conn.close()
except Exception as exc:
    out["error"] = "%s: %s" % (type(exc).__name__, exc)
print(json.dumps(out))
"""


def summarize_media_check(result: Dict[str, Any]) -> Tuple[List[str], int]:
    """(problems, checked_count) from REMOTE_MEDIA_CHECK_SCRIPT output."""
    problems: List[str] = []
    items = result.get("items") or []
    for it in items:
        where = f"[{it.get('section', '?')}] {it.get('path')}"
        if it.get("host_path") and it["host_path"] != it.get("path"):
            where += f" (on host: {it['host_path']})"
        if not it.get("exists"):
            hint = f"; a path with different capitalisation exists: {it['case_hint']}" if it.get("case_hint") else ""
            problems.append(f"{it.get('kind', 'path')} missing: {where}{hint}")
        elif not it.get("readable"):
            problems.append(f"{it.get('kind', 'path')} not readable by the Plex user: {where}")
    return problems, len(items)


def run_media_check(
    client: SSHClient,
    db_path: str,
    uid: Optional[int],
    gid: Optional[int],
    translate: List[Tuple[str, str]],
    sudo: bool,
    samples_per_section: int = 5,
) -> Dict[str, Any]:
    cfg = json.dumps({"uid": uid, "gid": gid, "translate": translate, "samples_per_section": samples_per_section})
    res = client.run_python(REMOTE_MEDIA_CHECK_SCRIPT, args=[db_path, cfg], sudo=sudo, timeout=180)
    if res.returncode != 0:
        return {"items": [], "error": (res.stderr or res.stdout).strip()[:500] or f"exit {res.returncode}"}
    try:
        return json.loads(res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"items": [], "error": f"unexpected output: {res.stdout.strip()[:200]}"}
