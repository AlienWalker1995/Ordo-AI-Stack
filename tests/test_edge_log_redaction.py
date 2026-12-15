"""What the edge writes to its log when a request carries a credential, read from the pinned Caddy
itself: `auth/caddy/Caddyfile` run in a throwaway container, with requests that carry made-up
credentials, first with every upstream down (Caddy answers 502 and writes an error line with the
request in it), then with every upstream answering.

tests/test_caddyfile_invariants.py pins the configuration text; this proves the text does what it
says on the Caddy version the stack runs. The container has no network and publishes no port.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.docker

REPO_ROOT = Path(__file__).resolve().parent.parent
CADDYFILE = REPO_ROOT / "auth" / "caddy" / "Caddyfile"
EDGE_HOSTNAME = "edge.test"

# Every upstream the requests below are routed to, resolved to the container's own loopback.
UPSTREAMS = {"agent": 9119, "model-gateway": 11435, "couchdb": 5984, "oauth2-proxy": 4180, "dashboard": 8080}

# Made-up credentials, one per place a client of this edge can put one. None may reach a log line.
QUERY_TOKEN = "FAKE-QUERY-TOKEN"
QUERY_TICKET = "FAKE-QUERY-TICKET"
QUERY_OAUTH_CODE = "FAKE-OAUTH-CODE"
CREDENTIALS = (
    QUERY_TOKEN, QUERY_TICKET, QUERY_OAUTH_CODE, "FAKE-SESSION-HEADER", "FAKE-SESSION-COOKIE", "FAKE-BEARER",
    "FAKE-X-API-KEY", "FAKE-API-KEY", "FAKE-GATEWAY-KEY", "FAKE-BASIC-LOGIN", "FAKE-SSO-COOKIE",
    "FAKE-PROXY-AUTHORIZATION",
)

FILE_ROUTE = "/api/files/download"

# (what it is, curl arguments). The Hermes site is :8447, an SSO-gated site :8444, the front door :443.
REQUESTS = (
    ("Hermes file route", [
        "-H", "X-Hermes-Session-Token: FAKE-SESSION-HEADER", "-H", "Cookie: session=FAKE-SESSION-COOKIE",
        "-H", "Authorization: Bearer FAKE-BEARER",
        f"https://127.0.0.1:8447{FILE_ROUTE}?path=/tmp/a.txt&token={QUERY_TOKEN}&ticket={QUERY_TICKET}"]),
    ("Hermes socket", [
        "-H", "X-Hermes-Session-Token: FAKE-SESSION-HEADER", f"https://127.0.0.1:8447/api/ws?token={QUERY_TOKEN}"]),
    ("model API", [
        "-H", "Authorization: Bearer FAKE-BEARER", "-H", "X-Api-Key: FAKE-X-API-KEY", "-H", "Api-Key: FAKE-API-KEY",
        "-H", "Proxy-Authorization: Basic FAKE-PROXY-AUTHORIZATION", f"https://{EDGE_HOSTNAME}/llm/v1/models"]),
    ("MCP gateway", ["-H", "X-Litellm-Api-Key: FAKE-GATEWAY-KEY", f"https://{EDGE_HOSTNAME}/mcp"]),
    ("notes sync", ["-H", "Authorization: Basic FAKE-BASIC-LOGIN", f"https://{EDGE_HOSTNAME}/couchdb/notes/_changes"]),
    ("sign-in callback", [f"https://{EDGE_HOSTNAME}/oauth2/callback?code={QUERY_OAUTH_CODE}&state=x"]),
    ("SSO-gated site", ["-H", "Cookie: _oauth2_proxy=FAKE-SSO-COOKIE", "https://127.0.0.1:8444/api/overview"]),
)


def _docker(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return _docker("info", "--format", "{{.ServerVersion}}", timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _pinned_caddy_image() -> str:
    """The image the stack runs, from its one declaration (services/edge/plugin.yaml)."""
    plugin = yaml.safe_load((REPO_ROOT / "services" / "edge" / "plugin.yaml").read_text(encoding="utf-8"))
    return next(service["image"] for service in plugin["services"] if service["name"] == "caddy")


def _wait_until(what: str, ready, seconds: int = 30) -> None:
    deadline = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < deadline, f"{what} after {seconds}s"
        time.sleep(0.5)


def _log_lines(container: str, after: float = 0.0) -> list[dict]:
    """Every line the container wrote (the access log goes to stdout, the rest to stderr), oldest
    first, optionally only those stamped after `after` (Caddy's own `ts`)."""
    logs = _docker("logs", container)
    lines = [json.loads(line) for line in (logs.stdout + logs.stderr).splitlines() if line.strip()]
    return sorted((line for line in lines if line["ts"] > after), key=lambda line: line["ts"])


def _send_requests(container: str) -> list[str]:
    """Send every request from inside the container; the HTTP status of each, in order."""
    statuses = []
    for _name, arguments in REQUESTS:
        sent = _docker("exec", container, "curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}",
                       "--resolve", f"{EDGE_HOSTNAME}:443:127.0.0.1", *arguments)
        statuses.append(sent.stdout.strip())
    return statuses


@pytest.fixture(scope="module")
def edge_log(tmp_path_factory) -> dict:
    """The log lines of both phases: {"down": ..., "up": ...}, each with `statuses` and `lines`."""
    if not _docker_available():
        pytest.skip("docker is not available")
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl for the throwaway TLS certificate")
    certs = tmp_path_factory.mktemp("edge-certs")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={EDGE_HOSTNAME}", "-keyout", str(certs / "tailnet.key"),
                    "-out", str(certs / "tailnet.crt")], check=True, capture_output=True, timeout=60)
    container = f"edgetest-log-redaction-{uuid.uuid4().hex[:8]}"
    add_hosts = [argument for upstream in UPSTREAMS for argument in ("--add-host", f"{upstream}:127.0.0.1")]
    started = _docker(
        "run", "-d", "--name", container, "--network", "none", *add_hosts,
        "-e", f"CADDY_TAILNET_HOSTNAME={EDGE_HOSTNAME}", "-e", f"CADDY_TAILNET_DOMAIN={EDGE_HOSTNAME}",
        "-v", f"{CADDYFILE}:/etc/caddy/Caddyfile:ro", "-v", f"{certs}:/etc/caddy/certs:ro",
        _pinned_caddy_image(), "caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
        timeout=300)
    try:
        assert started.returncode == 0, started.stderr

        def answers(url: str) -> bool:
            return _docker("exec", container, "curl", "-s", "-o", "/dev/null", url).returncode == 0

        _wait_until("the edge did not start", lambda: answers("http://127.0.0.1/healthz"))
        down_statuses = _send_requests(container)
        _wait_until("the error lines were not written",
                    lambda: len(_error_lines(_log_lines(container))) >= len(REQUESTS))
        down_lines = _log_lines(container)
        down_ended = down_lines[-1]["ts"]

        for port in UPSTREAMS.values():
            _docker("exec", "-d", container, "caddy", "respond", "--listen", f"127.0.0.1:{port}", "--body", "ok")
        for port in UPSTREAMS.values():
            _wait_until(f"the stand-in upstream on :{port} did not start",
                        lambda port=port: answers(f"http://127.0.0.1:{port}/"))
        up_statuses = _send_requests(container)
        _wait_until("the access line was not written",
                    lambda: len(_access_lines(_log_lines(container, after=down_ended))) >= 1)
        up_lines = _log_lines(container, after=down_ended)
    finally:
        _docker("rm", "-f", container)
    return {"down": {"statuses": down_statuses, "lines": down_lines},
            "up": {"statuses": up_statuses, "lines": up_lines}}


def _error_lines(lines: list[dict]) -> list[dict]:
    return [line for line in lines if line.get("logger", "").startswith("http.log.error")]


def _access_lines(lines: list[dict]) -> list[dict]:
    return [line for line in lines if line.get("logger", "").startswith("http.log.access")]


def _lines_carrying_a_credential(lines: list[dict]) -> list[str]:
    texts = [json.dumps(line) for line in lines]
    return [text for text in texts if any(credential in text for credential in CREDENTIALS)]


def test_an_unreachable_upstream_is_logged_without_the_request_credentials(edge_log: dict) -> None:
    """Caddy writes one error line per request it could not proxy, with the request in it."""
    down = edge_log["down"]
    assert down["statuses"] == ["502"] * len(REQUESTS), "every upstream is down: each request is a 502"
    errors = _error_lines(down["lines"])
    assert len(errors) == len(REQUESTS), "one error line per failed request"
    assert not _lines_carrying_a_credential(down["lines"])
    for line in errors:
        request = line["request"]
        assert "headers" not in request, f"an error line carries request headers: {line}"
        assert "?" not in request["uri"] or request["uri"].endswith("?REDACTED"), (
            f"an error line carries a query string: {line}")
    # What the line is for stays: which route failed, for which client, and why.
    hermes = next(line for line in errors if line["request"]["uri"].startswith(FILE_ROUTE))
    assert hermes["request"]["uri"] == f"{FILE_ROUTE}?REDACTED"
    assert hermes["request"]["method"] == "GET" and hermes["request"]["remote_ip"]
    assert hermes["status"] == 502 and "connection refused" in hermes["msg"]


def test_a_served_request_is_logged_without_the_request_credentials(edge_log: dict) -> None:
    up = edge_log["up"]
    assert up["statuses"] == ["200"] * len(REQUESTS), "every upstream answers: each request is a 200"
    assert not _error_lines(up["lines"])
    assert not _lines_carrying_a_credential(up["lines"])


@pytest.mark.parametrize(("phase", "status"), [("down", 502), ("up", 200)])
def test_the_file_route_access_line_is_still_written_with_its_path(edge_log: dict, phase: str, status: int) -> None:
    """The Hermes site's record of its file routes: one line for the file route, none for the
    socket, the path that was read still in it, the token and the ticket replaced."""
    access = _access_lines(edge_log[phase]["lines"])
    assert len(access) == 1, "only the file route is logged, once"
    line = access[0]
    assert line["status"] == status
    assert line["request"]["uri"] == f"{FILE_ROUTE}?path=%2Ftmp%2Fa.txt&ticket=REDACTED&token=REDACTED"
    assert line["request"]["method"] == "GET" and line["request"]["remote_ip"]
    assert "X-Hermes-Session-Token" not in line["request"]["headers"]
    assert line["request"]["headers"]["Cookie"] == ["REDACTED"]
    assert line["request"]["headers"]["Authorization"] == ["REDACTED"]
