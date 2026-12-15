"""The bambu-printer-mcp server over real streamable HTTP: the tools registered with the MCP SDK,
and the container's health probe answering while a tool call is still waiting on the printer.

The MCP SDK is a service dependency, not a CI test dependency (as in the comfyui-mcp tests), so this
module runs where `mcp` is installed and skips elsewhere.
"""
from __future__ import annotations

import copy
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("mcp.server.fastmcp",
                    reason="local-only: mcp is a bambu-printer-mcp service dependency, not installed in CI")
uvicorn = pytest.importorskip("uvicorn")

SERVICE = Path(__file__).resolve().parents[1] / "services" / "bambu-printer-mcp"
sys.path.insert(0, str(SERVICE))

from bambu_printer import link as link_module  # noqa: E402
from bambu_printer import mcp_tools  # noqa: E402
from bambu_printer import tools as tools_module  # noqa: E402
from bambu_printer.config import load_config  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

from bambu_printer_fakes import ACCESS_CODE, IDLE_STATE, SERIAL, SimulatedPrinter  # noqa: E402

# The default MCP probe (ordo/render/compose.py MCP_DEFAULT_PROBE): any HTTP answer within 5
# seconds is healthy; a GET on a streamable-HTTP endpoint is answered with an HTTP error status.
PROBE_TIMEOUT_SECONDS = 5


class Link:
    def __init__(self, simulated: SimulatedPrinter) -> None:
        self.session = link_module.PrinterSession(self._publish)
        self._simulated = simulated
        self.session.mark_connected()
        self.session.handle_message({"print": copy.deepcopy(IDLE_STATE)})

    def _publish(self, request: dict) -> None:
        for report in self._simulated.answer(request):
            self.session.handle_message(report)

    def connection(self) -> dict:
        return {"connected": True, "detail": "", "serial": SERIAL}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    """A running server whose printer ignores the chamber light: set_chamber_light then waits the
    whole confirm timeout, as a tool does while it waits on a slow printer."""
    files = tmp_path / "files"
    files.mkdir()
    config = load_config({"BAMBU_HOST": "192.0.2.10", "BAMBU_MODEL": "P1S", "BAMBU_SERIAL": SERIAL,
                          "BAMBU_STATE_DIR": str(tmp_path), "BAMBU_FILES_DIR": str(files)}, ACCESS_CODE)
    simulated = SimulatedPrinter()
    simulated.silent.add("ledctrl")
    tools = tools_module.PrinterTools(config, Link(simulated), confirm_timeout=3)
    mcp = FastMCP("bambu-printer-test", stateless_http=True)
    mcp_tools.register(mcp, tools, tools_module.ALL_TOOLS)
    port = _free_port()
    uvicorn_server = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(), host="127.0.0.1", port=port,
                                                   log_level="warning"))
    thread = threading.Thread(target=uvicorn_server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not uvicorn_server.started:
        assert time.monotonic() < deadline, "the test server did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}/mcp"
    uvicorn_server.should_exit = True
    thread.join(10)


def _call_tool(url: str, name: str, arguments: dict) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(request, timeout=30) as response:
        text = response.read().decode()
    data_lines = [line[len("data:"):] for line in text.splitlines() if line.startswith("data:")]
    return json.loads(data_lines[-1] if data_lines else text)


def _probe(url: str) -> float:
    """The default probe's request; returns how long the answer took."""
    started = time.monotonic()
    try:
        urllib.request.urlopen(url, timeout=PROBE_TIMEOUT_SECONDS)
    except urllib.error.HTTPError:
        pass
    return time.monotonic() - started


def test_every_enabled_tool_is_listed_with_its_arguments(server):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    request = urllib.request.Request(server, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(request, timeout=10) as response:
        text = response.read().decode()
    listed = json.loads([line[5:] for line in text.splitlines() if line.startswith("data:")][-1])
    by_name = {tool["name"]: tool for tool in listed["result"]["tools"]}
    assert set(by_name) == set(tools_module.ALL_TOOLS)
    assert set(by_name["jog_axis"]["inputSchema"]["required"]) == {"axis", "distance_mm"}
    assert by_name["get_status"]["annotations"]["readOnlyHint"] is True
    assert by_name["send_gcode"]["annotations"]["readOnlyHint"] is False


def test_the_health_probe_answers_while_a_tool_waits_on_the_printer(server):
    outcome: dict = {}

    def slow_call() -> None:
        outcome["response"] = _call_tool(server, "set_chamber_light", {"on": True})

    caller = threading.Thread(target=slow_call)
    started = time.monotonic()
    caller.start()
    time.sleep(0.5)                                         # the call is now waiting on the printer
    probe_seconds = _probe(server)
    assert caller.is_alive(), "the tool call should still be waiting when the probe asks"
    caller.join(30)
    assert probe_seconds < 1, f"the probe took {probe_seconds:.1f} s while a tool call was waiting"
    assert time.monotonic() - started >= 3                  # the call did wait the whole confirm timeout
    result = outcome["response"]["result"]
    assert result["isError"] is True and "ledctrl" in result["content"][0]["text"]


def test_a_tool_runs_off_the_event_loop_and_still_returns_its_result(server):
    response = _call_tool(server, "get_status", {})
    assert response["result"]["isError"] is False
    assert json.loads(response["result"]["content"][0]["text"])["state"] == "IDLE"
