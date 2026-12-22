"""What the agent may ask of the Docker engine (ordo/control/docker_guard.py enforces it).

The agent keeps `run`, `build`, `compose` and `exec`. It is refused what would give it the host, the
GPU without a lease, or the end of data it did not create:

- a container with more than an ordinary container's rights: privileged, added capabilities, devices,
  host namespaces, or a host folder other than the code folder the agent itself has;
- entering, or copying files in or out of, a container that has such rights (ops-controller first);
- a container on the GPU unless it names a running lease in the label `ordo.lease`;
- removing a volume that was not created through the guard, and the prunes that would;
- changing its own container or ops-controller.

Everything here is closed by default: an engine route, or a container option, that this file does not
know is refused. The engine reads JSON keys in any case and merges repeated ones, so bodies are parsed
strictly (`parse_body`, `fields`) and the guard sends on what it judged, never the original bytes.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

# On every container and volume created through the guard.
CREATED_LABEL = "ordo.docker-guard"
# The id of the running GPU lease a GPU container belongs to.
LEASE_LABEL = "ordo.lease"
# The Compose services the agent may look at but not change: itself, and the control plane.
PROTECTED_SERVICES = frozenset({"agent", "ops-controller"})


class Refused(Exception):
    """The engine is not asked. The message is what the agent reads, so it says what to do instead."""


# ── routes ──────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Call:
    """One engine call: `action` names the rule, `name` is the container, volume or image it is about."""

    method: str
    action: str
    name: str = ""


_VERSION_PREFIX = re.compile(r"^/v\d+\.\d+(?=/)")
_NAME = r"([A-Za-z0-9][A-Za-z0-9_.-]*)"
_IMAGE = r"([A-Za-z0-9][A-Za-z0-9_.:/@-]*)"
_ROUTES: tuple[tuple[str, re.Pattern[str], str], ...] = tuple(
    (method, re.compile(pattern), action) for method, pattern, action in (
        # Files and streams of a container: more than a read.
        ("GET", rf"/containers/{_NAME}/archive", "container.copy"),
        ("HEAD", rf"/containers/{_NAME}/archive", "container.copy"),
        ("PUT", rf"/containers/{_NAME}/archive", "container.copy"),
        ("GET", rf"/containers/{_NAME}/export", "container.copy"),
        ("GET", rf"/containers/{_NAME}/attach/ws", "container.attach"),
        ("POST", rf"/containers/{_NAME}/attach", "container.attach"),
        ("POST", rf"/containers/{_NAME}/exec", "container.exec"),
        # Reads.
        ("GET", rf"/containers/{_NAME}/(?:json|logs|top|stats|changes)", "read"),
        ("GET", r"/(?:_ping|version|info|events|system/df|containers/json|images/json|images/search|volumes|networks)",
         "read"),
        ("HEAD", r"/_ping", "read"),
        ("GET", rf"/images/{_IMAGE}/(?:json|history|get)", "read"),
        ("GET", r"/images/get", "read"),
        ("GET", rf"/distribution/{_IMAGE}/json", "read"),
        ("GET", rf"/(?:volumes|networks)/{_NAME}", "read"),
        ("GET", rf"/exec/{_NAME}/json", "read"),
        ("POST", rf"/containers/{_NAME}/wait", "read"),
        # Containers.
        ("POST", r"/containers/create", "container.create"),
        ("POST", rf"/containers/{_NAME}/(?:start|restart)", "container.start"),
        ("POST", rf"/containers/{_NAME}/(?:stop|kill|pause|unpause|rename|resize)", "container.change"),
        ("POST", rf"/containers/{_NAME}/update", "container.update"),
        ("DELETE", rf"/containers/{_NAME}", "container.remove"),
        ("POST", rf"/exec/{_NAME}/start", "exec.start"),
        ("POST", rf"/exec/{_NAME}/resize", "exec.resize"),
        # Images and builds.
        ("POST", r"/build", "image.build"),
        ("POST", r"/session", "image.session"),
        ("POST", r"/commit", "image.commit"),
        ("POST", rf"/images/{_IMAGE}/tag", "image.tag"),
        ("POST", r"/images/create", "image.pull"),
        ("POST", rf"/images/{_IMAGE}/push", "image.push"),
        ("DELETE", rf"/images/{_IMAGE}", "image.remove"),
        ("POST", r"/build/prune", "prune"),   # the build cache only
        ("POST", r"/auth", "auth"),
        # Volumes and networks.
        ("POST", r"/volumes/create", "volume.create"),
        ("DELETE", rf"/volumes/{_NAME}", "volume.remove"),
        ("POST", r"/networks/create", "network.create"),
        ("POST", rf"/networks/{_NAME}/(?:connect|disconnect)", "network.connect"),
        ("DELETE", rf"/networks/{_NAME}", "network.remove"),
    )
)
_REFUSED_ROUTES = {
    "/containers/prune": "a prune also removes stack containers that are stopped on purpose (a model evicted for "
                         "a GPU lease). Remove your own by name: docker rm <name>.",
    "/volumes/prune": "a prune can delete data nobody can restore. Remove your own by name: docker volume rm <name>.",
    "/images/prune": "a prune also removes the image of a stack service whose container is gone, and the stack "
                     "cannot start it again until the host rebuilds it. Remove your own by name: docker rmi <name>.",
    "/networks/prune": "a prune also removes a stack network that has no running container. Remove your own by "
                       "name: docker network rm <name>.",
    "/images/load": "a loaded archive can replace the image of a stack service. Build or pull the image instead.",
}
# Calls that turn into a raw two-way stream once the engine answers 101.
STREAMS = frozenset({"container.attach", "exec.start", "image.session"})


def route(method: str, path: str) -> Call:
    """The call a request path makes, or Refused for one this file does not know."""
    bare = _VERSION_PREFIX.sub("", path)
    if "%" in bare or "//" in bare or any(part in (".", "..") for part in bare.split("/")):
        raise Refused(f"the path {path[:120]!r} is not written plainly, so what it names cannot be checked")
    for known_method, pattern, action in _ROUTES:
        match = pattern.fullmatch(bare)
        if match and method == known_method:
            return Call(method, action, match.group(1) if match.groups() else "")
    raise Refused(_REFUSED_ROUTES.get(bare) or f"{method} {bare[:120]} is not one of the engine calls the agent has")


def query_values(query: str, key: str) -> list[str]:
    return parse_qs(query, keep_blank_values=True).get(key, [])


def query_flag(query: str, key: str) -> bool:
    """A boolean query value the way the engine reads it: anything but these words is true."""
    return any(v.strip().lower() not in ("", "0", "no", "false", "none") for v in query_values(query, key))


# ── strict JSON ─────────────────────────────────────────────────────────────────────────────────


def parse_body(raw: bytes) -> dict[str, Any]:
    def no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise Refused("the request names a field twice")
        return found

    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=no_repeats) if raw.strip() else {}
    except (ValueError, RecursionError) as e:
        raise Refused("the request body is not valid JSON") from e
    if not isinstance(body, dict):
        raise Refused("the request body is not a JSON object")
    return body


def fields(value: Any) -> dict[str, Any]:
    """An object's fields by lower-case name, as the engine matches them."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise Refused("the request has a value where the engine expects an object")
    found = {key.casefold(): item for key, item in value.items()}
    if len(found) != len(value):
        raise Refused("the request names a field twice in different cases")
    return found


def items(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise Refused("the request has a value where the engine expects a list")
    return value


def set_field(body: dict[str, Any], name: str, value: Any) -> None:
    """Set a field under whichever case the request already uses for it."""
    body[next((key for key in body if key.casefold() == name.casefold()), name)] = value


# ── containers ──────────────────────────────────────────────────────────────────────────────────

# Container options that cannot reach the host. Everything not here and not judged below is refused.
_PLAIN_OPTIONS = frozenset("""
    annotations autoremove blkiodevicereadbps blkiodevicereadiops blkiodevicewritebps blkiodevicewriteiops
    blkioweight blkioweightdevice capdrop consolesize containeridfile cpucount cpupercent cpuperiod cpuquota
    cpurealtimeperiod cpurealtimeruntime cpusetcpus cpusetmems cpushares dns dnsoptions dnssearch extrahosts
    groupadd init iomaximumbandwidth iomaximumiops isolation links logconfig memory memoryreservation memoryswap
    memoryswappiness nanocpus oomkilldisable oomscoreadj pidslimit portbindings publishallports readonlyrootfs
    restartpolicy shmsize storageopt sysctls tmpfs ulimits
""".split())
# The capabilities the engine gives every container anyway, and NET_ADMIN, which (with /dev/net/tun, for a
# VPN container) reaches the container's own network only: host networking is refused.
_ALLOWED_CAPABILITIES = frozenset("""
    AUDIT_WRITE CHOWN DAC_OVERRIDE FOWNER FSETID KILL MKNOD NET_ADMIN NET_BIND_SERVICE NET_RAW SETFCAP SETGID
    SETPCAP SETUID SYS_CHROOT
""".split())
_ALLOWED_DEVICES = frozenset({"/dev/net/tun"})
# Docker Desktop's Linux machine has the Windows drives here, and `docker inspect` shows them so.
DESKTOP_DRIVES = "/run/desktop/mnt/host"
_ORDINARY_RUNTIMES = frozenset({"", "runc", "io.containerd.runc.v2"})
_ASK = "Ask the operator if the task really needs it."

ContainerRef = Callable[[str], None]   # raises Refused when the named container has more than ordinary rights


def host_folder(source: str) -> str:
    """A host path in one spelling: `C:\\dev\\x`, `C:/dev/x` and `/c/dev/x` are all `/c/dev/x`."""
    path = source.replace("\\", "/") if re.match(r"^[A-Za-z]:[\\/]", source) else source
    if re.match(rf"^{DESKTOP_DRIVES}/[A-Za-z](?=/|$)", path):
        path = path.removeprefix(DESKTOP_DRIVES)
    drive = re.match(r"^([A-Za-z]):(?=/|$)", path)
    if drive:
        path = f"/{drive.group(1).lower()}{path[2:]}"
    return path.rstrip("/") or "/"


def subpath_of(source: str, code_folder: str) -> str:
    """Where a host path lies inside the code folder, or Refused. Only the text is judged here: a link in
    the folder can still lead out of it, so the engine resolves the rest (`mount_from_code_volume`)."""
    parts, root = host_folder(source).split("/"), host_folder(code_folder).split("/")

    def comparable(names: list[str]) -> list[str]:
        # On a Windows drive (/c/...) file names ignore case.
        return [name.casefold() for name in names] if len(root[1]) == 1 else names

    inside = code_folder and comparable(parts[:len(root)]) == comparable(root)
    if inside and not any(part in ("", ".", "..") for part in parts[len(root):]):
        return "/".join(parts[len(root):])
    raise Refused(
        f"the host folder {source[:160]!r} is outside the one a container of yours may mount "
        f"({host_folder(code_folder) if code_folder else 'none'}). Your own /opt/data and /tmp are not host folders: "
        "mount the volume instead, for example --mount type=volume,src=<project>_hermes-home,dst=/x,"
        "volume-subpath=cache/scratch.")


def mount_from_code_volume(host_config: dict[str, Any], code_folder: str, volume: str) -> bool:
    """Turn every host-folder mount into a mount of `volume` (the code folder as a volume) with a subpath,
    and say whether there was one. The engine follows links in a bind mount's source wherever they lead,
    but resolves a subpath inside its volume only, at the moment it mounts it."""
    host = fields(host_config)
    kept_binds, mounts, changed = [], [], False

    def from_volume(source: str, target: Any, read_only: bool) -> dict[str, Any]:
        options: dict[str, Any] = {"NoCopy": True}
        if subpath := subpath_of(source, code_folder):
            options["Subpath"] = subpath
        return {"Type": "volume", "Source": volume, "Target": target, "ReadOnly": read_only, "VolumeOptions": options}

    for spec in items(host.get("binds")):
        source = _bind_source(spec)
        if not _is_path(source):
            kept_binds.append(spec)
            continue
        target, _, options = str(spec)[len(source) + 1:].partition(":")
        mounts.append(from_volume(source, target, "ro" in options.split(",")))
        changed = True
    for mount in items(host.get("mounts")):
        given = fields(mount)
        if given.get("type") == "bind":
            mounts.append(from_volume(str(given.get("source") or ""), given.get("target"), bool(given.get("readonly"))))
            changed = True
        else:
            mounts.append(mount)
    if changed:
        set_field(host_config, "Binds", kept_binds)
        set_field(host_config, "Mounts", mounts)
    return changed


# What a memory volume's `o` may say.
_TMPFS_OPTIONS = frozenset({"size", "mode", "uid", "gid", "nr_inodes", "ro", "rw", "noexec", "nosuid", "nodev", "noatime"})


def _mount_words(options: Mapping[str, Any]) -> set[str]:
    return {word.split("=", 1)[0].strip().casefold() for word in str(options.get("o") or "").split(",")} - {""}


def binds_host_folder(volume: Mapping[str, Any]) -> bool:
    """True for a volume (as the engine describes it) that is a folder of the host under another name."""
    return bool(_mount_words(fields(volume.get("Options"))) & {"bind", "rbind"})


def check_volume_options(driver: Any, options: Any) -> None:
    """A `local` volume with `o=bind` is a bind mount of any host path, whatever its `type` says."""
    if str(driver or "local") != "local":
        raise Refused(f"volume driver {str(driver)[:60]!r} is not available to you, only the default one. {_ASK}")
    given = fields(options)
    if given and (given.get("type") != "tmpfs" or str(given.get("device") or "tmpfs") != "tmpfs"
                  or set(given) - {"type", "device", "o"} or _mount_words(given) - _TMPFS_OPTIONS):
        raise Refused(f"volume driver options can mount a host path, so only a plain type=tmpfs is allowed. {_ASK}")


def named_volumes(host_config: Any) -> list[str]:
    """The named volumes a container mounts (the engine creates the missing ones)."""
    host = fields(host_config)
    names = [source for source in map(_bind_source, items(host.get("binds"))) if not _is_path(source)]
    for mount in map(fields, items(host.get("mounts"))):
        if mount.get("type") == "volume" and mount.get("source"):
            names.append(str(mount["source"]))
    return names


def _bind_source(spec: Any) -> str:
    match = re.match(r"^([A-Za-z]:[\\/][^:]*|[^:]+):.", str(spec))
    if not match:
        raise Refused(f"the mount {str(spec)[:160]!r} cannot be read")
    return match.group(1)


def _is_path(source: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", source) is None


def check_host_config(host_config: Any, *, code_folder: str, ordinary: ContainerRef) -> None:
    """Refuse every option that gives a container more than an ordinary one has. The GPU is `wants_gpu`."""
    for option, value in fields(host_config).items():
        if option in _PLAIN_OPTIONS or option in ("devicerequests", "runtime"):
            continue
        check = _OPTION_CHECKS.get(option)
        if check is not None:
            check(value, code_folder, ordinary)
        elif value:
            raise Refused(f"the container option {option!r} is not available to you. {_ASK}")
    runtime = str(fields(host_config).get("runtime") or "")
    if runtime not in _ORDINARY_RUNTIMES | {"nvidia"}:
        raise Refused(f"the container runtime {runtime[:60]!r} is not available to you. {_ASK}")


def _check_binds(value: Any, code_folder: str, _ordinary: ContainerRef) -> None:
    for source in map(_bind_source, items(value)):
        if _is_path(source):
            subpath_of(source, code_folder)


def _check_mounts(value: Any, code_folder: str, _ordinary: ContainerRef) -> None:
    for mount in map(fields, items(value)):
        kind = mount.get("type")
        if kind == "bind":
            subpath_of(str(mount.get("source") or ""), code_folder)
        elif kind == "volume":
            if mount.get("source") and _is_path(str(mount["source"])):
                raise Refused(f"{str(mount['source'])[:160]!r} is not a volume name")
            driver = fields(fields(mount.get("volumeoptions")).get("driverconfig"))
            check_volume_options(driver.get("name"), driver.get("options"))
        elif kind not in ("tmpfs", "image"):
            raise Refused(f"the mount type {str(kind)[:60]!r} is not available to you. {_ASK}")


def _check_capabilities(value: Any, _code_folder: str, _ordinary: ContainerRef) -> None:
    added = {str(cap).upper().removeprefix("CAP_") for cap in items(value)}
    if extra := added - _ALLOWED_CAPABILITIES:
        raise Refused(f"added capabilities ({', '.join(sorted(extra))[:120]}) can give a container the host. {_ASK}")


def _check_devices(value: Any, _code_folder: str, _ordinary: ContainerRef) -> None:
    for device in map(fields, items(value)):
        if device.get("pathonhost") not in _ALLOWED_DEVICES:
            raise Refused(f"the host device {str(device.get('pathonhost'))[:60]!r} is not available to you. {_ASK}")


def _check_security_options(value: Any, _code_folder: str, _ordinary: ContainerRef) -> None:
    for option in items(value):
        if str(option) not in ("no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"):
            raise Refused(f"the security option {str(option)[:60]!r} weakens the container's isolation. {_ASK}")


def _check_namespace(value: Any, _code_folder: str, ordinary: ContainerRef) -> None:
    mode = str(value or "")
    if mode.startswith("container:"):
        ordinary(mode.removeprefix("container:"))
    elif mode == "host":
        raise Refused("host namespaces (--network, --pid, --ipc, --uts, --userns or --cgroupns host) are not "
                      f"available to you. Publish a port, or join a Docker network. {_ASK}")


def _check_volumes_from(value: Any, _code_folder: str, ordinary: ContainerRef) -> None:
    for entry in items(value):
        ordinary(str(entry).split(":", 1)[0])


def _check_masks(value: Any, _code_folder: str, _ordinary: ContainerRef) -> None:
    if value is not None:   # an empty list unmasks the kernel's files
        raise Refused(f"the kernel files a container hides cannot be changed. {_ASK}")


_OPTION_CHECKS: dict[str, Callable[[Any, str, ContainerRef], None]] = {
    "binds": _check_binds,
    "mounts": _check_mounts,
    "capadd": _check_capabilities,
    "devices": _check_devices,
    "securityopt": _check_security_options,
    "networkmode": _check_namespace,
    "pidmode": _check_namespace,
    "ipcmode": _check_namespace,
    "utsmode": _check_namespace,
    "usernsmode": _check_namespace,
    "cgroupnsmode": _check_namespace,
    "volumesfrom": _check_volumes_from,
    "maskedpaths": _check_masks,
    "readonlypaths": _check_masks,
    "volumedriver": lambda value, _code_folder, _ordinary: check_volume_options(value, None),
}


def wants_gpu(host_config: Any) -> bool:
    """Device requests exist for GPUs, so any of them counts, whatever driver it names."""
    host = fields(host_config)
    return bool(host.get("devicerequests")) or host.get("runtime") == "nvidia"


def as_inspected(body: Any) -> dict[str, Any]:
    """The GPU wiring of a create request, in the shape `docker inspect` has (managed.py `gpu_refusal`)."""
    given = fields(body)
    host = fields(given.get("hostconfig"))
    requests = [{"Driver": r.get("driver"), "DeviceIDs": r.get("deviceids")}
                for r in map(fields, items(host.get("devicerequests")))]
    return {"Config": {"Env": given.get("env")},
            "HostConfig": {"Runtime": host.get("runtime"), "DeviceRequests": requests}}


def check_lease(labels: Mapping[str, Any], running_leases: list[str]) -> None:
    lease = str(labels.get(LEASE_LABEL) or "")
    if lease and lease in running_leases:
        return
    raise Refused(
        "a container on the GPU needs a running lease (without one it can crash the host). Request it "
        f"(POST /jobs on ops-controller), wait until it runs, and start the container with --label {LEASE_LABEL}="
        "<lease id>. It is stopped when the lease ends. A container pinned to another card needs none: set "
        "CUDA_VISIBLE_DEVICES to that card's full uuid. For a stack service use restart_container or compose_restart.")


def check_restart_policy(host_config: Any) -> None:
    """The engine would start the container again by itself, after its lease has ended."""
    if str(fields(fields(host_config).get("restartpolicy")).get("name") or "no") != "no":
        raise Refused("a container under a GPU lease cannot have a restart policy (--restart)")


# ── existing containers, as the engine describes them (GET /containers/{id}/json) ───────────────


def is_protected(inspected: Mapping[str, Any], project: str) -> bool:
    labels = (inspected.get("Config") or {}).get("Labels") or {}
    return (labels.get("com.docker.compose.project") == project
            and labels.get("com.docker.compose.service") in PROTECTED_SERVICES)


def extra_rights(inspected: Mapping[str, Any], code_folder: str) -> str | None:
    """What makes this container a way to the host, or None: whoever can enter it has the same. It is
    judged by the create-time checks, so a container the agent could not create, it cannot enter."""
    host = inspected.get("HostConfig") or {}
    if host.get("Privileged"):
        return "it is privileged"
    binds = [str(m.get("Source") or "") for m in inspected.get("Mounts") or [] if m.get("Type") == "bind"]
    checks = [(_check_capabilities, host.get("CapAdd")),
              (_check_devices, [{"pathonhost": d.get("PathOnHost")} for d in host.get("Devices") or []]),
              *[(_check_namespace, host.get(mode)) for mode in
                ("NetworkMode", "PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode")],
              *[(lambda source, folder, _: subpath_of(source, folder), source) for source in binds]]
    for check, value in checks:
        try:
            check(value, code_folder, lambda _name: None)   # sharing another container's namespace is judged at create
        except Refused as refused:
            return str(refused).split(". ", 1)[0]
    return None
