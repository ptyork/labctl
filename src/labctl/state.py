"""State model shared by the planner and state collection.

Every node has a desired state (from the repo) and a recorded state (what labctl last applied).
Both are reduced to the same shape: the node's compose services, keyed by ``stack/service`` (or
``service`` when stack is empty), and the stacks (compose projects) they belong to. Different
stacks on one node may each define a service with the same compose name (e.g. ``postgres``).
Which file defines a service does not matter; compose's resolved output is the source of truth.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath

# The target meaning every node (plan, apply, labctl node): no node may be called this.
ALL = "all"


@dataclass(frozen=True)
class Dirs:
    """A node's configured roots: deploy_dir and one or more managed data directories."""

    deploy_dir: str
    appdata_dir: str = ""
    managed: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.managed and self.appdata_dir:
            object.__setattr__(self, "managed", (("APPDATA_DIR", self.appdata_dir),))
        elif self.managed:
            normalized = tuple(
                (name, str(PurePosixPath(path)) if path else path) for name, path in self.managed
            )
            object.__setattr__(self, "managed", normalized)
            if not self.appdata_dir:
                object.__setattr__(self, "appdata_dir", normalized[0][1])

    @classmethod
    def from_managed(cls, deploy_dir: str, managed: Iterable[tuple[str, str]]) -> Dirs:
        items = tuple((name, path) for name, path in managed if path)
        primary = items[0][1] if items else ""
        return cls(deploy_dir=deploy_dir, appdata_dir=primary, managed=items)

    @property
    def roots(self) -> tuple[tuple[str, str], ...]:
        """Outermost (non-nested) managed roots as ``(var_name, path)``, in managed order.

        Overlapping or identical managed dirs collapse to their outermost ancestor:
        ``A=/abc, B=/abc/b, C=/cba`` -> ``(("A", "/abc"), ("C", "/cba"))``.
        """
        candidates: list[tuple[str, PurePosixPath]] = []
        for name, raw in self.managed:
            if not raw:
                continue
            path = PurePosixPath(raw)
            if any(path == existing or path.is_relative_to(existing) for _, existing in candidates):
                continue
            candidates = [(n, p) for n, p in candidates if not p.is_relative_to(path)]
            candidates.append((name, path))
        return tuple((name, str(path)) for name, path in candidates)

    @property
    def root_paths(self) -> tuple[str, ...]:
        """Outermost managed root paths (where .labctl/{incoming,archive} live)."""
        return tuple(path for _, path in self.roots)

    @property
    def primary_root(self) -> str:
        """The outermost root containing the primary (first) managed dir (for volume archives)."""
        if not self.managed:
            return self.appdata_dir
        primary = PurePosixPath(self.managed[0][1])
        for _, root in self.roots:
            if primary == PurePosixPath(root) or primary.is_relative_to(root):
                return root
        return self.appdata_dir

    @property
    def primary_root_var(self) -> str:
        """Var name of the outermost root containing the primary managed dir."""
        primary = self.primary_root
        for var, root in self.roots:
            if root == primary:
                return var
        return self.managed[0][0] if self.managed else "APPDATA_DIR"

    def labelled_like(self, new: Dirs) -> Dirs:
        """These dirs under the variable names (and order) ``new`` uses, so that the same data has
        the same key in both: a root is the same one when its path is, else when its variable is;
        a primary root found neither way became the new primary one."""
        if self.managed == new.managed or not self.managed or not new.managed:
            return self
        left = list(self.managed)
        found: dict[str, str] = {}

        def pair(var: str, old: tuple[str, str] | None) -> None:
            if var not in found and old in left:
                left.remove(old)
                found[var] = old[1]

        for item in new.managed:
            pair(item[0], item)
        for var, path in new.managed:
            pair(var, next((old for old in left if old[1] == path), None))
        for var, _ in new.managed:
            pair(var, next((old for old in left if old[0] == var), None))
        pair(new.managed[0][0], self.managed[0])

        names = dict(new.managed)
        managed = [(var, found[var]) for var in names if var in found]
        # No longer managed: kept under a name of its own, unless it holds a root that still is.
        managed += [
            (f"{var}_OLD" if var in names else var, path)
            for var, path in left
            if not any(PurePosixPath(kept).is_relative_to(path) for kept in found.values())
        ]
        # Bare keys are the primary root's: a primary root new to the node takes part as it is.
        primary = new.primary_root_var
        if primary not in dict(managed):
            managed.insert(0, (primary, names[primary]))
        return Dirs.from_managed(self.deploy_dir, managed)

    @property
    def is_default_single(self) -> bool:
        return self.managed == (("APPDATA_DIR", self.appdata_dir),)


@dataclass(frozen=True)
class Stack:
    """A compose project on a node: its name and the files compose runs together (-f, in order).

    Files are relative to DEPLOY_DIR. Files that share a project name always run together: run
    one at a time, `up --remove-orphans` would remove the others' containers.
    """

    name: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class Volume:
    """A named volume holding node data, by its real Docker name (compose prefixes a stack's own
    volumes with the project: key ``pgdata`` in ``lab-node-a`` is ``lab-node-a_pgdata``)."""

    name: str
    key: str  # the compose key in its stack
    stack: str
    external: bool = False  # `external: true`: compose never creates it


@dataclass(frozen=True)
class Network:
    """A network a stack declares, by its real Docker name (``reverse_proxy``, or compose's
    ``<project>_default``). ``config``: its resolved definition as canonical JSON; compose
    recreates the network when that changes."""

    name: str
    key: str  # the compose key in its stack
    stack: str
    config: str = ""
    services: tuple[str, ...] = ()  # the stack's services attached to it


@dataclass(frozen=True)
class Service:
    """One compose service as deployed (or to be deployed) on one node.

    data_paths: bind sources under the node's APPDATA_DIR, relative to it.
    volumes: named volumes the service mounts that hold node data (real Docker names).
    fingerprint: hash of the service's resolved definition and its stack. A change on the same
        node means the service must be redeployed.
    mounts: (container path, data key) for each data path and volume: how renamed data is
        recognised (same container path, other directory or volume).
    stack: the compose project the service belongs to.
    anonymous: container paths of anonymous volumes (no stable name: never moved).
    remote: (volume name, where its data is) for volumes on remote storage (NFS, CIFS, another
        driver): not node data, never copied; each node mounts the same storage.
    config: the resolved definition as canonical JSON, for showing what an update changes. Not
        part of equality (the fingerprint is).

    A service with neither data paths nor volumes is stateless: nothing of it ever migrates.
    """

    name: str
    data_paths: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()
    fingerprint: str = ""
    mounts: tuple[tuple[str, str], ...] = ()
    stack: str = ""
    anonymous: tuple[str, ...] = ()
    remote: tuple[tuple[str, str], ...] = ()
    config: str = field(default="", compare=False, repr=False)

    @property
    def key(self) -> str:
        """Stable key on a node: ``stack/name``, or ``name`` when stack is empty."""
        return service_key(self.stack, self.name)

    @property
    def image(self) -> str:
        """The image's repository (``postgres``, ``ghcr.io/immich-app/postgres``), ``build`` for one
        built here; "" when the definition is not known."""
        definition = json.loads(self.config) if self.config else {}
        image = str(definition.get("image") or "").partition("@")[0]
        if not image:
            return "build" if definition.get("build") else ""
        folder, slash, name = image.rpartition("/")
        repository = folder + slash + name.partition(":")[0]
        return repository.removeprefix("docker.io/").removeprefix("library/")

    def same_app(self, stack: str, image: str) -> bool:
        """Whether a service of this name in ``stack`` may be this one: in another stack only when
        it runs the same image (many apps have a ``db``). An unknown image is not held against
        it."""
        return self.stack == stack or not (self.image and image) or self.image == image

    @property
    def stateful(self) -> bool:
        return bool(self.data_paths or self.volumes)

    @property
    def data_keys(self) -> tuple[str, ...]:
        return (*self.data_paths, *(volume_key(volume) for volume in self.volumes))

    def with_keys(self, moved: Callable[[str], str]) -> Service:
        """This service with every data key passed through ``moved`` (a key stays a path or a
        volume)."""
        keys = [moved(data_key) for data_key in self.data_keys]
        return replace(
            self,
            data_paths=tuple(dict.fromkeys(key for key in keys if not is_volume(key))),
            volumes=tuple(dict.fromkeys(volume_name(key) for key in keys if is_volume(key))),
            mounts=tuple((target, moved(k)) for target, k in self.mounts),
        )


@dataclass(frozen=True)
class NodeState:
    node: str
    services: Mapping[str, Service] = field(default_factory=dict)
    stacks: Mapping[str, Stack] = field(default_factory=dict)
    volumes: Mapping[str, Volume] = field(default_factory=dict)  # by real name
    networks: Mapping[str, Network] = field(default_factory=dict, compare=False)  # by real name

    @classmethod
    def of(
        cls,
        node: str,
        *services: Service,
        stacks: Iterable[Stack] = (),
        volumes: Iterable[Volume] = (),
        networks: Iterable[Network] = (),
    ) -> NodeState:
        return cls(
            node=node,
            services={service.key: service for service in services},
            stacks={stack.name: stack for stack in stacks},
            volumes={volume.name: volume for volume in volumes},
            networks={network.name: network for network in networks},
        )

    def services_in(self, stack: str) -> list[str]:
        """The compose service names of the stack's services, in name order."""
        return sorted(service.name for service in self.services.values() if service.stack == stack)

    def service_keys_in(self, stack: str) -> list[str]:
        """The service keys of the stack's services, in key order."""
        return sorted(key for key, service in self.services.items() if service.stack == stack)


@dataclass(frozen=True)
class Scope:
    """Which nodes a run may contact and change.

    Skipped nodes (not named) are still read and planned against, but never changed; a migrate
    between a named node and a skipped one blocks the plan.
    """

    skipped: frozenset[str] = frozenset()
    named: frozenset[str] = frozenset()  # the nodes named one by one (none for 'all')

    @classmethod
    def build(cls, nodes: set[str], targets: Iterable[str]) -> Scope:
        """The nodes named on the command line, or 'all' of them."""
        named = set(targets)
        if not named:
            raise ValueError(f"Name the nodes, or 'all'. Nodes: {', '.join(sorted(nodes))}")
        if ALL in nodes:
            raise ValueError(f"a node may not be called '{ALL}'")
        if ALL in named:
            if len(named) > 1:
                raise ValueError(f"'{ALL}' already means every node")
            return cls()
        unknown = named - nodes
        if unknown:
            raise ValueError(
                f"Unknown node(s): {', '.join(sorted(unknown))}. Nodes: {', '.join(sorted(nodes))}"
            )
        return cls(skipped=frozenset(nodes - named), named=frozenset(named))

    def in_scope(self, node: str) -> bool:
        return node not in self.skipped


def service_key(stack: str, name: str) -> str:
    """Stable identifier for a service on a node: ``stack/name``, or ``name`` if stack is empty."""
    return f"{stack}/{name}" if stack else name


def service_name(key: str) -> str:
    """The compose service name part of a service key (``postgres`` from ``immich/postgres``)."""
    return key.rsplit("/", 1)[-1]


def service_stack(key: str) -> str:
    """The stack part of a service key (``immich`` from ``immich/postgres``; ``""`` when none)."""
    stack, sep, _ = key.rpartition("/")
    return stack if sep else ""


#############################################################################


# Data keys


#############################################################################
# A data key is a path relative to APPDATA_DIR ("plexms/config") or a named volume by its real
# name ("volume:lab-node-a_pgdata"). The path helpers also work on absolute paths.

_VOLUME_PREFIX = "volume:"


def is_volume(key: str) -> bool:
    return key.startswith(_VOLUME_PREFIX)


def volume_key(name: str) -> str:
    return _VOLUME_PREFIX + name


def volume_name(key: str) -> str:
    return key.removeprefix(_VOLUME_PREFIX)


def make_data_key(root_var: str, rel: str, primary_root_var: str) -> str:
    """Data key for ``rel`` under ``root_var``: bare for primary, ``VAR:rel`` otherwise."""
    return rel if root_var == primary_root_var else f"{root_var}:{rel}"


def split_data_key(key: str) -> tuple[str, str]:
    """``(root_var, rel_path)`` for a non-volume data key (``""`` for the primary root)."""
    if not is_volume(key) and ":" in key:
        prefix, rel = key.split(":", 1)
        if prefix and "/" not in prefix:
            return prefix, rel
    return "", key


def key_root_and_rel(root_or_dirs: str | Dirs, key: str) -> tuple[str, str]:
    """``(outermost_root_path, rel_path)`` for a non-volume data key."""
    if isinstance(root_or_dirs, str):
        _, rel = split_data_key(key)
        return root_or_dirs, rel
    var, rel = split_data_key(key)
    if not var:
        return root_or_dirs.primary_root, rel
    for rvar, rpath in root_or_dirs.roots:
        if rvar == var:
            return rpath, rel
    for mvar, mpath in root_or_dirs.managed:
        if mvar == var:
            mp = PurePosixPath(mpath)
            for _, rpath in root_or_dirs.roots:
                if mp == PurePosixPath(rpath) or mp.is_relative_to(rpath):
                    extra = mp.relative_to(rpath).as_posix()
                    return rpath, rel if extra == "." else f"{extra}/{rel}"
    return root_or_dirs.primary_root, rel


def under(path: str, parent: str) -> bool:
    """``path`` is strictly inside ``parent``."""
    if is_volume(path) or is_volume(parent):
        return False
    p_root, p_rel = split_data_key(path)
    q_root, q_rel = split_data_key(parent)
    if p_root != q_root:
        return False
    return p_rel != q_rel and PurePosixPath(p_rel).is_relative_to(q_rel)


def overlaps(a: str, b: str) -> bool:
    """Same data, or one inside the other. Volumes and keys in different roots never overlap."""
    if is_volume(a) or is_volume(b):
        return a == b
    return a == b or under(a, b) or under(b, a)


def key_label(key: str) -> str:
    """A data key as shown in plans: ``plex/``, ``DB_DIR:pg/``, or ``volume lab_pgdata``."""
    return f"volume {volume_name(key)}" if is_volume(key) else f"{key}/"


def data_spec(root: str | Dirs, key: str) -> str:
    """What a probe takes for a data key: the absolute path under its root, or the volume key."""
    if is_volume(key):
        return key
    base, rel = key_root_and_rel(root, key)
    return str(PurePosixPath(base) / rel)


def mount_spec(root: str | Dirs, key: str) -> str:
    """A data key as docker -v takes it: the directory under its root, or the volume's name."""
    if is_volume(key):
        return volume_name(key)
    base, rel = key_root_and_rel(root, key)
    return f"{base}/{rel}"
