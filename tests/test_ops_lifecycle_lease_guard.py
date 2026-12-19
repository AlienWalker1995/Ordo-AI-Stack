"""ops-controller's lifecycle verbs refuse to put a second tenant on a leased GPU.

The control plane hosts the GPU scheduler AND the start/restart/recreate/compose verbs. Before
this guard the verbs never asked the scheduler, so `POST /services/inference-engine-gpu/start` (or a
whole-stack `/compose/up`) during a render started the evicted resident beside the lease holder:
two tenants on one card, the 2026-08-08 host crash. The check lives here, once, in the process
that owns the lease, instead of in every caller.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ordo.control.api import ControlPlane
from ordo.control.broker import Broker, MockBackend
from ordo.control.scheduler import Job, Scheduler

CONFIRM = {"confirm": True}


@pytest.fixture
def backend():
    return MockBackend({"services": {name: {"image": name} for name in ("inference-engine-gpu", "comfyui", "open-webui")}})


@pytest.fixture
def broker(backend):
    return Broker(Scheduler(total_vram_gb=32.0), backend)


@pytest.fixture
def control_plane(tmp_path, broker):
    return ControlPlane(source_path=tmp_path / "ordo.yaml", catalog=MagicMock(), registry=MagicMock(),
                        out_dir=tmp_path, scheduler=broker.scheduler, broker=broker)


@pytest.fixture
def leased(broker, backend):
    """A render holds the card and inference-engine-gpu has been evicted to make room for it."""
    broker.scheduler.cache_idle("inference-engine-gpu", 25)
    broker.request(Job("gate-comfyui", 20, "media"))
    assert "inference-engine-gpu" in broker.scheduler.evicted_residents
    backend.started.clear()
    backend.stopped.clear()
    return broker


@pytest.mark.parametrize("verb", ["start", "restart", "recreate"])
def test_an_evicted_resident_cannot_be_started_during_a_lease(control_plane, backend, leased, verb):
    status, body = control_plane.route("POST", f"/services/inference-engine-gpu/{verb}", CONFIRM)
    assert status == 409
    assert "gate-comfyui" in body["error"]
    assert backend.started == [] and backend.restarted == [] and backend.recreate_calls == []


def test_an_evicted_resident_cannot_be_restarted_by_container_name(control_plane, backend, leased):
    status, _ = control_plane.route("POST", "/containers/ordo-inference-engine-gpu-1/restart", CONFIRM)
    assert status == 409
    assert backend.container_restart_calls == []


@pytest.mark.parametrize("path", ["/compose/up", "/compose/restart"])
def test_a_whole_stack_start_is_refused_during_a_lease(control_plane, backend, leased, path):
    status, body = control_plane.route("POST", path, CONFIRM)
    assert status == 409
    assert backend.compose_up_calls == [] and backend.compose_restart_calls == []


def test_a_service_that_is_not_evicted_can_still_be_cycled_during_a_lease(control_plane, backend, leased):
    # The gate restarts its own wedged upstream (comfyui) while holding the lease; that must work.
    status, _ = control_plane.route("POST", "/services/comfyui/restart", CONFIRM)
    assert status == 200
    assert backend.restarted == ["comfyui"]


def test_stopping_an_evicted_resident_is_allowed(control_plane, backend, leased):
    status, _ = control_plane.route("POST", "/services/inference-engine-gpu/stop", CONFIRM)
    assert status == 200


def test_without_a_lease_the_resident_starts_normally(control_plane, backend):
    status, _ = control_plane.route("POST", "/services/inference-engine-gpu/start", CONFIRM)
    assert status == 200
    assert backend.started == ["inference-engine-gpu"]


@pytest.mark.parametrize("path,calls", [("/compose/up", "compose_up_calls"),
                                        ("/compose/restart", "compose_restart_calls"),
                                        ("/compose/down", "compose_down_calls")])
def test_compose_verbs_pass_the_named_service_through(control_plane, backend, path, calls):
    # A per-service call must not silently become a whole-stack one.
    status, _ = control_plane.route("POST", path, {"confirm": True, "service": "open-webui"})
    assert status == 200
    assert getattr(backend, calls) == ["open-webui"]


def test_a_named_compose_up_of_an_evicted_resident_is_refused(control_plane, backend, leased):
    status, _ = control_plane.route("POST", "/compose/up", {"confirm": True, "service": "inference-engine-gpu"})
    assert status == 409


def test_status_reports_whether_the_card_is_leased(broker, leased):
    assert broker.scheduler.status()["leased"] is True


def test_status_reports_an_idle_card_as_not_leased():
    assert Scheduler(total_vram_gb=32.0).status()["leased"] is False


# --- the compose verbs' `service` field ---

COMPOSE_VERBS = [("/compose/up", "compose_up_calls"), ("/compose/restart", "compose_restart_calls"),
                 ("/compose/down", "compose_down_calls")]


@pytest.mark.parametrize("path,calls", COMPOSE_VERBS)
@pytest.mark.parametrize("service", ["", 0, False, ["open-webui"], {"name": "open-webui"}])
def test_a_service_that_is_not_a_name_is_refused_not_widened_to_the_whole_stack(control_plane, backend, path,
                                                                                calls, service):
    # `{"service": ""}` used to read as "no service": a whole-project down from one empty field.
    status, body = control_plane.route("POST", path, {"confirm": True, "service": service})
    assert status == 400, body
    assert "service" in body["error"]
    assert getattr(backend, calls) == []
    assert sorted(backend.project_containers) == ["comfyui", "inference-engine-gpu", "open-webui"]


@pytest.mark.parametrize("path,calls", COMPOSE_VERBS)
def test_no_service_field_is_still_the_whole_stack(control_plane, backend, path, calls):
    status, _ = control_plane.route("POST", path, {"confirm": True})
    assert status == 200
    assert getattr(backend, calls) == [None]


def test_a_whole_stack_down_is_refused_during_a_lease(control_plane, backend, leased):
    status, body = control_plane.route("POST", "/compose/down", CONFIRM)
    assert status == 409
    assert "gate-comfyui" in body["error"]
    assert backend.compose_down_calls == []


def test_a_named_down_of_an_evicted_resident_is_refused(control_plane, backend, leased):
    # Down REMOVES the container: the scheduler's restore would then find nothing to start and
    # the resident would stay down after the lease.
    status, _ = control_plane.route("POST", "/compose/down", {"confirm": True, "service": "inference-engine-gpu"})
    assert status == 409
    assert backend.compose_down_calls == []


def test_a_named_down_of_another_service_is_allowed_during_a_lease(control_plane, backend, leased):
    status, _ = control_plane.route("POST", "/compose/down", {"confirm": True, "service": "open-webui"})
    assert status == 200
    assert backend.compose_down_calls == ["open-webui"]


# --- two chat models, one slot: the standby one is not started by anything but a resident swap -----------

@pytest.fixture
def smart_window(broker, backend):
    """The smart chat model has the fast one's slot: a resident swap, no lease."""
    broker.scheduler.cache_idle("inference-engine-gpu", 25)
    broker.scheduler.register_standby("inference-engine-smart", 29)
    assert broker.swap_residents("inference-engine-smart", "inference-engine-gpu") == "swapped"
    assert broker.scheduler.status()["leased"] is False
    backend.started.clear()
    backend.stopped.clear()
    return broker


@pytest.mark.parametrize("verb", ["start", "restart", "recreate"])
def test_the_standby_chat_engine_cannot_be_started_beside_the_one_that_has_the_slot(control_plane, backend,
                                                                                   smart_window, verb):
    status, body = control_plane.route("POST", f"/services/inference-engine-gpu/{verb}", CONFIRM)
    assert status == 409 and "standby" in body["error"]
    assert backend.started == [] and backend.restarted == [] and backend.recreate_calls == []


def test_the_standby_chat_engine_cannot_be_restarted_by_container_name(control_plane, backend, smart_window):
    status, _ = control_plane.route("POST", "/containers/ordo-inference-engine-gpu-1/restart", CONFIRM)
    assert status == 409
    assert backend.container_restart_calls == []


@pytest.mark.parametrize("path", ["/compose/up", "/compose/restart"])
def test_a_whole_stack_start_is_refused_while_the_smart_model_has_the_slot(control_plane, backend, smart_window, path):
    status, body = control_plane.route("POST", path, CONFIRM)
    assert status == 409 and "inference-engine-gpu" in body["error"]
    assert backend.compose_up_calls == [] and backend.compose_restart_calls == []


def test_other_services_are_cycled_freely_during_a_smart_window(control_plane, backend, smart_window):
    status, _ = control_plane.route("POST", "/services/open-webui/restart", CONFIRM)
    assert status == 200


def test_a_whole_stack_start_is_allowed_with_the_default_slot(control_plane, backend, broker):
    """The smart model is standby by default: that displaces nobody, and a whole-stack start never
    starts an on-demand engine."""
    broker.scheduler.cache_idle("inference-engine-gpu", 25)
    broker.scheduler.register_standby("inference-engine-smart", 29)
    status, _ = control_plane.route("POST", "/compose/up", CONFIRM)
    assert status == 200
