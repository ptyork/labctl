"""Check the lab config without touching a node (labctl validate, plan/apply offline checks,
and labctl add's last step): each node's stacks are built and resolved offline. Nothing here
prints."""

from __future__ import annotations

import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from labctl.bundle import Desired, resolve_desired
from labctl.compose import ComposeError
from labctl.envfile import EnvError, EnvPrompt
from labctl.links import split_links
from labctl.ports import lab_clashes
from labctl.repo import ConfigRepo
from labctl.settings import (
    Secrets,
    Settings,
    SettingsError,
    node_names,
    read_node_config,
)
from labctl.state import Scope


@dataclass(frozen=True)
class Checked:
    """
    What checking one node's part of the lab config came to.

    Attributes:
        node (str):
            The node.
        desired (Desired | None):
            Its bundle, when it could be built (it may still have errors).
        errors (tuple[str, ...]):
            Why the node is not valid; empty when it is.
        unused_env (tuple[str, ...]):
            Entries in ``nodes/<node>/node.env`` nothing references (warning, non-blocking).
    """

    node: str
    desired: Desired | None = None
    errors: tuple[str, ...] = ()
    unused_env: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.errors


def check_desired(desired: Desired, node: str = "") -> Checked:
    """Run all per-node offline checks on an already-resolved bundle."""
    name = node or desired.node
    missing = desired.env.placeholders
    unused = desired.env.unused_vars
    if missing:
        return Checked(
            name,
            desired,
            (f"{name}: no value for {', '.join(missing)}",),
            unused_env=unused,
        )
    return Checked(name, desired, tuple(lab_clashes(desired)), unused_env=unused)


def offline_problems(
    desired: Mapping[str, Desired], nodes: Iterable[str] | None = None
) -> tuple[str, ...]:
    """Per-node port clashes and cross-node split container links, shared by validate and plan."""
    targets = list(sorted(desired) if nodes is None else nodes)
    return (
        *(clash for node in targets if node in desired for clash in lab_clashes(desired[node])),
        *split_links(desired, targets if nodes is not None else None),
    )


def fix_hint(*, missing: bool, unused: bool, nodes: Sequence[str] = ()) -> str:
    """Actionable ``labctl validate --fix`` hint naming only what actually needs fixing."""
    actions: list[str] = []
    if missing:
        actions.append("fill missing variables")
    if unused:
        actions.append("prune unused node.env entries")
    if not actions:
        return ""
    target = f" {' '.join(nodes)}" if nodes else ""
    return f"Run `labctl validate --fix{target}` to {' and '.join(actions)}."


def check_node(
    settings: Settings,
    node: str,
    secrets: Secrets,
    work: Path,
    source: Path | None = None,
    prompt: EnvPrompt | None = None,
) -> Checked:
    """
    Build and resolve one node's bundle offline.

    Args:
        settings (Settings):
            labctl's settings.
        node (str):
            The node.
        secrets (Secrets):
            The values for `_SECRET_` variables.
        work (Path):
            Where the bundle is built.
        source (Path | None):
            The copy of the lab config (default: the lab config itself).
        prompt (EnvPrompt | None):
            Asks for missing values when fixing (default: None, read-only).

    Returns:
        Checked:
            The bundle, what is wrong with it (stacks that do not resolve, variables without
            a value, two services publishing the same host port), and unused ``node.env`` entries.
    """
    try:
        read_node_config((source or settings.lab_config) / "nodes", node)
        desired = resolve_desired(settings, node, secrets, work, prompt, source, offline=True)
    except (ComposeError, EnvError, SettingsError) as exc:
        return Checked(node, errors=(str(exc),))
    return check_desired(desired, node)


def check_new_node(settings: Settings, node: str) -> Checked:
    """Check one node of the lab config as it is on disk (a node just added)."""
    with tempfile.TemporaryDirectory(prefix="labctl-") as tmp:
        return check_node(settings, node, Secrets.load(settings.secrets_file), Path(tmp))


def check_lab(
    settings: Settings,
    repo: ConfigRepo,
    scope: Scope,
    secrets: Secrets,
    prompt: EnvPrompt | None = None,
) -> Iterator[Checked]:
    """
    Check the nodes in scope against a copy of the working tree (uncommitted changes included),
    one by one.

    Raises:
        RepoError:
            The working tree could not be copied.
    """
    with tempfile.TemporaryDirectory(prefix="labctl-") as tmp:
        work = Path(tmp)
        source = work / ".tree"
        repo.export_worktree(source)
        for node in node_names(source / "nodes"):
            if scope.in_scope(node):
                yield check_node(settings, node, secrets, work, source, prompt=prompt)
