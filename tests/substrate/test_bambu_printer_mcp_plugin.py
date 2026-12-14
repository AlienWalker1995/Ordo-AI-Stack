"""The `bambu-printer-mcp` plugin: an opt-in MCP server that lets an agent control a 3D printer.

It heats and moves a physical machine, so these tests hold what the render controls: it is never
enabled unless the operator lists it, its access code is a file secret of its own container, the
container publishes no port and runs locked down, and the documented monitoring-only tool list
holds no tool that changes the printer. The server's own behaviour is tested in
tests/test_bambu_printer_client.py and tests/test_bambu_printer_tools.py.
"""
from __future__ import annotations

import ast
import re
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
SERVICE_DIR = ROOT / "services" / "bambu-printer-mcp"
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HARDWARE = {"gpus": [], "ram_gb": 16}

PLUGIN = "bambu-printer-mcp"
SERVICE = "mcp-bambu-printer"
SECRET = "BAMBU_ACCESS_CODE"
SITE = {"BAMBU_HOST": "192.0.2.10", "BAMBU_MODEL": "P1S", "DATA_PATH": "/srv/ordo/data"}


def _render(plugins, site=None):
    source = Source.from_dict({"hardware": HARDWARE, "tier": "auto", "model": "auto",
                               "plugins": plugins, "site": SITE if site is None else site})
    return render(source, CATALOG, REGISTRY)


def _service() -> dict:
    return _render([PLUGIN]).compose_dict()["services"][SERVICE]


def _tool_tuple(name: str) -> tuple[str, ...]:
    """A tool list from the server's source (its dependencies are not installed in this job)."""
    tree = ast.parse((SERVICE_DIR / "bambu_printer" / "tools.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == name:
            return tuple(ast.literal_eval(node.value))
    raise AssertionError(f"{name} is not defined in tools.py")


READ_ONLY_TOOLS = _tool_tuple("READ_ONLY_TOOLS")
MUTATING_TOOLS = _tool_tuple("MUTATING_TOOLS")


# --- opt-in ---------------------------------------------------------------------------------------

def test_the_plugin_is_opt_in():
    assert REGISTRY.get(PLUGIN).default is False


def test_plugins_auto_never_enables_it_and_never_requires_its_secret():
    rc = _render("auto", site={**SITE, "MEMORY_VAULT_PATH": "/srv/vault"})
    assert PLUGIN not in {server["plugin_id"] for server in rc.mcp_servers}
    assert "bambu_printer" not in yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]
    assert SECRET not in rc.required_secrets
    assert SERVICE not in rc.compose_dict()["services"]


# --- enabled: the gateway registration ----------------------------------------------------------------

def test_enabled_it_is_registered_with_the_gateway_like_every_mcp_server():
    rc = _render([PLUGIN])
    fragment = yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]
    assert fragment["bambu_printer"] == {
        "server_id": "bambu_printer",
        "url": "http://mcp-bambu-printer:9000/mcp",
        "transport": "http",
        "description": REGISTRY.get(PLUGIN).description,
        "timeout": 300,
        "available_on_public_internet": False,
        "mcp_info": {"server_name": "bambu_printer"},
    }


def test_the_image_is_built_from_the_repo_and_its_dependencies_are_pinned():
    assert REGISTRY.get(PLUGIN).mcp.image == "ordo/bambu-printer-mcp"
    requirements = [line for line in (SERVICE_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
    assert requirements
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+==[0-9][A-Za-z0-9.]*", line) for line in requirements), requirements
    dockerfile = (SERVICE_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python@sha256:[0-9a-f]{64}$", dockerfile, re.MULTILINE)


# --- the secret -------------------------------------------------------------------------------------

def test_the_access_code_is_a_file_of_its_own_container_and_nothing_else():
    doc = _render([PLUGIN]).compose_dict()
    readers = sorted(service for service, key in secret_files.secret_files_in(doc) if key == SECRET)
    assert readers == [SERVICE]
    service = doc["services"][SERVICE]
    env = service["environment"]
    assert env[f"{SECRET}_FILE"] == f"/run/secrets/{SECRET.lower()}"
    assert SECRET not in env                                # the path only, never `${BAMBU_ACCESS_CODE}`
    assert not [value for value in env.values() if SECRET in str(value) and not str(value).startswith("/run/")]
    assert any(volume.endswith(f":/run/secrets/{SECRET.lower()}:ro") for volume in service["volumes"])


def test_an_enabled_plugin_without_the_access_code_is_refused_by_name(tmp_path):
    rc = _render([PLUGIN])
    assert SECRET in rc.required_secrets and SECRET not in rc.optional_secrets
    out = tmp_path / "out"
    out.mkdir()
    others = [key for key in rc.required_secrets if key != SECRET]
    (out / "secrets.env").write_text("".join(f"{key}=value\n" for key in others), encoding="utf-8")
    with pytest.raises(secret_store.MissingSecrets) as refusal:
        secret_store.materialize(secret_store.PlainStore(out / "secrets.env"),
                                 secret_store.SecretNeeds.from_render(rc), out)
    assert refusal.value.keys == [SECRET]


# --- site keys --------------------------------------------------------------------------------------

@pytest.mark.parametrize("missing", ["BAMBU_HOST", "BAMBU_MODEL"])
def test_it_is_refused_without_the_printers_address_or_model(missing):
    with pytest.raises(ValueError, match=missing):
        _render([PLUGIN], site={key: value for key, value in SITE.items() if key != missing})


def test_the_site_keys_reach_the_container_and_the_optional_ones_default_to_unset():
    env = _service()["environment"]
    assert env["BAMBU_HOST"].startswith("${BAMBU_HOST:?")
    assert env["BAMBU_MODEL"].startswith("${BAMBU_MODEL:?")
    for optional in ("BAMBU_SERIAL", "BAMBU_CERT_SHA256", "BAMBU_MAX_NOZZLE_TEMP", "BAMBU_MAX_BED_TEMP",
                     "BAMBU_ALLOWED_TOOLS"):
        assert env[optional] == f"${{{optional}:-}}"


# --- networking and hardening -------------------------------------------------------------------------

def test_it_publishes_no_port():
    assert "ports" not in _service()


def test_it_joins_the_stack_network_to_reach_the_printer_on_the_lan():
    assert REGISTRY.get(PLUGIN).mcp.network == "stack"
    assert _service()["networks"] == ["ordo-mcp-net", "ordo-net"]


def test_the_container_is_locked_down():
    service = _service()
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "cap_add" not in service and "privileged" not in service
    assert service["security_opt"] == [compose.NO_NEW_PRIVILEGES]
    assert service["tmpfs"] == ["/tmp"]
    assert service["deploy"]["resources"]["limits"] == {"cpus": "1", "memory": "2g",
                                                        "pids": compose.MCP_HARDENED_PIDS_LIMIT}
    assert service["init"] is True and service["restart"] == "unless-stopped"


def test_the_image_runs_as_a_user_that_is_not_root():
    dockerfile = (SERVICE_DIR / "Dockerfile").read_text(encoding="utf-8")
    users = re.findall(r"^USER\s+(\S+)$", dockerfile, re.MULTILINE)
    assert users and users[-1] not in ("root", "0", "0:0")


def test_the_only_writable_paths_are_the_state_volume_and_a_tmpfs():
    volumes = [volume for volume in _service()["volumes"] if "/run/secrets/" not in volume]
    assert volumes == ["bambu-printer-state:/state",
                       "${DATA_PATH:?DATA_PATH must be set (non-empty)}/bambu-printer:/files:ro"]


def test_the_health_probe_asks_the_server_not_just_the_listener():
    # The default MCP probe passes on any HTTP answer. This one needs /healthz to answer 200, which
    # the server does only while its link thread runs and its state volume takes writes. A printer
    # that is off does not fail it: that is reported by the get_status tool.
    probe = _service()["healthcheck"]
    assert probe != compose.default_mcp_healthcheck(9000, "/mcp")
    assert "http://localhost:9000/healthz" in probe["test"][-1]
    assert "HTTPError" not in probe["test"][-1]
    server = (SERVICE_DIR / "server.py").read_text(encoding="utf-8")
    assert '"/healthz"' in server and "supervisor_alive()" in server and "503" in server


# --- the `hardened` manifest key ----------------------------------------------------------------------

def _spec(**mcp) -> McpSpec:
    return McpSpec.from_dict({"image": "ordo/x", "transport": "http", "port": 9000, **mcp}, plugin_id="x")


def test_an_mcp_server_is_not_hardened_unless_its_manifest_says_so():
    assert _spec().hardened is False
    assert _spec(hardened=True).hardened is True
    others = _render("auto", site={"MEMORY_VAULT_PATH": "/srv/vault"}).compose_dict()["services"]
    for name, service in others.items():
        if name.startswith("mcp-"):
            assert "read_only" not in service and "cap_drop" not in service, name


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_hardened_must_be_true_or_false(value):
    with pytest.raises(ValueError, match="hardened must be true or false"):
        _spec(hardened=value)


def test_a_hosted_server_has_no_container_to_harden():
    with pytest.raises(ValueError, match="no container"):
        McpSpec.from_dict({"url": "https://mcp.example.com/mcp", "transport": "http", "hardened": True},
                          plugin_id="x")


# --- the tool lists -----------------------------------------------------------------------------------

def _documented_allowlists() -> list[set[str]]:
    readme = (SERVICE_DIR / "README.md").read_text(encoding="utf-8")
    return [set(value.split(",")) for value in re.findall(r"BAMBU_ALLOWED_TOOLS: ([a-z_,]+)", readme)]


def test_the_documented_monitoring_allowlist_holds_no_mutating_tool():
    monitoring, without_gcode = _documented_allowlists()
    assert monitoring == set(READ_ONLY_TOOLS)
    assert not monitoring & set(MUTATING_TOOLS)
    # A read is named get_ or list_; nothing that uploads, starts, sets, moves or sends is.
    assert all(tool.startswith(("get_", "list_")) for tool in monitoring)
    assert not [tool for tool in MUTATING_TOOLS if tool.startswith(("get_", "list_"))]


def test_the_documented_allowlist_without_raw_gcode_leaves_out_exactly_that_tool():
    _, without_gcode = _documented_allowlists()
    assert without_gcode == (set(READ_ONLY_TOOLS) | set(MUTATING_TOOLS)) - {"send_gcode"}


def test_the_manifest_lists_every_tool_and_the_readme_names_each():
    assert set(REGISTRY.get(PLUGIN).mcp.tools) == set(READ_ONLY_TOOLS) | set(MUTATING_TOOLS)
    readme = (SERVICE_DIR / "README.md").read_text(encoding="utf-8")
    assert not [tool for tool in READ_ONLY_TOOLS + MUTATING_TOOLS if f"`{tool}`" not in readme]
