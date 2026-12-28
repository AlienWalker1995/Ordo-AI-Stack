"""The smart chat engine (`smart_model:`): a second GPU chat model that shares the fast one's slot.

It never shares the card with the fast chat model: both are residents of one slot, and ops-controller's
resident swap is what stops one and starts the other. Three layers keep anything else from starting it:
`ordo apply` treats it as a one-shot job it never starts (`restart: "no"`), a whole-stack `ordo up`
leaves it out, and its launcher (scripts/llamacpp/run-on-demand.sh) loads the model only while
ops-controller lists it as the resident that has the slot. Every bring-up still makes its image and
model file ready, so a swap has nothing left to build or download.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

from ordo import cli
from ordo.control import residents
from ordo.host import bringup, cli_stack
from ordo.render import compose, gpu, stack
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.models_volume import required_model_files
from ordo.render.served_models import served_models

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
RESIDENT = "qwen4-35b-a3b-openuncensored-ninfer"
SMART = "nemochonk-nano-95b-a7b-uncensored-ninfer-all"
SMART_FILE = "NemoChonk-Nano-95B-A7B-Uncensored-MXFP4-ninferall-v4.ninfer"
PROFILE_5090 = {"gpus": [{"name": "RTX 5090", "vram_gb": 31.8, "compute_cap": "12.0", "uuid": "GPU-aaaa"}],
                "ram_gb": 102, "cpu_cores": 48, "platform": "Linux"}


def _render(**extra):
    source = {"hardware": PROFILE_5090, "model": RESIDENT, "plugins": "auto", **extra}
    return render(Source.from_dict(source), CATALOG)


# --- the render ------------------------------------------------------------------------------------------

def test_without_smart_model_nothing_is_rendered():
    rc = _render()
    assert rc.smart is None
    assert compose.SMART_CHAT_SERVICE not in rc.compose_dict()["services"]
    assert not [key for key in rc.env if key.startswith(("SMART_", "GATEWAY_SMART_"))]


def test_the_smart_engine_is_dormant_and_only_a_resident_swap_starts_it():
    svc = _render(smart_model=SMART).compose_dict()["services"][compose.SMART_CHAT_SERVICE]
    assert svc["restart"] == "no"                                   # apply: a one-shot job, never started
    assert svc["profiles"] == [compose.SMART_CHAT_PROFILE]
    assert svc["labels"][stack.ON_DEMAND_LABEL] == "true"          # the broker brings it up on a swap
    assert svc["entrypoint"] == ["/bin/bash", "/llamacpp-scripts/run-on-demand.sh", "run-ninfer-all-serve.sh"]
    assert svc["environment"]["ORDO_ON_DEMAND_RESIDENT"] == compose.SMART_CHAT_SERVICE
    assert svc["image"].startswith("ordo/ninfer-all")
    # pinned to the primary card, as the resident engine is
    assert svc["environment"]["CUDA_VISIBLE_DEVICES"] == "GPU-aaaa"
    assert svc["deploy"]["resources"]["reservations"]["devices"][0]["device_ids"] == ["GPU-aaaa"]
    assert "models-gguf:/models:ro" in svc["volumes"]


def test_the_smart_engine_stops_the_cpu_fallback_while_it_runs():
    services = _render(smart_model=SMART).compose_dict()["services"]
    assert compose.CPU_FALLBACK_SERVICE in services                 # `plugins: auto` on a 102 GB host enables it
    assert stack.stops_while_running({"services": services}) == {
        compose.SMART_CHAT_SERVICE: [compose.CPU_FALLBACK_SERVICE]}


def test_the_smart_engine_reads_its_own_env_under_the_launchers_names():
    rc = _render(smart_model=SMART)
    env = rc.compose_dict()["services"][compose.SMART_CHAT_SERVICE]["environment"]
    for launcher_name, key in compose.SMART_CHAT_ENV.items():
        assert env[launcher_name].startswith(f"${{{key}?"), launcher_name
    assert rc.env["SMART_LLAMACPP_MODEL"] == SMART_FILE
    assert rc.env["SMART_LLAMACPP_CTX_SIZE"] == "524288"
    assert rc.env["SMART_LLAMACPP_VISION"] == "1"
    assert "--cuda-graph" in rc.env["SMART_LLAMACPP_EXTRA_ARGS"]
    assert rc.env["GATEWAY_SMART_REASONING_EFFORTS"] == "low,high,max"
    # The resident engine is untouched.
    assert rc.env["LLAMACPP_MODEL"] == CATALOG.get(RESIDENT).file


def test_the_footprint_is_the_measured_one():
    assert _render(smart_model=SMART).smart.resident_vram_gb == pytest.approx(29.3, abs=0.05)


def test_the_smart_engine_is_a_standby_resident_of_the_fast_engines_slot():
    """Both chat models are residents of one slot: the fast one starts loaded, the smart one standby.
    The scheduler evicts and restores whichever has the slot, and a swap between them is not a lease."""
    rc = _render(smart_model=SMART)
    claims = rc.gpu_inventory()
    assert list(gpu.primary_residents(claims)) == ["inference-engine-gpu"]
    assert gpu.standby_residents(claims) == {compose.SMART_CHAT_SERVICE: pytest.approx(29.3, abs=0.05)}
    smart = next(c for c in claims if c.service == compose.SMART_CHAT_SERVICE)
    assert smart.standby_for == "inference-engine-gpu"
    assert residents.standby(rc) == {compose.SMART_CHAT_SERVICE: pytest.approx(29.3, abs=0.05)}
    assert compose.SMART_CHAT_SERVICE not in residents.footprints(rc)
    assert gpu.standby_residents(_render().gpu_inventory()) == {}


@pytest.mark.parametrize("smart_model, message", [
    ("no-such-model", "not a chat model"),
    (RESIDENT, "already the GPU chat model"),
    ("qwen3.8-27b-uncensored-q6", "llama.cpp model"),
])
def test_a_wrong_smart_model_is_refused(smart_model, message):
    with pytest.raises(ValueError, match=message):
        _render(smart_model=smart_model)


def test_a_smart_model_that_does_not_fit_the_card_alone_is_refused():
    small = {"gpus": [{"name": "RTX 4080", "vram_gb": 16, "compute_cap": "8.9", "uuid": "GPU-bbbb"}],
             "ram_gb": 102, "cpu_cores": 48, "platform": "Linux"}
    with pytest.raises(ValueError, match="more than the 16.0GB primary GPU"):
        render(Source.from_dict({"hardware": small, "model": "auto", "plugins": "auto", "smart_model": SMART}),
               CATALOG)


# --- the model file and the bring-up --------------------------------------------------------------------

def test_the_smart_engines_model_file_is_required():
    rc = _render(smart_model=SMART)
    needed = required_model_files(rc.compose_dict(), rc.env, [compose.SMART_CHAT_SERVICE])
    assert [(n.file, n.service, n.optional) for n in needed] == [(SMART_FILE, compose.SMART_CHAT_SERVICE, False)]


def test_the_smart_engine_is_a_measured_model_like_the_resident():
    """Grafana and the dashboard list the engines the registry serves (ordo/control/engine_metrics.py):
    the smart engine declares itself as `local-chat-smart`, read from its NInfer log like the resident."""
    rc = _render(smart_model=SMART)
    served = served_models(rc.compose_dict(), rc.env, rc.gpu_inventory())
    smart = served["local-chat-smart"]
    assert (smart["service"], smart["kind"], smart["device"]) == (compose.SMART_CHAT_SERVICE, "chat", "gpu")
    assert smart["metrics"]["format"] == served["local-chat"]["metrics"]["format"] == "ninfer-log"
    assert smart["source"] == {"file": SMART_FILE}
    assert smart["config"]["ctx"] == int(rc.env["SMART_LLAMACPP_CTX_SIZE"])
    assert "local-chat-smart" not in served_models(_render().compose_dict(), _render().env, [])


COMPOSE = {"services": {
    "inference-engine-gpu": {"image": "x"},
    "model-gateway": {"image": "x"},
    "qdrant": {"image": "x", "profiles": ["rag"]},
    compose.SMART_CHAT_SERVICE: {"image": "x", "restart": "no", "profiles": [compose.SMART_CHAT_PROFILE],
                                 "labels": {stack.ON_DEMAND_LABEL: "true"}},
}}
IDLE = {"state": "idle", "leased": False, "running": [], "queued": [], "evicted_residents": {}}


@pytest.fixture
def whole_stack_up(tmp_path, monkeypatch):
    """`ordo up` against COMPOSE with docker, the lease read and the image/model steps recorded."""
    (tmp_path / "docker-compose.yml").write_text(yaml.safe_dump(COMPOSE), encoding="utf-8")
    monkeypatch.setattr(cli_stack, "_host_preflight", lambda *a, **k: True)
    monkeypatch.setattr(bringup, "read_gpu_status", lambda project: IDLE)
    calls: dict[str, list] = {"run": [], "images": [], "models": []}

    class Result:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr("ordo.host.bringup.subprocess.run", lambda cmd, *a, **k: calls["run"].append(list(cmd)) or Result())
    monkeypatch.setattr(bringup.images, "ensure_images",
                        lambda d, doc, services, **k: calls["images"].append(list(services)) or 0)
    monkeypatch.setattr(bringup.fetch, "ensure_models_for_render",
                        lambda d, doc, services, **k: calls["models"].append(list(services)) or 0)
    return tmp_path, calls


@pytest.mark.parametrize("flag, started", [
    ("--all", ["inference-engine-gpu", "model-gateway", "qdrant"]),
    ("--core", ["inference-engine-gpu", "model-gateway"]),
])
def test_a_whole_stack_up_never_starts_the_smart_engine_but_readies_it(whole_stack_up, flag, started):
    out, calls = whole_stack_up
    assert cli.main(["up", flag, "--out", str(out)]) == 0
    cmd = calls["run"][-1]
    assert cmd[cmd.index("up"):] == ["up", "-d", *started]
    # Its image is built and its model file fetched, though it is not started.
    assert compose.SMART_CHAT_SERVICE in calls["images"][-1]
    assert compose.SMART_CHAT_SERVICE in calls["models"][-1]


# --- the launcher guard, run for real -------------------------------------------------------------------

def _bash() -> str:
    path = shutil.which("bash")
    if not path:
        pytest.skip("bash not available on PATH")
    return path


class _Lease(http.server.BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):  # noqa: N802 - http.server's name
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


def _run_guard(tmp_path: Path, lease_body: bytes | None) -> subprocess.CompletedProcess:
    """run-on-demand.sh with a stub launcher, against a local /lease answering `lease_body` (None: nothing
    listening)."""
    scripts = tmp_path / "llamacpp-scripts"
    scripts.mkdir()
    guard = (ROOT / "scripts" / "llamacpp" / "run-on-demand.sh").read_text(encoding="utf-8")
    (scripts / "run-on-demand.sh").write_text(guard.replace("/llamacpp-scripts/", f"{scripts.as_posix()}/"),
                                              encoding="utf-8", newline="\n")
    (scripts / "stub-launcher.sh").write_text("echo ENGINE-LOADED\n", encoding="utf-8", newline="\n")
    server = None
    port = "9"  # discard: nothing listens
    if lease_body is not None:
        handler = type("Lease", (_Lease,), {"body": lease_body})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        port = str(server.server_address[1])
    try:
        env = {"PATH": "/usr/bin:/bin", "ORDO_ON_DEMAND_RESIDENT": "inference-engine-smart",
               "ORDO_LEASE_HOST": "127.0.0.1", "ORDO_LEASE_PORT": port}
        if "SYSTEMROOT" in os.environ:  # Windows sockets (Git Bash's /dev/tcp) need it
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        return subprocess.run([_bash(), (scripts / "run-on-demand.sh").as_posix(), "stub-launcher.sh"],
                              env=env, capture_output=True, text=True, timeout=20)
    finally:
        if server is not None:
            server.shutdown()


def test_the_guard_starts_the_engine_while_it_has_the_chat_slot(tmp_path):
    result = _run_guard(tmp_path, b'{"evicted_residents":[],"gpu_chat_up":false,"running_jobs":[],'
                                  b'"loaded_residents":["inference-engine-smart"]}')
    assert result.returncode == 0, result.stderr
    assert "ENGINE-LOADED" in result.stdout


@pytest.mark.parametrize("loaded", [b"[]", b'["inference-engine-gpu"]', b'["inference-engine-smart-old"]'])
def test_the_guard_exits_without_loading_when_another_model_has_the_slot(tmp_path, loaded):
    result = _run_guard(tmp_path, b'{"evicted_residents":[],"gpu_chat_up":true,"running_jobs":[],'
                                  b'"loaded_residents":' + loaded + b"}")
    assert result.returncode == 0, result.stderr
    assert "ENGINE-LOADED" not in result.stdout
    assert "does not have the chat slot" in result.stdout


def test_the_guard_refuses_when_the_lease_state_cannot_be_read(tmp_path):
    unreachable = _run_guard(tmp_path, None)
    assert unreachable.returncode == 1 and "ENGINE-LOADED" not in unreachable.stdout


def test_the_guard_refuses_an_ops_controller_without_loaded_residents(tmp_path):
    """An older ops-controller's /lease has no loaded_residents: the guard cannot tell, so it does not load."""
    result = _run_guard(tmp_path, b'{"evicted_residents":[],"gpu_chat_up":true,"running_jobs":[]}')
    assert result.returncode == 1 and "ENGINE-LOADED" not in result.stdout


# --- chat-switch and the gateway ------------------------------------------------------------------------

def test_chat_switch_is_rendered_with_the_smart_engine_and_swaps_the_two_residents():
    services = _render(smart_model=SMART).compose_dict()["services"]
    switch = services[compose.CHAT_SWITCH_SERVICE]
    assert switch["image"].startswith("ordo/gpu-gate")
    assert switch["entrypoint"] == ["python", "/app/chat_switch.py"]
    env = switch["environment"]
    assert env["SWITCH_RESIDENT_SERVICE"] == "inference-engine-gpu"    # the residents it asks to swap
    assert env["SWITCH_SMART_SERVICE"] == compose.SMART_CHAT_SERVICE
    assert not [key for key in env if key.startswith("ORDO_LEASE_")]   # it takes no lease
    assert env["SWITCH_RESIDENT_URL"] == "http://inference-engine-gpu:8080"
    assert env["SWITCH_SMART_URL"] == f"http://{compose.SMART_CHAT_SERVICE}:8080"
    assert "deploy" not in switch and "profiles" not in switch     # no GPU, always on with a smart model
    assert compose.CHAT_SWITCH_SERVICE not in _render().compose_dict()["services"]


def test_the_gateway_reads_the_smart_keys_only_when_a_smart_model_is_set():
    gateway_env = _render(smart_model=SMART).compose_dict()["services"]["model-gateway"]["environment"]
    for key in ("GATEWAY_CHAT_SWITCH_URL", "SMART_LLAMACPP_MODEL", "SMART_LLAMACPP_CTX_SIZE",
                "SMART_LLAMACPP_N_PREDICT", "SMART_LLAMACPP_VISION", "GATEWAY_SMART_REASONING_EFFORTS"):
        assert key in gateway_env, key
    plain = _render()
    assert not [k for k in plain.compose_dict()["services"]["model-gateway"]["environment"] if "SMART" in k]
    assert "GATEWAY_CHAT_SWITCH_URL" not in plain.env


GATEWAY_DIR = ROOT / "services" / "model-gateway"


def _gateway_config(tmp_path: Path, extra_env: dict[str, str]) -> tuple[subprocess.CompletedProcess, dict]:
    """The gateway entrypoint's templating, run for real up to LiteLLM's start, and the config it wrote."""
    out_path = tmp_path / "config.yaml"
    script = (GATEWAY_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    script = script.replace("/app/config.template.yaml", (GATEWAY_DIR / "litellm_config.yaml").as_posix())
    script = script.replace("/tmp/config.yaml", out_path.as_posix())
    script = script.replace("/app/secret-env.sh", (GATEWAY_DIR / "secret-env.sh").as_posix())
    script = script.replace("python3 /app/remove_models.py",
                            f'"{Path(sys.executable).as_posix()}" "{(GATEWAY_DIR / "remove_models.py").as_posix()}"')
    # Up to the MCP merge: the templating and the removal of an undeployed local-chat-smart. The callback
    # copies before it are image-only file moves.
    script = script[: script.index("python3 /app/merge_mcp_config.py")]
    script = re.sub(r"^cp /app/.*$", ":", script, flags=re.MULTILINE)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LITELLM_", "GATEWAY_", "SMART_"))}
    env.update({"LITELLM_MASTER_KEY": "sk-" + "a" * 40, "LLAMACPP_CTX_SIZE": "262144", "LLAMACPP_CPU_CTX": "131072",
                "LLAMACPP_MODEL": "Resident.ninfer", **extra_env})
    sh = shutil.which("sh") or pytest.skip("POSIX sh not available on PATH")
    result = subprocess.run([sh], input=script, env=env, capture_output=True, text=True, timeout=20)
    config = yaml.safe_load(out_path.read_text(encoding="utf-8")) if result.returncode == 0 else {}
    return result, config


def _entries(config: dict) -> dict[str, dict]:
    return {m["model_name"]: m for m in config["model_list"]}



def test_without_a_smart_model_the_gateway_calls_the_engine_and_serves_no_smart_alias(tmp_path):
    result, config = _gateway_config(tmp_path, {})
    assert result.returncode == 0, result.stderr
    entries = _entries(config)
    assert "local-chat-smart" not in entries
    for alias in ("local-chat", "local-chat-fast", "local-chat-gpu", "resident"):
        assert entries[alias]["litellm_params"]["api_base"] == "http://inference-engine-gpu:8080/v1", alias


def test_with_a_smart_model_both_models_go_through_chat_switch(tmp_path):
    rc = _render(smart_model=SMART)
    smart_env = {k: v for k, v in rc.env.items() if k.startswith(("SMART_", "GATEWAY_SMART_", "GATEWAY_CHAT_"))}
    result, config = _gateway_config(tmp_path, smart_env)
    assert result.returncode == 0, result.stderr
    entries = _entries(config)
    for alias in ("local-chat", "local-chat-fast", "local-chat-gpu", "resident"):
        assert entries[alias]["litellm_params"]["api_base"] == "http://chat-switch:8080/resident/v1", alias
    smart = entries["local-chat-smart"]
    assert smart["litellm_params"]["api_base"] == "http://chat-switch:8080/smart/v1"
    assert smart["litellm_params"]["model"] == f"openai/{SMART_FILE}"   # NInfer serves only its own id
    assert smart["litellm_params"]["allowed_openai_params"] == ["reasoning_effort"]
    assert smart["litellm_params"]["additional_drop_params"] == []
    assert smart["model_info"]["max_input_tokens"] == 524288
    assert smart["model_info"]["supports_vision"] is True
    # No CPU failover for the smart model: it waits for the GPU instead.
    fallbacks = {k for group in config["router_settings"]["fallbacks"] for k in group}
    assert "local-chat-smart" not in fallbacks


def test_a_smart_switch_url_without_the_smart_model_refuses_to_start(tmp_path):
    result, _ = _gateway_config(tmp_path, {"GATEWAY_CHAT_SWITCH_URL": "http://chat-switch:8080"})
    assert result.returncode != 0 and "SMART_LLAMACPP_MODEL" in result.stderr


# --- the real images ------------------------------------------------------------------------------------

RECORDING_STUB = r'''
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
        self._reply({"object": "list", "data": []})
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open("/tmp/requests.jsonl", "a") as f:
            f.write(json.dumps({"path": self.path, "body": body}) + "\n")
        self._reply({"id": "x", "object": "chat.completion", "created": 0, "model": body.get("model"),
                     "choices": [{"index": 0, "finish_reason": "stop",
                                  "message": {"role": "assistant", "content": "ok"}}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
    def log_message(self, *a):
        pass
http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Stub).serve_forever()
'''

CLIENT = r'''
import json, sys, urllib.request
model, key, tag, effort = sys.argv[1:5]
payload = {"model": model, "messages": [{"role": "user", "content": tag}], "max_tokens": 4, "reasoning_effort": effort}
req = urllib.request.Request("http://127.0.0.1:11435/v1/chat/completions", data=json.dumps(payload).encode(),
                             method="POST", headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
print(urllib.request.urlopen(req, timeout=60).status)
'''

READY = 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:11435/health/liveliness", timeout=5)'


def _docker(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=check)


def _require_docker() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    try:
        if _docker("info", "--format", "{{.ServerVersion}}", timeout=30, check=False).returncode != 0:
            pytest.skip("docker is not reachable")
    except (OSError, subprocess.SubprocessError):
        pytest.skip("docker is not reachable")


@pytest.mark.docker
def test_the_gateway_image_routes_each_model_to_its_switch_path():
    _require_docker()
    rc = _render(smart_model=SMART)
    smart_env = {k: v for k, v in rc.env.items() if k.startswith(("SMART_", "GATEWAY_SMART_", "GATEWAY_CHAT_"))}
    suffix = uuid.uuid4().hex[:10]
    image, network = f"ordo-test-gateway-smart:{suffix}", f"ordo-test-gw-smart-{suffix}"
    stub, proxy = f"ordo-test-gw-smart-stub-{suffix}", f"ordo-test-gw-smart-{suffix}"
    key = "sk-" + "b" * 40
    try:
        _docker("build", "-q", "-t", image, GATEWAY_DIR.as_posix(), timeout=900)
        _docker("network", "create", network)
        _docker("run", "-d", "--name", stub, "--network", network, "--network-alias", "chat-switch",
                "--entrypoint", "python3", image, "-c", RECORDING_STUB)
        env = ["-e", f"LITELLM_MASTER_KEY={key}", "-e", "LLAMACPP_CTX_SIZE=262144", "-e", "LLAMACPP_CPU_CTX=131072",
               "-e", "LLAMACPP_MODEL=Resident.ninfer", "-e", "MCP_SERVERS_FILE=/tmp/mcp_servers.yaml",
               "-e", "GATEWAY_GPU_REASONING_EFFORTS=none,low,medium,high"]
        for name, value in smart_env.items():
            env += ["-e", f"{name}={value}"]
        _docker("run", "-d", "--name", proxy, "--network", network, *env, "--entrypoint", "sh", image, "-c",
                "printf 'mcp_servers: {}\\n' > /tmp/mcp_servers.yaml && exec /app/entrypoint.sh")
        deadline = time.monotonic() + 240
        while _docker("exec", proxy, "python3", "-c", READY, check=False, timeout=30).returncode != 0:
            assert time.monotonic() < deadline, _docker("logs", "--tail", "60", proxy, check=False).stderr
            time.sleep(2)
        for model, effort in (("local-chat-smart", "max"), ("local-chat", "high")):
            sent = _docker("exec", proxy, "python3", "-c", CLIENT, model, key, f"tag-{model}", effort,
                           check=False, timeout=90)
            assert sent.stdout.strip() == "200", (sent.stdout, sent.stderr)
        lines = _docker("exec", stub, "cat", "/tmp/requests.jsonl").stdout.splitlines()
        received = {}
        for line in lines:
            record = json.loads(line)
            received[record["body"]["messages"][0]["content"]] = record
    finally:
        for name in (proxy, stub):
            _docker("rm", "-f", name, check=False)
        _docker("network", "rm", network, check=False)
        _docker("rmi", "-f", image, check=False)
    smart, resident = received["tag-local-chat-smart"], received["tag-local-chat"]
    assert smart["path"] == "/smart/v1/chat/completions"
    assert smart["body"]["model"] == SMART_FILE and smart["body"]["reasoning_effort"] == "max"
    assert resident["path"] == "/resident/v1/chat/completions"
    assert resident["body"]["model"] == "Resident.ninfer" and resident["body"]["reasoning_effort"] == "high"


@pytest.mark.docker
def test_the_gpu_gate_image_runs_chat_switch():
    """The image carries chat_switch.py and its imports resolve as the image's user: with no configuration
    it starts, names every missing setting and exits 2."""
    _require_docker()
    image = f"ordo-test-gpu-gate-switch:{uuid.uuid4().hex[:10]}"
    try:
        _docker("build", "-q", "-t", image, (ROOT / "services" / "gpu-gate").as_posix(), timeout=900)
        result = _docker("run", "--rm", "--entrypoint", "python", image, "/app/chat_switch.py", check=False)
    finally:
        _docker("rmi", "-f", image, check=False)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "SWITCH_RESIDENT_URL is required" in result.stderr
