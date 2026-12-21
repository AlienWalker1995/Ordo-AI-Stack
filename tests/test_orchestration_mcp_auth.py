"""The orchestration MCP server answers the gateway alone. It holds the ops-controller token, so an
open port let any container on its networks run its tools, past the gateway's tool allowlist."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1] / "services" / "orchestration"


@pytest.fixture
def server(monkeypatch):
    """server.py with a stand-in for the `mcp` package, which is not a CI test dependency."""
    class FastMCP:
        def __init__(self, *_args, **_kwargs):
            pass

        def tool(self):
            return lambda function: function

    module = types.ModuleType("mcp.server.fastmcp")
    module.FastMCP = FastMCP
    for name in ("mcp", "mcp.server"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", module)
    monkeypatch.syspath_prepend(str(SERVICE))
    monkeypatch.setenv("ORCHESTRATION_MCP_TOKEN", "right")
    spec = importlib.util.spec_from_file_location("orchestration_server_under_test", SERVICE / "server.py")
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _status(app, scope) -> int | None:
    sent = []

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, None, send))
    return next((m["status"] for m in sent if m["type"] == "http.response.start"), None)


@pytest.mark.parametrize("headers, status", [
    ([], 401),
    ([(b"authorization", b"Bearer wrong")], 401),
    ([(b"authorization", b"right")], 401),
    ([(b"authorization", "Bearer r\u00efght".encode())], 401),
    ([(b"authorization", b"Bearer right")], 200),
])
def test_a_request_needs_the_gateways_token(server, headers, status):
    async def inner(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})

    app = server.require_token(inner, "right")
    assert _status(app, {"type": "http", "headers": headers}) == status


def test_startup_events_still_reach_the_app(server):
    seen = []

    async def inner(scope, _receive, _send):
        seen.append(scope["type"])

    _status(server.require_token(inner, "right"), {"type": "lifespan"})
    assert seen == ["lifespan"]


def test_it_refuses_to_start_without_a_token(server):
    with pytest.raises(SystemExit, match="ORCHESTRATION_MCP_TOKEN"):
        server.require_token(None, "")
