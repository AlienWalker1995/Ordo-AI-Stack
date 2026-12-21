"""What an upstream receives from the edge, read from the pinned Caddy itself: the sign-in cookie
stays at the edge, and an identity header a client sent never arrives.

tests/test_caddyfile_invariants.py pins the configuration text; this proves the text does what it
says on the Caddy version the stack runs. Same throwaway container as the log redaction test: no
network, no published port, every upstream a stand-in on the container's own loopback.
"""
from __future__ import annotations

import shutil
import subprocess
import uuid

import pytest
from tests.test_edge_log_redaction import (
    CADDYFILE,
    EDGE_HOSTNAME,
    UPSTREAMS,
    _docker,
    _docker_available,
    _pinned_caddy_image,
    _wait_until,
)

pytestmark = pytest.mark.docker

SESSION = "FAKE-SSO-SESSION"
OPERATOR = "operator@edge.test"

# The stand-ins: oauth2-proxy names the operator only for a request that carries the session
# cookie (so the test also proves the cookie still reaches it); every app answers with the
# identity and the cookies it was handed.
STAND_INS = f"""{{
    admin off
    auto_https off
}}
:4180 {{
    @signed_in header_regexp Cookie _oauth2_proxy={SESSION}
    header @signed_in X-Auth-Request-Email {OPERATOR}
    respond 202
}}
{", ".join(f":{port}" for name, port in UPSTREAMS.items() if name != "oauth2-proxy")} {{
    respond "email=[{{header.X-Forwarded-Email}}] user=[{{header.X-Forwarded-User}}] cookie=[{{header.Cookie}}]"
}}
"""

COOKIES = f"Cookie: theme=dark; _oauth2_proxy={SESSION}; _oauth2_proxy_1=FAKE-SECOND-HALF; _oauth2_proxy_csrf_ab=FAKE-CSRF"
FORGED = ["-H", "X-Forwarded-Email: forged@edge.test", "-H", "X-Forwarded-User: forged",
          "-H", "X-Forwarded-Preferred-Username: forged", "-H", "X-Auth-Request-Email: forged@edge.test"]


@pytest.fixture(scope="module")
def ask(tmp_path_factory):
    """ask(*curl arguments) -> what the stand-in upstream says it received."""
    if not _docker_available():
        pytest.skip("docker is not available")
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl for the throwaway TLS certificate")
    work = tmp_path_factory.mktemp("edge-identity")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={EDGE_HOSTNAME}", "-keyout", str(work / "tailnet.key"),
                    "-out", str(work / "tailnet.crt")], check=True, capture_output=True, timeout=60)
    (work / "stand-ins.caddyfile").write_text(STAND_INS, encoding="utf-8", newline="\n")
    container = f"edgetest-identity-{uuid.uuid4().hex[:8]}"
    add_hosts = [argument for upstream in UPSTREAMS for argument in ("--add-host", f"{upstream}:127.0.0.1")]
    started = _docker(
        "run", "-d", "--name", container, "--network", "none", *add_hosts,
        "-e", f"CADDY_TAILNET_HOSTNAME={EDGE_HOSTNAME}", "-e", f"CADDY_TAILNET_DOMAIN={EDGE_HOSTNAME}",
        "-v", f"{CADDYFILE}:/etc/caddy/Caddyfile:ro", "-v", f"{work}:/etc/caddy/certs:ro",
        _pinned_caddy_image(), "caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
        timeout=300)
    try:
        assert started.returncode == 0, started.stderr

        def answers(url: str) -> bool:
            return _docker("exec", container, "curl", "-s", "-o", "/dev/null", url).returncode == 0

        _wait_until("the edge did not start", lambda: answers("http://127.0.0.1/healthz"))
        _docker("exec", "-d", container, "caddy", "run", "--config", "/etc/caddy/certs/stand-ins.caddyfile",
                "--adapter", "caddyfile")
        for port in UPSTREAMS.values():
            _wait_until(f"the stand-in upstream on :{port} did not start",
                        lambda port=port: answers(f"http://127.0.0.1:{port}/"))

        def ask(*arguments: str) -> str:
            sent = _docker("exec", container, "curl", "-sk", "--resolve", f"{EDGE_HOSTNAME}:443:127.0.0.1",
                           *arguments)
            assert sent.returncode == 0, sent.stderr
            return sent.stdout

        yield ask
    finally:
        _docker("rm", "-f", container)


def test_a_signed_in_request_reaches_the_app_with_its_identity_and_without_the_session(ask) -> None:
    received = ask("-H", COOKIES, *FORGED, "https://127.0.0.1:8444/api/overview")
    assert f"email=[{OPERATOR}]" in received, "oauth2-proxy no longer sees the session cookie"
    assert "user=[]" in received, "a client-sent X-Forwarded-User reached the dashboard"
    assert "FAKE" not in received and "theme=dark" in received, received


def test_an_identity_a_client_sent_never_reaches_the_app(ask) -> None:
    """No session: the stand-in oauth2-proxy names nobody, so anything that arrives is forged."""
    assert "email=[] user=[]" in ask(*FORGED, "https://127.0.0.1:8444/api/overview")


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8447/api/status",                # an app that signs its users in itself
    f"https://{EDGE_HOSTNAME}/llm/v1/models",
    f"https://{EDGE_HOSTNAME}/mcp",
    f"https://{EDGE_HOSTNAME}/couchdb/notes/_changes",
])
def test_the_session_cookie_stays_at_the_edge(ask, url: str) -> None:
    received = ask("-H", COOKIES, "-H", "Authorization: Basic FAKE-LOGIN", url)
    assert "theme=dark" in received and "FAKE-SSO" not in received and "FAKE-SECOND" not in received, received
