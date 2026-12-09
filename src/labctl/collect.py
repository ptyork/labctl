"""State collection: desired (local bundles), current (read from the nodes), and the node's files.

A node's current state is its DEPLOY_DIR, all of it. Every stack file there is a stack, whoever
put it there, and apply makes DEPLOY_DIR look like the bundle: what the repo does not have is
archived (to DEPLOY_DIR/.labctl/archive/). Kept out of this: .labctl, and data: the top-level
names the repo's env points at (APPDATA_DIR, LOGS_DIR, ...) or mounts, and those a container on
the node bind-mounts.

The stack files are downloaded into the private temp dir and resolved locally exactly like the
desired bundle, so the two compare like with like. Only what compose needs is downloaded; anything
else is listed (to be archived), not read.

The node also keeps a record of the last apply: DEPLOY_DIR/.labctl/applied.json (dirs, stacks,
file hashes; no config, no secrets) and `managed`, the top-level names apply wrote. Drift is those
files against applied.json's hashes: edits made on the node. ~/.labctl-home says where DEPLOY_DIR
is, so a DEPLOY_DIR the repo has since changed is still found.

With the files comes what runs: every container on the node, and the ports held on its host
(runtime.py decides what that means for apply).

The desired bundles come from the config repo (repo.py): the working tree for plan, a commit for
apply. applied.json names the commit and the apply tag. Every node is read, all at the same time.
A node that is not named is only looked at (its lock and its edits are not this plan's business);
one that cannot be read (ssh waits NOT_NAMED_TIMEOUT for it) is planned against its latest apply
tag, that commit's tree rebuilt like a bundle. A named node that cannot be reached is an error:
nothing is planned.
There is no state on this machine.

A node labctl never applied to is planned against what its DEPLOY_DIR has now (nothing, if it does
not exist): its first apply is an ordinary apply.

Read-only on the nodes. Locally it writes answers given at a prompt (node.env and secrets.toml,
never committed: apply commits once it has applied), and recreates an apply tag a node's record
names when it is missing here.
"""

from __future__ import annotations

import json
import posixpath
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from labctl import docker
from labctl.bundle import (
    Desired,
    Location,
    find_stacks,
    manifest,
    referenced_paths,
    resolve_desired,
    resolve_stacks,
    retired,
    stack_candidates,
    top_level,
)
from labctl.changes import SECRET_NAME
from labctl.compose import ComposeError, reduce_stacks
from labctl.envfile import EnvError, EnvPrompt, parse_env, preview_env
from labctl.layout import HOME_POINTER, LOCK, MANAGED, RECORD
from labctl.remote import (
    CONNECT_TIMEOUT,
    MARK,
    Remote,
    RemoteError,
    Unreachable,
    node_remote,
    sections,
)
from labctl.repo import ConfigRepo, RepoError, TagInfo
from labctl.runtime import (
    READ_RUNTIME,
    Container,
    Listener,
    parse_containers,
    parse_listeners,
)
from labctl.settings import Secrets, Settings, node_names
from labctl.state import Dirs, NodeState, Scope, Stack
from labctl.text import plural

RECORD_VERSION = 2
# A file listed but not read (not one apply writes): its digest in OnNode.files.
UNREAD = "-"
# Where the source tree is exported in the work folder (node names never start with a dot).
_TREE = ".tree"
_BASELINES = ".baselines"
_RETIRED = ".retired"
# Seconds ssh waits for a node not named: it is only looked at.
NOT_NAMED_TIMEOUT = 2


# $1: DEPLOY_DIR. Then the names whose files are hashed (with those in .labctl/managed), "--",
# and the names that are data by the repo. Every other top-level name is listed with its kind
# (data: a container bind-mounts it, and it is not one of the hashed names) and, unless data, its
# files.
_READ_NODE = f"""\
home=$1; shift
if [ -d "$HOME/{LOCK}" ]; then
  echo "{MARK} locked"; cat "$HOME/{LOCK}/owner" "$HOME/{LOCK}/steps" 2>/dev/null
fi
echo "{MARK} pointer"; cat "$HOME/{HOME_POINTER}" 2>/dev/null
{READ_RUNTIME}
echo "{MARK} missing"
{docker.PROJECT_FILES} | tr ',' '\\n' | sort -u | while IFS= read -r file; do
    if [ -n "$file" ] && [ ! -e "$file" ]; then printf '%s\\n' "$file"; fi
  done
cd "$home" 2>/dev/null || {{ echo "{MARK} nohome"; exit 0; }}
if [ -e {RECORD} ]; then
  if [ -s {RECORD} ]; then echo "{MARK} applied"; cat {RECORD} 2>/dev/null && echo
  else echo "{MARK} applied-empty"
  fi
fi
hashed=/
while [ $# -gt 0 ] && [ "$1" != -- ]; do hashed="$hashed$1/"; shift; done
[ $# -gt 0 ] && shift
if [ -f {MANAGED} ]; then
  while IFS= read -r name; do hashed="$hashed$name/"; done < {MANAGED}
fi
mounts=$({docker.BIND_SOURCES})
listed=$(ls -A | while IFS= read -r name; do
  [ "$name" = .labctl ] && continue
  for data in "$@"; do [ "$data" = "$name" ] && continue 2; done
  ours=; case "$hashed" in */"$name"/*) ours=1 ;; esac
  if [ -z "$ours" ] && printf '%s\\n' "$mounts" |
    awk -v p="$PWD/$name/" 'index($0 "/", p) == 1 {{f = 1}} END {{exit !f}}'
  then echo "data $name"
  elif [ -d "$name" ] && [ ! -L "$name" ]; then echo "dir $name"
  else echo "file $name"
  fi
done)
echo "{MARK} names"
[ -n "$listed" ] && printf '%s\\n' "$listed"
echo "{MARK} files"
[ -n "$listed" ] && printf '%s\\n' "$listed" | while read -r kind name; do
  [ "$kind" = data ] && continue
  case "$hashed" in
    */"$name"/*) find "$name" -type f -exec sha256sum {{}} + 2>/dev/null ;;
    *) find "$name" -type f -exec printf -- '{UNREAD} %s\\n' {{}} + 2>/dev/null ;;
  esac
done
echo "{MARK} projects"
{docker.COMPOSE_LS} 2>/dev/null </dev/null
"""


@dataclass(frozen=True)
class Record:
    """What one apply did: written to the node (never to the repo: the manifest hashes .env)."""

    applied_at: str
    dirs: Dirs
    stacks: tuple[Stack, ...]
    manifest: Mapping[str, str]  # DEPLOY_DIR-relative path -> sha256
    commit: str = ""  # the config repo's commit applied
    tag: str = ""  # its apply tag
    node: str = ""  # the node it was applied to

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": RECORD_VERSION,
            "applied_at": self.applied_at,
            "node": self.node,
            "commit": self.commit,
            "tag": self.tag,
            "deploy_dir": self.dirs.deploy_dir,
            "appdata_dir": self.dirs.appdata_dir,
            "stacks": {stack.name: list(stack.files) for stack in self.stacks},
            "manifest": dict(self.manifest),
        }
        if self.dirs.managed and not self.dirs.is_default_single:
            payload["managed_dirs"] = [[name, path] for name, path in self.dirs.managed]
        return payload

    @classmethod
    def from_json(cls, data: object) -> Record:
        if not isinstance(data, Mapping):
            raise ComposeError(f"invalid {RECORD}: expected a JSON object")
        if data.get("version") != RECORD_VERSION:
            raise ComposeError(f"unsupported {RECORD} version {data.get('version')}")
        try:
            stacks_raw = data["stacks"]
            if not isinstance(stacks_raw, Mapping):
                raise TypeError("stacks must be a mapping")
            manifest_raw = data["manifest"]
            if not isinstance(manifest_raw, Mapping):
                raise TypeError("manifest must be a mapping")
            managed_raw = data.get("managed_dirs")
            if isinstance(managed_raw, list) and managed_raw:
                managed = [(str(item[0]), str(item[1])) for item in managed_raw]
                dirs = Dirs.from_managed(str(data["deploy_dir"]), managed)
            elif isinstance(managed_raw, Mapping) and managed_raw:
                managed = [(str(k), str(v)) for k, v in managed_raw.items()]
                dirs = Dirs.from_managed(str(data["deploy_dir"]), managed)
            else:
                dirs = Dirs(str(data["deploy_dir"]), str(data["appdata_dir"]))
            return cls(
                str(data["applied_at"]),
                dirs,
                tuple(Stack(str(name), tuple(files)) for name, files in stacks_raw.items()),
                {str(k): str(v) for k, v in manifest_raw.items()},
                str(data["commit"]),
                str(data["tag"]),
                str(data["node"]),
            )
        except (KeyError, TypeError, AttributeError, IndexError) as exc:
            raise ComposeError(f"invalid {RECORD}: {exc}") from exc


@dataclass(frozen=True)
class OnNode:
    """What the node's DEPLOY_DIR has right now."""

    applied: Record | None
    # Path under DEPLOY_DIR -> sha256 (UNREAD for files of names apply neither writes nor wrote).
    files: Mapping[str, str]
    # Compose projects run from DEPLOY_DIR (with containers, running or not): name -> its files.
    projects: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # An apply's lock: who holds it and the steps it has done; None when not locked.
    lock: tuple[str, ...] | None = None
    exists: bool = True  # False: no such DEPLOY_DIR
    pointer: str = ""  # ~/.labctl-home: where the last apply put DEPLOY_DIR
    # Top-level name -> "file", "dir", or "data" (a container mounts it). Not .labctl, and not the
    # names that are data by the repo.
    names: Mapping[str, str] = field(default_factory=dict)
    # Every container on the node; the ports held on its host (None: no ss there); compose files
    # that containers were started from and that are gone.
    containers: tuple[Container, ...] = ()
    listeners: tuple[Listener, ...] | None = ()
    missing: frozenset[str] = frozenset()


@dataclass
class NodeView:
    """One node, as collected: what the lab config wants on it, and what was found there."""

    desired: Desired
    # What runs there now: read on the node, or (not named and not read) as of its latest apply
    # tag. None: unknown (not read and no apply tag, or it could not be collected).
    recorded: NodeState | None = None
    # DEPLOY_DIR and APPDATA_DIR as last applied (or found); compared with desired for moves.
    recorded_dirs: Dirs | None = None
    # How the recorded state was obtained: "node" (applied by labctl), "first" (never applied: what
    # is there now), "tag" (not read: as of its apply tag), "none" (not read, and no apply tag).
    source: str = ""
    detail: str = ""
    # What was read on the node: its files, top-level names, projects, containers, listeners and
    # applied.json. None: it was not read.
    on_node: OnNode | None = None
    # Projects with containers there whose files are gone (from DEPLOY_DIR, or into a data
    # folder): trash.
    gone: tuple[str, ...] = ()
    # Edits made on the node since its last apply (named nodes only).
    drift: tuple[str, ...] = ()
    # Its record names a commit this clone does not have: recorded again, even with nothing to
    # change.
    untracked: bool = False
    # Not named, and it could not be read (planned as of its apply tag): why.
    unread: str = ""
    # Applied before, its folder gone from nodes/: wanted empty.
    retiring: bool = False
    # Secret values found in the node's deployed .env (so rotated secrets stay masked in diffs).
    recorded_secrets: frozenset[str] = frozenset()


@dataclass
class Collected:
    """Everything the planner needs: each node, and what is true of the run as a whole."""

    nodes: dict[str, NodeView] = field(default_factory=dict)
    # The nodes this run may change: those named.
    scope: Scope = field(default_factory=Scope)
    errors: list[str] = field(default_factory=list)  # fatal: unreachable, unreadable
    # The tree the bundles were built from (apply's snapshot; None: plan, the working tree), and
    # the commit the nodes' commits are compared with (HEAD: apply commits the tree on it).
    tree: str | None = None
    base: str = ""
    # About the repo and the nodes' commits: apply asks about them first.
    repo_notices: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, desired: Mapping[str, Desired]) -> Collected:
        """Every node the lab config wants, nothing found on them yet."""
        return cls(nodes={node: NodeView(wanted) for node, wanted in desired.items()})

    # The same things by node, as the planner's functions take them.

    @property
    def desired(self) -> dict[str, Desired]:
        return {node: view.desired for node, view in self.nodes.items()}

    @property
    def desired_states(self) -> dict[str, NodeState]:
        """Every node as the lab config wants it."""
        return {node: view.desired.state for node, view in self.nodes.items()}

    @property
    def recorded(self) -> dict[str, NodeState | None]:
        return {node: view.recorded for node, view in self.nodes.items()}

    @property
    def recorded_dirs(self) -> dict[str, Dirs]:
        """Of the nodes whose dirs are known."""
        return {
            node: view.recorded_dirs
            for node, view in self.nodes.items()
            if view.recorded_dirs is not None
        }

    def read(self, scope: Scope | None = None) -> dict[str, OnNode]:
        """What was read on each node that was read (only the nodes ``scope`` names)."""
        return {
            node: view.on_node
            for node, view in self.nodes.items()
            if view.on_node is not None and (scope is None or scope.in_scope(node))
        }


@contextmanager
def collect(
    settings: Settings,
    scope: Scope,
    secrets: Secrets,
    prompt: EnvPrompt | None,
    repo: ConfigRepo,
    tree: str | None = None,
    locked: bool = False,
) -> Iterator[Collected]:
    """
    Collect everything the planner needs. Bundles live in a temp dir for the duration.

    A named node that cannot be reached is an error (``Collected.errors``).

    Args:
        settings (Settings):
            labctl's settings (the lab config, the docker CLI).
        scope (Scope):
            The nodes named. The others are read too, but only looked at; one that cannot be read
            is planned as of its latest apply tag.
        secrets (Secrets):
            The values for ``_SECRET_`` variables.
        prompt (EnvPrompt | None):
            Asks for missing node.env values and secrets (None: no terminal, placeholders).
        repo (ConfigRepo):
            The lab config.
        tree (str | None):
            Apply's snapshot of the working tree to build the bundles from; None builds them from
            the working tree itself (plan) (default: None). Answers given at a prompt are written
            to node.env, never committed; with ``tree``, the snapshot is taken again with them
            (``Collected.tree``).
        locked (bool):
            This run holds the nodes' apply locks (apply planning again), so a lock is not an
            error (default: False).

    Yields:
        Collected:
            The desired and recorded state of every node, and what was read on the nodes.
    """
    with tempfile.TemporaryDirectory(prefix="labctl-") as tmp:
        work = Path(tmp)
        source = work / _TREE
        if tree is None:
            repo.export_worktree(source)
        else:
            repo.export(tree, source)
        defined = node_names(source / "nodes")
        desired = {
            node: resolve_desired(settings, node, secrets, work, prompt, source) for node in defined
        }
        # A node applied before whose folder is gone is being retired: wanted empty, with the env
        # its last apply used.
        retiring = repo.retiring(defined)
        for node in retiring:
            last = repo.last_applied(node)
            assert last is not None and last.info is not None  # what retiring() checked
            then = work / _RETIRED / node
            repo.export(last.commit, then)
            values = preview_env(then / "nodes", node) if (then / "nodes" / node).is_dir() else {}
            desired[node] = retired(node, last.info.dirs, work, values)
        nodes = sorted(desired)
        if tree is not None and any(wanted.env.new_node_vars for wanted in desired.values()):
            tree = repo.snapshot(scope)  # with the answers just written to node.env
        result = Collected.of(desired)
        result.tree, result.base = tree, repo.head()
        for node in retiring:
            result.nodes[node].retiring = True
        reads = _read_all(settings, nodes, desired, work, scope)
        # A node being retired is planned only when it can be read and labctl has something there
        # to remove. Otherwise it is left out; named, that is an error saying how to forget it.
        for node in sorted(retiring):
            read = reads[node]
            gone = bool(read.unreachable or read.error)
            if not (gone or _nothing_there(read)):
                continue
            nodes.remove(node)
            del desired[node], result.nodes[node]
            if node in scope.named:
                why = "cannot be read" if gone else "has nothing of labctl's left"
                result.errors.append(
                    f"{node} is being retired but {why}; if it is gone for good: "
                    f"`labctl node remove --forget {node}`"
                )
        for node in nodes:
            named = scope.in_scope(node)
            why = _collect_remote(
                result,
                settings,
                node,
                desired[node],
                work,
                locked,
                repo,
                result.base,
                named,
                reads[node],
            )
            if why and named:
                result.errors.append(f"{node} is unreachable ({why})")
            elif why:
                # ssh's last words say it ("Connection timed out", "No route to host").
                down = reads[node].unreachable
                result.nodes[node].unread = (
                    f"unreachable: {down.rsplit(': ', 1)[-1]}" if down else why
                )
                _collect_baseline(
                    result, settings, node, repo, work, "not named, not read", secrets
                )
        result.scope = scope
        yield result


@dataclass(frozen=True)
class NodeRead:
    """What reading a node found: its DEPLOY_DIR and stacks, or why it could not be read."""

    node: str
    on_node: OnNode | None = None
    home: str = ""  # where its files were read (the pointer's DEPLOY_DIR, when followed)
    moved_from: str = ""  # the old DEPLOY_DIR the pointer led to ("": not followed)
    state: NodeState | None = None  # its stacks (None: no DEPLOY_DIR yet)
    unreachable: str = ""  # why ssh could not reach it
    error: str = ""  # why it could not be read
    recorded_secrets: frozenset[str] = frozenset()


def _read_all(
    settings: Settings,
    nodes: Sequence[str],
    desired: Mapping[str, Desired],
    work: Path,
    scope: Scope,
) -> dict[str, NodeRead]:
    """Every node, read at the same time. A node not named gets less time to answer: it is only
    looked at, and one that is down should not hold up the plan."""
    with ThreadPoolExecutor(max_workers=max(len(nodes), 1)) as pool:
        futures = {
            node: pool.submit(
                read_remote,
                settings,
                node,
                desired[node],
                work,
                CONNECT_TIMEOUT if scope.in_scope(node) else NOT_NAMED_TIMEOUT,
            )
            for node in nodes
        }
        return {node: future.result() for node, future in futures.items()}


def read_remote(
    settings: Settings,
    node: str,
    desired: Desired,
    workdir: Path,
    connect_timeout: int = CONNECT_TIMEOUT,
) -> NodeRead:
    """
    Read a node: its DEPLOY_DIR and what runs there (read-only; runs alongside other nodes').

    Args:
        settings (Settings):
            labctl's settings (the docker CLI).
        node (str):
            The node.
        desired (Desired):
            Its bundle (where DEPLOY_DIR is, and the names in it that are data).
        workdir (Path):
            Where its stack files are downloaded.
        connect_timeout (int):
            Seconds ssh waits for the node (default: CONNECT_TIMEOUT).

    Returns:
        NodeRead:
            What was found, or why it was not.
    """
    home = desired.dirs.deploy_dir
    remote = node_remote(node, connect_timeout)
    data = data_names(desired)
    try:
        on_node = read_node(remote, home, desired.top_level, data)
        # DEPLOY_DIR changed in the repo: the node's files are still where the last apply put
        # them, which the node's pointer says. The pointer is per ssh user, so it can be another
        # node's (two nodes on one host): only a record of this node's is followed.
        moved_from = ""
        if on_node.pointer and on_node.pointer != home and on_node.applied is None:
            at_old = read_node(remote, on_node.pointer, desired.top_level, data)
            if at_old.applied is not None and at_old.applied.node == node:
                on_node, home, moved_from = at_old, on_node.pointer, on_node.pointer
    except Unreachable as exc:
        return NodeRead(node, unreachable=str(exc).removeprefix(f"{node}: "))
    except (RemoteError, ComposeError) as exc:
        return NodeRead(node, error=str(exc))
    if not on_node.exists:
        return NodeRead(node, on_node, home, moved_from)
    dirs = on_node.applied.dirs.labelled_like(desired.dirs) if on_node.applied else desired.dirs
    folder = workdir / f"{node}.current" / (PurePosixPath(home).name or "docker")
    try:
        fetch_stack_files(remote, home, on_node, desired.top_level, folder)
        state = current_state(settings, node, folder, dirs, on_node.projects)
    except (RemoteError, ComposeError) as exc:
        return NodeRead(
            node, on_node, home, moved_from, error=f"cannot read the stacks in {home}: {exc}"
        )
    env_path = folder / ".env"
    recorded_secrets: frozenset[str] = frozenset()
    if env_path.is_file():
        current_env = parse_env(env_path.read_text(encoding="utf-8", errors="replace"))
        recorded_secrets = frozenset(
            value
            for key, value in current_env.items()
            if value and (key in desired.env.secret_keys or SECRET_NAME.search(key))
        )
    return NodeRead(node, on_node, home, moved_from, state, recorded_secrets=recorded_secrets)


def _nothing_there(read: NodeRead) -> bool:
    """No DEPLOY_DIR, or one with no services and nothing in it but data and labctl's own."""
    on_node = read.on_node
    if on_node is None or not on_node.exists:
        return True
    services = read.state is not None and bool(read.state.services)
    return not services and all(kind == "data" for kind in on_node.names.values())


def _collect_remote(
    result: Collected,
    settings: Settings,
    node: str,
    desired: Desired,
    workdir: Path,
    locked: bool = False,
    repo: ConfigRepo | None = None,
    base: str = "",
    named: bool = True,
    read: NodeRead | None = None,
) -> str:
    """Read the node into ``result``. Returns why it cannot be reached, or "" when it was.

    With ``repo``, the node's recorded commit is checked against ``base`` (the commit planned), and
    a missing apply tag its record names is recreated. A node not named (``named`` False) is only
    looked at: its lock and edits are not its plan's business, and a node that cannot be read is
    not an error (why is returned, and it is planned as of its tag). ``read``: already read.
    """
    found = read or read_remote(settings, node, desired, workdir)
    if found.unreachable:
        return found.unreachable
    if found.error and not named:
        return found.error
    on_node, home = found.on_node, found.home
    if on_node is not None and on_node.lock is not None and not locked and named:
        done = "; ".join(on_node.lock) or "nothing recorded"
        result.errors.append(
            f"{node}: an apply holds ~/{LOCK} (running now, or interrupted). Its log: {done}. "
            f"Once nothing runs there and the node is checked: `labctl node unlock {node}`"
        )
        return ""
    if found.error or on_node is None:
        result.errors.append(f"{node}: {found.error}")
        return ""
    view = result.nodes[node]
    view.on_node = on_node
    if not on_node.exists:  # a new node: nothing runs there yet
        view.recorded = NodeState.of(node)
        view.recorded_dirs = desired.dirs
        view.source, view.detail = "first", f"never applied; {home} does not exist yet"
        return ""
    applied = on_node.applied
    state = found.state or NodeState.of(node)
    view.recorded = state
    view.recorded_dirs = applied.dirs.labelled_like(desired.dirs) if applied else desired.dirs
    view.recorded_secrets = found.recorded_secrets
    view.gone = tuple(sorted(set(on_node.projects) - set(state.stacks)))

    if applied is None:
        count, stacks = len(state.services), len(state.stacks)
        view.source = "first"
        view.detail = (
            f"never applied; what is there now: {count} services in {home} "
            f"({plural(stacks, 'stack')})"
        )
        return ""
    where = f" at the old DEPLOY_DIR {found.moved_from}" if found.moved_from else ""
    view.source = "node"
    detail = f"applied {applied.applied_at}{where}"
    if not named:
        if applied.commit and repo is not None:
            detail += f" from {applied.commit[:7]}{_behind(repo, applied.commit, base)}"
        view.detail = f"not named; {detail}"
        return ""
    if repo is not None:
        detail += f" from {applied.commit[:7]}{_behind(repo, applied.commit, base)}"
        try:
            _check_commit(result, repo, node, applied, base, on_node)
        except RepoError as exc:
            result.repo_notices.append(f"{node}: {exc}")
    view.detail = detail
    view.drift = drift_changes(applied, on_node)
    return ""


def _behind(repo: ConfigRepo, commit: str, base: str) -> str:
    if not repo.has_commit(commit):
        return ""
    count = repo.count_between(commit, base)
    return f", {plural(count, 'commit')} behind" if count else ""


def _check_commit(
    result: Collected, repo: ConfigRepo, node: str, applied: Record, base: str, on_node: OnNode
) -> None:
    """The node's commit against the repo: known here, contained in what is planned, its tag
    present (recreated from the record when not)."""
    short = applied.commit[:7]
    if not repo.has_commit(applied.commit):
        result.repo_notices.append(
            f"{node} was applied from {short}, which this clone does not have (git fetch, or "
            "pull); planned against the node as it is, and apply records the commit planned"
        )
        result.nodes[node].untracked = True  # recorded again, with the commit planned
        return
    if not repo.is_ancestor(applied.commit, base):
        lost = repo.subjects(f"{base}..{applied.commit}")
        listed = "; ".join(lost[:5]) + (f"; and {len(lost) - 5} more" if len(lost) > 5 else "")
        result.repo_notices.append(
            f"{node} was applied from {short}, which {base[:7]} does not contain; applying it "
            f"undoes: {listed}"
        )
    if applied.tag and repo.tag_commit(applied.tag) is None:
        up = {
            container.project
            for container in on_node.containers
            if container.up and container.project in on_node.projects
        }
        info = TagInfo(
            applied.applied_at,
            "recreated from the node's record",
            "",
            tuple(sorted(up)),
            applied.dirs,
        )
        repo.tag_applied(node, applied.tag.rsplit("/", 1)[-1], applied.commit, info)
    latest = repo.last_applied(node)
    if latest is not None and latest.commit != applied.commit:
        result.repo_notices.append(
            f"{node} reports {short} ({applied.tag or 'no tag'}), but its latest apply tag is "
            f"{latest.tag} ({latest.commit[:7]}); the node is what counts"
        )


def _collect_baseline(
    result: Collected,
    settings: Settings,
    node: str,
    repo: ConfigRepo,
    work: Path,
    why: str,
    secrets: Secrets,
) -> None:
    """A node not read (``why``: not named): its state as of its latest apply tag, rebuilt from
    that commit's tree. Secrets are not in the repo, so today's stand in (the best known), and
    `_HOST_IP_` is the address the tag recorded (a tag without one keeps a placeholder)."""
    try:
        applied = repo.last_applied(node)
    except RepoError as exc:
        result.errors.append(f"{node}: {exc}")
        return
    view = result.nodes[node]
    if applied is None:
        view.recorded = None
        view.source, view.detail = "none", f"{why}; no apply tag"
        return
    if applied.info is None:
        result.errors.append(f"{node}: {applied.tag} is not a labctl apply tag (no trailers)")
        return
    folder = work / _BASELINES
    tree = folder / node / _TREE
    try:
        repo.export(applied.commit, tree)
        then = resolve_desired(
            settings,
            node,
            secrets,
            folder,
            None,
            tree,
            baseline=True,
            address=applied.info.host_ip,
        )
        resolved = [(then.state.stacks[name], config) for name, config in then.configs.items()]
        dirs = applied.info.dirs.labelled_like(view.desired.dirs)
        view.recorded = reduce_stacks(node, resolved, dirs, running=applied.info.stacks_up)
    except (RepoError, ComposeError, EnvError, OSError) as exc:
        result.errors.append(f"{node}: cannot rebuild {applied.tag}: {exc}")
        return
    view.recorded_dirs = dirs
    behind = _behind(repo, applied.commit, result.base)
    view.source = "tag"
    view.detail = f"{why}; as of {applied.tag} ({applied.commit[:7]}{behind}); drift not checked"


#############################################################################


# Reading a node


#############################################################################


def data_names(desired: Desired) -> tuple[str, ...]:
    """Top-level names in DEPLOY_DIR that hold data by the repo: where an env path (APPDATA_DIR,
    LOGS_DIR, ...) or a bind mount points, unless the bundle has the name itself."""
    home = PurePosixPath(desired.dirs.deploy_dir)
    paths = [value for value in desired.env.values.values() if value.startswith("/")]
    paths += [
        str(mount.get("source", ""))
        for config in desired.configs.values()
        for service in (config.get("services") or {}).values()
        for mount in service.get("volumes") or []
        if mount.get("type") == "bind"
    ]
    names = {
        PurePosixPath(path).relative_to(home).parts[0]
        for path in paths
        if PurePosixPath(path) != home and PurePosixPath(path).is_relative_to(home)
    }
    return tuple(sorted(names - set(desired.top_level)))


def read_node(
    remote: Remote, deploy_dir: str, hashed: Sequence[str], data: Sequence[str]
) -> OnNode:
    output = remote.run_script(_READ_NODE, deploy_dir, *hashed, "--", *data)
    return parse_node_output(output, deploy_dir)


def parse_node_output(output: str, deploy_dir: str) -> OnNode:
    parts = sections(output)
    lock = tuple(line for line in parts["locked"] if line.strip()) if "locked" in parts else None
    pointer = "".join(parts.get("pointer", [])).strip()
    containers = parse_containers(parts.get("containers", []), deploy_dir)
    listeners = parse_listeners(parts.get("listeners", []))
    missing = frozenset(line for line in parts.get("missing", []) if line.strip())
    if "nohome" in parts:
        return OnNode(
            None,
            {},
            lock=lock,
            exists=False,
            pointer=pointer,
            containers=containers,
            listeners=listeners,
            missing=missing,
        )
    if "applied-empty" in parts:
        raise ComposeError(f"invalid {RECORD}: file is empty")
    applied_text = "\n".join(parts.get("applied", [])).strip()
    applied: Record | None = None
    if applied_text:
        try:
            applied = Record.from_json(json.loads(applied_text))
        except json.JSONDecodeError as exc:
            raise ComposeError(f"invalid {RECORD}: {exc}") from exc
    names: dict[str, str] = {}
    for line in parts.get("names", []):
        if line.strip():
            kind, name = line.split(" ", 1)
            names[name] = kind
    files: dict[str, str] = {}
    for line in parts.get("files", []):
        if line.strip():
            digest, path = line.split(maxsplit=1)
            files[path.removeprefix("./")] = digest
    projects_text = "\n".join(parts.get("projects", [])).strip()
    try:
        projects_raw = json.loads(projects_text) if projects_text else []
    except json.JSONDecodeError as exc:
        raise ComposeError(f"cannot parse compose projects JSON: {exc}") from exc
    return OnNode(
        applied=applied,
        files=files,
        projects=projects_in(projects_raw, deploy_dir),
        lock=lock,
        pointer=pointer,
        names=names,
        containers=containers,
        listeners=listeners,
        missing=missing,
    )


def projects_in(
    projects: Sequence[Mapping[str, Any]], deploy_dir: str
) -> dict[str, tuple[str, ...]]:
    """Of `docker compose ls --format json` rows, the projects whose files are all in DEPLOY_DIR:
    name -> files relative to it."""
    found: dict[str, tuple[str, ...]] = {}
    prefix = deploy_dir.rstrip("/") + "/"
    for project in projects:
        paths = [path for path in str(project.get("ConfigFiles", "")).split(",") if path]
        if paths and all(path.startswith(prefix) for path in paths):
            found[project["Name"]] = tuple(path.removeprefix(prefix) for path in paths)
    return found


def drift_changes(applied: Record, on_node: OnNode) -> tuple[str, ...]:
    """Edits made on the node since the apply: files apply wrote that were changed, added or
    removed there."""
    managed = set(top_level(applied.manifest))
    changes: list[str] = []
    for path in sorted(applied.manifest.keys() | on_node.files.keys()):
        if path.split("/", 1)[0] not in managed:
            continue
        if path not in on_node.files:
            changes.append(f"{path}: removed on node")
        elif path not in applied.manifest:
            changes.append(f"{path}: added on node")
        elif applied.manifest[path] != on_node.files[path]:
            changes.append(f"{path}: changed on node")
    return tuple(changes)


def compose_may_need(name: str, kind: str) -> bool:
    """A top-level name of DEPLOY_DIR that is downloaded before any stack is resolved: a dot
    file, a compose file or an env file."""
    return kind == "file" and (name.startswith(".") or name.endswith((".yml", ".yaml", ".env")))


def fetch_stack_files(
    remote: Remote, deploy_dir: str, on_node: OnNode, bundle_names: Sequence[str], folder: Path
) -> None:
    """Download into ``folder`` what compose needs to resolve the node's stacks: the names the
    bundle has or apply wrote, top-level compose and env files, the folders that stacks with
    containers run from, and the files/folders compose files reference (includes, extends,
    env_file, configs, secrets, build contexts)."""
    kinds = {name: kind for name, kind in on_node.names.items() if kind != "data"}
    managed = set(top_level(on_node.applied.manifest)) if on_node.applied else set()
    downloaded = {
        name
        for name, kind in kinds.items()
        if name in bundle_names or name in managed or compose_may_need(name, kind)
    }
    downloaded |= {path.split("/", 1)[0] for files in on_node.projects.values() for path in files}
    downloaded &= kinds.keys()
    folder.mkdir(parents=True)
    if downloaded:
        remote.download(deploy_dir, sorted(downloaded), folder)
    scanned: set[Path] = set()
    while True:
        more: set[str] = set()
        for yml in sorted(folder.rglob("*")):
            if yml in scanned or not yml.is_file() or not yml.name.endswith((".yml", ".yaml")):
                continue
            scanned.add(yml)
            rel_dir = posixpath.dirname(yml.relative_to(folder).as_posix())
            text = yml.read_text(encoding="utf-8", errors="replace")
            for entry in referenced_paths(text):
                if "$" in entry or entry.startswith("/"):
                    continue
                target = posixpath.normpath(posixpath.join(rel_dir, entry))
                parts = PurePosixPath(target).parts
                if parts and parts[0] not in ("/", "..", "."):
                    more.add(parts[0])
        needed = (more & kinds.keys()) - downloaded
        if not needed:
            break
        remote.download(deploy_dir, sorted(needed), folder)
        downloaded |= needed


def current_state(
    settings: Settings,
    node: str,
    folder: Path,
    dirs: Dirs,
    projects: Mapping[str, tuple[str, ...]],
) -> NodeState:
    """
    A node's stacks, from a folder of its files, resolved with paths as on the node.

    Args:
        settings (Settings):
            labctl's settings (the docker CLI).
        node (str):
            The node's name.
        folder (Path):
            A local copy of the node's DEPLOY_DIR files that compose needs.
        dirs (Dirs):
            The node's DEPLOY_DIR and APPDATA_DIR as they are now.
        projects (Mapping[str, tuple[str, ...]]):
            The compose projects with containers there, by name, with their files.

    Returns:
        NodeState:
            Each top-level stack file (found by the rule the bundle uses), and each project with
            containers that runs from other files. A project whose files are gone is left out:
            it is trash (``NodeView.gone``).
    """
    location = Location(str(folder), docker_cli=settings.docker_cli)
    files = [path.name for path in folder.iterdir() if path.is_file()]
    stacks, _ = find_stacks(location, stack_candidates(location, files))
    known = {stack.name for stack in stacks}
    for name, paths in sorted(projects.items()):
        if name in known:
            continue
        if all((folder / path).is_file() for path in paths):
            stacks.append(Stack(name, paths))
    resolved = resolve_stacks(location, stacks, dirs.deploy_dir)
    return reduce_stacks(
        node,
        resolved,
        dirs,
        running=projects.keys(),
        deploy_dir=dirs.deploy_dir,
        files=manifest(folder),
    )


#############################################################################


# Records


#############################################################################


def make_record(desired: Desired, when: datetime, commit: str = "", tag: str = "") -> Record:
    return Record(
        when.isoformat(timespec="seconds"),
        desired.dirs,
        tuple(desired.state.stacks.values()),
        desired.files,
        commit,
        tag,
        desired.node,
    )
