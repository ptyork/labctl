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
    read_host,
    suggest_deploy_dir,
    suggest_managed_dir,
    valid_name,
)
from labctl.cli import menu
from labctl.cli.commands.add import _ask_secrets, _report
from labctl.cli.commands.secrets import edit_secrets_menu
from labctl.cli.common import edit_setting, save_setting
from labctl.cli.render import render_checked
from labctl.click import AliasedGroup
from labctl.compose import ComposeError
from labctl.console import console
from labctl.envfile import node_env_file, read_sources, update_node_vars
from labctl.remote import Remote, RemoteError, in_ssh_config, use_ssh_user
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
            _add_node_dialog(repo, nodes)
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
    existing_nodes: list[str] | None = None,
    node_name: str = "",
    include_import: bool = False,
    import_default: bool = True,
) -> list[menu.FormField]:
    """Shared form fields for both adding and editing a node."""
    fields: list[menu.FormField] = []
    if existing_nodes is not None:
        fields.append(
            menu.FormField(
                "name",
                "Node Name",
                default=node_name,
                validators=[_node_validator(existing_nodes)],
            )
        )
    fields.append(
        menu.FormField(
            DEPLOY,
            DEPLOY,
            default=deploy,
            validators=[_path_validator(DEPLOY, ())],
        )
    )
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
                default_bool=import_default,
            )
        )
    return fields


def _add_node_dialog(repo: Settings, others: list[str]) -> None:
    """Add a node directly from a single get_rich Dialog and call add_node() internally."""
    nodes_dir = repo.nodes_dir
    managed_vars = repo.managed_dirs
    shared_sources, _ = read_sources(nodes_dir, "_new")
    shared_env = {k: v for values in shared_sources for k, v in values.items()}
    name_val = ""
    deploy_val = suggest_deploy_dir(nodes_dir, others, None)
    managed_vals = {
        var: suggest_managed_dir(
            nodes_dir,
            others,
            None,
            deploy_val,
            var,
            is_primary=(idx == 0),
            shared_default=shared_env.get(var, ""),
        )
        for idx, var in enumerate(managed_vars)
    }
    ssh_val = ""
    helper_val = ""
    import_val = True
    shared_cfg = read_shared_node_config(nodes_dir)

    while True:
        fields = _node_form_fields(
            managed_vars,
            deploy=deploy_val,
            managed_values=managed_vals,
            ssh_user=ssh_val,
            helper_image=helper_val,
            existing_nodes=others,
            node_name=name_val,
            include_import=True,
            import_default=import_val,
        )
        answer = menu.run_dialog(
            "Add Node",
            fields,
            header="Leave SSH User and Docker Helper Image blank to use defaults.",
            footer="Tab/Shift+Tab navigate • y/n toggle • Enter confirm • Esc cancel",
            width=menu.SETTINGS_WIDTH,
        )
        if answer is None:
            return
        name_val = str(answer["name"])
        deploy_val = str(answer[DEPLOY])
        managed_vals = {var: str(answer[var]) for var in managed_vars}
        ssh_val = str(answer["ssh_user"])
        helper_val = str(answer["helper_image"])
        import_val = bool(answer.get("import_stacks", True))

        folder = nodes_dir / name_val
        if folder.exists() and any(folder.iterdir()):
            console.print(f"[red]✗ {escape(str(folder))} already exists[/]")
            continue

        host = None
        use_ssh_user(name_val, ssh_val or shared_cfg.ssh_user)
        in_cfg = in_ssh_config(name_val)
        if import_val:
            reason = ""
            try:
                host = read_host(name_val)
                if not host.docker:
                    reason = f"{name_val}: the ssh user is not in the docker group."
                elif not host.compose:
                    reason = f"{name_val}: no docker compose found on host."
            except RemoteError as exc:
                host = None
                extra = " (also not in ~/.ssh/config)" if not in_cfg else ""
                reason = f"{name_val}: not reachable{extra}: {exc}."
            if reason:
                proceed = menu.confirm(
                    f"Add {name_val} anyway (without importing)?",
                    default=False,
                    title=f"Warning: {name_val}",
                    header=(
                        f"{reason} Continuing creates nodes/{name_val}/ with an empty compose file."
                    ),
                    width=menu.SETTINGS_WIDTH,
                )
                if not proceed:
                    Remote.close_all([name_val])
                    continue
                host = None
        elif not in_cfg:
            proceed = menu.confirm(
                f"Add {name_val} anyway?",
                default=False,
                title=f"Warning: {name_val}",
                header=(
                    f"'{name_val}' was not found in ~/.ssh/config. "
                    f"Continuing creates nodes/{name_val}/ with an empty compose file."
                ),
                width=menu.SETTINGS_WIDTH,
            )
            if not proceed:
                continue

        try:
            try:
                added = add_node(
                    repo,
                    name_val,
                    deploy_val,
                    managed_vals[managed_vars[0]],
                    host,
                    others,
                    _ask_secrets,
                    ssh_val,
                    managed_dirs=managed_vals,
                )
                if helper_val:
                    write_node_config(
                        nodes_dir,
                        name_val,
                        NodeConfig(ssh_user=ssh_val, helper_image=helper_val),
                    )
            except (RemoteError, ComposeError, click.ClickException) as exc:
                console.print(f"[red]✗ {escape(str(exc))}[/]")
                continue
            _report(name_val, added)
        finally:
            Remote.close_all([name_val])
        render_checked(check_new_node(repo, name_val))
        return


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
