"""ops-controller's `GET /metrics`: what the control plane sees, in the Prometheus text format.

The monitoring plugin's Prometheus scrapes this and its alert rules
(monitoring/prometheus/rules/ordo-alerts.yml) read it. ops-controller is the one service that
already sees what these alerts need: the GPU lease and eviction state lives in its scheduler, it
holds the Docker socket (container state, health and restart counts), its root filesystem is the
Docker VM's disk and its /config bind is the host disk, and with the edge enabled it mounts the
edge's TLS certificate read-only. Exporting from here adds no privileged container to the stack.

Nothing here is a secret: service names, states, counts, byte sizes, lease ids and a certificate's
expiry time. The route is unauthenticated for that reason (Prometheus scrapes without a token),
the same as /health.

`render()` is pure (plain data in, text out) so it is tested without a scheduler, docker or a
filesystem; `MetricsCollector` gathers the inputs, and `ControlPlane.metrics_text()` serves them.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import re
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .engine_metrics import COUNTERS as ENGINE_COUNTERS
from .engine_metrics import GAUGES as ENGINE_GAUGES
from .engine_metrics import EngineCollector, EngineSample

if TYPE_CHECKING:
    from .broker import Broker
    from .scheduler import Scheduler

logger = logging.getLogger(__name__)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# How often the immutable-path changes are read. A reading runs `docker diff` of each declaring
# container, which is slow and unbounded: 2.4 s for the agent on 2026-11-06, 44 s on 2026-11-08.
# Read inline, it pushed every scrape past Prometheus's 30 s timeout and took the whole target
# (every container alert) down. So its own thread (serve.py) takes the reading and a scrape only
# reads memory. A hand-edit does not need minute resolution to be paged.
IMMUTABLE_CHANGES_REFRESH_SECONDS = 300.0
# A reading older than this is unknown, not "still clean": the reader thread died or wedged.
IMMUTABLE_CHANGES_STALE_SECONDS = 3 * IMMUTABLE_CHANGES_REFRESH_SECONDS
# How soon a failed reading is retried: short enough that a transient docker hiccup (a daemon
# restart, a socket timeout) does not leave the ImmutableFilesModified alert blind for the full
# interval; before this PR the next scrape (~15 s later) retried, so recovery stays within two of
# Prometheus's 15 s scrapes.
IMMUTABLE_CHANGES_RETRY_SECONDS = 30.0

# The filesystems ops-controller reports, by the `mount` label the alert rules use.
#   docker: the container's own root, which lives on the Docker data disk (on Docker Desktop, the
#           WSL2 VM disk that filled to 100% on 2026-09-28).
#   host:   the /config bind (the checkout's out/ directory), which is on the host's disk.
DOCKER_DISK = "docker"
HOST_DISK = "host"


@dataclasses.dataclass(frozen=True)
class DiskUsage:
    """One filesystem's size, as statvfs reports it, in bytes. `free` includes the blocks reserved
    for root; `avail` is what an unprivileged writer can still use (df's "Avail")."""
    size: int
    free: int
    avail: int

    @classmethod
    def of(cls, path: str) -> DiskUsage:
        st = os.statvfs(path)
        return cls(size=st.f_blocks * st.f_frsize, free=st.f_bfree * st.f_frsize, avail=st.f_bavail * st.f_frsize)


@dataclasses.dataclass(frozen=True)
class MemoryUsage:
    """The memory of the machine the containers run on (the Docker VM on Docker Desktop), in bytes.
    `available` is the kernel's MemAvailable: what a new workload can use without swapping, page
    cache it can reclaim included."""
    total: int
    available: int

    @classmethod
    def read(cls, path: str) -> MemoryUsage:
        """Parse /proc/meminfo ("MemTotal:  107123456 kB"). ValueError when a field is missing."""
        fields: dict[str, int] = {}
        with open(path, encoding="ascii") as f:
            for line in f:
                name, _, rest = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    fields[name] = int(rest.split()[0]) * 1024
        if len(fields) != 2:
            raise ValueError(f"{path} has no MemTotal and MemAvailable")
        return cls(total=fields["MemTotal"], available=fields["MemAvailable"])


@dataclasses.dataclass(frozen=True)
class Inputs:
    """Everything one scrape reports. None for a source that could not be read: its collector is
    reported as failed (`ordo_metrics_collector_ok 0`) and its series are left out, never zeroed,
    so an unreadable source cannot look like a healthy one."""
    scheduler: Mapping[str, Any] | None = None
    containers: Sequence[Mapping[str, Any]] | None = None     # list_services() rows
    restarts: Mapping[str, int] | None = None                 # service -> docker RestartCount
    # service -> files changed under the paths its image declares immutable (broker.py
    # IMMUTABLE_PATHS_LABEL); only services whose image declares any
    immutable_changes: Mapping[str, int] | None = None
    disks: Mapping[str, DiskUsage | None] = dataclasses.field(default_factory=dict)
    # cert name -> its notAfter as a Unix time; None when a configured cert could not be read.
    tls_certs: Mapping[str, float | None] = dataclasses.field(default_factory=dict)
    # Whether the GPU chat service answered its /health probe; None when no probe is configured.
    gpu_chat_up: bool | None = None
    # The netns-member repair sweep's counters (ordo/control/netns_repair.py); None when not wired.
    netns_repair: Mapping[str, int] | None = None
    # One reading per measured model engine (ordo/control/engine_metrics.py); None when not wired
    # (not reported) or when the engine list could not be read (`engines_failed`).
    engines: Sequence[EngineSample] | None = None
    engines_failed: bool = False
    # The operator's endpoint probes (ordo/control/endpoint_probes.py): {probe name: up}. None when
    # not wired (not reported) or when there is no usable round of answers (`probes_failed`).
    probes: Mapping[str, bool] | None = None
    probes_failed: bool = False
    # The machine's memory; None when not wired (not reported) or unreadable (`memory_failed`).
    memory: MemoryUsage | None = None
    memory_failed: bool = False
    # The containers of the other compose projects the operator listed under `managed_projects:`:
    # {project: its foreign_containers() rows, or None when that project could not be read}. None
    # when not wired (not reported) or when the list itself could not be read (`managed_failed`).
    managed: Mapping[str, Sequence[Mapping[str, Any]] | None] | None = None
    managed_failed: bool = False


def _escape(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: float) -> str:
    """Exact for whole numbers (a byte count past 1e12 must not round), repr for the rest."""
    value = float(value)
    return str(int(value)) if value.is_integer() else repr(value)


def _series(name: str, labels: Mapping[str, Any], value: float) -> str:
    inner = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
    return f"{name}{{{inner}}} {_number(value)}" if inner else f"{name} {_number(value)}"


class _Writer:
    """Collects one HELP/TYPE header per metric followed by its samples, in the order written."""

    def __init__(self) -> None:
        self._families: dict[str, list[str]] = {}

    def add(self, name: str, kind: str, help_text: str, labels: Mapping[str, Any], value: float) -> None:
        family = self._families.setdefault(name, [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"])
        family.append(_series(name, labels, value))

    def declare(self, name: str, kind: str, help_text: str) -> None:
        """A family with no samples yet still gets its header (an empty lease list is a fact)."""
        self._families.setdefault(name, [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"])

    def text(self) -> str:
        return "\n".join(line for family in self._families.values() for line in family) + "\n"


def _scheduler(w: _Writer, status: Mapping[str, Any]) -> None:
    running = list(status.get("running") or [])
    queued = list(status.get("queued") or [])
    w.add("ordo_gpu_leases_running", "gauge", "GPU leases currently admitted.", {}, len(running))
    w.add("ordo_gpu_leases_queued", "gauge", "GPU lease requests waiting for VRAM.", {}, len(queued))
    w.declare("ordo_gpu_lease_held_seconds", "gauge", "How long each running GPU lease has been held.")
    w.declare("ordo_gpu_lease_ttl_remaining_seconds", "gauge",
              "Seconds until each running lease's TTL expires (0: past its TTL, the sweep should "
              "have completed it).")
    for lease in running:
        labels = {"lease": lease.get("id", ""), "kind": lease.get("kind", "")}
        w.add("ordo_gpu_lease_held_seconds", "gauge", "", labels, float(lease.get("held_s") or 0.0))
        w.add("ordo_gpu_lease_ttl_remaining_seconds", "gauge", "", labels, float(lease.get("lease_ttl_s") or 0.0))
    # One series per registered resident, 0 while resident and 1 while stopped for a lease, so an
    # eviction is a value change on a series that always exists (a `for:` can time it).
    w.declare("ordo_gpu_resident_evicted", "gauge",
              "1 while a GPU resident is stopped to free VRAM for a lease, 0 while it is resident.")
    # The same for a resident that shares a slot with another (the two GPU chat models): 1 while the
    # other one has the slot. Stopped on purpose, and not for a lease.
    w.declare("ordo_gpu_resident_standby", "gauge",
              "1 while a GPU resident is stopped because another resident has its slot on the card, "
              "0 while it has the slot.")
    loaded = set(status.get("idle_cached") or {})
    evicted = set(status.get("evicted_residents") or {})
    standby = set(status.get("standby_residents") or {})
    for resident in sorted(loaded | evicted | standby):
        labels = {"resident": resident}
        w.add("ordo_gpu_resident_evicted", "gauge", "", labels, 1 if resident in evicted else 0)
        w.add("ordo_gpu_resident_standby", "gauge", "", labels, 1 if resident in standby else 0)


def _containers(w: _Writer, rows: Iterable[Mapping[str, Any]]) -> None:
    w.declare("ordo_container_running", "gauge", "1 while the service's container is running.")
    w.declare("ordo_container_unhealthy", "gauge",
              "1 while the service's container healthcheck reports unhealthy (0 otherwise, including "
              "a container with no healthcheck).")
    w.declare("ordo_container_exited_with_error", "gauge",
              "1 while the service's container has exited with a non-zero code (a one-shot job that "
              "finished exits 0 and reads 0).")
    for row in rows:
        labels = {"service": row.get("id", "")}
        w.add("ordo_container_running", "gauge", "", labels, 1 if row.get("state") == "running" else 0)
        w.add("ordo_container_unhealthy", "gauge", "", labels, 1 if row.get("health") == "unhealthy" else 0)
        w.add("ordo_container_exited_with_error", "gauge", "", labels, 1 if _exited_with_error(row) else 0)


def _managed_containers(w: _Writer, projects: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
    """`ordo_managed_container_*`: the same three states as `ordo_container_*`, for the containers
    of the other compose projects the operator listed under `managed_projects:`. Separate names,
    labelled by project and container, so the stack's own rules and their `service` joins are
    untouched."""
    w.declare("ordo_managed_container_running", "gauge",
              "1 while a managed project's container is running.")
    w.declare("ordo_managed_container_unhealthy", "gauge",
              "1 while a managed project's container healthcheck reports unhealthy.")
    w.declare("ordo_managed_container_exited_with_error", "gauge",
              "1 while a managed project's container is stopped with a non-zero exit code.")
    for project in sorted(projects):
        for row in sorted(projects[project], key=lambda r: str(r.get("name") or "")):
            labels = {"project": project, "container": row.get("name") or ""}
            w.add("ordo_managed_container_running", "gauge", "", labels, 1 if row.get("state") == "running" else 0)
            w.add("ordo_managed_container_unhealthy", "gauge", "", labels,
                  1 if row.get("health") == "unhealthy" else 0)
            w.add("ordo_managed_container_exited_with_error", "gauge", "", labels,
                  1 if _exited_with_error(row) else 0)


def _memory(w: _Writer, memory: MemoryUsage) -> None:
    w.add("ordo_memory_total_bytes", "gauge",
          "Memory of the machine the containers run on (the Docker VM on Docker Desktop).", {}, memory.total)
    w.add("ordo_memory_available_bytes", "gauge",
          "Memory a new workload can use without swapping (the kernel's MemAvailable).", {}, memory.available)


def _exited_with_error(row: Mapping[str, Any]) -> bool:
    """Docker's status text ("Exited (137) 2 minutes ago") is the only place the exit code is kept."""
    if row.get("state") not in ("exited", "dead"):
        return False
    match = re.match(r"\s*Exited \((\d+)\)", str(row.get("status") or ""))
    return row.get("state") == "dead" or (match is not None and match.group(1) != "0")


def _restarts(w: _Writer, restarts: Mapping[str, int]) -> None:
    w.declare("ordo_container_restarts_total", "counter",
              "Docker's restart-policy restarts of the service's current container (a recreate starts "
              "a new container at 0).")
    for service in sorted(restarts):
        w.add("ordo_container_restarts_total", "counter", "", {"service": service}, int(restarts[service]))


def _immutable_changes(w: _Writer, changes: Mapping[str, int]) -> None:
    w.declare("ordo_container_immutable_files_changed", "gauge",
              "Files under the paths the service's image declares immutable (its ordo.immutable-paths "
              "label) that differ from the image in the running container: a live hotfix.")
    for service in sorted(changes):
        w.add("ordo_container_immutable_files_changed", "gauge", "", {"service": service}, int(changes[service]))


def _disks(w: _Writer, disks: Mapping[str, DiskUsage]) -> None:
    for mount in sorted(disks):
        usage = disks[mount]
        labels = {"mount": mount}
        w.add("ordo_filesystem_size_bytes", "gauge", "Filesystem size in bytes.", labels, usage.size)
        w.add("ordo_filesystem_free_bytes", "gauge", "Free bytes, including those reserved for root.",
              labels, usage.free)
        w.add("ordo_filesystem_avail_bytes", "gauge", "Bytes an unprivileged writer can still use.",
              labels, usage.avail)


def _certs(w: _Writer, certs: Mapping[str, float]) -> None:
    for name in sorted(certs):
        w.add("ordo_tls_cert_not_after_timestamp_seconds", "gauge",
              "When the certificate expires, as a Unix time.", {"cert": name}, certs[name])


_ENGINE_COUNTER_HELP = {
    "prompt_tokens_processed": "Prompt tokens the engine computed (prefix-cache hits excluded).",
    "prompt_tokens_cached": "Prompt tokens the engine reused from its cache.",
    "output_tokens": "Tokens the engine generated.",
    "prompt_seconds": "Seconds the engine spent computing prompts.",
    "output_seconds": "Seconds the engine spent generating.",
    "queue_seconds": "Seconds requests waited for the engine (only engines that report it).",
}
_ENGINE_GAUGE_HELP = {
    "requests_running": "Requests the engine is working on.",
    "requests_waiting": "Requests queued for the engine.",
}


def _engines(w: _Writer, samples: Iterable[EngineSample]) -> None:
    """`ordo_engine_*`: every measured engine with the same definitions, whatever reads it."""
    w.declare("ordo_engine_up", "gauge", "1 when the engine's metrics could be read and it is running.")
    for sample in samples:
        w.add("ordo_engine_up", "gauge", "", sample.labels, 1 if sample.up else 0)
        for name in ENGINE_COUNTERS:
            if name in sample.counters:
                w.add(f"ordo_engine_{name}_total", "counter", _ENGINE_COUNTER_HELP[name],
                      sample.labels, sample.counters[name])
        for name in ENGINE_GAUGES:
            if name in sample.gauges:
                w.add(f"ordo_engine_{name}", "gauge", _ENGINE_GAUGE_HELP[name], sample.labels, sample.gauges[name])
        for stop in sorted(sample.requests):
            w.add("ordo_engine_requests_total", "counter",
                  "Requests the engine finished, by why it stopped (only engines that report it).",
                  {**sample.labels, "stop": stop}, sample.requests[stop])


def _probes(w: _Writer, probes: Mapping[str, bool]) -> None:
    """`ordo_probe_up`: one series per endpoint the operator listed under the source's `probes:`."""
    w.declare("ordo_probe_up", "gauge",
              "1 when the operator's endpoint answered ops-controller's last probe, 0 when it did not.")
    for name in sorted(probes):
        w.add("ordo_probe_up", "gauge", "", {"probe": name}, 1 if probes[name] else 0)


def render(inputs: Inputs) -> str:
    """The exposition text for one scrape."""
    w = _Writer()
    collectors: dict[str, bool] = {}
    if inputs.scheduler is not None:
        _scheduler(w, inputs.scheduler)
    collectors["containers"] = inputs.containers is not None
    if inputs.containers is not None:
        _containers(w, inputs.containers)
    collectors["restarts"] = inputs.restarts is not None
    if inputs.restarts is not None:
        _restarts(w, inputs.restarts)
    collectors["immutable_paths"] = inputs.immutable_changes is not None
    if inputs.immutable_changes is not None:
        _immutable_changes(w, inputs.immutable_changes)
    readable_disks = {mount: usage for mount, usage in inputs.disks.items() if usage is not None}
    for mount in inputs.disks:
        collectors[f"disk_{mount}"] = mount in readable_disks
    _disks(w, readable_disks)
    readable_certs = {name: when for name, when in inputs.tls_certs.items() if when is not None}
    for name in inputs.tls_certs:
        collectors[f"tls_cert_{name}"] = name in readable_certs
    _certs(w, readable_certs)
    if inputs.gpu_chat_up is not None:
        # Engine-neutral liveness of the GPU chat service: llama.cpp and NInfer both answer /health,
        # while only llama.cpp serves the Prometheus /metrics the `inference-engine-gpu` scrape job reads.
        w.add("ordo_gpu_chat_up", "gauge",
              "1 when the GPU chat service (inference-engine-gpu:8080, either engine) answers /health with 200.",
              {}, 1 if inputs.gpu_chat_up else 0)
    if inputs.netns_repair is not None:
        for result in ("repaired", "failed"):
            w.add("ordo_netns_repairs_total", "counter",
                  "Network-namespace members the repair sweep restarted (repaired) or could not (failed).",
                  {"result": result}, inputs.netns_repair.get(result, 0))
        w.add("ordo_netns_orphans", "gauge",
              "Network-namespace members left stopped after the last sweep (failed to join their owner).",
              {}, inputs.netns_repair.get("orphans", 0))
    if inputs.engines is not None or inputs.engines_failed:
        collectors["engines"] = inputs.engines is not None
    if inputs.engines is not None:
        _engines(w, inputs.engines)
    if inputs.probes is not None or inputs.probes_failed:
        collectors["probes"] = inputs.probes is not None
    if inputs.probes is not None:
        _probes(w, inputs.probes)
    if inputs.memory is not None or inputs.memory_failed:
        collectors["memory"] = inputs.memory is not None
    if inputs.memory is not None:
        _memory(w, inputs.memory)
    if inputs.managed_failed:
        collectors["managed_projects"] = False
    if inputs.managed is not None:
        readable = {project: rows for project, rows in inputs.managed.items() if rows is not None}
        for project in inputs.managed:
            collectors[f"managed_{project}"] = project in readable
        if readable:
            _managed_containers(w, readable)
    for collector in sorted(collectors):
        w.add("ordo_metrics_collector_ok", "gauge",
              "1 when this scrape could read the collector's source, 0 when it could not.",
              {"collector": collector}, 1 if collectors[collector] else 0)
    return w.text()


def read_cert_not_after(path: str) -> float:
    """A PEM certificate's notAfter as a Unix time, read with the openssl CLI (the Python standard
    library has no public certificate parser). Raises OSError or ValueError when it cannot be read."""
    try:
        proc = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", path],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    except subprocess.SubprocessError as e:
        raise OSError(f"openssl could not read {path}: {e}") from e
    line = proc.stdout.strip()
    if proc.returncode != 0 or not line.startswith("notAfter="):
        raise ValueError(f"openssl could not read {path}: {(proc.stderr or line).strip()[:200]}")
    # ssl.cert_time_to_seconds parses exactly openssl's "Dec 22 23:18:03 2026 GMT" form.
    return float(ssl.cert_time_to_seconds(line.removeprefix("notAfter=")))


class MetricsCollector:
    """Gathers one scrape's inputs. Each source is read on its own; one that fails is reported as a
    failed collector and the rest are still served."""

    def __init__(self, scheduler: Scheduler | None, broker: Broker | None, disk_paths: Mapping[str, str],
                 tls_cert_files: Mapping[str, str],
                 chat_up: Callable[[], bool | None] | None = None,
                 netns_repair_stats: Callable[[], Mapping[str, int]] | None = None,
                 engines: EngineCollector | None = None,
                 probe_readings: Callable[[], Mapping[str, bool] | None] | None = None,
                 meminfo_path: str | None = None,
                 managed_projects: Callable[[], Sequence[str]] | None = None):
        self.scheduler = scheduler
        # /proc/meminfo of the machine the containers run on; None = memory is not reported.
        self.meminfo_path = meminfo_path
        # The source's `managed_projects:` list, re-read every scrape; None = not reported.
        self.managed_projects = managed_projects
        # The cached endpoint probe answers (endpoint_probes.py); never probed inline.
        self.probe_readings = probe_readings
        self.engines = engines
        self.netns_repair_stats = netns_repair_stats
        self.broker = broker
        self.disk_paths = dict(disk_paths)
        self.tls_cert_files = dict(tls_cert_files)
        # The cached GPU chat liveness (chat_probe.py); never probed inline, so a scrape stays fast.
        self.chat_up = chat_up
        # The last immutable-path reading: (changed-file counts, the {service: container id} it
        # describes, when it was taken). Written by refresh_immutable_changes on its own thread.
        self._immutable_lock = threading.Lock()
        self._immutable_reading: tuple[Mapping[str, int], Mapping[str, str], float] | None = None
        # Set by a scrape that sees the containers changed, so the reader thread reads again now.
        self.immutable_refresh_wanted = threading.Event()

    def refresh_immutable_changes(self) -> bool:
        """Take one immutable-path reading. Called by the reader thread (serve.py), never by a scrape.
        Returns whether the reading succeeded: the thread backs off shorter after a failure, so a
        transient docker hiccup does not leave the collector failed for the full interval. A failed
        reading clears the last one, so the collector reports failed instead of serving an old count
        as current."""
        broker = self.broker
        if broker is None:
            return True
        try:
            # The container IDs first: the reading describes these containers or newer ones.
            containers = broker.backend.running_container_ids()
            changes = broker.backend.immutable_path_changes()
        except Exception as e:  # noqa: BLE001 - an unreadable docker is a failed collector, not a crash
            logger.warning("metrics: cannot read the immutable-path changes: %s", e)
            with self._immutable_lock:
                self._immutable_reading = None
            return False
        with self._immutable_lock:
            self._immutable_reading = (changes, containers, time.monotonic())
        return True

    def _read_immutable_changes(self) -> Mapping[str, int] | None:
        """The last reading, from memory. None (a failed collector) when there is none yet, the last
        one failed, or it is stale because the reader thread stopped.

        A service whose container changed since the reading is left out and the reader is woken:
        after `ordo recreate hermes`, the step the alert's own description tells the operator to
        run, the old nonzero count must not keep paging a clean new container."""
        broker = self.broker
        if broker is None:
            return None
        with self._immutable_lock:
            reading = self._immutable_reading
        if reading is None:
            return None
        changes, containers, read_at = reading
        if time.monotonic() - read_at > IMMUTABLE_CHANGES_STALE_SECONDS:
            return None
        try:
            current = broker.backend.running_container_ids()
        except Exception as e:  # noqa: BLE001 - an unreadable docker is a failed collector, not a 500
            logger.warning("metrics: cannot read the container ids: %s", e)
            return None
        if current != containers:
            self.immutable_refresh_wanted.set()
        return {service: count for service, count in changes.items()
                if current.get(service) == containers.get(service)}

    def text(self) -> str:
        """The lease, container, disk and certificate state in the Prometheus text format."""
        containers = restarts = immutable_changes = None
        if self.broker:
            try:
                containers = self.broker.backend.list_services().get("services", [])
            except Exception as e:  # noqa: BLE001 - an unreadable docker is a failed collector, not a 500
                logger.warning("metrics: cannot list the services: %s", e)
            try:
                restarts = self.broker.backend.service_restarts()
            except Exception as e:  # noqa: BLE001 - same
                logger.warning("metrics: cannot read the restart counts: %s", e)
            immutable_changes = self._read_immutable_changes()
        disks: dict[str, DiskUsage | None] = {}
        for mount, path in self.disk_paths.items():
            try:
                disks[mount] = DiskUsage.of(path)
            except OSError as e:
                logger.warning("metrics: cannot stat %s (%s): %s", path, mount, e)
                disks[mount] = None
        certs: dict[str, float | None] = {}
        for name, path in self.tls_cert_files.items():
            try:
                certs[name] = read_cert_not_after(path)
            except (OSError, ValueError) as e:
                logger.warning("metrics: cannot read the %s certificate: %s", name, e)
                certs[name] = None
        engine_samples = None
        engines_failed = False
        if self.engines is not None:
            running = ({row.get("id", "") for row in containers if row.get("state") == "running"}
                       if containers is not None else None)
            try:
                engine_samples = self.engines.collect(running)
            except Exception as e:  # noqa: BLE001 - the engine list could not be read: a failed collector
                logger.warning("metrics: cannot read the model engines: %s", e)
                engines_failed = True
        probes = self.probe_readings() if self.probe_readings else None
        memory = None
        if self.meminfo_path:
            try:
                memory = MemoryUsage.read(self.meminfo_path)
            except (OSError, ValueError) as e:
                logger.warning("metrics: cannot read the memory from %s: %s", self.meminfo_path, e)
        managed, managed_failed = self._read_managed()
        return render(Inputs(
            scheduler=self.scheduler.status() if self.scheduler else None,
            containers=containers, restarts=restarts, immutable_changes=immutable_changes,
            disks=disks, tls_certs=certs,
            gpu_chat_up=self.chat_up() if self.chat_up else None,
            netns_repair=self.netns_repair_stats() if self.netns_repair_stats else None,
            engines=engine_samples, engines_failed=engines_failed,
            probes=probes, probes_failed=self.probe_readings is not None and probes is None,
            memory=memory, memory_failed=bool(self.meminfo_path) and memory is None,
            managed=managed, managed_failed=managed_failed))

    def _read_managed(self) -> tuple[dict[str, Sequence[Mapping[str, Any]] | None] | None, bool]:
        """({project: its container rows, or None when unreadable}, whether the list itself could
        not be read). One unreadable project does not hide the others."""
        if not self.broker or self.managed_projects is None:
            return None, False
        try:
            listed = list(self.managed_projects())
        except Exception as e:  # noqa: BLE001 - an unreadable source is a failed collector, not a 500
            logger.warning("metrics: cannot read managed_projects from the source: %s", e)
            return None, True
        managed: dict[str, Sequence[Mapping[str, Any]] | None] = {}
        for project in listed:
            try:
                managed[project] = self.broker.backend.foreign_containers(project)
            except Exception as e:  # noqa: BLE001 - same
                logger.warning("metrics: cannot list the containers of project %s: %s", project, e)
                managed[project] = None
        return managed, False


def immutable_changes_loop(collector: MetricsCollector) -> None:
    """The reader thread's loop (serve.py starts it): take a reading now, then wait for the interval
    or a recreate a scrape saw. A failed reading backs off shorter, so a transient docker hiccup
    does not leave the ImmutableFilesModified alert blind for the full interval; an unexpected error
    is caught, so the thread cannot die and strand the collector failed until a process restart."""
    while True:
        try:
            ok = collector.refresh_immutable_changes()
        except Exception as e:  # noqa: BLE001 - the thread must survive an unexpected error
            logger.warning("metrics: the immutable-path reading raised: %s", e)
            ok = False
        delay = IMMUTABLE_CHANGES_REFRESH_SECONDS if ok else IMMUTABLE_CHANGES_RETRY_SECONDS
        collector.immutable_refresh_wanted.wait(delay)
        collector.immutable_refresh_wanted.clear()
