"""Fast transfers: embedded Alpine helper build, stream SHA-256, live progress, two-pass rsync."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import needs_docker
from test_apply import HEIMDALL, FakeNode, Nodes, work

from labctl import docker, transfer
from labctl.apply import Executor
from labctl.node import NodeError, ensure_helper, reset_ensured_helpers
from labctl.planner import Plan
from labctl.remote import Remote, RemoteError


def test_format_progress_known_and_unknown_totals() -> None:
    known = transfer.format_progress(500 * 1024**2, 1000 * 1024**2, 10.0, "direct")
    assert "500.0 MB / 1000.0 MB (50%)" in known
    assert "50.0 MB/s" in known
    assert "~10s left" in known
    assert "(direct)" in known

    unknown = transfer.format_progress(2 * 1024**3, None, 20.0, "relay")
    assert "2.0 GB" in unknown and "/" not in unknown.split("·")[0]
    assert "(relay)" in unknown


def test_progress_and_hash_parsers() -> None:
    assert (
        transfer._parse_dd_bytes("1258291200 bytes (1.3 GB, 1.2 GiB) copied, 8 s, 157 MB/s")
        == 1258291200
    )
    assert transfer._parse_dd_bytes("10+0 records in") is None

    assert transfer._parse_rsync_bytes("  1,234,567  42%   12.34MB/s    0:00:15") == 1234567
    assert transfer._parse_rsync_bytes("         51,200B 100%   18.4MB/s    0:00:00") == 51200
    assert transfer._parse_rsync_bytes("sending incremental file list") is None

    digest = "a" * 64
    text = f"noise\n{docker.SRC_SHA256_MARK} {digest}\nmore\n"
    assert transfer._extract_hash(text, docker.SRC_SHA256_MARK) == digest
    assert transfer._extract_hash(text, docker.DST_SHA256_MARK) == ""

    cleaned = transfer._clean_errors(
        f"1024 bytes copied\r{docker.SRC_SHA256_MARK} {digest}\nreal error here\n"
    )
    assert cleaned == "real error here"


def test_known_hosts_and_wrapper_scripts() -> None:
    keys = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest root@host\n"
    assert transfer._known_hosts_lines("10.0.0.5", 22, keys) == (
        "10.0.0.5 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest\n"
    )
    assert transfer._known_hosts_lines("10.0.0.5", 2222, keys) == (
        "[10.0.0.5]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest\n"
    )

    rsync_wrapper = transfer._target_wrapper_script("/srv/appdata", "inc/x", "node-b", "rsync")
    assert '"rsync --server "*)' in rsync_wrapper
    assert "set -f" in rsync_wrapper
    assert "rejected command" in rsync_wrapper

    tar_wrapper = transfer._target_wrapper_script("/srv/appdata", "inc/x", "node-b", "tar")
    assert docker.DST_SHA256_MARK in tar_wrapper


def test_ensure_helper_builds_once_per_node_and_skips_custom_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_ensured_helpers()
    calls: list[tuple[str, str]] = []

    class FakeRemote(Remote):
        def run_script(self, script: str, *args: str) -> str:
            calls.append((self.host, args[0]))
            return ""

    ensure_helper(FakeRemote("node-a"))
    ensure_helper(FakeRemote("node-a"))  # memoized
    assert calls == [("node-a", docker.HELPER)]

    docker.set_helper_images(default="custom/helper:1")
    ensure_helper(FakeRemote("node-b"))  # custom image: skipped
    assert calls == [("node-a", docker.HELPER)]

    docker.set_helper_images()

    class BrokenRemote(Remote):
        def run_script(self, script: str, *args: str) -> str:
            raise RemoteError("no docker")

    with pytest.raises(NodeError, match="failed to build helper image"):
        ensure_helper(BrokenRemote("node-c"))


def test_large_running_migrate_uses_two_pass_online_precopy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass 1 runs while the service is still up; Pass 2 runs after stop with delete+checksum."""
    events: list[str] = []

    class FakeRsync:
        def source_epoch(self) -> int:
            return 1_700_000_000

        def sync(
            self,
            *,
            delete: bool = False,
            whole_file: bool = False,
            checksum_since: int | None = None,
            on_progress: Any = None,
        ) -> int:
            if on_progress:
                on_progress(500 * 1024**2)
            events.append(f"sync(whole={whole_file},delete={delete},since={checksum_since})")
            return 500 * 1024**2

    @contextmanager
    def fake_open(*args: Any, **kwargs: Any) -> Iterator[FakeRsync]:
        yield FakeRsync()

    monkeypatch.setattr("labctl.apply.open_direct_rsync", fake_open)

    class RecordingNode(FakeNode):
        def compose(self, home: str, stack: Any, *args: str, **kwargs: Any) -> None:
            events.append(f"compose {' '.join(args)}")
            super().compose(home, stack, *args, **kwargs)

    source_node, target_node = RecordingNode(), RecordingNode()
    source_node.remote = Remote("cirdan")  # type: ignore[attr-defined]
    target_node.remote = Remote("aragorn")  # type: ignore[attr-defined]
    nodes = Nodes(cirdan=source_node, aragorn=target_node)

    source_work = work(tmp_path, node="cirdan", services=(), archive=HEIMDALL.archive)
    target_work = work(tmp_path, node="aragorn", services=("heimdall",), archive=())
    executor = Executor(
        lambda _: None,
        wait=5,
        when=datetime(2026, 10, 31, 9, 0),
        sizes={("cirdan", "heimdall"): transfer.PRECOPY_THRESHOLD},
    )
    executor.run(nodes, [target_work, source_work], Plan(operations=(HEIMDALL,)))  # type: ignore[arg-type]

    # Pass 1 happened BEFORE stopping heimdall; Pass 2 delta + targeted checksum happened AFTER!
    assert events[:3] == [
        "sync(whole=True,delete=False,since=None)",
        "compose stop heimdall",
        "sync(whole=False,delete=True,since=1699999998)",
    ]


@needs_docker
def test_real_docker_helper_build_and_hashed_tar_transfer(tmp_path: Path) -> None:
    """End-to-end with real Docker: build embedded Alpine helper, stream tar, verify SHA-256."""
    local = Remote("local", local=True)
    reset_ensured_helpers()
    ensure_helper(local)

    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "app" / "sub dir").mkdir(parents=True)
    (src / "app" / "config.ini").write_text("hello world\n")
    (src / "app" / "sub dir" / "data with spaces.bin").write_bytes(b"\x00\xff" * 4096)
    (src / "app" / "link").symlink_to("config.ini")
    dst.mkdir()

    seen: list[int] = []
    result = transfer.transfer_data(
        local,
        str(src),
        ["app"],
        local,
        str(dst),
        "staged",
        on_progress=seen.append,
        allow_direct=False,
    )
    assert result.mode == "relay-tar"
    assert len(result.sha256) == 64
    assert result.bytes_transferred > 0 and seen and seen[-1] == result.bytes_transferred
    assert (dst / "staged" / "app" / "config.ini").read_text() == "hello world\n"
    assert (dst / "staged" / "app" / "sub dir" / "data with spaces.bin").read_bytes() == (
        b"\x00\xff" * 4096
    )
    assert (dst / "staged" / "app" / "link").is_symlink()


@needs_docker
def test_real_docker_seed_from_archive_picks_newest_non_failed_and_preserves_resumed(
    tmp_path: Path,
) -> None:
    """seed_from_archive clones the newest non-failed archive into staging without clobbering."""
    from labctl.node import Node

    local = Remote("local", local=True)
    reset_ensured_helpers()
    ensure_helper(local)

    appdata = tmp_path / "appdata"
    arch = appdata / ".labctl" / "archive"
    (arch / "plexms-20261101-090000").mkdir(parents=True)
    (arch / "plexms-20261101-090000" / "db.txt").write_text("old\n")
    (arch / "plexms-20261201-100000").mkdir(parents=True)
    (arch / "plexms-20261201-100000" / "db.txt").write_text("newest\n")
    (arch / "plexms-failed-20261205-110000").mkdir(parents=True)
    (arch / "plexms-failed-20261205-110000" / "db.txt").write_text("failed\n")

    node = Node(local)
    staging = ".labctl/incoming/sync-test"
    seeded = node.seed_from_archive(str(appdata), staging, [("plexms", "plexms")])
    assert seeded == {"plexms": "plexms-20261201-100000"}
    assert (appdata / staging / "plexms" / "db.txt").read_text() == "newest\n"

    # Re-running does not overwrite an existing resumed staging directory.
    (appdata / staging / "plexms" / "db.txt").write_text("resumed\n")
    assert node.seed_from_archive(str(appdata), staging, [("plexms", "plexms")]) == {}
    assert (appdata / staging / "plexms" / "db.txt").read_text() == "resumed\n"
