from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import click
from rich.markup import escape

from labctl.adopt import (
    DEPLOY,
    add_node,
    dir_problem,
    last_applied_folder,
    suggest_deploy_dir,
    suggest_managed_dir,
    valid_name,
)
from labctl.cli import menu
from labctl.cli.commands.add import _ask_secrets, _check_node, _report, _restore
from labctl.cli.commands.secrets import edit_secrets_menu
from labctl.cli.common import edit_setting, save_setting
from labctl.cli.render import render_checked
from labctl.click import AliasedGroup
from labctl.compose import ComposeError
from labctl.console import console
from labctl.envfile import node_env_file, read_sources, update_node_vars
from labctl.remote import Remote, RemoteError, use_ssh_user
from labctl.repo import ConfigRepo, RepoError, check_removable, delete_node_folder
from labctl.settings import (
    DEFAULT_MANAGED_DIRS,
    SETTINGS,
    NodeConfig,
    Secrets,
    Setting,
    Settings,
    SettingsError,
    check_value,
    config_file,
    helper_image_problem,
    managed_dir_name_problem,
    managed_dirs_problem,
    node_config_file,
    parse_managed_dirs,
    read_config,
    read_node_override,
    read_shared_node_config,
    secrets_file,
    ssh_user_problem,
    write_node_config,
)
from labctl.validate import check_new_node

_REPO_KEYS = ("managed_dirs", "ssh_user")
_NODE_KEYS = ("ssh_user", "helper_image")


def _val(text: str) -> str:
    return f"[{menu.VALUE}]{escape(text)}[/]"


def _tag(text: str) -> str:
    return f"[{menu.SECONDARY}]{escape(text)}[/]"


@click.group(name="settings", cls=AliasedGroup)
def settings_cmd() -> None:
    """View and edit labctl settings (workstation labctl.toml and lab repo node.toml)."""


@settings_cmd.command(name="list")
@click.option("--node", "-n", help="Show effective settings for a single node (node.toml).")
def settings_list(node: str | None) -> None:
    """List settings and their effective values."""
    if node:
        _list_node(node)
        return
    values = read_config(config_file())
    repo = _try_settings()
    shared = _try_shared(repo)
    rows: list[tuple[str, str]] = []
    for setting in SETTINGS.values():
        if setting.name in values:
            shown = _val(values[setting.name])
        elif setting.is_image:
            shown = _tag("(default)")
        elif setting.default:
            shown = f"{_val(setting.default)} {_tag('(default)')}"
        else:
            shown = _tag("(unset)")
        rows.append((setting.name, shown))
    if repo is not None and shared is not None:
        if shared.managed_dirs:
            shown = _val(", ".join(shared.managed_dirs))
        else:
            shown = f"{_val(', '.join(DEFAULT_MANAGED_DIRS))} {_tag('(default)')}"
        rows.append(("managed_dirs", shown))
        if shared.ssh_user:
            rows.append(("ssh_user", _val(shared.ssh_user)))
        else:
            rows.append(("ssh_user", _tag("(unset)")))
    width = max(len(name) for name, _ in rows)
    for name, shown in rows:
        console.print(f"{name.ljust(width)}  {shown}", highlight=False)


def _list_node(node: str) -> None:
    repo = _require_settings()
    _check_node_exists(repo, node)
    shared = read_shared_node_config(repo.nodes_dir)
    own = read_node_override(repo.nodes_dir, node)
    rows: list[tuple[str, str]] = []
    if own.ssh_user:
        rows.append(("ssh_user", _val(own.ssh_user)))
    elif shared.ssh_user:
        rows.append(("ssh_user", f"{_val(shared.ssh_user)} {_tag('(inherited)')}"))
    else:
        rows.append(("ssh_user", _tag("(unset)")))
    if own.helper_image:
        rows.append(("helper_image", _val(own.helper_image)))
    elif shared.helper_image:
        rows.append(("helper_image", f"{_val(shared.helper_image)} {_tag('(inherited)')}"))
    elif repo.helper_image:
        rows.append(("helper_image", f"{_val(repo.helper_image)} {_tag('(inherited)')}"))
    else:
        rows.append(("helper_image", _tag("(default)")))
    width = max(len(name) for name, _ in rows)
    for name, shown in rows:
        console.print(f"{name.ljust(width)}  {shown}", highlight=False)


@settings_cmd.command(name="get")
@click.argument("name")
@click.option("--node", "-n", help="Get the effective value for a single node.")
def settings_get(name: str, node: str | None) -> None:
    """Print a setting's effective value. Exits 1 when it is unset with no default."""
    key = _normalize(name)
    if node:
        repo = _require_settings()
        _check_node_exists(repo, node)
        if key not in _NODE_KEYS:
            raise click.ClickException(
                f"Unknown node setting '{name}'. Node settings: {', '.join(_NODE_KEYS)}"
            )
        shared = read_shared_node_config(repo.nodes_dir)
        own = read_node_override(repo.nodes_dir, node)
        if key == "ssh_user":
            value = own.ssh_user or shared.ssh_user
        else:
            value = (
                own.helper_image
                or shared.helper_image
                or repo.helper_image
                or SETTINGS["helper_image"].default
            )
        if not value:
            click.echo(f"{key} is not set for {node}", err=True)
            sys.exit(1)
        click.echo(value)
        return
    if key == "managed_dirs":
        repo = _require_settings()
        for item in repo.managed_dirs:
            click.echo(item)
        return
    if key == "ssh_user":
        repo = _require_settings()
        value = read_shared_node_config(repo.nodes_dir).ssh_user
        if not value:
            click.echo("ssh_user is not set", err=True)
            sys.exit(1)
        click.echo(value)
        return
    setting = _setting(name)
    values = read_config(config_file())
    value = values.get(setting.name, setting.default)
    if not value:
        click.echo(f"{setting.name} is not set", err=True)
        sys.exit(1)
    click.echo(value)


@settings_cmd.command(name="set")
@click.argument("name")
@click.argument("values", nargs=-1, required=True)
@click.option("--node", "-n", help="Set the per-node override in nodes/NODE/node.toml.")
def settings_set(name: str, values: tuple[str, ...], node: str | None) -> None:
    """Set a setting's value (managed_dirs accepts multiple names or a comma-separated list)."""
    key = _normalize(name)
    if node:
        if len(values) != 1:
            raise click.ClickException(f"{key} takes a single value")
        _set_node_key(node, key, values[0])
        return
    if key == "managed_dirs":
        repo = _require_settings()
        parsed = parse_managed_dirs(values)
        problem = managed_dirs_problem(parsed)
        if problem:
            raise click.ClickException(problem)
        shared = read_shared_node_config(repo.nodes_dir)
        write_node_config(repo.nodes_dir, "_shared", replace(shared, managed_dirs=tuple(parsed)))
        path = node_config_file(repo.nodes_dir, "_shared")
        console.print(
            f"[green]✓[/] managed_dirs = {escape(', '.join(parsed))}, saved to {escape(str(path))}"
        )
        return
    if key == "ssh_user":
        if len(values) != 1:
            raise click.ClickException("ssh_user takes a single value")
        _set_node_key("_shared", "ssh_user", values[0])
        return
    if len(values) != 1:
        raise click.ClickException(f"{key} takes a single value")
    setting = _setting(name)
    error = check_value(setting, values[0])
    if error:
        raise click.ClickException(error)
    save_setting(setting, values[0])


@settings_cmd.command(name="unset")
@click.argument("name")
@click.option("--node", "-n", help="Clear the per-node override in nodes/NODE/node.toml.")
def settings_unset(name: str, node: str | None) -> None:
    """Clear a setting (reverting to its default or inherited value)."""
    key = _normalize(name)
    if node:
        _unset_node_key(node, key)
        return
    if key == "managed_dirs":
        repo = _require_settings()
        shared = read_shared_node_config(repo.nodes_dir)
        path = node_config_file(repo.nodes_dir, "_shared")
        if not shared.managed_dirs:
            click.echo(f"managed_dirs is not set in {path}", err=True)
            sys.exit(1)
        write_node_config(repo.nodes_dir, "_shared", replace(shared, managed_dirs=()))
        console.print(f"[green]✓[/] managed_dirs reset to default in {escape(str(path))}")
        return
    if key == "ssh_user":
        _unset_node_key("_shared", "ssh_user")
        return
    setting = _setting(name)
    path = config_file()
    values = read_config(path)
    if setting.name not in values:
        click.echo(f"{setting.name} is not set in {path}", err=True)
        sys.exit(1)
    save_setting(setting, "")


@settings_cmd.command(name="edit")
def settings_edit() -> None:
    """Interactive configuration TUI (settings, managed dirs, nodes, and secrets). Esc leaves."""
    path = config_file()
    selected = 0
    while True:
        values = read_config(path)
        repo = _try_settings()
        shared = _try_shared(repo)
        entries: list[tuple[str, str, str]] = []  # (key, label, display)
        for setting in SETTINGS.values():
            if setting.name in values:
                shown = _val(values[setting.name])
            elif setting.is_image:
                shown = _tag("(Default)")
            elif setting.default:
                shown = f"{_val(setting.default)} {_tag('(Default)')}"
            else:
                shown = _tag("(Unset)")
            entries.append((setting.name, setting.label or setting.name, shown))
        if repo is not None and shared is not None:
            dirs = shared.managed_dirs or DEFAULT_MANAGED_DIRS
            dirs_shown = (
                _val(", ".join(dirs))
                if shared.managed_dirs
                else f"{_val(', '.join(dirs))} {_tag('(Default)')}"
            )
            entries.append(("managed_dirs", "Managed Directories", dirs_shown))
            ssh_shown = _val(shared.ssh_user) if shared.ssh_user else _tag("(Unset)")
            entries.append(("ssh_user", "SSH User", ssh_shown))
            nodes = _safe_node_names(repo)
            overrides = sum(1 for n in nodes if _has_override(repo.nodes_dir, n))
            suffix = f" ({overrides} with overrides)" if overrides else ""
            entries.append(("nodes", "Nodes", _val(f"{len(nodes)} nodes{suffix}")))
        secret_count = len(Secrets.load(secrets_file()).entries())
        entries.append(("secrets", "Secrets", _val(f"{secret_count} secrets")))

        options = menu.rows([(label, shown) for _, label, shown in entries])
        action, index = menu.choose_action(
            "Settings",
            options,
            header="Configure labctl paths, managed directories, nodes, and secrets.",
            footer="Enter edit • Esc quit",
            selected=selected,
            width=menu.SETTINGS_WIDTH,
        )
        if action is None or index is None:
            return
        selected = index
        choice = entries[index][0]
        if choice in SETTINGS:
            setting = SETTINGS[choice]
            initial = values.get(setting.name, "")
            new = edit_setting(setting, initial)
            if new is None or new == values.get(setting.name):
                continue
            problem = check_value(setting, new)
            if problem:
                console.print(f"[red]✗ {escape(problem)}; not saved[/]")
            else:
                save_setting(setting, new)
        elif choice == "managed_dirs" and repo is not None:
            _edit_managed_dirs(repo.nodes_dir)
        elif choice == "ssh_user" and repo is not None and shared is not None:
            _edit_shared_ssh_user(repo.nodes_dir, shared)
        elif choice == "nodes" and repo is not None:
            _edit_nodes_menu(repo)
        elif choice == "secrets":
            edit_secrets_menu(back_label="back")


def _edit_managed_dirs(nodes_dir: Path) -> None:
    """Interactive list editor for managed_dirs in nodes/_shared/node.toml."""
    selected = 0
    while True:
        shared = read_shared_node_config(nodes_dir)
        current = list(shared.managed_dirs or DEFAULT_MANAGED_DIRS)
        options = [
            f"[bold]{escape(name)}[/]  {_tag('(Primary)')}"
            if i == 0 and len(current) > 1
            else f"[bold]{escape(name)}[/]"
            for i, name in enumerate(current)
        ]
        path = node_config_file(nodes_dir, "_shared")
        action, index = menu.choose_action(
            "Managed Directories",
            options,
            actions={"a": "add", "d": "delete", "DELETE": "delete"},
            header=(
                f"Env variable names whose bind mounts labctl migrates and archives ({path.name})."
            ),
            footer="Enter rename • a add • d delete • Esc back",
            selected=selected,
            index_actions=("delete",),
            width=menu.SETTINGS_WIDTH,
        )
        if action is None:
            return
        if action == "add":
            added = menu.edit_text(
                "Variable name",
                title="Add Managed Directory",
                header=(
                    "Env variable name for managed service data (e.g. DB_DIR). "
                    "Saved to nodes/_shared/node.toml."
                ),
                validators=[_dir_validator(current)],
                width=menu.SETTINGS_WIDTH,
            )
            if added is None:
                continue
            updated = [*current, added.strip()]
            write_node_config(nodes_dir, "_shared", replace(shared, managed_dirs=tuple(updated)))
            selected = len(updated) - 1
            console.print(f"[green]✓[/] added {escape(added.strip())} to managed_dirs")
            continue
        if index is None:
            continue
        selected = index
        if action == "delete":
            if len(current) <= 1:
                console.print("[yellow]![/] At least one managed directory variable is required")
                continue
            removed = current[index]
            updated = [v for i, v in enumerate(current) if i != index]
            write_node_config(nodes_dir, "_shared", replace(shared, managed_dirs=tuple(updated)))
            console.print(f"[green]✓[/] removed {escape(removed)} from managed_dirs")
            continue
        old = current[index]
        others = [v for i, v in enumerate(current) if i != index]
        renamed = menu.edit_text(
            "Variable name",
            old,
            title=f"Rename Managed Directory: {old}",
            header="Rename this managed data directory variable in nodes/_shared/node.toml.",
            validators=[_dir_validator(others)],
            width=menu.SETTINGS_WIDTH,
        )
        if renamed is None or renamed.strip() == old:
            continue
        updated = [*current]
        updated[index] = renamed.strip()
        write_node_config(nodes_dir, "_shared", replace(shared, managed_dirs=tuple(updated)))
        console.print(f"[green]✓[/] renamed {escape(old)} → {escape(renamed.strip())}")


def _edit_shared_ssh_user(nodes_dir: Path, shared: NodeConfig) -> None:
    new = menu.edit_text(
        "SSH User",
        shared.ssh_user,
        title="SSH User (Lab Default)",
        header=(
            "Default SSH login user for all nodes (leave blank to use ~/.ssh/config). "
            "Saved to nodes/_shared/node.toml."
        ),
        validators=[lambda v: (ssh_user_problem(v.strip()) or None) if v.strip() else None],
        width=menu.SETTINGS_WIDTH,
    )
    if new is None:
        return
    cleaned = new.strip()
    if cleaned == shared.ssh_user:
        return
    write_node_config(nodes_dir, "_shared", replace(shared, ssh_user=cleaned))
    if cleaned:
        console.print(f"[green]✓[/] default ssh_user = {escape(cleaned)}")
    else:
        console.print("[green]✓[/] default ssh_user cleared")


def _edit_nodes_menu(repo: Settings) -> None:
    """List nodes; Enter edits node.toml overrides, a adds a node, r removes a node."""
    selected = 0
    while True:
        nodes = _safe_node_names(repo)
        rows = [(node, _node_summary(repo.nodes_dir, node)) for node in nodes]
        action, index = menu.choose_action(
            "Nodes",
            menu.rows(rows),
            actions={"a": "add", "r": "remove", "DELETE": "remove"},
            header=(
                "Homelab nodes in the lab config. Select a node to edit its node.toml overrides."
            ),
            footer="Enter settings • a add node • r remove node • Esc back",
            selected=selected,
            empty_label="(no nodes — press a to add)",
            index_actions=("remove",),
            width=menu.SETTINGS_WIDTH,
        )
        if action is None:
            return
        if action == "add":
            name = menu.edit_text(
                "Node name",
                title="Add Node",
                header=(
                    "SSH host name of the node to add to the lab config "
                    "(imports its running compose stacks)."
                ),
                validators=[_node_validator(nodes)],
                width=menu.SETTINGS_WIDTH,
            )
            if name is None:
                continue
            _add_node_dialog(repo, name.strip(), nodes)
            continue
        if index is None:
            continue
        selected = index
        node = nodes[index]
        if action == "remove":
            _remove_node_interactive(repo, node)
            continue
        _edit_single_node(repo, node)


def _node_form_fields(
    managed_vars: tuple[str, ...],
    *,
    deploy: str,
    managed_values: dict[str, str],
    ssh_user: str,
    helper_image: str,
    include_import: bool = False,
) -> list[menu.FormField]:
    """Shared form fields for both adding and editing a node."""
    fields: list[menu.FormField] = [
        menu.FormField(
            DEPLOY,
            DEPLOY,
            default=deploy,
            validators=[_path_validator(DEPLOY, ())],
        )
    ]
    prior: list[str] = []
    for var in managed_vars:
        fields.append(
            menu.FormField(
                var,
                var,
                default=managed_values.get(var, ""),
                validators=[_path_validator(var, tuple(prior))],
            )
        )
        prior.append(var)
    fields.append(
        menu.FormField(
            "ssh_user",
            "SSH User",
            default=ssh_user,
            validators=[_optional_ssh_validator],
        )
    )
    fields.append(
        menu.FormField(
            "helper_image",
            "Docker Helper Image",
            default=helper_image,
            validators=[_optional_helper_validator],
        )
    )
    if include_import:
        fields.append(
            menu.FormField(
                "import_stacks",
                "Import running stacks?",
                is_bool=True,
                default_bool=True,
            )
        )
    return fields


def _add_node_dialog(repo: Settings, name: str, others: list[str]) -> None:
    """Interactive Dialog-based `labctl node add NAME` flow launched from the Settings TUI."""
    console.print(f"[bold bright_cyan]Running:[/] labctl node add {escape(name)}")
    nodes_dir = repo.nodes_dir
    folder = nodes_dir / name
    if folder.exists() and any(folder.iterdir()):
        console.print(f"[red]✗ {escape(str(folder))} already exists[/]")
        return
    try:
        git_repo = ConfigRepo.open(repo.lab_config)
        past = last_applied_folder(git_repo, nodes_dir, name)
    except (SettingsError, RepoError) as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/]")
        return
    if past is not None:
        try:
            if _restore(git_repo, past, folder, None):
                render_checked(check_new_node(repo, name))
                return
        except click.ClickException as exc:
            console.print(f"[red]✗ {escape(exc.message)}[/]")
            return

    shared_cfg = read_shared_node_config(nodes_dir)
    use_ssh_user(name, shared_cfg.ssh_user)
    try:
        host = _check_node(name)
        usable = host is not None and host.docker and bool(host.compose)
        if not usable:
            if not menu.confirm(f"Add {name} anyway?", default=False):
                console.print("[yellow]![/] Not added")
                return
        if host is not None and host.projects:
            console.print(f"{escape(name)} runs:")
            for project in host.projects:
                where = project.working_dir or "?"
                console.print(f"  - {escape(project.name)} ({escape(where)})")
        managed_vars = repo.managed_dirs
        shared_sources, _ = read_sources(nodes_dir, name)
        shared_env = {k: v for values in shared_sources for k, v in values.items()}
        deploy_suggestion = suggest_deploy_dir(nodes_dir, others, host)
        managed_suggestions = {
            var: suggest_managed_dir(
                nodes_dir,
                others,
                host,
                deploy_suggestion,
                var,
                is_primary=(idx == 0),
                shared_default=shared_env.get(var, ""),
            )
            for idx, var in enumerate(managed_vars)
        }
        has_stacks = host is not None and bool(host.projects)
        fields = _node_form_fields(
            managed_vars,
            deploy=deploy_suggestion,
            managed_values=managed_suggestions,
            ssh_user="",
            helper_image="",
            include_import=has_stacks,
        )
        answer = menu.run_dialog(
            f"Add Node: {name}",
            fields,
            header=(
                "Tab/Shift+Tab move between fields. Leave SSH User and Docker Helper Image "
                "blank to use defaults."
            ),
            width=menu.SETTINGS_WIDTH,
        )
        if answer is None:
            console.print("[yellow]![/] Not added")
            return
        deploy = str(answer[DEPLOY])
        chosen_managed = {var: str(answer[var]) for var in managed_vars}
        ssh_user = str(answer["ssh_user"])
        helper_image = str(answer["helper_image"])
        do_import = bool(answer.get("import_stacks", True))
        if do_import and host is None:
            console.print(f"[yellow]![/] {escape(name)}: nothing imported")
        if ssh_user:
            use_ssh_user(name, ssh_user)
        try:
            added = add_node(
                repo,
                name,
                deploy,
                chosen_managed[managed_vars[0]],
                host if do_import else None,
                others,
                _ask_secrets,
                ssh_user,
                managed_dirs=chosen_managed,
            )
            if helper_image:
                write_node_config(
                    nodes_dir,
                    name,
                    NodeConfig(ssh_user=ssh_user, helper_image=helper_image),
                )
        except (RemoteError, ComposeError, click.ClickException) as exc:
            console.print(f"[red]✗ {escape(str(exc))}[/]")
            return
        _report(name, added)
    finally:
        Remote.close_all([name])
    render_checked(check_new_node(repo, name))


def _edit_single_node(repo: Settings, node: str) -> None:
    """Edit a node's DEPLOY_DIR, managed dirs (node.env), and node.toml overrides in one Dialog."""
    nodes_dir = repo.nodes_dir
    managed_vars = repo.managed_dirs
    shared_sources, own_env = read_sources(nodes_dir, node)
    shared_env = {k: v for values in shared_sources for k, v in values.items()}
    own_cfg = read_node_override(nodes_dir, node)
    managed_current = {var: own_env.get(var, shared_env.get(var, "")) for var in managed_vars}
    fields = _node_form_fields(
        managed_vars,
        deploy=own_env.get(DEPLOY, shared_env.get(DEPLOY, "")),
        managed_values=managed_current,
        ssh_user=own_cfg.ssh_user,
        helper_image=own_cfg.helper_image,
    )
    answer = menu.run_dialog(
        f"Node Settings: {node}",
        fields,
        header=(
            f"Paths in nodes/{node}/node.env and overrides in nodes/{node}/node.toml. "
            "Leave SSH User / Docker Helper Image blank to inherit."
        ),
        width=menu.SETTINGS_WIDTH,
    )
    if answer is None:
        return
    env_updates: dict[str, str | None] = {}
    new_deploy = str(answer[DEPLOY])
    if new_deploy != own_env.get(DEPLOY, shared_env.get(DEPLOY, "")):
        env_updates[DEPLOY] = new_deploy
    for var in managed_vars:
        new_val = str(answer[var])
        old_effective = own_env.get(var, shared_env.get(var, ""))
        if new_val != old_effective:
            # If reset back to the _shared default, drop the redundant override from node.env.
            env_updates[var] = None if shared_env.get(var) == new_val else new_val
    if env_updates:
        update_node_vars(node_env_file(nodes_dir, node), env_updates)
    new_ssh = str(answer["ssh_user"])
    new_helper = str(answer["helper_image"])
    cfg_changed = new_ssh != own_cfg.ssh_user or new_helper != own_cfg.helper_image
    if cfg_changed:
        write_node_config(nodes_dir, node, NodeConfig(ssh_user=new_ssh, helper_image=new_helper))
    if env_updates or cfg_changed:
        console.print(f"[green]✓[/] {escape(node)} updated")


def _remove_node_interactive(repo: Settings, node: str) -> None:
    try:
        git_repo = ConfigRepo.open(repo.lab_config)
        removable = check_removable(git_repo, repo.nodes_dir, repo.node_names(), node, forget=False)
    except (SettingsError, RepoError) as exc:
        console.print(f"[red]✗ {escape(str(exc))}[/]")
        return
    if not menu.confirm(
        f"Remove node '{node}'?",
        default=False,
        title=f"Remove Node: {node}",
        header=f"Deletes {removable.path} from the lab config; the next apply retires it.",
        width=menu.SETTINGS_WIDTH,
        danger=True,
    ):
        return
    if removable.folder:
        delete_node_folder(repo.nodes_dir, node)
        console.print(f"[green]✓[/] removed {escape(removable.path)}")


def _set_node_key(node: str, key: str, value: str) -> None:
    repo = _require_settings()
    if node != "_shared":
        _check_node_exists(repo, node)
    if key not in _NODE_KEYS:
        raise click.ClickException(
            f"Unknown node setting '{key}'. Node settings: {', '.join(_NODE_KEYS)}"
        )
    cleaned = value.strip()
    if key == "ssh_user":
        problem = ssh_user_problem(cleaned)
    else:
        problem = helper_image_problem(cleaned)
    if problem:
        raise click.ClickException(problem)
    current = (
        read_shared_node_config(repo.nodes_dir)
        if node == "_shared"
        else read_node_override(repo.nodes_dir, node)
    )
    updated = (
        replace(current, ssh_user=cleaned)
        if key == "ssh_user"
        else replace(current, helper_image=cleaned)
    )
    write_node_config(repo.nodes_dir, node, updated)
    path = node_config_file(repo.nodes_dir, node)
    console.print(f"[green]✓[/] {key} = {escape(cleaned)}, saved to {escape(str(path))}")


def _unset_node_key(node: str, key: str) -> None:
    repo = _require_settings()
    if node != "_shared":
        _check_node_exists(repo, node)
    if key not in _NODE_KEYS:
        raise click.ClickException(
            f"Unknown node setting '{key}'. Node settings: {', '.join(_NODE_KEYS)}"
        )
    current = (
        read_shared_node_config(repo.nodes_dir)
        if node == "_shared"
        else read_node_override(repo.nodes_dir, node)
    )
    path = node_config_file(repo.nodes_dir, node)
    existing = current.ssh_user if key == "ssh_user" else current.helper_image
    if not existing:
        click.echo(f"{key} is not set in {path}", err=True)
        sys.exit(1)
    updated = (
        replace(current, ssh_user="") if key == "ssh_user" else replace(current, helper_image="")
    )
    write_node_config(repo.nodes_dir, node, updated)
    console.print(f"[green]✓[/] {key} unset in {escape(str(path))}")


def _node_summary(nodes_dir: Path, node: str) -> str:
    try:
        own = read_node_override(nodes_dir, node)
    except SettingsError:
        return "[red](invalid node.toml)[/]"
    parts = [
        f"{k}={escape(v)}"
        for k, v in (("ssh_user", own.ssh_user), ("helper_image", own.helper_image))
        if v
    ]
    return _val(", ".join(parts)) if parts else _tag("(Defaults)")


def _has_override(nodes_dir: Path, node: str) -> bool:
    try:
        own = read_node_override(nodes_dir, node)
    except SettingsError:
        return False
    return bool(own.ssh_user or own.helper_image)


def _path_validator(var: str, refs: tuple[str, ...]) -> menu.Validator:
    def check(value: str) -> str | None:
        return dir_problem(var, value.strip(), refs=refs)

    return check


def _optional_ssh_validator(value: str) -> str | None:
    cleaned = value.strip()
    return (ssh_user_problem(cleaned) or None) if cleaned else None


def _optional_helper_validator(value: str) -> str | None:
    cleaned = value.strip()
    return (helper_image_problem(cleaned) or None) if cleaned else None


def _dir_validator(existing: list[str]) -> menu.Validator:
    snapshot = tuple(existing)

    def check(value: str) -> str | None:
        return _validate_new_dir(value, list(snapshot))

    return check


def _node_validator(existing: list[str]) -> menu.Validator:
    snapshot = tuple(existing)

    def check(value: str) -> str | None:
        return _validate_new_node(value, list(snapshot))

    return check


def _validate_new_dir(value: str, existing: list[str]) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return "A variable name is required (Esc to cancel)"
    problem = managed_dir_name_problem(cleaned)
    if problem:
        return problem
    if cleaned in existing:
        return f"'{cleaned}' is already in managed_dirs"
    return None


def _validate_new_node(value: str, existing: list[str]) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return "A node name is required (Esc to cancel)"
    if not valid_name(cleaned):
        return f"'{cleaned}' cannot be a node name"
    if cleaned in existing:
        return f"Node '{cleaned}' already exists"
    return None


def _try_settings() -> Settings | None:
    try:
        return Settings.load()
    except SettingsError:
        return None


def _try_shared(repo: Settings | None) -> NodeConfig | None:
    if repo is None or not repo.nodes_dir.is_dir():
        return None
    try:
        return read_shared_node_config(repo.nodes_dir)
    except SettingsError:
        return None


def _safe_node_names(repo: Settings) -> list[str]:
    try:
        return repo.node_names()
    except SettingsError:
        return []


def _require_settings() -> Settings:
    try:
        return Settings.load()
    except SettingsError as exc:
        raise click.ClickException(str(exc)) from exc


def _check_node_exists(repo: Settings, node: str) -> None:
    if node not in repo.node_names():
        raise click.ClickException(f"Unknown node '{node}'")


def _normalize(name: str) -> str:
    return name.strip().lower().replace("-", "_")


def _setting(name: str) -> Setting:
    found = SETTINGS.get(_normalize(name))
    if found is None:
        all_names = [*SETTINGS, *_REPO_KEYS]
        raise click.ClickException(f"Unknown setting '{name}'. Settings: {', '.join(all_names)}")
    return found
