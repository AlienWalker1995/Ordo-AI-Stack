"""Each service receives only the derived config it reads.

The rendered out/.env reached 43 services through a shared `env_file: .env`. Every key was therefore a
dependency of every one of them: a render that changed one key (a model switch, a plugin's
`*_ENABLED` flag) changed all 43 config hashes, and the next `up` recreated the whole stack, GPU
residents included. Now `.env` is only the compose INTERPOLATION source (`--env-file`): a service
declares the derived NAMES it reads (`derived_env:` on a plugin service, agent or dashboard manifest,
or the core lists in ordo/render/compose.py) and the renderer passes exactly those as `KEY: ${KEY?...}`.

SPEC below is the contract, derived from what each process actually reads (entrypoints, service code,
third-party images, the agent's skills and cron scripts). Giving a service another derived key means
changing SPEC on purpose.
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from ordo.render import compose as compose_mod
from ordo.render.agents import Agent, AgentRegistry
from ordo.render.catalog import Catalog
from ordo.render.compose import OPTIONAL_SECRET_KEYS
from ordo.render.config import Source
from ordo.render.dashboards import Dashboard, DashboardRegistry
from ordo.render.engine import GATED_SERVICE_URL_ENV, render
from ordo.render.plugins import PluginRegistry, PluginService

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
# The site keys the edge and memory-vault plugins require, plus every optional `site:` knob a service
# reads at runtime, so every derived key a service can read is present in this render.
SITE = {"CADDY_BIND": "127.0.0.1", "CADDY_TAILNET_HOSTNAME": "host.example.ts.net",
        "CADDY_TAILNET_DOMAIN": "example.ts.net", "SSO_ALLOWED_EMAILS": "me@example.com", "MEMORY_VAULT_PATH": "/srv/vault",
        "HERMES_MAX_TOKENS": "32768",
        "HERMES_COMPRESSION_THRESHOLD_PERCENT": "0.8", "LLAMACPP_OVERRIDE_KV": "x=int:1",
        "LLAMACPP_CPU_MODEL": "cpu.gguf", "LLAMACPP_EMBED_MODEL": "embed.gguf",
        "IMMICH_UPLOAD_LOCATION": "/srv/immich", "GOOGLE_WORKSPACE_MCP_USER": "auditor@example.com",
        "BAMBU_HOST": "192.0.2.10", "BAMBU_MODEL": "P1S",
        # The operator's own address for Immich, which renders the keys of its Google-only lock.
        "IMMICH_PUBLIC_URL": "https://photos.example.com", "IMMICH_TRUSTED_PROXIES": "192.0.2.10"}
# A model placement (catalog n_cpu_moe, cpu_threads, load_mode), which the auto-picked model does not
# declare: set here so its keys render, like the optional `site:` knobs above.
PLACEMENT = {"n_cpu_moe": 4, "threads": 8, "load_mode": "mmap-lazy"}
# Every chat model declares `gateway: {drop_tool_strict: true}` here (no catalog model does yet), so the
# gateway key it renders is present, like the placement above.
GATEWAY_CATALOG = Catalog([dataclasses.replace(m, gateway_drop_tool_strict=True) for m in CATALOG.models],
                          CATALOG.support_models)
HW = {"gpus": [{"name": "RTX 5090", "vram_gb": 32, "uuid": "GPU-aaaa"},
               {"name": "GTX 1070", "vram_gb": 8, "uuid": "GPU-bbbb"}], "ram_gb": 128, "cpu_cores": 32}
# NInfer needs a Blackwell card (catalog min_compute_cap 12.0).
NINFER_HW = {**HW, "gpus": [{**HW["gpus"][0], "compute_cap": "12.0"}, HW["gpus"][1]]}
# The operator's plugin set, so every service renders.
PLUGINS = ["comfyui", "song-gen", "image-gen", "voice", "rag", "qdrant-rag", "inference-engine-cpu", "open-webui",
           "searxng-web", "searxng", "comfyui-mcp",
           "orchestration", "hermes-dashboard", "monitoring", "memory-vault", "edge", "tailnet-names",
           "obsidian-livesync", "langfuse", "evals", "immich"]

SPEC: dict[str, set[str]] = {
    # scripts/llamacpp/run-llama-server.sh builds the llama-server argv from these.
    "inference-engine-gpu": {"LLAMACPP_MODEL", "LLAMACPP_CTX_SIZE", "LLAMACPP_PARALLEL", "LLAMACPP_ROPE_SCALING",
                 "LLAMACPP_ROPE_SCALE", "LLAMACPP_YARN_ORIG_CTX", "LLAMACPP_GPU_LAYERS", "LLAMACPP_FLASH_ATTN",
                 "LLAMACPP_N_PREDICT", "LLAMACPP_REASONING_BUDGET", "LLAMACPP_MMPROJ",
                 "LLAMACPP_ENABLE_KV_CACHE_QUANTIZATION", "LLAMACPP_KV_CACHE_TYPE_K", "LLAMACPP_KV_CACHE_TYPE_V",
                 "LLAMACPP_EXTRA_ARGS", "LLAMACPP_OVERRIDE_KV", "LLAMACPP_N_CPU_MOE", "LLAMACPP_THREADS",
                 "LLAMACPP_LOAD_MODE"},
    # services/model-gateway/entrypoint.sh writes these into LiteLLM's model_info.
    "model-gateway": {"LLAMACPP_CTX_SIZE", "LLAMACPP_N_PREDICT", "LLAMACPP_CPU_CTX", "LLAMACPP_MODEL",
                      "LLAMACPP_IMAGE", "LLAMACPP_MMPROJ", "LOCAL_INPUT_COST_PER_TOKEN",
                      "LOCAL_OUTPUT_COST_PER_TOKEN", "LLAMACPP_CPU_MODEL", "LLAMACPP_EMBED_MODEL",
                      "GATEWAY_DROP_TOOL_STRICT"},
    # services_catalog.py builds the cards' Open links from the edge hostname / tailnet domain; the
    # console and orchestration routes reach ComfyUI through its gate.
    "dashboard": {"CADDY_TAILNET_HOSTNAME", "CADDY_TAILNET_DOMAIN", "TAILNET_NAMES_ENABLED", "COMFYUI_URL"},
    # The gated ComfyUI URL: the dialogue publisher, the reel/image scripts and the baked comfyui
    # skill all submit to $COMFYUI_URL (AR2). Without it they fall back to a
    # direct address, which bypasses the GPU lease. The entrypoint seeds the context window and the two
    # Hermes budget knobs into config.yaml, and selects the comfyui image provider only while
    # image-gen is enabled.
    "agent": {"COMFYUI_URL", "IMAGE_GEN_ENABLED", "LLAMACPP_CTX_SIZE", "HERMES_MAX_TOKENS",
              "HERMES_COMPRESSION_THRESHOLD_PERCENT"},
    # The official couchdb image's docker-entrypoint.sh creates the admin from COUCHDB_USER.
    "couchdb": {"COUCHDB_USER"},
    # services/immich/write-config.mjs builds the Google sign-in redirect and the external domain from it.
    "immich-server": {"IMMICH_PUBLIC_URL", "IMMICH_SSO_ONLY", "IMMICH_ALLOW_SETUP", "IMMICH_TRUSTED_PROXIES"},
}


@pytest.fixture(scope="module")
def rendered():
    rc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": PLUGINS, "site": SITE,
                                  "overrides": {"inference-engine-gpu": PLACEMENT}}),
                GATEWAY_CATALOG, REGISTRY)
    return rc, rc.compose_dict()["services"]


def _derived_refs(service: dict, env_keys: set[str]) -> set[str]:
    """The derived keys a service receives as a pass-through `KEY: ${KEY?...}` reference."""
    found = set()
    for name, value in (service.get("environment") or {}).items():
        if name in env_keys and re.fullmatch(rf"\$\{{{name}\?[^}}]*\}}", str(value)):
            found.add(name)
    return found


def test_no_service_loads_the_whole_env_file(rendered):
    _, services = rendered
    loaders = sorted(name for name, svc in services.items() if svc.get("env_file"))
    assert loaders == []


def test_each_service_receives_exactly_its_derived_keys(rendered):
    rc, services = rendered
    got = {name: _derived_refs(svc, set(rc.env)) for name, svc in services.items()}
    assert {k: v for k, v in got.items() if v} == SPEC


def test_every_env_name_is_declared(rendered):
    """A service's environment is its own env block + its declared derived keys + its secrets (and
    the path variables of its file secrets), and nothing else. Any rendered .env key that appears in a service's environment is either one it
    declared in derived_env or one its env block sets explicitly, never one that arrived by accident."""
    rc, services = rendered
    agent = AgentRegistry.load(ROOT / "services").default_agent()
    dashboard = DashboardRegistry.load(ROOT / "services").default_dashboard()
    declared: dict[str, set[str]] = {
        "inference-engine-gpu": set(compose_mod.LLAMACPP_DERIVED_ENV),
        "model-gateway": set(compose_mod.MODEL_GATEWAY_DERIVED_ENV),
        "agent": (set(agent.environment) | set(agent.derived_env) | set(agent.secrets)
                  | {ref.env for ref in agent.secret_files}),
        "dashboard": (set(dashboard.environment) | set(dashboard.derived_env) | set(dashboard.secrets)
                      | {ref.env for ref in dashboard.secret_files}),
    }
    for plugin in REGISTRY.plugins:
        for ps in plugin.services:
            declared[ps.name] = (set(ps.env) | set(ps.derived_env) | set(ps.secrets)
                                 | {ref.env for ref in ps.secret_files})
    secret_names = set(rc.required_secrets) | set(OPTIONAL_SECRET_KEYS)
    for name, svc in services.items():
        env_names = set(svc.get("environment") or {})
        derived_here = env_names & set(rc.env)
        if name in declared:
            assert derived_here <= declared[name], (
                f"{name} receives {sorted(derived_here - declared[name])} without declaring them")
        else:  # MCP servers, gates, one-shots: only their own env, never a derived key by accident
            refs = {k for k, v in (svc.get("environment") or {}).items()
                    if k in rc.env and re.fullmatch(rf"\$\{{{k}\?[^}}]*\}}", str(v))}
            assert not refs, f"{name} receives derived keys {sorted(refs)} it never declared"
        if name in declared and name not in ("inference-engine-gpu", "model-gateway"):
            undeclared_secrets = {k for k in env_names & secret_names if k not in declared[name]}
            assert not undeclared_secrets, f"{name}: {sorted(undeclared_secrets)}"


def test_declared_derived_keys_are_real(rendered):
    """A typo in `derived_env:` would silently deliver nothing, so every declared name must be a key
    the render produces (with every plugin enabled and every runtime `site:` knob set)."""
    rc, _ = rendered
    agent = AgentRegistry.load(ROOT / "services").default_agent()
    dashboard = DashboardRegistry.load(ROOT / "services").default_dashboard()
    declared = {("core", "inference-engine-gpu"): set(compose_mod.LLAMACPP_DERIVED_ENV),
                ("core", "model-gateway"): set(compose_mod.MODEL_GATEWAY_DERIVED_ENV),
                ("agent", agent.id): set(agent.derived_env),
                ("dashboard", dashboard.id): set(dashboard.derived_env)}
    for plugin in REGISTRY.plugins:
        for ps in plugin.services:
            declared[(plugin.id, ps.name)] = set(ps.derived_env)
    # LLAMACPP_VISION renders only for a NInfer model with vision turned on, which the auto-picked
    # GGUF model cannot be, so that render supplies it.
    ninfer_vision = render(Source.from_dict({"hardware": NINFER_HW, "model": "qwen3.8-27b-nvfp4-ninfer",
                                             "plugins": PLUGINS, "site": SITE,
                                             "overrides": {"inference-engine-gpu": {"vision": True}}}),
                           CATALOG, REGISTRY)
    # GATEWAY_GPU_REASONING_EFFORTS renders only for a model whose catalog lists its efforts (the Qwen4
    # entry), and the SMART_* / GATEWAY_SMART_* / GATEWAY_CHAT_SWITCH_URL keys only with a `smart_model:`.
    with_smart = render(Source.from_dict({"hardware": NINFER_HW, "model": "qwen4-35b-a3b-openuncensored-ninfer",
                                          "smart_model": "nemochonk-nano-95b-a7b-uncensored-ninfer-all",
                                          "plugins": PLUGINS, "site": SITE}), CATALOG, REGISTRY)
    # GATEWAY_SMART_DROP_TOOL_STRICT: a smart model whose catalog entry drops strict tools (Qwen4).
    strict_smart = render(Source.from_dict({"hardware": NINFER_HW, "model": "nemochonk-nano-95b-a7b-uncensored-ninfer-all",
                                            "smart_model": "qwen4-35b-a3b-openuncensored-ninfer",
                                            "plugins": PLUGINS, "site": SITE}), CATALOG, REGISTRY)
    known = set(rc.env) | set(ninfer_vision.env) | set(with_smart.env) | set(strict_smart.env)
    for where, names in declared.items():
        assert names <= known, f"{where} declares unknown derived keys {sorted(names - known)}"


def test_the_agent_and_every_comfyui_client_get_the_gated_url(rendered):
    """AR2, GPU safety. The agent's COMFYUI_URL used to arrive only through env_file. Every ComfyUI
    client must receive it explicitly, and it must resolve to the admission gate."""
    rc, services = rendered
    gate_url = rc.env[GATED_SERVICE_URL_ENV["comfyui"]]
    assert gate_url == "http://comfyui-gate:8188"
    for client in ("agent", "dashboard", "mcp-comfyui"):
        raw = services[client]["environment"]["COMFYUI_URL"]
        resolved = re.sub(r"\$\{(\w+)[^}]*\}", lambda m: rc.env[m.group(1)], raw)
        assert resolved == gate_url, f"{client} resolves COMFYUI_URL to {resolved!r}"


def test_a_key_the_render_did_not_produce_is_left_out():
    """Without comfyui there is no COMFYUI_URL in .env, so the agent gets no reference to it (a
    `${COMFYUI_URL?}` would fail every compose call on a stack without comfyui); the same holds for
    IMAGE_GEN_ENABLED without image-gen, whose flag this render drops along with the plugin."""
    plugins = [p for p in PLUGINS if p not in ("comfyui", "comfyui-mcp", "song-gen", "image-gen")]
    rc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": plugins, "site": SITE}),
                CATALOG, REGISTRY)
    assert "COMFYUI_URL" not in rc.env
    agent_env = rc.compose_dict()["services"]["agent"].get("environment") or {}
    assert "COMFYUI_URL" not in agent_env
    assert "IMAGE_GEN_ENABLED" not in rc.env
    assert "IMAGE_GEN_ENABLED" not in agent_env


def test_comfyui_without_image_gen_drops_only_the_flag():
    """The operator case the changelog names: ComfyUI runs, image-gen does not. The gated URL must
    reach every client (a live render queue needs it), and only the flag may be missing — with
    COMFYUI_URL set but IMAGE_GEN_ENABLED unset the boot hook selects nothing."""
    plugins = [p for p in PLUGINS if p != "image-gen"]
    rc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": plugins, "site": SITE}),
                CATALOG, REGISTRY)
    assert "COMFYUI_URL" in rc.env
    agent_env = rc.compose_dict()["services"]["agent"].get("environment") or {}
    assert "COMFYUI_URL" in agent_env
    assert "IMAGE_GEN_ENABLED" not in rc.env
    assert "IMAGE_GEN_ENABLED" not in agent_env


def test_ops_controller_holds_no_derived_key(rendered):
    """ops-controller runs `docker compose` itself, and compose prefers a process env value over
    --env-file. A derived key in its env would shadow the .env its own re-render just wrote."""
    rc, services = rendered
    assert not set(services["ops-controller"].get("environment") or {}) & set(rc.env)


def test_derived_refs_fail_loud_but_allow_empty(rendered):
    _, services = rendered
    assert services["inference-engine-gpu"]["environment"]["LLAMACPP_MMPROJ"] == \
        "${LLAMACPP_MMPROJ?LLAMACPP_MMPROJ is missing from the rendered .env}"


@pytest.mark.parametrize("make, env_block", [
    (lambda d: PluginService.from_dict({"name": "x", "image": "x:1", **d}), "env"),
    (lambda d: Agent.from_dict({"id": "x", **d}), "environment"),
    (lambda d: Dashboard.from_dict({"id": "x", **d}), "environment"),
])
def test_manifests_refuse_env_file_and_double_declaration(make, env_block):
    with pytest.raises(ValueError, match="derived_env"):
        make({"env_file": [".env"]})
    with pytest.raises(ValueError, match="derived_env"):
        make({env_block: {"COMFYUI_URL": "x"}, "derived_env": ["COMFYUI_URL"]})


# `${KEY:-default}` / `${KEY-default}`: a compose default. For a key the render computes (the context
# window, the ComfyUI gate URL, the CPU failover window) a default can only hide a missing key behind a
# value that disagrees with the render: the Hermes context window defaulted to 262144 while the render
# said 106496. Such a key is declared in `derived_env:` (rendered `${KEY?...}`) and fails loud instead.
# Optional `site:` knobs are exempt: when the operator leaves one unset it is absent from .env, and a
# default there is the service's own fallback, not a second copy of a computed value.
_DEFAULTED_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):?-")


def _strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


def test_no_rendered_service_defaults_a_computed_key(rendered):
    rc, services = rendered
    computed = set(rc.env) - set(SITE)
    defaulted = sorted({(name, key) for name, spec in services.items() for text in _strings(spec)
                        for key in _DEFAULTED_REF.findall(text) if key in computed})
    assert not defaulted, f"computed keys with a compose default (declare them in derived_env:): {defaulted}"


def test_no_process_defaults_the_context_window():
    """The same rule inside the processes: the entrypoints that read the context window (llama-server's
    launcher, the gateway's model_info, the Hermes config seed) refuse to start without it instead of
    falling back to a window the render never chose."""
    readers = ["scripts/llamacpp/run-llama-server.sh", "services/model-gateway/entrypoint.sh",
               "services/hermes/ordo-init.sh"]
    window = re.compile(r"\$\{(LLAMACPP_CTX_SIZE|LLAMACPP_CPU_CTX):?-")
    defaulted = [f"{path}: {m.group(0)}" for path in readers
                 for m in window.finditer((ROOT / path).read_text(encoding="utf-8"))]
    assert not defaulted, defaulted
    for path in readers:
        text = (ROOT / path).read_text(encoding="utf-8")
        assert "LLAMACPP_CTX_SIZE:?" in text or "LLAMACPP_CTX_SIZE?" in text, path
