"""OpenSSH client wrapper with ControlMaster multiplexing, askpass, and streaming pipes."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .models import HostConfig


@dataclass
class CommandResult:
    """Result of a remote SSH command execution."""

    returncode: int
    stdout: str
    stderr: str
    command: str


class SSHError(RuntimeError):
    """Raised when an SSH operation fails."""


# Remote wrapper for sudo with a password. It reads the password from the first
# line of stdin (`read` takes one byte at a time from a pipe, so nothing after
# that line is consumed), stores it in a private temp dir with an askpass helper,
# and runs `sudo -A`. The temp dir is removed when the wrapper exits.
SUDO_STDIN_ASKPASS_TEMPLATE = (
    'd=$(mktemp -d /tmp/pm_sap.XXXXXX) || exit 125; '
    'trap \'rm -rf "$d"\' EXIT; '
    'trap \'exit 130\' HUP INT TERM; '
    'umask 077; '
    'IFS= read -r p || exit 125; '
    'printf "%s\\n" "$p" > "$d/pw"; p=; '
    'printf "#!/bin/sh\\ncat %s/pw\\n" "$d" > "$d/ap"; '
    'chmod 700 "$d/ap"; '
    'SUDO_ASKPASS="$d/ap" sudo -A -p "" sh -c {cmd}; '
    'rc=$?; exit $rc'
)


def pipefail_command(stages: List[str]) -> str:
    """Join shell commands into a pipeline that fails if ANY stage fails.

    A plain `a | b` in POSIX sh only reports the exit code of `b`, so a `tar`
    that dies halfway through `tar | zstd` would go unnoticed. Each earlier stage
    writes its exit code to a private temp dir; the last stage is checked first
    (earlier stages often die of SIGPIPE as a consequence). The result is wrapped
    in `sh -c` so it also works when the remote login shell is not POSIX.
    """
    if not stages:
        raise ValueError("pipefail_command needs at least one stage")
    if len(stages) == 1:
        return stages[0]
    parts = [f"{{ ( {st}\n ); echo $? > \"$_pm_s/{i}\"; }}" for i, st in enumerate(stages[:-1])]
    parts.append(stages[-1])
    checks = " ".join(str(i) for i in range(len(stages) - 1))
    script = (
        "_pm_s=$(mktemp -d /tmp/pm_pipe.XXXXXX) || exit 125\n"
        + " | ".join(parts) + "\n"
        "_pm_rc=$?\n"
        "if [ \"$_pm_rc\" != 0 ]; then rm -rf \"$_pm_s\"; exit \"$_pm_rc\"; fi\n"
        f"for _pm_i in {checks}; do\n"
        "  _pm_c=$(cat \"$_pm_s/$_pm_i\" 2>/dev/null || echo 125)\n"
        "  if [ \"$_pm_c\" != 0 ]; then\n"
        "    echo \"plex-migrator: pipeline stage $_pm_i failed (exit $_pm_c)\" >&2\n"
        "    rm -rf \"$_pm_s\"; exit \"$_pm_c\"\n"
        "  fi\n"
        "done\n"
        "rm -rf \"$_pm_s\"; exit 0"
    )
    return f"sh -c {shlex.quote(script)}"


def tag_command(command: str, tag: str) -> str:
    """Run command under `sh -c` with $0 set to tag, so its process tree can be found again remotely."""
    return f"sh -c {shlex.quote(command)} {shlex.quote(tag)}"


def kill_tagged_script(tag: str) -> str:
    """Kill every process tree started with tag_command(..., tag). Portable (pgrep -P on Linux and macOS)."""
    # "[x]" trick: the pattern must not match this cleanup shell's own command line.
    pattern = shlex.quote(f"[{tag[0]}]{tag[1:]}")
    return (
        'kt() { for c in $(pgrep -P "$1" 2>/dev/null); do kt "$c"; done; kill -TERM "$1" 2>/dev/null; }; '
        f"for p in $(pgrep -f {pattern} 2>/dev/null); do kt \"$p\"; done; "
        "sleep 1; "
        f"for p in $(pgrep -f {pattern} 2>/dev/null); do kill -KILL \"$p\" 2>/dev/null; done; true"
    )


def parse_ssh_config_hosts(config_path: Optional[Path] = None) -> List[Dict[str, str]]:
    """Parse ~/.ssh/config to extract non-wildcard host aliases for UI suggestions."""
    path = config_path or (Path.home() / ".ssh" / "config")
    if not path.is_file():
        return []

    hosts: List[Dict[str, str]] = []
    current: Optional[Dict[str, str]] = None

    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s+(.+)$", line)
        if not match:
            continue
        key = match.group(1).lower()
        val = match.group(2).strip()

        if key == "host":
            if current and current.get("alias"):
                hosts.append(current)
            aliases = [a for a in val.split() if "*" not in a and "?" not in a and not a.startswith("!")]
            if aliases:
                current = {"alias": aliases[0], "hostname": "", "user": "", "port": "22"}
            else:
                current = None
        elif current is not None:
            if key == "hostname":
                current["hostname"] = val
            elif key == "user":
                current["user"] = val
            elif key == "port":
                current["port"] = val

    if current and current.get("alias"):
        hosts.append(current)

    return hosts


class SSHClient:
    """Manages SSH execution against a single HostConfig with optional ControlMaster."""

    def __init__(self, config: HostConfig, connect_timeout: int = 12) -> None:
        self.config = config
        self.connect_timeout = connect_timeout
        self._tmp_dir = tempfile.mkdtemp(prefix="pm-", dir="/tmp")
        os.chmod(self._tmp_dir, 0o700)
        self._control_path = os.path.join(self._tmp_dir, "ctrl.sock")
        self._askpass_path = os.path.join(self._tmp_dir, "askpass.sh")
        self._has_askpass = False
        self._lock = threading.Lock()
        self._closed = False
        self._sudo_nopasswd: Optional[bool] = None
        self._prepare_askpass()

    def _prepare_askpass(self) -> None:
        if self.config.password:
            fd = os.open(self._askpass_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
            try:
                os.write(fd, b'#!/bin/sh\nprintf "%s\\n" "$PLEX_MIGRATOR_SSH_PW"\n')
            finally:
                os.close(fd)
            os.chmod(self._askpass_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            self._has_askpass = True

    def _build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        if self._has_askpass:
            env["SSH_ASKPASS"] = self._askpass_path
            env["SSH_ASKPASS_REQUIRE"] = "force"
            env["DISPLAY"] = env.get("DISPLAY") or "plex-migrator:0"
            env["PLEX_MIGRATOR_SSH_PW"] = self.config.password
        elif self.config.auth_method == "key":
            env.pop("SSH_ASKPASS", None)
        return env

    def target_spec(self) -> str:
        """Return user@host or host if user is omitted (e.g. ~/.ssh/config alias)."""
        if self.config.user:
            return f"{self.config.user}@{self.config.host}"
        return self.config.host

    def base_ssh_args(self, use_control_master: bool = True, forward_agent: bool = False) -> List[str]:
        """Build base ssh CLI arguments."""
        args = [
            "ssh",
            "-o", f"ConnectTimeout={self.connect_timeout}",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
        ]
        if self.config.port and self.config.port != 22:
            args.extend(["-p", str(self.config.port)])
        if self.config.key_path:
            expanded = os.path.expanduser(self.config.key_path)
            args.extend(["-i", expanded, "-o", "IdentitiesOnly=yes"])
        if self.config.auth_method == "password":
            args.extend(["-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password,keyboard-interactive"])
        elif self.config.auth_method in ("key", "agent"):
            args.extend(["-o", "BatchMode=yes"])
        elif not self._has_askpass:
            args.extend(["-o", "BatchMode=yes"])

        if forward_agent:
            args.append("-A")

        if use_control_master:
            args.extend([
                "-o", "ControlMaster=auto",
                "-o", f"ControlPath={self._control_path}",
                "-o", "ControlPersist=180",
            ])
        return args

    def resolved_endpoint(self) -> Tuple[str, str, int]:
        """(user, hostname, port) as OpenSSH would use them, resolving ~/.ssh/config aliases.

        Needed when another machine has to reach this host: it does not know our aliases.
        """
        args = ["ssh", "-G"]
        if self.config.port and self.config.port != 22:
            args += ["-p", str(self.config.port)]
        if self.config.user:
            args += ["-l", self.config.user]
        args.append(self.config.host)
        user, host, port = self.config.user, self.config.host, int(self.config.port or 22)
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=10)
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    key, _, val = line.partition(" ")
                    if key == "hostname" and val:
                        host = val.strip()
                    elif key == "port" and val.strip().isdigit():
                        port = int(val.strip())
                    elif key == "user" and val:
                        user = val.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return user, host, port

    def test_connection(self) -> CommandResult:
        """Verify SSH connectivity and warm up the ControlMaster socket."""
        return self.run("printf 'PLEX_MIGRATOR_OK:%s:%s\n' \"$(id -un)\" \"$(uname -s)\"", timeout=20)

    def _effective_sudo_password(self) -> str:
        return self.config.sudo_password or self.config.password

    def _sudo_is_passwordless(self) -> bool:
        """Check once whether `sudo -n` works on the remote host, and cache the answer."""
        if self._sudo_nopasswd is None:
            try:
                res = self.run("sudo -n true", sudo=False, timeout=15)
                self._sudo_nopasswd = res.returncode == 0
            except SSHError:
                self._sudo_nopasswd = False
        return self._sudo_nopasswd

    def wrap_sudo(self, command: str) -> Tuple[str, Optional[str]]:
        """Wrap a shell command for sudo if use_sudo is enabled.

        Returns (wrapped_command, stdin_prefix). When a sudo password is needed,
        stdin_prefix is the password plus a newline: the remote wrapper reads that
        first line into a private askpass file and runs `sudo -A`, so the rest of
        stdin reaches the command untouched and the password never appears on a
        command line or in the process list.
        """
        if not self.config.use_sudo:
            return command, None
        quoted = shlex.quote(command)
        pw = self._effective_sudo_password()
        if not pw or self._sudo_is_passwordless():
            return f"sudo -n sh -c {quoted}", None
        if "\n" in pw or "\r" in pw:
            raise SSHError("Sudo password may not contain a newline")
        return f"sh -c {shlex.quote(SUDO_STDIN_ASKPASS_TEMPLATE.format(cmd=quoted))}", pw + "\n"

    def run(
        self,
        command: str,
        sudo: bool = False,
        timeout: Optional[int] = 60,
        stdin_data: Optional[str] = None,
        check: bool = False,
    ) -> CommandResult:
        """Run a remote shell command via SSH."""
        if self._closed:
            raise SSHError("SSHClient is closed")

        remote_cmd = command
        sudo_prefix: Optional[str] = None
        if sudo and self.config.use_sudo:
            remote_cmd, sudo_prefix = self.wrap_sudo(command)

        full_stdin = (sudo_prefix or "") + (stdin_data or "") if (sudo_prefix or stdin_data is not None) else None

        cmd = self.base_ssh_args() + [self.target_spec(), remote_cmd]
        with self._lock:
            try:
                proc = subprocess.run(
                    cmd,
                    input=full_stdin,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=self._build_env(),
                    # Own session: a Ctrl+C in the terminal must not kill the ssh calls our rollback relies on.
                    start_new_session=True,
                )
            except subprocess.TimeoutExpired as exc:
                raise SSHError(f"SSH command timed out after {timeout}s on {self.config.host}") from exc
            except OSError as exc:
                raise SSHError(f"Failed to execute ssh: {exc}") from exc

        res = CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            command=command,
        )
        if check and res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            raise SSHError(f"Remote command failed on {self.config.host} (exit {res.returncode}): {err}")
        return res

    def run_cancellable(
        self,
        command: str,
        sudo: bool = False,
        cancel_event: Optional[threading.Event] = None,
        check: bool = True,
        poll_interval: float = 0.5,
    ) -> CommandResult:
        """Like run(timeout=None), but returns promptly when cancel_event is set (or on Ctrl+C).

        Only the local ssh process is killed here; tag the remote command with tag_command() and run
        kill_tagged_script() to stop what it started on the host.
        """
        if self._closed:
            raise SSHError("SSHClient is closed")
        remote_cmd, prefix = (self.wrap_sudo(command) if (sudo and self.config.use_sudo) else (command, None))
        proc = subprocess.Popen(
            self.base_ssh_args() + [self.target_spec(), remote_cmd],
            stdin=subprocess.PIPE if prefix else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._build_env(),
            start_new_session=True,
        )
        out: Dict[str, str] = {}

        def _communicate() -> None:
            o, e = proc.communicate(prefix)
            out["stdout"], out["stderr"] = o or "", e or ""

        reader = threading.Thread(target=_communicate, daemon=True)
        reader.start()
        try:
            while reader.is_alive():
                reader.join(poll_interval)
                if cancel_event is not None and cancel_event.is_set():
                    raise SSHError("Migration cancelled by user")
        except BaseException:
            proc.kill()
            reader.join(5)
            raise
        res = CommandResult(proc.returncode, out.get("stdout", ""), out.get("stderr", ""), command)
        if check and res.returncode != 0:
            err = (res.stderr or res.stdout).strip()
            raise SSHError(f"Remote command failed on {self.config.host} (exit {res.returncode}): {err[-1000:]}")
        return res

    def run_python(self, script: str, args: Optional[List[str]] = None, sudo: bool = False, timeout: int = 60) -> CommandResult:
        """Execute a Python 3 snippet on the remote host without shell quoting issues."""
        quoted_args = " ".join(shlex.quote(a) for a in (args or []))
        cmd = f"command -v python3 >/dev/null 2>&1 && python3 - {quoted_args} || python - {quoted_args}"
        return self.run(cmd, sudo=sudo, timeout=timeout, stdin_data=script)

    def copy_to_local(self, remote_path: str, local_path: str, sudo: bool = False) -> None:
        """Download a remote file to local_path (supports sudo via cat)."""
        if sudo and self.config.use_sudo:
            res = self.run(f"base64 < {shlex.quote(remote_path)}", sudo=True, timeout=120, check=True)
            import base64
            Path(local_path).write_bytes(base64.b64decode(res.stdout))
            return

        cmd = ["scp", "-q", "-o", "StrictHostKeyChecking=accept-new", "-o", f"ControlPath={self._control_path}"]
        if self.config.port and self.config.port != 22:
            cmd.extend(["-P", str(self.config.port)])
        if self.config.key_path:
            cmd.extend(["-i", os.path.expanduser(self.config.key_path)])
        cmd.extend([f"{self.target_spec()}:{remote_path}", local_path])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=self._build_env())
        if proc.returncode != 0:
            raise SSHError(f"scp download failed: {proc.stderr.strip()}")

    def copy_from_local(self, local_path: str, remote_path: str, sudo: bool = False) -> None:
        """Upload a local file to remote_path (supports sudo via base64)."""
        if sudo and self.config.use_sudo:
            import base64
            encoded = base64.b64encode(Path(local_path).read_bytes()).decode("ascii")
            self.run(f"base64 -d > {shlex.quote(remote_path)}", sudo=True, timeout=120, stdin_data=encoded, check=True)
            return

        cmd = ["scp", "-q", "-o", "StrictHostKeyChecking=accept-new", "-o", f"ControlPath={self._control_path}"]
        if self.config.port and self.config.port != 22:
            cmd.extend(["-P", str(self.config.port)])
        if self.config.key_path:
            cmd.extend(["-i", os.path.expanduser(self.config.key_path)])
        cmd.extend([local_path, f"{self.target_spec()}:{remote_path}"])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=self._build_env())
        if proc.returncode != 0:
            raise SSHError(f"scp upload failed: {proc.stderr.strip()}")

    def popen_stream(self, command: str, sudo: bool = False, mode: str = "stdout") -> subprocess.Popen:
        """Launch a remote SSH process for binary streaming (tar pipes).

        A sudo password is sent as the first stdin line (see wrap_sudo); the rest of stdin is the stream.
        """
        if self._closed:
            raise SSHError("SSHClient is closed")

        remote_cmd = command
        sudo_prefix: Optional[str] = None
        if sudo and self.config.use_sudo:
            remote_cmd, sudo_prefix = self.wrap_sudo(command)

        cmd = self.base_ssh_args() + [self.target_spec(), remote_cmd]
        need_stdin = mode == "stdin" or sudo_prefix is not None
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if need_stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._build_env(),
            bufsize=256 * 1024,
            start_new_session=True,
        )
        if sudo_prefix is not None:
            assert proc.stdin is not None
            proc.stdin.write(sudo_prefix.encode("utf-8"))
            proc.stdin.flush()
            if mode != "stdin":
                proc.stdin.close()
        return proc

    def close(self) -> None:
        """Close the ControlMaster socket and clean temporary files."""
        if self._closed:
            return
        self._closed = True
        try:
            if os.path.exists(self._control_path):
                subprocess.run(
                    ["ssh", "-O", "exit", "-o", f"ControlPath={self._control_path}", self.target_spec()],
                    capture_output=True,
                    timeout=5,
                )
        except Exception:
            pass
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def __enter__(self) -> SSHClient:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def stream_pipe_transfer(
    source_client: SSHClient,
    source_cmd: str,
    target_client: SSHClient,
    target_cmd: str,
    source_sudo: bool = False,
    target_sudo: bool = False,
    on_progress: Optional[Callable[[int, float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> int:
    """Stream binary output from source_cmd directly to target_cmd stdin via local memory.

    Returns total bytes transferred. Does not buffer data on local disk.
    """
    src_proc = source_client.popen_stream(source_cmd, sudo=source_sudo, mode="stdout")
    dst_proc = target_client.popen_stream(target_cmd, sudo=target_sudo, mode="stdin")

    total_bytes = 0
    started = time.monotonic()
    last_report = started
    chunk_size = 256 * 1024

    try:
        assert src_proc.stdout is not None
        assert dst_proc.stdin is not None
        while True:
            if cancel_event and cancel_event.is_set():
                raise SSHError("Migration cancelled by user")
            chunk = src_proc.stdout.read(chunk_size)
            if not chunk:
                break
            dst_proc.stdin.write(chunk)
            total_bytes += len(chunk)
            now = time.monotonic()
            if on_progress and (now - last_report >= 0.4):
                elapsed = max(now - started, 0.001)
                on_progress(total_bytes, total_bytes / elapsed)
                last_report = now

        dst_proc.stdin.close()
        src_proc.stdout.close()
    except BaseException:  # includes Ctrl+C: never leave the ssh pipes running
        src_proc.kill()
        dst_proc.kill()
        src_proc.wait()
        dst_proc.wait()
        raise

    src_rc = src_proc.wait()
    dst_rc = dst_proc.wait()
    src_err = (src_proc.stderr.read() if src_proc.stderr else b"").decode("utf-8", errors="replace").strip()
    dst_err = (dst_proc.stderr.read() if dst_proc.stderr else b"").decode("utf-8", errors="replace").strip()

    if src_rc != 0:
        raise SSHError(f"Source stream failed (exit {src_rc}): {src_err}")
    if dst_rc != 0:
        raise SSHError(f"Target stream failed (exit {dst_rc}): {dst_err}")

    if on_progress:
        elapsed = max(time.monotonic() - started, 0.001)
        on_progress(total_bytes, total_bytes / elapsed)

    return total_bytes
