from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console

from labctl.bundle import Desired
from labctl.checks import Finding, Level
from labctl.cli import render
from labctl.collect import Collected, NodeView, OnNode
from labctl.envfile import CompiledEnv
from labctl.git_sync import Published
from labctl.planner import Migrate, NotNamed, Plan, Update
from labctl.rollout import Applied
from labctl.state import NodeState, Scope, Service, Stack
from labctl.validate import Checked

ENV = CompiledEnv(values={"DEPLOY_DIR": "/srv/docker", "APPDATA_DIR": "/srv/appdata"})


@pytest.fixture
def shown(monkeypatch: pytest.MonkeyPatch) -> Console:
    out = Console(record=True, width=100, highlight=False)
    monkeypatch.setattr(render, "console", out)
    return out


def test_nodes_included_and_skipped(shown: Console) -> None:
    state = NodeState.of("bilbo")
    collected = Collected.of(
        {n: Desired(n, Path(), ENV, {}, state, {}) for n in ("bilbo", "cirdan", "frodo")}
    )
    collected.scope = Scope.build({"bilbo", "cirdan", "frodo"}, ["frodo", "bilbo"])
    render.render_nodes(collected)
    assert shown.export_text() == "Nodes included:  bilbo, frodo\nNodes skipped:   cirdan\n"


def test_file_operations_per_node(shown: Console) -> None:
    state = NodeState.of("bilbo")
    wanted = {"apps/a.yml": "1", "apps/b.yml": "2", ".env": "new", "docker-compose.yml": "x"}
    on_node = OnNode(
        None,
        {".env": "old", "docker-compose.yml": "x", "up.sh": "u"},
        names={".env": "file", "docker-compose.yml": "file", "up.sh": "file"},
    )
    bilbo = NodeView(Desired("bilbo", Path(), ENV, {}, state, wanted), state, on_node=on_node)
    collected = Collected({"bilbo": bilbo}, Scope.build({"bilbo"}, ["bilbo"]))
    assert render.render_files(collected, collected.scope, verbose=False) == 1
    assert shown.export_text() == (
        "\nFile operations on bilbo\n"
        "  - Add:     apps/ (2 files)\n"
        "  - Update:  .env\n"
        "  - Archive: up.sh\n"
    )


def test_stacks_list_what_changes_under_the_stack_it_ends_up_in(shown: Console) -> None:
    old, new = Stack("docker", ("docker-compose.yml",)), Stack("homelab-bilbo", ("c.yml",))
    before = NodeState.of("bilbo", Service("npm", stack="docker", config='{"a":1}'), stacks=[old])
    after = NodeState.of(
        "bilbo", Service("npm", stack="homelab-bilbo", config='{"a":1}'), stacks=[new]
    )
    bilbo = NodeView(Desired("bilbo", Path(), ENV, {}, after, {}), before)
    collected = Collected({"bilbo": bilbo}, Scope.build({"bilbo"}, ["bilbo"]))
    plan = Plan(operations=(Update("homelab-bilbo/npm", "bilbo", old_service="docker/npm"),))
    render.render_stacks(plan, collected, render.Runtime(), set(), {}, verbose=False)
    assert shown.export_text() == (
        "\nStacks\n"
        "  - bilbo/docker (remove)\n"
        "  - bilbo/homelab-bilbo (add)\n"
        "    * update:  npm (move from bilbo/docker)\n"
    )


def test_stacks_show_down_stacks_and_missing_services_with_no_changes(shown: Console) -> None:
    from labctl.runtime import Runtime, StackRun

    state = NodeState.of(
        "samwise",
        Service("plex", stack="gone"),
        Service("sonarr", stack="gone"),
        Service("dozzle", stack="stopped"),
        Service("radarr", stack="partial"),
        Service("bazarr", stack="partial"),
        Service("prowlarr", stack="partial"),
        Service("ok", stack="healthy"),
        stacks=[
            Stack("gone", ("gone.yml",)),
            Stack("stopped", ("stopped.yml",)),
            Stack("partial", ("partial.yml",)),
            Stack("healthy", ("healthy.yml",)),
        ],
    )
    view = NodeView(Desired("samwise", Path(), ENV, {}, state, {}), state)
    collected = Collected({"samwise": view}, Scope.build({"samwise"}, ["samwise"]))
    runtime = Runtime(
        stacks=(
            StackRun("samwise", "gone", False, "down", 0, 0, missing=("plex", "sonarr")),
            StackRun("samwise", "stopped", False, "down", 0, 1),
            StackRun(
                "samwise",
                "partial",
                True,
                "up",
                1,
                2,
                stopped=(("bazarr", False, "exited with 1; restart: unless-stopped"),),
                missing=("prowlarr",),
            ),
            StackRun("samwise", "healthy", True, "up", 1, 1),
        )
    )
    render.render_stacks(Plan(), collected, runtime, set(), {}, verbose=False)
    assert shown.export_text() == (
        "\nStacks\n"
        "  - samwise/gone (down: no containers; 2 services missing)\n"
        "  - samwise/partial\n"
        "    * down:    bazarr (exited with 1)\n"
        "    * missing: prowlarr (no container)\n"
        "  - samwise/stopped (down: not running)\n"
    )


def test_stacks_distinguish_recreated_vs_untouched_missing_service_on_changing_node(
    shown: Console,
) -> None:
    from labctl.runtime import Runtime, StackRun

    state = NodeState.of(
        "cirdan",
        Service("plex", stack="media"),
        Service("sonarr", stack="media"),
        Service("dozzle", stack="tools"),
        Service("portainer", stack="tools"),
        stacks=[Stack("media", ("media.yml",)), Stack("tools", ("tools.yml",))],
    )
    view = NodeView(Desired("cirdan", Path(), ENV, {}, state, {}), state)
    collected = Collected({"cirdan": view}, Scope.build({"cirdan"}, ["cirdan"]))
    plan = Plan(operations=(Update("media/plex", "cirdan"),))
    runtime = Runtime(
        stacks=(
            StackRun("cirdan", "media", True, "up", 1, 1, missing=("sonarr",)),
            StackRun("cirdan", "tools", True, "up", 1, 1, missing=("portainer",)),
        )
    )
    render.render_stacks(plan, collected, runtime, {"cirdan"}, {}, verbose=False)
    assert shown.export_text() == (
        "\nStacks\n"
        "  - cirdan/media\n"
        "    * update:  plex\n"
        "    * starts:  sonarr (missing container)\n"
        "  - cirdan/tools\n"
        "    * missing: portainer (no container)\n"
    )


def test_a_migrate_with_a_node_not_named_says_what_to_do(shown: Console) -> None:
    plex = Migrate(("plexms",), "bilbo", "cirdan", ("plex",), ("plex",))
    render.render_problems((NotNamed(plex, "bilbo"),), {})
    assert (
        "plex moves bilbo → cirdan: name bilbo too, or start it fresh with --no-migrate plex"
        in (shown.export_text())
    )


def test_an_unread_node_not_named_is_one_line(shown: Console) -> None:
    state = NodeState.of("bilbo")
    collected = Collected.of(
        {n: Desired(n, Path(), ENV, {}, state, {}) for n in ("bilbo", "cirdan")}
    )
    collected.scope = Scope.build({"bilbo", "cirdan"}, ["cirdan"])
    collected.nodes["bilbo"].unread = "unreachable: Connection timed out"
    render.render_nodes(collected)
    assert shown.export_text().splitlines()[-1] == (
        "! bilbo not read (unreachable: Connection timed out): planned as of its last apply"
    )


def test_a_checked_node_is_one_line_or_its_errors(shown: Console) -> None:
    state = NodeState.of(
        "cirdan", Service("plex", stack="media"), stacks=[Stack("media", ("m.yml",))]
    )
    desired = Desired("cirdan", Path(), ENV, {"media": {}}, state, {})
    desired.not_stacks["notes.yml"] = "no services"
    render.render_checked(Checked("cirdan", desired))
    render.render_checked(Checked("frodo", None, ["frodo: TZ has no value"]))
    text = shown.export_text()
    assert "! " in text and "notes.yml" in text
    assert "✓ cirdan: 1 stack, 1 service\n" in text
    assert "✗ frodo: TZ has no value" in text and "✓ frodo" not in text


def test_what_became_of_the_commit_applied(shown: Console) -> None:
    root = Path("/lab")
    done = Published("c0ffee1234567", True, "Add plex", tagged=1, remote="origin")
    render.render_applied(Applied(done, "main"), root)
    assert shown.export_text() == '✓ Committed c0ffee1 "Add plex", tagged and pushed to origin\n'

    render.render_applied(Applied(Published("c0ffee1234567"), "main"), root)
    assert "✓ Nothing to commit (c0ffee1); no remote, so it stays in this clone" in (
        shown.export_text()
    )

    failed = Published(
        "c0ffee1234567", True, untagged=(("cirdan", "tag exists"),), remote="origin",
        push_error="rejected",
    )  # fmt: skip
    render.render_applied(Applied(failed, "main", advanced=False), root)
    text = shown.export_text()
    assert "main moved during the apply" in text and "git -C /lab merge c0ffee123456" in text
    assert "! cirdan: applied, not tagged: tag exists" in text
    assert "✓ Committed c0ffee1\n" in text and "! Not pushed (rejected)" in text


def test_checks_list_what_blocks_first(shown: Console) -> None:
    render.render_findings([])
    assert shown.export_text() == ""
    render.render_findings(
        [
            Finding(Level.WARN, "bilbo", "", "/media is missing"),
            Finding(Level.BLOCK, "cirdan", "plex", "plex already has data", flag="--replace-stale"),
        ]
    )
    lines = shown.export_text().splitlines()
    assert lines[1:] == [
        "Checks",
        "  ✗ cirdan: plex: plex already has data (needs --replace-stale)",
        "  ! bilbo: /media is missing",
    ]


def test_the_summary_counts_and_says_why_apply_is_blocked(shown: Console) -> None:
    render.render_summary(Plan(), 0, (), 0)
    assert shown.export_text().strip() == "no service changes, 0 unchanged"
    plan = Plan(operations=(Update("plex", "cirdan"), Update("sonarr", "cirdan")))
    render.render_summary(plan, 2, ("1 check failed",), 1)
    assert shown.export_text().strip() == (
        "2 update, 0 unchanged, files differ on 2 nodes, 1 in the way — blocked: 1 check failed"
    )


def test_rotated_secrets_stay_masked_in_diffs_and_prompts_hide_secrets(
    shown: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    from labctl.changes import HIDDEN, definition_changes
    from labctl.cli import menu, prompts
    from labctl.compose import canonical

    env = CompiledEnv(values={"DB_PASS": "new-secret"}, secret_keys=("DB_PASS",))
    state = NodeState.of("cirdan", Service("app", stack="main"), stacks=[Stack("main", ("c.yml",))])
    collected = Collected.of({"cirdan": Desired("cirdan", Path(), env, {"main": {}}, state, {})})
    collected.nodes["cirdan"].recorded_secrets = frozenset({"old-secret"})

    secrets = render._secrets(collected)
    lines = definition_changes(
        canonical({"environment": {"DATABASE_URL": "postgres://u:old-secret@db/app"}}),
        canonical({"environment": {"DATABASE_URL": "postgres://u:new-secret@db/app"}}),
        secrets=secrets,
    )
    assert lines == [
        f"environment: DATABASE_URL postgres://u:{HIDDEN}@db/app → postgres://u:{HIDDEN}@db/app"
    ]

    monkeypatch.setattr(prompts, "console", shown)
    monkeypatch.setattr(menu, "edit_text", lambda *args, **kwargs: "super-secret")
    assert prompts.prompt_value("cirdan", "DB_PASS", True, "") == "super-secret"
    secret_out = shown.export_text()
    assert "super-secret" not in secret_out
    assert "cirdan: DB_PASS saved to secrets.toml" in secret_out

    assert prompts.prompt_value("cirdan", "TZ", False, "UTC") == "super-secret"
    assert "cirdan: TZ = super-secret, saved to nodes/cirdan/node.env" in shown.export_text()


def test_prompt_missing_vars_uses_single_dialog_and_masks_secrets(
    shown: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    from labctl.cli import menu, prompts
    from labctl.envfile import MissingVar

    monkeypatch.setattr(prompts, "console", shown)
    captured: list[tuple[str, list[menu.FormField]]] = []

    def fake_dialog(
        title: str, fields: list[menu.FormField], **kwargs: object
    ) -> dict[str, str | bool]:
        captured.append((title, list(fields)))
        return {"API_KEY": "top-secret", "DATA_DIR": "/mnt/data", "SKIP_ME": ""}

    monkeypatch.setattr(menu, "run_dialog", fake_dialog)
    answers = prompts.prompt_missing_vars(
        "cirdan",
        [
            MissingVar("API_KEY", secret=True),
            MissingVar("DATA_DIR", suggestion="/srv/data"),
            MissingVar("SKIP_ME"),
        ],
    )
    assert answers == {"API_KEY": "top-secret", "DATA_DIR": "/mnt/data"}
    assert len(captured) == 1 and captured[0][0] == "Missing Variables: cirdan"
    assert [f.prompt for f in captured[0][1]] == ["API_KEY (secret)", "DATA_DIR", "SKIP_ME"]
    out = shown.export_text()
    assert "top-secret" not in out
    assert "cirdan: API_KEY saved to secrets.toml" in out
    assert "cirdan: DATA_DIR = /mnt/data, saved to nodes/cirdan/node.env" in out
    assert "cirdan: SKIP_ME skipped" in out


def test_render_plan_warns_on_unused_env_and_tailors_fix_hint(shown: Console) -> None:
    from labctl.planning import Planned

    state = NodeState.of("cirdan")
    collected = Collected.of({"cirdan": Desired("cirdan", Path(), ENV, {}, state, {})})
    collected.scope = Scope.build({"cirdan"}, ["cirdan"])

    render.render_plan(collected, Planned(unused_env={"cirdan": ("OLD_A", "OLD_B")}), False)
    out = shown.export_text()
    assert "Unused in node.env" in out
    assert "! cirdan: OLD_A, OLD_B" in out
    assert "Run `labctl validate --fix` to prune unused node.env entries." in out

    shown_both = Console(record=True, width=100, highlight=False)
    render.console = shown_both
    render.render_plan(
        collected,
        Planned(
            placeholders={"cirdan": ("TOKEN",)},
            unused_env={"cirdan": ("OLD_A",)},
            reasons=("problems above",),
        ),
        False,
    )
    both = shown_both.export_text()
    assert (
        "Run `labctl validate --fix` to fill missing variables and prune unused node.env entries."
        in both
    )
