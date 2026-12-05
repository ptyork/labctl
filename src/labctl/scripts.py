"""The lab's own scripts, run through labctl (`labctl run`): one tool for everything, from anywhere.

labctl.toml names the folders that hold them, each under a short name:

    [scripts]
    infra = "~/dev/homelab/infra/scripts"

A script is an executable file in one of them (not hidden; a file without the exec bit, like a
helper that is only sourced, is left out). It is named by its file name without the extension
(`update_caddy.sh` is `update_caddy`); two files in one folder with the same name (`abc.sh`,
`abc.py`) keep their extensions. With more than one folder, a name is written with its folder's:
`infra update_caddy`. Its description is the first sentence of the comment (or Python docstring)
at its top.

Finding one (`find`): its exact name, else the one name that starts the same way, word by word,
where words are split on `_` and `-` and only the last may be shortened: `update_pr` finds
`update_proxy`, `update` finds `update_proxy` when nothing else starts with `update`, but
`date_pr` and `up_pr` find nothing. A folder's name may be left out when the name is unique.
"""

from __future__ import annotations

import os
import re
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

# Comments at the top that are directives, not a description.
_DIRECTIVES = re.compile(
    r"^(shellcheck|-\*-|vim?:|type:|noqa|pyright:|fmt:|ruff:|mypy:|pylint:|eslint)", re.IGNORECASE
)
_COMMENT = re.compile(r"^\s*(#+|//)(?P<text>.*)$")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")
_HEAD_BYTES = 4096
_DESCRIPTION_MAX = 120


class ScriptError(Exception):
    pass


@dataclass(frozen=True)
class Script:
    folder: str  # the folder's short name in labctl.toml
    name: str  # what is typed: the file name without its extension, unless that is ambiguous
    path: Path
    description: str

    def command(self, qualified: bool) -> str:
        """How it is written: `name`, or `folder name` when there is more than one folder."""
        return f"{self.folder} {self.name}" if qualified else self.name


@dataclass(frozen=True)
class Scripts:
    folders: dict[str, Path]  # short name -> folder, as configured
    scripts: tuple[Script, ...]
    missing: tuple[str, ...] = ()  # configured folders that are not there

    @property
    def qualified(self) -> bool:
        """More than one folder: names are written with their folder's."""
        return len(self.folders) > 1

    def find(self, words: Sequence[str]) -> tuple[Script, list[str]]:
        """The script WORDS name, and the arguments after it.

        WORDS is `NAME ARGS...`, or `FOLDER NAME ARGS...` with more than one folder. A first
        word that is a folder's name is taken as one when the next word names a script in it.
        """
        if not words:
            raise ScriptError("No script named")
        if self.qualified and len(words) >= 2 and words[0] in self.folders:
            inside = [s for s in self.scripts if s.folder == words[0]]
            found = _match(words[1], inside)
            if len(found) == 1:
                return found[0], list(words[2:])
            if found:
                raise ScriptError(self._ambiguous(words[1], found))
        found = _match(words[0], list(self.scripts))
        if len(found) == 1:
            return found[0], list(words[1:])
        if found:
            raise ScriptError(self._ambiguous(words[0], found))
        raise ScriptError(f"No script '{words[0]}' (labctl run lists them)")

    def help(self, script: Script) -> str:
        """SCRIPT's header comment, where a script's file name (`scripts/update_caddy.sh`) is
        written as its command (`labctl run update_caddy`)."""
        text = header(script.path)
        for other in sorted(self.scripts, key=lambda s: -len(s.path.name)):
            name = re.escape(other.path.name)
            text = re.sub(
                rf"(?<![\w./~-])[\w./~-]*(?<![\w.~-]){name}(?![\w-]|\.\w)",
                f"labctl run {other.command(self.qualified)}",
                text,
            )
        return text

    def _ambiguous(self, query: str, found: Sequence[Script]) -> str:
        names = ", ".join(sorted(s.command(self.qualified) for s in found))
        return f"'{query}' could be any of: {names}"


def load(folders: Mapping[str, str]) -> Scripts:
    """The scripts in FOLDERS (short name -> path, as in labctl.toml's [scripts])."""
    paths = {name: Path(path).expanduser() for name, path in folders.items()}
    scripts: list[Script] = []
    missing: list[str] = []
    for folder, path in paths.items():
        if not path.is_dir():
            missing.append(folder)
            continue
        scripts += scan(folder, path)
    return Scripts(paths, tuple(scripts), tuple(missing))


def scan(folder: str, path: Path) -> list[Script]:
    """The executable files in PATH, named without their extension unless two would share one."""
    files = sorted(
        entry
        for entry in path.iterdir()
        if not entry.name.startswith(".") and entry.is_file() and os.access(entry, os.X_OK)
    )
    stems: dict[str, int] = {}
    for entry in files:
        stems[entry.stem] = stems.get(entry.stem, 0) + 1
    return [
        Script(
            folder,
            entry.stem if stems[entry.stem] == 1 else entry.name,
            entry,
            describe(entry),
        )
        for entry in files
    ]


def _head(path: Path) -> list[str]:
    """PATH's first lines, without its #! line; [] for a binary or a file that cannot be read."""
    try:
        with path.open("rb") as handle:
            head = handle.read(_HEAD_BYTES)
    except OSError:
        return []
    if b"\0" in head:  # a binary
        return []
    lines = head.decode("utf-8", errors="replace").splitlines()
    if lines and lines[0].startswith("#!"):
        lines = lines[1:]
    return lines


def header(path: Path) -> str:
    """The whole comment (or Python docstring) at the top of PATH, without the comment markers,
    its layout kept: the script's help (`labctl run NAME --help`). "" if none."""
    lines = _head(path)
    found: list[str] = []
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    for index in range(start, len(lines)):
        comment = _COMMENT.match(lines[index])
        if comment is None:
            if not found:
                found = _docstring(lines[index:], whole=True)
            break
        text = comment.group("text")
        text = text[1:] if text.startswith(" ") else text
        if not found and _DIRECTIVES.match(text.strip()):
            continue
        found.append(text.rstrip())
    while found and not found[-1]:
        found.pop()
    return "\n".join(found)


def describe(path: Path) -> str:
    """The first sentence of the comment (or Python docstring) at the top of PATH; "" if none."""
    lines = _head(path)
    paragraph: list[str] = []
    for index, line in enumerate(lines):
        if not line.strip():
            if paragraph:
                break
            continue
        comment = _COMMENT.match(line)
        if comment is None:
            if not paragraph:
                paragraph = _docstring(lines[index:])
            break
        text = comment.group("text")
        if not text.strip():  # an empty comment line ends a paragraph
            if paragraph:
                break
            continue
        if not paragraph and _DIRECTIVES.match(text.strip()):
            continue
        if paragraph and text.startswith(("   ", "\t")):  # an indented list or usage block
            break
        paragraph.append(text.strip())
    return _first_sentence(" ".join(paragraph))


def _docstring(lines: Sequence[str], whole: bool = False) -> list[str]:
    """The first paragraph of a Python docstring starting LINES, if one does; with WHOLE, all
    of it (its indentation kept, less what every line shares)."""
    first = lines[0].strip() if lines else ""
    quote = next((q for q in ('"""', "'''") if first.lstrip("rRuU").startswith(q)), None)
    if quote is None:
        return []
    found: list[str] = []
    rest = first.lstrip("rRuU")[3:]
    for line in [rest, *lines[1:]]:
        text, closed = line.split(quote, 1)[0], quote in line
        if whole:
            found.append(text.rstrip())
        elif not text.strip():
            if found or closed:
                break
        else:
            found.append(text.strip())
        if closed:
            break
    if whole and found:
        first, others = found[0].strip(), textwrap.dedent("\n".join(found[1:])).splitlines()
        found = ([first] if first else []) + others
        while found and not found[0]:
            found.pop(0)
    return found


def _first_sentence(text: str) -> str:
    sentence = _SENTENCE_END.split(text, maxsplit=1)[0].strip().rstrip(":").strip()
    if len(sentence) > _DESCRIPTION_MAX:
        sentence = sentence[: _DESCRIPTION_MAX - 1].rstrip() + "…"
    return sentence


def _words(name: str) -> list[str]:
    return re.split(r"[_-]", name.lower())


def _match(query: str, scripts: Sequence[Script]) -> list[Script]:
    """Exact matches (by name, or by file name), else word-by-word prefix matches."""
    wanted = query.lower().replace("-", "_")
    exact = [
        s
        for s in scripts
        if wanted in (s.name.lower().replace("-", "_"), s.path.name.lower().replace("-", "_"))
    ]
    if exact:
        return exact
    words = _words(query)
    if not words or not words[-1]:
        return []
    return [s for s in scripts if _starts(words, _words(s.name))]


def _starts(query: Sequence[str], name: Sequence[str]) -> bool:
    """Every word of QUERY equal to NAME's at the same place, except the last: a prefix of it."""
    if len(query) > len(name):
        return False
    *whole, last = query
    return list(whole) == list(name[: len(whole)]) and name[len(whole)].startswith(last)
