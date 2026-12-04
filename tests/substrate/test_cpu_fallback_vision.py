"""The CPU fallback reads images too, so vision survives a GPU lease.

`local-chat` fails over to `inference-engine-cpu` while a render holds the GPU. Before 2026-10-04 that server
loaded no projector, so any image failed for the length of every render ("image input is not
supported"). It now loads its model's own projector. These tests keep the three places that
describe it in step: the catalog pins the file (so `ordo fetch` provisions it), the CPU service
passes that same file as --mmproj, and the gateway advertises vision for both CPU names.
"""
from __future__ import annotations

from pathlib import Path

import yaml

from ordo.render import engine
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.models_volume import required_model_files
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
PROFILE_5090 = {"gpus": [{"name": "RTX 5090", "vram_gb": 32, "compute_cap": "12.0", "uuid": "GPU-aaaa"}],
                "ram_gb": 128, "cpu_cores": 48, "platform": "Linux"}


def _fallback_projector_file() -> str:
    entry = CATALOG.by_file(engine.CPU_FALLBACK_DEFAULT_FILE)
    projector = entry.projector
    assert projector.source and projector.sha256, "the CPU fallback's projector must be pinned to download"
    return projector.file


def _cpu_command() -> list[str]:
    rc = render(Source.from_dict({"hardware": PROFILE_5090, "model": "qwen3.8-27b-heretic-ara-ninfer",
                                  "plugins": ["inference-engine-cpu"]}), CATALOG, REGISTRY)
    return [str(arg) for arg in rc.compose_dict()["services"]["inference-engine-cpu"]["command"]], rc


def test_the_cpu_service_loads_the_catalog_projector():
    command, _ = _cpu_command()
    assert command[command.index("--mmproj") + 1] == f"/models/{_fallback_projector_file()}"


def test_the_cpu_service_processes_prompts_in_2048_token_batches():
    # The +17% prefill this service exists for (plugin.yaml: llama.cpp's 512 default is slower at
    # the same thread count); if a later edit drops or lowers these, the gain disappears silently -
    # pin them like every other behaviour-critical flag on this service.
    command, _ = _cpu_command()
    assert command[command.index("--batch-size") + 1] == "2048"
    assert command[command.index("--ubatch-size") + 1] == "2048"


def test_the_cpu_service_drafts_tokens_with_the_models_mtp_head():
    command, _ = _cpu_command()
    assert command[command.index("--spec-type") + 1] == "draft-mtp"
    assert command[command.index("--spec-draft-n-max") + 1] == "2"
    # This model ships its MTP head as a separate GGUF: the service must load the one the catalog pins.
    head = CATALOG.by_file(engine.CPU_FALLBACK_DEFAULT_FILE).mtp_head
    assert head.source and head.sha256, "the CPU fallback's MTP head must be pinned to download"
    assert command[command.index("--spec-draft-model") + 1] == f"/models/{head.file}"


def test_the_mtp_head_is_a_required_model_file_so_fetch_provisions_it():
    _, rc = _cpu_command()
    needed = required_model_files(rc.compose_dict(), rc.env, ["inference-engine-cpu"])
    head = CATALOG.by_file(engine.CPU_FALLBACK_DEFAULT_FILE).mtp_head
    assert head.file in {n.file for n in needed if not n.optional}


def test_the_cpu_service_reads_the_ngram_table_from_disk_on_demand():
    # Lazy reading needs mmap. With `--load-mode none` the whole 36GB file is read into RAM instead
    # of the ~16GiB the model needs resident.
    command, _ = _cpu_command()
    assert command[command.index("--load-mode") + 1] == "mmap"
    assert command[command.index("--lazy-mode") + 1] == "auto"


def test_the_projector_is_a_required_model_file_so_fetch_provisions_it():
    _, rc = _cpu_command()
    needed = required_model_files(rc.compose_dict(), rc.env, ["inference-engine-cpu"])
    assert _fallback_projector_file() in {n.file for n in needed if not n.optional}


def test_the_gateway_advertises_vision_for_both_cpu_names():
    config = yaml.safe_load((ROOT / "services" / "model-gateway" / "litellm_config.yaml").read_text())
    cpu = [m for m in config["model_list"] if m["litellm_params"].get("api_base", "").startswith("http://inference-engine-cpu")]
    assert len(cpu) == 2
    assert all(m["model_info"]["supports_vision"] is True for m in cpu)


def test_the_gateway_drops_reasoning_effort_for_both_cpu_names():
    # The CPU model's chat template accepts only low, high and xhigh: llama.cpp answers 400 to
    # `reasoning_effort: medium`. Without the drop, a failover request carrying it fails on the fallback.
    config = yaml.safe_load((ROOT / "services" / "model-gateway" / "litellm_config.yaml").read_text())
    cpu = [m for m in config["model_list"] if m["litellm_params"].get("api_base", "").startswith("http://inference-engine-cpu")]
    assert len(cpu) == 2
    assert all("reasoning_effort" in m["litellm_params"]["additional_drop_params"] for m in cpu)


def test_the_cpu_service_unloads_its_model_when_idle():
    # The fallback is not hot: llama.cpp frees the ~16GiB of weights after 10 idle minutes and
    # reloads them on the next request (plugin.yaml). Dropping the flag silently pins the RAM again.
    command, _ = _cpu_command()
    assert command[command.index("--sleep-idle-seconds") + 1] == "600"
