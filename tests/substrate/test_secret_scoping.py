"""Each service receives only the secrets it needs.

Secrets used to reach 21 services through a shared `env_file: secrets.env`, so every one of them,
tailnet sidecars included, held every credential. Now a service declares the secret NAMES it reads
(`secrets:` on a plugin service, agent or dashboard manifest, or the core service's own list in
ordo/render/compose.py) and the renderer passes exactly those as `KEY: ${KEY}`; compose interpolates the
values from `--env-file secrets.env`.

FILE_SPEC and ENV_SPEC below are the security contract, derived from what each process actually
reads (code, image entrypoints, the agent's skills) and how it can read it. Giving a service another
secret, or moving one between the two, means changing them on purpose.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from ordo.render import secret_files
from ordo.render.catalog import Catalog
from ordo.render.compose import OPTIONAL_SECRET_KEYS
from ordo.render.config import Source
from ordo.render.engine import CORE_SECRET_KEYS, render
from ordo.render.plugins import PluginRegistry, PluginService

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
# The site keys the edge and memory-vault plugins require (`requires.site`), so they render.
REQUIRED_SITE = {"CADDY_BIND": "127.0.0.1", "CADDY_TAILNET_HOSTNAME": "host.example.ts.net",
                 "CADDY_TAILNET_DOMAIN": "example.ts.net", "SSO_ALLOWED_EMAILS": "me@example.com", "MEMORY_VAULT_PATH": "/srv/vault"}
HW = {"gpus": [{"name": "RTX 5090", "vram_gb": 32, "uuid": "GPU-aaaa"},
               {"name": "GTX 1070", "vram_gb": 8, "uuid": "GPU-bbbb"}], "ram_gb": 128, "cpu_cores": 32}
# The same plugin set the operator's stack runs, so every secret-bearing service renders.
PLUGINS = ["comfyui", "song-gen", "image-gen", "voice", "rag", "qdrant-rag", "inference-engine-cpu", "open-webui",
           "searxng-web", "searxng", "comfyui-mcp",
           "orchestration", "hermes-dashboard", "monitoring", "memory-vault", "edge", "tailnet-names",
           "obsidian-livesync", "langfuse", "evals"]

TAILNET = {"TS_AUTHKEY"}
LANGFUSE_PAIR = {"LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"}
# Secrets a service reads from a FILE (`secret_files:`, ordo/render/secret_files.py): mounted read-only at
# /run/secrets/<key lowercased>, with only the path in the environment. Every secret whose software
# can read a file is here; the evidence per image is in the manifest comment next to each entry.
FILE_SPEC: dict[str, set[str]] = {
    # + OAUTH2_PROXY_CLIENT_* as GOOGLE_CLIENT_*: the edge requires a site hostname, which turns on
    # LiteLLM SSO (that wiring has its own tests in test_litellm_google_sso.py)
    "model-gateway": {"LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "LITELLM_DB_PASSWORD",
                      "THROUGHPUT_RECORD_TOKEN", "OAUTH2_PROXY_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET",
                      "ORCHESTRATION_MCP_TOKEN"} | LANGFUSE_PAIR,
    "model-gateway-keys": {"LITELLM_MASTER_KEY", "LITELLM_KEY_HERMES", "LITELLM_KEY_EDGE",
                           "LITELLM_KEY_EVALS", "LITELLM_KEY_OPEN_WEBUI", "LITELLM_KEY_COMFYUI"},
    "litellm-db": {"LITELLM_DB_PASSWORD"},
    # + HF_TOKEN: /models/download runs here (the RW mount of the ComfyUI model store) and gated
    # Hugging Face repos need it; ordo/control/comfyui.py sends it to the hub hop only.
    "ops-controller": {"OPS_CONTROLLER_TOKEN", "OPS_CONTROLLER_TOKEN_HERMES", "HF_TOKEN"},
    "dashboard": {"OPS_CONTROLLER_TOKEN", "THROUGHPUT_RECORD_TOKEN", "LITELLM_MASTER_KEY"},
    "agent": {"DISCORD_BOT_TOKEN", "GITHUB_BACKUP_PAT", "CLAUDE_CODE_OAUTH_TOKEN", "HERMES_DASHBOARD_OIDC_CLIENT_SECRET",
              "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY"},
    "comfyui-gate": {"OPS_CONTROLLER_TOKEN"},
    "mcp-comfyui": {"OPS_CONTROLLER_TOKEN"},
    "mcp-orchestration": {"OPS_CONTROLLER_TOKEN", "ORCHESTRATION_MCP_TOKEN"},
    "evals": {"OPS_CONTROLLER_TOKEN", "LITELLM_KEY_EVALS", "HERMES_API_SERVER_KEY"} | LANGFUSE_PAIR,
    "oauth2-proxy": {"OAUTH2_PROXY_CLIENT_SECRET", "OAUTH2_PROXY_COOKIE_SECRET"},
    "alertmanager": {"ALERTMANAGER_DISCORD_WEBHOOK_URL", "ALERTMANAGER_HEARTBEAT_URL"},
    "langfuse-db": {"LANGFUSE_DB_PASSWORD"},
    "langfuse-clickhouse": {"LANGFUSE_CLICKHOUSE_PASSWORD"},
    "langfuse-minio": {"LANGFUSE_MINIO_SECRET"},
    "langfuse-minio-lifecycle": {"LANGFUSE_MINIO_SECRET"},
    "langfuse-retention": LANGFUSE_PAIR,
    # no tailnet-photos: its sidecar requires the immich plugin, which is not in PLUGINS
    **{f"tailnet-{n}": TAILNET for n in ("chat", "comfy", "dash", "hermes", "langfuse", "llm")},
}
# Secrets still delivered in the environment (`KEY: ${KEY}`), each for a stated reason: the
# software has no file variant (langfuse, couchdb, searxng, open-webui, the oauth2-proxy and
# Hermes dashboard OIDC client ids), or the reader is the agent's image, which holds the Docker socket and
# the /c/dev mirror (so a file would hide nothing from it) and whose docker-exec'd CLI and skills
# read these by name. Moving one to FILE_SPEC is the goal; adding one here needs a reason.
ENV_SPEC: dict[str, set[str]] = {
    "agent": {"LITELLM_KEY_HERMES", "OPS_CONTROLLER_TOKEN_HERMES", "HERMES_API_SERVER_KEY",
              "HERMES_DASHBOARD_OIDC_CLIENT_ID"} | LANGFUSE_PAIR,
    # ComfyUI runs third-party custom nodes: a chat-only virtual key, never the master key or an
    # ops-controller token. The two download tokens stay in the environment for the ComfyUI app
    # and ComfyUI-Manager, which read them by name.
    "comfyui": {"LITELLM_KEY_COMFYUI", "HF_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN"},
    "open-webui": {"LITELLM_KEY_OPEN_WEBUI"},
    "couchdb": {"COUCHDB_PASSWORD"},
    "oauth2-proxy": {"OAUTH2_PROXY_CLIENT_ID"},
    "searxng": {"SEARXNG_SECRET"},
    "langfuse-redis": {"LANGFUSE_REDIS_AUTH"},
    "langfuse-web": {"LANGFUSE_CLICKHOUSE_PASSWORD", "LANGFUSE_DB_PASSWORD", "LANGFUSE_ENCRYPTION_KEY",
                     "LANGFUSE_ADMIN_PASSWORD", "LANGFUSE_MINIO_SECRET", "LANGFUSE_NEXTAUTH_SECRET",
                     "LANGFUSE_REDIS_AUTH", "LANGFUSE_SALT"} | LANGFUSE_PAIR,
    "langfuse-worker": {"LANGFUSE_CLICKHOUSE_PASSWORD", "LANGFUSE_DB_PASSWORD", "LANGFUSE_ENCRYPTION_KEY",
                        "LANGFUSE_MINIO_SECRET", "LANGFUSE_REDIS_AUTH", "LANGFUSE_SALT"},
}


@pytest.fixture(scope="module")
def rendered():
    rc = render(Source.from_dict({"hardware": HW, "model": "auto", "plugins": PLUGINS, "site": REQUIRED_SITE}),
                CATALOG, REGISTRY)
    return rc, rc.compose_dict()


def _secret_names(rc) -> set[str]:
    return set(rc.required_secrets) | set(OPTIONAL_SECRET_KEYS)


def _delivered(service: dict, names: set[str]) -> set[str]:
    """Every secret NAME a service's environment references, as `KEY: ${KEY}` or renamed."""
    found = set()
    for value in (service.get("environment") or {}).values():
        for ref in re.findall(r"\$\{([A-Z0-9_]+)", str(value)):
            if ref in names:
                found.add(ref)
    return found


def test_no_service_loads_the_whole_secrets_file(rendered):
    _, compose = rendered
    for name, svc in compose["services"].items():
        files = [f if isinstance(f, str) else f.get("path") for f in svc.get("env_file", [])]
        assert "secrets.env" not in files, f"{name} still loads every secret"


def _files(compose) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for service, key in secret_files.secret_files_in(compose):
        found.setdefault(service, set()).add(key)
    return found


def test_each_service_receives_exactly_its_env_secrets(rendered):
    rc, compose = rendered
    names = _secret_names(rc)
    got = {name: _delivered(svc, names) for name, svc in compose["services"].items()}
    got = {k: v for k, v in got.items() if v}
    assert got == ENV_SPEC


def test_each_service_receives_exactly_its_file_secrets(rendered):
    _, compose = rendered
    assert _files(compose) == FILE_SPEC


def test_no_file_secret_is_also_in_its_readers_environment(rendered):
    """A converted secret must not ride along as a value too: no `${KEY}` reference and no variable
    named KEY on a service that mounts it (a prefixed path like tailscale's `file:` is the exception)."""
    rc, compose = rendered
    for name, keys in _files(compose).items():
        svc = compose["services"][name]
        assert not keys & _delivered(svc, keys), f"{name} gets {sorted(keys & _delivered(svc, keys))} as a value"
        for key, value in (svc.get("environment") or {}).items():
            if key in keys:
                assert str(value).startswith("file:/run/secrets/"), f"{name}: {key}={value!r}"


def test_file_secret_mounts_are_read_only_and_from_the_materialized_dir(rendered):
    _, compose = rendered
    for name, keys in _files(compose).items():
        mounts = [v for v in compose["services"][name]["volumes"] if ":/run/secrets/" in v]
        assert sorted(mounts) == sorted(f"{secret_files.SECRET_FILES_DIR}/{k.lower()}:/run/secrets/{k.lower()}:ro"
                                        for k in keys), name


def test_the_ops_token_reaches_only_its_callers(rendered):
    rc, compose = rendered
    by_file = {n for n, keys in _files(compose).items() if "OPS_CONTROLLER_TOKEN" in keys}
    holders = by_file | {n for n, svc in compose["services"].items()
                         if "OPS_CONTROLLER_TOKEN" in _delivered(svc, {"OPS_CONTROLLER_TOKEN"})}
    # Not the agent: it holds the hermes principal's scoped token (audit SEC-1, 2026-10-30).
    # Not comfyui either: it runs third-party custom nodes and calls no ops-controller route.
    assert holders == {"ops-controller", "dashboard", "comfyui-gate",
                       "mcp-comfyui", "mcp-orchestration", "evals"}


def test_declared_secrets_are_provisioned(rendered):
    # Every secret a manifest declares must be listed in secrets.env.example (or be a known optional
    # one), or the operator is never asked for it and the service starts with an empty value.
    from ordo.render.agents import AgentRegistry
    from ordo.render.dashboards import DashboardRegistry

    rc, _ = rendered
    names = _secret_names(rc)
    services_dir = ROOT / "services"
    enabled = set(PLUGINS)
    declared = {f"{p.id}/{ps.name}": set(ps.secrets) | {r.key for r in ps.secret_files}
                for p in REGISTRY.plugins if p.id in enabled for ps in p.services}
    declared |= {f"mcp/{p.id}": {r.key for r in p.mcp.secret_files}
                 for p in REGISTRY.plugins if p.id in enabled and p.mcp is not None}
    declared |= {f"agent/{a.id}": set(a.secrets) for a in [AgentRegistry.load(services_dir).default_agent()]}
    declared |= {f"dashboard/{d.id}": set(d.secrets) | {r.key for r in d.secret_files}
                 for d in [DashboardRegistry.load(services_dir).default_dashboard()]}
    for where, keys in declared.items():
        assert keys <= names, f"{where} declares {sorted(keys - names)}, which secrets.env.example does not list"


def test_core_secret_keys_stay_required(rendered):
    rc, _ = rendered
    assert set(CORE_SECRET_KEYS) <= set(rc.required_secrets)


def test_the_old_whole_file_flag_is_rejected():
    with pytest.raises(ValueError, match="secrets"):
        PluginService.from_dict({"name": "x", "image": "x:1", "wants_secrets": True})
