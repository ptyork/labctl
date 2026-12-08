"""Running commands locally or on nodes over the system ssh.

Each node's ssh alias is its node name; port, keys and so on come from ~/.ssh/config. The user
does too, unless the lab config gives the node one (``ssh_user`` in ``node.toml``, via
``set_ssh_users``), which wins (``ssh -l``). Where OpenSSH supports it (not native Windows),
connections are shared: the first call to a node opens a master connection and later calls reuse it.

Every call runs in batch mode: nothing ever prompts. A node whose batch login is refused (it wants
a password or 2FA, or the key has a passphrase and no agent holds it) gets, in a terminal, its
master opened with ssh's own prompts, once per run; the call is then made again through it. That
master stays open for the run (up to LOGIN_PERSIST idle), so a run that waits at a question does
not lose it. Nothing is stored: the master closes with the run (``close_all``).
"""

from __future__ import annotations

import fnmatch
import glob
import logging
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Seconds ssh waits for a node to answer.
CONNECT_TIMEOUT = 10
# Keepalive probe cadence so a dropped link fails in ~90s instead of hanging indefinitely.
SERVER_ALIVE_INTERVAL = 30
SERVER_ALIVE_COUNT_MAX = 3
# Shared connections: per-process socket path so concurrent labctl runs cannot close each other's
# masters, and how long one outlives its last use (seconds).
CONTROL_PATH = f"~/.ssh/labctl-{os.getpid()}-%C"
CONTROL_PERSIST = 120
# A master opened with a prompt: kept while the run lasts (closed by close_all), at most this
# long idle should the run end without closing it.
LOGIN_PERSIST = "1h"

# Starts a section line in a script's output: "@@LABCTL@@ <section name>".
MARK = "@@LABCTL@@"


def sections(output: str) -> dict[str, list[str]]:
    """A script's output split into its MARK sections (lines before the first are dropped)."""
    found: dict[str, list[str]] = {}
    current: list[str] = []
    for line in output.splitlines():
        if line.startswith(MARK + " "):
            current = []
            found[line[len(MARK) + 1 :]] = current
        else:
            current.append(line)
    return found


class RemoteError(Exception):
    pass


class Unreachable(RemoteError):
    pass


@dataclass(frozen=True)
class Result:
    stdout: str
    stderr: str
    code: int


def execute(
    args: Sequence[str],
    cwd: str,
    remote: Remote | None = None,
    env: Mapping[str, str] | None = None,
) -> Result:
    """Run a command in ``cwd``: locally, or on the node when ``remote`` is given.

    ``env`` replaces the environment of a local command (a remote one gets the node's).
    A command that cannot start (no such program, no such directory) is exit status 127.
    """
    if remote is not None:
        return remote.execute(args, cwd)
    logger.debug("local (in %s): %s", cwd, shlex.join(args))
    try:
        proc = subprocess.run(
            list(args),
            cwd=cwd,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
        )
    except (FileNotFoundError, NotADirectoryError) as exc:
        return Result("", str(exc), 127)
    _log_failure("local", proc.returncode, proc.stderr)
    return Result(proc.stdout, proc.stderr, proc.returncode)


@dataclass(frozen=True)
class Remote:
    """A node's shell: over ssh, or this machine's own when ``local`` (the node labctl runs on)."""

    host: str
    local: bool = False
    connect_timeout: int = CONNECT_TIMEOUT  # seconds ssh waits for the connection
    user: str = ""  # the ssh user (``-l``); "": ~/.ssh/config's

    def argv(self, command: str, tty: bool = False) -> list[str]:
        """The argv running a POSIX shell command on the node."""
        if self.local:
            return ["sh", "-c", command]
        return [
            "ssh",
            *_ssh_options(self.connect_timeout),
            *(["-t"] if tty else []),
            *_destination(self.host, self.user),
            _posix_wrap(command),
        ]

    def _logged_in(self, code: int, stderr: str) -> bool:
        """After a failed call: whether a login was asked for, so the call can be made again."""
        if self.local or code != 255 or not wants_login(stderr):
            return False
        return login(self.host, self.connect_timeout, self.user)

    def _unreachable(self, code: int, stderr: str) -> None:
        if code == 255 and not self.local:
            raise Unreachable(f"{self.host}: {stderr.strip() or 'ssh failed'}")

    def execute(self, args: Sequence[str], cwd: str) -> Result:
        """Run a command in ``cwd`` on the node and capture its output."""
        command = f"cd {shlex.quote(cwd)} && {shlex.join(args)}"
        logger.debug("%s: %s", self.host, command)

        def call() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                self.argv(command), stdin=subprocess.DEVNULL, capture_output=True, text=True
            )

        proc = call()
        if self._logged_in(proc.returncode, proc.stderr):
            proc = call()
        _log_failure(self.host, proc.returncode, proc.stderr)
        self._unreachable(proc.returncode, proc.stderr)
        return Result(proc.stdout, proc.stderr, proc.returncode)

    def run_script(self, script: str, *args: str) -> str:
        """Run a POSIX sh script on the node with positional arguments; return stdout."""
        command = "sh -s -- " + " ".join(shlex.quote(arg) for arg in args)
        logger.debug("%s: script (%d lines) %s", self.host, script.count("\n"), command)
        proc = subprocess.run(self.argv(command), input=script, capture_output=True, text=True)
        if self._logged_in(proc.returncode, proc.stderr):
            proc = subprocess.run(self.argv(command), input=script, capture_output=True, text=True)
        _log_failure(self.host, proc.returncode, proc.stderr)
        self._unreachable(proc.returncode, proc.stderr)
        if proc.returncode:
            raise RemoteError(
                f"{self.host}: remote script failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout

    def upload(self, local: Path, dest: str) -> None:
        """Copy a local folder's contents into ``dest`` on the node (made if needed), modes kept."""
        command = (
            f"mkdir -p {shlex.quote(dest)} && tar -C {shlex.quote(dest)} --no-same-owner -xpf -"
        )
        self._pipe(
            ["tar", "-C", str(local), "-cf", "-", "."], self.argv(command), f"upload to {dest}"
        )

    def download(self, cwd: str, names: Sequence[str], local: Path) -> None:
        """Copy ``names`` (relative to ``cwd`` on the node) into the local folder ``local``."""
        local.mkdir(parents=True, exist_ok=True)
        command = f"cd {shlex.quote(cwd)} && tar -cf - -- {shlex.join(names)}"
        self._pipe(
            self.argv(command), ["tar", "-C", str(local), "-xpf", "-"], f"download from {cwd}"
        )

    def _pipe(self, source: list[str], sink: list[str], what: str) -> None:
        """``source | sink``; either may be the node's side."""
        logger.debug("%s: %s | %s", self.host, shlex.join(source), shlex.join(sink))
        first = subprocess.Popen(source, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        first_err: list[bytes] = []

        def _drain() -> None:
            if first.stderr is not None:
                first_err.append(first.stderr.read())

        drainer = threading.Thread(target=_drain, daemon=True)
        drainer.start()
        second = subprocess.run(sink, stdin=first.stdout, capture_output=True)
        if first.stdout:
            first.stdout.close()
        drainer.join()
        errors = b"".join(first_err) + second.stderr
        first_code = first.wait()
        if first_code or second.returncode:
            stderr = errors.decode(errors="replace").strip()
            self._unreachable(255 if 255 in (first_code, second.returncode) else 0, stderr)
            raise RemoteError(f"{self.host}: {what} failed: {stderr}")

    def run(self, command: str, tty: bool = False) -> int:
        """Run a shell command on the node, its output going straight to the terminal.

        Returns the command's exit status. With ``tty``, ssh allocates a terminal so progress
        output renders and Ctrl-C reaches the remote command.
        """
        logger.debug("%s: %s", self.host, command)
        proc = subprocess.run(self.argv(command, tty))
        self._unreachable(proc.returncode, "")
        return proc.returncode

    def stream(self, command: str) -> subprocess.Popen[str]:
        """Start a shell command on the node; read its output (stderr too) line by line.

        Over ssh with a terminal (-tt), so the command gets a hangup and ends when ssh does
        (without one it would run on after ssh is gone); -q leaves out ssh's own messages.
        """
        logger.debug("%s: %s (streamed)", self.host, command)
        argv = (
            self.argv(command)
            if self.local
            else [
                "ssh",
                *_ssh_options(self.connect_timeout),
                "-tt",
                "-q",
                *_destination(self.host, self.user),
                _posix_wrap(command),
            ]
        )
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )

    @staticmethod
    def close_all(hosts: Iterable[str]) -> None:
        """Close shared master connections opened by this run (no-op where unsupported)."""
        if os.name == "nt":
            return
        for host in hosts:
            destination = _destination(host, _ssh_users.get(host, ""))
            subprocess.run(
                ["ssh", *_ssh_options(), "-O", "exit", *destination], capture_output=True
            )


def relay(source: Remote, read: Sequence[str], target: Remote, write: Sequence[str]) -> None:
    """Stream one node's command output into another node's command, through this machine."""
    logger.debug("%s: %s | %s: %s", source.host, shlex.join(read), target.host, shlex.join(write))
    first = subprocess.Popen(
        source.argv(shlex.join(read)), stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    first_err: list[bytes] = []

    def _drain() -> None:
        if first.stderr is not None:
            first_err.append(first.stderr.read())

    drainer = threading.Thread(target=_drain, daemon=True)
    drainer.start()
    second = subprocess.run(target.argv(shlex.join(write)), stdin=first.stdout, capture_output=True)
    if first.stdout:
        first.stdout.close()
    drainer.join()
    read_errors = b"".join(first_err)
    if first.wait() or second.returncode:
        errors = (read_errors + second.stderr).decode(errors="replace").strip()
        raise RemoteError(f"copy {source.host} → {target.host} failed: {errors}")


def _log_failure(where: str, code: int, stderr: str) -> None:
    if code:
        logger.debug("%s: exit %d: %s", where, code, stderr.strip())


# The ssh user of each node from node.toml (ssh_user); others use ~/.ssh/config's.
_ssh_users: dict[str, str] = {}


def set_ssh_users(users: Mapping[str, str]) -> None:
    """The ssh user of each node, for this run (replacing what was set; "" or absent: none)."""
    _ssh_users.clear()
    _ssh_users.update({node: user for node, user in users.items() if user})


def use_ssh_user(node: str, user: str) -> None:
    """Set (or, with "", clear) one node's ssh user for this run."""
    if user:
        _ssh_users[node] = user
    else:
        _ssh_users.pop(node, None)


def _is_local_host(node: str) -> bool:
    """Whether ``node`` names this machine (matching either full hostname or short label)."""
    target = node.lower()
    host = socket.gethostname().lower()
    return target == host or target == host.split(".", 1)[0]


def _posix_wrap(command: str) -> str:
    """Run ``command`` under POSIX ``sh -c`` so non-POSIX remote login shells (fish/csh) work."""
    return f"sh -c {shlex.quote(command)}"


def node_remote(node: str, connect_timeout: int = CONNECT_TIMEOUT) -> Remote:
    """The node's shell. The node named like this machine (ignoring case) is run locally."""
    local = _is_local_host(node)
    return Remote(node, local, connect_timeout, "" if local else _ssh_users.get(node, ""))


def _destination(host: str, user: str) -> list[str]:
    """ssh's arguments naming the node: its alias, and the user when one is set."""
    return ["-l", user, host] if user else [host]


def _ssh_options(connect_timeout: int = CONNECT_TIMEOUT) -> list[str]:
    options = [
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        f"ServerAliveInterval={SERVER_ALIVE_INTERVAL}",
        "-o",
        f"ServerAliveCountMax={SERVER_ALIVE_COUNT_MAX}",
    ]
    if os.name != "nt":
        options += [
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={CONTROL_PATH}",
            "-o",
            f"ControlPersist={CONTROL_PERSIST}",
        ]
    return options


##########################################################################

# Logins that need a password or 2FA

##########################################################################

# The hosts a login was asked for in this run (asked once each, whatever the answer).
_asked: set[str] = set()
# Nodes are read in parallel: one prompt at a time.
_login_lock = threading.Lock()
_DENIED = re.compile(r"Permission denied \(([^)]*)\)")


def wants_login(stderr: str) -> bool:
    """Whether ssh refused a batch login that a person might complete: a password or 2FA, or a
    key's passphrase (a refusal naming only `publickey` may be a key no agent holds; ssh asks for
    its passphrase, or fails at once when it has nothing to ask)."""
    return _DENIED.search(stderr) is not None


def login(host: str, connect_timeout: int = CONNECT_TIMEOUT, user: str = "") -> bool:
    """
    Open ``host``'s shared connection with ssh's own prompts (password, 2FA, a key's passphrase),
    once per run and only in a terminal; later batch calls go through it. It stays open for the
    run (``close_all`` ends it; LOGIN_PERSIST idle at most). Nothing is stored.

    Args:
        host (str):
            The node's ssh alias.
        connect_timeout (int):
            Seconds ssh waits for the node (default: CONNECT_TIMEOUT).
        user (str):
            The ssh user ("": ~/.ssh/config's).

    Returns:
        bool:
            Whether the connection is open now (the failed call can be made again).
    """
    if os.name == "nt" or not (sys.stdin.isatty() and sys.stderr.isatty()):
        return False
    who = f"{user}@{host}" if user else host
    with _login_lock:
        if who in _asked:
            return _master_open(host, user)
        _asked.add(who)
        print(f"{who}: ssh asks for a login (kept for this run only)", file=sys.stderr)
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                f"ConnectTimeout={connect_timeout}",
                "-o",
                f"ServerAliveInterval={SERVER_ALIVE_INTERVAL}",
                "-o",
                f"ServerAliveCountMax={SERVER_ALIVE_COUNT_MAX}",
                "-o",
                "ControlMaster=yes",
                "-o",
                f"ControlPath={CONTROL_PATH}",
                "-o",
                f"ControlPersist={LOGIN_PERSIST}",
                "-fN",
                *_destination(host, user),
            ]
        )
        return proc.returncode == 0


def in_ssh_config(host: str, config_path: Path | None = None) -> bool:
    """Whether ``host`` is local or matched by a non-wildcard ``Host`` entry in ~/.ssh/config."""
    if node_remote(host).local:
        return True
    root = config_path or (Path.home() / ".ssh" / "config")
    return _ssh_config_matches(root, host, set())


def _ssh_config_matches(path: Path, host: str, seen: set[Path]) -> bool:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False
    if resolved in seen or not resolved.is_file():
        return False
    seen.add(resolved)
    try:
        lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        keyword = parts[0].lower()
        if keyword == "include":
            for pattern in parts[1:]:
                expanded = os.path.expanduser(pattern)
                if not os.path.isabs(expanded):
                    expanded = str(resolved.parent / expanded)
                for match in sorted(glob.glob(expanded)):
                    if _ssh_config_matches(Path(match), host, seen):
                        return True
        elif keyword == "host":
            patterns = parts[1:]
            # Ignore catch-all `Host *` blocks; require an actual host pattern match.
            matched = False
            negated = False
            for pat in patterns:
                if pat.startswith("!"):
                    if fnmatch.fnmatchcase(host, pat[1:]):
                        negated = True
                elif pat != "*" and fnmatch.fnmatchcase(host, pat):
                    matched = True
            if matched and not negated:
                return True
    return False


def _master_open(host: str, user: str = "") -> bool:
    proc = subprocess.run(
        ["ssh", "-o", f"ControlPath={CONTROL_PATH}", "-O", "check", *_destination(host, user)],
        capture_output=True,
    )
    return proc.returncode == 0
