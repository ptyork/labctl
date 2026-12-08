"""Controller-side files: labctl.toml (settings) and secrets.toml, both in ~/.config/labctl/.

labctl.toml (or $LABCTL_CONFIG_FILE):

    [global]
    lab_config = "~/lab/config"

    [scripts]
    infra = "~/lab/scripts"

lab_config is the lab config: the folder that describes the lab (nodes/ and what they run), the root
of its own git repository. $LABCTL_LAB_CONFIG overrides it. With neither, a terminal is asked to
choose one (cli.common.load_settings); `labctl init` sets one up.

[scripts] names the folders `labctl run` finds the lab's own scripts in (labctl.scripts).

secrets.toml, next to it: a [global] table and [nodes.<node>] overrides.

$LABCTL_DOCKER overrides the docker CLI used for local compose resolution (default: docker).
"""

from __future__ import annotations

import os
import re
import tempfile
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from labctl.docker import HELPER as DEFAULT_HELPER

_SECRETS = "secrets.toml"
NODE_CONFIG = "node.toml"  # in nodes/<node>/ (and optional nodes/_shared/): labctl-only node config
DEFAULT_MANAGED_DIRS: tuple[str, ...] = ("APPDATA_DIR",)
_NODE_CONFIG_KEYS = frozenset({"ssh_user", "helper_image"})
_SHARED_CONFIG_KEYS = frozenset({"ssh_user", "helper_image", "managed_dirs"})
_ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_USER_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_TOML_ESCAPES = {
    "\\": "\\\\",
    '"': '\\"',
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}
LAB_CONFIG_ENV = "LABCTL_LAB_CONFIG"
HELPER_IMAGE_ENV = "LABCTL_HELPER_IMAGE"


class SettingsError(Exception):
    pass


class LabConfigUnset(SettingsError):
    """Neither $LABCTL_LAB_CONFIG nor labctl.toml gives a usable lab config."""


def ssh_user_problem(user: str) -> str:
    """Why ``user`` cannot be an ssh user name ("" when it can)."""
    if _USER_NAME.fullmatch(user):
        return ""
    return f"'{user}' is not a user name"


def helper_image_problem(image: str) -> str:
    """Why ``image`` cannot be a container image reference ("" when it can)."""
    if (
        not image
        or image.startswith("-")
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in image)
    ):
        return f"'{image}' is not an image reference"
    return ""


def parse_managed_dirs(raw: str | Sequence[str]) -> list[str]:
    """Split comma- or whitespace-separated managed dir variable names."""
    parts = [raw] if isinstance(raw, str) else list(raw)
    result: list[str] = []
    for part in parts:
        for item in re.split(r"[,\s]+", part.strip()):
            if item:
                result.append(item)
    return result


def managed_dir_name_problem(name: str) -> str:
    """Why ``name`` cannot be a managed directory env variable name ("" when it can)."""
    if not _ENV_VAR_NAME.fullmatch(name):
        return f"'{name}' is not a valid env variable name (use letters, digits and _)"
    if name == "DEPLOY_DIR":
        return "DEPLOY_DIR cannot be a managed data directory"
    if name == "volume":
        return "'volume' is reserved for named volumes"
    return ""


def managed_dirs_problem(names: Sequence[str]) -> str:
    """Why ``names`` is not a valid list of managed dir env variable names ("" when valid)."""
    if not names:
        return "At least one managed directory variable is required"
    seen: set[str] = set()
    for name in names:
        problem = managed_dir_name_problem(name)
        if problem:
            return problem
        if name in seen:
            return f"Duplicate managed directory variable: '{name}'"
        seen.add(name)
    return ""


@dataclass(frozen=True)
class Setting:
    """A setting in labctl.toml's [global] table."""

    name: str
    description: str
    default: str
    label: str = ""
    is_dir: bool = False
    needs: str = ""  # a folder the directory must have
    git_root: bool = False  # the directory must be the root of a git repository
    required: bool = True
    is_image: bool = False


SETTINGS: dict[str, Setting] = {
    s.name: s
    for s in (
        Setting(
            "lab_config",
            "The lab config (holds nodes/; the root of a git repo)",
            "",
            label="Lab Config Directory",
            is_dir=True,
            needs="nodes",
            git_root=True,
        ),
        Setting(
            "helper_image",
            "Helper container image for node file/volume work (GNU tar + coreutils + bash)",
            DEFAULT_HELPER,
            label="Docker Helper Image",
            required=False,
            is_image=True,
        ),
    )
}


def config_file() -> Path:
    override = os.environ.get("LABCTL_CONFIG_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "labctl" / "labctl.toml"


def secrets_file() -> Path:
    return config_file().parent / _SECRETS


def read_config(path: Path) -> dict[str, str]:
    """The [global] table as strings; empty when the file does not exist."""
    return _strings(_read_toml(path).get("global", {}))


def read_scripts(path: Path) -> dict[str, str]:
    """The [scripts] table: a folder's short name -> its path; empty when there is none."""
    return _strings(_read_toml(path).get("scripts", {}))


def write_config(path: Path, values: Mapping[str, str]) -> None:
    """Write VALUES as the [global] table, keeping the file's other tables ([scripts])."""
    others: dict[tuple[str, ...], Mapping[str, str]] = {
        (name,): _strings(table)
        for name, table in _read_toml(path).items()
        if name != "global" and isinstance(table, dict)
    }
    _write_tables(path, {("global",): values, **others})


def check_value(setting: Setting, value: str) -> str | None:
    """Error message for an unusable value, or None."""
    stripped = value.strip()
    if not stripped:
        return "A value is required" if setting.required else None
    if setting.is_image:
        return helper_image_problem(stripped) or None
    if setting.is_dir and not Path(value).expanduser().is_dir():
        return f"Not a directory: {value}"
    if setting.needs and not (Path(value).expanduser() / setting.needs).is_dir():
        return f"No {setting.needs}/ in {value}"
    if setting.git_root and not (Path(value).expanduser() / ".git").exists():
        return f"Not the root of a git repository: {value}"
    return None


@dataclass(frozen=True)
class NodeConfig:
    """Per-node labctl configuration from nodes/<node>/node.toml (and nodes/_shared/node.toml)."""

    ssh_user: str = ""
    helper_image: str = ""
    managed_dirs: tuple[str, ...] = ()


def node_config_file(nodes_dir: Path, node: str) -> Path:
    return nodes_dir / node / NODE_CONFIG


def _read_node_toml_raw(
    path: Path, label: str, *, shared: bool = False
) -> tuple[dict[str, str], tuple[str, ...]]:
    if not path.is_file():
        return {}, ()
    try:
        data = _read_toml(path)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"{label}: {path.name}: {exc}") from exc
    if not shared and "managed_dirs" in data:
        raise SettingsError(
            f"{label}: {path.name}: managed_dirs may only be set in nodes/_shared/{NODE_CONFIG}"
        )
    allowed = _SHARED_CONFIG_KEYS if shared else _NODE_CONFIG_KEYS
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise SettingsError(
            f"{label}: {path.name}: unknown key(s): {', '.join(unknown)} "
            f"(supported: {', '.join(sorted(allowed))})"
        )
    strings: dict[str, str] = {}
    managed_dirs: tuple[str, ...] = ()
    for key, value in data.items():
        if key == "managed_dirs":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise SettingsError(f"{label}: {path.name}: managed_dirs must be a list of strings")
            cleaned_list = [v.strip() for v in value if v.strip()]
            problem = managed_dirs_problem(cleaned_list)
            if problem:
                raise SettingsError(f"{label}: managed_dirs: {problem}")
            managed_dirs = tuple(cleaned_list)
            continue
        if not isinstance(value, str):
            raise SettingsError(f"{label}: {path.name}: {key} must be a string")
        cleaned = value.strip()
        if key == "ssh_user" and cleaned:
            problem = ssh_user_problem(cleaned)
            if problem:
                raise SettingsError(f"{label}: ssh_user: {problem}")
        elif key == "helper_image" and cleaned:
            problem = helper_image_problem(cleaned)
            if problem:
                raise SettingsError(f"{label}: helper_image: {problem}")
        strings[key] = cleaned
    return strings, managed_dirs


def read_shared_node_config(nodes_dir: Path) -> NodeConfig:
    """Lab-wide node defaults from nodes/_shared/node.toml (empty when absent)."""
    strings, managed_dirs = _read_node_toml_raw(
        node_config_file(nodes_dir, "_shared"), "_shared", shared=True
    )
    return NodeConfig(
        ssh_user=strings.get("ssh_user", ""),
        helper_image=strings.get("helper_image", ""),
        managed_dirs=managed_dirs,
    )


def read_managed_dirs(nodes_dir: Path) -> tuple[str, ...]:
    """Lab-wide managed data directory env variable names (default: ('APPDATA_DIR',))."""
    if not nodes_dir.is_dir():
        return DEFAULT_MANAGED_DIRS
    return read_shared_node_config(nodes_dir).managed_dirs or DEFAULT_MANAGED_DIRS


def read_node_override(nodes_dir: Path, node: str) -> NodeConfig:
    """A node's own overrides from nodes/<node>/node.toml only (no _shared defaults)."""
    strings, _ = _read_node_toml_raw(node_config_file(nodes_dir, node), node, shared=False)
    return NodeConfig(
        ssh_user=strings.get("ssh_user", ""),
        helper_image=strings.get("helper_image", ""),
    )


def read_node_config(nodes_dir: Path, node: str) -> NodeConfig:
    """A node's labctl config: nodes/_shared/node.toml overridden by nodes/<node>/node.toml."""
    shared_str, managed_dirs = _read_node_toml_raw(
        node_config_file(nodes_dir, "_shared"), "_shared", shared=True
    )
    own_str, _ = _read_node_toml_raw(node_config_file(nodes_dir, node), node, shared=False)
    merged = {**shared_str, **own_str}
    return NodeConfig(
        ssh_user=merged.get("ssh_user", ""),
        helper_image=merged.get("helper_image", ""),
        managed_dirs=managed_dirs,
    )


def write_node_config(nodes_dir: Path, node: str, config: NodeConfig) -> None:
    """Write non-empty fields to nodes/<node>/node.toml (removes the file when all empty)."""
    path = node_config_file(nodes_dir, node)
    lines: list[str] = []
    if config.ssh_user:
        lines.append(_toml_line("ssh_user", config.ssh_user))
    if config.helper_image:
        lines.append(_toml_line("helper_image", config.helper_image))
    if node == "_shared" and config.managed_dirs:
        items = ", ".join(_toml_string(name) for name in config.managed_dirs)
        lines.append(f"managed_dirs = [{items}]")
    if not lines:
        if path.is_file():
            path.unlink()
        return
    _atomic_write(path, "\n".join(lines) + "\n")


def node_configs(nodes_dir: Path, nodes: Iterable[str]) -> dict[str, NodeConfig]:
    """Read node.toml (with _shared/node.toml defaults) for each named node."""
    shared_str, managed_dirs = _read_node_toml_raw(
        node_config_file(nodes_dir, "_shared"), "_shared", shared=True
    )
    configs: dict[str, NodeConfig] = {}
    for node in nodes:
        own_str, _ = _read_node_toml_raw(node_config_file(nodes_dir, node), node, shared=False)
        merged = {**shared_str, **own_str}
        configs[node] = NodeConfig(
            ssh_user=merged.get("ssh_user", ""),
            helper_image=merged.get("helper_image", ""),
            managed_dirs=managed_dirs,
        )
    return configs


@dataclass
class Secrets:
    """secrets.toml: [global] values and [nodes.<node>] overrides."""

    global_: dict[str, str] = field(default_factory=dict)
    nodes: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Secrets:
        data = _read_toml(path)
        nodes = {node: _strings(values) for node, values in data.get("nodes", {}).items()}
        return cls(global_=_strings(data.get("global", {})), nodes=nodes)

    def save(self, path: Path) -> None:
        tables: dict[tuple[str, ...], Mapping[str, str]] = {
            ("global",): self.global_,
            **{("nodes", n): v for n, v in self.nodes.items()},
        }
        _write_tables(path, tables, mode=0o600)

    def get(self, node: str, key: str) -> str | None:
        """The value the node gets: its override, else the global value."""
        return self.nodes.get(node, {}).get(key, self.global_.get(key))

    def table(self, node: str | None) -> dict[str, str]:
        """[global] when node is None, else [nodes.<node>] (created if needed)."""
        return self.global_ if node is None else self.nodes.setdefault(node, {})

    def entries(self) -> list[tuple[str | None, str, str]]:
        """(node or None for global, key, value), global first."""
        found: list[tuple[str | None, str, str]] = [
            (None, k, v) for k, v in sorted(self.global_.items())
        ]
        for node, values in sorted(self.nodes.items()):
            found += [(node, k, v) for k, v in sorted(values.items())]
        return found


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _strings(table: Mapping[str, object]) -> dict[str, str]:
    return {k: str(v) for k, v in table.items()}


def _write_tables(
    path: Path, tables: Mapping[tuple[str, ...], Mapping[str, str]], mode: int | None = None
) -> None:
    """Atomically write string-valued TOML tables (empty ones skipped except [global])."""
    lines: list[str] = []
    for parts, values in tables.items():
        if values or tuple(parts) == ("global",):
            header = ".".join(_toml_key(part) for part in parts)
            lines += [f"[{header}]", *(_toml_line(k, v) for k, v in sorted(values.items())), ""]
    _atomic_write(path, "\n".join(lines), mode=mode)


def _atomic_write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            tmp = handle.name
            handle.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def _toml_key(key: str) -> str:
    return key if _BARE_KEY.fullmatch(key) else _toml_string(key)


def _toml_string(value: str) -> str:
    out: list[str] = []
    for ch in value:
        if ch in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return f'"{"".join(out)}"'


def _toml_line(key: str, value: str) -> str:
    return f"{_toml_key(key)} = {_toml_string(value)}"


@dataclass(frozen=True)
class Settings:
    lab_config: Path
    config_dir: Path
    docker_cli: str = "docker"
    helper_image: str = ""
    helper_image_override: str = ""

    @property
    def secrets_file(self) -> Path:
        return self.config_dir / _SECRETS

    @property
    def nodes_dir(self) -> Path:
        return self.lab_config / "nodes"

    @property
    def managed_dirs(self) -> tuple[str, ...]:
        return read_managed_dirs(self.nodes_dir)

    def node_names(self) -> list[str]:
        return node_names(self.nodes_dir)

    @classmethod
    def load(cls) -> Settings:
        """The lab config from $LABCTL_LAB_CONFIG, else labctl.toml's lab_config."""
        path = config_file()
        config = read_config(path)
        setting = SETTINGS["lab_config"]
        override = os.environ.get(LAB_CONFIG_ENV, "").strip()
        if override:
            problem = check_value(setting, override)
            if problem:
                raise SettingsError(f"{LAB_CONFIG_ENV}: {problem}")
            raw = override
        else:
            raw = config.get(setting.name, "").strip()
            if not raw:
                raise LabConfigUnset(f"No lab config: {path} has no {setting.name}")
            problem = check_value(setting, raw)
            if problem:
                raise LabConfigUnset(f"{setting.name} in {path}: {problem}")
        helper_default = config.get("helper_image", "").strip()
        if helper_default:
            problem = helper_image_problem(helper_default)
            if problem:
                raise SettingsError(f"helper_image in {path}: {problem}")
        helper_override = os.environ.get(HELPER_IMAGE_ENV, "").strip()
        if helper_override:
            problem = helper_image_problem(helper_override)
            if problem:
                raise SettingsError(f"{HELPER_IMAGE_ENV}: {problem}")
        docker_cli = os.environ.get("LABCTL_DOCKER") or "docker"
        return cls(
            lab_config=Path(raw).expanduser(),
            config_dir=path.parent,
            docker_cli=docker_cli,
            helper_image=helper_default,
            helper_image_override=helper_override,
        )


def node_names(nodes_dir: Path) -> list[str]:
    """Folders in nodes/ (not _shared and the like) holding at least one yml file."""
    if not nodes_dir.is_dir():
        raise SettingsError(f"No nodes directory: {nodes_dir}")
    return sorted(
        entry.name
        for entry in nodes_dir.iterdir()
        if entry.is_dir()
        and not entry.name.startswith(("_", "."))
        and (any(entry.glob("*.yml")) or any(entry.glob("*.yaml")))
    )
