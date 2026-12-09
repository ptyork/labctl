"""The docker command lines (no docker needed: nothing here runs one)."""

from __future__ import annotations

from labctl import docker
from labctl.state import Stack

KEPT = ["--numeric-owner", "--xattrs", "--acls", "--sparse"]
RUN = ["docker", "run", "--rm"]


def test_data_leaves_as_a_tar_from_a_read_only_mount() -> None:
    command = docker.tar_out_hashed("/srv/appdata", "plex", "tautulli")
    assert command[:6] == [*RUN, "-v", "/srv/appdata:/src:ro", docker.HELPER]
    assert command[-3:] == ["--", "plex", "tautulli"]
    assert f'tar -C /src {" ".join(KEPT)} -cpf - "$@" | tee "$f"\n' in command[8]
    # Nothing named: everything in it (a volume, or one directory).
    assert docker.tar_out_hashed("homelab-frodo_db")[-1] == "."


def test_data_arrives_with_ownership_kept() -> None:
    command = docker.tar_in_hashed("/srv/appdata", ".labctl/incoming/x")
    assert command[:7] == [*RUN, "-i", "-v", "/srv/appdata:/dst", docker.HELPER]
    assert f'tar -C "$dst" {" ".join(KEPT)} -xpf -\n' in command[9]
    assert command[-1] == ".labctl/incoming/x"


def test_the_helper_mounts_one_directory_or_volume() -> None:
    assert docker.helper("/srv/appdata", "ls /x", "a", read_only=True) == [
        *RUN, "-v", "/srv/appdata:/x:ro", docker.HELPER, "sh", "-c", "ls /x", "sh", "a",
    ]  # fmt: skip
    assert "pgdata:/x" in docker.helper("pgdata", "true")


def test_a_stack_is_named_by_its_project_and_files() -> None:
    stack = Stack("homelab-frodo", ("docker-compose.yml", "media.yml"))
    assert docker.stack_args(stack) == [
        "-p", "homelab-frodo", "-f", "docker-compose.yml", "-f", "media.yml",
    ]  # fmt: skip
    assert docker.stack_args(Stack("", ())) == []
    assert docker.compose("ps", cli="docker.exe") == ["docker.exe", "compose", "ps"]
    assert docker.snapshot("homelab-frodo")[-2:] == [
        "--filter",
        "label=com.docker.compose.project=homelab-frodo",
    ]


def test_copy_uses_pipefail() -> None:
    cmd = docker.copy("/srv/a", "/srv/b")
    assert cmd[cmd.index(docker.HELPER) + 1 : cmd.index(docker.HELPER) + 5] == [
        "bash",
        "-o",
        "pipefail",
        "-c",
    ]


def test_configured_helper_image_applies_to_all_helper_commands() -> None:
    docker.set_helper_images(
        default="global/debian:slim",
        nodes={"samwise": "samwise/debian:slim", "frodo": ""},
        shared="shared/debian:slim",
    )
    assert "samwise/debian:slim" in docker.helper("/srv/appdata", "true", node="samwise")
    assert "samwise/debian:slim" in docker.copy("/srv/a", "/srv/b", node="samwise")
    assert "samwise/debian:slim" in docker.tar_out_hashed("/srv/appdata", node="samwise")
    assert "samwise/debian:slim" in docker.tar_in_hashed("/srv/appdata", node="samwise")
    assert "global/debian:slim" in docker.helper("/srv/appdata", "true", node="frodo")
    assert "shared/debian:slim" in docker.helper("/srv/appdata", "true", node="unknown")

    docker.set_helper_images(default="global/debian:slim", override="env/debian:slim")
    assert "env/debian:slim" in docker.helper("/srv/appdata", "true", node="samwise")
