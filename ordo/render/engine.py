"""The render engine: (declarative source + hardware + catalog) -> RenderedConfig.

This is the drift cure. The ONE context-size value is computed once and flows to every
consumer (.env, Hermes, model-gateway) identically — they cannot disagree, because they're
all derived from the same source. Re-rendering overwrites any hand-edit to a derived output;
only the source (its `overrides:` for llama.cpp tuning, see `_apply_overrides`) survives.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import json
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from . import (
    backup_policy,
    bind_configs,
    compose,
    extra_catalogs,
    gpu,
    operator_mounts,
    secret_files,
    substrate,
    vault_readonly,
)
from .agents import AgentRegistry
from .catalog import DEFAULT_VRAM_RESERVE_GB, LOAD_MODES, NINFER_BACKENDS, Catalog, Model
from .config import Source
from .dashboards import DashboardRegistry
from .hardware import HardwareProfile, detect
from .image_tags import first_party_contexts, load_record, pin_first_party
from .llamacpp_backend import CPU as CPU_BACKEND
from .llamacpp_backend import LlamaCppBackend
from .llamacpp_backend import select as select_backend
from .plugins import LOOPBACK, EdgeSite, Plugin, PluginRegistry
from .stack import COMPOSE_VAR_RE, expand_env

# Render data now lives co-located under services/<id>/ (plugin.yaml / agent.yaml / dashboard.yaml
# / catalog.json); each registry globs its own manifest kind out of the shared services/ root.
DEFAULT_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "services"
DEFAULT_AGENTS_DIR = Path(__file__).resolve().parents[2] / "services"
DEFAULT_DASHBOARDS_DIR = Path(__file__).resolve().parents[2] / "services"

# The LiteLLM proxy config the model-gateway image bakes in. Its `model_list` is the ONE place
# model names exist, so a `litellm_key.models` grant is validated against it rather than a copy.
LITELLM_CONFIG_TEMPLATE = Path(__file__).resolve().parents[2] / "services" / "model-gateway" / "litellm_config.yaml"

# The tracked public example source (what a fresh checkout reads before `ordo init`) and the bundled
# model catalog, beside this checkout.
DEFAULT_SOURCE = Path(__file__).resolve().parents[2] / "ordo.example.yaml"
DEFAULT_CATALOG = Path(__file__).resolve().parents[2] / "catalog" / "models.yaml"


def implicit_source(out_dir: str | Path) -> Path:
    """The source a command reads when none is named: the operator's live `<out_dir>/ordo.yaml` once
    `ordo init` has written it, else the public example (a fresh checkout)."""
    live = Path(out_dir) / "ordo.yaml"
    return live if live.is_file() else DEFAULT_SOURCE

# Gate-enforced service -> the .env key its in-stack consumers already use for its base URL.
# When the service is gated, render points that key at the gate so mcp-comfyui, the
# dashboard and the control plane all submit through arbitration instead of around it. Guarded by
# tests/substrate/test_gpu_arbitration.py (every gated service must appear here, or its consumers
# would silently keep the direct route).
GATED_SERVICE_URL_ENV: dict[str, str] = {"comfyui": "COMFYUI_URL"}

# The clean tailnet label Langfuse's sidecar registers (services/tailnet-names). Its edge PORT is
# not here: it is langfuse's `edge_site` (services/langfuse/plugin.yaml), read by render().
LANGFUSE_TAILNET_LABEL = "langfuse"
# Fallback login identity for the headless Langfuse init. A site `LANGFUSE_ADMIN_EMAIL` overrides it.
LANGFUSE_DEFAULT_ADMIN_EMAIL = "admin@ordo.local"

# The clean tailnet label Immich's sidecar registers (services/tailnet-names). Its edge port is
# immich's `edge_site` (services/immich/plugin.yaml), read by render().
IMMICH_TAILNET_LABEL = "photos"
# An address the operator serves Immich on (`site: IMMICH_PUBLIC_URL`): scheme, host and an optional
# port, nothing else. Immich appends its own paths to it (sign-in redirects, share links).
_HTTPS_ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:[0-9]{1,5})?", re.IGNORECASE)
# The Google OAuth client. With an operator address, Google sign-in is the only way in, so the
# pair stops being optional (services/immich/plugin.yaml lists it under `optional_secrets:`).
IMMICH_SSO_ONLY_SECRETS: tuple[str, ...] = ("OAUTH2_PROXY_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET")

# model-gateway's edge site: the LiteLLM admin UI's own SSO-gated port. model-gateway is a core
# service with no manifest (ordo/render/compose.py renders it), so this is its `edge_site`
# declaration, the one place the port is written down, exactly like a plugin's `edge_site:`.
MODEL_GATEWAY_EDGE_SITE = EdgeSite(port=8449, upstream="model-gateway:11435")
# Edge sites of the core services, keyed by owner. Always enabled: core services always render.
CORE_EDGE_SITES: dict[str, EdgeSite] = {"model-gateway": MODEL_GATEWAY_EDGE_SITE}
# model-gateway's clean tailnet label (its services/tailnet-names sidecar, and the card's
# `tailnet_label` in services/model-gateway/catalog.json).
LITELLM_TAILNET_LABEL = "llm"

# Secret env KEYS the CORE services need at runtime (values held in the secret store and materialized
# into secrets.env, never rendered). model-gateway/model-gateway-keys/ops-controller/dashboard/agent read
# these; plugins add more via their manifest `secrets:` list.
CORE_SECRET_KEYS: tuple[str, ...] = (
    "LITELLM_MASTER_KEY",         # model-gateway master key (LiteLLM admin + UI login)
    "LITELLM_SALT_KEY",           # LiteLLM DB credential-encryption salt. NEVER rotate (stored creds unreadable)
    "LITELLM_DB_PASSWORD",        # litellm-db postgres password (compose-interpolated into DATABASE_URL)
    "OPS_CONTROLLER_TOKEN",       # bearer between agent/dashboard/mcp <-> ops-controller
    # Hermes' scoped ops-controller token (the `hermes` principal, ordo/control/principals.py). Only
    # ops-controller reads it so far, and it is OPTIONAL below: without it the principal is off.
    "OPS_CONTROLLER_TOKEN_HERMES",
    # NB: no DASHBOARD_AUTH_TOKEN. Operators reach the dashboard through the Caddy edge SSO;
    # internal callers of its protected routes send OPS_CONTROLLER_TOKEN (dashboard/auth.py).
    # Without the edge, the dashboard manifest's `local_login_secret` is added by render() below.
    # NB: THROUGHPUT_RECORD_TOKEN is intentionally NOT required. The dashboard only enforces it
    # "when set" (dashboard/app.py): the /api/throughput/record route is open when the var is empty.
    # It stays an OPTIONAL var: `ordo secrets set THROUGHPUT_RECORD_TOKEN --generate` hardens the
    # internal route, and materialize carries it into secrets.env whenever the store holds it.
    "HF_TOKEN",                   # Hugging Face (gated model pulls)
    "GITHUB_PERSONAL_ACCESS_TOKEN",  # ComfyUI-Manager (git-based node installs)
)

# The core keys above the stack runs WITHOUT (they only unlock gated downloads). Listed so a blank
# one is a preflight note, not a blocker; a plugin that reads one declares it in `optional_secrets:`.
# OPS_CONTROLLER_TOKEN_HERMES is required: the agent runs on it (services/hermes/agent.yaml).
CORE_OPTIONAL_SECRET_KEYS: tuple[str, ...] = ("HF_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN")

# The SSO edge plugin (services/edge). Whether it is enabled is THE switch between the two access
# modes; nothing else (no flag, no env var) selects the mode.
EDGE_PLUGIN = "edge"
# The edge's `site:` key holding the SSO allowlist (comma-separated Google-account emails).
SSO_ALLOWLIST_KEY = "SSO_ALLOWED_EMAILS"


def local_access(enabled_plugin_ids) -> bool:
    """True when the render has no edge: UIs publish loopback ports and the dashboard takes a local
    sign-in. False when the edge is Caddy's single front door with SSO."""
    return EDGE_PLUGIN not in enabled_plugin_ids


def _apply_overrides(derived: dict[str, dict[str, Any]], overrides: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Apply the source's `overrides:` onto the derived values (overrides win, survive regeneration).

    Only the keys already in `derived` are honoured, because they are the only ones the render
    reads: today that is `overrides.inference-engine-gpu.<tuning key>` and `overrides.inference-engine-cpu.threads`.
    Anything else (another service, or a container option such as `environment` or `cap_add`) would
    be silently ignored, so it is a ValueError naming the key, the service and the supported keys.
    """
    out = {service: dict(values) for service, values in derived.items()}
    for service, values in (overrides or {}).items():
        if service not in out:
            raise ValueError(
                f"ordo.yaml overrides: service {service!r} is not supported; overrides apply only to "
                f"{sorted(out)} (keys: {', '.join(_supported_override_keys(out))}). "
                "Container options belong in the service's manifest (services/<id>/)."
            )
        if not isinstance(values, dict):
            raise ValueError(f"ordo.yaml overrides: {service!r} must be a mapping of key -> value, "
                             f"got {type(values).__name__}")
        for key, value in values.items():
            if key not in out[service]:
                raise ValueError(
                    f"ordo.yaml overrides: key {key!r} for service {service!r} is not supported; "
                    f"supported keys: {sorted(out[service])}. "
                    "Container options belong in the service's manifest (services/<id>/)."
                )
            out[service][key] = value
    return out


# The CPU fallback (services/inference-engine-cpu) serves chat while a render holds the GPU. Unbounded,
# llama.cpp takes about half the host's threads and pushes the host's power draw past what its UPS
# carries on top of the render. It gets a declared budget: `overrides.inference-engine-cpu.threads`, by
# default half the detected logical CPUs and never more than this many.
CPU_FALLBACK_DEFAULT_MAX_THREADS = 12


def default_cpu_fallback_threads(cpu_cores: int) -> int:
    """Half the detected logical CPUs, at least 1 and at most CPU_FALLBACK_DEFAULT_MAX_THREADS."""
    return max(1, min(CPU_FALLBACK_DEFAULT_MAX_THREADS, cpu_cores // 2))


def _validated_cpu_fallback_threads(threads: Any, cpu_cores: int) -> int:
    """`overrides.inference-engine-cpu.threads` must be a whole number from 1 to the detected logical CPUs."""
    if isinstance(threads, bool) or not isinstance(threads, int) or not 1 <= threads <= cpu_cores:
        raise ValueError(f"ordo.yaml overrides: inference-engine-cpu.threads must be an integer from 1 to the "
                         f"{cpu_cores} logical CPUs detected, got {threads!r}")
    return threads


def _supported_override_keys(derived: dict[str, dict[str, Any]]) -> list[str]:
    return [f"{service}.{key}" for service in sorted(derived) for key in sorted(derived[service])]


# Required keys for `cost:` (ordo.yaml): all four or none. Missing/non-positive/unknown ->
# ValueError naming the offending key, caught at render time rather than silently defaulting.
_COST_KEYS = ("usd_per_kwh", "inference_watts", "prompt_tokens_per_second", "output_tokens_per_second")


def _format_cost(value: float) -> str:
    """Plain decimal string (never scientific notation, never a trailing bare dot).

    LiteLLM/YAML both parse `1.51e-08` fine, but a plain decimal is unambiguous everywhere
    it's read (the .env file, `docker inspect`, a human diffing the render): so always emit
    fixed-point, trimmed of the trailing zeros a fixed precision leaves behind.
    """
    text = format(value, ".18f").rstrip("0")
    if text.endswith("."):
        text += "0"
    return text


def local_token_costs(cost: dict[str, Any]) -> tuple[str, str]:
    """Electricity-derived (input_cost_per_token, output_cost_per_token) as decimal strings.

    Empty `cost` -> ("0", "0") (the historical $0/token default). Otherwise all four keys in
    `_COST_KEYS` are required and must be positive numbers:

        usd_per_second = inference_watts / 1000 * usd_per_kwh / 3600
        input_cost_per_token  = usd_per_second / prompt_tokens_per_second
        output_cost_per_token = usd_per_second / output_tokens_per_second

    i.e. the rig's running cost in dollars-per-second, divided by however many tokens/sec it
    produces at that draw. A missing/non-positive/unrecognized key raises ValueError naming it.
    """
    if not cost:
        return ("0", "0")
    unknown = sorted(set(cost) - set(_COST_KEYS))
    if unknown:
        raise ValueError(f"cost: unknown key(s) {unknown!r}, expected only {list(_COST_KEYS)!r}")
    values: dict[str, float] = {}
    for key in _COST_KEYS:
        if key not in cost:
            raise ValueError(f"cost.{key} is required when cost: is set")
        raw = cost[key]
        if isinstance(raw, bool) or not isinstance(raw, int | float) or raw <= 0:
            raise ValueError(f"cost.{key} must be a positive number, got {raw!r}")
        values[key] = float(raw)
    usd_per_second = values["inference_watts"] / 1000 * values["usd_per_kwh"] / 3600
    input_cost = usd_per_second / values["prompt_tokens_per_second"]
    output_cost = usd_per_second / values["output_tokens_per_second"]
    return (_format_cost(input_cost), _format_cost(output_cost))


def key_env_name(consumer_id: str) -> str:
    """`open-webui` -> `LITELLM_KEY_OPEN_WEBUI` (the secrets.env var carrying that consumer's key)."""
    return "LITELLM_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", consumer_id).upper()


def litellm_model_names(config_path: Path | None = None) -> list[str]:
    """The model names `services/model-gateway/litellm_config.yaml` puts in LiteLLM's `model_list`.

    Only the STABLE names are grantable. `__GPU_MODEL_NAME__` / `__CPU_MODEL_NAME__` are entrypoint
    placeholders substituted from the deployed GGUF filenames at container start, so their value is
    a deployment fact the render cannot know; a key may not be pinned to one (it would break on the
    next model swap). Parsed from the config rather than copied, so the list cannot drift from it.
    """
    path = config_path or LITELLM_CONFIG_TEMPLATE
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    names = [str(m.get("model_name", "")) for m in (config.get("model_list") or [])]
    return sorted(n for n in names if n and not n.startswith("__"))


def render_litellm_keys(consumers: list[tuple[str, dict[str, Any]]],
                        server_names: list[str],
                        model_names: list[str] | None = None) -> list[dict[str, Any]]:
    """Turn each consumer's `litellm_key:` declaration into a key grant for bootstrap_keys.py.

    The grant names servers by their LITELLM name (McpSpec.litellm_name: hyphen-free), because
    LiteLLM expands an `object_permission.mcp_servers` entry by an exact server_id/alias/
    server_name match and passes an unmatched entry straight through to a deny. A hyphenated
    entry would therefore revoke that server from the key in silence.

    `mcp_servers: all` expands to every ENABLED server name (sorted); a list may name only enabled
    servers, else the render fails (a typo must not silently grant nothing).

    `models:` is validated the same way and is fail-closed: LiteLLM reads an EMPTY `models` list as
    access to every model, so an absent or empty list is a privilege escalation, not an empty
    grant, and every name must be one the gateway actually serves (litellm_model_names)."""
    keys: list[dict[str, Any]] = []
    known = sorted(server_names)
    known_models = sorted(model_names if model_names is not None else litellm_model_names())
    for consumer_id, spec in consumers:
        if not spec:
            continue
        models = [str(m) for m in (spec.get("models") or [])]
        if not models:
            raise ValueError(f"litellm_key for '{consumer_id}' declares no models; LiteLLM reads an "
                             f"empty list as access to EVERY model, so name them explicitly "
                             f"(available: {known_models})")
        unknown_models = [m for m in models if m not in known_models]
        if unknown_models:
            raise ValueError(f"litellm_key for '{consumer_id}' grants unknown models: {unknown_models} "
                             f"(the gateway serves {known_models})")
        raw = spec.get("mcp_servers", [])
        if raw == "all":
            granted = list(known)
        else:
            granted = sorted(str(s) for s in (raw or []))
            unknown = [s for s in granted if s not in known]
            if unknown:
                raise ValueError(f"litellm_key for '{consumer_id}' grants unknown/disabled MCP servers: {unknown}")
        keys.append({"env": key_env_name(consumer_id), "alias": consumer_id,
                     "models": models, "mcp_servers": granted})
    return keys


# The CPU fallback (services/inference-engine-cpu) and the weights it loads when `site:` names none. The same
# default is in its manifest and in model-gateway's entrypoint (tests/substrate/test_cpu_fallback_window.py).
CPU_FALLBACK_PLUGIN = "inference-engine-cpu"
CPU_FALLBACK_DEFAULT_FILE = "Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
_GIB = 1024 ** 3


def _cpu_fallback_window(catalog: Catalog, env: dict[str, str], window: int,
                         plugin_ids: list[str]) -> tuple[dict[str, Any] | None, list[str]]:
    """(what the chat window costs the CPU fallback, warnings); None when no fallback is rendered.

    The fallback serves the chat model's whole window (LLAMACPP_CPU_CTX is LLAMACPP_CTX_SIZE): LiteLLM
    fails `local-chat` over to it while a render holds the GPU, and Hermes compacts against that one
    window. So a window the fallback model was not trained for is a render error naming both windows,
    never a silently smaller fallback that rejects long conversations exactly when the GPU is away.
    """
    if CPU_FALLBACK_PLUGIN not in plugin_ids:
        return None, []
    file = env.get("LLAMACPP_CPU_MODEL") or CPU_FALLBACK_DEFAULT_FILE
    entry = catalog.by_file(file)
    if entry is None:
        return ({"model": None, "file": file, "ctx_size": window, "trained_ctx": None,
                 "kv_gb": None, "weights_gb": None},
                [f"CPU fallback weights {file} are not in the catalog: its {window:,}-token window "
                 f"is unchecked against the model and its RAM cost is unknown"])
    if window > entry.ctx_default:
        raise ValueError(
            f"the chat window ({window:,} tokens) is larger than the CPU fallback's trained window "
            f"({entry.ctx_default:,} tokens, {entry.id}). The fallback serves the same window as the GPU "
            f"model, so it would reject the conversations the GPU accepts. Set "
            f"overrides.inference-engine-gpu.ctx_size to {entry.ctx_default} or less, or disable {CPU_FALLBACK_PLUGIN}.")
    kv_gb = window * entry.kv_kb_per_token * 1024 / _GIB if entry.kv_kb_per_token else None
    # The RAM the weights hold: the measured figure when the entry declares one, else the file size.
    if entry.resident_gb is not None:
        weights_gb = entry.resident_gb
    else:
        weights_gb = entry.size_bytes / _GIB if entry.size_bytes else None
    return ({"model": entry.id, "file": file, "ctx_size": window, "trained_ctx": entry.ctx_default,
             "kv_gb": round(kv_gb, 2) if kv_gb is not None else None,
             "weights_gb": round(weights_gb, 2) if weights_gb is not None else None}, [])


def _max_ctx_for_vram(model: Model, hw: HardwareProfile, reserve_gb: float,
                      backend: LlamaCppBackend) -> int:
    """Largest context that fits after weights + reserve, capped at the model's trained ctx.

    Encodes the KV-math lesson: KV grows ~linearly with ctx, so on a smaller card we cut
    ctx rather than spill. Falls back to ctx_default when we can't estimate (CPU / no kv rate).
    """
    if not backend.accelerated or not model.kv_kb_per_token:
        return model.ctx_default
    free_after_weights_gb = hw.primary_vram_gb - model.vram_gb - model.reserve_gb(reserve_gb)
    if free_after_weights_gb <= 0:
        return min(model.ctx_default, 8192)
    max_tokens = int((free_after_weights_gb * 1024 * 1024) / model.kv_kb_per_token)
    # round down to a tidy multiple of 8K
    max_tokens = (max_tokens // 8192) * 8192
    return max(8192, min(model.ctx_default, max_tokens))


# Files older renders emitted into out/ and this one no longer does: the Docker mcp-gateway
# artefacts retired by #185. write() deletes them, because a stale file in the rendered tree
# looks live. An explicit list, not "everything write() did not emit":
# out/ also holds operator-owned state (ordo.yaml, secrets.env, lease history, certs).
RETIRED_OUTPUTS = (
    "mcp-registry.yaml",
    "mcp/servers.txt",
    "mcp/registry-custom.yaml",
    "mcp/registry-custom.docker.yaml",
    "mcp/server-plugin-map.json",
)


@dataclasses.dataclass(frozen=True)
class SmartChat:
    """The smart chat model as rendered: what inference-engine-smart serves and its footprint on the card."""
    model: Model
    ctx_size: int
    # weights + KV at ctx_size, as resident_vram_gb measures the resident model: the lease's footprint
    resident_vram_gb: float


def resolve_smart_chat(source: Source, catalog: Catalog, resident: Model, hw: HardwareProfile) -> SmartChat | None:
    """The `smart_model:` of the source, validated, or None when it is unset. It must be a NInfer catalog
    model other than the resident one, on an NVIDIA primary GPU it fits by itself with its reserve: it
    never shares the card with the resident model (chat-switch swaps them)."""
    if not source.smart_model:
        return None
    model = catalog.get(source.smart_model)
    if model is None:
        raise ValueError(f"smart_model: '{source.smart_model}' is not a chat model in the catalog")
    if model.backend not in NINFER_BACKENDS:
        raise ValueError(f"smart_model: '{model.id}' is a {model.backend} model; the smart chat engine runs "
                         f"{' or '.join(NINFER_BACKENDS)} models")
    if model.id == resident.id:
        raise ValueError(f"smart_model: '{model.id}' is already the GPU chat model (`model:`)")
    gpu = hw.primary_gpu
    if gpu is None or not hw.primary_is_nvidia:
        raise ValueError("smart_model: needs an NVIDIA primary GPU")
    ctx = model.ctx_default
    if model.vision and model.vision_max_context:
        ctx = min(ctx, model.vision_max_context)
    kv_gb = ctx * (model.kv_kb_per_token or 0.0) / (1024.0 * 1024.0)
    resident_gb = round(model.vram_gb + kv_gb, 2)
    reserve = model.vram_reserve_gb if model.vram_reserve_gb is not None else DEFAULT_VRAM_RESERVE_GB
    if resident_gb + reserve > gpu.vram_gb:
        raise ValueError(f"smart_model: '{model.id}' needs {resident_gb:.1f}GB plus a {reserve:.1f}GB reserve at "
                         f"{ctx} tokens, more than the {gpu.vram_gb:.1f}GB primary GPU")
    return SmartChat(model=model, ctx_size=ctx, resident_vram_gb=resident_gb)


def smart_chat_env(smart: SmartChat, resident_env: dict[str, str]) -> dict[str, str]:
    """The .env keys inference-engine-smart reads (compose.SMART_CHAT_ENV) and model-gateway's list of the
    efforts the smart model accepts. The output limit and thinking budget are the stack's, the resident
    model's values."""
    values = {
        "LLAMACPP_MODEL": smart.model.file,
        "LLAMACPP_CTX_SIZE": str(smart.ctx_size),
        "LLAMACPP_N_PREDICT": resident_env["LLAMACPP_N_PREDICT"],
        "LLAMACPP_REASONING_BUDGET": resident_env["LLAMACPP_REASONING_BUDGET"],
        "LLAMACPP_EXTRA_ARGS": smart.model.extra_args,
        "LLAMACPP_VISION": "1" if smart.model.vision else "0",
    }
    env = {compose.SMART_CHAT_ENV[name]: value for name, value in values.items()}
    # model-gateway sends both chat models' requests through chat-switch, which swaps the GPU between them.
    env["GATEWAY_CHAT_SWITCH_URL"] = compose.CHAT_SWITCH_URL
    # The smart model's `gateway:` options, as the resident model's (GATEWAY_DROP_TOOL_STRICT and
    # GATEWAY_GPU_REASONING_EFFORTS) for local-chat-smart.
    if smart.model.gateway_drop_tool_strict:
        env["GATEWAY_SMART_DROP_TOOL_STRICT"] = "true"
    if smart.model.gateway_reasoning_efforts:
        env["GATEWAY_SMART_REASONING_EFFORTS"] = ",".join(smart.model.gateway_reasoning_efforts)
    return env


@dataclasses.dataclass
class RenderedConfig:
    hardware: HardwareProfile
    model: Model
    ctx_size: int
    tier: str
    warnings: list[str]
    env: dict[str, str]
    hermes: dict[str, Any]
    model_gateway: dict[str, Any]
    # Selected control-plane UI wiring (data-driven, like `hermes` for the agent). Carries the
    # dashboard service's image/env/depends/healthcheck.
    dashboard: dict[str, Any]
    plugins_enabled: list[str]
    compose_profiles: list[str] = dataclasses.field(default_factory=list)
    mcp_servers: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    # server_id → plugin_id for EVERY registered kind=mcp plugin (enabled AND available-but-disabled).
    # Emitted into out/mcp/servers.json (the rendered server list; no compose service mounts it any
    # more — the native-mode checklist, ordo/host/native.py, points operators at it). Covers disabled
    # plugins too, so the list stays complete when an operator re-enables an available one.
    mcp_server_plugin_map: dict[str, str] = dataclasses.field(default_factory=dict)
    # (plugin, service) pairs for every enabled kind=service plugin — compose builds from these
    plugin_services: list[Any] = dataclasses.field(default_factory=list)
    # secret env KEYS the enabled services need (core + plugins). Values are NEVER rendered — they
    # live in the secret store (ordo/host/secret_store.py); write() emits secrets.env.example (keys only).
    required_secrets: list[str] = dataclasses.field(default_factory=list)
    # The subset of required_secrets the stack runs without: every enabled plugin that reads the
    # key declares it `optional_secrets:`. Preflight notes a blank one instead of blocking.
    optional_secrets: list[str] = dataclasses.field(default_factory=list)
    # Per-consumer LiteLLM virtual-key grants declared by the agent/plugin manifests
    # (`litellm_key:`). Rendered to out/model-gateway/keys.json, which the model-gateway-keys
    # one-shot reads to provision the keys against the running LiteLLM proxy.
    litellm_keys: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    # The llama.cpp build this host runs (ordo/render/llamacpp_backend.py). Its image is the default for
    # the chat service (a model's `backend_image` or an override still wins, via LLAMACPP_IMAGE);
    # its device wiring is what compose gives that service.
    llamacpp_backend: LlamaCppBackend = CPU_BACKEND
    # The first-party images (`ordo/<name>`, untagged) whose tag render fills in from the
    # out/images.json record `ordo build` writes. See ordo/render/image_tags.py.
    first_party_images: tuple[str, ...] = ()
    # The smart chat model (`smart_model:`), served on demand by inference-engine-smart; None when unset.
    smart: SmartChat | None = None
    # The edge sites of every ENABLED UI, keyed by owner (core services, the selected dashboard,
    # the enabled plugins). compose publishes their ports on the edge listener.
    edge_sites: dict[str, EdgeSite] = dataclasses.field(default_factory=dict)
    # {volume: method}: how `ordo backup` saves each named volume, as the core, the agent and the
    # enabled plugins declare it (ordo/render/backup_policy.py).
    backup: dict[str, str] = dataclasses.field(default_factory=dict)
    # The Docker volumes the operator created and named in `site:` (ordo/render/operator_mounts.py).
    # compose declares each `external`, and `backup` holds each as `skip`.
    operator_volumes: tuple[str, ...] = ()
    # What the chat window costs the CPU fallback (_cpu_fallback_window); None when it is not rendered.
    cpu_fallback: dict[str, Any] | None = None
    # The operator's cards for services outside the stack ([{source, cards}], validated:
    # ordo/render/extra_catalogs.py), merged into the dashboard's catalog.
    extra_service_catalogs: list[dict[str, Any]] = dataclasses.field(default_factory=list)

    def resident_vram_gb(self) -> float:
        """The GPU footprint the resident LLM actually holds while cached: weights + KV at the
        rendered context. This is the value the scheduler registers llama.cpp with as an evictable
        idle resident — computed from the SAME render the stack runs, so it can't drift from what
        `.env` tells llama.cpp to load. Weights-only (the catalog `vram_gb`) understates residency
        and would make the scheduler think a media job fits beside the LLM when it doesn't; adding
        the KV cache (ctx * kv_kb_per_token) gives the true footprint that must be freed for a lease.
        """
        weights = float(self.model.vram_gb)
        kv_kb = self.model.kv_kb_per_token or 0.0
        kv_gb = (self.ctx_size * kv_kb) / (1024.0 * 1024.0)  # ctx tokens * KB/token -> GB
        return round(weights + kv_gb, 2)

    def gpu_inventory(self) -> list[gpu.GpuClaim]:
        """Every DECLARED claim on a GPU: core services + the enabled plugins' services.

        The single source the arbiter derives contention from. `ordo serve` registers the
        preemptible primary-device residents from here instead of a `--resident-service`
        default, and compose renders an admission gate for each `enforcement: gate` service.
        """
        # The smart chat engine shares the GPU chat engine's slot: a standby resident beside it.
        standby = ({compose.SMART_CHAT_SERVICE: (GPU_CHAT_CARD, self.smart.resident_vram_gb)}
                   if self.smart else None)
        return gpu.inventory(self.hardware, self.plugin_services,
                             resident_vram_gb=self.resident_vram_gb(), standby=standby)

    def service_groups(self, rendered: set[str]) -> list[dict[str, Any]]:
        """The rendered containers that together make up one service, for the dashboard's Services
        page, which lists them under one row. A plugin's containers are one group (its services,
        plus the admission gate render adds in front of a gated one), and so is a core service with
        its parts (compose.CORE_SERVICE_PARTS). Only groups of two or more rendered containers are
        listed: a single container is its own row already.

        `name` is the plugin's name without its parenthetical ("Voice (STT + TTS)" -> "Voice"),
        shown when no single dashboard card stands for the group."""
        members: dict[str, list[str]] = {}
        names: dict[str, str] = {}
        for plugin, ps in self.plugin_services:
            names[plugin.id] = plugin.name.split(" (")[0].strip()
            group = members.setdefault(plugin.id, [])
            group.append(ps.name)
            arb = ps.gpu_arbitration
            if arb is not None and arb.enforcement == "gate":
                group.append(gpu.gate_service_name(ps.name))
        for owner, parts in compose.CORE_SERVICE_PARTS.items():
            members[owner] = [owner, *parts]
            names[owner] = owner
        groups = []
        for owner in sorted(members):
            services = [s for s in members[owner] if s in rendered]
            if len(services) >= 2:
                groups.append({"id": owner, "name": names[owner], "services": services})
        return groups

    def manifest(self) -> dict[str, Any]:
        doc = self.compose_dict()
        return {
            "hardware": self.hardware.summary(),
            "tier": self.tier,
            "model": {"id": self.model.id, "file": self.model.file, "vram_gb": self.model.vram_gb,
                      "resident_vram_gb": self.resident_vram_gb(),
                      # Weights on disk ~ weights in VRAM; a CPU model declares RAM instead.
                      "disk_gb": self.model.vram_gb or self.model.ram_gb},
            "ctx_size": self.ctx_size,
            "cpu_fallback": self.cpu_fallback,
            "llamacpp_backend": self.llamacpp_backend.name,
            # The declared GPU-contention map — what competes for which card and how it is
            # arbitrated. Surfaced in the manifest (and via ops-controller /status) so the
            # answer to "who can touch the GPU" is inspectable, not folklore.
            "gpu_arbitration": [c.as_dict() for c in self.gpu_inventory()],
            "plugins_enabled": self.plugins_enabled,
            "compose_profiles": self.compose_profiles,
            "mcp_servers": [s["id"] for s in self.mcp_servers],
            # Secret NAMES (never values): what `ordo up`'s preflight checks secrets.env against.
            "required_secrets": self.required_secrets,
            "optional_secrets": self.optional_secrets,
            # File-delivered secrets: the store key `ordo secrets materialize` writes to
            # out/secrets/<file>, per service that mounts it. Read off the rendered compose, the one
            # place every declaration (manifests and the core services) ends up.
            "secret_files": [{"key": key, "file": key.lower(), "service": service}
                             for service, key in secret_files.secret_files_in(doc)],
            # How `ordo backup` saves each named volume the rendered compose declares. A volume no
            # manifest declares is left out, and the backup takes it with backup_policy.UNDECLARED_DEFAULT.
            "backup": {volume: self.backup[volume] for volume in (doc.get("volumes") or {})
                       if volume in self.backup},
            "warnings": self.warnings,
            # Which containers make up one service: the Services page nests them under one row.
            "service_groups": self.service_groups(set(doc.get("services") or {})),
            **self._dashboard_sign_in(),
            # What this render was made from. ops-controller refuses to re-render over a render made
            # from different inputs, so its baked copy cannot silently revert the checkout's changes.
            "substrate_digest": substrate.current_digest(),
            "derived": {
                "env.LLAMACPP_CTX_SIZE": self.env["LLAMACPP_CTX_SIZE"],
                "env.LLAMACPP_CPU_CTX": self.env["LLAMACPP_CPU_CTX"],
                "hermes.context_length": self.hermes["context_length"],
                "model_gateway.ctx": self.model_gateway["ctx"],
            },
        }

    def _dashboard_sign_in(self) -> dict[str, Any]:
        """`dashboard_sign_in: {url, secret}` while the dashboard is published on loopback with a
        local sign-in secret (the edge is off); nothing with the edge on. `ordo up` reads it to
        mint the secret and print the sign-in link, so neither the port nor the key name is repeated."""
        local_port = self.dashboard.get("local_port")
        secret = self.dashboard.get("local_login_secret")
        if not (local_access(self.plugins_enabled) and local_port is not None and secret):
            return {}
        return {"dashboard_sign_in": {"url": f"http://{LOOPBACK}:{local_port.host}", "secret": secret}}

    def model_gateway_config_files(self) -> dict[str, str]:
        """out/model-gateway/, file name -> text: the per-consumer key grants model-gateway-keys
        provisions (keys.json) and the MCP fragment the gateway's entrypoint merges into LiteLLM's
        config (mcp_servers.yaml). Both are read at startup only, so compose_dict labels their
        readers with the digest of this content (compose.RENDERED_CONFIG_LABEL)."""
        return {
            "keys.json": json.dumps({"keys": self.litellm_keys}, indent=2) + "\n",
            "mcp_servers.yaml": render_litellm_mcp_fragment(self.mcp_servers),
        }

    def services_catalog_text(self) -> str:
        """out/services-catalog.json: the dashboard's service-card catalog (aggregate_services_catalog)."""
        catalog = aggregate_services_catalog(gpu_engine=self.model.backend,
                                             extra_service_catalogs=self.extra_service_catalogs)
        return json.dumps(catalog, indent=2) + "\n"

    def sso_allowlist_files(self) -> dict[str, str]:
        """out/oauth2-proxy/, file name -> text: the edge's Google-account allowlist, one address per
        line, from `site: SSO_ALLOWED_EMAILS`. Empty when the edge is off. oauth2-proxy reads it
        through a bind compose does not hash, so compose_dict labels it with this content's digest."""
        if EDGE_PLUGIN not in self.plugins_enabled:
            return {}
        emails = [e.strip() for e in self.env[SSO_ALLOWLIST_KEY].split(",") if e.strip()]
        return {"emails.txt": "\n".join(emails) + "\n"}

    def compose_dict(self, project: str = "ordo", image_tags: dict[str, str] | None = None) -> dict[str, Any]:
        """The isolated, runnable compose for the stack — built from the resolved plugin
        services (data-driven), with the primary- AND secondary-GPU uuids resolved for the pins.
        Only NVIDIA cards are pinned or reserved: `driver: nvidia` is the only GPU device driver
        compose has, and a request for it on a host without it stops the container starting.

        `image_tags` is the `ordo build` record ({image: tag}); a first-party image it does not
        name renders at `FALLBACK_TAG` (ordo/render/image_tags.py)."""
        nvidia = self.hardware.primary_is_nvidia
        pri = self.hardware.primary_gpu if nvidia else None
        sec = self.hardware.secondary_gpu if nvidia else None
        if sec is not None and sec.vendor != "nvidia":
            sec = None
        doc = compose.render_compose(
            nvidia_gpu=nvidia, compose_profiles=self.compose_profiles,
            agent=self.hermes.get("agent", "hermes"), project=project,
            agent_image=self.hermes.get("agent_image") or None,
            agent_command=self.hermes.get("agent_command") or None,
            agent_user=self.hermes.get("agent_user") or None,
            agent_init=self.hermes.get("agent_init", True),
            agent_group_add=self.hermes.get("agent_group_add") or None,
            agent_volumes=self.hermes.get("agent_volumes") or None,
            agent_environment=self.hermes.get("agent_environment") or None,
            agent_secret_files=self.hermes.get("agent_secret_files") or None,
            agent_secrets=self.hermes.get("agent_secrets") or None,
            agent_derived_env=self.hermes.get("agent_derived_env") or None,
            litellm_key_envs=[k["env"] for k in self.litellm_keys],
            agent_depends_on=self.hermes.get("agent_depends_on") or None,
            agent_healthcheck=self.hermes.get("agent_healthcheck") or None,
            agent_mac_address=self.hermes.get("agent_mac_address") or "",
            dashboard=self.dashboard,
            llamacpp_backend=self.llamacpp_backend,
            inference_engine_gpu_image=self.env["LLAMACPP_IMAGE"],
            chat_backend=self.model.backend,
            smart_chat=({"image": self.smart.model.backend_image or "", "backend": self.smart.model.backend}
                        if self.smart else None),
            plugin_services=self.plugin_services,
            primary_gpu_uuid=(pri.uuid if pri else None),
            secondary_gpu_uuid=(sec.uuid if sec else None),
            gpu_claims={c.service: c for c in self.gpu_inventory()},
            mcp_servers=self.mcp_servers,
            # Gateway-wide Langfuse tracing follows the plugin: on with it, absent without it.
            langfuse_tracing="langfuse" in self.plugins_enabled,
            # With the edge on, Caddy is the one front door; without it, each UI that declares a
            # `local_port` publishes it on loopback so a local-only install can reach it.
            publish_local_ports=local_access(self.plugins_enabled),
            # Every enabled UI's declared edge port, published on the edge listener (Caddy).
            edge_ports=[site.port for site in self.edge_sites.values()],
            # {} when the edge wiring can't produce a PROXY_BASE_URL (see litellm_google_sso_env).
            litellm_google_sso_env=self.model_gateway.get("google_sso_env") or {},
            # The keys this render wrote to .env: a service's declared derived key renders as a
            # `${KEY?}` reference only when the render produced it.
            available_env=frozenset(self.env),
            model_gateway_config_digest=compose.rendered_config_digest(self.model_gateway_config_files()),
            gateway_mcp_digest=compose.rendered_config_digest(
                {"mcp_servers.yaml": self.model_gateway_config_files()["mcp_servers.yaml"]}),
            operator_volumes=self.operator_volumes)
        pin_first_party(doc["services"], self.first_party_images, image_tags or {})
        if "dashboard" in doc["services"]:
            # The dashboard loads its card list once, at start, through a bind compose does not hash:
            # the catalog's digest makes a changed list recreate it.
            doc["services"]["dashboard"].setdefault("labels", {})[compose.RENDERED_CONFIG_LABEL] = \
                compose.rendered_config_digest({"services-catalog.json": self.services_catalog_text()})
        allowlist = self.sso_allowlist_files()
        if allowlist:
            oauth2_proxy = doc["services"]["oauth2-proxy"]
            oauth2_proxy.setdefault("labels", {})[compose.RENDERED_CONFIG_LABEL] = \
                compose.rendered_config_digest(allowlist)
        return doc

    def write(self, out_dir: str | Path, *, refresh_bind_configs: bool = False) -> None:
        """Write the render to `out_dir`. `refresh_bind_configs` (the host's renders only) also writes
        out/bind-configs.env from the checkout; a control-plane render keeps the digests the host
        last wrote, so a checkout edit never makes it recreate a service (the exact cases are in
        ordo/render/bind_configs.py). The same holds for out/extra-service-cards.json: only a host
        render reads the operator's card files, so only it writes or removes their record."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        # .env (derived — regenerated every time; hand-edits here do not survive)
        env_lines = ["# GENERATED by ordo render — do not hand-edit; change ordo.yaml instead"]
        env_lines += [f"{k}={v}" for k, v in sorted(self.env.items())]
        (out / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
        (out / "manifest.json").write_text(json.dumps(self.manifest(), indent=2), encoding="utf-8")
        # services-catalog.json — the dashboard's service-card catalog, aggregated from the
        # per-service `services/<id>/catalog.json` fragments (each service declares its own
        # card(s) next to its other manifests). Mounted read-only into the dashboard like the
        # manifest; services_catalog.py loads it (SERVICES_CATALOG_PATH) and React renders it.
        (out / "services-catalog.json").write_text(self.services_catalog_text(), encoding="utf-8")
        # extra-service-cards.json: the operator's cards for services outside the stack, as a host
        # render read them. A control-plane render cannot read the operator's files, so it merges
        # this record and never changes it (ordo/render/extra_catalogs.py). No file when the source
        # listed no catalog at the last host render.
        if refresh_bind_configs:
            extra_cards_record = out / extra_catalogs.SNAPSHOT_FILE
            if self.extra_service_catalogs:
                extra_cards_record.write_text(extra_catalogs.snapshot_text(self.extra_service_catalogs),
                                              encoding="utf-8")
            else:
                extra_cards_record.unlink(missing_ok=True)
        # secrets.env.example: the KEYS the enabled stack needs, values EMPTY. A reference, never
        # copied by hand. `ordo secrets materialize` writes secrets.env from the secret store (the SOPS
        # file `site: SECRETS_SOURCE` names, or secrets.env itself without one). Derived config (.env)
        # and secrets stay in separate files; a render never writes secrets.env.
        sec_lines = [
            "# GENERATED by ordo render — secret KEYS the enabled stack needs (values EMPTY).",
            "# Values come from the secret store: `ordo secrets list` shows it, `ordo secrets set KEY`",
            "# changes one. Each service gets only the keys it declares, from `--env-file secrets.env`.",
        ]
        sec_lines += [f"{k}=" for k in self.required_secrets]
        (out / "secrets.env.example").write_text("\n".join(sec_lines) + "\n", encoding="utf-8")
        # Every compose call loads the file-secret digests (stack.compose_argv), and compose refuses
        # a missing --env-file. `ordo secrets materialize` owns the content; a render only makes sure
        # the file exists, so a render with nothing materialized yet still has a runnable compose.
        digests = out / secret_files.DIGESTS_ENV_FILE
        if not digests.exists():
            digests.write_text("", encoding="utf-8")
        # model-gateway/ - mounted read-only into model-gateway + model-gateway-keys at /config.
        mg_dir = out / "model-gateway"
        mg_dir.mkdir(parents=True, exist_ok=True)
        for name, text in self.model_gateway_config_files().items():
            (mg_dir / name).write_text(text, encoding="utf-8")
        # mcp/servers.json: enabled servers + server_id->plugin_id map. No compose service
        # mounts it anymore (the dashboard's /mcp-config mount went with the Settings drawer);
        # the native-mode checklist (ordo/host/native.py) points operators at it.
        # oauth2-proxy/ - the edge's allowlist, mounted read-only into oauth2-proxy; gone when the
        # edge is off.
        allowlist_dir = out / "oauth2-proxy"
        allowlist = self.sso_allowlist_files()
        if allowlist:
            allowlist_dir.mkdir(parents=True, exist_ok=True)
            for name, text in allowlist.items():
                (allowlist_dir / name).write_text(text, encoding="utf-8")
        elif allowlist_dir.exists():
            shutil.rmtree(allowlist_dir)
        mcp_dir = out / "mcp"
        mcp_dir.mkdir(parents=True, exist_ok=True)
        (mcp_dir / "servers.json").write_text(json.dumps({
            "servers": [{k: s[k] for k in ("id", "litellm_name", "plugin_id", "name", "service", "url",
                                           "network", "tools", "hosted")}
                        for s in self.mcp_servers],
            "plugin_map": self.mcp_server_plugin_map,
        }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # an isolated, runnable compose for the stack (own project/network, no port clashes). The
        # first-party image tags come from the record `ordo build` keeps in this same directory, so
        # the host render and ops-controller's render (out/ is its /config) pin the same builds.
        doc = self.compose_dict(image_tags=load_record(out))
        (out / "docker-compose.yml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
        if refresh_bind_configs:
            bind_configs.write_values(doc, self.env, out)
        else:
            bind_configs.ensure_values_file(out)
        for retired in RETIRED_OUTPUTS:
            (out / retired).unlink(missing_ok=True)


def declared_edge_sites(plugins: PluginRegistry, dashboards: DashboardRegistry) -> dict[str, EdgeSite]:
    """Every edge site any service declares, enabled or not, keyed by owner: the core services
    (CORE_EDGE_SITES), then each dashboard and plugin manifest's `edge_site:`.

    Raises ValueError when two owners claim one port: the edge would publish it once and the
    Caddyfile can hold one site for it, so one of the two UIs would be unreachable."""
    sites: dict[str, EdgeSite] = dict(CORE_EDGE_SITES)
    for owner in [*dashboards.dashboards, *plugins.plugins]:
        if owner.edge_site is None:
            continue
        if owner.id in sites:
            raise ValueError(f"edge site owner id '{owner.id}' is declared twice")
        sites[owner.id] = owner.edge_site
    _refuse_shared_edge_ports(sites)
    return sites


def _refuse_shared_edge_ports(sites: dict[str, EdgeSite]) -> None:
    owners_by_port: dict[int, list[str]] = {}
    for owner, site in sites.items():
        owners_by_port.setdefault(site.port, []).append(owner)
    shared = {port: owners for port, owners in owners_by_port.items() if len(owners) > 1}
    if shared:
        problems = "; ".join(f":{port} by {', '.join(owners)}" for port, owners in sorted(shared.items()))
        raise ValueError(f"edge ports claimed by more than one service: {problems}. Each UI needs its own "
                         "`edge_site.port`")


# How the dashboard names each chat engine a catalog `backend:` can select.
_GPU_ENGINE_LABELS = {"llama.cpp": "llama.cpp", "ninfer": "NInfer", "ninfer-all": "NInfer-all"}
# The core card for the GPU chat service, whichever engine serves it.
GPU_CHAT_CARD = "inference-engine-gpu"


def gpu_engine_label(backend: str) -> str:
    """The engine name the dashboard shows for a catalog `backend:` value."""
    return _GPU_ENGINE_LABELS.get(backend, backend)


def aggregate_services_catalog(services_dir: str | Path = DEFAULT_PLUGINS_DIR,
                               gpu_engine: str | None = None,
                               extra_service_catalogs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Aggregate the per-service dashboard-card fragments (services/<id>/catalog.json) into
    the single catalog document the dashboard consumes (out/services-catalog.json).

    Each fragment declares {"cards": [...]}; cards carry an explicit `order` so the curated
    grid order is deterministic regardless of glob order (id is the tiebreak). The dashboard's
    services_catalog._load_catalog_cards() applies the SAME ordering to raw fragments in its
    in-repo dev/test path — tests/test_services_catalog_fragments locks the two together.

    A card's `sso_port` (its SSO-gated Caddy port root, the Open link while the tailnet sidecars
    are off) is DERIVED here from the edge site its owner declares: the card's `plugin`, or for a
    core card (`plugin: null`) its own id. A fragment that writes `sso_port` itself is refused,
    so the port has one declaration.

    `gpu_engine` is the active model's catalog `backend:`; the GPU chat card is named after it, so
    the Services page names the engine that actually serves chat (llama.cpp or NInfer).

    `extra_service_catalogs` are the operator's cards for services outside the stack
    (ordo/render/extra_catalogs.py): merged as they are, with no edge site, and refused when an id
    or a `tailnet_label` is a stack card's.
    """
    services = Path(services_dir)
    sites = declared_edge_sites(PluginRegistry.load(services), DashboardRegistry.load(services))
    cards: list[dict[str, Any]] = []
    for frag in sorted(services.glob("*/catalog.json")):
        data = json.loads(frag.read_text(encoding="utf-8"))
        for raw_card in data.get("cards") or []:
            card = dict(raw_card)
            if "sso_port" in card:
                raise ValueError(f"{frag}: card {card.get('id')!r} declares `sso_port`; it is derived from "
                                 "its owner's `edge_site`, so declare the port there")
            site = sites.get(card.get("plugin") or card.get("id", ""))
            if site is not None:
                card["sso_port"] = site.port
            if gpu_engine and card.get("id") == GPU_CHAT_CARD:
                card["name"] = f"{gpu_engine_label(gpu_engine)} (GPU)"
            cards.append(card)
    cards.extend(extra_catalogs.merged_cards(extra_service_catalogs or [], list(cards)))
    cards.sort(key=lambda c: (int(c.get("order", 1000)), str(c.get("id", ""))))
    return {"version": 1, "services": cards}


def langfuse_public_url(env: dict[str, str], plugins_enabled: list[str], edge_port: int | None) -> str:
    """The browser-facing origin Langfuse must be told about (it becomes NEXTAUTH_URL).

    Langfuse builds its sign-in redirect and every emitted link from this value, so it has to be
    the URL the browser actually used - a mismatch lands the user on an unreachable host after
    Google SSO. That URL is entirely determined by the edge layer already rendered here, so it is
    derived rather than hand-set, exactly like the rest of the edge wiring:

      tailnet-names enabled -> the clean sidecar name   https://langfuse.<CADDY_TAILNET_DOMAIN>
      edge enabled          -> the SSO-gated port root  https://<CADDY_TAILNET_HOSTNAME>:<edge_port>
      neither               -> "" (a local install)

    `edge_port` is langfuse's declared `edge_site.port` (services/langfuse/plugin.yaml); None when
    it declares none, which leaves no port root to point at.

    BOTH branches are gated on the plugin that actually serves the URL, not merely on the
    hostname being set. The port exists only because the edge plugin publishes it and the
    Caddyfile has a site for it; a stack that sets CADDY_TAILNET_HOSTNAME with the edge
    disabled would otherwise be handed a port nothing listens on. Same reason the sidecar
    branch checks `tailnet-names` rather than just the domain.

    Empty is a valid answer, not a failure: Langfuse boots and serves the API with an empty
    NEXTAUTH_URL; only the interactive browser sign-in needs the origin to match.
    """
    return _edge_origin(env, plugins_enabled, LANGFUSE_TAILNET_LABEL, edge_port)


def _edge_origin(env: dict[str, str], plugins_enabled: list[str], tailnet_label: str,
                 edge_port: int | None) -> str:
    """The browser-facing origin of a UI behind the edge: its clean sidecar name with tailnet-names,
    its port root on the edge hostname with the edge alone, "" without either (see
    langfuse_public_url for why each branch checks the plugin that serves the URL)."""
    domain = str(env.get("CADDY_TAILNET_DOMAIN", "") or "").strip()
    hostname = str(env.get("CADDY_TAILNET_HOSTNAME", "") or "").strip()
    if "tailnet-names" in plugins_enabled and domain:
        return f"https://{tailnet_label}.{domain}"
    if "edge" in plugins_enabled and hostname and edge_port is not None:
        return f"https://{hostname}:{edge_port}"
    return ""


def immich_public_url(env: dict[str, str], plugins_enabled: list[str], edge_port: int | None) -> str:
    """The browser-facing origin of Immich, derived like LANGFUSE_PUBLIC_URL. Immich builds its
    Google sign-in redirects from it (services/immich/write-config.mjs): the web redirect
    `<origin>/auth/login` and the phone apps' `<origin>/api/oauth/mobile-redirect`, the URIs the
    operator registers in Google Cloud. Empty (no edge) leaves Google sign-in off."""
    return _edge_origin(env, plugins_enabled, IMMICH_TAILNET_LABEL, edge_port)


def immich_sso_only_env(operator_url: str) -> dict[str, str]:
    """The keys that lock Immich to Google sign-in, for an address the operator set
    (`site: IMMICH_PUBLIC_URL`). The stack does not serve that address and cannot know who reaches
    it, so it is treated as public:

      IMMICH_SSO_ONLY=1         services/immich/write-config.mjs turns password login and passkeys
                                off, and refuses to start Immich without the Google client
      IMMICH_ALLOW_SETUP=false  Immich's own switch: no admin sign-up by the first visitor and no
                                database restore from the first-visit screen

    Raises ValueError unless the address is an https origin."""
    if not _HTTPS_ORIGIN.fullmatch(operator_url):
        raise ValueError(
            f"site: IMMICH_PUBLIC_URL must be an https origin, written like https://photos.example.com "
            f"(https, a host name and an optional port; no path, query, fragment, credentials or "
            f"surrounding spaces), got {operator_url!r}")
    return {"IMMICH_SSO_ONLY": "1", "IMMICH_ALLOW_SETUP": "false"}


def _check_immich_trusted_proxies(value: str) -> None:
    """Refuse a `site: IMMICH_TRUSTED_PROXIES` Immich would not start with. It is the list of peers
    whose `X-Forwarded-For` Immich believes when it records a client address: comma-separated IP
    addresses or CIDR ranges, nothing else (Immich's own check; a name such as `uniquelocal` is
    only its built-in default, used while the key is unset)."""
    for entry in (part.strip() for part in value.split(",")):
        if not entry:
            continue
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ValueError(f"site: IMMICH_TRUSTED_PROXIES must be comma-separated IP addresses or CIDR "
                             f"ranges (for example 192.0.2.10 or 192.0.2.0/24), got {entry!r}") from None


def _check_llamacpp_batches_fit_context(plugin_services: list[tuple[Plugin, Any]], env: dict[str, str]) -> None:
    """Refuse a llama.cpp service whose `--batch-size` or `--ubatch-size` is larger than its
    `--ctx-size`, as compose will resolve them from the rendered .env. An input must fit both, so the
    server would clamp or refuse inputs a client sized to the batch believes fit (rag-ingestion
    sizes its chunks from the embedding server's batch, `site: RAG_EMBED_MAX_TOKENS`)."""
    for _plugin, service in plugin_services:
        args = [str(arg) for arg in service.command]
        if "--ctx-size" not in args[:-1]:
            continue
        ctx = expand_env(args[args.index("--ctx-size") + 1], env)
        if not ctx.isdigit():
            continue
        for flag in ("--batch-size", "--ubatch-size"):
            if flag not in args[:-1]:
                continue
            raw = args[args.index(flag) + 1]
            size = expand_env(raw, env)
            if size.isdigit() and int(size) <= int(ctx):
                continue
            keys = [match.group(1) for match in COMPOSE_VAR_RE.finditer(raw)]
            source = f"site: {', '.join(keys)}" if keys else f"its manifest's {flag}"
            raise ValueError(f"{service.name}: {flag} is {size!r} ({source}), which must be a whole number "
                             f"of tokens no larger than its --ctx-size {ctx}")


def _add_operator_mounts(plugin_services: list[tuple[Plugin, Any]],
                         env: dict[str, str]) -> tuple[list[tuple[Plugin, Any]], tuple[str, ...]]:
    """Resolve every service's `operator_mounts` against the site values in `env` and add the
    mounts to its volumes. Returns the (plugin, service) pairs and the operator volumes they
    mount, sorted (ordo/render/operator_mounts.py)."""
    resolved_services = []
    volumes: set[str] = set()
    for plugin, service in plugin_services:
        mounts = operator_mounts.resolve(service.operator_mounts, env)
        if mounts:
            service = dataclasses.replace(service, volumes=[*service.volumes, *(m.compose() for m in mounts)])
            volumes.update(m.source for m in mounts if m.is_volume)
        resolved_services.append((plugin, service))
    return resolved_services, tuple(sorted(volumes))


def litellm_google_sso_env(env: dict[str, str], plugins_enabled: list[str], admin_identity: str) -> dict[str, str]:
    """model-gateway's LiteLLM admin UI Google SSO wiring, or {} when it can't be derived.

    Lets the operator sign into the LiteLLM admin UI with the SAME Google identity the edge
    already gates, instead of a second admin/LITELLM_MASTER_KEY login. Reuses the stack's
    existing Google OAuth client: a non-empty result makes compose mount the edge's own
    OAUTH2_PROXY_CLIENT_ID/OAUTH2_PROXY_CLIENT_SECRET as GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET
    files (compose.MODEL_GATEWAY_GOOGLE_SSO_SECRET_FILES), so this introduces no new secret and
    this function never handles a secret value. It returns only the non-secret settings.

    PROXY_BASE_URL must be the ORIGIN the browser actually used: LiteLLM appends
    "/sso/callback" to it verbatim, both to build the redirect it sends Google and as the value
    the operator must register as an authorized redirect URI in Google Cloud Console
    (litellm/proxy/management_endpoints/ui_sso.py: get_redirect_url_for_sso() ->
    proxy/utils.py:get_custom_url(), which prefers PROXY_BASE_URL over the request's own host).
    Derived exactly like LANGFUSE_PUBLIC_URL above, from the same edge wiring already rendered
    here, and gated the same way - BOTH branches require the edge plugin (tailnet-names
    `depends_on: [edge]`, so it can't be enabled without edge):

      tailnet-names enabled -> the clean sidecar name   https://llm.<CADDY_TAILNET_DOMAIN>
      edge enabled          -> the SSO-gated port root  https://<CADDY_TAILNET_HOSTNAME>:<port>
                               (the port is MODEL_GATEWAY_EDGE_SITE's)
      neither               -> {} (no SSO vars at all; the admin/master-key login is unaffected)

    PROXY_ADMIN_ID is included only when `admin_identity` (the site `LITELLM_ADMIN_IDENTITY`
    key) is set: LiteLLM promotes the SSO user whose id equals PROXY_ADMIN_ID to proxy_admin
    (check_and_update_if_proxy_admin_id). For Google SSO that id is the Google account's OpenID
    `sub` (fastapi_sso.sso.google.GoogleSSO), NOT the email address - see
    services/model-gateway/README.md for how an operator finds it. Left unset, every Google
    sign-in lands as a view-only internal user and nobody is auto-promoted.
    """
    domain = str(env.get("CADDY_TAILNET_DOMAIN", "") or "").strip()
    hostname = str(env.get("CADDY_TAILNET_HOSTNAME", "") or "").strip()
    base_url = ""
    if "tailnet-names" in plugins_enabled and domain:
        base_url = f"https://{LITELLM_TAILNET_LABEL}.{domain}"
    elif "edge" in plugins_enabled and hostname:
        base_url = f"https://{hostname}:{MODEL_GATEWAY_EDGE_SITE.port}"
    if not base_url:
        return {}
    sso_env = {"PROXY_BASE_URL": base_url}
    if admin_identity:
        sso_env["PROXY_ADMIN_ID"] = admin_identity
    return sso_env


def detects_hardware(source: Source) -> bool:
    """Whether rendering this source probes the machine (`hardware: auto`) instead of reading a declared one."""
    return source.hardware == "auto" or source.hardware is None


def _resolve_hardware(source: Source, detected: HardwareProfile | None = None) -> HardwareProfile:
    if detects_hardware(source):
        return detected if detected is not None else detect()
    return HardwareProfile.from_spec(source.hardware)


def render(source: Source, catalog: Catalog,
           plugins: PluginRegistry | None = None,
           reserve_gb: float = DEFAULT_VRAM_RESERVE_GB,
           agents: AgentRegistry | None = None,
           dashboards: DashboardRegistry | None = None,
           extra_service_catalogs: list[dict[str, Any]] | None = None,
           detected_hardware: HardwareProfile | None = None) -> RenderedConfig:
    """`extra_service_catalogs` is for a render that cannot read the operator's files
    (ops-controller passes the host's record, extra_catalogs.recorded_catalogs); by default the
    files `source.extra_service_catalogs` names are read here, relative to the checkout.

    `detected_hardware` is the machine as a caller already probed it, used where the source says
    `hardware: auto` so a caller that renders often probes once (ordo/control/source.py). A source
    that declares its hardware ignores it."""
    if extra_service_catalogs is None:
        extra_service_catalogs = extra_catalogs.load_catalogs(source.extra_service_catalogs,
                                                              substrate.PACKAGE_ROOT)
    hw = _resolve_hardware(source, detected_hardware)
    backend, backend_notes = select_backend(hw)
    model, warnings = catalog.resolve(hw, source.model, source.tier, reserve_gb)
    warnings = backend_notes + warnings
    if plugins is None:
        plugins = PluginRegistry.load(DEFAULT_PLUGINS_DIR)
    if agents is None:
        agents = AgentRegistry.load(DEFAULT_AGENTS_DIR)
    if dashboards is None:
        dashboards = DashboardRegistry.load(DEFAULT_DASHBOARDS_DIR)

    ctx = _max_ctx_for_vram(model, hw, reserve_gb, backend)

    # --- one source value → every consumer (this is the whole point) ---
    derived: dict[str, Any] = {
        "inference-engine-gpu": {
            "ctx_size": ctx,
            "model": model.file,
            "gpu_layers": -1 if backend.accelerated else 0,
            "kv_cache_type": "q8_0",
            "parallel": 1,
            "flash_attn": "auto",
            "rope_scaling": "none",
            "rope_scale": 1,
            "yarn_orig_ctx": 0,
            "n_predict": model.n_predict or 65536,
            "reasoning_budget": 32768,
            "enable_kv_quant": 1,
            "mmproj": model.mmproj or "",
            "extra_args": model.extra_args,
            # MoE expert offload, the CPU threads it computes with, and how the weights are loaded:
            # the model's own placement (catalog), rendered only when it declares one.
            "n_cpu_moe": model.n_cpu_moe,
            "threads": model.cpu_threads,
            "load_mode": model.load_mode,
            # NInfer only: load the artifact's vision encoder (`--vision`); it costs context.
            "vision": model.vision,
            # The model's special build when it pins one, else this host's backend build.
            "image": model.backend_image or backend.image,
        },
        # The CPU fallback's thread budget: its --threads, --threads-batch and compose cpus limit.
        "inference-engine-cpu": {
            "threads": default_cpu_fallback_threads(hw.cpu_cores),
        },
    }
    # `overrides:` survive regeneration; everything else is recomputed each render.
    derived = _apply_overrides(derived, source.overrides)
    lc = derived["inference-engine-gpu"]
    vision = bool(lc["vision"])
    if vision and model.backend not in NINFER_BACKENDS:
        raise ValueError(f"overrides.inference-engine-gpu.vision applies to a NInfer model; '{model.id}' is a llama.cpp "
                         "model, whose vision is its catalog mmproj")
    if vision and model.vision_max_context and int(lc["ctx_size"]) > model.vision_max_context:
        # The vision encoder takes VRAM the KV pool would otherwise have: the measured window shrinks.
        lc["ctx_size"] = model.vision_max_context
    ctx = int(lc["ctx_size"])  # re-read in case an override pinned it
    cpu_fallback_threads = _validated_cpu_fallback_threads(derived["inference-engine-cpu"]["threads"], hw.cpu_cores)

    env = {
        "LLAMACPP_MODEL": str(lc["model"]),
        "LLAMACPP_CTX_SIZE": str(ctx),
        # The CPU failover window is the SAME resolved window, by construction. LiteLLM fails
        # `local-chat` over to inference-engine-cpu whenever the GPU is evicted, so a failover that
        # accepts less than the primary rejects requests exactly when it is needed. Sizing the
        # GPU window down for a heavier model used to leave the CPU side on its compose default,
        # and the two silently diverged. That default (`${LLAMACPP_CPU_CTX:-...}` in
        # services/inference-engine-cpu) now only applies to an .env this renderer never wrote.
        "LLAMACPP_CPU_CTX": str(ctx),
        # The CPU failover's thread budget. services/inference-engine-cpu reads it for --threads,
        # --threads-batch and its compose `cpus` limit, so the argv and the ceiling agree.
        "LLAMACPP_CPU_THREADS": str(cpu_fallback_threads),
        "LLAMACPP_GPU_LAYERS": str(lc["gpu_layers"]),
        "LLAMACPP_PARALLEL": str(lc["parallel"]),
        "LLAMACPP_FLASH_ATTN": str(lc["flash_attn"]),
        "LLAMACPP_ROPE_SCALING": str(lc["rope_scaling"]),
        "LLAMACPP_ROPE_SCALE": str(lc["rope_scale"]),
        "LLAMACPP_YARN_ORIG_CTX": str(lc["yarn_orig_ctx"]),
        "LLAMACPP_N_PREDICT": str(lc["n_predict"]),
        "LLAMACPP_REASONING_BUDGET": str(lc["reasoning_budget"]),
        "LLAMACPP_ENABLE_KV_CACHE_QUANTIZATION": str(lc["enable_kv_quant"]),
        "LLAMACPP_KV_CACHE_TYPE_K": str(lc["kv_cache_type"]),
        "LLAMACPP_KV_CACHE_TYPE_V": str(lc["kv_cache_type"]),
        "LLAMACPP_MMPROJ": str(lc["mmproj"]),
        "LLAMACPP_EXTRA_ARGS": str(lc["extra_args"]),
    }
    # Placement keys exist only for a model that declares a placement, so every other model renders
    # exactly the .env (and inference-engine-gpu config hash) it did before they existed.
    if int(lc["n_cpu_moe"]):
        env["LLAMACPP_N_CPU_MOE"] = str(int(lc["n_cpu_moe"]))
    if int(lc["threads"]):
        env["LLAMACPP_THREADS"] = str(int(lc["threads"]))
    if str(lc["load_mode"]) != "none":
        if str(lc["load_mode"]) not in LOAD_MODES:
            raise ValueError(f"overrides.inference-engine-gpu.load_mode must be one of {', '.join(LOAD_MODES)}")
        env["LLAMACPP_LOAD_MODE"] = str(lc["load_mode"])
    if vision:
        env["LLAMACPP_VISION"] = "1"
    # The chat model's further GGUF shards: llama.cpp finds them by name next to LLAMACPP_MODEL, and
    # the models-volume checks (ordo up, ordo fetch, a model switch) require them with it.
    if model.shards and lc["model"] == model.file:
        env["LLAMACPP_MODEL_SHARDS"] = " ".join(shard.file for shard in model.shards)
    # The image the chat service runs, always explicit: compose reads it from here, and
    # model-gateway advertises it (served_by), so both name the build that is actually running.
    env["LLAMACPP_IMAGE"] = str(lc["image"])
    # The chat model's `gateway:` options, rendered only when set so every other model renders the
    # .env (and model-gateway config hash) it did before. model-gateway's entrypoint turns it into
    # LiteLLM's additional_drop_params on the GPU chat entries (local-chat and its pin alias).
    if model.gateway_drop_tool_strict:
        env["GATEWAY_DROP_TOOL_STRICT"] = "true"
    # The reasoning_effort values model-gateway passes through to the GPU chat model (the rest it drops),
    # from the same `gateway:` mapping; absent, every client effort is dropped.
    if model.gateway_reasoning_efforts:
        env["GATEWAY_GPU_REASONING_EFFORTS"] = ",".join(model.gateway_reasoning_efforts)
    smart = resolve_smart_chat(source, catalog, model, hw)
    if smart is not None:
        env.update(smart_chat_env(smart, env))
    # Electricity-derived per-token cost for every local model (local-chat, the GPU/CPU pins,
    # local-embed): see local_token_costs. Empty `cost:` -> "0"/"0" (unchanged $0 default).
    input_cost_per_token, output_cost_per_token = local_token_costs(source.cost)
    env["LOCAL_INPUT_COST_PER_TOKEN"] = input_cost_per_token
    env["LOCAL_OUTPUT_COST_PER_TOKEN"] = output_cost_per_token
    # Resolve the chosen agent from the registry (Hermes is the default). Unknown id -> a warning
    # + the naming convention, so a typo surfaces at render/preflight not at compose-up.
    agent, agent_notes = agents.resolve(source.agent)
    warnings = warnings + agent_notes
    agent_image = agent.image_for("ordo") if agent else ""
    agent_command = list(agent.command) if agent else []
    hermes = {
        "context_length": ctx, "agent": source.agent, "agent_image": agent_image,
        "agent_command": agent_command,
        # Full runtime wiring for the agent service (data-driven parity with the V1 container).
        # Empty/absent for an agent that declares none — compose omits each accordingly.
        "agent_user": (agent.user if agent else ""),
        "agent_init": (agent.init if agent else True),
        "agent_group_add": (list(agent.group_add) if agent else []),
        "agent_volumes": (list(agent.volumes) if agent else []),
        "agent_environment": (dict(agent.environment) if agent else {}),
        "agent_secret_files": (list(agent.secret_files) if agent else []),
        "agent_secrets": (list(agent.secrets) if agent else []),
        "agent_derived_env": (list(agent.derived_env) if agent else []),
        "agent_depends_on": (dict(agent.depends_on) if agent else {}),
        "agent_healthcheck": (dict(agent.healthcheck) if agent else {}),
        "agent_mac_address": source.agent_mac_address,
    }
    model_gateway = {"ctx": ctx, "model_id": "local-chat"}

    # Resolve the chosen control-plane UI from the registry (native is the default). Unknown id ->
    # a warning + fall back to the default, so a typo surfaces at render/preflight. The selected
    # dashboard flows its image/env/depends/healthcheck into compose.
    dash, dash_notes = dashboards.resolve(source.dashboard)
    warnings = warnings + dash_notes
    dashboard: dict[str, Any] = {"id": source.dashboard}
    if dash:
        dashboard = {
            "id": dash.id,
            "image": dash.image_for("ordo"),
            "environment": dict(dash.environment),
            "volumes": list(dash.volumes),
            "depends_on": dict(dash.depends_on),
            "healthcheck": dict(dash.healthcheck),
            "secrets": list(dash.secrets),
            "secret_files": list(dash.secret_files),
            "derived_env": list(dash.derived_env),
            "gpu_capabilities": list(dash.gpu_capabilities),
            "local_port": dash.local_port,
            "local_login_secret": dash.local_login_secret,
        }
    # Registry-driven plugin resolution: enable what's requested AND fits AND has its required
    # site keys AND has its deps.
    enabled, notes = plugins.resolve(source.plugins, hw, source.site)
    warnings = warnings + notes
    services = [p for p in enabled if p.kind == "service"]
    mcps = [p for p in enabled if p.kind == "mcp"]
    for p in services:
        env.update(p.env)  # plugin-level env fragment goes to the rendered .env
    # The edge sites of the enabled UIs: always the core services and the selected dashboard, and
    # each enabled plugin that declares one. Their ports are what the edge listener publishes.
    edge_sites: dict[str, EdgeSite] = dict(CORE_EDGE_SITES)
    if dash is not None and dash.edge_site is not None:
        edge_sites[dash.id] = dash.edge_site
    edge_sites.update({p.id: p.edge_site for p in services if p.edge_site is not None})
    _refuse_shared_edge_ports(edge_sites)
    compose_profiles = sorted({p.compose_profile for p in services if p.compose_profile})
    # flatten to (plugin, service) pairs — compose builds each declared service from data. A service
    # that names other plugins (`requires_plugins:`) is left out while any of them is disabled.
    enabled_ids = {p.id for p in enabled}
    plugin_services = [(p, ps) for p in services for ps in p.services
                       if enabled_ids.issuperset(ps.requires_plugins)]
    mcp_servers, mcp_notes = _render_mcp(mcps)
    # server_id → plugin_id for EVERY registered kind=mcp plugin, not just the enabled ones. The
    # server_id defaults to the plugin id (mirrors _render_mcp), decoupled only when a plugin sets
    # mcp.server_id (e.g. plugin `comfyui-mcp` → server `comfyui`). Lets an operator re-enable a
    # currently-disabled MCP by mapping its server id to the plugin to add back to ordo.yaml.
    mcp_server_plugin_map = {p.mcp.server_id: p.id for p in plugins.plugins if p.kind == "mcp" and p.mcp}

    # Per-consumer LiteLLM keys: the agent first, then every enabled plugin that declares one.
    key_consumers: list[tuple[str, dict[str, Any]]] = []
    if agent is not None and agent.litellm_key:
        key_consumers.append((agent.id, dict(agent.litellm_key)))
    key_consumers += [(p.id, dict(p.litellm_key)) for p in enabled if p.litellm_key]
    litellm_keys = render_litellm_keys(key_consumers, [s["litellm_name"] for s in mcp_servers])

    # Internal base URLs for gate-enforced services. A gate is a drop-in on the upstream's port,
    # so redirecting every in-stack consumer through it is a hostname change — but it must be ONE
    # change, in one place, or half the callers keep bypassing arbitration. The derived value
    # lands in .env and consumer manifests read `${<VAR>}` with NO direct fallback: the gated
    # service sits on a network only its gate joins (compose.gated_upstream_net), so a direct URL
    # could not work anyway. The var NAME is a fact about the existing consumers (they already
    # read COMFYUI_URL), which is why it is a small explicit table rather than something derived.
    for _p, _ps in plugin_services:
        arb = _ps.gpu_arbitration
        var = GATED_SERVICE_URL_ENV.get(_ps.name)
        if arb is not None and arb.enforcement == "gate" and var:
            env[var] = f"http://{gpu.gate_service_name(_ps.name)}:{arb.gate.listen_port}"

    # Host/site config (DATA_PATH/BASE_PATH/CODE_ROOT, edge hostnames, COMFYUI_IMAGE, …) flows
    # verbatim into .env so plugin `${VAR}` refs resolve deterministically. Derived keys WIN over
    # site (a site DATA_PATH can't shadow a computed LLAMACPP_CTX_SIZE) — protects the drift gate.
    for k, v in (source.site or {}).items():
        env.setdefault(str(k), str(v))
    _check_llamacpp_batches_fit_context(plugin_services, env)

    # Operator storage (a service's `operator_mounts:`): each named site value becomes a mount of a
    # host folder or of a Docker volume the operator created.
    plugin_services, operator_volumes = _add_operator_mounts(plugin_services, env)

    # The vault's read-only folders (site: MEMORY_VAULT_READONLY_DIRS), mounted over the read-write
    # vault binds of the MCP server and the agent. Unset: nothing is added.
    warnings = warnings + _mount_vault_readonly_dirs(env, hermes, mcp_servers)

    # The CPU fallback serves this same window: refuse one it cannot, and say what it costs in RAM.
    cpu_fallback, cpu_fallback_notes = _cpu_fallback_window(catalog, env, ctx, [p.id for p in services])
    warnings = warnings + cpu_fallback_notes

    # Langfuse's two non-secret settings. Emitted only when the plugin is enabled (a stack without
    # it gets no dead keys), and with setdefault AFTER the site merge - unlike the derived keys
    # above, these are DEFAULTS an operator may deliberately override from `site:` (a Langfuse
    # reached through a different front door, or a real admin address for the seeded login).
    if "langfuse" in [p.id for p in services]:
        langfuse_site = edge_sites.get("langfuse")
        env.setdefault("LANGFUSE_PUBLIC_URL", langfuse_public_url(
            env, [p.id for p in services], langfuse_site.port if langfuse_site else None))
        env.setdefault("LANGFUSE_ADMIN_EMAIL", LANGFUSE_DEFAULT_ADMIN_EMAIL)

    # Immich's browser-facing origin: a default like LANGFUSE_PUBLIC_URL, emitted only with the plugin.
    immich_sso_only = False
    if "immich" in [p.id for p in services]:
        if "IMMICH_SSO_ONLY" in env:
            raise ValueError("site: IMMICH_SSO_ONLY is derived by the render and cannot be set by hand. "
                             "Set `site: IMMICH_PUBLIC_URL` to the address you serve Immich on; the "
                             "Google-sign-in-only lock follows it")
        # Only a `site:` value can be here yet. One the operator set is an address the stack does
        # not serve itself, so Immich is locked to Google sign-in on it (see immich_sso_only_env).
        operator_url = env.get("IMMICH_PUBLIC_URL", "")
        if operator_url.strip():
            immich_sso_only = True
            env.update(immich_sso_only_env(operator_url))
        _check_immich_trusted_proxies(env.get("IMMICH_TRUSTED_PROXIES", ""))
        immich_site = edge_sites.get("immich")
        env.setdefault("IMMICH_PUBLIC_URL", immich_public_url(
            env, [p.id for p in services], immich_site.port if immich_site else None))

    # LiteLLM admin UI Google SSO: model-gateway is core (always rendered), so - unlike Langfuse -
    # this is gated on the edge wiring alone, not on a plugin of its own. `LITELLM_ADMIN_IDENTITY`
    # is a plain `site:` key (already copied into `env` by the loop above); read here under its
    # own name because the compose var it feeds, PROXY_ADMIN_ID, is not.
    admin_identity = str(env.get("LITELLM_ADMIN_IDENTITY", "") or "").strip()
    model_gateway["google_sso_env"] = litellm_google_sso_env(env, [p.id for p in services], admin_identity)

    # Secret KEYS the enabled stack needs: the always-present core set + each enabled plugin's
    # declared `secrets:`. Deduped, core-first order preserved. Values never rendered.
    required_secrets = list(CORE_SECRET_KEYS)
    for p in enabled:
        for key in p.secrets:
            if key not in required_secrets:
                required_secrets.append(key)
    for k in litellm_keys:
        if k["env"] not in required_secrets:
            required_secrets.append(k["env"])
    # Each MCP server's bearer token: LiteLLM presents it as `os.environ/<auth_secret>`, so the key
    # must be in secrets.env.example or the gateway dials that server with an empty credential.
    for s in mcp_servers:
        if s["auth_secret"] and s["auth_secret"] not in required_secrets:
            required_secrets.append(s["auth_secret"])
    # The dashboard's local sign-in secret, only while it is published on loopback (edge off).
    local_login_secret = dashboard.get("local_login_secret")
    if (local_login_secret and dashboard.get("local_port") is not None
            and local_access([p.id for p in enabled]) and local_login_secret not in required_secrets):
        required_secrets.append(local_login_secret)
    # A key is optional only when every reader says so: the core list for a core key, and each
    # enabled plugin that declares it.
    readers: dict[str, list[Plugin]] = {}
    for p in enabled:
        for key in p.secrets:
            readers.setdefault(key, []).append(p)

    def _is_optional(key: str) -> bool:
        if key in CORE_SECRET_KEYS and key not in CORE_OPTIONAL_SECRET_KEYS:
            return False
        if immich_sso_only and key in IMMICH_SSO_ONLY_SECRETS:
            return False
        plugin_readers = readers.get(key, [])
        if not plugin_readers:
            return key in CORE_OPTIONAL_SECRET_KEYS
        return all(key in p.optional_secrets for p in plugin_readers)

    optional_secrets = [key for key in required_secrets if _is_optional(key)]

    rendered = RenderedConfig(
        extra_service_catalogs=extra_service_catalogs,
        hardware=hw, model=model, ctx_size=ctx, tier=(model.tier), cpu_fallback=cpu_fallback,
        warnings=warnings + mcp_notes, env=env, hermes=hermes, model_gateway=model_gateway,
        dashboard=dashboard,
        plugins_enabled=[p.id for p in services], compose_profiles=compose_profiles,
        mcp_servers=mcp_servers, mcp_server_plugin_map=mcp_server_plugin_map,
        plugin_services=plugin_services,
        required_secrets=required_secrets,
        optional_secrets=optional_secrets,
        litellm_keys=litellm_keys,
        llamacpp_backend=backend,
        first_party_images=tuple(sorted(first_party_contexts(plugins, agents, dashboards))),
        edge_sites=edge_sites,
        backup=backup_policy.collect([
            ("core", compose.CORE_BACKUP),
            *([(f"agent {agent.id}", agent.backup)] if agent is not None else []),
            *((f"plugin {p.id}", p.backup) for p in enabled),
            operator_mounts.backup_declaration(operator_volumes),
        ]),
        operator_volumes=operator_volumes,
        smart=smart,
    )
    if extra_service_catalogs:
        # Refuse a card whose id is a stack card's or a stack service's here, so every caller of
        # render() gets the one error before anything is written.
        rendered.services_catalog_text()
        # Every compose service the stack can render: this render's, and those of the plugins that
        # are registered but not enabled.
        stack_services = set(rendered.compose_dict()["services"])
        for plugin in plugins.plugins:
            stack_services.update(service.name for service in plugin.services)
            if plugin.mcp is not None and plugin.mcp.service_name:
                stack_services.add(plugin.mcp.service_name)
        extra_catalogs.reject_stack_service_ids(extra_service_catalogs, stack_services)
    return rendered


def _mount_vault_readonly_dirs(env: dict[str, str], hermes: dict[str, Any],
                               mcp_servers: list[dict[str, Any]]) -> list[str]:
    """Add the read-only folder binds to the agent's volumes and the memory-vault MCP server's (in
    place); return the warnings for a mount that could not apply. See vault_readonly."""
    folders = vault_readonly.parse_readonly_dirs(env.get(vault_readonly.READONLY_DIRS_KEY))
    if not folders:
        return []
    vault_path = str(env.get(vault_readonly.VAULT_PATH_KEY) or "").strip()
    if not vault_path:
        raise ValueError(f"site: {vault_readonly.READONLY_DIRS_KEY} needs {vault_readonly.VAULT_PATH_KEY}, "
                         "the host path of the vault the folders are relative to")
    for server in mcp_servers:
        if server["plugin_id"] == vault_readonly.MCP_PLUGIN_ID:
            server["volumes"].extend(vault_readonly.mcp_mounts(folders))
    mounts, warnings = vault_readonly.agent_mounts(folders, vault_path, hermes["agent_volumes"], env)
    hermes["agent_volumes"].extend(mounts)
    return warnings + vault_readonly.case_bypass_warning(vault_path)


def _is_project_image(image: str, project: str = "ordo") -> bool:
    """A locally-BUILT project MCP image (e.g. ordo/qdrant-rag-mcp). It has no public
    registry to digest-pin against — it's pinned by its build context (like llamacpp-patched), so
    it's reproducible without an @sha256. Preflight surfaces it as 'build first', not a leak risk."""
    return image.startswith(f"{project}/")


def render_litellm_mcp_fragment(servers: list[dict[str, Any]]) -> str:
    """The `mcp_servers:` map LiteLLM loads (merged into the proxy config by the model-gateway
    entrypoint). `transport` and `available_on_public_internet` are ALWAYS explicit: LiteLLM's
    documented defaults (sse / false) disagree with its code (http / true)."""
    entries: dict[str, Any] = {}
    for s in servers:
        # LiteLLM validates the server NAME (no MCP_TOOL_PREFIX_SEPARATOR, default `-`, because it
        # prefixes tools as `<name>-<tool>`), so the fragment is keyed by litellm_name throughout.
        # The hyphenated server_id survives in the URL (the compose service is `mcp-<server_id>`).
        name = s["litellm_name"]
        entry: dict[str, Any] = {
            "server_id": name,
            "url": s["url"],
            "transport": "http",
            "description": s["description"] or s["name"],
            "timeout": s["timeout"],
            "available_on_public_internet": False,
            "mcp_info": {"server_name": name},
        }
        if s["auth_type"]:
            entry["auth_type"] = s["auth_type"]
            entry["auth_value"] = f"os.environ/{s['auth_secret']}"
        if s["allowed_tools"]:
            entry["allowed_tools"] = list(s["allowed_tools"])
        entries[name] = entry
    header = (
        "# GENERATED by ordo render: the LiteLLM `mcp_servers` fragment, merged into the proxy config by\n"
        "# services/model-gateway/entrypoint.sh. Do not hand-edit (change services/*/plugin.yaml).\n"
    )
    return header + yaml.safe_dump({"mcp_servers": entries}, sort_keys=False)


def _render_mcp(mcps: list, project: str = "ordo") -> tuple[list[dict[str, Any]], list[str]]:
    """Build the MCP server records (one per enabled kind=mcp plugin) that compose and the LiteLLM
    fragment render from. Public images MUST be digest-pinned (no Docker online-catalog roulette,
    the leak/drift source V1 suffered). Locally-built project images (ordo/*) are exempt: they are
    pinned by build context, not a registry digest. A hosted server declares a `url:` and no image,
    so there is nothing to pin and nothing to build."""
    servers: list[dict[str, Any]] = []
    notes: list[str] = []
    seen_ids: dict[str, str] = {}
    seen_litellm_names: dict[str, tuple[str, str]] = {}   # litellm_name -> (plugin id, server_id)
    for p in mcps:
        spec = p.mcp
        if spec is None:
            continue
        image = spec.image
        digest = image.split("@sha256:")[-1] if "@sha256:" in image else ""
        if spec.hosted or _is_project_image(image, project):
            pass  # hosted (no image) or locally built (pinned by build context)
        elif not digest:
            notes.append(f"mcp '{p.id}': image is not digest-pinned - refuse in production")
        elif len(set(digest)) <= 1:  # placeholder like 000.../111...
            notes.append(f"mcp '{p.id}': image digest is a placeholder - set the real sha256")
        if spec.server_id in seen_ids:
            notes.append(f"mcp '{p.id}': server_id '{spec.server_id}' collides with plugin '{seen_ids[spec.server_id]}'")
        seen_ids[spec.server_id] = p.id
        # Two distinct server_ids can still map to ONE LiteLLM name (`a-b` and `a_b`). The fragment
        # is a name-keyed map, so the second one would overwrite the first and a server would vanish
        # from the gateway with nothing to show for it. Refuse the render (the component doc
        # promises rejection), rather than emit a config that quietly serves fewer servers.
        # Two plugins sharing ONE server_id is the separate seen_ids case noted just above.
        other_plugin, other_id = seen_litellm_names.get(spec.litellm_name, ("", ""))
        if other_id and other_id != spec.server_id:
            raise ValueError(
                f"mcp server_id '{spec.server_id}' (plugin '{p.id}') and server_id '{other_id}' "
                f"(plugin '{other_plugin}') both render to the LiteLLM name '{spec.litellm_name}'; "
                "the fragment is keyed by that name, so one of the two servers would be dropped "
                "silently. Give one of them a distinct mcp.server_id.")
        seen_litellm_names[spec.litellm_name] = (p.id, spec.server_id)
        servers.append({
            "id": spec.server_id, "litellm_name": spec.litellm_name,
            "plugin_id": p.id, "name": p.name, "description": p.description,
            "image": image, "hosted": spec.hosted, "url": spec.internal_url(),
            "service": spec.service_name, "port": spec.port, "path": spec.path, "network": spec.network,
            "command": list(spec.command), "env": dict(spec.env), "volumes": list(spec.volumes),
            "depends_on": list(spec.depends_on), "timeout": spec.timeout,
            "auth_type": spec.auth_type, "auth_secret": spec.auth_secret,
            "allowed_tools": list(spec.allowed_tools), "tools": list(spec.tools),
            "healthcheck": dict(spec.healthcheck),
            "secret_files": list(spec.secret_files),
        })
    return servers, notes
