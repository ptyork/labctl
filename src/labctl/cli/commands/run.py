"""labctl run [[FOLDER] NAME [ARGS]...]: list the lab's own scripts, or run one (labctl.scripts)."""

from __future__ import annotations

import signal
import subprocess
import sys

import click
from craftable import get_table
from rich.markup import escape

from labctl.console import console
from labctl.scripts import ScriptError, Scripts, load
from labctl.settings import config_file, read_scripts


@click.command(
    name="run",
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.argument("words", nargs=-1, type=click.UNPROCESSED, metavar="[[FOLDER] NAME [ARGS]...]")
def run_cmd(words: tuple[str, ...]) -> None:
    """Run one of the lab's own scripts from any folder, or list them (no NAME).

    The folders are named in labctl.toml's [scripts] table (`infra = "~/homelab/infra/scripts"`); a
    script is an executable file there, named without its extension. With more than one folder,
    write the folder's name first (`labctl run infra update_caddy`), or leave it out when the name
    is unique. A name may be shortened word by word, the last word only (`update_ca`). Everything
    after the name goes to the script, options included; its exit status is labctl's.
    """
    path = config_file()
    folders = read_scripts(path)
    if not folders:
        raise click.ClickException(
            f'No script folders: add a [scripts] table to {path}, e.g. infra = "~/infra/scripts"'
        )
    scripts = load(folders)
    if not words:
        _show(scripts)
        return
    try:
        script, args = scripts.find(words)
    except ScriptError as exc:
        raise click.ClickException(str(exc)) from exc
    sys.exit(_run([str(script.path), *args]))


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


def _show(scripts: Scripts) -> None:
    for folder in scripts.missing:
        console.print(
            f"[yellow]![/] {escape(folder)}: no folder {escape(str(scripts.folders[folder]))}"
        )
    if not scripts.scripts:
        console.print("No scripts (executable files) in the script folders")
        return
    rows = [
        [s.command(scripts.qualified), s.description]
        for s in sorted(scripts.scripts, key=lambda s: (s.folder, s.name))
    ]
    console.print(
        get_table(
            rows,
            header_row=["Script", "Description"],
            col_defs=["", "A"],
            table_width=max(console.width - 2, 50),
        ),
        markup=False,
    )
    if scripts.qualified:
        for folder, path in scripts.folders.items():
            if folder not in scripts.missing:
                console.print(f"  {escape(folder)}: {escape(str(path))}")
