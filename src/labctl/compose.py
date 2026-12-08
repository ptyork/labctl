"""Turn `docker compose config` output into planner state.

Pure functions only: callers run compose. Compose does all interpolation, includes, merging and
`extends`; labctl reads only its resolved output, so how the repo's files are organised does not
matter.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from labctl.layout import LABCTL_DIR
from labctl.state import (
    Dirs,
    Network,
    NodeState,
    Service,
    Stack,
    Volume,
    make_data_key,
    volume_key,
)


class ComposeError(Exception):
    pass


def reduce_stacks(
    node: str,
    resolved: Sequence[tuple[Stack, Mapping[str, Any]]],
    appdata_dir: str | Dirs,
    running: Collection[str] | None = None,
    deploy_dir: str = "",
    files: Mapping[str, str] | None = None,
) -> NodeState:
    """
    Reduce each stack's resolved compose JSON to the planner's view of one node.

    Args:
        node (str):
            The node's name.
        resolved (Sequence[tuple[Stack, Mapping[str, Any]]]):
            Each stack, with its resolved config.
        appdata_dir (str):
            The node's APPDATA_DIR: bind mounts under it are data.
        running (Collection[str] | None):
            On a node, the projects that have containers there: an unstarted leftover stack file
            defining the same service (same config or overlapping data) as a running stack yields
            to the running one (default: None).

    Returns:
        NodeState:
            The node's services (keyed by ``stack/name``), stacks, volumes and networks.
    """
    services: dict[str, Service] = {}
    by_name: dict[str, list[Service]] = {}
    volumes: dict[str, Volume] = {}
    networks: list[Network] = []
    for stack, config in resolved:
        one = reduce_config(node, config, appdata_dir, stack, deploy_dir=deploy_dir, files=files)
        for volume in one.volumes.values():
            # An owning stack's definition (external=False) beats an external: true reference.
            prev = volumes.get(volume.name)
            if prev is None or (prev.external and not volume.external):
                volumes[volume.name] = volume
        networks += one.networks.values()
        for service in one.services.values():
            if running is not None:
                dup = _same_service_running(service, by_name.get(service.name, ()), running)
                if dup is not None:
                    if stack.name in running:
                        services.pop(dup.key, None)
                        by_name[service.name].remove(dup)
                    else:
                        continue
            services[service.key] = service
            by_name.setdefault(service.name, []).append(service)
    return NodeState.of(
        node,
        *services.values(),
        stacks=[stack for stack, _ in resolved],
        volumes=volumes.values(),
        networks=networks,
    )


def _same_service_running(
    service: Service, existing: Sequence[Service], running: Collection[str]
) -> Service | None:
    """If an existing service with the same compose name has the opposite running state and
    matches this one's config or data (a leftover file for an already-running stack), return it."""
    is_up = service.stack in running
    for other in existing:
        if (other.stack in running) == is_up:
            continue
        same_config = bool(service.config and service.config == other.config)
        shared_data = bool(
            service.data_keys and set(service.data_keys).intersection(other.data_keys)
        )
        if same_config or shared_data:
            return other
    return None


def reduce_config(
    node: str,
    config: Mapping[str, Any],
    appdata_dir: str | Dirs,
    stack: Stack | None = None,
    deploy_dir: str = "",
    files: Mapping[str, str] | None = None,
) -> NodeState:
    """
    Reduce one stack's resolved compose JSON.

    Named volumes, from the top-level ``volumes:``:
        - local (the usual): node data, by real name;
        - local with ``o: bind`` and a ``device``: a bind mount of the device path;
        - another driver, or nfs/cifs ``driver_opts``: the data lives elsewhere; never copied, but
          listed (``remote``) so the plan can say so;
        - anonymous (no source): no stable name; listed, never moved.

    Args:
        node (str):
            The node's name.
        config (Mapping[str, Any]):
            The stack's resolved config (``docker compose config --format json``).
        appdata_dir (str):
            The node's APPDATA_DIR: bind mounts under it are data.
        stack (Stack | None):
            The stack (default: one named like the config, no files recorded).

    Returns:
        NodeState:
            The stack's services, volumes and networks.
    """
    stack = stack or Stack(str(config.get("name", "")), ())
    resolved: Mapping[str, Any] = config.get("services") or {}
    if isinstance(appdata_dir, Dirs):
        roots = appdata_dir.roots
        primary_var = appdata_dir.primary_root_var
    else:
        roots = (("APPDATA_DIR", appdata_dir),)
        primary_var = "APPDATA_DIR"
    declared: Mapping[str, Any] = config.get("volumes") or {}

    services: list[Service] = []
    used: dict[str, Volume] = {}
    for name in sorted(resolved):
        data_paths: list[str] = []
        volumes: list[str] = []
        mounts: list[tuple[str, str]] = []
        anonymous: list[str] = []
        remote: list[tuple[str, str]] = []
        for mount in resolved[name].get("volumes") or []:
            kind, source, target = mount.get("type"), mount.get("source"), mount.get("target")
            if kind == "volume" and not source:
                anonymous.append(str(target or ""))
                continue
            if kind == "volume":
                info = declared.get(source) or {}
                if _is_ephemeral(info):
                    continue
                device = _bind_device(info)
                where = _remote(info)
                if device is None and where:
                    remote.append((str(info.get("name") or source), where))
                    continue
                if device is None:
                    volume = Volume(
                        name=str(info.get("name") or source),
                        key=str(source),
                        stack=stack.name,
                        external=bool(info.get("external")),
                    )
                    used[volume.name] = volume
                    if volume.name not in volumes:
                        volumes.append(volume.name)
                    if target:
                        mounts.append((str(target), volume_key(volume.name)))
                    continue
                kind, source = "bind", device
            if kind == "bind":
                relative = _data_key(PurePosixPath(source), roots, primary_var, f"{node}: {name}")
                if relative is None:
                    continue
                if relative not in data_paths:
                    data_paths.append(relative)
                if target:
                    mounts.append((str(target), relative))
        services.append(
            Service(
                name=name,
                data_paths=tuple(data_paths),
                volumes=tuple(volumes),
                # The stack is part of it: a service moved to another stack is recreated there.
                fingerprint=_service_fingerprint(
                    stack.name, resolved[name], config, deploy_dir, files
                ),
                mounts=tuple(mounts),
                stack=stack.name,
                anonymous=tuple(anonymous),
                remote=tuple(dict.fromkeys(remote)),
                config=canonical(resolved[name]),
            )
        )
    return NodeState.of(
        node,
        *services,
        stacks=[stack],
        volumes=used.values(),
        networks=_networks(config, stack.name),
    )


def _service_fingerprint(
    stack: str,
    service: Mapping[str, Any],
    config: Mapping[str, Any],
    deploy_dir: str,
    files: Mapping[str, str] | None,
) -> str:
    """Hash a service's resolved definition, plus any top-level ``configs``/``secrets`` it uses
    and the contents of any local config/secret/build files under ``deploy_dir``."""
    payload: dict[str, Any] = {"stack": stack, "service": service}
    for section in ("configs", "secrets"):
        refs = service.get(section) or []
        declared = config.get(section) or {}
        if not isinstance(refs, list) or not isinstance(declared, Mapping):
            continue
        extra: dict[str, Any] = {}
        for ref in refs:
            source = ref.get("source") if isinstance(ref, Mapping) else ref
            if not isinstance(source, str) or source not in declared:
                continue
            top = declared[source] or {}
            entry: dict[str, Any] = {"definition": top}
            if isinstance(top, Mapping) and isinstance(top.get("file"), str):
                rel = _under_deploy(top["file"], deploy_dir)
                if rel is not None and files and rel in files:
                    entry["sha256"] = files[rel]
            extra[source] = entry
        if extra:
            payload[section] = extra
    build = service.get("build")
    if isinstance(build, Mapping) and files and deploy_dir:
        build_files = _build_file_hashes(build, deploy_dir, files)
        if build_files:
            payload["build_files"] = build_files
    return fingerprint(payload)


def _under_deploy(path: str, deploy_dir: str) -> str | None:
    """``path`` relative to ``deploy_dir`` (``"."`` for ``deploy_dir`` itself), or None."""
    if not deploy_dir or not path:
        return None
    target, base = PurePosixPath(path), PurePosixPath(deploy_dir)
    if not target.is_relative_to(base):
        return None
    rel = target.relative_to(base).as_posix()
    return rel


def _build_file_hashes(
    build: Mapping[str, Any], deploy_dir: str, files: Mapping[str, str]
) -> dict[str, str]:
    """Hashes of files under a service's build context and dockerfile (within ``deploy_dir``)."""
    found: dict[str, str] = {}
    context = build.get("context")
    dockerfile = build.get("dockerfile") or "Dockerfile"
    if isinstance(context, str):
        ctx_rel = _under_deploy(context, deploy_dir)
        if ctx_rel == ".":
            if isinstance(dockerfile, str) and dockerfile in files:
                found[dockerfile] = files[dockerfile]
        elif ctx_rel:
            prefix = ctx_rel + "/"
            for rel, digest in files.items():
                if rel == ctx_rel or rel.startswith(prefix):
                    found[rel] = digest
            if isinstance(dockerfile, str):
                df_path = (
                    dockerfile
                    if dockerfile.startswith("/")
                    else str(PurePosixPath(context) / dockerfile)
                )
                df_rel = _under_deploy(df_path, deploy_dir)
                if df_rel and df_rel in files:
                    found[df_rel] = files[df_rel]
    return found


def _networks(config: Mapping[str, Any], stack: str) -> list[Network]:
    """The stack's owned top-level networks (compose lists only those a service uses), by real
    name. External networks are skipped: compose never creates or recreates them."""
    services: Mapping[str, Any] = config.get("services") or {}
    found = []
    for key, info in sorted((config.get("networks") or {}).items()):
        info = info or {}
        if info.get("external"):
            continue
        attached = tuple(
            name for name in sorted(services) if key in (services[name].get("networks") or {})
        )
        found.append(
            Network(
                name=str(info.get("name") or f"{stack}_{key}"),
                key=str(key),
                stack=stack,
                config=canonical({k: v for k, v in info.items() if k != "name"}),
                services=attached,
            )
        )
    return found


def _is_ephemeral(info: Mapping[str, Any]) -> bool:
    """Whether a local volume is RAM-only (``driver_opts.type: tmpfs``): never node data."""
    opts = info.get("driver_opts") or {}
    return (info.get("driver") or "local") == "local" and str(
        opts.get("type", "")
    ).lower() == "tmpfs"


def _bind_device(info: Mapping[str, Any]) -> str | None:
    """The host path of a local volume that is a bind mount in disguise (o: bind, device: P)."""
    opts = info.get("driver_opts") or {}
    if (info.get("driver") or "local") != "local" or not opts.get("device"):
        return None
    if "bind" not in str(opts.get("o", "")).split(","):
        return None
    return str(opts["device"])


def _remote(info: Mapping[str, Any]) -> str:
    """Where a volume's data is when it is not on the node (another driver, or a network
    filesystem): "nfs 10.0.0.5:/export", "driver rclone (media)"; "" for node data."""
    driver = str(info.get("driver") or "local")
    opts = info.get("driver_opts") or {}
    if driver != "local":
        ident = str(
            opts.get("remote") or opts.get("device") or opts.get("path") or info.get("name") or ""
        )
        return f"driver {driver} ({ident})" if ident else f"driver {driver}"
    kind = str(opts.get("type", "")).lower()
    if not kind.startswith(("nfs", "cifs", "smb")):
        return ""
    device = str(opts.get("device", ""))
    if device.startswith("//"):  # CIFS names the server itself: //nas/share
        return f"{kind} {device}"
    options = {
        k: v for k, _, v in (option.partition("=") for option in str(opts.get("o", "")).split(","))
    }
    return f"{kind} {options.get('addr', '')}{device}"  # NFS: addr=10.0.0.5, device :/export


def relocate(value: Any, local: str, remote: str) -> Any:
    """``value`` with every path string under ``local`` rewritten to be under ``remote``."""
    if isinstance(value, str):
        if value == local or value.startswith(local + "/"):
            return remote + value[len(local) :]
        return value
    if isinstance(value, dict):
        return {key: relocate(item, local, remote) for key, item in value.items()}
    if isinstance(value, list):
        return [relocate(item, local, remote) for item in value]
    return value


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def fingerprint(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _data_key(
    source: PurePosixPath,
    roots: tuple[tuple[str, str], ...],
    primary_var: str,
    label: str,
) -> str | None:
    """A bind source as a data key under one of the outermost managed roots, or None."""
    for var, raw in roots:
        root = PurePosixPath(raw)
        if source == root:
            raise ComposeError(
                f"{label}: mounts {var} '{root}' itself; moving it would copy every service's data"
            )
        if not source.is_relative_to(root):
            continue
        relative = source.relative_to(root)
        if relative.parts[0] == LABCTL_DIR:
            raise ComposeError(f"{label}: mounts {source}, but {root}/{LABCTL_DIR}/ is labctl's")
        return make_data_key(var, str(relative), primary_var)
    return None
