"""Rendered compose is isolated + correct so it can run without colliding with other projects."""
import json
import re
from pathlib import Path

import yaml

from ordo.render import compose
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.llamacpp_backend import CPU, CUDA
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
SECRETS_DIR = "${BASE_PATH:?BASE_PATH must be set (non-empty)}/out/secrets"
# The site keys the edge and memory-vault plugins require (`requires.site`), so they render.
REQUIRED_SITE = {"CADDY_BIND": "127.0.0.1", "CADDY_TAILNET_HOSTNAME": "host.example.ts.net",
                 "CADDY_TAILNET_DOMAIN": "example.ts.net", "SSO_ALLOWED_EMAILS": "me@example.com", "MEMORY_VAULT_PATH": "/srv/vault",
                 "IMMICH_UPLOAD_LOCATION": "/srv/immich", "GOOGLE_WORKSPACE_MCP_USER": "auditor@example.com",
                 "BAMBU_HOST": "192.0.2.10", "BAMBU_MODEL": "P1S"}


def test_core_services_present():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=["media", "voice"])
    for s in compose.core_services() + ["agent"]:
        assert s in c["services"]


def test_isolated_no_port_clashes():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    assert c["name"] == "ordo"
    assert "ordo-net" in c["networks"]
    for name, svc in c["services"].items():
        assert "ports" not in svc, f"{name} publishes a host port (would clash)"
        assert "container_name" not in svc, f"{name} pins a name (would clash)"
        nets = svc["networks"]
        assert set(nets) <= {"ordo-net", "ordo-mcp-net"}, f"{name} joins an unknown network {nets}"
        assert nets[0] == "ordo-net" or name.startswith("mcp-"), f"{name} must sit on ordo-net first"


def test_agent_mac_address_is_omitted_unless_set():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    assert c["services"]["agent"]["networks"] == ["ordo-net"]


def test_agent_mac_address_is_pinned_on_the_stack_network():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[],
                               agent_mac_address="02:00:00:00:00:01")
    assert c["services"]["agent"]["networks"] == {"ordo-net": {"mac_address": "02:00:00:00:00:01"}}
    others = {name: svc["networks"] for name, svc in c["services"].items() if name != "agent"}
    assert all(isinstance(nets, list) for nets in others.values())


def test_gpu_reservation_gated_by_hardware():
    with_gpu = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    assert "deploy" in with_gpu["services"]["inference-engine-gpu"]
    no_gpu = compose.render_compose(nvidia_gpu=False, llamacpp_backend=CPU, compose_profiles=[])
    assert "deploy" not in no_gpu["services"]["inference-engine-gpu"]


def test_plugin_services_behind_profiles():
    # data-driven: render() resolves the enabled plugins → compose builds their services.
    # On a single 32GB GPU, comfyui is enabled (media) and behind its profile; voice is off.
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    c = render(src, CATALOG, REGISTRY).compose_dict()
    assert c["services"]["comfyui"]["profiles"] == ["media"]
    assert "stt" not in c["services"] and "tts" not in c["services"]  # voice needs a 2nd GPU
    # no plugins requested → only core + agent, no plugin services
    c2 = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    assert "comfyui" not in c2["services"]


def test_inference_engine_gpu_emits_metrics():
    # render always emits --metrics so the monitoring plugin's prometheus can scrape :8080
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    assert c["services"]["inference-engine-gpu"]["command"] == ["--metrics"]


def test_monitoring_named_volumes_declared():
    # prometheus-data / grafana-data are named volumes → must appear at the top level
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["monitoring"]})
    c = render(src, CATALOG, REGISTRY).compose_dict()
    assert c["services"]["grafana"]["profiles"] == ["monitoring"]
    assert "prometheus-data" in c["volumes"] and "grafana-data" in c["volumes"]
    # gpu-exporter keeps the driver-581.80 field-pin command
    assert any("query-field-names" in a for a in c["services"]["gpu-exporter"]["command"])


def test_ops_controller_has_scoped_socket():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    ops = c["services"]["ops-controller"]
    assert "/var/run/docker.sock:/var/run/docker.sock" in ops["volumes"]  # drives the broker
    # but it's launched scoped to the project — the guard can't reach ordo-ai-stack-*
    assert "--project" in ops["command"] and "ordo" in ops["command"]


def test_ops_controller_gets_the_hugging_face_token_as_a_file():
    """/models/download runs in ops-controller (the RW mount of the ComfyUI model store), so the
    gated-repo token is delivered to it the way its bearer tokens are: a read-only file, never a
    value in the container environment."""
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    ops = c["services"]["ops-controller"]
    assert ops["environment"]["HF_TOKEN_FILE"] == "/run/secrets/hf_token"
    assert "HF_TOKEN" not in ops["environment"]
    assert any(v.endswith(":/run/secrets/hf_token:ro") for v in ops["volumes"])


def test_ops_controller_has_utility_gpu_visibility():
    # The scheduler REPLACES V1's reactive guardian; its whole job is VRAM-fit co-run admission.
    # It detects VRAM by shelling to nvidia-smi INSIDE its container — which the NVIDIA toolkit
    # only injects when the service reserves a GPU with the `utility` capability. Without it the
    # scheduler sees CPU-only (total_vram=0) and drops every GPU plugin. V1's ops-controller has
    # caps=[[utility]]; guard that V2 renders the same read-only visibility.
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    ops = c["services"]["ops-controller"]
    devs = ops["deploy"]["resources"]["reservations"]["devices"]
    assert any(d.get("capabilities") == ["utility"] for d in devs), \
        "ops-controller must reserve a GPU with the `utility` cap so nvidia-smi works for the scheduler"


def test_plain_gpu_service_reserves_gpu_capability():
    # A regular compute GPU service (gpu=True) must reserve the `gpu` capability — the utility
    # refactor must NOT change that (inference-engine-gpu/plugins get compute, not read-only visibility).
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    devs = c["services"]["inference-engine-gpu"]["deploy"]["resources"]["reservations"]["devices"]
    assert any(d.get("capabilities") == ["gpu"] for d in devs), \
        "a plain gpu:true service must reserve the compute `gpu` capability, not `utility`"


def test_ops_controller_reserves_a_utility_gpu(tmp_path):
    """The control plane enumerates GPUs by shelling to nvidia-smi, which the NVIDIA runtime only
    injects when the service reserves a GPU with the `utility` capability. Without it the VRAM-fit
    admission sees a CPU-only host, drops every GPU plugin as 'not available', and the dashboard's
    GPU widgets report "No GPUs returned from registry". `count: all` so it reads BOTH cards, and
    `utility` rather than `gpu` so no compute is reserved."""
    from ordo.render.dashboards import DashboardRegistry
    dashboards = DashboardRegistry.load(ROOT / "services")
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    c = render(src, CATALOG, REGISTRY, dashboards=dashboards).compose_dict()
    devs = c["services"]["ops-controller"]["deploy"]["resources"]["reservations"]["devices"]
    assert any(d.get("capabilities") == ["utility"] and d.get("count") == "all" for d in devs)


def test_the_shipped_dashboard_reserves_no_gpu(tmp_path):
    """Its GPU widgets read ops-controller `GET /gpus` (ordo/render/gpu_live.py); it probes no GPU."""
    from ordo.render.dashboards import DashboardRegistry
    dashboards = DashboardRegistry.load(ROOT / "services")
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    c = render(src, CATALOG, REGISTRY, dashboards=dashboards).compose_dict()
    assert "deploy" not in c["services"]["dashboard"]


def test_a_service_catalog_change_recreates_the_dashboard(tmp_path):
    """The dashboard reads out/services-catalog.json once, at start, through a bind compose does not
    hash. Its rendered definition carries the digest of what the render writes there, so a changed
    card list changes its config and `ordo apply` recreates it (on 2026-10-15 it kept probing the
    retired Kokoro TTS on :8880 for a day after the catalog had moved to Chatterbox on :8004)."""
    from ordo.render.dashboards import DashboardRegistry
    dashboards = DashboardRegistry.load(ROOT / "services")
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    rc = render(src, CATALOG, REGISTRY, dashboards=dashboards)
    rc.write(tmp_path)
    written = {"services-catalog.json": (tmp_path / "services-catalog.json").read_text(encoding="utf-8")}
    label = rc.compose_dict()["services"]["dashboard"]["labels"][compose.RENDERED_CONFIG_LABEL]
    assert label == compose.rendered_config_digest(written)


def test_a_dashboard_manifest_can_still_declare_gpu_visibility():
    """The generic `gpu_capabilities` mechanism outlives the shipped dashboard's use of it: a
    dashboard that declares a capability gets it on NVIDIA hosts, and nothing on a CPU-only host."""
    dashboard = {"id": "gpu-dash", "gpu_capabilities": ["utility"]}
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[],
                               dashboard=dashboard)
    devs = c["services"]["dashboard"]["deploy"]["resources"]["reservations"]["devices"]
    assert any(d.get("capabilities") == ["utility"] and d.get("count") == "all" for d in devs)
    c = compose.render_compose(nvidia_gpu=False, llamacpp_backend=CPU, compose_profiles=[],
                               dashboard=dashboard)
    assert "deploy" not in c["services"]["dashboard"]


def _reserved_device_services(c: dict) -> list[str]:
    return [name for name, svc in c["services"].items()
            if svc.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices")]


def test_a_cpu_only_render_reserves_no_devices():
    """A host with no NVIDIA GPU has no NVIDIA container runtime, and compose refuses to create a
    service that requests an `nvidia` device there. ops-controller and dashboard used to reserve
    the `utility` capability unconditionally, and the agent depends on both, so the whole stack
    was dead on CPU-only, Mac, AMD and arm64 hosts. Every plugin is requested so the check covers
    each service the registry can render (gpu-exporter included)."""
    from ordo.render.dashboards import DashboardRegistry
    dashboards = DashboardRegistry.load(ROOT / "services")
    every_plugin = [p.id for p in REGISTRY.plugins]
    for plugins in ("auto", every_plugin):
        src = Source.from_dict({"hardware": {"gpus": [], "ram_gb": 64},
                                "model": "auto", "plugins": plugins, "site": REQUIRED_SITE})
        c = render(src, CATALOG, REGISTRY, dashboards=dashboards).compose_dict()
        assert _reserved_device_services(c) == [], plugins


def test_an_nvidia_render_keeps_the_control_plane_utility_reservations():
    """The CPU-only gate must not cost an NVIDIA host its read-only GPU visibility."""
    from ordo.render.dashboards import DashboardRegistry
    dashboards = DashboardRegistry.load(ROOT / "services")
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    c = render(src, CATALOG, REGISTRY, dashboards=dashboards).compose_dict()
    reserved = _reserved_device_services(c)
    assert {"ops-controller", "inference-engine-gpu"} <= set(reserved)
    assert "dashboard" not in reserved
    assert c["services"]["ops-controller"]["environment"]["NVIDIA_DRIVER_CAPABILITIES"] == "utility"


def test_agent_swappable():
    """The agent is pluggable: any id renders as <project>/agent-<id>.

    Uses a deliberately fictional id. The previous fixture named a real (now dead)
    agent, which read as if that one were special-cased — an arbitrary name proves
    the convention is generic, which is the actual contract under test.
    """
    c = compose.render_compose(nvidia_gpu=False, llamacpp_backend=CPU, compose_profiles=[], agent="someagent")
    assert "agent-someagent" in c["services"]["agent"]["image"]


def test_inference_engine_gpu_image_defaults_to_the_backend_build():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    assert c["services"]["inference-engine-gpu"]["image"] == CUDA.image
    c = compose.render_compose(nvidia_gpu=False, llamacpp_backend=CPU, compose_profiles=[])
    assert c["services"]["inference-engine-gpu"]["image"] == CPU.image


def test_inference_engine_gpu_image_override():
    patched = "ordo/llamacpp-patched:0123456789ab"
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], inference_engine_gpu_image=patched)
    assert c["services"]["inference-engine-gpu"]["image"] == patched


def test_render_writes_runnable_compose(tmp_path):
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    render(src, CATALOG, REGISTRY).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert "inference-engine-gpu" in c["services"] and "agent" in c["services"]
    assert c["services"]["comfyui"]["profiles"] == ["media"]   # media enabled on 5090
    assert "deploy" in c["services"]["inference-engine-gpu"]               # GPU reserved


def test_backend_image_flows_from_catalog_to_compose_and_env(tmp_path):
    # the 5090 best-fits an ultra Qwen3.8, whose catalog entry pins the patched sm_120 build
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32, "compute_cap": "12.0"}], "ram_gb": 128},
                            "model": "auto", "plugins": "auto"})
    rc = render(src, CATALOG, REGISTRY)
    assert rc.model.backend_image == "ordo/llamacpp-patched"
    assert rc.env["LLAMACPP_IMAGE"] == rc.model.backend_image
    rc.write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    # first-party: render pins the tag `ordo build` recorded (`current` before the first build)
    assert c["services"]["inference-engine-gpu"]["image"] == rc.model.backend_image + ":current"


def _dual_gpu_src(plugins="auto"):
    # a machine matching the operator's box: 5090 primary + 1070 secondary, each with a real uuid.
    return Source.from_dict({"hardware": {"gpus": [
        {"name": "RTX 5090", "vram_gb": 32, "uuid": "GPU-PRIMARY-uuid"},
        {"name": "GTX 1070", "vram_gb": 8, "uuid": "GPU-SECONDARY-uuid"}],
        "ram_gb": 128}, "model": "auto", "plugins": plugins, "site": REQUIRED_SITE})


# ── Defect class: PRIMARY GPU pin (compute services must be pinned to the primary card by uuid, not
#    `count: all`, or on a dual-GPU WSL2 box they leak onto the 1070 — a live-only failure). ──
def test_inference_engine_gpu_pinned_to_primary_gpu_uuid():
    c = render(_dual_gpu_src(plugins=[]), CATALOG, REGISTRY).compose_dict()
    lc = c["services"]["inference-engine-gpu"]
    devs = lc["deploy"]["resources"]["reservations"]["devices"][0]
    assert devs["device_ids"] == ["GPU-PRIMARY-uuid"]        # pinned by uuid, not count:all
    assert lc["environment"]["CUDA_VISIBLE_DEVICES"] == "GPU-PRIMARY-uuid"   # the WSL2-honored layer
    assert lc["environment"]["NVIDIA_VISIBLE_DEVICES"] == "GPU-PRIMARY-uuid"


def test_comfyui_pinned_to_primary_gpu_uuid_and_the_embedder_reserves_no_gpu():
    c = render(_dual_gpu_src(plugins=["comfyui", "rag"]), CATALOG, REGISTRY).compose_dict()
    comfy = c["services"]["comfyui"]
    assert comfy["deploy"]["resources"]["reservations"]["devices"][0]["device_ids"] == ["GPU-PRIMARY-uuid"]
    assert comfy["environment"]["CUDA_VISIBLE_DEVICES"] == "GPU-PRIMARY-uuid"
    # inference-engine-embed runs the CPU build: a GPU reservation would only claim a card it never uses.
    embed = c["services"]["inference-engine-embed"]
    assert "devices" not in ((embed.get("deploy") or {}).get("resources") or {}).get("reservations", {})
    assert "CUDA_VISIBLE_DEVICES" not in (embed.get("environment") or {})


def test_voice_pinned_to_secondary_gpu_uuid():
    c = render(_dual_gpu_src(plugins=["voice"]), CATALOG, REGISTRY).compose_dict()
    for name in ("stt", "tts"):
        svc = c["services"][name]
        assert svc["deploy"]["resources"]["reservations"]["devices"][0]["device_ids"] == \
            ["GPU-SECONDARY-uuid"], f"{name} not pinned to secondary (1070) uuid"
        assert svc["environment"]["CUDA_VISIBLE_DEVICES"] == "GPU-SECONDARY-uuid"


def test_gpu_pin_falls_back_when_no_uuid():
    # a single mock GPU with no uuid (CI) must still render a valid reservation, not crash.
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["comfyui"]})
    c = render(src, CATALOG, REGISTRY).compose_dict()
    assert "deploy" in c["services"]["comfyui"]  # falls back to the all-GPU reservation shape


# ── Defect class: depends_on health CONDITIONS (V1 gates the agent on service_healthy; a plain list
#    lets it start while the gateways are still warming → 5xx storm). ──
def test_agent_depends_on_health_conditions():
    c = render(_dual_gpu_src(plugins=[]), CATALOG, REGISTRY).compose_dict()
    dep = c["services"]["agent"]["depends_on"]
    assert dep["model-gateway"] == {"condition": "service_healthy"}
    assert "mcp-gateway" not in dep
    assert dep["model-gateway-keys"] == {"condition": "service_completed_successfully"}
    assert dep["dashboard"] == {"condition": "service_healthy"}
    assert dep["ops-controller"] == {"condition": "service_started"}


# ── MCP servers are first-class compose services on the internal MCP network (spec §4) ─────────
def test_mcp_services_rendered_with_isolation_limits_and_labels():
    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    names = {n for n in c["services"] if n.startswith("mcp-")}
    assert names == {"mcp-comfyui", "mcp-memory-vault",
                     "mcp-orchestration", "mcp-qdrant-rag", "mcp-searxng"}
    for n in names:
        s = c["services"][n]
        assert "env_file" not in s, f"{n}: an MCP server must see only its declared env"
        assert "ports" not in s
        assert s["security_opt"] == ["no-new-privileges:true"] and s["init"] is True
        assert s["deploy"]["resources"]["limits"] == {"cpus": "1", "memory": "2g"}
        assert s["labels"]["ordo.mcp"] == "true" and s["labels"]["ordo.mcp.server_id"] == n[len("mcp-"):]
        assert "healthcheck" in s
    assert c["services"]["mcp-memory-vault"]["networks"] == ["ordo-mcp-net"]          # internal
    assert c["services"]["mcp-searxng"]["networks"] == ["ordo-mcp-net", "ordo-net"]    # stack
    assert "mcp-gateway" not in c["services"]


def test_mcp_healthcheck_defaults_to_the_renderer_probe_unless_overridden():
    """The probe is ONE decision in compose.default_mcp_healthcheck, not six copies in manifests.

    Any HTTP status counts as healthy (an MCP endpoint answers a bare GET with 4xx/405), so the
    probe catches HTTPError and lets URLError/socket errors fail the container.
    """
    from ordo.render.compose import default_mcp_healthcheck

    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    expected = default_mcp_healthcheck(9000, "/mcp")
    assert expected["interval"] == "30s" and expected["timeout"] == "10s"
    assert expected["retries"] == 3 and expected["start_period"] == "30s"
    probe = expected["test"]
    assert probe[:3] == ["CMD", "python3", "-c"]
    assert "urllib.request.urlopen('http://localhost:9000/mcp', timeout=5)" in probe[3]
    assert "except urllib.error.HTTPError: pass" in probe[3]

    for name in ("mcp-comfyui", "mcp-memory-vault",
                 "mcp-orchestration", "mcp-qdrant-rag"):
        assert c["services"][name]["healthcheck"] == expected, name
    # searxng-mcp overrides it: that image ships node, not python3.
    searxng = c["services"]["mcp-searxng"]["healthcheck"]
    assert searxng != expected and searxng["test"][1] == "node"


def test_the_agent_gets_the_guarded_docker_socket_and_not_the_engines():
    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    with_sock = sorted(n for n, s in c["services"].items()
                       if any("/var/run/docker.sock" in v for v in s.get("volumes", []) or []))
    assert with_sock == ["docker-socket-proxy", "ops-controller"]
    assert "docker-guard:/run/docker-guard:ro" in c["services"]["agent"]["volumes"]
    ops = c["services"]["ops-controller"]
    assert "docker-guard:/run/docker-guard" in ops["volumes"]
    assert ops["environment"]["DOCKER_GUARD_SOCKET"] == "/run/docker-guard/docker.sock"
    # The folder the agent's containers may mount is the one the agent itself has at /c/dev.
    assert f'{ops["environment"]["DOCKER_GUARD_CODE_FOLDER"]}:/c/dev' in c["services"]["agent"]["volumes"]


def test_the_log_proxy_is_read_only_and_reachable_by_alloy_alone():
    """Inspect carries every container's environment, and an "all of /containers" grant would also allow
    /containers/{id}/archive (any file in any container). So the proxy allows only the paths Alloy calls,
    only GET/HEAD, only from Alloy, and never sits on the stack network every service shares."""
    import re

    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    proxy = c["services"]["docker-socket-proxy"]
    allow = {a.partition("=")[0]: a.partition("=")[2] for a in proxy["command"] if a.startswith("-allow")}
    assert set(allow) == {"-allowfrom", "-allowHEAD", "-allowGET", "-allowhealthcheck"}
    assert allow["-allowfrom"] == "alloy"
    get = re.compile(allow["-allowGET"])
    for path in ("/v1.47/containers/json", "/containers/abc123/logs", "/v1.47/containers/abc123/json", "/networks"):
        assert get.fullmatch(path), path
    for path in ("/containers/abc123/archive", "/containers/abc123/export", "/images/json", "/info", "/secrets"):
        assert not get.fullmatch(path), path
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in proxy["volumes"]
    assert proxy["group_add"] == ["0"]  # the socket's group, instead of running the proxy as root
    (private,) = proxy["networks"]
    assert c["networks"][private]["internal"] is True
    peers = sorted(n for n, s in c["services"].items() if private in (s.get("networks") or []))
    assert peers == ["alloy", "docker-socket-proxy"]


def test_loki_is_reachable_by_alloy_and_grafana_alone():
    """Loki runs without auth and with its admin API on, and it holds every container's logs (and any
    secret that leaked into one), so only its writer and its reader may reach it."""
    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    (private,) = c["services"]["loki"]["networks"]
    assert c["networks"][private]["internal"] is True
    peers = sorted(n for n, s in c["services"].items() if private in (s.get("networks") or []))
    assert peers == ["alloy", "grafana", "loki"]
    assert set(c["services"]["grafana"]["networks"]) & set(c["services"]["prometheus"]["networks"])
    assert "ordo-net" not in c["services"]["alloy"]["networks"], "Alloy calls only the proxy and Loki"


def _reachable_from(c, name):
    """The services that share a network with `name`."""
    nets = set(c["services"][name]["networks"])
    return {n for n, s in c["services"].items() if n != name and nets & set(s.get("networks") or [])}


def test_the_uis_without_a_login_are_reachable_by_their_clients_alone():
    """Grafana shows every container's logs to an anonymous viewer, Open WebUI runs with sign-in off
    behind the edge's SSO, and Qdrant has no key. On the stack network every container could read
    them (and other projects' containers join that network too), so none of the three is on it."""
    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    web = {"caddy", "dashboard", "model-gateway", "searxng"}
    rag = {"dashboard", "inference-engine-embed", "mcp-qdrant-rag", "rag-ingestion"}
    assert _reachable_from(c, "qdrant") == rag | {"open-webui"}
    assert _reachable_from(c, "open-webui") == web | rag | {"grafana", "qdrant"}
    assert _reachable_from(c, "grafana") == web | {"alloy", "loki", "open-webui", "prometheus"}
    assert c["networks"]["ordo-rag"] == {"name": "ordo-rag", "internal": True}
    # A bridge: a UI's loopback port (no edge) cannot be published from an internal network.
    assert c["networks"]["ordo-web"] == {"name": "ordo-web"}


def test_a_core_service_joins_a_shared_network_only_when_a_plugin_uses_it():
    c = render(_dual_gpu_src(plugins=[]), CATALOG, REGISTRY).compose_dict()
    assert not {"ordo-web", "ordo-rag"} & set(c["networks"])
    for service in ("dashboard", "model-gateway"):
        assert not {"ordo-web", "ordo-rag"} & set(c["services"][service]["networks"])


def test_a_service_cannot_declare_networks_and_network_mode():
    import pytest

    from ordo.render.plugins import PluginService
    with pytest.raises(ValueError, match="network_mode"):
        PluginService.from_dict({"name": "x", "image": "i", "networks": ["stack"], "network_mode": "service:caddy"})
    with pytest.raises(ValueError, match="lowercase"):
        PluginService.from_dict({"name": "x", "image": "i", "networks": ["Bad_Name"]})


def test_model_without_backend_image_runs_the_hosts_cuda_build(tmp_path):
    # a small NVIDIA GPU best-fits a stock model (no backend_image) -> the upstream CUDA server
    # build. It used to get the CPU-only `:server` image with -ngl -1, so "GPU" chat ran on the CPU.
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 8}], "ram_gb": 32},
                            "model": "auto", "plugins": "auto"})
    rc = render(src, CATALOG, REGISTRY)
    assert rc.model.backend_image is None
    assert rc.env["LLAMACPP_IMAGE"] == CUDA.image
    rc.write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["inference-engine-gpu"]["image"] == CUDA.image


def test_edge_security_mounts_fail_loud_on_empty_base_path():
    """The oauth2-proxy allowlist directory and the Caddyfile are SECURITY-CRITICAL host
    binds. They MUST use the `${BASE_PATH:?...}` fail-loud form, not `${BASE_PATH:-.}`: an
    empty/unset BASE_PATH with `:-.` makes Docker fabricate an empty directory at the mount
    → zero-email allowlist → deny-all outage (this happened). `:?` makes `docker compose config`
    reject an empty value instead. Matches the CADDY_BIND `:?` precedent in the same plugin."""
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["edge"], "site": REQUIRED_SITE})
    c = render(src, CATALOG, REGISTRY).compose_dict()

    emails_mounts = [v for v in c["services"]["oauth2-proxy"]["volumes"] if v.endswith(":/etc/oauth2-proxy:ro")]
    assert emails_mounts, "oauth2-proxy has no allowlist mount"
    for v in emails_mounts:
        assert "${BASE_PATH:?" in v, f"allowlist mount not fail-loud on empty BASE_PATH: {v}"
        assert "${BASE_PATH:-" not in v, f"allowlist mount still uses the clobber-prone :- form: {v}"

    caddyfile_mounts = [v for v in c["services"]["caddy"]["volumes"] if "/Caddyfile" in v]
    assert caddyfile_mounts, "caddy has no Caddyfile mount"
    for v in caddyfile_mounts:
        assert "${BASE_PATH:?" in v, f"Caddyfile mount not fail-loud on empty BASE_PATH: {v}"
        assert "${BASE_PATH:-" not in v, f"Caddyfile mount still uses the clobber-prone :- form: {v}"


def test_gpu_exporter_healthcheck_overrides_baked_wget():
    """The nvidia_gpu_exporter image BAKES a wget HEALTHCHECK but ships no wget, so the
    inherited check can never pass → permanently unhealthy. (The earlier fix removed the
    declared check believing the image distroless — wrong on both counts: it is debian-full
    with bash, and omission INHERITS the baked check rather than disabling it.) The rendered
    service must therefore declare an override the image can actually run: bash /dev/tcp,
    never wget."""
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["monitoring"]})
    c = render(src, CATALOG, REGISTRY).compose_dict()
    hc = c["services"]["gpu-exporter"].get("healthcheck")
    assert hc, "gpu-exporter must override the image's baked (broken) wget healthcheck"
    test_cmd = " ".join(hc["test"])
    assert "wget" not in test_cmd, "wget does not exist in the image — probe can never pass"
    assert "/dev/tcp/" in test_cmd and "bash" in test_cmd, (
        "probe must use bash /dev/tcp — the only connect tool the image ships")


def test_ops_controller_serve_out_matches_deployed_layout():
    # The live deployment mounts the dir HOLDING ordo.yaml AND the rendered outputs as /config
    # (compose project dir = out). serve's --out must therefore be /config itself: writing to
    # /config/out re-renders into a nested dir NOTHING consumes — a model switch would silently
    # never reach the live .env/compose (found live 2026-07-15).
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    cmd = c["services"]["ops-controller"]["command"]
    assert cmd[cmd.index("--out") + 1] == "/config"
    assert "${BASE_PATH:?BASE_PATH must be set (non-empty)}/out:/config" in c["services"]["ops-controller"]["volumes"]



def test_ops_controller_persists_scheduler_state_on_its_data_bind():
    """The lease state must outlive the container, so it lives on the /data bind (host
    DATA_PATH), not in /config (re-rendered) or the container layer (lost on recreate)."""
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    ops = c["services"]["ops-controller"]
    assert ops["environment"]["SCHEDULER_STATE_PATH"] == "/data/scheduler-state.json"
    assert any(v.endswith("/ops-controller:/data") for v in ops["volumes"])

# ── netns members must not outlive the namespace they join ──────────────────────
# Caddy / oauth2-proxy / Tailscale are OPTIONAL layers an operator may never enable.
# A `network_mode: service:X` whose X is not rendered is NOT a degraded mode — compose
# cannot start that container at all. Every service joining caddy's namespace (the
# tailnet-name sidecars, hermes-dashboard) must therefore be gated by `depends_on: [edge]`
# at PLUGIN level so the dep gate drops it when the edge is off.
#
# These use the full render() path on purpose: compose.render_compose() emits only the
# core services, so a netns assertion written against it inspects an empty set and can
# never fail.

def _render_with_plugins(plugins, tmp_path):
    src = Source.from_dict({
        "hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
        "model": "auto", "agent": "hermes", "plugins": list(plugins), "site": REQUIRED_SITE,
    })
    render(src, CATALOG, REGISTRY).write(tmp_path)
    return yaml.safe_load((tmp_path / "docker-compose.yml").read_text())


def test_no_service_joins_a_namespace_that_is_not_rendered(tmp_path):
    """Across plugin combinations, every `network_mode: service:X` resolves to a rendered X."""
    combos = [
        [],
        ["edge"],
        ["edge", "hermes-dashboard"],
        ["hermes-dashboard"],            # the regression: SPA without the edge
        ["edge", "tailnet-names"],
        ["tailnet-names"],               # sidecars without the edge
        ["open-webui", "searxng-web"],
    ]
    for i, plugins in enumerate(combos):
        c = _render_with_plugins(plugins, tmp_path / f"r{i}")
        for name, svc in c["services"].items():
            mode = str(svc.get("network_mode", ""))
            if mode.startswith("service:"):
                target = mode.split("service:", 1)[1]
                assert target in c["services"], (
                    f"{name} joins '{target}' netns but '{target}' is not rendered for "
                    f"plugins={plugins} — gate its plugin with depends_on")


def _dotenv(tmp_path):
    return dict(line.split("=", 1) for line in (tmp_path / ".env").read_text().splitlines()
                if "=" in line and not line.startswith("#"))


def test_hermes_dashboard_is_dropped_when_the_edge_is_disabled(tmp_path):
    """Enabling the Hermes dashboard without the edge leaves it off: the agent publishes no host
    port, so without the edge it would be unreachable."""
    c = _render_with_plugins(["hermes-dashboard"], tmp_path)
    assert "hermes-dashboard" not in c["services"]
    assert "HERMES_DASHBOARD_ENABLED" not in _dotenv(tmp_path)


def test_hermes_webapp_is_served_by_the_agents_gateway_when_the_edge_is_on(tmp_path):
    """The Webapp (web UI and desktop apps) is served by the gateway inside the agent container, so
    its sessions have the gateway's runtime. There is no separate container for it, upstream's
    deprecated s6 `dashboard` service is not switched on, and Caddy proxies :8447 to agent:9119."""
    c = _render_with_plugins(["edge", "hermes-dashboard"], tmp_path)
    assert "hermes-dashboard" not in c["services"]
    assert _dotenv(tmp_path)["HERMES_DASHBOARD_ENABLED"] == "1"
    env = c["services"]["agent"]["environment"]
    assert "HERMES_DASHBOARD" not in env, "HERMES_DASHBOARD=1 starts upstream's deprecated dashboard service"
    assert env["ORDO_HERMES_WEBAPP_PUBLIC_URL"] == "${HERMES_DASHBOARD_ENABLED:+https://hermes.${CADDY_TAILNET_DOMAIN}}"
    assert env["ORDO_HERMES_WEBAPP_PORT"] == "9119"
    assert env["HERMES_DASHBOARD_OIDC_CLIENT_SECRET_FILE"] == "/run/secrets/hermes_dashboard_oidc_client_secret"
    probe = c["services"]["agent"]["healthcheck"]["test"][1]
    assert "$$ORDO_HERMES_WEBAPP_PUBLIC_URL" in probe and "localhost:$$ORDO_HERMES_WEBAPP_PORT/api/status" in probe


def test_the_boot_hook_turns_the_webapp_address_into_hermes_config():
    """The agent's boot hook is what makes the gateway serve the Webapp: it writes Hermes's `webapp:`
    block from the two values the manifest passes, and switches it off when the plugin is off."""
    hook = (ROOT / "services" / "hermes" / "ordo-init.sh").read_text(encoding="utf-8")
    for line in ("hermes_config webapp.enabled true", "hermes_config webapp.host 0.0.0.0",
                 'hermes_config webapp.public_url "$ORDO_HERMES_WEBAPP_PUBLIC_URL"', "hermes_config webapp.enabled false"):
        assert line in hook, f"services/hermes/ordo-init.sh no longer runs: {line}"
    assert 'hermes_config webapp.port "${ORDO_HERMES_WEBAPP_PORT:?' in hook


# ── netns members are lifecycle-coupled to the namespace owner ───────────────────
# Recreating/restarting caddy destroys the shared network sandbox and orphans every
# service that joined it via `network_mode: service:caddy` (tailscale node offline,
# loopback upstream unreachable) while the container stays up. The manual remedy was
# `docker restart ordo-tailnet-*` after every caddy recreate. The renderer now emits
# `depends_on.caddy.restart: true` on every netns member so `docker compose up -d` /
# `docker compose restart caddy` bring the members with caddy atomically.

def test_netns_members_restart_couple_to_the_owner():
    """A service that joins another service's netns declares its owner as a restart-coupled
    dependency (long-form depends_on with restart: true), so a compose recreate/restart of the
    owner cascades to the member. No shipped service joins a netns today; this holds the
    renderer's contract for the next one."""
    from ordo.render.plugins import Plugin, PluginService
    member = PluginService(name="member", image="i", network_mode="service:caddy",
                           depends_on=["model-gateway"])
    svc = compose._plugin_service(member, Plugin.from_dict({"id": "p", "kind": "service"}),
                                  net="ordo-net", nvidia_gpu=False, primary_uuid=None,
                                  secondary_uuid=None, project="ordo")
    assert svc["network_mode"] == "service:caddy" and "networks" not in svc
    assert svc["depends_on"] == {"model-gateway": {"condition": "service_started"},
                                 "caddy": {"condition": "service_started", "restart": True}}


# ── Tailscale sidecars own their network namespace ───────────────────────────────
# A shared netns is a boot race on every Docker daemon restart: a member that starts before its
# owner cannot join the namespace ("cannot join network namespace of a non running container")
# and Docker never retries it. On 2026-10-06 that left all 8 tailnet sidecars down for 43 hours.
# `tailscale serve` proxies to any hostname, so the sidecars reach Caddy / CouchDB by name instead.

SERVE_DIR = Path(__file__).resolve().parents[2] / "assets" / "tailscale-serve"


def test_tailscale_sidecars_have_their_own_netns(tmp_path):
    # langfuse and immich are listed so the sidecars that require them are rendered too
    c = _render_with_plugins(["edge", "tailnet-names", "obsidian-livesync", "obsidian-livesync-funnel",
                              "langfuse", "immich"], tmp_path)
    sidecars = {n: s for n, s in c["services"].items() if n.startswith("tailnet-") or n == "notes-funnel"}
    assert len(sidecars) == 8, sorted(sidecars)
    for name, svc in sidecars.items():
        assert "network_mode" not in svc, f"{name} shares a netns: it is lost on any daemon restart"
        assert svc["networks"], f"{name} has no network to reach its upstream on"


def test_tailscale_serve_configs_target_services_by_name():
    for config in sorted(SERVE_DIR.glob("*.json")):
        targets = [h["Proxy"] for web in json.loads(config.read_text(encoding="utf-8"))["Web"].values()
                   for h in web["Handlers"].values()]
        assert targets, config.name
        for target in targets:
            host = target.split("://", 1)[1].rsplit(":", 1)[0]
            assert host in {"caddy", "couchdb"}, (
                f"{config.name}: {target} must name the upstream service; loopback only works in a "
                "shared netns, which the sidecars no longer have")


def test_gguf_models_on_named_volume():
    # GGUF weights are served from the models-gguf named volume (ext4 inside the
    # Docker VM), never a ${BASE_PATH} 9p bind: heavy sequential reads wedge the
    # 9p client in D-state (third casualty 2026-08-07 — after the Hermes brain
    # and the ComfyUI app tree). dashboard mounts RW (the pull target lands where the
    # servers read); everything else RO.
    from ordo.render.dashboards import DashboardRegistry
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["inference-engine-cpu", "rag"]})
    c = render(src, CATALOG, REGISTRY,
               dashboards=DashboardRegistry.load(ROOT / "services")).compose_dict()
    assert "models-gguf" in c["volumes"]
    expected = {
        "inference-engine-gpu": "models-gguf:/models:ro",
        "inference-engine-cpu": "models-gguf:/models:ro",
        "inference-engine-embed": "models-gguf:/models:ro",
        "dashboard": "models-gguf:/gguf-models",
    }
    for name, mount in expected.items():
        vols = c["services"][name]["volumes"]
        assert mount in vols, f"{name} missing {mount}"
        assert not any("models/gguf" in v for v in vols), f"{name} still binds models/gguf over 9p"
    # dashboard must stay RW — an :ro flip would silently break the pull-UI landing path
    assert "models-gguf:/gguf-models:ro" not in c["services"]["dashboard"]["volumes"]


def test_db_state_on_named_volumes_never_9p():
    # Stage-1 rule (2026-08-07 architect review): mounts are either small read-once
    # CONFIG binds or STATE — and state never rides the Docker Desktop 9p bridge,
    # which wedges on metadata ops (p9_client_rpc D-state; casualties: hermes brain,
    # comfyui app, gguf models, a live rag-ingestion worker). Databases fsync/mmap
    # constantly, so their data dirs must be named volumes. Deliberate 9p exceptions:
    # drop zones the operator reaches from Windows (data/rag-input,
    # /c/dev mirror).
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto",
                            "plugins": ["rag", "open-webui", "obsidian-livesync"]})
    c = render(src, CATALOG, REGISTRY).compose_dict()
    expected = {
        "qdrant": "qdrant-data:/qdrant/storage",
        "couchdb": "couchdb-data:/opt/couchdb/data",
        "open-webui": "open-webui-data:/app/backend/data",
    }
    for name, mount in expected.items():
        vols = c["services"][name]["volumes"]
        assert mount in vols, f"{name} missing {mount}"
        vol_name = mount.split(":", 1)[0]
        assert vol_name in c["volumes"], f"{vol_name} not declared top-level"
        bad = [v for v in vols if "DATA_PATH" in v and mount.split(":", 1)[1].split(":")[0] in v]
        assert not bad, f"{name} still binds its state dir over 9p: {bad}"


def test_comfyui_models_on_named_volume():
    # Stage-2 of the 9p eviction: the ~390GB ComfyUI weights tree is the largest
    # state mount; it wedged --enable-assets and rode the same doomed bridge.
    # comfyui reads RO; the control plane writes downloads into the same tree.
    from ordo.render.dashboards import DashboardRegistry
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["comfyui"]})
    c = render(src, CATALOG, REGISTRY,
               dashboards=DashboardRegistry.load(ROOT / "services")).compose_dict()
    assert "comfyui-models" in c["volumes"]
    expected = {
        "comfyui": "comfyui-models:/root/ComfyUI/models:ro",
        "ops-controller": "comfyui-models:/models/comfyui",
    }
    for name, mount in expected.items():
        vols = c["services"][name]["volumes"]
        assert mount in vols, f"{name} missing {mount}"
        # host-bind SOURCES referencing the tree (destination paths like
        # /models/comfyui are fine — that's the volume's mountpoint)
        bad = [v for v in vols if "${" in v and "models/comfyui" in v]
        assert not bad, f"{name} still binds models/comfyui over 9p: {bad}"
    # the dashboard no longer touches ComfyUI's models (ComfyUI manages its own)
    assert not [v for v in c["services"]["dashboard"]["volumes"] if v.startswith("comfyui-models:")]


def test_comfyui_output_on_named_volume_at_every_readers_old_path():
    # The asset scan (--enable-assets) walks the output tree whenever GET /object_info finds it
    # idle; on the 9p bind a ~4,000-file tree took 25-44 s and blocked ComfyUI's HTTP loop. So the
    # outputs live on a named volume, and every reader mounts it at the path it used before.
    from ordo.render.agents import AgentRegistry
    from ordo.render.dashboards import DashboardRegistry
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["comfyui"], "agent": "hermes"})
    rendered = render(src, CATALOG, REGISTRY, agents=AgentRegistry.load(ROOT / "services"),
                      dashboards=DashboardRegistry.load(ROOT / "services"))
    c = rendered.compose_dict()
    assert "comfyui-output" in c["volumes"]
    expected = {
        "comfyui": "comfyui-output:/root/ComfyUI/output",
        # over the subpath of the /workspace/data bind that skills read and move outputs at
        "agent": "comfyui-output:/workspace/data/comfyui-output",
        # GET /api/orchestration/outputs lists COMFYUI_OUTPUT_DIR, default /comfyui-output
        "dashboard": "comfyui-output:/comfyui-output:ro",
    }
    for name, mount in expected.items():
        vols = c["services"][name]["volumes"]
        assert mount in vols, f"{name} missing {mount}"
        bad = [v for v in vols if "${" in v and "comfyui-output" in v]
        assert not bad, f"{name} still binds comfyui-output over 9p: {bad}"
    agent_vols = c["services"]["agent"]["volumes"]
    data_bind = next(i for i, v in enumerate(agent_vols) if v.endswith(":/workspace/data"))
    assert agent_vols.index(expected["agent"]) > data_bind  # the volume lands on top of the bind
    # storage_purge.py, run in the agent from the /c/dev mirror checkout, purges the volume here
    assert c["services"]["agent"]["environment"]["COMFYUI_OUTPUT_DIR"] == "/workspace/data/comfyui-output"
    # transient renders: never in the `ordo backup` archive, as when they were a host directory
    assert rendered.manifest()["backup"]["comfyui-output"] == "skip"


# ── LiteLLM Postgres + key bootstrap + the internal MCP network (spec §3) ─────────────────────
def test_litellm_db_is_core_pinned_and_healthchecked():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    db = c["services"]["litellm-db"]
    assert db["image"].startswith("postgres:16-alpine@sha256:")
    assert db["volumes"] == ["litellm-db-data:/var/lib/postgresql/data",
                             f"{SECRETS_DIR}/litellm_db_password:/run/secrets/litellm_db_password:ro"]
    assert "litellm-db-data" in c["volumes"]
    assert "pg_isready" in " ".join(db["healthcheck"]["test"])
    assert "ports" not in db and "env_file" not in db
    # the only secret is a file the postgres entrypoint reads (POSTGRES_PASSWORD_FILE); never a value
    assert db["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/litellm_db_password"
    assert "POSTGRES_PASSWORD" not in db["environment"]
    assert "litellm-db" in compose.core_services()


def test_model_gateway_wired_to_db_config_mount_and_mcp_net():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    mg = c["services"]["model-gateway"]
    assert mg["depends_on"]["litellm-db"] == {"condition": "service_healthy"}
    assert mg["depends_on"]["inference-engine-gpu"] == {"condition": "service_started"}
    assert "${BASE_PATH:?BASE_PATH must be set}/out/model-gateway:/config:ro" in mg["volumes"]
    assert mg["networks"] == ["ordo-net", "ordo-mcp-net"]
    env = mg["environment"]
    # LiteLLM builds DATABASE_URL from these and DATABASE_PASSWORD, which the entrypoint exports
    # from its file: the password is in no rendered value.
    assert "DATABASE_URL" not in env
    assert (env["DATABASE_HOST"], env["DATABASE_USERNAME"], env["DATABASE_NAME"]) == (
        "litellm-db:5432", "litellm", "litellm")
    assert env["DATABASE_PASSWORD_FILE"] == "/run/secrets/litellm_db_password"
    assert env["STORE_MODEL_IN_DB"] == "False"
    assert env["FORWARDED_ALLOW_IPS"] == "*"
    assert env["LITELLM_MODE"] == "PRODUCTION" and env["LITELLM_LOG"] == "ERROR"
    # every secret is a read-only file; no value, and no ${KEY} reference, is in its environment
    for k in ("LITELLM_SALT_KEY", "LITELLM_MASTER_KEY", "THROUGHPUT_RECORD_TOKEN"):
        assert env[f"{k}_FILE"] == f"/run/secrets/{k.lower()}"
        assert f"{SECRETS_DIR}/{k.lower()}:/run/secrets/{k.lower()}:ro" in mg["volumes"]
        assert k not in env
    assert not any("${" in str(v) and "SECRET" in str(v) for v in env.values())
    # the healthcheck runs outside the entrypoint's environment, so it reads the key file itself
    assert "LITELLM_MASTER_KEY_FILE" in " ".join(mg["healthcheck"]["test"])
    assert "env_file" not in mg or all("secrets.env" not in str(f) for f in mg["env_file"])
    assert c["networks"]["ordo-mcp-net"] == {"name": "ordo-mcp-net", "internal": True}


def test_model_gateway_keys_is_a_one_shot_after_gateway_health():
    c = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[], project="ordo")
    k = c["services"]["model-gateway-keys"]
    assert k["image"] == "ordo/model-gateway"      # untagged: render adds the build tag
    assert k["command"] == ["python3", "/app/bootstrap_keys.py"]
    assert k["restart"] == "on-failure"
    assert k["depends_on"]["model-gateway"] == {"condition": "service_healthy"}
    assert "${BASE_PATH:?BASE_PATH must be set}/out/model-gateway:/config:ro" in k["volumes"]
    assert k["environment"]["LITELLM_KEYS_SPEC"] == "/config/keys.json"
    assert k["environment"]["MODEL_GATEWAY_URL"] == "http://model-gateway:11435"
    # the master key plus every consumer key it provisions, as files, and nothing else secret
    assert k["environment"]["LITELLM_MASTER_KEY_FILE"] == "/run/secrets/litellm_master_key"
    assert "LITELLM_MASTER_KEY" not in k["environment"]
    assert all("secrets.env" not in str(f) for f in k.get("env_file", []))
    assert "model-gateway-keys" in compose.core_services()


def test_monitoring_config_mounts_come_from_the_tracked_tree(tmp_path):
    """prometheus.yml and the grafana provisioning tree are TRACKED repo files. A ./-relative
    bind resolves against the compose project dir (out/), which nothing re-renders, so it served
    a stale copy (2026-09-13: no model-gateway scrape job). They must mount via ${BASE_PATH}."""
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                            "model": "auto", "plugins": ["monitoring"]})
    rc = render(src, CATALOG, REGISTRY)
    rc.write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    for svc in ("prometheus", "grafana"):
        binds = [v for v in c["services"][svc]["volumes"] if "/monitoring/" in v]
        assert binds, f"{svc} should bind its monitoring config"
        for v in binds:
            assert v.startswith("${BASE_PATH:?"), f"{svc} mounts a ./-relative copy: {v}"
            assert not v.startswith("./monitoring")


def _host_source(volume: str) -> str:
    """The host side of a bind string: everything before the container path (`:/...`)."""
    return volume.split(":/", 1)[0]


def test_services_the_control_plane_recreates_have_no_project_relative_binds():
    # ops-controller runs compose with the project directory at its own /config mount, so a
    # "./x" bind it recreates resolves to /config/x on the HOST: a path that does not exist.
    # A dashboard model switch recreated model-gateway that way and it crash-looped. It also
    # hashes EVERY service (its post-render step's changed set, ordo/render/changed_set.py) with
    # that project directory, while the host hashes with out/: a "./x" bind, even on a service
    # it never recreates (itself), would read as changed on every apply. No exemptions. A
    # `${VAR:-./x}` default is the same bug waiting for an unset VAR, and a relative VALUE
    # rendered into .env is the same bug today; host binds are `${VAR:?...}` (fail loud).
    # Rendered with EVERY plugin, the real dashboard and agent, so no manifest escapes the check.
    from ordo.render.agents import AgentRegistry
    from ordo.render.dashboards import DashboardRegistry

    every_plugin = [p.id for p in REGISTRY.plugins]
    src = Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}, {"vram_gb": 8}], "ram_gb": 128},
                            "model": "auto", "plugins": every_plugin,
                            "site": {"BASE_PATH": "/srv/ordo", "DATA_PATH": "/srv/ordo/data", **REQUIRED_SITE}})
    rc = render(src, CATALOG, REGISTRY, agents=AgentRegistry.load(ROOT / "services"),
                dashboards=DashboardRegistry.load(ROOT / "services"))
    offenders = []
    for name, svc in rc.compose_dict(project="ordo")["services"].items():
        for volume in svc.get("volumes", []):
            if not isinstance(volume, str):
                continue
            source = _host_source(volume)
            literal_relative = source.startswith("./")
            if literal_relative or re.search(r":-.(/|})", source):
                offenders.append(f"{name}: {volume}")
    relative_env = [f"{k}={v}" for k, v in rc.env.items() if isinstance(v, str) and v.startswith("./")]
    assert offenders == []
    assert relative_env == []


def test_every_service_rotates_its_container_log():
    """Unrotated json-file logs grew without bound, and the NUL run an unclean power-off left in them
    (2026-11-07) never aged out, so `docker logs --since` stayed empty for those containers."""
    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    assert len(c["services"]) > 20, "plugin, gate and MCP services rendered too"
    for name, service in c["services"].items():
        assert service["logging"] == {"driver": "json-file", "options": {"max-size": "20m", "max-file": "5"}}, name
    first, second = list(c["services"].values())[:2]
    assert first["logging"] is not second["logging"], "one dict per service, no yaml anchors"


def test_a_gate_enforced_service_cannot_declare_networks():
    """The gate decides a gated service's networks (a private upstream network only it joins), so a
    manifest that also lists `networks:` is refused rather than silently overridden."""
    import dataclasses

    import pytest

    from ordo.render import gpu

    rc = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY)
    claim = gpu.gated_claims(rc.gpu_inventory())[0]
    plugin, service = next((p, s) for p in REGISTRY.plugins for s in p.services if s.name == claim.service)
    declared = dataclasses.replace(service, networks=("stack", "private"))
    with pytest.raises(ValueError, match="networks"):
        compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[],
                               plugin_services=[(plugin, declared)], gpu_claims={claim.service: claim})


def test_service_groups_name_the_containers_of_one_service():
    """The dashboard's Services page lists a service's containers under one row; the manifest says
    which containers those are: a plugin's own, its admission gate, and a core service's parts."""
    rc = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY)
    groups = {g["id"]: g for g in rc.manifest()["service_groups"]}
    rendered = set(rc.compose_dict()["services"])
    assert groups["monitoring"]["name"] == "Monitoring"
    assert set(groups["monitoring"]["services"]) == {
        s.name for p in REGISTRY.plugins if p.id == "monitoring" for s in p.services}
    assert "comfyui-gate" in groups["comfyui"]["services"]
    assert groups["model-gateway"]["services"] == ["model-gateway", "litellm-db", "model-gateway-keys"]
    for group in groups.values():
        assert len(group["services"]) >= 2 and set(group["services"]) <= rendered
    # A container belongs to one service at most.
    listed = [s for g in groups.values() for s in g["services"]]
    assert len(listed) == len(set(listed))


def _long_running_without_healthcheck(services: dict) -> list[str]:
    """Services compose keeps running (`restart: unless-stopped` or `always`) that declare no
    healthcheck. A job that runs to completion (`no`, `on-failure`) has nothing to probe."""
    return sorted(name for name, svc in services.items()
                  if svc.get("restart") in ("unless-stopped", "always") and not svc.get("healthcheck"))


def test_every_long_running_service_has_a_healthcheck():
    """A service whose process survives its own failure looks "Up" forever without one: a GPU chat
    engine whose worker died answers 503 while Docker reports it running."""
    c = render(_dual_gpu_src(plugins="auto"), CATALOG, REGISTRY).compose_dict()
    assert _long_running_without_healthcheck(c["services"]) == []


def test_every_plugin_renders_a_healthcheck_for_its_long_running_services():
    """The same rule against every plugin in the registry, not only the ones `auto` picks."""
    src = Source.from_dict({"hardware": {"gpus": [{"name": "RTX 5090", "vram_gb": 32, "uuid": "GPU-PRIMARY-uuid"}],
                                         "ram_gb": 128},
                            "model": "auto", "plugins": sorted(p.id for p in REGISTRY.plugins), "site": REQUIRED_SITE})
    c = render(src, CATALOG, REGISTRY).compose_dict()
    assert _long_running_without_healthcheck(c["services"]) == []


def test_gpu_chat_engine_probes_health_with_what_its_image_ships():
    llamacpp = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[])
    assert llamacpp["services"]["inference-engine-gpu"]["healthcheck"]["test"] == [
        "CMD", "curl", "-f", "http://localhost:8080/health"]
    ninfer = compose.render_compose(nvidia_gpu=True, llamacpp_backend=CUDA, compose_profiles=[],
                                    chat_backend="ninfer")
    probe = ninfer["services"]["inference-engine-gpu"]["healthcheck"]["test"]
    assert probe[:3] == ["CMD", "bash", "-c"], "the NInfer image has bash, no curl"
    assert '"$$status" = 200' in probe[3]
    # The exact bytes bash receives: one backslash before each r and n, so printf writes CRLF and
    # the request line ends. A doubled backslash would send the letters and hang the probe.
    assert "printf 'GET /health HTTP/1.0" + "\\r\\n" * 2 + "' >&3" in probe[3]
    assert "\\\\" not in probe[3]
