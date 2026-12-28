"""`ordo doctor` — a one-command sanitized support bundle.

When a stranger's install misbehaves (or silently degrades), this exports everything needed to
debug it into an issue: hardware profile, what the sizer chose, the rendered config (with any
secret-ish values redacted), catalog integrity, and plugin availability. No secrets leave the box.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..render import alerting, secret_files, substrate
from ..render.catalog import Catalog
from ..render.config import Source
from ..render.engine import render
from ..render.open_webui_probe import OPEN_WEBUI_PROBE, OPEN_WEBUI_SERVICE, open_webui_verdict
from ..render.plugins import PluginRegistry
from . import bringup, owner_only

_SECRET_KEY = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.IGNORECASE)

# Runs inside the ops-controller container: /health is unauthenticated, so no token is needed.
_HEALTH_SCRIPT = (
    "import json, urllib.request\n"
    "print(json.dumps(json.load(urllib.request.urlopen('http://127.0.0.1:9000/health', timeout=15))))\n"
)


class ContainerUnreadable(Exception):
    """A running container could not be queried."""


class SubstrateUnreadable(ContainerUnreadable):
    """ops-controller's substrate digest could not be read."""


def _sanitize_env(env: dict[str, str]) -> dict[str, str]:
    return {k: ("<redacted>" if _SECRET_KEY.search(k) else v) for k, v in env.items()}


def collect_bundle(source: Source, catalog: Catalog,
                   registry: PluginRegistry | None = None, rendered: Any = None) -> dict[str, Any]:
    """`rendered`: the render of `source` when the caller already has it (it detects hardware)."""
    rc = rendered if rendered is not None else render(source, catalog, registry)
    return {
        "hardware": rc.hardware.summary(),
        "sizing": {
            "tier": rc.tier, "model": rc.model.id,
            "ctx_size": rc.ctx_size, "cpu_fallback": rc.cpu_fallback, "warnings": rc.warnings,
        },
        "plugins_enabled": rc.plugins_enabled,
        "compose_profiles": rc.compose_profiles,
        "rendered_env": _sanitize_env(rc.env),
        "catalog": {
            "models": [m.id for m in catalog.models],
            "unpinned_sha256": [m.id for m in catalog.models if not m.sha256],
        },
    }


def window_line(rc: Any) -> str:
    """The chat window and the CPU fallback's, which the render keeps equal, with what the fallback's
    window costs in RAM (ordo/render/engine.py _cpu_fallback_window)."""
    fallback = rc.cpu_fallback
    if fallback is None:
        return f"windows : chat {rc.ctx_size:,}; cpu-fallback not rendered"
    if fallback["model"] is None:
        return (f"windows : chat {rc.ctx_size:,}; cpu-fallback {fallback['ctx_size']:,} "
                f"({fallback['file']} is not in the catalog: unchecked)")
    cost = []
    if fallback["kv_gb"] is not None:
        cost.append(f"KV {fallback['kv_gb']:.1f} GiB")
    if fallback["weights_gb"] is not None:
        cost.append(f"weights {fallback['weights_gb']:.1f} GiB")
    detail = f"trained {fallback['trained_ctx']:,}" + (f"; {' + '.join(cost)}" if cost else "")
    return f"windows : chat {rc.ctx_size:,}; cpu-fallback {fallback['ctx_size']:,} ({detail})"


def write_bundle(bundle: dict[str, Any], path: str | Path) -> Path:
    p = Path(path)
    p.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    return p


def read_running_substrate_digest(project: str) -> str | None:
    """The running ops-controller's substrate digest from its /health.

    None when no ops-controller is running; "" when its image predates the digest. Raises
    SubstrateUnreadable when docker or the container cannot be queried.
    """
    try:
        container = bringup.find_ops_controller(project)
    except bringup.LeaseUnknown as e:
        raise SubstrateUnreadable(str(e)) from e
    if container is None:
        return None
    health = _exec_python_json(container, _HEALTH_SCRIPT, "/health", SubstrateUnreadable)
    return str(health.get("substrate_digest") or "") if isinstance(health, dict) else ""


def _exec_python_json(container: str, script: str, what: str,
                      error: type[ContainerUnreadable] = ContainerUnreadable) -> Any:
    """Run a Python script inside a container and parse the JSON it prints; raises `error`."""
    try:
        proc = subprocess.run(["docker", "exec", container, "python", "-c", script],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise error(f"{container}: {what} could not be read: {e}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        raise error(f"{container}: {what} could not be read: "
                    f"{detail[-1] if detail else f'exit {proc.returncode}'}")
    try:
        return json.loads(proc.stdout)
    except ValueError as e:
        raise error(f"{container}: unreadable {what}: {proc.stdout.strip()[:200]}") from e


def substrate_check(project: str) -> tuple[bool, str]:
    """(ok, one-line report) comparing the running ops-controller's substrate with this checkout's."""
    checkout = substrate.current_digest()
    try:
        running = read_running_substrate_digest(project)
    except SubstrateUnreadable as e:
        return False, f"! substrate: cannot read the running ops-controller's digest ({e})"
    if running is None:
        return True, f"substrate: checkout {checkout[:12]}; ops-controller not running"
    return substrate.substrate_verdict(running, checkout, reference_name="this checkout",
                                       rebuild_from="this checkout")


# --- Open WebUI: its declared connection authenticates against model-gateway ---
#
# The probe and its verdict live in ordo/render/open_webui_probe.py (ops-controller runs them too).


def read_open_webui_probe(project: str) -> dict | None:
    """The probe's report from the running open-webui container, or None when it is not running.

    Raises ContainerUnreadable when docker or the container cannot be queried.
    """
    try:
        container = bringup.find_running_container(project, OPEN_WEBUI_SERVICE)
    except bringup.LeaseUnknown as e:
        raise ContainerUnreadable(str(e)) from e
    if container is None:
        return None
    report = _exec_python_json(container, OPEN_WEBUI_PROBE, "the model-gateway probe")
    if not isinstance(report, dict):
        raise ContainerUnreadable(f"{container}: unexpected probe output: {str(report)[:200]}")
    return report


# Domains reserved for documentation and testing (RFC 2606 / RFC 6761): an address there can never be
# a real Google account, so an allowlist holding one is a placeholder left in the live source.
_PLACEHOLDER_DOMAINS = ("example.com", "example.net", "example.org", "localhost")
_PLACEHOLDER_SUFFIXES = (".example", ".invalid", ".test", ".localhost")


def _is_placeholder(address: str) -> bool:
    domain = address.rpartition("@")[2].lower()
    return domain in _PLACEHOLDER_DOMAINS or domain.endswith(_PLACEHOLDER_SUFFIXES)


def sso_allowlist_check(rc: Any) -> tuple[bool, str]:
    """(ok, one-line report): whether anyone can sign in through the edge. The render requires
    `site: SSO_ALLOWED_EMAILS`, but a placeholder address satisfies that and admits no one: every
    Google sign-in then ends on oauth2-proxy's 403 page."""
    files = rc.sso_allowlist_files()
    if not files:
        return True, "sso     : edge off (no allowlist rendered)"
    addresses = [line.strip() for line in files["emails.txt"].splitlines() if line.strip()]
    if not addresses:
        return False, "! sso: the allowlist (site: SSO_ALLOWED_EMAILS) has no address: nobody can sign in"
    placeholders = [a for a in addresses if _is_placeholder(a)]
    if placeholders:
        return False, (f"! sso: the allowlist (site: SSO_ALLOWED_EMAILS) holds {len(placeholders)} placeholder "
                       f"address(es) ({', '.join(placeholders)}); set the real Google accounts in out/ordo.yaml, "
                       f"then `ordo apply`")
    return True, f"sso     : {len(addresses)} address(es) on the allowlist"


def alerting_check(compose: dict[str, Any], out_dir: str | Path) -> tuple[bool, str]:
    """(ok, one-line report): whether the rendered Alertmanager can deliver (ordo/render/alerting.py),
    judged from the materialized secret files under `out_dir`."""
    return alerting.check(compose, out_dir)


def secret_access_check(out_dir: str | Path) -> tuple[bool, str]:
    """(ok, one-line report): whether the materialized secrets under `out_dir` are reachable by
    their owner only (ordo/host/owner_only.py). Paths and account names, never a value."""
    out = Path(out_dir)
    directory = out / "secrets"
    # The notes sync's settings file is a second clear-text copy of two secrets: the LiveSync CLI reads
    # them from it (`ordo notes-sync` writes it, ordo/host/notes_sync.py).
    notes_settings = out / "notes-sync" / "settings.json"
    paths = [out / "secrets.env", out / secret_files.DIGESTS_ENV_FILE, directory, notes_settings]
    if os.name == "nt" and directory.is_dir():
        # Windows does not check the directories on the way to a file, so a file secret with its own
        # entries is reachable past an owner-only directory. On POSIX the directory's mode decides,
        # and each file in it is 0644 on purpose (secret_store.SECRET_FILE_MODE).
        paths += sorted(p for p in directory.iterdir() if p.is_file())
    paths = [p for p in paths if p.exists()]
    if not paths:
        return True, "secrets : nothing materialized yet"
    exposed = []
    for path in paths:
        try:
            others = owner_only.others_with_access(path)
        except OSError as e:
            return False, f"! secrets: cannot read who may reach {path} ({e})"
        if others:
            exposed.append(f"{path} ({', '.join(others)})")
    if exposed:
        return False, (f"! secrets: reachable by others: {'; '.join(exposed)}. "
                       f"Run `ordo secrets materialize` (`ordo notes-sync` for its settings file): each "
                       f"limits what it writes to its owner and warns about a path it cannot limit")
    return True, f"secrets : {len(paths)} secret path(s) reachable by their owner only"


def open_webui_check(project: str) -> tuple[bool, str]:
    """(ok, one-line report) for the running open-webui container."""
    try:
        probe = read_open_webui_probe(project)
    except ContainerUnreadable as e:
        return False, f"! open-webui: cannot probe the running container ({e})"
    return open_webui_verdict(probe)


# --- The CPU fallback's thread budget: declared (overrides.inference-engine-cpu.threads) vs running ---
#
# A `docker update --cpus` on the running container changes its ceiling without touching its config
# hash, so neither the changed set nor the container labels show it. This check compares the render
# with what the container actually runs: its `--threads` argument and its CPU limit.

CPU_FALLBACK_SERVICE = "inference-engine-cpu"
_NANO_CPUS_PER_CPU = 1_000_000_000


def read_cpu_fallback_limits(project: str) -> tuple[int | None, float | None] | None:
    """(--threads, cpus limit) of the running inference-engine-cpu container, or None when it is not running.

    Either value is None when the container has none (no --threads flag; no CPU limit). Raises
    ContainerUnreadable when docker or the container cannot be queried.
    """
    try:
        container = bringup.find_running_container(project, CPU_FALLBACK_SERVICE)
    except bringup.LeaseUnknown as e:
        raise ContainerUnreadable(str(e)) from e
    if container is None:
        return None
    try:
        proc = subprocess.run(["docker", "inspect", container], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise ContainerUnreadable(f"{container}: {e}") from e
    if proc.returncode != 0:
        raise ContainerUnreadable(f"{container}: {(proc.stderr or proc.stdout).strip()[:200]}")
    try:
        details = json.loads(proc.stdout)[0]
        command = [str(arg) for arg in (details["Config"].get("Cmd") or [])]
        nano_cpus = int(details["HostConfig"].get("NanoCpus") or 0)
    except (ValueError, LookupError, TypeError, AttributeError) as e:
        raise ContainerUnreadable(f"{container}: unreadable inspect output: {e}") from e
    threads = None
    if "--threads" in command and command.index("--threads") + 1 < len(command):
        try:
            threads = int(command[command.index("--threads") + 1])
        except ValueError as e:
            raise ContainerUnreadable(f"{container}: unreadable --threads value: {e}") from e
    cpus = nano_cpus / _NANO_CPUS_PER_CPU if nano_cpus else None
    return threads, cpus


def _format_cpus(cpus: float | None) -> str:
    if cpus is None:
        return "unlimited"
    return str(int(cpus)) if cpus == int(cpus) else str(cpus)


# How long `ordo doctor` waits for containers still inside their healthcheck start period (an apply
# ends with doctor right after recreating services). The agent declares a 300 s start period.
CONTAINER_SETTLE_SECONDS = 300
CONTAINER_SETTLE_POLL_SECONDS = 10


def read_container_states(project: str) -> list[dict[str, Any]]:
    """Every container of the project: service, state, health, exit code, restart policy, one-off.

    Raises ContainerUnreadable when docker cannot be queried."""
    def docker(args: list[str]) -> str:
        try:
            proc = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            raise ContainerUnreadable(f"docker {args[0]}: {e}") from e
        if proc.returncode != 0:
            raise ContainerUnreadable(f"docker {args[0]}: {(proc.stderr or proc.stdout).strip()[:200]}")
        return proc.stdout

    ids = docker(["ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"]).split()
    if not ids:
        return []
    try:
        rows = json.loads(docker(["inspect", *ids]))
        return [{
            "service": r["Config"]["Labels"].get("com.docker.compose.service", r["Name"].lstrip("/")),
            "state": r["State"]["Status"],
            "health": (r["State"].get("Health") or {}).get("Status"),
            "exit_code": int(r["State"].get("ExitCode") or 0),
            "restart_policy": (r["HostConfig"].get("RestartPolicy") or {}).get("Name") or "no",
            "oneoff": r["Config"]["Labels"].get("com.docker.compose.oneoff") == "True",
        } for r in rows]
    except (ValueError, LookupError, TypeError, AttributeError) as e:
        raise ContainerUnreadable(f"unreadable docker inspect output: {e}") from e


def container_problems(rows: list[dict[str, Any]]) -> list[str]:
    """What is wrong with the project's containers. A one-off `run` container and a one-shot service
    that exited 0 (its job done) are not problems; anything unhealthy, restarting, dead, or exited
    with a non-zero code is."""
    problems = []
    for row in sorted(rows, key=lambda r: r["service"]):
        if row["oneoff"]:
            continue
        if row["health"] == "unhealthy":
            problems.append(f"{row['service']} is unhealthy")
        elif row["health"] == "starting":
            problems.append(f"{row['service']} is still starting")
        elif row["state"] in ("restarting", "dead"):
            problems.append(f"{row['service']} is {row['state']}")
        elif row["state"] == "exited" and row["exit_code"] != 0:
            problems.append(f"{row['service']} exited with code {row['exit_code']}")
        elif row["state"] == "exited" and row["restart_policy"] in ("always", "unless-stopped"):
            problems.append(f"{row['service']} is stopped")
    return problems


def residents_off_the_card(project: str, *,
                           read: Callable[[str], dict | None] | None = None) -> frozenset[str]:
    """The GPU residents the scheduler stopped on purpose: evicted for a lease, or on standby while
    another resident has their slot (the fast chat engine while the smart one is loaded).

    Empty when the scheduler cannot be read, so no stopped engine is excused on a guess."""
    read = read or bringup.read_gpu_status
    try:
        gpu = read(project)
    except bringup.LeaseUnknown:
        return frozenset()
    if gpu is None:
        return frozenset()
    return frozenset(gpu.get("evicted_residents") or {}) | frozenset(gpu.get("standby_residents") or {})


def container_health_check(project: str, *, rendered_services: set[str] | frozenset[str],
                           read_off_the_card: Callable[[str], frozenset[str]] | None = None,
                           exclusions: dict[str, list[str]] | None = None,
                           settle_seconds: float = CONTAINER_SETTLE_SECONDS,
                           read: Callable[[str], list[dict[str, Any]]] | None = None,
                           sleep: Callable[[float], None] = time.sleep,
                           clock: Callable[[], float] = time.monotonic) -> tuple[bool, str]:
    """(ok, one-line report) on every container's state and health.

    Waits up to `settle_seconds` while a RUNNING container's healthcheck is still in its start period,
    so the check that ends an apply judges the services it just recreated instead of their first
    seconds. A stopped container's health status is frozen at whatever it was when it stopped (Docker
    persists the last health state until it starts again), so its healthcheck is not running and there
    is nothing to settle for it — waiting on it held the whole window open on every doctor run.

    An exited container of a service the render no longer defines (a removed plugin's, which apply
    stops but does not delete, so its volumes stay) is not judged: it is listed in the report instead.
    Judging it failed every apply after a plugin removal (2026-11-08). A leftover that is still
    running is judged as usual, and a leftover in another non-running state (restarting, dead) is
    judged too — it is an anomaly, not a benign stopped leftover.

    An exited GPU resident the scheduler lists as off the card (residents_off_the_card) is not judged either: the
    scheduler stopped it, so its frozen health status and its exit code describe that stop (the smart
    chat engine exits 137 when stopped, still unloading its weights). Judging it failed every apply
    made while the other chat model was loaded (2026-12-20). An engine that crashed while it had the
    card is not in that set, and one that is still running is judged as usual. The scheduler is read
    after the containers: it moves its books before it stops one, so a swap during the settle wait is
    seen (an earlier read failed the deploy of 2026-12-21 on a healthy stack).

    A service the render marks ``ordo.stops-while-running`` with another (``exclusions``, from
    stack.stops_while_running) is stopped by the broker while its owner runs, and the serve loop's
    guard keeps it stopped (the CPU fallback while the smart engine holds the chat slot): its frozen
    stopped state describes that stop, so judging it failed every apply made in that state
    (2026-12-28, review of #592). It is excused only while an owner actually runs; otherwise it is
    judged as usual."""
    # Looked up at call time (not a default argument) so a test can replace the module's reader.
    read = read or read_container_states
    deadline = clock() + settle_seconds
    try:
        rows = read(project)
        # Only a running container's healthcheck can be in its start period; a stopped one's health
        # status is frozen, so it would otherwise hold the whole settle window open forever.
        while any(r["health"] == "starting" and r["state"] == "running" for r in rows) and clock() < deadline:
            sleep(CONTAINER_SETTLE_POLL_SECONDS)
            rows = read(project)
    except ContainerUnreadable as e:
        return False, f"! containers: cannot read them ({e})"
    off_the_card = read_off_the_card(project) if read_off_the_card else frozenset()
    # A benign leftover is an EXITED container of a removed service (apply stops it, keeps its
    # volumes). A leftover in another non-running state (restarting, dead) is an anomaly and is
    # judged below instead of listed as "stopped".
    leftovers = sorted(r["service"] for r in rows
                       if r["service"] not in rendered_services and r["state"] == "exited" and not r["oneoff"])
    off_card = sorted(r["service"] for r in rows
                      if r["service"] in off_the_card and r["service"] not in leftovers
                      and r["state"] == "exited" and not r["oneoff"])
    # A service the render excludes from running beside an owner (the CPU fallback while the smart
    # engine runs) is stopped by the broker and kept stopped by the serve loop's guard, so its frozen
    # stopped state is excused exactly while an owner runs (broker.enforce_stops_while_running).
    excl = exclusions or {}
    held_down = {other for owner in excl
                 if any(r["service"] == owner and r["state"] == "running" for r in rows)
                 for other in excl[owner]}
    guarded = sorted(r["service"] for r in rows
                     if r["service"] in held_down and r["service"] not in leftovers
                     and r["state"] == "exited" and not r["oneoff"])
    judged = [r for r in rows if r["service"] not in leftovers and r["service"] not in off_card
              and r["service"] not in guarded]
    leftover_note = (f"; stopped, no longer rendered: {', '.join(leftovers)} (`docker rm` them to clear)"
                     if leftovers else "")
    if off_card:
        leftover_note += f"; off the GPU by the scheduler: {', '.join(off_card)}"
    if guarded:
        leftover_note += f"; stopped while its owner runs: {', '.join(guarded)}"
    problems = container_problems(judged)
    if problems:
        return False, (f"! containers: {'; '.join(problems)} (read `docker logs ordo-<service>-1`)"
                       f"{leftover_note}")
    running = sum(1 for r in judged if r["state"] == "running")
    return True, f"containers: {running} running, none unhealthy, restarting or failed{leftover_note}"


def cpu_fallback_check(project: str, declared_threads: int | None) -> tuple[bool, str]:
    """(ok, one-line report) comparing the rendered CPU fallback budget with the running container.

    `declared_threads` is None when the render does not define inference-engine-cpu."""
    if declared_threads is None:
        return True, "cpu-fallback: not rendered"
    try:
        running = read_cpu_fallback_limits(project)
    except ContainerUnreadable as e:
        return False, f"! cpu-fallback: cannot inspect the running container ({e})"
    if running is None:
        return True, f"cpu-fallback: threads={declared_threads}, cpus={declared_threads} declared; not running"
    threads, cpus = running
    if threads == declared_threads and cpus == declared_threads:
        return True, f"cpu-fallback: threads={declared_threads}, cpus={declared_threads} (declared and running)"
    return False, (f"! cpu-fallback: declared threads={declared_threads}, cpus={declared_threads}; running "
                   f"threads={threads if threads is not None else 'unset'}, cpus={_format_cpus(cpus)} "
                   f"(recreate it: ordo apply --only {CPU_FALLBACK_SERVICE})")
