"""Fast, verified cross-node data transfers with live progress.

Transfers prefer a direct node-to-node SSH channel (using a single-use ephemeral ed25519 key
restricted on the target to the exact receive command, with the target's host key verified via the
controller's existing SSH session) and fall back transparently to a controller-relayed stream if
direct connectivity or authorized_keys is unavailable.

- Small/offline transfers stream ``tar`` with in-flight SHA-256 verification on both ends (zero
  extra disk reads).
- Large running-service migrates use two-pass direct ``rsync`` (Pass 1 online while the service
  runs, then stop, then Pass 2 delta + targeted ``--checksum`` on files modified during Pass 1)
  with resumable staging on interruption.
"""

from __future__ import annotations

import getpass
import logging
import os
import re
import secrets
import shlex
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from labctl import docker
from labctl import node as node_module
from labctl.progress import ProgressBar, format_elapsed
from labctl.remote import Remote, RemoteError
from labctl.text import human_size

logger = logging.getLogger(__name__)

# Migrates of running services at or above this size use two-pass online pre-copy (Pass 1 while
# running, stop, Pass 2 delta) when direct rsync is available.
PRECOPY_THRESHOLD = 256 * 1024 * 1024  # 256 MiB
CHUNK_SIZE = 256 * 1024  # 256 KiB pump chunks for relayed transfers
_PROGRESS_INTERVAL = 0.25  # seconds between progress callbacks

_DD_BYTES = re.compile(r"(\d+)\s+bytes\b.*\bcopied\b")
_RSYNC_BYTES = re.compile(r"^\s*([\d,]+)B?\s+\d+%")
_RSYNC_CHK = re.compile(r"\(xfr#(\d+),\s*(to|ir)-chk=(\d+)/(\d+)\)")
_RSYNC_FLIST_SCAN = re.compile(r"^\s*([\d,]+)\s+files\.\.\.")
_RSYNC_FLIST_DONE = re.compile(r"^\s*([\d,]+)\s+files\s+to\s+consider")
_RSYNC_CHK_COUNT = re.compile(r"^@@CHK@@\s+(\d+)$")
_HEX64 = re.compile(r"[0-9a-f]{64}")

# BusyBox/GNU awk filter run inside the source container to compress rsync's name2 output into
# periodic @@CHK@@ counts while passing flist2 and progress2 lines straight through unbuffered.
_RSYNC_PROGRESS_AWK = (
    r"/files(\.\.\.| to consider)/ || /^[[:space:]]*[0-9,]+B?[[:space:]]+[0-9]+%/ "
    r"{ print; fflush(); next } "
    r'/ is uptodate$/ { n++; if (n % 250 == 0) { printf "@@CHK@@ %d\n", n; fflush() } next } '
    r"/^rsync/ { print; fflush(); next } "
    r'END { if (n > 0) { printf "@@CHK@@ %d\n", n; fflush() } }'
)

ProgressCallback = Callable[[int], None]


@dataclass(frozen=True)
class TransferProgress:
    """Live transfer snapshot for rendering progress bars."""

    bytes_done: int = 0
    bytes_total: int | None = None
    files_done: int = 0
    files_total: int | None = None
    files_transferred: int = 0
    phase: str = ""  # "scanning", "syncing", "copying"
    incremental: bool = False  # True if rsync reported ir-chk (partial file list total)


RsyncProgressCallback = Callable[[TransferProgress], None]


@dataclass(frozen=True)
class SyncResult:
    """Outcome of a single rsync pass."""

    bytes_transferred: int
    files_checked: int = 0
    files_transferred: int = 0


@dataclass(frozen=True)
class TransferResult:
    """Outcome of a cross-node transfer."""

    bytes_transferred: int
    mode: str  # "direct-rsync", "direct-tar", or "relay-tar"
    sha256: str = ""
    passes: int = 1


def human_count(count: int) -> str:
    """Compact file count (``512``, ``14.2k``, ``230k``, ``1.2M``)."""
    if count < 1000:
        return str(count)
    if count < 100_000:
        return f"{count / 1000:.1f}k"
    if count < 1_000_000:
        return f"{count / 1000:.0f}k"
    return f"{count / 1_000_000:.1f}M"


def make_transfer_bars(
    prog: TransferProgress, elapsed: float, mode: str = ""
) -> tuple[ProgressBar, ...]:
    """Build transient 20-char progress bars for data, files, and remaining time."""
    bars: list[ProgressBar] = []
    suffix = f" ({mode})" if mode else ""
    rate = prog.bytes_done / elapsed if elapsed >= 0.5 and prog.bytes_done > 0 else 0.0

    # Data bar (when transferring bytes, or when we have no file count like tar).
    show_data = prog.bytes_done > 0 or (prog.files_total is None and prog.phase != "scanning")
    if show_data:
        if prog.bytes_total and prog.bytes_total > 0:
            shown = min(prog.bytes_done, prog.bytes_total)
            frac: float | None = shown / prog.bytes_total
            label = f"{human_size(shown)} / {human_size(prog.bytes_total)}"
        else:
            frac = None
            label = human_size(prog.bytes_done)
        if rate > 0:
            label += f" @ {human_size(int(rate))}/s"
        bars.append(ProgressBar("data", frac, f"{label}{suffix}", status="copying"))

    # Files bar (when scanning or syncing with file-list entry counts).
    if prog.phase == "scanning":
        found = human_count(prog.files_total or 0)
        bars.append(ProgressBar("files", None, f"{found} entries found{suffix}", status="scanning"))
    elif prog.files_total and prog.files_total > 0:
        done_f = min(prog.files_done, prog.files_total)
        if prog.incremental:
            text_f = f"{human_count(done_f)} / {human_count(prog.files_total)}+ entries"
            frac_f: float | None = None
        else:
            frac_f = done_f / prog.files_total
            text_f = f"{human_count(done_f)} / {human_count(prog.files_total)} entries"
        if prog.bytes_done == 0:
            text_f += f" checked (0 B changed){suffix}"
        bars.append(ProgressBar("files", frac_f, text_f, status="scanning"))

    # Time bar (ETA based on byte progress when total size is known, else non-incremental files).
    eta_frac: float | None = None
    if prog.bytes_done > 0 and prog.bytes_total and prog.bytes_total > 0:
        eta_frac = min(prog.bytes_done / prog.bytes_total, 1.0)
    elif not prog.incremental and prog.files_done > 0 and prog.files_total and prog.files_total > 0:
        eta_frac = min(prog.files_done / prog.files_total, 1.0)
    if eta_frac is not None and elapsed >= 1.0 and 0.01 <= eta_frac < 1.0:
        rem = int(elapsed * (1.0 - eta_frac) / eta_frac)
        bars.append(ProgressBar("time", eta_frac, f"~{format_elapsed(rem)} remaining"))
    elif eta_frac is not None and eta_frac >= 1.0:
        bars.append(ProgressBar("time", 1.0, "finishing..."))

    return tuple(bars)


def make_clone_bars(done: int, total: int, elapsed: float) -> tuple[ProgressBar, ...]:
    """Build transient 20-char progress bars for parallel CoW archive restore."""
    if total <= 0:
        return (ProgressBar("files", None, "counting files...", status="scanning"),)
    shown = min(done, total)
    frac = shown / total
    bars = [
        ProgressBar(
            "files",
            frac,
            f"{human_count(shown)} / {human_count(total)} files restored (reflink)",
        )
    ]
    if elapsed >= 1.0 and 0.01 <= frac < 1.0:
        rem = int(elapsed * (1.0 - frac) / frac)
        bars.append(ProgressBar("time", frac, f"~{format_elapsed(rem)} remaining"))
    return tuple(bars)


def format_progress(done: int, total: int | None, elapsed: float, mode: str = "") -> str:
    """Human-readable single-line transfer progress (bytes, rate, ETA, transport mode)."""
    parts: list[str] = []
    if total and total > 0:
        shown = min(done, total)
        pct = int(shown * 100 / total)
        parts.append(f"{human_size(shown)} / {human_size(total)} ({pct}%)")
    else:
        parts.append(human_size(done))
    if elapsed >= 0.5 and done > 0:
        rate = done / elapsed
        parts.append(f"{human_size(int(rate))}/s")
        if total and total > done and rate > 0:
            eta = int((total - done) / rate)
            parts.append(f"~{format_elapsed(eta)} left")
    summary = " · ".join(parts)
    return f"{summary} ({mode})" if mode else summary


def _parse_dd_bytes(line: str) -> int | None:
    match = _DD_BYTES.search(line)
    return int(match.group(1)) if match else None


def _parse_rsync_bytes(line: str) -> int | None:
    match = _RSYNC_BYTES.match(line)
    return int(match.group(1).replace(",", "")) if match else None


def parse_rsync_progress(line: str, prev: TransferProgress) -> TransferProgress | None:
    """Parse one filtered ``rsync --info=progress2,flist2,name2`` line into ``TransferProgress``."""
    stripped = line.strip()
    flist_done = _RSYNC_FLIST_DONE.match(stripped)
    if flist_done:
        return TransferProgress(
            bytes_done=prev.bytes_done,
            bytes_total=prev.bytes_total,
            files_done=0,
            files_total=int(flist_done.group(1).replace(",", "")),
            files_transferred=prev.files_transferred,
            phase="syncing",
        )
    flist_scan = _RSYNC_FLIST_SCAN.match(stripped)
    if flist_scan:
        return TransferProgress(
            bytes_done=prev.bytes_done,
            bytes_total=prev.bytes_total,
            files_done=0,
            files_total=int(flist_scan.group(1).replace(",", "")),
            files_transferred=prev.files_transferred,
            phase="scanning",
        )
    chk_count = _RSYNC_CHK_COUNT.match(stripped)
    if chk_count:
        checked = int(chk_count.group(1))
        total = prev.files_total
        done = max(prev.files_done, checked)
        if total is not None:
            done = min(done, total)
        return TransferProgress(
            bytes_done=prev.bytes_done,
            bytes_total=prev.bytes_total,
            files_done=done,
            files_total=total,
            files_transferred=prev.files_transferred,
            phase="syncing",
            incremental=prev.incremental,
        )
    bmatch = _RSYNC_BYTES.match(line)
    if not bmatch:
        return None
    bytes_done = int(bmatch.group(1).replace(",", ""))
    files_done = prev.files_done
    files_total = prev.files_total
    files_xfr = prev.files_transferred
    incremental = prev.incremental
    chk = _RSYNC_CHK.search(line)
    if chk:
        files_xfr = int(chk.group(1))
        incremental = chk.group(2) == "ir"
        rem, total = int(chk.group(3)), int(chk.group(4))
        files_total = total
        files_done = max(prev.files_done, max(total - rem, 0))
    return TransferProgress(
        bytes_done=bytes_done,
        bytes_total=prev.bytes_total,
        files_done=files_done,
        files_total=files_total,
        files_transferred=files_xfr,
        phase="syncing",
        incremental=incremental,
    )


def _extract_hash(text: str, marker: str) -> str:
    prefix = marker + " "
    for line in text.splitlines():
        if line.startswith(prefix):
            candidate = line[len(prefix) :].strip().lower()
            if _HEX64.fullmatch(candidate):
                return candidate
    return ""


def _clean_errors(text: str) -> str:
    kept = []
    for raw in re.split(r"[\r\n]+", text):
        line = raw.strip()
        if not line:
            continue
        if line.startswith((docker.SRC_SHA256_MARK, docker.DST_SHA256_MARK)):
            continue
        if _DD_BYTES.search(line) or _RSYNC_BYTES.match(line) or _RSYNC_CHK_COUNT.match(line):
            continue
        if re.fullmatch(r"\d+\+\d+ records (in|out)", line):
            continue
        kept.append(line)
    return "\n".join(kept[-20:])


def ssh_target_info(node: str, explicit_user: str = "") -> tuple[str, int, str]:
    """Resolve ``(connect_host, port, user)`` for direct SSH to ``node`` using local ssh config."""
    hostname, port, user = node, 22, ""
    try:
        out = subprocess.run(
            ["ssh", "-G", node], capture_output=True, text=True, stdin=subprocess.DEVNULL
        ).stdout
        for line in out.splitlines():
            key, _, val = line.partition(" ")
            val = val.strip()
            if key == "hostname" and val:
                hostname = val
            elif key == "port" and val.isdigit():
                port = int(val)
            elif key == "user" and val:
                user = val
    except OSError:
        pass
    connect_host = hostname
    try:
        connect_host = socket.gethostbyname(hostname)
    except OSError:
        pass
    resolved_user = explicit_user or user or getpass.getuser()
    return connect_host, port, resolved_user


def _known_hosts_lines(connect_host: str, port: int, host_keys: str) -> str:
    host_entry = connect_host if port == 22 else f"[{connect_host}]:{port}"
    lines = []
    for raw in host_keys.splitlines():
        parts = raw.strip().split()
        if len(parts) >= 2:
            lines.append(f"{host_entry} {parts[0]} {parts[1]}")
    return "\n".join(lines) + ("\n" if lines else "")


@dataclass(frozen=True)
class DirectSession:
    """An active ephemeral direct SSH channel from ``source`` to ``target``."""

    source: Remote
    target: Remote
    connect_host: str
    port: int
    target_user: str
    src_tmp: str  # directory on source holding id (0600) and known_hosts (0600)
    dst_folder: str

    def ssh_options(self, key_dir: str | None = None) -> list[str]:
        """``ssh`` command + flags without destination (for ``rsync -e``)."""
        base = key_dir if key_dir is not None else self.src_tmp
        return [
            "ssh",
            "-i",
            f"{base}/id",
            "-p",
            str(self.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={base}/known_hosts",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=5",
        ]

    def ssh_args(self, key_dir: str | None = None) -> list[str]:
        return [*self.ssh_options(key_dir), "-l", self.target_user, self.connect_host]


def _target_wrapper_script(
    target_spec: str, target_folder: str, target_host: str, mode: Literal["rsync", "tar"]
) -> str:
    if mode == "tar":
        recv_cmd = shlex.join(docker.tar_in_hashed(target_spec, target_folder, node=target_host))
        return (
            "#!/bin/sh\n"
            'if [ "${SSH_ORIGINAL_COMMAND:-}" = "probe" ]; then echo ok; exit 0; fi\n'
            f"exec {recv_cmd}\n"
        )
    helper = shlex.quote(docker.helper_image(target_host))
    mount = shlex.quote(f"{target_spec}:/dst")
    folder = shlex.quote(target_folder)
    inner = shlex.quote('if [ -n "$1" ]; then mkdir -p "/dst/$1"; fi; shift; exec "$@"')
    return (
        "#!/bin/sh\n"
        'if [ "${SSH_ORIGINAL_COMMAND:-}" = "probe" ]; then echo ok; exit 0; fi\n'
        'case "${SSH_ORIGINAL_COMMAND:-}" in\n'
        '  "rsync --server "*)\n'
        '    case "$SSH_ORIGINAL_COMMAND" in\n'
        "      *[!A-Za-z0-9._/=,+:@\\ -]*) echo 'rejected rsync command' >&2; exit 1 ;;\n"
        "    esac ;;\n"
        "  *) echo 'rejected command' >&2; exit 1 ;;\n"
        "esac\n"
        "set -f\n"
        f"exec docker run --rm -i -v {mount} {helper} sh -c {inner} sh {folder} "
        "$SSH_ORIGINAL_COMMAND\n"
    )


_INSTALL_TARGET_KEY = """\
set -eu
marker="$1"
pubkey="$2"
wrapper_body="$3"
wrapper=$(mktemp "$HOME/.labctl-recv.XXXXXX")
printf '%s' "$wrapper_body" > "$wrapper"
chmod 700 "$wrapper"
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
touch "$HOME/.ssh/authorized_keys"
chmod 600 "$HOME/.ssh/authorized_keys"
printf 'restrict,command="sh %s" %s %s\\n' "$wrapper" "$pubkey" "$marker" \
  >> "$HOME/.ssh/authorized_keys"
printf '%s\\n' "$wrapper"
"""

_CLEANUP_TARGET_KEY = """\
marker="$1"
wrapper="$2"
if [ -n "$wrapper" ]; then rm -f -- "$wrapper"; fi
if [ -f "$HOME/.ssh/authorized_keys" ]; then
  tmp=$(mktemp "$HOME/.ssh/.authorized_keys.XXXXXX") || exit 0
  grep -vF -- "$marker" "$HOME/.ssh/authorized_keys" > "$tmp" || true
  chmod 600 "$tmp" && mv -f "$tmp" "$HOME/.ssh/authorized_keys"
fi
"""

_INSTALL_SOURCE_KEY = """\
set -eu
privkey="$1"
known="$2"
dir=$(mktemp -d "${TMPDIR:-/tmp}/labctl-direct.XXXXXX")
chmod 700 "$dir"
printf '%s' "$privkey" > "$dir/id"
chmod 600 "$dir/id"
printf '%s' "$known" > "$dir/known_hosts"
chmod 600 "$dir/known_hosts"
printf '%s\\n' "$dir"
"""


@contextmanager
def open_direct_session(
    source: Remote,
    target: Remote,
    target_spec: str,
    target_folder: str,
    mode: Literal["rsync", "tar"],
) -> Iterator[DirectSession | None]:
    """Open an ephemeral direct SSH channel from ``source`` to ``target`` (None on fallback)."""
    if target.local:
        yield None
        return

    token = secrets.token_hex(16)
    marker = f"labctl-ephemeral-{token}"
    wrapper_path = ""
    src_tmp = ""
    try:
        with tempfile.TemporaryDirectory(prefix="labctl-keygen-") as keydir:
            key_path = Path(keydir) / "id"
            gen = subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", marker, "-f", str(key_path)],
                capture_output=True,
                text=True,
            )
            if gen.returncode != 0:
                logger.debug("direct transfer skipped: ssh-keygen failed: %s", gen.stderr.strip())
                yield None
                return
            privkey = key_path.read_text(encoding="utf-8")
            pubkey = (key_path.with_suffix(".pub")).read_text(encoding="utf-8").strip()

        connect_host, port, target_user = ssh_target_info(target.host, target.user)
        host_keys = target.run_script("cat /etc/ssh/ssh_host_*_key.pub 2>/dev/null || true")
        known_hosts = _known_hosts_lines(connect_host, port, host_keys)
        if not known_hosts:
            logger.debug("direct transfer skipped: no readable host keys on %s", target.host)
            yield None
            return

        wrapper_body = _target_wrapper_script(target_spec, target_folder, target.host, mode)
        wrapper_path = target.run_script(_INSTALL_TARGET_KEY, marker, pubkey, wrapper_body).strip()
        if not wrapper_path or any(ch in wrapper_path for ch in '"\n\r'):
            logger.debug("direct transfer skipped: unusable wrapper path on %s", target.host)
            yield None
            return

        src_tmp = source.run_script(_INSTALL_SOURCE_KEY, privkey, known_hosts).strip()
        session = DirectSession(
            source, target, connect_host, port, target_user, src_tmp, target_folder
        )

        # Preflight: verify source can reach target:port and authenticate with the ephemeral key.
        probe_cmd = (
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "host",
                "-v",
                f"{src_tmp}:/key:ro",
                docker.helper_image(source.host),
                *session.ssh_args("/key"),
                "probe",
            ]
            if mode == "rsync"
            else [*session.ssh_args(), "probe"]
        )
        probe = source.execute(probe_cmd, "/")
        if probe.code != 0 or probe.stdout.strip() != "ok":
            logger.debug(
                "direct %s %s -> %s preflight failed (%d): %s",
                mode,
                source.host,
                target.host,
                probe.code,
                probe.stderr.strip(),
            )
            yield None
            return
        yield session
    except (RemoteError, OSError) as exc:
        logger.debug("direct transfer setup failed (%s -> %s): %s", source.host, target.host, exc)
        yield None
    finally:
        if src_tmp:
            try:
                source.run_script('rm -rf -- "$1"', src_tmp)
            except RemoteError:
                pass
        if wrapper_path:
            try:
                target.run_script(_CLEANUP_TARGET_KEY, marker, wrapper_path)
            except RemoteError:
                pass


def _stream_stderr(
    pipe: object,
    chunks: list[str],
    parser: Callable[[str], int | None],
    on_progress: ProgressCallback | None,
) -> None:
    """Drain a process stderr pipe in real time, firing ``on_progress`` on progress ticks."""
    assert hasattr(pipe, "fileno")
    fd = pipe.fileno()
    buf = ""
    last_emit = 0.0
    last_val: int | None = None
    while True:
        raw = os.read(fd, 4096)
        if not raw:
            break
        text = raw.decode(errors="replace")
        chunks.append(text)
        if on_progress is None:
            continue
        buf += text
        parts = re.split(r"[\r\n]", buf)
        buf = parts.pop()
        now = time.monotonic()
        for part in parts:
            value = parser(part)
            if value is not None:
                last_val = value
                if now - last_emit >= _PROGRESS_INTERVAL:
                    last_emit = now
                    on_progress(value)
    if on_progress is not None:
        if buf:
            value = parser(buf)
            if value is not None:
                last_val = value
        if last_val is not None:
            on_progress(last_val)


def _direct_tar(
    session: DirectSession,
    src_spec: str,
    src_paths: Sequence[str],
    on_progress: ProgressCallback | None,
) -> TransferResult:
    tar_cmd = shlex.join(
        docker.tar_out_hashed(src_spec, *src_paths, node=session.source.host, progress=True)
    )
    ssh_cmd = shlex.join([*session.ssh_args(), "tar"])
    pipeline = f"set -o pipefail; {tar_cmd} | {ssh_cmd}"
    argv = session.source.argv(f"bash -c {shlex.quote(pipeline)}")
    logger.debug("direct tar %s -> %s (%s)", session.source.host, session.target.host, src_spec)
    proc = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    err_chunks: list[str] = []
    last_bytes = [0]

    def track(n: int) -> None:
        last_bytes[0] = n
        if on_progress is not None:
            on_progress(n)

    err_thread = threading.Thread(
        target=_stream_stderr, args=(proc.stderr, err_chunks, _parse_dd_bytes, track), daemon=True
    )
    err_thread.start()
    out_bytes = proc.stdout.read() if proc.stdout else b""
    err_thread.join()
    code = proc.wait()
    stderr = "".join(err_chunks)
    if proc.stderr:
        proc.stderr.close()
    if proc.stdout:
        proc.stdout.close()
    if code:
        errors = _clean_errors(stderr) or out_bytes.decode(errors="replace").strip()
        raise RemoteError(
            f"direct copy {session.source.host} → {session.target.host} failed: {errors}"
        )
    src_hash = _extract_hash(stderr, docker.SRC_SHA256_MARK)
    dst_hash = _extract_hash(stderr, docker.DST_SHA256_MARK)
    if not src_hash or src_hash != dst_hash:
        s_tag, d_tag = src_hash[:12] or "missing", dst_hash[:12] or "missing"
        raise RemoteError(
            f"direct copy {session.source.host} → {session.target.host} failed: "
            f"stream checksum mismatch ({s_tag} vs {d_tag})"
        )
    return TransferResult(last_bytes[0], "direct-tar", sha256=src_hash)


def _relay_tar(
    source: Remote,
    src_spec: str,
    src_paths: Sequence[str],
    target: Remote,
    dst_spec: str,
    dst_folder: str,
    on_progress: ProgressCallback | None,
) -> TransferResult:
    read_cmd = docker.tar_out_hashed(src_spec, *src_paths, node=source.host, progress=False)
    write_cmd = docker.tar_in_hashed(dst_spec, dst_folder, node=target.host)
    logger.debug("relay tar %s -> %s (%s)", source.host, target.host, src_spec)
    first = subprocess.Popen(
        source.argv(shlex.join(read_cmd)),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    second = subprocess.Popen(
        target.argv(shlex.join(write_cmd)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    src_err: list[bytes] = []
    dst_err: list[bytes] = []

    def _drain(stream: object, bucket: list[bytes]) -> None:
        if stream is not None and hasattr(stream, "read"):
            bucket.append(stream.read())

    t1 = threading.Thread(target=_drain, args=(first.stderr, src_err), daemon=True)
    t2 = threading.Thread(target=_drain, args=(second.stderr, dst_err), daemon=True)
    t1.start()
    t2.start()

    total = 0
    last_emit = 0.0
    assert first.stdout is not None and second.stdin is not None
    try:
        while True:
            chunk = first.stdout.read(CHUNK_SIZE)
            if not chunk:
                break
            try:
                second.stdin.write(chunk)
            except BrokenPipeError:
                break
            total += len(chunk)
            if on_progress is not None:
                now = time.monotonic()
                if now - last_emit >= _PROGRESS_INTERVAL:
                    last_emit = now
                    on_progress(total)
        if on_progress is not None and total:
            on_progress(total)
    finally:
        first.stdout.close()
        try:
            second.stdin.close()
        except BrokenPipeError:
            pass

    if second.stdout:
        second.stdout.read()
        second.stdout.close()
    t1.join()
    t2.join()
    first_code = first.wait()
    second_code = second.wait()
    src_text = b"".join(src_err).decode(errors="replace")
    dst_text = b"".join(dst_err).decode(errors="replace")
    if first_code or second_code:
        errors = _clean_errors(src_text + "\n" + dst_text)
        raise RemoteError(f"copy {source.host} → {target.host} failed: {errors}")
    src_hash = _extract_hash(src_text, docker.SRC_SHA256_MARK)
    dst_hash = _extract_hash(dst_text, docker.DST_SHA256_MARK)
    if not src_hash or src_hash != dst_hash:
        raise RemoteError(
            f"copy {source.host} → {target.host} failed: stream checksum mismatch "
            f"({src_hash[:12] or 'missing'} vs {dst_hash[:12] or 'missing'})"
        )
    return TransferResult(total, "relay-tar", sha256=src_hash)


def transfer_data(
    source: Remote,
    src_spec: str,
    src_paths: Sequence[str],
    target: Remote,
    dst_spec: str,
    dst_folder: str = "",
    *,
    on_progress: ProgressCallback | None = None,
    allow_direct: bool = True,
) -> TransferResult:
    """Copy ``src_paths`` (or all of ``src_spec``) from ``source`` to ``target`` with in-flight
    SHA-256 verification and live progress. Tries direct node-to-node SSH first."""
    node_module.ensure_helper(source)
    node_module.ensure_helper(target)
    if allow_direct and not target.local:
        with open_direct_session(source, target, dst_spec, dst_folder, "tar") as session:
            if session is not None:
                return _direct_tar(session, src_spec, src_paths, on_progress)
    return _relay_tar(source, src_spec, src_paths, target, dst_spec, dst_folder, on_progress)


class DirectRsync:
    """An open direct rsync channel from ``source`` to ``target`` (supports multi-pass sync)."""

    def __init__(
        self,
        session: DirectSession,
        src_spec: str,
        src_paths: Sequence[str],
        dst_spec: str = "",
    ) -> None:
        self.session = session
        self.src_spec = src_spec
        self.src_paths = tuple(src_paths)
        self.dst_spec = dst_spec

    def source_epoch(self) -> int:
        """Current Unix timestamp on ``source`` (used for targeted Pass 2 checksum re-check)."""
        out = self.session.source.run_script("date +%s").strip()
        return int(out) if out.isdigit() else int(time.time())

    @contextmanager
    def _copy_dest_dir(self, entries: Sequence[tuple[str, str]]) -> Iterator[str]:
        """Create a temporary symlink dir on target for ``rsync --copy-dest`` (non-CoW reuse)."""
        if not entries or not self.dst_spec:
            yield ""
            return
        ref_rel = f".labctl/incoming/.ref-{secrets.token_hex(8)}"
        target_node = node_module.Node(self.session.target)
        args = [f"{src}={entry}" for src, entry in entries]
        setup = """\
set -eu
ref="$1"; shift
mkdir -p "/x/$ref"
for spec in "$@"; do
  src_key="${spec%%=*}"
  entry="${spec#*=}"
  mkdir -p "$(dirname "/x/$ref/$src_key")"
  ln -s "/dst/.labctl/archive/$entry" "/x/$ref/$src_key"
done
"""
        target_node.helper(self.dst_spec, setup, ref_rel, *args)
        try:
            yield f"/dst/{ref_rel}"
        finally:
            try:
                target_node.helper(self.dst_spec, 'rm -rf -- "/x/$1"', ref_rel)
            except node_module.NodeError:
                pass

    def sync(
        self,
        *,
        delete: bool = False,
        whole_file: bool = False,
        checksum_since: int | None = None,
        copy_dest: Sequence[tuple[str, str]] = (),
        bytes_total: int | None = None,
        on_progress: RsyncProgressCallback | None = None,
    ) -> SyncResult:
        """Run one rsync pass from ``source`` to ``target``; returns bytes and file counts."""
        s = self.session
        rsh = shlex.join(s.ssh_options("/key"))
        dst_path = f"/dst/{s.dst_folder}/" if s.dst_folder else "/dst/"
        dest = f"{s.target_user}@{s.connect_host}:{dst_path}"
        with self._copy_dest_dir(copy_dest) as ref_path:
            flags = [
                "-aHAX",
                "--numeric-ids",
                "--sparse",
                "--no-inc-recursive",
                "--info=progress2,flist2,name2",
            ]
            if whole_file:
                flags.append("--whole-file")
            if delete:
                flags.append("--delete")
            if ref_path:
                flags.append(f"--copy-dest={ref_path}")
            if self.src_paths:
                flags.append("-R")
                src_args = ["--", *self.src_paths]
            else:
                src_args = ["./"]
            rsync_cmd = ["stdbuf", "-o0", "rsync", *flags, "-e", rsh, *src_args, dest]
            awk_cmd = ["awk", "-v", "RS=[\\r\\n]", _RSYNC_PROGRESS_AWK]
            pipeline = f"{shlex.join(rsync_cmd)} | {shlex.join(awk_cmd)}"

            script_lines = ["set -euo pipefail", "cd /src", pipeline]
            if checksum_since is not None:
                # Re-verify files modified during Pass 1 with --checksum to prevent same-second
                # mtime torn-read races on active databases (typically only a handful of files).
                find_targets = shlex.join(self.src_paths) if self.src_paths else "."
                check_cmd = shlex.join(
                    [
                        "rsync",
                        "-aHAX",
                        "--numeric-ids",
                        "--sparse",
                        "--checksum",
                        "--from0",
                        "--files-from=$files",
                        "-e",
                        rsh,
                        ".",
                        dest,
                    ]
                ).replace("'--files-from=$files'", '--files-from="$files"')
                script_lines += [
                    "files=$(mktemp)",
                    "trap 'rm -f \"$files\"' EXIT",
                    f'find {find_targets} -type f -newermt "@{checksum_since}" -print0 > "$files"',
                    f'if [ -s "$files" ]; then {check_cmd}; fi',
                ]
            inner = "\n".join(script_lines) + "\n"
            docker_cmd = [
                "docker",
                "run",
                "--rm",
                "--network",
                "host",
                "-v",
                f"{self.src_spec}:/src:ro",
                "-v",
                f"{s.src_tmp}:/key:ro",
                docker.helper_image(s.source.host),
                "bash",
                "-c",
                inner,
            ]
            argv = s.source.argv(shlex.join(docker_cmd))
            logger.debug("direct rsync %s -> %s (%s)", s.source.host, s.target.host, self.src_spec)
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            out_chunks: list[str] = []
            err_chunks: list[str] = []
            state = [TransferProgress(bytes_total=bytes_total)]

            def drain_rsync() -> None:
                assert proc.stdout is not None
                fd = proc.stdout.fileno()
                buf = ""
                last_emit = 0.0
                dirty = False
                while True:
                    raw = os.read(fd, 4096)
                    if not raw:
                        break
                    text = raw.decode(errors="replace")
                    out_chunks.append(text)
                    buf += text
                    parts = re.split(r"[\r\n]", buf)
                    buf = parts.pop()
                    now = time.monotonic()
                    for part in parts:
                        updated = parse_rsync_progress(part, state[0])
                        if updated is not None:
                            state[0] = updated
                            dirty = True
                    if (
                        dirty
                        and on_progress is not None
                        and (now - last_emit >= _PROGRESS_INTERVAL)
                    ):
                        last_emit = now
                        dirty = False
                        on_progress(state[0])
                if buf:
                    updated = parse_rsync_progress(buf, state[0])
                    if updated is not None:
                        state[0] = updated
                        dirty = True
                if dirty and on_progress is not None:
                    on_progress(state[0])

            t_out = threading.Thread(target=drain_rsync, daemon=True)
            t_err = threading.Thread(
                target=_stream_stderr,
                args=(proc.stderr, err_chunks, lambda _: None, None),
                daemon=True,
            )
            t_out.start()
            t_err.start()
            t_out.join()
            t_err.join()
            code = proc.wait()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            if code:
                errors = _clean_errors("".join(err_chunks) + "\n" + "".join(out_chunks))
                raise RemoteError(f"rsync {s.source.host} → {s.target.host} failed: {errors}")
            final = state[0]
            return SyncResult(
                bytes_transferred=final.bytes_done,
                files_checked=final.files_total or final.files_done,
                files_transferred=final.files_transferred,
            )


@contextmanager
def open_direct_rsync(
    source: Remote,
    src_spec: str,
    src_paths: Sequence[str],
    target: Remote,
    dst_spec: str,
    dst_folder: str = "",
) -> Iterator[DirectRsync | None]:
    """Open a direct rsync channel from ``source`` to ``target`` (None if direct is unavailable)."""
    node_module.ensure_helper(source)
    node_module.ensure_helper(target)
    with open_direct_session(source, target, dst_spec, dst_folder, "rsync") as session:
        if session is None:
            yield None
            return
        yield DirectRsync(session, src_spec, src_paths, dst_spec)
