"""Control plane exposes the substrate over HTTP and switches models drift-safely (one write path)."""
import json
from pathlib import Path

import pytest
import yaml

from ordo.control.api import ControlPlane
from ordo.control.broker import Broker, MockBackend
from ordo.control.scheduler import Scheduler
from ordo.render.catalog import Catalog
from ordo.render.plugins import PluginRegistry
from ordo.render.stack import ON_DEMAND_LABEL

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")


def _cp(tmp_path, model="auto", with_broker=True):
    src = tmp_path / "ordo.yaml"
    src.write_text(yaml.safe_dump(
        {"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128}, "model": model, "plugins": "auto"}
    ))
    sched = Scheduler(32)
    broker = Broker(sched, MockBackend()) if with_broker else None
    return ControlPlane(src, CATALOG, REGISTRY, tmp_path / "out", scheduler=sched, broker=broker), src


def test_comfyui_reclaim_is_wired_with_the_restart_verb(tmp_path):
    """The idle-RAM sweeper must get the lifecycle restart verb, which refuses while a lease
    conflicts. The daemon race that used to leave a failed restart killed-but-not-restarted is
    resolved at the seam (the broker's restart verifies the container actually came up), so the
    sweeper needs no separate start verb to recover."""
    cp, _ = _cp(tmp_path)
    assert cp.comfyui_reclaim is not None
    result = cp.comfyui_reclaim.restart()
    assert result.get("ok") is True and result.get("action") == "restarted"


def test_status_merges_manifest_and_gpu(tmp_path):
    cp, _ = _cp(tmp_path)
    st = cp.route("GET", "/status")[1]
    assert st["manifest"]["ctx_size"] > 0
    assert st["gpu"]["state"] == "idle"           # nothing running yet


def test_status_reports_the_lease_when_the_source_does_not_render(tmp_path):
    """The host's `ordo apply` reads the lease from /status before it recreates ops-controller. A
    source naming a model this (older) ops-controller's catalog lacks must not hide the lease: the
    gpu block is still served, and the render failure is reported beside it instead of a manifest."""
    cp, src = _cp(tmp_path)
    cp.route("POST", "/jobs", {"id": "render", "vram_gb": 17, "kind": "media"})
    src.write_text(src.read_text().replace("model: auto", "model: a-model-this-catalog-lacks"))
    code, st = cp.route("GET", "/status")
    assert code == 200
    assert st["gpu"]["leased"] is True
    assert [job["id"] for job in st["gpu"]["running"]] == ["render"]
    assert "manifest" not in st
    assert "a-model-this-catalog-lacks" in st["render_error"]


def test_get_model_config_lists_catalog(tmp_path):
    cp, _ = _cp(tmp_path)
    code, body = cp.route("GET", "/model-config")
    assert code == 200
    assert body["source_model"] == "auto"
    assert any(m["id"] == body["active_model"] for m in body["available"])


def test_set_model_writes_source_and_rerenders(tmp_path):
    cp, src = _cp(tmp_path)
    target = CATALOG.models[0].id                  # any real catalog id
    code, body = cp.route("POST", "/model-config", {"model": target})
    assert code == 200 and body["ok"] and body["active_model"] == target
    # ONE write path: the SOURCE changed, and .env was regenerated from it (never hand-edited)
    assert yaml.safe_load(src.read_text())["model"] == target
    env = (tmp_path / "out" / ".env").read_text()
    assert f"LLAMACPP_MODEL={CATALOG.get(target).file}" in env
    # the drift guarantee: the one ctx value is identical across all three consumers
    manifest = (tmp_path / "out" / "manifest.json").read_text()
    assert str(body["ctx_size"]) in manifest


def test_set_unknown_model_is_404_and_writes_nothing(tmp_path):
    cp, src = _cp(tmp_path)
    before = src.read_text()
    code, body = cp.route("POST", "/model-config", {"model": "does-not-exist"})
    assert code == 404 and "available" in body
    assert src.read_text() == before               # rejected → source untouched
    assert not (tmp_path / "out").exists()          # nothing rendered


def test_job_lifecycle_drives_scheduler(tmp_path):
    cp, _ = _cp(tmp_path)
    cp.route("POST", "/jobs", {"id": "render", "vram_gb": 17, "kind": "media"})
    cp.route("POST", "/jobs", {"id": "chat", "vram_gb": 4, "kind": "chat"})
    st = cp.route("GET", "/status")[1]["gpu"]
    running = {r["id"] for r in st["running"]}
    assert running == {"render", "chat"}             # co-run: chat slips beside the render
    _, after = cp.route("POST", "/jobs/complete", {"id": "render"})
    assert {r["id"] for r in after["running"]} == {"chat"}


def test_bad_job_body_is_400(tmp_path):
    cp, _ = _cp(tmp_path)
    code, body = cp.route("POST", "/jobs", {"id": "x"})   # missing vram_gb
    assert code == 400 and "error" in body


def test_a_lease_id_cannot_name_a_service(tmp_path):
    """The broker starts and stops "the job's own container" by the job id, with no confirm and no
    self-guard. A caller limited to the lease routes must not reach a service that way: completing
    a lease named `caddy` stopped caddy, and requesting one named after the evicted engine started
    it beside the render."""
    cp, _ = _cp(tmp_path)
    cp.broker.backend.compose_doc = {"services": {"caddy": {}, "inference-engine-gpu": {}}}
    for route in ("/jobs", "/jobs/complete"):
        code, body = cp.route("POST", route, {"id": "caddy", "vram_gb": 0})
        assert code == 400 and "service" in body["error"], route
    assert cp.broker.backend.stopped == [] and cp.broker.backend.started == []
    # The backend drops the project prefix (and a replica number), so these name the same service.
    for alias in ("ordo-caddy", "ordo-caddy-1"):
        for route in ("/jobs", "/jobs/complete"):
            assert cp.route("POST", route, {"id": alias, "vram_gb": 0})[0] == 400, (alias, route)
    # A name docker would read as an option is no service name and no lease id.
    assert cp.route("POST", "/jobs", {"id": "--force", "vram_gb": 0})[0] == 400
    assert cp.broker.backend.stopped == [] and cp.broker.backend.started == []
    # The id is read the same way by every lease route: padded, it still names the service, and an
    # empty one is refused (it was admitted, and no route could release it).
    assert cp.route("POST", "/jobs", {"id": " caddy ", "vram_gb": 0})[0] == 400
    assert cp.route("POST", "/jobs", {"id": "  ", "vram_gb": 0})[0] == 400
    assert cp.route("GET", "/status")[1]["gpu"]["running"] == []


def test_an_evicted_resident_is_refused_by_its_container_name_too(tmp_path):
    """The backend accepts `<project>-<service>-<n>`; the lease check compared only the bare name,
    so the container's name started the evicted engine beside the render."""
    cp, _ = _cp(tmp_path)
    cp.broker.backend.compose_doc = {"services": {"inference-engine-gpu": {}}}
    cp.broker.scheduler.cache_idle("inference-engine-gpu", 25)
    assert cp.route("POST", "/jobs", {"id": "render", "vram_gb": 30})[0] == 200
    cp.broker.backend.started.clear()
    confirm = {"confirm": True}
    for name in ("inference-engine-gpu", "ordo-inference-engine-gpu", "ordo-inference-engine-gpu-1"):
        for verb in (cp.service_start, cp.service_restart, cp.service_recreate):
            assert verb(name, confirm).get("lease_holders") == ["render"], (name, verb)
        assert cp.lifecycle.compose_up({**confirm, "service": name}).get("lease_holders") == ["render"], name
    assert cp.broker.backend.started == [] and cp.broker.backend.compose_up_calls == []
    # An option is no service: it must not reach `docker compose up`.
    assert "error" in cp.lifecycle.compose_up({**confirm, "service": "--force-recreate"})
    assert cp.broker.backend.compose_up_calls == []


def test_a_lease_named_for_an_on_demand_service_starts_it(tmp_path):
    """The one service a lease may name: an on-demand one has no container until a lease asks."""
    cp, _ = _cp(tmp_path)
    cp.broker.backend.compose_doc = {"services": {"smart": {"labels": {ON_DEMAND_LABEL: "true"}}}}
    code, body = cp.route("POST", "/jobs", {"id": " smart", "vram_gb": 1})
    assert code == 200 and [job["id"] for job in body["running"]] == ["smart"]
    assert cp.broker.backend.compose_up_calls == ["smart"]
    assert cp.route("POST", "/jobs/complete", {"id": "smart"})[0] == 200


def test_a_lease_needs_a_finite_size_that_is_not_negative(tmp_path):
    """A negative size admitted the next job without evicting the resident (two tenants on the
    card). NaN broke /status and blocked the queue, and was saved to the state file."""
    cp, _ = _cp(tmp_path)
    for bad in (-30, float("nan"), "nan", float("inf")):
        code, _ = cp.route("POST", "/jobs", {"id": "x", "vram_gb": bad})
        assert code == 400, bad
    code, _ = cp.route("POST", "/jobs", {"id": "x", "vram_gb": 1, "est_seconds": float("nan")})
    assert code == 400
    assert cp.route("GET", "/status")[1]["gpu"]["queued"] == []


def test_unknown_route_404(tmp_path):
    cp, _ = _cp(tmp_path)
    assert cp.route("GET", "/nope")[0] == 404


# ── media-lease exposed over the control plane (backward-compatible, additive fields) ────────────

def test_status_says_whether_the_lease_state_is_persisted(tmp_path):
    """The host's `ordo recreate ops-controller` recreates mid-lease only when this is true."""
    from ordo.control.scheduler_state import SchedulerStateStore

    cp, _ = _cp(tmp_path)
    assert cp.route("GET", "/status")[1]["gpu"]["state_persisted"] is False
    cp.broker.state_store = SchedulerStateStore(tmp_path / "data" / "scheduler-state.json")
    cp.route("POST", "/jobs", {"id": "render", "vram_gb": 18, "kind": "media"})
    assert cp.route("GET", "/status")[1]["gpu"]["state_persisted"] is True


def _cp_with_resident(tmp_path, resident_gb=25):
    """A control plane whose scheduler has the resident LLM registered (the serve-startup wiring)."""
    cp, src = _cp(tmp_path)
    cp.scheduler.cache_idle("inference-engine-gpu", resident_gb)     # 32 total - 25 resident -> 7 free
    return cp, src


def test_status_exposes_evicted_residents_and_lease_ttl(tmp_path):
    cp, _ = _cp_with_resident(tmp_path)
    # a media job that doesn't fit beside the resident -> evicts + stops it via the broker
    code, body = cp.route("POST", "/jobs", {"id": "render", "vram_gb": 18, "kind": "media",
                                            "est_seconds": 120})
    assert code == 200
    assert body["evicted_residents"] == {"inference-engine-gpu": 25.0}    # lease surface in the /jobs response
    st = cp.route("GET", "/status")[1]["gpu"]
    assert st["evicted_residents"] == {"inference-engine-gpu": 25.0}      # and in /status
    assert st["running"][0]["lease_ttl_s"] == 240.0           # 120 * 2 (TTL surfaced per running job)
    assert st["free_vram_gb"] == 32 - 18                      # evicted resident frees its VRAM


def test_complete_job_restores_resident_over_control_plane(tmp_path):
    cp, _ = _cp_with_resident(tmp_path)
    cp.route("POST", "/jobs", {"id": "render", "vram_gb": 18, "kind": "media"})
    assert cp.scheduler.evicted_residents == {"inference-engine-gpu": 25}
    _, after = cp.route("POST", "/jobs/complete", {"id": "render"})
    # completing the media job drains the queue -> broker restores the resident; status reflects it
    assert after["evicted_residents"] == {}
    assert after["idle_cached"] == {"inference-engine-gpu": 25.0}         # re-armed as evictable
    assert "inference-engine-gpu" in cp.broker.backend.started            # broker actually issued the restart


# ── renewable leases over the control plane ──────────────────────────────────────────────────────

def test_heartbeat_route_renews_running_lease(tmp_path):
    cp, _ = _cp(tmp_path)
    cp.route("POST", "/jobs", {"id": "train", "vram_gb": 30, "kind": "training"})
    cp.scheduler.tick(1700)                    # near the 1800s no-estimate TTL
    code, body = cp.route("POST", "/jobs/heartbeat", {"id": "train"})
    assert code == 200
    ttl = next(r["lease_ttl_s"] for r in body["running"] if r["id"] == "train")
    assert ttl == 900.0                        # renewed to HEARTBEAT_TTL_SECONDS
    cp.scheduler.tick(200)                     # past the ORIGINAL deadline — but renewed
    assert cp.scheduler.sweep_expired_leases() == []


# ── residents that share a slot, over the control plane ──────────────────────────────────────────

def _cp_with_two_chat_models(tmp_path):
    cp, _ = _cp_with_resident(tmp_path)
    cp.scheduler.register_standby("inference-engine-smart", 29.3)
    return cp


def test_swap_route_moves_the_slot_and_leaves_nothing_leased(tmp_path):
    cp = _cp_with_two_chat_models(tmp_path)
    code, body = cp.route("POST", "/residents/swap",
                          {"activate": "inference-engine-smart", "replacing": "inference-engine-gpu"})
    assert code == 200 and body["swap"] == "swapped"
    assert body["leased"] is False and body["evicted_residents"] == {} and body["running"] == []
    assert body["idle_cached"] == {"inference-engine-smart": 29.3}
    assert body["standby_residents"] == {"inference-engine-gpu": 25.0}
    assert cp.broker.backend.stopped == ["inference-engine-gpu"]
    assert cp.route("GET", "/status")[1]["gpu"]["standby_residents"] == {"inference-engine-gpu": 25.0}


def test_swap_route_refuses_unknown_residents_and_bad_bodies(tmp_path):
    cp = _cp_with_two_chat_models(tmp_path)
    assert cp.route("POST", "/residents/swap", {"activate": "inference-engine-smart"})[0] == 400
    assert cp.route("POST", "/residents/swap", {"activate": "ghost", "replacing": "inference-engine-gpu"})[0] == 404


def test_hold_route_keeps_a_loaded_resident_from_eviction(tmp_path):
    cp = _cp_with_two_chat_models(tmp_path)
    code, body = cp.route("POST", "/residents/hold", {"id": "inference-engine-gpu", "ttl_s": 30})
    assert code == 200 and body["busy_residents"] == {"inference-engine-gpu": 30.0}
    _, after = cp.route("POST", "/jobs", {"id": "render", "vram_gb": 18, "kind": "media"})
    assert after["evicted_residents"] == {} and [j["id"] for j in after["queued"]] == ["render"]
    assert cp.route("POST", "/residents/hold", {"id": "inference-engine-smart", "ttl_s": 30})[0] == 404   # standby
    assert cp.route("POST", "/residents/hold", {"id": "inference-engine-gpu", "ttl_s": 3600})[0] == 400


def test_heartbeat_unknown_job_is_404(tmp_path):
    cp, _ = _cp(tmp_path)
    code, body = cp.route("POST", "/jobs/heartbeat", {"id": "ghost"})
    assert code == 404 and "error" in body


def test_heartbeat_missing_id_is_400(tmp_path):
    cp, _ = _cp(tmp_path)
    assert cp.route("POST", "/jobs/heartbeat", {})[0] == 400


def test_jobs_history_route_serves_lease_records(tmp_path):
    from ordo.control.lease_history import LeaseHistory
    hist = LeaseHistory(tmp_path / "h.jsonl", now_fn=lambda: 42.0)
    cp, _ = _cp(tmp_path)
    cp.broker.history = hist
    cp.history = hist
    cp.route("POST", "/jobs", {"id": "render", "vram_gb": 17, "kind": "media"})
    cp.route("POST", "/jobs/complete", {"id": "render"})
    code, body = cp.route("GET", "/jobs/history")
    assert code == 200
    assert body["history"][0]["id"] == "render"
    assert body["history"][0]["outcome"] == "completed"


def test_jobs_history_route_empty_without_sink(tmp_path):
    cp, _ = _cp(tmp_path)
    assert cp.route("GET", "/jobs/history") == (200, {"history": []})




# ── Slice 3: model download/pull routes ──────────────────────────────────────────────────────────

def test_models_download_invalid_url(tmp_path):
    cp, _ = _cp(tmp_path)
    r = cp.route("POST", "/models/download", {"url": "http://example.com/model.safetensors"})
    assert r[0] == 400
    assert "https://" in r[1]["error"]


def test_models_download_unallowed_host(tmp_path):
    cp, _ = _cp(tmp_path)
    r = cp.route("POST", "/models/download", {"url": "https://evil.example.com/model.safetensors"})
    assert r[0] == 400
    assert "not in allowed list" in r[1]["error"]


def test_models_download_invalid_category(tmp_path):
    cp, _ = _cp(tmp_path)
    r = cp.route("POST", "/models/download", {
        "url": "https://huggingface.co/user/model/resolve/main/model.safetensors",
        "category": "invalid_category",
    })
    assert r[0] == 400
    assert "Invalid category" in r[1]["error"]


def test_models_download_category_traversal(tmp_path):
    cp, _ = _cp(tmp_path)
    r = cp.route("POST", "/models/download", {
        "url": "https://huggingface.co/user/model/resolve/main/model.safetensors",
        "category": "../etc",
    })
    assert r[0] == 400
    assert "Invalid category" in r[1]["error"]


def test_model_download_redirect_rejects_untrusted_host():
    from ordo.control.comfyui import _validated_redirect_url

    with pytest.raises(ValueError, match="not in allowed list"):
        _validated_redirect_url("https://huggingface.co/model", "https://evil.example/file")


def test_models_download_invalid_filename(tmp_path):
    cp, _ = _cp(tmp_path)
    r = cp.route("POST", "/models/download", {
        "url": "https://huggingface.co/user/model/resolve/main/model.safetensors",
        "filename": "../etc/passwd",
    })
    assert r[0] == 400
    assert "Invalid or undetectable filename" in r[1]["error"]


def test_models_download_status_initial(tmp_path):
    cp, _ = _cp(tmp_path)
    r = cp.route("GET", "/models/download/status")
    assert r[0] == 200
    assert r[1]["running"] is False
    assert r[1]["done"] is True


@pytest.mark.parametrize("method, path", [
    ("GET", "/models/packs"),
    ("POST", "/models/pull"),
    ("GET", "/models/pull/status"),
    ("POST", "/models/gguf-pull"),
    ("GET", "/models/gguf-pull/status"),
])
def test_model_pack_pull_routes_are_gone(tmp_path, method, path):
    # The V1 pack puller was never ported: these answered 404/501 forever while the agent saw them
    # as working MCP tools. Per-file downloads (/models/download) are the one working path.
    cp, _ = _cp(tmp_path)
    assert cp.route(method, path, {})[0] == 404


def test_gpu_assignments_route_is_gone(tmp_path):
    # It read the V1 overrides/gpu-assignments.yml, which no longer exists, so it always answered
    # an empty map. GPU pins are rendered into the compose file (see ordo/render/compose.py).
    cp, _ = _cp(tmp_path)
    assert cp.route("GET", "/gpu/assignments", {})[0] == 404


def test_registry_enable_route_is_gone(tmp_path):
    # It dispatched to a handler that was never defined, so it could only crash. Models change
    # through POST /model-config (catalog id -> render), not by toggling registry records.
    cp, _ = _cp(tmp_path)
    assert cp.route("POST", "/registry/models/local-chat/enable", {"enabled": True})[0] == 404


@pytest.mark.parametrize("method, path", [
    ("GET", "/env/DEFAULT_MODEL"),
    ("POST", "/env/set"),
    ("POST", "/images/pull"),
    ("GET", "/mcp/containers"),
    ("GET", "/registry/models/local-chat"),
    ("GET", "/jobs/cloud-routed"),
])
def test_removed_routes_are_gone(tmp_path, method, path):
    # They had no caller. /env/set also wrote .env directly, which the next render undoes:
    # models change through POST /model-config (catalog id -> render).
    cp, _ = _cp(tmp_path)
    assert cp.route(method, path, {"confirm": True})[0] == 404


def test_audit_route_uses_configured_file_and_limit(tmp_path, monkeypatch):
    import ordo.control.api as control_mod

    path = tmp_path / "audit.log"
    path.write_text('\n'.join(json.dumps({"id": i}) for i in range(3)), encoding="utf-8")
    monkeypatch.setattr(control_mod, "AUDIT_LOG_PATH", path)
    cp, _ = _cp(tmp_path)

    assert cp.route("GET", "/audit", query={"limit": "2"}) == (
        200, {"entries": [{"id": 2}, {"id": 1}]}
    )


# ── no NVIDIA driver on the host ───────────────────────────────────────────────
# On a CPU-only host ops-controller gets no `utility` reservation, so nvidia-smi is not in its
# container. Its GPU enumeration must come back empty, never raise.
def test_hardware_detection_without_nvidia_smi_finds_no_gpus(monkeypatch):
    from ordo.render import hardware
    monkeypatch.setattr(hardware.shutil, "which", lambda _name: None)
    assert hardware._detect_gpus() == ()
    assert hardware.detect().has_gpu is False


def test_hardware_detection_when_nvidia_smi_cannot_exec_finds_no_gpus(monkeypatch):
    from ordo.render import hardware
    monkeypatch.setattr(hardware.shutil, "which", lambda _name: "/usr/bin/nvidia-smi")

    def missing_binary(*_args, **_kwargs):
        raise FileNotFoundError("nvidia-smi")
    monkeypatch.setattr(hardware.subprocess, "run", missing_binary)
    assert hardware._detect_gpus() == ()


def test_registry_gpus_without_nvidia_smi_is_empty(tmp_path, monkeypatch):
    import subprocess
    cp, _ = _cp(tmp_path)

    def missing_binary(*_args, **_kwargs):
        raise FileNotFoundError("nvidia-smi")
    monkeypatch.setattr(subprocess, "run", missing_binary)
    assert cp.registry_gpus() == {"gpus": {}}


# ── a model switch never recreates llama.cpp onto a file the models volume lacks ─────────────────

BLACKWELL = {"gpus": [{"name": "RTX 5090", "vram_gb": 32, "compute_cap": "12.0"}], "ram_gb": 128}
TURBO = "qwen3.8-27b-turbo-fable-q6"
TURBO_FILE = CATALOG.get(TURBO).file
TURBO_PROJECTOR = "Qwen3.8-27B-TurboFable-vision-f16.gguf"


def _cp_volume(tmp_path, files, model="qwen2.5-14b-instruct-q5"):
    src = tmp_path / "ordo.yaml"
    src.write_text(yaml.safe_dump({"hardware": BLACKWELL, "model": model, "plugins": "auto"}))
    sched = Scheduler(32)
    listed = []

    def volume_files():
        listed.append(True)
        return None if files is None else set(files)

    cp = ControlPlane(src, CATALOG, REGISTRY, tmp_path / "out", scheduler=sched,
                      broker=Broker(sched, MockBackend()), model_volume_files=volume_files)
    return cp, src, listed


def test_switching_to_a_model_whose_file_is_missing_is_refused_and_writes_nothing(tmp_path):
    cp, src, _ = _cp_volume(tmp_path, files={TURBO_PROJECTOR})
    before = src.read_text()
    code, body = cp.route("POST", "/model-config", {"model": TURBO})
    assert code == 409
    assert TURBO_FILE in body["error"] and f"ordo fetch {TURBO}" in body["error"]
    assert body["missing_files"] == [TURBO_FILE]
    assert body["fetch_command"] == f"ordo fetch {TURBO}"
    assert src.read_text() == before                  # source untouched
    assert not (tmp_path / "out").exists()             # nothing rendered, so nothing to recreate onto


def test_a_missing_projector_is_refused_too(tmp_path):
    # llama.cpp would start without vision while model-gateway advertises it.
    cp, _, _ = _cp_volume(tmp_path, files={TURBO_FILE})
    code, body = cp.route("POST", "/model-config", {"model": TURBO})
    assert code == 409 and body["missing_files"] == [TURBO_PROJECTOR]


def test_auto_is_checked_against_the_model_it_resolves_to(tmp_path):
    cp, _, _ = _cp_volume(tmp_path, files=set())
    code, body = cp.route("POST", "/model-config", {"model": "auto"})
    assert code == 409 and body["fetch_command"] == f"ordo fetch {TURBO}"


def test_a_switch_proceeds_when_every_file_is_in_the_volume(tmp_path):
    cp, src, listed = _cp_volume(tmp_path, files={TURBO_FILE, TURBO_PROJECTOR})
    code, body = cp.route("POST", "/model-config", {"model": TURBO})
    assert code == 200 and body["active_model"] == TURBO and listed
    assert yaml.safe_load(src.read_text())["model"] == TURBO


def test_a_volume_that_cannot_be_listed_refuses_the_switch(tmp_path):
    cp, src, _ = _cp_volume(tmp_path, files=None)
    before = src.read_text()
    code, body = cp.route("POST", "/model-config", {"model": TURBO})
    assert code == 503 and "models volume" in body["error"]
    assert src.read_text() == before


# --- /models/download: the Hugging Face CDN, the token, and the streamed response -----------------

def _public_dns(monkeypatch):
    """Resolve every host to a public address so the allowlist, not DNS, decides the outcome."""
    import socket
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("18.0.0.1", 443))])


@pytest.mark.parametrize("host", ["us.aws.cdn.hf.co", "cdn-lfs-us-1.hf.co", "cas-bridge.xethub.hf.co",
                                  "cdn-lfs-eu-1.huggingface.co", "huggingface.co"])
def test_model_download_accepts_hugging_face_cdn_hosts(monkeypatch, host):
    """Hugging Face redirects LFS downloads to a regional CDN whose host name changes (it was
    `us.aws.cdn.hf.co` on 2026-10-16 and the exact-host list made every download fail there)."""
    from ordo.control.comfyui import _validated_redirect_url
    _public_dns(monkeypatch)
    assert _validated_redirect_url("https://huggingface.co/org/m/resolve/main/x.safetensors",
                                   f"https://{host}/repos/x?X-Amz-Signature=1").startswith(f"https://{host}/")


@pytest.mark.parametrize("host", ["hf.co.attacker.example", "evilhf.co", "notthe.hf.co.example", "hf.co"])
def test_model_download_rejects_lookalike_hosts(monkeypatch, host):
    from ordo.control.comfyui import _validated_redirect_url
    _public_dns(monkeypatch)
    with pytest.raises(ValueError, match="not in allowed list"):
        _validated_redirect_url("https://huggingface.co/org/m/resolve/main/x", f"https://{host}/x")


def test_model_download_sends_the_token_to_the_hub_only():
    """The hub checks the licence gate; the CDN it redirects to gets a pre-signed URL and must not
    see the token. No token means no Authorization header at all."""
    from ordo.control.comfyui import _download_headers
    hub = _download_headers("https://huggingface.co/org/m/resolve/main/x.safetensors", "hf_abc")
    www = _download_headers("https://www.huggingface.co/org/m/resolve/main/x.safetensors", "hf_abc")
    cdn = _download_headers("https://us.aws.cdn.hf.co/repos/x?X-Amz-Signature=1", "hf_abc")
    none = _download_headers("https://huggingface.co/org/m/resolve/main/x.safetensors", "")
    assert hub["Authorization"] == "Bearer hf_abc"
    assert www["Authorization"] == "Bearer hf_abc"
    assert "Authorization" not in cdn and "Authorization" not in none


class _StreamedResponse:
    """What httpx.Client.send(..., stream=True) returns: NOT a context manager, closed explicitly."""

    def __init__(self, status_code, headers, body=b""):
        self.status_code, self.headers, self._body, self.closed = status_code, headers, body, False

    def raise_for_status(self):
        assert self.status_code < 400

    def iter_bytes(self, chunk_size):
        yield self._body

    def close(self):
        self.closed = True


class _FakeHttpxClient:
    """A hub that redirects to the CDN, recording the headers each hop received."""

    def __init__(self, *a, **k):
        self.hops: list[tuple[str, dict]] = []
        self.responses: list[_StreamedResponse] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def build_request(self, method, url, headers=None):
        return (url, dict(headers or {}))

    def send(self, request, stream=False):
        url, headers = request
        self.hops.append((url, headers))
        if url.startswith("https://huggingface.co/"):
            r = _StreamedResponse(302, {"location": "https://us.aws.cdn.hf.co/repos/x?X-Amz-Signature=1"})
        else:
            r = _StreamedResponse(200, {"Content-Length": "5"}, b"bytes")
        self.responses.append(r)
        return r


def test_model_download_streams_through_the_redirect_and_closes_the_response(tmp_path, monkeypatch):
    """The 2026-10-16 failure: `with response:` on a streamed httpx.Response raised TypeError on
    every download. The worker must write the file, report success, send the token to the hub hop
    only, and close the streamed response."""
    import httpx

    from ordo.control.comfyui import ModelDownloads

    _public_dns(monkeypatch)
    fake = _FakeHttpxClient()
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: fake)
    dl = ModelDownloads(lambda: tmp_path, lambda: "hf_abc")

    dl.run("https://huggingface.co/org/m/resolve/main/x.safetensors", "loras", "x.safetensors")

    status = dl.status()
    assert status["success"] is True and status["done"] is True, status["output"]
    assert (tmp_path / "loras" / "x.safetensors").read_bytes() == b"bytes"
    assert [h.get("Authorization") for _, h in fake.hops] == ["Bearer hf_abc", None]
    assert all(r.closed for r in fake.responses)
