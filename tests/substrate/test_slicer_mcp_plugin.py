"""The `slicer-mcp` plugin: an opt-in MCP server that slices 3D models with a pinned slicer.

These tests hold what the render controls: the plugin is never enabled unless the operator lists
it, it needs no secret, and it is rendered like every other MCP server (the internal MCP network,
the default health probe, no manifest key or render path of its own), with one writable mount, the
files folder it shares with the printer plugin. The server's
own behaviour is tested in tests/test_slicer_mcp_*.py.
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
SERVICE_DIR = ROOT / "services" / "slicer-mcp"
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HARDWARE = {"gpus": [], "ram_gb": 16}

PLUGIN = "slicer-mcp"
SERVICE = "mcp-slicer"
SITE = {"DATA_PATH": "/srv/ordo/data"}


def _render(plugins, site=None):
    source = Source.from_dict({"hardware": HARDWARE, "tier": "auto", "model": "auto",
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
    assert "slicer" not in yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]
    assert SERVICE not in rc.compose_dict()["services"]


def test_it_needs_no_secret_and_no_site_key():
    without = _render([])
    enabled = _render([PLUGIN])
    assert enabled.required_secrets == without.required_secrets
    assert enabled.optional_secrets == without.optional_secrets
    assert "environment" not in _service()
    assert not [volume for volume in _service()["volumes"] if "/run/secrets/" in volume]


# --- enabled: the gateway registration ----------------------------------------------------------------

def test_enabled_it_is_registered_with_the_gateway_like_every_mcp_server():
    rc = _render([PLUGIN])
    fragment = yaml.safe_load(render_litellm_mcp_fragment(rc.mcp_servers))["mcp_servers"]
    assert fragment["slicer"] == {
        "server_id": "slicer",
        "url": "http://mcp-slicer:9000/mcp",
        "transport": "http",
        "description": REGISTRY.get(PLUGIN).description,
        # Longer than the server's own 600 second ceiling on one slice, so the server's error
        # (not a gateway timeout) is what the agent reads.
        "timeout": 900,
        "available_on_public_internet": False,
        "mcp_info": {"server_name": "slicer"},
    }


def test_the_gateway_waits_longer_than_the_server_lets_a_whole_call_run():
    # One call (waiting for the slicer and every slicer run included) ends inside the gateway's
    # timeout, so the gateway never gives up on a call the server is still working on.
    config = (SERVICE_DIR / "slicer_mcp" / "config.py").read_text(encoding="utf-8")
    slice_ceiling = int(re.search(r'"SLICER_TIMEOUT_SECONDS", (\d+)\)', config).group(1))
    call_budget = int(re.search(r'"SLICER_CALL_SECONDS", (\d+)\)', config).group(1))
    assert slice_ceiling <= call_budget < REGISTRY.get(PLUGIN).mcp.timeout


# --- the image: pinned ------------------------------------------------------------------------------

def test_the_image_is_built_from_the_repo_and_everything_in_it_is_pinned():
    assert REGISTRY.get(PLUGIN).mcp.image == "ordo/slicer-mcp"
    requirements = [line for line in (SERVICE_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.startswith("#")]
    assert requirements
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+==[0-9][A-Za-z0-9.]*", line) for line in requirements), requirements
    bases = re.findall(r"^FROM (\S+)", _dockerfile(), re.MULTILINE)
    assert bases and all(re.fullmatch(r"ubuntu@sha256:[0-9a-f]{64}", base) for base in bases), bases


def test_the_slicer_is_pinned_by_release_and_checked_against_its_checksum():
    dockerfile = _dockerfile()
    version = re.search(r"^ARG BAMBU_STUDIO_VERSION=(v[0-9.]+)$", dockerfile, re.MULTILINE).group(1)
    asset = re.search(r"^ARG BAMBU_STUDIO_ASSET=(\S+)$", dockerfile, re.MULTILINE).group(1)
    assert version in asset                                          # one release, named twice
    assert re.search(r"^ARG BAMBU_STUDIO_SHA256=[0-9a-f]{64}$", dockerfile, re.MULTILINE)
    assert "releases/download/${BAMBU_STUDIO_VERSION}/${BAMBU_STUDIO_ASSET}" in dockerfile
    assert "releases/latest" not in dockerfile
    # The download is used only after the checksum matched: the check sits between the two.
    download = dockerfile.index("curl -fsSL -o /tmp/bambu-studio.AppImage")
    check = dockerfile.index('echo "${BAMBU_STUDIO_SHA256}  /tmp/bambu-studio.AppImage" | sha256sum -c -')
    assert download < check < dockerfile.index("--appimage-extract")


def test_the_build_checks_the_shipped_presets_as_the_run_time_user():
    dockerfile = _dockerfile()
    assert dockerfile.index("USER 1000:1000") < dockerfile.index("RUN python -m slicer_mcp.selfcheck")


# --- rendered like every other MCP server -------------------------------------------------------------

def test_it_is_on_the_internal_mcp_network_like_the_other_mcp_servers():
    # `ordo-mcp-net` is `internal: true`: no route to the stack, the LAN or the internet.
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


def test_the_image_runs_as_the_stacks_data_user_not_root():
    users = re.findall(r"^USER\s+(\S+)$", _dockerfile(), re.MULTILINE)
    assert users == ["1000:1000"]


def test_its_one_mount_is_the_shared_files_folder():
    service = _service()
    assert service["volumes"] == ["${DATA_PATH:?DATA_PATH must be set (non-empty)}/bambu-printer:/files"]
    config = (SERVICE_DIR / "slicer_mcp" / "config.py").read_text(encoding="utf-8")
    assert '"SLICER_FILES_DIR", "/files"' in config


def test_it_uses_the_default_mcp_health_probe():
    assert REGISTRY.get(PLUGIN).mcp.healthcheck == {}
    assert _service()["healthcheck"] == compose.default_mcp_healthcheck(9000, "/mcp")


# --- the tool list ------------------------------------------------------------------------------------

def _tool_names() -> tuple[str, ...]:
    """The server's tool list, from its source (its dependencies are not installed in this job)."""
    tree = ast.parse((SERVICE_DIR / "slicer_mcp" / "tools.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == "TOOL_NAMES":
            return tuple(ast.literal_eval(node.value))
    raise AssertionError("TOOL_NAMES is not defined in tools.py")


def test_the_manifest_lists_every_tool_and_the_readme_names_each():
    assert REGISTRY.get(PLUGIN).mcp.tools == _tool_names()
    readme = (SERVICE_DIR / "README.md").read_text(encoding="utf-8")
    assert not [tool for tool in _tool_names() if f"`{tool}`" not in readme]


# --- the handoff to the printer plugin ----------------------------------------------------------------

def test_a_sliced_file_carries_a_name_the_printer_plugin_accepts():
    # `bambu-printer-mcp`'s upload_file takes a name of these characters ending .3mf or .gcode.
    # The slicer writes only names that match, at the top of the folder that plugin reads.
    files = (SERVICE_DIR / "slicer_mcp" / "files.py").read_text(encoding="utf-8")
    assert r"[A-Za-z0-9][A-Za-z0-9._ ()+-]{0,119}" in files
    assert '".gcode.3mf"' in files
