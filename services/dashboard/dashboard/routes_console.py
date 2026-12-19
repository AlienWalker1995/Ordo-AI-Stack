"""Endpoints behind the Overview, Services, Models and Performance pages.

Each route fetches what it needs concurrently and hands plain dicts to dashboard.console, which
decides what they mean. The fetchers are small module-level functions so tests can replace them
with payloads in the live shapes; nothing here keeps state of its own.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from dashboard import attention_store, console, diagnostics
from dashboard.services_catalog import load_service_groups

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["console"])

GGUF_DIR = Path(os.environ.get("GGUF_MODELS_DIR", "/gguf-models"))
# The ComfyUI GPU admission gate; empty when comfyui is not enabled (then ComfyUI reads as unavailable).
COMFYUI_URL = os.environ.get("COMFYUI_URL", "").rstrip("/")
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "http://prometheus:9090").rstrip("/")
GRAFANA_URL = os.environ.get("GRAFANA_URL", "http://grafana:3000").rstrip("/")
LLAMACPP_URL = os.environ.get("LLAMACPP_URL", "http://inference-engine-gpu:8080").rstrip("/")
LLAMACPP_CPU_URL = os.environ.get("LLAMACPP_CPU_URL", "http://inference-engine-cpu:8080").rstrip("/")
LLAMACPP_EMBED_URL = os.environ.get("LLAMACPP_EMBED_URL", "http://inference-engine-embed:8080").rstrip("/")

# The Grafana dashboard the Performance page embeds (monitoring/grafana/dashboards), kiosk mode.
GRAFANA_EMBED_PATH = "/grafana/d/ordo-llm-gpu/ordo-performance?orgId=1&kiosk&theme=dark&refresh=10s"

# Model-engine figures, from ops-controller's ordo_engine_* family (ordo/control/engine_metrics.py):
# every engine the registry lists, read the engine's own way, labelled by `engine` (its service).
# Nothing here names an engine. Speeds divide tokens by the time spent on them, so a queue does not
# read as a slow model; prompt work excludes prefix-cache hits.
_ENGINE_RATE_QUERIES = {
    # tokens generated per second now (5 minute rate)
    "output_tps": "sum by (engine) (rate(ordo_engine_output_tokens_total[5m]))",
    # tokens per second while generating, over the last hour
    "generation_tps": ("sum by (engine) (increase(ordo_engine_output_tokens_total[1h]))"
                       " / sum by (engine) (increase(ordo_engine_output_seconds_total[1h]))"),
    # prompt tokens per second while computing prompts, over the last hour
    "prompt_tps": ("sum by (engine) (increase(ordo_engine_prompt_tokens_processed_total[1h]))"
                   " / sum by (engine) (increase(ordo_engine_prompt_seconds_total[1h]))"),
    # share of prompt tokens reused from the prefix cache, over the last hour
    "cache_reuse": ("sum by (engine) (increase(ordo_engine_prompt_tokens_cached_total[1h]))"
                    " / (sum by (engine) (increase(ordo_engine_prompt_tokens_cached_total[1h]))"
                    " + sum by (engine) (increase(ordo_engine_prompt_tokens_processed_total[1h])))"),
    "waiting": "sum by (engine) (ordo_engine_requests_waiting)",
}
# The history the Overview draws: tokens generated per second, one series per engine.
_ENGINE_OUTPUT_SERIES_QUERY = "sum by (engine) (rate(ordo_engine_output_tokens_total[5m]))"

# A switch is one ops-controller call that renders and recreates the changed set in one compose
# call (600s at most there, DockerBackend.recreate_services), so this outlasts it.
_RECREATE_TIMEOUT = 660.0
# ops-controller's GET /doctor runs the open-webui probe, two model-gateway calls of up to 15 s each.
_DOCTOR_TIMEOUT = 45.0


# ---------------------------------------------------------------------------------------------
# fetchers (patched in tests)
# ---------------------------------------------------------------------------------------------

async def _ops_json(path: str, timeout: float = 15.0) -> dict | None:
    from dashboard.app import _ops_request

    code, data = await _ops_request("GET", path, timeout=timeout)
    return data if code == 200 and isinstance(data, dict) else None


async def _host_containers() -> list[dict] | None:
    """Every container on the host (ops-controller GET /containers, a bare list), or None."""
    from dashboard.app import _ops_request

    code, data = await _ops_request("GET", "/containers", timeout=15.0)
    return data if code == 200 and isinstance(data, list) else None


async def _ops_call(method: str, path: str, json: dict | None = None) -> tuple[int, dict]:
    from dashboard.app import _ops_request

    kwargs = {"json": json} if json is not None else {}
    return await _ops_request(method, path, timeout=_RECREATE_TIMEOUT, **kwargs)


async def _get_json(url: str, timeout: float = 10.0, *, dep: str) -> dict | None:
    """GET a dependency's JSON endpoint. A dependency being down is data, not an error page:
    transport failures, 5xx/AUTH answers and unparseable bodies degrade to None, each recorded
    with a DEP-<dep>-* code (dashboard/diagnostics.py). A 4xx other than AUTH means the
    dependency answered — it is up, so it marks ok and still returns None. The dep must be
    named: PROBE keeps its status per target, so a bare "PROBE" would raise from
    diagnostics._status_key on the success path instead of degrading."""
    from dashboard.app import _get_http_client

    target = urlsplit(url).path or url
    started = time.perf_counter()
    try:
        r = await _get_http_client().get(url, timeout=timeout)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000
        # The class name plus the message: str(exc) alone embeds internal hostnames and ports.
        detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        diagnostics.record_failure(dep, diagnostics.classify_failure(exc), detail,
                                   target=target, elapsed_ms=elapsed_ms)
        return None
    elapsed_ms = (time.perf_counter() - started) * 1000
    if r.status_code >= 400:
        kind = diagnostics.classify_failure(status=r.status_code)
        if kind != "HTTP4XX":
            diagnostics.record_failure(dep, kind, f"HTTP {r.status_code} from {target}",
                                       target=target, elapsed_ms=elapsed_ms)
            return None
        # A 4xx other than AUTH means the dependency answered — it is up.
        diagnostics.mark_ok(dep)
        return None
    try:
        data = r.json()
    except (ValueError, UnicodeDecodeError):
        diagnostics.record_failure(dep, "BADPAYLOAD", f"unparseable JSON body from {target}",
                                   target=target, elapsed_ms=elapsed_ms)
        return None
    diagnostics.mark_ok(dep)
    return data


async def _comfy_json(path: str) -> dict | None:
    if not COMFYUI_URL:
        return None
    return await _get_json(f"{COMFYUI_URL}{path}", timeout=10.0, dep="COMFYUI")


async def _hardware() -> dict:
    from dashboard.app import hardware_stats

    return await hardware_stats()


async def _service_cards() -> list[dict]:
    from dashboard.routes_hub import services

    return (await services()).get("services", [])


async def _rag() -> dict:
    from dashboard.app import rag_status

    return await rag_status()


async def _disk_files() -> list[dict]:
    from dashboard.app import _scan_gguf_models

    return await asyncio.to_thread(_scan_gguf_models)


async def _served() -> dict:
    """What each llama.cpp server actually loaded, from its own /v1/models. Each server records
    under its own dep (LLAMACPP-GPU/-CPU/-EMBED): the probes run concurrently, so a shared dep
    would let one blip flip the healthy siblings' status in GET /api/diagnostics."""
    gpu, cpu, embed = await asyncio.gather(
        _get_json(f"{LLAMACPP_URL}/v1/models", 5.0, dep="LLAMACPP-GPU"),
        _get_json(f"{LLAMACPP_CPU_URL}/v1/models", 5.0, dep="LLAMACPP-CPU"),
        _get_json(f"{LLAMACPP_EMBED_URL}/v1/models", 5.0, dep="LLAMACPP-EMBED"),
    )
    return {"gpu": console.served_file(gpu), "cpu": console.served_file(cpu),
            "embed": console.served_file(embed)}


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------

def _containers(services_payload: dict | None) -> dict:
    return {s["id"]: s for s in (services_payload or {}).get("services", []) if s.get("id")}


def _registry(payload: dict | None) -> dict:
    return (payload or {}).get("models", {}) or {}


def _status_line(status_gpu: dict | None, attention: list[dict], host_containers_down: bool = False) -> dict:
    # The Overview adds /api/drift's findings to this count (OverviewPage.jsx `withDrift`).
    if status_gpu is None:
        return {"level": "unknown", "text": "The control plane is not answering"}
    if not attention:
        # Without the host-wide list the counts cover only what was read, so "all normal" would
        # be a claim about containers nobody looked at.
        if host_containers_down:
            return {"level": "warning", "text": "Host containers could not be read"}
        return {"level": "ok", "text": "All systems normal"}
    level = "critical" if any(a["severity"] == "critical" for a in attention) else "warning"
    n = len(attention)
    text = f"{n} thing{'s' if n != 1 else ''} need{'s' if n == 1 else ''} you"
    if host_containers_down:
        # The counts below the line cover only what was read; say so instead of letting the
        # number stand alone, or the gap is invisible whenever anything else needs attention.
        text += " · host containers unread"
    return {"level": level, "text": text}


# ---------------------------------------------------------------------------------------------
# overview + activity
# ---------------------------------------------------------------------------------------------

async def _engine_rates() -> dict[str, dict] | None:
    """engine -> {output_tps, generation_tps, prompt_tps, cache_reuse, waiting}, from Prometheus.
    None when Prometheus cannot be read at all (the monitoring profile is off, or it is down); a
    figure whose own query failed, or that has no samples yet (an engine idle for the window), is
    absent from its engine's dict."""
    names = list(_ENGINE_RATE_QUERIES)
    answers = await asyncio.gather(*(
        _get_json(f"{PROMETHEUS_URL}/api/v1/query?{urlencode({'query': _ENGINE_RATE_QUERIES[n]})}",
                  timeout=10.0, dep="PROMETHEUS")
        for n in names))
    answered = [(n, a) for n, a in zip(names, answers, strict=True) if a and a.get("status") == "success"]
    if not answered:
        return None
    # A figure whose query failed is left out of every engine; the others still show.
    rates: dict[str, dict] = {}
    for name, answer in answered:
        for result in answer.get("data", {}).get("result", []):
            engine = result.get("metric", {}).get("engine")
            try:
                value = float(result["value"][1])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if engine and math.isfinite(value):
                rates.setdefault(engine, {})[name] = round(value, 3 if name == "cache_reuse" else 1)
    return rates


@router.get("/overview")
async def overview() -> dict:
    status, services, registry, hardware, cards, rag, rates, host_containers, managed, history = \
        await asyncio.gather(
            _ops_json("/status"), _ops_json("/services"), _ops_json("/registry/models"),
            _hardware(), _service_cards(), _rag(), _engine_rates(),
            _host_containers(), _ops_json("/projects"), _ops_json("/jobs/history"),
        )
    status_gpu = (status or {}).get("gpu") if status else None
    containers = _containers(services)
    # The same rows the Services page lists: the counts and the attention below cover every
    # container on the host, not only the ordo project.
    rows = console.build_service_table(cards, containers, status_gpu,
                                       control_plane_up=services is not None,
                                       host_containers=host_containers, managed=managed)
    host_rows = [r for r in rows if r["project"] != console.ORDO_PROJECT]
    every_item = console.build_attention(cards, containers, hardware, status_gpu, host_rows=host_rows,
                                         leases=(history or {}).get("history"))
    attention, dismissed = await _apply_dismissals(every_item, _sources_read(
        cards=cards, services=services, host_containers=host_containers, managed=managed,
        hardware=hardware, history=history))
    names = console.service_names(cards)
    engines = console.model_engines(_registry(registry), containers, status_gpu, rates, names)
    return {
        "status": _status_line(status_gpu, attention, host_containers_down=host_containers is None),
        # A one-shot job that finished ("done", exit 0) is not a service that should be up.
        "services": console.service_counts(rows),
        # Whether the rows outside the ordo project could be read at all.
        "host_containers": "up" if host_containers is not None else "down",
        "gpus": console.gpu_cards((hardware or {}).get("gpus") or [], _registry(registry), status_gpu, names),
        # Every model engine, and who answers local-chat now. `rates_available` is False when the
        # speeds could not be read (Prometheus is part of the monitoring profile).
        "engines": engines,
        "chat": console.chat_summary(engines, status_gpu),
        "rates_available": rates is not None,
        "attention": attention,
        # Items a person dismissed; each comes back on its own once its condition clears.
        "attention_dismissed": dismissed,
        "host": {k: (hardware or {}).get(k) for k in
                 ("cpu_pct", "ram_used_gb", "ram_total_gb", "ram_pct",
                  "disk_used_gb", "disk_total_gb", "disk_pct")},
        "knowledge": {"documents": (rag or {}).get("points_count") if (rag or {}).get("ok") else None},
        # Every web UI to open: catalog cards with an Open link and Homepage-labelled containers.
        "apps": console.launcher_apps(cards, host_containers),
        "generated_at": time.time(),
    }


# ---------------------------------------------------------------------------------------------
# attention dismissals
# ---------------------------------------------------------------------------------------------

def _dismissals_path() -> Path:
    from dashboard.app import DASHBOARD_DATA_PATH

    return DASHBOARD_DATA_PATH / attention_store.FILE_NAME


# Serialises the read-modify-write of the dismissals file between overview polls and clicks.
_dismissals_lock = asyncio.Lock()


def _sources_read(*, cards, services, host_containers, managed, hardware, history) -> set[str]:
    """The attention sources (console.ATTENTION_SOURCES) this poll actually read. A source that
    failed reports none of its conditions, which must not read as every one of them clearing."""
    hardware = hardware or {}
    read = {
        "cards": bool(cards),
        "services": services is not None,
        # A foreign container's verdict comes from the host list, or the managed project's own row.
        "host": host_containers is not None and managed is not None,
        # hardware_stats always answers, with None for a metric it could not read.
        "disk": hardware.get("disk_pct") is not None,
        "memory": hardware.get("ram_pct") is not None,
        "history": history is not None,
    }
    return {source for source, ok in read.items() if ok}


def _load_and_prune(items: list[dict], read: set[str]) -> dict:
    path = _dismissals_path()
    dismissed = attention_store.load(path)
    kept = console.prune_dismissals(dismissed, items, read)
    if kept != dismissed:
        try:
            attention_store.save(path, kept)
            diagnostics.mark_ok("FS")
        except OSError as e:
            # Degrade, don't 500: this poll's answer is still right, and the next one prunes again.
            diagnostics.record_failure("FS", "UNWRITABLE", f"{type(e).__name__}: {e.strerror or e}",
                                       target=attention_store.FILE_NAME, elapsed_ms=0)
    return kept


def _dismiss(item_id: str) -> None:
    path = _dismissals_path()
    dismissed = attention_store.load(path)
    dismissed[item_id] = time.time()
    try:
        attention_store.save(path, dismissed)
        # A write that lands means the volume answers again: clear the recorded failure the
        # way the polls' pruning does.
        diagnostics.mark_ok("FS")
    except OSError as e:
        # A failed write on a click surfaces to the person who clicked: answer it like the
        # other dependency failures in this file (503 + clear detail), and record it in
        # diagnostics so an unwritable volume is visible even when the polls' pruning
        # removes nothing.
        diagnostics.record_failure("FS", "UNWRITABLE", f"{type(e).__name__}: {e.strerror or e}",
                                   target=attention_store.FILE_NAME, elapsed_ms=0)
        raise HTTPException(status_code=503, detail="The data volume could not be written, so the item is still listed")


def _restore(item_id: str) -> None:
    path = _dismissals_path()
    dismissed = attention_store.load(path)
    if dismissed.pop(item_id, None) is not None:
        try:
            attention_store.save(path, dismissed)
            # A write that lands means the volume answers again: clear the recorded failure
            # the way the polls' pruning does.
            diagnostics.mark_ok("FS")
        except OSError as e:
            # Same as _dismiss: 503 + clear detail, and the failure lands in diagnostics.
            diagnostics.record_failure("FS", "UNWRITABLE", f"{type(e).__name__}: {e.strerror or e}",
                                       target=attention_store.FILE_NAME, elapsed_ms=0)
            raise HTTPException(status_code=503, detail="The data volume could not be written, so the item is still dismissed")


async def _apply_dismissals(items: list[dict], read: set[str]) -> tuple[list[dict], list[dict]]:
    # File I/O runs off the event loop: this is on every overview poll.
    async with _dismissals_lock:
        dismissed = await asyncio.to_thread(_load_and_prune, items, read)
    return console.split_dismissed(items, dismissed)


class AttentionBody(BaseModel):
    id: str = Field(min_length=1, max_length=300)

    @field_validator("id")
    @classmethod
    def _names_a_known_kind(cls, value: str) -> str:
        # Only ids build_attention can produce: a junk or mistyped id would never be pruned (its
        # source is unknown), so the dismissals file would keep it for good.
        kind = value.split(":", 1)[0]
        if kind not in console.ATTENTION_SOURCES:
            raise ValueError(f"not an attention item id: its kind {kind!r} is not one of "
                             f"{sorted(console.ATTENTION_SOURCES)}")
        return value


@router.post("/attention/dismiss")
async def dismiss_attention(body: AttentionBody) -> dict:
    """Hide one attention item until its condition clears."""
    async with _dismissals_lock:
        await asyncio.to_thread(_dismiss, body.id)
    return {"ok": True}


@router.post("/attention/restore")
async def restore_attention(body: AttentionBody) -> dict:
    """List a dismissed item again."""
    async with _dismissals_lock:
        await asyncio.to_thread(_restore, body.id)
    return {"ok": True}


@router.get("/drift")
async def drift() -> dict:
    """What `ordo doctor` would flag, from ops-controller's read-only GET /doctor (the same checks,
    judged by the same functions). Polled slower than /overview: each call probes open-webui."""
    return console.drift(await _ops_json("/doctor", timeout=_DOCTOR_TIMEOUT))


@router.get("/activity")
async def activity(limit: int = Query(25, ge=1, le=100)) -> dict:
    history, audit, renders = await asyncio.gather(
        _ops_json("/jobs/history"), _ops_json("/audit?limit=100"), _comfy_json("/history?max_items=40"),
    )
    # Card names come from the static catalog: this polls every 15 s, and probing every service's
    # health only to name a lease holder would cost a request per service per poll.
    from dashboard.services_catalog import visible_services

    items = console.merge_activity(
        (history or {}).get("history", []), (audit or {}).get("entries", []),
        console.summarise_renders(renders or {}, 40), limit, names=console.service_names(visible_services()),
    )
    return {"items": items}


# ---------------------------------------------------------------------------------------------
# services
# ---------------------------------------------------------------------------------------------

@router.get("/services/table")
async def services_table() -> dict:
    cards, services, status, host_containers, managed = await asyncio.gather(
        _service_cards(), _ops_json("/services"), _ops_json("/status"), _host_containers(),
        _ops_json("/projects"),
    )
    control_plane_up = services is not None
    rows = console.build_service_table(cards, _containers(services), (status or {}).get("gpu"),
                                       control_plane_up=control_plane_up, host_containers=host_containers,
                                       managed=managed, groups=load_service_groups())
    # host_containers: whether the rows outside the ordo project could be read at all.
    return {"rows": rows, "control_plane": "up" if control_plane_up else "down",
            "host_containers": "up" if host_containers is not None else "down"}


# ---------------------------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------------------------

@router.get("/models")
async def models() -> dict:
    """The engines (the registry's, as on the Overview, without speeds: the Overview carries
    those), the catalog and the model files on disk."""
    model_config, served, disk, registry, services, status = await asyncio.gather(
        _ops_json("/model-config"), _served(), _disk_files(), _ops_json("/registry/models"),
        _ops_json("/services"), _ops_json("/status"),
    )
    if model_config is None:
        raise HTTPException(status_code=503, detail="The control plane is not answering")
    status_gpu = (status or {}).get("gpu") if status else None
    from dashboard.services_catalog import visible_services

    engines = console.model_engines(_registry(registry), _containers(services), status_gpu, None,
                                    console.service_names(visible_services()))
    return {"engines": engines, **console.model_files(model_config, served, disk)}


class SwitchBody(BaseModel):
    model: str


# One switch at a time: two interleaving would render one model and recreate for another.
_switch_lock = asyncio.Lock()


@router.post("/models/switch")
async def switch_model(body: SwitchBody) -> dict:
    """Switch the GPU chat model the one safe way: name a catalog entry in the source, and let the
    control plane render it and recreate exactly what the render changed (ops-controller
    `POST /model-config`). Never an .env edit, which the next render would silently undo and which
    skips the entry's sampler, projector and context."""
    if _switch_lock.locked():
        raise HTTPException(status_code=409, detail="A model switch is already in progress")
    async with _switch_lock:
        return await _switch(body)


async def _switch(body: SwitchBody) -> dict:
    model_config, disk = await asyncio.gather(_ops_json("/model-config"), _disk_files())
    if model_config is None:
        raise HTTPException(status_code=503, detail="The control plane is not answering")
    entry = next((m for m in model_config.get("available", []) if m.get("id") == body.model), None)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"'{body.model}' is not in the model catalog")
    if entry.get("file") not in {f.get("name") for f in disk}:
        raise HTTPException(status_code=409, detail=f"'{body.model}' is not downloaded: "
                                                    f"{entry.get('file')} is not on disk")
    # Recreating llama.cpp while a render holds the GPU would load the model onto the leased
    # card: two tenants on one GPU is how the host crashed on 2026-08-08. The control plane's apply
    # refuses that too (and rolls the source back); refusing here first leaves the source untouched.
    # Unknown is refused as well.
    status = await _ops_json("/status")
    if status is None:
        raise HTTPException(status_code=503, detail="The control plane did not report GPU state; not switching")
    gpu = status.get("gpu") or {}
    if gpu.get("running") or gpu.get("evicted_residents"):
        raise HTTPException(status_code=409, detail="A render has the GPU right now; switch after it finishes")
    # The same hazard without a lease: another chat model has this one's slot on the card, and the
    # switch would start this one beside it. The control plane refuses that as well.
    if gpu.get("displaced_residents"):
        raise HTTPException(status_code=409, detail="Another chat model has the GPU right now; switch once "
                                                    "the GPU chat model is back on it")
    # One call: the control plane writes the source, renders, and recreates the changed set. When
    # the apply fails it restores the previous source and re-applies it, and says so in the error.
    code, result = await _ops_call("POST", "/model-config", {"model": body.model})
    if code != 200:
        # A 409 is the control plane refusing the switch (a model file missing from the volume, a
        # GPU lease, a substrate mismatch): the operator's to resolve, so it reaches the page as a
        # refusal.
        raise HTTPException(status_code=409 if code == 409 else 502,
                            detail=result.get("error") or result.get("detail") or f"switch failed ({code})")
    applied = result.get("apply")
    if not isinstance(applied, dict):
        raise HTTPException(status_code=502, detail="The control plane rendered the switch but did not apply it "
                                                    "(an ops-controller older than this dashboard): run "
                                                    "`ordo apply` on the host")
    return {"ok": True, "active_model": result.get("active_model"), "ctx_size": result.get("ctx_size"),
            "recreated": applied.get("recreated") or [],
            "restart_required_on_host": applied.get("restart_required_on_host") or [],
            "host_command": applied.get("host_command")}


class DeleteBody(BaseModel):
    file: str


@router.post("/models/delete")
async def delete_model(body: DeleteBody) -> dict:
    name = (body.file or "").strip()
    if (not name or "/" in name or "\\" in name or ".." in name
            or not name.lower().endswith(console.CHAT_MODEL_SUFFIXES)):
        raise HTTPException(status_code=400, detail="Name a single .gguf or .ninfer file")
    # A switch checks the file is on disk and then loads it; a delete in between would pull it
    # out from under the recreate.
    if _switch_lock.locked():
        raise HTTPException(status_code=409, detail="A model switch is in progress; delete after it finishes")
    async with _switch_lock:
        return await _delete(name)


async def _delete(name: str) -> dict:
    served, model_config = await asyncio.gather(_served(), _ops_json("/model-config"))
    # Every unknown refuses: a file is only deletable when every server's dependency is known.
    # `model_files` is the render's list of what every model server loads; a control plane too
    # old to send it cannot say.
    if model_config is None or "model_files" not in model_config:
        raise HTTPException(status_code=503, detail="The control plane did not answer; cannot tell which files are in use")
    in_use = console.in_use_files(served, model_config)
    if name in in_use:
        raise HTTPException(status_code=409, detail=f"{name} is in use by a running model server")
    path = GGUF_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"{name} is not on disk")
    path.unlink()
    logger.info("MODEL_DELETED file=%s", name)
    return {"ok": True, "deleted": name}


# ---------------------------------------------------------------------------------------------
# performance
# ---------------------------------------------------------------------------------------------

@router.get("/perf/series")
async def perf_series(hours: int = Query(24, ge=1, le=168)) -> dict:
    """Tokens generated per second by every measured engine, keyed by engine (its service)."""
    end = int(time.time())
    start = end - hours * 3600
    step = max(60, hours * 3600 // 288)
    query = urlencode({"query": _ENGINE_OUTPUT_SERIES_QUERY, "start": start, "end": end, "step": step})
    data = await _get_json(f"{PROMETHEUS_URL}/api/v1/query_range?{query}", timeout=15.0, dep="PROMETHEUS")
    if not data or data.get("status") != "success":
        return {"available": False, "series": {}}
    series: dict[str, list[list[Any]]] = {}
    for result in data.get("data", {}).get("result", []):
        engine = result.get("metric", {}).get("engine")
        if engine:
            series[engine] = [[int(t), round(float(v), 2)] for t, v in result.get("values", [])]
    return {"available": True, "series": series}


@router.get("/perf/grafana")
async def perf_grafana() -> dict:
    health = await _get_json(f"{GRAFANA_URL}/api/health", timeout=5.0, dep="GRAFANA")
    return {"available": bool(health and health.get("database") == "ok"), "path": GRAFANA_EMBED_PATH}
