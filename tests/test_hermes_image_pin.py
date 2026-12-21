"""The agent image's upstream pin, and the Hermes policy the image carries over every home.

Structural tests: they read services/hermes/Dockerfile and the managed config it installs. What
the built image does with them (the version it reports, the config migration, the managed scope
winning over a home's own config.yaml) is exercised by booting the image, not here.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

HERMES_DIR = Path(__file__).resolve().parent.parent / "services" / "hermes"
DOCKERFILE = (HERMES_DIR / "Dockerfile").read_text(encoding="utf-8")

UPSTREAM_IMAGE = "nousresearch/hermes-agent"


def test_the_upstream_image_is_pinned_by_release_tag_and_digest() -> None:
    """A release tag says which Hermes this is and the digest says which bytes. A rolling tag
    (`latest`, `stable`, `main`) would let the next build pull a different Hermes."""
    bases = re.findall(rf"^FROM ({re.escape(UPSTREAM_IMAGE)}\S*)$", DOCKERFILE, flags=re.MULTILINE)
    assert len(bases) == 1, f"expected one {UPSTREAM_IMAGE} base image, found {bases}"
    assert re.fullmatch(rf"{re.escape(UPSTREAM_IMAGE)}:v\d+\.\d+\.\d+@sha256:[0-9a-f]{{64}}", bases[0]), (
        f"{bases[0]} is not <image>:v<major>.<minor>.<patch>@sha256:<digest>")


def test_the_documented_pin_names_the_release_the_build_uses() -> None:
    """The comment that tells a reader which release is pinned must not lag the FROM line."""
    built = re.search(rf"^FROM {re.escape(UPSTREAM_IMAGE)}:(v[\d.]+)@", DOCKERFILE, flags=re.MULTILINE)
    documented = re.search(rf"^# Upstream pin: {re.escape(UPSTREAM_IMAGE)}:(v[\d.]+) \(\d{{4}}-\d{{2}}-\d{{2}}\)",
                           DOCKERFILE, flags=re.MULTILINE)
    assert built and documented, "the Dockerfile no longer states its upstream pin in both places"
    assert documented.group(1) == built.group(1)


def test_the_build_checks_the_pinned_commit_against_the_image() -> None:
    """HERMES_PINNED_SHA is a full commit, and the build fails when the base image was built from
    another one, so the tag, the digest and the commit cannot disagree."""
    assert re.search(r"^ARG HERMES_PINNED_SHA=[0-9a-f]{40}$", DOCKERFILE, flags=re.MULTILINE)
    check = [line for line in DOCKERFILE.splitlines() if "/etc/hermes/image-provenance.json" in line and "RUN" in line]
    assert len(check) == 1 and '"$HERMES_PINNED_SHA"' in check[0], "the provenance assertion is gone"


MANAGED = yaml.safe_load((HERMES_DIR / "managed-config.yaml").read_text(encoding="utf-8"))


def test_the_managed_config_holds_exactly_the_stack_policy() -> None:
    """Every value the image pins over every home, and nothing else: a new managed key is a policy
    decision, so it must show up here."""
    assert MANAGED == {
        "agent": {"disabled_toolsets": ["connections"]},
        "plugins": {"auto_apply": False},
        "security": {"require_https_downloads": True},
        "hooks_auto_accept": True,
        "hooks": {"pre_tool_call": [{
            "matcher": "terminal|execute_code|write_file|patch",
            "command": "/opt/hermes/.venv/bin/python -I /opt/ordo/hermes_guard.py",
            "timeout": 10,
            "fail_closed": True,
        }]},
    }


def test_the_managed_config_turns_plugin_auto_update_off_and_requires_https_downloads() -> None:
    """Every version in the stack is pinned in the repo, so nothing in a Hermes home may update
    itself, and nothing is downloaded over plain http. Upstream's defaults are the opposite
    (plugins.auto_apply on, security.require_https_downloads off)."""
    assert MANAGED["plugins"]["auto_apply"] is False
    assert MANAGED["security"]["require_https_downloads"] is True


def test_the_managed_config_keeps_the_agent_from_installing_mcp_servers_into_itself() -> None:
    """Every MCP server goes through the model gateway. Since Hermes 1.0.4 the `connections`
    toolset (its one tool, manage_connections) is on by default and can install a plain MCP server
    into a home's mcp_servers after a chat approval. Hermes has no per-tool or per-action switch, so
    the whole toolset is disabled. Hermes merges lists by replacement, so this list is the effective
    agent.disabled_toolsets of every home: it must stay a list of toolset names that includes
    `connections`."""
    disabled = MANAGED["agent"]["disabled_toolsets"]
    assert isinstance(disabled, list) and all(isinstance(name, str) for name in disabled)
    assert "connections" in disabled


def test_the_image_installs_the_managed_config_where_only_root_can_change_it() -> None:
    """/etc/hermes/config.yaml is Hermes's managed scope: laid over the config of every home,
    profiles included. Root-owned and not writable by the agent's user."""
    lines = DOCKERFILE.splitlines()
    assert "COPY managed-config.yaml /etc/hermes/config.yaml" in lines
    assert "--chown" not in " ".join(line for line in lines if "managed-config.yaml" in line)
    modes = [line for line in lines if "chmod 0644" in line]
    assert any("/etc/hermes/config.yaml" in line for line in modes), "the managed config's mode is not set to 0644"


def test_the_boot_hook_does_not_write_the_managed_keys_into_a_home() -> None:
    """One source for each value: Hermes refuses `config set` on a managed key, and with the
    image's boot policy (S6_BEHAVIOUR_IF_STAGE2_FAILS=2) a refused write would stop the boot."""
    hook = (HERMES_DIR / "ordo-init.sh").read_text(encoding="utf-8")
    for key in ("plugins.auto_apply", "security.require_https_downloads", "agent.disabled_toolsets"):
        assert key not in hook, f"{key} is set by the managed config, not by the boot hook"
