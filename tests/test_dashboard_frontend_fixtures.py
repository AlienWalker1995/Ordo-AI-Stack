"""The dashboard SPA's test fixtures keep the shape of what the backend actually returns.

The frontend's component tests and Playwright smoke run against canned API responses in
services/dashboard/dashboard/frontend/test/fixtures/, one JSON file per endpoint (the file's path
under fixtures/ is the URL path: api/models.json is GET /api/models). A fixture that drifts
from the backend lets the frontend suite stay green against a response the backend no longer
sends, the way MockBackend drifted from DockerBackend and shipped two 500s past a green CI.

So each fixture is compared with a real response: the real route, called through TestClient with
only its I/O (control plane, ComfyUI, Prometheus, LiteLLM, the filesystem) replaced by payloads in
the live shapes. The comparison is structural: every object has exactly the same keys, and every
value has the same JSON type (null matches anything, since most fields are nullable). Values are
free to differ; the fixtures carry a realistic stack, not these inputs.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from dashboard import routes_console
from dashboard.app import app

FIXTURES = Path(__file__).resolve().parents[1] / "services/dashboard/dashboard/frontend/test/fixtures"

GPU_FILE = "Qwen3.8-27B-TurboFCFusion-Q6_K.gguf"
CPU_FILE = "Qwen3.6-35B-A3B-UD-Q4_K_M.gguf"
EMBED_FILE = "embeddinggemma-2-Q8_0.gguf"
BIG, SMALL = "GPU-big", "GPU-small"

# What the control plane answers, in the live shapes (ordo/control/api.py).
OPS = {
    # Idle, so the model switch below is allowed. Rejected jobs are bare ids: the scheduler appends
    # head.id to _rejected (ordo/control/scheduler.py), and ops /status passes it through as-is.
    "/status": {"gpu": {"state": "idle", "running": [], "queued": [], "evicted_residents": {},
                        "rejected": ["train-lora"]}},
    "/services": {"services": [
        {"id": "inference-engine-gpu", "name": "ordo-inference-engine-gpu-1", "state": "exited", "health": None,
         "status": "Exited (137) 1 minute ago"},
        {"id": "inference-engine-cpu", "name": "ordo-inference-engine-cpu-1", "state": "running", "health": "healthy",
         "status": "Up 3 hours (healthy)"},
        {"id": "open-webui", "name": "ordo-open-webui-1", "state": "running", "health": "healthy",
         "status": "Up 1 hour (healthy)"},
        {"id": "evals", "name": "ordo-evals-1", "state": "exited", "health": None,
         "status": "Exited (0) 3 hours ago"},
    ]},
    "/registry/models": {"models": {
        "local-chat": {"service": "inference-engine-gpu", "gpu_uuid": BIG, "source": {"file": GPU_FILE}},
        "comfyui": {"service": "comfyui", "gpu_uuid": BIG},
        "voice-stt": {"service": "stt", "gpu_uuid": SMALL},
    }},
    "/model-config": {"source_model": "auto", "active_model": "turbo", "active_file": GPU_FILE, "ctx_size": 106496,
                      "model_files": [{"file": GPU_FILE, "service": "inference-engine-gpu", "optional": False},
                                      {"file": CPU_FILE, "service": "inference-engine-cpu", "optional": False},
                                      {"file": EMBED_FILE, "service": "inference-engine-embed", "optional": False}],
                      "available": [{"id": "turbo", "tier": "ultra", "vram_gb": 24, "file": GPU_FILE}]},
    "/jobs/history": {"history": [{"id": "train-lora", "kind": "train", "started": 100.0, "ended": 200.0,
                                   "outcome": "completed"},
                                  {"id": "gate-comfyui", "kind": "media", "submitted": 300.0,
                                   "started": 400.0, "ended": 580.0, "outcome": "completed",
                                   "evicted": ["inference-engine-gpu"]},
                                  # Rejected a minute ago, so it is still an attention item.
                                  {"id": "train-lora-xl", "kind": "train", "started": None,
                                   "ended": time.time() - 60, "outcome": "rejected"}]},
    "/audit?limit=100": {"entries": [{"ts": 300.0, "caller": "dashboard", "action": "restart",
                                      "target": "n8n", "result": "ok"}]},
    "/projects": {"projects": [{"project": "media-stack", "containers": [
        {"name": "media-server", "service": "server", "state": "running", "health": "healthy",
         "status": "Up 4 days (healthy)", "image": "media"}]}]},
    "/doctor": {"ok": False, "checks": [
        {"check": "substrate", "ok": False, "detail": "substrate MISMATCH: ops-controller 79e3afd63f62 vs "
                                                      "the last render 0a898896c4f0."},
        {"check": "open-webui", "ok": True, "detail": "open-webui: not running"},
    ]},
}
# GET /containers: every container on the host, a bare list (DockerBackend.container_row).
HOST_CONTAINERS = [
    {"name": "media-server", "status": "running", "image": "media", "project": "media-stack", "service": "server",
     "health": "healthy", "status_text": "Up 4 days (healthy)",
     "link": {"href": "http://media.example/", "name": "Media server", "description": "Movies and shows",
              "group": "Media"}},
    {"name": "web-site-web-1", "status": "running", "image": "nginx", "project": "web-site", "service": "web",
     "health": None, "status_text": "Up 6 days", "link": None},
]
HARDWARE = {"cpu_pct": 18, "ram_used_gb": 46.8, "ram_total_gb": 109.7, "ram_pct": 43,
            "disk_used_gb": 1607.1, "disk_total_gb": 1999.8, "disk_pct": 80.4,
            "gpus": [{"uuid": BIG, "name": "NVIDIA GeForce RTX 5090", "vram_total_gb": 34.2, "vram_used_gb": 29.6,
                      "utilization_pct": 97, "temp_c": 71}]}
CARDS = [
    {"id": "webui", "name": "Open WebUI", "category": "interface", "ops_service": "open-webui",
     "open_url": "https://chat.example/", "ok": True, "error": None, "background": False},
]
SERVED = {"gpu": GPU_FILE, "cpu": CPU_FILE, "embed": EMBED_FILE}
DISK = [{"name": GPU_FILE, "size": 22_400_000_000}, {"name": "spare.gguf", "size": 5_000_000_000}]
THROUGHPUT = {"models": {GPU_FILE: {"p50": 22.2, "sample_count": 512,
                                      "first_ts": 1760000000, "last_ts": 1760086400},
                           CPU_FILE: {"p50": 2.7, "sample_count": 3,
                                      "first_ts": 1760050000, "last_ts": 1760086000}},
              "roles": {"gpu-chat": {"p50": 48.6, "n": 512, "first_ts": 1760000000,
                                     "last_ts": 1760086400, "model": GPU_FILE},
                        "cpu-fallback": {"p50": 9.2, "n": 3, "first_ts": 1760050000,
                                         "last_ts": 1760086000, "model": CPU_FILE}}}
COMFY_HISTORY = {"r1": {"status": {"status_str": "success", "messages": [["execution_success", {"timestamp": 400000}]]},
                        "outputs": {"9": {"images": [{"filename": "ordo_00001_.png", "subfolder": "",
                                                      "type": "output"}]}}}}
PROMETHEUS_RANGE = {"status": "success", "data": {"resultType": "matrix", "result": [
    # ops-controller's ordo_engine_* family, labelled by `engine` (the engine's service).
    {"metric": {"engine": "inference-engine-gpu"}, "values": [[1700000000, "21.5"], [1700000300, "22.9"]]},
    {"metric": {"engine": "inference-engine-cpu"}, "values": [[1700000000, "2.6"], [1700000300, "2.8"]]},
]}}
STATS_SERVICES = {"gpu": {"total_gb": 34.2, "used_gb": 29.6, "utilization_pct": 97},
                  "services": {"open-webui": {"cpu_pct": 1.5, "mem_gb": 0.6, "mem_pct": 0.5, "vram_gb": 0.0,
                                              "vram_pct": 0.0, "running": True}},
                  "containers": {"media-server": {"cpu_pct": 4.2, "mem_gb": 1.1, "mem_pct": 1.0}},
                  "vram_aggregate_unavailable": False}
# ControlPlane.apply_render's answer, which the switch passes on.
APPLIED = {"dry_run": False, "recreated": ["inference-engine-gpu", "inference-engine-cpu", "model-gateway"], "stopped": [],
           "restart_required_on_host": ["agent"], "host_command": "ordo apply --only agent",
           "host_reasons": {"agent": "agent runs the control plane"}}


def _get_json(url, timeout=10.0, dep="PROBE"):
    if "/api/v1/query_range" in url:
        return PROMETHEUS_RANGE
    if url.endswith("/api/health"):
        return {"database": "ok", "version": "12.1.0"}
    return None


def _comfy_json(path):
    return COMFY_HISTORY


def _ops_controller_client(payloads: dict[str, dict]):
    """A stand-in for the dashboard's shared httpx client; /api/hardware/service-pressure reaches
    ops-controller through _ops_request, which calls .request on it."""
    async def request(method, url, headers=None, timeout=None, **_kwargs):
        response = MagicMock(status_code=200)
        response.json.return_value = next(body for suffix, body in payloads.items() if url.endswith(suffix))
        return response

    client = MagicMock()
    client.request = request
    return client


@pytest.fixture
def client(dashboard_operator_headers, monkeypatch, tmp_path):
    """The dashboard app with only its I/O replaced."""
    import dashboard.app as dashboard_app

    # One item dismissed, so /api/overview returns an `attention_dismissed` element to compare.
    dismissals = tmp_path / "attention_dismissed.json"
    dismissals.write_text(json.dumps({"disk:warning": 1.0}), encoding="utf-8")
    monkeypatch.setattr(routes_console, "_dismissals_path", lambda: dismissals)

    # service-pressure reaches ops-controller through _ops_request, which needs the token.
    monkeypatch.setattr(dashboard_app, "OPS_CONTROLLER_TOKEN", "fixture-ops-token")

    # GET /api/work: one request running on the CPU fallback (so its prefill is read), one on the
    # GPU engine (engines are listed only while they have work), and one finished, so every list
    # in the answer has an element to compare.
    from dashboard import live_work
    store = live_work.WorkStore()
    now = time.time()
    store.started({"call_id": "running", "caller": "hermes", "model_group": "local-chat", "model": CPU_FILE,
                   "deployment": "inference-engine-cpu", "prompt_tokens": 4000, "fallback": True,
                   "started_at": now - 30}, now)
    store.started({"call_id": "running-gpu", "caller": "hermes", "model_group": "local-chat", "model": GPU_FILE,
                   "deployment": "inference-engine-gpu", "prompt_tokens": 900, "fallback": False,
                   "started_at": now - 10}, now)
    store.ended({"call_id": "done", "caller": "hermes", "model_group": "local-chat", "model": GPU_FILE,
                 "deployment": "inference-engine-gpu", "prompt_tokens": 1200, "completion_tokens": 80,
                 "outcome": "ok", "started_at": now - 20, "ended_at": now - 5}, now)
    monkeypatch.setattr(dashboard_app, "_work_store", store)
    monkeypatch.setattr(dashboard_app, "_cpu_prefill", AsyncMock(return_value={
        "available": True, "processing": True, "prompt_tokens": 4000, "processed": 1000, "cached": 500}))

    async def ops_json(path, timeout=None):
        return OPS.get(path)

    async def ops_call(method, path, json=None):  # the switch's one control-plane call
        return 200, {"ok": True, "active_model": json["model"], "ctx_size": 131072, "apply": APPLIED}

    with patch.object(routes_console, "_ops_json", side_effect=ops_json), \
         patch.object(routes_console, "_ops_call", side_effect=ops_call), \
         patch.object(routes_console, "_host_containers", new=AsyncMock(return_value=HOST_CONTAINERS)), \
         patch.object(routes_console, "_hardware", new=AsyncMock(return_value=HARDWARE)), \
         patch.object(routes_console, "_service_cards", new=AsyncMock(return_value=CARDS)), \
         patch.object(routes_console, "_rag", new=AsyncMock(return_value={"ok": True, "points_count": 2483})), \
         patch.object(routes_console, "_served", new=AsyncMock(return_value=SERVED)), \
         patch.object(routes_console, "_disk_files", new=AsyncMock(return_value=DISK)), \
         patch.object(routes_console, "_comfy_json", new=AsyncMock(side_effect=_comfy_json)), \
         patch.object(routes_console, "_get_json", new=AsyncMock(side_effect=_get_json)), \
         patch("dashboard.app._get_http_client", return_value=_ops_controller_client(
             {"/stats/services": STATS_SERVICES})):
        yield TestClient(app, headers=dashboard_operator_headers)


def _fixture_files() -> list[str]:
    return sorted(p.relative_to(FIXTURES).as_posix() for p in FIXTURES.rglob("*.json"))


def _type_name(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _shape_mismatches(fixture, real, where: str) -> list[str]:
    """Every place `fixture` is not shaped like `real`; empty when they match."""
    if fixture is None or real is None:
        return []
    fixture_type, real_type = _type_name(fixture), _type_name(real)
    if fixture_type != real_type:
        return [f"{where}: fixture has {fixture_type}, the backend returns {real_type}"]
    if fixture_type == "object":
        problems = []
        missing = sorted(set(real) - set(fixture))
        extra = sorted(set(fixture) - set(real))
        if missing:
            problems.append(f"{where}: fixture lacks keys the backend returns: {missing}")
        if extra:
            problems.append(f"{where}: fixture has keys the backend does not return: {extra}")
        for key in sorted(set(fixture) & set(real)):
            problems += _shape_mismatches(fixture[key], real[key], f"{where}.{key}")
        return problems
    if fixture_type == "array":
        if fixture and not real:
            return [f"{where}: the backend returned no elements to compare the fixture's against; "
                    "give its inputs one"]
        problems = []
        for i, element in enumerate(fixture):
            # A list may mix element shapes (a probe-only row beside a container row): an element
            # matches when it is shaped like any one the backend returned.
            candidates = [_shape_mismatches(element, r, f"{where}[{i}]") for r in real]
            if all(candidates):
                problems += min(candidates, key=len)
        return problems
    return []


# Each fixture file and the real request that produces the same response: (method, path, body).
REAL_REQUESTS = {
    "api/overview.json": ("GET", "/api/overview", None),
    "api/drift.json": ("GET", "/api/drift", None),
    "api/activity.json": ("GET", "/api/activity", None),
    "api/services/table.json": ("GET", "/api/services/table", None),
    "api/hardware/service-pressure.json": ("GET", "/api/hardware/service-pressure", None),
    "api/models.json": ("GET", "/api/models", None),
    "api/models/switch.json": ("POST", "/api/models/switch", {"model": "turbo"}),
    "api/perf/series.json": ("GET", "/api/perf/series", None),
    "api/perf/grafana.json": ("GET", "/api/perf/grafana", None),
    "api/auth/session.json": ("GET", "/api/auth/session", None),
    "api/diagnostics.json": ("GET", "/api/diagnostics", None),
    "api/work.json": ("GET", "/api/work", None),
}


def test_every_fixture_is_checked_against_a_real_endpoint():
    # A fixture added without a row here would never be compared, and could drift unseen.
    assert _fixture_files() == sorted(REAL_REQUESTS)


@pytest.mark.parametrize("fixture_file", sorted(REAL_REQUESTS))
def test_fixture_matches_the_backend_response_shape(client, fixture_file):
    method, path, body = REAL_REQUESTS[fixture_file]
    response = client.request(method, path, json=body)
    assert response.status_code == 200, response.text
    fixture = json.loads((FIXTURES / fixture_file).read_text(encoding="utf-8"))
    assert _shape_mismatches(fixture, response.json(), fixture_file) == []


def test_the_shape_check_catches_a_renamed_key_and_a_changed_type():
    real = {"gpus": [{"name": "RTX 5090", "vram_used_gb": 29.6}], "ok": True}
    assert _shape_mismatches({"gpus": [{"name": "x", "vram_used_gb": 1}], "ok": False}, real, "r") == []
    renamed = {"gpus": [{"name": "x", "vram_gb": 1}], "ok": False}
    assert _shape_mismatches(renamed, real, "r") == [
        "r.gpus[0]: fixture lacks keys the backend returns: ['vram_used_gb']",
        "r.gpus[0]: fixture has keys the backend does not return: ['vram_gb']",
    ]
    assert _shape_mismatches({"gpus": [], "ok": "yes"}, real, "r") == [
        "r.ok: fixture has string, the backend returns boolean"]
