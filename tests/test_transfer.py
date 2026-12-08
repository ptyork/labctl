"""Fast transfers: embedded Alpine helper build, stream SHA-256, live progress, two-pass rsync."""

from __future__ import annotations

import os
import subprocess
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
from labctl.node import ArchiveReuse, NodeError, ensure_helper, reset_ensured_helpers
from labctl.planner import Plan
from labctl.progress import BAR_WIDTH, Progress, ProgressBar, format_elapsed, render_bar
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


def test_parse_rsync_progress_and_bars() -> None:
    p0 = transfer.TransferProgress(bytes_total=1000 * 1024**2)
    # flist2 scanning phase -> finishes at "files to consider" -> @@CHK@@ advances progress
    p1 = transfer.parse_rsync_progress("  142,000 files...", p0)
    assert p1 is not None and p1.phase == "scanning" and p1.files_total == 142_000
    scan_bars = transfer.make_transfer_bars(p1, 2.0, "direct")
    assert [b.name for b in scan_bars] == ["files"]
    assert scan_bars[0].fraction is None and "142k entries found (direct)" in scan_bars[0].text

    p1_done = transfer.parse_rsync_progress("230,000 files to consider", p1)
    assert p1_done is not None and p1_done.phase == "syncing" and p1_done.files_total == 230_000
    p1_chk = transfer.parse_rsync_progress("@@CHK@@ 115000", p1_done)
    assert p1_chk is not None and p1_chk.files_done == 115_000 and p1_chk.phase == "syncing"
    chk_bars = transfer.make_transfer_bars(p1_chk, 10.0, "direct")
    assert [b.name for b in chk_bars] == ["files", "time"]
    assert chk_bars[0].fraction == pytest.approx(0.5)
    assert "~10s remaining" in chk_bars[1].text

    # 0 B delta check shows files + time bars (no useless 0 B data bar)
    p2 = transfer.parse_rsync_progress(
        "              0B   0%    0.00kB/s    0:00:00 (xfr#0, to-chk=115000/230000)", p1
    )
    assert p2 is not None and p2.bytes_done == 0 and p2.files_done == 115_000
    delta_bars = transfer.make_transfer_bars(p2, 10.0, "direct")
    assert [b.name for b in delta_bars] == ["files", "time"]
    assert delta_bars[0].fraction == pytest.approx(0.5)
    assert "0 B changed" in delta_bars[0].text
    assert "~10s remaining" in delta_bars[1].text

    # Active transfer with full file list (to-chk) shows accurate data + files + time bars
    p3 = transfer.parse_rsync_progress(
        "    524,288,000B  50%   50.00MB/s    0:00:10 (xfr#1000, to-chk=1000/2000)", p0
    )
    assert p3 is not None and p3.bytes_done == 524_288_000 and p3.files_transferred == 1000
    assert not p3.incremental
    bars = transfer.make_transfer_bars(p3, 10.0, "direct")
    assert [b.name for b in bars] == ["data", "files", "time"]
    assert bars[0].fraction == pytest.approx(0.5)
    assert bars[1].fraction == pytest.approx(0.5)

    # Incremental recursion (ir-chk) avoids misleading near-100% file percentages
    p_inc = transfer.parse_rsync_progress(
        "    524,288,000B  50%   50.00MB/s    0:00:10 (xfr#1000, ir-chk=1000/41300)", p0
    )
    assert p_inc is not None and p_inc.incremental
    inc_bars = transfer.make_transfer_bars(p_inc, 10.0, "direct")
    assert inc_bars[1].fraction is None
    assert "40.3k / 41.3k+ entries" in inc_bars[1].text

    # Archive reuse / delta with unknown bytes_total uses file progress for time ETA
    p_reuse = transfer.TransferProgress(
        bytes_done=10 * 1024**2, bytes_total=None, files_done=50_000, files_total=100_000
    )
    reuse_bars = transfer.make_transfer_bars(p_reuse, 10.0, "direct")
    assert [b.name for b in reuse_bars] == ["data", "files", "time"]
    assert reuse_bars[0].fraction is None
    assert reuse_bars[2].fraction == pytest.approx(0.5)

    # Parallel clone bars
    assert transfer.make_clone_bars(0, 0, 0.5)[0].status == "scanning"
    clone_bars = transfer.make_clone_bars(115_000, 230_000, 10.0)
    assert [b.name for b in clone_bars] == ["files", "time"]
    assert "115k / 230k files restored (reflink)" in clone_bars[0].text


def test_progress_bar_rendering_and_vertical_layout() -> None:
    bar = render_bar(0.37)
    assert len(bar.plain) == BAR_WIDTH + 2
    assert bar.plain.startswith("[") and bar.plain.endswith("]")
    assert "37%" in bar.plain

    indet = render_bar(None, status="scanning")
    assert len(indet.plain) == BAR_WIDTH + 2
    assert "scanning" in indet.plain

    assert format_elapsed(14.9) == "14s"
    assert format_elapsed(125) == "2m 05s"
    assert format_elapsed(3840) == "1h 04m"

    seen: list[str] = []
    prog = Progress(seen.append)
    prog.info("bench", "reusing archive via rsync --copy-dest (plexms)")
    with prog.step("bench", "pre-copy plex (samwise → bench)") as step:
        step.set_bars(ProgressBar("data", 0.5, "1.0 GB / 2.0 GB"))
        step.result = "1.0 GB (direct)"
    assert any("reusing archive" in s for s in seen)
    assert any("pre-copy plex (samwise → bench): 1.0 GB (direct)" in s for s in seen)
    rendered = prog.lines["bench"].render()
    assert len(rendered.renderables) == 3  # node header, info line, done step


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
            online: bool = False,
            bytes_total: int | None = None,
            on_progress: Any = None,
        ) -> transfer.SyncResult:
            if on_progress:
                on_progress(
                    transfer.TransferProgress(
                        bytes_done=500 * 1024**2,
                        bytes_total=bytes_total,
                        files_done=100,
                        files_total=100,
                        files_transferred=100,
                    )
                )
            assert online is whole_file  # only the pre-copy may lose files on the way
            events.append(
                f"sync(whole={whole_file},delete={delete},since={checksum_since},"
                f"total={bytes_total})"
            )
            return transfer.SyncResult(500 * 1024**2, files_checked=100, files_transferred=100)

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

    messages: list[str] = []
    source_work = work(tmp_path, node="cirdan", services=(), archive=HEIMDALL.archive)
    target_work = work(tmp_path, node="aragorn", services=("heimdall",), archive=())
    executor = Executor(
        messages.append,
        wait=5,
        when=datetime(2026, 10, 31, 9, 0),
        sizes={("cirdan", "heimdall"): transfer.PRECOPY_THRESHOLD},
    )
    executor.run(nodes, [target_work, source_work], Plan(operations=(HEIMDALL,)))  # type: ignore[arg-type]

    # Pass 1 happened BEFORE stopping heimdall; Pass 2 delta + targeted checksum happened AFTER!
    assert events[:3] == [
        f"sync(whole=True,delete=False,since=None,total={transfer.PRECOPY_THRESHOLD})",
        "compose stop heimdall",
        "sync(whole=False,delete=True,since=1699999998,total=None)",
    ]
    # All migration steps live in the dedicated migrate section in chronological order, and
    # downtime is reported in the final summary.
    mig_lines = [m for m in messages if "migrate heimdall (cirdan → aragorn):" in m]
    assert len(mig_lines) == 3
    assert "pre-copy: 500.0 MB / 100 files changed (direct)" in mig_lines[0]
    assert "stop heimdall on cirdan" in mig_lines[1]
    assert "final sync: 500.0 MB / 100 files changed (direct)" in mig_lines[2]
    assert any("heimdall: migrated cirdan → aragorn (downtime:" in m for m in messages)


@pytest.mark.parametrize("cow", [True, False])
def test_archive_reuse_clones_on_cow_and_skips_non_cow(
    cow: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CoW targets run parallel reflink clone; non-CoW targets skip archive reuse cleanly."""
    sync_calls: list[dict[str, Any]] = []
    messages: list[str] = []

    class FakeRsync:
        def source_epoch(self) -> int:
            return 1_700_000_000

        def sync(self, **kwargs: Any) -> transfer.SyncResult:
            sync_calls.append(kwargs)
            return transfer.SyncResult(0, files_checked=500, files_transferred=0)

    @contextmanager
    def fake_open(*args: Any, **kwargs: Any) -> Iterator[FakeRsync]:
        yield FakeRsync()

    monkeypatch.setattr("labctl.apply.open_direct_rsync", fake_open)
    source_node, target_node = FakeNode(), FakeNode()
    source_node.remote = Remote("cirdan")  # type: ignore[attr-defined]
    target_node.remote = Remote("aragorn")  # type: ignore[attr-defined]
    target_node.archive_reuse = ArchiveReuse(
        cow=cow,
        reused=(("heimdall", "heimdall", "heimdall-20261201-100000"),),
        skipped=(("oldapp", "oldapp-20261101-090000", "removed"),),
    )
    nodes = Nodes(cirdan=source_node, aragorn=target_node)
    source_work = work(tmp_path, node="cirdan", services=(), archive=HEIMDALL.archive)
    target_work = work(tmp_path, node="aragorn", services=("heimdall",), archive=())
    executor = Executor(
        messages.append,
        wait=5,
        when=datetime(2026, 10, 31, 9, 0),
        sizes={("cirdan", "heimdall"): transfer.PRECOPY_THRESHOLD},
    )
    executor.run(nodes, [target_work, source_work], Plan(operations=(HEIMDALL,)))  # type: ignore[arg-type]

    assert any(
        "skipping archive oldapp-20261101-090000 (removed, not migrated)" in m for m in messages
    )
    pass1 = sync_calls[0]
    if cow:
        assert any(c.startswith("clone ") for c in target_node.calls)
        assert pass1["delete"] is True
        assert pass1["bytes_total"] is None  # CoW restore: ETA tracks entry progress
        assert any("restore archive (heimdall): 10 files (reflink)" in m for m in messages)
    else:
        assert not any(c.startswith("clone ") for c in target_node.calls)
        assert pass1["delete"] is False
        assert pass1["bytes_total"] == transfer.PRECOPY_THRESHOLD  # full network transfer
        assert any(
            "skipping archive reuse (heimdall): filesystem does not support CoW reflinks" in m
            for m in messages
        )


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
def test_real_docker_archive_reuse_and_parallel_clone(tmp_path: Path) -> None:
    """inspect_archive_reuse only reuses reason=='migrated' archives, skips 'removed', ignores
    '-failed-', and clone_archive_parallel copies with live progress without clobbering."""
    import json

    from labctl.node import Node

    local = Remote("local", local=True)
    reset_ensured_helpers()
    ensure_helper(local)

    appdata = tmp_path / "appdata"
    arch = appdata / ".labctl" / "archive"
    # Older migrated archive
    (arch / "plexms-20261101-090000").mkdir(parents=True)
    (arch / "plexms-20261101-090000" / "db.txt").write_text("old\n")
    (arch / "plexms-20261101-090000.labctl.json").write_text(json.dumps({"reason": "migrated"}))
    # Newest migrated archive (with nested dir + space + symlink)
    (arch / "plexms-20261201-100000" / "sub dir").mkdir(parents=True)
    (arch / "plexms-20261201-100000" / "db.txt").write_text("newest\n")
    (arch / "plexms-20261201-100000" / "sub dir" / "a b.txt").write_text("nested\n")
    (arch / "plexms-20261201-100000" / "link").symlink_to("db.txt")
    (arch / "plexms-20261201-100000.labctl.json").write_text(json.dumps({"reason": "migrated"}))
    # Failed archive (must be ignored)
    (arch / "plexms-failed-20261205-110000").mkdir(parents=True)
    (arch / "plexms-failed-20261205-110000" / "db.txt").write_text("failed\n")
    # Removed archive (must be skipped, never reused)
    (arch / "lidarr-20261202-100000").mkdir(parents=True)
    (arch / "lidarr-20261202-100000" / "cfg.xml").write_text("retired\n")
    (arch / "lidarr-20261202-100000.labctl.json").write_text(json.dumps({"reason": "removed"}))

    node = Node(local)
    staging = ".labctl/incoming/sync-test"
    try:
        reuse = node.inspect_archive_reuse(
            str(appdata), staging, [("plexms", "plexms"), ("lidarr", "lidarr")]
        )
        assert reuse.reused == (("plexms", "plexms", "plexms-20261201-100000"),)
        assert reuse.skipped == (("lidarr", "lidarr-20261202-100000", "removed"),)
        assert reuse.resumed == ()

        progress: list[tuple[int, int]] = []
        cloned = node.clone_archive_parallel(
            str(appdata),
            staging,
            [("plexms", "plexms-20261201-100000")],
            on_progress=lambda d, t: progress.append((d, t)),
        )
        assert cloned == 3
        assert progress and progress[0] == (0, 3) and progress[-1] == (3, 3)
        assert (appdata / staging / "plexms" / "db.txt").read_text() == "newest\n"
        assert (appdata / staging / "plexms" / "sub dir" / "a b.txt").read_text() == "nested\n"
        assert (appdata / staging / "plexms" / "link").is_symlink()
        # Original archive is completely untouched.
        assert (arch / "plexms-20261201-100000" / "db.txt").read_text() == "newest\n"

        # Re-inspecting detects existing staged dir as resumed and does not re-reuse it.
        reuse2 = node.inspect_archive_reuse(
            str(appdata), staging, [("plexms", "plexms"), ("lidarr", "lidarr")]
        )
        assert reuse2.reused == ()
        assert reuse2.resumed == ("plexms",)
        assert reuse2.skipped == (("lidarr", "lidarr-20261202-100000", "removed"),)
    finally:
        node.remove(str(appdata / ".labctl" / "incoming"))


@pytest.mark.parametrize("before", ["ssh-ed25519 AAAA me", "ssh-ed25519 AAAA me\n", ""])
def test_the_temporary_key_leaves_the_users_keys_alone(before: str, tmp_path: Path) -> None:
    keys = tmp_path / ".ssh" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text(before)

    def sh(script: str, *args: str, path: str = os.environ["PATH"]) -> str:
        env = {"HOME": str(tmp_path), "PATH": path}
        command = ["sh", "-c", script, "sh", *args]
        return subprocess.run(command, env=env, capture_output=True, text=True).stdout.strip()

    wrapper = sh(transfer._INSTALL_TARGET_KEY, "marker-1", "ssh-ed25519 BBBB", "exit 0")
    lines = keys.read_text().splitlines()
    assert lines[:-1] == before.splitlines() and lines[-1].endswith("BBBB marker-1")

    # A grep that could not write everything: the file stays as it is.
    broken = tmp_path / "bin"
    broken.mkdir()
    (broken / "grep").write_text("#!/bin/sh\nexit 2\n")
    (broken / "grep").chmod(0o755)
    sh(transfer._CLEANUP_TARGET_KEY, "marker-1", "", path=f"{broken}:{os.environ['PATH']}")
    assert keys.read_text().splitlines() == lines

    sh(transfer._CLEANUP_TARGET_KEY, "marker-1", wrapper)
    assert keys.read_text().splitlines() == before.splitlines()
    assert [path.name for path in keys.parent.iterdir()] == ["authorized_keys"]


def test_an_error_during_a_direct_transfer_is_the_one_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken(Remote):
        def run_script(self, script: str, *args: str) -> str:
            raise RemoteError("unreachable")

    with (
        pytest.raises(RemoteError, match="No space left on device"),
        transfer.open_direct_session(Broken("a"), Broken("b"), "/srv", "x", "rsync") as session,
    ):
        assert session is None
        raise RemoteError("No space left on device")


def test_files_that_vanish_fail_only_the_final_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    popen = subprocess.Popen

    def vanished(command: Any, **kwargs: Any) -> Any:
        return popen(["sh", "-c", "cat > /dev/null; exit 24"], **kwargs)

    session = transfer.DirectSession(Remote("a"), Remote("b"), "/tmp/x", "b", 22, "u", "x")
    channel = transfer.DirectRsync(session, "/srv", ())
    monkeypatch.setattr(subprocess, "Popen", vanished)
    channel.sync(online=True)
    with pytest.raises(RemoteError, match="failed"):
        channel.sync()
