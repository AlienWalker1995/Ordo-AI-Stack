"""The read-only MCP plugins (`cloudflare-mcp`, `google-workspace-mcp`): opt-in tool sources that
must not be able to change anything upstream.

Each is read-only by more than one lock, and these tests hold the locks the repo controls:
the gateway allowlist (`allowed_tools`, which LiteLLM enforces on `tools/list` and on every call),
the credential's delivery (a file secret, required only while the plugin is enabled), and for the
Workspace container the upstream server's own read-only mode. The remaining lock, a credential that
is itself read-only, is the operator's to create (each plugin's README names it).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from ordo.host import secret_store
from ordo.render import compose, secret_files
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render, render_litellm_mcp_fragment
from ordo.render.plugins import McpSpec, PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HARDWARE = {"gpus": [], "ram_gb": 16}

CLOUDFLARE = "cloudflare-mcp"
CLOUDFLARE_SECRET = "CLOUDFLARE_API_TOKEN_READONLY"
WORKSPACE = "google-workspace-mcp"
WORKSPACE_SECRET = "GOOGLE_WORKSPACE_SA_KEY"
WORKSPACE_SITE = {"GOOGLE_WORKSPACE_MCP_USER": "auditor@example.com"}
READONLY_PLUGINS = (CLOUDFLARE, WORKSPACE)


def _render(plugins, site=None):
    source = Source.from_dict({"hardware": HARDWARE, "tier": "auto", "model": "auto",
                               "plugins": plugins, "site": site or {}})
    return render(source, CATALOG, REGISTRY)


def _fragment(rc) -> dict:
    return yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]


def _allowed_tools(plugin_id: str) -> tuple[str, ...]:
    return REGISTRY.get(plugin_id).mcp.allowed_tools


# --- opt-in ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("plugin_id", READONLY_PLUGINS)
def test_the_plugin_is_opt_in(plugin_id):
    assert REGISTRY.get(plugin_id).default is False


def test_plugins_auto_enables_neither_and_requires_neither_secret():
    rc = _render("auto", site={**WORKSPACE_SITE, "MEMORY_VAULT_PATH": "/srv/vault"})
    assert not {server["plugin_id"] for server in rc.mcp_servers} & set(READONLY_PLUGINS)
    assert not {"cloudflare", "google_workspace"} & set(_fragment(rc))
    assert not {CLOUDFLARE_SECRET, WORKSPACE_SECRET} & set(rc.required_secrets)
    assert "mcp-google-workspace" not in rc.compose_dict()["services"]


# --- the allowlist --------------------------------------------------------------------------------

# Cloudflare's direct tools are named `<group>_<method>` with the method in camelCase. A read is a
# `list...` or `get...` method (an HTTP GET upstream); `whoami` is the server's own identity read.
CLOUDFLARE_READ_METHOD = re.compile(r"^(list|get)([A-Z][A-Za-z0-9]*)?$")
CLOUDFLARE_NAMED_READS = {"whoami"}
# The Workspace server's tools are named `<verb>_<object>`.
WORKSPACE_READ_VERBS = ("search_", "get_", "list_", "check_")
# Tools that could be mistaken for reads. `execute` and `search` are Cloudflare's Code Mode pair:
# `execute` runs any API call the token permits. The three Workspace ones start an interactive
# sign-in or write the fetched file to the container's disk.
NEVER_ALLOWED = {"execute", "search", "start_google_auth", "get_gmail_attachment_content",
                 "get_drive_file_download_url"}


def _is_cloudflare_read(tool: str) -> bool:
    return tool in CLOUDFLARE_NAMED_READS or bool(CLOUDFLARE_READ_METHOD.match(tool.rsplit("_", 1)[-1]))


def _is_workspace_read(tool: str) -> bool:
    return tool.startswith(WORKSPACE_READ_VERBS)


@pytest.mark.parametrize("plugin_id", READONLY_PLUGINS)
def test_the_allowlist_is_not_empty(plugin_id):
    # LiteLLM reads an empty or absent `allowed_tools` as "no allowlist": every upstream tool,
    # writes included, would be exposed.
    assert _allowed_tools(plugin_id)


@pytest.mark.parametrize("plugin_id, is_read", [(CLOUDFLARE, _is_cloudflare_read), (WORKSPACE, _is_workspace_read)])
def test_the_allowlist_holds_reads_only(plugin_id, is_read):
    tools = _allowed_tools(plugin_id)
    assert len(set(tools)) == len(tools), "a tool is listed twice"
    assert not NEVER_ALLOWED & set(tools)
    not_a_read = sorted(tool for tool in tools if not is_read(tool))
    assert not not_a_read, f"{plugin_id} allows tools that are not named as reads: {not_a_read}"


@pytest.mark.parametrize("tool", [
    "dns_records_create", "dns_records_update", "dns_records_edit", "dns_records_delete",
    "dns_records_batch", "accounts_tokens_roll", "zeroTrust_access_users_activeSessions_revoke",
    "rulesets_rules_create", "zones_settings_edit", "execute", "search", "docs",
])
def test_the_cloudflare_rule_refuses_a_tool_that_is_not_a_read(tool):
    assert not _is_cloudflare_read(tool)


@pytest.mark.parametrize("tool", [
    "send_gmail_message", "draft_gmail_message", "modify_gmail_message_labels", "manage_gmail_filter",
    "create_drive_file", "update_drive_file", "manage_drive_access", "copy_drive_file",
    "start_google_auth",
])
def test_the_workspace_rule_refuses_a_tool_that_is_not_a_read(tool):
    assert not _is_workspace_read(tool)


# --- cloudflare-mcp: a hosted server ----------------------------------------------------------------

def test_cloudflare_renders_the_fragment_with_the_allowlist_and_the_upstream_auth():
    rc = _render([CLOUDFLARE])
    entry = _fragment(rc)["cloudflare"]
    assert entry == {
        "server_id": "cloudflare",
        "url": "https://mcp.cloudflare.com/mcp?codemode=false",
        "transport": "http",
        "description": REGISTRY.get(CLOUDFLARE).description,
        "timeout": 120,
        "available_on_public_internet": False,
        "mcp_info": {"server_name": "cloudflare"},
        "auth_type": "bearer_token",
        "auth_value": f"os.environ/{CLOUDFLARE_SECRET}",
        "allowed_tools": list(_allowed_tools(CLOUDFLARE)),
    }


def test_cloudflare_is_dialled_in_direct_tool_mode():
    # The default endpoint serves `execute` (any API call the token permits), which no allowlist
    # can make read-only. `codemode=false` serves one tool per API method instead.
    assert REGISTRY.get(CLOUDFLARE).mcp.url.endswith("?codemode=false")


def test_cloudflare_renders_no_container():
    rc = _render([CLOUDFLARE])
    assert [server["service"] for server in rc.mcp_servers] == [""]
    assert not [name for name in rc.compose_dict()["services"] if name.startswith("mcp-")]


def test_the_cloudflare_token_reaches_the_gateway_as_a_file_and_nothing_else():
    doc = _render([CLOUDFLARE]).compose_dict()
    readers = sorted(service for service, key in secret_files.secret_files_in(doc) if key == CLOUDFLARE_SECRET)
    assert readers == ["model-gateway"]
    env = doc["services"]["model-gateway"]["environment"]
    assert env[compose.MCP_AUTH_SECRET_NAMES_ENV] == CLOUDFLARE_SECRET
    assert env[f"{CLOUDFLARE_SECRET}_FILE"] == f"/run/secrets/{CLOUDFLARE_SECRET.lower()}"
    assert CLOUDFLARE_SECRET not in env          # the path only, never `${CLOUDFLARE_API_TOKEN_READONLY}`


def test_without_an_authed_server_the_gateway_names_no_upstream_credential():
    env = _render([]).compose_dict()["services"]["model-gateway"]["environment"]
    assert compose.MCP_AUTH_SECRET_NAMES_ENV not in env


@pytest.mark.parametrize("name", ["lower_case", "HAS SPACE", "A;B", "$(id)", "1STARTS_WITH_A_DIGIT"])
def test_an_auth_secret_that_is_not_a_variable_name_is_refused(name):
    # The name reaches the gateway entrypoint, which exports the variable of that name.
    with pytest.raises(ValueError, match="auth.secret"):
        McpSpec.from_dict({"url": "https://mcp.example.com/mcp", "transport": "http",
                           "auth": {"type": "bearer_token", "secret": name}}, plugin_id="ext")


# The gateway's own secrets: the store key of each, and the variable its entrypoint exports it as
# where that differs (LITELLM_DB_PASSWORD is exported as DATABASE_PASSWORD, the edge's OAuth client
# as GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET).
GATEWAY_RESERVED_SECRET_NAMES = (
    "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "LITELLM_DB_PASSWORD", "DATABASE_PASSWORD",
    "THROUGHPUT_RECORD_TOKEN", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY",
    "OAUTH2_PROXY_CLIENT_ID", "GOOGLE_CLIENT_ID", "OAUTH2_PROXY_CLIENT_SECRET", "GOOGLE_CLIENT_SECRET",
)


def _hosted_spec_with_auth_secret(name: str) -> McpSpec:
    return McpSpec.from_dict({"url": "https://mcp.example.com/mcp", "transport": "http",
                              "auth": {"type": "bearer_token", "secret": name}}, plugin_id="ext")


@pytest.mark.parametrize("name", GATEWAY_RESERVED_SECRET_NAMES)
def test_an_auth_secret_named_like_a_gateway_secret_is_refused(name):
    # The gateway would mount the same file twice, or export the upstream credential over its own
    # secret. The manifest is refused when it is loaded, in words that name the collision.
    with pytest.raises(ValueError, match=rf"auth\.secret {name} collides with a secret the model gateway reserves"):
        _hosted_spec_with_auth_secret(name)


def test_every_gateway_secret_name_is_reserved():
    assert compose.MODEL_GATEWAY_RESERVED_SECRET_NAMES == frozenset(GATEWAY_RESERVED_SECRET_NAMES)


def test_a_dedicated_auth_secret_name_is_accepted():
    assert _hosted_spec_with_auth_secret("SOME_UPSTREAM_TOKEN").auth_secret == "SOME_UPSTREAM_TOKEN"


# --- google-workspace-mcp: a container ----------------------------------------------------------------

def test_workspace_renders_the_fragment_with_the_allowlist():
    rc = _render([WORKSPACE], site=WORKSPACE_SITE)
    entry = _fragment(rc)["google_workspace"]
    assert entry == {
        "server_id": "google_workspace",
        "url": "http://mcp-google-workspace:8000/mcp",
        "transport": "http",
        "description": REGISTRY.get(WORKSPACE).description,
        "timeout": 60,
        "available_on_public_internet": False,
        "mcp_info": {"server_name": "google_workspace"},
        "allowed_tools": list(_allowed_tools(WORKSPACE)),
    }


def test_workspace_renders_a_pinned_read_only_container():
    service = _render([WORKSPACE], site=WORKSPACE_SITE).compose_dict()["services"]["mcp-google-workspace"]
    assert re.fullmatch(r"ghcr\.io/taylorwilsdon/google_workspace_mcp:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
                        service["image"])
    env = service["environment"]
    assert env["WORKSPACE_MCP_READ_ONLY"] == "true"
    assert env["WORKSPACE_MCP_TOOLS"] == "gmail,drive"
    assert env["USER_GOOGLE_EMAIL"].startswith("${GOOGLE_WORKSPACE_MCP_USER:?")
    # The key is a read-only file; the environment holds its path, never its value.
    assert env["GOOGLE_SERVICE_ACCOUNT_KEY_FILE"] == f"/run/secrets/{WORKSPACE_SECRET.lower()}"
    assert "GOOGLE_SERVICE_ACCOUNT_KEY_JSON" not in env and WORKSPACE_SECRET not in env
    assert any(volume.endswith(f":/run/secrets/{WORKSPACE_SECRET.lower()}:ro") for volume in service["volumes"])


def test_the_workspace_key_reaches_its_own_container_only():
    doc = _render([WORKSPACE], site=WORKSPACE_SITE).compose_dict()
    readers = sorted(service for service, key in secret_files.secret_files_in(doc) if key == WORKSPACE_SECRET)
    assert readers == ["mcp-google-workspace"]


def test_workspace_is_refused_without_the_account_it_reads_as():
    with pytest.raises(ValueError, match="GOOGLE_WORKSPACE_MCP_USER"):
        _render([WORKSPACE])


# --- a missing credential is refused ------------------------------------------------------------------

@pytest.mark.parametrize("plugin_id, secret, site", [
    (CLOUDFLARE, CLOUDFLARE_SECRET, {}),
    (WORKSPACE, WORKSPACE_SECRET, WORKSPACE_SITE),
])
def test_an_enabled_plugin_without_its_secret_is_refused_by_name(tmp_path, plugin_id, secret, site):
    rc = _render([plugin_id], site=site)
    assert secret in rc.required_secrets and secret not in rc.optional_secrets
    out = tmp_path / "out"
    out.mkdir()
    # Every other required secret has a value: the refusal is about this one.
    others = [key for key in rc.required_secrets if key != secret]
    (out / "secrets.env").write_text("".join(f"{key}=value\n" for key in others), encoding="utf-8")
    with pytest.raises(secret_store.MissingSecrets) as refusal:
        secret_store.materialize(secret_store.PlainStore(out / "secrets.env"),
                                 secret_store.SecretNeeds.from_render(rc), out)
    assert refusal.value.keys == [secret]
    assert secret in str(refusal.value)
    assert not (out / "secrets").exists()        # nothing was written


# --- the gateway entrypoint exports the upstream credential ---------------------------------------------

def test_the_gateway_entrypoint_exports_each_named_upstream_credential(tmp_path):
    sh = shutil.which("sh") or shutil.which("bash")
    if not sh:
        pytest.skip("POSIX sh not available on PATH")
    gateway_dir = ROOT / "services" / "model-gateway"
    script = (gateway_dir / "entrypoint.sh").read_text(encoding="utf-8")
    script = script.replace("/app/secret-env.sh", (gateway_dir / "secret-env.sh").resolve().as_posix())
    token_file = tmp_path / "token"
    token_file.write_text("file-value\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items()
           if key not in ("LITELLM_MASTER_KEY", CLOUDFLARE_SECRET)}
    env.update({"LITELLM_MASTER_KEY": "sk-" + "a" * 32,
                compose.MCP_AUTH_SECRET_NAMES_ENV: CLOUDFLARE_SECRET,
                f"{CLOUDFLARE_SECRET}_FILE": token_file.as_posix()})
    # With arguments the entrypoint execs them (the model-gateway-keys path), after the exports.
    result = subprocess.run([sh, "-s", "--", "printenv", CLOUDFLARE_SECRET], input=script, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "file-value"
