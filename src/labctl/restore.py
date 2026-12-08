"""Restoring archived data to a service that is added to a node.

apply never deletes data: what no service uses any more is archived to APPDATA_DIR/.labctl/archive
(a volume as files), each entry with a sidecar, ``<entry>.labctl.json``: the node, the apply's
stamp, why it was archived, and every mount it held (service, stack, container path, data key).
That is what makes an archive restorable.

When a stateful service is added to a node and the nodes read hold archived copies of its data,
the newest copy is restored by default: the copies are matched by service and container path (the
same identity as renames), so ``volume:lab-node-a_db`` restores into ``lab-node-b_db`` and
``plexms/`` into ``plex/``. In a terminal the plan asks; ``--fresh SERVICE`` starts empty and
``--restore SERVICE@STAMP`` picks a copy.

Discovery reads the nodes (read-only); the rest is pure.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from labctl.layout import ARCHIVE_DIR
from labctl.planner import Add, Plan, Restore
from labctl.remote import Remote, RemoteError
from labctl.state import NodeState, is_volume, service_name, split_data_key, under
from labctl.text import human_size, plural

# $1: APPDATA_DIR. Each sidecar whose entry is still there: entry, size, is_link, then JSON.
_LIST = f"""\
cd "$1/{ARCHIVE_DIR}" 2>/dev/null || exit 0
find . -name '*.labctl.json' -type f | while IFS= read -r f; do
  e=${{f%.labctl.json}}
  [ -e "$e" ] || [ -L "$e" ] || continue
  is_link=0; [ -L "$e" ] && is_link=1
  printf '%s\\t%s\\t%s\\t' "${{e#./}}" "$(du -sb "$e" 2>/dev/null | cut -f1)" "$is_link"
  tr -d '\\n' < "$f"
  echo
done
"""


@dataclass(frozen=True)
class Archived:
    """One archive entry and what its sidecar says."""

    node: str
    root: str  # the node's APPDATA_DIR
    entry: str  # under archive/
    size: int | None
    data: Mapping[str, object]
    is_link: bool = False

    @property
    def stamp(self) -> str:
        return str(self.data.get("stamp", ""))

    @property
    def reason(self) -> str:
        return str(self.data.get("reason", ""))


@dataclass(frozen=True)
class Copy:
    """A restorable copy of one service's data: the entries one apply archived on one node."""

    source: str
    stamp: str
    reason: str
    root: str
    entries: tuple[tuple[str, str], ...]  # (entry, data key on the target)
    size: int | None
    symlink_only: bool = False
    roots: tuple[str, ...] = ()  # each entry's root, when they are not all in ``root``

    def describe(self) -> str:
        at = f"{self.stamp[:4]}-{self.stamp[4:6]}-{self.stamp[6:8]} {self.stamp[9:11]}:"
        at += self.stamp[11:13]
        size = f", {human_size(self.size)}" if self.size is not None else ""
        return f"{self.source}'s archive {self.stamp} ({self.reason} {at}{size})"


def find_archives(
    roots: Mapping[str, str | Sequence[str]], remote: Callable[[str], Remote]
) -> list[Archived]:
    """
    Every described archive entry on the nodes (read-only).

    Args:
        roots (Mapping[str, str | Sequence[str]]):
            Each node's managed root(s), by node.
        remote (Callable[[str], Remote]):
            The node's shell, by node name.

    Returns:
        list[Archived]:
            Each entry with a sidecar. A node that cannot be read is skipped: its archive is just
            not offered.
    """
    found: list[Archived] = []
    for node, raw_roots in sorted(roots.items()):
        root_list = (raw_roots,) if isinstance(raw_roots, str) else tuple(dict.fromkeys(raw_roots))
        for root in root_list:
            try:
                output = remote(node).run_script(_LIST, root)
            except RemoteError:
                break
            found += parse_archives(node, root, output)
    return found


def parse_archives(node: str, root: str, output: str) -> list[Archived]:
    found = []
    for line in output.splitlines():
        entry, _, rest = line.partition("\t")
        size, _, tail = rest.partition("\t")
        is_link = False
        if tail.startswith(("0\t", "1\t")):
            flag, _, text = tail.partition("\t")
            is_link = flag == "1"
        else:
            text = tail
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if isinstance(data, dict) and entry:
            found.append(
                Archived(
                    node,
                    root,
                    entry,
                    int(size) if size.isdigit() else None,
                    data,
                    is_link=is_link or bool(data.get("symlink")),
                )
            )
    return found


def copies_for(
    node: str,
    service: str,
    state: NodeState,
    archived: Iterable[Archived],
    *,
    include_cross_node_symlinks: bool = False,
) -> list[Copy]:
    """
    The restorable copies of a service's data, matched by service and container path.

    Args:
        node (str):
            The node the service is added to.
        service (str):
            The service.
        state (NodeState):
            The node as the repo wants it.
        archived (Iterable[Archived]):
            The archive entries found (failed copies are left out).

    Returns:
        list[Copy]:
            One per (node, stamp) whose entries map onto the service's mounts, newest first.
    """
    wanted = state.services.get(service)
    if wanted is None or not wanted.stateful:
        return []
    want = dict(wanted.mounts)  # container path -> data key
    groups: dict[tuple[str, str], list[tuple[Archived, str, bool]]] = {}
    for item in archived:
        if item.reason == "failed":
            continue
        mounts = item.data.get("mounts")
        for mount in mounts if isinstance(mounts, list) else []:
            if not isinstance(mount, dict) or mount.get("service") != wanted.name:
                continue
            if not wanted.same_app(str(mount.get("stack", "")), str(mount.get("image", ""))):
                continue
            target = str(mount.get("target", ""))
            if target not in want:
                continue
            key = restored_key(
                str(item.data.get("key", "")), str(mount.get("key", "")), want[target]
            )
            if key is not None:
                same_stack = bool(wanted.stack and mount.get("stack") == wanted.stack)
                groups.setdefault((item.node, item.stamp), []).append((item, key, same_stack))
    copies: list[tuple[bool, Copy]] = []
    for (source, stamp), pairs in groups.items():
        placed = sorted({(item.entry, key, item.root) for item, key, _ in pairs})
        items = {(item.root, item.entry): item for item, _, _ in pairs}
        if len(items) != len(placed):
            continue  # one entry would go to two places
        roots = tuple(root for _, _, root in placed)
        sizes = [item.size for item in items.values()]
        first = next(iter(items.values()))
        same_stack = any(flag for _, _, flag in pairs)
        symlink_only = source != node and any(item.is_link for item in items.values())
        if symlink_only and not include_cross_node_symlinks:
            continue
        copies.append(
            (
                same_stack,
                Copy(
                    source,
                    stamp,
                    first.reason,
                    first.root,
                    tuple((entry, key) for entry, key, _ in placed),
                    sum(size for size in sizes if size is not None)
                    if any(size is not None for size in sizes)
                    else None,
                    symlink_only=symlink_only,
                    roots=roots if len(set(roots)) > 1 else (),
                ),
            )
        )
    copies.sort(key=lambda pair: (pair[0], pair[1].stamp, pair[1].source != node), reverse=True)
    return [copy for _, copy in copies]


def restored_key(entry_key: str, mount_key: str, wanted: str) -> str | None:
    """Where an archive entry goes: the entry archived ``entry_key``, the service mounted
    ``mount_key`` (the entry itself, or inside it) and now wants ``wanted`` at that path."""
    if mount_key == entry_key:
        return wanted
    if is_volume(entry_key) or is_volume(wanted) or not under(mount_key, entry_key):
        return None
    _, entry_rel = split_data_key(entry_key)
    _, mount_rel = split_data_key(mount_key)
    want_var, want_rel = split_data_key(wanted)
    inner = str(PurePosixPath(mount_rel).relative_to(entry_rel))
    if want_rel == inner or not want_rel.endswith("/" + inner):
        return None  # the layout inside it changed: nothing to map it to
    base = want_rel.removesuffix("/" + inner)
    return f"{want_var}:{base}" if want_var else base


# Asked in a terminal: the copy to restore, or None to start fresh.
Ask = Callable[[str, str, Sequence[Copy]], Copy | None]


@dataclass(frozen=True)
class Restores:
    operations: tuple[Restore, ...] = ()
    chosen: tuple[str, ...] = ()  # SERVICE@STAMP for each restore
    fresh: tuple[str, ...] = ()  # the services that start empty
    notes: tuple[str, ...] = ()  # said in the plan: what was decided, how to decide otherwise
    errors: tuple[str, ...] = ()  # a --restore that names no copy


def plan_restores(
    plan: Plan,
    desired: Mapping[str, NodeState],
    archived: Sequence[Archived],
    fresh: Iterable[str] = (),
    restore: Iterable[str] = (),
    ask: Ask | None = None,
) -> Restores:
    """
    Restores for the services the plan adds that have archived copies of their data.

    Args:
        plan (Plan):
            The plan; each Add of a stateful service is looked at.
        desired (Mapping[str, NodeState]):
            Every node as the repo wants it.
        archived (Sequence[Archived]):
            The archive entries found.
        fresh (Iterable[str]):
            ``--fresh``: services that start empty (default: none).
        restore (Iterable[str]):
            ``--restore``: SERVICE (the newest copy) or SERVICE@STAMP (default: none).
        ask (Ask | None):
            Asks which copy in a terminal; None takes the newest and says so (default: None).

    Returns:
        Restores:
            The Restore operations, the choices made (to plan again under the lock), notes for
            the plan, and errors for a ``--restore`` that names no copy.
    """
    fresh, picks = set(fresh), dict(_pick(pick) for pick in restore)
    operations: list[Restore] = []
    chosen: list[str] = []
    starting_fresh: list[str] = []
    notes: list[str] = []
    errors: list[str] = []
    for op in plan.operations:
        if not isinstance(op, Add):
            continue
        short = service_name(op.service)
        all_copies = copies_for(
            op.node, op.service, desired[op.node], archived, include_cross_node_symlinks=True
        )
        copies = [copy for copy in all_copies if not copy.symlink_only]
        blocked_links = [copy for copy in all_copies if copy.symlink_only]
        name = f"{op.service} on {op.node}"
        picked = picks.get(op.service) or picks.get(short) or ""
        explicit = op.service in picks or short in picks
        if picked:
            link_hit = next((copy for copy in blocked_links if copy.stamp == picked), None)
            if link_hit is not None:
                errors.append(
                    f"--restore {op.service}@{picked}: {link_hit.source}'s archive holds only a "
                    f"symlink (not the data) and cannot be restored to {op.node}"
                )
                continue
        if not copies:
            if explicit and blocked_links:
                link_hit = blocked_links[0]
                errors.append(
                    f"--restore {op.service}: {link_hit.source}'s archive {link_hit.stamp} holds "
                    f"only a symlink (not the data) and cannot be restored to {op.node}"
                )
            elif op.service in picks or short in picks:
                errors.append(f"--restore {op.service}: no archived copy of its data")
            elif blocked_links:
                link_hit = blocked_links[0]
                notes.append(
                    f"{name}: {link_hit.source}'s archive {link_hit.stamp} holds only a symlink "
                    f"(not the data) and cannot be restored to {op.node}"
                )
            continue
        copy: Copy | None
        if op.service in fresh or short in fresh:
            copy = None
        elif picked:
            copy = next((copy for copy in copies if copy.stamp == picked), None)
            if copy is None:
                stamps = ", ".join(copy.stamp for copy in copies)
                errors.append(f"--restore {op.service}@{picked}: copies: {stamps}")
                continue
        elif newer := [c for c in blocked_links if c.stamp > copies[0].stamp]:
            # Never an older copy unasked: the newest data is where the link goes.
            newer_link = max(newer, key=lambda c: c.stamp)
            errors.append(
                f"{name}: the newest archive, {newer_link.source}'s {newer_link.stamp}, holds only "
                f"a symlink (not the data); --restore {op.service}@{copies[0].stamp} restores the "
                f"older copy, --fresh {op.service} starts it empty"
            )
            continue
        elif ask is not None and not explicit:
            copy = ask(op.service, op.node, copies)
        else:
            copy = copies[0]
            notes.append(
                f"{name}: restoring the newest copy, {copy.describe()}; --fresh {op.service} "
                "starts it empty"
            )
        if copy is None:
            starting_fresh.append(op.service)
            kept = plural(len(copies), "archived copy", "archived copies")
            notes.append(f"{name}: starts empty ({kept} kept)")
            continue
        chosen.append(f"{op.service}@{copy.stamp}")
        operations.append(
            Restore(
                op.service,
                op.node,
                copy.source,
                copy.stamp,
                copy.root,
                copy.entries,
                copy.reason,
                copy.size,
                copy.roots,
            )
        )
    return Restores(
        tuple(operations), tuple(chosen), tuple(starting_fresh), tuple(notes), tuple(errors)
    )


def _pick(text: str) -> tuple[str, str]:
    service, _, stamp = text.partition("@")
    return service, stamp
