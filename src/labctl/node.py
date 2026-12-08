"""A node, as labctl works on it: its shell, file work in the helper container, and the apply lock.

File work (moving, copying, checksums, deleting) runs as root in a short-lived helper container
with the directory or volume mounted, so it needs no sudo and app data owned by anyone can be
handled. The lock (``~/.labctl-lock``) is held by whatever changes the node: an apply, or
``archive prune``.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import shlex
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from labctl import docker
from labctl.layout import LOCK, SIDECAR
from labctl.remote import MARK, Remote, RemoteError, execute
from labctl.stack import Snapshot, snapshot
from labctl.state import Stack

logger = logging.getLogger(__name__)


class NodeError(Exception):
    """A command on a node failed."""


# In the helper: $1 to $2 when one filesystem holds both (a rename); else it only says
# "elsewhere". $2's missing parents are created, and printed first (innermost first).
_MOVE = """\
set -e
if [ -e "$2" ] || [ -L "$2" ]; then echo "target already exists: $2" >&2; exit 1; fi
parent=$(dirname "$2")
while [ ! -e "$parent" ]; do printf '%s\\n' "$parent"; parent=$(dirname "$parent"); done
mkdir -p "$(dirname "$2")"
if [ "$(stat -c %d "$1")" != "$(stat -c %d "$(dirname "$2")")" ]; then echo elsewhere; exit 0; fi
mv -T -- "$1" "$2"
"""

# In the helper: move every entry inside $1 (including dotfiles like .labctl) UP into its existing
# ancestor $2 (same filesystem), then remove $1. Refuses if any entry would collide in $2. Prints
# $1's owner and mode, then each name moved, all NUL-terminated (for _MOVE_BACK).
_MOVE_UP = """\
set -eu
src="$1"
dst="$2"
if [ ! -d "$src" ] || [ ! -d "$dst" ]; then echo "not a directory: $src -> $dst" >&2; exit 1; fi
if [ "$(stat -c %d "$src")" != "$(stat -c %d "$dst")" ]; then echo elsewhere; exit 0; fi
rel="${src#$dst/}"
top="${rel%%/*}"
for entry in "$src"/* "$src"/.[!.]* "$src"/..?*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  base=$(basename "$entry")
  if [ "$base" = "$top" ]; then
    echo "target already exists: $dst/$base" >&2
    exit 1
  fi
  if [ -e "$dst/$base" ] || [ -L "$dst/$base" ]; then
    echo "target already exists: $dst/$base" >&2
    exit 1
  fi
done
printf '%s\\0' "$(stat -c %u:%g "$src")" "$(stat -c %a "$src")"
for entry in "$src"/* "$src"/.[!.]* "$src"/..?*; do
  [ -e "$entry" ] || [ -L "$entry" ] || continue
  mv -T -- "$entry" "$dst/${entry##*/}"
  printf '%s\\0' "${entry##*/}"
done
rmdir "$src" 2>/dev/null || true
"""

# In the helper, on /x: undo _MOVE_UP. $1: the directory it emptied, $2 and $3: its owner and mode,
# then the names to move back into it.
_MOVE_BACK = """\
set -eu
dir="$1"; owner="$2"; mode="$3"; shift 3
mkdir -p "$dir"
chown "$owner" "$dir"
chmod "$mode" "$dir"
for name in "$@"; do mv -T -- "/x/$name" "$dir/$name"; done
"""

# In the helper, on /x: check CoW reflink capability and inspect newest non-failed archives for
# each src=dst pair. Only archives whose sidecar has reason=="migrated" are eligible for reuse;
# others (e.g. "removed") are reported as skipped.
_INSPECT_ARCHIVE_REUSE = f"""\
set -eu
staging="$1"; shift
mkdir -p /x/.labctl
stamp='[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9]'
sample=""
for pair in "$@"; do
  src_key="${{pair%%=*}}"
  dst_key="${{pair#*=}}"
  if [ -e "/x/$staging/$src_key" ]; then
    printf 'resumed\\t%s\\n' "$dst_key"
    continue
  fi
  best=""
  for cand in /x/.labctl/archive/"$dst_key"-$stamp; do
    [ -d "$cand" ] || continue
    case "$cand" in *-failed-*) continue ;; esac
    best="$cand"
  done
  [ -n "$best" ] || continue
  entry="${{best#/x/.labctl/archive/}}"
  sidecar="$best{SIDECAR}"
  reason=""
  if [ -f "$sidecar" ]; then
    reason=$(sed -n 's/.*"reason"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p' "$sidecar" \\
      | head -n1)
  fi
  if [ "$reason" = "migrated" ]; then
    printf 'reuse\\t%s\\t%s\\t%s\\n' "$src_key" "$dst_key" "$entry"
    if [ -z "$sample" ]; then
      sample=$(find "$best" -type f -size +0c -print -quit 2>/dev/null || true)
    fi
  else
    printf 'skip\\t%s\\t%s\\t%s\\n' "$dst_key" "$entry" "${{reason:-unknown}}"
  fi
done
t2=$(mktemp /x/.labctl/.reflink.XXXXXX)
rm -f -- "$t2"
if [ -n "$sample" ]; then
  if cp --reflink=always -- "$sample" "$t2" 2>/dev/null; then
    printf 'cow\\t1\\n'
  else
    printf 'cow\\t0\\n'
  fi
else
  t1="${{t2}}.s"
  dd if=/dev/urandom of="$t1" bs=128K count=1 2>/dev/null
  sync
  if cp --reflink=always -- "$t1" "$t2" 2>/dev/null; then
    printf 'cow\\t1\\n'
  else
    printf 'cow\\t0\\n'
  fi
  rm -f -- "$t1"
fi
rm -f -- "$t2"
"""

# In the helper, on /x: parallel CoW reflink clone of archive entries into staging/<src_key>.
# Emits ``@@TOTAL@@ <N>`` once, then batch file counts (one integer per line) for live progress.
_CLONE_ARCHIVE_PARALLEL = """\
set -euo pipefail
staging="$1"; shift
total=0
for spec in "$@"; do
  entry="${spec#*=}"
  n=$(find "/x/.labctl/archive/$entry" ! -type d -print0 | tr -cd '\\0' | wc -c)
  total=$((total + n))
done
printf '@@TOTAL@@ %d\\n' "$total"
procs=$(nproc 2>/dev/null || echo 4)
for spec in "$@"; do
  src_key="${spec%%=*}"
  entry="${spec#*=}"
  src="/x/.labctl/archive/$entry"
  dst="/x/$staging/$src_key"
  mkdir -p "$dst"
  (
    cd "$src"
    cp_cmd='dst="$1"; shift; cp -a --reflink=auto --parents -- "$@" "$dst" && printf "%d\\n" "$#"'
    find . -mindepth 1 -type d -print0 | (cd "$dst" && xargs -0 -r -n 500 mkdir -p --)
    find . ! -type d -print0 | xargs -0 -r -n 200 -P "$procs" bash -c "$cp_cmd" _ "$dst"
  )
done
"""


@dataclass(frozen=True)
class ArchiveReuse:
    """What archive reuse found on the target node before a migrate."""

    cow: bool = False
    # (src_key, dst_key, archive_entry) eligible for reuse (sidecar reason == "migrated")
    reused: tuple[tuple[str, str, str], ...] = ()
    # (dst_key, archive_entry, reason) skipped (e.g. reason == "removed")
    skipped: tuple[tuple[str, str, str], ...] = ()
    # dst_keys already present in staging (resumed from an interrupted pass)
    resumed: tuple[str, ...] = ()


# In the helper, on /x: missing, empty (a directory Docker made for a missing bind source) or data.
_STATE = """\
p="/x/$1"
if [ ! -e "$p" ] && [ ! -L "$p" ]; then echo missing
elif [ -d "$p" ] && [ -z "$(ls -A "$p")" ]; then echo empty
else echo data; fi
"""

# In the helper, on /x: parallel checksums of every file under the given paths, sorted.
_SUMS = (
    'cd /x && find "$@" -type f -print0 | xargs -0 -r -P "$(nproc)" sha256sum | LC_ALL=C sort -k2'
)

# The same for everything in /x, relative to it.
_RELATIVE_SUMS = (
    'cd /x && find . -type f -print0 | xargs -0 -r -P "$(nproc)" sha256sum | LC_ALL=C sort -k2'
)

# Nodes whose embedded helper image was already checked/built in this process.
_ensured_helpers: set[tuple[str, str]] = set()
_ensure_lock = threading.Lock()


def reset_ensured_helpers() -> None:
    """Forget which nodes had the helper image checked (used by tests)."""
    with _ensure_lock:
        _ensured_helpers.clear()


def ensure_helper(remote: Remote) -> None:
    """Ensure the embedded Alpine helper image is built on ``remote`` (no-op for custom images)."""
    if not docker.helper_is_builtin(remote.host):
        return
    key = (remote.host, docker.HELPER)
    with _ensure_lock:
        if key in _ensured_helpers:
            return
    try:
        remote.run_script(docker.ENSURE_HELPER, docker.HELPER)
    except RemoteError as exc:
        raise NodeError(
            f"{remote.host}: failed to build helper image {docker.HELPER}: {exc}"
        ) from exc
    with _ensure_lock:
        _ensured_helpers.add(key)


class Node:
    """The commands labctl runs on one node. Every one raises NodeError when it fails."""

    def __init__(self, remote: Remote) -> None:
        self.remote = remote
        self.name = remote.host
        # Directories moved to another filesystem: copied, and deleted once the apply succeeded.
        self.moved_away: list[str] = []

    def run(self, *args: str, cwd: str = "/") -> str:
        result = execute(args, cwd, self.remote)
        if result.code:
            raise NodeError(f"{self.name}: {' '.join(args)}: {result.stderr.strip()}")
        return result.stdout

    def snapshot(self) -> Snapshot:
        """The node's compose containers now."""
        return snapshot(self.run(*docker.snapshot()))

    def script(self, script: str, *args: str) -> None:
        self.run("sh", "-c", script, "sh", *args)

    def compose(
        self, home: str, stack: Stack, *args: str, watch: Callable[[str], None] | None = None
    ) -> None:
        """A compose command. Its output is read, line by line (to ``watch``), and shown only when
        it fails; with debug logging it goes straight to the terminal."""
        if logging.getLogger().isEnabledFor(logging.DEBUG):
            if self.remote.run(docker.compose_command(home, stack, *args)):
                raise NodeError(
                    f"{self.name}: docker compose {' '.join(args)} failed ({stack.name})"
                )
            return
        proc = self.remote.stream(docker.compose_command(home, stack, *args, progress="plain"))
        assert proc.stdout is not None
        lines = []
        for raw in proc.stdout:
            line = raw.strip()
            if line:
                lines.append(line)
                if watch is not None:
                    watch(line)
        if proc.wait():
            shown = "\n".join(f"    {line}" for line in lines[-20:])
            raise NodeError(
                f"{self.name}: docker compose {' '.join(args)} failed ({stack.name}):\n{shown}"
            )

    def upload(self, local: Path, dest: str) -> None:
        self.remote.upload(local, dest)

    def exists(self, path: str) -> bool:
        return execute(["test", "-e", path], "/", self.remote).code == 0

    def helper(self, root: str, script: str, *args: str, read_only: bool = False) -> str:
        """A script in the helper container (as root), with ``root`` mounted at /x."""
        ensure_helper(self.remote)
        return self.run(*docker.helper(root, script, *args, read_only=read_only, node=self.name))

    def move(self, now: str, new: str) -> Callable[[], object]:
        """
        Move a directory (as root: app data is often root-owned). Parents of ``new`` are created.

        On one filesystem it is a rename. To another, it is copied and checked, and ``now`` stays
        until the apply has succeeded (``delete_moved_away``), so undoing only drops the copy.

        Args:
            now (str):
                The directory.
            new (str):
                Where it goes (nothing there yet).

        Returns:
            Callable[[], object]:
                What undoes the move.

        Raises:
            NodeError:
                It failed, or the copy differs from the original (the copy is removed).
        """
        for original in self.moved_away:
            if posixpath.commonpath([original, new]) == original:  # deleted once applied
                raise NodeError(
                    f"{self.name}: cannot move {now} to {new}: {original} was copied to another "
                    "filesystem and is still there; move one per apply"
                )
        root = posixpath.commonpath([now, new])
        if root == new and now != new:
            rel_src = posixpath.relpath(now, root)
            moved = self.helper(root, _MOVE_UP, f"/x/{rel_src}", "/x")
            if moved.strip() != "elsewhere":
                back = moved.split("\0")[:-1]  # owner, mode, names
                return partial(self.helper, root, _MOVE_BACK, f"/x/{rel_src}", *back)
            raise NodeError(
                f"{self.name}: cannot move {now} into ancestor {new} across filesystems"
            )
        inside = [f"/x/{posixpath.relpath(path, root)}" for path in (now, new)]
        *made, last = self.helper(root, _MOVE, *inside).splitlines() or [""]
        if last != "elsewhere":
            made = [*made, last] if last else made
            return partial(self._move_back, now, new, root, made)
        logger.debug(
            "%s: %s and %s are on different filesystems: copy and check", self.name, now, new
        )
        if root in (now, new):
            raise NodeError(f"{self.name}: cannot move {now} to {new}: one is inside the other")
        self.copy(now, new)
        if self.sums(now) != self.sums(new):
            self.remove(new)
            raise NodeError(f"{self.name}: the copy of {now} at {new} differs from the original")
        self.moved_away.append(now)
        return partial(self._drop_copy, now, new, root, made)

    def _move_back(self, now: str, new: str, root: str, made: list[str]) -> None:
        self.move(new, now)
        self._remove_made(root, made)

    def _drop_copy(self, now: str, new: str, root: str, made: list[str]) -> None:
        self.remove(new)
        self.moved_away.remove(now)
        self._remove_made(root, made)

    def _remove_made(self, root: str, made: list[str]) -> None:
        """Remove the parents a move created, if empty: an earlier move may go back there."""
        if made:
            self.helper(root, 'for dir in "$@"; do rmdir "$dir" || break; done', *made)

    def remove(self, path: str) -> None:
        """Delete a directory (as root)."""
        folder, name = posixpath.split(path)
        self.helper(folder, 'rm -rf -- "/x/$1"', name)

    def delete_moved_away(self) -> list[str]:
        """Delete the originals of the directories copied to another filesystem. Returns the
        problems (the apply has succeeded: they are only reported)."""
        problems = []
        for path in self.moved_away:
            try:
                self.remove(path)
            except NodeError as exc:
                problems.append(f"{path} was copied, but is still there: {exc}")
        self.moved_away = []
        return problems

    def data_state(self, appdata: str, key: str) -> str:
        """ "missing", "empty" or "data" for APPDATA_DIR/key."""
        return self.helper(appdata, _STATE, key).strip()

    def inspect_archive_reuse(
        self, appdata: str, staging: str, pairs: Sequence[tuple[str, str]]
    ) -> ArchiveReuse:
        """Check CoW reflink support and find eligible ``reason == 'migrated'`` archives."""
        if not pairs:
            return ArchiveReuse()
        args = [f"{src}={dst}" for src, dst in pairs]
        out = self.helper(appdata, _INSPECT_ARCHIVE_REUSE, staging, *args)
        cow = False
        reused: list[tuple[str, str, str]] = []
        skipped: list[tuple[str, str, str]] = []
        resumed: list[str] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if not parts:
                continue
            kind = parts[0]
            if kind == "cow" and len(parts) >= 2:
                cow = parts[1] == "1"
            elif kind == "reuse" and len(parts) >= 4:
                reused.append((parts[1], parts[2], parts[3]))
            elif kind == "skip" and len(parts) >= 4:
                skipped.append((parts[1], parts[2], parts[3]))
            elif kind == "resumed" and len(parts) >= 2:
                resumed.append(parts[1])
        return ArchiveReuse(cow, tuple(reused), tuple(skipped), tuple(resumed))

    def clone_archive_parallel(
        self,
        appdata: str,
        staging: str,
        entries: Sequence[tuple[str, str]],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        """Parallel CoW reflink clone of ``(src_key, archive_entry)`` pairs into ``staging``."""
        if not entries:
            return 0
        ensure_helper(self.remote)
        args = [f"{src}={entry}" for src, entry in entries]
        cmd = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{appdata}:/x",
            docker.helper_image(self.name),
            "bash",
            "-c",
            _CLONE_ARCHIVE_PARALLEL,
            "bash",
            staging,
            *args,
        ]
        proc = subprocess.Popen(
            self.remote.argv(shlex.join(cmd)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        err_chunks: list[bytes] = []

        def _drain_err() -> None:
            if proc.stderr is not None:
                err_chunks.append(proc.stderr.read())

        t_err = threading.Thread(target=_drain_err, daemon=True)
        t_err.start()
        total = 0
        done = 0
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        buf = ""
        while True:
            raw = os.read(fd, 4096)
            if not raw:
                break
            buf += raw.decode(errors="replace")
            lines = buf.splitlines(keepends=True)
            buf = ""
            for line in lines:
                if not line.endswith("\n"):
                    buf = line
                    continue
                stripped = line.strip()
                if stripped.startswith("@@TOTAL@@ "):
                    val = stripped.split(None, 1)[1]
                    if val.isdigit():
                        total = int(val)
                        if on_progress is not None:
                            on_progress(0, total)
                elif stripped.isdigit():
                    done += int(stripped)
                    if on_progress is not None:
                        on_progress(done, total)
        if buf.strip().isdigit():
            done += int(buf.strip())
            if on_progress is not None:
                on_progress(done, total)
        proc.stdout.close()
        t_err.join()
        code = proc.wait()
        if proc.stderr:
            proc.stderr.close()
        if code:
            err = b"".join(err_chunks).decode(errors="replace").strip()
            raise NodeError(f"{self.name}: archive reflink clone failed: {err}")
        return done

    def checksums(self, root: str, paths: list[str]) -> str:
        return self.helper(root, _SUMS, *paths, read_only=True)

    # A data "spec" is what docker -v takes: a host directory, or a volume's name. Mounting a
    # volume that does not exist creates it, so a source volume is checked first.

    def sums(self, spec: str) -> str:
        """Checksums of every file in a directory or volume, relative to it."""
        return self.helper(spec, _RELATIVE_SUMS, read_only=True)

    def copy(self, source: str, target: str) -> None:
        """Copy the contents of ``source`` into ``target`` (as root, ownership kept)."""
        ensure_helper(self.remote)
        self.run(*docker.copy(source, target, node=self.name))

    def has_data(self, spec: str) -> bool:
        return self.helper(spec, '[ -n "$(ls -A /x)" ] && echo data || true').strip() == "data"

    def volume_exists(self, name: str) -> bool:
        return execute(docker.volume_inspect(name), "/", self.remote).code == 0

    def volume_labels(self, name: str) -> dict[str, str]:
        out = self.run(*docker.volume_labels(name))
        return {str(k): str(v) for k, v in (json.loads(out or "null") or {}).items()}

    def volume_create(self, name: str, labels: Mapping[str, str]) -> None:
        self.run(*docker.volume_create(name, labels))

    def volume_remove(self, name: str) -> None:
        self.run(*docker.volume_remove(name))

    def volume_users(self, name: str) -> list[str]:
        """Containers (any state) that mount the volume."""
        return self.run(*docker.volume_users(name)).split()

    def log(self, step: str) -> None:
        """Note a step in the lock, so an interrupted run shows how far it got."""
        self.script(f'echo "$1" >> "$HOME/{LOCK}/steps"', step)


#############################################################################

# The apply lock

#############################################################################


def lock(remote: Remote, owner: str) -> None:
    """
    Take the node's apply lock (``~/.labctl-lock``), naming its owner.

    Args:
        remote (Remote):
            The node's shell.
        owner (str):
            Who holds it and since when, shown to the next apply.

    Raises:
        NodeError:
            The lock is held: another apply is running, or one was interrupted.
    """
    script = f'mkdir "$HOME/{LOCK}" && printf "%s\\n" "$1" > "$HOME/{LOCK}/owner"'
    if execute(["sh", "-c", script, "sh", owner], "/", remote).code:
        raise NodeError(
            f"{remote.host}: ~/{LOCK} exists: another apply is running, or one was interrupted "
            f"(see `labctl plan {remote.host}`; once nothing runs there, `labctl node unlock "
            f"{remote.host}`)"
        )


def unlock(remote: Remote) -> None:
    execute(["sh", "-c", f'rm -rf "$HOME/{LOCK}"'], "/", remote)


@dataclass(frozen=True)
class HeldLock:
    """A node's apply lock: who took it and when, and the steps its run recorded."""

    owner: str
    steps: tuple[str, ...]


def read_lock(remote: Remote) -> HeldLock | None:
    """
    The node's apply lock, or None when it is not locked.

    Args:
        remote (Remote):
            The node's shell.

    Raises:
        RemoteError:
            The node cannot be reached, or the lock cannot be read.
    """
    script = (
        f'[ -d "$HOME/{LOCK}" ] || exit 3; '
        f'cat "$HOME/{LOCK}/owner" 2>/dev/null; echo {MARK}; cat "$HOME/{LOCK}/steps" 2>/dev/null; '
        "exit 0"
    )
    result = execute(["sh", "-c", script], "/", remote)
    if result.code == 3:
        return None
    if result.code:
        raise RemoteError(f"{remote.host}: cannot read ~/{LOCK}: {result.stderr.strip()}")
    owner, _, steps = result.stdout.partition(f"{MARK}\n")
    return HeldLock(
        owner.strip() or "unknown", tuple(line for line in steps.splitlines() if line.strip())
    )
