"""Remove the containers nothing owns: the ones an agent or a test started by hand and left behind.

Every long-lived container on this engine belongs to a compose project (Ordo's or a managed one).
A container with no project label was started by a plain `docker run`: an agent's probe or tool
box, or a test whose teardown never ran because the engine died under it. Nothing stops those, so
they piled up (2026-12-28: thirteen stopped test and probe containers, and a `sleep infinity` tool
container that had run for a month).

A container is removed only when all of these hold:
  - it has no compose project label (`com.docker.compose.project`);
  - it does not carry KEEP_LABEL, the opt-out for a hand-run container that must stay;
  - it is not Docker's own (a buildx builder, a Docker Desktop extension);
  - it is stopped and has been for STOPPED_GRACE_SECONDS (its logs stay readable meanwhile), or it
    has run for more than RUNNING_LIMIT_SECONDS and is not a running lease container (ordo.lease:
    the scheduler stops those when their lease ends, and then they are stopped ones).
"""
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from typing import Any

from .docker_policy import LEASE_LABEL

COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
# A hand-run container that must survive the sweep says so.
KEEP_LABEL = "ordo.keep"
STOPPED_GRACE_SECONDS = 60 * 60
RUNNING_LIMIT_SECONDS = 24 * 60 * 60
# How often ops-controller sweeps (ordo/control/serve.py).
SWEEP_SECONDS = 10 * 60
_DOCKER_OWN_NAME_PREFIXES = ("buildx_buildkit_",)
_DOCKER_OWN_LABEL_PREFIXES = ("com.docker.desktop.",)
_STOPPED_STATES = ("exited", "created", "dead")


def _instant(value: str) -> datetime | None:
    """Docker's RFC 3339 time (nanoseconds, `Z`), or None for its zero time (never started or stopped)."""
    if not value or value.startswith("0001-"):
        return None
    return datetime.fromisoformat(value[:19]).replace(tzinfo=UTC)


def is_orphan(container: dict[str, Any], now: datetime) -> bool:
    """Whether a `docker inspect` record is a container nothing owns and the sweep removes."""
    labels = (container.get("Config") or {}).get("Labels") or {}
    name = str(container.get("Name") or "").lstrip("/")
    if COMPOSE_PROJECT_LABEL in labels or KEEP_LABEL in labels:
        return False
    if name.startswith(_DOCKER_OWN_NAME_PREFIXES) or any(
            key.startswith(_DOCKER_OWN_LABEL_PREFIXES) for key in labels):
        return False
    state = container.get("State") or {}
    status = state.get("Status")
    if status in _STOPPED_STATES:
        stopped_at = _instant(state.get("FinishedAt", "")) or _instant(container.get("Created", ""))
        return stopped_at is not None and (now - stopped_at).total_seconds() >= STOPPED_GRACE_SECONDS
    if status == "running" and LEASE_LABEL not in labels:
        started_at = _instant(state.get("StartedAt", ""))
        return started_at is not None and (now - started_at).total_seconds() >= RUNNING_LIMIT_SECONDS
    return False


def sweep(now: datetime | None = None) -> list[str]:
    """Remove every orphan container on the engine; returns their names. A failed listing raises;
    a failed inspect logs and removes nothing; a failed removal is skipped and tried again next sweep."""
    now = now or datetime.now(UTC)
    listed = subprocess.run(["docker", "ps", "--all", "--quiet", "--no-trunc"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=True)
    ids = listed.stdout.split()
    if not ids:
        return []
    inspected = subprocess.run(["docker", "inspect", *ids], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60)
    # A container removed between the listing and the inspect fails the call but the rest are printed.
    # A total failure (non-zero exit, nothing on stdout) would otherwise parse as [] and be silent.
    if inspected.returncode != 0 and not inspected.stdout.strip():
        print(f"[orphans] docker inspect failed: {inspected.stderr.strip()}", flush=True)
    containers = json.loads(inspected.stdout or "[]")
    removed = []
    for container in containers:
        if not is_orphan(container, now):
            continue
        name = str(container.get("Name") or "").lstrip("/")
        result = subprocess.run(["docker", "rm", "--force", container["Id"]],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if result.returncode == 0:
            removed.append(name)
        else:
            print(f"[orphans] could not remove {name}: {result.stderr.strip()}", flush=True)
    return removed
