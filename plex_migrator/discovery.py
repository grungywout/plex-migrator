"""Automatic remote Plex Media Server discovery over SSH."""

from __future__ import annotations

import json
import shlex
from typing import Any, Dict, List, Optional

from .models import HostConfig, LibrarySection, PlexInstallation
from .plex_config import (
    REMOTE_DB_INSPECT_SCRIPT,
    merge_macos_plist_into_preferences,
    parse_preferences_xml,
)
from .ssh_client import SSHClient
from .checks import detect_plex_version

# Single-round-trip POSIX shell probe for OS, tools, service managers, containers, and candidate paths
PROBE_SCRIPT = r"""
OS_UNAME=$(uname -s 2>/dev/null || echo unknown)
ARCH=$(uname -m 2>/dev/null || echo unknown)
OS_NAME="$OS_UNAME"
if [ -f /etc/os-release ]; then
  . /etc/os-release 2>/dev/null || true
  [ -n "$PRETTY_NAME" ] && OS_NAME="$PRETTY_NAME"
fi
IS_SYNOLOGY=0
if [ -f /etc/synoinfo.conf ] || command -v synopkg >/dev/null 2>&1; then
  IS_SYNOLOGY=1
fi

echo "===META==="
echo "uname=$OS_UNAME"
echo "arch=$ARCH"
echo "os_name=$OS_NAME"
echo "is_synology=$IS_SYNOLOGY"
echo "ssh_user=$(id -un 2>/dev/null || echo '')"
echo "ssh_uid=$(id -u 2>/dev/null || echo '')"
echo "ssh_gid=$(id -g 2>/dev/null || echo '')"
echo "home=$HOME"

echo "===TOOLS==="
for t in tar rsync zstd gzip sqlite3 python3 docker podman systemctl synopkg; do
  if command -v "$t" >/dev/null 2>&1; then
    echo "$t=1"
  else
    echo "$t=0"
  fi
done

echo "===SYSTEMD==="
if command -v systemctl >/dev/null 2>&1; then
  if systemctl list-unit-files plexmediaserver.service >/dev/null 2>&1 && systemctl list-unit-files plexmediaserver.service | grep -q plexmediaserver; then
    echo "unit=plexmediaserver"
    echo "active=$(systemctl is-active plexmediaserver 2>/dev/null || echo inactive)"
    # Raw values; parsed in Python (systemd quotes values with spaces, e.g. ".../Application Support").
    echo "env_raw=$(systemctl show plexmediaserver -p Environment --value 2>/dev/null | tr '\n' ' ')"
    for f in $(systemctl show plexmediaserver -p EnvironmentFiles --value 2>/dev/null | sed 's/ (ignore_errors=[a-z]*)//g'; echo /etc/default/plexmediaserver); do
      f=${f#-}
      [ -f "$f" ] && grep -h '^[[:space:]]*\(export[[:space:]]\+\)\?PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR=' "$f" 2>/dev/null | tail -n1 | sed 's/^/envfile_line=/'
    done
    # What the running server actually uses is the most reliable source.
    PMS_PID=$(pgrep -o -f '[P]lex Media Server' 2>/dev/null)
    if [ -n "$PMS_PID" ] && [ -r "/proc/$PMS_PID/environ" ]; then
      tr '\0' '\n' < "/proc/$PMS_PID/environ" 2>/dev/null | grep '^PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR=' | head -n1 | sed 's/^/proc_env=/'
    fi
  fi
fi

echo "===CONTAINERS==="
for rt in docker podman; do
  if command -v "$rt" >/dev/null 2>&1; then
    $rt ps -a --format '{{.Names}}\t{{.Image}}\t{{.State}}' 2>/dev/null | while IFS="$(printf '\t')" read -r cname cimg cstate; do
      case "$cname$cimg" in
        *plex*|*Plex*|*PLEX*)
          mounts=$($rt inspect --format '{{range .Mounts}}{{if eq .Destination "/config"}}{{.Source}}{{end}}{{end}}' "$cname" 2>/dev/null)
          envs=$($rt inspect --format '{{range .Config.Env}}{{.}}|{{end}}' "$cname" 2>/dev/null)
          puid=$(printf '%s' "$envs" | tr '|' '\n' | grep '^PUID=' | head -n1 | cut -d= -f2-)
          pgid=$(printf '%s' "$envs" | tr '|' '\n' | grep '^PGID=' | head -n1 | cut -d= -f2-)
          [ -z "$puid" ] && puid=$(printf '%s' "$envs" | tr '|' '\n' | grep '^PLEX_UID=' | head -n1 | cut -d= -f2-)
          [ -z "$pgid" ] && pgid=$(printf '%s' "$envs" | tr '|' '\n' | grep '^PLEX_GID=' | head -n1 | cut -d= -f2-)
          printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$rt" "$cname" "$cimg" "$cstate" "$mounts" "$puid" "$pgid"
          ;;
      esac
    done
  fi
done

echo "===SYNOLOGY==="
if [ "$IS_SYNOLOGY" = "1" ] && command -v synopkg >/dev/null 2>&1; then
  synopkg status PlexMediaServer >/dev/null 2>&1
  echo "synopkg_rc=$?"
fi

echo "===PROCESSES==="
if [ "$OS_UNAME" = "Darwin" ]; then
  pgrep -x "Plex Media Server" >/dev/null 2>&1 && echo "macos_running=1" || echo "macos_running=0"
else
  # "[P]lex" keeps pgrep from matching this probe shell's own command line
  pgrep -f "[P]lex Media Server" >/dev/null 2>&1 && echo "pms_running=1" || echo "pms_running=0"
fi

echo "===CANDIDATES==="
check_dir() {
  d="$1"
  kind="$2"
  if [ -d "$d" ]; then
    echo "$kind|1|$d"
  else
    echo "$kind|0|$d"
  fi
}
check_dir "/var/lib/plexmediaserver/Library/Application Support/Plex Media Server" "systemd"
check_dir "$HOME/Library/Application Support/Plex Media Server" "macos"
check_dir "/var/packages/PlexMediaServer/shares/PlexMediaServer/AppData/Plex Media Server" "synology7"
check_dir "/volume1/PlexMediaServer/AppData/Plex Media Server" "synology7_vol1"
check_dir "/volume1/Plex/Library/Application Support/Plex Media Server" "synology6"
check_dir "/var/snap/plexmediaserver/common/Library/Application Support/Plex Media Server" "snap"

echo "===PLEXUSER==="
if id plex >/dev/null 2>&1; then
  echo "uid=$(id -u plex 2>/dev/null)"
  echo "gid=$(id -g plex 2>/dev/null)"
fi

echo "===PLEXSQLITE==="
for p in \
  "/usr/lib/plexmediaserver/Plex SQLite" \
  "/Applications/Plex Media Server.app/Contents/MacOS/Plex SQLite" \
  "/var/packages/PlexMediaServer/target/Plex SQLite"; do
  if [ -x "$p" ]; then
    echo "$p"
    break
  fi
done
"""


SUPPORT_DIR_VAR = "PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR"
DEFAULT_SYSTEMD_SUPPORT_DIR = "/var/lib/plexmediaserver/Library/Application Support"


def _env_value(text: str, var: str = SUPPORT_DIR_VAR) -> str:
    """Value of var in shell/systemd-style assignments ('A=1 "B=x y"', 'export B="x y"'); '' if absent."""
    try:
        words = shlex.split(text or "", comments=False, posix=True)
    except ValueError:
        words = (text or "").split()
    for w in words:
        if w.startswith(var + "="):
            return w.split("=", 1)[1]
    return ""


def systemd_support_dir(systemd_kv: Dict[str, str]) -> tuple:
    """(application support dir, where it came from) for the plexmediaserver unit."""
    for key, label in (("proc_env", "running process"), ("env_raw", "service Environment"),
                       ("envfile_line", "environment file")):
        raw = systemd_kv.get(key, "")
        val = raw.split("=", 1)[1] if key == "proc_env" and "=" in raw else _env_value(raw)
        # A value that still holds a $VARIABLE cannot be resolved here; fall through to the next source.
        if val.strip() and "$" not in val:
            return val.strip(), label
    return DEFAULT_SYSTEMD_SUPPORT_DIR, "package default"


def _inspect_candidates_cmd(paths: List[str]) -> str:
    """One shell round trip: per path, does it hold Plex data, how big is the DB, when was it last used."""
    lines = ["pm_ci() {",
             '  p="$2"; db="$p/Plug-in Support/Databases/com.plexapp.plugins.library.db"',
             '  if [ -d "$p" ]; then e=1; else e=0; fi',
             '  if [ -f "$p/Preferences.xml" ]; then pr=1; else pr=0; fi',
             '  if [ -f "$db" ]; then d=1; s=$(wc -c < "$db" 2>/dev/null | tr -d " "); '
             'm=$( (stat -c %Y "$db" || stat -f %m "$db") 2>/dev/null); else d=0; s=0; m=0; fi',
             '  r=$( (cd "$p" 2>/dev/null && pwd -P) || echo "$p")',
             '  printf "PMCAND|%s|%s|%s|%s|%s|%s|%s\\n" "$1" "$e" "$pr" "$d" "${s:-0}" "${m:-0}" "$r"',
             "}"]
    for i, pth in enumerate(paths):
        lines.append(f"pm_ci {i} {shlex.quote(pth)}")
    lines.append("true")
    return "\n".join(lines)


def _apply_inspection(candidates: List[Dict[str, Any]], output: str) -> List[Dict[str, Any]]:
    """Annotate, merge duplicates (same real path) and keep only real installs when there are any.

    Without usable inspection output the candidates are returned unchanged.
    """
    info: Dict[int, Dict[str, Any]] = {}
    for line in (output or "").splitlines():
        parts = line.strip().split("|", 7)
        if len(parts) != 8 or parts[0] != "PMCAND":
            continue
        try:
            info[int(parts[1])] = {
                "exists": parts[2] == "1", "has_preferences": parts[3] == "1", "has_database": parts[4] == "1",
                "db_size_bytes": int(parts[5] or 0), "last_used": int(parts[6] or 0), "real_path": parts[7],
            }
        except ValueError:
            continue
    if not info:
        return candidates
    annotated = []
    for i, c in enumerate(candidates):
        c = dict(c, **info.get(i, {}))
        c["has_data"] = bool(c.get("has_preferences") or c.get("has_database"))
        annotated.append(c)

    # Same directory reached through a symlink, or the service dir also found by the path scan: merge.
    # The first one wins (containers and the systemd service come before plain path matches), but it
    # inherits "running" from a duplicate.
    merged: List[Dict[str, Any]] = []
    by_real: Dict[str, Dict[str, Any]] = {}
    for c in annotated:
        key = c.get("real_path") or c.get("data_dir")
        if key in by_real:
            by_real[key]["running"] = bool(by_real[key].get("running") or c.get("running"))
            continue
        by_real[key] = c
        merged.append(c)

    with_data = [c for c in merged if c["has_data"]]
    if with_data:
        kept = with_data
    else:
        # Fresh host: offer one place where Plex would keep its data (an existing dir first).
        kept = sorted(merged, key=lambda c: not c.get("exists"))[:1]
    # Most likely first: real data, running, most recently used database.
    kept.sort(key=lambda c: (not c["has_data"], not c.get("running"), -(c.get("last_used") or 0)))
    return kept


def _parse_sections(raw: str) -> Dict[str, List[str]]:
    sections: Dict[str, List[str]] = {}
    current = ""
    for line in raw.splitlines():
        if line.startswith("===") and line.endswith("==="):
            current = line.strip("=")
            sections[current] = []
        elif current:
            sections[current].append(line)
    return sections


def _parse_kv(lines: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in lines:
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _du_bytes(client: SSHClient, path: str, os_type: str, sudo: bool) -> int:
    qpath = shlex.quote(path)
    if os_type == "darwin":
        res = client.run(f"du -sk {qpath} 2>/dev/null | awk '{{print $1}}'", sudo=sudo, timeout=60)
        val = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "0"
        try:
            return int(val) * 1024
        except ValueError:
            return 0
    res = client.run(f"(du -sb {qpath} 2>/dev/null || du -sk {qpath} 2>/dev/null | awk '{{print $1*1024}}') | awk '{{print $1}}'", sudo=sudo, timeout=60)
    val = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "0"
    try:
        return int(val)
    except ValueError:
        return 0


def _df_free_bytes(client: SSHClient, path: str, sudo: bool) -> int:
    """Get available disk space in bytes on path or nearest existing ancestor."""
    qpath = shlex.quote(path)
    cmd = (
        f"_p={qpath}; "
        f"while [ ! -e \"$_p\" ] && [ \"$_p\" != \"/\" ]; do _p=$(dirname \"$_p\"); done; "
        f"df -Pk \"$_p\" 2>/dev/null | awk 'NR==2 {{print $4 * 1024}}'"
    )
    res = client.run(cmd, sudo=sudo, timeout=15)
    val = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else "0"
    try:
        return int(val)
    except ValueError:
        return 0


def discover_plex(client: SSHClient, config: HostConfig, role: str = "source") -> PlexInstallation:
    """Discover Plex Media Server installation on a remote host via SSH."""
    inst = PlexInstallation()
    res = client.run(PROBE_SCRIPT, sudo=config.use_sudo, timeout=30, check=True)
    parsed = _parse_sections(res.stdout)

    meta = _parse_kv(parsed.get("META", []))
    tools_kv = _parse_kv(parsed.get("TOOLS", []))
    inst.tools = {k: v == "1" for k, v in tools_kv.items()}

    uname = meta.get("uname", "").lower()
    if meta.get("is_synology") == "1":
        inst.os_type = "synology"
    elif uname == "darwin":
        inst.os_type = "darwin"
    elif uname == "linux":
        inst.os_type = "linux"
    inst.os_name = meta.get("os_name", uname)
    inst.arch = meta.get("arch", "")

    systemd_kv = _parse_kv(parsed.get("SYSTEMD", []))
    syno_kv = _parse_kv(parsed.get("SYNOLOGY", []))
    proc_kv = _parse_kv(parsed.get("PROCESSES", []))
    plex_user_kv = _parse_kv(parsed.get("PLEXUSER", []))
    sqlite_bins = [l.strip() for l in parsed.get("PLEXSQLITE", []) if l.strip()]
    if sqlite_bins:
        inst.plex_sqlite_path = sqlite_bins[0]

    # Parse Docker/Podman containers
    containers: List[Dict[str, str]] = []
    for line in parsed.get("CONTAINERS", []):
        parts = line.split("\t")
        if len(parts) >= 5:
            containers.append({
                "runtime": parts[0],
                "name": parts[1],
                "image": parts[2],
                "state": parts[3],
                "config_mount": parts[4],
                "puid": parts[5] if len(parts) > 5 else "",
                "pgid": parts[6] if len(parts) > 6 else "",
            })

    # Build candidates list
    candidates: List[Dict[str, Any]] = []
    for c in containers:
        if c["config_mount"]:
            pms_dir = c["config_mount"].rstrip("/") + "/Library/Application Support/Plex Media Server"
            candidates.append({
                "install_type": c["runtime"],
                "container_name": c["name"],
                "container_runtime": c["runtime"],
                "data_dir": pms_dir,
                "running": c["state"].lower() == "running",
                "puid": c["puid"],
                "pgid": c["pgid"],
            })

    if systemd_kv.get("unit"):
        support_dir, support_src = systemd_support_dir(systemd_kv)
        sdir = support_dir.rstrip("/") + "/Plex Media Server"
        candidates.append({
            "install_type": "systemd",
            "service_name": systemd_kv["unit"],
            "data_dir": sdir,
            "data_dir_source": support_src,
            "running": systemd_kv.get("active") == "active",
        })

    for line in parsed.get("CANDIDATES", []):
        parts = line.split("|", 2)
        if len(parts) == 3 and parts[1] == "1":
            kind, _, path = parts
            if not any(cand.get("data_dir") == path for cand in candidates):
                candidates.append({
                    "install_type": "synology" if kind.startswith("synology") else kind,
                    "service_name": "PlexMediaServer" if kind.startswith("synology") else "",
                    "data_dir": path,
                    "running": proc_kv.get("macos_running") == "1" if kind == "macos" else proc_kv.get("pms_running") == "1",
                })

    if len(candidates) > 1:
        try:
            ires = client.run(_inspect_candidates_cmd([c["data_dir"] for c in candidates]),
                              sudo=config.use_sudo, timeout=30)
            candidates = _apply_inspection(candidates, ires.stdout)
        except Exception as exc:  # inspection is a nicety; never fail discovery over it
            inst.warnings.append(f"Could not inspect the candidate Plex folders: {exc}")
        if len(candidates) > 1:
            inst.warnings.append(
                f"{len(candidates)} folders with Plex data were found. The one in use (or else the most recently used) is preselected; "
                "pick another one below if that is not the server you want to migrate."
            )

    inst.candidates = candidates

    # Choose primary installation
    chosen: Optional[Dict[str, Any]] = None
    if config.docker_container_override:
        for c in candidates:
            if c.get("container_name") == config.docker_container_override:
                chosen = c
                break

    if chosen is None and config.plex_data_dir_override:
        # Match candidate if path matches, else create manual entry
        for c in candidates:
            if c.get("data_dir") == config.plex_data_dir_override:
                chosen = c
                break
        if chosen is None:
            chosen = {
                "install_type": "systemd" if systemd_kv.get("unit") else ("macos" if inst.os_type == "darwin" else "manual"),
                "service_name": systemd_kv.get("unit", ""),
                "data_dir": config.plex_data_dir_override,
                "running": proc_kv.get("pms_running") == "1" or proc_kv.get("macos_running") == "1",
            }

    if chosen is None and candidates:
        # Prefer running or existing container/systemd/macos/synology
        running_cands = [c for c in candidates if c.get("running")]
        chosen = running_cands[0] if running_cands else candidates[0]

    if chosen:
        inst.install_type = chosen.get("install_type", "unknown")
        inst.service_name = chosen.get("service_name", "")
        inst.container_name = chosen.get("container_name", "")
        inst.container_runtime = chosen.get("container_runtime", "")
        inst.data_dir = chosen.get("data_dir", "")
        inst.is_running = bool(chosen.get("running", False))
        if chosen.get("puid"):
            try:
                inst.plex_uid = int(chosen["puid"])
            except ValueError:
                pass
        if chosen.get("pgid"):
            try:
                inst.plex_gid = int(chosen["pgid"])
            except ValueError:
                pass
    else:
        # Fallback default data_dir suggestion for fresh target
        if inst.os_type == "darwin":
            inst.install_type = "macos"
            inst.data_dir = f"{meta.get('home', '').rstrip('/')}/Library/Application Support/Plex Media Server"
        elif inst.os_type == "synology":
            inst.install_type = "synology"
            inst.service_name = "PlexMediaServer"
            inst.data_dir = "/var/packages/PlexMediaServer/shares/PlexMediaServer/AppData/Plex Media Server"
        else:
            inst.install_type = "manual"
            inst.data_dir = "/var/lib/plexmediaserver/Library/Application Support/Plex Media Server"
        if role == "source":
            inst.warnings.append("No Plex Media Server installation auto-detected. Specify the Plex data directory manually.")
        else:
            inst.warnings.append("No existing Plex installation found on target; suggested default path will be created if needed.")

    # Synology service status check override
    if inst.install_type == "synology" and "synopkg_rc" in syno_kv:
        inst.is_running = syno_kv["synopkg_rc"] == "0"

    # Check data_dir existence, ownership, sizes, and free space
    if inst.data_dir:
        qdir = shlex.quote(inst.data_dir)
        stat_cmd = (
            f"if [ -d {qdir} ]; then "
            f"echo 'EXISTS=1'; "
            f"(stat -c '%u:%g:%U' {qdir} 2>/dev/null || stat -f '%u:%g:%Su' {qdir} 2>/dev/null) | sed 's/^/STAT=/'; "
            f"[ -f {qdir}/Preferences.xml ] && echo 'PREFS=1' || echo 'PREFS=0'; "
            f"[ -f {qdir}/'Plug-in Support/Databases/com.plexapp.plugins.library.db' ] && echo 'DB=1' || echo 'DB=0'; "
            f"else echo 'EXISTS=0'; fi"
        )
        sres = client.run(stat_cmd, sudo=config.use_sudo, timeout=15)
        skv = _parse_kv(sres.stdout.splitlines())
        inst.data_dir_exists = skv.get("EXISTS") == "1"
        inst.has_preferences_xml = skv.get("PREFS") == "1"
        inst.has_database = skv.get("DB") == "1"

        if skv.get("STAT"):
            sp = skv["STAT"].split(":")
            if len(sp) >= 2:
                try:
                    if inst.plex_uid is None:
                        inst.plex_uid = int(sp[0])
                    if inst.plex_gid is None:
                        inst.plex_gid = int(sp[1])
                except ValueError:
                    pass
            if len(sp) >= 3 and not inst.plex_user:
                inst.plex_user = sp[2]

        # Fallback UID/GID from plex user or ssh user
        if inst.plex_uid is None and plex_user_kv.get("uid"):
            try:
                inst.plex_uid = int(plex_user_kv["uid"])
                inst.plex_gid = int(plex_user_kv["gid"])
                inst.plex_user = "plex"
            except ValueError:
                pass
        if inst.plex_uid is None and meta.get("ssh_uid"):
            try:
                inst.plex_uid = int(meta["ssh_uid"])
                inst.plex_gid = int(meta["ssh_gid"])
                inst.plex_user = meta.get("ssh_user", "")
            except ValueError:
                pass

        inst.free_space_bytes = _df_free_bytes(client, inst.data_dir, sudo=config.use_sudo)

        if inst.data_dir_exists:
            inst.total_size_bytes = _du_bytes(client, inst.data_dir, inst.os_type, sudo=config.use_sudo)
            inst.cache_size_bytes = _du_bytes(client, f"{inst.data_dir}/Cache", inst.os_type, sudo=config.use_sudo)
            inst.logs_size_bytes = _du_bytes(client, f"{inst.data_dir}/Logs", inst.os_type, sudo=config.use_sudo)
            db_file = f"{inst.data_dir}/Plug-in Support/Databases/com.plexapp.plugins.library.db"
            if inst.has_database:
                inst.db_size_bytes = _du_bytes(client, db_file, inst.os_type, sudo=config.use_sudo)

            # Read Preferences.xml (and macOS plist if applicable)
            prefs_xml = ""
            if inst.has_preferences_xml:
                pres = client.run(f"cat {shlex.quote(inst.data_dir + '/Preferences.xml')}", sudo=config.use_sudo, timeout=15)
                if pres.returncode == 0:
                    prefs_xml = pres.stdout

            if inst.os_type == "darwin":
                plist_path = f"{meta.get('home', '').rstrip('/')}/Library/Preferences/com.plexapp.plexmediaserver.plist"
                plist_check = client.run(f"[ -f {shlex.quote(plist_path)} ] && plutil -convert xml1 -o - {shlex.quote(plist_path)}", sudo=config.use_sudo, timeout=15)
                if plist_check.returncode == 0 and plist_check.stdout.strip():
                    inst.has_macos_plist = True
                    try:
                        prefs_xml = merge_macos_plist_into_preferences(prefs_xml, plist_check.stdout.encode("utf-8"))
                    except Exception as exc:
                        inst.warnings.append(f"Could not parse macOS Plex plist: {exc}")

            if prefs_xml:
                try:
                    attrs = parse_preferences_xml(prefs_xml)
                    inst.server_name = attrs.get("FriendlyName", "")
                    inst.machine_identifier = attrs.get("MachineIdentifier", "")
                    inst.plex_account = attrs.get("PlexOnlineUsername", "")
                except Exception as exc:
                    inst.warnings.append(f"Could not parse Preferences.xml: {exc}")

            # Inspect library DB sections if python3 is available on remote
            if inst.has_database and inst.tools.get("python3"):
                db_res = client.run_python(
                    REMOTE_DB_INSPECT_SCRIPT,
                    args=[db_file],
                    sudo=config.use_sudo,
                    timeout=20,
                )
                if db_res.returncode == 0 and db_res.stdout.strip():
                    try:
                        db_info = json.loads(db_res.stdout.strip())
                        if db_info.get("error"):
                            inst.warnings.append(f"Library DB inspect warning: {db_info['error']}")
                        for sec in db_info.get("sections", []):
                            inst.library_sections.append(
                                LibrarySection(
                                    id=sec["id"],
                                    name=sec["name"],
                                    section_type=sec["section_type"],
                                    root_paths=sec.get("root_paths", []),
                                    item_count=sec.get("item_count", 0),
                                )
                            )
                    except Exception as exc:
                        inst.warnings.append(f"Failed parsing DB inspect output: {exc}")

    # Plex version (the target must not be older than the source; see checks.compare_versions)
    inst.plex_version = detect_plex_version(client, inst, sudo=config.use_sudo)

    return inst
