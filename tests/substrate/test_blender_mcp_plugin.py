"""The `blender-mcp` plugin: an opt-in MCP server that runs headless Blender, including Python an
agent wrote. That tool is arbitrary code execution in the container.

These tests hold what the render controls: the plugin is never enabled unless the operator lists
it, it holds no secret, gets no GPU, and is rendered like every other MCP server (the internal MCP
network with no route out, the default health probe, no manifest key or render path of its own),
with one writable mount, the shared files folder. The server's own behaviour is tested
in tests/test_blender_mcp_tools.py.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

from ordo.render import compose
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render, render_litellm_mcp_fragment
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = ROOT / "services" / "blender-mcp"
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HARDWARE = {"gpus": [], "ram_gb": 16}
GPU_HARDWARE = {"gpus": [{"name": "RTX 5090", "vram_gb": 32.0, "uuid": "GPU-primary", "compute_cap": "12.0"}],
                "ram_gb": 64}

PLUGIN = "blender-mcp"
SERVICE = "mcp-blender"
SITE = {"DATA_PATH": "/srv/ordo/data"}


def _render(plugins, site=None, hardware=None):
    source = Source.from_dict({"hardware": hardware or HARDWARE, "tier": "auto", "model": "auto",
                               "plugins": plugins, "site": SITE if site is None else site})
    return render(source, CATALOG, REGISTRY)


def _service() -> dict:
    return _render([PLUGIN]).compose_dict()["services"][SERVICE]


def _dockerfile() -> str:
    return (SERVICE_DIR / "Dockerfile").read_text(encoding="utf-8")


# --- opt-in ---------------------------------------------------------------------------------------

def test_the_plugin_is_opt_in():
    assert REGISTRY.get(PLUGIN).default is False


def test_plugins_auto_never_enables_it():
    rc = _render("auto", site={**SITE, "MEMORY_VAULT_PATH": "/srv/vault"})
    assert PLUGIN not in {server["plugin_id"] for server in rc.mcp_servers}
    assert "blender" not in yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]
    assert SERVICE not in rc.compose_dict()["services"]


def test_it_holds_no_secret_and_takes_no_environment():
    # Code an agent wrote runs in this container: there must be nothing in it worth reading.
    without = _render([])
    enabled = _render([PLUGIN])
    assert enabled.required_secrets == without.required_secrets
    assert enabled.optional_secrets == without.optional_secrets
    service = _service()
    assert "environment" not in service and "env_file" not in service
    assert not [volume for volume in service["volumes"] if "/run/secrets/" in volume]


# --- enabled: the gateway registration ----------------------------------------------------------------

def test_enabled_it_is_registered_with_the_gateway_like_every_mcp_server():
    rc = _render([PLUGIN])
    fragment = yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]
    assert fragment["blender"] == {
        "server_id": "blender",
        "url": "http://mcp-blender:9000/mcp",
        "transport": "http",
        "description": REGISTRY.get(PLUGIN).description,
        "timeout": 900,
        "available_on_public_internet": False,
        "mcp_info": {"server_name": "blender"},
    }


def test_the_gateway_waits_longer_than_the_server_lets_a_whole_call_run():
    # One call (waiting for Blender and the Blender run included) ends inside the gateway's timeout,
    # so the server's own error (not a gateway timeout) is what the agent reads.
    config = (SERVICE_DIR / "blender_mcp" / "config.py").read_text(encoding="utf-8")
    ceilings = [int(re.search(rf'"{name}", (\d+)\)', config).group(1))
                for name in ("BLENDER_MAX_SCRIPT_SECONDS", "BLENDER_TOOL_SECONDS")]
    call_budget = int(re.search(r'"BLENDER_CALL_SECONDS", (\d+)\)', config).group(1))
    assert max(ceilings) <= call_budget < REGISTRY.get(PLUGIN).mcp.timeout


# --- the image: pinned ------------------------------------------------------------------------------

def test_the_image_is_built_from_the_repo_and_everything_in_it_is_pinned():
    assert REGISTRY.get(PLUGIN).mcp.image == "ordo/blender-mcp"
    requirements = [line for line in (SERVICE_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
    assert requirements
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+==[0-9][A-Za-z0-9.]*", line) for line in requirements), requirements
    bases = re.findall(r"^FROM (\S+)", _dockerfile(), re.MULTILINE)
    assert bases and all(re.fullmatch(r"ubuntu@sha256:[0-9a-f]{64}", base) for base in bases), bases


def test_blender_and_the_3mf_addon_are_pinned_by_version_and_checked_against_their_checksums():
    dockerfile = _dockerfile()
    version = re.search(r"^ARG BLENDER_VERSION=(\d+\.\d+\.\d+)$", dockerfile, re.MULTILINE).group(1)
    series = re.search(r"^ARG BLENDER_SERIES=(\d+\.\d+)$", dockerfile, re.MULTILINE).group(1)
    assert version.startswith(f"{series}.")
    assert re.search(r"^ARG THREEMF_VERSION=\d+\.\d+\.\d+$", dockerfile, re.MULTILINE)
    for name in ("BLENDER_SHA256", "THREEMF_SHA256"):
        assert re.search(rf"^ARG {name}=[0-9a-f]{{64}}$", dockerfile, re.MULTILINE), name
    assert "Blender${BLENDER_SERIES}/blender-${BLENDER_VERSION}-linux-x64.tar.xz" in dockerfile
    # Each download is used only after its checksum matched: the check sits before the unpack and
    # before the add-on is installed.
    assert (dockerfile.index('echo "${BLENDER_SHA256}  /tmp/blender.tar.xz" | sha256sum -c -')
            < dockerfile.index("tar -xJf /tmp/blender.tar.xz"))
    assert (dockerfile.index('echo "${THREEMF_SHA256}  /opt/threemf-io.zip" | sha256sum -c -')
            < dockerfile.index("extension install-file"))
    assert "daily" not in dockerfile and "latest" not in dockerfile


def test_the_build_checks_every_tool_against_the_pinned_blender_as_the_run_time_user():
    dockerfile = _dockerfile()
    assert dockerfile.index("USER 1000:1000") < dockerfile.index("RUN python -m blender_mcp.selfcheck")


# --- rendered like every other MCP server -------------------------------------------------------------

def test_it_is_on_the_internal_mcp_network_like_the_other_mcp_servers():
    # `ordo-mcp-net` is `internal: true`: no route to the stack, the LAN or the internet. The other
    # MCP servers are on it too, which SECURITY.md states as a residual risk of `run_script`.
    assert REGISTRY.get(PLUGIN).mcp.network == "internal"
    doc = _render([PLUGIN, "memory-vault"], site={**SITE, "MEMORY_VAULT_PATH": "/srv/vault"}).compose_dict()
    assert doc["services"][SERVICE]["networks"] == ["ordo-mcp-net"]
    assert doc["services"][SERVICE]["networks"] == doc["services"]["mcp-memory-vault"]["networks"]
    assert doc["networks"]["ordo-mcp-net"]["internal"] is True


def test_it_publishes_no_port():
    assert "ports" not in _service()


def test_the_container_gets_what_every_mcp_server_gets_and_nothing_more():
    service = _service()
    assert service["security_opt"] == [compose.NO_NEW_PRIVILEGES]
    assert service["deploy"]["resources"]["limits"] == {"cpus": "1", "memory": "2g"}
    assert service["init"] is True and service["restart"] == "unless-stopped"
    for key in ("read_only", "tmpfs", "cap_drop", "cap_add", "privileged"):
        assert key not in service, key


def test_it_gets_no_gpu_and_no_device_even_on_a_gpu_host():
    service = _render([PLUGIN], hardware=GPU_HARDWARE).compose_dict()["services"][SERVICE]
    assert "reservations" not in service["deploy"]["resources"]
    assert not {"devices", "runtime", "gpus", "device_cgroup_rules"} & set(service)


def test_the_image_runs_as_the_stacks_data_user_not_root():
    assert re.findall(r"^USER\s+(\S+)$", _dockerfile(), re.MULTILINE) == ["1000:1000"]


def test_its_one_mount_is_the_shared_files_folder():
    service = _service()
    assert service["volumes"] == ["${DATA_PATH:?DATA_PATH must be set (non-empty)}/bambu-printer:/files"]
    config = (SERVICE_DIR / "blender_mcp" / "config.py").read_text(encoding="utf-8")
    assert '"BLENDER_FILES_DIR", "/files"' in config


def test_it_uses_the_default_mcp_health_probe():
    assert REGISTRY.get(PLUGIN).mcp.healthcheck == {}
    assert _service()["healthcheck"] == compose.default_mcp_healthcheck(9000, "/mcp")


# --- the tool list and the security statement ---------------------------------------------------------

def _tool_names() -> tuple[str, ...]:
    """The server's tool list, from its source (its dependencies are not installed in this job)."""
    tree = ast.parse((SERVICE_DIR / "blender_mcp" / "tools.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == "TOOL_NAMES":
            return tuple(ast.literal_eval(node.value))
    raise AssertionError("TOOL_NAMES is not defined in tools.py")


def test_the_manifest_lists_every_tool_and_the_readme_names_each():
    assert REGISTRY.get(PLUGIN).mcp.tools == _tool_names()
    readme = (SERVICE_DIR / "README.md").read_text(encoding="utf-8")
    assert not [tool for tool in _tool_names() if f"`{tool}`" not in readme]


def test_the_security_policy_says_that_running_a_script_is_arbitrary_code_execution():
    security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    entry = next(line for line in security.splitlines() if "`blender-mcp`" in line)
    assert "arbitrary code execution" in entry and "`run_script`" in entry
    assert "arbitrary code execution" in (SERVICE_DIR / "README.md").read_text(encoding="utf-8")
