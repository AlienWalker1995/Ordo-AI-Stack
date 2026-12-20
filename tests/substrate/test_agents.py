"""Agents are pluggable data manifests; Hermes is the default; render resolves the image."""
from pathlib import Path

import yaml

from ordo.render.agents import AgentRegistry
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
AGENTS = AgentRegistry.load(ROOT / "services")


def test_hermes_is_the_default():
    d = AGENTS.default_agent()
    assert d is not None and d.id == "hermes" and d.default


def test_image_convention_when_unpinned():
    hermes = AGENTS.get("hermes")
    assert hermes.image == ""                                   # unpinned -> operator builds it
    assert hermes.image_for("ordo") == "ordo/agent-hermes"      # render adds the build tag


def test_pinned_image_is_honored():
    a = AGENTS.get("openai-agent")
    assert a.image_for("ordo") == "ordo/agent-openai-agent:latest"


def test_unknown_agent_is_flagged_not_crashed():
    a, notes = AGENTS.resolve("nope")
    assert a is None and any("not in the registry" in n for n in notes)


def test_unknown_declared_service_flagged():
    from ordo.render.agents import Agent
    bad = Agent.from_dict({"id": "x", "consumes": ["model-gateway", "quantum-gateway"]})
    assert bad.unknown_services() == ["quantum-gateway"]


def _src(agent):
    return Source.from_dict({"hardware": {"gpus": [{"vram_gb": 32}], "ram_gb": 128},
                             "model": "auto", "plugins": "auto", "agent": agent})


def test_render_default_agent_uses_convention_image(tmp_path):
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["image"] == "ordo/agent-hermes:current"   # no build recorded yet


def test_render_pins_the_agent_mac_address_from_the_source(tmp_path):
    source = _src("hermes")
    source.agent_mac_address = "02:00:00:00:00:01"
    render(source, CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["networks"] == {"ordo-net": {"mac_address": "02:00:00:00:00:01"}}


def test_hermes_manifest_declares_gateway_command():
    # the agent-hermes image's default CMD is `hermes --help` (prints usage + exits); the manifest
    # must start the persistent gateway or the container restart-loops. Regression guard for the
    # phase-5 flip attempt #2 rollback.
    assert AGENTS.get("hermes").command == ("gateway", "run")


def test_render_agent_emits_gateway_command(tmp_path):
    # the rendered agent service MUST override the image's default CMD (the interactive `hermes`)
    # with upstream's documented `gateway run`, or the container never starts the gateway.
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["command"] == ["gateway", "run"]


def test_render_agent_runs_under_an_init(tmp_path):
    # The agent spawns tool subprocesses; as PID 1 it would never reap their orphans (zombies pile
    # up for the life of the container). Docker's init must be PID 1 instead, by default.
    render(_src("openai-agent"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["init"] is True


def test_render_agent_keeps_its_own_init_when_the_image_brings_one(tmp_path):
    # Hermes's image runs s6-overlay as PID 1 (supervision and reaping); Docker's init would take
    # PID 1 and push s6 into its degraded fallback, so the manifest opts out with `init: false`.
    assert AGENTS.get("hermes").init is False
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert "init" not in c["services"]["agent"]


def test_render_agent_without_command_omits_it(tmp_path):
    # an agent whose image self-starts (no manifest `command`) leaves compose `command` unset so the
    # image default runs — the openai-agent manifest declares none.
    render(_src("openai-agent"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert "command" not in c["services"]["agent"]


def test_render_swaps_to_pinned_agent_image(tmp_path):
    render(_src("openai-agent"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["image"] == "ordo/agent-openai-agent:latest"


def test_render_unknown_agent_warns_and_falls_back(tmp_path):
    rc = render(_src("typo-agent"), CATALOG, REGISTRY, agents=AGENTS)
    assert any("typo-agent" in w and "registry" in w for w in rc.warnings)
    rc.write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["image"] == "ordo/agent-typo-agent"  # convention fallback


# ── Defect class: agent runtime wiring (V2 agent had NO volumes/secrets/env/healthcheck → the brain,
#    /workspace data, the /c/dev mirror + file secrets were all missing; only mattered live). ──
def test_hermes_manifest_declares_runtime_wiring():
    h = AGENTS.get("hermes")
    assert h.user == "root"
    assert {s.key for s in h.secret_files} == {"DISCORD_BOT_TOKEN", "GITHUB_BACKUP_PAT", "CLAUDE_CODE_OAUTH_TOKEN",
                                                "HERMES_DASHBOARD_OIDC_CLIENT_SECRET", "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY"}
    assert h.depends_on.get("model-gateway") == "service_healthy"
    assert h.healthcheck  # gateway_state.json check


def test_render_agent_mounts_brain_workspace_and_mirror(tmp_path):
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    vols = c["services"]["agent"]["volumes"]
    # THE BRAIN is a NAMED VOLUME, plus /workspace/data + /c/dev mirror.
    # It must NOT be a ${DATA_PATH} host bind: on Docker Desktop/Windows that bind's POSIX
    # ownership is synthesized from Windows ACLs, so a host write can flip dirs to root:0700 and
    # strip the traverse bit from uid 1000 (the user the gateway drops to via gosu). That happened
    # 2026-08-04 and silently killed cron for 22h. Assert the volume AND assert the bind is gone,
    # so a well-meaning "restore host access" change trips this test instead of production.
    assert "hermes-home:/opt/data" in vols  # upstream's HERMES_HOME
    assert "hermes-home:/home/hermes/.hermes" in vols  # the brain's own absolute paths
    assert not any(v.endswith(":/home/hermes/.hermes") and "DATA_PATH" in v for v in vols)
    # The SAME volume is mounted a second time at the path cron jobs hardcode for skill scripts
    # (/workspace/data/hermes/skills/...). Without it that path falls through to the host copy
    # under the /workspace/data bind and silently runs stale scripts.
    assert "hermes-home:/workspace/data/hermes" in vols
    # ComfyUI's outputs, the same way: the comfyui-output volume over the path skills read them at.
    assert "comfyui-output:/workspace/data/comfyui-output" in vols
    assert any(v.endswith(":/workspace/data") for v in vols)
    assert any(v.endswith(":/c/dev") for v in vols)
    # Compose requires a bare-name volume source to be declared at top level or it refuses to start.
    assert "hermes-home" in (c.get("volumes") or {})
    assert "comfyui-output" in (c.get("volumes") or {})


def test_render_agent_mounts_file_secrets_readonly(tmp_path):
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    agent = c["services"]["agent"]
    assert any(v.endswith("/out/secrets/discord_bot_token:/run/secrets/discord_bot_token:ro") for v in agent["volumes"])
    assert any(v.endswith("/out/secrets/github_backup_pat:/run/secrets/github_backup_pat:ro") for v in agent["volumes"])
    # The boot hook bridges each *_FILE to the plain var (services/hermes/ordo-init.sh).
    assert agent["environment"]["DISCORD_BOT_TOKEN_FILE"] == "/run/secrets/discord_bot_token"
    assert agent["environment"]["GITHUB_BACKUP_PAT_FILE"] == "/run/secrets/github_backup_pat"


def test_render_agent_has_user_env_and_healthcheck(tmp_path):
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    agent = c["services"]["agent"]
    assert agent["user"] == "root"
    assert agent["environment"]["OPS_CONTROLLER_URL"] == "http://ops-controller:9000"
    # The healthcheck MUST probe as the unprivileged runtime user, not as root. The container's
    # `user: root` is only the entry identity — upstream's s6 boot drops the gateway to hermes. A root
    # probe cannot see a root-owned 0700 lockout of the brain, which is why the old
    # `test -f .../gateway_state.json` reported healthy through 22h of total cron failure on
    # 2026-08-04 (it also only tested EXISTENCE of a file written once at startup).
    probe = agent["healthcheck"]["test"][-1]
    assert "s6-setuidgid hermes" in probe
    assert "gateway_state.json" in probe
    # Guard the specific regression: a bare root `test -f` on the state file is not a liveness probe.
    assert not probe.strip().startswith("test -f")
    # The boot hooks ran 158 s before the dashboard answered on 2026-12-05. A start period shorter than
    # the boot marks the agent unhealthy mid-boot, and the deploy's closing doctor then fails the deploy.
    assert agent["healthcheck"]["start_period"] == "300s"


def test_render_agent_forwards_optional_worker_image(tmp_path):
    source = _src("hermes")
    image = "ordo/agent-hermes@sha256:" + "1" * 64
    source.site["HERMES_WORKER_IMAGE"] = image
    source.validate()
    rc = render(source, CATALOG, REGISTRY, agents=AGENTS)
    assert rc.env["HERMES_WORKER_IMAGE"] == image
    rc.write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    assert c["services"]["agent"]["environment"]["HERMES_WORKER_IMAGE"] == "${HERMES_WORKER_IMAGE:-}"


def test_service_healthy_depends_targets_all_have_healthchecks(tmp_path):
    # Live-only failure class: the agent gates on `dashboard: service_healthy` (audit G5), but if
    # the dashboard service renders WITHOUT a healthcheck, that gate is permanently unsatisfiable
    # and Compose refuses to start the agent ("has no healthcheck configured"). Assert every
    # service the agent depends on via `service_healthy` actually renders a healthcheck.
    render(_src("hermes"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    svcs = c["services"]
    dep = svcs["agent"].get("depends_on", {})
    healthy_gated = [p for p, cond in dep.items()
                     if (cond.get("condition") if isinstance(cond, dict) else cond) == "service_healthy"]
    assert "dashboard" in healthy_gated  # guard the exact defect that rolled back attempt #3
    for peer in healthy_gated:
        assert "healthcheck" in svcs[peer], f"{peer} is service_healthy-gated but has no healthcheck"


def test_render_agent_without_wiring_stays_minimal(tmp_path):
    # a third-party agent that declares no runtime wiring renders exactly as before (no volumes etc.)
    render(_src("openai-agent"), CATALOG, REGISTRY, agents=AGENTS).write(tmp_path)
    c = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
    agent = c["services"]["agent"]
    assert "volumes" not in agent and "user" not in agent


def test_hermes_manifest_consumes_only_live_core_services_and_gates_on_keys():
    from pathlib import Path

    from ordo.render.agents import KNOWN_SERVICES, AgentRegistry
    reg = AgentRegistry.load(Path(__file__).resolve().parents[2] / "services")
    hermes = reg.get("hermes")
    assert "mcp-gateway" not in KNOWN_SERVICES and "mcp-gateway" not in hermes.consumes
    assert hermes.depends_on["model-gateway-keys"] == "service_completed_successfully"
    assert "mcp-gateway" not in hermes.depends_on
    assert hermes.unknown_services() == []


def test_hermes_profiles_on_local_chat_get_the_rendered_window():
    """Each profile holds its own copy of the config, copied when it was made, so setting the window
    in the default home only left every profile on the previous model's 200,000 after the switch to
    a 524,288-token model (2026-12-16). The hook sets it in every profile on local-chat, and only
    there: a profile on another model keeps its own window."""
    hook = (ROOT / "services" / "hermes" / "ordo-init.sh").read_text(encoding="utf-8")
    loop = hook[hook.index('for PROFILE_HOME in "$HERMES_HOME"/profiles/*; do'):]
    loop = loop[: loop.index("\ndone\n")]
    assert "config get model.default" in loop
    assert '[ "$PROFILE_MODEL" = local-chat ] || continue' in loop
    assert 'config set model.context_length "$CONTEXT_WINDOW"' in loop
    assert loop.index("= local-chat ] || continue") < loop.index("config set model.context_length")
    # the window is the one rendered for the default home, read before the loop
    assert hook.index('CONTEXT_WINDOW="${LLAMACPP_CTX_SIZE:?') < hook.index('for PROFILE_HOME in')


def test_hermes_summariser_follows_the_chat_model():
    """The summariser is the chat's current model: auxiliary.compression.provider `auto`. With `main`
    the summary call followed the chat's model but Hermes measured the summariser's window outside
    the turn, against the profile's default model, so a chat on a larger-window model had its
    compaction threshold lowered to the local model's window (observed 2026-12-15: a Codex chat
    lowered to 200K). A fixed auxiliary.compression.context_length overrides the measured window for
    every model, so the hook never sets it and removes it. Both apply to the default home and every
    profile, which holds its own copy of the config."""
    hook = (ROOT / "services" / "hermes" / "ordo-init.sh").read_text(encoding="utf-8")
    assert "config set auxiliary.compression.context_length" not in hook
    assert "hermes_config auxiliary.compression.context_length" not in hook
    loop = hook[hook.index('for COMPRESSION_HOME in "$HERMES_HOME" "$HERMES_HOME"/profiles/*; do'):]
    loop = loop[: loop.index("\ndone\n")]
    assert "config set auxiliary.compression.provider auto" in loop
    assert "config unset auxiliary.compression.context_length" in loop
    # `config unset` fails on an absent key, which would stop the boot: unset only what is there
    assert loop.index("config get auxiliary.compression.context_length") < loop.index("config unset")
    # the loop that pins the other side tasks to `main` must skip compression, or the two would
    # rewrite each other on every boot
    aux = hook[hook.index("for task in $AUX_TASKS; do"):]
    aux = aux[: aux.index("\ndone\n")]
    assert '[ "$task" = compression ] && continue' in aux
    assert aux.index("compression ] && continue") < aux.index('hermes_config "auxiliary.${task}.provider" main')
    assert hook.index("for task in $AUX_TASKS; do") < hook.index("for COMPRESSION_HOME in")
