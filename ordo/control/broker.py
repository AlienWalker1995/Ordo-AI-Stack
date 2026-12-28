"""Process broker — drives the scheduler's decisions against real containers.

The Scheduler is the pure decision core; the Broker is the imperative shell that reconciles those
decisions into container start/stop via a pluggable backend:
  - MockBackend: for tests, an in-memory compose project held to DockerBackend's behaviour by
    tests/substrate/test_backend_contract.py.
  - DockerBackend — real, but HARD-SCOPED to its own project prefix so it can NEVER touch
    containers outside that project (a guard refuses any name outside the project).

Flow: request(job) → scheduler.submit + reconcile(); reconcile() = scheduler.pump() then start the
newly-admitted containers, stop any LRU-evicted idle residents, and RESTORE (start) any evicted
resident whose GPU-heavy work has drained. complete(job) frees the slot and reconciles (admitting
whatever was waiting; restoring the resident once the queue drains below its footprint).

This is the full media-lease contract: a lease STOPS the resident (llama.cpp) to free VRAM for a
media render and RESTARTS it automatically when the render completes — including the self-healing
path where a crashed client never completes its job (sweep_leases() force-completes it after the TTL
so the resident can never be stranded down, V1's fatal flaw).
"""
from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

import yaml

from ..render import stack
from ..render.changed_set import DockerState, RenderedService, RunningContainer, StackState, Staged
from ..render.stack import (
    compose_argv,
    lifecycle_group,
    load_compose,
    on_demand_services,
    plan_named,
    profiles_in,
    stops_while_running,
)
from .docker_policy import LEASE_LABEL
from .logs import TAIL_DEFAULT, LogLine, instant, merge_streams
from .scheduler import Job, Scheduler
from .scheduler_state import RECOVERY_JOB_ID, SchedulerStateStore, StateUnreadable

logger = logging.getLogger(__name__)

# Services the control plane must never cycle, because they are the ones serving the request.
#
# `agent` is the Hermes gateway. Hermes reaches these verbs through its own ops-router tools, so an
# unguarded restart is a process killing itself mid-tool-call: the request never returns, the tool
# call is recorded as failed, and the retry restarts it again. The retired ops-api encoded this by
# leaving `agent` out of a 25-name ALLOWED_SERVICES literal; a denylist states the actual rule
# instead, and does not need an edit every time a plugin is added.
#
# `ops-controller` is this process. A self-recreate orphans the compose call it is running.
#
# Everything else in the project is legitimately operator-controllable from the dashboard. When a
# render changes one of these, the post-render step (ControlPlane.apply_render) names it for the
# host's `ordo apply --only ...` instead.
SELF_REFERENTIAL_SERVICES = frozenset({"agent", "ops-controller"})


def summarize_inspect(raw: dict) -> dict:
    """One `docker inspect` object reduced to a FIELD ALLOWLIST: what a caller needs to reason about
    a container (image, state, health, start, restarts, mounts, networks, ports) and nothing else.

    What is left out is left out on purpose, and a test pins the exact key set:
    - the environment and the command line: they carry secret values;
    - every label: the render puts each file secret's digest in one, and an image may label anything;
    - healthcheck log output, bind specs and the rest of HostConfig: free text a service controls.
    Mount sources are paths or volume names, never file contents."""
    config = raw.get("Config") or {}
    labels = config.get("Labels") or {}
    state = raw.get("State") or {}
    health = (state.get("Health") or {}).get("Status")
    host_config = raw.get("HostConfig") or {}
    network_settings = raw.get("NetworkSettings") or {}
    mounts = []
    for mount in raw.get("Mounts") or []:
        kind = mount.get("Type")
        source = mount.get("Name") if kind == "volume" else mount.get("Source")
        mounts.append({"type": kind, "source": source, "destination": mount.get("Destination"),
                       "rw": bool(mount.get("RW"))})
    ports = []
    for container_port, bindings in sorted((network_settings.get("Ports") or {}).items()):
        host = None
        if bindings:
            first = bindings[0]
            host = f"{first.get('HostIp') or '0.0.0.0'}:{first.get('HostPort')}"
        ports.append({"container": container_port, "host": host})
    return {
        "name": str(raw.get("Name") or "").lstrip("/"),
        # Compose identity, read from its two labels and returned as plain fields: no label map.
        "project": labels.get("com.docker.compose.project", ""),
        "service": labels.get("com.docker.compose.service", ""),
        "image": config.get("Image"),
        "image_id": raw.get("Image"),
        "state": state.get("Status"),
        "health": health,
        "started_at": state.get("StartedAt"),
        "restart_count": raw.get("RestartCount"),
        "restart_policy": (host_config.get("RestartPolicy") or {}).get("Name"),
        "mounts": mounts,
        "networks": sorted((network_settings.get("Networks") or {}).keys()),
        "ports": ports,
    }


def netns_member_rows(inspected: list[dict], owner_state: Callable[[str], str]) -> list[dict]:
    """ContainerBackend.netns_rows from `docker inspect` documents: one row per container whose
    HostConfig.NetworkMode is `container:<owner>`. The owner is looked up among `inspected` by id or
    name, else through `owner_state(ref)` (a container outside the list, or "missing")."""
    by_id = {c.get("Id"): c for c in inspected}
    by_name = {str(c.get("Name") or "").lstrip("/"): c for c in inspected}
    rows = []
    for c in inspected:
        host = c.get("HostConfig") or {}
        mode = str(host.get("NetworkMode") or "")
        if not mode.startswith("container:"):
            continue
        ref = mode[len("container:"):]
        owner = by_id.get(ref) or by_name.get(ref)
        state = c.get("State") or {}
        labels = (c.get("Config") or {}).get("Labels") or {}
        rows.append({
            "service": labels.get("com.docker.compose.service", ""),
            "name": str(c.get("Name") or "").lstrip("/"),
            "state": state.get("Status", ""),
            "exit_code": state.get("ExitCode", 0),
            "error": state.get("Error", "") or "",
            "restart_policy": (host.get("RestartPolicy") or {}).get("Name") or "no",
            "owner": str(owner.get("Name") or "").lstrip("/") if owner else ref,
            "owner_state": (owner.get("State") or {}).get("Status", "") if owner else owner_state(ref),
        })
    return rows


class ContainerBackend(Protocol):
    # Two kinds of argument, and the distinction is load-bearing. `service` is a COMPOSE SERVICE
    # name (`inference-engine-gpu`), resolved to a container by compose labels so the `-1` replica suffix is
    # handled. `name` is a RAW CONTAINER name (`ordo-inference-engine-gpu-1`). Mixing them up is the defect
    # that made `docker stop ordo-inference-engine-gpu` fail against a container actually called
    # `ordo-inference-engine-gpu-1`, so the parameter names say which one a method takes.
    project: str   # this backend's compose project
    def start(self, service: str) -> None: ...
    def stop(self, service: str) -> None: ...
    # Stop the containers that name a lease (docker_policy.LEASE_LABEL) which is not in `running`.
    def stop_ended_lease_containers(self, running: list[str]) -> None: ...
    def restart(self, service: str) -> None: ...
    # Both streams of the service's container in time order, as (timestamp, text) lines
    # (ordo/control/logs.py). `since` is RFC 3339 or a docker duration, inclusive as docker reads
    # it. NoContainer when the service has none.
    def logs(self, service: str, tail: int = TAIL_DEFAULT, since: str | None = None) -> list[LogLine]: ...
    def recreate_service(self, service: str) -> None: ...
    # Recreate the named services and their netns members in ONE compose call (`stack.plan_named`,
    # `--no-deps --force-recreate`): the post-render step's changed set.
    def recreate_services(self, services: list[str]) -> None: ...
    # Remove the named services' STOPPED containers (`compose rm --force`, never `--stop`): the
    # post-render step's stale one-shot job containers. A running container is left alone.
    def remove_stopped_containers(self, services: list[str]) -> None: ...
    def container_logs(self, name: str, tail: int = 100) -> str: ...
    def container_restart(self, name: str) -> None: ...
    # One Ordo container, as `summarize_inspect` shapes it. ValueError when the name is not a
    # container of this project.
    def container_inspect(self, name: str) -> dict: ...

    # OTHER compose projects (ordo/control/managed.py): the control plane decides which projects
    # may be asked about; each method acts only on a container that carries that project's label,
    # and raises ValueError for any other name.
    def foreign_containers(self, project: str) -> list[dict]: ...
    def foreign_logs(self, project: str, name: str, tail: int, since: str | None = None) -> list[LogLine]: ...
    def foreign_inspect(self, project: str, name: str) -> dict: ...   # raw; never returned to a caller
    def foreign_restart(self, project: str, name: str) -> None: ...

    # Every `network_mode` member of a project (this one for None, else a managed project): one row
    # each, {service, name, state, exit_code, error, restart_policy, owner, owner_state}, where
    # `error` is Docker's State.Error and owner_state is running / exited / created / missing. Read
    # by ordo/control/netns_repair.py, which brings back members a daemon restart left stopped.
    def netns_rows(self, project: str | None = None) -> list[dict]: ...

    # The read methods return the ops-api PAYLOAD, not a bare list, because the dashboard consumes
    # these shapes directly: {"services": [...]}, {"containers": [...]}. Returning a list here and
    # wrapping it at the route would put the shape in two places and let them drift.
    def list_services(self) -> dict: ...
    def list_containers(self) -> list[dict]: ...  # bare list: ops-api's shape, see DockerBackend
    def service_stats(self) -> dict: ...
    # {service: docker's RestartCount} for every container of this project: how many times the
    # restart policy has restarted it (a recreate makes a new container, counting from 0). Read by
    # GET /metrics for the restart-loop alert.
    def service_restarts(self) -> dict[str, int]: ...
    # {service: how many files under the paths its image declares immutable (the
    # IMMUTABLE_PATHS_LABEL image label) differ from the image} for every running container that
    # declares any. Read by GET /metrics for the ImmutableFilesModified alert.
    def immutable_path_changes(self) -> dict[str, int]: ...
    # {service: the full container ID} for every RUNNING container of this project. GET /metrics
    # keys its cached immutable-path reading on these, so a recreate (a new container, counting
    # from 0) invalidates the cache at once instead of serving the old container's count until it
    # ages out.
    def running_container_ids(self) -> dict[str, str]: ...

    # The rendered compose this backend acts on. The control plane derives a service's netns
    # members from it (`stack.lifecycle_group`), so it reads the same file the compose verbs run.
    def rendered_compose(self) -> dict: ...

    # Both sides of the changed set (ordo/render/changed_set.py): every rendered service's config
    # hash and image, and every container of the project. Raises when either cannot be read.
    def stack_state(self) -> StackState: ...

    # Compose verbs take an OPTIONAL service: no argument means the whole project, which for
    # compose_down means the entire stack including the agent and the GPU scheduler. A named
    # service is expanded to its `lifecycle_group` (itself plus its netns members) in one call.
    def exec_in(self, container: str, command: list[str]) -> tuple[int, str]: ...
    # exec_in by compose service name: the backend finds the service's container (`-1` suffix and
    # all), so a caller never hardcodes a container name. FileNotFoundError when it has none.
    def exec_in_service(self, service: str, command: list[str]) -> tuple[int, str]: ...
    def compose_up(self, service: str | None = None) -> None: ...
    def compose_down(self, service: str | None = None) -> None: ...
    def compose_restart(self, service: str | None = None) -> None: ...


# An image label naming the paths (comma-separated) the image bakes in and nothing may change at run
# time: its own code, read-only by intent. A change there is a live hotfix that no image, review or
# test carries and the next recreate silently undoes (2026-11-06: the agent patched three upstream
# Hermes modules under /opt/hermes as root).
IMMUTABLE_PATHS_LABEL = "ordo.immutable-paths"


def immutable_roots(label_value: str) -> list[str]:
    """The absolute paths an IMMUTABLE_PATHS_LABEL value names, without trailing slashes."""
    return [root.strip().rstrip("/") for root in label_value.split(",") if root.strip().startswith("/")]


def _bytecode_source(path: str) -> str | None:
    """The .py source a bytecode-cache entry belongs to, or None when *path* is not one.

    The standard layout is <dir>/__pycache__/<module>.<tag>.pyc beside <dir>/<module>.py; the
    legacy layout is <dir>/<module>.pyc beside <dir>/<module>.py. The tag is the interpreter
    version, optionally with an optimization suffix: cpython-314, cpython-314.opt-1."""
    if path.endswith("/__pycache__"):
        return None
    if "/__pycache__/" in path:
        cache_dir, _, base = path.rpartition("/")
        parent = cache_dir[: -len("/__pycache__")]          # the source sits BESIDE the cache dir
        stem = base[: -len(".pyc")] if base.endswith(".pyc") else ""
        module = re.sub(r"\.[A-Za-z]+python-\d+(?:\.opt-\d+)?$", "", stem)
        return f"{parent}/{module}.py" if module and module != stem else None
    if path.endswith(".pyc"):
        return path[: -len(".pyc")] + ".py"
    return None


def changed_immutable_files(diff_lines: list[str], roots: list[str]) -> list[str]:
    """The files `docker diff` reports changed, added or deleted under *roots*.

    Python's bytecode caches are left out where the interpreter merely wrote them: an entry the
    image did not carry (added) or one dropped (deleted) is the cache doing its job on first
    import, not a change to the code — a healthy recreated container compiles modules whose
    bytecode the image did not bake in, and must read zero. A REWRITTEN entry (.pyc changed)
    whose source .py is itself in the changed set is the derived artifact of that source change.
    But a rewritten .pyc whose source is NOT in the changed set is counted: it is bytecode alone,
    the shape of a hotfix that rewrote the cache to match the untouched source's mtime so the
    interpreter runs the new bytes while `docker diff` shows no source change. A directory
    `docker diff` lists only because something under it changed is left out too (it is the prefix
    of another listed path), so the count is files."""
    under_roots = set()
    kinds: dict[str, str] = {}
    for line in diff_lines:
        kind, _, path = line.strip().partition(" ")
        if kind not in ("A", "C", "D") or not path:
            continue
        if any(path == root or path.startswith(root + "/") for root in roots):
            under_roots.add(path)
            kinds[path] = kind
    files = [path for path in under_roots
             if not any(other.startswith(path + "/") for other in under_roots)]
    counted = []
    for path in files:
        source = _bytecode_source(path)
        if source is not None and kinds.get(path) != "C":
            continue  # the interpreter wrote or dropped the cache: not a hand edit
        if source is not None and source in under_roots:
            continue  # the source itself changed: the bytecode is its derived artifact
        counted.append(path)
    return sorted(counted)


def compose_service_name(project: str, service: str) -> str:
    """Reject anything that isn't a bare compose service name for `project`; return the bare name.

    Both backends validate a SERVICE argument through here, so the fake cannot accept a name the
    real backend refuses. The real scoping is DockerBackend's compose-project LABEL filter (it can
    only ever match a container whose `com.docker.compose.project` == project). This is
    belt-and-braces: refuse an argument shaped like a raw container path or another project's
    container so a caller can't smuggle one in. A service that already carries this project's
    prefix is normalized back to the bare service name.
    """
    name = service
    if service.startswith(f"{project}-"):
        # tolerate the fully-qualified form: strip the project prefix (and any -N replica suffix)
        core = service[len(project) + 1:]
        name = core.rsplit("-", 1)[0] if core.rsplit("-", 1)[-1].isdigit() else core
    # Compose's own grammar for a service name. A leading `-` would reach docker as an option.
    if not re.fullmatch(r"[a-zA-Z0-9._][a-zA-Z0-9._-]*", name):
        raise ValueError(f"not a valid compose service name for '{project}': {service!r}")
    return name


class SelfReferentialService(ValueError):
    """A lifecycle verb named a SELF_REFERENTIAL_SERVICES service: a refusal (403), not a bad name.
    A ValueError still, so every caller that refuses a bad name refuses this too."""


class NoContainer(LookupError):
    """The service is a valid name with no container in this project (a 404 for its logs)."""


def lifecycle_service_name(project: str, service: str) -> str:
    """`compose_service_name`, plus the refusal to act on whatever is serving this request."""
    service = compose_service_name(project, service)
    if service in SELF_REFERENTIAL_SERVICES:
        raise SelfReferentialService(
            f"{service!r} runs the control plane itself and cannot be cycled through it; "
            "use docker/compose from the host"
        )
    return service


def container_name_argument(name: str) -> str:
    """A RAW container name argument, checked for shape before the project-membership check."""
    if "/" in name or name.strip() != name or not name:
        raise ValueError(f"not a valid container name: {name!r}")
    return name


# A container's launcher link, read from the Homepage label convention (gethomepage.dev) so a
# container already labelled for Homepage needs nothing new: `homepage.href` is required, and
# `homepage.name`, `homepage.description` and `homepage.group` are optional.
LINK_LABELS = ("homepage.name", "homepage.href", "homepage.description", "homepage.group")


def link_from_labels(labels: dict[str, str]) -> dict | None:
    """The /containers row's `link` from a container's labels, or None without `homepage.href`."""
    href = (labels.get("homepage.href") or "").strip()
    if not href:
        return None
    return {"href": href, "name": (labels.get("homepage.name") or "").strip(),
            "description": (labels.get("homepage.description") or "").strip(),
            "group": (labels.get("homepage.group") or "").strip()}


def compose_labels(spec: dict) -> dict[str, str]:
    """A compose service's `labels:` in either form compose accepts (a map, or KEY=VALUE strings)."""
    labels = spec.get("labels") or {}
    if isinstance(labels, dict):
        # `key:` with no value is null in YAML; docker reports such a label as "".
        return {str(k): "" if v is None else str(v) for k, v in labels.items()}
    return dict(str(item).split("=", 1) for item in labels if "=" in str(item))


@dataclasses.dataclass
class _FakeContainer:
    """One container of MockBackend's project: what `docker ps` and `docker inspect` report."""
    service: str
    name: str
    container_id: str
    image: str
    config_hash: str
    one_shot: bool                # `restart: "no"`: runs to completion when started
    has_healthcheck: bool
    owner: str | None             # the owner service of a `network_mode: service:<owner>` member
    owner_container_id: str       # the owner container a member was created against ("" otherwise)
    state: str = "created"        # created, running, exited
    exit_code: int = 0
    restart_count: int = 0        # restart-policy restarts (`docker restart` does not count)
    # IMMUTABLE_PATHS_LABEL's roots (none: the image declares none) and the files under them changed
    # since the container was created
    immutable_roots: tuple[str, ...] = ()
    link: dict | None = None      # link_from_labels of its compose labels
    immutable_changes: list[str] = dataclasses.field(default_factory=list)
    netns: int = 0                # an owner's network namespace: a new one on every start
    joined_netns: int = 0         # a member's: the owner namespace it joined when it last started
    error: str = ""               # State.Error: why the last start failed ("" once one succeeds)
    output: list[str] = dataclasses.field(default_factory=list)
    stamps: list[str] = dataclasses.field(default_factory=list)   # the timestamp of each `output` line


class MockBackend:
    """An in-memory compose project that behaves the way DockerBackend does against real docker.

    A FAKE, not a recorder. The recorder it replaced returned canned payloads whatever had
    happened, so it agreed with every caller, and twice a route that could not work against real
    docker shipped with a green suite (0867df4: methods DockerBackend lacked; 62492fd: netns members
    orphaned by owner verbs). tests/substrate/test_backend_contract.py runs one set of behavioural
    tests against this class AND against DockerBackend on a throwaway compose project, so what this
    fake does is what the real backend is proven to do.

    Two things live side by side:
      - the CALL LOG (`started`, `stopped`, `restarted`, `recreate_calls`, ...): one entry per call,
        recorded before the call is validated and whether or not it changed anything;
      - the MODELLED PROJECT (`project_containers`, by service): every read reports it and every
        verb changes it the way docker does, including the network namespace of a
        `network_mode: service:<owner>` member (attached only while it holds its owner's current
        namespace).

    The constructor brings the project up: every service `compose_doc` defines gets a started
    container, in dependency order (`ordo up --all`). Knobs a test may set:
      - `exec_result`: what a command run in a RUNNING container returns (the fake runs nothing);
      - `state`: a scripted StackState in place of the modelled one;
      - `inspect_result`: a scripted container_inspect summary in place of the modelled one.
    """

    COMPOSE_VERSION = "fake"

    def __init__(self, compose_doc: dict | None = None, project: str = "ordo") -> None:
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.restarted: list[str] = []
        self.log_requests: list[tuple[str, int, str | None]] = []
        self.list_services_calls: list = []
        self.recreate_calls: list[str] = []
        self.recreate_batches: list[list[str]] = []
        self.removed_containers: list[list[str]] = []
        self.list_containers_calls: list = []
        self.container_log_requests: list[tuple[str, int]] = []
        self.container_restart_calls: list[str] = []
        self.inspect_requests: list[str] = []
        self.inspect_result: dict | None = None
        # Containers started outside compose under a lease (LEASE_LABEL): name -> {"lease", "state"}.
        self.lease_containers: dict[str, dict[str, str]] = {}
        # project -> {container name: (row, raw inspect)}; see ordo/control/managed.py
        self.foreign: dict[str, dict[str, tuple[dict, dict]]] = {}
        self.foreign_log_requests: list[tuple[str, str, int, str | None]] = []
        self.foreign_restarts: list[tuple[str, str]] = []
        self.service_stats_calls: list = []
        self.compose_up_calls: list = []
        self.compose_down_calls: list = []
        self.compose_restart_calls: list = []
        self.execs: list[tuple[str, list[str]]] = []
        self.exec_result: tuple[int, str] = (0, "")
        self.state: StackState | None = None
        self.project = project
        self.compose_doc: dict = compose_doc if compose_doc is not None else {"services": {}}
        self.project_containers: dict[str, _FakeContainer] = {}
        self._container_ids = itertools.count(1)
        self._namespaces = itertools.count(1)
        self._log_clock = itertools.count(1)   # see _stamped
        for service in self._in_dependency_order(sorted(self._services())):
            self._replace(service)

    # --- the model ---

    def _services(self) -> dict:
        return self.compose_doc.get("services") or {}

    def _owner_of(self, service: str) -> str | None:
        mode = str((self._services().get(service) or {}).get("network_mode") or "")
        return mode[len("service:"):] if mode.startswith("service:") else None

    def _unprofiled(self, services: list[str]) -> list[str]:
        """What a compose call with no `--profile` sees: a service with a profile is not there."""
        return [s for s in services if not (self._services().get(s) or {}).get("profiles")]

    def _in_dependency_order(self, services: list[str]) -> list[str]:
        """Owners before their members: compose orders a member after the owner it depends on."""
        return ([s for s in services if self._owner_of(s) is None]
                + [s for s in services if self._owner_of(s) is not None])

    def _config_hash(self, service: str) -> str:
        """The hash compose labels a container with. A member's `service:<owner>` is resolved to
        the owner's current container first, as compose does (changed_set.shared_namespace_overrides)."""
        spec = dict(self._services().get(service) or {})
        owner = self._owner_of(service)
        if owner is not None and owner in self.project_containers:
            spec["network_mode"] = f"container:{self.project_containers[owner].container_id}"
        return hashlib.sha256(json.dumps(spec, sort_keys=True, default=str).encode()).hexdigest()

    def _require_defined(self, services: list[str], verb: str) -> None:
        """compose refuses a verb that names a service the file does not define."""
        for service in services:
            if service not in self._services():
                raise subprocess.CalledProcessError(1, ["docker", "compose", verb, service],
                                                    stderr=f"no such service: {service}")

    def _replace(self, service: str) -> None:
        """Remove the service's container (if any), then create and start a new one."""
        self.project_containers.pop(service, None)
        spec = self._services().get(service) or {}
        owner = self._owner_of(service)
        owner_container = self.project_containers.get(owner) if owner else None
        healthcheck = spec.get("healthcheck") or {}
        container = _FakeContainer(
            service=service, name=f"{self.project}-{service}-1",
            container_id=f"fake{next(self._container_ids):060d}", image=str(spec.get("image") or ""),
            config_hash=self._config_hash(service), one_shot=str(spec.get("restart")) == "no",
            has_healthcheck=bool(healthcheck) and not healthcheck.get("disable"),
            owner=owner, owner_container_id=owner_container.container_id if owner_container else "",
            link=link_from_labels(compose_labels(spec)))
        self.project_containers[service] = container
        self._boot(container)

    def _boot(self, container: _FakeContainer) -> None:
        """`docker start`. A member joins its owner's CURRENT namespace, which needs the owner
        container it was created against to exist and run; anything else gets a new namespace."""
        if container.owner is not None:
            owner = next((c for c in self.project_containers.values()
                          if c.container_id == container.owner_container_id), None)
            failure = (f"joining network namespace of container: No such container: "
                       f"{container.owner_container_id}" if owner is None else
                       f"cannot join network namespace of a non running container: {owner.name}"
                       if owner.state != "running" else "")
            if failure:
                # Docker records why the start failed in State.Error and leaves the container
                # stopped. The exit code is not a signal: it keeps the previous stop's (143 after a
                # `docker stop`); only a daemon boot's failed start reports 128. The seam reports a
                # failed start as ContainerLifecycleError with docker's stderr embedded (a non-zero
                # exit is the daemon saying the start did not happen); the mock mirrors
                # DockerBackend.start so the contract holds for both backends.
                container.error = failure
                if container.state == "running":
                    container.state = "exited"
                raise ContainerLifecycleError(f"docker start {container.name!r} failed: {failure}")
            container.joined_netns = owner.netns
        else:
            container.netns = next(self._namespaces)
        container.error = ""
        container.state, container.exit_code = ("exited", 0) if container.one_shot else ("running", 0)

    @staticmethod
    def _halt(container: _FakeContainer) -> None:
        """`docker stop`: SIGTERM, which the stack's containers exit on."""
        if container.state == "running":
            container.state, container.exit_code = "exited", 143

    def _cycle(self, container: _FakeContainer) -> None:
        """`docker restart`."""
        self._halt(container)
        self._boot(container)

    def _named_container(self, name: str) -> _FakeContainer:
        name = container_name_argument(name)
        for container in self.project_containers.values():
            if container.name == name:
                return container
        raise ValueError(f"container {name!r} is not in project '{self.project}'")

    def _stamped(self, container: _FakeContainer) -> list[LogLine]:
        """The container's output as `docker logs --timestamps` lines. A test appends to `output`
        directly, so each line is stamped the first time it is read, from one clock for the whole
        backend: stamps only grow, across restarts and recreates, as docker's do."""
        while len(container.stamps) < len(container.output):
            container.stamps.append(f"2026-01-01T00:00:00.{next(self._log_clock):09d}Z")
        return list(zip(container.stamps, container.output, strict=True))

    @staticmethod
    def _tail(container: _FakeContainer, tail: int) -> str:
        lines = container.output[-tail:] if tail > 0 else []
        return "".join(f"{line}\n" for line in lines)

    def network_attached(self, service: str) -> bool:
        """Whether the service's container has a network beyond `lo`: it runs and, for a netns
        member, still holds the namespace its owner has now."""
        container = self.project_containers.get(service)
        if container is None or container.state != "running":
            return False
        if container.owner is None:
            return True
        owner = self.project_containers.get(container.owner)
        return (owner is not None and owner.container_id == container.owner_container_id
                and owner.state == "running" and owner.netns == container.joined_netns)

    # --- ContainerBackend ---

    def start(self, service: str) -> None:
        self.started.append(service)
        container = self.project_containers.get(lifecycle_service_name(self.project, service))
        if container is not None and container.state != "running":
            self._boot(container)

    def stop(self, service: str) -> None:
        self.stopped.append(service)
        container = self.project_containers.get(lifecycle_service_name(self.project, service))
        if container is not None:
            self._halt(container)

    def stop_ended_lease_containers(self, running: list[str]) -> None:
        for container in self.lease_containers.values():
            if container["lease"] not in running:
                container["state"] = "exited"

    def restart(self, service: str) -> None:
        self.restarted.append(service)
        container = self.project_containers.get(lifecycle_service_name(self.project, service))
        if container is not None:
            self._cycle(container)

    def logs(self, service: str, tail: int = TAIL_DEFAULT, since: str | None = None) -> list[LogLine]:
        self.log_requests.append((service, tail, since))
        container = self.project_containers.get(compose_service_name(self.project, service))
        if container is None:
            raise NoContainer(f"service {service!r} has no container in project '{self.project}'")
        lines = self._stamped(container)
        if since is not None and instant(since) is not None:
            # Inclusive, as docker's `--since` is. A duration is relative to the real clock, which
            # the fake's timestamps are not on, so it filters nothing here.
            lines = [line for line in lines if instant(line[0]) >= instant(since)]
        return lines[-tail:] if tail > 0 else []

    def list_services(self) -> dict:
        self.list_services_calls.append(None)
        rows = [DockerBackend._service_row({"service": c.service, "name": c.name, "state": c.state,
                                            "status": self._status(c)})
                for c in self.project_containers.values()]
        rows.sort(key=lambda row: row["id"])
        return {"services": rows}

    def recreate_service(self, service: str) -> None:
        self.recreate_calls.append(service)
        self._recreate([service])

    def recreate_services(self, services: list[str]) -> None:
        self.recreate_batches.append(list(services))
        self._recreate(services)

    def _recreate(self, services: list[str]) -> None:
        """`up -d --no-deps --force-recreate` of the named services and their netns members."""
        _args, targets = plan_named(self.rendered_compose(),
                                    [lifecycle_service_name(self.project, s) for s in services],
                                    force_recreate=True)
        for name in targets:
            lifecycle_service_name(self.project, name)  # a member cannot be the control plane either
        self._require_defined(sorted(targets), "up")
        for name in self._in_dependency_order(sorted(targets)):
            self._replace(name)

    def remove_stopped_containers(self, services: list[str]) -> None:
        self.removed_containers.append(list(services))
        names = [lifecycle_service_name(self.project, s) for s in services]
        self._require_defined(names, "rm")
        for name in names:
            container = self.project_containers.get(name)
            if container is not None and container.state != "running":
                del self.project_containers[name]

    def stack_state(self) -> StackState:
        if self.state is not None:
            return self.state
        rendered = {
            name: RenderedService(service=name, config_hash=self._config_hash(name),
                                  image_ref=str((spec or {}).get("image") or ""),
                                  image_id=f"fake-image:{(spec or {}).get('image')}",
                                  one_shot=str((spec or {}).get("restart")) == "no")
            for name, spec in self._services().items()
        }
        running = {
            name: RunningContainer(service=name, config_hash=c.config_hash, image_id=f"fake-image:{c.image}",
                                   compose_version=self.COMPOSE_VERSION, container_id=c.container_id,
                                   state=c.state)
            for name, c in self.project_containers.items()
        }
        return StackState(rendered=rendered, running=running, compose_version=self.COMPOSE_VERSION)

    def _status(self, container: _FakeContainer) -> str:
        """docker's Status text for the container."""
        if container.state == "running":
            return "Up 1 second" + (" (healthy)" if container.has_healthcheck else "")
        if container.state == "exited":
            return f"Exited ({container.exit_code}) 1 second ago"
        return "Created"

    def list_containers(self) -> list[dict]:
        self.list_containers_calls.append(None)
        # `docker ps` shows a digest-pinned image by its tag alone.
        return [{"name": c.name, "status": c.state, "image": c.image.split("@", 1)[0], "project": self.project,
                 "service": c.service, "health": DockerBackend._health_from_status(self._status(c)),
                 "status_text": self._status(c), "link": c.link}
                for c in self.project_containers.values()]

    def container_logs(self, name: str, tail: int = 100) -> str:
        self.container_log_requests.append((name, tail))
        return self._tail(self._named_container(name), tail)

    def container_restart(self, name: str) -> None:
        self.container_restart_calls.append(name)
        self._cycle(self._named_container(name))

    def container_inspect(self, name: str) -> dict:
        self.inspect_requests.append(name)
        container = self._named_container(name)
        if self.inspect_result is not None:
            return self.inspect_result
        spec = self._services().get(container.service) or {}
        return {
            "name": container.name, "project": self.project, "service": container.service,
            "image": container.image, "image_id": f"fake-image:{container.image}", "state": container.state,
            "health": "healthy" if container.has_healthcheck and container.state == "running" else None,
            "started_at": "", "restart_count": 0, "restart_policy": str(spec.get("restart") or "no"),
            "mounts": [],
            # A netns member has no network of its own; everything else is on the project default.
            "networks": [] if container.owner else [f"{self.project}_default"],
            "ports": [],
        }

    def _foreign(self, project: str, name: str) -> tuple[dict, dict]:
        entry = self.foreign.get(project, {}).get(name)
        if entry is None:
            raise ValueError(f"container {name!r} is not in project {project!r}")
        return entry

    def foreign_containers(self, project: str) -> list[dict]:
        return [row for row, _raw in self.foreign.get(project, {}).values()]

    def foreign_logs(self, project: str, name: str, tail: int, since: str | None = None) -> list[LogLine]:
        self._foreign(project, name)
        self.foreign_log_requests.append((project, name, tail, since))
        return [("2026-01-01T00:00:00.000000001Z", f"[mock logs for {project}/{name}, tail={tail}]")]

    def foreign_inspect(self, project: str, name: str) -> dict:
        return self._foreign(project, name)[1]

    def foreign_restart(self, project: str, name: str) -> None:
        self._foreign(project, name)
        self.foreign_restarts.append((project, name))

    def netns_rows(self, project: str | None = None) -> list[dict]:
        if project and project != self.project:
            # A managed project is modelled as raw inspect documents: parse them as the real backend does.
            return netns_member_rows([raw for _row, raw in self.foreign.get(project, {}).values()],
                                     lambda ref: "missing")
        rows = []
        for c in self.project_containers.values():
            if c.owner is None:
                continue
            owner = next((o for o in self.project_containers.values()
                          if o.container_id == c.owner_container_id), None)
            rows.append({"service": c.service, "name": c.name, "state": c.state, "exit_code": c.exit_code,
                         "error": c.error,
                         "restart_policy": str((self._services().get(c.service) or {}).get("restart") or "no"),
                         "owner": owner.name if owner else c.owner_container_id,
                         "owner_state": owner.state if owner else "missing"})
        return rows

    def service_restarts(self) -> dict[str, int]:
        return {c.service: c.restart_count for c in self.project_containers.values()}

    def immutable_path_changes(self) -> dict[str, int]:
        return {c.service: len(c.immutable_changes) for c in self.project_containers.values()
                if c.state == "running" and c.immutable_roots}

    def running_container_ids(self) -> dict[str, str]:
        return {c.service: c.container_id for c in self.project_containers.values()
                if c.state == "running"}

    def service_stats(self) -> dict:
        self.service_stats_calls.append(None)
        idle = {"cpu_pct": 0.0, "mem_gb": 0.0, "mem_pct": 0.0, "vram_gb": 0.0, "vram_pct": 0.0}
        return {
            "gpu": None,
            "services": {c.service: {**idle, "running": c.state == "running"}
                         for c in self.project_containers.values()},
            # Every running container this backend can see, by name (DockerBackend: the host's).
            "containers": {c.name: {"cpu_pct": 0.0, "mem_gb": 0.0, "mem_pct": 0.0}
                           for c in self.project_containers.values() if c.state == "running"},
            "vram_aggregate_unavailable": True,
        }

    def rendered_compose(self) -> dict:
        return self.compose_doc

    def exec_in(self, container: str, command: list[str]) -> tuple[int, str]:
        self.execs.append((container, list(command)))
        try:
            target = self._named_container(container)
        except ValueError as exc:
            raise FileNotFoundError(container) from exc
        if target.state != "running":
            return 1, f"Error response from daemon: container {target.container_id} is not running\n"
        return self.exec_result

    def exec_in_service(self, service: str, command: list[str]) -> tuple[int, str]:
        container = self.project_containers.get(compose_service_name(self.project, service))
        if container is None:
            raise FileNotFoundError(service)
        return self.exec_in(container.name, command)

    def compose_up(self, service: str | None = None) -> None:
        self.compose_up_calls.append(service)
        if service is None:
            targets = self._unprofiled(sorted(self._services()))
        else:
            _args, named = plan_named(self.rendered_compose(), [compose_service_name(self.project, service)],
                                      force_recreate=False)
            targets = sorted(named)
            self._require_defined(targets, "up")
        for name in self._in_dependency_order(targets):
            container = self.project_containers.get(name)
            if container is None or container.config_hash != self._config_hash(name):
                self._replace(name)
            elif container.state != "running":
                self._boot(container)

    def compose_down(self, service: str | None = None) -> None:
        self.compose_down_calls.append(service)
        if service is None:
            # A bare `compose down` runs with no profile active, so it leaves profiled services up.
            for name in self._unprofiled(sorted(self.project_containers)):
                del self.project_containers[name]
            return
        group = lifecycle_group(self.rendered_compose(), compose_service_name(self.project, service))
        self._require_defined(group, "down")
        for name in group:
            self.project_containers.pop(name, None)

    def compose_restart(self, service: str | None = None) -> None:
        self.compose_restart_calls.append(service)
        if service is None:
            group = self._unprofiled(sorted(self.project_containers))   # as down: no profile active
        else:
            group = lifecycle_group(self.rendered_compose(), compose_service_name(self.project, service))
            self._require_defined(group, "restart")
        for name in self._in_dependency_order(group):
            if name in self.project_containers:
                self._cycle(self.project_containers[name])


# --- stop/start at the CLI seam -----------------------------------------------------------
#
# `docker restart` is not atomic. On a daemon race ("tried to kill container, but did not receive
# an exit event") the stop half lands -- the container is SIGKILLed -- and the start half never
# runs, and the manual-stop mark from the stop phase keeps `unless-stopped` from reviving it.
# Observed live 2026-10-25 (the idle-RAM reclaim left ComfyUI Exited(137) until a human noticed;
# 94 such restart calls since 10-15 in /data/audit.log, several failing on the race) and
# 2026-10-19 (a deploy's `docker stop` on inference-engine-gpu failed on the same race). Every
# stop/restart below therefore goes through _docker_stop/_docker_start, which verify the end
# state with `docker inspect` instead of trusting the CLI's exit code: a verb returns only once
# the container has actually exited / actually come up (a one-shot that finished its work and
# exited 0 counts as up), and raises otherwise. A failed start gets one bounded retry, because
# the alternative is a container left stopped with nothing to revive it.
# The marker and the wait are shared with the host's apply and bring-up (ordo/render/stack.py).
EXIT_EVENT_RACE_MARKER = stack.EXIT_EVENT_RACE_MARKER
STOP_EXIT_WAIT_S = stack.STOP_EXIT_WAIT_S   # bound for waiting out a raced stop's exit
START_CONFIRM_S = 10.0     # bound for confirming a started container is actually running
# Backoff before the one retry of a failed start half: a transient failure (a GPU device still
# busy milliseconds after the SIGKILL) clears in seconds, and the alternative is a container
# left stopped with nothing to revive it (the manual-stop mark keeps unless-stopped from acting).
RESTART_START_RETRY_BACKOFF_S = 5.0


class DockerCommandFailed(subprocess.CalledProcessError):
    """A docker command that exited non-zero, with docker's own reason in its message: callers report
    str(e), and CalledProcessError's message stops at the exit status."""

    def __str__(self) -> str:
        return f"{super().__str__()} {(self.stderr or '').strip()}".rstrip()


def _docker_output(argv: list[str]) -> str:
    """stdout of a docker read; DockerCommandFailed when docker cannot answer."""
    proc = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        raise DockerCommandFailed(proc.returncode, argv, output=proc.stdout, stderr=proc.stderr)
    return proc.stdout


class ContainerLifecycleError(RuntimeError):
    """A stop/start cycle could not guarantee its end state: the container was still running
    after the exit-event-race bound, or it failed to come up after `docker start`. Carries the
    docker output so a caller can report WHY without re-reading the container."""


# What a failed `docker stop` raises: docker could not answer, or could not confirm the end state.
STOP_FAILURES = (subprocess.SubprocessError, ContainerLifecycleError, OSError)


def _normalize_fractional_seconds(timestamp: str) -> str:
    """RFC3339Nano into a form every supported Python parses: Docker's fractional part may be any
    length, but 3.10's fromisoformat (the floor of requires-python) accepts only 3 or 6 digits —
    truncate longer fractions, pad shorter ones, to exactly 6."""
    return re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), timestamp, count=1)


class DockerBackend:
    """Real backend, HARD-SCOPED to a compose project.

    A name passed here is a compose SERVICE name (e.g. `inference-engine-gpu`), NOT a raw container name.
    The actual container is resolved by compose LABELS
    (`com.docker.compose.project=<project>` + `com.docker.compose.service=<name>`), which is robust
    to the `-1` replica suffix compose appends (the live defect: `docker stop ordo-inference-engine-gpu`
    failed because the container is `ordo-inference-engine-gpu-1`). Resolving by label — the same mechanism
    ops-api uses — is exact and, because the project label is pinned, structurally unable to touch a
    container outside this project.

    A name that resolves to NO container in this project is a NO-OP (not an error): an abstract lease
    job (e.g. a Hermes media lease that runs its own ComfyUI workflow) has no container of its own —
    it only reserves/releases VRAM. Residents (llama.cpp) always resolve, so evict/restore act on the
    real container. The `_guard` still refuses any name that would escape the project prefix.
    """
    def __init__(self, project: str = "ordo"):
        self.project = project

    # See SELF_REFERENTIAL_SERVICES: the services serving the request, never cycled from here.
    SELF_REFERENTIAL = SELF_REFERENTIAL_SERVICES

    def _lifecycle_guard(self, service: str) -> str:
        """`_guard`, plus the refusal to act on whatever is serving this request."""
        return lifecycle_service_name(self.project, service)

    def _guard(self, service: str) -> str:
        """Reject anything that isn't a bare compose service name for THIS project
        (`compose_service_name`, shared with MockBackend)."""
        return compose_service_name(self.project, service)

    def _resolve(self, service: str) -> str | None:  # pragma: no cover - needs real docker
        """Compose service name -> running/stopped container name, or None if the service isn't in
        this project. Uses the compose labels so the `-1` replica suffix is handled exactly. A docker
        that cannot answer raises: read as "no container", a stop would leave a model on the card."""
        service = self._guard(service)
        output = _docker_output(
            ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={self.project}",
             "--filter", f"label=com.docker.compose.service={service}", "--format", "{{.Names}}"])
        names = [n for n in output.splitlines() if n.strip()]
        return names[0] if names else None

    @staticmethod
    def _container_state(container: str) -> dict[str, Any]:
        """One `docker inspect` of the container's State: {running, exit_code, finished_at}.
        `running` is True/False, or None when docker cannot say (a transient daemon error); a
        gone container reports running=False with no exit facts — certainly not running, but not
        credited with an exit either."""
        try:
            proc = subprocess.run(
                ["docker", "inspect", "--format",
                 "{{.State.Running}}\t{{.State.ExitCode}}\t{{.State.FinishedAt}}", container],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            # A read docker cannot answer counts as unknown (the docstring's contract): a wedged
            # daemon must not take the verb down with a traceback.
            return {"running": None, "exit_code": None, "finished_at": ""}
        if proc.returncode != 0:
            if "No such object" in (proc.stderr or ""):
                return {"running": False, "exit_code": None, "finished_at": ""}
            return {"running": None, "exit_code": None, "finished_at": ""}
        parts = (proc.stdout or "").split("\t")
        running = parts[0].strip().lower() if parts else ""
        exit_code = int(parts[1]) if len(parts) > 1 and parts[1].strip().isdigit() else None
        finished_at = parts[2].strip() if len(parts) > 2 else ""
        return {"running": True if running == "true" else (False if running == "false" else None),
                "exit_code": exit_code, "finished_at": finished_at}

    def _wait_for_exited(self, container: str, bound_s: float, poll_s: float) -> bool | None:
        """Poll until the container is not running (exited or gone). Returns the last observed
        State.Running: False when the exit is confirmed before the bound, True when it is still
        running at the bound, None when docker could not say (a transient daemon error). A read
        docker cannot answer counts as not-yet, and the bound still applies: a wedged daemon must
        not hang the verb forever."""
        deadline = time.monotonic() + bound_s
        running: bool | None = None
        while True:
            running = self._container_state(container)["running"]
            if running is False:
                return False
            if time.monotonic() >= deadline:
                return running
            time.sleep(poll_s)

    def _docker_stop(self, container: str, timeout: int = 60) -> None:
        """`docker stop` that cannot report done while the container is still running.

        On the daemon's exit-event race the kill has landed but the client missed the event; the
        stop then waits (bounded) for `docker inspect` to agree the container has exited before
        calling it done. Any other failure keeps the plain CalledProcessError semantics."""
        proc = subprocess.run(["docker", "stop", container], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
        if proc.returncode == 0:
            return
        stderr = (proc.stderr or "").strip()
        if EXIT_EVENT_RACE_MARKER in stderr:
            last = self._wait_for_exited(container, STOP_EXIT_WAIT_S, 2.0)
            if last is False:
                return
            if last is True:
                outcome = (f"the container was still running {STOP_EXIT_WAIT_S:.0f}s later, "
                           f"so it was left running")
            else:
                outcome = (f"docker could not confirm the exit {STOP_EXIT_WAIT_S:.0f}s later "
                           f"(last read: unknown), so the container was left as-is")
            raise ContainerLifecycleError(
                f"docker stop {container!r} hit the exit-event race ({stderr}); {outcome}")
        raise subprocess.CalledProcessError(proc.returncode, ["docker", "stop", container],
                                            output=proc.stdout, stderr=stderr)

    def _docker_start(self, container: str, timeout: int = 60) -> None:
        """`docker start` plus confirmation that the container came up: a zero exit is not proof
        (a netns member whose owner is down fails to join the namespace and stays stopped). A
        one-shot container that finishes its work and exits 0 counts as up — `docker restart`
        used to succeed for it — so an exited state with exit code 0 and a FinishedAt that
        postdates the start is accepted; anything older or non-zero keeps polling until the
        bound."""
        started_at = datetime.now(UTC)
        proc = subprocess.run(["docker", "start", container], capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
        if proc.returncode != 0:
            raise ContainerLifecycleError(f"docker start {container!r} failed: "
                                          f"{(proc.stderr or '').strip()}")
        deadline = time.monotonic() + START_CONFIRM_S
        while True:
            state = self._container_state(container)
            if state["running"] is True:
                return
            if (state["running"] is False and state["exit_code"] == 0
                    and self._finished_after(state["finished_at"], started_at)):
                return
            if time.monotonic() >= deadline:
                raise ContainerLifecycleError(
                    f"docker start {container!r} returned success but the container is not running "
                    f"{START_CONFIRM_S:.0f}s later")
            time.sleep(1.0)

    @staticmethod
    def _finished_after(finished_at: str, started_at: datetime) -> bool:
        """Whether an RFC3339 FinishedAt postdates the start (a one-shot that finished its work).
        An empty or unparseable timestamp counts as not-after, so the bound still applies."""
        if not finished_at:
            return False
        try:
            # Docker emits RFC3339Nano (fractional part of any length); normalize before parsing,
            # because 3.10's fromisoformat — the floor of requires-python — rejects fractions of
            # any length other than 3 or 6 digits.
            finished = datetime.fromisoformat(
                _normalize_fractional_seconds(finished_at).replace("Z", "+00:00"))
        except ValueError:
            return False
        return finished >= started_at

    def _docker_restart(self, container: str, timeout: int = 60) -> None:
        """`docker restart` as stop-then-start with verified end states: the stop half waits out
        the exit-event race, the start half confirms the container is running. A failed start
        gets one retry after a short backoff (RESTART_START_RETRY_BACKOFF_S), because a
        transient failure (a GPU device still busy milliseconds after the SIGKILL) otherwise
        leaves the container stopped with nothing to revive it. Returns only when the container
        is provably running again; raises ContainerLifecycleError when the end state cannot be
        guaranteed, so no caller can ever report a restart that left the container stopped."""
        self._docker_stop(container, timeout=timeout)
        try:
            self._docker_start(container, timeout=timeout)
        except ContainerLifecycleError:
            time.sleep(RESTART_START_RETRY_BACKOFF_S)
            self._docker_start(container, timeout=timeout)

    def start(self, service: str) -> None:
        """The start verb through the seam: `docker start` plus confirmation that the container
        came up, like stop/restart (a zero exit alone is not proof)."""
        container = self._resolve(self._lifecycle_guard(service))
        if container is None:
            return  # abstract lease job — nothing to start (caller owns its workload)
        self._docker_start(container)

    def stop(self, service: str) -> None:  # pragma: no cover - needs real docker
        container = self._resolve(self._lifecycle_guard(service))
        if container is None:
            return  # abstract lease job — no container to stop
        self._docker_stop(container)

    def stop_ended_lease_containers(self, running: list[str]) -> None:
        listed = subprocess.run(["docker", "ps", "--filter", f"label={LEASE_LABEL}",
                                 "--format", '{{.ID}} {{.Label "' + LEASE_LABEL + '"}}'],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if listed.returncode != 0:
            raise RuntimeError(f"cannot list the containers of ended leases: {listed.stderr.strip()}")
        for line in listed.stdout.splitlines():
            container, _, lease = line.partition(" ")
            if lease not in running:
                self._docker_stop(container)

    def restart(self, service: str) -> None:  # pragma: no cover - needs real docker
        container = self._resolve(self._lifecycle_guard(service))
        if container is None:
            return  # abstract lease job — no container to restart
        self._docker_restart(container)

    def logs(self, service: str, tail: int = TAIL_DEFAULT, since: str | None = None) -> list[LogLine]:
        container = self._resolve(service)
        if container is None:
            raise NoContainer(f"service {service!r} has no container in project '{self.project}'")
        return self._read_logs(container, tail, since)

    @staticmethod
    def _read_logs(container: str, tail: int, since: str | None) -> list[LogLine]:
        """`docker logs --timestamps` of one container (a name or an id, last on the argv), both
        streams merged in time order (ordo/control/logs.py). The CLI writes the container's stderr
        to its own stderr, so stdout alone is empty for a service that logs there. A non-zero exit
        (the container went away) is an error, not log text: its message is on stderr too."""
        argv = ["docker", "logs", "--timestamps", "--tail", str(tail)]
        if since is not None:
            argv += ["--since", since]
        proc = subprocess.run([*argv, container], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"docker logs {container} failed: {proc.stderr.strip()}")
        return merge_streams(proc.stdout, proc.stderr)

    # --- compose-project queries and lifecycle (ported from ops-api, slice 1) ---
    #
    # Everything below stays in this class's existing style: the docker CLI over subprocess,
    # scoped to THIS compose project by label, no third-party SDK. `_compose()` builds its argv with
    # `stack.compose_argv`, the same builder the host's `ordo up` uses, so both env files and the
    # profile set are identical whether the control plane or the operator runs compose.

    COMPOSE_DIR = "/config"

    def _compose(self, *args: str, all_profiles: bool = False) -> list[str]:
        # all_profiles: every profile in the rendered file, so a target whose `depends_on:` names
        # a PROFILED service resolves (see compose_argv).
        profiles = self._profiles() if all_profiles else []
        return compose_argv(self.COMPOSE_DIR, self.project, *args, profiles=profiles)

    def _profiles(self) -> list[str]:  # pragma: no cover - reads the rendered compose file
        """Every profile named anywhere in the rendered compose file, sorted for determinism."""
        try:
            doc = self.rendered_compose()
        except Exception:
            return []
        return profiles_in(doc)

    def rendered_compose(self) -> dict:
        """The rendered compose file. Raises OSError / yaml.YAMLError when unreadable: a caller
        that cannot see the netns members must refuse rather than orphan them."""
        return load_compose(self.COMPOSE_DIR)

    def _project_ps(self, project: str | None = None) -> list[dict]:  # pragma: no cover - needs real docker
        """Every container of a compose project (this one by default) as {service, name, state,
        status, image}."""
        output = _docker_output(
            ["docker", "ps", "-a", "--no-trunc",
             "--filter", f"label=com.docker.compose.project={project or self.project}",
             "--format",
             "{{.Label \"com.docker.compose.service\"}}\t{{.Names}}\t{{.State}}\t{{.Status}}\t{{.Image}}\t{{.ID}}"])
        rows = []
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) == 6 and parts[0]:
                rows.append({"service": parts[0], "name": parts[1], "state": parts[2], "status": parts[3],
                             "image": parts[4], "id": parts[5]})
        return rows

    # --- OTHER compose projects (ordo/control/managed.py) ---
    # The control plane only asks about projects the operator listed. These methods add the
    # structural half: each acts only on a container that carries that project's compose label.

    def _foreign_guard(self, project: str, name: str) -> str:
        """The full container ID of the container NAMED `name` in `project`, from the
        label-filtered `docker ps`. Every foreign verb acts on that ID, never on the name: docker
        resolves a name-or-ID argument by ID first, so a container named after another
        container's ID would otherwise redirect the verb to that other container."""
        if project == self.project:
            raise ValueError(f"'{project}' is this stack's own project; its own verbs maintain it")
        if "/" in name or name.strip() != name or not name:
            raise ValueError(f"not a valid container name: {name!r}")
        ids = [r["id"] for r in self._project_ps(project) if r["name"] == name and r.get("id")]
        if len(ids) != 1:
            raise ValueError(f"container {name!r} is not in project {project!r}")
        return ids[0]

    def foreign_containers(self, project: str) -> list[dict]:  # pragma: no cover - needs real docker
        if project == self.project:
            raise ValueError(f"'{project}' is this stack's own project; its own verbs maintain it")
        return [{"name": r["name"], "service": r["service"], "state": r["state"],
                 "health": self._health_from_status(r["status"]), "status": r["status"], "image": r["image"]}
                for r in self._project_ps(project)]

    def foreign_logs(self, project: str, name: str, tail: int, since: str | None = None) -> list[LogLine]:
        return self._read_logs(self._foreign_guard(project, name), tail, since)

    def foreign_inspect(self, project: str, name: str) -> dict:  # pragma: no cover - needs real docker
        proc = subprocess.run(["docker", "inspect", "--type", "container", self._foreign_guard(project, name)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=True)
        return json.loads(proc.stdout)[0]

    def foreign_restart(self, project: str, name: str) -> None:  # pragma: no cover - needs real docker
        self._docker_restart(self._foreign_guard(project, name), timeout=120)

    def netns_rows(self, project: str | None = None) -> list[dict]:  # pragma: no cover - needs real docker
        target = project or self.project
        ids = [r["id"] for r in self._project_ps(target) if r.get("id")]
        if not ids:
            return []
        proc = subprocess.run(["docker", "inspect", "--type", "container", *ids],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=True)
        return netns_member_rows(json.loads(proc.stdout), self._container_status)

    @staticmethod
    def _container_status(ref: str) -> str:  # pragma: no cover - needs real docker
        """A container's State.Status by id or name, or "missing" when docker has no such container."""
        proc = subprocess.run(["docker", "inspect", "--type", "container", "--format", "{{.State.Status}}", ref],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "missing"

    @staticmethod
    def _health_from_status(status: str) -> str | None:
        """docker's Status string carries the healthcheck verdict in parentheses, or nothing at
        all when the container declares no healthcheck. None means "no healthcheck", which is not
        the same as unhealthy: the dashboard needs that distinction to avoid calling a headless
        worker down."""
        m = re.search(r"\((healthy|unhealthy|health: starting|starting)\)", status)
        if not m:
            return None
        return "starting" if "starting" in m.group(1) else m.group(1)

    @classmethod
    def _service_row(cls, r: dict) -> dict:
        """One `docker ps` row as the /services payload. `status` is docker's raw text, kept
        because the exit code ("Exited (0)" is a finished job, "Exited (1)" a crash) and the
        uptime ("Up 3 hours") exist nowhere else."""
        return {"id": r["service"], "name": r["name"], "state": r["state"],
                "health": cls._health_from_status(r["status"]), "status": r["status"]}

    def list_services(self) -> dict:  # pragma: no cover - needs real docker
        services = [self._service_row(r) for r in self._project_ps()]
        services.sort(key=lambda s: s["id"])
        return {"services": services}

    def list_containers(self) -> list[dict]:  # pragma: no cover - needs real docker
        """EVERY container on the host as a BARE LIST of {name, status, image}.

        Two things here are deliberately not what they look like they should be, and both are
        matched against the live ops-api rather than guessed:

        1. A bare list: ops-api's shape, which the dashboard is written against.
        2. NOT scoped to this compose project. ops-api returns all 86 containers on the host, where
           the project holds 53. This is the one method on this backend that deliberately looks
           outside the project, because the dashboard's container view shows the whole host. Every
           MUTATING method stays project-scoped: reading widely is safe, acting widely is not.

        Harmonising either of these is a dashboard-facing change and belongs in its own slice, not
        smuggled into a port whose whole promise is that nothing user-facing moves.
        """
        output = _docker_output(["docker", "ps", "-a", "--format", self.CONTAINER_PS_FORMAT])
        return [row for line in output.splitlines() if (row := self.container_row(line))]

    # `docker ps` columns for list_containers, in the order container_row reads them.
    CONTAINER_PS_FORMAT = ("{{.Names}}\t{{.State}}\t{{.Image}}\t{{.Label \"com.docker.compose.project\"}}"
                           "\t{{.Label \"com.docker.compose.service\"}}\t{{.Status}}"
                           + "".join(f'\t{{{{.Label "{label}"}}}}' for label in LINK_LABELS))

    @classmethod
    def container_row(cls, line: str) -> dict | None:
        """One CONTAINER_PS_FORMAT line as a /containers row, or None for a malformed line.
        `link` is the container's launcher link from its Homepage labels (link_from_labels), or None.
        `status` keeps its ops-api meaning (docker's State) and `status_text` is docker's Status
        (the uptime and the exit code); project and service are empty for a container compose did
        not create; health is None without a healthcheck."""
        parts = line.split("\t")
        if len(parts) < 6:
            return None
        name, state, image, project, service, status = parts[:6]
        # The link labels come last. A tab inside one of their values shifts the columns; the
        # container still lists, without a link, rather than vanishing over a label typo.
        link_values = parts[6:]
        link = (link_from_labels(dict(zip(LINK_LABELS, link_values, strict=True)))
                if len(link_values) == len(LINK_LABELS) else None)
        return {"name": name, "status": state, "image": image, "project": project, "service": service,
                "health": cls._health_from_status(status), "status_text": status, "link": link}

    def _container_guard(self, name: str) -> str:
        """Container routes take a RAW container name, not a service name, so `_guard` does not
        apply. Refuse anything outside this project rather than trusting the caller: the whole
        point of this backend is that it structurally cannot touch another project's containers."""
        name = container_name_argument(name)
        known = {r["name"] for r in self._project_ps()}
        if name not in known:
            raise ValueError(f"container {name!r} is not in project '{self.project}'")
        return name

    def container_logs(self, name: str, tail: int = 100) -> str:  # pragma: no cover - needs real docker
        container = self._container_guard(name)
        proc = subprocess.run(
            ["docker", "logs", "--tail", str(tail), container],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        return proc.stdout

    def container_restart(self, name: str) -> None:  # pragma: no cover - needs real docker
        self._docker_restart(self._container_guard(name), timeout=120)

    def container_inspect(self, name: str) -> dict:  # pragma: no cover - needs real docker
        container = self._container_guard(name)
        proc = subprocess.run(["docker", "inspect", "--type", "container", container],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=True)
        return summarize_inspect(json.loads(proc.stdout)[0])

    def recreate_service(self, service: str) -> None:
        """Recreate one service and its netns members. Recreate is NOT restart: an env change only
        takes effect on recreate.

        Goes through compose so the declared config is applied. A `docker run` recreate silently
        drops device reservations and compose labels (observed 2026-09-21: it produced a controller
        that reported 0GB GPU and could no longer be managed by compose).

        `--no-deps` is mandatory: without it compose cascade-recreates the target's dependencies,
        dropping their GPU pins and touching services the operator never asked about. `--force-
        recreate` so a recreate with an unchanged compose file still restarts the container and
        picks up an edited .env value. No render step: the rendered compose, with inference-engine-gpu's 5090
        uuid pin baked into its environment/deploy blocks, is replayed as it stands.

        The args come from `stack.plan_named`, the planner `ordo recreate` uses on the host: a
        netns owner (caddy) is recreated in the same call as its members, which would otherwise
        keep the destroyed namespace.
        """
        self.recreate_services([service])

    def recreate_services(self, services: list[str]) -> None:
        """`recreate_service` for several services in one compose call: the post-render step's
        changed set. Every target (members included) is refused if it is the control plane."""
        args, starts = plan_named(self.rendered_compose(), [self._lifecycle_guard(s) for s in services],
                                  force_recreate=True)
        for name in starts:
            self._lifecycle_guard(name)  # a member cannot be the control plane either
        subprocess.run(self._compose(*args, all_profiles=True), check=True, timeout=600)

    def remove_stopped_containers(self, services: list[str]) -> None:
        """`docker compose rm --force` for the named services. Without `--stop`, compose removes
        only stopped containers, so a job started since the changed set was read keeps running.
        Every profile, so a profiled job (evals) resolves."""
        names = [self._lifecycle_guard(s) for s in services]
        subprocess.run(self._compose("rm", "--force", *names, all_profiles=True), check=True, timeout=120)

    def stack_state(self) -> StackState:
        """The changed set's two sides, read the way the host's `ordo apply` reads them: this
        process's compose (pinned to the host's version, services/ops-controller/Dockerfile) hashes
        the render in /config with /config as the project directory, the directory every container
        this process recreates is created against. No service binds a project-relative path
        (tests/substrate/test_compose.py), so these hashes equal the host's, made against out/."""
        doc = self.rendered_compose()
        staged = Staged(compose_dir=self.COMPOSE_DIR, project_directory=self.COMPOSE_DIR, doc=doc)
        return DockerState().read(staged, project=self.project)

    def exec_in(self, container: str, command: list[str]) -> tuple[int, str]:  # pragma: no cover - needs real docker
        """Run a command inside one container of THIS project; returns (exit_code, combined output).

        Raises FileNotFoundError when the container is not in this project, so a caller can tell
        "not running" apart from "ran and failed".
        """
        try:
            name = self._container_guard(container)
        except ValueError as exc:
            # "not in this project" is the not-running case, which the caller reports as 503.
            raise FileNotFoundError(container) from exc
        proc = subprocess.run(
            ["docker", "exec", name, *command], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 and "No such container" in output:
            raise FileNotFoundError(name)
        return proc.returncode, output

    def exec_in_service(self, service: str, command: list[str]) -> tuple[int, str]:  # pragma: no cover - needs real docker
        container = self._resolve(service)
        if container is None:
            raise FileNotFoundError(service)
        return self.exec_in(container, command)

    def compose_up(self, service: str | None = None) -> None:
        # A named up is the host's `ordo up <service>`: `stack.plan_named`, so `--no-deps` (else
        # compose also starts the service's dependencies, and during a GPU lease that includes the
        # evicted inference-engine-gpu; the lease guard in api.py checks only the group) plus the netns
        # members, with every profile so a profiled dependency resolves.
        if service is None:
            subprocess.run(self._compose("up", "-d"), check=True, timeout=900)
            return
        args, _ = plan_named(self.rendered_compose(), [self._guard(service)], force_recreate=False)
        subprocess.run(self._compose(*args, all_profiles=True), check=True, timeout=900)

    def compose_restart(self, service: str | None = None) -> None:
        # Compose restarts named services in dependency order, and every member depends on its
        # owner, so the members come back after the owner has its new namespace.
        group = lifecycle_group(self.rendered_compose(), self._guard(service)) if service is not None else []
        subprocess.run(self._compose("restart", *group), check=True, timeout=600)

    def compose_down(self, service: str | None = None) -> None:
        """Whole-project down when called with no service. This is the highest-blast-radius verb
        the backend exposes: it stops the entire stack, the agent and the GPU scheduler included.
        It is implemented because the protocol declares it, not because anything should call it
        casually. A named owner takes its netns members down with it: a member left running
        would sit in the removed namespace. Only None means the whole project: an empty name is
        malformed (`_guard` refuses it), never a whole-stack down."""
        group = lifecycle_group(self.rendered_compose(), self._guard(service)) if service is not None else []
        subprocess.run(self._compose("down", *group), check=True, timeout=600)

    def service_restarts(self) -> dict[str, int]:  # pragma: no cover - needs real docker
        """docker's RestartCount per service of this project: one `docker ps` for the container IDs
        (label-scoped, like every read here) and one `docker inspect` of all of them."""
        ids = [row["id"] for row in self._project_ps() if row.get("id")]
        if not ids:
            return {}
        proc = subprocess.run(
            ["docker", "inspect", "--type", "container", "--format",
             "{{index .Config.Labels \"com.docker.compose.service\"}}\t{{.RestartCount}}", *ids],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=True,
        )
        counts: dict[str, int] = {}
        for line in proc.stdout.splitlines():
            service, _, count = line.partition("\t")
            if service and count.strip().isdigit():
                counts[service] = int(count)
        return counts

    def running_container_ids(self) -> dict[str, str]:  # pragma: no cover - needs real docker
        """{service: full container ID} for every RUNNING container of this project: one
        label-scoped `docker ps`, like every read here. GET /metrics keys its cached
        immutable-path reading on these, so a recreate invalidates the cache at once."""
        return {row["service"]: row["id"] for row in self._project_ps()
                if row.get("id") and row.get("state") == "running"}

    def immutable_path_changes(self) -> dict[str, int]:  # pragma: no cover - needs real docker
        """Files changed under each running container's declared immutable paths: one label-scoped
        `docker ps`, then per running container a `docker inspect` for the label and, when it
        carries one (today only the agent), a `docker diff`. A container that vanishes between the
        ps and its inspect or diff is skipped, not a failed reading: a failed reading drops the
        metric out and the alert resolves early, and the next reading (within 30 s) sees whatever is left anyway."""
        ids = [row["id"] for row in self._project_ps() if row.get("id") and row.get("state") == "running"]
        if not ids:
            return {}
        label_format = ("{{.Id}}\t{{index .Config.Labels \"com.docker.compose.service\"}}\t"
                        "{{index .Config.Labels \"" + IMMUTABLE_PATHS_LABEL + "\"}}")
        counts: dict[str, int] = {}
        for container_id in ids:
            try:
                proc = subprocess.run(
                    ["docker", "inspect", "--type", "container", "--format", label_format, container_id],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                    check=True)
            except subprocess.CalledProcessError as e:
                logger.warning("metrics: %s vanished before its inspect (%s); skipping it this reading",
                               container_id[:12], (e.stderr or "").strip()[:120])
                continue
            line = proc.stdout.splitlines()[0] if proc.stdout.strip() else ""
            _, service, label = (line.split("\t") + ["", "", ""])[:3]
            roots = immutable_roots(label)
            if not (service and roots):
                continue
            try:
                # Off the scrape path (metrics.py reads this on its own thread), so the timeout only
                # bounds a wedged daemon: the agent's diff took 44 s on 2026-11-08.
                diff = subprocess.run(["docker", "diff", container_id], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=180, check=True)
            except subprocess.CalledProcessError as e:
                logger.warning("metrics: %s vanished before its diff (%s); skipping it this reading",
                               container_id[:12], (e.stderr or "").strip()[:120])
                continue
            counts[service] = len(changed_immutable_files(diff.stdout.splitlines(), roots))
        return counts

    def service_stats(self) -> dict:  # pragma: no cover - needs real docker
        """Per-service CPU and memory.

        One `docker stats --no-stream` call samples every container at once. ops-api reaches the
        same place differently: it samples containers individually, which cost ~2s each and made
        the endpoint scale at N x 2s, about 48s for this stack, so it fans them out across a
        thread pool. A single CLI call is the same idea with less machinery, and it is why this
        route is inherently slow: the daemon samples cgroup counters twice to compute a CPU delta.
        Callers must NOT paper over that with a short timeout and a zero-filled fallback.

        The same call samples every running container on the host, so `containers` keeps each
        reading by container name too: the dashboard shows the CPU and memory of other compose
        projects' containers (media-stack and the like) from it.
        """
        by_name = {r["name"]: r for r in self._project_ps()}
        proc = subprocess.run(
            ["docker", "stats", "--no-stream", "--format",
             "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        services: dict[str, dict] = {}
        containers: dict[str, dict] = {}
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) != 4:
                continue
            name, cpu, mem_usage, mem_pct = parts
            used = mem_usage.split("/")[0].strip()
            containers[name] = {"cpu_pct": _pct(cpu), "mem_gb": _to_gb(used), "mem_pct": _pct(mem_pct)}
            if name not in by_name:
                continue
            row = by_name[name]
            services[row["service"]] = {
                "cpu_pct": _pct(cpu),
                "mem_gb": _to_gb(used),
                "mem_pct": _pct(mem_pct),
                "vram_gb": 0.0,
                "vram_pct": 0.0,
                "running": row["state"] == "running",
            }
        for row in by_name.values():
            services.setdefault(row["service"], {
                "cpu_pct": 0.0, "mem_gb": 0.0, "mem_pct": 0.0,
                "vram_gb": 0.0, "vram_pct": 0.0, "running": row["state"] == "running",
            })
        return {"gpu": None, "services": services, "containers": containers, "vram_aggregate_unavailable": True}



def _pct(value: str) -> float:
    """'12.34%' -> 12.34, and anything unparseable -> 0.0."""
    try:
        return float(value.strip().rstrip("%"))
    except (ValueError, AttributeError):
        return 0.0


def _to_gb(value: str) -> float:
    """docker's human sizes ('1.5GiB', '860MiB', '12kB') -> float gigabytes."""
    m = re.match(r"([\d.]+)\s*([KMGT]?i?B)", (value or "").strip(), re.IGNORECASE)
    if not m:
        return 0.0
    n, unit = float(m.group(1)), m.group(2).upper().replace("I", "")
    return round(n * {"B": 1e-9, "KB": 1e-6, "MB": 1e-3, "GB": 1.0, "TB": 1000.0}.get(unit, 0.0), 3)

class Broker:
    def __init__(self, scheduler: Scheduler, backend: ContainerBackend, history=None,
                 state_store: SchedulerStateStore | None = None):
        self.scheduler = scheduler
        self.backend = backend
        # Optional LeaseHistory sink — the durable record of lease outcomes (the pure scheduler
        # keeps only live state). Wall clocks are stamped by the sink, here in the shell.
        self.history = history
        # Optional durable copy of the scheduler's live state, written on every transition so a
        # restarted ops-controller adopts the lease instead of forgetting it (restore_state).
        self.state_store = state_store
        self._state_saved = False
        # API threads and the lease loop both persist: the snapshot and the write are taken under
        # one lock so an older snapshot can never land on disk after a newer one.
        self._persist_lock = threading.Lock()
        # One container-changing operation at a time: a lease transition here (decide, then stop and
        # start containers) or a lifecycle verb in ControlPlane, which takes this same lock. Without
        # it a lease admitted in the middle of a recreate could stop llama.cpp while compose brings
        # it back, putting two tenants on one card (the 2026-08-08 crash), and two reconciles could
        # issue their stops and starts out of order. It is held across docker calls (a recreate can
        # hold it for 15 minutes), so no HTTP call ever waits for it: lease calls try it and leave
        # the reconcile to the lease sweep when it is taken (`_reconcile_unless_busy`), and
        # heartbeats, /status and /health never touch it. Reentrant because restore_state sweeps
        # while holding it.
        self.operation_lock = threading.RLock()
        # Residents this broker is stopping right now because a lease evicted them. pump() marks a
        # resident evicted before reconcile's docker stop returns, so for those seconds it is
        # "evicted and still running" by design; enforce_evictions (which takes no lock) must not
        # report that as a stray started from outside. Guarded by its own small lock.
        self._evicting: set[str] = set()
        self._evicting_lock = threading.Lock()
        # Held while a service with stops_while_running services is started, from the stop of those
        # services to its own start, so the timer's guard (enforce_stops_while_running) never sees it
        # down in between and starts them again.
        self._exclusive_start_lock = threading.Lock()
        # Swept jobs whose container stop failed: the books have ended them, but they may still be
        # on the card, so nothing starts or is restored until a retried stop works (reconcile).
        self._unstopped: set[str] = set()
        # Jobs admitted while an evicted resident's stop failed: their containers start once the
        # eviction guard has confirmed every evicted resident stopped.
        self._unstarted: list[str] = []

    @property
    def state_persisted(self) -> bool:
        """True when the state on disk matches the scheduler: a restart would lose nothing.

        False without a store, and after a failed write (the file is then stale). The host's
        `ordo recreate ops-controller` reads this, through /status, before recreating mid-lease.
        """
        return self.state_store is not None and self._state_saved

    def _persist(self) -> None:
        """Write the scheduler state. Called after every transition, never on a timer."""
        if self.state_store is None:
            return
        with self._persist_lock:
            try:
                self.state_store.save(self.scheduler.snapshot())
            except OSError as e:
                # The file is now behind, so stop claiming it is current; the lease loop retries.
                self._state_saved = False
                print(f"[scheduler] ERROR: cannot write the scheduler state to {self.state_store.path} "
                      f"({e}); a restart now would lose the GPU lease state", file=sys.stderr, flush=True)
                return
            self._state_saved = True

    def restore_state(self) -> None:
        """Adopt the previous process's lease state, then reconcile it. Call before serving.

        A saved lease keeps its deadline: a live holder's heartbeat renews it, and one that ran
        out while the controller was down is swept here, which restores the resident once
        nothing else needs its VRAM. An evicted resident stays evicted while any lease is live.

        An unreadable file is the dangerous case: it may have been hiding a live render. A
        resident that is running was not evicted and is left alone. A resident that is stopped
        (or whose state docker cannot report) may have been evicted for a render still on the
        card, so it stays evicted under a recovery lease that expires after one heartbeat TTL.
        Live holders learn of the loss when their heartbeat is refused and re-file, which keeps
        the resident down until they finish. The cost of a false alarm is chat on the CPU
        fallback for up to that TTL; the cost of guessing wrong the other way is a crashed host.
        """
        if self.state_store is None:
            return
        with self.operation_lock:
            self._restore_state()

    def _restore_state(self) -> None:
        try:
            snapshot = self.state_store.load()
        except StateUnreadable as e:
            running = self._running_services()
            residents = [name for name in self.scheduler.idle_cached if running is None or name not in running]
            print(f"[scheduler] ERROR: the saved scheduler state is unreadable ({e}). Starting "
                  f"conservatively: {residents or 'no resident'} held evicted under "
                  f"'{RECOVERY_JOB_ID}' for {self.scheduler.heartbeat_ttl:.0f}s so none is restored "
                  f"beside GPU work this process cannot see", file=sys.stderr, flush=True)
            self.scheduler.hold_residents_for_recovery(residents, RECOVERY_JOB_ID, self.scheduler.heartbeat_ttl)
        else:
            if snapshot is not None:
                self.scheduler.load_snapshot(snapshot)
        self.sweep_leases()  # reconciles, and writes the adopted state back (it is not yet saved)

    def _running_services(self) -> set[str] | None:
        """The compose services running now, or None when docker cannot say."""
        try:
            listing = self.backend.list_services() or {}
        except Exception:  # noqa: BLE001 - any failure here means "unknown", handled by the caller
            return None
        return {row.get("id") for row in listing.get("services", []) if row.get("state") == "running"}

    def reconcile(self) -> bool:
        """Apply the scheduler's decisions. True when anything was admitted, evicted or restored.
        Callers hold the operation lock."""
        if not self._card_is_clear():
            return False
        # The agent's containers of a lease that ended come off the card before anything is started on
        # it. When docker fails here nothing is decided yet, so the next tick does it again.
        self.backend.stop_ended_lease_containers(self.scheduler.running_ids)
        self._start_unstarted()
        rejected_before = set(self.scheduler.status()["rejected"])
        admitted, evicted = self.scheduler.pump()
        if admitted or evicted:
            self._persist()   # before the docker calls: a restart during a slow stop adopts the lease
        if evicted:               # mark the WHOLE batch up front: pump() has already marked every
            with self._evicting_lock:          # one of them evicted, so while the first docker stop
                self._evicting.update(evicted) # is in flight the rest are "evicted and running" by
                                               # design too, and enforce_evictions must not see them
        if self.history:
            for job_id in set(self.scheduler.status()["rejected"]) - rejected_before:
                self.history.rejected(job_id)
        stop_failed = False
        if evicted:               # stop LRU-evicted idle residents first to free VRAM
            try:
                for name in evicted:
                    try:
                        self.backend.stop(name)
                    except STOP_FAILURES as e:
                        # It may still be loaded: it stays "stopping" (the gate waits on that) and the
                        # eviction guard stops it again on its next tick.
                        logger.error("could not stop the evicted resident %s (%s)", name, e)
                        stop_failed = True
                    else:
                        self.scheduler.confirm_stopped(name)
            finally:
                with self._evicting_lock:
                    self._evicting.difference_update(evicted)
        if stop_failed:
            self._unstarted.extend(admitted)
        else:
            for job_id in admitted:   # then start the newly-admitted jobs
                self._start_admitted(job_id)
        # Finally, restore any evicted resident whose GPU-heavy work has drained (the second half of
        # the media-lease contract). take_restorable() only returns residents that fit now with an
        # empty queue, so this never thrashes the LLM between back-to-back renders.
        restored = self.scheduler.take_restorable()
        if restored:
            self._persist()   # as above: saved before the containers start
        for name in restored:
            self._start_service(name)
        return bool(admitted or evicted or restored)

    def _card_is_clear(self) -> bool:
        """Stop again every swept job whose stop failed. False while one may still be running."""
        for job_id in sorted(self._unstopped):
            try:
                self.backend.stop(job_id)
            except STOP_FAILURES as e:
                logger.error("could not stop %s's container again (%s); nothing starts until it stops", job_id, e)
            else:
                self._unstopped.discard(job_id)
        return not self._unstopped

    def _start_unstarted(self) -> None:
        """Start the jobs held back by a failed eviction stop, once no evicted resident may be loaded."""
        if not self._unstarted or self.scheduler.status()["stopping_residents"]:
            return
        held, self._unstarted = self._unstarted, []
        running = set(self.scheduler.running_ids)
        for job_id in held:
            if job_id in running:   # a job that ended meanwhile has nothing to start
                self._start_admitted(job_id)

    def _start_admitted(self, job_id: str) -> None:
        self._start_service(job_id)
        if self.history:
            self.history.started(job_id, evicted=list(self.scheduler.evicted_residents))

    def _start_service(self, service: str) -> None:
        """Start the container of an admitted job, or of a resident being restored or swapped in. An
        on-demand service (stack.ON_DEMAND_LABEL, e.g. the smart chat engine) has no container until
        the first time it is wanted, so it is brought up through compose, which creates it when
        missing; anything else is started if it names a container and is otherwise an abstract lease
        (`start` does nothing)."""
        try:
            doc = self.backend.rendered_compose()
        except (OSError, yaml.YAMLError) as e:
            logger.error("cannot read the rendered compose to start %s (%s); starting it as a plain service",
                      service, e)
            doc = {}
        excluded = stops_while_running(doc).get(service, [])
        with self._exclusive_start_lock:
            # Those services go down first: a stop that fails raises, and `service` does not start.
            for other in excluded:
                self.backend.stop(other)
            if service in on_demand_services(doc):
                self.backend.compose_up(service)
            else:
                self.backend.start(service)

    def enforce_stops_while_running(self) -> list[str]:
        """Keep each service's stops_while_running services (stack.STOPS_WHILE_RUNNING_LABEL) stopped
        while it runs, and start them again once it is down. Returns what it stopped or started.

        `_start_service` stops them before such a service starts; this catches the rest: one started
        from outside (a whole-stack `up`), and the start again after the service went down by any
        path (a swap back, an eviction, a crash). Called on the serve loop's timer, like
        enforce_evictions. A start in progress holds `_exclusive_start_lock`, and then this tick does
        nothing."""
        if not self._exclusive_start_lock.acquire(blocking=False):
            return []
        try:
            exclusions = stops_while_running(self.backend.rendered_compose())
            if not exclusions:
                return []
            state = {row.get("id"): row.get("state")
                     for row in (self.backend.list_services() or {}).get("services", [])}
            running_owners = {owner for owner in exclusions if state.get(owner) == "running"}
            held_down = {other for owner in running_owners for other in exclusions[owner]}
            changed = []
            for other in sorted({other for others in exclusions.values() for other in others}):
                if other in held_down and state.get(other) == "running":
                    self.backend.stop(other)
                    changed.append(other)
                elif other not in held_down and state.get(other) == "exited":
                    self.backend.start(other)
                    changed.append(other)
            return changed
        finally:
            self._exclusive_start_lock.release()

    def swap_residents(self, activate: str, replacing: str) -> str:
        """Give the slot `replacing` has on the card to the standby resident `activate`: stop one,
        start the other. This is how the fast and the smart chat model take turns, and it is not a
        lease: nothing is evicted and nothing is held. Returns the scheduler's answer
        (Scheduler.swap_residents: swapped, deferred, already, no-room), or "busy" when another
        container operation is in progress and the caller should ask again. Raises ValueError for a
        resident the scheduler does not hold."""
        if not self.operation_lock.acquire(blocking=False):
            return "busy"
        try:
            if not self._card_is_clear():
                return "busy"   # a swept job's container may still be on the card
            result = self.scheduler.swap_residents(activate, replacing)
            if result in ("swapped", "deferred"):
                self._persist()   # before the containers move: a restart mid-swap adopts the new books
            if result == "swapped":
                self.backend.stop(replacing)
                self._start_service(activate)
            elif result == "already" and activate in self.scheduler.idle_cached:
                # The books give `activate` the slot. If its container is down, an earlier swap
                # moved the slot and then failed to start it (or this process died in between).
                running = self._running_services()
                if running is not None and activate not in running:
                    self._start_service(activate)
            elif result == "deferred":
                # Other work has the card or is next: `replacing` goes down if it was still loaded (a
                # stop of a stopped container does nothing), and the reconcile admits what was waiting
                # for it. `activate` starts when that work drains, like any evicted resident.
                self.backend.stop(replacing)
                self.reconcile()
                self._persist()
            return result
        finally:
            self.operation_lock.release()

    def hold_resident(self, resident: str, ttl_seconds: float) -> bool:
        """Keep a loaded resident from being evicted while it finishes an answer (see
        Scheduler.hold_resident). Nothing starts or stops, and the hold is not persisted: it lasts
        seconds and its holder renews it."""
        return self.scheduler.hold_resident(resident, ttl_seconds)

    def _reconcile_unless_busy(self) -> None:
        """Reconcile now, or, while another operation holds the operation lock, leave it to the
        lease sweep's next tick (sweep_leases reconciles every tick). Lease calls never wait for the
        lock: their clients time out after 30 s, and a call still queued behind a 15-minute recreate
        after its client gave up would admit a lease nobody holds. A request left queued is safe:
        clients poll /status until admitted, and one that gives up withdraws it (complete)."""
        if not self.operation_lock.acquire(blocking=False):
            return
        try:
            self.reconcile()
        finally:
            self.operation_lock.release()

    def request(self, job: Job) -> None:
        if self.history:
            self.history.submitted(job.id, job.kind, job.vram_gb)
        self.scheduler.submit(job)
        try:
            self._reconcile_unless_busy()
        finally:
            self._persist()   # also when a docker call raised: the scheduler has already moved

    def complete(self, job_id: str) -> None:
        if self.history:
            self.history.ended(job_id, "completed")
        self.scheduler.complete(job_id)  # takes effect at once: a withdrawn request is never admitted
        try:
            self.backend.stop(job_id)  # the job's own container, when it has one
            self._reconcile_unless_busy()
        finally:
            self._persist()   # also when a docker call raised: the scheduler has already moved

    def heartbeat(self, job_id: str) -> bool:
        """Renew a running job's lease (liveness-based). No reconcile — nothing starts or stops."""
        renewed = self.scheduler.heartbeat(job_id)
        if renewed:
            self._persist()  # the deadline moved
        return renewed

    def adopt_resident_footprints(self, footprints: dict[str, float],
                                  standby: dict[str, float] | None = None) -> dict[str, tuple[float, float]]:
        """Set the scheduler's resident footprints to the render's, under the operation lock, and
        persist them when any changed (an evicted or standby resident's size is in the state file).
        `standby` are the residents the render starts stopped (see update_resident_footprints)."""
        with self.operation_lock:
            changed = self.scheduler.update_resident_footprints(footprints, standby)
            if changed:
                self._persist()
        for resident, (old, new) in sorted(changed.items()):
            print(f"[scheduler] resident '{resident}' footprint {old:.1f}GB -> {new:.1f}GB (the render changed)",
                  flush=True)
        return changed

    def enforce_evictions(self) -> list[str]:
        """Stop any evicted or standby resident that is running anyway, and return their names.

        A resident is evicted so a GPU lease can use its VRAM, and a standby one is stopped because
        another resident has its slot. Anything outside the scheduler can start either again (a
        whole-stack `docker compose up -d` starts every stopped service), which puts two tenants on
        one card: the 2026-08-08 host crash. While the scheduler holds a resident stopped, its view
        wins. Called on the serve loop's timer.

        It takes no operation lock, so it keeps guarding the card while a long verb runs. The
        evicted set is read again AFTER the container listing: a restore removes the resident from
        that set before starting it, so a resident that is running because it was just restored is
        never mistaken for a stray and stopped (which would strand it down). A resident the broker
        is stopping right now for a new lease is not a stray either: the `_evicting` snapshot is
        taken BEFORE the container listing, so a stop that returns between the listing and the
        exclusion cannot make the resident count as running-but-not-being-evicted and get stopped
        a second time.
        """
        if not self.scheduler.evicted_residents and not self.scheduler.standby_residents:
            return []
        with self._evicting_lock:
            being_evicted = set(self._evicting)
        running = {r.get("id") for r in (self.backend.list_services() or {}).get("services", [])
                   if r.get("state") == "running"}
        # Read after the listing, like the evicted set: a swap takes a resident out of standby
        # before it starts it, so one that is running because it was just swapped in is not a stray.
        stopped_on_purpose = set(self.scheduler.evicted_residents) | set(self.scheduler.standby_residents)
        stray = sorted((stopped_on_purpose & running) - being_evicted)
        still_running = set()
        for name in stray:
            try:
                self.backend.stop(name)
            except STOP_FAILURES as e:
                # It may still be on the card: not confirmed, so it stays "stopping" and is tried
                # again on the next tick; the other strays are still stopped.
                logger.error("could not stop %s, which runs while the scheduler holds it stopped (%s)", name, e)
                still_running.add(name)
        for name in stopped_on_purpose - being_evicted - still_running:   # not running, or stopped above
            self.scheduler.confirm_stopped(name)
        return stray

    def sweep_leases(self) -> list[str]:
        """Force-complete stranded leases (TTL elapsed) and reconcile — restores the resident.

        Called on a timer by `ordo serve`. Advancing the lease clock is tick()'s job (the serve loop
        ticks by the poll interval); this sweeps whatever expired and reconciles so a resident that a
        crashed client left evicted is restarted. Returns the swept job ids (for logging/audit).

        While another operation holds the operation lock (a recreate can take minutes) the sweep
        does nothing and returns []: the timer calls it again on the next tick, and an expired lease
        stays expired until then.
        """
        if not self.operation_lock.acquire(blocking=False):
            return []
        try:
            expired = self.scheduler.sweep_expired_leases()
            for job_id in expired:
                try:
                    self.backend.stop(job_id)  # ensure the stranded job's container is down
                except STOP_FAILURES as e:
                    # The job is already ended in the books: the other expired jobs and their history
                    # records still go ahead, and reconcile retries this stop before anything starts.
                    logger.error("sweep: could not stop %s's container (%s)", job_id, e)
                    self._unstopped.add(job_id)
                if self.history:
                    self.history.ended(job_id, "swept")
            changed = self.reconcile()
            if expired or changed or not self._state_saved:
                self._persist()  # a transition, or a retry after a failed write
            return expired
        finally:
            self.operation_lock.release()
