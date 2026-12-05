"""labctl run [[FOLDER] NAME [ARGS]...]: the lab's own scripts (labctl.scripts) as subcommands.

`run` is a click group whose commands are the scripts, found when it runs: `labctl run` is its help,
listing them; `labctl run NAME --help` is the script's header comment; any other words after NAME
go to the script untouched.
"""

from __future__ import annotations

import signal
import subprocess

import click

from labctl.scripts import Script, ScriptError, Scripts, load
from labctl.settings import config_file, read_scripts

_HELP = """Run one of the lab's own scripts from any folder.

The folders are named in labctl.toml's [scripts] table (`infra = "~/homelab/infra/scripts"`); a
script is an executable file there, named without its extension. With more than one folder,
write the folder's name first (`labctl run infra update_caddy`), or leave it out when the name
is unique. A name may be shortened word by word, the last word only (`update_ca`). Everything
after the name goes to the script, options included; its exit status is labctl's.

\b
Help for a script (its header comment): labctl run NAME --help
The script's own --help:                labctl run NAME -- --help
"""


def _scripts(ctx: click.Context) -> Scripts:
    """The scripts in the configured folders, loaded once per run."""
    root = ctx.find_root()
    if "labctl.scripts" not in root.meta:
        path = config_file()
        folders = read_scripts(path)
        if not folders:
            example = 'infra = "~/infra/scripts"'
            raise click.ClickException(
                f"No script folders: add a [scripts] table to {path}, e.g. {example}"
            )
        root.meta["labctl.scripts"] = load(folders)
    scripts: Scripts = root.meta["labctl.scripts"]
    return scripts


class ScriptCommand(click.Command):
    """One script: its words go to it as they are; `--help` right after its name is its header."""

    def __init__(self, script: Script, scripts: Scripts) -> None:
        super().__init__(
            name=script.command(scripts.qualified),
            help=scripts.help(script) or script.description,
            short_help=script.description,
            callback=self._call,
            params=[click.Argument(["args"], nargs=-1, type=click.UNPROCESSED)],
            context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
        )
        self.script = script

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # Only `--help` right after the name is labctl's; every other word is the script's, as
        # it is (click would still take --help after an option it does not know). A first `--`
        # is dropped: `labctl run NAME -- --help` is the script's own --help.
        if args[:1] == ["--help"]:
            return super().parse_args(ctx, args)
        ctx.params = {"args": tuple(args[1:] if args[:1] == ["--"] else args)}
        ctx.args = []
        return []

    def _call(self, args: tuple[str, ...]) -> None:
        click.get_current_context().exit(_run([str(self.script.path), *args]))

    def format_usage(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        formatter.write_usage(f"labctl run {self.name}", "[ARGS]...")

    def format_help_text(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        # The header as the script's author laid it out: never rewrapped.
        if not self.help:
            return
        formatter.write_paragraph()
        with formatter.indentation():
            for line in self.help.splitlines():
                formatter.write(f"{' ' * formatter.current_indent}{line}".rstrip() + "\n")
        formatter.write_paragraph()
        with formatter.indentation():
            formatter.write_text(f"Path: {self.script.path}")

    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        pass  # its options are the script's, in its header


class ScriptsGroup(click.Group):
    """The scripts as commands, found in the configured folders each time labctl runs."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        scripts = _scripts(ctx)
        return [s.command(scripts.qualified) for s in _sorted(scripts)]

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        scripts = _scripts(ctx)
        try:
            script, _ = scripts.find(cmd_name.split())
        except ScriptError:
            return None
        return ScriptCommand(script, scripts)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        # `[FOLDER] NAME`, shortened or not (labctl.scripts' rules), not click's one exact word.
        scripts = _scripts(ctx)
        try:
            script, rest = scripts.find(args)
        except ScriptError as exc:
            raise click.ClickException(str(exc)) from exc
        command = ScriptCommand(script, scripts)
        return command.name, command, rest

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        try:
            scripts = _scripts(ctx)
        except click.ClickException as exc:
            formatter.write_paragraph()
            formatter.write_text(exc.message)
            return
        rows = [(s.command(scripts.qualified), s.description) for s in _sorted(scripts)]
        with formatter.section("Commands"):
            if rows:
                formatter.write_dl(rows)
            else:
                formatter.write_text("None: no executable files in the script folders.")
        with formatter.section("Folders"):
            formatter.write_dl(
                [
                    (name, str(path) + (" (missing)" if name in scripts.missing else ""))
                    for name, path in scripts.folders.items()
                ]
            )


def _sorted(scripts: Scripts) -> list[Script]:
    return sorted(scripts.scripts, key=lambda s: (s.folder, s.name))


@click.group(
    name="run",
    cls=ScriptsGroup,
    help=_HELP,
    short_help="Run the lab's own scripts (labctl run lists them).",
    invoke_without_command=True,
    subcommand_metavar="[FOLDER] NAME [ARGS]...",
)
@click.pass_context
def run_cmd(ctx: click.Context) -> None:
    if ctx.invoked_subcommand is None:  # the list: this help, exit status 0
        click.echo(ctx.get_help())


def _run(command: list[str]) -> int:
    """Run COMMAND in this terminal; its exit status (128 + N when signal N ended it).

    Ctrl+C reaches the script, not labctl: it decides what an interrupt means, and labctl waits.
    """
    previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        status = subprocess.run(command, check=False).returncode
    except OSError as exc:
        raise click.ClickException(f"Could not run {command[0]}: {exc.strerror or exc}") from exc
    finally:
        signal.signal(signal.SIGINT, previous)
    return 128 - status if status < 0 else status
