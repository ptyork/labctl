"""Node-level management and inspection commands: labctl node COMMAND ..."""

from __future__ import annotations

import click

from labctl.click import AliasedGroup

from .add import add_cmd
from .ports import ports_cmd
from .remove import remove_cmd
from .unlock import unlock_cmd


@click.group(name="node", cls=AliasedGroup)
def node_cmd() -> None:
    """Manage and inspect homelab nodes.

    Add or remove nodes from the lab config, inspect host ports, or clear a stale apply lock.
    Help for a command: labctl node COMMAND --help
    """


node_cmd.add_command(add_cmd)
node_cmd.add_command(remove_cmd)
node_cmd.add_command(ports_cmd)
node_cmd.add_command(unlock_cmd)
