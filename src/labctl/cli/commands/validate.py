"""labctl validate [NODE...|all]: check the lab config without touching a node."""

from __future__ import annotations

import sys
from dataclasses import replace
from typing import Any

import click
from rich.markup import escape

from labctl.bundle import Desired
from labctl.cli import menu
from labctl.cli.common import is_terminal, load_settings
from labctl.cli.prompts import prompt_missing_vars
from labctl.cli.render import render_checked
from labctl.click import DebugOptions
from labctl.console import console
from labctl.envfile import node_env_file, update_node_vars
from labctl.links import split_links
from labctl.repo import ConfigRepo, RepoError
from labctl.settings import Secrets, SettingsError
from labctl.state import ALL, Scope
from labctl.validate import check_lab, fix_hint


@click.command(name="validate")
@click.argument("nodes", nargs=-1, metavar="[NODE...|all]")
@click.option(
    "--fix",
    is_flag=True,
    help="Prompt to fill missing variables and offer to prune unused node.env entries.",
)
@DebugOptions().options
def validate_cmd(nodes: tuple[str, ...], fix: bool = False, **kwargs: Any) -> None:
    """Check the lab config without touching a node. Exits 1 when a node is not valid.

    No node named means 'all'. Each node's stacks are built and resolved as plan does (the working
    tree, uncommitted changes included), with every value they need, and no two of a node's
    services may publish the same host port. Without --fix, never asks and writes nothing; with
    --fix in a terminal, prompts for missing variables and offers to prune unused node.env entries.
    Leaves _HOST_IP_ unresolved.
    """
    if fix and not is_terminal():
        raise click.ClickException("labctl validate --fix requires a terminal")
    settings = load_settings()
    try:
        scope = Scope.build(set(settings.node_names()), nodes or (ALL,))
        repo = ConfigRepo.open(settings.lab_config)
    except (SettingsError, ValueError, RepoError) as exc:
        raise click.ClickException(str(exc)) from exc
    secrets = Secrets.load(settings.secrets_file)

    prompt = prompt_missing_vars if fix else None
    invalid = 0
    has_missing = False
    has_unused = False
    found: dict[str, Desired] = {}
    try:
        for checked in check_lab(settings, repo, scope, secrets, prompt=prompt):
            if fix and checked.unused_env:
                unused = checked.unused_env
                if menu.confirm(
                    f"Remove {', '.join(unused)} from nodes/{checked.node}/node.env?",
                    default=False,
                    title=f"Unused Variables: {checked.node}",
                    header=(
                        f"These entries in nodes/{checked.node}/node.env are not referenced "
                        "by any compose file or variable on this node."
                    ),
                    width=menu.SETTINGS_WIDTH,
                ):
                    update_node_vars(
                        node_env_file(settings.nodes_dir, checked.node),
                        {key: None for key in unused},
                    )
                    console.print(
                        f"[green]✓[/] {checked.node}: pruned {escape(', '.join(unused))} "
                        f"from nodes/{checked.node}/node.env"
                    )
                    checked = replace(checked, unused_env=())
            render_checked(checked)
            if checked.desired is not None and checked.desired.env.placeholders:
                has_missing = True
            if checked.unused_env:
                has_unused = True
            if checked.valid and checked.desired is not None:
                found[checked.node] = checked.desired
            else:
                invalid += 1
    except RepoError as exc:
        raise click.ClickException(str(exc)) from exc
    # Across the nodes checked: a service linked to a container another node runs.
    for problem in split_links(found):
        console.print(f"[red]✗[/] {escape(problem)}")
        invalid += 1
    hint = fix_hint(
        missing=has_missing,
        unused=has_unused,
        nodes=() if (not nodes or ALL in nodes) else nodes,
    )
    if hint:
        console.print(f"[cyan]i[/] {escape(hint)}")
    if invalid:
        sys.exit(1)
