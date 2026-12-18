"""Reasoning effort is the caller's: model-gateway passes a request's `reasoning_effort` through to the GPU
chat model when the model's catalog `gateway: {reasoning_efforts: [...]}` lists it, and drops any other
value (one the chat template refuses would 400 the request), so the model's default applies.

The list travels catalog -> render (.env GATEWAY_GPU_REASONING_EFFORTS, model-gateway only) ->
entrypoint.sh (reasoning_effort leaves additional_drop_params) -> reasoning_effort_gate (drops the values
outside the list). A model without the list keeps the old behaviour: every client effort is dropped.

The catalog, render, entrypoint and hook halves run everywhere. The `docker` half builds the real gateway
image, puts a stub OpenAI server on the `inference-engine-gpu` alias and checks what the stub received.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ordo.render.catalog import Catalog, Model
from ordo.render.config import Source
from ordo.render.engine import render

ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = ROOT / "services" / "model-gateway"
ENTRYPOINT = GATEWAY_DIR / "entrypoint.sh"
TEMPLATE = GATEWAY_DIR / "litellm_config.yaml"
PROFILE_5090 = {"gpus": [{"name": "RTX 5090", "vram_gb": 32}], "ram_gb": 128, "cpu_cores": 32, "platform": "Linux"}
MASTER_KEY = "sk-" + "t" * 40


def _entry(**extra) -> dict:
    base = {"id": "m", "file": "m.gguf", "source": "https://example.invalid/m.gguf", "sha256": "a" * 64,
            "requires": {"vram_gb": 10}, "tier": "high"}
    base.update(extra)
    return base


def _render(model: Model):
    return render(Source.from_dict({"hardware": PROFILE_5090, "model": model.id, "plugins": "auto"}),
                  Catalog([model]))


# --- the catalog ------------------------------------------------------------------------------------------

def test_a_model_without_the_list_accepts_no_effort():
    assert Model.from_dict(_entry()).gateway_reasoning_efforts == ()


def test_the_list_is_read_in_order():
    model = Model.from_dict(_entry(gateway={"reasoning_efforts": ["low", "high", "max"]}))
    assert model.gateway_reasoning_efforts == ("low", "high", "max")


@pytest.mark.parametrize("efforts, message", [
    (["turbo"], "must be among"),
    ([True], "must be among"),
    ([], "non-empty list"),
    (["low", "low"], "distinct"),
    ("low", "non-empty list"),
    ({"fast": "low"}, "non-empty list"),
])
def test_a_malformed_list_is_refused(efforts, message):
    with pytest.raises(ValueError, match=message):
        Model.from_dict(_entry(gateway={"reasoning_efforts": efforts}))


def test_the_old_tier_mapping_is_an_unknown_key():
    with pytest.raises(ValueError, match="unknown gateway key"):
        Model.from_dict(_entry(gateway={"reasoning_effort": {"fast": "low"}}))


def test_the_shipped_ninfer_chat_models_list_what_their_templates_accept():
    catalog = Catalog.load(ROOT / "catalog" / "models.yaml")
    assert catalog.get("qwen4-35b-a3b-openuncensored-ninfer").gateway_reasoning_efforts == (
        "none", "low", "medium", "high")
    for model_id in ("nemochonk-nano-95b-a7b-uncensored-ninfer-all", "nemochonk-nano-95b-a7b-ninfer-all"):
        assert catalog.get(model_id).gateway_reasoning_efforts == ("low", "high", "max")


# --- the render ------------------------------------------------------------------------------------------

def test_the_list_renders_for_model_gateway_only():
    rc = _render(Model.from_dict(_entry(gateway={"reasoning_efforts": ["none", "low"]})))
    assert rc.env["GATEWAY_GPU_REASONING_EFFORTS"] == "none,low"
    services = rc.compose_dict()["services"]
    readers = sorted(name for name, svc in services.items()
                     if "GATEWAY_GPU_REASONING_EFFORTS" in (svc.get("environment") or {}))
    assert readers == ["model-gateway"]


def test_a_model_without_the_list_renders_no_key():
    assert "GATEWAY_GPU_REASONING_EFFORTS" not in _render(Model.from_dict(_entry())).env


# --- the entrypoint: the real substitution against the real template ------------------------------------

def _sh() -> str:
    path = shutil.which("sh") or shutil.which("bash")
    if not path:
        pytest.skip("POSIX sh not available on PATH")
    return path


def _run_substitution(tmp_path: Path, extra_env: dict[str, str], append: str = "") -> subprocess.CompletedProcess:
    out_path = tmp_path / "config.yaml"
    script = ENTRYPOINT.read_text(encoding="utf-8")
    script = script.replace("/app/config.template.yaml", TEMPLATE.resolve().as_posix())
    script = script.replace("/tmp/config.yaml", out_path.as_posix())
    script = script.replace("/app/secret-env.sh", (GATEWAY_DIR / "secret-env.sh").resolve().as_posix())
    marker = "cp /app/throughput_callback.py"
    assert marker in script, "entrypoint.sh shape changed: update this test's truncation point"
    script = script[: script.index(marker)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LITELLM_", "GATEWAY_"))}
    env.update({"LITELLM_MASTER_KEY": MASTER_KEY, "LLAMACPP_CTX_SIZE": "131072", "LLAMACPP_CPU_CTX": "131072",
                "LLAMACPP_MODEL": "NInfer-Test.ninfer", **extra_env})
    return subprocess.run([_sh()], input=script + append, env=env, capture_output=True, text=True, timeout=10)


def _gpu_drops(tmp_path: Path, extra_env: dict[str, str]) -> dict[str, list]:
    result = _run_substitution(tmp_path, extra_env)
    assert result.returncode == 0, result.stderr
    config = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    return {m["model_name"]: m["litellm_params"].get("additional_drop_params") for m in config["model_list"]
            if m["model_name"] in ("local-chat", "local-chat-fast", "local-chat-gpu")}


@pytest.mark.parametrize("extra_env, expected", [
    ({}, ["reasoning_effort"]),
    ({"GATEWAY_GPU_REASONING_EFFORTS": "none,low"}, []),
    ({"GATEWAY_DROP_TOOL_STRICT": "true"}, ["tools[*].function.strict", "reasoning_effort"]),
    ({"GATEWAY_DROP_TOOL_STRICT": "true", "GATEWAY_GPU_REASONING_EFFORTS": "none,low"},
     ["tools[*].function.strict"]),
])
def test_reasoning_effort_leaves_the_drop_list_only_for_a_model_that_lists_its_values(tmp_path, extra_env,
                                                                                       expected):
    drops = _gpu_drops(tmp_path, extra_env)
    assert drops == {"local-chat": expected, "local-chat-fast": expected, "local-chat-gpu": expected}


@pytest.mark.parametrize("extra_env, expected", [({}, []), ({"GATEWAY_GPU_REASONING_EFFORTS": "low"}, ["reasoning_effort"])])
def test_the_gpu_entries_allow_reasoning_effort_past_drop_params_only_when_listed(tmp_path, extra_env, expected):
    """LiteLLM's drop_params removes reasoning_effort for a model name it does not know as a reasoning
    model; allowed_openai_params is what lets an accepted effort through."""
    result = _run_substitution(tmp_path, extra_env)
    assert result.returncode == 0, result.stderr
    config = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    allowed = {m["model_name"]: m["litellm_params"].get("allowed_openai_params") for m in config["model_list"]
               if m["model_name"] in ("local-chat", "local-chat-fast", "local-chat-gpu")}
    assert allowed == {"local-chat": expected, "local-chat-fast": expected, "local-chat-gpu": expected}


def test_a_malformed_effort_list_refuses_to_start(tmp_path):
    result = _run_substitution(tmp_path, {"GATEWAY_GPU_REASONING_EFFORTS": "low,turbo"})
    assert result.returncode == 1
    assert "GATEWAY_GPU_REASONING_EFFORTS" in result.stderr


def test_the_entrypoints_allowlist_is_the_catalogs():
    from ordo.render.catalog import REASONING_EFFORTS
    assert f"    {'|'.join(REASONING_EFFORTS)}) ;;" in ENTRYPOINT.read_text(encoding="utf-8")


def test_the_entrypoint_exports_the_pin_name_for_the_gate(tmp_path):
    """The pin entry carries the GPU entries' allowed_openai_params, so reasoning_effort_gate must filter
    its requests too - and it reads the rendered pin name from the environment, which the entrypoint has
    to EXPORT for the callback process: the probe runs a child shell, which sees the exported environment
    and nothing else."""
    result = _run_substitution(tmp_path, {}, append="\nsh -c 'echo \"PIN=${GPU_MODEL_NAME}\"'\n")
    assert result.returncode == 0, result.stderr
    assert "PIN=ninfer-test" in result.stdout   # LLAMACPP_MODEL=NInfer-Test.ninfer, .ninfer stripped


# --- the hook, without litellm ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def gate():
    """reasoning_effort_gate with litellm's CustomLogger stubbed (litellm is not a test dependency)."""
    stubs = {name: ModuleType(name) for name in
             ("litellm", "litellm.integrations", "litellm.integrations.custom_logger")}
    stubs["litellm.integrations.custom_logger"].CustomLogger = object
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("reasoning_effort_gate_under_test",
                                                      GATEWAY_DIR / "reasoning_effort_gate.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module


def test_an_accepted_effort_passes_through(gate):
    data = {"model": "local-chat", "reasoning_effort": "high"}
    gate.filter_reasoning_effort(data, frozenset({"low", "high"}))
    assert data["reasoning_effort"] == "high"


def test_an_effort_the_model_refuses_is_dropped(gate):
    data = {"model": "local-chat", "reasoning_effort": "max"}
    gate.filter_reasoning_effort(data, frozenset({"none", "low", "medium", "high"}))
    assert "reasoning_effort" not in data


def test_other_models_are_left_alone(gate, monkeypatch):
    """The CPU entries drop reasoning_effort in their own additional_drop_params; nothing else is touched."""
    monkeypatch.setenv("GATEWAY_GPU_REASONING_EFFORTS", "low")
    hook = gate.ReasoningEffortGate()
    for model in ("local-embed", "local-chat-cpu"):
        data = asyncio.run(hook.async_pre_call_hook(None, None, {"model": model, "reasoning_effort": "max"},
                                                    "acompletion"))
        assert data["reasoning_effort"] == "max", model


@pytest.mark.parametrize("model, variable", [
    ("local-chat", "GATEWAY_GPU_REASONING_EFFORTS"),
    ("local-chat-fast", "GATEWAY_GPU_REASONING_EFFORTS"),
    ("local-chat-gpu", "GATEWAY_GPU_REASONING_EFFORTS"),
    ("local-chat-smart", "GATEWAY_SMART_REASONING_EFFORTS"),
])
def test_each_alias_reads_its_own_models_list(gate, monkeypatch, model, variable):
    monkeypatch.setenv("GATEWAY_GPU_REASONING_EFFORTS", "none,low,medium,high")
    monkeypatch.setenv("GATEWAY_SMART_REASONING_EFFORTS", "low,high,max")
    assert gate.accepted_efforts(model) == frozenset(
        {"none", "low", "medium", "high"} if variable == "GATEWAY_GPU_REASONING_EFFORTS" else {"low", "high", "max"})
    hook = gate.ReasoningEffortGate()
    data = asyncio.run(hook.async_pre_call_hook(None, None, {"model": model, "reasoning_effort": "max"},
                                                "acompletion"))
    assert ("reasoning_effort" in data) == (variable == "GATEWAY_SMART_REASONING_EFFORTS")


def test_the_resident_pin_name_reads_the_gpu_list(gate, monkeypatch):
    """The deployment-derived pin (entrypoint.sh GPU_MODEL_NAME, e.g. the weights file's name) is the same
    GPU deployment as local-chat, so it is filtered the same way."""
    monkeypatch.setenv("GATEWAY_GPU_REASONING_EFFORTS", "none,low,medium,high")
    monkeypatch.setenv("GPU_MODEL_NAME", "qwen4_35b_a3b_openuncensored")
    assert gate.accepted_efforts("qwen4_35b_a3b_openuncensored") == frozenset({"none", "low", "medium", "high"})
    hook = gate.ReasoningEffortGate()
    data = asyncio.run(hook.async_pre_call_hook(
        None, None, {"model": "qwen4_35b_a3b_openuncensored", "reasoning_effort": "max"}, "acompletion"))
    assert "reasoning_effort" not in data


def test_the_hook_reads_the_rendered_list(gate, monkeypatch):
    monkeypatch.setenv("GATEWAY_GPU_REASONING_EFFORTS", "none, low")
    hook = gate.ReasoningEffortGate()
    kept = asyncio.run(hook.async_pre_call_hook(None, None, {"model": "local-chat", "reasoning_effort": "low"},
                                                "acompletion"))
    dropped = asyncio.run(hook.async_pre_call_hook(None, None, {"model": "local-chat", "reasoning_effort": "high"},
                                                   "acompletion"))
    assert kept["reasoning_effort"] == "low" and "reasoning_effort" not in dropped


# --- behaviour: the real gateway image in front of a stub OpenAI server ----------------------------------

STUB_SERVER = r'''
import http.server, json
class Stub(http.server.BaseHTTPRequestHandler):
    def _reply(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        self._reply({"object": "list", "data": [{"id": "local-chat", "object": "model"}]})
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with open("/tmp/requests.jsonl", "ab") as f:
            f.write(body.replace(b"\n", b" ") + b"\n")
        self._reply({"id": "chatcmpl-stub", "object": "chat.completion", "created": 0, "model": "local-chat",
                     "choices": [{"index": 0, "finish_reason": "stop",
                                  "message": {"role": "assistant", "content": "ok"}}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
    def log_message(self, *args):
        pass
http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Stub).serve_forever()
'''

# Runs inside the gateway container: one chat request through the proxy, tagged so the stub's log can be
# matched to it, optionally carrying the client's own reasoning_effort.
CLIENT = r'''
import json, sys, urllib.request
model, key, tag, effort = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
payload = {"model": model, "messages": [{"role": "user", "content": tag}], "max_tokens": 8}
if effort:
    payload["reasoning_effort"] = effort
req = urllib.request.Request("http://127.0.0.1:11435/v1/chat/completions", data=json.dumps(payload).encode(),
                             method="POST", headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
print(urllib.request.urlopen(req, timeout=60).status)
'''

READY = r'''
import urllib.request
urllib.request.urlopen("http://127.0.0.1:11435/health/liveliness", timeout=5)
'''


def _docker(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=check)


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return _docker("info", "--format", "{{.ServerVersion}}", timeout=30, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _wait_ready(container: str, deadline_s: float = 240) -> None:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if _docker("exec", container, "python3", "-c", READY, check=False, timeout=30).returncode == 0:
            return
        if _docker("inspect", "-f", "{{.State.Running}}", container, check=False).stdout.strip() != "true":
            break
        time.sleep(2)
    logs = _docker("logs", "--tail", "60", container, check=False)
    raise AssertionError(f"{container} never became ready:\n{logs.stdout}\n{logs.stderr}")


@pytest.fixture(scope="module")
def gateway():
    """The gateway image, Qwen4's accepted efforts set, in front of a stub on alias `inference-engine-gpu`."""
    if not _docker_available():
        pytest.skip("docker is not reachable")
    suffix = uuid.uuid4().hex[:10]
    image, network = f"ordo-test-gateway-effort:{suffix}", f"ordo-test-gw-effort-{suffix}"
    stub, proxy = f"ordo-test-gw-effort-stub-{suffix}", f"ordo-test-gw-effort-{suffix}"
    try:
        _docker("build", "-q", "-t", image, GATEWAY_DIR.as_posix(), timeout=900)
        _docker("network", "create", network)
        _docker("run", "-d", "--name", stub, "--network", network, "--network-alias", "inference-engine-gpu",
                "--entrypoint", "python3", image, "-c", STUB_SERVER)
        env = ["-e", f"LITELLM_MASTER_KEY={MASTER_KEY}", "-e", "LLAMACPP_CTX_SIZE=131072",
               "-e", "LLAMACPP_CPU_CTX=131072", "-e", "LLAMACPP_MODEL=NInfer-Test.ninfer",
               "-e", "MCP_SERVERS_FILE=/tmp/mcp_servers.yaml",
               "-e", "GATEWAY_GPU_REASONING_EFFORTS=none,low,medium,high"]
        _docker("run", "-d", "--name", proxy, "--network", network, *env, "--entrypoint", "sh", image, "-c",
                "printf 'mcp_servers: {}\\n' > /tmp/mcp_servers.yaml && exec /app/entrypoint.sh")
        _wait_ready(proxy)
        yield proxy, stub
    finally:
        for name in (proxy, stub):
            _docker("rm", "-f", name, check=False)
        _docker("network", "rm", network, check=False)
        _docker("rmi", "-f", image, check=False)


def _received(stub: str, tag: str) -> dict:
    text = _docker("exec", stub, "cat", "/tmp/requests.jsonl", check=False).stdout
    bodies = [json.loads(line) for line in text.splitlines() if line.strip()]
    matching = [b for b in bodies if any(m.get("content") == tag for m in b.get("messages", []))]
    assert len(matching) == 1, matching
    return matching[0]


def _send(proxy: str, model: str, client_effort: str = "") -> str:
    tag = f"effort-check-{uuid.uuid4().hex[:8]}"
    result = _docker("exec", proxy, "python3", "-c", CLIENT, model, MASTER_KEY, tag, client_effort,
                     check=False, timeout=90)
    assert result.returncode == 0 and result.stdout.strip() == "200", (result.stdout, result.stderr)
    return tag


@pytest.mark.docker
@pytest.mark.parametrize("model", ["local-chat", "local-chat-fast", "local-chat-gpu"])
def test_the_callers_accepted_effort_reaches_the_server(gateway, model):
    proxy, stub = gateway
    assert _received(stub, _send(proxy, model, client_effort="high"))["reasoning_effort"] == "high"


@pytest.mark.docker
def test_an_effort_the_model_refuses_never_reaches_the_server(gateway):
    proxy, stub = gateway
    assert "reasoning_effort" not in _received(stub, _send(proxy, "local-chat", client_effort="max"))


@pytest.mark.docker
def test_the_pin_name_gets_the_same_filtering_as_the_aliases(gateway):
    """A caller using the deployment-derived pin name directly (its entry carries allowed_openai_params
    too) gets the same per-model filtering: the refused effort never reaches the engine."""
    proxy, stub = gateway
    assert "reasoning_effort" not in _received(stub, _send(proxy, "ninfer-test", client_effort="max"))


@pytest.mark.docker
def test_no_effort_is_added_when_the_caller_sends_none(gateway):
    proxy, stub = gateway
    assert "reasoning_effort" not in _received(stub, _send(proxy, "local-chat-fast"))
