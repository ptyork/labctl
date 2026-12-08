"""settings edit / secrets edit, driven by scripted keys through the real get_rich controls."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path

import pytest
from click.testing import CliRunner
from get_rich import BaseControl

from labctl.cli import cli, menu
from labctl.cli.commands import secrets as secrets_module
from labctl.settings import Secrets, read_config, write_config


class Keys:
    def __init__(self, keys: Iterable[str]) -> None:
        self.keys = list(keys)

    def __enter__(self) -> Keys:
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def read_key(self) -> str:
        if not self.keys:
            raise AssertionError("ran out of keys (a menu did not exit)")
        return self.keys.pop(0)


@pytest.fixture
def press(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Keys:
    monkeypatch.setenv("LABCTL_CONFIG_FILE", str(tmp_path / "labctl.toml"))
    keys = Keys([])
    monkeypatch.setattr(BaseControl, "_get_reader", lambda self: keys)
    monkeypatch.setattr(secrets_module, "_node_names", lambda: ["cirdan", "frodo"])
    return keys


def run(*args: str) -> str:
    result = CliRunner().invoke(cli.main, list(args))
    assert result.exit_code == 0, result.output + repr(result.exception)
    return result.output


def test_settings_edit_escape_in_chooser_changes_nothing(press: Keys, tmp_path: Path) -> None:
    press.keys = ["ENTER", "DOWN_ARROW", "ESC", "ESC"]
    run("settings", "edit")
    assert not (tmp_path / "labctl.toml").exists()


def test_settings_edit_directory_with_file_chooser(press: Keys, tmp_path: Path) -> None:
    (tmp_path / "repo" / "nodes").mkdir(parents=True)
    (tmp_path / "repo" / ".git").mkdir()
    write_config(tmp_path / "labctl.toml", {"lab_config": str(tmp_path)})
    # The chooser opens at the current value; rows are SELECT, .., then subdirectories.
    press.keys = ["ENTER", "DOWN_ARROW", "DOWN_ARROW", "ENTER", "ENTER", "ESC"]
    run("settings", "edit")
    assert read_config(tmp_path / "labctl.toml")["lab_config"] == str(tmp_path / "repo")


def test_secrets_edit_change_and_remove(
    press: Keys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "secrets.toml"
    secrets = Secrets(global_={"A": "first-value", "B": "x"})
    secrets.save(path)
    press.keys = [
        *["ENTER", *["BACKSPACE"] * 5, *"one", "ENTER"],  # edit A -> first-one
        *["DOWN_ARROW", "d", "LEFT_ARROW", "ENTER"],  # delete B -> confirm Yes (default No -> Left)
        "ESC",
    ]
    shown: list[str] = []
    choose_action = menu.choose_action

    def spy(title: str, options: Sequence[str], **kwargs: object) -> tuple[str | None, int | None]:
        shown.extend(options)
        return choose_action(title, options, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(menu, "choose_action", spy)
    run("secrets", "edit")
    assert Secrets.load(path).global_ == {"A": "first-one"}
    assert any("first-value" in option for option in shown)  # values are shown


def test_secrets_edit_add_node_override(press: Keys, tmp_path: Path) -> None:
    press.keys = [
        *["a", *"TOKEN", "ENTER"],  # hotkey 'a' -> name
        *["DOWN_ARROW", "DOWN_ARROW", "ENTER"],  # scope: global, cirdan, frodo
        *"s3cret",
        "ENTER",
        "ESC",
    ]
    run("secrets", "edit")
    assert Secrets.load(tmp_path / "secrets.toml").nodes == {"frodo": {"TOKEN": "s3cret"}}


def test_settings_edit_managed_dirs_add_and_delete(press: Keys, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "nodes" / "_shared").mkdir(parents=True)
    (repo / "nodes" / "cirdan").mkdir(parents=True)
    (repo / "nodes" / "cirdan" / "docker-compose.yml").write_text("services: {}\n")
    (repo / ".git").mkdir()
    write_config(tmp_path / "labctl.toml", {"lab_config": str(repo)})
    # Settings rows: lab_config (0), helper_image (1), managed_dirs (2) -> open -> add DB_DIR.
    press.keys = [
        "DOWN_ARROW",
        "DOWN_ARROW",
        "ENTER",
        *["a", *"DB_DIR", "ENTER"],
        "ESC",
        "ESC",
    ]
    run("settings", "edit")
    from labctl.settings import read_managed_dirs

    assert read_managed_dirs(repo / "nodes") == ("APPDATA_DIR", "DB_DIR")

    # Open managed_dirs again and delete DB_DIR (highlighted at index 1).
    press.keys = [
        "DOWN_ARROW",
        "DOWN_ARROW",
        "ENTER",
        "DOWN_ARROW",
        "d",
        "ESC",
        "ESC",
    ]
    run("settings", "edit")
    assert read_managed_dirs(repo / "nodes") == ("APPDATA_DIR",)


def test_confirm_borderless_when_title_unset() -> None:
    from labctl.cli import menu as m

    assert m._INLINE_CONFIRM_STYLES["show_border"] is False
    assert m._CONFIRM_STYLES["show_border"] is True
    assert m._DANGER_CONFIRM_STYLES["show_border"] is True


def test_edit_single_node_dialog_updates_env_and_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from labctl.cli.commands import settings as settings_mod
    from labctl.settings import Settings, read_node_override

    repo = tmp_path / "repo"
    (repo / "nodes" / "_shared").mkdir(parents=True)
    (repo / "nodes" / "cirdan").mkdir(parents=True)
    (repo / "nodes" / "cirdan" / "docker-compose.yml").write_text("services: {}\n")
    (repo / "nodes" / "cirdan" / "node.env").write_text(
        "# comment\nDEPLOY_DIR=/srv/docker\nAPPDATA_DIR=/srv/app\nOTHER=1\n"
    )
    (repo / ".git").mkdir()

    captured: list[tuple[str, list[menu.FormField]]] = []

    def fake_dialog(
        title: str, fields: Sequence[menu.FormField], **kwargs: object
    ) -> dict[str, str | bool]:
        captured.append((title, list(fields)))
        return {
            "DEPLOY_DIR": "/opt/docker",
            "APPDATA_DIR": "/opt/appdata",
            "ssh_user": "root",
            "helper_image": "custom/helper:1",
        }

    monkeypatch.setattr(menu, "run_dialog", fake_dialog)
    settings_mod._edit_single_node(Settings(lab_config=repo, config_dir=tmp_path), "cirdan")

    assert captured and captured[0][0] == "Node Settings: cirdan"
    assert [f.key for f in captured[0][1]] == [
        "DEPLOY_DIR",
        "APPDATA_DIR",
        "ssh_user",
        "helper_image",
    ]
    env_text = (repo / "nodes" / "cirdan" / "node.env").read_text()
    assert "# comment\n" in env_text and "OTHER=1\n" in env_text
    assert "DEPLOY_DIR=/opt/docker\n" in env_text
    assert "APPDATA_DIR=/opt/appdata\n" in env_text
    own = read_node_override(repo / "nodes", "cirdan")
    assert own.ssh_user == "root" and own.helper_image == "custom/helper:1"


def test_run_dialog_with_real_get_rich_dialog(press: Keys, monkeypatch: pytest.MonkeyPatch) -> None:
    from get_rich.dialog import dialog_control

    monkeypatch.setattr(dialog_control, "get_key_reader", lambda **kwargs: press)
    # Esc cancels cleanly.
    press.keys = ["ESC"]
    res = menu.run_dialog(
        "Test Node",
        [
            menu.FormField("deploy", "DEPLOY_DIR", default="/srv/docker"),
            menu.FormField("imp", "Import running stacks?", is_bool=True, default_bool=True),
        ],
        header="Test description",
    )
    assert res is None

    # Tab past both fields to Save button, then Enter saves.
    press.keys = ["TAB", "TAB", "ENTER"]
    res = menu.run_dialog(
        "Test Node",
        [
            menu.FormField("deploy", "DEPLOY_DIR", default="/srv/docker"),
            menu.FormField("imp", "Import running stacks?", is_bool=True, default_bool=True),
        ],
        header="Test description",
    )
    assert res == {"deploy": "/srv/docker", "imp": True}


def test_add_node_dialog_adds_node_in_one_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from labctl.cli.commands import settings as settings_mod
    from labctl.settings import Settings, read_node_override
    from labctl.validate import Checked

    repo = tmp_path / "repo"
    (repo / "nodes" / "_shared").mkdir(parents=True)
    (repo / "nodes" / "cirdan").mkdir(parents=True)
    (repo / "nodes" / "cirdan" / "docker-compose.yml").write_text("services: {}\n")
    (repo / "nodes" / "cirdan" / "node.env").write_text(
        "DEPLOY_DIR=/srv/docker\nAPPDATA_DIR=/srv/app\n"
    )
    (repo / ".git").mkdir()

    captured: list[list[str]] = []

    def fake_dialog(
        title: str, fields: Sequence[menu.FormField], **kwargs: object
    ) -> dict[str, str | bool]:
        assert title == "Add Node"
        captured.append([f.key for f in fields])
        return {
            "name": "gaga",
            "DEPLOY_DIR": "/srv/docker",
            "APPDATA_DIR": "/srv/app",
            "ssh_user": "admin",
            "helper_image": "my/helper:1",
            "import_stacks": False,
        }

    monkeypatch.setattr(menu, "run_dialog", fake_dialog)
    monkeypatch.setattr(settings_mod, "check_new_node", lambda s, n: Checked(n))
    settings_mod._add_node_dialog(Settings(lab_config=repo, config_dir=tmp_path), ["cirdan"])

    assert captured == [
        ["name", "DEPLOY_DIR", "APPDATA_DIR", "ssh_user", "helper_image", "import_stacks"]
    ]
    assert (repo / "nodes" / "gaga" / "node.env").is_file()
    own = read_node_override(repo / "nodes", "gaga")
    assert own.ssh_user == "admin" and own.helper_image == "my/helper:1"
