"""Executing a plan on the nodes.

One run, in phases across the nodes it changes:

0. conflicts (see runtime.py), when the plan has any and they were confirmed: compose projects from
   elsewhere named like one of the node's stacks are taken down; containers in the way are
   stopped, their restart policy set to "no", and renamed when they hold a name a service needs.
1. migrates: on the source, stop the services that leave; copy their data (tar in the helper
   container, the source mounted read-only, relayed through this machine) into the target's
   APPDATA_DIR/.labctl/incoming/; compare checksums; rename it into place. A named volume is
   copied straight into the target's volume, created first with the labels compose looks for.
   The source copy is untouched until phase 3.
   restores: archived data back for services added (restore.py): on the same node a directory is
   moved back out of the archive; otherwise a copy, checked, the archive entry kept.
2. per node:
   a. stop: take down the stacks that go away (all of them when anything moves on the node), if
      they have containers;
   b. moves: root moves and data renames (a rename; to another filesystem, a checked copy whose
      original is deleted once the whole apply succeeded); a rename with a
      volume on either side (a service in another stack mounts another volume) is a copy;
   c. files: every top-level name in DEPLOY_DIR except .labctl and data goes to
      DEPLOY_DIR/.labctl/previous/ (the config backup), the bundle takes their place;
   d. up: the stacks that run after apply (see runtime.py; `up -d --remove-orphans`, compose
      itself recreates only what changed), then wait until their services run (and are healthy,
      where they have a healthcheck). Services publishing a port held outside Docker, and stopped
      services their restart policy leaves down, are created, not started. The other stacks get
      their files only (checked with `config`): a stack that was down stays down.
3. archive: data of removed services, the sources of migrates and the old side of volume renames
   go to APPDATA_DIR/.labctl/archive/<path>-<timestamp> (a volume: copied to volume-<name>-<ts>
   there, checked, then removed; one another container still uses stays). Each entry gets a sidecar,
   <entry>.labctl.json, saying what it held, for restoring it. Names the bundle does not have
   (stack files left from before, ...) go from .labctl/previous to
   DEPLOY_DIR/.labctl/archive/<name>-<timestamp>.
4. commit, then record: everything is up, so the caller commits what was applied (``commit_with``:
   the planned snapshot, on HEAD; nothing is committed before this point), then
   .labctl/applied.json (naming that commit and its apply tag), .labctl/managed and ~/.labctl-home
   on each node. The caller moves the branch and tags the commit once the nodes are unlocked. A
   node with nothing to change whose record names no commit this clone has (or none) gets the
   record only.

Every step that changes a node pushes its undo; on failure all of them run in reverse, so every node
of the run ends as it was: stacks that were up come back up, stacks that were down come back with
their containers stopped. Data is never deleted: only renamed (and renamed back on undo), a volume
removed only once its archive copy checks out (and recreated from it on undo), a volume this run
created removed on undo, and a migrate's copy that does not stay is archived as
`<path>-failed-<timestamp>`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from rich.markup import escape

from labctl import docker
from labctl.bundle import Desired, top_level
from labctl.collect import Collected, make_record
from labctl.layout import (
    ARCHIVE_DIR,
    FILES_ARCHIVE,
    HOME_POINTER,
    MANAGED,
    RECORD,
    SIDECAR,
    archive_name,
)
from labctl.moves import DATA, VOLUME, Move
from labctl.node import Node, NodeError
from labctl.planner import Migrate, Plan, Remove, Restore, archived_keys
from labctl.progress import Progress, Step, format_elapsed
from labctl.remote import node_remote
from labctl.repo import tag_name
from labctl.runtime import NodeRuntime
from labctl.stack import Snapshot, container_changes, not_up_again, parse_restarts, ps_rows
from labctl.state import (
    Dirs,
    NodeState,
    Scope,
    Service,
    Stack,
    data_spec,
    is_former,
    is_volume,
    key_label,
    key_root_and_rel,
    mount_spec,
    service_name,
    under,
    volume_key,
    volume_name,
)
from labctl.text import human_size
from labctl.transfer import (
    PRECOPY_THRESHOLD,
    DirectRsync,
    SyncResult,
    TransferProgress,
    human_count,
    make_clone_bars,
    make_transfer_bars,
    open_direct_rsync,
    transfer_data,
)

logger = logging.getLogger(__name__)

# Seconds a container without a healthcheck must have run before anything is archived: one that
# crashes as it starts is running for a moment first.
STEADY = 5

# $1: DEPLOY_DIR, then the names to set aside. The bundle is in .labctl/incoming.
_SWAP_IN = """\
set -e
cd "$1"; shift
rm -rf .labctl/previous; mkdir .labctl/previous
for name in "$@"; do
  if [ -e "$name" ] || [ -L "$name" ]; then mv -T -- "$name" ".labctl/previous/$name"; fi
done
for path in .labctl/incoming/* .labctl/incoming/.[!.]*; do
  if [ -e "$path" ] || [ -L "$path" ]; then mv -T -- "$path" "${path#.labctl/incoming/}"; fi
done
rmdir .labctl/incoming
"""

# $1: DEPLOY_DIR, then the bundle's names. Undoes _SWAP_IN.
_SWAP_OUT = """\
set -e
cd "$1"; shift
for name in "$@"; do rm -rf -- "$name"; done
for path in .labctl/previous/* .labctl/previous/.[!.]*; do
  if [ -e "$path" ] || [ -L "$path" ]; then mv -T -- "$path" "${path#.labctl/previous/}"; fi
done
"""

# (label, action) for each change made so far, undone in reverse on failure.
Undo = list[tuple[str, Callable[[], object]]]


class ApplyError(NodeError):
    pass


class RollbackFailed(ApplyError):
    """Apply failed and undoing it did too: the nodes need a look (their locks stay)."""


@dataclass(frozen=True)
class NodeWork:
    """What apply does on one node."""

    node: str
    desired: Desired
    old_dirs: Dirs  # where the node's files and data are now
    old_stacks: tuple[Stack, ...]  # the stacks in DEPLOY_DIR now
    old_projects: frozenset[str]  # those of them (by name) that have containers
    old_stack_of: Mapping[str, str]  # service -> its stack now
    moves: tuple[Move, ...]  # in order: each one's paths are as the ones before leave them
    # (data key, why): removed services' data, migrates leaving, the old side of a volume rename
    archive: tuple[tuple[str, str], ...]
    replace: tuple[str, ...]  # top-level names the bundle replaces or removes
    discard: tuple[str, ...]  # of those, the ones the bundle does not have: archived
    keep_drift: bool  # files were edited on the node: archive them before they are replaced
    # What runs: which stacks are up after apply, and what is in the way (runtime.analyse).
    runtime: NodeRuntime = NodeRuntime()
    # Nothing to change, but the node's record names no commit yet: only the record is written.
    record_only: bool = False
    old_services: Mapping[str, Service] = field(default_factory=dict)  # as recorded (sidecars)
    # Projects running from DEPLOY_DIR whose files are gone and that no stack of the bundle has:
    # taken down by name, for good (nothing could bring them back).
    trash: tuple[str, ...] = ()
    # Volumes marked ``external: true`` in recorded state: never removed by archive.
    old_external_volumes: frozenset[str] = frozenset()
    # Stacks on this node whose services, networks, volumes, and files are completely unchanged.
    unchanged_stacks: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Folder:
    """A directory of a migrate: under its root on the source and on the target."""

    src_rel: str
    dst_rel: str
    dst_key: str


@dataclass(frozen=True)
class _Staged:
    """A copy on the target, still to be put in place: ``name`` in ``staging``, under ``root``."""

    root: str
    staging: str
    name: str
    folder: _Folder


@dataclass
class _MigrateJob:
    """One migrate as it runs. What is copied leaves ``batches`` and ``streams`` for ``staged``."""

    op: Migrate
    source: Node
    target: Node
    src: NodeWork
    dst: NodeWork
    label: str
    section: str
    staging: str  # on the target, under each root used (a pre-copy has its own)
    running: list[tuple[str, list[str]]]  # (stack, services) to stop on the source
    batches: dict[tuple[str, str], list[_Folder]] = field(
        default_factory=dict
    )  # by (from, to) root
    streams: list[tuple[str, str]] = field(default_factory=list)  # (source key, target key)
    into_link: dict[str, str] = field(default_factory=dict)  # target key -> the folder it links to
    staged: list[_Staged] = field(default_factory=list)
    stagings: dict[tuple[str, str], None] = field(default_factory=dict)  # (root, folder) used

    @property
    def src_dirs(self) -> Dirs:
        return self.src.old_dirs

    @property
    def dst_dirs(self) -> Dirs:
        return self.dst.desired.dirs


def _migrate_and_move(node: str, migrates: list[Migrate], moves: tuple[Move, ...]) -> str:
    """Why a migrate and a move on one node are refused, and how to do them in two applies."""
    services = ", ".join(sorted({s for m in migrates for s in (*m.removed, *m.added)}))
    ways = ", ".join(
        f"{m.source} → {m.target}" for m in sorted(migrates, key=lambda m: (m.source, m.target))
    )
    what = "; ".join(
        f"{move.old} → {move.new}" for move in moves if move.node == node and not move.carried
    )
    return (
        f"{node}: {services} migrate ({ways}) while {node} also moves data ({what}); labctl does "
        f"one per apply. Keep {services} where {'it is' if ',' not in services else 'they are'} "
        "in the lab config, apply the move, then migrate in a second apply"
    )


def node_work(plan: Plan, collected: Collected, scope: Scope) -> list[NodeWork]:
    """
    What apply does on each in-scope node it changes.

    Args:
        plan (Plan):
            The plan.
        collected (Collected):
            What plan collected.
        scope (Scope):
            The nodes that may change.

    Returns:
        list[NodeWork]:
            In name order. ``runtime`` is filled in afterwards: what is in the way depends on which
            nodes change.

    Raises:
        ApplyError:
            A migrate and a move on one node (one per apply).
    """
    moved = {move.node for move in plan.moves}
    work = []
    for node, view in sorted(collected.nodes.items()):
        desired, recorded = view.desired, view.recorded
        if not scope.in_scope(node) or recorded is None:
            continue
        on_node = view.on_node.files if view.on_node else {}
        names = view.on_node.names if view.on_node else {}
        ops = [op for op in plan.operations if node in op.nodes]
        migrates = [op for op in ops if isinstance(op, Migrate)]
        if migrates and node in moved:
            raise ApplyError(_migrate_and_move(node, migrates, plan.moves))
        moves = tuple(move for move in plan.moves if move.node == node and not move.carried)
        present = {name for name, kind in names.items() if kind != "data"} | set(top_level(on_node))
        discard = tuple(sorted(present - set(desired.top_level)))
        trash = tuple(name for name in view.gone if name not in desired.state.stacks)
        changed = (
            dict(on_node) != desired.files or view.source != "node" or bool(discard) or bool(trash)
        )
        record_only = not (ops or moves or changed)
        if record_only and not view.untracked:
            continue
        old_dirs = view.recorded_dirs or desired.dirs
        ext_volumes = frozenset(v.name for v in recorded.volumes.values() if v.external)
        archive = [(key, "removed") for op in ops if isinstance(op, Remove) for key in op.archive]
        archive += [
            (key, "migrated")
            for op in migrates
            if op.source == node
            for key in op.archive
            if not (is_volume(key) and volume_name(key) in ext_volumes)
        ]
        archive += [
            (move.old, "renamed")
            for move in moves
            if move.kind == VOLUME
            and not is_former(move.old)
            and not (is_volume(move.old) and volume_name(move.old) in ext_volumes)
        ]
        unchanged_stacks = _unchanged_stacks(
            node,
            desired.state,
            recorded,
            ops,
            old_projects=frozenset(view.on_node.projects if view.on_node else ()),
            has_moves=bool(moves),
            keep_drift=bool(view.drift),
            from_node=view.source == "node",
        )
        work.append(
            NodeWork(
                node=node,
                desired=desired,
                old_dirs=old_dirs,
                old_stacks=tuple(recorded.stacks.values()),
                old_projects=frozenset(view.on_node.projects if view.on_node else ()),
                old_stack_of={name: s.stack for name, s in recorded.services.items()},
                moves=moves,
                archive=tuple(archive),
                replace=tuple(sorted(present | set(desired.top_level))),
                discard=discard,
                keep_drift=bool(view.drift),
                record_only=record_only,
                old_services=dict(recorded.services),
                trash=trash,
                old_external_volumes=ext_volumes,
                unchanged_stacks=unchanged_stacks,
            )
        )
    return work


def _unchanged_stacks(
    node: str,
    desired: NodeState,
    recorded: NodeState,
    ops: Sequence[object],
    *,
    old_projects: frozenset[str],
    has_moves: bool,
    keep_drift: bool,
    from_node: bool,
) -> frozenset[str]:
    """Stacks on ``node`` that already run with identical config and no planned operations."""
    if has_moves or keep_drift or not from_node:
        return frozenset()
    touched: set[str] = set()
    for op in ops:
        if isinstance(op, Migrate):
            if op.source == node:
                touched.update(
                    recorded.services[s].stack for s in op.removed if s in recorded.services
                )
            if op.target == node:
                touched.update(desired.services[s].stack for s in op.added if s in desired.services)
        elif isinstance(op, Restore):
            if op.node == node and op.service in desired.services:
                touched.add(desired.services[op.service].stack)
        elif hasattr(op, "service"):
            svc = op.service
            if svc in desired.services:
                touched.add(desired.services[svc].stack)
            if svc in recorded.services:
                touched.add(recorded.services[svc].stack)
    unchanged: set[str] = set()
    for name, stack in desired.stacks.items():
        if name in touched or name not in recorded.stacks or name not in old_projects:
            continue
        if recorded.stacks[name].files != stack.files:
            continue
        rec_svcs = {k: s.fingerprint for k, s in recorded.services.items() if s.stack == name}
        des_svcs = {k: s.fingerprint for k, s in desired.services.items() if s.stack == name}
        if rec_svcs != des_svcs:
            continue
        rec_nets = {
            k: (n.config, n.services) for k, n in recorded.networks.items() if n.stack == name
        }
        des_nets = {
            k: (n.config, n.services) for k, n in desired.networks.items() if n.stack == name
        }
        if rec_nets != des_nets:
            continue
        rec_vols = {k: (v.key, v.external) for k, v in recorded.volumes.items() if v.stack == name}
        des_vols = {k: (v.key, v.external) for k, v in desired.volumes.items() if v.stack == name}
        if rec_vols != des_vols:
            continue
        unchanged.add(name)
    return frozenset(unchanged)


def compose_labels(state: NodeState, key: str) -> dict[str, str]:
    """The labels compose looks for on a volume it is to use as its own (none: external)."""
    volume = state.volumes.get(volume_name(key))
    if volume is None or volume.external:
        return {}
    return docker.compose_volume_labels(volume.stack, volume.key)


@dataclass
class Executor:
    say: Callable[[str], None]
    wait: int = 120  # seconds for services to come up
    replace_stale: bool = False  # archive data already at a migrate's target
    when: datetime = field(default_factory=lambda: datetime.now(UTC))
    commit: str = ""  # the config repo's commit applied (named in each record)
    recorded: list[str] = field(default_factory=list)  # nodes whose record was written
    tree: str = ""  # the lab config's tree applied (named in archive sidecars)
    # Makes the commit once everything is up, before the records name it (sets ``commit``).
    commit_with: Callable[[], str] | None = None
    # The steps as they run (default: each finished step printed with ``say``).
    progress: Progress | None = None
    # Called when a rollback starts (the caller keeps signals from interrupting it).
    on_rollback: Callable[[], object] = lambda: None
    # Each node's containers before this run touched it.
    before: dict[str, Snapshot] = field(default_factory=dict)
    # True once a failed or interrupted run completed rollback without errors.
    rolled_back: bool = False
    # Probed sizes (node, data key) -> bytes, used for live progress ETA and pre-copy threshold.
    sizes: Mapping[tuple[str, str], int] = field(default_factory=dict)
    # Probed symlinked mounts (node, full host path) -> resolved target path.
    symlinks: Mapping[tuple[str, str], str] = field(default_factory=dict)
    # Also re-hash every file on disk on both nodes after transfer (slower; stream hash is default).
    verify_files: bool = False
    # Runtime downtime tracking for migrated services (stop on source -> running on target).
    _migrated_down: list[tuple[Migrate, float]] = field(default_factory=list, init=False)
    _stack_up_at: dict[tuple[str, str], float] = field(default_factory=dict, init=False)
    # (node, stack) apply began to bring up: from then on it may have containers apply added.
    _brought_up: set[tuple[str, str]] = field(default_factory=set, init=False)

    @property
    def steps(self) -> Progress:
        if self.progress is None:
            self.progress = Progress(self.say)
        return self.progress

    @property
    def stamp(self) -> str:
        return self.when.strftime("%Y%m%d-%H%M%S")

    def run(self, nodes: Mapping[str, Node], works: Sequence[NodeWork], plan: Plan) -> None:
        """
        Apply the plan: phase by phase, one undo stack across every node.

        Args:
            nodes (Mapping[str, Node]):
                Each node's shell, by name.
            works (Sequence[NodeWork]):
                What apply does on each node.
            plan (Plan):
                The plan (its migrates and restores).

        Raises:
            ApplyError:
                A step failed; everything this run did was undone.
            RollbackFailed:
                Undoing failed too: the nodes need a look (their locks stay).
        """
        undo: Undo = []
        by_node = {work.node: work for work in works}
        migrates = [op for op in plan.operations if isinstance(op, Migrate)]
        restores = [op for op in plan.operations if isinstance(op, Restore)]
        changes = [work for work in works if not work.record_only]
        self.rolled_back = False
        self._migrated_down = []
        self._stack_up_at = {}
        self._brought_up = set()
        try:
            for work in changes:
                self.before[work.node] = nodes[work.node].snapshot()
            with self.steps:
                for work in changes:
                    self._clear_the_way(nodes[work.node], work, undo)
                for index, op in enumerate(migrates):
                    self._migrate(nodes, by_node, op, index, undo)
                for restore in restores:
                    self._restore(nodes, by_node, restore, undo)
                for work in changes:
                    self._node(nodes[work.node], work, undo)
                for work in changes:
                    self._stays_up(nodes[work.node], work)
                for work in changes:
                    self._archive(nodes[work.node], work, undo)
            self.say("")
            for work in works:
                done = "recorded (nothing to change)" if work.record_only else "applied"
                self.say(f"[green]✓[/] {work.node}: {done}")
            for op, down_at in self._migrated_down:
                added = set(op.added)
                target_stacks = {
                    svc.stack
                    for svc in by_node[op.target].desired.state.services.values()
                    if svc.key in added or svc.name in added
                }
                up_at = max(
                    (self._stack_up_at.get((op.target, st), 0.0) for st in target_stacks),
                    default=0.0,
                )
                if up_at > 0.0:
                    dt = max(up_at - down_at, 0.0)
                    shown_dt = "<1s" if dt < 1.0 else format_elapsed(dt)
                    self.say(
                        f"[green]✓[/] {self._short_services(op.added)}: "
                        f"migrated {op.source} → {op.target} (downtime: {shown_dt})"
                    )
            self.say("")
            if self.commit_with is not None:
                self.commit = self.commit_with()
            for work in works:
                self._record(nodes[work.node], work)
        except BaseException as exc:
            self.on_rollback()
            self.say = _whatever_the_terminal(self.say)
            reason = str(exc) or (
                "interrupted" if isinstance(exc, KeyboardInterrupt) else type(exc).__name__
            )
            self.say(f"[bold red]✗[/] {escape(reason)}")
            self.say("Rolling back")
            failures = []
            for label, action in reversed(undo):
                self.say(f"  undo: {escape(label)}")
                try:
                    action()
                except Exception as undo_exc:  # keep undoing the rest
                    failures.append(f"{label}: {undo_exc}")
                except BaseException as undo_exc:
                    raise RollbackFailed(
                        "rollback was interrupted; the locks stay in place"
                    ) from undo_exc
            if failures:
                self._check_rolled_back(nodes, changes)
                raise RollbackFailed(
                    "apply failed and the rollback did too; the locks stay in place:\n  "
                    + "\n  ".join(failures)
                ) from exc
            self.rolled_back = True
            try:
                self._check_rolled_back(nodes, changes)
            except BaseException:
                pass
            raise
        for node in nodes.values():
            for problem in node.delete_moved_away():
                self.say(f"[yellow]![/] {node.name}: {escape(problem)}")
        for work in changes:
            self._report_not_started(work)

    def _check_rolled_back(self, nodes: Mapping[str, Node], works: Sequence[NodeWork]) -> None:
        """After a rollback: a warning for each service that ran before the apply and does not
        now."""
        for work in works:
            if work.node not in self.before:
                continue
            try:
                missing = not_up_again(self.before[work.node], nodes[work.node].snapshot())
            except Exception:  # the node may be the reason for the rollback
                continue
            if missing:
                self.say(
                    f"[yellow]![/] {work.node}: not running as before the apply: "
                    f"{escape(', '.join(missing))}"
                )

    def _as_before(
        self, node: Node, home: str, stack: Stack, was_up: bool, work: NodeWork
    ) -> tuple[str, Callable[[], object]]:
        """The undo that brings a stack back as it was: up (but the services that were stopped),
        or with its containers stopped."""
        if not was_up:
            return (f"{stack.name} back, stopped", partial(self._stopped, node, home, stack))
        services = work.runtime.partly_up.get(stack.name)
        if services is None:
            return (f"up {stack.name}", partial(self._up_again, node, home, stack, work.node))
        return (f"up {stack.name}", partial(self._partly_up, node, home, stack, services))

    def _up_again(self, node: Node, home: str, stack: Stack, name: str) -> None:
        """Up with the old files, without the containers apply added (they may hold a volume that
        is removed next)."""
        added = ("--remove-orphans",) if (name, stack.name) in self._brought_up else ()
        node.compose(home, stack, "up", "-d", *added)

    @staticmethod
    def _stopped(node: Node, home: str, stack: Stack) -> None:
        node.compose(home, stack, "up", "--no-start", "--remove-orphans")
        node.compose(home, stack, "stop")

    @staticmethod
    def _partly_up(node: Node, home: str, stack: Stack, services: Sequence[str]) -> None:
        node.compose(home, stack, "up", "--no-start", "--remove-orphans")
        node.compose(home, stack, "up", "-d", *services)

    ##########################################################################

    # Phase 0: what is in the way

    ##########################################################################

    def _clear_the_way(self, node: Node, work: NodeWork, undo: Undo) -> None:
        # Projects whose files are gone: by name, from / (no compose file there), no undo.
        for name in work.trash:
            node.log(f"down {name} (its files are gone)")
            with self.steps.step(work.node, f"down {name} (files gone)"):
                node.compose("/", Stack(name, ()), "down")
        for down in work.runtime.take_down:
            if down.missing:
                node.log(f"down {down.project} (its files are gone)")
                with self.steps.step(work.node, f"down {down.project} (files gone)"):
                    node.compose("/", Stack(down.project, ()), "down")
                continue
            project = Stack(down.project, down.files)
            node.log(f"down {down.project} in {down.working_dir}")
            with self.steps.step(work.node, f"down {down.project} (from {down.working_dir})"):
                node.compose(down.working_dir, project, "down")
            undo.append(self._as_before(node, down.working_dir, project, down.running, work))
        for stop in work.runtime.stops:
            name, restart = stop.container.name, stop.container.restart
            node.log(f"stop {name}")
            self.steps.note(f"{work.node}: stop {name}")
            if restart != "no":
                node.run(*docker.set_restart(name, "no"))
                undo.append(
                    (
                        f"restart policy of {name} back to {restart}",
                        partial(node.run, *docker.set_restart(name, restart)),
                    )
                )
            if stop.container.up:
                node.run(*docker.stop(name))
                undo.append((f"start {name}", partial(node.run, *docker.start(name))))
            if stop.rename:
                aside = f"{name}-labctl-{self.stamp}"
                self.steps.note(f"{work.node}: rename {name} → {aside}")
                node.run(*docker.rename(name, aside))
                undo.append(
                    (f"rename {aside} back", partial(node.run, *docker.rename(aside, name)))
                )

    def _report_not_started(self, work: NodeWork) -> None:
        services = sorted(work.runtime.defer)
        if services:
            self.say(
                f"[yellow]![/] {work.node}: {', '.join(services)} created, not started (a port is "
                f"held outside Docker); once it is free: labctl stack up {work.node} "
                + " ".join(f"-s {service}" for service in services)
            )
        for stack in work.desired.state.stacks:
            if stack not in work.runtime.start:
                target = f"{work.node}/{stack}"
                self.say(
                    f"{target} was not running, so we didn't automatically start it. Use labctl "
                    f"stack up {target} to start it."
                )

    ##########################################################################

    # Phase 1: migrates

    ##########################################################################

    def _size_of(self, node: str, spec: str) -> int | None:
        return self.sizes.get((node, spec))

    def _symlink_of(self, node: str, dirs: Dirs, key: str) -> str:
        return "" if is_volume(key) else self.symlinks.get((node, data_spec(dirs, key)), "")

    @staticmethod
    def _short_services(services: Sequence[str]) -> str:
        short = [service_name(s) for s in services]
        if len(set(short)) == len(short):
            return ", ".join(short)
        return ", ".join(services)

    @staticmethod
    def _sync_summary(res: SyncResult) -> str:
        size = human_size(res.bytes_transferred)
        if res.files_transferred > 0:
            return f"{size} / {human_count(res.files_transferred)} files changed (direct)"
        if res.bytes_transferred == 0 and res.files_checked > 0:
            return f"0 B / 0 files changed ({human_count(res.files_checked)} checked, direct)"
        if res.bytes_transferred == 0:
            return "0 B / 0 files changed (direct)"
        return f"{size} changed (direct)"

    @staticmethod
    def _bytes_progress(
        step: Step, total: int | None, started: float, mode: str = ""
    ) -> Callable[[int], None]:
        def _update(done: int) -> None:
            prog = TransferProgress(bytes_done=done, bytes_total=total, phase="copying")
            step.set_bars(*make_transfer_bars(prog, time.monotonic() - started, mode))

        return _update

    @staticmethod
    def _rsync_progress(
        step: Step, started: float, mode: str = ""
    ) -> Callable[[TransferProgress], None]:
        return lambda prog: step.set_bars(
            *make_transfer_bars(prog, time.monotonic() - started, mode)
        )

    @staticmethod
    def _clone_progress(step: Step, started: float) -> Callable[[int, int], None]:
        return lambda done, total: step.set_bars(
            *make_clone_bars(done, total, time.monotonic() - started)
        )

    def _verify_files_match(
        self,
        label: str,
        target_name: str,
        src_fn: Callable[[], str],
        dst_fn: Callable[[], str],
    ) -> int:
        """Hash files on source and target concurrently and require an exact match."""
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_src = pool.submit(src_fn)
            f_dst = pool.submit(dst_fn)
            sent, received = f_src.result(), f_dst.result()
        if sent != received:
            raise ApplyError(f"{label}: the copy on {target_name} differs from the source")
        return len(sent.splitlines())

    def _transfer(
        self,
        step: Step,
        source: tuple[Node, str, Sequence[str]],
        target: tuple[Node, str, str],
        size: int | None,
        verify: Callable[[], object],
    ) -> None:
        """Copy (node, spec, paths under it) to (node, spec, folder under it) as a tar stream."""
        (src, src_spec, paths), (dst, dst_spec, folder) = source, target
        result = transfer_data(
            src.remote,
            src_spec,
            paths,
            dst.remote,
            dst_spec,
            folder,
            on_progress=self._bytes_progress(step, size, time.monotonic()),
        )
        if self.verify_files:
            step.update("verifying files")
            verify()
        step.result = f"{human_size(result.bytes_transferred)} ({result.mode}, verified)"

    def _linked_empty(self, node: Node, dirs: Dirs, key: str) -> str:
        """The folder ``key`` is a symlink to, when that folder is there and empty: prepared for
        the data (on another disk, say), so the data goes into it and the link stays."""
        real = self._symlink_of(node.name, dirs, key)
        return real if real and node.exists(real) and not node.has_data(real) else ""

    def _migrate(
        self,
        nodes: Mapping[str, Node],
        by_node: Mapping[str, NodeWork],
        op: Migrate,
        index: int,
        undo: Undo,
    ) -> None:
        """Copy the data next to its place on the target, its services stopped, then put it in
        place. Data a pre-copy can take goes first, while the services still run."""
        job = self._route(nodes, by_node, op, index)
        if not (self._precopy_folders(job, undo) or self._precopy_linked(job, undo)):
            self._stop_migrating(job, undo)
            job.target.log(f"copy {job.label}")
        for root in dict.fromkeys(
            [dst_root for _, dst_root in job.batches]
            + [
                key_root_and_rel(job.dst_dirs, new)[0]
                for _, new in job.streams
                if not is_volume(new) and new not in job.into_link
            ]
        ):
            self._undo_staging(job, root, job.staging, undo)
        for (src_root, dst_root), folders in job.batches.items():
            self._copy_folders(job, src_root, dst_root, folders)
        for key, new_key in job.streams:
            self._copy_stream(job, key, new_key, undo)
        self._into_place(job, undo)

    def _route(
        self,
        nodes: Mapping[str, Node],
        by_node: Mapping[str, NodeWork],
        op: Migrate,
        index: int,
    ) -> _MigrateJob:
        """How each piece of data goes. Directory to directory: batched per (source root, target
        root). Streamed one by one: a volume on either side, a symlinked source mount (its real
        directory is read, so the target gets a real folder), and a target that is a symlink to an
        empty folder (filled in place)."""
        target, src, dst = nodes[op.target], by_node[op.source], by_node[op.target]
        src_dirs, dst_dirs = src.old_dirs, dst.desired.dirs
        stacks: dict[str, list[str]] = {}
        for service in op.removed:
            stacks.setdefault(src.old_stack_of[service], []).append(service_name(service))
        label = f"{self._short_services(op.added)} ({op.source} → {op.target})"
        job = _MigrateJob(
            op=op,
            source=nodes[op.source],
            target=target,
            src=src,
            dst=dst,
            label=label,
            section=f"migrate {label}",
            staging=f".labctl/incoming/{op.source}-{self.stamp}-{index}",
            running=[
                (name, names) for name, names in stacks.items() if name in src.runtime.running
            ],
        )
        to_target = {old: new for new, old in op.renamed}
        for key in archived_keys(op.source_data):
            new = to_target.get(key, key)
            real = self._linked_empty(target, dst_dirs, new)
            if real:
                job.into_link[new] = real
            if (
                real
                or is_volume(key)
                or is_volume(new)
                or self._symlink_of(op.source, src_dirs, key)
            ):
                job.streams.append((key, new))
                continue
            src_root, src_rel = key_root_and_rel(src_dirs, key)
            dst_root, dst_rel = key_root_and_rel(dst_dirs, new)
            job.batches.setdefault((src_root, dst_root), []).append(_Folder(src_rel, dst_rel, new))
        return job

    def _stop_migrating(self, job: _MigrateJob, undo: Undo) -> None:
        if not job.running:
            return
        down_at = time.monotonic()
        source, node, home = job.source, job.op.source, job.src.old_dirs.deploy_dir
        for name, services in job.running:
            stack = next(old_stack for old_stack in job.src.old_stacks if old_stack.name == name)
            source.log(f"stop {' '.join(services)}")
            with self.steps.step(job.section, f"stop {', '.join(services)} on {node}"):
                source.compose(home, stack, "stop", *services)
            undo.append(
                (
                    f"start {' '.join(services)} on {node}",
                    partial(source.compose, home, stack, "start", *services),
                )
            )
        self._migrated_down.append((job.op, down_at))

    def _undo_staging(self, job: _MigrateJob, root: str, staging: str, undo: Undo) -> None:
        """``staging`` (under ``root`` on the target) is used: emptied of folders at the end, and
        on undo what is in it is archived."""
        job.stagings[(root, staging)] = None
        undo.append(
            (
                f"archive the partial copy on {job.target.name}",
                partial(self._archive_if_there, job.target, root, staging, "incoming-failed"),
            )
        )

    def _precopy_folders(self, job: _MigrateJob, undo: Undo) -> bool:
        """Large folders between one pair of roots: direct rsync into a staging folder whose name
        does not change (an interrupted copy is resumed). False when that is not possible; else
        they are copied, taken off the job, and the services are stopped."""
        if len(job.batches) != 1:
            return False
        ((src_root, dst_root), folders) = next(iter(job.batches.items()))
        rels = [folder.src_rel for folder in folders]
        size = self._folders_size(job, src_root, rels)
        if size < PRECOPY_THRESHOLD:
            return False
        source, target = job.source, job.target
        staging = _sync_staging(job.op.source, ",".join(sorted(rels)))
        with open_direct_rsync(
            source.remote, src_root, rels, target.remote, dst_root, staging
        ) as channel:
            if channel is None:
                return False
            restored, resumed = self._reuse_archive(job, dst_root, staging, folders)
            self._rsync_passes(
                job,
                channel,
                undo,
                staging=(dst_root, staging),
                bytes_total=None if restored or resumed else size,
                restored=restored,
                verify=lambda: self._verify_files_match(
                    job.section,
                    job.op.target,
                    lambda: source.checksums(src_root, rels),
                    lambda: target.checksums(f"{dst_root}/{staging}", rels),
                ),
            )
        job.staged += [_Staged(dst_root, staging, folder.src_rel, folder) for folder in folders]
        job.batches.clear()
        return True

    def _reuse_archive(
        self, job: _MigrateJob, dst_root: str, staging: str, folders: Sequence[_Folder]
    ) -> tuple[bool, bool]:
        """Seed ``staging`` from what the target archived when this data left it: (seeded,
        resumed). Only by reflink (ZFS, btrfs, XFS), which leaves the archive as it is; elsewhere
        (ext4) a local copy would double disk I/O and space, so the network copy does it all."""
        target, section = job.target, job.section
        pairs = [(folder.src_rel, folder.dst_rel) for folder in folders]
        reuse = target.inspect_archive_reuse(dst_root, staging, pairs)
        for _, entry, reason in reuse.skipped:
            self.steps.info(section, f"skipping archive {entry} ({reason}, not migrated)")
        if reuse.resumed:
            self.steps.info(section, f"resuming staged transfer ({', '.join(reuse.resumed)})")
        if not reuse.reused:
            return False, bool(reuse.resumed)
        names = ", ".join(dst_rel for _, dst_rel, _ in reuse.reused)
        if not reuse.cow:
            self.steps.info(
                section,
                f"skipping archive reuse ({names}): filesystem does not support CoW reflinks",
            )
            return False, bool(reuse.resumed)
        target.log(f"restore archive ({names})")
        with self.steps.step(section, f"restore archive ({names})") as step:
            cloned = target.clone_archive_parallel(
                dst_root,
                staging,
                [(src_rel, entry) for src_rel, _, entry in reuse.reused],
                on_progress=self._clone_progress(step, time.monotonic()),
            )
            step.result = f"{human_count(cloned)} files (reflink)"
        return True, bool(reuse.resumed)

    def _precopy_linked(self, job: _MigrateJob, undo: Undo) -> bool:
        """The same for a single large mount that is a symlink on the source."""
        if job.batches or len(job.streams) != 1:
            return False
        ((key, new_key),) = job.streams
        real = self._symlink_of(job.op.source, job.src_dirs, key)
        size = self._size_of(job.op.source, data_spec(job.src_dirs, key)) or 0
        if not real or is_volume(new_key) or new_key in job.into_link or size < PRECOPY_THRESHOLD:
            return False
        source, target = job.source, job.target
        root, rel = key_root_and_rel(job.dst_dirs, new_key)
        name, staging = archive_name(key), _sync_staging(job.op.source, real)
        with open_direct_rsync(
            source.remote, real, (), target.remote, root, f"{staging}/{name}"
        ) as channel:
            if channel is None:
                return False
            self._rsync_passes(
                job,
                channel,
                undo,
                staging=(root, staging),
                bytes_total=size,
                verify=lambda: self._verify_files_match(
                    f"{job.section}: {key_label(key)}",
                    job.op.target,
                    lambda: source.sums(real),
                    lambda: target.sums(f"{root}/{staging}/{name}"),
                ),
            )
        job.staged.append(_Staged(root, staging, name, _Folder(name, rel, new_key)))
        job.streams.clear()
        return True

    def _rsync_passes(
        self,
        job: _MigrateJob,
        channel: DirectRsync,
        undo: Undo,
        *,
        staging: tuple[str, str],
        bytes_total: int | None,
        verify: Callable[[], object],
        restored: bool = False,
    ) -> None:
        """Copy over an open rsync channel into ``staging`` (root, folder under it), leaving the
        services stopped: a pre-copy while they run, then the delta; one pass when none runs.
        ``restored``: the staging folder was seeded from an archive."""
        first_pass = 0
        if job.running:
            job.target.log(f"pre-copy {job.label}")
            first_pass = channel.source_epoch()
            with self.steps.step(job.section, "pre-copy") as step:
                pre = channel.sync(
                    online=True,
                    delete=restored,
                    whole_file=True,
                    bytes_total=bytes_total,
                    on_progress=self._rsync_progress(step, time.monotonic(), "direct"),
                )
                step.result = self._sync_summary(pre)
            self._stop_migrating(job, undo)
        # Only now: a pre-copy that was interrupted stays in place, to be resumed.
        self._undo_staging(job, *staging, undo)
        name = "final sync" if job.running else "sync"
        job.target.log(f"{name} {job.label}")
        with self.steps.step(job.section, name) as step:
            if job.running:
                result = channel.sync(
                    delete=True,
                    checksum_since=max(first_pass - 2, 0),
                    on_progress=self._rsync_progress(step, time.monotonic(), "direct delta"),
                )
            else:
                result = channel.sync(
                    delete=True,
                    whole_file=True,
                    bytes_total=bytes_total,
                    on_progress=self._rsync_progress(step, time.monotonic(), "direct"),
                )
            if self.verify_files:
                step.update("verifying files")
                verify()
            step.result = self._sync_summary(result)

    def _folders_size(self, job: _MigrateJob, root: str, rels: Sequence[str]) -> int:
        return sum(self._size_of(job.op.source, f"{root}/{rel}") or 0 for rel in rels)

    def _copy_folders(
        self, job: _MigrateJob, src_root: str, dst_root: str, folders: Sequence[_Folder]
    ) -> None:
        source, target = job.source, job.target
        rels = [folder.src_rel for folder in folders]
        with self.steps.step(job.section, "copy") as step:
            self._transfer(
                step,
                (source, src_root, rels),
                (target, dst_root, job.staging),
                self._folders_size(job, src_root, rels) or None,
                verify=lambda: self._verify_files_match(
                    job.section,
                    job.op.target,
                    lambda: source.checksums(src_root, rels),
                    lambda: target.checksums(f"{dst_root}/{job.staging}", rels),
                ),
            )
        job.staged += [_Staged(dst_root, job.staging, folder.src_rel, folder) for folder in folders]

    def _copy_stream(self, job: _MigrateJob, key: str, new_key: str, undo: Undo) -> None:
        source, target, src_dirs, dst_dirs = job.source, job.target, job.src_dirs, job.dst_dirs
        if not self._data_there(source, src_dirs, key):
            self.steps.info(
                job.section, f"{key_label(key)} is not on {job.op.source}; nothing to copy"
            )
            return
        spec = self._symlink_of(job.op.source, src_dirs, key) or mount_spec(src_dirs, key)
        if is_volume(new_key) or new_key in job.into_link:
            labels = compose_labels(job.dst.desired.state, new_key)
            self._make_room(target, dst_dirs, new_key, labels, undo, job.dst)
            dst_spec, folder = job.into_link.get(new_key) or volume_name(new_key), ""
            dest = dst_spec
        else:
            dst_spec, rel = key_root_and_rel(dst_dirs, new_key)
            name = archive_name(key)
            folder = f"{job.staging}/{name}"
            dest = f"{dst_spec}/{folder}"
            job.staged.append(_Staged(dst_spec, job.staging, name, _Folder(name, rel, new_key)))
        with self.steps.step(job.section, f"copy ({key_label(new_key)})") as step:
            self._transfer(
                step,
                (source, spec, ()),
                (target, dst_spec, folder),
                self._size_of(job.op.source, data_spec(src_dirs, key)),
                verify=lambda: self._verify_files_match(
                    f"{job.section}: {key_label(key)}",
                    job.op.target,
                    lambda: source.sums(spec),
                    lambda: target.sums(dest),
                ),
            )

    def _into_place(self, job: _MigrateJob, undo: Undo) -> None:
        """The staged copies to their own paths, after whatever is there already."""
        target = job.target
        for staged in job.staged:
            root, rel, key = staged.root, staged.folder.dst_rel, staged.folder.dst_key
            self._clear(target, root, rel, undo, job.dst, key=key)
            target.log(f"place {key}")
            target.move(f"{root}/{staged.staging}/{staged.name}", f"{root}/{rel}")
            undo.append(
                (
                    f"archive the copy of {key} on {target.name}",
                    partial(
                        target.move,
                        f"{root}/{rel}",
                        f"{root}/{ARCHIVE_DIR}/{rel}-failed-{self.stamp}",
                    ),
                )
            )
        for root, staging in job.stagings:
            if target.exists(f"{root}/{staging}"):
                target.helper(root, 'find "/x/$1" -depth -type d -empty -delete', staging)

    def _data_there(self, node: Node, dirs: Dirs, key: str) -> bool:
        if is_volume(key):
            return node.volume_exists(volume_name(key))
        base, rel = key_root_and_rel(dirs, key)
        return node.exists(f"{base}/{rel}")

    def _make_room(
        self,
        node: Node,
        dirs: Dirs,
        key: str,
        labels: Mapping[str, str],
        undo: Undo,
        work: NodeWork,
    ) -> None:
        """An empty place at ``key`` for data copied there. Data already there is archived first
        (only with --replace-stale); a volume is created with the labels compose expects; a
        symlink to an empty folder stays, and undo empties that folder again."""
        if is_volume(key):
            name = volume_name(key)
            if node.volume_exists(name):
                if not node.has_data(name):
                    return  # empty: compose (or Docker) made it; used as it is
                self._refuse_stale(node, key)
                self._archive_volume(
                    node, dirs.primary_root, name, "replaced", work.old_services, undo
                )
                self.steps.note(f"{node.name}: volume {name} was in the way; archived")
            node.volume_create(name, labels)
            undo.append((f"remove volume {name} on {node.name}", partial(node.volume_remove, name)))
            return
        real = self._linked_empty(node, dirs, key)
        if real:
            undo.append(
                (
                    f"empty {real} on {node.name} again",
                    partial(node.helper, real, "find /x -mindepth 1 -delete"),
                )
            )
            return
        base, rel = key_root_and_rel(dirs, key)
        self._clear(node, base, rel, undo, work, key=key)
        node.helper(base, 'mkdir -p "/x/$1"', rel)
        undo.append(
            (
                f"archive the copy of {key} on {node.name}",
                partial(self._archive_if_there, node, base, rel, f"{rel}-failed"),
            )
        )

    def _clear(
        self,
        node: Node,
        root: str,
        rel: str,
        undo: Undo,
        work: NodeWork,
        *,
        key: str | None = None,
    ) -> None:
        """Nothing at the directory ``rel`` under ``root``: data is archived (--replace-stale),
        an empty directory (Docker's, for a missing bind source) removed."""
        label_key = key or rel
        state = node.data_state(root, rel)
        if state == "data":
            self._refuse_stale(node, label_key)
            aside = f"{root}/{ARCHIVE_DIR}/{rel}-{self.stamp}"
            back = node.move(f"{root}/{rel}", aside)
            undo.append(
                (f"restore {label_key} on {node.name}", partial(self._unarchive, node, aside, back))
            )
            self._sidecar(node, root, label_key, "replaced", work.old_services)
        elif state == "empty":
            node.helper(root, 'rmdir "/x/$1"', rel)
            undo.append(
                (
                    f"recreate {label_key} on {node.name}",
                    partial(node.helper, root, 'mkdir -p "/x/$1"', rel),
                )
            )

    def _refuse_stale(self, node: Node, key: str) -> None:
        if not self.replace_stale:
            raise ApplyError(f"{node.name}: {key_label(key)} already has data (--replace-stale)")

    ##########################################################################

    # Phase 1b: restores

    ##########################################################################

    def _restore(
        self, nodes: Mapping[str, Node], by_node: Mapping[str, NodeWork], op: Restore, undo: Undo
    ) -> None:
        """Archived data into place before the service starts. On the same node a directory is
        moved back (it leaves the archive); otherwise a copy, checked, the archive kept."""
        target, work = nodes[op.node], by_node[op.node]
        source = nodes.get(op.source) or Node(node_remote(op.source))  # only read
        dirs = work.desired.dirs
        label = f"{op.service} on {op.node}"
        for (entry, key), root in zip(op.entries, op.entry_roots, strict=True):
            archived = f"{root}/{ARCHIVE_DIR}/{entry}"
            target.log(f"restore {entry} to {key}")
            self.steps.note(
                f"restore {label}: {key_label(key)} from {op.source}'s {ARCHIVE_DIR}/{entry}"
            )
            into_link = self._linked_empty(target, dirs, key)
            if op.source == op.node and not is_volume(key) and not into_link:
                root, rel = key_root_and_rel(dirs, key)
                self._clear(target, root, rel, undo, work, key=key)
                back = target.move(archived, f"{root}/{rel}")
                undo.append((f"put {entry} back in {op.node}'s archive", back))
                # Its description stays, renamed: the entry is no longer in the archive.
                folder, name = posixpath.split(archived)
                done = f"{SIDECAR}.restored"
                target.helper(folder, f'mv -- "/x/$1{SIDECAR}" "/x/$1{done}"', name)
                undo.append(
                    (
                        f"describe {entry} again",
                        partial(
                            target.helper, folder, f'mv -- "/x/$1{done}" "/x/$1{SIDECAR}"', name
                        ),
                    )
                )
                continue
            self._make_room(target, dirs, key, compose_labels(work.desired.state, key), undo, work)
            spec = into_link or mount_spec(dirs, key)
            if op.source == op.node:
                target.copy(archived, spec)
                sent = source.sums(archived)
                if sent != target.sums(spec):
                    raise ApplyError(
                        f"restore {label}: the copy of {entry} differs from the archive"
                    )
                self.steps.note(
                    f"[green]✓[/] restore {label}: {key_label(key)} verified "
                    f"({len(sent.splitlines())} files)"
                )
            else:
                with self.steps.step(op.node, f"restore {label} ({key_label(key)})") as step:
                    self._transfer(
                        step,
                        (source, archived, ()),
                        (target, spec, ""),
                        None,
                        verify=partial(
                            self._verify_files_match,
                            f"restore {label}: {entry}",
                            op.node,
                            partial(source.sums, archived),
                            partial(target.sums, spec),
                        ),
                    )

    def _archive_volume(
        self,
        node: Node,
        root: str,
        name: str,
        reason: str,
        services: Mapping[str, Service],
        undo: Undo,
    ) -> None:
        """Copy a volume into the APPDATA_DIR archive (checked), then remove it."""
        key = volume_key(name)
        entry = f"{ARCHIVE_DIR}/{archive_name(key)}-{self.stamp}"
        node.log(f"archive volume {name}")
        node.helper(root, 'mkdir -p "/x/$1"', entry)
        node.copy(name, f"{root}/{entry}")
        if node.sums(name) != node.sums(f"{root}/{entry}"):
            raise ApplyError(f"{node.name}: the archive copy of volume {name} differs from it")
        labels = node.volume_labels(name)
        self._sidecar(node, root, key, reason, services, labels)
        node.volume_remove(name)
        undo.append(
            (
                f"bring volume {name} back on {node.name}",
                partial(self._unarchive_volume, node, root, name, entry, labels),
            )
        )

    @staticmethod
    def _unarchive(node: Node, entry: str, back: Callable[[], object]) -> None:
        """An archived directory back where it was (``back`` undoes its move); its sidecar goes."""
        back()
        folder, name = posixpath.split(entry)
        node.helper(folder, f'rm -f -- "/x/$1{SIDECAR}"', name)

    @staticmethod
    def _unarchive_volume(
        node: Node, root: str, name: str, entry: str, labels: Mapping[str, str]
    ) -> None:
        archived = f"{root}/{entry}"
        node.volume_create(name, labels)
        node.copy(archived, name)
        if node.sums(archived) != node.sums(name):
            raise ApplyError(
                f"{node.name}: restoring volume {name} differs from archive {entry}; archive kept"
            )
        node.helper(root, f'rm -rf -- "/x/$1" "/x/$1{SIDECAR}"', entry)

    def _sidecar(
        self,
        node: Node,
        root: str,
        key: str,
        reason: str,
        services: Mapping[str, Service],
        labels: Mapping[str, str] | None = None,
        symlink: str = "",
    ) -> None:
        """Describe an archive entry next to it: what it held and where, for restoring it."""
        mounts = [
            {
                "service": service.name,
                "stack": service.stack,
                "target": target,
                "key": k,
                **({"image": service.image} if service.image else {}),
            }
            for service in services.values()
            for target, k in service.mounts
            if k == key or (not is_volume(key) and under(k, key))
        ]
        data: dict[str, Any] = {
            "version": 1,
            "node": node.name,
            "stamp": self.stamp,
            "reason": reason,
            "key": key,
            "tree": self.tree,
            "mounts": mounts,
        }
        if labels:
            data["labels"] = dict(labels)
        if symlink:
            data["symlink"] = symlink
        entry = f"{ARCHIVE_DIR}/{archive_name(key)}-{self.stamp}{SIDECAR}"
        node.helper(root, 'printf "%s\\n" "$2" > "/x/$1"', entry, json.dumps(data, sort_keys=True))

    def _archive_if_there(self, node: Node, root: str, path: str, name: str) -> None:
        if node.exists(f"{root}/{path}"):
            node.move(f"{root}/{path}", f"{root}/{ARCHIVE_DIR}/{name}-{self.stamp}")

    ##########################################################################

    # Phase 2: per node

    ##########################################################################

    def _node(self, node: Node, work: NodeWork, undo: Undo) -> None:
        desired = work.desired
        home, old_home = desired.dirs.deploy_dir, work.old_dirs.deploy_dir
        wanted = list(desired.state.stacks.values())
        was_up, start = work.runtime.running, work.runtime.start

        # a. Stop. A stack without containers (a file left from before) has nothing to stop.
        active = [old_stack for old_stack in work.old_stacks if old_stack.name in work.old_projects]
        going = [stack for stack in active if stack.name not in desired.state.stacks]
        stopping = active if work.moves else going
        for stack in reversed(stopping):
            node.log(f"down {stack.name}")
            with self.steps.step(work.node, f"down {stack.name}") as step:
                node.compose(old_home, stack, "down", watch=step.update)
            undo.append(self._as_before(node, old_home, stack, stack.name in was_up, work))

        # b. Moves. A volume rename is a copy; the old side is archived with the rest (phase 3).
        for move in work.moves:
            now, new = move.source, move.target
            if move.kind == VOLUME:
                self._copy_renamed(node, work, move.old, move.new, undo)
                continue
            node.log(f"move {now} -> {new}")
            with self.steps.step(work.node, f"move {now} → {new}"):
                if move.kind == DATA:
                    root, rel = key_root_and_rel(work.desired.dirs, move.new)
                    self._clear(node, root, rel, undo, work, key=move.new)
                back = node.move(now, new)
            undo.append((f"move {new} back", back))

        # c. Files. On undo, once the old files are back, the stacks that kept their containers and
        # are brought up below come back as they were (compose recreates what apply changed).
        kept = [stack for stack in active if stack not in stopping]
        taken_down = {down.project for down in work.runtime.take_down}
        skip_up = {
            stack.name
            for stack in kept
            if stack.name in work.unchanged_stacks
            and stack.name in was_up
            and stack.name not in work.runtime.partly_up
            and not work.runtime.held_in(stack.name)
            and stack.name not in taken_down
        }
        for stack in kept:
            if stack.name in start and stack.name not in skip_up:
                undo.append(self._as_before(node, home, stack, stack.name in was_up, work))
        node.log("files")
        with self.steps.step(work.node, "files"):
            node.run("mkdir", "-p", f"{home}/.labctl")
            node.run("rm", "-rf", f"{home}/.labctl/incoming")
            node.upload(desired.bundle, f"{home}/.labctl/incoming")
            node.script(_SWAP_IN, home, *work.replace)
            undo.append(
                ("restore files", partial(node.script, _SWAP_OUT, home, *desired.top_level))
            )
        if work.keep_drift:  # .labctl/previous is replaced by the next apply; this copy is not
            edits = f"{FILES_ARCHIVE}/node-edits-{self.stamp}"
            node.run("mkdir", "-p", f"{home}/{FILES_ARCHIVE}")
            node.run("cp", "-a", f"{home}/.labctl/previous", f"{home}/{edits}")
            self.steps.note(f"{work.node}: files edited on the node archived to {edits}")

        # d. Up: only stacks that changed (or are new/restarted), each waited for. Untouched
        # running stacks are left alone; stacks that stay down are checked with `config`.
        had_containers = {stack.name for stack in kept}
        for stack in wanted:
            if stack.name not in start:
                node.log(f"check {stack.name}")
                with self.steps.step(work.node, f"{stack.name}: files only, stays down"):
                    node.compose(home, stack, "config", "--quiet")
                continue
            if stack.name in skip_up:
                continue
            node.log(f"up {stack.name}")
            self._brought_up.add((work.node, stack.name))
            if stack.name not in had_containers:  # a new stack goes again; others are restored
                undo.append((f"down {stack.name}", partial(node.compose, home, stack, "down")))
            services = desired.state.services_in(stack.name)
            deferred = work.runtime.held_in(stack.name)
            held = [service for service in services if service in deferred]
            build = ("--build",) if _stack_has_build(desired, stack.name) else ()
            with self.steps.step(work.node, f"up {stack.name}") as step:
                if not held:
                    node.compose(
                        home, stack, "up", "-d", *build, "--remove-orphans", watch=step.update
                    )
                elif len(held) == len(services):
                    node.compose(
                        home,
                        stack,
                        "up",
                        "--no-start",
                        *build,
                        "--remove-orphans",
                        watch=step.update,
                    )
                else:
                    rest = [service for service in services if service not in deferred]
                    node.compose(
                        home,
                        stack,
                        "up",
                        "-d",
                        *build,
                        "--remove-orphans",
                        *rest,
                        watch=step.update,
                    )
                    node.compose(home, stack, "up", "--no-start", *build, *held, watch=step.update)
                self._wait_up(node, work, stack, step)
                self._stack_up_at[(work.node, stack.name)] = time.monotonic()
                changes = container_changes(
                    self.before.get(work.node, {}),
                    node.snapshot(),
                    stack.name,
                    came_from=work.old_projects,
                    staying={s.name for s in desired.state.services.values()},
                )
                if changes:
                    step.result = f"{step.result}, {changes}" if step.result else str(changes)

    def _copy_renamed(self, node: Node, work: NodeWork, old: str, new: str, undo: Undo) -> None:
        """Renamed data with a volume on either side: copied (and checked) while it is stopped."""
        dirs = work.desired.dirs
        label = f"{key_label(old)} → {key_label(new)}"
        node.log(f"copy {label}")
        if not self._data_there(node, dirs, old):
            self.steps.note(
                f"[yellow]![/] {work.node}: {key_label(old)} is not there; nothing to copy"
            )
            return
        with self.steps.step(work.node, f"copy {label}"):
            self._make_room(node, dirs, new, compose_labels(work.desired.state, new), undo, work)
            source, target = mount_spec(dirs, old), mount_spec(dirs, new)
            node.copy(source, target)
            if node.sums(source) != node.sums(target):
                raise ApplyError(f"{work.node}: the copy {label} differs from the original")

    def _stays_up(self, node: Node, work: NodeWork) -> None:
        """The stacks brought up are still up, and not only for a moment. Once, after every stack
        on every node: most have run long enough by then."""
        stacks = [
            stack
            for stack in work.desired.state.stacks.values()
            if (work.node, stack.name) in self._brought_up
        ]
        if stacks:
            with self.steps.step(work.node, "check that everything stays up") as step:
                for stack in stacks:
                    self._wait_up(node, work, stack, step, steady=STEADY)
                step.result = ""

    def _wait_up(
        self, node: Node, work: NodeWork, stack: Stack, step: Step, steady: int = 0
    ) -> None:
        """Until every service of the stack runs (healthy, where it has a healthcheck; else for
        ``steady`` seconds) or, for one-shot services, exited cleanly; services left created and
        not started are skipped."""
        home = work.desired.dirs.deploy_dir
        held = work.runtime.held_in(stack.name)
        replicas = {
            service.name: _service_replicas(work.desired, stack.name, service.name)
            for service in work.desired.state.services.values()
            if service.stack == stack.name and service.name not in held
        }
        expected = [name for name, count in replicas.items() if count > 0]
        one_shot = _one_shot_services(work.desired, stack.name)
        wait = max(self.wait, steady)
        deadline = time.monotonic() + wait
        while True:
            pending, failed = [], []
            completed = 0
            ps = node.run(
                *docker.compose(*docker.stack_args(stack), "ps", "--all", "--format", "json"),
                cwd=home,
            )
            by_service: dict[str, list[dict[str, Any]]] = {}
            for row in ps_rows(ps):
                by_service.setdefault(str(row["Service"]), []).append(row)
            ages: dict[str, tuple[int, int]] = {}  # container -> (restarts, seconds up)
            if steady:
                names = [str(row["Name"]) for rows in by_service.values() for row in rows]
                ages = parse_restarts(node.run("sh", "-c", docker.RESTARTS, "sh", *names))
            for service in expected:
                rows = by_service.get(service, [])
                if not rows:
                    pending.append(f"{service} (no container)")
                    continue
                svc_failed: list[str] = []
                svc_pending: list[str] = []
                svc_completed = 0
                for row in rows:
                    state, health = row.get("State", ""), row.get("Health", "")
                    exit_code = row.get("ExitCode")
                    if (
                        state == "exited"
                        and exit_code == 0
                        and health in ("", "healthy")
                        and service in one_shot
                    ):
                        svc_completed += 1
                    elif state in ("exited", "dead") or health == "unhealthy":
                        detail = state
                        if state == "exited" and exit_code not in (None, 0):
                            detail = f"{state} ({exit_code})"
                        if health:
                            detail = f"{detail}, {health}"
                        svc_failed.append(f"{service} ({detail})")
                    elif state != "running" or health not in ("", "healthy"):
                        svc_pending.append(f"{service} ({state or 'no container'})")
                    elif not health and steady:
                        restarts, up_for = ages.get(str(row["Name"]), (0, 0))
                        if up_for < steady:
                            again = f", restarts: {restarts}" if restarts else ""
                            svc_pending.append(f"{service} (up {up_for}s{again})")
                if svc_failed:
                    failed.extend(svc_failed)
                elif svc_pending:
                    pending.extend(svc_pending)
                elif len(rows) < replicas[service]:
                    pending.append(f"{service} ({len(rows)}/{replicas[service]} replicas)")
                elif svc_completed == len(rows):
                    completed += 1
            if failed:
                raise ApplyError(f"{work.node}: not running: {', '.join(failed)}")
            up = len(expected) - len(pending) - completed
            running = f"{up}/{len(expected)} running"
            if completed:
                running = f"{running}, {completed} completed"
            if not pending:
                step.result = running
                return
            if time.monotonic() > deadline:
                raise ApplyError(f"{work.node}: not up after {wait}s: {', '.join(pending)}")
            step.update(f"{running}, waiting for {', '.join(pending)}")
            time.sleep(2)

    ##########################################################################

    # Phases 3 and 4: archive, record

    ##########################################################################

    def _archive(self, node: Node, work: NodeWork, undo: Undo) -> None:
        """Data no service uses any more, and files the bundle does not have: one step, naming
        what went to the archive."""
        if not (work.archive or work.discard):
            return
        with self.steps.step(work.node, "archive") as step:
            archived = self._archive_all(node, work, undo)
            step.result = ", ".join(archived) or "nothing there"

    def _archive_all(self, node: Node, work: NodeWork, undo: Undo) -> list[str]:
        archived: list[str] = []
        dirs = work.desired.dirs
        for key, reason in work.archive:
            if is_volume(key):
                name = volume_name(key)
                if name in work.old_external_volumes:
                    self.steps.note(f"{work.node}: external volume {name} left alone")
                    continue
                if not node.volume_exists(name):
                    continue
                users = node.volume_users(name)
                if users:
                    self.steps.note(
                        f"[yellow]![/] {work.node}: volume {name} stays: {', '.join(users)} "
                        f"{'uses' if len(users) == 1 else 'use'} it"
                    )
                    continue
                self._archive_volume(node, dirs.primary_root, name, reason, work.old_services, undo)
                archived.append(f"volume {name}")
                continue
            root, rel = key_root_and_rel(dirs, key)
            now = f"{root}/{rel}"
            if not node.exists(now):
                continue
            new = f"{root}/{ARCHIVE_DIR}/{rel}-{self.stamp}"
            node.log(f"archive {now}")
            back = node.move(now, new)
            undo.append(
                (f"unarchive {key} on {work.node}", partial(self._unarchive, node, new, back))
            )
            self._sidecar(
                node,
                root,
                key,
                reason,
                work.old_services,
                symlink=self._symlink_of(work.node, dirs, key),
            )
            archived.append(f"{key}/")
        home = work.desired.dirs.deploy_dir
        if work.discard:
            node.run("mkdir", "-p", f"{home}/{FILES_ARCHIVE}")
        for name in work.discard:
            now = f"{home}/.labctl/previous/{name}"
            new = f"{home}/{FILES_ARCHIVE}/{name}-{self.stamp}"
            node.log(f"archive {name}")
            node.run("mv", "-T", "--", now, new)
            undo.append(
                (f"unarchive {name} on {work.node}", partial(node.run, "mv", "-T", "--", new, now))
            )
            archived.append(name)
        return archived

    def _record(self, node: Node, work: NodeWork) -> None:
        desired = work.desired
        home = desired.dirs.deploy_dir
        node.log("record")
        tag = tag_name(work.node, self.stamp) if self.commit else ""
        record = make_record(desired, self.when, self.commit, tag)
        with tempfile.TemporaryDirectory(prefix="labctl-record-") as tmp:
            (Path(tmp) / RECORD).parent.mkdir()
            (Path(tmp) / RECORD).write_text(json.dumps(record.to_json(), indent=2) + "\n")
            (Path(tmp) / MANAGED).write_text("".join(f"{name}\n" for name in desired.top_level))
            node.upload(Path(tmp), home)
        node.script(f'printf "%s\\n" "$1" > "$HOME/{HOME_POINTER}"', home)
        self.recorded.append(work.node)


def _sync_staging(source: str, what: str) -> str:
    """The staging folder of a pre-copy: the same for the same data, so it can be resumed."""
    return f".labctl/incoming/sync-{source}-{hashlib.sha256(what.encode()).hexdigest()[:12]}"


def _whatever_the_terminal(say: Callable[[str], None]) -> Callable[[str], None]:
    """``say`` for a rollback: a closed terminal or pipe (rich exits on a broken one) must not stop
    it."""

    def quietly(text: str) -> None:
        try:
            say(text)
        except (OSError, SystemExit):
            pass

    return quietly


def _service_replicas(desired: Desired, stack: str, service: str) -> int:
    """Desired container count for ``service``: ``scale`` or ``deploy.replicas`` (default 1)."""
    cfg = ((desired.configs.get(stack) or {}).get("services") or {}).get(service)
    if not isinstance(cfg, Mapping):
        return 1
    deploy = cfg.get("deploy")
    for count in (
        cfg.get("scale"),
        deploy.get("replicas") if isinstance(deploy, Mapping) else None,
    ):
        if isinstance(count, int) and not isinstance(count, bool):
            return max(0, count)
    return 1


def _stack_has_build(desired: Desired, stack: str) -> bool:
    """Whether any service in ``stack`` builds an image locally (needs ``--build`` on ``up``)."""
    services = (desired.configs.get(stack) or {}).get("services") or {}
    return any(isinstance(cfg, Mapping) and cfg.get("build") for cfg in services.values())


def _one_shot_services(desired: Desired, stack: str) -> frozenset[str]:
    """Services in ``stack`` allowed to exit cleanly (exit code 0) instead of staying running:
    those whose restart policy does not restart on clean exit, or waited on with
    ``condition: service_completed_successfully``."""
    services = (desired.configs.get(stack) or {}).get("services") or {}
    allowed: set[str] = set()
    for name, cfg in services.items():
        if not isinstance(cfg, Mapping):
            continue
        policy = str(cfg.get("restart") or "no")
        if policy == "no" or policy.startswith("on-failure"):
            allowed.add(name)
        depends = cfg.get("depends_on")
        if isinstance(depends, Mapping):
            for dep, opts in depends.items():
                if (
                    isinstance(opts, Mapping)
                    and opts.get("condition") == "service_completed_successfully"
                ):
                    allowed.add(str(dep))
    return frozenset(allowed)
