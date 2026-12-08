from __future__ import annotations

from pathlib import Path

import pytest

from labctl.envfile import (
    PLACEHOLDER_PREFIX,
    EnvError,
    Secrets,
    append_node_vars,
    compile_env,
    parse_env,
    render_env,
)

SHARED = {"TZ": "America/New_York", "OPENAI_API_KEY": "_SECRET_", "PUID": "1000"}
NODE_A = {
    "DEPLOY_DIR": "/srv/docker",
    "APPDATA_DIR": "$DEPLOY_DIR/appdata",
    "LOGS_DIR": "${DEPLOY_DIR}/logs",
}


def test_parse_env() -> None:
    text = "# comment\nA=1\nB = \"two words\"\n\nC='$literal'\nnot a var\n"
    assert parse_env(text) == {"A": "1", "B": "two words", "C": "$literal"}


def test_merge_expand_and_secrets() -> None:
    secrets = Secrets(global_={"OPENAI_API_KEY": "sk-test"})
    env = compile_env("node-a", [SHARED], NODE_A, secrets, ["TZ", "APPDATA_DIR"])
    assert env.placeholders == ()
    assert env.values["APPDATA_DIR"] == "/srv/docker/appdata"
    assert env.values["LOGS_DIR"] == "/srv/docker/logs"
    assert env.values["OPENAI_API_KEY"] == "sk-test"
    assert env.secret_keys == ("OPENAI_API_KEY",) and env.secret_values == {"sk-test"}


def test_node_secret_overrides_global() -> None:
    secrets = Secrets(global_={"OPENAI_API_KEY": "g"}, nodes={"node-a": {"OPENAI_API_KEY": "n"}})
    env = compile_env("node-a", [SHARED], NODE_A, secrets, [])
    assert env.values["OPENAI_API_KEY"] == "n"


def test_missing_without_prompt_gets_placeholders() -> None:
    env = compile_env("node-a", [SHARED], NODE_A, Secrets(), ["DATA_DIR", "TZ"])
    assert env.placeholders == ("OPENAI_API_KEY", "DATA_DIR")
    assert env.values["DATA_DIR"] == PLACEHOLDER_PREFIX + "DATA_DIR"


def test_prompted_values_are_returned_for_saving() -> None:
    answers = {"DATA_DIR": "/mnt/data", "OPENAI_API_KEY": "sk-new"}
    asked: list[tuple[str, bool]] = []

    def prompt(node: str, name: str, secret: bool, suggestion: str) -> str | None:
        asked.append((name, secret))
        return answers.get(name)

    env = compile_env("node-a", [SHARED], NODE_A, Secrets(), ["DATA_DIR", "TEMP_DIR"], prompt)
    assert asked == [("OPENAI_API_KEY", True), ("DATA_DIR", False), ("TEMP_DIR", False)]
    assert env.new_node_vars == {"DATA_DIR": "/mnt/data"}
    assert env.new_secrets == {"OPENAI_API_KEY": ("sk-new", True)}  # came from _shared: global
    assert env.placeholders == ("TEMP_DIR",)


def test_prompt_is_offered_a_suggestion_from_another_variable() -> None:
    offered: dict[str, str] = {}

    def prompt(node: str, name: str, secret: bool, suggestion: str) -> str | None:
        offered[name] = suggestion
        return suggestion or None

    node_b = {"APPDATA_DIR": "$SRV_ROOT/docker", "SRV_ROOT": "/srv"}
    env = compile_env(
        "node-b",
        [],
        node_b,
        Secrets(),
        ["DEPLOY_DIR", "DATA_DIR"],
        prompt,
        {"DEPLOY_DIR": "APPDATA_DIR", "DATA_DIR": "NOT_SET"},
    )
    assert offered == {"DATA_DIR": "", "DEPLOY_DIR": "/srv/docker"}
    assert env.new_node_vars == {"DEPLOY_DIR": "/srv/docker"}
    assert env.placeholders == ("DATA_DIR",)


def test_variable_referenced_only_by_another_variable_is_missing() -> None:
    env = compile_env("bilbo", [], {"APPDATA_DIR": "$DEPLOY_DIR/x"}, Secrets(), [])
    assert env.placeholders == ("DEPLOY_DIR",)


def test_circular_reference() -> None:
    with pytest.raises(EnvError, match="Circular"):
        compile_env("n", [], {"A": "$B", "B": "$A"}, Secrets(), [])


def test_render_env_is_literal() -> None:
    text = render_env({"PASS": "pa$$word", "QUOTE": "it's", "PLAIN": "x"}, "cirdan")
    assert "PASS='pa$$word'" in text
    assert 'QUOTE="it\'s"' in text
    assert "PLAIN='x'" in text
    with pytest.raises(EnvError):
        render_env({"BAD": "it's $5"}, "cirdan")


def test_append_node_vars(tmp_path: Path) -> None:
    path = tmp_path / "node.env"
    path.write_text("HOST_IP=10.0.0.1\n\n\n")
    append_node_vars(path, {"DATA_DIR": "/mnt/data", "NOTE": "two words"})
    assert path.read_text().splitlines() == [
        "HOST_IP=10.0.0.1",
        "",
        "# Added by labctl (referenced by compose files but missing)",
        "DATA_DIR=/mnt/data",
        'NOTE="two words"',
    ]
    assert parse_env(path.read_text())["NOTE"] == "two words"


def test_secrets_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "secrets.toml"
    Secrets(global_={"A": 'q"uote'}, nodes={"cirdan": {"B": "b"}}).save(path)
    loaded = Secrets.load(path)
    assert loaded.get("cirdan", "A") == 'q"uote'
    assert loaded.get("cirdan", "B") == "b"
    assert loaded.get("frodo", "B") is None


def test_batch_prompt_asks_all_missing_at_once_and_follows_new_refs() -> None:
    from labctl.envfile import MissingVar

    batches: list[list[MissingVar]] = []

    def batch_prompt(node: str, missing: list[MissingVar]) -> dict[str, str]:
        batches.append(list(missing))
        if len(batches) == 1:
            return {"OPENAI_API_KEY": "sk-batch", "DATA_DIR": "$BASE_DIR/data", "TEMP_DIR": ""}
        return {"BASE_DIR": "/mnt"}

    env = compile_env(
        "node-a",
        [SHARED],
        NODE_A,
        Secrets(),
        ["DATA_DIR", "TEMP_DIR"],
        batch_prompt,
    )
    assert [[m.name for m in b] for b in batches] == [
        ["OPENAI_API_KEY", "DATA_DIR", "TEMP_DIR"],
        ["BASE_DIR"],
    ]
    assert batches[0][0].secret is True
    assert batches[0][1].secret is False
    assert env.new_secrets == {"OPENAI_API_KEY": ("sk-batch", True)}
    assert env.new_node_vars == {"DATA_DIR": "$BASE_DIR/data", "BASE_DIR": "/mnt"}
    assert env.values["DATA_DIR"] == "/mnt/data"
    assert env.placeholders == ("TEMP_DIR",)


def test_unused_node_vars_follow_indirect_refs_and_ignore_shared() -> None:
    shared = {"SHARED_ONLY": "1", "SHARED_USES_NODE": "$FROM_NODE/x"}
    node_vars = {
        "DEPLOY_DIR": "/srv/docker",
        "APPDATA_DIR": "$ROOT_DIR/appdata",
        "ROOT_DIR": "/srv",
        "FROM_NODE": "/data",
        "TZ": "America/New_York",  # overridden default in compose (in all_referenced)
        "DEAD_LEAF": "old",
        "DEAD_CHAIN": "$DEAD_LEAF/sub",
    }
    env = compile_env(
        "node-a",
        [shared],
        node_vars,
        Secrets(),
        referenced=["DEPLOY_DIR", "APPDATA_DIR", "SHARED_USES_NODE"],
        all_referenced=["DEPLOY_DIR", "APPDATA_DIR", "SHARED_USES_NODE", "TZ"],
    )
    assert env.unused_vars == ("DEAD_CHAIN", "DEAD_LEAF")
