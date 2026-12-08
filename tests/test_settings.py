from __future__ import annotations

import sys
from pathlib import Path

import click
import pytest

from labctl import docker
from labctl.cli import menu
from labctl.cli.common import load_settings
from labctl.envfile import preview_env
from labctl.settings import (
    HELPER_IMAGE_ENV,
    LAB_CONFIG_ENV,
    SETTINGS,
    LabConfigUnset,
    NodeConfig,
    Secrets,
    Settings,
    SettingsError,
    check_value,
    node_configs,
    read_config,
    read_node_config,
    ssh_user_problem,
    write_config,
    write_node_config,
)


def test_config_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "labctl.toml"
    assert read_config(path) == {}
    write_config(path, {"lab_config": str(tmp_path), "docker": 'odd "name"'})
    assert read_config(path) == {"lab_config": str(tmp_path), "docker": 'odd "name"'}


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "labctl.toml"
    monkeypatch.setenv("LABCTL_CONFIG_FILE", str(path))
    monkeypatch.delenv("LABCTL_DOCKER", raising=False)
    monkeypatch.delenv(LAB_CONFIG_ENV, raising=False)
    monkeypatch.delenv(HELPER_IMAGE_ENV, raising=False)
    return path


def lab_config(path: Path) -> Path:
    (path / "nodes").mkdir(parents=True)
    (path / ".git").mkdir()
    return path


def test_load_uses_config_file(
    tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(LabConfigUnset, match="has no lab_config"):
        Settings.load()
    write_config(config, {"lab_config": str(tmp_path / "missing")})
    with pytest.raises(LabConfigUnset, match="Not a directory"):
        Settings.load()
    write_config(config, {"lab_config": str(tmp_path)})
    with pytest.raises(LabConfigUnset, match="No nodes/ in"):
        Settings.load()
    root = lab_config(tmp_path / "root")
    write_config(config, {"lab_config": str(root)})
    monkeypatch.setenv("LABCTL_DOCKER", "podman")
    settings = Settings.load()
    assert (settings.lab_config, settings.docker_cli, settings.config_dir) == (
        root,
        "podman",
        tmp_path,
    )


def test_the_environment_wins(
    tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(config, {"lab_config": str(lab_config(tmp_path / "toml"))})
    monkeypatch.setenv(LAB_CONFIG_ENV, str(lab_config(tmp_path / "env")))
    assert Settings.load().lab_config == tmp_path / "env"
    # Set, but not usable: an error, never a fall back to labctl.toml (nor a question).
    monkeypatch.setenv(LAB_CONFIG_ENV, str(tmp_path / "nowhere"))
    with pytest.raises(SettingsError, match=f"{LAB_CONFIG_ENV}: Not a directory") as raised:
        Settings.load()
    assert not isinstance(raised.value, LabConfigUnset)


def test_without_a_lab_config_a_terminal_chooses_one(
    tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen: list[Path | None] = []
    monkeypatch.setattr(menu, "choose_dir", lambda title, initial, **kwargs: chosen.pop(0))

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    with pytest.raises(click.ClickException, match=f"Set {LAB_CONFIG_ENV}"):
        load_settings()

    # Piped stdout also behaves like non-TTY (never opens TUI menus into a pipe).
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    with pytest.raises(click.ClickException, match=f"Set {LAB_CONFIG_ENV}"):
        load_settings()

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    chosen[:] = [None]
    with pytest.raises(click.ClickException, match="No lab config chosen"):
        load_settings()
    chosen[:] = [tmp_path]  # no nodes/ in it
    with pytest.raises(click.ClickException, match="No nodes/ in"):
        load_settings()
    assert not config.exists()

    chosen[:] = [lab_config(tmp_path / "root")]
    assert load_settings().lab_config == tmp_path / "root"
    assert read_config(config)["lab_config"] == str(tmp_path / "root")


def test_check_value(tmp_path: Path) -> None:
    assert check_value(SETTINGS["lab_config"], str(lab_config(tmp_path))) is None
    assert (
        check_value(SETTINGS["lab_config"], str(tmp_path / "x")) == f"Not a directory: {tmp_path}/x"
    )
    assert check_value(SETTINGS["lab_config"], str(tmp_path / "nodes")) == (
        f"No nodes/ in {tmp_path}/nodes"
    )
    (tmp_path / "plain" / "nodes").mkdir(parents=True)
    assert check_value(SETTINGS["lab_config"], str(tmp_path / "plain")) == (
        f"Not the root of a git repository: {tmp_path}/plain"
    )
    assert check_value(SETTINGS["lab_config"], " ") == "A value is required"


def test_secrets_tables_and_entries(tmp_path: Path) -> None:
    path = tmp_path / "secrets.toml"
    secrets = Secrets()
    secrets.table(None)["TOKEN"] = "g"
    secrets.table("frodo")["TOKEN"] = "f"
    secrets.table("bilbo")["API"] = "b"
    secrets.save(path)
    loaded = Secrets.load(path)
    assert loaded.entries() == [
        (None, "TOKEN", "g"),
        ("bilbo", "API", "b"),
        ("frodo", "TOKEN", "f"),
    ]
    assert (loaded.get("frodo", "TOKEN"), loaded.get("bilbo", "TOKEN")) == ("f", "g")


def test_secrets_round_trip_multiline_and_dotted_nodes(tmp_path: Path) -> None:
    path = tmp_path / "secrets.toml"
    pem = '-----BEGIN KEY-----\nline1\t"quoted"\\end\r\n-----END KEY-----\n'
    secrets = Secrets()
    secrets.table(None)["TLS_KEY"] = pem
    secrets.table("web.prod")["API_TOKEN"] = "tok-123"
    secrets.save(path)
    assert (path.stat().st_mode & 0o777) == 0o600
    loaded = Secrets.load(path)
    assert loaded.get("web.prod", "TLS_KEY") == pem
    assert loaded.get("web.prod", "API_TOKEN") == "tok-123"


def test_preview_env_merges_shared_then_node_and_expands(tmp_path: Path) -> None:
    (tmp_path / "_shared").mkdir()
    (tmp_path / "_shared" / "common.env").write_text("TZ=UTC\nAPPDATA_DIR=/srv\n")
    (tmp_path / "cirdan").mkdir()
    (tmp_path / "cirdan" / "node.env").write_text("APPDATA_DIR=/data\nDEPLOY_DIR=$APPDATA_DIR\n")
    assert preview_env(tmp_path, "cirdan") == {
        "TZ": "UTC",
        "APPDATA_DIR": "/data",
        "DEPLOY_DIR": "/data",
    }
    assert preview_env(tmp_path, "nowhere") == {"TZ": "UTC", "APPDATA_DIR": "/srv"}
    (tmp_path / "_shared" / "common.env").write_text("TZ=UTC\nNODE_NAME=_NODE_NAME_\n")
    (tmp_path / "cirdan" / "node.env").write_text("DEPLOY_DIR=/srv/${NODE_NAME}\n")
    assert preview_env(tmp_path, "cirdan")["DEPLOY_DIR"] == "/srv/cirdan"
    assert preview_env(tmp_path, "cirdan")["NODE_NAME"] == "cirdan"


def test_node_toml_reads_and_merges_shared_defaults(tmp_path: Path) -> None:
    (tmp_path / "samwise").mkdir()
    (tmp_path / "frodo").mkdir()
    (tmp_path / "bilbo").mkdir()
    (tmp_path / "samwise/node.toml").write_text('ssh_user = "root"\n')
    assert node_configs(tmp_path, ["samwise", "frodo", "bilbo"]) == {
        "samwise": NodeConfig(ssh_user="root"),
        "frodo": NodeConfig(),
        "bilbo": NodeConfig(),
    }

    (tmp_path / "_shared").mkdir()
    (tmp_path / "_shared/node.toml").write_text(
        'ssh_user = "admin"\nhelper_image = "registry.lan/debian:slim"\n'
    )
    (tmp_path / "bilbo/node.toml").write_text('ssh_user = ""\nhelper_image = ""\n')
    assert node_configs(tmp_path, ["samwise", "frodo", "bilbo"]) == {
        "samwise": NodeConfig(ssh_user="root", helper_image="registry.lan/debian:slim"),
        "frodo": NodeConfig(ssh_user="admin", helper_image="registry.lan/debian:slim"),
        "bilbo": NodeConfig(ssh_user="", helper_image=""),
    }


def test_node_toml_round_trip_and_cleanup(tmp_path: Path) -> None:
    write_node_config(
        tmp_path, "samwise", NodeConfig(ssh_user="root", helper_image="mirror/debian:slim")
    )
    assert read_node_config(tmp_path, "samwise") == NodeConfig(
        ssh_user="root", helper_image="mirror/debian:slim"
    )
    write_node_config(tmp_path, "samwise", NodeConfig())
    assert not (tmp_path / "samwise/node.toml").exists()


@pytest.mark.parametrize("user", ["-oProxyCommand=x", "a b", "root;id", "x@y"])
def test_node_toml_ssh_user_validation(tmp_path: Path, user: str) -> None:
    (tmp_path / "samwise").mkdir()
    (tmp_path / "samwise/node.toml").write_text(f'ssh_user = "{user}"\n')
    with pytest.raises(SettingsError, match="samwise: ssh_user"):
        read_node_config(tmp_path, "samwise")
    assert ssh_user_problem("truenas_admin") == "" and ssh_user_problem("svc.lab-1") == ""


def test_node_toml_rejects_unknown_keys_and_bad_values(tmp_path: Path) -> None:
    (tmp_path / "samwise").mkdir()
    (tmp_path / "samwise/node.toml").write_text('bogus = "1"\n')
    with pytest.raises(SettingsError, match="unknown key"):
        read_node_config(tmp_path, "samwise")

    (tmp_path / "samwise/node.toml").write_text("ssh_user = 123\n")
    with pytest.raises(SettingsError, match="must be a string"):
        read_node_config(tmp_path, "samwise")

    (tmp_path / "samwise/node.toml").write_text('helper_image = "bad image"\n')
    with pytest.raises(SettingsError, match="helper_image"):
        read_node_config(tmp_path, "samwise")


def test_helper_image_precedence(
    tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = lab_config(tmp_path / "root")
    for node in ("frodo", "samwise", "bilbo"):
        (root / "nodes" / node).mkdir(parents=True)
        (root / "nodes" / node / "docker-compose.yml").write_text("services: {}\n")
    write_config(config, {"lab_config": str(root), "helper_image": "cfg/debian:slim"})
    (root / "nodes/_shared").mkdir()
    (root / "nodes/_shared/node.toml").write_text('helper_image = "shared/debian:slim"\n')
    (root / "nodes/samwise/node.toml").write_text('helper_image = "node/debian:slim"\n')
    (root / "nodes/bilbo/node.toml").write_text('helper_image = ""\n')

    load_settings()
    assert docker.helper_image("samwise") == "node/debian:slim"
    assert docker.helper_image("frodo") == "shared/debian:slim"
    assert docker.helper_image("bilbo") == "cfg/debian:slim"  # cleared shared -> labctl.toml

    monkeypatch.setenv(HELPER_IMAGE_ENV, "env/debian:slim")
    load_settings()
    assert docker.helper_image("samwise") == "env/debian:slim"
    assert docker.helper_image("frodo") == "env/debian:slim"

    monkeypatch.setenv(HELPER_IMAGE_ENV, "-bad")
    with pytest.raises(SettingsError, match=HELPER_IMAGE_ENV):
        Settings.load()


def test_check_value_helper_image() -> None:
    setting = SETTINGS["helper_image"]
    assert check_value(setting, "") is None  # optional: clears back to default
    assert check_value(setting, "registry.lan/debian:bookworm-slim@sha256:abc") is None
    assert check_value(setting, "has space") is not None
    assert check_value(setting, "--privileged") is not None


def test_config_file_respects_xdg_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from labctl.settings import config_file

    monkeypatch.delenv("LABCTL_CONFIG_FILE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert config_file() == tmp_path / "xdg" / "labctl" / "labctl.toml"
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert config_file() == Path.home() / ".config" / "labctl" / "labctl.toml"


def test_secrets_and_settings_cli_symmetry_and_aliases(tmp_path: Path, config: Path) -> None:
    from click.testing import CliRunner

    from labctl.cli.commands.secrets import secrets_cmd
    from labctl.cli.commands.settings import settings_cmd

    runner = CliRunner()
    root = lab_config(tmp_path / "root")

    # settings: list, get (requires NAME), set, unset, and AliasedGroup prefix matching
    res = runner.invoke(settings_cmd, ["l"])
    assert res.exit_code == 0 and "lab_config" in res.output and "(unset)" in res.output
    assert "(default)" in res.output
    assert runner.invoke(settings_cmd, ["get", "lab_config"]).exit_code == 1
    assert runner.invoke(settings_cmd, ["set", "lab_config", str(root)]).exit_code == 0
    assert runner.invoke(settings_cmd, ["get", "lab_config"]).output.strip() == str(root)
    assert runner.invoke(settings_cmd, ["set", "helper_image", "my/img:1"]).exit_code == 0
    assert runner.invoke(settings_cmd, ["unset", "helper_image"]).exit_code == 0
    assert runner.invoke(settings_cmd, ["unset", "helper_image"]).exit_code == 1

    # secrets: list (no values!), get, set, unset, and AliasedGroup prefix matching
    assert "No secrets set" in runner.invoke(secrets_cmd, ["l"]).output
    assert runner.invoke(secrets_cmd, ["set", "API_KEY", "super-secret"]).exit_code == 0
    assert (
        runner.invoke(secrets_cmd, ["set", "NODE_KEY", "node-secret", "-n", "cirdan"]).exit_code
        == 0
    )
    listed = runner.invoke(secrets_cmd, ["list"])
    assert listed.exit_code == 0
    assert "API_KEY" in listed.output and "NODE_KEY" in listed.output
    assert "super-secret" not in listed.output and "node-secret" not in listed.output
    assert runner.invoke(secrets_cmd, ["get", "API_KEY"]).output.strip() == "super-secret"
    assert runner.invoke(secrets_cmd, ["unset", "NODE_KEY", "-n", "cirdan"]).exit_code == 0
    assert runner.invoke(secrets_cmd, ["unset", "NODE_KEY", "-n", "cirdan"]).exit_code == 1
    assert runner.invoke(secrets_cmd, ["unset", "API_KEY"]).exit_code == 0


def test_stack_down_all_requires_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from labctl.cli.commands import stack as stack_mod

    called: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    monkeypatch.setattr(
        stack_mod,
        "_compose",
        lambda targets, services, *args, **kwargs: called.append((targets, services)),
    )
    runner = CliRunner()

    # Non-TTY `stack down all` refuses without --yes.
    res = runner.invoke(stack_mod.stack_cmd, ["down", "all"])
    assert res.exit_code == 1 and "pass --yes" in res.output and called == []

    # `--yes` proceeds; single node or `-s` proceeds without asking.
    assert runner.invoke(stack_mod.stack_cmd, ["down", "all", "--yes"]).exit_code == 0
    assert runner.invoke(stack_mod.stack_cmd, ["down", "bill"]).exit_code == 0
    assert runner.invoke(stack_mod.stack_cmd, ["down", "all", "-s", "plex"]).exit_code == 0
    assert called == [(("all",), ()), (("bill",), ()), (("all",), ("plex",))]


def test_root_help_groups_commands_into_sections() -> None:
    from click.testing import CliRunner

    from labctl.cli import cli

    runner = CliRunner()
    res = runner.invoke(cli.main, ["--help"])
    assert res.exit_code == 0
    for heading in ("Workflow:", "Nodes & Stacks:", "Config & Scripts:"):
        assert heading in res.output
    assert res.output.index("Workflow:") < res.output.index("Nodes & Stacks:")
    assert res.output.index("Nodes & Stacks:") < res.output.index("Config & Scripts:")

    node_help = runner.invoke(cli.main, ["node", "--help"])
    assert node_help.exit_code == 0
    for sub in ("add", "remove", "ports", "unlock"):
        assert sub in node_help.output

    stack_help = runner.invoke(cli.main, ["stack", "--help"])
    assert stack_help.exit_code == 0
    for sub in ("up", "down", "restart", "pull", "update", "logs", "status", "prune"):
        assert sub in stack_help.output
