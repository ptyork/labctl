from __future__ import annotations

from pathlib import Path

import pytest
from conftest import needs_docker

from labctl.bundle import (
    Desired,
    Location,
    check_dirs,
    discover_stacks,
    resolve_desired,
    stack_candidates,
)
from labctl.compose import ComposeError
from labctl.settings import Secrets, Settings
from labctl.state import Stack


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def test_stack_candidates_skip_included_and_disabled_files(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "main.yml": "include: [part.yml, {path: [./long.yml]}, apps/app.yml]\n",
            "part.yml": "include:\n  - deepest.yaml\n",  # top-level files are followed
            "long.yml": "services: {}\n",
            "deepest.yaml": "services: {}\n",
            "apps/app.yml": "include: [../other.yaml]\n",  # files in folders are not read
            "other.yaml": "services: {}\n",
            "old.disabled.yml": "services: {}\n",
            "broken.yml": "services: [\n",
            "folder.yml/x": "",  # a folder is not a file
            "notes.txt": "",
        },
    )
    location = Location(str(tmp_path))
    assert stack_candidates(location, location.names()) == ["broken.yml", "main.yml", "other.yaml"]


@pytest.fixture
def repo(tmp_path: Path) -> Settings:
    write(
        tmp_path / "repo",
        {
            "apps/plex.yml": "services:\n  plex:\n    image: plex\n"
            "    volumes: ['${APPDATA_DIR}/plex:/config']\n",
            "nodes/frodo/node.env": "DEPLOY_DIR=/srv/docker\nAPPDATA_DIR=/srv/appdata\n",
        },
    )
    return Settings(lab_config=tmp_path / "repo", config_dir=tmp_path / "config")


def resolve(settings: Settings, tmp_path: Path, files: dict[str, str]) -> Desired:
    write(settings.nodes_dir / "frodo", files)
    return resolve_desired(settings, "frodo", Secrets(), tmp_path / "work", None)


@needs_docker
def test_stacks_are_found_named_and_resolved_as_on_the_node(repo: Settings, tmp_path: Path) -> None:
    desired = resolve(
        repo,
        tmp_path,
        {
            "media.yml": "name: media\ninclude: [apps/plex.yml]\n",
            "media-extra.yml": "name: media\nservices: {tdarr: {image: tdarr}}\n",
            "infra.yml": "include: [infra-part.yml]\nservices: {npm: {image: npm}}\n",
            "infra-part.yml": "services:\n  proxy: {image: proxy, volumes: ['./certs:/certs']}\n",
            "settings.yml": "theme: dark\n",
        },
    )
    state = desired.state
    assert dict(state.stacks) == {
        "docker": Stack("docker", ("infra.yml",)),  # no name: DEPLOY_DIR's folder name
        "media": Stack("media", ("media-extra.yml", "media.yml")),
    }
    assert {k: s.stack for k, s in state.services.items()} == {
        "docker/npm": "docker",
        "docker/proxy": "docker",
        "media/plex": "media",
        "media/tdarr": "media",
    }
    assert state.services["media/plex"].data_paths == ("plex",)
    assert list(desired.not_stacks) == ["settings.yml"]
    assert "additional properties 'theme' not allowed" in desired.not_stacks["settings.yml"]
    # Paths compose resolved under the local bundle are reported as they are on the node.
    proxy = desired.service_config("docker/proxy")
    assert proxy["volumes"][0]["source"] == "/srv/docker/certs"
    assert "infra-part.yml" in desired.files


@needs_docker
def test_two_stacks_on_one_node_may_share_a_service_name(repo: Settings, tmp_path: Path) -> None:
    desired = resolve(
        repo,
        tmp_path,
        {
            "a.yml": "name: a\ninclude: [apps/plex.yml]\n",
            "b.yml": "name: b\nservices: {plex: {image: plex}}\n",
        },
    )
    assert sorted(desired.state.services) == ["a/plex", "b/plex"]
    assert desired.state.services["a/plex"].name == "plex"
    assert desired.state.services["b/plex"].stack == "b"


def test_node_files_may_not_shadow_the_lab_config(repo: Settings, tmp_path: Path) -> None:
    with pytest.raises(ComposeError, match="would both be DEPLOY_DIR/apps"):
        resolve(repo, tmp_path, {"apps/mine.yml": "services: {}\n"})


@needs_docker
def test_discovery_works_on_any_folder_of_compose_files(tmp_path: Path) -> None:
    """The same rule finds stacks in a node's DEPLOY_DIR (run through ssh there)."""
    home = tmp_path / "docker"
    write(
        home,
        {
            "stack.yml": "name: one\ninclude: [part.yml]\n",
            "part.yml": "services: {a: {image: alpine}}\n",
            "stack2.yml": "services: {b: {image: alpine}}\n",
            "notes.yml": "theme: dark\n",
        },
    )
    stacks, not_stacks = discover_stacks(Location(str(home)))
    assert stacks == [Stack("docker", ("stack2.yml",)), Stack("one", ("stack.yml",))]
    assert list(not_stacks) == ["notes.yml"]


def test_appdata_dir_is_independent_of_deploy_dir_or_inside_it() -> None:
    check_dirs("cirdan", "/home/paul/docker", "/home/paul/docker/app_data")
    check_dirs("frodo", "/zconfig/docker", "/zconfig/appdata")
    check_dirs("x", "/srv/docker", "/srv/docker-data")  # a sibling that shares a prefix
    with pytest.raises(ComposeError, match=r"DEPLOY_DIR \(/home/paul/docker\) is APPDATA_DIR"):
        check_dirs("bilbo", "/home/paul/docker", "/home/paul/docker")
    with pytest.raises(ComposeError, match="is inside APPDATA_DIR"):
        check_dirs("x", "/home/paul/docker", "/home/paul")


def test_is_compose_file_distinguishes_compose_and_broken_yaml_from_config_yaml(
    tmp_path: Path,
) -> None:
    from labctl.bundle import _is_compose_file

    write(
        tmp_path,
        {
            "docker-compose.yml": "theme: dark\n",  # standard compose filename
            "media.yml": "name: media\nservices:\n  plex: {image: plex}\n",
            "broken.yml": "services: [\n",  # invalid YAML syntax
            "settings.yml": "theme: dark\n",  # valid non-compose YAML
            "empty.yml": "# comment only\n",
        },
    )
    loc = Location(str(tmp_path))
    assert _is_compose_file(loc, "docker-compose.yml") is True
    assert _is_compose_file(loc, "media.yml") is True
    assert _is_compose_file(loc, "broken.yml") is True
    assert _is_compose_file(loc, "settings.yml") is False
    assert _is_compose_file(loc, "empty.yml") is False


@needs_docker
def test_broken_compose_file_fails_resolution_instead_of_dropping_services(
    repo: Settings, tmp_path: Path
) -> None:
    with pytest.raises(ComposeError, match="compose file\\(s\\) failed to resolve"):
        resolve(repo, tmp_path, {"docker-compose.yml": "services:\n  plex:\n    bad_key: 1\n"})
    with pytest.raises(ComposeError, match="compose file\\(s\\) failed to resolve"):
        resolve(repo, tmp_path / "s2", {"broken.yml": "services: [\n"})


@needs_docker
def test_compose_file_with_env_file_dotenv_resolves(repo: Settings, tmp_path: Path) -> None:
    desired = resolve(
        repo,
        tmp_path,
        {
            "docker-compose.yml": (
                "name: app\nservices:\n  web:\n    image: nginx\n    env_file: [.env]\n"
            ),
        },
    )
    assert "app/web" in desired.state.services
    assert desired.service_config("app/web")["environment"]["APPDATA_DIR"] == "/srv/appdata"


@needs_docker
def test_compose_override_file_merges_after_base(repo: Settings, tmp_path: Path) -> None:
    desired = resolve(
        repo,
        tmp_path,
        {
            "compose.yaml": (
                "services:\n  web:\n    image: nginx\n    environment:\n      MODE: base\n"
            ),
            "compose.override.yaml": (
                "services:\n  web:\n    environment:\n"
                "      MODE: override\n      EXTRA: '${APPDATA_DIR}'\n"
            ),
        },
    )
    assert dict(desired.state.stacks) == {
        "docker": Stack("docker", ("compose.yaml", "compose.override.yaml")),
    }
    env = desired.service_config("docker/web")["environment"]
    assert env["MODE"] == "override" and env["EXTRA"] == "/srv/appdata"


@needs_docker
def test_node_toml_is_never_copied_into_bundle(repo: Settings, tmp_path: Path) -> None:
    desired = resolve(
        repo,
        tmp_path,
        {
            "node.toml": 'ssh_user = "root"\nhelper_image = "mirror/debian:slim"\n',
            "docker-compose.yml": "name: app\nservices:\n  web:\n    image: nginx\n",
        },
    )
    assert "node.toml" not in desired.files
    assert "node.env" not in desired.files
    assert not (desired.bundle / "node.toml").exists()


@needs_docker
def test_node_name_and_host_ip_sentinels_resolve_in_bundle(repo: Settings, tmp_path: Path) -> None:
    shared = repo.nodes_dir / "_shared"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "common.env").write_text("TZ=UTC\nHOST_IP=_HOST_IP_\nNODE_NAME=_NODE_NAME_\n")
    desired = resolve(
        repo,
        tmp_path,
        {
            "docker-compose.yml": (
                "name: app\n"
                "services:\n"
                "  agent:\n"
                "    image: alpine\n"
                "    container_name: agent-${NODE_NAME}\n"
                "    labels:\n"
                "      proxy: '${HOST_IP}:8080'\n"
            ),
        },
    )
    cfg = desired.service_config("app/agent")
    assert cfg["container_name"] == "agent-frodo"
    assert cfg["labels"]["proxy"].endswith(":8080")
    assert desired.env.placeholders == ()


def test_dotenv_as_env_file_is_found_through_includes(tmp_path: Path) -> None:
    from labctl.bundle import _vars_by_name

    write(
        tmp_path,
        {
            "docker-compose.yml": "include: [apps/app.yml]\n",
            "apps/app.yml": "services:\n  web:\n    image: nginx\n    env_file: [../.env]\n",
            "clean.yml": "services:\n  ok:\n    image: nginx\n    env_file: apps/other.env\n",
        },
    )
    assert _vars_by_name(tmp_path, ["docker-compose.yml"]) is None
    assert _vars_by_name(tmp_path, ["clean.yml"]) == set()


@needs_docker
def test_variables_used_without_a_reference_are_not_unused(repo: Settings, tmp_path: Path) -> None:
    env = (settings_env := repo.nodes_dir / "frodo" / "node.env").read_text()
    names = ("TZ", "MAPPED", "ARG", "MY_SECRET", "MY_CONFIG", "COMPOSE_PROFILES", "LEFTOVER")
    settings_env.write_text(env.rstrip() + "\n" + "".join(f"{name}=x\n" for name in names))
    desired = resolve(
        repo,
        tmp_path,
        {
            "app.yml": "include: [part.yml]\nservices:\n  web: {image: x, environment: [TZ, A=b]}\n"
            "secrets: {s: {environment: MY_SECRET}}\nconfigs: {c: {environment: MY_CONFIG}}\n",
            "part.yml": "services:\n  built:\n    build: {context: ., args: [ARG]}\n"
            "    environment: {MAPPED: }\n",
        },
    )
    assert set(desired.env.unused_vars) & set(names) == {"LEFTOVER"}
