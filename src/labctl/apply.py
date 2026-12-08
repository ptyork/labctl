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
from labctl.moves import DATA, VOLUME, Move, move_paths
from labctl.node import Node, NodeError
from labctl.planner import Migrate, Plan, Remove, Restore, archived_keys
from labctl.progress import Progress, Step, format_elapsed
from labctl.remote import node_remote
from labctl.repo import tag_name
from labctl.runtime import NodeRuntime
from labctl.stack import Snapshot, container_changes, not_up_again, ps_rows
from labctl.state import (
    Dirs,
    NodeState,
    Scope,
    Service,
    Stack,
    data_spec,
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
    SyncResult,
    TransferProgress,
    human_count,
    make_clone_bars,
    make_transfer_bars,
    open_direct_rsync,
    transfer_data,
)

logger = logging.getLogger(__name__)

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
    old_home: str  # where the node's files are now
    old_appdata: str  # where its data is now
    old_stacks: tuple[Stack, ...]  # the stacks in DEPLOY_DIR now
    old_projects: frozenset[str]  # those of them (by name) that have containers
    old_stack_of: Mapping[str, str]  # service -> its stack now
    moves: tuple[tuple[Move, str, str], ...]  # (move, path now, new path), in order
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
    # Full old Dirs (when multiple managed roots exist; falls back to old_home / old_appdata).
    old_dirs: Dirs | None = None

    @property
    def source_dirs(self) -> Dirs:
        return self.old_dirs or Dirs(self.old_home, self.old_appdata)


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
        moves = tuple(
            (move, now, new)
            for move, now, new in move_paths(plan.moves)
            if move.node == node and not move.carried
        )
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
            for move, _, _ in moves
            if move.kind == VOLUME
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
                old_home=old_dirs.deploy_dir,
                old_appdata=old_dirs.appdata_dir,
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
                old_dirs=old_dirs,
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
            return (f"up {stack.name}", partial(node.compose, home, stack, "up", "-d"))
        return (f"up {stack.name}", partial(self._partly_up, node, home, stack, services))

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

    def _size_of(self, node: str, root: str | Dirs, key: str) -> int | None:
        return self.sizes.get((node, data_spec(root, key)), self.sizes.get((node, key)))

    def _symlink_of(self, node: str, root: str | Dirs, key: str) -> str:
        if is_volume(key):
            return ""
        return self.symlinks.get((node, data_spec(root, key)), "")

    @staticmethod
    def _short_services(services: Sequence[str]) -> str:
        short = [service_name(s) for s in services]
        if len(set(short)) == len(short):
            return ", ".join(short)
        return ", ".join(services)

    @staticmethod
    def _sync_summary(res: SyncResult, *, delta: bool = False) -> str:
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

    def _stop_migrating(
        self,
        source: Node,
        src: NodeWork,
        running_stacks: Sequence[tuple[str, list[str]]],
        undo: Undo,
        *,
        section: str = "",
        op: Migrate | None = None,
    ) -> None:
        if not running_stacks:
            return
        down_at = time.monotonic()
        for name, services in running_stacks:
            stack = next(old_stack for old_stack in src.old_stacks if old_stack.name == name)
            source.log(f"stop {' '.join(services)}")
            with self.steps.step(section or src.node, f"stop {', '.join(services)} on {src.node}"):
                source.compose(src.old_home, stack, "stop", *services)
            undo.append(
                (
                    f"start {' '.join(services)} on {src.node}",
                    partial(source.compose, src.old_home, stack, "start", *services),
                )
            )
        if op is not None:
            self._migrated_down.append((op, down_at))

    def _migrate(
        self,
        nodes: Mapping[str, Node],
        by_node: Mapping[str, NodeWork],
        op: Migrate,
        index: int,
        undo: Undo,
    ) -> None:
        source, target = nodes[op.source], nodes[op.target]
        src, dst = by_node[op.source], by_node[op.target]
        src_dirs, dst_dirs = src.source_dirs, dst.desired.dirs
        to_target = {old: new for new, old in op.renamed}
        pairs = [(key, to_target.get(key, key)) for key in archived_keys(op.source_data)]
        # Directory to directory: grouped by (src_root, dst_root) so each stays on its own root.
        # A volume on either side, or a symlinked source mount (resolved to its real directory so
        # the target gets a real folder): streamed individually.
        dir_pairs = [
            (k, new)
            for k, new in pairs
            if not is_volume(k)
            and not is_volume(new)
            and not self._symlink_of(op.source, src_dirs, k)
        ]
        streams = [
            (k, new)
            for k, new in pairs
            if is_volume(k) or is_volume(new) or bool(self._symlink_of(op.source, src_dirs, k))
        ]
        label = f"{self._short_services(op.added)} ({op.source} → {op.target})"
        section = f"migrate {label}"

        stacks: dict[str, list[str]] = {}
        for service in op.removed:
            stacks.setdefault(src.old_stack_of[service], []).append(service_name(service))
        running_stacks = [
            (name, services) for name, services in stacks.items() if name in src.runtime.running
        ]

        # Group directory pairs by (src_root, dst_root) -> [(src_rel, dst_rel, dst_key), ...].
        batches: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        for src_key, dst_key in dir_pairs:
            s_root, s_rel = key_root_and_rel(src_dirs, src_key)
            d_root, d_rel = key_root_and_rel(dst_dirs, dst_key)
            batches.setdefault((s_root, d_root), []).append((s_rel, d_rel, dst_key))

        # (dst_root, staging, staged_name, dst_rel, target_key): put in place below.
        staged: list[tuple[str, str, str, str, str]] = []
        stagings_used: list[tuple[str, str]] = []
        stopped = False
        default_staging = f".labctl/incoming/{op.source}-{self.stamp}-{index}"

        # Large migrates: direct rsync with a deterministic staging dir (resumable on interrupt).
        # Archives with reason=="migrated" are reused via parallel CoW reflink on CoW filesystems
        # (ZFS/btrfs/XFS) without mutating the archive; non-CoW filesystems (ext4) stream straight
        # over the network instead of doubling local disk I/O and space. When services are running
        # on source, Pass 1 runs online before stopping and Pass 2 syncs only the delta.
        copied_batches: set[tuple[str, str]] = set()
        if len(batches) == 1:
            ((src_root, dst_root), items) = next(iter(batches.items()))
            src_rels = [s_rel for s_rel, _, _ in items]
            keys_size = sum(self._size_of(op.source, src_root, r) or 0 for r in src_rels)
            if keys_size >= PRECOPY_THRESHOLD:
                sig = hashlib.sha256(",".join(sorted(src_rels)).encode()).hexdigest()[:12]
                sync_staging = f".labctl/incoming/sync-{op.source}-{sig}"
                rel_pairs = [(s_rel, d_rel) for s_rel, d_rel, _ in items]
                with open_direct_rsync(
                    source.remote, src_root, src_rels, target.remote, dst_root, sync_staging
                ) as rsync_ch:
                    if rsync_ch is not None:
                        stagings_used.append((dst_root, sync_staging))
                        reuse = target.inspect_archive_reuse(dst_root, sync_staging, rel_pairs)
                        for _, entry, reason in reuse.skipped:
                            self.steps.info(
                                section,
                                f"skipping archive {entry} ({reason}, not migrated)",
                            )
                        if reuse.resumed:
                            self.steps.info(
                                section,
                                f"resuming staged transfer ({', '.join(reuse.resumed)})",
                            )
                        restored = False
                        if reuse.reused:
                            reused_names = ", ".join(dst_k for _, dst_k, _ in reuse.reused)
                            if reuse.cow:
                                clone_specs = [(src_k, entry) for src_k, _, entry in reuse.reused]
                                target.log(f"restore archive ({reused_names})")
                                with self.steps.step(
                                    section, f"restore archive ({reused_names})"
                                ) as restore_step:
                                    started = time.monotonic()
                                    cloned = target.clone_archive_parallel(
                                        dst_root,
                                        sync_staging,
                                        clone_specs,
                                        on_progress=self._clone_progress(restore_step, started),
                                    )
                                    restore_step.result = f"{human_count(cloned)} files (reflink)"
                                restored = True
                            else:
                                self.steps.info(
                                    section,
                                    f"skipping archive reuse ({reused_names}): "
                                    "filesystem does not support CoW reflinks",
                                )
                        known_total = None if (restored or reuse.resumed) else (keys_size or None)
                        if running_stacks:
                            target.log(f"pre-copy {label}")
                            t0 = rsync_ch.source_epoch()
                            with self.steps.step(section, "pre-copy") as step:
                                started = time.monotonic()
                                pre = rsync_ch.sync(
                                    delete=restored,
                                    whole_file=True,
                                    bytes_total=known_total,
                                    on_progress=self._rsync_progress(step, started, "direct"),
                                )
                                step.result = self._sync_summary(pre)
                            self._stop_migrating(
                                source, src, running_stacks, undo, section=section, op=op
                            )
                            stopped = True
                            undo.append(
                                (
                                    f"archive the partial copy on {op.target}",
                                    partial(
                                        self._archive_if_there,
                                        target,
                                        dst_root,
                                        sync_staging,
                                        "incoming-failed",
                                    ),
                                )
                            )
                            target.log(f"final sync {label}")
                            with self.steps.step(section, "final sync") as step:
                                started = time.monotonic()
                                delta = rsync_ch.sync(
                                    delete=True,
                                    checksum_since=max(t0 - 2, 0),
                                    on_progress=self._rsync_progress(step, started, "direct delta"),
                                )
                                if self.verify_files:
                                    step.update("verifying files")
                                    self._verify_files_match(
                                        f"migrate {label}",
                                        op.target,
                                        lambda: source.checksums(src_root, src_rels),
                                        lambda: target.checksums(
                                            f"{dst_root}/{sync_staging}", src_rels
                                        ),
                                    )
                                step.result = self._sync_summary(delta, delta=True)
                        else:
                            stopped = True
                            target.log(f"sync {label}")
                            undo.append(
                                (
                                    f"archive the partial copy on {op.target}",
                                    partial(
                                        self._archive_if_there,
                                        target,
                                        dst_root,
                                        sync_staging,
                                        "incoming-failed",
                                    ),
                                )
                            )
                            with self.steps.step(section, "sync") as step:
                                started = time.monotonic()
                                res = rsync_ch.sync(
                                    delete=True,
                                    whole_file=True,
                                    bytes_total=known_total,
                                    on_progress=self._rsync_progress(step, started, "direct"),
                                )
                                if self.verify_files:
                                    step.update("verifying files")
                                    self._verify_files_match(
                                        f"migrate {label}",
                                        op.target,
                                        lambda: source.checksums(src_root, src_rels),
                                        lambda: target.checksums(
                                            f"{dst_root}/{sync_staging}", src_rels
                                        ),
                                    )
                                step.result = self._sync_summary(res)
                        staged += [
                            (dst_root, sync_staging, s_rel, d_rel, d_key)
                            for s_rel, d_rel, d_key in items
                        ]
                        copied_batches.add((src_root, dst_root))

        copied_streams: set[tuple[str, str]] = set()
        if not batches and len(streams) == 1:
            s_key, d_key = streams[0]
            real_src = self._symlink_of(op.source, src_dirs, s_key)
            if real_src and not is_volume(d_key):
                precopy_size = self._size_of(op.source, src_dirs, s_key) or 0
                if precopy_size >= PRECOPY_THRESHOLD:
                    d_root, d_rel = key_root_and_rel(dst_dirs, d_key)
                    name = archive_name(s_key)
                    sig = hashlib.sha256(real_src.encode()).hexdigest()[:12]
                    sync_staging = f".labctl/incoming/sync-{op.source}-{sig}"
                    sync_dest = f"{sync_staging}/{name}"
                    with open_direct_rsync(
                        source.remote, real_src, (), target.remote, d_root, sync_dest
                    ) as rsync_ch:
                        if rsync_ch is not None:
                            stagings_used.append((d_root, sync_staging))
                            if running_stacks:
                                target.log(f"pre-copy {label}")
                                t0 = rsync_ch.source_epoch()
                                with self.steps.step(section, "pre-copy") as step:
                                    started = time.monotonic()
                                    pre = rsync_ch.sync(
                                        whole_file=True,
                                        bytes_total=precopy_size or None,
                                        on_progress=self._rsync_progress(step, started, "direct"),
                                    )
                                    step.result = self._sync_summary(pre)
                                self._stop_migrating(
                                    source, src, running_stacks, undo, section=section, op=op
                                )
                                stopped = True
                                undo.append(
                                    (
                                        f"archive the partial copy on {op.target}",
                                        partial(
                                            self._archive_if_there,
                                            target,
                                            d_root,
                                            sync_staging,
                                            "incoming-failed",
                                        ),
                                    )
                                )
                                target.log(f"final sync {label}")
                                with self.steps.step(section, "final sync") as step:
                                    started = time.monotonic()
                                    delta = rsync_ch.sync(
                                        delete=True,
                                        checksum_since=max(t0 - 2, 0),
                                        on_progress=self._rsync_progress(
                                            step, started, "direct delta"
                                        ),
                                    )
                                    if self.verify_files:
                                        step.update("verifying files")
                                        self._verify_files_match(
                                            f"migrate {label}: {key_label(s_key)}",
                                            op.target,
                                            lambda rs=real_src: source.sums(rs),  # type: ignore[misc]
                                            lambda d=f"{d_root}/{sync_dest}": target.sums(d),  # type: ignore[misc]
                                        )
                                    step.result = self._sync_summary(delta, delta=True)
                            else:
                                stopped = True
                                target.log(f"sync {label}")
                                undo.append(
                                    (
                                        f"archive the partial copy on {op.target}",
                                        partial(
                                            self._archive_if_there,
                                            target,
                                            d_root,
                                            sync_staging,
                                            "incoming-failed",
                                        ),
                                    )
                                )
                                with self.steps.step(section, "sync") as step:
                                    started = time.monotonic()
                                    res = rsync_ch.sync(
                                        delete=True,
                                        whole_file=True,
                                        bytes_total=precopy_size or None,
                                        on_progress=self._rsync_progress(step, started, "direct"),
                                    )
                                    if self.verify_files:
                                        step.update("verifying files")
                                        self._verify_files_match(
                                            f"migrate {label}: {key_label(s_key)}",
                                            op.target,
                                            lambda rs=real_src: source.sums(rs),  # type: ignore[misc]
                                            lambda d=f"{d_root}/{sync_dest}": target.sums(d),  # type: ignore[misc]
                                        )
                                    step.result = self._sync_summary(res)
                            staged.append((d_root, sync_staging, name, d_rel, d_key))
                            copied_streams.add((s_key, d_key))

        if not stopped:
            self._stop_migrating(source, src, running_stacks, undo, section=section, op=op)
            target.log(f"copy {label}")
            for d_root in dict.fromkeys(
                [dr for (_, dr) in batches if (_, dr) not in copied_batches]
                + [
                    key_root_and_rel(dst_dirs, nk)[0]
                    for k, nk in streams
                    if (k, nk) not in copied_streams and not is_volume(nk)
                ]
            ):
                stagings_used.append((d_root, default_staging))
                undo.append(
                    (
                        f"archive the partial copy on {op.target}",
                        partial(
                            self._archive_if_there,
                            target,
                            d_root,
                            default_staging,
                            "incoming-failed",
                        ),
                    )
                )

        for (src_root, dst_root), items in batches.items():
            if (src_root, dst_root) in copied_batches:
                continue
            src_rels = [s_rel for s_rel, _, _ in items]
            batch_size = sum(self._size_of(op.source, src_root, r) or 0 for r in src_rels)
            with self.steps.step(section, "copy") as step:
                started = time.monotonic()
                result = transfer_data(
                    source.remote,
                    src_root,
                    src_rels,
                    target.remote,
                    dst_root,
                    default_staging,
                    on_progress=self._bytes_progress(step, batch_size or None, started),
                )
                if self.verify_files:
                    step.update("verifying files")
                    self._verify_files_match(
                        f"migrate {label}",
                        op.target,
                        lambda sr=src_root, rk=src_rels: source.checksums(sr, rk),  # type: ignore[misc]
                        lambda dr=dst_root, rk=src_rels: target.checksums(  # type: ignore[misc]
                            f"{dr}/{default_staging}", rk
                        ),
                    )
                step.result = f"{human_size(result.bytes_transferred)} ({result.mode}, verified)"
            staged += [
                (dst_root, default_staging, s_rel, d_rel, d_key) for s_rel, d_rel, d_key in items
            ]

        for key, new_key in streams:
            if (key, new_key) in copied_streams:
                continue
            spec = self._symlink_of(op.source, src_dirs, key) or mount_spec(src_dirs, key)
            if not self._data_there(source, src_dirs, key):
                self.steps.info(
                    section,
                    f"{key_label(key)} is not on {op.source}; nothing to copy",
                )
                continue
            if is_volume(new_key):
                self._make_room(
                    target,
                    dst_dirs,
                    new_key,
                    compose_labels(dst.desired.state, new_key),
                    undo,
                    dst,
                )
                dst_spec, dst_folder = volume_name(new_key), ""
                dest = dst_spec
            else:
                d_root, d_rel = key_root_and_rel(dst_dirs, new_key)
                name = archive_name(key)
                dst_spec, dst_folder = d_root, f"{default_staging}/{name}"
                dest = f"{d_root}/{default_staging}/{name}"
                staged.append((d_root, default_staging, name, d_rel, new_key))
            stream_size = self._size_of(op.source, src_dirs, key)
            with self.steps.step(section, f"copy ({key_label(new_key)})") as step:
                started = time.monotonic()
                result = transfer_data(
                    source.remote,
                    spec,
                    (),
                    target.remote,
                    dst_spec,
                    dst_folder,
                    on_progress=self._bytes_progress(step, stream_size, started),
                )
                if self.verify_files:
                    step.update("verifying files")
                    self._verify_files_match(
                        f"migrate {label}: {key_label(key)}",
                        op.target,
                        lambda s=spec: source.sums(s),  # type: ignore[misc]
                        lambda d=dest: target.sums(d),  # type: ignore[misc]
                    )
                step.result = f"{human_size(result.bytes_transferred)} ({result.mode}, verified)"

        # Into place, after whatever is already at the target paths.
        for dst_root, staging, name, dst_rel, new_key in staged:
            state = target.data_state(dst_root, dst_rel)
            if state == "data":
                if not self.replace_stale:
                    raise ApplyError(
                        f"migrate {label}: {dst_root}/{dst_rel} already has data (--replace-stale)"
                    )
                aside = f"{dst_root}/{ARCHIVE_DIR}/{dst_rel}-{self.stamp}"
                back = target.move(f"{dst_root}/{dst_rel}", aside)
                undo.append((f"restore {new_key} on {op.target}", back))
                self._sidecar(target, dst_root, new_key, "replaced", dst.old_services)
            elif state == "empty":
                target.helper(dst_root, 'rmdir "/x/$1"', dst_rel)
                undo.append(
                    (
                        f"recreate {new_key} on {op.target}",
                        partial(target.helper, dst_root, 'mkdir -p "/x/$1"', dst_rel),
                    )
                )
            target.log(f"place {new_key}")
            final = f"{dst_root}/{dst_rel}"
            target.move(f"{dst_root}/{staging}/{name}", final)
            undo.append(
                (
                    f"archive the copy of {new_key} on {op.target}",
                    partial(
                        target.move,
                        final,
                        f"{dst_root}/{ARCHIVE_DIR}/{dst_rel}-failed-{self.stamp}",
                    ),
                )
            )
        for dst_root, staging in dict.fromkeys(stagings_used):
            if target.exists(f"{dst_root}/{staging}"):
                target.helper(dst_root, 'find "/x/$1" -depth -type d -empty -delete', staging)

    def _data_there(self, node: Node, root: str | Dirs, key: str) -> bool:
        if is_volume(key):
            return node.volume_exists(volume_name(key))
        base, rel = key_root_and_rel(root, key)
        return node.exists(f"{base}/{rel}")

    def _make_room(
        self,
        node: Node,
        root: str | Dirs,
        key: str,
        labels: Mapping[str, str],
        undo: Undo,
        work: NodeWork,
    ) -> None:
        """An empty place at ``key`` for data copied there. Data already there is archived first
        (only with --replace-stale); a volume is created with the labels compose expects."""
        if is_volume(key):
            name = volume_name(key)
            vol_root = root.primary_root if isinstance(root, Dirs) else root
            if node.volume_exists(name):
                if not node.has_data(name):
                    return  # empty: compose (or Docker) made it; used as it is
                self._refuse_stale(node, key)
                self._archive_volume(node, vol_root, name, "replaced", work.old_services, undo)
                self.steps.note(f"{node.name}: volume {name} was in the way; archived")
            node.volume_create(name, labels)
            undo.append((f"remove volume {name} on {node.name}", partial(node.volume_remove, name)))
            return
        base, rel = key_root_and_rel(root, key)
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
        for entry, key in op.entries:
            archived = f"{op.root}/{ARCHIVE_DIR}/{entry}"
            target.log(f"restore {entry} to {key}")
            self.steps.note(
                f"restore {label}: {key_label(key)} from {op.source}'s {ARCHIVE_DIR}/{entry}"
            )
            if op.source == op.node and not is_volume(key):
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
            spec = mount_spec(dirs, key)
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
                    started = time.monotonic()
                    result = transfer_data(
                        source.remote,
                        archived,
                        (),
                        target.remote,
                        spec,
                        on_progress=self._bytes_progress(step, None, started),
                    )
                    if self.verify_files:
                        step.update("verifying files")
                        self._verify_files_match(
                            f"restore {label}: {entry}",
                            op.node,
                            lambda a=archived: source.sums(a),  # type: ignore[misc]
                            lambda s=spec: target.sums(s),  # type: ignore[misc]
                        )
                    step.result = (
                        f"{human_size(result.bytes_transferred)} ({result.mode}, verified)"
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
            {"service": service.name, "stack": service.stack, "target": target, "key": k}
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
        home = desired.dirs.deploy_dir
        wanted = list(desired.state.stacks.values())
        was_up, start = work.runtime.running, work.runtime.start

        # a. Stop. A stack without containers (a file left from before) has nothing to stop.
        active = [old_stack for old_stack in work.old_stacks if old_stack.name in work.old_projects]
        going = [stack for stack in active if stack.name not in desired.state.stacks]
        stopping = active if work.moves else going
        for stack in reversed(stopping):
            node.log(f"down {stack.name}")
            with self.steps.step(work.node, f"down {stack.name}") as step:
                node.compose(work.old_home, stack, "down", watch=step.update)
            undo.append(self._as_before(node, work.old_home, stack, stack.name in was_up, work))

        # b. Moves. A volume rename is a copy; the old side is archived with the rest (phase 3).
        for move, now, new in work.moves:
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

    def _wait_up(self, node: Node, work: NodeWork, stack: Stack, step: Step) -> None:
        """Until every service of the stack runs (healthy, where it has a healthcheck) or, for
        one-shot services, exited cleanly; services left created and not started are skipped."""
        home = work.desired.dirs.deploy_dir
        held = work.runtime.held_in(stack.name)
        replicas = {
            service.name: _service_replicas(work.desired, stack.name, service.name)
            for service in work.desired.state.services.values()
            if service.stack == stack.name and service.name not in held
        }
        expected = [name for name, count in replicas.items() if count > 0]
        one_shot = _one_shot_services(work.desired, stack.name)
        deadline = time.monotonic() + self.wait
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
                raise ApplyError(f"{work.node}: not up after {self.wait}s: {', '.join(pending)}")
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


def _service_replicas(desired: Desired, stack: str, service: str) -> int:
    """Desired container count for ``service`` from ``deploy.replicas`` (default 1)."""
    cfg = ((desired.configs.get(stack) or {}).get("services") or {}).get(service)
    if not isinstance(cfg, Mapping):
        return 1
    deploy = cfg.get("deploy")
    if isinstance(deploy, Mapping):
        replicas = deploy.get("replicas")
        if isinstance(replicas, int) and not isinstance(replicas, bool):
            return max(0, replicas)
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
