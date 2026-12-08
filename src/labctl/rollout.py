"""One apply of a ``Planned``, start to finish: lock the nodes, plan again under the locks, run
the plan (apply.Executor), commit what was applied, unlock, then tag each node and push.

Nothing here asks, and it prints only through the ``say`` and ``progress`` it is given: the
apply command confirms the plan first and words the ``Applied`` this returns.
"""

from __future__ import annotations

import getpass
import signal
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import FrameType

from rich.markup import escape

from labctl import __version__
from labctl.apply import ApplyError, Executor, RollbackFailed
from labctl.collect import collect
from labctl.git_sync import Published, commit_applied, publish_applied
from labctl.node import Node, NodeError, lock, unlock
from labctl.planning import Planned, make_planned
from labctl.progress import Progress
from labctl.remote import RemoteError, node_remote
from labctl.repo import ConfigRepo, TagInfo
from labctl.settings import Secrets, Settings
from labctl.state import Scope


@contextmanager
def _trap_termination() -> Iterator[None]:
    """Turn SIGTERM/SIGHUP into KeyboardInterrupt in the main thread so apply rolls back cleanly."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _handle(signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt(f"interrupted by {signal.Signals(signum).name}")

    signals = [signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    previous = {sig: signal.signal(sig, _handle) for sig in signals}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _ignore_hangup() -> None:
    """During a rollback, a closing terminal is ignored (_trap_termination restores SIGHUP)."""
    if hasattr(signal, "SIGHUP") and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


@dataclass(frozen=True)
class Applied:
    """
    What an apply came to, once every node is up.

    Attributes:
        published (Published):
            The commit applied, its tags and the push.
        branch (str):
            The branch (or HEAD) the commit was made for.
        advanced (bool):
            Whether the branch now holds the commit; False when it moved during the apply (the
            commit's tags name it, and it is left to be merged).
    """

    published: Published
    branch: str
    advanced: bool = True


def roll_out(
    settings: Settings,
    scope: Scope,
    secrets: Secrets,
    planned: Planned,
    targets: list[str],
    wait: int,
    repo: ConfigRepo,
    message: Callable[[], str] = lambda: "labctl apply",
    say: Callable[[str], None] = lambda line: None,
    progress: Progress | None = None,
    push: bool = True,
    verify_files: bool = False,
) -> Applied:
    """
    Apply a plan to its nodes; everything is rolled back when a step fails.

    Args:
        settings (Settings):
            labctl's settings.
        scope (Scope):
            The nodes named.
        secrets (Secrets):
            The secrets the plan was made with.
        planned (Planned):
            The plan as shown and confirmed, its conflicts answered (its options hold the
            answers). The nodes and the lab config must not have changed since.
        targets (list[str]):
            The nodes with work, in the order they are locked.
        wait (int):
            Seconds services may take to come up.
        repo (ConfigRepo):
            The lab config.
        message (Callable[[], str]):
            Gives the message for the commit of what was applied; called once everything is up,
            and only when there is something to commit.
        say (Callable[[str], None]):
            Prints a line.
        progress (Progress | None):
            Shows the steps as they run (default: each finished step, with ``say``).

    Returns:
        Applied:
            The commit made, and what became of it.

    Raises:
        ApplyError:
            The homelab or the lab config changed since the plan, or a step failed and everything
            was rolled back.
        RollbackFailed:
            A step failed and undoing it did too: the nodes stay locked.
        NodeError:
            A node is locked by another apply, or could not be reached.
    """
    assert planned.tree is not None  # apply plans a snapshot, never the working tree itself
    assert planned.options is not None
    options = planned.options
    remotes = {node: node_remote(node) for node in targets}
    by = f"{getpass.getuser()}@{socket.gethostname()}"
    owner = f"{by} {datetime.now(UTC).isoformat(timespec='seconds')}"
    locked: list[str] = []
    stuck = False  # locks stay if apply leaves nodes in an uncertain state
    tags: list[tuple[str, TagInfo]] = []
    try:
        with _trap_termination():
            for node in targets:
                lock(remotes[node], owner)
                locked.append(node)
            head = repo.head()
            if head != planned.base:
                raise ApplyError(
                    f"HEAD moved from {planned.base[:7]} to {head[:7]} since the plan; "
                    "run apply again"
                )
            if repo.snapshot(scope) != planned.tree:
                raise ApplyError("The lab config changed since the plan; run apply again")
            with collect(settings, scope, secrets, None, repo, planned.tree, locked=True) as again:
                if again.errors:
                    raise ApplyError(
                        "Cannot plan again under the lock:\n  " + "\n  ".join(again.errors)
                    )
                computed = make_planned(again, options, known_probes=planned.probes)
                if computed.works is None:
                    raise ApplyError(computed.work_error)
                if computed.reasons:
                    why = "; ".join(computed.reasons)
                    raise ApplyError(f"Cannot apply under the lock ({why}); run apply again")
                if not computed.same_as(planned):
                    raise ApplyError("The homelab changed since it was planned; run apply again")
                tree, base = planned.tree, planned.base
                sizes = {
                    (node, path): info.size
                    for node, by_path in computed.probes.items()
                    for path, info in by_path.items()
                    if info.size is not None
                }
                symlinks = {
                    (node, path): info.real_path or info.link
                    for node, by_path in computed.probes.items()
                    for path, info in by_path.items()
                    if info.is_symlink and (info.real_path or info.link)
                }
                executor = Executor(
                    say,
                    wait,
                    options.replace_stale,
                    tree=tree,
                    commit_with=lambda: commit_applied(repo, tree, base, message, say),
                    progress=progress,
                    on_rollback=_ignore_hangup,
                    sizes=sizes,
                    symlinks=symlinks,
                    verify_files=verify_files,
                )
                say("")
                stuck = True  # unlock only once apply succeeds or rolls back cleanly
                try:
                    executor.run(
                        {node: Node(remote) for node, remote in remotes.items()},
                        computed.works,
                        computed.plan,
                    )
                except RollbackFailed:
                    raise
                except NodeError as exc:  # already shown, with the rollback
                    if executor.rolled_back:
                        stuck = False
                    raise ApplyError("Not applied: everything was rolled back") from exc
                except BaseException as exc:
                    if executor.rolled_back:
                        stuck = False
                        if isinstance(exc, KeyboardInterrupt):
                            why = str(exc) or "interrupted"
                            raise ApplyError(
                                f"Not applied ({why}): everything was rolled back"
                            ) from exc
                    raise
                else:
                    stuck = False
                when = executor.when.isoformat(timespec="seconds")
                for work in computed.works:
                    if work.node not in executor.recorded:
                        continue
                    up = (
                        computed.runtime.running.get(work.node, frozenset())
                        if work.record_only
                        else work.runtime.start
                    )
                    info = TagInfo(
                        when,
                        by,
                        __version__,
                        tuple(sorted(up)),
                        work.desired.dirs,
                        work.desired.env.host_ip,
                        retired=again.nodes[work.node].retiring,
                    )
                    tags.append((work.node, info))
    finally:
        if not stuck:
            for node in locked:
                try:
                    unlock(remotes[node])
                except RemoteError as exc:
                    say(f"[yellow]![/] {node}: could not unlock: {escape(str(exc))}")
    advanced = repo.advance(executor.commit, planned.base)
    committed = executor.commit != planned.base
    published = publish_applied(
        repo, executor.commit, executor.stamp, tags, advanced, committed, push=push
    )
    return Applied(published, repo.branch() or "HEAD", advanced)
