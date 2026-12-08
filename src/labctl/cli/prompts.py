"""What plan and apply ask in a terminal: missing node.env values and secrets, and which
archived copy to restore."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from rich.markup import escape

from labctl.bundle import REQUIRED_VARS
from labctl.cli import menu
from labctl.console import console
from labctl.envfile import MissingVar
from labctl.restore import Copy


def ask_restore(service: str, node: str, copies: Sequence[Copy]) -> Copy | None:
    """In a terminal: which archived copy to restore, or none (Esc: the newest)."""
    options = [f"Restore {escape(copy.describe())}" for copy in copies] + ["Start it empty"]
    index = menu.choose(
        f"{escape(service)} is added to {escape(node)}: restore its data?",
        options,
        header="Archived copies of its data exist. Esc restores the newest.",
    )
    if index is None:
        return copies[0]
    return None if index == len(copies) else copies[index]


def prompt_missing_vars(node: str, missing: Sequence[MissingVar]) -> dict[str, str]:
    """Ask for all missing variables for ``node`` in a single multi-field dialog."""
    if not missing:
        return {}
    has_secrets = any(item.secret for item in missing)
    has_regular = any(not item.secret for item in missing)
    if has_secrets and has_regular:
        where = f"Secrets save to secrets.toml; others to nodes/{node}/node.env."
    elif has_secrets:
        where = "Values save to secrets.toml (0600, outside git)."
    else:
        where = f"Values save to nodes/{node}/node.env."
    fields = [
        menu.FormField(
            key=item.name,
            prompt=f"{item.name} (secret)" if item.secret else item.name,
            default="" if item.secret else item.suggestion,
            validators=[_optional_absolute_path] if _is_path_var(item.name) else (),
        )
        for item in missing
    ]
    answers = menu.run_dialog(
        f"Missing Variables: {node}",
        fields,
        header=f"{where} Leave blank or press Esc to skip.",
        width=menu.SETTINGS_WIDTH,
    )
    if answers is None:
        names = ", ".join(item.name for item in missing)
        console.print(f"[yellow]![/] {node}: skipped {escape(names)}")
        return {}
    provided: dict[str, str] = {}
    for item in missing:
        val = str(answers.get(item.name, "")).strip()
        if not val:
            console.print(f"[yellow]![/] {node}: {escape(item.name)} skipped")
            continue
        provided[item.name] = val
        if item.secret:
            console.print(f"[green]✓[/] {node}: {escape(item.name)} saved to secrets.toml")
        else:
            console.print(
                f"[green]✓[/] {node}: {escape(item.name)} = {escape(val)}, "
                f"saved to nodes/{node}/node.env"
            )
    return provided


def prompt_value(node: str, name: str, secret: bool, suggestion: str) -> str | None:
    """Ask for a missing variable. Esc skips it (the plan then reports it as missing)."""
    where = "secrets.toml" if secret else f"nodes/{node}/node.env"
    validators: list[Callable[[str], str | None]] = [_required]
    if _is_path_var(name):
        validators.append(_absolute_path)
    answer = menu.edit_text(
        f"Value for {name} on {node}",
        suggestion,
        header=f"{node}'s compose files use it and nothing sets it. Saved to {where}; Esc skips.",
        validators=validators,
    )
    if answer is None:
        console.print(f"[yellow]![/] {node}: {name} skipped")
        return None
    if secret:
        console.print(f"[green]✓[/] {node}: {name} saved to {where}")
    else:
        console.print(f"[green]✓[/] {node}: {name} = {escape(answer)}, saved to {where}")
    return answer


def _is_path_var(name: str) -> bool:
    return name in REQUIRED_VARS or name.endswith(("_DIR", "_HOME", "_PATH"))


def _required(value: str) -> str | None:
    return None if value.strip() else "A value is required (Esc to skip)"


def _absolute_path(value: str) -> str | None:
    return None if value.startswith("/") else "Must be an absolute path on the node"


def _optional_absolute_path(value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("/"):
        return None
    return "Must be an absolute path on the node"
