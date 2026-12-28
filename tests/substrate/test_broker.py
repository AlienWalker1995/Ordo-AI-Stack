"""Broker reconciles scheduler decisions into container start/stop; Docker backend is scoped."""
import subprocess
import threading

import pytest

from ordo.control.broker import Broker, DockerBackend, MockBackend
from ordo.control.scheduler import Job, Scheduler
from ordo.render import stack


def _broker(vram=32):
    return Broker(Scheduler(vram), MockBackend())


def test_starts_admitted_job():
    b = _broker()
    b.request(Job("media", 20, "media"))
    assert b.backend.started == ["media"]


def test_co_run_starts_both():
    b = _broker()
    b.request(Job("media", 20, "media"))
    b.request(Job("chat", 4, "chat"))
    assert b.backend.started == ["media", "chat"]     # chat slips beside media


def test_queue_then_start_on_completion():
    b = _broker()
    b.request(Job("m1", 20, "media"))
    b.request(Job("m2", 20, "media"))
    assert b.backend.started == ["m1"]                # m2 didn't fit → not started
    b.complete("m1")
    assert "m1" in b.backend.stopped
    assert b.backend.started == ["m1", "m2"]          # completing m1 admits m2


def test_evicted_idle_model_is_stopped():
    s = Scheduler(32)
    s.cache_idle("old_model", 24)                     # free = 8; chat needs 12 → must evict
    b = Broker(s, MockBackend())
    b.request(Job("chat", 12, "chat"))
    assert "old_model" in b.backend.stopped
    assert "chat" in b.backend.started


def test_docker_backend_scopes_to_its_project_via_compose_service_name():
    d = DockerBackend(project="ordo")
    # a bare compose service name passes through — the container is resolved by the compose-project
    # LABEL filter (in _resolve), which structurally can only match containers in this project.
    assert d._guard("inference-engine-gpu") == "inference-engine-gpu"
    assert d._guard("codebase-memory-ui") == "codebase-memory-ui"        # dashes in a service name are fine
    # a fully-qualified container name for THIS project is normalized back to the bare service
    # (strips the project prefix AND the -N replica suffix) so the label filter matches exactly.
    assert d._guard("ordo-inference-engine-gpu-1") == "inference-engine-gpu"
    assert d._guard("ordo-agent") == "agent"
    # anything shaped like a raw path / not a bare service name is refused (belt-and-braces)
    import pytest
    # ... and so is a name `docker compose` would read as an option.
    for bad in ("../etc", "a/b", " spaced ", "", "--remove-orphans", "-h", "ordo---force"):
        with pytest.raises(ValueError):
            d._guard(bad)


# ── media-lease: the broker STOPS the resident for the lease and RESTARTS it on completion ───────

def _broker_with_resident(total=32, resident_gb=25):
    s = Scheduler(total)
    s.cache_idle("inference-engine-gpu", resident_gb)
    return Broker(s, MockBackend())


def test_media_lease_stops_resident_then_restarts_it_on_completion():
    b = _broker_with_resident()
    b.request(Job("render", 18, "media"))                 # evicts inference-engine-gpu -> stop; starts render
    assert "inference-engine-gpu" in b.backend.stopped
    assert "render" in b.backend.started
    b.backend.started.clear()                            # focus on what completion does
    b.complete("render")                                   # media done -> restore the resident
    assert "render" in b.backend.stopped                   # the job container is stopped
    assert b.backend.started == ["inference-engine-gpu"]             # resident RESTARTED by the broker


def test_no_resident_restart_between_back_to_back_renders():
    b = _broker_with_resident()
    b.request(Job("render1", 18, "media"))                # render1 runs (inference-engine-gpu stopped)
    b.request(Job("render2", 18, "media"))                # render2 queued
    b.backend.started.clear()
    b.complete("render1")                                  # render2 admitted — resident NOT restarted
    assert "render2" in b.backend.started
    assert "inference-engine-gpu" not in b.backend.started           # anti-thrash: still down for render2
    b.backend.started.clear()
    b.complete("render2")
    assert b.backend.started == ["inference-engine-gpu"]             # only after the queue fully drains


def test_sweep_leases_restarts_resident_for_a_stranded_job():
    s = Scheduler(32)
    s.cache_idle("inference-engine-gpu", 25)
    b = Broker(s, MockBackend())
    b.request(Job("render", 18, "media", est_seconds=30))  # TTL = 60s
    b.backend.started.clear()
    s.tick(70)                                           # past the 60s TTL (serve loop ticks the clock)
    swept = b.sweep_leases()
    assert swept == ["render"]
    assert "render" in b.backend.stopped                   # stranded job's container stopped
    assert b.backend.started == ["inference-engine-gpu"]             # resident self-healed back up


def test_sweep_is_noop_when_no_lease_expired():
    b = _broker_with_resident()
    b.request(Job("render", 18, "media", est_seconds=600))
    b.backend.started.clear()
    b.backend.stopped.clear()
    b.scheduler.tick(5)
    assert b.sweep_leases() == []
    assert b.backend.started == [] and b.backend.stopped == []


class _ResolvingBackend(MockBackend):
    """Mimics DockerBackend: start/stop are a NO-OP for a name that isn't a known container (an
    abstract lease job), and act only on names that resolve. This locks in the live-caught defect:
    an external media lease (`lease-test`) has no container of its own, so the broker must NOT try
    (and fail) to `docker start/stop` it — only the real resident (`inference-engine-gpu`) is a container."""
    def __init__(self, real_containers: set[str]):
        super().__init__()
        self._real = real_containers

    def start(self, name: str) -> None:
        if name in self._real:
            super().start(name)

    def stop(self, name: str) -> None:
        if name in self._real:
            super().stop(name)


def test_abstract_lease_job_never_touched_only_resident_is():
    # the exact live scenario: a media LEASE reserves VRAM (evicting the resident) but owns no
    # container; only the resident is stopped/started by the broker.
    s = Scheduler(32)
    s.cache_idle("inference-engine-gpu", 25)
    b = Broker(s, _ResolvingBackend(real_containers={"inference-engine-gpu"}))
    b.request(Job("lease-test", 18, "media"))            # evicts inference-engine-gpu; lease-test has no container
    assert b.backend.stopped == ["inference-engine-gpu"]             # resident stopped — NOT lease-test
    assert b.backend.started == []                        # abstract lease started nothing
    b.complete("lease-test")                              # release the lease
    assert b.backend.started == ["inference-engine-gpu"]             # resident restarted; lease-test never touched
    assert "lease-test" not in b.backend.stopped and "lease-test" not in b.backend.started


def test_broker_heartbeat_passes_through_without_reconcile():
    sched = Scheduler(32)
    backend = MockBackend()
    b = Broker(sched, backend)
    b.request(Job("train", 30, "training"))
    started_before = list(backend.started)
    stopped_before = list(backend.stopped)
    assert b.heartbeat("train") is True
    assert b.heartbeat("ghost") is False
    # a heartbeat never starts or stops anything — it only moves a deadline
    assert backend.started == started_before
    assert backend.stopped == stopped_before


def test_broker_records_lease_history_lifecycle(tmp_path):
    from ordo.control.lease_history import LeaseHistory
    hist = LeaseHistory(tmp_path / "h.jsonl", now_fn=lambda: 42.0)
    sched = Scheduler(32)
    sched.cache_idle("inference-engine-gpu", 25)
    b = Broker(sched, MockBackend(), history=hist)
    b.request(Job("train", 30, "training"))     # evicts resident, admits, starts
    b.complete("train")
    b.request(Job("huge", 99, "media"))          # can never fit -> rejected
    outcomes = {r["id"]: r["outcome"] for r in hist.tail()}
    assert outcomes == {"train": "completed", "huge": "rejected"}
    train = next(r for r in hist.tail() if r["id"] == "train")
    assert train["started"] is not None and train["kind"] == "training"
    assert train["evicted"] == ["inference-engine-gpu"]      # the record says what the lease displaced


def test_lease_history_records_a_resident_still_out_from_an_earlier_lease(tmp_path):
    # Back-to-back leases: the second one starts while the resident is still away (the broker
    # does not restore into a queue), so its record names the resident too.
    from ordo.control.lease_history import LeaseHistory
    hist = LeaseHistory(tmp_path / "h.jsonl", now_fn=lambda: 42.0)
    sched = Scheduler(32)
    sched.cache_idle("inference-engine-gpu", 25)
    b = Broker(sched, MockBackend(), history=hist)
    b.request(Job("m1", 30, "media"))
    b.request(Job("m2", 30, "media"))            # queued behind m1
    b.complete("m1")                             # admits m2; the resident stays out
    b.complete("m2")                             # queue drained: the resident comes back
    records = {r["id"]: r for r in hist.tail()}
    assert records["m1"]["evicted"] == ["inference-engine-gpu"]
    assert records["m2"]["evicted"] == ["inference-engine-gpu"]
    b.request(Job("small", 4, "media"))          # fits beside the restored resident
    b.complete("small")
    assert next(r for r in hist.tail() if r["id"] == "small")["evicted"] == []


def test_broker_records_swept_lease(tmp_path):
    from ordo.control.lease_history import LeaseHistory
    hist = LeaseHistory(tmp_path / "h.jsonl", now_fn=lambda: 42.0)
    sched = Scheduler(32)
    b = Broker(sched, MockBackend(), history=hist)
    b.request(Job("crashy", 30, "training"))
    sched.tick(4000)                             # blow past every TTL
    assert b.sweep_leases() == ["crashy"]
    assert hist.tail()[0]["outcome"] == "swept"


def test_service_rows_carry_docker_status_so_exit_codes_and_uptime_survive():
    """The dashboard tells a finished one-shot job ("Exited (0)") from a crash ("Exited (1)") and
    shows uptime ("Up 3 hours"), and both live only in docker's Status text."""
    from ordo.control.broker import DockerBackend

    row = DockerBackend._service_row(
        {"service": "evals", "name": "ordo-evals-1", "state": "exited", "status": "Exited (0) 2 hours ago"}
    )
    assert row == {"id": "evals", "name": "ordo-evals-1", "state": "exited", "health": None,
                   "status": "Exited (0) 2 hours ago"}
    healthy = DockerBackend._service_row(
        {"service": "qdrant", "name": "ordo-qdrant-1", "state": "running", "status": "Up 3 hours (healthy)"}
    )
    assert healthy["health"] == "healthy" and healthy["status"] == "Up 3 hours (healthy)"


def test_an_evicted_resident_started_from_outside_is_stopped_again():
    # A whole-stack `docker compose up -d` during a render starts every stopped service, the
    # evicted resident included; the scheduler still believes it is off the card. Two tenants on
    # one GPU is how the host crashed (2026-08-08), so the broker puts it back down.
    b = Broker(Scheduler(32), MockBackend({"services": {"inference-engine-gpu": {"image": "llama"}}}))
    b.scheduler.cache_idle("inference-engine-gpu", 25)
    b.request(Job("render", 20, "media"))
    assert "inference-engine-gpu" in b.scheduler.evicted_residents
    b.backend.start("inference-engine-gpu")                      # the whole-stack `up -d` from outside
    b.backend.stopped.clear()
    assert b.enforce_evictions() == ["inference-engine-gpu"]
    assert b.backend.stopped == ["inference-engine-gpu"]


def test_nothing_is_stopped_when_no_resident_is_evicted():
    b = _broker()
    b.scheduler.cache_idle("inference-engine-gpu", 25)
    assert b.enforce_evictions() == []
    assert b.backend.stopped == []


# --- stops_while_running: a service that may not share the host with another --------------------------

def _exclusive_stack():
    """The smart engine, which keeps the CPU fallback down while it runs, and the fallback itself."""
    doc = {"services": {
        "inference-engine-smart": {"image": "ninfer",
                                   "labels": {stack.ON_DEMAND_LABEL: "true",
                                              stack.STOPS_WHILE_RUNNING_LABEL: "inference-engine-cpu"}},
        "inference-engine-cpu": {"image": "llama"},
    }}
    backend = MockBackend(doc)
    backend.stop("inference-engine-smart")         # standby: the constructor's `up --all` started it
    backend.stopped.clear()
    return Broker(Scheduler(32), backend)


def _states(b):
    return {row["id"]: row["state"] for row in b.backend.list_services()["services"]}


def test_starting_the_service_stops_the_one_it_excludes_first():
    b = _exclusive_stack()
    b._start_service("inference-engine-smart")
    assert b.backend.stopped == ["inference-engine-cpu"]
    assert b.backend.compose_up_calls == ["inference-engine-smart"]
    assert _states(b) == {"inference-engine-smart": "running", "inference-engine-cpu": "exited"}


def test_the_guard_stops_an_excluded_service_started_from_outside_and_starts_it_once_the_owner_is_down():
    b = _exclusive_stack()
    assert b.enforce_stops_while_running() == []                 # owner down, fallback up: as it should be
    b._start_service("inference-engine-smart")
    b.backend.start("inference-engine-cpu")                      # a whole-stack `up -d` from outside
    assert b.enforce_stops_while_running() == ["inference-engine-cpu"]
    assert _states(b)["inference-engine-cpu"] == "exited"
    b.backend.stop("inference-engine-smart")                     # the swap back, an eviction or a crash
    assert b.enforce_stops_while_running() == ["inference-engine-cpu"]
    assert _states(b)["inference-engine-cpu"] == "running"


def test_the_guard_waits_while_a_start_is_in_progress():
    b = _exclusive_stack()
    b.backend.stop("inference-engine-cpu")
    with b._exclusive_start_lock:                                # between the fallback's stop and the owner's start
        assert b.enforce_stops_while_running() == []
    assert _states(b)["inference-engine-cpu"] == "exited"


# --- on-demand services: brought up by their own lease, never by the stack -----------------------------

SMART = "inference-engine-smart"


def _broker_with_on_demand_engine():
    doc = {"services": {
        "inference-engine-gpu": {"image": "ordo/ninfer"},
        SMART: {"image": "ordo/ninfer-all", "restart": "no", "profiles": ["smart-chat"],
                "labels": {"ordo.on-demand": "true"}},
    }}
    backend = MockBackend(doc)
    # The real stack never creates it: no `up` starts a profiled, restart-"no" service.
    backend.project_containers.pop(SMART)
    scheduler = Scheduler(31.8)
    scheduler.cache_idle("inference-engine-gpu", 30.8)
    return Broker(scheduler, backend)


def test_an_on_demand_service_is_brought_up_when_its_lease_is_admitted():
    b = _broker_with_on_demand_engine()
    b.request(Job(SMART, 31.8, "chat"))
    assert "inference-engine-gpu" in b.backend.stopped         # the resident gives up the card first
    assert b.backend.compose_up_calls == [SMART]              # created through compose: it had no container
    assert SMART in b.backend.project_containers


def test_an_on_demand_service_is_stopped_and_the_resident_restored_when_its_lease_ends():
    b = _broker_with_on_demand_engine()
    b.request(Job(SMART, 31.8, "chat"))
    b.backend.started.clear()
    b.complete(SMART)
    assert SMART in b.backend.stopped
    assert b.backend.started == ["inference-engine-gpu"]


def test_a_plain_job_is_still_started_not_brought_up():
    b = _broker_with_on_demand_engine()
    b.request(Job("render", 31.8, "media"))
    assert b.backend.compose_up_calls == [] and "render" in b.backend.started


# --- residents that share a slot: the fast and the smart chat model ------------------------------------

FAST = "inference-engine-gpu"


def _broker_with_two_chat_models():
    b = _broker_with_on_demand_engine()
    b.scheduler.register_standby(SMART, 29.3)
    return b


def test_swapping_residents_stops_one_and_brings_up_the_other_without_a_lease():
    b = _broker_with_two_chat_models()
    assert b.swap_residents(SMART, FAST) == "swapped"
    assert b.backend.stopped == [FAST]
    assert b.backend.compose_up_calls == [SMART]              # on demand: created through compose
    status = b.scheduler.status()
    assert status["leased"] is False and status["running"] == [] and status["evicted_residents"] == {}
    assert b.swap_residents(FAST, SMART) == "swapped"
    assert b.backend.stopped == [FAST, SMART] and b.backend.started[-1] == FAST


def test_a_swap_that_changes_nothing_touches_no_container():
    b = _broker_with_two_chat_models()
    assert b.swap_residents(FAST, SMART) == "already"
    assert b.backend.stopped == [] and b.backend.started == [] and b.backend.compose_up_calls == []


def test_an_evicted_resident_is_reported_as_stopping_until_its_stop_is_confirmed():
    """The job is marked running before `docker stop` of the resident returns. The gate reads
    `stopping_residents` and does not forward work while a resident may still be on the card."""
    b = _broker_with_two_chat_models()
    seen_during_the_stop = []
    real_stop = b.backend.stop

    def failing_stop(service):
        seen_during_the_stop.append(b.scheduler.status()["stopping_residents"])
        raise RuntimeError("docker is not answering")

    b.backend.stop = failing_stop
    try:
        b.request(Job("gate-comfyui", 31.8, "media"))
    except RuntimeError:
        pass
    assert seen_during_the_stop == [[FAST]]
    status = b.scheduler.status()
    assert [job["id"] for job in status["running"]] == ["gate-comfyui"]
    assert status["stopping_residents"] == [FAST]             # the stop failed: it may still be loaded

    b.backend.stop = real_stop
    b.backend.list_services = lambda: {"services": [{"id": FAST, "state": "running"}]}
    assert b.enforce_evictions() == [FAST]                    # the guard stops it,
    assert b.scheduler.status()["stopping_residents"] == []   # and that confirms it


def test_a_stop_that_returns_confirms_the_eviction():
    b = _broker_with_two_chat_models()
    b.request(Job("gate-comfyui", 31.8, "media"))
    assert b.backend.stopped == [FAST] and b.scheduler.status()["stopping_residents"] == []


def test_a_swap_whose_start_failed_is_finished_by_the_next_ask():
    """The scheduler moves the slot before the container starts. When that start raised, the books
    said "loaded" with the container down, and every later ask answered "already" and started
    nothing: GPU chat stayed on the CPU fallback."""
    b = _broker_with_two_chat_models()
    b.backend.compose_up = lambda service: (_ for _ in ()).throw(RuntimeError("the GPU is still busy"))
    with pytest.raises(RuntimeError):
        b.swap_residents(SMART, FAST)
    ups = []
    b.backend.compose_up = ups.append
    b.backend.list_services = lambda: {"services": []}        # nothing is running
    assert b.swap_residents(SMART, FAST) == "already"
    assert ups == [SMART]


def test_a_transition_is_saved_before_the_containers_move_and_when_one_fails():
    """A restart of ops-controller during a slow docker stop, or after a failed one, must find the
    lease in the state file, or it comes back believing the evicted resident is loaded."""
    b = _broker_with_two_chat_models()
    saved = []
    b._persist = lambda: saved.append(dict(b.scheduler.status()["evicted_residents"]))
    saved_before_the_stop = []

    def failing_stop(service):
        saved_before_the_stop.extend(saved)
        raise RuntimeError("docker is not answering")

    b.backend.stop = failing_stop
    with pytest.raises(RuntimeError):
        b.request(Job("gate-comfyui", 31.8, "media"))
    assert saved_before_the_stop and FAST in saved_before_the_stop[-1]   # before docker was asked
    assert len(saved) > len(saved_before_the_stop) and FAST in saved[-1]  # and again after it failed


def test_a_restore_is_saved_before_the_resident_starts():
    b = _broker_with_two_chat_models()
    b.request(Job("gate-comfyui", 31.8, "media"))
    saved = []
    b._persist = lambda: saved.append(dict(b.scheduler.status()["evicted_residents"]))
    saved_before_the_start = []
    b.backend.compose_up = lambda service: saved_before_the_start.extend(saved)
    b.backend.start = lambda service: saved_before_the_start.extend(saved)
    b.complete("gate-comfyui")
    assert saved_before_the_start and saved_before_the_start[-1] == {}


def test_a_render_restores_the_smart_model_when_it_had_the_slot():
    b = _broker_with_two_chat_models()
    b.swap_residents(SMART, FAST)
    b.backend.compose_up_calls.clear()
    b.request(Job("gate-comfyui", 31.8, "media"))
    assert b.backend.stopped[-1] == SMART
    b.complete("gate-comfyui")
    assert b.backend.compose_up_calls == [SMART]              # restored the way it is started
    assert FAST not in b.backend.started


def test_a_swap_during_a_render_starts_nothing_until_the_render_ends():
    b = _broker_with_two_chat_models()
    b.request(Job("gate-comfyui", 31.8, "media"))
    assert b.swap_residents(SMART, FAST) == "deferred"
    assert b.backend.compose_up_calls == []
    b.complete("gate-comfyui")
    assert b.backend.compose_up_calls == [SMART]


def test_giving_the_slot_back_for_queued_work_starts_the_work_and_not_the_other_model():
    b = _broker_with_two_chat_models()
    b.swap_residents(SMART, FAST)
    b.hold_resident(SMART, 30)
    b.request(Job("gate-comfyui", 31.8, "media"))            # waits: the smart model is answering
    b.backend.started.clear()
    assert b.swap_residents(FAST, SMART) == "deferred"
    assert b.backend.stopped[-1] == SMART
    assert b.backend.started == ["gate-comfyui"]              # the render, and no chat model
    b.complete("gate-comfyui")
    assert b.backend.started[-1] == FAST


def test_a_swap_waits_for_an_operation_in_progress():
    b = _broker_with_two_chat_models()
    held = threading.Thread(target=b.operation_lock.acquire)
    held.start()
    held.join()
    assert b.swap_residents(SMART, FAST) == "busy"            # a recreate has the containers: ask again
    assert b.scheduler.standby_residents == {SMART: 29.3}


def test_a_standby_resident_started_from_outside_is_stopped():
    """A whole-stack `docker compose up -d` starts every stopped service, the standby chat model
    included: two chat models on one card."""
    b = _broker_with_two_chat_models()
    b.swap_residents(SMART, FAST)
    b.backend.stopped.clear()
    b.backend.list_services = lambda: {"services": [{"id": FAST, "state": "running"},
                                                    {"id": SMART, "state": "running"}]}
    assert b.enforce_evictions() == [FAST]
    assert b.backend.stopped == [FAST]


def test_a_held_resident_keeps_a_render_waiting():
    b = _broker_with_two_chat_models()
    b.swap_residents(SMART, FAST)
    assert b.hold_resident(SMART, 30) is True
    b.request(Job("gate-comfyui", 31.8, "media"))
    assert b.scheduler.queued_ids == ["gate-comfyui"] and SMART not in b.backend.stopped


@pytest.fixture
def docker_that_fails(monkeypatch):
    """Every docker call answers with an error, as a busy or restarting engine does."""
    def run(argv, check=False, **_):
        answered = subprocess.CompletedProcess(argv, 1, stdout="", stderr="the engine is busy")
        if check:
            answered.check_returncode()
        return answered
    monkeypatch.setattr("ordo.control.broker.subprocess.run", run)
    return DockerBackend(project="ordo")


@pytest.mark.parametrize("call", [
    lambda backend: backend.stop("inference-engine-gpu"),
    lambda backend: backend.list_services(),
    lambda backend: backend.list_containers(),
])
def test_a_failed_docker_lookup_is_an_error_and_not_an_empty_answer(docker_that_fails, call):
    with pytest.raises(subprocess.CalledProcessError, match="the engine is busy"):   # says why
        call(docker_that_fails)


def test_a_failed_listing_never_confirms_that_an_evicted_model_stopped(docker_that_fails):
    sched = Scheduler(32)
    sched.cache_idle("inference-engine-gpu", 28)
    broker = Broker(sched, MockBackend())
    broker.request(Job(id="render", vram_gb=30))
    confirmed = []
    sched.confirm_stopped = confirmed.append
    broker.backend = docker_that_fails
    with pytest.raises(subprocess.CalledProcessError):
        broker.enforce_evictions()
    assert confirmed == []


def test_a_failed_stop_in_the_sweep_still_stops_and_records_the_other_expired_leases(tmp_path):
    from ordo.control.lease_history import LeaseHistory

    class FirstStopFails(MockBackend):
        def stop(self, service):
            if service == "first":
                raise subprocess.CalledProcessError(1, ["docker", "ps"], stderr="the engine is busy")
            super().stop(service)

    hist = LeaseHistory(tmp_path / "h.jsonl", now_fn=lambda: 42.0)
    sched = Scheduler(32)
    b = Broker(sched, FirstStopFails(), history=hist)
    b.request(Job("first", 10, "media"))
    b.request(Job("second", 10, "media"))
    sched.tick(4000)
    assert sorted(b.sweep_leases()) == ["first", "second"]
    assert "second" in b.backend.stopped
    assert sorted(r["id"] for r in hist.tail() if r["outcome"] == "swept") == ["first", "second"]


def _docker_busy(service):
    raise subprocess.CalledProcessError(1, ["docker", "stop", service], stderr="the engine is busy")


def test_a_job_admitted_while_an_eviction_stop_failed_starts_once_the_stop_is_confirmed():
    """The resident may still be on the card, so the job's container waits; it must not wait forever."""
    b = _broker_with_two_chat_models()
    real_stop, b.backend.stop = b.backend.stop, _docker_busy
    b.request(Job("render", 31.8, "media"))
    assert "render" not in b.backend.started
    b.backend.stop = real_stop
    b.sweep_leases()
    assert "render" not in b.backend.started                  # not confirmed stopped yet
    b.backend.list_services = lambda: {"services": [{"id": FAST, "state": "running"}]}
    b.enforce_evictions()                                      # the guard stops it and confirms
    b.sweep_leases()
    assert "render" in b.backend.started


def test_a_swept_lease_whose_stop_failed_holds_the_card_until_the_stop_works():
    """A restore beside a container that may still run is two tenants on one card."""
    s = Scheduler(32)
    s.cache_idle("inference-engine-gpu", 25)
    b = Broker(s, MockBackend())
    b.request(Job("render", 18, "media", est_seconds=30))
    b.backend.started.clear()
    real_stop, b.backend.stop = b.backend.stop, _docker_busy
    s.tick(70)
    assert b.sweep_leases() == ["render"]
    b.request(Job("next", 18, "media"))                       # any reconcile, not only the sweep's
    b.sweep_leases()
    assert b.backend.started == []                            # nothing restored or started beside it
    b.scheduler.register_standby("inference-engine-smart", 25)
    assert b.swap_residents("inference-engine-smart", "inference-engine-gpu") == "busy"   # nor swapped in
    b.backend.stop = real_stop
    b.sweep_leases()                                          # the stop is tried again, and works
    assert "render" in b.backend.stopped and b.backend.started


@pytest.mark.parametrize("end", ["complete", "expire"])
def test_the_agents_containers_of_a_lease_stop_before_the_model_comes_back(end):
    order = []

    class Ordered(MockBackend):
        docker_answers = False

        def stop_ended_lease_containers(self, running):
            if not self.docker_answers:
                raise RuntimeError("docker did not answer")
            order.append(f"stop the containers of every lease but {running}")

        def start(self, service):
            order.append(f"start {service}")

    sched, backend = Scheduler(32), Ordered()
    broker = Broker(sched, backend)
    sched.cache_idle("inference-engine-gpu", 28)
    backend.docker_answers = True
    broker.request(Job(id="render", vram_gb=30, est_seconds=1))
    order.clear()
    backend.docker_answers = False
    with pytest.raises(RuntimeError):
        if end == "complete":
            broker.complete("render")
        else:
            sched.tick(10_000_000)
            broker.sweep_leases()
    assert order == []   # still on the card, so the model stays down
    backend.docker_answers = True
    broker.sweep_leases()   # the timer's next tick
    assert order == ["stop the containers of every lease but []", "start inference-engine-gpu"]


def test_a_failed_stray_stop_still_stops_the_other_strays_and_is_not_confirmed():
    """Docker cannot stop "a" when it is evicted, nor on the guard's next tick; "b" was started again
    from outside meanwhile."""
    s = Scheduler(64)
    s.cache_idle("a", 20)
    s.cache_idle("b", 20)
    b = Broker(s, MockBackend())
    real_stop = b.backend.stop

    def a_fails(service):
        if service == "a":
            _docker_busy(service)
        real_stop(service)

    b.backend.stop = a_fails
    b.request(Job("render", 64, "media"))                      # evicts both; the stop of "a" fails
    assert b.scheduler.status()["stopping_residents"] == ["a"]
    b.backend.stopped.clear()
    b.backend.list_services = lambda: {"services": [{"id": "a", "state": "running"}, {"id": "b", "state": "running"}]}
    assert b.enforce_evictions() == ["a", "b"]
    assert b.backend.stopped == ["b"]                           # the other stray is still stopped
    assert b.scheduler.status()["stopping_residents"] == ["a"]  # and "a" is not confirmed
