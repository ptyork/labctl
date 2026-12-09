from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from conftest import needs_docker

from labctl import docker
from labctl.apply import (
    ApplyError,
    Executor,
    NodeWork,
    RollbackFailed,
    _migrate_and_move,
    node_work,
)
from labctl.bundle import Desired, Location, manifest, resolve_stacks
from labctl.collect import Collected, NodeView, OnNode, Record, current_state
from labctl.envfile import CompiledEnv
from labctl.layout import HOME_POINTER, RECORD
from labctl.moves import DATA, VOLUME, Move
from labctl.node import ArchiveReuse
from labctl.planner import Migrate, Plan, Restore, Update, make_plan
from labctl.remote import Remote
from labctl.runtime import Container, NodeRuntime, Stop, TakeDown, analyse
from labctl.settings import Settings
from labctl.stack import Seen, Snapshot
from labctl.state import Dirs, NodeState, Scope, Service, Stack, Volume

HOME, APPDATA = "/srv/docker", "/srv/appdata"
OLD = Stack("docker", ("docker-compose.yml",))
NEW = Stack("homelab-cirdan", ("docker-compose.yml",))


class FakeNode:
    """Records what apply runs; ``fail`` names a step (a substring of it) that fails."""

    def __init__(
        self, fail: str = "", undo_fails: bool = False, says: tuple[str, ...] = ()
    ) -> None:
        self.calls: list[str] = []
        self.says = says  # what compose up prints
        self.fail = fail
        self.undo_fails = undo_fails
        self.rolling_back = False
        self.volumes: dict[str, bool] = {}
        self.users: dict[str, list[str]] = {}
        self.sidecars: dict[str, dict[str, object]] = {}

    @property
    def name(self) -> str:
        remote: Remote | None = getattr(self, "remote", None)
        return remote.host if remote else "cirdan"

    def _call(self, text: str) -> None:
        self.calls.append(text)
        if self.fail and self.fail in text and not self.rolling_back:
            self.rolling_back = True
            raise ApplyError(f"failed: {text}")
        if self.rolling_back and self.undo_fails:
            raise ApplyError(f"undo failed: {text}")

    def run(self, *args: str, cwd: str = "/") -> str:
        if "ps" in args:
            return "\n".join(
                json.dumps({"Name": name, "Service": name, "State": "running", "Health": ""})
                for name in ("plex", "heimdall", "dozzle", "fileflows", "pg")
            )
        if docker.RESTARTS in args:  # every container: restarted ``restarts`` times, up since then
            names = args[args.index("sh", 1) + 1 :]
            return f"{self.now}\n" + "\n".join(
                f"/{name} {self.restarts} 1970-01-01T00:01:40Z" for name in names
            )
        self._call(" ".join(args))
        return ""

    now, restarts = 1000, 0  # the node's clock (the containers started at 100)
    snapshots: list[Snapshot] = []  # what snapshot() returns, in turn (then the last again)

    def snapshot(self) -> Snapshot:
        if len(self.snapshots) > 1:
            return self.snapshots.pop(0)
        return self.snapshots[0] if self.snapshots else {}

    def script(self, script: str, *args: str) -> None:
        if HOME_POINTER in script:
            name = "pointer"
        else:
            name = "swap-out" if "previous/*" in script else "swap-in"
        self._call(f"{name} {' '.join(args)}")

    def compose(self, home: str, stack: Stack, *args: str, watch: Any = None) -> None:
        self._call(f"compose {home} {stack.name} {' '.join(args)}")

    def upload(self, local: Path, dest: str) -> None:
        if (local / RECORD).is_file():
            self.record = Record.from_json(json.loads((local / RECORD).read_text()))
        self._call(f"upload {dest}")

    record: Record | None = None

    def exists(self, path: str) -> bool:
        return True

    def move(self, now: str, new: str) -> Callable[[], object]:
        self._call(f"move {now} {new}")
        return partial(self.move, new, now)

    def delete_moved_away(self) -> list[str]:
        return []

    def helper(self, root: str, script: str, *args: str, read_only: bool = False) -> str:
        if "printf" in script:  # an archive entry's sidecar
            self.sidecars[args[0]] = json.loads(args[1])
            self._call(f"sidecar {args[0]}")
            return ""
        self._call(f"helper {root} {' '.join(args)}")
        return ""

    # Volumes: name -> has data.
    def volume_exists(self, name: str) -> bool:
        return name in self.volumes

    def has_data(self, spec: str) -> bool:
        return self.volumes.get(spec, True)

    def volume_labels(self, name: str) -> dict[str, str]:
        return {"com.docker.compose.project": "docker"}

    def volume_create(self, name: str, labels: dict[str, str]) -> None:
        self._call(f"volume create {name} {sorted(labels.items())}")
        self.volumes[name] = False

    def volume_remove(self, name: str) -> None:
        self._call(f"volume rm {name}")
        self.volumes.pop(name, None)

    def volume_users(self, name: str) -> list[str]:
        return self.users.get(name, [])

    def copy(self, source: str, target: str) -> None:
        self._call(f"copy {source} {target}")

    def sums(self, spec: str) -> str:
        self._call(f"sums {spec}")
        return self.sums_of.get(spec, "abc  ./x\n")

    def data_state(self, appdata: str, key: str) -> str:
        return self.states.get(key, "missing")

    def inspect_archive_reuse(
        self, appdata: str, staging: str, pairs: list[tuple[str, str]]
    ) -> ArchiveReuse:
        return self.archive_reuse

    def clone_archive_parallel(
        self,
        appdata: str,
        staging: str,
        entries: list[tuple[str, str]],
        on_progress: Callable[[int, int], None] | None = None,
    ) -> int:
        self._call(f"clone {staging} {' '.join(f'{s}={e}' for s, e in entries)}")
        if on_progress is not None:
            on_progress(10, 10)
        return 10

    def checksums(self, root: str, paths: list[str]) -> str:
        self._call(f"checksums {root} {' '.join(paths)}")
        return self.checksum_text

    def log(self, step: str) -> None:
        pass

    states: dict[str, str] = {}
    archive_reuse: ArchiveReuse = ArchiveReuse()
    checksum_text = "abc  heimdall/config.ini\n"
    sums_of: dict[str, str] = {}


UP = NodeRuntime(start=frozenset({NEW.name}), running=frozenset({OLD.name}))


def work(
    tmp_path: Path,
    moves: tuple[Move, ...] = (),
    node: str = "cirdan",
    services: tuple[str, ...] = ("plex",),
    archive: tuple[str, ...] = ("sonarr",),
    runtime: NodeRuntime = UP,
    volumes: tuple[Volume, ...] = (),
    reason: str = "removed",
    old_services: tuple[Service, ...] = (),
) -> NodeWork:
    """The old stack is up; the repo's stack runs after apply."""
    bundle = tmp_path / f"bundle-{node}"
    bundle.mkdir(exist_ok=True)
    (bundle / "docker-compose.yml").write_text("name: homelab-cirdan\n")
    env = CompiledEnv(values={"DEPLOY_DIR": HOME, "APPDATA_DIR": APPDATA})
    state = NodeState.of(
        node, *(Service(s, stack=NEW.name) for s in services), stacks=[NEW], volumes=volumes
    )
    desired = Desired(node, bundle, env, {}, state, {"docker-compose.yml": "x"})
    return NodeWork(
        node=node,
        desired=desired,
        old_dirs=Dirs(HOME, APPDATA),
        old_stacks=(OLD,),
        old_projects=frozenset({OLD.name}),
        old_stack_of={"heimdall": OLD.name, **{s.name: s.stack for s in old_services}},
        moves=moves,
        archive=tuple((key, reason) for key in archive),
        replace=("apps", "docker-compose.yml"),
        discard=(),
        keep_drift=False,
        runtime=runtime,
        old_services={s.name: s for s in old_services},
    )


def run(node: FakeNode, *works: NodeWork, plan: Plan | None = None) -> Executor:
    executor = Executor(
        lambda text: None, wait=5, when=datetime(2026, 10, 31, 9, 0), commit="c0ffee1"
    )
    nodes = {w.node: node for w in works}
    executor.run(nodes, list(works), plan or Plan())  # type: ignore[arg-type]
    return executor


def test_steps_in_order_and_the_record(tmp_path: Path) -> None:
    node = FakeNode()
    executor = run(node, work(tmp_path))
    assert node.calls == [
        f"compose {HOME} docker down",  # the old stack goes away
        f"mkdir -p {HOME}/.labctl",
        f"rm -rf {HOME}/.labctl/incoming",
        f"upload {HOME}/.labctl/incoming",
        f"swap-in {HOME} apps docker-compose.yml",
        f"compose {HOME} homelab-cirdan up -d --remove-orphans",
        f"move {APPDATA}/sonarr {APPDATA}/.labctl/archive/sonarr-20261031-090000",
        "sidecar .labctl/archive/sonarr-20261031-090000.labctl.json",
        f"upload {HOME}",  # .labctl/applied.json and managed
        f"pointer {HOME}",  # ~/.labctl-home
    ]
    assert node.record is not None and node.record.stacks == (NEW,)
    assert (node.record.commit, node.record.tag) == ("c0ffee1", "applied/cirdan/20261031-090000")
    assert executor.recorded == ["cirdan"]


def test_record_only_writes_just_the_record(tmp_path: Path) -> None:
    node = FakeNode()
    executor = run(node, replace(work(tmp_path), record_only=True))
    assert node.calls == [f"upload {HOME}", f"pointer {HOME}"]
    assert executor.recorded == ["cirdan"]


def test_a_node_whose_record_has_no_commit_is_recorded_again(tmp_path: Path) -> None:
    """Nothing to change: no work, unless the record predates git tracking (then only the record
    is written, so the node gets its first apply tag)."""
    desired = work(tmp_path).desired
    on_node = OnNode(None, dict(desired.files), names={"docker-compose.yml": "file"})
    view = NodeView(desired, recorded=desired.state, source="node", on_node=on_node)
    collected = Collected(nodes={"cirdan": view})
    plan = make_plan({"cirdan": desired.state}, {"cirdan": desired.state})
    assert node_work(plan, collected, Scope()) == []
    view.untracked = True
    (job,) = node_work(plan, collected, Scope())
    assert job.record_only


def test_a_failure_undoes_every_step_in_reverse(tmp_path: Path) -> None:
    node = FakeNode(fail="homelab-cirdan up")
    with pytest.raises(ApplyError, match="failed: compose"):
        run(node, work(tmp_path))
    undone = node.calls[
        node.calls.index(f"compose {HOME} homelab-cirdan up -d --remove-orphans") + 1 :
    ]
    assert undone == [
        f"compose {HOME} homelab-cirdan down",
        f"swap-out {HOME} docker-compose.yml",
        f"compose {HOME} docker up -d",
    ]
    assert node.record is None


def test_moves_stop_every_stack_and_are_undone(tmp_path: Path) -> None:
    move = Move("cirdan", DATA, "plexms", "plex", f"{APPDATA}/plexms", f"{APPDATA}/plex", ("plex",))
    moves = (move,)
    node = FakeNode(fail="swap-in")
    with pytest.raises(ApplyError):
        run(node, work(tmp_path, moves))
    assert node.calls == [
        f"compose {HOME} docker down",
        f"move {APPDATA}/plexms {APPDATA}/plex",
        f"mkdir -p {HOME}/.labctl",
        f"rm -rf {HOME}/.labctl/incoming",
        f"upload {HOME}/.labctl/incoming",
        f"swap-in {HOME} apps docker-compose.yml",
        f"move {APPDATA}/plex {APPDATA}/plexms",  # undo, newest first
        f"compose {HOME} docker up -d",
    ]


def test_a_failed_rollback_is_reported(tmp_path: Path) -> None:
    node = FakeNode(fail="homelab-cirdan up", undo_fails=True)
    with pytest.raises(RollbackFailed, match="the locks stay in place"):
        run(node, work(tmp_path))


def test_a_stack_that_kept_running_comes_back_as_it_was(tmp_path: Path) -> None:
    same = replace(
        work(tmp_path, runtime=replace(UP, running=frozenset({NEW.name}))),
        old_stacks=(NEW,),
        old_projects=frozenset({NEW.name}),
    )
    node = FakeNode(fail="homelab-cirdan up")
    with pytest.raises(ApplyError):
        run(node, same)
    assert node.calls == [
        f"mkdir -p {HOME}/.labctl",
        f"rm -rf {HOME}/.labctl/incoming",
        f"upload {HOME}/.labctl/incoming",
        f"swap-in {HOME} apps docker-compose.yml",
        f"compose {HOME} homelab-cirdan up -d --remove-orphans",
        f"swap-out {HOME} docker-compose.yml",  # old files back, then the stack with them
        f"compose {HOME} homelab-cirdan up -d --remove-orphans",  # not what apply added
    ]

    node = FakeNode(fail="swap-in")  # before its up nothing was added: what else is there stays
    with pytest.raises(ApplyError):
        run(node, same)
    assert node.calls[-1] == f"compose {HOME} homelab-cirdan up -d"


# ── What runs after apply ─────────────────────────────────────────────────────


def test_a_stack_that_was_down_gets_its_files_only(tmp_path: Path) -> None:
    """Nothing was up: the old stack's stopped containers go (and come back stopped on undo), the
    repo's stack is checked, not started."""
    down = work(tmp_path, runtime=NodeRuntime())
    node = FakeNode(fail="pointer")
    with pytest.raises(ApplyError):
        run(node, down)
    assert node.calls == [
        f"compose {HOME} docker down",
        f"mkdir -p {HOME}/.labctl",
        f"rm -rf {HOME}/.labctl/incoming",
        f"upload {HOME}/.labctl/incoming",
        f"swap-in {HOME} apps docker-compose.yml",
        f"compose {HOME} homelab-cirdan config --quiet",
        f"move {APPDATA}/sonarr {APPDATA}/.labctl/archive/sonarr-20261031-090000",
        "sidecar .labctl/archive/sonarr-20261031-090000.labctl.json",
        f"upload {HOME}",
        "pointer /srv/docker",
        # undo
        f"move {APPDATA}/.labctl/archive/sonarr-20261031-090000 {APPDATA}/sonarr",
        f"helper {APPDATA}/.labctl/archive sonarr-20261031-090000",  # its sidecar
        f"swap-out {HOME} docker-compose.yml",
        f"compose {HOME} docker up --no-start --remove-orphans",
        f"compose {HOME} docker stop",
    ]


def test_a_stopped_stack_that_apply_starts_is_stopped_again_on_undo(tmp_path: Path) -> None:
    started = replace(
        work(tmp_path, runtime=NodeRuntime(start=frozenset({NEW.name}))),
        old_stacks=(NEW,),
        old_projects=frozenset({NEW.name}),
    )
    node = FakeNode(fail="homelab-cirdan up -d")
    with pytest.raises(ApplyError):
        run(node, started)
    assert node.calls[-3:] == [
        f"swap-out {HOME} docker-compose.yml",
        f"compose {HOME} homelab-cirdan up --no-start --remove-orphans",
        f"compose {HOME} homelab-cirdan stop",
    ]


def test_services_on_a_port_held_outside_docker_are_created_not_started(tmp_path: Path) -> None:
    held = work(tmp_path, services=("plex", "heimdall"), runtime=replace(UP, defer=("heimdall",)))
    node = FakeNode()
    run(node, held)
    ups = [call for call in node.calls if " up " in call]
    assert ups == [
        f"compose {HOME} homelab-cirdan up -d --remove-orphans plex",
        f"compose {HOME} homelab-cirdan up --no-start heimdall",
    ]


def test_stopped_services_stay_down_and_stay_stopped_on_undo(tmp_path: Path) -> None:
    """A service its restart policy leaves down is created, not started, and not waited for; undo
    starts only what ran."""
    runtime = replace(
        UP,
        running=frozenset({NEW.name}),
        stay_down=("heimdall",),
        partly_up={NEW.name: ("plex",)},
    )
    kept = replace(
        work(tmp_path, services=("plex", "heimdall"), runtime=runtime),
        old_stacks=(NEW,),
        old_projects=frozenset({NEW.name}),
    )
    node = FakeNode(fail="pointer")
    with pytest.raises(ApplyError):
        run(node, kept)
    assert [call for call in node.calls if " up " in call] == [
        f"compose {HOME} homelab-cirdan up -d --remove-orphans plex",
        f"compose {HOME} homelab-cirdan up --no-start heimdall",
        # undo
        f"compose {HOME} homelab-cirdan up --no-start --remove-orphans",
        f"compose {HOME} homelab-cirdan up -d plex",
    ]


def test_a_stack_left_down_is_named_at_the_end(tmp_path: Path) -> None:
    said: list[str] = []
    executor = Executor(said.append, wait=5, when=datetime(2026, 10, 31, 9, 0), commit="c0ffee1")
    executor.run({"cirdan": FakeNode()}, [work(tmp_path, runtime=NodeRuntime())], Plan())  # type: ignore[dict-item]
    assert said[-1] == (
        "cirdan/homelab-cirdan was not running, so we didn't automatically start it. Use labctl "
        "stack up cirdan/homelab-cirdan to start it."
    )


def test_each_step_is_marked_and_the_commit_is_asked_only_once_all_applied(tmp_path: Path) -> None:
    said: list[str] = []
    seen_before_commit: list[str] = []

    def commit() -> str:
        seen_before_commit.extend(said)
        return "c0ffee1"

    executor = Executor(said.append, wait=5, when=datetime(2026, 10, 31, 9, 0), commit_with=commit)
    executor.run({"cirdan": FakeNode()}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert seen_before_commit == [
        "[green]✓[/] cirdan: down docker",
        "[green]✓[/] cirdan: files",
        "[green]✓[/] cirdan: up homelab-cirdan: 1/1 running",
        "[green]✓[/] cirdan: check that everything stays up",
        "[green]✓[/] cirdan: archive: sonarr/",
        "",
        "[green]✓[/] cirdan: applied",
        "",
    ]


def test_a_failed_step_is_marked_and_nothing_is_committed(tmp_path: Path) -> None:
    said: list[str] = []
    committed: list[str] = []
    executor = Executor(
        said.append,
        wait=5,
        when=datetime(2026, 10, 31, 9, 0),
        commit_with=lambda: committed.append("x") or "c0ffee1",
    )
    with pytest.raises(ApplyError):
        executor.run({"cirdan": FakeNode(fail="homelab-cirdan up")}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert "[bold red]✗[/] cirdan: up homelab-cirdan" in said
    assert "Rolling back" in said
    assert committed == []


DOCKER_RUN = Container("heimdall", "running", image="heimdall", restart="unless-stopped")
ELSEWHERE = TakeDown(
    "cirdan",
    "media",
    "/opt/media",
    ("/opt/media/compose.yml",),
    True,
    ("sonarr",),
    ("sonarr",),
    (),
    (),
)


def test_what_is_in_the_way_goes_first_and_comes_back_on_undo(tmp_path: Path) -> None:
    runtime = replace(
        UP,
        stops=(Stop("cirdan", DOCKER_RUN, True, ("has the container name heimdall uses",)),),
        take_down=(ELSEWHERE,),
    )
    node = FakeNode(fail="homelab-cirdan up")
    with pytest.raises(ApplyError):
        run(node, work(tmp_path, runtime=runtime))
    renamed = "heimdall-labctl-20261031-090000"
    assert node.calls[:5] == [
        "compose /opt/media media down",
        "docker update --restart=no heimdall",
        "docker stop heimdall",
        f"docker rename heimdall {renamed}",
        f"compose {HOME} docker down",
    ]
    assert node.calls[-4:] == [
        f"docker rename {renamed} heimdall",
        "docker start heimdall",
        "docker update --restart=unless-stopped heimdall",
        "compose /opt/media media up -d",
    ]


def test_a_stopped_container_in_the_way_is_only_renamed(tmp_path: Path) -> None:
    stopped = replace(DOCKER_RUN, state="exited", restart="no")
    runtime = replace(UP, stops=(Stop("cirdan", stopped, True, ("name",)),))
    node = FakeNode()
    run(node, work(tmp_path, runtime=runtime))
    assert node.calls[0] == "docker rename heimdall heimdall-labctl-20261031-090000"


HEIMDALL = Migrate(("heimdall",), "cirdan", "aragorn", ("heimdall",), ("heimdall",))
STAGING = ".labctl/incoming/cirdan-20261031-090000-0"


@pytest.fixture
def relayed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from labctl.transfer import TransferResult

    copies: list[str] = []

    def fake_transfer(source: Remote, *args: Any, **kwargs: Any) -> TransferResult:
        target = args[2]
        copies.append(f"{source.host}->{target.host}")
        return TransferResult(1024, "direct-tar", sha256="a" * 64)

    monkeypatch.setattr("labctl.apply.transfer_data", fake_transfer)
    return copies


class Nodes(dict[str, FakeNode]):
    """One FakeNode per node, each with its own calls."""


def run_two(tmp_path: Path, nodes: Nodes, plan: Plan, *, verify_files: bool = False) -> None:
    source = work(tmp_path, node="cirdan", services=(), archive=HEIMDALL.archive)
    target = work(tmp_path, node="aragorn", services=("heimdall",), archive=())
    executor = Executor(
        lambda text: None, wait=5, when=datetime(2026, 10, 31, 9, 0), verify_files=verify_files
    )
    executor.run(nodes, [target, source], plan)  # type: ignore[arg-type]


def test_a_migrate_stops_copies_verifies_places_then_archives_the_source(
    tmp_path: Path, relayed: list[str]
) -> None:
    nodes = Nodes(cirdan=FakeNode(), aragorn=FakeNode())
    for name, fake in nodes.items():
        fake.remote = Remote(name)  # type: ignore[attr-defined]
    run_two(tmp_path, nodes, Plan(operations=(HEIMDALL,)))
    assert relayed == ["cirdan->aragorn"]
    cirdan, aragorn = nodes["cirdan"].calls, nodes["aragorn"].calls
    assert cirdan[0] == f"compose {HOME} docker stop heimdall"
    # Stream SHA-256 verified during transfer: no redundant full-disk checksum pass by default.
    assert not any(call.startswith("checksums ") for call in cirdan + aragorn)
    assert aragorn[:2] == [
        f"move {APPDATA}/{STAGING}/heimdall {APPDATA}/heimdall",
        f"helper {APPDATA} {STAGING}",  # empty staging dirs removed
    ]
    # The source's copy is archived only after every node is up.
    assert cirdan.index(
        f"move {APPDATA}/heimdall {APPDATA}/.labctl/archive/heimdall-20261031-090000"
    ) > (cirdan.index(f"compose {HOME} homelab-cirdan up -d --remove-orphans"))


def test_a_bad_copy_is_archived_and_the_source_restarted(
    tmp_path: Path, relayed: list[str]
) -> None:
    source, target = FakeNode(), FakeNode()
    target.checksum_text = "different  heimdall/config.ini\n"
    nodes = Nodes(cirdan=source, aragorn=target)
    for name, fake in nodes.items():
        fake.remote = Remote(name)  # type: ignore[attr-defined]
    with pytest.raises(ApplyError, match="differs from the source"):
        run_two(tmp_path, nodes, Plan(operations=(HEIMDALL,)), verify_files=True)
    assert source.calls[-1] == f"compose {HOME} docker start heimdall"
    assert target.calls[-1] == (
        f"move {APPDATA}/{STAGING} {APPDATA}/.labctl/archive/incoming-failed-20261031-090000"
    )


def test_renamed_on_the_way(tmp_path: Path, relayed: list[str]) -> None:
    renamed = Migrate(
        ("heimdall",), "cirdan", "aragorn", ("heimdall",), ("heimdall",), (("heimdall", "dash"),)
    )
    nodes = Nodes(cirdan=FakeNode(), aragorn=FakeNode())
    nodes["aragorn"].checksum_text = nodes["cirdan"].checksum_text
    for name, fake in nodes.items():
        fake.remote = Remote(name)  # type: ignore[attr-defined]
    run_two(tmp_path, nodes, Plan(operations=(renamed,)))
    assert f"move {APPDATA}/{STAGING}/dash {APPDATA}/heimdall" in nodes["aragorn"].calls


# ── Named volumes ─────────────────────────────────────────────────────────────

STAMP = "20261031-090000"
DB = Volume("homelab-cirdan_db", "db", NEW.name)
PG_OLD = Service(
    "pg", volumes=("docker_db",), mounts=(("/data", "volume:docker_db"),), stack="docker"
)
RENAME = Move(
    "cirdan", VOLUME, "volume:docker_db", "volume:homelab-cirdan_db", "volume:docker_db",
    "volume:homelab-cirdan_db", ("pg",),
)  # fmt: skip


def renamed(tmp_path: Path) -> NodeWork:
    return work(
        tmp_path,
        moves=(RENAME,),
        services=("pg",),
        archive=("volume:docker_db",),
        reason="renamed",
        volumes=(DB,),
        old_services=(PG_OLD,),
    )


def test_a_renamed_volume_is_copied_while_down_and_archived_once_up(tmp_path: Path) -> None:
    node = FakeNode()
    node.volumes = {"docker_db": True}
    run(node, renamed(tmp_path))
    entry = f".labctl/archive/volume-docker_db-{STAMP}"
    calls = node.calls
    labels = [("com.docker.compose.project", NEW.name), ("com.docker.compose.volume", "db")]
    assert calls[:5] == [
        f"compose {HOME} docker down",
        f"volume create homelab-cirdan_db {labels}",  # as compose would make it
        "copy docker_db homelab-cirdan_db",
        "sums docker_db",
        "sums homelab-cirdan_db",
    ]
    up = calls.index(f"compose {HOME} homelab-cirdan up -d --remove-orphans")
    assert calls[up + 1 :][:6] == [
        f"helper {APPDATA} {entry}",  # mkdir
        f"copy docker_db {APPDATA}/{entry}",
        "sums docker_db",
        f"sums {APPDATA}/{entry}",
        f"sidecar {entry}.labctl.json",
        "volume rm docker_db",
    ]
    sidecar = node.sidecars[f"{entry}.labctl.json"]
    assert sidecar["reason"] == "renamed" and sidecar["key"] == "volume:docker_db"
    assert sidecar["mounts"] == [
        {"service": "pg", "stack": "docker", "target": "/data", "key": "volume:docker_db"}
    ]
    assert sidecar["labels"] == {"com.docker.compose.project": "docker"}


def test_a_failed_apply_removes_the_new_volume_and_keeps_the_old(tmp_path: Path) -> None:
    node = FakeNode(fail="up -d --remove-orphans")
    node.volumes = {"docker_db": True}
    with pytest.raises(ApplyError):
        run(node, renamed(tmp_path))
    assert "volume rm homelab-cirdan_db" in node.calls
    assert "volume rm docker_db" not in node.calls


def test_a_volume_still_used_elsewhere_is_not_archived(tmp_path: Path) -> None:
    node = FakeNode()
    node.volumes = {"docker_db": True}
    node.users = {"docker_db": ["backup-job"]}
    run(node, renamed(tmp_path))
    assert "volume rm docker_db" not in node.calls


def test_data_in_the_target_volume_needs_replace_stale(tmp_path: Path) -> None:
    node = FakeNode()
    node.volumes = {"docker_db": True, "homelab-cirdan_db": True}
    with pytest.raises(ApplyError, match="already has data"):
        run(node, renamed(tmp_path))
    assert not any(c.startswith("copy") for c in node.calls)


PG_MIGRATE = Migrate(
    ("volume:aragorn_db",), "cirdan", "aragorn", ("pg",), ("pg",),
    (("volume:aragorn_db", "volume:cirdan_db"),),
)  # fmt: skip


def test_a_volume_migrates_straight_into_the_target_s_volume(
    tmp_path: Path, relayed: list[str]
) -> None:
    nodes = Nodes(cirdan=FakeNode(), aragorn=FakeNode())
    for name, fake in nodes.items():
        fake.remote = Remote(name)  # type: ignore[attr-defined]
    nodes["cirdan"].volumes = {"cirdan_db": True}
    source = work(
        tmp_path,
        node="cirdan",
        services=(),
        archive=PG_MIGRATE.archive,
        old_services=(Service("pg", stack="docker"),),
    )
    target = work(
        tmp_path,
        node="aragorn",
        services=("pg",),
        archive=(),
        volumes=(Volume("aragorn_db", "db", NEW.name),),
    )
    executor = Executor(lambda text: None, wait=5, when=datetime(2026, 10, 31, 9, 0))
    executor.run(nodes, [target, source], Plan(operations=(PG_MIGRATE,)))  # type: ignore[arg-type]
    assert relayed == ["cirdan->aragorn"]
    aragorn = nodes["aragorn"].calls
    assert aragorn[0].startswith("volume create aragorn_db")
    assert nodes["cirdan"].calls[0] == f"compose {HOME} docker stop pg"
    assert "volume rm cirdan_db" in nodes["cirdan"].calls  # archived once aragorn is up


def test_a_same_node_restore_moves_the_directory_back(tmp_path: Path) -> None:
    restore = Restore(
        "plex",
        "cirdan",
        "cirdan",
        "20261101-090000",
        APPDATA,
        (("plexms-20261101-090000", "plex"),),
    )
    node = FakeNode()
    run(node, work(tmp_path, archive=()), plan=Plan(operations=(restore,)))
    assert node.calls[:2] == [
        f"move {APPDATA}/.labctl/archive/plexms-20261101-090000 {APPDATA}/plex",
        f"helper {APPDATA}/.labctl/archive plexms-20261101-090000",  # its sidecar: .restored
    ]


def test_a_restore_from_another_node_copies_into_a_new_volume(
    tmp_path: Path, relayed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source node is not changed: only read (its archive stays)."""
    restore = Restore(
        "pg", "aragorn", "cirdan", "20261101-090000", APPDATA,
        (("volume-cirdan_db-20261101-090000", "volume:aragorn_db"),),
    )  # fmt: skip
    nodes = Nodes(aragorn=FakeNode())
    nodes["aragorn"].remote = Remote("aragorn")  # type: ignore[attr-defined]
    target = work(
        tmp_path, node="aragorn", services=("pg",), archive=(),
        volumes=(Volume("aragorn_db", "db", NEW.name),),
    )  # fmt: skip
    executor = Executor(lambda text: None, wait=5, when=datetime(2026, 10, 31, 9, 0))
    reader = FakeNode()
    reader.remote = Remote("cirdan")  # type: ignore[attr-defined]
    monkeypatch.setattr("labctl.apply.Node", lambda remote: reader)
    executor.run(nodes, [target], Plan(operations=(restore,)))  # type: ignore[arg-type]
    assert relayed == ["cirdan->aragorn"]
    assert nodes["aragorn"].calls[0].startswith("volume create aragorn_db")
    assert reader.calls == []  # verified in-flight via stream SHA-256


# ── Services moving between stacks (real compose) ─────────────────────────────


APPS = {
    "apps/dozzle.yml": "services:\n  dozzle:\n    image: amir20/dozzle\n",
    "apps/fileflows.yml": "services:\n  fileflows:\n    image: revenz/fileflows\n",
}
REPO = "name: homelab-cirdan\ninclude:\n  - apps/dozzle.yml\n  - apps/fileflows.yml\n"
STACK1 = "name: homelab-cirdan-stack1\ninclude:\n  - apps/dozzle.yml\n"
STACK2 = "name: homelab-cirdan-stack2\ninclude:\n  - apps/fileflows.yml\n"


def tree(root: Path, files: dict[str, str]) -> Path:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return root


def restack(
    settings: Settings,
    tmp_path: Path,
    on_node: dict[str, str],
    projects: dict[str, tuple[str, ...]],
) -> tuple[Plan, NodeWork]:
    """Plan the repo's one stack against a DEPLOY_DIR laid out as ``on_node``."""
    dirs = Dirs(HOME, APPDATA)
    bundle = tree(tmp_path / "bundle" / "docker", {**APPS, "docker-compose.yml": REPO})
    node = tree(tmp_path / "node" / "docker", on_node)
    env = CompiledEnv(values={"DEPLOY_DIR": HOME, "APPDATA_DIR": APPDATA})
    wanted = current_state(settings, "cirdan", bundle, dirs, {})
    location = Location(str(bundle), docker_cli=settings.docker_cli)
    configs = dict(resolve_stacks(location, list(wanted.stacks.values()), HOME))
    desired = Desired(
        "cirdan", bundle, env, {s.name: c for s, c in configs.items()}, wanted, manifest(bundle)
    )
    current = current_state(settings, "cirdan", node, dirs, projects)
    running = tuple(
        Container(
            f"{service.stack}-{service.name}-1",
            "running",
            project=service.stack,
            service=service.name,
            files=projects[service.stack],
            managed=True,
        )
        for service in current.services.values()
        if service.stack in projects
    )
    on_node = OnNode(
        None,
        manifest(node),
        projects=projects,
        names={p.name: "dir" if p.is_dir() else "file" for p in node.iterdir()},
        containers=running,
    )
    view = NodeView(desired, current, dirs, source="node", on_node=on_node)
    collected = Collected(nodes={"cirdan": view})
    plan = make_plan({"cirdan": wanted}, {"cirdan": current})
    (node_work_,) = node_work(plan, collected, Scope())
    runtime = analyse(
        collected.desired,
        collected.recorded,
        plan,
        containers={"cirdan": running},
        listeners={},
        missing={},
        work={"cirdan"},
    )
    return plan, replace(node_work_, runtime=runtime.for_node("cirdan"))


@needs_docker
def test_hand_made_stacks_merge_into_the_repos_stack(settings: Settings, tmp_path: Path) -> None:
    """The first apply on cirdan: two stacks started by hand (stack.yml, stack2.yml) run the
    services the repo puts in one. They move stacks (an update each, nothing removed, so nothing
    to confirm); the two emptied stacks go down and their files are archived."""
    plan, job = restack(
        settings,
        tmp_path,
        {**APPS, "stack.yml": STACK1, "stack2.yml": STACK2},
        {"homelab-cirdan-stack1": ("stack.yml",), "homelab-cirdan-stack2": ("stack2.yml",)},
    )
    assert plan.operations == (
        Update("homelab-cirdan/dozzle", "cirdan", old_service="homelab-cirdan-stack1/dozzle"),
        Update("homelab-cirdan/fileflows", "cirdan", old_service="homelab-cirdan-stack2/fileflows"),
    )
    assert job.discard == ("stack.yml", "stack2.yml")
    node = FakeNode()
    run(node, job)
    assert node.calls == [
        f"compose {HOME} homelab-cirdan-stack2 down",
        f"compose {HOME} homelab-cirdan-stack1 down",
        f"mkdir -p {HOME}/.labctl",
        f"rm -rf {HOME}/.labctl/incoming",
        f"upload {HOME}/.labctl/incoming",
        f"swap-in {HOME} apps docker-compose.yml stack.yml stack2.yml",
        f"compose {HOME} homelab-cirdan up -d --remove-orphans",
        f"mkdir -p {HOME}/.labctl/archive",
        *(
            f"mv -T -- {HOME}/.labctl/previous/{name} {HOME}/.labctl/archive/{name}-20261031-090000"
            for name in ("stack.yml", "stack2.yml")
        ),
        f"upload {HOME}",
        f"pointer {HOME}",
    ]


@needs_docker
def test_stack_files_left_behind_are_archived(settings: Settings, tmp_path: Path) -> None:
    """After that apply had left the two files in place: they define the same services, but the
    repo's stack is the one that runs. Nothing changes but the files."""
    plan, job = restack(
        settings,
        tmp_path,
        {**APPS, "docker-compose.yml": REPO, "stack.yml": STACK1, "stack2.yml": STACK2},
        {"homelab-cirdan": ("docker-compose.yml",)},
    )
    assert plan.operations == ()
    assert job.discard == ("stack.yml", "stack2.yml")
    node = FakeNode()
    run(node, job)
    assert not [call for call in node.calls if " down" in call]  # nothing to take down
    archive = f"{HOME}/.labctl/archive"
    assert [call for call in node.calls if call.startswith("mv")] == [
        f"mv -T -- {HOME}/.labctl/previous/stack.yml {archive}/stack.yml-20261031-090000",
        f"mv -T -- {HOME}/.labctl/previous/stack2.yml {archive}/stack2.yml-20261031-090000",
    ]


def test_the_up_step_says_which_containers_changed(tmp_path: Path) -> None:
    said: list[str] = []
    node = FakeNode()
    node.snapshots = [
        {  # before: plex in the old stack, a container compose removes as an orphan
            ("docker", "plex"): Seen(frozenset({"a1"}), True),
            ("homelab-cirdan", "old"): Seen(frozenset({"o1"}), True),
        },
        {  # after: plex moved in with a new container, heimdall made
            ("homelab-cirdan", "plex"): Seen(frozenset({"b2"}), True),
            ("homelab-cirdan", "heimdall"): Seen(frozenset({"h1"}), False),
        },
    ]
    executor = Executor(said.append, wait=5, when=datetime(2026, 10, 31, 9, 0))
    executor.run({"cirdan": node}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert (
        "[green]✓[/] cirdan: up homelab-cirdan: 1/1 running, recreated plex; created heimdall; "
        "removed old" in said
    )


def test_a_rollback_says_what_does_not_run_as_before(tmp_path: Path) -> None:
    said: list[str] = []
    node = FakeNode(fail="archive")
    node.snapshots = [
        {("docker", "plex"): Seen(frozenset({"a1"}), True)},
        {("docker", "plex"): Seen(frozenset({"a1"}), False)},
    ]
    executor = Executor(said.append, wait=5, when=datetime(2026, 10, 31, 9, 0))
    with pytest.raises(ApplyError):
        executor.run({"cirdan": node}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert "[yellow]![/] cirdan: not running as before the apply: plex" in said


def test_originals_are_deleted_only_after_everything_applied(tmp_path: Path) -> None:
    deleted: list[str] = []

    class Moving(FakeNode):
        def delete_moved_away(self) -> list[str]:
            deleted.append("now")
            return ["/zconfig/appdata was copied, but is still there: busy"]

    said: list[str] = []
    executor = Executor(said.append, wait=5, when=datetime(2026, 10, 31, 9, 0))
    with pytest.raises(ApplyError):
        executor.run({"cirdan": Moving(fail="up -d")}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert deleted == []  # rolled back: the originals stay
    executor.run({"cirdan": Moving()}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert deleted == ["now"]
    assert any("still there: busy" in line for line in said)


def test_a_migrate_and_a_move_on_one_node_say_how_to_split_them() -> None:
    plex = Migrate(("plexms",), "frodo", "bilbo", ("plex",), ("plex",))
    move = Move("frodo", DATA, "sonarr", "sonarr-new", "sonarr", "sonarr-new", ("sonarr",))
    message = _migrate_and_move("frodo", [plex], (move,))
    assert message == (
        "frodo: plex migrate (frodo → bilbo) while frodo also moves data (sonarr → sonarr-new); "
        "labctl does one per apply. Keep plex where it is in the lab config, apply the move, then "
        "migrate in a second apply"
    )


def test_keyboard_interrupt_rolls_back_and_marks_rolled_back(tmp_path: Path) -> None:
    class InterruptedNode(FakeNode):
        def compose(self, home: str, stack: Stack, *args: str, watch: Any = None) -> None:
            text = f"compose {home} {stack.name} {' '.join(args)}"
            self.calls.append(text)
            if "homelab-cirdan up" in text and not self.rolling_back:
                self.rolling_back = True
                raise KeyboardInterrupt()

    node = InterruptedNode()
    executor = Executor(lambda line: None, wait=5, when=datetime(2026, 10, 31, 9, 0))
    with pytest.raises(KeyboardInterrupt):
        executor.run({"cirdan": node}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert executor.rolled_back is True
    assert f"swap-out {HOME} docker-compose.yml" in node.calls
    assert f"compose {HOME} docker up -d" in node.calls


def test_interrupt_during_rollback_raises_rollback_failed(tmp_path: Path) -> None:
    class InterruptedUndoNode(FakeNode):
        def compose(self, home: str, stack: Stack, *args: str, watch: Any = None) -> None:
            text = f"compose {home} {stack.name} {' '.join(args)}"
            if self.rolling_back:
                raise KeyboardInterrupt()
            self._call(text)

    node = InterruptedUndoNode(fail="homelab-cirdan up")
    executor = Executor(lambda line: None, wait=5, when=datetime(2026, 10, 31, 9, 0))
    with pytest.raises(RollbackFailed, match="rollback was interrupted; the locks stay in place"):
        executor.run({"cirdan": node}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert executor.rolled_back is False


def test_originals_are_not_deleted_when_commit_or_record_fails(tmp_path: Path) -> None:
    deleted: list[str] = []

    class Moving(FakeNode):
        def delete_moved_away(self) -> list[str]:
            deleted.append("now")
            return []

    def bad_commit() -> str:
        raise ApplyError("git commit failed")

    executor = Executor(
        lambda line: None, wait=5, when=datetime(2026, 10, 31, 9, 0), commit_with=bad_commit
    )
    with pytest.raises(ApplyError, match="git commit failed"):
        executor.run({"cirdan": Moving()}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert deleted == [] and executor.rolled_back is True

    executor2 = Executor(lambda line: None, wait=5, when=datetime(2026, 10, 31, 9, 0))
    with pytest.raises(ApplyError, match="pointer"):
        executor2.run({"cirdan": Moving(fail="pointer")}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert deleted == [] and executor2.rolled_back is True


def test_data_move_clears_stale_target_only_with_replace_stale(tmp_path: Path) -> None:
    move = Move("cirdan", DATA, "plexms", "plex", f"{APPDATA}/plexms", f"{APPDATA}/plex", ("plex",))
    moves = (move,)

    node = FakeNode()
    node.states = {"plex": "data"}
    with pytest.raises(ApplyError, match="already has data"):
        Executor(
            lambda line: None, wait=5, replace_stale=False, when=datetime(2026, 10, 31, 9, 0)
        ).run({"cirdan": node}, [work(tmp_path, moves)], Plan())  # type: ignore[dict-item]
    assert f"move {APPDATA}/plexms {APPDATA}/plex" not in node.calls

    node = FakeNode()
    node.states = {"plex": "data"}
    Executor(lambda line: None, wait=5, replace_stale=True, when=datetime(2026, 10, 31, 9, 0)).run(
        {"cirdan": node},
        [work(tmp_path, moves)],
        Plan(),  # type: ignore[dict-item]
    )
    archive = f"{APPDATA}/.labctl/archive/plex-20261031-090000"
    assert node.calls.index(f"move {APPDATA}/plex {archive}") < node.calls.index(
        f"move {APPDATA}/plexms {APPDATA}/plex"
    )


def test_unarchive_volume_keeps_archive_when_checksum_differs(tmp_path: Path) -> None:
    node = FakeNode(fail="pointer")
    node.volumes = {"docker_db": True}
    # Archive copy succeeds (both match initially), then rollback restore mismatches.
    archive_path = f"{APPDATA}/.labctl/archive/volume-docker_db-20261031-090000"
    calls = {"n": 0}

    def sums(spec: str) -> str:
        calls["n"] += 1
        # Calls 1-2: archive verify (match). Calls 3-4: unarchive verify (mismatch).
        if calls["n"] >= 4 and spec == "docker_db":
            return "corrupted  ./x\n"
        return "abc  ./x\n"

    node.sums = sums  # type: ignore[method-assign]
    job = work(tmp_path, archive=("volume:docker_db",))
    with pytest.raises(RollbackFailed, match="differs from archive"):
        run(node, job)
    after_restore = node.calls[node.calls.index(f"copy {archive_path} docker_db") + 1 :]
    assert not any(call.startswith(f"helper {APPDATA}") for call in after_restore)


def test_wait_up_accepts_clean_one_shot_exit_and_rejects_failures(tmp_path: Path) -> None:
    class PsNode(FakeNode):
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            super().__init__()
            self._rows = rows

        def run(self, *args: str, cwd: str = "/") -> str:
            if "ps" in args:
                return "\n".join(json.dumps({"Name": r["Service"], **r}) for r in self._rows)
            return super().run(*args, cwd=cwd)

    configs = {
        NEW.name: {
            "services": {
                "init": {"restart": "no"},
                "plex": {
                    "restart": "unless-stopped",
                    "depends_on": {"init": {"condition": "service_completed_successfully"}},
                },
            }
        }
    }
    base = work(tmp_path, services=("init", "plex"))
    job = replace(base, desired=replace(base.desired, configs=configs))

    # 1. One-shot init exits 0 while main service runs -> succeeds.
    said: list[str] = []
    ok = PsNode(
        [
            {"Service": "init", "State": "exited", "ExitCode": 0, "Health": ""},
            {"Service": "plex", "State": "running", "ExitCode": 0, "Health": "healthy"},
        ]
    )
    Executor(said.append, wait=5, when=datetime(2026, 10, 31, 9, 0)).run(
        {"cirdan": ok},
        [job],
        Plan(),  # type: ignore[dict-item]
    )
    assert any("1/2 running, 1 completed" in line for line in said)

    # 2. One-shot init exits non-zero -> fails and rolls back.
    bad_init = PsNode(
        [
            {"Service": "init", "State": "exited", "ExitCode": 1, "Health": ""},
            {"Service": "plex", "State": "running", "ExitCode": 0, "Health": ""},
        ]
    )
    with pytest.raises(ApplyError, match=r"init \(exited \(1\)\)"):
        run(bad_init, job)

    # 3. Long-running service (restart: unless-stopped) exiting 0 still fails.
    bad_plex = PsNode(
        [
            {"Service": "init", "State": "exited", "ExitCode": 0, "Health": ""},
            {"Service": "plex", "State": "exited", "ExitCode": 0, "Health": ""},
        ]
    )
    with pytest.raises(ApplyError, match=r"plex \(exited\)"):
        run(bad_plex, job)


def test_a_service_that_does_not_stay_up_is_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running when its stack came up, then crashed, or restarted over and over: nothing is
    archived."""
    clock = [0.0]
    monkeypatch.setattr("labctl.apply.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "labctl.apply.time.sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )

    class Crashes(FakeNode):
        looks = 0

        def run(self, *args: str, cwd: str = "/") -> str:
            if "ps" not in args:
                return super().run(*args, cwd=cwd)
            self.looks += 1
            state = {"State": "running"} if self.looks == 1 else {"State": "exited", "ExitCode": 1}
            return json.dumps({"Name": "plex", "Service": "plex", "Health": "", **state})

    job = work(tmp_path, archive=("heimdall",))
    crashes = Crashes()
    with pytest.raises(ApplyError, match=r"not running: plex \(exited \(1\)\)"):
        run(crashes, job)

    loops = FakeNode()
    loops.now, loops.restarts = 101, 4
    with pytest.raises(ApplyError, match=r"not up after 5s: plex \(up 1s, restarts: 4\)"):
        run(loops, job)
    for node in (crashes, loops):
        assert not any("heimdall" in call for call in node.calls)


def test_external_volume_is_never_removed_during_archive(tmp_path: Path) -> None:
    node = FakeNode()
    node.volumes = {"shared_db": True}
    job = replace(
        work(tmp_path, archive=("volume:shared_db",)),
        old_external_volumes=frozenset({"shared_db"}),
    )
    run(node, job)
    assert "volume rm shared_db" not in node.calls


def test_stack_with_build_service_passes_build_flag_on_up(tmp_path: Path) -> None:
    node = FakeNode()
    base = work(tmp_path)
    configs = {NEW.name: {"services": {"plex": {"build": {"context": "/srv/docker/plex"}}}}}
    job = replace(base, desired=replace(base.desired, configs=configs))
    run(node, job)
    assert f"compose {HOME} homelab-cirdan up -d --build --remove-orphans" in node.calls


def test_wait_up_checks_all_replicas_and_skips_zero_replicas(tmp_path: Path) -> None:
    class PsNode(FakeNode):
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            super().__init__()
            self._rows = rows

        def run(self, *args: str, cwd: str = "/") -> str:
            if "ps" in args:
                return "\n".join(json.dumps({"Name": r["Service"], **r}) for r in self._rows)
            return super().run(*args, cwd=cwd)

    configs = {
        NEW.name: {
            "services": {
                "worker": {"deploy": {"replicas": 2}},
                "off": {"deploy": {"replicas": 0}},
                "scaled": {"scale": 0},
            }
        }
    }
    base = work(tmp_path, services=("worker", "off", "scaled"))
    job = replace(base, desired=replace(base.desired, configs=configs))

    # One crashed replica + one running replica -> still fails (not hidden by dict overwrite).
    crashed = PsNode(
        [
            {"Service": "worker", "State": "exited", "ExitCode": 1, "Health": ""},
            {"Service": "worker", "State": "running", "ExitCode": 0, "Health": ""},
        ]
    )
    with pytest.raises(ApplyError, match=r"worker \(exited \(1\)\)"):
        run(crashed, job)

    # Both replicas running and 0-replica service absent -> succeeds.
    healthy = PsNode(
        [
            {"Service": "worker", "State": "running", "ExitCode": 0, "Health": ""},
            {"Service": "worker", "State": "running", "ExitCode": 0, "Health": ""},
        ]
    )
    run(healthy, job)


def test_unchanged_running_stack_is_skipped_on_node_up(tmp_path: Path) -> None:
    """Adding a second stack on a node does not run `compose up` on an untouched running stack."""
    prod_stack = Stack("homelab-cirdan", ("docker-compose.yml",))
    test_stack = Stack("homelab-test", ("bench.yml",))
    prod_svc = Service("plex", ("plex",), fingerprint="fp-prod", stack="homelab-cirdan")
    test_svc = Service("heimdall", ("heimdall",), fingerprint="fp-test", stack="homelab-test")
    recorded = NodeState(
        "cirdan",
        services={prod_svc.key: prod_svc},
        stacks={"homelab-cirdan": prod_stack},
    )
    desired_state = NodeState(
        "cirdan",
        services={prod_svc.key: prod_svc, test_svc.key: test_svc},
        stacks={"homelab-cirdan": prod_stack, "homelab-test": test_stack},
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    dirs = Dirs(HOME, APPDATA)
    desired = Desired(
        "cirdan",
        bundle,
        CompiledEnv({"DEPLOY_DIR": HOME, "APPDATA_DIR": APPDATA}),
        {},
        desired_state,
        {"docker-compose.yml": "old\n", "bench.yml": "new\n"},
    )
    on_node = OnNode(
        applied=None,
        files={"docker-compose.yml": "old\n"},
        names={"docker-compose.yml": "file"},
        projects=("homelab-cirdan",),
    )
    collected = Collected(
        nodes={
            "cirdan": NodeView(
                desired=desired,
                recorded=recorded,
                recorded_dirs=dirs,
                on_node=on_node,
                source="node",
            )
        },
        scope=Scope(),
    )
    plan = make_plan({"cirdan": desired_state}, {"cirdan": recorded}, Scope())
    [job] = node_work(plan, collected, Scope())
    assert job.unchanged_stacks == frozenset({"homelab-cirdan"})
    job = replace(
        job,
        runtime=NodeRuntime(
            start=frozenset({"homelab-cirdan", "homelab-test"}),
            running=frozenset({"homelab-cirdan"}),
        ),
    )
    node = FakeNode()
    run(node, job)
    assert f"compose {HOME} homelab-test up -d --remove-orphans" in node.calls
    assert f"compose {HOME} homelab-cirdan up -d --remove-orphans" not in node.calls


def test_migrate_symlinked_mount_copies_real_target_and_archives_link_with_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from labctl import apply as apply_mod
    from labctl.remote import Remote
    from labctl.transfer import TransferResult

    src_node = FakeNode()
    dst_node = FakeNode()
    src_node.remote = Remote("frodo")  # type: ignore[attr-defined]
    dst_node.remote = Remote("cirdan")  # type: ignore[attr-defined]
    transferred: list[tuple[str, tuple[str, ...], str, str]] = []

    def fake_transfer(
        source: Any,
        src_spec: str,
        src_paths: Any,
        target: Any,
        dst_spec: str,
        dst_folder: str = "",
        **kwargs: Any,
    ) -> TransferResult:
        transferred.append((src_spec, tuple(src_paths), dst_spec, dst_folder))
        return TransferResult(4096, "direct-tar", sha256="a" * 64)

    monkeypatch.setattr(apply_mod, "transfer_data", fake_transfer)

    plex_svc = Service("plex", ("plexms",), mounts=(("/config", "plexms"),), stack="homelab")
    src_work = replace(
        work(tmp_path, node="frodo"),
        old_stacks=(Stack("homelab", ("docker-compose.yml",)),),
        old_stack_of={"homelab/plex": "homelab"},
        old_services={"homelab/plex": plex_svc},
        archive=(("plexms", "migrated"),),
    )
    dst_work = replace(work(tmp_path, node="cirdan"), archive=())
    migrate = Migrate(("plexms",), "frodo", "cirdan", ("homelab/plex",), ("homelab/plex",))

    executor = Executor(
        lambda line: None,
        wait=5,
        when=datetime(2026, 12, 8, 12, 0),
        symlinks={("frodo", f"{APPDATA}/plexms"): "/mnt/nvme/plexms"},
    )
    executor.run(
        {"frodo": src_node, "cirdan": dst_node},  # type: ignore[dict-item]
        [src_work, dst_work],
        Plan(operations=(migrate,)),
    )

    # Real target directory was copied into staging as a real folder on cirdan.
    assert len(transferred) == 1
    assert transferred[0][0] == "/mnt/nvme/plexms"
    assert transferred[0][1] == ()
    assert transferred[0][2] == APPDATA
    # Only the symlink path on frodo was moved to archive, and sidecar recorded its symlink target.
    archived_prefix = f"move {APPDATA}/plexms {APPDATA}/.labctl/archive/plexms-"
    assert any(c.startswith(archived_prefix) for c in src_node.calls)
    assert any(sc.get("symlink") == "/mnt/nvme/plexms" for sc in src_node.sidecars.values())


@pytest.mark.parametrize("fail", ["", "up -d"])
def test_migrate_into_a_symlink_to_an_empty_folder_fills_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: str
) -> None:
    """The link stays and nothing is staged; a rollback empties the folder again."""
    from labctl import apply as apply_mod
    from labctl.remote import Remote
    from labctl.transfer import TransferResult

    source, target = FakeNode(), FakeNode(fail)
    source.remote = Remote("frodo")  # type: ignore[attr-defined]
    target.remote = Remote("cirdan")  # type: ignore[attr-defined]
    target.volumes = {"/ssd/plex": False}  # empty
    sent: list[tuple[object, ...]] = []

    def transfer(*args: Any, **kwargs: Any) -> TransferResult:
        sent.append((args[1], args[4], args[5]))
        return TransferResult(1, "direct-tar", sha256="a" * 64)

    monkeypatch.setattr(apply_mod, "transfer_data", transfer)
    plex = Service("plex", ("plex",), mounts=(("/config", "plex"),), stack=OLD.name)
    works = [
        work(tmp_path, node="frodo", archive=("plex",), old_services=(plex,)),
        work(tmp_path, node="cirdan", archive=()),
    ]
    executor = Executor(
        lambda _: None, wait=5, symlinks={("cirdan", f"{APPDATA}/plex"): "/ssd/plex"}
    )
    plan = Plan(operations=(Migrate(("plex",), "frodo", "cirdan", ("plex",), ("plex",)),))
    nodes = {"frodo": source, "cirdan": target}
    if fail:
        with pytest.raises(ApplyError):
            executor.run(nodes, works, plan)  # type: ignore[arg-type]
    else:
        executor.run(nodes, works, plan)  # type: ignore[arg-type]
    assert sent == [(f"{APPDATA}/plex", "/ssd/plex", "")]
    assert not any(call.startswith("move") for call in target.calls)
    assert any(call.startswith("helper /ssd/plex") for call in target.calls) is bool(fail)


def test_a_closed_terminal_does_not_stop_the_rollback(tmp_path: Path) -> None:
    node = FakeNode(fail="homelab-cirdan up")
    started: list[bool] = []

    def say(text: str) -> None:
        if node.rolling_back:
            raise OSError(5, "Input/output error")

    executor = Executor(say, wait=5, on_rollback=lambda: started.append(True))
    with pytest.raises(OSError):  # from the failed step's own line
        executor.run({"cirdan": node}, [work(tmp_path)], Plan())  # type: ignore[dict-item]
    assert executor.rolled_back and started == [True]
    assert f"swap-out {HOME} docker-compose.yml" in node.calls


def test_a_restore_takes_each_entry_from_its_own_root(tmp_path: Path) -> None:
    entries = (("app-1", "plex"), ("appdb-1", "plexdb"))
    restore = Restore(
        "plex", "cirdan", "cirdan", "1", APPDATA, entries, roots=(APPDATA, "/nvme/db")
    )
    node = FakeNode()
    run(node, work(tmp_path, archive=()), plan=Plan(operations=(restore,)))
    assert [call for call in node.calls if call.startswith("move ")][:2] == [
        f"move {APPDATA}/.labctl/archive/app-1 {APPDATA}/plex",
        f"move /nvme/db/.labctl/archive/appdb-1 {APPDATA}/plexdb",
    ]
