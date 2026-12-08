from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import click


class AliasedGroup(click.Group):
    def __init__(
        self,
        *args: Any,
        sections: Sequence[tuple[str, Sequence[str]]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._sections = sections

    def get_command(
        self,
        ctx: click.Context,
        cmd_name: str,
    ) -> click.Command | None:
        rv = super().get_command(ctx, cmd_name)
        if rv is not None:
            return rv

        matches = [x for x in self.list_commands(ctx) if x.startswith(cmd_name)]
        if not matches:
            return None
        if len(matches) == 1:
            return click.Group.get_command(self, ctx, matches[0])

        ctx.fail(f"Too many matches: {', '.join(sorted(matches))}")

    def resolve_command(
        self,
        ctx: click.Context,
        args: list[str],
    ) -> tuple[str | None, click.Command | None, list[str]]:
        # Always return the full command name.
        _, cmd, args = super().resolve_command(ctx, args)
        if cmd is None:
            return None, None, args
        return cmd.name, cmd, args

    def format_commands(
        self,
        ctx: click.Context,
        formatter: click.HelpFormatter,
    ) -> None:
        if not self._sections:
            super().format_commands(ctx, formatter)
            return

        available: dict[str, click.Command] = {}
        for subcommand in self.list_commands(ctx):
            cmd = self.get_command(ctx, subcommand)
            if cmd is not None and not cmd.hidden:
                available[subcommand] = cmd
        if not available:
            return

        width = max(len(name) for name in available)
        limit = formatter.width - 6 - width
        seen: set[str] = set()
        for title, names in self._sections:
            rows = [
                (name.ljust(width), available[name].get_short_help_str(limit))
                for name in names
                if name in available
            ]
            seen.update(name for name in names if name in available)
            if rows:
                with formatter.section(title):
                    formatter.write_dl(rows)

        rest = [
            (name.ljust(width), cmd.get_short_help_str(limit))
            for name, cmd in available.items()
            if name not in seen
        ]
        if rest:
            with formatter.section("Other"):
                formatter.write_dl(rest)
