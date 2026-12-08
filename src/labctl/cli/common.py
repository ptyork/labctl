"""What several commands share: finding the settings, naming nodes, asking before a change."""

from __future__ import annotations

import sys
from collections.abc import Sequence

import click
from rich.markup import escape

from labctl.cli import menu
from labctl.console import console
from labctl.docker import set_helper_images
from labctl.remote import set_ssh_users
from labctl.settings import (
    LAB_CONFIG_ENV,
    SETTINGS,
    LabConfigUnset,
    Setting,
    Settings,
    SettingsError,
    check_value,
    config_file,
    node_configs,
    read_config,
    read_shared_node_config,
    write_config,
)
from labctl.state import ALL

#############################################################################

# The terminal

#############################################################################


def is_terminal() -> bool:
    """Whether a person is at the keyboard and reads the output: questions may be asked."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def confirm_or_yes(question: str, yes: bool, refused: str, about: str = "") -> None:
    """
    Ask before a change, unless ``--yes`` was given.

    Args:
        question (str):
            The question (default answer: No).
        yes (bool):
            ``--yes``: nothing is asked.
        refused (str):
            The error when the answer is No ("Not deleted").
        about (str):
            Said before the question (default: a blank line).

    Raises:
        click.ClickException:
            The answer was No, or there is no terminal to ask in.
    """
    if yes:
        return
    if not is_terminal():
        raise click.ClickException("Confirm in a terminal, or pass --yes")
    console.print(about)
    if not menu.confirm(question):
        raise click.ClickException(refused)


#############################################################################

# Settings

#############################################################################


def load_settings() -> Settings:
    """Settings for a command. With no usable lab config, a terminal is asked to choose one (and
    it is saved to labctl.toml); anywhere else that is an error."""
    try:
        return _apply_node_configs(Settings.load())
    except LabConfigUnset as exc:
        if not is_terminal():
            raise click.ClickException(
                f"{exc}. Set {LAB_CONFIG_ENV}, run 'labctl settings set lab_config DIR', "
                "or set one up with 'labctl init DIR'"
            ) from exc
        console.print(f"[yellow]{escape(str(exc))}[/]")
        setting = SETTINGS["lab_config"]
        chosen = edit_setting(setting, read_config(config_file()).get(setting.name, ""))
        if chosen is None:
            raise click.ClickException("No lab config chosen") from exc
        problem = check_value(setting, chosen)
        if problem:
            raise click.ClickException(f"{problem} ('labctl init DIR' sets one up)") from exc
        save_setting(setting, chosen)
    except SettingsError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        return _apply_node_configs(Settings.load())
    except SettingsError as exc:
        raise click.ClickException(str(exc)) from exc


def _apply_node_configs(settings: Settings) -> Settings:
    """Apply node.toml settings (ssh_user, helper_image) and controller defaults for this run."""
    try:
        nodes = settings.node_names()
    except SettingsError:
        set_ssh_users({})
        set_helper_images(default=settings.helper_image, override=settings.helper_image_override)
        return settings  # no nodes/: the command says so where it matters
    try:
        shared = read_shared_node_config(settings.nodes_dir)
        configs = node_configs(settings.nodes_dir, nodes)
    except SettingsError as exc:
        raise click.ClickException(str(exc)) from exc
    set_ssh_users({node: cfg.ssh_user for node, cfg in configs.items() if cfg.ssh_user})
    set_helper_images(
        default=settings.helper_image,
        nodes={node: cfg.helper_image for node, cfg in configs.items()},
        shared=shared.helper_image,
        override=settings.helper_image_override,
    )
    return settings


def edit_setting(
    setting: Setting, current: str, *, width: int | None = menu.SETTINGS_WIDTH
) -> str | None:
    title = setting.label or setting.name
    if setting.is_dir:
        chosen = menu.choose_dir(title, current, header=setting.description, width=width)
        return None if chosen is None else str(chosen)
    hint = (
        f"{setting.description} (leave blank to use the default)."
        if not setting.required and setting.default
        else setting.description
    )
    return menu.edit_text(
        title,
        current,
        title=title,
        header=hint,
        validators=[lambda v: check_value(setting, v)],
        width=width,
    )


def save_setting(setting: Setting, value: str) -> None:
    path = config_file()
    values = read_config(path)
    cleaned = value.strip()
    if cleaned:
        values[setting.name] = cleaned
    else:
        values.pop(setting.name, None)
    write_config(path, values)
    if cleaned:
        console.print(
            f"[green]✓[/] {setting.name} = {escape(cleaned)}, saved to {escape(str(path))}"
        )
    elif setting.default:
        console.print(f"[green]✓[/] {setting.name} reset to default in {escape(str(path))}")
    else:
        console.print(f"[green]✓[/] {setting.name} unset in {escape(str(path))}")


#############################################################################

# Naming nodes and services

#############################################################################

services_option = click.option(
    "--service",
    "-s",
    "services",
    multiple=True,
    metavar="SERVICE",
    help="Only this service (repeatable).",
)


def target_nodes(targets: Sequence[str], names: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """Node -> the stacks named on it ("" for all of them), in the order given."""
    if ALL in names:
        raise SettingsError(f"a node may not be called '{ALL}'")
    if ALL in targets:
        if len(targets) > 1:
            raise SettingsError(f"'{ALL}' already means every node")
        return {name: ("",) for name in names}
    chosen: dict[str, tuple[str, ...]] = {}
    for target in targets:
        node, _, selector = target.partition("/")
        if node == ALL:
            raise SettingsError("a stack can only be named with its node")
        if node not in names:
            raise SettingsError(f"Unknown node '{node}'. Nodes: {', '.join(names)}")
        if selector not in chosen.get(node, ()):
            chosen[node] = (*chosen.get(node, ()), selector)
    return chosen
