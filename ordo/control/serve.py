"""`ordo serve`: the control-plane process (ops-controller's entrypoint).

Wires the scheduler, the broker and the lease history to the HTTP API (ordo/control/api.py), registers
the GPU residents the render declares, adopts the lease state a previous process saved, and runs the
lease-sweep thread. Argument parsing lives in ordo/cli.py, which imports this module only for `serve`,
so the control plane never loads the host tooling (ordo/host/).
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ..render.catalog import Catalog
from ..render.config import Source
from ..render.engine import DEFAULT_PLUGINS_DIR
from ..render.hardware import detect
from ..render.models_volume import DockerRunner, volume_files
from ..render.plugins import PluginRegistry
from ..secret_env import SecretFileError, read_secret
from . import orphan_containers, principals
from .comfyui_reclaim import SWEEP_SECONDS as COMFYUI_RECLAIM_SECONDS
from .gpus import gpu_indexes
from .metrics import immutable_changes_loop

# How often ops-controller looks for netns members a Docker daemon restart left stopped
# (ordo/control/netns_repair.py): a dashboard name is back within this long of its owner.
NETNS_REPAIR_SECONDS = 30


def cmd_serve(args: argparse.Namespace) -> int:  # pragma: no cover - binds a socket
    import threading
    import time

    # The control plane's libraries (fastapi, uvicorn, pydantic, httpx) are the `serve` extra:
    # imported here so every other command runs on the PyYAML-only core.
    from .api import ControlPlane
    from .broker import Broker, DockerBackend
    from .residents import start_residents
    from .scheduler import Scheduler

    cat = Catalog.load(Path(args.catalog))
    reg = PluginRegistry.load(DEFAULT_PLUGINS_DIR)
    src = Source.load(Path(args.source))
    hw = detect()
    sched = Scheduler(hw.primary_vram_gb if hw.has_gpu else 0.0)
    # Durable lease record (served at GET /jobs/history for the dashboard's orchestration tab).
    # Lives next to the rendered outputs — the same writable /config mount, no extra volume.
    from .lease_history import LeaseHistory

    history = LeaseHistory(Path(args.out) / "lease-history.jsonl")
    # The scheduler's live lease and eviction state, on the /data bind (SCHEDULER_STATE_PATH, set
    # by the rendered compose). Unset (a hand-run `ordo serve`) means it is kept in memory only.
    from .scheduler_state import SchedulerStateStore

    state_path = os.environ.get("SCHEDULER_STATE_PATH", "").strip()
    state_store = SchedulerStateStore(Path(state_path)) if state_path else None
    broker = Broker(sched, DockerBackend(project=args.project), history=history, state_store=state_store)
    # GET /metrics disks: this container's root lives on the Docker data disk, and --out (/config)
    # is a bind of the host's out/ directory, so it reports the host disk.
    # The edge's certificate, when the render mounted it (EDGE_TLS_CERT_FILE, ordo/render/compose.py).
    from .metrics import DOCKER_DISK, HOST_DISK

    edge_cert = os.environ.get("EDGE_TLS_CERT_FILE", "").strip()
    cp = ControlPlane(Path(args.source), cat, reg, args.out, scheduler=sched, broker=broker,
                      history=history,
                      model_volume_files=lambda: volume_files(DockerRunner(), args.project),
                      disk_paths={DOCKER_DISK: "/", HOST_DISK: str(args.out)},
                      tls_cert_files={"edge": edge_cert} if edge_cert else {},
                      # The memory of the machine the containers run on (metrics.py MemoryUsage).
                      meminfo_path="/proc/meminfo",
                      # The GPU chat service's liveness, whichever engine runs it (metrics.py).
                      chat_health_url="http://inference-engine-gpu:8080/health" if hw.has_gpu else None)

    # Resident registration from the render, then the previous process's lease state adopted BEFORE
    # the lease loop or the API run (a lease held across this restart keeps its resident evicted,
    # and one that expired while down is swept), then the adopted footprints reconciled with the
    # render (ordo/control/residents.py).
    # A record of extra service cards this process cannot use is left out, with a warning, and
    # never stops the start (StackSource.startup_render).
    start_residents(sched, broker, cp.residents, cp.source.startup_render(src) if hw.has_gpu else None)
    if state_store is not None:
        print(f"[scheduler] lease state persisted at {state_path}; adopted "
              f"running={sched.running_ids} queued={sched.queued_ids} "
              f"evicted={sorted(sched.evicted_residents)}", flush=True)
    else:
        print("[scheduler] SCHEDULER_STATE_PATH is not set: the lease state is in memory only, and "
              "a restart mid-lease loses it", flush=True)

    # Lease clock + self-heal sweep: advance the scheduler's clock by the poll interval and force-
    # complete any lease whose TTL has elapsed (a crashed client can never strand the resident down).
    # sweep_leases() reconciles, which restores an evicted resident once the GPU work has drained.
    def _lease_loop() -> None:
        while True:
            time.sleep(args.lease_poll_seconds)
            try:
                sched.tick(args.lease_poll_seconds)
                # A host `ordo apply` renders out/ and recreates services without calling this
                # process: adopt the new render's resident footprints within one tick.
                cp.residents.adopt_if_render_changed()
                swept = broker.sweep_leases()
                if swept:
                    print(f"[scheduler] lease TTL expired for {swept} — resident restored on drain",
                          flush=True)
                stray = broker.enforce_evictions()
                if stray:
                    print(f"[scheduler] ERROR: evicted resident(s) {stray} were running during a GPU "
                          f"lease (started outside the scheduler, e.g. a whole-stack compose up); "
                          f"stopped them again", flush=True)
                moved = broker.enforce_stops_while_running()
                if moved:
                    print(f"[scheduler] stopped or started {moved}, which may only run while the service "
                          f"that stops them is down", flush=True)
            except Exception as e:  # noqa: BLE001 — the control plane must survive a sweep hiccup
                print(f"[scheduler] lease sweep error: {e}", flush=True)

    threading.Thread(target=_lease_loop, daemon=True, name="lease-sweep").start()

    # netns members a Docker daemon restart left stopped (ordo/control/netns_repair.py). Its own
    # thread: a slow docker inspect must never delay the lease clock above.
    def _netns_loop() -> None:
        while True:
            time.sleep(NETNS_REPAIR_SECONDS)
            try:
                cp.netns_repair.sweep()
            except Exception as e:  # noqa: BLE001 - the control plane must survive a sweep hiccup
                print(f"[netns-repair] sweep error: {e}", flush=True)

    if cp.netns_repair is not None:
        threading.Thread(target=_netns_loop, daemon=True, name="netns-repair").start()

    # Containers nothing owns: an agent's or a test's `docker run` left behind (orphan_containers.py).
    def _orphans_loop() -> None:
        while True:
            time.sleep(orphan_containers.SWEEP_SECONDS)
            try:
                removed = orphan_containers.sweep()
                if removed:
                    print(f"[orphans] removed {removed}: no compose project owns them", flush=True)
            except Exception as e:  # noqa: BLE001 - the control plane must survive a sweep hiccup
                print(f"[orphans] sweep error: {e}", flush=True)

    threading.Thread(target=_orphans_loop, daemon=True, name="orphan-containers").start()

    # The immutable-path reading for GET /metrics (metrics.py). Its own thread: `docker diff` can take
    # longer than Prometheus waits for a scrape, so a scrape only reads the last reading.
    if cp.metrics.broker is not None:
        threading.Thread(target=immutable_changes_loop, args=(cp.metrics,), daemon=True,
                         name="immutable-changes").start()

    # The GPU chat service's liveness, for GET /lease and /metrics. Its own thread: a probe of a
    # loading or evicted engine waits out its timeout and must never delay the lease clock.
    if cp.chat_probe.configured:
        threading.Thread(target=cp.chat_probe.run_forever, daemon=True, name="chat-probe").start()

    # The operator's endpoint probes (the source's `probes:`), for /metrics. Their own thread: a dead
    # endpoint waits out its timeout and must never delay a scrape or the lease clock.
    threading.Thread(target=cp.endpoint_probes.run_forever, daemon=True, name="endpoint-probes").start()

    # An idle ComfyUI holding a lot of RAM is restarted between leases (ordo/control/comfyui_reclaim.py).
    # Its own thread: docker stats and the restart must never delay the lease clock.
    def _comfyui_reclaim_loop() -> None:
        while True:
            time.sleep(COMFYUI_RECLAIM_SECONDS)
            try:
                line = cp.comfyui_reclaim.sweep()
                if line:
                    print(f"[comfyui-reclaim] {line}", flush=True)
            except Exception as e:  # noqa: BLE001 - the control plane must survive a sweep hiccup
                print(f"[comfyui-reclaim] sweep error: {e}", flush=True)

    if cp.comfyui_reclaim is not None:
        threading.Thread(target=_comfyui_reclaim_loop, daemon=True, name="comfyui-reclaim").start()

    # The agent's Docker socket (ordo/control/docker_guard.py), at the path the render sets.
    guard_socket = os.environ.get("DOCKER_GUARD_SOCKET", "").strip()
    if guard_socket:
        from .docker_guard import DockerGuard
        from .managed import gpu_refusal

        DockerGuard(project=args.project,
                    code_folder=os.environ.get("DOCKER_GUARD_CODE_FOLDER", "").strip(),
                    running_leases=lambda: sched.running_ids,
                    gpu_refusal=lambda raw: gpu_refusal(raw, cp._leased_gpu_uuid(), gpu_indexes()),
                    audit=cp.auditor.sink).start(Path(guard_socket))

    try:
        # A file under /run/secrets (OPS_CONTROLLER_TOKEN_FILE, the rendered delivery), else the env var.
        token = read_secret("OPS_CONTROLLER_TOKEN")
    except SecretFileError as e:
        print(f"ops-controller: {e}; refusing to serve", file=sys.stderr, flush=True)
        return 2
    if not token:
        print("ops-controller: OPS_CONTROLLER_TOKEN is not set; refusing to serve an unauthenticated "
              "control plane (it is provisioned in the secret store)", file=sys.stderr, flush=True)
        return 2
    print(f"ops-controller on {args.host}:{args.port} (project={args.project}, "
          f"{sched.total_vram_gb:.0f}GB GPU) — Ctrl-C to stop")
    # Hermes' scoped token (ordo/control/principals.py). Optional: a store without the key
    # materializes an empty file, and an empty token matches nothing.
    hermes = principals.hermes(lambda: read_secret("OPS_CONTROLLER_TOKEN_HERMES"))
    print(f"ops-controller: hermes principal {'active' if hermes.token.current() else 'off (no token)'}",
          flush=True)
    # Re-read on every request, so a rotated token file takes effect without a restart.
    cp.serve(lambda: read_secret("OPS_CONTROLLER_TOKEN"), host=args.host, port=args.port, scoped=[hermes])
    return 0
