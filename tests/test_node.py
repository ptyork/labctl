"""Node: the real one, with its remote or its helper container faked."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from labctl import docker
from labctl import node as node_module
from labctl.layout import LOCK
from labctl.moves import plan_moves
from labctl.node import HeldLock, Node, NodeError, lock, read_lock
from labctl.remote import MARK, Remote, RemoteError
from labctl.state import Dirs, NodeState, Service, Stack

HOME, APPDATA = "/srv/docker", "/srv/appdata"
NEW = Stack("homelab-cirdan", ("docker-compose.yml",))


class StreamingRemote(Remote):
    """A node whose compose prints two lines, then exits with ``code``."""

    def __init__(self, code: int) -> None:
        super().__init__("cirdan")
        self.code = code

    def stream(self, command: str) -> Any:
        assert "--progress plain" in command
        code = self.code

        class Proc:
            stdout = iter([" Container web  Created\r\n", " Container web  Started\r\n"])

            def wait(self) -> int:
                return code

        return Proc()


def test_compose_output_is_read_and_shown_only_when_it_fails() -> None:
    seen: list[str] = []
    Node(StreamingRemote(0)).compose(HOME, NEW, "up", "-d", watch=seen.append)
    assert seen == ["Container web  Created", "Container web  Started"]
    with pytest.raises(NodeError, match=r"failed \(homelab-cirdan\):\n    Container web  Created"):
        Node(StreamingRemote(1)).compose(HOME, NEW, "up", "-d")


def test_node_commands_name_paths_inside_the_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real Node, not the fake: what the helper container is given."""

    ran: list[tuple[str, ...]] = []
    node = Node(Remote("cirdan"))
    monkeypatch.setattr(node, "run", lambda *args, cwd="/": ran.append(args) or "")
    node.move(f"{APPDATA}/.labctl/incoming/op/heimdall", f"{APPDATA}/heimdall")
    node.data_state(APPDATA, "heimdall")
    node.checksums(f"{APPDATA}/.labctl/incoming/op", ["heimdall"])
    move, state, sums = ran
    assert move[:6] == ("docker", "run", "--rm", "-v", f"{APPDATA}:/x", docker.HELPER)
    assert move[-2:] == ("/x/.labctl/incoming/op/heimdall", "/x/heimdall")
    assert state[4] == f"{APPDATA}:/x" and state[-1] == "heimdall"
    assert sums[4] == f"{APPDATA}/.labctl/incoming/op:/x:ro" and sums[-1] == "heimdall"


class Helper:
    """The real Node with its helper container and copy faked: the filesystems ``elsewhere``
    names are not the one the move starts on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, elsewhere: bool, same_copy: bool = True):
        self.node = Node(Remote("frodo"))
        self.calls: list[str] = []

        def helper(root: str, script: str, *args: str, read_only: bool = False) -> str:
            if "elsewhere" in script:
                self.calls.append(f"try {' '.join(args)}")
                return "elsewhere\n" if elsewhere else ""
            self.calls.append(f"helper {root} {' '.join(args)}")
            return ""

        def sums(spec: str) -> str:
            return "abc  ./x\n" if same_copy or spec.startswith("/zconfig") else "def  ./x\n"

        monkeypatch.setattr(self.node, "helper", helper)
        monkeypatch.setattr(self.node, "copy", lambda s, t: self.calls.append(f"copy {s} {t}"))
        monkeypatch.setattr(self.node, "sums", sums)


def test_a_move_on_one_filesystem_is_a_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Helper(monkeypatch, elsewhere=False)
    back = fake.node.move("/zconfig/appdata", "/zconfig/data")
    assert fake.calls == ["try /x/appdata /x/data"] and fake.node.moved_away == []
    back()
    assert fake.calls[-1] == "try /x/data /x/appdata"


def test_a_move_to_another_filesystem_copies_and_deletes_the_original_only_at_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Helper(monkeypatch, elsewhere=True)
    fake.node.move("/zconfig/appdata", "/optane/appdata")
    assert fake.calls == [
        "try /x/zconfig/appdata /x/optane/appdata",
        "copy /zconfig/appdata /optane/appdata",
    ]
    assert fake.node.moved_away == ["/zconfig/appdata"]
    assert fake.node.delete_moved_away() == []
    assert fake.calls[-1] == "helper /zconfig appdata"  # rm -rf, once the apply succeeded
    assert fake.node.moved_away == []


def test_undoing_a_move_to_another_filesystem_drops_the_copy_and_keeps_the_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Helper(monkeypatch, elsewhere=True)
    back = fake.node.move("/zconfig/appdata", "/optane/appdata")
    back()
    assert fake.calls[-1] == "helper /optane appdata"
    assert fake.node.moved_away == []


def test_a_copy_that_differs_is_removed_and_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Helper(monkeypatch, elsewhere=True, same_copy=False)
    with pytest.raises(NodeError, match="differs from the original"):
        fake.node.move("/zconfig/appdata", "/optane/appdata")
    assert fake.calls[-1] == "helper /optane appdata" and fake.node.moved_away == []


def test_move_script_refuses_existing_target() -> None:
    assert 'if [ -e "$2" ] || [ -L "$2" ]' in node_module._MOVE


# ── The apply lock ────────────────────────────────────────────────────────────


def answers(monkeypatch: pytest.MonkeyPatch, code: int, stdout: str = "") -> list[list[str]]:
    """The node answers every command with ``code`` and ``stdout``; returns the commands run."""
    ran: list[list[str]] = []

    def execute(args: list[str], cwd: str, remote: Remote) -> Any:
        ran.append(list(args))
        return SimpleNamespace(code=code, stdout=stdout, stderr="denied")

    monkeypatch.setattr(node_module, "execute", execute)
    return ran


def test_the_lock_names_its_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = answers(monkeypatch, 0)
    lock(Remote("cirdan"), "labctl apply, paul@aragorn")
    assert ran[0][-1] == "labctl apply, paul@aragorn" and f'mkdir "$HOME/{LOCK}"' in ran[0][2]


def test_a_held_lock_refuses_and_says_how_to_clear_it(monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, 1)
    with pytest.raises(NodeError, match="labctl node unlock cirdan"):
        lock(Remote("cirdan"), "me")


def test_reading_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, 3)
    assert read_lock(Remote("cirdan")) is None
    answers(monkeypatch, 0, f"labctl apply, paul\n{MARK}\nstopped plex\n\nmoved data\n")
    assert read_lock(Remote("cirdan")) == HeldLock(
        "labctl apply, paul", ("stopped plex", "moved data")
    )
    answers(monkeypatch, 0, f"{MARK}\n")
    assert read_lock(Remote("cirdan")) == HeldLock("unknown", ())
    answers(monkeypatch, 1)
    with pytest.raises(RemoteError, match="cannot read"):
        read_lock(Remote("cirdan"))


def local_node(monkeypatch: pytest.MonkeyPatch) -> Node:
    """The real Node, its helper's scripts run on this machine."""
    node = Node(Remote("frodo"))

    def helper(root: str, script: str, *args: str, read_only: bool = False) -> str:
        local = [arg.replace("/x", root, 1) if arg.startswith("/x") else arg for arg in args]
        command = ["sh", "-c", script.replace("/x/", f"{root}/"), "sh", *local]
        done = subprocess.run(command, check=True, capture_output=True, text=True)
        return done.stdout.replace(f"{root}/", "/x/")

    monkeypatch.setattr(node, "helper", helper)
    return node


def test_moving_a_root_up_is_undone_by_moving_just_its_entries_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "srv" / "data"
    for name in ("plex", ".labctl", "with space"):
        (data / name).mkdir(parents=True)
    data.chmod(0o750)
    (tmp_path / "srv" / "other").mkdir()
    node = local_node(monkeypatch)
    back = node.move(str(data), str(data.parent))
    names = {".labctl", "other", "plex", "with space"}
    assert {path.name for path in data.parent.iterdir()} == names
    back()
    assert {path.name for path in data.parent.iterdir()} == {"data", "other"}
    assert {path.name for path in data.iterdir()} == names - {"other"}
    assert data.stat().st_mode & 0o777 == 0o750


@pytest.mark.parametrize(
    ("old", "new", "renamed"),
    [
        (("a", "a/in/app"), ("b", "a/in/app"), ""),  # APPDATA_DIR is moved back out
        (("opt/docker", "data"), ("data/in/docker", "srv/data"), ""),  # into the place just left
        (("a", "app"), ("a", "tank/app"), "plex"),  # a root, and data in it renamed
    ],
)
def test_moves_that_build_on_each_other_run_and_are_undone(
    old: tuple[str, str],
    new: tuple[str, str],
    renamed: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before, after = (Dirs(*(f"{tmp_path}/{path}" for path in dirs)) for dirs in (old, new))
    (Path(before.appdata_dir) / "plexms").mkdir(parents=True)
    (Path(before.deploy_dir) / "files").mkdir(parents=True)

    def state(key: str) -> dict[str, NodeState]:
        return {"n": NodeState.of("n", Service("plex", (key,), mounts=(("/config", key),)))}

    def tree() -> set[str]:
        return {str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*")}

    name = renamed or "plexms"
    plan = plan_moves(state(name), state("plexms"), {"n": after}, {"n": before})
    assert len(plan.moves) == 2 and not plan.conflicts
    was, node = tree(), local_node(monkeypatch)
    undo = [node.move(move.source, move.target) for move in plan.moves]
    assert (Path(after.appdata_dir) / name).is_dir() and (Path(after.deploy_dir) / "files").is_dir()
    for back in reversed(undo):
        back()
    assert tree() == was


def test_nothing_is_moved_into_an_original_that_is_deleted_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = Helper(monkeypatch, elsewhere=True)
    fake.node.move("/zconfig/appdata", "/optane/appdata")
    with pytest.raises(NodeError, match="move one per apply"):
        fake.node.move("/opt/docker", "/zconfig/appdata/docker")
    fake.node.move("/opt/docker", "/zconfig/appdata2")
