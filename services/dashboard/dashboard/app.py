"""Ordo AI Stack Dashboard — unified model management and service hub."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode, urlparse

# Lock for shared mutable state accessed from both async handlers and background threads
_state_lock = threading.Lock()

import psutil

logger = logging.getLogger(__name__)

# uvicorn configures its own loggers only, so the root logger has no handler and this app's INFO
# and DEBUG records are dropped. Give the root a WARNING handler once: dependency failures log
# through it (dashboard/diagnostics.py).
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")

import httpx as _httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool
from starlette.middleware.gzip import GZipMiddleware

from dashboard import auth, diagnostics, live_work
from dashboard.console import CHAT_MODEL_SUFFIXES
from dashboard.routes_auth import router as auth_router
from dashboard.routes_console import LLAMACPP_CPU_URL
from dashboard.routes_console import router as console_router
from dashboard.routes_hub import router as hub_router
from dashboard.routes_orchestration import router as orchestration_router
from dashboard.secret_env import read_secret
from dashboard.services_catalog import OPS_SERVICE_MAP

# Persistent httpx client — connection pooling avoids per-request TCP handshake overhead.
_http_client: _httpx.AsyncClient | None = None


def _get_http_client() -> _httpx.AsyncClient:
    """Return the shared async HTTP client (created in lifespan)."""
    assert _http_client is not None, "HTTP client not initialised — is lifespan running?"
    return _http_client


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _http_client
    _http_client = _httpx.AsyncClient(
        timeout=30.0,
        limits=_httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )
    try:
        yield
    finally:
        await _http_client.aclose()
        _http_client = None


app = FastAPI(title="Ordo AI Stack Dashboard", version="1.0.0", lifespan=_lifespan)
app.include_router(auth_router)
app.include_router(console_router)
app.include_router(hub_router)
app.include_router(orchestration_router)


@app.exception_handler(Exception)
async def _global_exception_handler(request: Request, exc: Exception):
    """Catch unhandled exceptions — log the traceback but return a safe 500 to the client."""
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    # An exception unwinds past the trace middleware (which has reset its ContextVar by then), so
    # the id comes from request.state; the 500 stamps its own header and body.
    trace = getattr(request.state, "trace_id", None) or diagnostics.current_trace_id()
    return JSONResponse(status_code=500, content={"detail": "Internal server error", "trace_id": trace},
                        headers={"X-Trace-Id": trace})


@app.exception_handler(diagnostics.DependencyHTTPException)
async def _dependency_error_handler(request: Request, exc: diagnostics.DependencyHTTPException):
    """An HTTP error a recorded dependency failure caused: detail as usual, plus its DEP code."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code},
                        headers=exc.headers)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Add CSP and security headers to reduce XSS token theft risk."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "  # unsafe-inline: React emits inline style={{…}}
        "font-src 'self'; "
        "script-src 'self'; "  # Vite build emits only external hashed ES modules — no inline scripts
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    return response


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Require a principal for state-changing and ops-forwarding /api/* routes (dashboard/auth.py)."""
    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)
    # /api/work/events: require THROUGHPUT_RECORD_TOKEN when set (model-gateway internal)
    if path == "/api/work/events":
        token = read_secret("THROUGHPUT_RECORD_TOKEN")
        if token and not hmac.compare_digest(request.headers.get("X-Throughput-Token", ""), token):
            return JSONResponse(status_code=401, content={"detail": "Invalid or missing X-Throughput-Token"})
        return await call_next(request)
    if not auth.requires_principal(request.method, path):
        return await call_next(request)
    who = await auth.request_principal(request)
    # The SSO cookie covers every host of the edge's domain and rides a same-site form post, so a
    # page on another host could act with the operator's session. Browsers always send
    # Sec-Fetch-Site; a bearer caller is not a browser session.
    if (who not in (None, "ops-controller-bearer") and request.method.upper() not in auth.SAFE_METHODS
            and request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none")):
        logger.warning("CROSS_SITE_REFUSED path=%s method=%s", path, request.method)
        return JSONResponse(status_code=403, content={"detail": "This action must come from the dashboard's own page."})
    if who is None:
        peer_ip = request.client.host if request.client else None
        logger.warning("AUTH_FAIL path=%s method=%s src=%s", path, request.method, peer_ip or "unknown")
        how = "Sign in with the link `ordo up` printed" if auth.local_mode() else "Sign in through the SSO edge"
        return JSONResponse(
            status_code=401,
            content={"detail": f"{how}, or send Authorization: Bearer <OPS_CONTROLLER_TOKEN>"},
        )
    return await call_next(request)


# A sane inbound X-Request-ID is reused as the trace id so an operator can correlate their own
# calls; anything else gets a fresh one. It is correlation metadata, not authentication: any
# client may set it (spoofable/collidable) — the regex only bounds length and charset against
# log injection.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


@app.middleware("http")
async def trace_middleware(request: Request, call_next):
    """Mint (or reuse) the request's trace id and stamp X-Trace-Id on every response.

    Defined after auth_middleware in source order, so it wraps OUTSIDE it (the decorators wrap in
    reverse): 401s from the auth middleware carry the header too. The global 500 handler stamps
    its own, because an exception unwinds past this middleware.
    """
    inbound = request.headers.get("X-Request-ID", "").strip()
    trace = inbound if _REQUEST_ID_RE.fullmatch(inbound) else diagnostics.new_trace_id()
    # request.state outlives the ContextVar: an exception unwinds past this middleware (which has
    # reset the var by then), and the global 500 handler reads the id back from here.
    request.state.trace_id = trace
    token = diagnostics.set_trace_id(trace)
    try:
        response = await call_next(request)
    finally:
        diagnostics.reset_trace_id(token)
    response.headers["X-Trace-Id"] = trace
    return response


# GZip compression for text responses (JSON payloads, the HTML shell, JS/CSS assets).
# add_middleware inserts at the outermost position, so it wraps the auth/security http
# middlewares and compresses the final response body after they run. minimum_size=500
# skips tiny payloads (401 bodies, small JSON) where compression is net-negative.
# There are NO streaming/SSE endpoints in this app (grep: no StreamingResponse /
# EventSourceResponse / text/event-stream; the only `yield` is the lifespan cm), so
# response buffering is not a concern; Starlette's GZipMiddleware also streams-compresses
# StreamingResponse chunk-by-chunk rather than buffering, were one ever added.
app.add_middleware(GZipMiddleware, minimum_size=500)


MODEL_GATEWAY_URL = os.environ.get("MODEL_GATEWAY_URL", "http://model-gateway:11435").rstrip("/")
MODEL_GATEWAY_API_KEY = read_secret("MODEL_GATEWAY_API_KEY") or read_secret("LITELLM_MASTER_KEY")


def _model_gateway_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if MODEL_GATEWAY_API_KEY:
        headers["Authorization"] = f"Bearer {MODEL_GATEWAY_API_KEY}"
    return headers

# --- LLM (llama.cpp / GGUF) ---


_GGUF_MODELS_DIR = Path(os.environ.get("GGUF_MODELS_DIR", "/gguf-models"))


def _scan_gguf_models() -> list[dict]:
    """Return every chat model file on disk (.gguf and .ninfer) with its size."""
    models = []
    try:
        for p in sorted(_GGUF_MODELS_DIR.iterdir()):
            if p.suffix.lower() in CHAT_MODEL_SUFFIXES and p.is_file():
                st = p.stat()
                models.append({"name": p.name, "size": st.st_size, "modified_at": int(st.st_mtime)})
    except OSError as e:
        logger.warning("GGUF model scan failed: %s", e)
    return models


DASHBOARD_DATA_PATH = Path(os.environ.get("DASHBOARD_DATA_PATH", "./data/dashboard")).resolve()
DASHBOARD_DATA_PATH.mkdir(parents=True, exist_ok=True)


# --- Live model work (dashboard/live_work.py). In memory only: a restart starts empty. ---

_work_store = live_work.WorkStore()
_CPU_SLOTS_TIMEOUT = 2.0
_CPU_SLOTS_CACHE_TTL = 2.0
_cpu_slots_cache: dict = {"checked": 0.0, "value": None}


class WorkEventRequest(BaseModel):
    event: Literal["started", "ended"]
    call_id: str = Field(min_length=1, max_length=128)
    caller: str = Field(default="", max_length=64)
    model_group: str = Field(default="", max_length=256)
    model: str = Field(default="", max_length=256)
    deployment: str = Field(default="", max_length=64)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    outcome: Literal["ok", "error"] = "ok"
    error: str | None = Field(default=None, max_length=128)
    started_at: float | None = Field(default=None, ge=0)
    ended_at: float | None = Field(default=None, ge=0)
    fallback: StrictBool = False


@app.post("/api/work/events")
async def work_events(req: WorkEventRequest):
    """A model gateway request started or ended (throughput_callback.py). Fire-and-forget."""
    event = req.model_dump()
    if req.event == "started":
        _work_store.started(event, time.time())
    else:
        _work_store.ended(event, time.time())
    return {"ok": True}


async def _cpu_prefill() -> dict:
    """The CPU engine's prefill progress from llama.cpp GET /slots, cached for 2 s. The GPU engine
    (NInfer) serves no /slots, so its in-flight work comes from the gateway's events alone."""
    now = time.monotonic()
    if _cpu_slots_cache["value"] is not None and now - _cpu_slots_cache["checked"] < _CPU_SLOTS_CACHE_TTL:
        return _cpu_slots_cache["value"]
    progress = None
    try:
        response = await _get_http_client().get(f"{LLAMACPP_CPU_URL}/slots", timeout=_CPU_SLOTS_TIMEOUT)
        response.raise_for_status()
        progress = live_work.slots_progress(response.json())
    except Exception as exc:
        logger.debug("CPU engine /slots unavailable: %s", exc)
    if progress is None:
        value = {"available": False, "processing": False, "prompt_tokens": 0, "processed": 0, "cached": 0}
    else:
        value = {"available": True, **progress}
    _cpu_slots_cache.update(checked=now, value=value)
    return value


@app.get("/api/work")
async def work():
    """Requests in flight on the local engines and, per caller, the last five minutes."""
    body = _work_store.snapshot(time.time())
    for engine in body["engines"].values():
        engine["prefill"] = None
    # Read the CPU engine (the one LLAMACPP_CPU_URL names) only while it is serving something.
    cpu = body["engines"].get(urlparse(LLAMACPP_CPU_URL).hostname or "")
    if cpu:
        cpu["prefill"] = await _cpu_prefill()
    return body


# Embedding models don't support chat completions — exclude from throughput benchmark
_EMBED_MODEL_PATTERNS = ("embed", "bge", "mxbai", "arctic-embed", "granite-embedding", "paraphrase-multilingual")


def _is_embedding_model(name: str) -> bool:
    n = name.lower()
    return any(p in n for p in _EMBED_MODEL_PATTERNS)


class ThroughputBenchmarkRequest(BaseModel):
    model: str = ""


@app.post("/api/throughput/benchmark")
async def throughput_benchmark(req: ThroughputBenchmarkRequest):
    """Run a quick benchmark via model-gateway /v1/chat/completions."""
    model = req.model.strip() or "local-chat"
    if _is_embedding_model(model):
        raise HTTPException(
            status_code=400,
            detail=f"Model '{model}' is an embedding model and does not support text generation. Choose an LLM (e.g. local-chat).",
        )
    prompt = "Say 'ok' and nothing else."
    url = f"{MODEL_GATEWAY_URL.rstrip('/')}/v1/chat/completions"
    started = time.perf_counter()
    try:
        r = await _get_http_client().post(
            url,
            headers=_model_gateway_headers(),
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 16,
                "stream": False,
            },
            timeout=60.0,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        if r.status_code < 400:
            try:
                data = r.json()
            except (ValueError, UnicodeDecodeError):
                code = diagnostics.record_failure("GATEWAY", "BADPAYLOAD", "unparseable JSON response",
                                                  target="/v1/chat/completions", elapsed_ms=elapsed_ms)
                raise diagnostics.DependencyHTTPException(502, "Model gateway returned invalid JSON", code)
            diagnostics.mark_ok("GATEWAY")
        elif r.status_code == 400:
            # A 400 means the gateway answered (a bad model name, for instance): mark it ok and
            # pass the gateway's own message through.
            diagnostics.mark_ok("GATEWAY")
            try:
                err = r.json()
                error_obj = err.get("error", err)
                if isinstance(error_obj, dict):
                    msg = error_obj.get("message") or error_obj.get("error") or r.text or "Bad request"
                else:
                    msg = str(error_obj) or r.text or "Bad request"
            except (ValueError, UnicodeDecodeError, KeyError):
                msg = r.text or "Bad request"
            raise HTTPException(status_code=400, detail=f"Model gateway: {msg}")
        else:
            kind = diagnostics.classify_failure(status=r.status_code)
            detail = f"Model gateway answered HTTP {r.status_code}"
            if kind == "HTTP4XX":
                diagnostics.mark_ok("GATEWAY")
                raise HTTPException(status_code=502, detail=detail)
            code = diagnostics.record_failure("GATEWAY", kind, f"HTTP {r.status_code}",
                                              target="/v1/chat/completions", elapsed_ms=elapsed_ms)
            raise diagnostics.DependencyHTTPException(502, detail, code)
    except HTTPException:
        raise
    except Exception as e:
        elapsed_ms = (time.perf_counter() - started) * 1000
        code = diagnostics.record_failure("GATEWAY", diagnostics.classify_failure(e),
                                          f"{type(e).__name__}: {e}", target="/v1/chat/completions",
                                          elapsed_ms=elapsed_ms)
        raise diagnostics.DependencyHTTPException(502, f"Model gateway request failed: {e}", code) from e

    usage = data.get("usage", {}) if isinstance(data, dict) else {}
    eval_count = int(usage.get("completion_tokens") or 0)
    prompt_eval_count = int(usage.get("prompt_tokens") or 0)
    elapsed_sec = max(elapsed_ms / 1000, 0.001)

    # Prefer server-reported eval speed when available (avoids network overhead inflation)
    timings = data.get("timings", {}) if isinstance(data, dict) else {}
    if isinstance(timings, dict) and timings.get("predicted_per_second"):
        output_tokens_per_sec = float(timings["predicted_per_second"])
    else:
        output_tokens_per_sec = eval_count / elapsed_sec if eval_count > 0 else 0
    input_tokens_per_sec = prompt_eval_count / elapsed_sec if prompt_eval_count > 0 else 0

    payload = {
        "ok": True,
        "model": model,
        "prompt_tokens": prompt_eval_count,
        "output_tokens": eval_count,
        "output_tokens_per_sec": round(output_tokens_per_sec, 1),
        "input_tokens_per_sec": round(input_tokens_per_sec, 1),
        "eval_duration_ms": round(elapsed_ms, 1),
        "load_duration_ms": 0.0,
        "total_duration_ms": round(elapsed_ms, 1),
    }
    return payload


# --- Ops Controller proxy ---

OPS_CONTROLLER_URL = os.environ.get("OPS_CONTROLLER_URL", "http://ops-controller:9000")
OPS_CONTROLLER_TOKEN = read_secret("OPS_CONTROLLER_TOKEN")


async def _ops_request(
    method: str,
    path: str,
    *,
    timeout: float = 30.0,
    **kwargs,
) -> tuple[int, dict]:
    """Proxy request to ops controller. Returns (status_code, json_body); see _ops_request_coded."""
    status, data, _code = await _ops_request_coded(method, path, timeout=timeout, **kwargs)
    return status, data


async def _ops_request_coded(
    method: str,
    path: str,
    *,
    timeout: float = 30.0,
    **kwargs,
) -> tuple[int, dict, str | None]:
    """Proxy request to ops controller. Returns (status_code, json_body, dep_code).
    Sends X-Request-ID (the request's trace id, unless a caller overrides it) for audit
    correlation, and records every failure with a DEP-OPS-* code (dashboard/diagnostics.py);
    a success — including a 4xx other than AUTH, which means the controller answered — marks OPS ok.
    dep_code is the DEP code of the failure it recorded, None when it recorded none (_ops_proxy
    passes it to the page).
    """
    if not OPS_CONTROLLER_TOKEN:
        code = diagnostics.record_failure("OPS", "NOTCONFIGURED", "OPS_CONTROLLER_TOKEN not set",
                                          target=path, elapsed_ms=0.0)
        return 503, {"detail": "OPS_CONTROLLER_TOKEN not configured"}, code
    url = f"{OPS_CONTROLLER_URL.rstrip('/')}{path}"
    extra = kwargs.pop("headers", {})
    # The trace id is the default; a caller may override it (the same convention as X-Actor below).
    extra = {"X-Request-ID": diagnostics.current_trace_id(), **extra}
    # X-Actor names the caller in ops-controller's audit log; a caller may override it.
    headers = {"Authorization": f"Bearer {OPS_CONTROLLER_TOKEN}", "X-Actor": "dashboard", **extra}
    started = time.perf_counter()
    try:
        r = await _get_http_client().request(method, url, headers=headers, timeout=timeout, **kwargs)
    except _httpx.TimeoutException:
        elapsed_ms = (time.perf_counter() - started) * 1000
        detail = f"ops-controller did not answer {method} {path} within {timeout:g} s"
        if method != "GET":
            detail += "; the action may still be running, so check the service before retrying"
        code = diagnostics.record_failure("OPS", "TIMEOUT", detail, target=path, elapsed_ms=elapsed_ms)
        return 503, {"detail": detail}, code
    except Exception as e:
        elapsed_ms = (time.perf_counter() - started) * 1000
        # The class name plus the message: str(e) alone embeds internal hostnames and ports.
        detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        code = diagnostics.record_failure("OPS", diagnostics.classify_failure(e), detail,
                                          target=path, elapsed_ms=elapsed_ms)
        # Reuse the sanitized detail in the body too: the raw exception text is exactly what
        # embeds internal hostnames and ports.
        return 503, {"detail": diagnostics.sanitize_detail(detail)}, code
    elapsed_ms = (time.perf_counter() - started) * 1000
    try:
        data = r.json()
    except (ValueError, UnicodeDecodeError):
        data = {"detail": r.text or "Unknown error"}
        if 400 <= r.status_code < 500 and r.status_code not in (401, 403):
            # A non-AUTH 4xx means ops-controller answered — it is up, so mark ok and pass the
            # body through, matching the parseable path below.
            diagnostics.mark_ok("OPS")
            return r.status_code, data, None
        # An unparseable body is a BADPAYLOAD failure on its own; only an unparseable 5xx/AUTH
        # keeps the status kind.
        kind = "BADPAYLOAD" if r.status_code < 500 and r.status_code not in (401, 403) \
            else diagnostics.classify_failure(status=r.status_code)
        code = diagnostics.record_failure(
            "OPS", kind, f"unparseable JSON body from {method} {path} (HTTP {r.status_code})",
            target=path, elapsed_ms=elapsed_ms)
        return r.status_code, data, code
    code = None
    if r.status_code >= 400:
        kind = diagnostics.classify_failure(status=r.status_code)
        if kind == "HTTP4XX":
            # A 4xx other than AUTH means ops-controller answered — it is up, so mark ok.
            diagnostics.mark_ok("OPS")
        else:
            code = diagnostics.record_failure("OPS", kind, f"HTTP {r.status_code} from {method} {path}",
                                              target=path, elapsed_ms=elapsed_ms)
    else:
        diagnostics.mark_ok("OPS")
    return r.status_code, data, code


# One docker start/stop/restart is 60 s at most in ops-controller (DockerBackend), and an owner
# with netns members runs one more per member, so a lifecycle call outlasts several of them.
_LIFECYCLE_TIMEOUT = 180.0
_LOGS_TIMEOUT = 15.0


def _ops_error_detail(code: int, data: dict) -> str:
    """The reason a failed ops-controller call gives. ops-controller answers `{"error": ...}`
    (ordo/control/responses.py) and `_ops_request` its own failures as `{"detail": ...}`; a body
    with neither is passed on as its JSON text and logged, never dropped."""
    for key in ("detail", "error"):
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, str) and value:
            return value
    logger.warning("ops-controller answered %s without a reason: %r", code, data)
    return f"ops-controller answered HTTP {code}: {json.dumps(data)}"


async def _ops_proxy(method: str, path: str, request: Request, *, timeout: float, **kwargs) -> dict:
    """An ops-controller call whose failure reaches the page as an HTTPException with its reason,
    and with the DEP code when _ops_request recorded the failure."""
    status, data, dep_code = await _ops_request_coded(method, path, timeout=timeout, **kwargs)
    if status >= 400:
        detail = _ops_error_detail(status, data)
        if dep_code:
            raise diagnostics.DependencyHTTPException(status, detail, dep_code)
        raise HTTPException(status_code=status, detail=detail)
    return data


@app.post("/api/ops/services/{service_id}/start")
async def ops_start(service_id: str, request: Request):
    """Start a service via ops controller."""
    ops_id = OPS_SERVICE_MAP.get(service_id, service_id)
    return await _ops_proxy(
        "POST", f"/services/{ops_id}/start", request, timeout=_LIFECYCLE_TIMEOUT, json={"confirm": True}
    )


@app.post("/api/ops/services/{service_id}/stop")
async def ops_stop(service_id: str, request: Request):
    """Stop a service via ops controller."""
    ops_id = OPS_SERVICE_MAP.get(service_id, service_id)
    return await _ops_proxy(
        "POST", f"/services/{ops_id}/stop", request, timeout=_LIFECYCLE_TIMEOUT, json={"confirm": True}
    )


@app.post("/api/ops/services/{service_id}/restart")
async def ops_restart(service_id: str, request: Request):
    """Restart a service via ops controller."""
    ops_id = OPS_SERVICE_MAP.get(service_id, service_id)
    return await _ops_proxy(
        "POST", f"/services/{ops_id}/restart", request, timeout=_LIFECYCLE_TIMEOUT, json={"confirm": True}
    )


# ops-controller's logs routes take `tail` (1-1000 lines, default 200) and `since` (the previous
# answer's `last_ts`, exclusive) and answer the newest tail with that cursor
# (ordo/control/logs.py); the proxy caps `tail` at the same 1000.
_LOGS_TAIL_MAX = 1000


def _logs_query(tail: str | None, since: str | None) -> str:
    """The query string the logs proxies forward, or a 400 for a tail or since ops would refuse."""
    try:
        lines = 100 if tail is None else int(tail)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"tail must be an integer, got {tail!r}") from None
    if not 1 <= lines <= _LOGS_TAIL_MAX:
        raise HTTPException(status_code=400, detail=f"tail must be between 1 and {_LOGS_TAIL_MAX}, got {lines}")
    params = {"tail": lines}
    if since is not None:
        if not since.strip():
            raise HTTPException(status_code=400, detail="since must not be empty")
        params["since"] = since
    return urlencode(params)


@app.get("/api/ops/services/{service_id}/logs")
async def ops_logs(service_id: str, request: Request, tail: str | None = None, since: str | None = None):
    """Get service logs via ops controller."""
    ops_id = OPS_SERVICE_MAP.get(service_id, service_id)
    query = _logs_query(tail, since)
    return await _ops_proxy("GET", f"/services/{ops_id}/logs?{query}", request, timeout=_LOGS_TIMEOUT)


# A container of a managed project (another compose project listed in `managed_projects:`):
# ordo/control/managed_projects.py answers its logs and a confirmed, rate-limited restart.
@app.get("/api/ops/projects/{project}/containers/{name}/logs")
async def ops_project_container_logs(
    project: str, name: str, request: Request, tail: str | None = None, since: str | None = None
):
    """Get a managed-project container's logs via ops controller."""
    query = _logs_query(tail, since)
    path = f"/projects/{quote(project, safe='')}/containers/{quote(name, safe='')}/logs?{query}"
    return await _ops_proxy("GET", path, request, timeout=_LOGS_TIMEOUT)


@app.post("/api/ops/projects/{project}/containers/{name}/restart")
async def ops_project_container_restart(project: str, name: str, request: Request):
    """Restart a managed-project container via ops controller."""
    path = f"/projects/{quote(project, safe='')}/containers/{quote(name, safe='')}/restart"
    return await _ops_proxy("POST", path, request, timeout=_LIFECYCLE_TIMEOUT, json={"confirm": True})


# --- RAG ---

QDRANT_URL = os.environ.get("QDRANT_URL", "http://qdrant:6333")
RAG_COLLECTION = os.environ.get("RAG_COLLECTION", "documents")


async def rag_status():
    """Qdrant health and document collection stats."""
    target = f"/collections/{RAG_COLLECTION}"
    started = time.perf_counter()
    try:
        r = await _get_http_client().get(f"{QDRANT_URL}{target}", timeout=5.0)
        elapsed_ms = (time.perf_counter() - started) * 1000
        if r.status_code == 200:
            try:
                info = r.json().get("result", {})
            except (ValueError, UnicodeDecodeError) as e:
                diagnostics.record_failure("QDRANT", "BADPAYLOAD", type(e).__name__, target=target,
                                           elapsed_ms=elapsed_ms)
                return {"ok": False, "error": "Invalid response from Qdrant"}
            diagnostics.mark_ok("QDRANT")
            return {
                "ok": True,
                "collection": RAG_COLLECTION,
                "points_count": info.get("points_count", 0),
                "status": info.get("status", "unknown"),
            }
        if r.status_code == 404:
            diagnostics.mark_ok("QDRANT")
            return {"ok": True, "collection": RAG_COLLECTION, "points_count": 0, "status": "empty"}
        kind = diagnostics.classify_failure(status=r.status_code)
        if kind == "HTTP4XX":
            diagnostics.mark_ok("QDRANT")
        else:
            diagnostics.record_failure("QDRANT", kind, f"HTTP {r.status_code}", target=target,
                                       elapsed_ms=elapsed_ms)
        return {"ok": False, "error": f"HTTP {r.status_code}"}
    except Exception as e:
        elapsed_ms = (time.perf_counter() - started) * 1000
        diagnostics.record_failure("QDRANT", diagnostics.classify_failure(e),
                                   f"{type(e).__name__}: {e}", target=target, elapsed_ms=elapsed_ms)
        return {"ok": False, "error": str(e)}


# --- Hardware ---

# Disk usage probe path. Defaults to a bind-mount (NOT '/') so psutil sees the
# host volume's real free/used instead of the small Docker overlay layer
# (which is what shows up at `/` inside the container). Every dashboard bind
# mount points back at the same host C:/ drive, so any of them reports
# correct host-disk stats — `/data/dashboard` is always mounted, smallest, and
# semantically the right place to ask "how much room do I have for state?".
# Operator can still override via BASE_PATH env if they want a different
# mount (e.g. a separate drive for models).
BASE_PATH_ENV = os.environ.get("BASE_PATH", "/data/dashboard")


def _mib_to_gb(mib: int | None) -> float | None:
    """MiB -> the decimal GB the UI shows (no client-side byte math)."""
    if mib is None:
        return None
    return round(mib * 1024 * 1024 / 1e9, 1)


async def _live_gpus() -> list[dict]:
    """ops-controller `GET /gpus`, the stack's one live GPU reader (ordo/render/gpu_live.py), in
    the /api/hardware `gpus` shape. The dashboard reserves no GPU and never probes one itself.
    ops-controller unreachable or answering garbage -> [] (the GPU widgets show none). A 200 whose
    body is not an object records DEP-OPS-BADPAYLOAD (dashboard/diagnostics.py); transport and
    status failures are already recorded by _ops_request."""
    started = time.perf_counter()
    code, data = await _ops_request("GET", "/gpus", timeout=15.0)
    elapsed_ms = (time.perf_counter() - started) * 1000
    if code != 200 or not isinstance(data, dict):
        if code == 200:
            diagnostics.record_failure("OPS", "BADPAYLOAD",
                                       "ops-controller /gpus answered 200 without an object body",
                                       target="/gpus", elapsed_ms=elapsed_ms)
        logger.debug("ops-controller /gpus answered %s: %s", code, data)
        return []
    gpus = []
    for card in data.get("gpus") or []:
        gpus.append({
            "index": card.get("index"),
            "uuid": card.get("uuid"),
            "name": card.get("name"),
            "vram_total_gb": _mib_to_gb(card.get("vram_total_mib")),
            "vram_used_gb": _mib_to_gb(card.get("vram_used_mib")),
            "vram_total_mib": card.get("vram_total_mib"),
            "utilization_pct": card.get("utilization_pct"),
            "temp_c": card.get("temp_c"),
        })
    return gpus


def _primary_gpu(gpus: list[dict]) -> dict | None:
    """The hw-stat bar's single `gpu`: card index 0 (the first card when none is numbered 0)."""
    if not gpus:
        return None
    card = next((g for g in gpus if g["index"] == 0), gpus[0])
    return {
        "name": card["name"] or "GPU",
        "vram_used_gb": card["vram_used_gb"],
        "vram_total_gb": card["vram_total_gb"],
        "utilization_pct": card["utilization_pct"],
        # False: the used reading was not credible (see gpu_live), so the UI shows N/A, not 100%.
        "memory_reading_reliable": card["vram_used_gb"] is not None,
        "source": "ops-controller",
    }


async def hardware_stats():
    """System resource stats. Blocking calls run in thread pool (R7)."""
    cpu_pct = await asyncio.to_thread(psutil.cpu_percent, 0.1)
    mem = await asyncio.to_thread(psutil.virtual_memory)
    try:
        disk = await asyncio.to_thread(psutil.disk_usage, BASE_PATH_ENV)
        disk_used_gb = round(disk.used / 1e9, 1)
        disk_total_gb = round(disk.total / 1e9, 1)
        disk_pct = round(disk.percent, 1) if disk.total > 0 else 0
    except Exception as e:
        logger.warning("Disk usage check failed for %s: %s", BASE_PATH_ENV, e)
        disk_used_gb = None
        disk_total_gb = None
        disk_pct = None

    gpus = await _live_gpus()
    gpu = _primary_gpu(gpus)

    return {
        "cpu_pct": cpu_pct,
        "ram_used_gb": round(mem.used / 1e9, 1),
        "ram_total_gb": round(mem.total / 1e9, 1),
        "ram_pct": mem.percent,
        "disk_used_gb": disk_used_gb,
        "disk_total_gb": disk_total_gb,
        "disk_pct": disk_pct,
        "gpu": gpu,
        "gpus": gpus,
    }

@app.get("/api/hardware/service-pressure")
async def service_pressure():
    """Per-service compute pressure (CPU/RAM). A value nobody measured is null with a `reason`,
    never 0: a zero reads as "idle", which is a claim this endpoint cannot make for it."""
    from dashboard.services_catalog import OPS_SERVICE_MAP, SERVICES

    host_info = {
        "cpu_cores": psutil.cpu_count() or 0,
        "ram_total_gb": round(psutil.virtual_memory().total / 1e9, 1),
    }

    def _row(service_id: str, cat: dict | None, name: str, *, running: bool | None, reason: str | None,
             cpu_pct: float | None = None, mem_gb: float | None = None, mem_pct: float | None = None) -> dict:
        # vram_gb/vram_pct stay null: ops-controller does not measure per-container VRAM yet.
        return {
            "id": service_id, "name": (cat or {}).get("name") or name,
            "cpu_pct": cpu_pct, "mem_gb": mem_gb, "mem_pct": mem_pct,
            "vram_gb": None, "vram_pct": None,
            "has_gpu": bool((cat or {}).get("has_gpu", False)),
            "running": running, "reason": reason,
        }

    def _unavailable_payload(reason: str):
        services_out = [_row(s["id"], s, s["id"], running=None, reason="source unavailable") for s in SERVICES]
        return {"gpu": None, "host": host_info, "services": services_out, "containers": [],
                "vram_aggregate_unavailable": True, "unavailable": True, "reason": reason}

    # Through _ops_request (the shared client, X-Actor and X-Request-ID, DEP-OPS-* codes). Its own
    # failures come back as a 503 with a `detail`, which reads as "not answering"; a real answer
    # keeps its status in the reason.
    code, raw = await _ops_request("GET", "/stats/services", timeout=8.0)
    if code != 200:
        detail = raw.get("detail") if isinstance(raw, dict) else None
        if code == 503 and isinstance(detail, str):
            return _unavailable_payload("ops-controller is not answering")
        return _unavailable_payload(f"ops-controller answered HTTP {code}")
    # A 200 whose body did not parse comes back as {"detail": ...} (DEP-OPS-BADPAYLOAD): treat it
    # as unavailable, not as an empty answer.
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), dict):
        return _unavailable_payload("ops-controller returned an unparseable stats payload")

    def _measured(value) -> float | None:
        return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None

    raw_services: dict = raw.get("services") or {}
    catalog = {s["id"]: s for s in SERVICES}
    compose_to_display = {v: k for k, v in OPS_SERVICE_MAP.items()}

    services_out: list[dict] = []
    for compose_id, row in raw_services.items():
        display_id = compose_to_display.get(compose_id, compose_id)
        cat = catalog.get(display_id)
        if row.get("running") is True:
            services_out.append(_row(display_id, cat, compose_id, running=True, reason=None,
                                     cpu_pct=_measured(row.get("cpu_pct")), mem_gb=_measured(row.get("mem_gb")),
                                     mem_pct=_measured(row.get("mem_pct"))))
        else:
            services_out.append(_row(display_id, cat, compose_id, running=False, reason="container not running"))
    seen = {s["id"] for s in services_out}
    for cid, cat in catalog.items():
        if cid not in seen:
            services_out.append(_row(cid, cat, cid, running=None, reason="not measured"))

    def _pressure(service: dict) -> float:
        measured = [v for v in (service["cpu_pct"], service["mem_pct"]) if v is not None]
        return max(measured, default=-1.0)

    services_out.sort(key=_pressure, reverse=True)
    return {
        "gpu": raw.get("gpu"),
        "host": host_info,
        "services": services_out,
        # Every running container on the host, by name: the Services page reads other compose
        # projects' containers from it. An ops-controller that predates the field sends none.
        "containers": [
            {"name": name, "cpu_pct": _measured(row.get("cpu_pct")), "mem_gb": _measured(row.get("mem_gb")),
             "mem_pct": _measured(row.get("mem_pct"))}
            for name, row in sorted((raw.get("containers") or {}).items()) if isinstance(row, dict)
        ],
        "vram_aggregate_unavailable": bool(raw.get("vram_aggregate_unavailable", False)),
        "unavailable": False,
        "reason": None,
    }


# --- Diagnostics ---


@app.get("/api/diagnostics")
async def api_diagnostics() -> dict:
    """Dependency health and recent failures (dashboard/diagnostics.py). Open read like the other
    /api views: per-dependency status, the failure ring newest first, and the code table. Failure
    details are sanitized before they enter the ring (exception class plus a summary, URLs
    stripped), so the open view leaks no internal hostnames or ports."""
    return diagnostics.snapshot()


# --- Static ---


class _NoCacheHTMLStaticFiles(StaticFiles):
    """StaticFiles that forces revalidation of the HTML app shell.

    Starlette's StaticFiles sends an ETag + Last-Modified but NO Cache-Control,
    which lets browsers apply *heuristic* freshness and serve a stale index.html
    without revalidating — so a rebuilt dashboard (new SSO routes, new service
    cards, etc.) can keep showing the old shell until a hard refresh. We add
    `Cache-Control: no-cache` to HTML responses only: the browser still caches
    the shell but MUST revalidate the ETag every load, so a new build is picked
    up immediately.

    Vite emits every JS/CSS chunk under ``assets/`` with a content hash in the
    filename (``index-a1b2c3d4.js``), so a changed file gets a NEW URL — the old
    URL can safely be cached forever. We mark those responses
    ``public, max-age=31536000, immutable`` so browsers never revalidate them,
    eliminating a conditional request per asset per load. Non-hashed files at the
    SPA root (favicon, manifest, etc.) are left with StaticFiles' default (ETag /
    Last-Modified revalidation) so they can't go stale.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("text/html"):
            response.headers["Cache-Control"] = "no-cache"
        elif response.status_code == 200 and path.replace("\\", "/").startswith("assets/"):
            # Content-hashed Vite assets — immutable, cache for a year.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


frontend_dist = Path(__file__).parent / "frontend" / "dist"

# The dashboard SPA is the React build in frontend/dist (the production image builds it; locally,
# `npm run build` in frontend/). A production Vite build emits hashed ES modules referenced with
# script-src 'self', so it satisfies the app's strict CSP. All /api/* and /grafana/* routes are
# registered above and take precedence over the catch-all static mount.

# Served at / when the frontend has not been built (a bare checkout, CI): an honest page saying
# so, rather than a 404 or a stale fallback UI.
_UNBUILT_SHELL = (
    "<!doctype html><meta charset=utf-8><title>Ordo</title>"
    "<p>The dashboard frontend has not been built. Run <code>npm run build</code> in "
    "<code>services/dashboard/dashboard/frontend</code>, or use the production image.</p>"
)


@app.get("/", include_in_schema=False)
async def _app_shell():
    """Serve the SPA app shell with revalidation headers. Registered before the catch-all mount
    so it wins for the exact `/` path; hashed assets are still served by the mount below."""
    index = frontend_dist / "index.html"
    if not index.exists():
        return HTMLResponse(_UNBUILT_SHELL, headers={"Cache-Control": "no-cache"})
    return FileResponse(str(index), media_type="text/html", headers={"Cache-Control": "no-cache"})


if (frontend_dist / "index.html").exists():
    app.mount("/", _NoCacheHTMLStaticFiles(directory=str(frontend_dist), html=True), name="static")
