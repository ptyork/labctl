from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from labctl.cli import main
from labctl.scripts import ScriptError, Scripts, describe, header, load, scan
from labctl.settings import read_config, read_scripts, write_config


def script(folder: Path, name: str, text: str = "#!/bin/sh\nexit 0\n", exe: bool = True) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text)
    path.chmod(0o755 if exe else 0o644)
    return path


def names(scripts: Scripts) -> list[str]:
    return sorted(s.command(scripts.qualified) for s in scripts.scripts)


def found(scripts: Scripts, *words: str) -> tuple[str, list[str]]:
    hit, args = scripts.find(words)
    return hit.command(scripts.qualified), args


# --- what counts, and what it is called


def test_executables_only_named_without_extension(tmp_path: Path) -> None:
    infra = tmp_path / "infra"
    script(infra, "update_caddy.sh")
    script(infra, "report.py", "#!/usr/bin/env python3\nprint(1)\n")
    script(infra, "plain")
    script(infra, "lib.sh", exe=False)  # sourced, not run
    script(infra, ".hidden.sh")
    (infra / "folder.sh").mkdir()
    assert names(load({"infra": str(infra)})) == ["plain", "report", "update_caddy"]


def test_same_name_in_one_folder_keeps_the_extension(tmp_path: Path) -> None:
    infra = tmp_path / "infra"
    script(infra, "abc.sh")
    script(infra, "abc.py")
    script(infra, "other.sh")
    assert [s.name for s in scan("infra", infra)] == ["abc.py", "abc.sh", "other"]


def test_one_folder_no_prefix_several_folders_prefixed(tmp_path: Path) -> None:
    script(tmp_path / "a", "one.sh")
    script(tmp_path / "b", "two.sh")
    assert names(load({"infra": str(tmp_path / "a")})) == ["one"]
    assert names(load({"infra": str(tmp_path / "a"), "other": str(tmp_path / "b")})) == [
        "infra one",
        "other two",
    ]


def test_missing_folder_is_reported_not_fatal(tmp_path: Path) -> None:
    script(tmp_path / "a", "one.sh")
    scripts = load({"infra": str(tmp_path / "a"), "gone": str(tmp_path / "nope")})
    assert scripts.missing == ("gone",)
    assert names(scripts) == ["infra one"]


# --- descriptions


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "#!/usr/bin/env bash\n# Deploy one host, check it. Then more.\n# Second line.\n",
            "Deploy one host, check it.",
        ),
        (
            "#!/usr/bin/env bash\n# Update NixOS on the hosts, safely:\n#   1. a step\n",
            "Update NixOS on the hosts, safely",
        ),
        (
            "#!/usr/bin/env bash\n# Every name through the VIP and the nodes, and where they\n"
            "# differ. Exit status: the count.\n",
            "Every name through the VIP and the nodes, and where they differ.",
        ),
        (
            "#!/usr/bin/env bash\n# shellcheck disable=SC2154\n# The proxy helpers.\n#\n# More.\n",
            "The proxy helpers.",
        ),
        ('#!/usr/bin/env python3\n"""Report the disks."""\nimport os\n', "Report the disks."),
        (
            '#!/usr/bin/env python3\n# -*- coding: utf-8 -*-\n"""\nReport the disks\n'
            'of every node.\n\nDetails.\n"""\n',
            "Report the disks of every node.",
        ),
        ("#!/bin/sh\nexit 0\n", ""),
        ("#!/bin/sh\n\nset -e\n# not at the top\n", ""),
    ],
)
def test_description(tmp_path: Path, text: str, expected: str) -> None:
    assert describe(script(tmp_path, "s", text)) == expected


def test_description_of_a_binary_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "bin"
    path.write_bytes(b"\x7fELF\x00\x00# not a comment")
    assert describe(path) == ""


def test_long_description_is_cut(tmp_path: Path) -> None:
    text = describe(script(tmp_path, "s", "#!/bin/sh\n# " + "word " * 60 + "\n"))
    assert len(text) == 120 and text.endswith("…")


def test_header_whole_comment_layout_kept(tmp_path: Path) -> None:
    text = (
        "#!/usr/bin/env bash\n# shellcheck disable=SC2154\n# Update the hosts:\n"
        "#   1. build;\n#\n# Usage: scripts/s.sh [HOST...]\nset -e\n# not this\n"
    )
    assert header(script(tmp_path, "s.sh", text)) == (
        "Update the hosts:\n  1. build;\n\nUsage: scripts/s.sh [HOST...]"
    )


def test_header_python_docstring(tmp_path: Path) -> None:
    text = '#!/usr/bin/env python3\n"""Report the disks.\n\n    -v  more\n"""\nimport os\n'
    assert header(script(tmp_path, "r.py", text)) == "Report the disks.\n\n-v  more"


def test_help_writes_script_files_as_commands(tmp_path: Path) -> None:
    script(tmp_path, "deploy.sh", "#!/bin/sh\n# Usage: scripts/deploy.sh HOST; then ./check.sh.\n")
    script(tmp_path, "check.sh")
    scripts = load({"infra": str(tmp_path)})
    hit, _ = scripts.find(["deploy"])
    assert scripts.help(hit) == "Usage: labctl run deploy HOST; then labctl run check."


# --- finding one


@pytest.fixture
def two(tmp_path: Path) -> Scripts:
    for name in ("update_proxy.sh", "update_system.sh", "test_proxy.sh", "def.sh"):
        script(tmp_path / "infra", name)
    script(tmp_path / "other", "def.py")
    script(tmp_path / "other", "backup-now")
    return load({"infra": str(tmp_path / "infra"), "other": str(tmp_path / "other")})


def test_exact_name_and_args(two: Scripts) -> None:
    assert found(two, "test_proxy", "--x", "y") == ("infra test_proxy", ["--x", "y"])


def test_folder_then_name(two: Scripts) -> None:
    assert found(two, "other", "def", "arg") == ("other def", ["arg"])
    assert found(two, "infra", "def") == ("infra def", [])


def test_folder_left_out_when_unique(two: Scripts) -> None:
    assert found(two, "backup_now") == ("other backup-now", [])  # `-` and `_` alike


def test_same_name_in_two_folders_needs_the_folder(two: Scripts) -> None:
    with pytest.raises(ScriptError, match="infra def, other def"):
        two.find(["def"])


def test_word_prefix(two: Scripts) -> None:
    assert found(two, "update_pr") == ("infra update_proxy", [])
    assert found(two, "update_sys", "--no-update") == ("infra update_system", ["--no-update"])
    assert found(two, "test") == ("infra test_proxy", [])
    assert found(two, "backup") == ("other backup-now", [])


def test_word_prefix_ambiguous(two: Scripts) -> None:
    with pytest.raises(ScriptError, match="infra update_proxy, infra update_system"):
        two.find(["update"])


@pytest.mark.parametrize("query", ["date_pr", "up_pr", "proxy", "pdate", "update_proxy_x", ""])
def test_no_mid_string_or_inner_partials(two: Scripts, query: str) -> None:
    with pytest.raises(ScriptError):
        two.find([query])


def test_extension_picks_between_same_names(tmp_path: Path) -> None:
    script(tmp_path, "abc.sh")
    script(tmp_path, "abc.py")
    scripts = load({"infra": str(tmp_path)})
    assert found(scripts, "abc.py") == ("abc.py", [])
    with pytest.raises(ScriptError, match="abc.py, abc.sh"):
        scripts.find(["abc"])


def test_extension_accepted_when_not_needed(tmp_path: Path) -> None:
    script(tmp_path, "update_caddy.sh")
    assert found(load({"infra": str(tmp_path)}), "update_caddy.sh") == ("update_caddy", [])


def test_folder_word_falls_back_to_a_script_of_that_name(tmp_path: Path) -> None:
    script(tmp_path / "a", "infra.sh")
    script(tmp_path / "b", "x.sh")
    scripts = load({"infra": str(tmp_path / "b"), "tools": str(tmp_path / "a")})
    # `infra` is a folder, but `arg` names nothing in it: the script called infra gets `arg`.
    assert found(scripts, "infra", "arg") == ("tools infra", ["arg"])


# --- settings


def test_scripts_table_survives_saving_settings(tmp_path: Path) -> None:
    path = tmp_path / "labctl.toml"
    path.write_text('[global]\nlab_config = "/x"\n\n[scripts]\ninfra = "~/infra/scripts"\n')
    write_config(path, {"lab_config": "/y"})
    assert read_config(path) == {"lab_config": "/y"}
    assert read_scripts(path) == {"infra": "~/infra/scripts"}


# --- the command


def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str) -> tuple[int, str]:
    monkeypatch.setenv("LABCTL_CONFIG_FILE", str(tmp_path / "labctl.toml"))
    result = CliRunner().invoke(main, ["run", *args])
    return result.exit_code, result.output


def test_run_passes_args_and_exit_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    script(tmp_path / "s", "echo_args.sh", f'#!/bin/sh\necho "$@" > {out}\nexit 3\n')
    (tmp_path / "labctl.toml").write_text(f'[scripts]\ninfra = "{tmp_path / "s"}"\n')
    code, _ = run(tmp_path, monkeypatch, "echo_a", "-x", "--help", "two words")
    assert code == 3
    assert out.read_text() == "-x --help two words\n"


def test_run_lists_without_a_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script(tmp_path / "s", "update_caddy.sh", "#!/bin/sh\n# Roll the Caddyfile out.\n")
    (tmp_path / "labctl.toml").write_text(f'[scripts]\ninfra = "{tmp_path / "s"}"\n')
    code, output = run(tmp_path, monkeypatch)
    assert code == 0
    assert "update_caddy" in output and "Roll the Caddyfile out." in output


def test_run_lists_as_commands_in_help(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script(tmp_path / "a", "one.sh", "#!/bin/sh\n# The first.\n")
    script(tmp_path / "b", "two.sh")
    (tmp_path / "labctl.toml").write_text(
        f'[scripts]\ninfra = "{tmp_path / "a"}"\nother = "{tmp_path / "b"}"\n'
        f'gone = "{tmp_path / "nope"}"\n'
    )
    code, output = run(tmp_path, monkeypatch)
    assert code == 0
    assert "Commands:" in output and "infra one" in output and "The first." in output
    assert "other two" in output and "(missing)" in output


def test_run_name_help_is_the_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    script(
        tmp_path / "s",
        "deploy.sh",
        f'#!/bin/sh\n# Deploy a host.\n#   scripts/deploy.sh HOST   one host\necho "$@" > {out}\n',
    )
    (tmp_path / "labctl.toml").write_text(f'[scripts]\ninfra = "{tmp_path / "s"}"\n')
    code, output = run(tmp_path, monkeypatch, "dep", "--help")
    assert code == 0 and not out.exists()
    assert "Usage: labctl run deploy [ARGS]..." in output
    assert "  labctl run deploy HOST   one host" in output
    # After an argument, or after `--`, --help is the script's.
    assert run(tmp_path, monkeypatch, "deploy", "x", "--help")[0] == 0
    assert out.read_text() == "x --help\n"
    assert run(tmp_path, monkeypatch, "deploy", "--", "--help")[0] == 0
    assert out.read_text() == "--help\n"


def test_run_without_folders_says_how(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, output = run(tmp_path, monkeypatch, "x")
    assert code == 1 and "[scripts]" in output


def test_run_unknown_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script(tmp_path / "s", "a.sh")
    (tmp_path / "labctl.toml").write_text(f'[scripts]\ninfra = "{tmp_path / "s"}"\n')
    code, output = run(tmp_path, monkeypatch, "zzz")
    assert code == 1 and "No script 'zzz'" in output
