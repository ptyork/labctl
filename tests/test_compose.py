from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from labctl.compose import ComposeError, canonical, reduce_config

FIXTURES = Path(__file__).parent / "fixtures"
CIRDAN_APPDATA = "/home/paul/docker/app_data"


@pytest.fixture
def cirdan_config() -> dict[str, Any]:
    config: dict[str, Any] = json.loads((FIXTURES / "cirdan" / "config.json").read_text())
    return config


def test_reduce_cirdan(cirdan_config: dict[str, Any]) -> None:
    state = reduce_config("cirdan", cirdan_config, CIRDAN_APPDATA)
    assert state.node == "cirdan"
    assert list(state.services) == [
        "homelab-cirdan/dockerproxy",
        "homelab-cirdan/dozzle-agent",
        "homelab-cirdan/fileflows",
        "homelab-cirdan/portainer-agent",
    ]

    fileflows = state.services["homelab-cirdan/fileflows"]
    # logs, media and docker.sock are outside the managed root: node-local, not data.
    assert fileflows.data_paths == ("fileflows/data",)
    assert fileflows.stateful

    for stateless in ("dockerproxy", "dozzle-agent", "portainer-agent"):
        assert not state.services[f"homelab-cirdan/{stateless}"].stateful, stateless


def test_fingerprint_changes_only_for_the_edited_service(cirdan_config: dict[str, Any]) -> None:
    before = reduce_config("cirdan", cirdan_config, CIRDAN_APPDATA)
    cirdan_config["services"]["fileflows"]["image"] = "revenz/fileflows:25.1"
    after = reduce_config("cirdan", cirdan_config, CIRDAN_APPDATA)

    changed = [s for s in before.services if before.services[s] != after.services[s]]
    assert changed == ["homelab-cirdan/fileflows"]


def test_fingerprint_ignores_key_order(cirdan_config: dict[str, Any]) -> None:
    before = reduce_config("cirdan", cirdan_config, CIRDAN_APPDATA)
    reordered = json.loads(json.dumps(cirdan_config), object_pairs_hook=lambda p: dict(reversed(p)))
    assert reduce_config("cirdan", reordered, CIRDAN_APPDATA) == before


def test_named_volume_makes_a_service_stateful() -> None:
    config = {
        "services": {
            "db": {
                "volumes": [
                    {"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql/data"}
                ]
            }
        }
    }
    db = reduce_config("cirdan", config, CIRDAN_APPDATA).services["db"]
    assert db.volumes == ("pgdata",)
    assert db.stateful


def test_volumes_by_real_name_and_kind() -> None:
    """Compose gives every top-level volume its real name (project-prefixed unless fixed)."""
    config = {
        "name": "homelab-frodo",
        "services": {
            "app": {
                "volumes": [
                    {"type": "volume", "source": "data", "target": "/data"},
                    {"type": "volume", "source": "shared", "target": "/shared"},
                    {"type": "volume", "source": "disguised", "target": "/cfg"},
                    {"type": "volume", "source": "outside", "target": "/media"},
                    {"type": "volume", "source": "nas", "target": "/nas"},
                    {"type": "volume", "target": "/cache"},
                ]
            }
        },
        "volumes": {
            "data": {"name": "homelab-frodo_data"},
            "shared": {"name": "shared-data", "external": True},
            "disguised": {
                "name": "homelab-frodo_disguised",
                "driver": "local",
                "driver_opts": {"type": "none", "o": "bind", "device": f"{CIRDAN_APPDATA}/app"},
            },
            "outside": {
                "name": "homelab-frodo_outside",
                "driver_opts": {"type": "none", "o": "bind", "device": "/media/tv"},
            },
            "nas": {
                "name": "homelab-frodo_nas",
                "driver_opts": {"type": "nfs", "o": "addr=10.0.0.5", "device": ":/export"},
            },
        },
    }
    state = reduce_config("frodo", config, CIRDAN_APPDATA)
    app = state.services["homelab-frodo/app"]
    assert app.volumes == ("homelab-frodo_data", "shared-data")
    assert app.data_paths == ("app",)  # the bind in disguise, under APPDATA_DIR
    assert app.mounts == (
        ("/data", "volume:homelab-frodo_data"),
        ("/shared", "volume:shared-data"),
        ("/cfg", "app"),
    )
    assert app.anonymous == ("/cache",)
    assert app.remote == (("homelab-frodo_nas", "nfs 10.0.0.5:/export"),)  # never copied
    assert app.data_keys == ("app", "volume:homelab-frodo_data", "volume:shared-data")
    assert state.volumes["shared-data"].external
    assert state.volumes["homelab-frodo_data"].key == "data"
    assert set(state.volumes) == {"homelab-frodo_data", "shared-data"}


def test_mounting_appdata_dir_itself_is_rejected() -> None:
    config = {"services": {"x": {"volumes": [{"type": "bind", "source": CIRDAN_APPDATA}]}}}
    with pytest.raises(ComposeError, match="mounts APPDATA_DIR .* itself"):
        reduce_config("cirdan", config, CIRDAN_APPDATA)


def test_the_labctl_folder_is_reserved() -> None:
    source = f"{CIRDAN_APPDATA}/.labctl/archive/plexms-20260101"
    config = {"services": {"x": {"volumes": [{"type": "bind", "source": source}]}}}
    with pytest.raises(ComposeError, match="is labctl's"):
        reduce_config("cirdan", config, CIRDAN_APPDATA)


def test_a_folder_called_archive_is_ordinary_data() -> None:
    source = f"{CIRDAN_APPDATA}/archive/photos"
    config = {"services": {"x": {"volumes": [{"type": "bind", "source": source}]}}}
    reduce_config("cirdan", config, CIRDAN_APPDATA)


def test_networks_by_real_name_with_their_services() -> None:
    config = {
        "name": "homelab-bilbo",
        "services": {
            "npm": {"image": "npm", "networks": {"reverse_proxy": None, "default": None}},
            "app": {"image": "app", "networks": {"default": None}},
            "host": {"image": "h", "network_mode": "host"},
        },
        "networks": {
            "reverse_proxy": {"name": "reverse_proxy", "driver": "bridge", "ipam": {}},
            "default": {"name": "homelab-bilbo_default"},
        },
    }
    state = reduce_config("bilbo", config, CIRDAN_APPDATA)
    proxy, default = state.networks["reverse_proxy"], state.networks["homelab-bilbo_default"]
    assert (proxy.key, proxy.stack, proxy.services) == ("reverse_proxy", "homelab-bilbo", ("npm",))
    assert proxy.config == '{"driver":"bridge","ipam":{}}'  # the name is the key it is found by
    assert default.services == ("app", "npm")
    assert state.services["homelab-bilbo/npm"].config == canonical(config["services"]["npm"])


def test_external_network_does_not_overwrite_owned_network() -> None:
    from labctl.compose import reduce_stacks
    from labctl.state import Stack

    proxy = (
        Stack("proxy", ("proxy.yml",)),
        {
            "name": "proxy",
            "services": {"npm": {"image": "npm", "networks": {"reverse_proxy": None}}},
            "networks": {
                "reverse_proxy": {"name": "reverse_proxy", "driver": "bridge", "ipam": {}},
            },
        },
    )
    web = (
        Stack("web", ("web.yml",)),
        {
            "name": "web",
            "services": {"app": {"image": "app", "networks": {"reverse_proxy": None}}},
            "networks": {
                "reverse_proxy": {"name": "reverse_proxy", "external": True},
            },
        },
    )
    state = reduce_stacks("bilbo", [proxy, web], CIRDAN_APPDATA)
    net = state.networks["reverse_proxy"]
    assert net.stack == "proxy" and '"driver":"bridge"' in net.config


def test_tmpfs_volume_is_ignored_and_custom_drivers_include_identifier() -> None:
    config = {
        "name": "app",
        "services": {
            "plex": {
                "volumes": [
                    {"type": "volume", "source": "ram", "target": "/transcode"},
                    {"type": "volume", "source": "cloud", "target": "/cloud"},
                ]
            }
        },
        "volumes": {
            "ram": {
                "name": "app_ram",
                "driver": "local",
                "driver_opts": {"type": "tmpfs", "device": "tmpfs"},
            },
            "cloud": {
                "name": "app_cloud",
                "driver": "rclone",
                "driver_opts": {"remote": "gdrive:media"},
            },
        },
    }
    state = reduce_config("frodo", config, CIRDAN_APPDATA)
    plex = state.services["app/plex"]
    assert plex.volumes == () and not plex.stateful
    assert plex.remote == (("app_cloud", "driver rclone (gdrive:media)"),)


def test_configs_secrets_and_build_files_change_service_fingerprint() -> None:
    cfg = {
        "name": "app",
        "services": {
            "web": {
                "image": "nginx",
                "configs": [{"source": "nginx_conf", "target": "/etc/nginx/nginx.conf"}],
                "secrets": [{"source": "api_key"}],
                "build": {"context": "/srv/docker/web", "dockerfile": "Dockerfile"},
            },
            "other": {"image": "alpine"},
        },
        "configs": {"nginx_conf": {"file": "/srv/docker/conf/nginx.conf"}},
        "secrets": {"api_key": {"file": "/srv/docker/sec/key.txt"}},
    }
    base_files = {
        "conf/nginx.conf": "aaa",
        "sec/key.txt": "bbb",
        "web/Dockerfile": "ccc",
        "web/app.py": "ddd",
    }
    s0 = reduce_config("a", cfg, CIRDAN_APPDATA, deploy_dir="/srv/docker", files=base_files)
    s_cfg = reduce_config(
        "a",
        cfg,
        CIRDAN_APPDATA,
        deploy_dir="/srv/docker",
        files={**base_files, "conf/nginx.conf": "x"},
    )
    s_sec = reduce_config(
        "a", cfg, CIRDAN_APPDATA, deploy_dir="/srv/docker", files={**base_files, "sec/key.txt": "x"}
    )
    s_build = reduce_config(
        "a", cfg, CIRDAN_APPDATA, deploy_dir="/srv/docker", files={**base_files, "web/app.py": "x"}
    )
    for changed in (s_cfg, s_sec, s_build):
        assert changed.services["app/web"].fingerprint != s0.services["app/web"].fingerprint
        assert changed.services["app/other"].fingerprint == s0.services["app/other"].fingerprint
