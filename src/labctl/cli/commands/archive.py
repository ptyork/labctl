"""See and prune labctl's archives on the nodes: labctl archive list|prune NODE[/STACK]...|all."""

from __future__ import annotations

import sys
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import timedelta
from typing import Any

import click
from rich.markup import escape

from labctl.archive import (
    DATA,
    FAILED,
    FILES,
    Entry,
    Group,
    NodeArchive,
    _norm_mount,
    filter_groups,
    group_entries,
    parse_age,
    prune_archive,
    read_node_archive,
    select,
)
from labctl.cli.common import confirm_or_yes, load_settings, services_option, target_nodes
from labctl.click import AliasedGroup, DebugOptions
from labctl.compose import ComposeError
from labctl.console import console
from labctl.node import NodeError
from labctl.remote import Remote, RemoteError
from labctl.settings import SettingsError
from labctl.text import human_size, plural

_FAILURES = (NodeError, ComposeError, RemoteError, SettingsError)

targets_argument = click.argument("targets", nargs=-1, required=True, metavar="NODE[/STACK]...|all")
mounts_option = click.option(
    "--mount",
    "-m",
    "mounts",
    multiple=True,
    metavar="MOUNT",
    help="Only data matching this container path, data key, or stamped entry (repeatable).",
)
files_option = click.option(
    "--file",
    "-f",
    "files",
    multiple=True,
    metavar="FILE",
    help="Only archived deploy files matching this name or stamped entry (repeatable).",
)


@click.group(name="archive", cls=AliasedGroup)
def archive_cmd() -> None:
    """See and prune what apply archived on the nodes.

    Help for a command: labctl archive COMMAND --help
    """


@archive_cmd.command(name="list")
@targets_argument
@services_option
@mounts_option
@files_option
@DebugOptions().options
def list_cmd(
    targets: tuple[str, ...],
    services: tuple[str, ...],
    mounts: tuple[str, ...],
    files: tuple[str, ...],
    **kwargs: Any,
) -> None:
    """Show what the nodes' archives hold (filter by NODE/STACK, -s, -m, or -f)."""
    archives, stacks_by_node, failed = _read(targets)
    try:
        shown = {
            archive.node: _shown(
                archive,
                stacks=stacks_by_node.get(archive.node, ()),
                services=services,
                mounts=mounts,
                files=files,
            )
            for archive in archives
        }
        _check_filters(archives, stacks_by_node, services, mounts, files, shown)
        _print_archives(shown)
        entries = {
            entry for groups in shown.values() for group in groups for entry in group.entries
        }
        holding = sum(1 for groups in shown.values() if groups)
        console.print(f"[bold]{_count(entries)}, {_size(entries)} on {_nodes(holding)}[/]")
    finally:
        Remote.close_all([*(archive.node for archive in archives), *failed])
    _finish(failed)


@archive_cmd.command(name="prune")
@targets_argument
@services_option
@mounts_option
@files_option
@click.option(
    "--keep",
    type=click.IntRange(min=0),
    default=1,
    show_default=True,
    help="Copies to keep of each service's container path, and of each file.",
)
@click.option(
    "--older-than",
    metavar="AGE",
    callback=lambda ctx, param, value: _age(value),
    help="Of those not kept, delete only entries older than this (30d, 12h).",
)
@click.option("--dry-run", is_flag=True, help="Only show what would be deleted.")
@click.option("--yes", "-y", is_flag=True, help="Do not ask before deleting.")
@DebugOptions().options
def prune_cmd(
    targets: tuple[str, ...],
    services: tuple[str, ...],
    mounts: tuple[str, ...],
    files: tuple[str, ...],
    keep: int,
    older_than: timedelta | None,
    dry_run: bool,
    yes: bool,
    **kwargs: Any,
) -> None:
    """Delete archived copies, keeping the newest of each. Failed copies always go.

    Filter with NODE/STACK, -s/--service, -m/--mount, or -f/--file. Passing an exact stamped
    entry path to -m or -f targets that single copy.

    This cannot be undone. It shows what it will delete and asks first.
    """
    archives, stacks_by_node, failed = _read(targets)
    try:
        shown = {
            archive.node: _shown(
                archive,
                stacks=stacks_by_node.get(archive.node, ()),
                services=services,
                mounts=mounts,
                files=files,
            )
            for archive in archives
        }
        _check_filters(archives, stacks_by_node, services, mounts, files, shown)
        doomed = {
            archive.node: select(
                group_entries(archive.entries),
                keep=keep,
                older_than=older_than,
                stacks=stacks_by_node.get(archive.node, ()),
                services=services,
                mounts=mounts,
                files=files,
            )
            for archive in archives
        }
        _print_archives(shown, doomed)
        going = {entry for entries in doomed.values() for entry in entries}
        if not going:
            console.print("[bold]Nothing to delete[/]")
        else:
            on_nodes = sum(1 for entries in doomed.values() if entries)
            all_entries = {
                entry for groups in shown.values() for group in groups for entry in group.entries
            }
            console.print(
                f"[bold]Delete {_count(going)} ({_size(going)}) on {_nodes(on_nodes)}; "
                f"keep {len(all_entries - going)}[/]"
            )
            if not dry_run:
                confirm_or_yes("Delete these entries?", yes, "Not deleted")
                failed += _delete(archives, doomed)
    finally:
        Remote.close_all([*(archive.node for archive in archives), *failed])
    _finish(failed)


def _age(value: str | None) -> timedelta | None:
    if value is None:
        return None
    try:
        return parse_age(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def _read(
    targets: Sequence[str],
) -> tuple[list[NodeArchive], dict[str, tuple[str, ...]], list[str]]:
    """What each named node's archives hold, each node's stack filters, and failed nodes."""
    settings = load_settings()
    try:
        chosen = target_nodes(targets, settings.node_names())
    except SettingsError as exc:
        raise click.ClickException(str(exc)) from exc
    stacks_by_node = {
        node: () if "" in selectors else selectors for node, selectors in chosen.items()
    }
    archives: list[NodeArchive] = []
    failed: list[str] = []
    try:
        for name in chosen:
            try:
                archives.append(read_node_archive(settings, name))
            except _FAILURES as exc:
                console.print(f"[red]{escape(str(exc))}[/]")
                failed.append(name)
    except BaseException:
        Remote.close_all(chosen)
        raise
    if not archives:  # every node failed, and each has said why
        Remote.close_all(chosen)
        _finish(failed)
    return archives, stacks_by_node, failed


def _shown(
    archive: NodeArchive,
    *,
    stacks: Collection[str] = (),
    services: Collection[str] = (),
    mounts: Collection[str] = (),
    files: Collection[str] = (),
) -> list[Group]:
    return filter_groups(
        group_entries(archive.entries),
        stacks=stacks,
        services=services,
        mounts=mounts,
        files=files,
    )


def _check_filters(
    archives: Sequence[NodeArchive],
    stacks_by_node: Mapping[str, tuple[str, ...]],
    services: Iterable[str],
    mounts: Iterable[str],
    files: Iterable[str],
    shown: dict[str, list[Group]],
) -> None:
    for archive in archives:
        wanted_stacks = stacks_by_node.get(archive.node, ())
        if not wanted_stacks:
            continue
        have = {group.stack for group in group_entries(archive.entries) if group.stack}
        missing = [stack for stack in wanted_stacks if stack not in have]
        if missing:
            hint = f" (stacks in archive: {', '.join(sorted(have))})" if have else ""
            raise click.ClickException(
                f"Nothing archived for stack {', '.join(missing)} on {archive.node}{hint}"
            )
    if not shown:
        return
    all_shown = [group for groups in shown.values() for group in groups]
    if services:
        found_services: set[str] = set()
        for group in all_shown:
            if group.service:
                found_services.add(group.service)
                if group.stack:
                    found_services.add(f"{group.stack}/{group.service}")
        unknown = sorted(set(services) - found_services)
        if unknown:
            raise click.ClickException(f"Nothing archived for {', '.join(unknown)}")
    if mounts:
        found_mounts: set[str] = set()
        for group in all_shown:
            if group.kind != DATA:
                continue
            found_mounts.add(_norm_mount(group.target))
            for entry in group.entries:
                found_mounts.add(_norm_mount(entry.name))
                found_mounts.add(entry.path)
        unknown_mounts = [m for m in dict.fromkeys(mounts) if _norm_mount(m) not in found_mounts]
        if unknown_mounts:
            raise click.ClickException(f"Nothing archived for mount {', '.join(unknown_mounts)}")
    if files:
        found_files: set[str] = set()
        for group in all_shown:
            if group.kind != FILES:
                continue
            found_files.add(group.target)
            for entry in group.entries:
                found_files.add(entry.path)
        unknown_files = [f for f in dict.fromkeys(files) if f not in found_files]
        if unknown_files:
            raise click.ClickException(f"Nothing archived for file {', '.join(unknown_files)}")


def _print_archives(
    shown: dict[str, list[Group]], doomed: dict[str, frozenset[Entry]] | None = None
) -> None:
    """Each node's groups; with ``doomed`` (prune), keep or delete on each line."""
    for node, groups in shown.items():
        console.print(f"[bold]{escape(node)}[/]")
        if not groups:
            console.print("  nothing archived")
        sections: dict[str, list[tuple[Entry, list[str]]]] = {}
        for group in groups:
            title = "files" if group.kind == FILES else group.title
            sections.setdefault(title, []).extend(
                (entry, _row(group, entry)) for entry in group.entries
            )
        for title, rows in sections.items():
            console.print(f"  [bold]{escape(title)}[/]")
            widths = [max(len(cells[col]) for _, cells in rows) for col in range(3)]
            for entry, cells in rows:
                padded = (cell.ljust(width) for cell, width in zip(cells, widths, strict=True))
                line = "  ".join(padded).rstrip()
                mark = ""
                if doomed is not None:
                    going = entry in doomed.get(node, frozenset())
                    mark = "[red]delete[/]  " if going else "[green]keep[/]    "
                console.print(f"    {mark}{escape(line)}", highlight=False, soft_wrap=True)
        console.print()


def _row(group: Group, entry: Entry) -> list[str]:
    size = human_size(entry.size) if entry.size is not None else "?"
    if group.kind == FAILED:
        return [entry.path, "", size]
    if group.kind == FILES:
        return [entry.name, entry.stamp, size]
    return [entry.stamp, entry.reason, size]


def _delete(archives: Sequence[NodeArchive], doomed: dict[str, frozenset[Entry]]) -> list[str]:
    """Delete on each node that has something to delete; returns the nodes that failed."""
    failed: list[str] = []
    for archive in archives:
        going = doomed[archive.node]
        if not going and not archive.orphans:
            continue
        try:
            prune_archive(archive, going)
        except _FAILURES as exc:
            console.print(f"[red]{escape(str(exc))}[/]")
            failed.append(archive.node)
            continue
        if going:
            console.print(
                f"[green]✓[/] {escape(archive.node)}: deleted {_count(going)} ({_size(going)})"
            )
    return failed


def _count(entries: Collection[Entry]) -> str:
    return plural(len(entries), "entry", "entries")


def _size(entries: Iterable[Entry]) -> str:
    return human_size(sum(entry.size or 0 for entry in entries))


def _nodes(count: int) -> str:
    return f"{plural(count, 'node')}"


def _finish(failed: Sequence[str]) -> None:
    if failed:
        if len(failed) > 1:
            console.print(f"[red]Failed on: {', '.join(failed)}[/]")
        sys.exit(1)
