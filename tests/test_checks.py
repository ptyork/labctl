from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from labctl import checks
from labctl.bundle import Desired
from labctl.checks import (
    DOCKER,
    Finding,
    Level,
    PathInfo,
    check_paths,
    parse_free,
    parse_probe,
    parse_size,
    parse_volumes,
    space_findings,
    space_needed,
)
from labctl.compose import reduce_config
from labctl.envfile import CompiledEnv
from labctl.layout import archive_path
from labctl.moves import APPDATA, DATA, HOME, Move
from labctl.planner import Add, Migrate, Restore, Update, archived_keys, make_plan
from labctl.remote import Remote
from labctl.state import Dirs, NodeState, Service, key_label
from labctl.text import human_size

ROOT_A = "/home/paul/docker/app_data"
ROOT_B = "/srv/appdata"

MOUNTS: list[dict[str, Any]] = [
    {"type": "bind", "source": "{root}/plexms", "target": "/config"},
    {"type": "bind", "source": "/mnt/media/TV", "target": "/data/tv"},
    {"type": "bind", "source": "/var/run/docker.sock", "target": "/sock"},
]


def desired(node: str, root: str) -> Desired:
    volumes = [{**m, "source": m["source"].format(root=root)} for m in MOUNTS]
    config = {"services": {"plex": {"volumes": volumes}}}
    env = CompiledEnv(values={"DEPLOY_DIR": "/x", "APPDATA_DIR": root})
    return Desired(
        node, Path("/unused"), env, {"": config}, reduce_config(node, config, Dirs("/x", root)), {}
    )


DESIRED = {"frodo": desired("frodo", ROOT_A), "cirdan": desired("cirdan", ROOT_B)}
RECORDED: dict[str, NodeState | None] = {
    "frodo": DESIRED["frodo"].state,
    "cirdan": NodeState.of("cirdan"),
}

WHEN = datetime(2026, 3, 2, tzinfo=UTC)
PLEX_MOVE = Migrate(("plexms",), "frodo", "cirdan", ("plex",), ("plex",))
OUTSIDE_OK = {"/mnt/media/TV": PathInfo("dir"), "/var/run/docker.sock": PathInfo("other")}


@dataclass
class FakeProbe:
    """Per-node probe answers (unknown paths are missing), plus what was asked."""

    answers: dict[str, dict[str, PathInfo]] = field(
        default_factory=lambda: {"frodo": {}, "cirdan": {}}
    )
    asked: dict[str, list[tuple[str, str]]] = field(default_factory=dict)

    def __getitem__(self, node: str) -> dict[str, PathInfo]:
        return self.answers[node]


@pytest.fixture
def fake_probe(monkeypatch: pytest.MonkeyPatch) -> FakeProbe:
    fake = FakeProbe()

    def probe(remote: Remote, paths: Sequence[tuple[str, str]]) -> dict[str, PathInfo]:
        fake.asked[remote.host] = list(paths)
        return {p: fake.answers[remote.host].get(p, PathInfo("missing")) for p, mode in paths}

    monkeypatch.setattr(checks, "probe", probe)
    monkeypatch.setattr(checks, "probe_free", lambda remote, paths: {})  # space not judged
    return fake


def messages(findings: list[Finding]) -> list[tuple[Level, str, str]]:
    return [(f.level, f.node, f.message) for f in findings]


def test_migrate_probes_source_with_sizes_and_target(fake_probe: FakeProbe) -> None:
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", 42 * 1024**3, WHEN)
    fake_probe["cirdan"].update(OUTSIDE_OK)

    findings, results = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert findings == []
    assert fake_probe.asked["frodo"] == [(f"{ROOT_A}/plexms", "S")]
    assert fake_probe.asked["cirdan"] == [
        ("/mnt/media/TV", "-"),
        (f"{ROOT_B}/plexms", "S"),
        ("/var/run/docker.sock", "-"),
    ]
    assert results["frodo"][f"{ROOT_A}/plexms"].size == 42 * 1024**3


def test_migrate_blocks_on_missing_outside_paths(fake_probe: FakeProbe) -> None:
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    nothing_creates = "does not exist; nothing creates it (Docker would make an empty root-owned "
    assert messages(findings) == [
        (Level.BLOCK, "cirdan", f"/mnt/media/TV {nothing_creates}directory)"),
        (Level.BLOCK, "cirdan", f"/var/run/docker.sock {nothing_creates}directory)"),
        (
            Level.BLOCK,
            "frodo",
            f"{ROOT_A}/plexms is missing on frodo (unmounted disk?); create it on frodo if it "
            "should start empty, or pass --no-migrate plex",
        ),
    ]


def test_existing_target_data_blocks_without_replace_stale(fake_probe: FakeProbe) -> None:
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", 10, WHEN)
    fake_probe["cirdan"][f"{ROOT_B}/plexms"] = PathInfo("dir", 5 * 1024**2, WHEN)
    fake_probe["cirdan"].update(OUTSIDE_OK)

    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert [(f.level, f.flag) for f in findings] == [(Level.BLOCK, "--replace-stale")]
    assert findings[0].message == (
        f"{ROOT_B}/plexms already exists on the target (directory, 5.0 MB, last modified "
        f"2026-03-02); it will be archived to {ROOT_B}/.labctl/archive/plexms-<timestamp> before "
        "the copy"
    )

    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED, replace_stale=True)
    assert [(f.level, f.flag) for f in findings] == [(Level.INFO, "")]


def test_empty_target_dir_is_treated_as_missing(fake_probe: FakeProbe) -> None:
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", 10, WHEN)
    fake_probe["cirdan"][f"{ROOT_B}/plexms"] = PathInfo("empty")
    fake_probe["cirdan"].update(OUTSIDE_OK)
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert findings == []


def test_add_reuses_existing_data(fake_probe: FakeProbe) -> None:
    fake_probe["cirdan"][f"{ROOT_B}/plexms"] = PathInfo("dir", 2048, WHEN)
    fake_probe["cirdan"].update(OUTSIDE_OK)
    findings, _ = check_paths([Add("plex", "cirdan")], DESIRED, RECORDED)
    assert messages(findings) == [
        (
            Level.INFO,
            "cirdan",
            f"{ROOT_B}/plexms already has data (directory, 2.0 KB, last modified 2026-03-02); "
            "it will be used",
        ),
    ]


def test_update_checks_only_outside_paths_without_sizes(fake_probe: FakeProbe) -> None:
    check_paths([Update("plex", "frodo")], DESIRED, RECORDED)
    assert fake_probe.asked["frodo"] == [("/mnt/media/TV", "-"), ("/var/run/docker.sock", "-")]


def test_paths_the_ssh_user_cannot_see_are_not_reported_missing(fake_probe: FakeProbe) -> None:
    """e.g. /var/lib/docker/volumes under root-only /var/lib/docker (portainer's bind mount)."""
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", 10, WHEN)
    fake_probe["cirdan"]["/mnt/media/TV"] = PathInfo("unreadable")
    fake_probe["cirdan"]["/var/run/docker.sock"] = PathInfo("other")
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert findings == []


def test_parse_probe() -> None:
    output = "/a\tdir\t2048\t1772409600\t7\n/b\tmissing\t\t\t\n/c\tfile\t5\t\t\n"
    assert parse_probe(output) == {
        "/a": PathInfo("dir", 2048, datetime(2026, 3, 2, tzinfo=UTC), device="7"),
        "/b": PathInfo("missing"),
        "/c": PathInfo("file", 5),
    }


def test_human_size() -> None:
    assert human_size(512) == "512 B"
    assert human_size(42 * 1024**3) == "42.0 GB"
    assert human_size(3 * 1024**4) == "3.0 TB"


ROOT_MOVE = Move("cirdan", APPDATA, "/old/appdata", ROOT_B, "/old/appdata", ROOT_B)


def test_paths_are_probed_where_they_are_before_the_moves(fake_probe: FakeProbe) -> None:
    fake_probe["cirdan"]["/old/appdata/plexms"] = PathInfo("dir", 2048, WHEN)
    fake_probe["cirdan"].update(OUTSIDE_OK)
    findings, _ = check_paths([Add("plex", "cirdan")], DESIRED, RECORDED, moves=[ROOT_MOVE])
    asked = dict(fake_probe.asked["cirdan"])
    assert asked["/old/appdata"] == "S" and asked[ROOT_B] == "S"
    assert asked["/old/appdata/plexms"] == "S"
    assert f"{ROOT_B}/plexms" not in asked
    # Findings still name the post-move path.
    assert any(f.message.startswith(f"{ROOT_B}/plexms already has data") for f in findings)


def test_root_move_onto_existing_data_blocks(fake_probe: FakeProbe) -> None:
    fake_probe["cirdan"]["/old/appdata"] = PathInfo("dir", 10, WHEN, device="1")
    fake_probe["cirdan"][ROOT_B] = PathInfo("dir", 10, WHEN, device="1")
    findings, _ = check_paths([], DESIRED, RECORDED, replace_stale=True, moves=[ROOT_MOVE])
    assert [(f.level, f.message.split(";")[0]) for f in findings] == [
        (
            Level.BLOCK,
            f"APPDATA_DIR target {ROOT_B} already exists (directory, 10 B, last modified "
            "2026-03-02)",
        )
    ]


def test_a_root_moved_back_to_where_it_is_does_not_block(fake_probe: FakeProbe) -> None:
    home = Move("cirdan", HOME, "/a", "/b", "/a", "/b")
    back = Move("cirdan", "APPDATA_DIR", "/a/app", "/a/app", "/b/app", "/a/app")
    for path in ("/a", "/a/app"):
        fake_probe["cirdan"][path] = PathInfo("dir", 10, WHEN, device="1")
    assert check_paths([], DESIRED, RECORDED, moves=[home, back])[0] == []


def test_rename_onto_existing_data_needs_replace_stale(fake_probe: FakeProbe) -> None:
    rename = Move("cirdan", DATA, "plexms", "plex", f"{ROOT_B}/plexms", f"{ROOT_B}/plex", ("plex",))
    fake_probe["cirdan"][f"{ROOT_B}/plexms"] = PathInfo("dir", 10, WHEN)
    fake_probe["cirdan"][f"{ROOT_B}/plex"] = PathInfo("dir", 10, WHEN)
    findings, _ = check_paths([], DESIRED, RECORDED, moves=[rename])
    assert [(f.level, f.flag) for f in findings] == [(Level.BLOCK, "--replace-stale")]
    assert f"archived to {ROOT_B}/.labctl/archive/plex-<timestamp>" in findings[0].message
    findings, _ = check_paths([], DESIRED, RECORDED, replace_stale=True, moves=[rename])
    assert [f.level for f in findings] == [Level.INFO]


def test_missing_move_source_warns(fake_probe: FakeProbe) -> None:
    findings, _ = check_paths([], DESIRED, RECORDED, moves=[ROOT_MOVE])
    assert messages(findings) == [
        (Level.WARN, "cirdan", "/old/appdata is missing: nothing to move")
    ]


def test_renamed_migrate_probes_the_source_under_its_own_name(fake_probe: FakeProbe) -> None:
    renamed_desired = {
        **DESIRED,
        "cirdan": desired("cirdan", ROOT_B),
    }
    # cirdan wants the data as "plex"; frodo recorded it (rewritten) as "plex" too, alias plexms.
    config = {
        "services": {
            "plex": {"volumes": [{"type": "bind", "source": f"{ROOT_B}/plex", "target": "/config"}]}
        }
    }
    env = CompiledEnv(values={"DEPLOY_DIR": "/x", "APPDATA_DIR": ROOT_B})
    renamed_desired["cirdan"] = Desired(
        "cirdan",
        Path("/unused"),
        env,
        {"": config},
        reduce_config("cirdan", config, Dirs("/x", ROOT_B)),
        {},
    )
    recorded = {
        "frodo": NodeState.of("frodo", Service("plex", data_paths=("plex",))),
        "cirdan": NodeState.of("cirdan"),
    }
    move = Migrate(("plex",), "frodo", "cirdan", ("plex",), ("plex",), (("plex", "plexms"),))
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", 10, WHEN)
    findings, _ = check_paths([move], renamed_desired, recorded)
    assert fake_probe.asked["frodo"] == [(f"{ROOT_A}/plexms", "S")]
    assert (f"{ROOT_B}/plex", "S") in fake_probe.asked["cirdan"]
    assert findings == []


def test_volume_probe_parses_docker_output() -> None:
    usage = {
        "Volumes": [
            {"Name": "homelab-frodo_db", "Size": "1.049MB"},
            {"Name": "homelab-frodo_empty", "Size": "0B"},
        ]
    }
    output = "homelab-frodo_db\nhomelab-frodo_empty\n--\n" + json.dumps(usage)
    keys = ["volume:homelab-frodo_db", "volume:homelab-frodo_empty", "volume:gone"]
    assert parse_volumes(output, keys) == {
        "volume:homelab-frodo_db": PathInfo("dir", size=1_049_000),
        "volume:homelab-frodo_empty": PathInfo("empty", size=0),
        "volume:gone": PathInfo("missing"),
    }
    assert parse_volumes("--\n{}", ["volume:x"]) == {"volume:x": PathInfo("missing")}


@pytest.mark.parametrize(
    ("text", "size"),
    [("0B", 0), ("3B", 3), ("12.3kB", 12_300), ("2GB", 2 * 10**9), ("N/A", None)],
)
def test_docker_sizes(text: str, size: int | None) -> None:
    assert parse_size(text) == size


def test_archive_names_and_labels() -> None:
    assert archive_path(Dirs("/x", "/srv/a"), "plex") == "/srv/a/.labctl/archive/plex"
    assert (
        archive_path(Dirs("/x", "/srv/a"), "volume:homelab-frodo_db")
        == "/srv/a/.labctl/archive/volume-homelab-frodo_db"
    )
    assert key_label("plex") == "plex/"
    assert key_label("volume:homelab-frodo_db") == "volume homelab-frodo_db"


# ── Free space ─────────────────────────────────────────────────────────────────


def test_what_the_copies_need_on_each_node() -> None:
    want = {"a": desired("a", ROOT_B), "b": desired("b", ROOT_B)}
    have: dict[str, NodeState | None] = {
        "a": NodeState.of("a", Service("plex", ("plexms", "plexms/cache"), ("vol",), "p"))
    }
    plex = Migrate(("plexms", "volume:vol"), "a", "b", ("plex",), ("plex",))
    restore = Restore("sonarr", "b", "a", "x", ROOT_B, (("sonarr-x", "sonarr"),), size=300)
    same_node = Restore("radarr", "a", "a", "x", ROOT_B, (("radarr-x", "radarr"),), size=9)
    planned = {
        "a": {
            f"{ROOT_B}/plexms": PathInfo("dir", size=5000),
            f"{ROOT_B}/plexms/cache": PathInfo("dir", size=4000),  # inside plexms: counted once
            "volume:vol": PathInfo("dir", size=70),
        }
    }
    across = Move("b", APPDATA, ROOT_B, "/big/appdata", ROOT_B, "/big/appdata")
    results = {
        "b": {
            ROOT_B: PathInfo("dir", size=800, device="1"),
            "/big/appdata": PathInfo("missing", device="2"),  # another filesystem: a copy
        }
    }
    needed = space_needed([plex, restore, same_node], [across], want, have, results, planned)
    assert needed == {
        "b": {
            ROOT_B: (5300, ("plex", "sonarr")),
            DOCKER: (70, ("plex",)),
            "/big/appdata": (800, (f"APPDATA_DIR {ROOT_B} → /big/appdata",)),
        }
    }
    results["b"]["/big/appdata"] = PathInfo("missing", device="1")  # one filesystem: a rename
    assert "/big/appdata" not in space_needed([], [across], want, have, results, planned).get(
        "b", {}
    )


def test_copies_onto_one_filesystem_add_up() -> None:
    free = parse_free("/srv/appdata\t1000\t/srv\n@docker\t1000\t/srv\n/big\t50\t/big\nbad\n")
    destinations = {
        "/srv/appdata": (600, ("plex",)),
        DOCKER: (500, ("db",)),
        "/big": (10, ("x",)),
        "/unread": (10**12, ("y",)),  # its space could not be read: not judged
    }
    (finding,) = space_findings("b", destinations, free)
    assert finding.level is Level.BLOCK and finding.service == "plex, db"
    assert (
        finding.message == "not enough free space on /srv: the copies need 1.1 KB, 1000 B is free"
    )


def test_a_migrate_that_does_not_fit_blocks(
    fake_probe: FakeProbe, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", size=2 * 1024**3)
    monkeypatch.setattr(
        checks, "probe_free", lambda remote, paths: {p: (1024**3, "/srv") for p in paths}
    )
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert (
        Level.BLOCK,
        "cirdan",
        "not enough free space on /srv: the copies need 2.0 GB, 1.0 GB is free",
    ) in messages(findings)


def test_probe_uses_root_helper_only_for_unreadable_or_unmeasured_size_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from labctl.remote import Result

    # 1. Fast path: readable dirs and mode-"-" unreadable paths never invoke docker helper.
    helper_calls: list[list[str]] = []
    remote = Remote("cirdan")
    monkeypatch.setattr(
        Remote,
        "run_script",
        lambda self, script, *args: (
            "/srv/appdata/plex\tdir\t1024\t1772409600\t7\n/var/lib/docker/v\tunreadable\t\t\t\n"
        ),
    )
    monkeypatch.setattr(
        checks, "execute", lambda argv, cwd, r: helper_calls.append(list(argv)) or Result("", "", 0)
    )
    out = checks.probe(remote, [("/srv/appdata/plex", "S"), ("/var/lib/docker/v", "-")])
    assert out["/srv/appdata/plex"].size == 1024
    assert out["/var/lib/docker/v"].kind == "unreadable"
    assert helper_calls == []

    # 2. Fallback: 0700 dir (unreadable) and 0755 dir with 0700 subdir (size=None) re-probed.
    monkeypatch.setattr(
        Remote,
        "run_script",
        lambda self, script, *args: (
            "/srv/appdata/pg\tunreadable\t\t\t7\n/srv/appdata/app\tdir\t\t1772409600\t7\n"
        ),
    )

    def fake_execute(argv: Sequence[str], cwd: str, r: Remote) -> Result:
        helper_calls.append(list(argv))
        if argv[0] == "sh":
            return Result("/srv/appdata", "", 0)
        return Result(
            "/x/pg\tdir\t4096\t1772409600\t7\n/x/app\tdir\t8192\t1772409600\t7\n",
            "",
            0,
        )

    monkeypatch.setattr(checks, "execute", fake_execute)
    out = checks.probe(remote, [("/srv/appdata/pg", "S"), ("/srv/appdata/app", "S")])
    assert out["/srv/appdata/pg"] == PathInfo("dir", 4096, WHEN, device="7")
    assert out["/srv/appdata/app"] == PathInfo("dir", 8192, WHEN, device="7")
    docker_cmd = helper_calls[-1]
    assert "/srv/appdata:/x:ro" in docker_cmd
    assert docker_cmd[-2:] == ["S:/x/pg", "S:/x/app"]


def test_probe_script_marks_unreadable_dir_instead_of_empty(tmp_path: Path) -> None:
    locked = tmp_path / "pgdata"
    locked.mkdir()
    (locked / "PG_VERSION").write_text("16\n")
    locked.chmod(0o000)
    try:
        local = Remote("local", local=True)
        raw = local.run_script(checks._PROBE, f"S:{locked}")
        parsed = parse_probe(raw)
        assert parsed[str(locked)].kind == "unreadable"
    finally:
        locked.chmod(0o700)


def test_known_probes_skips_du_when_kind_matches_and_detects_disappearance(
    fake_probe: FakeProbe,
) -> None:
    src_path = f"{ROOT_A}/plexms"
    fake_probe["frodo"][src_path] = PathInfo("dir", 42 * 1024**3, WHEN, device="99")
    fake_probe["cirdan"].update(OUTSIDE_OK)

    findings1, first = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert findings1 == []
    assert fake_probe.asked["frodo"] == [(src_path, "S")]

    # Second pass under lock: probe returns kind-only PathInfo("dir"), size/newest/device reused.
    fake_probe["frodo"][src_path] = PathInfo("dir")
    findings2, second = check_paths([PLEX_MOVE], DESIRED, RECORDED, known_probes=first)
    assert findings2 == []
    assert fake_probe.asked["frodo"] == [(src_path, "-")]
    assert second["frodo"][src_path] == PathInfo("dir", 42 * 1024**3, WHEN, device="99")

    # If the directory disappeared before the lock, it must NOT reuse the old PathInfo.
    fake_probe["frodo"].pop(src_path)
    findings3, third = check_paths([PLEX_MOVE], DESIRED, RECORDED, known_probes=first)
    assert third["frodo"][src_path].kind == "missing"
    assert any(f.level is Level.BLOCK and "is missing on frodo" in f.message for f in findings3)


def test_missing_devices_block_and_present_devices_pass(fake_probe: FakeProbe) -> None:
    desired_dev = {
        "cirdan": Desired(
            "cirdan",
            Path("/tmp/cirdan"),
            CompiledEnv(values={"DEPLOY_DIR": "/srv/docker", "APPDATA_DIR": ROOT_B}),
            {
                "homelab": {
                    "services": {
                        "plex": {
                            "volumes": [{"type": "bind", "source": f"{ROOT_B}/plexms"}],
                            "devices": [
                                {"source": "/dev/dri", "target": "/dev/dri", "permissions": "rwm"},
                                "/dev/net/tun:/dev/net/tun",
                                {"source": "nvidia.com/gpu=all", "target": "nvidia.com/gpu=all"},
                            ],
                        }
                    }
                }
            },
            NodeState.of("cirdan", Service("plex", ("plexms",), stack="homelab")),
            {},
        )
    }

    # Both devices missing -> BLOCK.
    findings, _ = check_paths([Add("homelab/plex", "cirdan")], desired_dev, {"cirdan": None})
    assert messages(findings) == [
        (Level.BLOCK, "cirdan", "device /dev/dri does not exist on cirdan"),
        (Level.BLOCK, "cirdan", "device /dev/net/tun does not exist on cirdan"),
    ]
    assert ("/dev/dri", "-") in fake_probe.asked["cirdan"]
    assert ("/dev/net/tun", "-") in fake_probe.asked["cirdan"]

    # Directory (/dev/dri) + char device (kind="other" for /dev/net/tun) -> pass cleanly.
    fake_probe["cirdan"]["/dev/dri"] = PathInfo("dir")
    fake_probe["cirdan"]["/dev/net/tun"] = PathInfo("other")
    findings, _ = check_paths([Add("homelab/plex", "cirdan")], desired_dev, {"cirdan": None})
    assert findings == []

    # Broken symlink device -> BLOCK.
    fake_probe["cirdan"]["/dev/net/tun"] = PathInfo("broken")
    findings, _ = check_paths([Update("homelab/plex", "cirdan")], desired_dev, {"cirdan": None})
    assert messages(findings) == [
        (Level.BLOCK, "cirdan", "device /dev/net/tun is a broken symlink on cirdan"),
    ]


def test_bundle_files_under_deploy_dir_do_not_block_missing_outside(fake_probe: FakeProbe) -> None:
    desired_bundle = {
        "cirdan": Desired(
            "cirdan",
            Path("/tmp/cirdan"),
            CompiledEnv(values={"DEPLOY_DIR": "/srv/docker", "APPDATA_DIR": ROOT_B}),
            {
                "homelab": {
                    "services": {
                        "caddy": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/srv/docker/apps/caddy/Caddyfile",
                                },
                                {"type": "bind", "source": "/srv/docker/apps/caddy"},
                                {"type": "bind", "source": "/srv/docker/not-in-bundle.conf"},
                            ],
                        }
                    }
                }
            },
            NodeState.of("cirdan", Service("caddy", (), stack="homelab")),
            {"apps/caddy/Caddyfile": "sha256-abc"},
        )
    }
    findings, _ = check_paths([Add("homelab/caddy", "cirdan")], desired_bundle, {"cirdan": None})
    # Bundle-provided file and its directory are skipped; only non-bundle path blocks.
    assert fake_probe.asked["cirdan"] == [("/srv/docker/not-in-bundle.conf", "-")]
    assert len(findings) == 1
    assert findings[0].level is Level.BLOCK
    assert "/srv/docker/not-in-bundle.conf" in findings[0].message


def test_probe_script_measures_real_target_of_symlinked_dir(tmp_path: Path) -> None:
    real_dir = tmp_path / "nvme" / "plex"
    real_dir.mkdir(parents=True)
    (real_dir / "db.bin").write_bytes(b"x" * 10000)
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    link = appdata / "plex"
    link.symlink_to(real_dir)

    local = Remote("local", local=True)
    parsed = parse_probe(local.run_script(checks._PROBE, f"S:{link}"))
    info = parsed[str(link)]
    assert info.kind == "dir"
    assert info.is_symlink
    assert info.link == str(real_dir)
    assert info.real_path == str(real_dir.resolve())
    assert info.size is not None and info.size >= 10000


def test_symlinked_mount_checks_warn_on_abs_dir_and_block_unsupported(
    fake_probe: FakeProbe,
) -> None:
    fake_probe["cirdan"].update(OUTSIDE_OK)

    # 1. Absolute symlink to a directory -> WARN with target, size, and archive note.
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo(
        "dir", 4096, WHEN, link="/mnt/nvme/plexms", real_path="/mnt/nvme/plexms"
    )
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert len(findings) == 1
    assert findings[0].level is Level.WARN
    assert "/mnt/nvme/plexms" in findings[0].message
    assert "archives only the symlink" in findings[0].message
    assert "archive prune never deletes it" in findings[0].message

    # 2. Empty source directory still warns (not blocked).
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("empty")
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert messages(findings) == [
        (Level.WARN, "frodo", f"{ROOT_A}/plexms is empty on the source: nothing to copy")
    ]

    # 3. Symlink to a file -> BLOCK.
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo(
        "file", 10, link="/mnt/nvme/acme.json", real_path="/mnt/nvme/acme.json"
    )
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert len(findings) == 1 and findings[0].level is Level.BLOCK
    assert "symlink to a file" in findings[0].message

    # 4. Relative symlink -> BLOCK.
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo(
        "dir", 4096, link="../other/plexms", real_path="/home/paul/docker/other/plexms"
    )
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert len(findings) == 1 and findings[0].level is Level.BLOCK
    assert "relative symlink" in findings[0].message

    # 5. Broken symlink -> BLOCK.
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("broken", link="/mnt/gone/plexms")
    findings, _ = check_paths([PLEX_MOVE], DESIRED, RECORDED)
    assert len(findings) == 1 and findings[0].level is Level.BLOCK
    assert "broken symlink" in findings[0].message


def test_symlinked_parent_dir_blocks_migrate_and_relative_symlink_blocks_rename(
    fake_probe: FakeProbe,
) -> None:
    cfg_a = {
        "services": {
            "plex": {
                "volumes": [{"type": "bind", "source": f"{ROOT_A}/media/plex", "target": "/cfg"}]
            }
        }
    }
    cfg_b = {
        "services": {
            "plex": {
                "volumes": [{"type": "bind", "source": f"{ROOT_B}/media/plex", "target": "/cfg"}]
            }
        }
    }
    want = {
        "frodo": Desired(
            "frodo",
            Path("/u"),
            CompiledEnv(values={"DEPLOY_DIR": "/x", "APPDATA_DIR": ROOT_A}),
            {"": cfg_a},
            reduce_config("frodo", cfg_a, Dirs("/x", ROOT_A)),
            {},
        ),
        "cirdan": Desired(
            "cirdan",
            Path("/u"),
            CompiledEnv(values={"DEPLOY_DIR": "/x", "APPDATA_DIR": ROOT_B}),
            {"": cfg_b},
            reduce_config("cirdan", cfg_b, Dirs("/x", ROOT_B)),
            {},
        ),
    }
    have: dict[str, NodeState | None] = {
        "frodo": want["frodo"].state,
        "cirdan": NodeState.of("cirdan"),
    }
    move = Migrate(("media/plex",), "frodo", "cirdan", ("plex",), ("plex",))
    fake_probe["frodo"][f"{ROOT_A}/media"] = PathInfo("dir", link="/mnt/nvme/media")
    fake_probe["frodo"][f"{ROOT_A}/media/plex"] = PathInfo("dir", 100)
    findings, _ = check_paths([move], want, have)
    assert len(findings) == 1 and findings[0].level is Level.BLOCK
    assert "symlinked parent directory" in findings[0].message

    # Relative symlink on a DATA rename -> BLOCK.
    rename = Move("cirdan", DATA, "plexms", "plex", f"{ROOT_B}/plexms", f"{ROOT_B}/plex", ("plex",))
    fake_probe["cirdan"][f"{ROOT_B}/plexms"] = PathInfo("dir", 10, link="../elsewhere/plexms")
    findings, _ = check_paths([], DESIRED, RECORDED, moves=[rename])
    assert len(findings) == 1 and findings[0].level is Level.BLOCK
    assert "relative symlink" in findings[0].message


def test_missing_file_mounts_inside_managed_root_block_on_add_and_update(
    fake_probe: FakeProbe,
) -> None:
    cfg = {
        "services": {
            "traefik": {
                "volumes": [
                    {"type": "bind", "source": f"{ROOT_B}/traefik/acme.json", "target": "/acme"},
                    {"type": "bind", "source": f"{ROOT_B}/traefik/Caddyfile", "target": "/c"},
                    {"type": "bind", "source": f"{ROOT_B}/sites/example.com", "target": "/site"},
                    {
                        "type": "bind",
                        "source": f"{ROOT_B}/traefik/custom-ro",
                        "target": "/ro",
                        "read_only": True,
                    },
                ]
            }
        }
    }
    want = {
        "cirdan": Desired(
            "cirdan",
            Path("/u"),
            CompiledEnv(values={"DEPLOY_DIR": "/x", "APPDATA_DIR": ROOT_B}),
            {"": cfg},
            reduce_config("cirdan", cfg, Dirs("/x", ROOT_B)),
            {},
        )
    }

    # On Update: known file types block; a folder (read-only or not) is Docker's to make.
    findings, _ = check_paths([Update("traefik", "cirdan")], want, {"cirdan": want["cirdan"].state})
    blocked = [f.message for f in findings if f.level is Level.BLOCK]
    assert len(blocked) == 2
    assert any("acme.json does not exist and looks like a file" in m for m in blocked)
    assert any("Caddyfile does not exist and looks like a file" in m for m in blocked)

    # On Add + Restore covering traefik/: restored paths do not block.
    restore = Restore(
        "traefik", "cirdan", "frodo", "20261208-120000", ROOT_A, (("traefik-20261208", "traefik"),)
    )
    findings, _ = check_paths(
        [Add("traefik", "cirdan"), restore], want, {"cirdan": NodeState.of("cirdan")}
    )
    assert not any(f.level is Level.BLOCK for f in findings)


def binds(node: str, root: str, *sources: str) -> Desired:
    """A node running ``app``, which mounts these folders under the managed root."""
    volumes = [{"type": "bind", "source": f"{root}/{s}", "target": f"/{s}"} for s in sources]
    config = {"services": {"app": {"volumes": volumes}}}
    env = CompiledEnv(values={"DEPLOY_DIR": "/x", "APPDATA_DIR": root})
    return Desired(
        node, Path("/u"), env, {"": config}, reduce_config(node, config, Dirs("/x", root)), {}
    )


def check_app_move(have: Sequence[str], want: Sequence[str]) -> list[Finding]:
    source, target = binds("frodo", ROOT_A, *have), binds("cirdan", ROOT_B, *want)
    move = Migrate(tuple(have), "frodo", "cirdan", ("app",), ("app",))
    recorded = {"frodo": source.state, "cirdan": NodeState.of("cirdan")}
    return check_paths([move], {"frodo": source, "cirdan": target}, recorded)[0]


def test_a_file_in_a_folder_the_migrate_copies_is_not_missing(fake_probe: FakeProbe) -> None:
    """The target mounts all of app/, so all of it is copied, not only what the source mounted."""
    for folder in ("app", "app/config"):
        fake_probe["frodo"][f"{ROOT_A}/{folder}"] = PathInfo("dir", 10)
    want = ["app", "app/acme.json"]
    source, target = binds("frodo", ROOT_A, "app/config"), binds("cirdan", ROOT_B, *want)
    nodes = {"frodo": NodeState.of("frodo"), "cirdan": target.state}
    recorded = {"frodo": source.state, "cirdan": NodeState.of("cirdan")}
    (move,) = make_plan(nodes, recorded).operations
    assert isinstance(move, Migrate) and archived_keys(move.source_data) == ("app",)
    findings, _ = check_paths([move], {"frodo": source, "cirdan": target}, recorded)
    assert not any("looks like a file" in finding.message for finding in findings)


def test_a_symlinked_mount_inside_another_mount_blocks(fake_probe: FakeProbe) -> None:
    fake_probe["frodo"][f"{ROOT_A}/app"] = PathInfo("dir", 10)
    fake_probe["frodo"][f"{ROOT_A}/app/cache"] = PathInfo(
        "dir", 10, link="/mnt/ssd/cache", real_path="/mnt/ssd/cache"
    )
    (finding,) = check_app_move(["app", "app/cache"], ["app", "app/cache"])
    assert finding.level is Level.BLOCK and "only the link would be copied" in finding.message


def test_migrate_target_behind_a_symlink(fake_probe: FakeProbe) -> None:
    """A link to an empty folder is used; a linked parent folder blocks."""
    fake_probe["frodo"][f"{ROOT_A}/a/app"] = PathInfo("dir", 10)
    fake_probe["cirdan"][f"{ROOT_B}/a/app"] = PathInfo(
        "empty", link="/mnt/ssd/app", real_path="/mnt/ssd/app"
    )
    (finding,) = check_app_move(["a/app"], ["a/app"])
    assert finding.level is Level.INFO and "the data goes there" in finding.message

    fake_probe["cirdan"][f"{ROOT_B}/a"] = PathInfo("dir", link="/mnt/ssd", real_path="/mnt/ssd")
    (finding,) = check_app_move(["a/app"], ["a/app"])
    assert finding.level is Level.BLOCK and "symlinked parent" in finding.message


def test_space_for_a_linked_target_counts_where_the_link_goes() -> None:
    source, target = binds("frodo", ROOT_A, "app"), binds("cirdan", ROOT_B, "app")
    probes = {
        "frodo": {f"{ROOT_A}/app": PathInfo("dir", 10)},
        "cirdan": {f"{ROOT_B}/app": PathInfo("empty", link="/ssd/app", real_path="/ssd/app")},
    }
    move = Migrate(("app",), "frodo", "cirdan", ("app",), ("app",))
    desired_ = {"frodo": source, "cirdan": target}
    needed = space_needed([move], [], desired_, {"frodo": source.state}, probes, probes)
    assert needed == {"cirdan": {"/ssd/app": (10, ("app",))}}


def test_file_mounts_of_a_migrated_service(fake_probe: FakeProbe) -> None:
    """A file the target mounts and the migrate does not bring blocks; one it brings does not."""
    fake_probe["frodo"][f"{ROOT_A}/app"] = PathInfo("dir", 10)
    (finding,) = check_app_move(["app"], ["app", "app/own.yml", "conf/new.yml"])
    assert finding.level is Level.BLOCK and "conf/new.yml does not exist" in finding.message


def test_file_mounts_docker_made_a_folder_of_and_names_left_alone(fake_probe: FakeProbe) -> None:
    want = {"cirdan": binds("cirdan", ROOT_B, "prometheus.yml", "run/app.sock", "pihole/hosts")}
    fake_probe["cirdan"][f"{ROOT_B}/prometheus.yml"] = PathInfo("empty")
    (finding,), _ = check_paths([Add("app", "cirdan")], want, {"cirdan": NodeState.of("cirdan")})
    assert finding.level is Level.WARN and "is an empty folder" in finding.message


def test_rename_onto_a_symlink_to_an_empty_folder_blocks(fake_probe: FakeProbe) -> None:
    rename = Move("cirdan", DATA, "plexms", "plex", f"{ROOT_B}/plexms", f"{ROOT_B}/plex", ("plex",))
    fake_probe["cirdan"][f"{ROOT_B}/plexms"] = PathInfo("dir", 10)
    fake_probe["cirdan"][f"{ROOT_B}/plex"] = PathInfo("empty", link="/ssd/p", real_path="/ssd/p")
    (finding,), _ = check_paths([], DESIRED, RECORDED, moves=[rename])
    assert finding.level is Level.BLOCK and "remove it first" in finding.message


@pytest.mark.parametrize("replace_stale", [False, True])
def test_data_behind_a_symlinked_target_always_blocks(
    fake_probe: FakeProbe, replace_stale: bool
) -> None:
    """--replace-stale would archive only the link and put the data on the managed root."""
    linked = PathInfo("dir", 10, link="/ssd/plex", real_path="/ssd/plex")
    fake_probe["frodo"][f"{ROOT_A}/plexms"] = PathInfo("dir", 10)
    fake_probe["cirdan"].update({**OUTSIDE_OK, f"{ROOT_B}/plexms": linked})
    restore = Restore("plex", "cirdan", "frodo", "s", ROOT_A, (("plexms-s", "plexms"),))
    rename = Move("cirdan", DATA, "old", "plexms", f"{ROOT_B}/old", f"{ROOT_B}/plexms", ("plex",))
    fake_probe["cirdan"][f"{ROOT_B}/old"] = PathInfo("dir", 10)
    for operations, moves in (([PLEX_MOVE], []), ([restore], []), ([], [rename])):
        (finding,), _ = check_paths(
            operations, DESIRED, RECORDED, replace_stale=replace_stale, moves=moves
        )
        assert finding.level is Level.BLOCK and not finding.flag
        assert "through a symlink to /ssd/plex" in finding.message
        assert "will be archived" not in finding.message
