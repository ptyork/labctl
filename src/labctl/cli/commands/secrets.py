from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.markup import escape

from labctl.cli import menu
from labctl.click import AliasedGroup
from labctl.console import console
from labctl.envfile import VAR_NAME
from labctl.settings import Secrets, Settings, SettingsError, secrets_file


@click.group(name="secrets", cls=AliasedGroup)
def secrets_cmd() -> None:
    """View and edit secrets (secrets.toml): [global] values and per-node overrides."""


@secrets_cmd.command(name="list")
@click.option("--node", "-n", help="Only secrets effective on this node (override or global).")
def secrets_list(node: str | None) -> None:
    """List secret keys and their scopes (values are not printed)."""
    secrets = Secrets.load(secrets_file())
    if node:
        rows: list[tuple[str, str]] = []
        keys = sorted(set(secrets.global_) | set(secrets.nodes.get(node, {})))
        for key in keys:
            scope = node if key in secrets.nodes.get(node, {}) else "global"
            rows.append((scope, key))
    else:
        rows = [(_scope(n), key) for n, key, _ in secrets.entries()]
    if not rows:
        console.print("No secrets set")
        return
    width = max(len(scope) for scope, _ in rows)
    for scope, key in rows:
        console.print(f"{escape(scope).ljust(width)}  {escape(key)}", highlight=False)


@secrets_cmd.command(name="get")
@click.argument("key")
@click.option("--node", "-n", help="The value this node gets (its override, else global).")
def secrets_get(key: str, node: str | None) -> None:
    """Print a secret's value (global unless --node). Exits 1 when it is not set."""
    secrets = Secrets.load(secrets_file())
    value = secrets.get(node, key) if node else secrets.global_.get(key)
    if value is None:
        click.echo(f"{key} is not set{f' for {node}' if node else ' globally'}", err=True)
        sys.exit(1)
    click.echo(value)


@secrets_cmd.command(name="set")
@click.argument("key")
@click.argument("value", required=False)
@click.option("--node", "-n", help="Set the override for this node instead of the global value.")
def secrets_set(key: str, value: str | None, node: str | None) -> None:
    """Set a secret. Without VALUE, asks for it, keeping it out of shell history."""
    error = _check_name(key)
    if error:
        raise click.ClickException(error)
    if value is None:
        value = menu.edit_text(
            f"{key} ({_scope(node)})",
            title=f"Set Secret: {key}",
            header="Value stored in secrets.toml (0600, outside the lab git repo).",
            validators=[_required],
            width=menu.SETTINGS_WIDTH,
        )
        if value is None:
            raise click.ClickException("Cancelled")
    path = secrets_file()
    secrets = Secrets.load(path)
    secrets.table(node)[key] = value
    secrets.save(path)
    console.print(f"[green]✓[/] {escape(key)} set ({escape(_scope(node))}) in {escape(str(path))}")


@secrets_cmd.command(name="unset")
@click.argument("key")
@click.option("--node", "-n", help="Remove the override for this node instead of the global value.")
def secrets_unset(key: str, node: str | None) -> None:
    """Remove a secret (global unless --node). Exits 1 when it is not set in that scope."""
    path = secrets_file()
    secrets = Secrets.load(path)
    table = secrets.nodes.get(node, {}) if node else secrets.global_
    if key not in table:
        click.echo(f"{key} is not set{f' for {node}' if node else ' globally'}", err=True)
        sys.exit(1)
    del table[key]
    if node and not table:
        secrets.nodes.pop(node, None)
    secrets.save(path)
    console.print(
        f"[green]✓[/] {escape(key)} removed ({escape(_scope(node))}) from {escape(str(path))}"
    )


@secrets_cmd.command(name="edit")
def secrets_edit() -> None:
    """Choose a secret and edit it, or add/delete one. Esc leaves."""
    edit_secrets_menu(back_label="quit")


def edit_secrets_menu(*, back_label: str = "back") -> None:
    """Interactive secrets picker using custom hotkeys (Enter edit, a add, d delete)."""
    path = secrets_file()
    selected = 0
    while True:
        secrets = Secrets.load(path)
        entries = secrets.entries()
        width = max((len(_scope(n)) for n, _, _ in entries), default=0)
        options = menu.rows([(f"{_scope(n).ljust(width)}  {k}", escape(v)) for n, k, v in entries])
        action, index = menu.choose_action(
            "Secrets",
            options,
            actions={"a": "add", "d": "delete", "DELETE": "delete"},
            header=f"Secret values for _SECRET_ placeholders ({path}).",
            footer=f"Enter edit • a add • d delete • Esc {back_label}",
            selected=selected,
            empty_label="(no secrets — press a to add)",
            index_actions=("delete",),
            width=menu.SETTINGS_WIDTH,
        )
        if action is None:
            return
        if action == "add":
            _add(secrets, path)
            continue
        if index is None:
            continue
        selected = index
        node, key, value = entries[index]
        if action == "delete":
            if menu.confirm(
                f"Remove {key} ({_scope(node)})?",
                default=False,
                title=f"Remove Secret: {key}",
                header=f"Deletes this {_scope(node)} secret from {path}.",
                width=menu.SETTINGS_WIDTH,
                danger=True,
            ):
                table = secrets.table(node)
                table.pop(key, None)
                if node and not table:
                    secrets.nodes.pop(node, None)
                secrets.save(path)
                console.print(f"[green]✓[/] {key} removed ({_scope(node)})")
            continue
        new = menu.edit_text(
            f"{key} ({_scope(node)})",
            value,
            title=f"Edit Secret: {key}",
            header=f"Update the {_scope(node)} value stored in {path}.",
            validators=[_required],
            width=menu.SETTINGS_WIDTH,
        )
        if new is None or new == value:
            continue
        secrets.table(node)[key] = new
        secrets.save(path)
        console.print(f"[green]✓[/] {key} updated ({_scope(node)})")


def _add(secrets: Secrets, path: Path) -> None:
    key = menu.edit_text(
        "Secret name",
        title="Add Secret",
        header="Env variable name for the new secret (referenced as KEY=_SECRET_ in node.env).",
        validators=[_required, _check_name],
        width=menu.SETTINGS_WIDTH,
    )
    if key is None:
        return
    scopes: list[str | None] = [None, *_node_names()]
    index = menu.choose(
        f"Secret Scope: {key}",
        [_scope(scope) for scope in scopes],
        header="Global applies to every node; a node's value overrides it there.",
        width=menu.SETTINGS_WIDTH,
    )
    if index is None:
        return
    node = scopes[index]
    value = menu.edit_text(
        f"{key} ({_scope(node)})",
        secrets.table(node).get(key, ""),
        title=f"Secret Value: {key}",
        header=f"Value stored for {_scope(node)} in {path} (0600, outside git).",
        validators=[_required],
        width=menu.SETTINGS_WIDTH,
    )
    if value is None:
        return
    secrets.table(node)[key] = value
    secrets.save(path)
    console.print(f"[green]✓[/] {key} set ({_scope(node)})")


def _node_names() -> list[str]:
    try:
        return Settings.load().node_names()
    except SettingsError:
        return []


def _scope(node: str | None) -> str:
    return "global" if node is None else f"node {node}"


def _required(value: str) -> str | None:
    return None if value else "A value is required (Esc to cancel)"


def _check_name(value: str) -> str | None:
    if VAR_NAME.fullmatch(value):
        return None
    return "Names are letters, digits and _ (not starting with a digit)"
