"""The self-authenticating sites (Hermes :8447, Immich :8451) compress at the edge, read from the
pinned Caddy itself: `auth/caddy/Caddyfile` run in a throwaway container, in front of a stand-in
upstream, on an internal network with no route out and no published port.

What must hold: JSON and JS reach the client compressed, images and video do not, a server-sent
event stream still arrives one event at a time (compression must not hold it back), and a
WebSocket upgrade still passes through.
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
# python:3.12-alpine, pinned by digest. Runs the stand-in upstream and the client.
PYTHON_IMAGE = "python@sha256:bc21b0346f531d55bcf3759f1f03df668fa0f0ba6bb1f5fa50f395f9dd680ea7"
SITES = {"hermes": "https://edge:8447", "immich": "https://edge:8451"}

# The stand-in for agent:9119 and immich-server:2283. /events sends one event, waits 3 s, sends
# another: an edge that buffered the stream would deliver the first one only after the wait.
UPSTREAM = r'''
import json, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from threading import Thread

BIG_JSON = json.dumps({"messages": [{"role": "assistant", "content": "a long chat line " * 20}] * 500}).encode()

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def _send(self, content_type, body):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        if self.path == "/api/messages":
            self._send("application/json", BIG_JSON)
        elif self.path == "/assets/app.js":
            self._send("text/javascript", b"console.log('a bundle line');\n" * 4000)
        elif self.path == "/photo.jpg":
            self._send("image/jpeg", bytes(range(256)) * 400)
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for n, pause in ((1, 3), (2, 0)):
                event = f"data: event {n}\n\n".encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
                self.wfile.flush()
                time.sleep(pause)
            self.wfile.write(b"0\r\n\r\n")
        elif self.path == "/api/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
            self.end_headers()
            self.close_connection = True
        else:
            self._send("text/plain", b"ok")
    def log_message(self, *args):
        pass

for port in (9119, 2283):
    Thread(target=ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever, daemon=True).start()
while True:
    time.sleep(60)
'''

# Run in the stand-in container against the edge. Prints one JSON object with what it saw.
CLIENT = r'''
import http.client, json, ssl, sys, time, zlib

host, port = sys.argv[1], int(sys.argv[2])
context = ssl._create_unverified_context()

def get(path, headers):
    connection = http.client.HTTPSConnection(host, port, context=context, timeout=30)
    connection.request("GET", path, headers=headers)
    return connection, connection.getresponse()

seen = {}
for path in ("/api/messages", "/assets/app.js", "/photo.jpg"):
    connection, response = get(path, {"Accept-Encoding": "gzip"})
    body = response.read()
    seen[path] = {"status": response.status, "encoding": response.getheader("Content-Encoding"),
                  "wire_bytes": len(body)}
    connection.close()

# The stream: when does the first event arrive, decompressed, relative to the request?
started = time.monotonic()
connection, response = get("/events", {"Accept-Encoding": "gzip", "Accept": "text/event-stream"})
encoding = response.getheader("Content-Encoding")
inflate = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
text, first_event_s = "", None
while True:
    chunk = response.read1(65536)
    if not chunk:
        break
    text += (inflate.decompress(chunk) if inflate else chunk).decode()
    if first_event_s is None and "event 1" in text:
        first_event_s = time.monotonic() - started
seen["/events"] = {"status": response.status, "encoding": encoding, "first_event_s": first_event_s,
                   "complete": "event 1" in text and "event 2" in text}
connection.close()

connection, response = get("/api/ws", {"Accept-Encoding": "gzip", "Connection": "Upgrade", "Upgrade": "websocket",
                                       "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="})
seen["/api/ws"] = {"status": response.status, "encoding": response.getheader("Content-Encoding")}
print(json.dumps(seen))
'''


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


def _wait_until(what: str, ready, seconds: int = 60) -> None:
    deadline = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < deadline, f"{what} after {seconds}s"
        time.sleep(0.5)


@pytest.fixture(scope="module")
def seen(tmp_path_factory) -> dict[str, dict]:
    """What the client saw on each site: {"hermes": {path: ...}, "immich": {path: ...}}."""
    if not _docker_available():
        pytest.skip("docker is not available")
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl for the throwaway TLS certificate")
    work = tmp_path_factory.mktemp("edge-compression")
    certs = work / "certs"
    certs.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=edge",
                    "-keyout", str(certs / "tailnet.key"), "-out", str(certs / "tailnet.crt")],
                   check=True, capture_output=True, timeout=60)
    (work / "upstream.py").write_text(UPSTREAM, encoding="utf-8")
    (work / "client.py").write_text(CLIENT, encoding="utf-8")

    suffix = uuid.uuid4().hex[:8]
    network, edge, upstream = f"edgetest-net-{suffix}", f"edgetest-edge-{suffix}", f"edgetest-up-{suffix}"
    try:
        assert _docker("network", "create", "--internal", network).returncode == 0
        started = _docker("run", "-d", "--name", upstream, "--network", network,
                          "--network-alias", "agent", "--network-alias", "immich-server",
                          "-v", f"{work}:/work:ro", PYTHON_IMAGE, "python", "/work/upstream.py", timeout=300)
        assert started.returncode == 0, started.stderr
        started = _docker("run", "-d", "--name", edge, "--network", network, "--network-alias", "edge",
                          "-e", "CADDY_TAILNET_HOSTNAME=edge", "-e", "CADDY_TAILNET_DOMAIN=edge",
                          "-v", f"{CADDYFILE}:/etc/caddy/Caddyfile:ro", "-v", f"{certs}:/etc/caddy/certs:ro",
                          _pinned_caddy_image(), "caddy", "run", "--config", "/etc/caddy/Caddyfile",
                          "--adapter", "caddyfile", timeout=300)
        assert started.returncode == 0, started.stderr
        _wait_until("the edge did not start",
                    lambda: _docker("exec", edge, "wget", "-q", "-O", "/dev/null", "http://127.0.0.1/healthz").returncode == 0)
        results = {}
        for site, url in SITES.items():
            host, port = url.removeprefix("https://").split(":")
            ran = _docker("exec", upstream, "python", "/work/client.py", host, port, timeout=120)
            assert ran.returncode == 0, ran.stderr
            results[site] = json.loads(ran.stdout)
        return results
    finally:
        _docker("rm", "-f", edge, upstream)
        _docker("network", "rm", network)


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("path", ["/api/messages", "/assets/app.js"])
def test_text_responses_are_compressed(seen: dict, site: str, path: str) -> None:
    response = seen[site][path]
    assert response["status"] == 200
    assert response["encoding"] == "gzip", f"{site} {path} reached the client uncompressed"


@pytest.mark.parametrize("site", SITES)
def test_images_are_not_recompressed(seen: dict, site: str) -> None:
    response = seen[site]["/photo.jpg"]
    assert response["status"] == 200 and response["encoding"] is None


@pytest.mark.parametrize("site", SITES)
def test_an_event_stream_is_not_held_back(seen: dict, site: str) -> None:
    """The upstream waits 3 s between its two events: the first one must arrive before the wait ends."""
    stream = seen[site]["/events"]
    assert stream["status"] == 200 and stream["complete"]
    assert stream["encoding"] == "gzip", "the stream is compressed too, so this proves compression does not buffer it"
    assert stream["first_event_s"] is not None and stream["first_event_s"] < 2, (
        f"{site}: the first event arrived after {stream['first_event_s']}s, so compression buffered the stream")


@pytest.mark.parametrize("site", SITES)
def test_a_websocket_upgrade_passes_through(seen: dict, site: str) -> None:
    upgrade = seen[site]["/api/ws"]
    assert upgrade["status"] == 101 and upgrade["encoding"] is None
