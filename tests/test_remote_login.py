"""ssh logins: the node's user, and logins that need a person (asked once, in a terminal, kept
for the run, and the call made again)."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from labctl import remote as remote_module
from labctl.remote import (
    LOGIN_PERSIST,
    Remote,
    Unreachable,
    node_remote,
    set_ssh_users,
    use_ssh_user,
    wants_login,
)

DENIED = "paul@frodo: Permission denied (publickey,keyboard-interactive).\n"


def test_which_refusals_a_person_could_answer() -> None:
    assert wants_login(DENIED)
    assert wants_login("Permission denied (publickey,password).")
    # Only keys: maybe a key whose passphrase no agent holds; ssh asks, or fails at once.
    assert wants_login("Permission denied (publickey).")
    assert not wants_login("ssh: connect to host frodo port 22: Connection timed out")


def runs(*results: tuple[int, str]) -> tuple[list[list[str]], Any]:
    """A subprocess.run giving these (code, stderr) in turn; the argv it was called with."""
    calls: list[list[str]] = []
    left = list(results)

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        code, stderr = left.pop(0)
        return subprocess.CompletedProcess(argv, code, "ok\n" if not code else "", stderr)

    return calls, run


def test_a_refused_call_logs_in_and_runs_again(monkeypatch: pytest.MonkeyPatch) -> None:
    logins: list[str] = []
    monkeypatch.setattr(
        remote_module, "login", lambda host, timeout, user: logins.append(host) or True
    )
    calls, run = runs((255, DENIED), (0, ""))
    monkeypatch.setattr(subprocess, "run", run)
    result = Remote("frodo").execute(["true"], "/")
    assert result.code == 0 and logins == ["frodo"] and len(calls) == 2


def test_no_login_means_the_node_cannot_be_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module, "login", lambda host, timeout, user: False)
    _, run = runs((255, DENIED))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(Unreachable, match="Permission denied"):
        Remote("frodo").execute(["true"], "/")


def test_without_a_terminal_nothing_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.sys.stdin, "isatty", lambda: False)
    calls, run = runs()
    monkeypatch.setattr(subprocess, "run", run)
    assert remote_module.login("frodo") is False and calls == []


#############################################################################

# The node's ssh user

#############################################################################


def test_a_user_from_the_lab_config_goes_before_the_alias() -> None:
    assert Remote("samwise", user="root").argv("id")[-4:] == ["-l", "root", "samwise", "sh -c id"]
    assert Remote("frodo").argv("id")[-2:] == ["frodo", "sh -c id"]  # ~/.ssh/config's user


def test_ssh_options_include_pid_control_path_keepalives_and_posix_wrap() -> None:
    argv = Remote("frodo").argv("cd /srv && ls")
    assert f"ControlPath={remote_module.CONTROL_PATH}" in argv
    assert str(remote_module.os.getpid()) in remote_module.CONTROL_PATH
    assert f"ServerAliveInterval={remote_module.SERVER_ALIVE_INTERVAL}" in argv
    assert f"ServerAliveCountMax={remote_module.SERVER_ALIVE_COUNT_MAX}" in argv
    assert argv[-1] == "sh -c 'cd /srv && ls'"


def test_node_remote_takes_the_user_set_for_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.socket, "gethostname", lambda: "aragorn.local")
    set_ssh_users({"samwise": "root", "frodo": "", "aragorn": "me"})
    assert node_remote("samwise").user == "root"
    assert node_remote("frodo").user == ""
    assert node_remote("aragorn").local and node_remote("aragorn").user == ""  # no ssh
    assert node_remote("aragorn.local").local
    use_ssh_user("frodo", "paul")
    use_ssh_user("samwise", "")
    assert (node_remote("frodo").user, node_remote("samwise").user) == ("paul", "")


def test_a_refused_call_logs_in_as_the_node_s_user(monkeypatch: pytest.MonkeyPatch) -> None:
    logins: list[tuple[str, str]] = []
    monkeypatch.setattr(
        remote_module, "login", lambda host, timeout, user: logins.append((host, user)) or True
    )
    _, run = runs((255, DENIED), (0, ""))
    monkeypatch.setattr(subprocess, "run", run)
    Remote("samwise", user="root").execute(["true"], "/")
    assert logins == [("samwise", "root")]


def test_a_login_is_kept_for_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The master a prompt opened outlives a long wait at a question (ControlPersist=120 would
    not); close_all ends it, as the user it was opened as."""
    monkeypatch.setattr(remote_module.os, "name", "posix")
    monkeypatch.setattr(remote_module.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(remote_module.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(remote_module, "_asked", set())
    calls, run = runs((0, ""), (0, ""))
    monkeypatch.setattr(subprocess, "run", run)
    assert remote_module.login("samwise", 5, "root")
    assert f"ControlPersist={LOGIN_PERSIST}" in calls[0]
    assert calls[0][-4:] == ["-fN", "-l", "root", "samwise"]
    set_ssh_users({"samwise": "root"})
    Remote.close_all(["samwise"])
    assert calls[1][-5:] == ["-O", "exit", "-l", "root", "samwise"]


def test_a_login_is_asked_once_per_user_and_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(remote_module.os, "name", "posix")
    monkeypatch.setattr(remote_module.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(remote_module.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(remote_module, "_asked", set())
    calls, run = runs((0, ""), (0, ""), (0, ""))
    monkeypatch.setattr(subprocess, "run", run)
    remote_module.login("samwise", 5, "root")
    remote_module.login("samwise", 5, "root")  # asked already: the master is checked
    remote_module.login("samwise", 5, "paul")  # another user: asked
    assert ["-O", "check"] == calls[1][-5:-3]
    assert "-fN" in calls[0] and "-fN" in calls[2]
