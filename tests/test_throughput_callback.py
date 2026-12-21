"""Unit tests for the model-gateway throughput callback's deployment resolution.

Work events must name the GGUF that ACTUALLY served the completion (the deployment's
model_info.weights_file, entrypoint-substituted from the same .env the llama-server
reads), never the requested routing alias: `local-chat` conflates every model
ever active behind it, and a CPU-failover completion must name the CPU GGUF.

litellm is not a test dependency (huge tree); the callback only needs its
CustomLogger base class, so the module chain is stubbed before the file loads."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[1]

_litellm = ModuleType("litellm")
_integrations = ModuleType("litellm.integrations")
_custom_logger = ModuleType("litellm.integrations.custom_logger")
_custom_logger.CustomLogger = object
_litellm.integrations = _integrations
_integrations.custom_logger = _custom_logger
sys.modules.setdefault("litellm", _litellm)
sys.modules.setdefault("litellm.integrations", _integrations)
sys.modules.setdefault("litellm.integrations.custom_logger", _custom_logger)

_spec = importlib.util.spec_from_file_location(
    "throughput_callback_under_test",
    REPO / "services" / "model-gateway" / "throughput_callback.py",
)
tc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tc)

GPU_GGUF = "/models/Qwen-GPU-Q6_K.gguf"
CPU_GGUF = "/models/Qwen-CPU-A3B.gguf"


def _kwargs(weights: str | None, api_base: str, alias: str = "local-chat") -> dict:
    """Callback kwargs as the LiteLLM v1.82.3 router+logger assemble them:
    deployment model_info at top level AND under litellm_params.metadata."""
    mi = {"weights_file": weights} if weights else {}
    return {
        "model": f"openai/{alias}",
        "model_info": dict(mi),
        "litellm_params": {"metadata": {"model_info": dict(mi), "api_base": api_base}},
        "standard_logging_object": {
            "model_group": alias,
            "api_base": api_base,
            "user_agent": "python-httpx/0.27",
        },
    }


def _response(model: str = "local-chat", completion_tokens: int = 64):
    return {"model": model, "usage": {"completion_tokens": completion_tokens, "prompt_tokens": 10}}


def test_resolves_model_to_served_gguf_not_alias():
    kw = _kwargs(GPU_GGUF, "http://inference-engine-gpu:8080/v1")
    assert tc._resolve_model(kw, _response()) == "Qwen-GPU-Q6_K.gguf"


def test_cpu_failover_attributes_to_cpu_gguf_and_backend():
    kw = _kwargs(CPU_GGUF, "http://inference-engine-cpu:8080/v1")
    assert tc._resolve_model(kw, _response()) == "Qwen-CPU-A3B.gguf"
    assert tc._detect_backend(kw) == "inference-engine-cpu"
    assert tc._detect_alias(kw) == "local-chat"


def test_the_backend_is_the_entrys_engine_not_the_proxy_in_front_of_it():
    """chat-switch fronts both GPU chat models, so the api_base host names neither."""
    kw = _kwargs(GPU_GGUF, "http://chat-switch:8080/smart/v1", alias="local-chat-smart")
    for info in (kw["model_info"], kw["litellm_params"]["metadata"]["model_info"]):
        info["engine"] = "inference-engine-smart"
    assert tc._detect_backend(kw) == "inference-engine-smart"


def test_every_gateway_entry_names_its_engine():
    import yaml
    config = yaml.safe_load((Path(__file__).resolve().parents[1] / "services" / "model-gateway" / "litellm_config.yaml").read_text(encoding="utf-8"))
    for entry in config["model_list"]:
        info = entry.get("model_info") or {}
        assert str(info.get("engine", "")).startswith("inference-engine-"), entry["model_name"]
        assert str(info["served_by"]).startswith(info["engine"]), entry["model_name"]


def test_missing_router_info_falls_back_to_legacy_naming():
    """Telemetry must never be dropped when the router info is absent."""
    kw = {"model": "openai/local-chat", "standard_logging_object": {}}
    assert tc._resolve_model(kw, _response(model="local-chat")) == "local-chat"


# --- live work events (/api/work/events) ---

SECRET_KEY = "sk-not-a-real-key-0123456789"


def _call_kwargs(*, alias: str | None = "agent-key", model_group: str = "local-chat",
                 api_base: str = "http://inference-engine-gpu:8080/v1", original_group: str | None = None,
                 no_log: bool = False) -> dict:
    """Request kwargs as LiteLLM 1.100.1 hands them to the pre-call and end hooks
    (Logging.model_call_details): the router/proxy metadata under litellm_params."""
    metadata = {"model_group": model_group, "user_api_key_hash": "hash-of-" + SECRET_KEY,
                "api_base": api_base, "model_info": {"weights_file": GPU_GGUF}}
    if alias:
        metadata["user_api_key_alias"] = alias
    if original_group:
        metadata["original_model_group"] = original_group
    params = {"metadata": metadata, "api_base": api_base, "api_key": SECRET_KEY,
              "proxy_server_request": {"headers": {"user-agent": "python-httpx/0.28", "authorization": SECRET_KEY}}}
    if no_log:
        params["no-log"] = True
    return {"model": f"openai/{model_group}", "litellm_call_id": "call-1", "litellm_params": params,
            "api_key": SECRET_KEY}


def test_started_event_names_the_caller_group_and_engine_but_never_the_key():
    import json

    event = tc._started_event(_call_kwargs())
    assert {k: v for k, v in event.items() if k != "started_at"} == {
        "event": "started", "call_id": "call-1", "caller": "agent-key", "model_group": "local-chat",
        "model": "Qwen-GPU-Q6_K.gguf", "deployment": "inference-engine-gpu", "fallback": False,
    }
    assert isinstance(event["started_at"], float)
    assert SECRET_KEY not in json.dumps(event)


def test_a_keyless_caller_is_named_by_its_client():
    assert tc._started_event(_call_kwargs(alias=None))["caller"] == "python"


def test_the_fallback_hop_is_flagged_by_the_gates_test():
    hop = tc._started_event(_call_kwargs(model_group="qwen-cpu", api_base="http://inference-engine-cpu:8080/v1",
                                         original_group="local-chat"))
    assert (hop["fallback"], hop["model_group"], hop["deployment"]) == (True, "qwen-cpu", "inference-engine-cpu")
    direct = tc._started_event(_call_kwargs(model_group="qwen-cpu", api_base="http://inference-engine-cpu:8080/v1"))
    assert direct["fallback"] is False


def test_health_probes_send_no_events():
    """LiteLLM skips the end hooks for `no-log` probes, so a start would never end."""
    assert tc._started_event(_call_kwargs(no_log=True)) is None
    assert tc._ended_event(_call_kwargs(no_log=True), _response(), datetime.now(), datetime.now(), False) is None


def test_ended_event_carries_usage_timing_and_outcome():
    start = datetime(2026, 10, 17, 12, 0, 0)
    event = tc._ended_event(_call_kwargs(), _response(completion_tokens=64), start, start + timedelta(seconds=3),
                            failed=False)
    assert event["event"] == "ended"
    assert (event["prompt_tokens"], event["completion_tokens"], event["outcome"]) == (10, 64, "ok")
    assert event["ended_at"] - event["started_at"] == 3.0
    assert "error" not in event


def test_a_failed_attempt_ends_with_the_error_class():
    class InternalServerError(Exception):
        pass

    kwargs = {**_call_kwargs(), "exception": InternalServerError("engine down")}
    start = datetime(2026, 10, 17, 12, 0, 0)
    event = tc._ended_event(kwargs, None, start, start + timedelta(seconds=1), failed=True)
    assert (event["outcome"], event["error"], event["completion_tokens"]) == ("error", "InternalServerError", None)


def test_prompt_tokens_count_only_the_text_parts(monkeypatch):
    counted = []
    monkeypatch.setattr(tc.litellm, "token_counter", lambda text: counted.append(text) or 42, raising=False)
    messages = [{"role": "system", "content": "be brief"},
                {"role": "user", "content": [{"type": "text", "text": "describe"},
                                             {"type": "image_url", "image_url": {"url": "http://x/y.png"}}]}]
    assert tc._count_prompt_tokens(messages) == 42
    assert counted == ["be brief\ndescribe"]
    assert tc._count_prompt_tokens([]) is None


class _FailingClient:
    """An httpx.AsyncClient whose every POST fails, recording the URL it was asked for."""

    posted: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        _FailingClient.posted.append(url)
        raise tc.httpx.ConnectError("dashboard down")


def test_a_failing_dashboard_never_raises_into_the_request(monkeypatch):
    import asyncio

    monkeypatch.setattr(tc.httpx, "AsyncClient", _FailingClient)
    _FailingClient.posted = []
    recorder = tc.ThroughputRecorder()
    start = datetime(2026, 10, 17, 12, 0, 0)
    end = start + timedelta(seconds=2)

    async def one_request():
        recorder.log_pre_api_call("openai/local-chat", [{"role": "user", "content": "hi"}], _call_kwargs())
        await asyncio.gather(*tc._background_tasks)
        await recorder.async_log_success_event(_call_kwargs(), _response(), start, end)
        await recorder.async_log_failure_event({**_call_kwargs(), "exception": ValueError("x")}, None, start, end)

    asyncio.run(one_request())
    assert [url.rsplit("8080", 1)[-1] for url in _FailingClient.posted] == [
        "/api/work/events", "/api/work/events", "/api/work/events"]


def test_a_broken_event_never_raises_into_the_request():
    recorder = tc.ThroughputRecorder()
    recorder.log_pre_api_call("m", [], {"litellm_call_id": "c", "litellm_params": "not-a-dict"})
