"""`ordo up` / `ordo recreate` / `ordo down`: the one sanctioned way to bring the stack up from the
host, and to take it down.

It runs the compose invocation `compose_argv` builds (ordo/render/stack.py, the ONE builder, shared
with ops-controller's `DockerBackend._compose`), after the GPU lease check that runs before any host
bring-up. A whole-stack `up -d` during a render starts the llama.cpp the scheduler evicted to make
room, and two tenants on one card have crashed the host. So the command asks ops-controller's
`/status` first and refuses when the bring-up would start an evicted resident.

`ordo down` is the whole-project `down` through the same builder. It removes containers and the
network, never a volume, and refuses while the GPU is leased (the work holding the lease would be
cut off) unless forced.
"""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import yaml

from ..render.changed_set import OPS_CONTROLLER_SERVICE
from ..render.stack import (
    COMPOSE_FILE,
    compose_argv,
    is_transient_docker_error,
    load_compose,
    on_demand_services,
    plan_named,
    profiles_in,
    services_of,
)
from . import fetch, images

# The ops-controller environment key naming its scheduler state file (ordo/render/compose.py sets it).
SCHEDULER_STATE_KEY = "SCHEDULER_STATE_PATH"

# Runs inside the ops-controller container, which holds its own token and serves on loopback. The
# token is a file (OPS_CONTROLLER_TOKEN_FILE, the rendered delivery): a `docker exec` does not see the
# serving process's environment, so the script reads the file itself, or the env var that an
# ops-controller created before file delivery still carries.
_STATUS_SCRIPT = (
    "import json, os, urllib.request\n"
    "path = os.environ.get('OPS_CONTROLLER_TOKEN_FILE', '')\n"
    "token = open(path).read().strip() if path else os.environ['OPS_CONTROLLER_TOKEN']\n"
    "req = urllib.request.Request('http://127.0.0.1:9000/status',\n"
    "    headers={'Authorization': 'Bearer ' + token})\n"
    "print(json.dumps(json.load(urllib.request.urlopen(req, timeout=15))['gpu']))\n"
)


class LeaseUnknown(Exception):
    """ops-controller exists but its lease state could not be read. Callers must refuse."""


def is_leased(gpu: dict) -> bool:
    """The scheduler's own `leased` verdict, the one definition of a leased card. A status without
    it comes from an ops-controller older than that field: refuse rather than rebuild the verdict
    here from the raw lists."""
    if "leased" not in gpu:
        raise LeaseUnknown("ops-controller reports no `leased` verdict (its image predates it); "
                           "rebuild it with `ordo apply` before bringing services up")
    return bool(gpu["leased"])


def displaced_residents(gpu: dict) -> list[str]:
    """The residents whose slot on the card another resident has (the fast chat model while the smart
    one is loaded): the scheduler's own verdict. Not a lease, but a start of everything would load both."""
    return list(gpu.get("displaced_residents") or [])


def _holders(gpu: dict) -> str:
    running = ", ".join(f"{job.get('id')} ({job.get('kind')})" for job in gpu.get("running") or []) or "none"
    evicted = ", ".join(sorted(gpu.get("evicted_residents") or {})) or "none"
    return f"lease held by: {running}; evicted residents: {evicted}"


def loads_scheduler_state(doc: dict) -> bool:
    """Whether the rendered ops-controller declares where its scheduler state lives, so a
    recreated one adopts the lease its predecessor saved (see ordo/control/scheduler_state.py)."""
    environment = (services_of(doc).get(OPS_CONTROLLER_SERVICE) or {}).get("environment") or {}
    if isinstance(environment, list):  # compose's `KEY=value` list form
        environment = dict(item.split("=", 1) for item in environment if "=" in item)
    return bool(str(environment.get(SCHEDULER_STATE_KEY) or "").strip())


def lease_refusal(gpu: dict | None, *, whole_stack: bool, starts: set[str],
                  replacement_loads_state: bool = False) -> str | None:
    """Why this bring-up must not run now, or None when it is safe.

    ops-controller may be recreated mid-lease only when the lease survives it: the running one
    reports its state saved to disk (`state_persisted`, false after a failed write), and the replacement is rendered to load it (`replacement_loads_state`).
    """
    if gpu is None:
        return None  # no ops-controller running (fresh install): there is no lease to honor
    try:
        leased = is_leased(gpu)
    except LeaseUnknown as e:
        return f"refusing: {e}"
    if whole_stack and leased:
        return (f"refusing a whole-stack bring-up while the GPU is leased ({_holders(gpu)}). "
                f"It would start the evicted residents beside the running GPU work. "
                f"Wait for the lease to end, or name the services you need.")
    if OPS_CONTROLLER_SERVICE in starts and leased:
        if gpu.get("state_persisted") is not True:
            return (f"refusing to recreate {OPS_CONTROLLER_SERVICE} while the GPU is leased ({_holders(gpu)}). "
                    f"The running {OPS_CONTROLLER_SERVICE} has not saved its lease state to disk (an older "
                    f"image, or its last write failed): a restart loses it, so the evicted residents are "
                    f"never restored, or are restored beside the running GPU work. Wait for the lease to end.")
        if not replacement_loads_state:
            return (f"refusing to recreate {OPS_CONTROLLER_SERVICE} while the GPU is leased ({_holders(gpu)}). "
                    f"The rendered {OPS_CONTROLLER_SERVICE} sets no {SCHEDULER_STATE_KEY}, so the new one "
                    f"would start without the saved lease state. Re-render, or wait for the lease to end.")
    displaced = displaced_residents(gpu)
    loaded = ", ".join(sorted(gpu.get("idle_cached") or {})) or "none"
    if whole_stack and displaced:
        return (f"refusing a whole-stack bring-up while {', '.join(displaced)} has given the GPU to another "
                f"model (loaded: {loaded}). It would load both on one card. Wait for the slot to be swapped "
                f"back (the chat switch does it once the smart model is idle), or name the services you need.")
    standby = sorted(starts & set(gpu.get("standby_residents") or {}))
    if standby:
        return (f"refusing to start {', '.join(standby)}: standby, another model has its slot on the GPU "
                f"(loaded: {loaded}). The scheduler starts it when the slot is swapped back.")
    evicted = sorted(starts & set(gpu.get("evicted_residents") or {}))
    if evicted:
        return (f"refusing to start {', '.join(evicted)}: evicted by the GPU scheduler to make room "
                f"({_holders(gpu)}). The scheduler restores it when the lease ends.")
    return None


def find_running_container(project: str, service: str) -> str | None:
    """The running container's name for a compose service, or None when there is none.

    Raises LeaseUnknown when docker cannot be queried.
    """
    try:
        ps = subprocess.run(
            ["docker", "ps",
             "--filter", f"label=com.docker.compose.project={project}",
             "--filter", f"label=com.docker.compose.service={service}",
             "--filter", "status=running",
             "--format", "{{.Names}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LeaseUnknown(f"cannot query docker for the {service} container: {e}") from e
    if ps.returncode != 0:
        raise LeaseUnknown(f"cannot query docker for the {service} container: {ps.stderr.strip()}")
    names = ps.stdout.split()
    return names[0] if names else None


def find_ops_controller(project: str) -> str | None:
    """The running ops-controller container's name, or None when there is none.

    Raises LeaseUnknown when docker cannot be queried.
    """
    return find_running_container(project, OPS_CONTROLLER_SERVICE)


def find_stopped_ops_controller(project: str) -> str | None:
    """An ops-controller container that exists but is not running (restarting, created, exited),
    as `name (state)`, or None when there is none. Its lease state is on disk and unreadable
    from here, so a caller that must honor the lease cannot treat it as "no control plane".

    Raises LeaseUnknown when docker cannot be queried.
    """
    try:
        ps = subprocess.run(
            ["docker", "ps", "--all",
             "--filter", f"label=com.docker.compose.project={project}",
             "--filter", f"label=com.docker.compose.service={OPS_CONTROLLER_SERVICE}",
             "--format", "{{.Names}} ({{.State}})"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LeaseUnknown(f"cannot query docker for the {OPS_CONTROLLER_SERVICE} container: {e}") from e
    if ps.returncode != 0:
        raise LeaseUnknown(f"cannot query docker for the {OPS_CONTROLLER_SERVICE} container: {ps.stderr.strip()}")
    stopped = [line.strip() for line in ps.stdout.splitlines() if line.strip() and "(running)" not in line]
    return stopped[0] if stopped else None


def read_gpu_status(project: str) -> dict | None:
    """ops-controller's scheduler status, or None when no ops-controller container is running.

    Read by `docker exec` so the host needs neither the token nor a published port. Raises
    LeaseUnknown when docker cannot be queried or the status cannot be read (fail closed).
    """
    container = find_ops_controller(project)
    if container is None:
        return None
    try:
        proc = subprocess.run(
            ["docker", "exec", container, "python", "-c", _STATUS_SCRIPT],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LeaseUnknown(f"{container} is running but its /status could not be read: {e}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise LeaseUnknown(f"{container} is running but its /status could not be read: "
                           f"{detail[-1] if detail else f'exit {proc.returncode}'}")
    try:
        gpu = json.loads(proc.stdout)
    except ValueError as e:
        raise LeaseUnknown(f"{container} returned an unreadable /status: {proc.stdout.strip()[:200]}") from e
    if not isinstance(gpu, dict):
        raise LeaseUnknown(f"{container} returned an unexpected /status gpu block: {proc.stdout.strip()[:200]}")
    return gpu


def bring_up(out_dir: str, project: str, services: Sequence[str], *, whole_stack: bool,
             with_profiles: bool, force_recreate: bool, dry_run: bool, build: bool = False,
             models_catalog: str | Path | None = None) -> int:
    """Check the lease, build missing first-party images (`build`), fetch the model files the
    starting services read that the models volume lacks (`models_catalog`, the catalog pinning
    their sources; None skips the step), then run (or with dry_run print) the compose bring-up.

    Exit codes: 0 ok, 1 bad input (no render, unknown service), a failed image build or a failed
    model fetch, 2 refused
    because of the GPU lease or because the lease could not be read; otherwise compose's own exit
    code.
    """
    compose_dir = Path(out_dir).resolve().as_posix()
    try:
        doc = load_compose(compose_dir)
    except (OSError, yaml.YAMLError) as e:
        print(f"cannot read {compose_dir}/{COMPOSE_FILE} ({e}); render first: "
              f"ordo render --out {compose_dir}", file=sys.stderr)
        return 1
    unknown = [s for s in services if s not in services_of(doc)]
    if unknown:
        print(f"no such service in the rendered stack: {', '.join(unknown)}", file=sys.stderr)
        return 1

    # An on-demand service (the smart chat engine) is started only by the scheduler — a resident
    # swap giving it the chat slot, or the restore after a job that evicted it ended — never by a
    # bring-up: a whole-stack up names every other service instead of starting them all.
    on_demand = on_demand_services(doc)
    if whole_stack and on_demand:
        # Named services start even when profiled, so a --core up leaves the profiled ones out here.
        starts = {name for name, spec in services_of(doc).items()
                  if name not in on_demand and (with_profiles or not (spec or {}).get("profiles"))}
        args = ["up", "-d", *sorted(starts)]
    elif whole_stack:
        args, starts = ["up", "-d"], set(services_of(doc))
    else:
        args, starts = plan_named(doc, services, force_recreate=force_recreate)
    profiles = profiles_in(doc) if with_profiles else []

    # Read by module attribute at call time, so tests can replace the reader.
    try:
        gpu = read_gpu_status(project)
    except LeaseUnknown as e:
        print(f"refusing: {e}. The GPU lease state is unknown, so a bring-up could start an "
              f"evicted resident beside running GPU work.", file=sys.stderr)
        return 2
    refusal = lease_refusal(gpu, whole_stack=whole_stack, starts=starts,
                            replacement_loads_state=loads_scheduler_state(doc))
    if refusal:
        print(refusal, file=sys.stderr)
        return 2

    # Only what this bring-up starts: a --core up leaves profiled services down, so their images
    # and model files are not needed yet.
    needed = starts if with_profiles or not whole_stack else {
        name for name in starts if not (services_of(doc)[name] or {}).get("profiles")}
    # An on-demand service's image and model file are made ready by every bring-up, though none starts
    # it: when the scheduler puts it on the card there is nothing left to build or download.
    needed = set(needed) | on_demand
    if build:
        # Read by module attribute at call time, so tests can replace the build step.
        code = images.ensure_images(compose_dir, doc, sorted(needed), project=project, dry_run=dry_run)
        if code:
            return code
    if models_catalog is not None:
        # After the build (the helper image is pulled like any upstream image), before compose
        # starts llama.cpp on an empty volume. Read by module attribute so tests can replace it.
        code = fetch.ensure_models_for_render(compose_dir, doc, sorted(needed), project=project,
                                              catalog_path=models_catalog, dry_run=dry_run)
        if code:
            return code

    cmd = compose_argv(compose_dir, project, *args, profiles=profiles)
    print(f"$ {shlex.join(cmd)}")
    if dry_run:
        return 0
    return run_compose(cmd)


def kept_volumes(doc: dict, project: str) -> list[str]:
    """The named volumes the rendered stack declares, as docker names them. A down keeps them all."""
    names = []
    for key, spec in sorted((doc.get("volumes") or {}).items()):
        names.append(str((spec or {}).get("name") or f"{project}_{key}"))
    return names


def down_refusal(gpu: dict | None) -> str | None:
    """Why the whole stack must not be taken down now, or None when it is safe. The same rule as
    ops-controller's own whole-stack down (`compose_down` in ordo/control/lifecycle.py): a down
    removes the lease holder's container, so its GPU work is lost."""
    if gpu is None:
        return None  # no ops-controller container at all (take_down checks): there is no lease to honor
    try:
        leased = is_leased(gpu)
    except LeaseUnknown as e:
        return f"refusing: {e}"
    if leased:
        return (f"refusing to take the stack down while the GPU is leased ({_holders(gpu)}). "
                f"It would cut off the GPU work holding the lease. Wait for the lease to end, "
                f"or pass --force to stop anyway.")
    return None


def take_down(out_dir: str, project: str, *, dry_run: bool, force: bool = False) -> int:
    """Check the lease, then run (or with dry_run print) the whole-project compose `down`: every
    container of the project and its network are stopped and removed, every profile included.
    Volumes, bind-mounted data, the rendered config and images are kept. `force` skips the lease
    check, so a stack whose ops-controller cannot answer can still be stopped.

    Exit codes: 0 ok, 1 no readable render, 2 refused because of the GPU lease or because the
    lease could not be read; otherwise compose's own exit code.
    """
    compose_dir = Path(out_dir).resolve().as_posix()
    try:
        doc = load_compose(compose_dir)
    except (OSError, yaml.YAMLError) as e:
        print(f"cannot read {compose_dir}/{COMPOSE_FILE} ({e}); render first: "
              f"ordo render --out {compose_dir}", file=sys.stderr)
        return 1

    if not force:
        # Read by module attribute at call time, so tests can replace the reader.
        try:
            gpu = read_gpu_status(project)
            if gpu is None:
                # No RUNNING ops-controller. One that exists but is stopped or restarting may
                # hold a lease in its saved state, so only "no container at all" means no lease.
                stopped = find_stopped_ops_controller(project)
                if stopped:
                    raise LeaseUnknown(f"{stopped} exists but is not running, so its saved lease "
                                       f"state cannot be read")
        except LeaseUnknown as e:
            print(f"refusing: {e}. The GPU lease state is unknown, so a down could cut off running "
                  f"GPU work. Pass --force to stop anyway.", file=sys.stderr)
            return 2
        refusal = down_refusal(gpu)
        if refusal:
            print(refusal, file=sys.stderr)
            return 2

    volumes = kept_volumes(doc, project)
    print(f"removes: every container of project '{project}' and its network")
    print(f"keeps: {len(volumes)} named volume(s), the data directory (DATA_PATH), "
          f"the rendered config in {compose_dir} and every image")
    for name in volumes:
        print(f"  {name}")

    # Every profile, so a profiled service is taken down too. --remove-orphans also removes a
    # container of a service the render no longer defines: left behind, it keeps the network.
    cmd = compose_argv(compose_dir, project, "down", "--remove-orphans", profiles=profiles_in(doc))
    print(f"$ {shlex.join(cmd)}")
    if dry_run:
        return 0
    return run_compose(cmd)


# A compose call that hit a Docker Desktop daemon race (stack.TRANSIENT_DOCKER_ERRORS) is retried
# this many times, this long apart; any other failure returns at once. Compose `up` is idempotent,
# so a retry finishes the recreate the race interrupted (2026-10-19 and 2026-10-30 left a deploy
# half applied: a container killed but never replaced, then a half-renamed one blocking the next up).
COMPOSE_RETRIES = 2
COMPOSE_RETRY_WAIT_S = 20.0


def run_compose(cmd: Sequence[str]) -> int:
    """Run one compose command; retry it only on a known transient daemon error."""
    for attempt in range(COMPOSE_RETRIES + 1):
        try:
            proc = subprocess.run(list(cmd), stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                  errors="replace")
        except (OSError, subprocess.SubprocessError) as e:
            print(f"docker compose failed to run: {e}", file=sys.stderr)
            return 1
        err = getattr(proc, "stderr", None) or ""
        if err:
            sys.stderr.write(err)
        if proc.returncode == 0 or attempt == COMPOSE_RETRIES or not is_transient_docker_error(err):
            return proc.returncode
        print(f"docker compose hit a transient daemon error; retrying in {COMPOSE_RETRY_WAIT_S:.0f}s "
              f"({attempt + 1}/{COMPOSE_RETRIES})", file=sys.stderr)
        time.sleep(COMPOSE_RETRY_WAIT_S)
    return 1
