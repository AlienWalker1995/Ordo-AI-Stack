"""The NInfer backend: a catalog model whose `backend: ninfer` the render serves from the same single GPU
chat service (`inference-engine-gpu`) as every llama.cpp model, so the gateway, the scheduler, the dashboard and
Hermes keep one contract. What changes with the backend is only what the service runs: the image, the
launcher and the flags. Rolling back is a one-line `model:` change."""
from __future__ import annotations

from pathlib import Path

import pytest

from ordo.render import compose as compose_mod
from ordo.render.catalog import Catalog, Model
from ordo.render.config import Source
from ordo.render.engine import render

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
NINFER = "qwen3.8-27b-nvfp4-ninfer"
SWIFT = "swift-1.5-qwen3.8-flash-next-iq2xs"
TURBO = "qwen3.8-27b-turbo-fable-q6"
PROFILE_5090 = {"gpus": [{"name": "RTX 5090", "vram_gb": 31.8, "compute_cap": "12.0", "uuid": "GPU-aaaa"}],
                "ram_gb": 102, "cpu_cores": 48, "platform": "Linux"}


def _render(model: str, **extra):
    return render(Source.from_dict({"hardware": PROFILE_5090, "tier": "auto", "model": model, "plugins": "auto",
                                    **extra}), CATALOG)


def _entry(**extra) -> dict:
    base = {"id": "n", "file": "m.ninfer", "source": "https://example.invalid/m.ninfer", "sha256": "a" * 64,
            "requires": {"vram_gb": 25}, "tier": "ultra", "backend": "ninfer", "backend_image": "ordo/ninfer"}
    base.update(extra)
    return base


# --- the catalog -------------------------------------------------------------------------------------------

def test_an_unknown_backend_is_refused():
    with pytest.raises(ValueError, match="backend"):
        Model.from_dict(_entry(backend="vllm"))


def test_a_ninfer_model_must_name_its_engine_image():
    with pytest.raises(ValueError, match="backend_image"):
        Model.from_dict(_entry(backend_image=None))


def test_vision_options_belong_to_the_ninfer_backend():
    model = Model.from_dict(_entry(vision={"enabled": False, "max_context": 200000}))
    assert model.vision is False and model.vision_max_context == 200000
    with pytest.raises(ValueError, match="vision"):
        Model.from_dict(_entry(backend="llama.cpp", backend_image=None, vision={"enabled": True}))


def test_the_ninfer_entry_pins_the_official_v3_artifact():
    model = CATALOG.get(NINFER)
    assert model.backend == "ninfer" and model.backend_image == "ordo/ninfer"
    assert model.file == "qwen3_8_27b_nvfp4.ninfer"
    assert model.sha256 == "74d2c57145e6ff11d1d2faa79594477f9bc903a611af1fb20218189fbbb77d82"
    assert model.size_bytes == 23719715844
    assert "/resolve/a107ba1b5b0609d9ca90d5ed61439f5f5cc7d64d/" in model.source
    for flag in ("--kv-dtype fp8", "--spec mtp", "--draft-tokens 3", "--proposal-head optimized", "--preserve-thinking",
                 "--max-concurrency 1"):
        assert flag in model.extra_args
    assert model.vision is False and model.vision_max_context == 200000
    assert model.auto is False


# --- the render ------------------------------------------------------------------------------------------

def test_ninfer_renders_the_same_gpu_chat_service_with_its_own_launcher():
    rc = _render(NINFER)
    svc = rc.compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-ninfer-serve.sh"]
    assert "command" not in svc                      # no llama.cpp --metrics flag
    assert svc["image"].startswith("ordo/ninfer")
    # still pinned to the primary card, still the bind-config-labelled launcher directory
    assert any("/llamacpp-scripts" in v for v in svc["volumes"])
    assert "models-gguf:/models:ro" in svc["volumes"]
    assert svc["environment"]["CUDA_VISIBLE_DEVICES"] == "GPU-aaaa"


NEMOCHONK = "nemochonk-nano-95b-a7b-uncensored-ninfer-all"


def test_ninfer_all_renders_the_same_gpu_chat_service_with_the_forks_launcher():
    rc = _render(NEMOCHONK)
    svc = rc.compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-ninfer-all-serve.sh"]
    assert "command" not in svc
    assert svc["image"].startswith("ordo/ninfer-all")
    assert svc["healthcheck"]["test"][:2] == ["CMD", "bash"]  # the image has bash and no curl
    assert svc["environment"]["CUDA_VISIBLE_DEVICES"] == "GPU-aaaa"
    assert rc.env["LLAMACPP_VISION"] == "1"


def test_nemochonk_registers_its_measured_footprint_with_room_for_the_embedder():
    rc = _render(NEMOCHONK)
    # measured 2026-12-18: 29.3GiB on the card at 524,288 tokens, expert cache capped at 10,240MiB
    assert rc.resident_vram_gb() == pytest.approx(29.3, abs=0.05)
    assert rc.resident_vram_gb() + 1.0 <= PROFILE_5090["gpus"][0]["vram_gb"]
    # uncapped, the expert cache fills the card and the embedder has no room
    assert "--expert-cache-mib 10240" in CATALOG.get(NEMOCHONK).extra_args


def test_a_ninfer_all_model_must_name_its_engine_image():
    with pytest.raises(ValueError, match="backend_image"):
        Model.from_dict(_entry(backend="ninfer-all", backend_image=None))


def test_the_ninfer_all_launcher_speaks_the_forks_option_names(tmp_path):
    """The fork's ninfer-serve refuses upstream's --max-tokens, --thinking-budget and --pending-timeout
    ("unknown argument", the first 2026-12-18 start). Run the real launcher with a stub engine and check
    the argv it builds."""
    import shutil
    import subprocess

    sh = shutil.which("sh") or shutil.which("bash")
    if not sh:
        pytest.skip("POSIX sh not available on PATH")
    script = (ROOT / "scripts" / "llamacpp" / "run-ninfer-all-serve.sh").read_text(encoding="utf-8")
    script = script.replace("exec /usr/local/bin/ninfer-serve", "printf '%s\\n'")
    env = {"PATH": "/usr/bin:/bin", "LLAMACPP_MODEL": "m.ninfer", "LLAMACPP_CTX_SIZE": "524288",
           "LLAMACPP_N_PREDICT": "65536", "LLAMACPP_REASONING_BUDGET": "32768", "LLAMACPP_VISION": "1",
           "LLAMACPP_EXTRA_ARGS": CATALOG.get(NEMOCHONK).extra_args}
    result = subprocess.run([sh], input=script, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    argv = result.stdout.splitlines()[1:]  # the first line is the launcher's own log line
    assert argv[:4] == ["/models/m.ninfer", "--host", "0.0.0.0", "--port"]
    for upstream_only in ("--max-tokens", "--thinking-budget", "--pending-timeout"):
        assert upstream_only not in argv, upstream_only
    for pair in (("--default-max-tokens", "65536"), ("--default-thinking-budget", "32768"),
                 ("--pending-timeout-ms", "1200000"), ("--max-context", "524288")):
        assert argv[argv.index(pair[0]) + 1] == pair[1], pair
    assert "--vision" in argv


def test_ninfer_sizes_the_full_262144_window():
    # The CPU fallback's window against this one is owned by the context-coupling change, not here.
    rc = _render(NINFER)
    assert rc.ctx_size == 262144
    assert rc.env["LLAMACPP_CTX_SIZE"] == "262144"
    assert rc.env["LLAMACPP_MODEL"] == "qwen3_8_27b_nvfp4.ninfer"
    assert "LLAMACPP_VISION" not in rc.env                # text only by default


def test_the_scheduler_footprint_leaves_room_for_the_embedder():
    rc = _render(NINFER)
    # measured: 29.3GiB on the card at 262,144 tokens with fp8 KV and MTP3
    assert rc.resident_vram_gb() == pytest.approx(29.35, abs=0.05)
    assert rc.resident_vram_gb() + 1.0 <= PROFILE_5090["gpus"][0]["vram_gb"]


def test_vision_is_an_explicit_override_that_costs_context():
    rc = _render(NINFER, overrides={"inference-engine-gpu": {"vision": True}})
    assert rc.env["LLAMACPP_VISION"] == "1"
    assert rc.ctx_size == 200000 and rc.env["LLAMACPP_CTX_SIZE"] == "200000"


def test_vision_override_on_a_llama_cpp_model_is_a_render_error():
    with pytest.raises(ValueError, match="vision"):
        _render(TURBO, overrides={"inference-engine-gpu": {"vision": True}})


def test_llama_cpp_models_keep_their_launcher_and_metrics():
    svc = _render(SWIFT).compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-llama-server.sh"]
    assert svc["command"] == [compose_mod.LLAMACPP_METRICS_ARG]


def test_the_ninfer_artifact_is_required_in_the_models_volume():
    from ordo.render.models_volume import required_model_files
    rc = _render(NINFER)
    files = {n.file for n in required_model_files(rc.compose_dict(), rc.env, ["inference-engine-gpu"]) if not n.optional}
    assert "qwen3_8_27b_nvfp4.ninfer" in files


def test_the_gateway_drops_strict_from_tools_for_ninfer_only():
    """NInfer answers a `strict: true` tool with 400 strict_tools_not_supported, and Hermes and other
    clients send strict tools, so its entry turns on the gateway's strict drop. llama.cpp accepts them."""
    assert _render(NINFER).env.get("GATEWAY_DROP_TOOL_STRICT") == "true"
    assert "GATEWAY_DROP_TOOL_STRICT" not in _render(SWIFT).env


# --- the Heretic ARA artifact: same engine, same service, the official entry stays as the rollback ---

HERETIC = "qwen3.8-27b-heretic-ara-ninfer"


def test_the_heretic_entry_serves_on_the_same_ninfer_service():
    rc = _render(HERETIC)
    svc = rc.compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-ninfer-serve.sh"]
    assert svc["image"].startswith("ordo/ninfer")
    assert rc.env["LLAMACPP_MODEL"] == "qwen3_8_27b_heretic_ara.ninfer"
    assert rc.ctx_size == 262144
    assert rc.env["LLAMACPP_VISION"] == "1"               # vision on by default, full window kept
    assert rc.env["GATEWAY_DROP_TOOL_STRICT"] == "true"


def test_the_heretic_footprint_is_its_measured_size():
    rc = _render(HERETIC)
    # measured: 27.6GiB on the card at 262,144 tokens with fp8 KV, MTP3 and the vision encoder,
    # about 0.7GiB of it baseline
    assert rc.resident_vram_gb() == pytest.approx(26.95, abs=0.05)
    assert rc.resident_vram_gb() + 1.0 <= PROFILE_5090["gpus"][0]["vram_gb"]


def test_the_official_entry_stays_as_the_rollback():
    assert _render(NINFER).env["LLAMACPP_MODEL"] == "qwen3_8_27b_nvfp4.ninfer"


def test_heretic_vision_keeps_the_full_window():
    rc = _render(HERETIC)
    assert rc.env["LLAMACPP_VISION"] == "1"
    assert rc.ctx_size == 262144


def test_heretic_vision_can_still_be_turned_off():
    rc = _render(HERETIC, overrides={"inference-engine-gpu": {"vision": False}})
    assert "LLAMACPP_VISION" not in rc.env
    assert rc.ctx_size == 262144


HERETIC_NVFP4 = "qwen3.8-27b-heretic-ara-nvfp4-ninfer"


def test_the_heretic_nvfp4_entry_serves_on_the_same_ninfer_service():
    rc = _render(HERETIC_NVFP4)
    svc = rc.compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-ninfer-serve.sh"]
    assert rc.env["LLAMACPP_MODEL"] == "qwen3_8_27b_heretic_ara_nvfp4.ninfer"
    assert rc.ctx_size == 262144
    assert rc.env["GATEWAY_DROP_TOOL_STRICT"] == "true"
    # the official NVFP4 footprint, beside the embedder's reserve
    assert rc.resident_vram_gb() == pytest.approx(29.35, abs=0.05)
    # the groupwise build stays as the rollback
    assert _render(HERETIC).env["LLAMACPP_MODEL"] == "qwen3_8_27b_heretic_ara.ninfer"


HUIHUI_NVFP4 = "qwen3.8-27b-huihui-abliterated-nvfp4-ninfer"


def test_the_huihui_nvfp4_entry_serves_with_vision_on_the_ninfer_service():
    rc = _render(HUIHUI_NVFP4)
    svc = rc.compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-ninfer-serve.sh"]
    assert rc.env["LLAMACPP_MODEL"] == "qwen3_8_27b_huihui_abliterated_nvfp4.ninfer"
    assert rc.env["LLAMACPP_VISION"] == "1"
    # NVFP4 weights plus the vision encoder leave room for 200,000 tokens beside the embedder
    assert rc.ctx_size == 200000
    assert rc.env["GATEWAY_DROP_TOOL_STRICT"] == "true"


QWEN4 = "qwen4-35b-a3b-openuncensored-ninfer"


def test_the_qwen4_entry_serves_vision_and_half_the_native_window_with_dflash2():
    rc = _render(QWEN4)
    svc = rc.compose_dict()["services"]["inference-engine-gpu"]
    assert svc["entrypoint"] == ["/bin/sh", "/llamacpp-scripts/run-ninfer-serve.sh"]
    assert rc.env["LLAMACPP_MODEL"] == "qwen4_35b_a3b_openuncensored.ninfer"
    assert rc.env["LLAMACPP_VISION"] == "1"
    # The engine's auto pool holds ~779,700 tokens; one 524,288-token request fits with vision loaded
    assert rc.ctx_size == 524288 and rc.env["LLAMACPP_CTX_SIZE"] == "524288"
    assert "--spec dflash2 --draft-tokens 7 --proposal-head full" in rc.env["LLAMACPP_EXTRA_ARGS"]
    # Without it the model's reasoning loops on long agent calls (see the entry's catalog note).
    assert "--presence-penalty 1.0" in rc.env["LLAMACPP_EXTRA_ARGS"]
    assert rc.env["GATEWAY_DROP_TOOL_STRICT"] == "true"


def test_the_qwen4_footprint_is_its_measured_size():
    rc = _render(QWEN4)
    # measured: 30.8GiB on the card (auto pool, vision, fp8 KV, DFlash2)
    assert rc.resident_vram_gb() == pytest.approx(30.75, abs=0.05)
    assert rc.resident_vram_gb() + 1.0 <= PROFILE_5090["gpus"][0]["vram_gb"]


def test_every_ninfer_entry_queues_on_the_gpu_instead_of_failing_over_to_the_cpu():
    """Chat runs one request at a time, first come first served. With a small or short pending queue a
    waiting request failed with "queue is full" (429) or "expired" (503) and the gateway moved it to the CPU
    fallback, which reads a ~100k-token prompt at a few tok/s (26 such fallbacks on 2026-10-29). The queue
    holds the observed peak of waiting requests, and a request may wait 20 minutes but never so long that
    the gateway's own timeout cuts it off before it is answered."""
    import re

    import yaml

    gateway = yaml.safe_load((ROOT / "services" / "model-gateway" / "litellm_config.yaml").read_text(encoding="utf-8"))
    gpu = next(m for m in gateway["model_list"] if m["model_name"] == "local-chat")
    gateway_timeout_ms = int(gpu["litellm_params"]["stream_timeout"]) * 1000
    entries = [m for m in CATALOG.models if m.backend in ("ninfer", "ninfer-all")]
    assert {m.backend for m in entries} == {"ninfer", "ninfer-all"}
    # The NInfer-all fork names the same millisecond option --pending-timeout-ms.
    timeout_flag = {"ninfer": "--pending-timeout", "ninfer-all": "--pending-timeout-ms"}
    for model in entries:
        assert "--max-concurrency 1" in model.extra_args, model.id
        pending = re.search(r"--max-pending-requests (\d+)", model.extra_args)
        timeout = re.search(rf"{timeout_flag[model.backend]} (\d+)\b", model.extra_args)
        assert pending and int(pending.group(1)) >= 64, model.id
        assert timeout and 1200000 <= int(timeout.group(1)) < gateway_timeout_ms, model.id


def test_the_cpu_fallback_also_serves_one_request_at_a_time():
    """The CPU fallback is a single llama.cpp slot too: a second request waits in llama.cpp's queue,
    in arrival order, rather than splitting the CPU between two long prompts."""
    import yaml

    manifest = yaml.safe_load((ROOT / "services" / "inference-engine-cpu" / "plugin.yaml").read_text(encoding="utf-8"))
    command = next(s for s in manifest["services"] if s["name"] == "inference-engine-cpu")["command"]
    assert command[command.index("--parallel") + 1] == "1"

