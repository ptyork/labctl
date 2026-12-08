"""Path checks on the nodes for planned operations. Read-only.

- Bind sources outside the managed root on the target: must already exist (nothing creates them;
  Docker would make an empty root-owned directory).
- Single-file mounts under the managed root: must exist or arrive with a migrate or restore (Docker
  would make a folder in their place).
- Migrate source data: must exist, with its size shown. A symlinked mount is measured and copied
  where it points.
- Migrate target data under the managed root: existing data is moved aside (needs --replace-stale).
- Add of a stateful service: existing data on the target is reused.
- Moves (relocated roots, renamed data): the source should exist; the target must not hold data
  (a renamed directory's target may be archived with --replace-stale). Sizes and filesystems show
  whether a root move is a rename or a copy.
- Free space: what is copied onto a filesystem (migrates, restores from another node or into a
  volume, volume renames, moves across filesystems) must fit in what is free there. Copies are made
  in full before anything is archived or deleted, so the whole size counts.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import PurePosixPath

from labctl import docker
from labctl import node as node_module
from labctl.bundle import Desired
from labctl.envfile import PLACEHOLDER_PREFIX
from labctl.layout import archive_path
from labctl.moves import DATA, VOLUME, Move, move_paths, where_now
from labctl.planner import Add, Migrate, Operation, Remove, Restore, Update
from labctl.remote import Remote, RemoteError, execute, node_remote
from labctl.state import (
    Dirs,
    NodeState,
    data_spec,
    is_volume,
    key_label,
    key_root_and_rel,
    service_name,
    under,
    volume_key,
    volume_name,
)
from labctl.text import human_size

logger = logging.getLogger(__name__)

# Arguments are "<mode>:<path>". Mode S: also measure size and newest mtime. Mode -: kind only.
_PROBE = """\
for arg in "$@"; do
  mode=${arg%%:*}; p=${arg#*:}
  link=; real=
  if [ -L "$p" ]; then link=$(readlink "$p" 2>/dev/null); fi
  if [ -n "$link" ] && [ -e "$p" ]; then real=$(readlink -f "$p" 2>/dev/null); fi
  if [ -L "$p" ] && [ ! -e "$p" ]; then kind=broken
  elif [ ! -e "$p" ]; then
    # [ -e ] is also false when a parent directory is not searchable by the ssh user (e.g.
    # /var/lib/docker, root only). Only call it missing if the nearest existing parent is.
    d=$(dirname "$p")
    while [ ! -e "$d" ] && [ "$d" != / ]; do d=$(dirname "$d"); done
    if [ -x "$d" ]; then kind=missing; else kind=unreadable; fi
  elif [ -d "$p" ]; then
    if [ ! -r "$p" ] || [ ! -x "$p" ]; then kind=unreadable
    elif [ -z "$(ls -A "$p" 2>/dev/null)" ]; then kind=empty
    else kind=dir
    fi
  elif [ -f "$p" ]; then kind=file
  else kind=other
  fi
  size=; newest=; dev=
  target=${real:-$p}
  if [ "$mode" = S ] && { [ "$kind" = dir ] || [ "$kind" = file ]; }; then
    out=$(du -sb "$target" 2>/dev/null) && size=$(printf '%s' "$out" | cut -f1)
    newest=$(find "$target" -printf '%T@\\n' 2>/dev/null | sort -n | tail -1 | cut -d. -f1)
  fi
  if [ "$mode" = S ]; then
    # Filesystem of the path, or of its nearest existing parent: tells a rename from a copy.
    d=$p; while [ ! -e "$d" ] && [ ! -L "$d" ] && [ "$d" != / ]; do d=$(dirname "$d"); done
    dev=$(stat -c %d "$d" 2>/dev/null)
  fi
  printf '%s\\t%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n' "$p" "$kind" "$size" "$newest" "$dev" "$link" "$real"
done
"""

# Known file extensions and extensionless filenames for detecting missing single-file mounts
# inside managed roots. Left out: names that are as often folders (sites/example.com, hosts) and
# what an app makes when it runs (sockets, pid and lock files).
_FILE_EXTENSIONS = frozenset(
    {
        ".bash",
        ".caddy",
        ".cer",
        ".cfg",
        ".cjs",
        ".cnf",
        ".conf",
        ".crt",
        ".css",
        ".csv",
        ".db",
        ".env",
        ".hcl",
        ".htaccess",
        ".htm",
        ".html",
        ".htpasswd",
        ".ini",
        ".j2",
        ".jinja2",
        ".jks",
        ".js",
        ".json",
        ".json5",
        ".jsonc",
        ".key",
        ".keystore",
        ".log",
        ".lua",
        ".md",
        ".mjs",
        ".nginx",
        ".ovpn",
        ".p12",
        ".pem",
        ".pfx",
        ".php",
        ".pl",
        ".properties",
        ".pub",
        ".py",
        ".rb",
        ".rules",
        ".sh",
        ".sql",
        ".sqlite",
        ".sqlite3",
        ".tmpl",
        ".toml",
        ".tpl",
        ".truststore",
        ".ts",
        ".tsv",
        ".txt",
        ".vcl",
        ".wg",
        ".xml",
        ".yaml",
        ".yml",
    }
)
_FILE_NAMES = frozenset(
    {
        ".env",
        ".htpasswd",
        "Caddyfile",
        "Containerfile",
        "Dockerfile",
        "Makefile",
        "Procfile",
        "Vagrantfile",
        "authorized_keys",
        "crontab",
        "id_ed25519",
        "id_rsa",
        "known_hosts",
        "passwd",
        "shadow",
    }
)


def _looks_like_file(path: str) -> bool:
    """Whether ``path`` looks like a single file mount by known filename or extension."""
    name = PurePosixPath(path).name
    if not name:
        return False
    if name in _FILE_NAMES:
        return True
    suffix = PurePosixPath(name).suffix.lower()
    return bool(suffix) and suffix in _FILE_EXTENSIONS


# Free space: for each path, the filesystem holding it (or its nearest existing parent): bytes
# available and mount point. DOCKER stands for Docker's root dir, where volumes live.
DOCKER = "@docker"
_FREE = (
    """\
for p in "$@"; do
  d=$p
  if [ "$p" = @docker ]; then d=$("""
    + docker.ROOT_DIR
    + """ 2>/dev/null); fi
  while [ -n "$d" ] && [ ! -e "$d" ] && [ "$d" != / ]; do d=$(dirname "$d"); done
  [ -n "$d" ] || continue
  df -PB1 "$d" 2>/dev/null | awk -v p="$p" 'NR == 2 {printf "%s\\t%s\\t%s\\n", p, $4, $6}'
done
"""
)


class Level(Enum):
    INFO = "info"
    WARN = "warn"
    BLOCK = "block"  # stops apply unless the named flag is given


@dataclass(frozen=True)
class Finding:
    level: Level
    node: str
    service: str
    message: str
    flag: str = ""  # flag that unblocks it


@dataclass(frozen=True)
class PathInfo:
    # missing, empty, dir, file, broken, other, unreadable (no permission to look)
    kind: str
    size: int | None = None
    newest: datetime | None = None
    device: str = ""  # filesystem (path or nearest existing parent), mode S only
    link: str = ""  # raw readlink target when the path itself is a symlink
    real_path: str = ""  # resolved target (readlink -f) for a valid symlink

    @property
    def is_symlink(self) -> bool:
        return bool(self.link)

    @property
    def has_data(self) -> bool:
        return self.kind in ("dir", "file")


def check_paths(
    operations: Sequence[Operation],
    desired: Mapping[str, Desired],
    recorded: Mapping[str, NodeState | None],
    *,
    replace_stale: bool = False,
    moves: Sequence[Move] = (),
    known_probes: Mapping[str, Mapping[str, PathInfo]] | None = None,
) -> tuple[list[Finding], dict[str, dict[str, PathInfo]]]:
    """
    Probe the nodes for the data the operations and moves touch (read-only).

    Operations are planned in the post-move layout, but each path is probed where it is on the
    node now (``where_now``).

    Args:
        operations (Sequence[Operation]):
            The plan's operations.
        desired (Mapping[str, Desired]):
            Every node's bundle.
        recorded (Mapping[str, NodeState | None]):
            Every node's state after the moves.
        replace_stale (bool):
            Data already at a target is archived instead of blocking (default: False).
        moves (Sequence[Move]):
            The plan's moves (default: none).
        known_probes (Mapping[str, Mapping[str, PathInfo]] | None):
            Previously measured probes (e.g. from the pre-lock plan). Already-measured directories
            and files are re-checked for existence/kind only (skipping slow ``du``/``find``) and
            their size/newest/device carried forward when kind still matches.

    Returns:
        tuple[list[Finding], dict[str, dict[str, PathInfo]]]:
            The findings, and the raw probe results by node and current path (for sizes in the
            plan).
    """
    wanted: dict[str, dict[str, str]] = {}  # node -> current path -> mode
    now_of: dict[str, dict[str, str]] = {}  # node -> post-move path -> current path

    def probe_now(node: str, path: str, mode: str) -> None:
        if PLACEHOLDER_PREFIX not in path:
            modes = wanted.setdefault(node, {})
            if modes.get(path) != "S":
                modes[path] = mode

    def want(node: str, path: str, mode: str) -> None:
        now = where_now(path, [move for move in moves if move.node == node])
        now_of.setdefault(node, {})[path] = now
        probe_now(node, now, mode)

    volumes: dict[str, set[str]] = {}  # node -> volume keys

    def want_key(node: str, key: str) -> None:
        if is_volume(key):
            volumes.setdefault(node, set()).add(key)
        else:
            want(node, data_spec(desired[node].dirs, key), "S")

    for move, source, target in move_paths(moves):
        if move.carried:
            continue
        if move.kind == VOLUME:
            want_key(move.node, move.old)
            want_key(move.node, move.new)
        else:
            probe_now(move.node, source, "S")
            probe_now(move.node, target, "S")

    for op in operations:
        match op:
            case Add(service, node) | Update(service, node):
                for path in _outside_root(desired[node], service):
                    want(node, path, "-")
                for path in _devices(desired[node], service):
                    want(node, path, "-")
                for path in _file_binds(desired[node], service):
                    want(node, path, "-")
                if isinstance(op, Add):
                    for path in _data_paths(desired[node], service):
                        want(node, path, "S")
                    for key in _volume_keys(desired[node], service):
                        want_key(node, key)
            case Migrate(_, source, target, _, added):
                for service in added:
                    for path in _file_binds(desired[target], service):
                        want(target, path, "-")
                    for path in _outside_root(desired[target], service):
                        want(target, path, "-")
                    for path in _devices(desired[target], service):
                        want(target, path, "-")
                    for path in _data_paths(desired[target], service):
                        want(target, path, "S")
                        for ancestor in _managed_ancestors(desired[target].dirs, path):
                            want(target, ancestor, "-")
                    for key in _volume_keys(desired[target], service):
                        want_key(target, key)
                for path in migrate_source_paths(op, desired, recorded):
                    want(source, path, "S")
                    for ancestor in _managed_ancestors(desired[source].dirs, path):
                        want(source, ancestor, "-")
                for key in op.source_data:
                    if is_volume(key):
                        want_key(source, key)
            case Restore(_, node, entries=entries):
                for _, key in entries:
                    want_key(node, key)
            case Remove():
                pass

    results: dict[str, dict[str, PathInfo]] = {}
    findings: list[Finding] = []
    for node in sorted(wanted.keys() | volumes.keys()):
        try:
            remote = node_remote(node)
            known = known_probes.get(node, {}) if known_probes else {}
            probe_args: list[tuple[str, str]] = []
            reused: dict[str, PathInfo] = {}
            for path, mode in sorted(wanted.get(node, {}).items()):
                prev = known.get(path)
                if mode == "S" and prev is not None and prev.has_data and prev.size is not None:
                    probe_args.append((path, "-"))
                    reused[path] = prev
                else:
                    probe_args.append((path, mode))
            probed = probe(remote, probe_args)
            for path, prev in reused.items():
                fresh = probed.get(path)
                if (
                    fresh is not None
                    and fresh.kind == prev.kind
                    and fresh.link == prev.link
                    and fresh.real_path == prev.real_path
                ):
                    probed[path] = PathInfo(
                        kind=fresh.kind,
                        size=prev.size,
                        newest=prev.newest,
                        device=fresh.device or prev.device,
                        link=fresh.link,
                        real_path=fresh.real_path,
                    )
            results[node] = probed
            results[node].update(probe_volumes(remote, sorted(volumes.get(node, ()))))
        except RemoteError as exc:
            findings.append(Finding(Level.BLOCK, node, "", f"path checks failed: {exc}"))

    findings.extend(_move_findings(moves, results, replace_stale, desired))
    # The per-operation findings think in the post-move layout (volumes do not move).
    planned = {
        node: {
            **{k: v for k, v in results[node].items() if is_volume(k)},
            **{
                post: results[node][now]
                for post, now in now_of.get(node, {}).items()
                if now in results[node]
            },
        }
        for node in results
    }
    arriving = _arriving(operations, desired, recorded)
    for op in operations:
        findings.extend(_findings_for(op, desired, recorded, planned, replace_stale, arriving))
    needed = space_needed(operations, moves, desired, recorded, results, planned)
    for node, destinations in sorted(needed.items()):
        try:
            free = probe_free(node_remote(node), sorted(destinations))
        except RemoteError as exc:
            findings.append(Finding(Level.BLOCK, node, "", f"free space check failed: {exc}"))
            continue
        findings.extend(space_findings(node, destinations, free))
    return findings, results


##########################################################################

# Free space

##########################################################################

# node -> destination (a path, or DOCKER) -> (bytes copied there, what for)
Needed = dict[str, dict[str, tuple[int, tuple[str, ...]]]]


def space_needed(
    operations: Sequence[Operation],
    moves: Sequence[Move],
    desired: Mapping[str, Desired],
    recorded: Mapping[str, NodeState | None],
    results: Mapping[str, Mapping[str, PathInfo]],
    planned: Mapping[str, Mapping[str, PathInfo]],
) -> Needed:
    """
    What each copy the plan makes puts on each node, by destination: migrates (bind data into the
    target's APPDATA_DIR, volumes into Docker's root), restores from another node or into a volume,
    volume renames, and moves across filesystems. Renames on one filesystem need nothing. Sizes
    not known (unreadable, not measured) count as nothing.

    Args:
        operations (Sequence[Operation]):
            The plan's operations.
        moves (Sequence[Move]):
            The plan's moves.
        desired (Mapping[str, Desired]):
            Every node's bundle.
        recorded (Mapping[str, NodeState | None]):
            Every node's state after the moves.
        results (Mapping[str, Mapping[str, PathInfo]]):
            The probe, by current path.
        planned (Mapping[str, Mapping[str, PathInfo]]):
            The probe, by post-move path (volumes by key).

    Returns:
        Needed:
            Per node and destination: the bytes, and what they are for.
    """
    needed: dict[str, dict[str, tuple[int, tuple[str, ...]]]] = {}

    def add(node: str, destination: str, size: int | None, label: str) -> None:
        if not size:
            return
        total, labels = needed.setdefault(node, {}).get(destination, (0, ()))
        needed[node][destination] = (total + size, labels + (() if label in labels else (label,)))

    for op in operations:
        match op:
            case Migrate(_, source, target, _, added):
                label = ", ".join(added)
                names = dict(op.renamed)
                target_dirs = desired[target].dirs
                source_dirs = desired[source].dirs
                state = recorded.get(source)
                path_roots: list[tuple[str, str, str]] = []
                if state is not None:
                    seen_src: set[str] = set()
                    for service in op.removed:
                        if service not in state.services:
                            continue
                        for dst_key in state.services[service].data_paths:
                            src_key = names.get(dst_key, dst_key)
                            src_path = data_spec(source_dirs, src_key)
                            if src_path in seen_src:
                                continue
                            seen_src.add(src_path)
                            dst_root, _ = key_root_and_rel(target_dirs, dst_key)
                            into = _linked_empty(planned, target, data_spec(target_dirs, dst_key))
                            path_roots.append((src_path, dst_root, into))
                all_paths = [p for p, _, _ in path_roots]
                for path, dst_root, into in path_roots:
                    if not any(
                        other != path and path.startswith(other + "/") for other in all_paths
                    ):
                        add(target, into or dst_root, _size(planned, source, path), label)
                for key in op.source_data:
                    if is_volume(key):
                        add(target, DOCKER, _size(planned, source, key), label)
            case Restore(service, node, source, entries=entries, size=size):
                volume = any(is_volume(key) for _, key in entries)
                into = next(
                    (
                        real
                        for _, key in entries
                        if (
                            real := _linked_empty(planned, node, data_spec(desired[node].dirs, key))
                        )
                    ),
                    "",
                )
                if source != node or volume or into:
                    dest_root = into or (
                        DOCKER
                        if volume
                        else key_root_and_rel(desired[node].dirs, entries[0][1])[0]
                        if entries
                        else desired[node].dirs.primary_root
                    )
                    add(node, dest_root, size, service)
            case _:
                pass
    for move, source, target in move_paths(moves):
        if move.carried:
            continue
        label = ", ".join(move.services) or f"{move.kind} {move.old} → {move.new}"
        if move.kind == VOLUME:
            dirs = desired[move.node].dirs
            size = _size(results, move.node, data_spec(dirs, move.old))
            dest = DOCKER if is_volume(move.new) else key_root_and_rel(dirs, move.new)[0]
            add(move.node, dest, size, label)
            continue
        src = results.get(move.node, {}).get(source)
        dst = results.get(move.node, {}).get(target)
        if src and dst and src.device and dst.device and src.device != dst.device:
            add(move.node, target, src.size, label)
    return needed


def _linked_empty(results: Mapping[str, Mapping[str, PathInfo]], node: str, path: str) -> str:
    """The empty folder ``path`` is a symlink to (data copied there goes into it), or ""."""
    info = results.get(node, {}).get(path)
    return info.real_path if info and info.is_symlink and info.kind == "empty" else ""


def _size(results: Mapping[str, Mapping[str, PathInfo]], node: str, path: str) -> int | None:
    info = results.get(node, {}).get(path)
    return info.size if info and info.has_data else None


def probe_free(remote: Remote, destinations: Sequence[str]) -> dict[str, tuple[int, str]]:
    """Each destination's free bytes and mount point (DOCKER: Docker's root dir)."""
    return parse_free(remote.run_script(_FREE, *destinations))


def parse_free(output: str) -> dict[str, tuple[int, str]]:
    """_FREE's output: destination -> (bytes available, mount point)."""
    free: dict[str, tuple[int, str]] = {}
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) == 3 and fields[1].isdigit():
            free[fields[0]] = (int(fields[1]), fields[2])
    return free


def space_findings(
    node: str,
    destinations: Mapping[str, tuple[int, tuple[str, ...]]],
    free: Mapping[str, tuple[int, str]],
) -> list[Finding]:
    """A blocking finding for each filesystem the copies onto it do not fit on (destinations on
    one filesystem add up). A destination whose space could not be read is not judged."""
    by_mount: dict[str, tuple[int, int, tuple[str, ...]]] = {}
    for destination, (size, labels) in destinations.items():
        if destination not in free:
            continue
        available, mount = free[destination]
        total, _, seen = by_mount.get(mount, (0, available, ()))
        by_mount[mount] = (
            total + size,
            available,
            seen + tuple(x for x in labels if x not in seen),
        )
    return [
        Finding(
            Level.BLOCK,
            node,
            ", ".join(labels),
            f"not enough free space on {mount}: the copies need {human_size(need)}, "
            f"{human_size(available)} is free",
        )
        for mount, (need, available, labels) in sorted(by_mount.items())
        if need > available
    ]


def _move_findings(
    moves: Sequence[Move],
    results: Mapping[str, Mapping[str, PathInfo]],
    replace_stale: bool,
    desired: Mapping[str, Desired],
) -> list[Finding]:
    found: list[Finding] = []
    for move, source, target in move_paths(moves):
        if move.carried:
            continue
        if move.kind == VOLUME:
            dirs = desired[move.node].dirs
            source, target = data_spec(dirs, move.old), data_spec(dirs, move.new)
            src = results.get(move.node, {}).get(source)
            dst = results.get(move.node, {}).get(target)
            label = ", ".join(move.services)
            if src is not None and not src.has_data:
                found.append(
                    Finding(
                        Level.WARN,
                        move.node,
                        label,
                        f"{key_label(move.old)} is {src.kind}: nothing to copy",
                    )
                )
            if dst is not None and dst.kind in ("broken", "other", "file") and is_volume(move.old):
                found.append(
                    Finding(Level.BLOCK, move.node, label, f"{target} already exists as {dst.kind}")
                )
            elif dst is not None and dst.has_data:
                found.append(
                    _stale(
                        replace_stale,
                        move.node,
                        label,
                        f"{key_label(move.new)} already has data ({describe(dst)}); it will be "
                        f"archived to {archive_path(dirs, move.new)}-<timestamp> before the copy",
                        there=dst,
                    )
                )
            continue
        src = results.get(move.node, {}).get(source)
        dst = results.get(move.node, {}).get(target)
        label = ", ".join(move.services) if move.kind == DATA else ""
        if src is not None and src.kind == "broken":
            found.append(
                Finding(
                    Level.BLOCK,
                    move.node,
                    label,
                    f"{source} is a broken symlink (→ {src.link or '?'})",
                )
            )
        elif src is not None and src.is_symlink and not src.link.startswith("/"):
            found.append(
                Finding(
                    Level.BLOCK,
                    move.node,
                    label,
                    f"{source} is a relative symlink (→ {src.link}); moving or renaming a relative "
                    "symlink would break its target",
                )
            )
        elif src is not None and not src.has_data:
            what = "cannot be inspected" if src.kind == "unreadable" else f"is {src.kind}"
            found.append(Finding(Level.WARN, move.node, label, f"{source} {what}: nothing to move"))
        if dst is None or source == target:  # the same: an earlier move takes it, this one back
            continue
        if dst.kind in ("broken", "other", "file"):
            found.append(
                Finding(Level.BLOCK, move.node, label, f"{target} already exists as {dst.kind}")
            )
        elif dst.kind == "unreadable":
            found.append(
                Finding(
                    Level.WARN,
                    move.node,
                    label,
                    f"{target} cannot be inspected (permission denied)",
                )
            )
        elif dst.kind == "empty" and dst.is_symlink:
            found.append(
                Finding(
                    Level.BLOCK,
                    move.node,
                    label,
                    f"{target} is a symlink (→ {dst.link}); remove it first: a move puts the "
                    "folder itself there",
                )
            )
        elif dst.has_data and move.kind == DATA:
            # Archived inside the (post-move) managed root the rename lands in.
            archived = archive_path(desired[move.node].dirs, move.new)
            found.append(
                _stale(
                    replace_stale,
                    move.node,
                    label,
                    f"{target} already exists ({describe(dst)}); it will be archived to "
                    f"{archived}-<timestamp> before the move",
                    there=dst,
                )
            )
        elif dst.has_data and not under(source, target):
            found.append(
                Finding(
                    Level.BLOCK,
                    move.node,
                    "",
                    f"{move.kind} target {target} already exists ({describe(dst)}); move or "
                    "remove it by hand first",
                )
            )
    return found


def probe(remote: Remote, paths: Sequence[tuple[str, str]]) -> dict[str, PathInfo]:
    """paths: (path, mode) pairs; see _PROBE.

    Runs as the ssh user first (fast, no container). Any mode-``S`` path that is unreadable (e.g.
    a ``0700`` root/container-owned directory) or whose size could not be measured (e.g. a ``0700``
    subdirectory) is re-probed once in the read-only helper container as root.
    """
    if not paths:
        return {}
    results = parse_probe(remote.run_script(_PROBE, *(f"{mode}:{path}" for path, mode in paths)))
    need_root = [
        (path, mode)
        for path, mode in paths
        if mode == "S"
        and path in results
        and (
            results[path].kind == "unreadable"
            or (results[path].has_data and results[path].size is None)
        )
    ]
    if need_root:
        plain = [(p, m) for p, m in need_root if not results[p].is_symlink]
        linked = [(p, m) for p, m in need_root if results[p].is_symlink and results[p].real_path]
        if plain:
            results.update(_probe_as_root(remote, plain))
        for path, mode in linked:
            orig = results[path]
            probed = _probe_as_root(remote, [(orig.real_path, mode)])
            if orig.real_path in probed:
                info = probed[orig.real_path]
                results[path] = PathInfo(
                    kind=info.kind,
                    size=info.size,
                    newest=info.newest,
                    device=orig.device or info.device,
                    link=orig.link,
                    real_path=orig.real_path,
                )
    return results


def _probe_as_root(remote: Remote, paths: Sequence[tuple[str, str]]) -> dict[str, PathInfo]:
    """Re-probe unreadable mode-``S`` paths in a single read-only helper container."""
    root = posixpath.commonpath([posixpath.dirname(path) for path, _ in paths])
    try:
        existing = execute(
            [
                "sh",
                "-c",
                'd=$1; while [ ! -d "$d" ] && [ "$d" != / ]; do d=$(dirname "$d"); done; '
                'printf %s "$d"',
                "sh",
                root,
            ],
            "/",
            remote,
        )
        if existing.code == 0 and existing.stdout.strip():
            root = existing.stdout.strip()
        mapping: dict[str, str] = {}
        args: list[str] = []
        for path, mode in paths:
            rel = posixpath.relpath(path, root)
            inside = "/x" if rel == "." else f"/x/{rel}"
            mapping[inside] = path
            args.append(f"{mode}:{inside}")
        node_module.ensure_helper(remote)
        res = execute(
            docker.helper(root, _PROBE, *args, read_only=True, node=remote.host), "/", remote
        )
    except (RemoteError, node_module.NodeError) as exc:
        logger.debug("%s: root probe fallback failed: %s", remote.host, exc)
        return {}
    if res.code != 0:
        logger.debug("%s: root probe fallback exited %d: %s", remote.host, res.code, res.stderr)
        return {}
    return {
        mapping[inside]: info
        for inside, info in parse_probe(res.stdout).items()
        if inside in mapping
    }


def probe_volumes(remote: Remote, keys: Sequence[str]) -> dict[str, PathInfo]:
    """Volume keys -> missing, empty or dir (has data), with the size."""
    if not keys:
        return {}
    return parse_volumes(remote.run_script(docker.VOLUMES), keys)


def parse_volumes(output: str, keys: Sequence[str]) -> dict[str, PathInfo]:
    listed, _, usage = output.partition("--\n")
    existing = set(listed.split())
    sizes: dict[str, int | None] = {}
    try:
        for row in json.loads(usage or "{}").get("Volumes") or []:
            sizes[str(row.get("Name"))] = parse_size(str(row.get("Size", "")))
    except ValueError:
        pass
    result: dict[str, PathInfo] = {}
    for key in keys:
        name = volume_name(key)
        size = sizes.get(name)
        if name not in existing:
            result[key] = PathInfo("missing")
        else:
            result[key] = PathInfo("empty" if size == 0 else "dir", size=size)
    return result


def parse_size(text: str) -> int | None:
    """Docker's sizes: 0B, 3B, 12.3kB, 1.049MB, 2GB (powers of 1000)."""
    match = re.fullmatch(r"([\d.]+)\s*([kKMGT]?)B", text.strip())
    if not match:
        return None
    scale = {"": 1, "k": 10**3, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}
    return int(float(match[1]) * scale[match[2]])


def parse_probe(output: str) -> dict[str, PathInfo]:
    result: dict[str, PathInfo] = {}
    for line in output.splitlines():
        fields = line.split("\t")
        path, kind, size, newest, device, link, real = [*fields, "", "", "", "", ""][:7]
        result[path] = PathInfo(
            kind=kind,
            size=int(size) if size else None,
            newest=datetime.fromtimestamp(int(newest), UTC) if newest else None,
            device=device.strip(),
            link=link.strip(),
            real_path=real.strip(),
        )
    return result


def _findings_for(
    op: Operation,
    desired: Mapping[str, Desired],
    recorded: Mapping[str, NodeState | None],
    results: Mapping[str, Mapping[str, PathInfo]],
    replace_stale: bool,
    arriving: Mapping[str, set[str]],
) -> list[Finding]:
    found: list[Finding] = []

    def info(node: str, path: str) -> PathInfo | None:
        return results.get(node, {}).get(path)

    def missing_outside(node: str, service: str) -> None:
        for path in _outside_root(desired[node], service):
            p = info(node, path)
            if p and p.kind in ("missing", "broken"):
                what = "is a broken symlink" if p.kind == "broken" else "does not exist"
                found.append(
                    Finding(
                        Level.BLOCK,
                        node,
                        service,
                        f"{path} {what}; nothing creates it (Docker would make an empty "
                        "root-owned directory)",
                    )
                )

    def missing_devices(node: str, service: str) -> None:
        for path in _devices(desired[node], service):
            p = info(node, path)
            if p and p.kind in ("missing", "broken"):
                what = "is a broken symlink" if p.kind == "broken" else "does not exist"
                found.append(
                    Finding(
                        Level.BLOCK,
                        node,
                        service,
                        f"device {path} {what} on {node}",
                    )
                )

    def missing_files(node: str, service: str) -> None:
        for path in _file_binds(desired[node], service):
            p = info(node, path)
            if p is None or any(under(path, a) or path == a for a in arriving.get(node, ())):
                continue
            if p.kind == "broken":
                message = f"{path} is a broken symlink; fix it before starting {service}"
            elif p.kind == "missing":
                message = (
                    f"{path} does not exist and looks like a file; create it on {node} first "
                    "(Docker would make a folder in its place), or mkdir it if it is a folder"
                )
            elif p.kind == "empty":
                found.append(
                    Finding(
                        Level.WARN,
                        node,
                        service,
                        f"{path} looks like a file but is an empty folder (Docker makes one for "
                        "a missing file); replace it if it should be a file",
                    )
                )
                continue
            else:
                continue
            found.append(Finding(Level.BLOCK, node, service, message))

    match op:
        case Add(service, node):
            missing_outside(node, service)
            missing_devices(node, service)
            missing_files(node, service)
            for path in _data_paths(desired[node], service):
                p = info(node, path)
                if p and p.has_data:
                    found.append(
                        Finding(
                            Level.INFO,
                            node,
                            service,
                            f"{path} already has data ({describe(p)}); it will be used",
                        )
                    )
            for key in _volume_keys(desired[node], service):
                p = info(node, key)
                if p and p.has_data:
                    found.append(
                        Finding(
                            Level.INFO,
                            node,
                            service,
                            f"{key_label(key)} already has data ({describe(p)}); it will be used",
                        )
                    )
        case Update(service, node):
            missing_outside(node, service)
            missing_devices(node, service)
            missing_files(node, service)
        case Migrate(_, source, target, removed, added):
            seen_src: set[str] = set()
            seen_dst: set[str] = set()
            svc_label = ", ".join(removed)
            first_svc = service_name(removed[0]) if removed else ""
            for service in added:
                missing_outside(target, service)
                missing_devices(target, service)
                missing_files(target, service)
            source_paths = migrate_source_paths(op, desired, recorded)
            for path in source_paths:
                if path in seen_src:
                    continue
                linked = _linked_ancestor(desired[source].dirs, path, results.get(source, {}))
                if linked:
                    seen_src.add(path)
                    found.append(
                        Finding(
                            Level.BLOCK,
                            source,
                            svc_label,
                            f"{path} is under symlinked directory {linked}; migrating through a "
                            "symlinked parent directory is not supported",
                        )
                    )
                    continue
                p = info(source, path)
                if not p or p.kind == "unreadable":
                    continue
                if p.kind == "broken":
                    seen_src.add(path)
                    found.append(
                        Finding(
                            Level.BLOCK,
                            source,
                            svc_label,
                            f"{path} is a broken symlink (→ {p.link or '?'}) on {source}; "
                            f"fix it or pass --no-migrate {first_svc}",
                        )
                    )
                elif p.kind == "missing":
                    seen_src.add(path)
                    found.append(
                        Finding(
                            Level.BLOCK,
                            source,
                            svc_label,
                            f"{path} is missing on {source} (unmounted disk?); create it on "
                            f"{source} if it should start empty, or pass --no-migrate {first_svc}",
                        )
                    )
                elif p.is_symlink:
                    seen_src.add(path)
                    if p.kind == "file":
                        found.append(
                            Finding(
                                Level.BLOCK,
                                source,
                                svc_label,
                                f"{path} is a symlink to a file (→ {p.link}); migrating a "
                                "symlinked file is not supported",
                            )
                        )
                    elif any(under(path, other) for other in source_paths):
                        # Copied with the mount around it, as the link it is.
                        found.append(
                            Finding(
                                Level.BLOCK,
                                source,
                                svc_label,
                                f"{path} is a symlink (→ {p.link}) inside another mount being "
                                f"migrated, so only the link would be copied; replace it with a "
                                f"real folder, or mount {p.real_path or p.link} directly",
                            )
                        )
                    elif not p.link.startswith("/"):
                        found.append(
                            Finding(
                                Level.BLOCK,
                                source,
                                svc_label,
                                f"{path} is a relative symlink (→ {p.link}); replace it with an "
                                f"absolute symlink or real folder before migrating",
                            )
                        )
                    else:
                        real = p.real_path or p.link
                        size_note = f" ({describe(p)})" if p.has_data else " (empty)"
                        found.append(
                            Finding(
                                Level.WARN,
                                source,
                                svc_label,
                                f"{path} is a symlink to {real}{size_note}; apply copies the "
                                f"real data as a real folder on {target} and archives only the "
                                f"symlink on {source} ({real} stays untouched and archive prune "
                                "never deletes it)",
                            )
                        )
                elif not p.has_data:
                    seen_src.add(path)
                    found.append(
                        Finding(
                            Level.WARN,
                            source,
                            svc_label,
                            f"{path} is {p.kind} on the source: nothing to copy",
                        )
                    )
            for key in (key for key in op.source_data if is_volume(key)):
                p = info(source, key)
                if not p or p.has_data:
                    continue
                if p.kind == "missing":
                    found.append(
                        Finding(
                            Level.BLOCK,
                            source,
                            svc_label,
                            f"{key_label(key)} is missing on {source}; create it if it should "
                            f"start empty, or pass --no-migrate {first_svc}",
                        )
                    )
                else:
                    found.append(
                        Finding(
                            Level.WARN,
                            source,
                            svc_label,
                            f"{key_label(key)} is {p.kind} on the source: nothing to copy",
                        )
                    )
            for service in added:
                for key in _volume_keys(desired[target], service):
                    p = info(target, key)
                    if key in seen_dst or not p or not p.has_data:
                        continue
                    seen_dst.add(key)
                    found.append(
                        _stale(
                            replace_stale,
                            target,
                            service,
                            f"{key_label(key)} already exists on the target ({describe(p)}); it "
                            f"will be archived to "
                            f"{archive_path(desired[target].dirs, key)}-<timestamp> "
                            "before the copy",
                        )
                    )
            targets = [
                (service, path)
                for service in added
                for path in _data_paths(desired[target], service)
            ]
            for service, path in targets:
                p = info(target, path)
                if p is None or path in seen_dst:
                    continue
                seen_dst.add(path)
                linked = _linked_ancestor(desired[target].dirs, path, results.get(target, {}))
                if linked:
                    found.append(
                        Finding(
                            Level.BLOCK,
                            target,
                            service,
                            f"{path} is under symlinked directory {linked}; migrating through a "
                            "symlinked parent directory is not supported",
                        )
                    )
                    continue
                if p.is_symlink and p.kind == "empty":
                    found.append(
                        Finding(
                            Level.INFO,
                            target,
                            service,
                            f"{path} is a symlink to {p.real_path} (empty); the data goes there",
                        )
                    )
                    continue
                if p.kind in ("broken", "other"):
                    found.append(
                        Finding(
                            Level.BLOCK, target, service, f"{path} exists on the target as {p.kind}"
                        )
                    )
                elif p.kind == "unreadable":
                    found.append(
                        Finding(
                            Level.WARN,
                            target,
                            service,
                            f"{path} on the target cannot be inspected (permission denied)",
                        )
                    )
                elif p.has_data:
                    found.append(
                        _stale(
                            replace_stale,
                            target,
                            service,
                            f"{path} already exists on the target ({describe(p)}); it will be "
                            f"archived to {_archive_prefix(desired[target], path)}-<timestamp> "
                            "before the copy",
                            there=p,
                        )
                    )
        case Restore(service, node, entries=entries):
            dirs = desired[node].dirs
            for _, key in entries:
                p = info(node, data_spec(dirs, key))
                if p and p.has_data:
                    found.append(
                        _stale(
                            replace_stale,
                            node,
                            service,
                            f"{key_label(key)} already has data ({describe(p)}); it will be "
                            f"archived to {archive_path(dirs, key)}-<timestamp> before the "
                            f"restore (or --fresh {service} uses it as it is)",
                            there=p,
                        )
                    )
        case Remove():
            pass
    return found


def _stale(
    replace_stale: bool, node: str, label: str, message: str, there: PathInfo | None = None
) -> Finding:
    """Data already where a copy, move or restore puts its own: archived first, which
    --replace-stale has to allow. Behind a symlink (``there``) it always blocks: only the link
    would be archived, and the new data would land on the managed root, not where it goes."""
    if there is not None and there.is_symlink:
        what, _, _ = message.partition("; it will be archived")
        message = (
            f"{what}, through a symlink to {there.real_path or there.link}; empty that folder "
            "or remove the link first (--replace-stale does not replace data behind a symlink)"
        )
        return Finding(Level.BLOCK, node, label, message)
    return Finding(
        Level.INFO if replace_stale else Level.BLOCK,
        node,
        label,
        message,
        flag="" if replace_stale else "--replace-stale",
    )


def describe(p: PathInfo) -> str:
    parts = [p.kind if p.kind != "dir" else "directory"]
    if p.size is not None:
        parts.append(human_size(p.size))
    if p.newest is not None:
        parts.append(f"last modified {p.newest:%Y-%m-%d}")
    return ", ".join(parts)


def _archive_prefix(desired: Desired, path: str) -> str:
    target = PurePosixPath(path)
    for root in desired.dirs.root_paths:
        if target.is_relative_to(root):
            return archive_path(root, str(target.relative_to(root)))
    root = desired.dirs.primary_root
    return archive_path(root, str(target.relative_to(root)))


def _binds(desired: Desired, service: str) -> list[str]:
    definition = desired.service_config(service)
    sources: list[str] = []
    for mount in definition.get("volumes") or []:
        if mount.get("type") == "bind" and mount["source"] not in sources:
            sources.append(mount["source"])
    return sources


def _in_bundle(desired: Desired, path: str) -> bool:
    """Whether ``path`` is inside DEPLOY_DIR and provided by the bundle apply is about to upload."""
    deploy = PurePosixPath(desired.dirs.deploy_dir)
    target = PurePosixPath(path)
    if not target.is_relative_to(deploy):
        return False
    if target == deploy:
        return True
    rel = target.relative_to(deploy).as_posix()
    return rel in desired.files or any(f.startswith(rel + "/") for f in desired.files)


def _file_binds(desired: Desired, service: str) -> list[str]:
    """Bind mounts inside a managed root (not from the bundle) that look like single files."""
    return [
        source
        for source in _binds(desired, service)
        if _looks_like_file(source)
        and any(PurePosixPath(source).is_relative_to(root) for root in desired.dirs.root_paths)
        and not _in_bundle(desired, source)
    ]


def _arriving(
    operations: Sequence[Operation],
    desired: Mapping[str, Desired],
    recorded: Mapping[str, NodeState | None],
) -> dict[str, set[str]]:
    """Node -> the paths migrates and restores put there before anything starts."""
    found: dict[str, set[str]] = {}
    for op in operations:
        match op:
            case Migrate(_, source, target, removed):
                state = recorded.get(source)
                have = state.services if state else {}
                node, keys = (
                    target,
                    [k for s in removed if s in have for k in have[s].data_paths if k in op.data],
                )
            case Restore(_, node, entries=entries):
                keys = [key for _, key in entries if not is_volume(key)]
            case _:
                continue
        found.setdefault(node, set()).update(data_spec(desired[node].dirs, key) for key in keys)
    return found


def _linked_ancestor(dirs: Dirs, path: str, probed: Mapping[str, PathInfo]) -> str:
    """The symlinked folder between the managed root and ``path``, with where it goes, or ""."""
    for folder in _managed_ancestors(dirs, path):
        p = probed.get(folder)
        if p is not None and p.is_symlink:
            return f"{folder} (→ {p.link})"
    return ""


def _managed_ancestors(dirs: Dirs, path: str) -> list[str]:
    """Strict intermediate directories between the containing managed root and ``path``."""
    target = PurePosixPath(path)
    for root in dirs.root_paths:
        base = PurePosixPath(root)
        if target != base and target.is_relative_to(base):
            rel_parts = target.relative_to(base).parts
            return [str(base.joinpath(*rel_parts[:i])) for i in range(1, len(rel_parts))]
    return []


def _outside_root(desired: Desired, service: str) -> list[str]:
    roots = desired.dirs.root_paths
    return [
        s
        for s in _binds(desired, service)
        if not any(PurePosixPath(s).is_relative_to(root) for root in roots)
        and not _in_bundle(desired, s)
    ]


def _devices(desired: Desired, service: str) -> list[str]:
    """Host paths of ``devices:`` entries (``/dev/dri``, ``/dev/net/tun``, ...)."""
    definition = desired.service_config(service)
    sources: list[str] = []
    for device in definition.get("devices") or []:
        if isinstance(device, Mapping):
            source = device.get("source")
        elif isinstance(device, str):
            source = device.split(":", 1)[0]
        else:
            source = None
        # Not a path: a CDI device (nvidia.com/gpu=all), which Docker looks up itself.
        if isinstance(source, str) and source.startswith("/") and source not in sources:
            sources.append(source)
    return sources


def _volume_keys(desired: Desired, service: str) -> list[str]:
    found = desired.state.services.get(service)
    return [volume_key(volume) for volume in found.volumes] if found else []


def _data_paths(desired: Desired, service: str) -> list[str]:
    found = desired.state.services.get(service)
    return [data_spec(desired.dirs, key) for key in found.data_paths] if found else []


def migrate_source_paths(
    op: Migrate, desired: Mapping[str, Desired], recorded: Mapping[str, NodeState | None]
) -> list[str]:
    """What a migrate copies: the leaving services' data paths, under the source's own names, in
    its post-move layout (the desired roots)."""
    state = recorded.get(op.source)
    if state is None or op.source not in desired:
        return []
    names = dict(op.renamed)
    dirs = desired[op.source].dirs
    keys = dict.fromkeys(
        data_path
        for service in op.removed
        if service in state.services
        for data_path in state.services[service].data_paths
    )
    return [data_spec(dirs, names.get(key, key)) for key in keys]
