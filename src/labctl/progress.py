"""Apply's progress: one vertical section per node, with transient progress bars on active steps.

In a terminal the live view updates in place; completed steps stay as a clean indented list, and
the running step shows transient 20-char progress bars beneath it:

    bench
      ✓ restore archive: bench-lidarr, bench-plexms (14s)
      … pre-copy bench-media (samwise → bench) (1:12)
          data:  [        37%         ] 12.4 GB / 33.2 GB @ 115 MB/s (direct)
          files: [        62%         ] 142k / 230k files
          time:  [        37%         ] ~2m 55s remaining

    samwise
      ✓ files
      ✓ up homelab-samwise: 16/16 running

Elsewhere (no terminal, and in tests) each finished step is printed on its own line.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import TracebackType

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.markup import escape
from rich.text import Text

BAR_WIDTH = 20


@dataclass(frozen=True)
class ProgressBar:
    """One 20-char progress bar with embedded percentage, shown transiently under an active step."""

    name: str  # e.g. "data", "files", "time"
    fraction: float | None  # 0.0..1.0, or None when indeterminate
    text: str  # trailing text after the bar
    status: str = "..."  # centered text inside an indeterminate bar


def format_elapsed(seconds: float) -> str:
    """Compact human duration for step summaries (``14s``, ``2m 05s``, ``1h 04m``)."""
    whole = max(int(seconds), 0)
    if whole < 60:
        return f"{whole}s"
    minutes, rem = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes}m {rem:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def render_bar(fraction: float | None, width: int = BAR_WIDTH, status: str = "...") -> Text:
    """A ``width``-character bar with centered percentage (filled left-to-right via style)."""
    bar = Text("[", style="bright_white")
    if fraction is None:
        bar.append(status[:width].center(width), style="bold bright_cyan on grey15")
    else:
        clamped = max(0.0, min(1.0, fraction))
        pct = int(round(clamped * 100))
        filled = int(round(clamped * width))
        label = f"{pct}%".center(width)
        if filled > 0:
            bar.append(label[:filled], style="bold bright_white on deep_sky_blue4")
        if filled < width:
            bar.append(label[filled:], style="bold bright_white on grey15")
    bar.append("]", style="bright_white")
    return bar


@dataclass
class Step:
    """A step running: ``detail`` / ``bars`` while active, ``result`` once finished."""

    label: str
    detail: str = ""
    bars: tuple[ProgressBar, ...] = ()
    result: str = ""
    started: float = field(default_factory=time.monotonic)

    def update(self, detail: str) -> None:
        self.detail = detail
        self.bars = ()

    def set_bars(self, *bars: ProgressBar, detail: str = "") -> None:
        self.bars = bars
        self.detail = detail


@dataclass
class _Line:
    node: str
    done: list[tuple[str, str]] = field(default_factory=list)  # ("ok"|"fail"|"info", text)
    current: Step | None = None

    def render(self) -> Group:
        rows: list[Text] = [Text(self.node, style="bold bright_white")]
        for kind, what in self.done:
            row = Text("  ")
            if kind == "info":
                row.append("· ", style="bright_cyan")
                row.append(what, style="bright_white")
            elif kind == "ok":
                row.append("✓", style="bold bright_green")
                row.append(f" {what}")
            else:
                row.append("✗", style="bold bright_red")
                row.append(f" {what}")
            rows.append(row)
        if self.current is not None:
            step = self.current
            elapsed = int(time.monotonic() - step.started)
            active = Text("  ")
            active.append("…", style="bold bright_cyan")
            active.append(f" {step.label}")
            if step.detail:
                active.append(f": {step.detail}")
            active.append(f" ({elapsed // 60}:{elapsed % 60:02d})", style="bright_cyan")
            rows.append(active)
            if step.bars:
                name_w = max(len(bar.name) for bar in step.bars) + 1
                for bar in step.bars:
                    brow = Text("      ")
                    brow.append(f"{bar.name}:".ljust(name_w), style="bright_white")
                    brow.append(" ")
                    brow.append_text(render_bar(bar.fraction, status=bar.status))
                    if bar.text:
                        brow.append(f" {bar.text}")
                    rows.append(brow)
        return Group(*rows)


class Progress:
    """The lines, live in a terminal (``console`` given and a terminal), printed otherwise."""

    def __init__(self, say: Callable[[str], None], console: Console | None = None) -> None:
        self.say = say
        self.console = console
        self.lines: dict[str, _Line] = {}
        self.live: Live | None = None

    def __enter__(self) -> Progress:
        if self.console is not None and self.console.is_terminal:
            self.live = Live(
                _Lines(self), console=self.console, refresh_per_second=4, transient=False
            )
            self.live.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self.live is not None:
            self.live.stop()
            self.live = None

    def note(self, text: str) -> None:
        """Something apply says besides its steps (printed above the lines)."""
        self.say(text)

    def info(self, node: str, message: str) -> None:
        """Record an informational decision line inside ``node``'s section."""
        line = self.lines.setdefault(node, _Line(node))
        line.done.append(("info", message))
        if self.live is None:
            self.say(f"[bright_cyan]  ·[/] {node}: {escape(message)}")

    @contextmanager
    def step(self, node: str, label: str) -> Iterator[Step]:
        """A step on ``node``: marked ✓ when the block ends, ✗ when it raises."""
        line = self.lines.setdefault(node, _Line(node))
        step = Step(label)
        line.current = step
        try:
            yield step
        except BaseException:
            line.current = None
            line.done.append(("fail", label))
            if self.live is None:
                self.say(f"[bold red]✗[/] {node}: {escape(label)}")
            raise
        elapsed = time.monotonic() - step.started
        line.current = None
        what = f"{label}: {step.result}" if step.result else label
        if elapsed >= 2.0:
            what = f"{what} ({format_elapsed(elapsed)})"
        line.done.append(("ok", what))
        if self.live is None:
            self.say(f"[green]✓[/] {node}: {escape(what)}")


class _Lines:
    """The live part: every node's section, separated by a blank line."""

    def __init__(self, progress: Progress) -> None:
        self.progress = progress

    def __rich__(self) -> RenderableType:
        blocks: list[RenderableType] = []
        for idx, line in enumerate(self.progress.lines.values()):
            if idx > 0:
                blocks.append(Text(""))
            blocks.append(line.render())
        return Group(*blocks)
