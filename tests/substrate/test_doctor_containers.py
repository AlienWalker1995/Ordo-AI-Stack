"""`ordo doctor` judges every container: unhealthy, restarting, dead, crashed or stopped services fail it.

Before this, doctor (and so every `ordo apply`, which ends with it) reported a clean stack while couchdb,
livesync-bridge and both Langfuse services were unhealthy (2026-10-30)."""
from __future__ import annotations

from ordo.host import bringup, doctor

RENDERED = frozenset({"couchdb", "caddy", "model-gateway-keys"})


def _row(service, state="running", health="healthy", exit_code=0, restart_policy="unless-stopped", oneoff=False):
    return {"service": service, "state": state, "health": health, "exit_code": exit_code,
            "restart_policy": restart_policy, "oneoff": oneoff}


def test_a_healthy_stack_has_no_problems():
    assert doctor.container_problems([_row("couchdb"), _row("caddy", health=None)]) == []


def test_every_failure_shape_is_a_problem():
    rows = [_row("couchdb", health="unhealthy"), _row("rag-ingestion", state="restarting", health=None),
            _row("searxng", state="exited", health=None, exit_code=137),
            _row("qdrant", state="exited", health=None, exit_code=0),
            _row("broken", state="dead", health=None)]
    assert doctor.container_problems(rows) == [
        "broken is dead", "couchdb is unhealthy", "qdrant is stopped",
        "rag-ingestion is restarting", "searxng exited with code 137"]


def test_finished_one_shots_and_one_off_runs_are_not_problems():
    rows = [_row("model-gateway-keys", state="exited", health=None, restart_policy="on-failure"),
            _row("evals", state="exited", health=None, exit_code=1, oneoff=True)]
    assert doctor.container_problems(rows) == []


def test_a_one_shot_that_failed_is_a_problem():
    rows = [_row("model-gateway-keys", state="exited", health=None, exit_code=1, restart_policy="on-failure")]
    assert doctor.container_problems(rows) == ["model-gateway-keys exited with code 1"]


def test_the_check_waits_for_starting_healthchecks_then_judges_them():
    reads = iter([[_row("couchdb", health="starting")], [_row("couchdb", health="starting")],
                  [_row("couchdb", health="healthy")]])
    clock = iter(range(0, 1000, 10))
    slept = []
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: next(reads), sleep=slept.append,
                                             clock=lambda: float(next(clock)))
    assert ok and line.startswith("containers: 1 running")
    assert len(slept) == 2


def test_a_healthcheck_still_starting_after_the_wait_fails():
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, settle_seconds=0,
                                             read=lambda p: [_row("couchdb", health="starting")],
                                             sleep=lambda s: None)
    assert not ok and "couchdb is still starting" in line


def test_unreadable_docker_fails_the_check():
    def broken(project):
        raise doctor.ContainerUnreadable("docker ps: daemon down")
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=broken)
    assert not ok and "cannot read them" in line


def test_a_stopped_container_the_render_no_longer_defines_is_listed_not_judged():
    """A removed plugin's containers are stopped, not deleted, and keep the health status they had when
    they stopped. Judging them failed the deploy after codebase-memory was removed (2026-11-08)."""
    rows = [_row("couchdb"),
            _row("codebase-memory-ui", state="exited", health="unhealthy"),
            _row("mcp-codebase-memory", state="exited", health="unhealthy", exit_code=143)]
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: rows)
    assert ok, line
    assert line == ("containers: 1 running, none unhealthy, restarting or failed; stopped, no longer "
                    "rendered: codebase-memory-ui, mcp-codebase-memory (`docker rm` them to clear)")


def test_a_running_container_the_render_no_longer_defines_is_still_judged():
    rows = [_row("couchdb"), _row("codebase-memory-ui", health="unhealthy")]
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: rows)
    assert not ok and "codebase-memory-ui is unhealthy" in line


def test_a_rendered_service_that_stopped_is_still_a_problem():
    rows = [_row("couchdb", state="exited", health="unhealthy", exit_code=1)]
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: rows)
    assert not ok and "couchdb is unhealthy" in line


def test_a_stopped_leftover_frozen_at_starting_does_not_hold_the_settle_window():
    """A removed plugin's container stopped mid-start keeps its health status frozen at 'starting'
    (Docker persists the last health state until it starts again). It is not judged, and it must not
    hold the whole settle window open on every doctor run (2026-11-08 review)."""
    rows = [_row("couchdb"), _row("codebase-memory-ui", state="exited", health="starting")]
    slept = []
    ticks = iter(range(0, 10_000, 10))
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: rows,
                                             sleep=slept.append, clock=lambda: float(next(ticks)))
    assert ok, line
    assert len(slept) == 0
    assert "stopped, no longer rendered: codebase-memory-ui" in line


def test_a_restarting_leftover_is_judged_not_listed_as_stopped():
    """A leftover in 'restarting' state is an anomaly, not a benign stopped leftover: it is judged and
    reported as a problem instead of landing in the 'stopped, no longer rendered' list."""
    rows = [_row("couchdb"), _row("codebase-memory-ui", state="restarting", health=None)]
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: rows)
    assert not ok, line
    assert "codebase-memory-ui is restarting" in line
    assert "stopped, no longer rendered" not in line


def test_a_dead_leftover_is_judged_not_listed_as_stopped():
    rows = [_row("couchdb"), _row("codebase-memory-ui", state="dead", health=None)]
    ok, line = doctor.container_health_check("ordo", rendered_services=RENDERED, read=lambda p: rows)
    assert not ok, line
    assert "codebase-memory-ui is dead" in line
    assert "stopped, no longer rendered" not in line


def test_a_resident_the_scheduler_took_off_the_card_is_listed_not_judged():
    """The fast chat engine is stopped while the smart one has its slot (and during a render), and keeps
    the health status it had when it stopped. Judging it failed `ordo apply` whenever the smart model
    was loaded (2026-12-20)."""
    rendered = RENDERED | {"inference-engine-gpu", "inference-engine-smart"}
    rows = [_row("couchdb"), _row("inference-engine-smart"),
            _row("inference-engine-gpu", state="exited", health="unhealthy")]
    ok, line = doctor.container_health_check("ordo", rendered_services=rendered, read=lambda p: rows,
                                             read_off_the_card=lambda p: frozenset({"inference-engine-gpu"}))
    assert ok, line
    assert line == ("containers: 2 running, none unhealthy, restarting or failed; off the GPU by the "
                    "scheduler: inference-engine-gpu")


def test_a_resident_killed_by_its_stop_is_listed_not_judged():
    """The smart chat engine is still unloading its weights when the stop's grace period ends, so it
    exits 137 on every swap back to the fast model."""
    rendered = RENDERED | {"inference-engine-smart"}
    rows = [_row("inference-engine-smart", state="exited", health="unhealthy", exit_code=137, restart_policy="no")]
    ok, line = doctor.container_health_check("ordo", rendered_services=rendered, read=lambda p: rows,
                                             read_off_the_card=lambda p: frozenset({"inference-engine-smart"}))
    assert ok, line


def test_an_engine_that_crashed_while_it_had_the_card_is_still_a_problem():
    rendered = RENDERED | {"inference-engine-gpu"}
    rows = [_row("inference-engine-gpu", state="exited", health="unhealthy", exit_code=139)]
    ok, line = doctor.container_health_check("ordo", rendered_services=rendered, read=lambda p: rows,
                                             read_off_the_card=lambda p: frozenset({"inference-engine-smart"}))
    assert not ok and "inference-engine-gpu" in line


def test_a_resident_off_the_card_that_is_running_is_still_judged():
    rendered = RENDERED | {"inference-engine-gpu"}
    rows = [_row("inference-engine-gpu", health="unhealthy")]
    ok, line = doctor.container_health_check("ordo", rendered_services=rendered, read=lambda p: rows,
                                             read_off_the_card=lambda p: frozenset({"inference-engine-gpu"}))
    assert not ok and "inference-engine-gpu is unhealthy" in line


def test_the_residents_off_the_card_are_the_evicted_and_the_standby_ones():
    gpu = {"evicted_residents": {"inference-engine-gpu": 30.8}, "standby_residents": {"inference-engine-smart": 29.3}}
    assert doctor.residents_off_the_card("ordo", read=lambda p: gpu) == {"inference-engine-gpu", "inference-engine-smart"}


def test_no_resident_is_excused_when_the_scheduler_cannot_be_read():
    def unreadable(project):
        raise bringup.LeaseUnknown("docker is down")
    assert doctor.residents_off_the_card("ordo", read=unreadable) == frozenset()
    assert doctor.residents_off_the_card("ordo", read=lambda p: None) == frozenset()


def test_the_scheduler_is_read_after_the_containers_settle():
    """A swap to the smart model during the settle wait stopped the fast engine after doctor had read the
    scheduler: the stale read did not excuse it, and the deploy of 2026-12-21 failed on a healthy stack.
    The scheduler moves its books before it stops a container, so reading it last sees every stop."""
    rendered = RENDERED | {"inference-engine-gpu", "inference-engine-smart"}
    reads = iter([[_row("couchdb", health="starting"), _row("inference-engine-gpu")],
                  [_row("couchdb"), _row("inference-engine-smart"),
                   _row("inference-engine-gpu", state="exited", health="healthy")]])
    swapped = []

    def read_containers(project):
        rows = next(reads)
        swapped.append(len(swapped) == 1)      # the swap happened by the second read
        return rows

    def read_off_the_card(project):
        return frozenset({"inference-engine-gpu"}) if swapped[-1:] == [True] else frozenset()

    ok, line = doctor.container_health_check("ordo", rendered_services=rendered, read=read_containers,
                                             read_off_the_card=read_off_the_card,
                                             sleep=lambda s: None, clock=iter(range(0, 1000, 10)).__next__)
    assert ok, line
    assert line.endswith("off the GPU by the scheduler: inference-engine-gpu")


def test_a_service_the_guard_holds_down_while_its_owner_runs_is_listed_not_judged():
    """The CPU fallback is stopped while the smart engine runs (the broker stops it and the serve
    loop's guard keeps it stopped) and keeps the health status it had when it stopped. Judging it
    failed every `ordo apply` made in that state (2026-12-28, review of #592)."""
    rendered = RENDERED | {"inference-engine-smart", "inference-engine-cpu"}
    rows = [_row("couchdb"), _row("inference-engine-smart"),
            _row("inference-engine-cpu", state="exited", health="unhealthy", exit_code=137)]
    ok, line = doctor.container_health_check(
        "ordo", rendered_services=rendered, read=lambda p: rows,
        exclusions={"inference-engine-smart": ["inference-engine-cpu"]})
    assert ok, line
    assert line == ("containers: 2 running, none unhealthy, restarting or failed; stopped while "
                    "its owner runs: inference-engine-cpu")


def test_a_held_down_service_is_judged_when_its_owner_is_not_running():
    """The guard only holds the fallback down while the smart engine runs: with the engine down the
    fallback should be up, and its stopped state is the problem it always was."""
    rendered = RENDERED | {"inference-engine-smart", "inference-engine-cpu"}
    rows = [_row("couchdb"),
            _row("inference-engine-smart", state="exited", health="unhealthy", exit_code=137),
            _row("inference-engine-cpu", state="exited", health=None, exit_code=0)]
    ok, line = doctor.container_health_check(
        "ordo", rendered_services=rendered, read=lambda p: rows,
        exclusions={"inference-engine-smart": ["inference-engine-cpu"]})
    assert not ok and "inference-engine-cpu is stopped" in line


def test_a_held_down_service_that_is_running_is_still_judged():
    """An apply can recreate the fallback beside a running engine for up to one lease tick before the
    guard stops it: while it runs it is judged as usual."""
    rendered = RENDERED | {"inference-engine-smart", "inference-engine-cpu"}
    rows = [_row("inference-engine-smart"), _row("inference-engine-cpu", health="unhealthy")]
    ok, line = doctor.container_health_check(
        "ordo", rendered_services=rendered, read=lambda p: rows,
        exclusions={"inference-engine-smart": ["inference-engine-cpu"]})
    assert not ok and "inference-engine-cpu is unhealthy" in line


def test_doctor_lets_the_containers_settle_before_it_calls_a_service(tmp_path, monkeypatch, capsys):
    """The apply of 2026-12-22 recreated model-gateway, and doctor's Open WebUI check reached it before it
    listened (connection refused), so the deploy failed on a stack that was fine a minute later. The
    container check waits for starting healthchecks, so it runs first; the report keeps its order."""
    from ordo import cli
    calls = []

    def stub(name, line):
        def check(*args, **kwargs):
            calls.append((name, kwargs))
            return True, line
        return check

    monkeypatch.setattr(doctor, "container_health_check", stub("containers", "containers: stubbed"))
    monkeypatch.setattr(doctor, "substrate_check", stub("substrate", "substrate: stubbed"))
    monkeypatch.setattr(doctor, "open_webui_check", stub("open-webui", "open-webui: stubbed"))
    monkeypatch.setattr(doctor, "cpu_fallback_check", stub("cpu-fallback", "cpu-fallback: stubbed"))
    monkeypatch.setattr(doctor, "alerting_check", lambda compose, out_dir: (True, "alerting: stubbed"))
    monkeypatch.setattr(doctor, "secret_access_check", lambda out_dir: (True, "secrets : stubbed"))
    monkeypatch.chdir(tmp_path)   # a fresh checkout: doctor reads the example source

    assert cli.main(["doctor"]) == 0
    assert calls[0][0] == "containers"
    # cmd_doctor wires the render's stops_while_running mapping into the container check, so the
    # stopped CPU fallback is excused while the smart engine runs (review of #592).
    assert "exclusions" in calls[0][1]
    out = capsys.readouterr().out
    assert out.index("open-webui: stubbed") < out.index("containers: stubbed")
