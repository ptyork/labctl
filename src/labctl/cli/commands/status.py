from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

import click
from craftable import get_table
from rich.markup import escape
from rich.panel import Panel

from labctl import __version__
from labctl.click import DebugOptions
from labctl.console import console
from labctl.envfile import HOST_IP, HOST_IP_VAR, parse_env, preview_env
from labctl.hostip import node_address
from labctl.repo import ConfigRepo, RepoError
from labctl.settings import Settings, SettingsError, config_file

_NOT_SET = "[yellow]not set[/]"
# Node variables shown (from _shared/*.env + node.env only).
_NODE_VARS = ["DEPLOY_DIR", "APPDATA_DIR"]


@click.command(name="status")
@DebugOptions().options
def status_cmd(**kwargs: Any) -> None:
    """Show labctl's environment and each node's key settings."""
    settings: Settings | None
    try:
        settings = Settings.load()
        lab_config = str(settings.lab_config)
    except SettingsError as exc:
        settings = None
        lab_config = f"[red]{escape(str(exc))}[/]"

    rows = [
        ["CLI Version", __version__],
        ["Executable", _executable_path()],
        ["Python", sys.executable],
        ["Config File", str(config_file())],
        ["Lab Config", lab_config],
    ]
    width = max(console.width - 4, 50)
    table = get_table(rows, header_row=["Setting", "Value"], col_defs=["", "A"], table_width=width)
    console.print(
        Panel(
            table,
            title="Properties",
            border_style="cyan",
        )
    )
    if settings is None:
        return

    try:
        nodes = settings.node_names()
    except SettingsError as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        return
    try:
        repo: ConfigRepo | None = ConfigRepo.open(settings.lab_config)
    except RepoError:
        repo = None
    shared_env = {
        key: value
        for path in sorted((settings.nodes_dir / "_shared").glob("*.env"))
        for key, value in parse_env(path.read_text(encoding="utf-8")).items()
    }
    host_ip_vars = sorted(
        {HOST_IP_VAR, *(key for key, value in shared_env.items() if value == HOST_IP)}
    )
    node_rows = []
    notes = []
    for node in nodes:
        values = preview_env(settings.nodes_dir, node)
        host, ip = node_address(node)
        node_rows.append(
            [
                node,
                escape(host),
                ip or "[red]does not resolve[/]",
                *(escape(values[var]) if values.get(var) else _NOT_SET for var in _NODE_VARS),
                _last_applied(repo, node),
            ]
        )
        for var in host_ip_vars:
            override = values.get(var)
            if ip and override and override not in (ip, HOST_IP):
                notes.append(
                    f"[yellow]![/] {node}: {escape(var)} in node.env is {escape(override)}, but "
                    f"{escape(host)} resolves to {ip}"
                )
    console.print(
        Panel(
            get_table(
                node_rows,
                header_row=["Node", "SSH Host", "IP Address", *_NODE_VARS, "Last Applied"],
                # Name, host, IP and last apply sized to their data; the paths share the rest.
                col_defs=["", "", "", *[""] * len(_NODE_VARS), ""],
                table_width=width,
            ),
            title="Nodes",
            border_style="green",
        )
    )
    for note in notes:
        console.print(note)


def _last_applied(repo: ConfigRepo | None, node: str) -> str:
    """The node's latest apply: its stamp and commit, and how far the lab config has moved on."""
    if repo is None:
        return "?"
    try:
        last, behind = repo.standing(node)
    except RepoError:
        return "?"
    if last is None:
        return "[yellow]never[/]"
    moved = f", [yellow]{behind} behind[/]" if behind else ""
    return f"{last.stamp} {last.commit[:7]}{moved}"


def _executable_path() -> str:
    cli_path = shutil.which("labctl")
    return str(Path(cli_path or sys.argv[0]).resolve())
