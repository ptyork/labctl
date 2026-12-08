"""Interactive building blocks (get_rich controls). Esc cancels everywhere and returns None.

Used as get_rich's demos use them: the question is the control's own prompt ("Enter commit
message"), a title only names what a chooser chooses, and a header adds context only when needed.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from get_rich import Chooser, Confirm, Dialog, FileChooser, Input
from rich.markup import escape

from labctl.console import console

Validator = Callable[[str], str | None]

# Standard constrained box width for settings/secrets screens and prompts.
SETTINGS_WIDTH = 80
# High-contrast text styles (well above grey60; never dim on dark backgrounds).
SECONDARY = "grey70"
VALUE = "bright_white"

_CHOOSER_STYLES: dict[str, Any] = {
    "show_border": True,
    "border_style": "bright_cyan",
    "header_style": SECONDARY,
    "footer_style": VALUE,
    "error_style": "bold bright_white on dark_red",
}
_INPUT_STYLES: dict[str, Any] = {
    "show_border": True,
    "border_style": "bright_cyan",
    "header_style": SECONDARY,
    "prompt_style": "bold bright_cyan",
    "prompt_char_style": VALUE,
    "input_style": VALUE,
    "caret_style": "blink bright_white on deep_sky_blue4",
    "caret_mode": "block",
    "error_style": "bold bright_white on dark_red",
    "footer_style": VALUE,
}
_CONFIRM_STYLES: dict[str, Any] = {
    "show_border": True,
    "border_style": "bright_cyan",
    "header_style": SECONDARY,
    "prompt_style": "bold bright_white",
    "footer_style": VALUE,
}
_INLINE_CONFIRM_STYLES: dict[str, Any] = {
    "show_border": False,
    "header_style": SECONDARY,
    "prompt_style": "bold bright_white",
    "footer_style": VALUE,
}
_DANGER_CONFIRM_STYLES: dict[str, Any] = {
    "show_border": True,
    "border_style": "bold bright_red",
    "header_style": VALUE,
    "prompt_style": "bold bright_yellow",
    "footer_style": "bright_yellow",
}
_DIALOG_STYLES: dict[str, Any] = {
    "show_border": True,
    "border_style": "bright_cyan",
    "header_style": SECONDARY,
    "footer_style": VALUE,
    "error_style": "bold bright_white on dark_red",
    "active_control_background": "deep_sky_blue4",
    "show_control_separator": False,
}
_DIALOG_INPUT_STYLES: dict[str, Any] = {
    "show_border": False,
    "prompt_style": "bold bright_white",
    "prompt_char": ": ",
    "prompt_char_style": VALUE,
    "input_style": VALUE,
    "caret_style": "blink bold black on bright_yellow",
    "caret_mode": "block",
    "error_style": "bold bright_white on dark_red",
}
_DIALOG_CONFIRM_STYLES: dict[str, Any] = {
    "show_border": False,
    "prompt_style": "bold bright_cyan",
    "choice_style": VALUE,
    "selection_style": "bold bright_white",
}


def _box_width(width: int | None) -> int | None:
    if width is None:
        return None
    return min(width, max(console.width, 40))


def _header(text: str) -> str | None:
    return f"{text}\n" if text else None


def rows(pairs: Sequence[tuple[str, str]]) -> list[str]:
    """Two aligned columns as chooser options: the name in bold, then its value."""
    width = max((len(name) for name, _ in pairs), default=0)
    return [f"[bold]{escape(name.ljust(width))}[/]  {value}" for name, value in pairs]


def choose(
    title: str,
    options: Sequence[str],
    selected: int = 0,
    header: str = "",
    *,
    width: int | None = None,
) -> int | None:
    """Index of the chosen option (options are Rich markup)."""
    control = Chooser(
        choices=list(options),
        selected_index=selected,
        console=console,
        title_text=title,
        header_text=_header(header),
        width=_box_width(width),
        styles=_CHOOSER_STYLES,
    )
    _, index = control.run()
    return None if index is None else int(index)


def choose_action(
    title: str,
    options: Sequence[str],
    *,
    actions: Mapping[str, str] = {},
    footer: str = "",
    selected: int = 0,
    header: str = "",
    empty_label: str = "(none)",
    index_actions: Collection[str] = (),
    width: int | None = None,
) -> tuple[str | None, int | None]:
    """Chooser with custom action hotkeys.

    Returns ``("select", index)`` on Enter, ``(action_name, index)`` on a bound hotkey (``index``
    is ``None`` when ``options`` is empty), or ``(None, None)`` on Esc.
    """
    empty = not options
    choices = [f"[{SECONDARY}]{escape(empty_label)}[/]"] if empty else list(options)
    clamped = 0 if empty else max(0, min(selected, len(choices) - 1))
    triggered: list[tuple[str, int | None]] = []

    def on_key(key: str, chooser: Chooser) -> str | None:
        act = actions.get(key)
        if act is None and len(key) == 1:
            act = actions.get(key.lower())
        if act is not None:
            if empty and act in index_actions:
                return None
            idx = None if empty else int(chooser._highlighted_index)
            triggered.append((act, idx))
            cancel_keys = chooser.keybindings.get("cancel", ["ESC"])
            return str(cancel_keys[0]) if cancel_keys else "ESC"
        if empty and key in chooser.keybindings.get("confirm", []):
            return None
        return key

    control = Chooser(
        choices=choices,
        selected_index=clamped,
        console=console,
        title_text=title,
        header_text=_header(header),
        footer_text=footer or None,
        width=_box_width(width),
        styles=_CHOOSER_STYLES,
        on_key=on_key,
    )
    _, index = control.run()
    if triggered:
        return triggered[0]
    if index is None or empty:
        return None, None
    return "select", int(index)


def _yes_no_on_key(*, submit: bool) -> Callable[[str, Confirm], str | None]:
    """Key handler mapping y/Y -> Yes (index 0) and n/N -> No (index 1)."""

    def on_key(key: str, ctrl: Confirm) -> str | None:
        low = key.lower() if len(key) == 1 else ""
        if low == "y":
            ctrl.highlighted_index = 0
            return "ENTER" if submit else None
        if low == "n":
            ctrl.highlighted_index = 1
            return "ENTER" if submit else None
        return key

    return on_key


def confirm(
    prompt: str,
    *,
    default: bool = False,
    title: str = "",
    header: str = "",
    width: int | None = None,
    danger: bool = False,
) -> bool | None:
    """Yes or No; None when cancelled. Borderless when ``title`` is unset (unless ``danger``)."""
    styles = (
        _DANGER_CONFIRM_STYLES if danger else _CONFIRM_STYLES if title else _INLINE_CONFIRM_STYLES
    )
    control = Confirm(
        prompt=prompt,
        choices=["Yes", "No"],
        default_index=0 if default else 1,
        console=console,
        title_text=title or None,
        header_text=_header(header),
        footer_text="y/n • ←/→ select • Enter confirm • Esc cancel" if (title or danger) else None,
        width=_box_width(width),
        styles=styles,
        on_key=_yes_no_on_key(submit=True),
    )
    _, index = control.run()
    return None if index is None else index == 0


def edit_text(
    prompt: str,
    value: str = "",
    *,
    title: str = "",
    header: str = "",
    validators: Sequence[Validator] = (),
    width: int | None = SETTINGS_WIDTH,
) -> str | None:
    """The answer to ``prompt``, starting from ``value``."""
    control = Input(
        prompt=prompt,
        default_value=value,
        validators=list(validators),
        console=console,
        title_text=title or None,
        header_text=_header(header),
        width=_box_width(width),
        styles=_INPUT_STYLES,
    )
    answer = control.run()
    return None if answer is None else str(answer)


def choose_dir(
    title: str,
    initial: str,
    *,
    header: str = "",
    footer: str = "↑/↓ navigate • Enter open dir • SELECT to choose • Esc cancel",
    width: int | None = SETTINGS_WIDTH,
) -> Path | None:
    start = Path(initial).expanduser() if initial else Path.home()
    while not start.is_dir() and start != start.parent:
        start = start.parent
    control = FileChooser(
        initial_path=start,
        choose_dirs=True,
        exclude_hidden=True,
        console=console,
        title_text=title,
        header_text=_header(header),
        footer_text=footer or None,
        width=_box_width(width),
        styles=_CHOOSER_STYLES,
    )
    chosen = control.run()
    return None if chosen is None else Path(chosen)


@dataclass(frozen=True)
class FormField:
    """One field in a multi-field ``run_dialog`` form."""

    key: str
    prompt: str
    default: str = ""
    validators: Sequence[Validator] = ()
    is_bool: bool = False
    default_bool: bool = True


def run_dialog(
    title: str,
    fields: Sequence[FormField],
    *,
    header: str = "",
    footer: str = "",
    width: int | None = SETTINGS_WIDTH,
) -> dict[str, str | bool] | None:
    """Bordered multi-field form dialog (Tab/Shift+Tab between fields, then Save or Cancel)."""
    dialog = Dialog(
        console=console,
        title_text=title,
        header_text=_header(header),
        footer_text=footer or None,
        width=_box_width(width),
        styles=_DIALOG_STYLES,
    )
    text_width = max((len(f.prompt) for f in fields if not f.is_bool), default=0)
    for field in fields:
        if field.is_bool:
            dialog.add_control(
                field.key,
                Confirm(
                    prompt=field.prompt,
                    choices=["Yes", "No"],
                    default_index=0 if field.default_bool else 1,
                    styles=_DIALOG_CONFIRM_STYLES,
                    on_key=_yes_no_on_key(submit=False),
                ),
            )
        else:
            dialog.add_control(
                field.key,
                Input(
                    prompt=field.prompt.ljust(text_width),
                    default_value=field.default,
                    validators=list(field.validators),
                    styles=_DIALOG_INPUT_STYLES,
                ),
            )
    raw = dialog.run()
    if raw is None:
        return None
    result: dict[str, str | bool] = {}
    for field in fields:
        val = raw.get(field.key)
        if field.is_bool:
            result[field.key] = isinstance(val, tuple) and len(val) > 1 and val[1] == 0
        else:
            result[field.key] = "" if val is None else str(val).strip()
    return result
