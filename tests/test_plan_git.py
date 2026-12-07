"""plan and apply against the config repo: what is planned (working tree or a commit), commits."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from conftest import MakeRepo, git

from labctl import collect as collect_module
from labctl import git_sync, planning, rollout
from labctl.apply import ApplyError
from labctl.bundle import Desired
from labctl.cli import cli, render
from labctl.cli.commands import plan as plan_module
from labctl.collect import collect
from labctl.envfile import CompiledEnv
from labctl.git_sync import CaughtUp
from labctl.repo import ConfigRepo, RepoError
from labctl.settings import LAB_CONFIG_ENV, Secrets, Settings
from labctl.state import NodeState, Scope, Service

FILES = {"nodes/cirdan/docker-compose.yml": "services: {}\n", "nodes/cirdan/node.env": "A=1\n"}


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_repo: MakeRepo) -> Path:
    root = tmp_path / "docker"
    make_repo(root, FILES)
    monkeypatch.setenv(LAB_CONFIG_ENV, str(root))
    monkeypatch.setenv("LABCTL_CONFIG_FILE", str(tmp_path / "config" / "labctl.toml"))
    return root


@pytest.fixture
def planned(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The rev each collect was asked for; collect itself stops the command there."""
    revs: list[str | None] = []

    def stop(*args: Any, **kwargs: Any) -> Iterator[None]:
        revs.append(args[5])
        raise RepoError("stopped here")

    monkeypatch.setattr(plan_module, "collect", stop)
    return revs


def run(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(cli.main, list(args))
    return result.exit_code, result.output


def test_nothing_is_committed_before_it_is_applied(root: Path, planned: list[str | None]) -> None:
    (root / "nodes/cirdan/docker-compose.yml").write_text("services: {x: {image: y}}\n")
    (root / "new.yml").write_text("x\n")
    head = git(root, "rev-parse", "HEAD")

    # plan takes the working tree as it is
    code, output = run("plan", "cirdan")
    assert planned == [None] and "stopped here" in output

    # apply plans a snapshot of it (a tree, no commit); here it stops before applying
    run("apply", "cirdan")
    assert planned[1] == ConfigRepo.open(root).snapshot()
    assert git(root, "rev-parse", "HEAD") == head
    assert len(git(root, "status", "--porcelain").splitlines()) == 2


def test_answers_given_at_a_prompt_are_never_committed(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = ConfigRepo.open(root)
    settings = Settings(lab_config=root, config_dir=tmp_path / "config")

    def resolve(s: Settings, node: str, secrets: Secrets, work: Path, *rest: Any) -> Desired:
        with (root / "nodes" / node / "node.env").open("a") as env:  # as resolve_desired does
            env.write("TZ=UTC\n")
        values = {"DEPLOY_DIR": "/srv", "APPDATA_DIR": "/srv/a"}
        env = CompiledEnv(values=values, new_node_vars={"TZ": "UTC"})
        return Desired(node, work, env, {}, NodeState.of(node), {})

    monkeypatch.setattr(collect_module, "resolve_desired", resolve)
    not_read = Scope(frozenset({"cirdan"}))
    before = repo.snapshot()
    with collect(settings, not_read, Secrets(), None, repo, before) as result:
        assert result.tree == repo.snapshot() != before  # apply goes on with the answer in it
    with collect(settings, not_read, Secrets(), None, repo) as result:
        assert result.tree is None  # plan: the working tree
    assert git(root, "rev-list", "--count", "HEAD") == "1"
    assert git(root, "status", "--porcelain") == "M nodes/cirdan/node.env"


def test_apply_stops_when_the_lab_config_changed_since_the_plan(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locks: list[str] = []
    monkeypatch.setattr(rollout, "lock", lambda remote, owner: locks.append(remote.host))
    monkeypatch.setattr(rollout, "unlock", lambda remote: locks.remove(remote.host))
    repo = ConfigRepo.open(root)
    settings = Settings(lab_config=root, config_dir=tmp_path / "config")
    options = planning.Options((), False, (), False)

    def apply(tree: str, base: str) -> None:
        planned = planning.Planned(tree=tree, base=base, options=options)
        rollout.roll_out(settings, Scope(), Secrets(), planned, ["cirdan"], 5, repo)

    with pytest.raises(ApplyError, match="HEAD moved from 0000000 to"):
        apply(repo.snapshot(), "0" * 40)
    (root / "new.yml").write_text("x\n")  # edited after the plan
    with pytest.raises(ApplyError, match="The lab config changed since the plan"):
        apply(repo.tree_of("HEAD"), repo.head())
    assert locks == []  # unlocked again


def test_apply_stops_when_under_lock_plan_is_blocked_and_unlocks_best_effort(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    from labctl.remote import RemoteError

    locks: list[str] = []
    monkeypatch.setattr(rollout, "lock", lambda remote, owner: locks.append(remote.host))

    def flaky_unlock(remote: Any) -> None:
        locks.remove(remote.host)
        if remote.host == "cirdan":
            raise RemoteError("cirdan: unreachable")

    monkeypatch.setattr(rollout, "unlock", flaky_unlock)
    monkeypatch.setattr(
        rollout, "collect", lambda *args, **kwargs: nullcontext(type("C", (), {"errors": []})())
    )
    repo = ConfigRepo.open(root)
    settings = Settings(lab_config=root, config_dir=tmp_path / "config")
    options = planning.Options((), False, (), False)
    tree, base = repo.snapshot(), repo.head()
    planned = planning.Planned(tree=tree, base=base, options=options, works=())
    blocked = planning.Planned(
        tree=tree, base=base, options=options, works=(), reasons=("1 check failed",)
    )
    monkeypatch.setattr(rollout, "make_planned", lambda again, opts, **kw: blocked)

    said: list[str] = []
    with pytest.raises(ApplyError, match="Cannot apply under the lock \\(1 check failed\\)"):
        rollout.roll_out(
            settings, Scope(), Secrets(), planned, ["cirdan", "frodo"], 5, repo, say=said.append
        )
    assert locks == []  # frodo still unlocked even though cirdan failed to unlock
    assert any("could not unlock" in line for line in said)


def test_apply_keeps_locks_on_interrupted_rollback_and_unlocks_on_clean_interrupt(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    from labctl.apply import RollbackFailed

    locks: list[str] = []
    monkeypatch.setattr(rollout, "lock", lambda remote, owner: locks.append(remote.host))
    monkeypatch.setattr(rollout, "unlock", lambda remote: locks.remove(remote.host))
    monkeypatch.setattr(
        rollout, "collect", lambda *args, **kwargs: nullcontext(type("C", (), {"errors": []})())
    )
    repo = ConfigRepo.open(root)
    settings = Settings(lab_config=root, config_dir=tmp_path / "config")
    options = planning.Options((), False, (), False)
    tree, base = repo.snapshot(), repo.head()
    planned = planning.Planned(tree=tree, base=base, options=options, works=())
    monkeypatch.setattr(rollout, "make_planned", lambda again, opts, **kw: planned)

    # Clean rollback on KeyboardInterrupt -> unlocks and raises ApplyError
    class CleanInterruptExecutor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.rolled_back = False

        def run(self, *args: Any, **kwargs: Any) -> None:
            self.rolled_back = True
            raise KeyboardInterrupt()

    monkeypatch.setattr(rollout, "Executor", CleanInterruptExecutor)
    with pytest.raises(
        ApplyError, match=r"Not applied \(interrupted\): everything was rolled back"
    ):
        rollout.roll_out(settings, Scope(), Secrets(), planned, ["cirdan"], 5, repo)
    assert locks == []

    # Interrupted rollback -> RollbackFailed keeps locks
    class StuckExecutor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.rolled_back = False

        def run(self, *args: Any, **kwargs: Any) -> None:
            raise RollbackFailed("rollback was interrupted; the locks stay in place")

    monkeypatch.setattr(rollout, "Executor", StuckExecutor)
    with pytest.raises(RollbackFailed, match="locks stay in place"):
        rollout.roll_out(settings, Scope(), Secrets(), planned, ["cirdan"], 5, repo)
    assert locks == ["cirdan"]


def test_once_applied_the_snapshot_is_committed_and_the_branch_moves(root: Path) -> None:
    repo = ConfigRepo.open(root)
    head = repo.head()
    (root / "new.yml").write_text("x\n")
    tree = repo.snapshot()
    asked: list[str] = []

    def message() -> str:
        asked.append("asked")
        return "add new.yml"

    assert git_sync.commit_applied(repo, repo.tree_of(head), head, message) == head  # nothing new
    assert asked == []
    said: list[str] = []
    made = git_sync.commit_applied(repo, tree, head, message, said.append)
    assert said == ["All nodes successfully applied. Committing changes."]
    assert repo.head() == head  # a commit, no branch moved yet
    assert repo.advance(made, head)
    assert git(root, "log", "-1", "--format=%s") == "add new.yml"
    assert repo.subjects(f"{made}^!") == ["add new.yml"]  # what the committed line shows
    assert git(root, "status", "--porcelain") == ""  # the index follows; the file is committed


def test_what_became_of_the_commit_is_returned_and_worded(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = ConfigRepo.open(root)
    head = repo.head()
    (root / "new.yml").write_text("x\n")
    made = git_sync.commit_applied(repo, repo.snapshot(), head, lambda: "add new.yml\n\nbody")
    advanced = repo.advance(made, head)

    published = git_sync.publish_applied(repo, made, "20261112-120000", [], advanced, True)
    assert published == git_sync.Published(made, committed=True, subject="add new.yml")
    render.render_applied(rollout.Applied(published, "main"), root)
    assert f'Committed {made[:7]} "add new.yml"; no remote' in capsys.readouterr().out

    # Nothing changed since: the commit planned on, and the branch moved meanwhile
    published = git_sync.publish_applied(repo, made, "20261112-120001", [], False, False)
    assert not published.committed and published.subject == ""
    render.render_applied(rollout.Applied(published, "main", advanced=False), root)
    output = capsys.readouterr().out
    assert "main moved during the apply" in output and f"Nothing to commit ({made[:7]})" in output


def test_remote_storage_newly_shared_between_nodes_is_pointed_out() -> None:
    nas = (("media", "nfs 10.0.0.5:/export"),)
    plex, tautulli = Service("plex", remote=nas), Service("tautulli", remote=nas)
    before = {"frodo": NodeState.of("frodo", plex), "bilbo": NodeState.of("bilbo")}
    after = {"frodo": NodeState.of("frodo", plex), "bilbo": NodeState.of("bilbo", tautulli)}
    (note,) = planning.remote_sharing(after, before)
    assert note.startswith("nfs 10.0.0.5:/export is mounted on 2 nodes: bilbo (tautulli); frodo")
    # Already shared before this plan: nothing new to say.
    assert planning.remote_sharing(after, after) == []


@pytest.fixture
def behind(root: Path, tmp_path: Path) -> Path:
    """The lab config one commit behind its upstream (someone else pushed)."""
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(root, "push", "-q", "-u", "origin", "main")
    git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), "other")
    other = tmp_path / "other"
    for key, value in (("user.name", "Other"), ("user.email", "o@example.com")):
        git(other, "config", key, value)
    (other / "theirs.yml").write_text("t\n")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "theirs")
    git(other, "push", "-q")
    return root


def test_ff_fast_forwards_before_planning(behind: Path, planned: list[str | None]) -> None:
    code, output = run("plan", "cirdan", "--ff")
    assert "fast-forwarded main to origin/main (1 commit)" in output
    assert git(behind, "log", "-1", "--format=%s") == "theirs"


def test_behind_without_ff_plan_goes_on_and_apply_stops(
    behind: Path, planned: list[str | None]
) -> None:
    code, output = run("plan", "cirdan")  # no terminal: as it is, with the notice
    assert planned == [None] and git(behind, "log", "-1", "--format=%s") == "first"
    code, output = run("apply", "cirdan", "--yes")  # --yes does not fast-forward
    assert code == 1 and planned == [None]
    assert "1 commit behind origin/main" in output and "--ff" in output
    assert f"git -C {behind} pull --ff-only" in output


def test_in_a_terminal_the_fast_forward_is_offered(
    behind: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = ConfigRepo.open(behind)
    repo.fetch()
    asked: list[tuple[str, str]] = []

    def answer(reply: bool) -> Callable[[str, str], bool]:
        return lambda question, commits: asked.append((question, commits)) or reply

    # plan as it is: goes on behind, asked first
    assert git_sync.catch_up(repo, False, applying=True, ask=answer(False)) == CaughtUp()
    assert git(behind, "log", "-1", "--format=%s") == "first"
    assert asked == [("main is 1 commit behind origin/main. Fast-forward first?", "theirs")]
    done = git_sync.catch_up(repo, False, applying=True, ask=answer(True))
    assert done.forwarded == "fast-forwarded main to origin/main (1 commit)"
    assert git(behind, "log", "-1", "--format=%s") == "theirs"


#############################################################################
# Which nodes, and plan's exit code (as tofu's)
#############################################################################


@pytest.fixture
def scopes(monkeypatch: pytest.MonkeyPatch) -> list[Scope]:
    """The scope each collect was asked for; collect itself stops the command there."""
    found: list[Scope] = []

    def stop(*args: Any, **kwargs: Any) -> Iterator[None]:
        found.append(args[1])
        raise RepoError("stopped here")

    monkeypatch.setattr(plan_module, "collect", stop)
    return found


def test_plan_with_no_node_named_plans_all(root: Path, scopes: list[Scope]) -> None:
    run("plan")
    run("plan", "all")
    assert scopes == [Scope(), Scope()]


def test_apply_still_needs_its_nodes_named(root: Path, scopes: list[Scope]) -> None:
    code, output = run("apply")
    assert code == 1 and "Name the nodes, or 'all'" in output and scopes == []


@pytest.mark.parametrize(
    ("works", "reasons", "flag", "expected"),
    [
        ((), [], True, 0),  # nothing to change
        (("work",), [], True, 2),  # something to change
        (("work",), [], False, 0),  # without the flag, changes exit 0 as before
        (("work",), ["problems above"], True, 1),  # blocked
    ],
)
def test_detailed_exitcode(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    works: tuple[Any, ...],
    reasons: list[str],
    flag: bool,
    expected: int,
) -> None:
    @contextmanager
    def collected(*args: Any, **kwargs: Any) -> Iterator[None]:
        yield None

    planned = plan_module.Planned(reasons=tuple(reasons), works=works)
    monkeypatch.setattr(plan_module, "collect", collected)
    monkeypatch.setattr(plan_module, "_plan_and_render", lambda *args, **kwargs: planned)
    code, output = run("plan", *(["--detailed-exitcode"] if flag else []))
    assert code == expected, output


def test_partial_snapshot_leaves_other_nodes_uncommitted(
    tmp_path: Path, make_repo: MakeRepo
) -> None:
    repo = make_repo(
        tmp_path / "lab",
        {
            "apps/web.yml": "services: {}\n",
            "nodes/_shared/common.env": "TZ=UTC\n",
            "nodes/bill/docker-compose.yml": "services: {}\n",
            "nodes/samwise/docker-compose.yml": "services: {}\n",
            "nodes/old/docker-compose.yml": "services: {}\n",
        },
    )
    head = repo.head()
    # Changes across scoped node (bill), shared files, and out-of-scope nodes (samwise, old, new).
    (repo.root / "nodes/bill/docker-compose.yml").write_text("services: {a: {image: nginx}}\n")
    (repo.root / "apps/web.yml").write_text("services: {w: {image: nginx}}\n")
    (repo.root / "nodes/samwise/docker-compose.yml").write_text("services: {wip: {image: bad}}\n")
    (repo.root / "nodes/samwise/scratch.yml").write_text("wip\n")
    (repo.root / "nodes/old/docker-compose.yml").unlink()
    (repo.root / "nodes/old").rmdir()
    (repo.root / "nodes/newbox").mkdir()
    (repo.root / "nodes/newbox/docker-compose.yml").write_text("services: {}\n")

    partial = repo.snapshot(Scope.build({"bill", "samwise", "old"}, ["bill"]))
    changed = set(repo.changed_paths(head, partial))
    assert changed == {"apps/web.yml", "nodes/bill/docker-compose.yml"}

    commit = repo.commit_tree(partial, head, "apply bill")
    assert repo.advance(commit, head)
    # Out-of-scope changes stay untouched in the working tree as uncommitted WIP.
    status = git(repo.root, "status", "--porcelain")
    assert "nodes/bill/" not in status and "apps/web.yml" not in status
    assert "nodes/samwise/docker-compose.yml" in status
    assert "nodes/samwise/scratch.yml" in status
    assert "nodes/old/docker-compose.yml" in status
    assert "nodes/newbox/" in status


def test_publish_applied_with_push_false_skips_remote_push(
    behind: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = ConfigRepo.open(behind)
    head = repo.head()
    (behind / "local.yml").write_text("x\n")
    made = git_sync.commit_applied(repo, repo.snapshot(), head, lambda: "local test")
    advanced = repo.advance(made, head)
    published = git_sync.publish_applied(
        repo, made, "20261112-120000", [], advanced, True, push=False
    )
    assert published.push_skipped and published.remote is None and not published.push_error
    # Remote still does not have the commit.
    assert git(behind, "rev-parse", "origin/main") != made
    render.render_applied(rollout.Applied(published, "main"), behind)
    assert "(not pushed; --no-push)" in capsys.readouterr().out


def test_executor_uses_utc_timestamps() -> None:
    from datetime import UTC

    from labctl.apply import Executor

    ex = Executor(lambda _: None)
    assert ex.when.tzinfo is UTC
