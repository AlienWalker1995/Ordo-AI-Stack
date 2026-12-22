"""Hermes' Docker access, checked against the running stack.

The agent container (`agent`) has the control plane's guarded Docker socket, and its unprivileged hermes
user can use it: it runs containers, and cannot reach the host through them (docs/runbooks/bounded-hermes.md).
The Hermes Webapp (web UI and desktop apps) is served by the gateway in the same container, so its
sessions have the same access. It reaches ops-controller.

These are live checks (`docker exec` / `docker inspect`); they skip when the containers are not up.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

# Live checks: run by CI's docker job against a real bring-up, skipped where nothing is running.
pytestmark = pytest.mark.docker

# Container names are "<compose project>-<service>-1"; the service that runs
# the Hermes agent is `agent` (renamed from hermes-gateway). Derive the
# project prefix from COMPOSE_PROJECT_NAME so a project rename doesn't
# silently re-break this suite into a permanent skip.
COMPOSE_PROJECT_NAME = os.environ.get("COMPOSE_PROJECT_NAME", "ordo")
GATEWAY = f"{COMPOSE_PROJECT_NAME}-agent-1"


def _container_running(name: str) -> bool:
    try:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True, text=True,
        )
    except OSError:  # no docker CLI on this machine: nothing is running
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def _docker_exec(container: str, *cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", container, *cmd],
        capture_output=True, text=True,
    )


def _inspect(container: str) -> dict:
    r = subprocess.run(
        ["docker", "inspect", container],
        capture_output=True, text=True, check=True,
    )
    return json.loads(r.stdout)[0]


def _logs(container: str) -> str:
    # Hermes prints a Unicode banner: decode as UTF-8 whatever this machine's locale is.
    r = subprocess.run(["docker", "logs", container], capture_output=True, encoding="utf-8", errors="replace")
    return r.stdout + r.stderr


@pytest.fixture(scope="module")
def gateway() -> str:
    if not _container_running(GATEWAY):
        pytest.skip(f"{GATEWAY} not running; bring the stack up to run this suite")
    return GATEWAY


def _docker_as_hermes(gateway: str, *arguments: str) -> subprocess.CompletedProcess:
    return _docker_exec(gateway, "/command/s6-setuidgid", "hermes", "docker", *arguments)


def test_hermes_can_run_a_container(gateway: str):
    """A real Docker call made as the hermes user, the way the gateway makes it."""
    image = _inspect(gateway)["Config"]["Image"]
    r = _docker_as_hermes(gateway, "run", "--rm", "--network", "none", "--entrypoint", "echo", image, "it works")
    assert r.stdout.strip() == "it works", f"Hermes can no longer run Docker: {r.stderr.strip()!r}"


@pytest.mark.parametrize("arguments", [
    ("run", "--rm", "-v", "/:/host", "IMAGE", "true"),
    ("run", "--rm", "-v", "/var/run/docker.sock:/s", "IMAGE", "true"),
    ("run", "--rm", "--privileged", "IMAGE", "true"),
    ("exec", f"{COMPOSE_PROJECT_NAME}-ops-controller-1", "id"),
    ("restart", GATEWAY),
    ("volume", "rm", f"{COMPOSE_PROJECT_NAME}_hermes-home"),
])
def test_hermes_cannot_reach_the_host_or_end_the_stack(gateway: str, arguments):
    # Without the guard each probe acts on the real engine: run on a stack in use, `restart` restarted
    # its agent mid-work (2026-12-21). Only CI's docker job, on a stack of its own, sets this.
    if os.environ.get("ORDO_REQUIRE_DOCKER") != "1":
        pytest.skip("these probes restart the agent or remove its home wherever the guard is missing; "
                    "they run in CI's docker job (ORDO_REQUIRE_DOCKER=1) only")
    image = _inspect(gateway)["Config"]["Image"]
    r = _docker_as_hermes(gateway, *(image if a == "IMAGE" else a for a in arguments))
    assert r.returncode != 0 and "refused by the Ordo Docker guard" in r.stderr, r.stdout + r.stderr


def test_hermes_does_not_hold_the_engines_socket(gateway: str):
    assert not [m for m in _inspect(gateway)["Mounts"] if m["Source"].endswith(".sock")]


def test_the_gateway_serves_the_webapp(gateway: str):
    """With the Webapp enabled the gateway itself serves it: answering, behind sign-in, reporting
    the gateway as running (what the desktop apps show), with upstream's deprecated s6 `dashboard`
    service down."""
    env = dict(e.split("=", 1) for e in _inspect(gateway)["Config"]["Env"])
    if not env.get("ORDO_HERMES_WEBAPP_PUBLIC_URL"):
        pytest.skip("the hermes-dashboard plugin is not enabled in this stack")
    r = _docker_exec(gateway, "/command/s6-svstat", "-u", "/run/service/dashboard")
    assert r.stdout.strip() == "false", f"the deprecated s6 dashboard service is up: {r.stdout or r.stderr!r}"
    r = _docker_exec(gateway, "curl", "-fsS", f"http://localhost:{env['ORDO_HERMES_WEBAPP_PORT']}/api/status")
    assert r.returncode == 0, f"the Webapp does not answer: {r.stderr!r}"
    status = json.loads(r.stdout)
    assert status["gateway_running"] is True, "the Webapp reports the gateway stopped"
    assert status["auth_required"] is True, "the Webapp is on the project network without sign-in"


# Boots before the stack's hook (50-ordo) and after upstream's config seeding (01-hermes-setup): it
# leaves the home as a stack with the Webapp on would, so the hook has a Webapp to switch off.
SEED_A_WEBAPP_BLOCK = """#!/command/with-contenv sh
set -eu
for setting in "enabled true" "host 0.0.0.0" "port {port}"; do
    /command/s6-setuidgid hermes /opt/hermes/.venv/bin/hermes config set "webapp.${{setting% *}}" "${{setting#* }}" >/dev/null
done
echo "[test] seeded a webapp block"
"""
GATEWAY_START_TIMEOUT_SECONDS = 420


def test_switching_the_plugin_off_takes_the_webapp_off_the_network(gateway: str, tmp_path):
    """A home that served the Webapp, booted with the hermes-dashboard plugin off: the boot hook
    switches Hermes's Webapp off, so the gateway starts with nothing listening on the Webapp's
    port. Without that, switching the plugin off would leave the Webapp on the project network,
    with a healthcheck that no longer looks at it."""
    running = _inspect(gateway)
    env = dict(e.split("=", 1) for e in running["Config"]["Env"])
    port = env.get("ORDO_HERMES_WEBAPP_PORT", "9119")
    seed = tmp_path / "40-seed-webapp"
    seed.write_text(SEED_A_WEBAPP_BLOCK.format(port=port), encoding="utf-8", newline="\n")
    seed.chmod(0o755)
    name = f"{COMPOSE_PROJECT_NAME}-test-webapp-off-{os.getpid()}"
    subprocess.run(
        ["docker", "run", "-d", "--name", name,
         # The two values the hook refuses to boot without; neither is used by this test.
         "-e", "LITELLM_KEY_HERMES=test-key-not-used-0000000000", "-e", "LLAMACPP_CTX_SIZE=8192",
         "-v", f"{seed}:/etc/cont-init.d/40-seed-webapp:ro",
         running["Config"]["Image"], "gateway", "run"],
        capture_output=True, text=True, check=True)
    try:
        deadline = time.monotonic() + GATEWAY_START_TIMEOUT_SECONDS
        # Upstream's setup hook writes gateway_state.json before the gateway exists; the gateway
        # itself adds its pid, which is the sign it has started (after every boot hook).
        while '"pid"' not in _docker_exec(name, "cat", "/opt/data/gateway_state.json").stdout:
            assert _container_running(name), f"the agent stopped during boot: {_logs(name)[-2000:]}"
            assert time.monotonic() < deadline, f"the gateway did not start: {_logs(name)[-2000:]}"
            time.sleep(5)
        assert "[test] seeded a webapp block" in _logs(name), "the seed hook did not run, so this proves nothing"
        r = _docker_exec(name, "/command/s6-setuidgid", "hermes",
                         "/opt/hermes/.venv/bin/hermes", "config", "get", "webapp.enabled")
        assert r.stdout.strip() == "false", f"the boot hook left the Webapp enabled: {r.stdout!r} {r.stderr!r}"
        r = _docker_exec(name, "curl", "-s", "-o", "/dev/null", "--max-time", "5", f"http://localhost:{port}/api/status")
        assert r.returncode == 7, f"something answers on the Webapp's port (curl exit {r.returncode}, 7 = refused)"
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True, text=True)


def test_hermes_can_reach_ops_controller(gateway: str):
    """The whole point of Task 8: Hermes must still be able to call
    ops-controller for privileged verbs. A simple GET /health from inside
    hermes-gateway proves the network path is intact."""
    r = _docker_exec(gateway, "curl", "-fsS", "http://ops-controller:9000/health")
    assert r.returncode == 0, (
        f"FAIL: hermes-gateway cannot reach ops-controller — stderr: {r.stderr!r}"
    )


def test_ops_controller_token_present_in_hermes_env(gateway: str):
    """Hermes must have OPS_CONTROLLER_TOKEN in its env so OpsClient can
    authenticate to ops-controller. The compose `:?` failsafe should make
    this impossible to forget at boot, but verify on the running container."""
    parsed = _inspect(gateway)
    env = parsed["Config"]["Env"]
    has_token = any(e.startswith("OPS_CONTROLLER_TOKEN=") for e in env)
    assert has_token, "FAIL: OPS_CONTROLLER_TOKEN missing from hermes-gateway env"
    has_url = any(e.startswith("OPS_CONTROLLER_URL=") for e in env)
    assert has_url, "FAIL: OPS_CONTROLLER_URL missing from hermes-gateway env"
