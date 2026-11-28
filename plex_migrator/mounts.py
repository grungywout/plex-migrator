"""Recreate the source's media mounts (NFS / SMB from /etc/fstab) on the target.

When the media is reachable at the same path on the target, the Plex database needs no path
remapping at all, which is the safest migration. This module:

1. plans: finds which mounts serve the Plex library folders on the source and classifies them
   (network mounts are portable; local disks are not; anything exotic is left to the user);
2. applies, only for mountpoints the user confirmed: installs the mount helper if missing, copies a
   SMB credentials file (never logged), does a test mount, verifies the library folders are there,
   then backs up /etc/fstab, appends the line with `nofail` (and `x-systemd.automount` on systemd),
   checks it with `findmnt --verify`, and mounts it from fstab. Any failure restores fstab.

Secrets (inline `password=` options, credentials file contents) never appear in plans, logs or
command lines: they travel over stdin only.
"""

from __future__ import annotations

import re
import shlex
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .checks import container_path_map, translate_path
from .models import PlexInstallation
from .ssh_client import SSHClient, SSHError

NETWORK_FS = {"nfs": "nfs", "nfs4": "nfs", "cifs": "cifs", "smb3": "cifs", "smbfs": "cifs"}
LOCAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "ntfs", "ntfs3", "exfat", "vfat", "hfsplus", "apfs", "f2fs", "jfs", "reiserfs"}
SECRET_OPTION_KEYS = ("password", "pass", "password2")
HELPER = {"nfs": ("mount.nfs", "nfs-common", "nfs-utils"), "cifs": ("mount.cifs", "cifs-utils", "cifs-utils")}


def unescape_mount_field(value: str) -> str:
    """fstab and /proc/mounts escape spaces etc. as octal: '\\040' -> ' '."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), value)


def escape_mount_field(value: str) -> str:
    return value.replace("\\", "\\134").replace(" ", "\\040").replace("\t", "\\011").replace("\n", "\\012")


def parse_mount_table(text: str) -> List[Dict[str, str]]:
    """Parse /etc/fstab or /proc/mounts content into dicts (spec, mountpoint, fstype, options)."""
    rows = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        rows.append({
            "spec": unescape_mount_field(parts[0]),
            "mountpoint": unescape_mount_field(parts[1]),
            "fstype": parts[2],
            "options": parts[3] if len(parts) > 3 else "defaults",
            "dump": parts[4] if len(parts) > 4 else "0",
            "pass": parts[5] if len(parts) > 5 else "0",
        })
    return rows


def split_options(options: str) -> List[Tuple[str, Optional[str]]]:
    out: List[Tuple[str, Optional[str]]] = []
    for opt in (options or "").split(","):
        if not opt:
            continue
        k, sep, v = opt.partition("=")
        out.append((k, v if sep else None))
    return out


def join_options(opts: List[Tuple[str, Optional[str]]]) -> str:
    return ",".join(k if v is None else f"{k}={v}" for k, v in opts)


def redact_options(options: str) -> str:
    return join_options([(k, "***" if (k in SECRET_OPTION_KEYS and v is not None) else v) for k, v in split_options(options)])


def mount_for_path(path: str, mounts: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """The mount with the longest mountpoint that contains path."""
    best = None
    for m in mounts:
        mp = m["mountpoint"].rstrip("/") or "/"
        if path == mp or mp == "/" or path.startswith(mp + "/"):
            if best is None or len(mp) > len(best["mountpoint"].rstrip("/") or "/"):
                best = m
    return best


def classify(spec: str, fstype: str) -> str:
    if fstype in NETWORK_FS:
        return NETWORK_FS[fstype]
    if fstype in LOCAL_FS or spec.startswith(("UUID=", "LABEL=", "PARTUUID=", "PARTLABEL=", "/dev/")):
        return "local"
    return "other"


@dataclass
class MountPlanItem:
    mountpoint: str
    spec: str
    fstype: str
    kind: str  # nfs | cifs | local | other
    options_display: str  # secrets redacted
    libraries: List[str] = field(default_factory=list)  # library folders as Plex sees them
    library_host_paths: List[str] = field(default_factory=list)  # same folders on the host (differs in Docker)
    in_source_fstab: bool = False
    portable: bool = False
    target_status: str = ""  # missing | already_mounted | conflict | in_target_fstab
    proposed_line: str = ""  # redacted fstab line for the target
    credentials_file: str = ""
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class _Secret:
    options: str  # full target options, may include an inline password
    credentials_file: str = ""


def _target_options(src_options: str, kind: str, dst: PlexInstallation, src: PlexInstallation, systemd: bool) -> str:
    opts = split_options(src_options)
    keys = {k for k, _ in opts}
    adjusted: List[Tuple[str, Optional[str]]] = []
    for k, v in opts:
        # uid=/gid= on CIFS decide who owns the files; follow the Plex user on the target.
        if kind == "cifs" and k == "uid" and v is not None and dst.plex_uid is not None and (src.plex_uid is None or v == str(src.plex_uid)):
            v = str(dst.plex_uid)
        if kind == "cifs" and k == "gid" and v is not None and dst.plex_gid is not None and (src.plex_gid is None or v == str(src.plex_gid)):
            v = str(dst.plex_gid)
        adjusted.append((k, v))
    if "defaults" in keys and len(adjusted) == 1:
        adjusted = []
    for extra in (["nofail", "_netdev"] + (["x-systemd.automount"] if systemd else [])):
        if extra not in keys:
            adjusted.append((extra, None))
    return join_options(adjusted) or "defaults"


def _fstab_line(spec: str, mountpoint: str, fstype: str, options: str) -> str:
    return f"{escape_mount_field(spec)} {escape_mount_field(mountpoint)} {fstype} {options} 0 0"


def _read(client: SSHClient, cmd: str, sudo: bool) -> str:
    try:
        return client.run(cmd, sudo=sudo, timeout=20).stdout
    except Exception:
        return ""


class MountPlanner:
    """Builds the plan; keeps secrets out of the returned dicts but available to apply()."""

    def __init__(self, src_client: SSHClient, src_inst: PlexInstallation, src_sudo: bool,
                 dst_client: SSHClient, dst_inst: PlexInstallation, dst_sudo: bool) -> None:
        self.src_client, self.src, self.src_sudo = src_client, src_inst, src_sudo
        self.dst_client, self.dst, self.dst_sudo = dst_client, dst_inst, dst_sudo
        self.items: List[MountPlanItem] = []
        self.warnings: List[str] = []
        self._secrets: Dict[str, _Secret] = {}
        self._target_systemd = False

    def plan(self) -> List[MountPlanItem]:
        roots: List[str] = []
        for sec in self.src.library_sections:
            for rp in sec.root_paths:
                if rp and rp not in roots:
                    roots.append(rp)
        if not roots:
            self.warnings.append("No library folders found on the source (inspect needs python3 on the source).")
            return []
        if self.src.os_type == "darwin":
            self.warnings.append("Source is macOS: mounts there use Finder/keychain, so recreate them on the target by hand.")
            return []

        pairs = container_path_map(self.src_client, self.src, self.src_sudo)
        host_roots = {rp: translate_path(rp, pairs) for rp in roots}
        src_mounts = parse_mount_table(_read(self.src_client, "cat /proc/mounts", self.src_sudo))
        src_fstab = parse_mount_table(_read(self.src_client, "cat /etc/fstab 2>/dev/null", self.src_sudo))
        dst_mounts = parse_mount_table(_read(self.dst_client, "cat /proc/mounts", self.dst_sudo))
        dst_fstab = parse_mount_table(_read(self.dst_client, "cat /etc/fstab 2>/dev/null", self.dst_sudo))
        self._target_systemd = bool(self.dst.tools.get("systemctl"))
        target_linux = self.dst.os_type == "linux"

        by_mp: Dict[str, MountPlanItem] = {}
        for rp, host_rp in host_roots.items():
            m = mount_for_path(host_rp, src_mounts)
            if m is None:
                continue
            mp = m["mountpoint"]
            if mp in by_mp:
                by_mp[mp].libraries.append(rp)
                by_mp[mp].library_host_paths.append(host_rp)
                continue
            fstab_row = next((r for r in src_fstab if r["mountpoint"].rstrip("/") == mp.rstrip("/")), None)
            row = fstab_row or m
            kind = classify(row["spec"], row["fstype"])
            item = MountPlanItem(
                mountpoint=mp, spec=row["spec"], fstype=row["fstype"], kind=kind,
                options_display=redact_options(row["options"]), libraries=[rp], library_host_paths=[host_rp],
                in_source_fstab=fstab_row is not None,
            )
            if mp == "/":
                item.kind = "local"
                item.notes.append("Library is on the source's system disk; copy the media or use a path mapping.")
            elif kind == "local":
                item.notes.append("Local disk: it is not in the target machine. Move the disk, copy the media, or use a path mapping.")
            elif kind == "other":
                item.notes.append(f"Filesystem '{row['fstype']}' (e.g. mergerfs or a FUSE mount) is not recreated automatically.")
            elif fstab_row is None:
                item.notes.append("Not in /etc/fstab on the source (autofs or a systemd mount unit?); set it up on the target by hand.")
            elif not target_linux:
                item.notes.append(f"Target is {self.dst.os_type}; add this mount there by hand.")
            else:
                item.portable = True
                for k, v in split_options(row["options"]):
                    if k in ("credentials", "cred") and v:
                        item.credentials_file = v
                if kind == "nfs":
                    item.notes.append("The NFS server must allow the target's IP address in its exports; the test mount checks this.")
                if self.dst.install_type in ("docker", "podman"):
                    item.notes.append(f"Also make sure the Plex container maps {mp} (same container path as on the source).")
                opts = _target_options(row["options"], kind, self.dst, self.src, self._target_systemd)
                self._secrets[mp] = _Secret(options=opts, credentials_file=item.credentials_file)
                item.proposed_line = _fstab_line(row["spec"], mp, row["fstype"], redact_options(opts))

            dst_mount = next((r for r in dst_mounts if r["mountpoint"].rstrip("/") == mp.rstrip("/")), None)
            dst_tab = next((r for r in dst_fstab if r["mountpoint"].rstrip("/") == mp.rstrip("/")), None)
            if dst_mount is not None:
                same = dst_mount["spec"].rstrip("/") == row["spec"].rstrip("/")
                item.target_status = "already_mounted" if same else "conflict"
                if not same:
                    item.portable = False
                    item.notes.append(f"Target already has something else mounted at {mp}: {dst_mount['spec']}.")
            elif dst_tab is not None:
                item.target_status = "in_target_fstab"
                item.notes.append("Target fstab already has an entry for this mountpoint; it will only be mounted, not added.")
            else:
                item.target_status = "missing"
            by_mp[mp] = item

        self.items = list(by_mp.values())
        return self.items

    # ---- apply -------------------------------------------------------------------------

    def apply(self, mountpoints: List[str], log: Callable[[str, str], None], dry_run: bool = False,
              on_problem: Optional[Callable[[str], Any]] = None) -> List[str]:
        """Recreate the confirmed mounts on the target. Returns the mountpoints that were set up.

        In a dry run, `on_problem` (if given) receives each problem instead of the first one being raised,
        so every mount is tested.
        """
        def problem(msg: str) -> None:
            if dry_run and on_problem is not None:
                on_problem(msg)
            else:
                raise SSHError(msg)
        if not self.items:
            self.plan()
        wanted = [mp.rstrip("/") or "/" for mp in mountpoints]
        chosen: List[MountPlanItem] = []
        for mp in wanted:
            item = next((i for i in self.items if (i.mountpoint.rstrip("/") or "/") == mp), None)
            if item is None:
                problem(f"Mount {mp} was confirmed but is not used by any Plex library on the source.")
                continue
            if not item.portable:
                problem(f"Mount {mp} cannot be recreated automatically: {' '.join(item.notes)}")
                continue
            chosen.append(item)
        done: List[str] = []
        for item in chosen:
            if item.target_status == "already_mounted":
                log(f"Mount {item.mountpoint} is already present on the target.", "info")
                done.append(item.mountpoint)
                continue
            if dry_run:
                try:
                    self._dry_test_mount(item, log)
                except SSHError as exc:
                    problem(str(exc))
                    continue
                log(f"[DRY RUN] Would add to target /etc/fstab and mount: {item.proposed_line}", "info")
                continue
            self._apply_one(item, log)
            done.append(item.mountpoint)
        return done

    def _run(self, cmd: str, check: bool = True, stdin_data: Optional[str] = None, timeout: int = 60):
        return self.dst_client.run(cmd, sudo=self.dst_sudo, timeout=timeout, check=check, stdin_data=stdin_data)

    def _ensure_helper(self, kind: str, log: Callable[[str, str], None]) -> None:
        binary, deb_pkg, rpm_pkg = HELPER[kind]
        if self._run(f"command -v {binary} >/dev/null 2>&1 || [ -x /sbin/{binary} ] || [ -x /usr/sbin/{binary} ]", check=False).returncode == 0:
            return
        log(f"Installing {deb_pkg} on the target for {kind.upper()} mounts...", "info")
        install = (
            f"if command -v apt-get >/dev/null 2>&1; then DEBIAN_FRONTEND=noninteractive apt-get install -y {deb_pkg}; "
            f"elif command -v dnf >/dev/null 2>&1; then dnf install -y {rpm_pkg}; "
            f"elif command -v yum >/dev/null 2>&1; then yum install -y {rpm_pkg}; "
            f"elif command -v pacman >/dev/null 2>&1; then pacman -S --noconfirm {rpm_pkg}; "
            f"elif command -v apk >/dev/null 2>&1; then apk add {rpm_pkg}; "
            f"else echo 'no supported package manager' >&2; exit 1; fi"
        )
        res = self._run(install, check=False, timeout=600)
        if res.returncode != 0:
            raise SSHError(f"Could not install {deb_pkg} on the target: {(res.stderr or res.stdout).strip()[-300:]}")

    def _copy_credentials(self, path: str, log: Callable[[str, str], None]) -> None:
        q = shlex.quote(path)
        if self._run(f"[ -f {q} ]", check=False).returncode == 0:
            log(f"Credentials file {path} already exists on the target; leaving it as is.", "info")
            return
        res = self.src_client.run(f"cat {q}", sudo=self.src_sudo, timeout=20)
        if res.returncode != 0 or not res.stdout.strip():
            raise SSHError(f"Could not read the SMB credentials file {path} on the source.")
        parent = shlex.quote(path.rsplit("/", 1)[0] or "/")
        tmp = shlex.quote(path + ".pm_tmp")
        # Contents go over stdin only, never into a command line or log.
        self._run(f"umask 077 && mkdir -p {parent} && cat > {tmp} && chmod 600 {tmp} && mv {tmp} {q}",
                  stdin_data=res.stdout)
        log(f"Copied SMB credentials file to {path} on the target (mode 600).", "info")

    def _dry_test_mount(self, item: MountPlanItem, log: Callable[[str, str], None]) -> None:
        """Dry run: mount read-only in a temporary folder, check the library folders, unmount. Saves nothing.

        This is what tells you, before any downtime, whether the NFS server allows the target's IP.
        Nothing is installed: without the mount helper the test is skipped with a note.
        """
        binary = HELPER[item.kind][0]
        if self._run(f"command -v {binary} >/dev/null 2>&1 || [ -x /sbin/{binary} ] || [ -x /usr/sbin/{binary} ]",
                     check=False).returncode != 0:
            log(f"[DRY RUN] {binary} is not installed on the target, so {item.mountpoint} could not be test-mounted; "
                f"the real run installs {HELPER[item.kind][1]} first.", "warn")
            return
        secret = self._secrets[item.mountpoint]
        if secret.credentials_file and self._run(f"[ -f {shlex.quote(secret.credentials_file)} ]", check=False).returncode != 0:
            log(f"[DRY RUN] Credentials file {secret.credentials_file} is not on the target yet, so {item.mountpoint} "
                "was not test-mounted; the real run copies it first.", "warn")
            return
        opts = [(k, v) for k, v in split_options(secret.options)
                if not k.startswith("x-systemd.") and k not in ("nofail", "_netdev", "noauto", "rw", "ro")]
        test_opts = join_options([("ro", None)] + opts)
        rels = []
        for lib_host in item.library_host_paths:
            rel = lib_host[len(item.mountpoint.rstrip("/")):] if lib_host.startswith(item.mountpoint.rstrip("/")) else ""
            rels.append(rel)
        checks = " ".join(f"[ -d \"$t\"{shlex.quote(r)} ] || echo \"MISSING:{r}\";" for r in rels)
        res = self._run(
            "t=$(mktemp -d /tmp/pm-testmount.XXXXXX) || exit 1; IFS= read -r o; "
            f"if mount -t {shlex.quote(item.fstype)} -o \"$o\" {shlex.quote(item.spec)} \"$t\"; then "
            f"{checks} umount \"$t\"; rc=0; else rc=1; fi; rmdir \"$t\" 2>/dev/null; exit $rc",
            check=False, stdin_data=test_opts + "\n", timeout=90,
        )
        if res.returncode != 0:
            hint = " Check that the NFS export allows the target's IP address." if item.kind == "nfs" else \
                " Check the share name and credentials." if item.kind == "cifs" else ""
            raise SSHError(f"Test mount of {item.spec} from the target failed: "
                           f"{(res.stderr or res.stdout).strip()[-300:]}.{hint}")
        missing = [l.split(":", 1)[1] or "/" for l in res.stdout.splitlines() if l.startswith("MISSING:")]
        if missing:
            raise SSHError(f"Test mount of {item.spec} worked, but these library folders are not on it: "
                           + ", ".join(item.mountpoint.rstrip("/") + m for m in missing))
        log(f"[DRY RUN] Test mount of {item.spec} from the target succeeded (read-only, temporary).", "info")

    def _apply_one(self, item: MountPlanItem, log: Callable[[str, str], None]) -> None:
        secret = self._secrets[item.mountpoint]
        mp = item.mountpoint
        qmp = shlex.quote(mp)
        log(f"Setting up {item.kind.upper()} mount {mp} on the target...", "info")
        self._ensure_helper(item.kind, log)
        if secret.credentials_file:
            self._copy_credentials(secret.credentials_file, log)
        self._run(f"mkdir -p {qmp}")
        if self._run(f"mountpoint -q {qmp}", check=False).returncode == 0:
            raise SSHError(f"{mp} is already a mountpoint on the target; not touching it.")

        # 1. Test mount with the options read from stdin, so an inline password never hits argv/logs.
        test_opts = join_options([(k, v) for k, v in split_options(secret.options)
                                  if not k.startswith("x-systemd.") and k not in ("nofail", "_netdev", "noauto")])
        test = self._run(
            f"IFS= read -r o; mount -t {shlex.quote(item.fstype)} -o \"$o\" {shlex.quote(item.spec)} {qmp}",
            check=False, stdin_data=test_opts + "\n", timeout=90,
        )
        if test.returncode != 0:
            hint = " Check that the NFS export allows the target's IP address." if item.kind == "nfs" else \
                " Check the share name and credentials." if item.kind == "cifs" else ""
            raise SSHError(f"Test mount of {item.spec} on {mp} failed: {(test.stderr or test.stdout).strip()[-300:]}.{hint}")
        try:
            missing = []
            for lib_host in item.library_host_paths:
                if self._run(f"[ -d {shlex.quote(lib_host)} ]", check=False).returncode != 0:
                    missing.append(lib_host)
            if missing:
                raise SSHError(f"Test mount of {mp} worked, but these library folders are not on it: {', '.join(missing)}")
        finally:
            self._run(f"umount {qmp}", check=False)
        log(f"Test mount of {mp} succeeded.", "info")

        # 2. fstab: back up, validate the new line on its own, append, mount from fstab.
        if item.target_status != "in_target_fstab":
            ts = time.strftime("%Y%m%d-%H%M%S")
            backup = f"/etc/fstab.pm-backup-{ts}"
            self._run(f"cp -p /etc/fstab {shlex.quote(backup)}")
            line = _fstab_line(item.spec, mp, item.fstype, secret.options)
            check_tab = self._run(
                "t=$(mktemp) && cat > \"$t\" && "
                "if command -v findmnt >/dev/null 2>&1; then findmnt --verify --tab-file \"$t\"; rc=$?; else rc=0; fi; "
                "rm -f \"$t\"; exit $rc",
                check=False, stdin_data=line + "\n",
            )
            if check_tab.returncode != 0:
                raise SSHError(f"findmnt rejected the new fstab line for {mp}: {(check_tab.stdout + check_tab.stderr).strip()[-300:]}")
            self._run("cat >> /etc/fstab", stdin_data=f"# added by plex-migrator {ts}\n{line}\n")
            log(f"Added {mp} to target /etc/fstab (backup: {backup}).", "info")
            if self._target_systemd:
                self._run("systemctl daemon-reload", check=False)
            mounted = self._run(f"mount {qmp}", check=False, timeout=90)
            if mounted.returncode != 0:
                self._run(f"cp -p {shlex.quote(backup)} /etc/fstab", check=False)
                if self._target_systemd:
                    self._run("systemctl daemon-reload", check=False)
                raise SSHError(f"Mounting {mp} from fstab failed, fstab restored: {(mounted.stderr or mounted.stdout).strip()[-300:]}")
        else:
            mounted = self._run(f"mount {qmp}", check=False, timeout=90)
            if mounted.returncode != 0:
                raise SSHError(f"Mounting {mp} from the existing target fstab entry failed: {(mounted.stderr or mounted.stdout).strip()[-300:]}")
        if self._run(f"ls -A {qmp} >/dev/null", check=False, timeout=60).returncode != 0:
            raise SSHError(f"{mp} is mounted on the target but cannot be listed.")
        log(f"Mounted {mp} on the target.", "success")


def plan_to_dict(planner: MountPlanner) -> Dict[str, Any]:
    return {"mounts": [i.to_dict() for i in planner.items], "warnings": list(planner.warnings)}
