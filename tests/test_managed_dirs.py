"""Multiple managed data directories: outermost-root collapsing, moves, archives, settings, add."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import MakeRepo

from labctl.archive import archive_dirs, read_archive
from labctl.cli import cli
from labctl.cli.commands import add as add_module
from labctl.collect import Record
from labctl.compose import reduce_config
from labctl.moves import DATA, plan_moves, root_moves
from labctl.node import Node
from labctl.planner import Migrate, Remove, make_plan
from labctl.remote import Remote, Result
from labctl.repo import TagInfo, parse_tag_message, tag_message
from labctl.settings import (
    LAB_CONFIG_ENV,
    NodeConfig,
    Settings,
    SettingsError,
    read_managed_dirs,
    read_node_override,
    write_node_config,
)
from labctl.state import (
    Dirs,
    NodeState,
    Service,
    Stack,
    data_spec,
    key_root_and_rel,
    mount_spec,
    overlaps,
    under,
)
from labctl.validate import Checked


def test_dirs_collapses_overlapping_and_nested_to_outermost_roots() -> None:
    dirs = Dirs.from_managed(
        "/srv/docker",
        [("A", "/abc"), ("B", "/abc/b"), ("C", "/cba")],
    )
    assert dirs.roots == (("A", "/abc"), ("C", "/cba"))
    assert dirs.root_paths == ("/abc", "/cba")
    assert dirs.primary_root == "/abc"

    # Identical paths collapse to one root (named by the first var).
    same = Dirs.from_managed("/srv/docker", [("APPDATA_DIR", "/srv/data"), ("DB_DIR", "/srv/data")])
    assert same.roots == (("APPDATA_DIR", "/srv/data"),)

    # Child listed before parent still collapses to the parent.
    flipped = Dirs.from_managed("/srv/docker", [("A", "/abc/b"), ("B", "/abc"), ("C", "/cba")])
    assert flipped.roots == (("B", "/abc"), ("C", "/cba"))
    assert flipped.primary_root == "/abc"
    assert flipped.primary_root_var == "B"


def test_compose_extracts_keys_per_outermost_root() -> None:
    dirs = Dirs.from_managed(
        "/srv/docker",
        [("APPDATA_DIR", "/abc"), ("DB_DIR", "/abc/b"), ("EXTRA_DIR", "/cba")],
    )
    config = {
        "name": "homelab",
        "services": {
            "app": {
                "image": "example:latest",
                "volumes": [
                    {"type": "bind", "source": "/abc/app", "target": "/config"},
                    {"type": "bind", "source": "/abc/b/pg", "target": "/db"},
                    {"type": "bind", "source": "/cba/blobs", "target": "/blobs"},
                    {"type": "bind", "source": "/mnt/media", "target": "/media"},
                ],
            }
        },
    }
    state = reduce_config("n1", config, dirs)
    svc = state.services["homelab/app"]
    assert svc.data_paths == ("app", "b/pg", "EXTRA_DIR:blobs")
    assert svc.mounts == (
        ("/config", "app"),
        ("/db", "b/pg"),
        ("/blobs", "EXTRA_DIR:blobs"),
    )
    assert key_root_and_rel(dirs, "b/pg") == ("/abc", "b/pg")
    assert key_root_and_rel(dirs, "EXTRA_DIR:blobs") == ("/cba", "blobs")
    assert data_spec(dirs, "EXTRA_DIR:blobs") == "/cba/blobs"
    assert mount_spec(dirs, "EXTRA_DIR:blobs") == "/cba/blobs"
    assert not overlaps("blobs", "EXTRA_DIR:blobs")
    assert not under("EXTRA_DIR:blobs/sub", "blobs")
    assert under("EXTRA_DIR:blobs/sub", "EXTRA_DIR:blobs")


def test_root_moves_handles_moving_common_root_up_and_splitting_nested_dir() -> None:
    # Moving common root up: A=/abc/def, B=/abc/def/b -> A=/abc, B=/abc/b
    old_up = Dirs.from_managed("/srv/docker", [("A", "/abc/def"), ("B", "/abc/def/b")])
    new_up = Dirs.from_managed("/srv/docker", [("A", "/abc"), ("B", "/abc/b")])
    moves, conflict = root_moves("cirdan", old_up, new_up)
    assert conflict is None
    assert len(moves) == 1
    assert (moves[0].kind, moves[0].source, moves[0].target) == ("A", "/abc/def", "/abc")

    # Splitting B out onto a new volume: A=/abc, B=/abc/b -> A=/abc, B=/bbb
    old_split = Dirs.from_managed("/srv/docker", [("A", "/abc"), ("B", "/abc/b")])
    new_split = Dirs.from_managed("/srv/docker", [("A", "/abc"), ("B", "/bbb")])
    r_moves, conflict = root_moves("cirdan", old_split, new_split)
    assert conflict is None and r_moves == []

    # _renames picks up the service moving from /abc/b/pg -> /bbb/pg by container path.
    have = NodeState.of(
        "cirdan",
        Service("pg", data_paths=("b/pg",), mounts=(("/var/lib/pg", "b/pg"),), stack="s"),
    )
    want = NodeState.of(
        "cirdan",
        Service("pg", data_paths=("B:pg",), mounts=(("/var/lib/pg", "B:pg"),), stack="s"),
    )
    mp = plan_moves(
        {"cirdan": want}, {"cirdan": have}, {"cirdan": new_split}, {"cirdan": old_split}
    )
    assert not mp.conflicts
    assert len(mp.moves) == 1
    m = mp.moves[0]
    assert (m.kind, m.old, m.new, m.source, m.target) == (
        DATA,
        "b/pg",
        "B:pg",
        "/abc/b/pg",
        "/bbb/pg",
    )


def test_cross_node_migrate_between_collapsed_and_split_roots() -> None:
    bill_dirs = Dirs.from_managed(
        "/srv/docker", [("APPDATA_DIR", "/srv/app"), ("DB_DIR", "/srv/app/db")]
    )
    sam_dirs = Dirs.from_managed(
        "/srv/docker", [("APPDATA_DIR", "/mnt/ssd/app"), ("DB_DIR", "/mnt/nvme/db")]
    )
    # postgres moves from samwise (DB_DIR:pg) -> bill (db/pg), same container mount /var/lib/pg.
    have_sam = NodeState.of(
        "samwise",
        Service("postgres", data_paths=("DB_DIR:pg",), mounts=(("/var/lib/pg", "DB_DIR:pg"),)),
    )
    want_sam = NodeState.of("samwise")
    have_bill = NodeState.of("bill")
    want_bill = NodeState.of(
        "bill",
        Service("postgres", data_paths=("db/pg",), mounts=(("/var/lib/pg", "db/pg"),)),
    )
    mp = plan_moves(
        {"samwise": want_sam, "bill": want_bill},
        {"samwise": have_sam, "bill": have_bill},
        {"samwise": sam_dirs, "bill": bill_dirs},
        {"samwise": sam_dirs, "bill": bill_dirs},
    )
    assert not mp.conflicts
    assert mp.aliases == {"samwise": {"db/pg": "DB_DIR:pg"}}
    result = make_plan({"samwise": want_sam, "bill": want_bill}, mp.recorded, move_plan=mp)
    migrates = [op for op in result.operations if isinstance(op, Migrate)]
    assert len(migrates) == 1
    assert migrates[0].source == "samwise" and migrates[0].target == "bill"
    assert migrates[0].data == ("db/pg",) and migrates[0].renamed == (("db/pg", "DB_DIR:pg"),)


def test_tag_and_record_round_trip_managed_dirs() -> None:
    dirs = Dirs.from_managed("/srv/docker", [("APPDATA_DIR", "/abc"), ("DB_DIR", "/cba")])
    info = TagInfo("2026-12-07T22:00:00", "paul", "0.1.0", ("stack",), dirs)
    parsed = parse_tag_message(tag_message("cirdan", info))
    assert parsed is not None
    assert parsed.dirs == dirs

    rec = Record(
        datetime(2026, 12, 7, 22, 0).isoformat(timespec="seconds"),
        dirs,
        (Stack("stack", ("docker-compose.yml",)),),
        {"docker-compose.yml": "abc"},
        "deadbeef",
        "applied/cirdan/20261207-220000",
        "cirdan",
    )
    restored = Record.from_json(rec.to_json())
    assert restored.dirs == dirs

    # Old single-root records without managed_dirs still load identically.
    legacy = rec.to_json()
    legacy.pop("managed_dirs", None)
    assert Record.from_json(legacy).dirs == Dirs("/srv/docker", "/abc")


def test_archive_dirs_combines_outermost_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "lab"
    (root / "nodes/_shared").mkdir(parents=True)
    (root / "nodes/cirdan").mkdir(parents=True)
    (root / "nodes/cirdan/docker-compose.yml").write_text("services: {}\n")
    (root / "nodes/cirdan/node.env").write_text(
        "DEPLOY_DIR=/srv/docker\nA=/abc\nB=/abc/b\nC=/cba\n"
    )
    write_node_config(root / "nodes", "_shared", NodeConfig(managed_dirs=("A", "B", "C")))
    settings = Settings(lab_config=root, config_dir=tmp_path / "cfg")

    monkeypatch.setattr("labctl.archive.deploy_dir_on", lambda s, n, r: "/srv/docker")
    monkeypatch.setattr("labctl.archive.execute", lambda *a, **kw: Result(1, "", ""))
    data_dirs, files_dir = archive_dirs(settings, "cirdan", Remote("cirdan"))
    assert data_dirs == ("/abc/.labctl/archive", "/cba/.labctl/archive")
    assert files_dir == "/srv/docker/.labctl/archive"

    # read_archive scans every data archive directory plus the files archive.
    scanned: list[str] = []

    class FakeNode(Node):
        def exists(self, path: str) -> bool:
            return True

        def helper(self, spec: str, script: str, *args: str, read_only: bool = False) -> str:
            scanned.append(spec)
            return "entry\tfoo-20261207-100000\t100\t{}\n" if spec != files_dir else ""

    arch = read_archive("cirdan", FakeNode(Remote("cirdan")), data_dirs, files_dir)
    assert scanned == [
        "/abc/.labctl/archive",
        "/cba/.labctl/archive",
        "/srv/docker/.labctl/archive",
    ]
    assert len(arch.entries) == 2


def test_settings_cli_managed_dirs_and_node_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_repo: MakeRepo
) -> None:
    repo = make_repo(
        tmp_path / "lab",
        {
            "nodes/cirdan/docker-compose.yml": "services: {}\n",
            "nodes/cirdan/node.env": "DEPLOY_DIR=/srv/docker\nAPPDATA_DIR=/srv/app\n",
        },
    )
    monkeypatch.setenv(LAB_CONFIG_ENV, str(repo.root))
    monkeypatch.setenv("LABCTL_CONFIG_FILE", str(tmp_path / "labctl.toml"))
    runner = CliRunner()

    assert runner.invoke(cli.main, ["settings", "get", "managed_dirs"]).output == "APPDATA_DIR\n"
    res = runner.invoke(cli.main, ["settings", "set", "managed_dirs", "APPDATA_DIR,DB_DIR"])
    assert res.exit_code == 0
    assert read_managed_dirs(repo.root / "nodes") == ("APPDATA_DIR", "DB_DIR")
    assert (
        runner.invoke(cli.main, ["settings", "get", "managed_dirs"]).output
        == "APPDATA_DIR\nDB_DIR\n"
    )
    assert "DB_DIR" in runner.invoke(cli.main, ["settings", "list"]).output

    # Per-node override via -n / --node.
    assert (
        runner.invoke(cli.main, ["settings", "set", "ssh_user", "root", "-n", "cirdan"]).exit_code
        == 0
    )
    assert read_node_override(repo.root / "nodes", "cirdan").ssh_user == "root"
    assert (
        runner.invoke(cli.main, ["settings", "get", "ssh_user", "-n", "cirdan"]).output == "root\n"
    )
    assert "root" in runner.invoke(cli.main, ["settings", "list", "-n", "cirdan"]).output
    assert runner.invoke(cli.main, ["settings", "unset", "ssh_user", "-n", "cirdan"]).exit_code == 0
    assert read_node_override(repo.root / "nodes", "cirdan").ssh_user == ""

    # managed_dirs forbidden in per-node node.toml.
    (repo.root / "nodes/cirdan/node.toml").write_text('managed_dirs = ["DATA_DIR"]\n')
    with pytest.raises(SettingsError, match="_shared/node.toml"):
        read_node_override(repo.root / "nodes", "cirdan")
    (repo.root / "nodes/cirdan/node.toml").unlink()

    # Unset reverts managed_dirs to default.
    assert runner.invoke(cli.main, ["settings", "unset", "managed_dirs"]).exit_code == 0
    assert read_managed_dirs(repo.root / "nodes") == ("APPDATA_DIR",)


def test_node_add_with_multiple_managed_dirs_and_shared_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_repo: MakeRepo
) -> None:
    repo = make_repo(
        tmp_path / "lab",
        {
            "nodes/_shared/common.env": "DB_DIR=$APPDATA_DIR/db\n",
            "nodes/_shared/node.toml": 'managed_dirs = ["APPDATA_DIR", "DB_DIR"]\n',
            "nodes/cirdan/docker-compose.yml": "services: {}\n",
            "nodes/cirdan/node.env": "DEPLOY_DIR=/srv/docker\nAPPDATA_DIR=/srv/app\n",
        },
    )
    monkeypatch.setenv(LAB_CONFIG_ENV, str(repo.root))
    monkeypatch.setenv("LABCTL_CONFIG_FILE", str(tmp_path / "labctl.toml"))
    monkeypatch.setattr(add_module, "_check_node", lambda node: None)
    monkeypatch.setattr(add_module, "is_terminal", lambda: False)
    monkeypatch.setattr(add_module, "check_new_node", lambda settings, node: Checked(node))

    runner = CliRunner()
    # DB_DIR is inherited from _shared/common.env, so only --deploy-dir and --appdata-dir needed.
    res = runner.invoke(
        cli.main,
        ["node", "add", "bill", "--deploy-dir", "/srv/docker", "--appdata-dir", "/srv/app"],
    )
    assert res.exit_code == 0, res.output
    bill_env = (repo.root / "nodes/bill/node.env").read_text()
    assert "DEPLOY_DIR=/srv/docker\n" in bill_env
    assert "APPDATA_DIR=/srv/app\n" in bill_env
    assert "DB_DIR=" not in bill_env  # inherited from _shared, not duplicated!

    # Explicit -m DB_DIR=/nvme/db overrides the shared default.
    res = runner.invoke(
        cli.main,
        [
            "node",
            "add",
            "samwise",
            "--deploy-dir",
            "/srv/docker",
            "-m",
            "APPDATA_DIR=/mnt/ssd/app",
            "-m",
            "DB_DIR=/mnt/nvme/db",
        ],
    )
    assert res.exit_code == 0, res.output
    sam_env = (repo.root / "nodes/samwise/node.env").read_text()
    assert "APPDATA_DIR=/mnt/ssd/app\n" in sam_env
    assert "DB_DIR=/mnt/nvme/db\n" in sam_env


APP, DB = ("APPDATA_DIR", "/srv/app"), ("DB_DIR", "/nvme/db")


@pytest.mark.parametrize(
    ("old", "new", "moved"),
    [
        ([APP], [("DATA_DIR", "/new/app")], [("/srv/app", "/new/app")]),  # renamed and moved
        ([APP], [("DATA_DIR", "/srv/app")], []),  # renamed
        ([APP, DB], [DB, APP], []),  # reordered
        ([APP, DB], [APP, ("PG_DIR", "/nvme/db")], []),  # a second one renamed
        ([APP], [DB, APP], []),  # a new primary one
        ([APP, DB], [APP], []),  # no longer managed
        ([APP, DB], [DB], []),
        ([APP, DB], [APP, ("DB_DIR", "/ssd/db")], [("/nvme/db", "/ssd/db")]),
    ],
)
def test_renamed_or_reordered_managed_dirs_keep_track_of_the_data(
    old: list[tuple[str, str]], new: list[tuple[str, str]], moved: list[tuple[str, str]]
) -> None:
    """The same services, whose compose files follow the variables to their new paths."""
    before, after = Dirs.from_managed("/d", old), Dirs.from_managed("/d", new)
    labelled = before.labelled_like(after)

    def state(dirs: Dirs, paths: list[str]) -> NodeState:
        volumes = [{"type": "bind", "source": p, "target": f"/m{i}"} for i, p in enumerate(paths)]
        config = {"name": "s", "services": {"app": {"image": "x", "volumes": volumes}}}
        return reduce_config("n", config, dirs)

    was = [f"{path}/x" for _, path in old]
    now = [next((p.replace(a, b) for a, b in moved if p.startswith(a)), p) for p in was]
    plan = plan_moves(
        {"n": state(after, now)}, {"n": state(labelled, was)}, {"n": after}, {"n": labelled}
    )
    assert not plan.conflicts
    assert [(m.source, m.target) for m in plan.moves] == moved


@pytest.mark.parametrize(
    "new", [None, "/srv/app/pgdata", "volume:s_pg"], ids=["removed", "moved", "to a volume"]
)
def test_data_in_a_dir_no_longer_managed_is_found_and_not_archived(new: str | None) -> None:
    """DB_DIR leaves managed_dirs; another app has a folder of the same name in APPDATA_DIR."""
    before, after = Dirs.from_managed("/d", [APP, DB]), Dirs.from_managed("/d", [APP])
    labelled = before.labelled_like(after)
    other = Service("other", ("pg/other",), mounts=(("/x", "pg/other"),))
    have = Service("db", ("//nvme/db:pg",), mounts=(("/db", "//nvme/db:pg"),))
    volume = {"type": "bind", "source": "/nvme/db/pg", "target": "/db"}
    config = {"name": "", "services": {"db": {"image": "x", "volumes": [volume]}}}
    assert reduce_config("n", config, labelled).services["db"].mounts == have.mounts

    services = [other]
    if new is not None:
        key = new.removeprefix("/srv/app/")
        volumes = ("s_pg",) if new.startswith("volume:") else ()
        services.append(Service("db", () if volumes else (key,), volumes, mounts=(("/db", key),)))
    want = {"n": NodeState.of("n", *services)}
    recorded = {"n": NodeState.of("n", other, have)}
    moves = plan_moves(want, recorded, {"n": after}, {"n": labelled})
    plan = make_plan(want, recorded, move_plan=moves)
    assert not plan.problems
    assert [op.archive for op in plan.operations if isinstance(op, Remove)] == (
        [()] if new is None else []
    )
    assert [data_spec(after, move.old) for move in plan.moves] == (
        [] if new is None else ["/nvme/db/pg"]
    )


def test_a_dir_no_longer_managed_does_not_move_with_the_deploy_dir() -> None:
    before = Dirs.from_managed("/d", [APP, ("DB_DIR", "/d/db")])
    after = Dirs.from_managed("/e", [APP])
    state = {"n": NodeState.of("n")}
    plan = plan_moves(state, state, {"n": after}, {"n": before.labelled_like(after)})
    assert [c.message for c in plan.conflicts] == [
        "/d/db is no longer managed but moves with /d; do one per apply"
    ]
