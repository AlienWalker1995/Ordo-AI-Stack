#!/usr/bin/env python3
"""MCP server for one Bambu Lab printer on the local network (see README.md).

This file only wires things together: it reads the configuration, starts the link to the printer
and registers the tools of `bambu_printer.tools.PrinterTools` with the MCP SDK: every tool, or only
those named in `BAMBU_ALLOWED_TOOLS`.
"""
from __future__ import annotations

import logging
import os
import tempfile

from bambu_printer.config import load_config
from bambu_printer.link import PrinterLink
from bambu_printer.tools import READ_ONLY_TOOLS, PrinterTools, enabled_tools
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from secret_env import read_secret

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# The access code comes from a file under /run/secrets (BAMBU_ACCESS_CODE_FILE, the rendered
# delivery). It is never logged and never part of a tool result.
config = load_config(os.environ, read_secret("BAMBU_ACCESS_CODE"))
link = PrinterLink(config)
tools = PrinterTools(config, link)

# Stateless streamable HTTP on 0.0.0.0:9000 (/mcp). LiteLLM's outbound MCP client opens a fresh
# session per operation (BerriAI/litellm #25128), so the server must not depend on session state.
mcp = FastMCP("bambu-printer", host="0.0.0.0", port=9000, stateless_http=True)


def get_camera_frame() -> Image:
    return Image(data=tools.get_camera_frame(), format="jpeg")


get_camera_frame.__doc__ = PrinterTools.get_camera_frame.__doc__


for tool_name in enabled_tools(config.allowed_tools):
    function = get_camera_frame if tool_name == "get_camera_frame" else getattr(tools, tool_name)
    mcp.add_tool(function, name=tool_name, annotations=ToolAnnotations(readOnlyHint=tool_name in READ_ONLY_TOOLS))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    """The container's health: this server can do its job. That is more than "the process is
    up" (the link to the printer is being maintained and the state volume takes writes) and
    deliberately less than "the printer answers": a printer that is switched off is normal, and
    get_status reports it."""
    problems = []
    if not link.supervisor_alive():
        problems.append("the link to the printer has stopped")
    try:
        with tempfile.TemporaryFile(dir=config.state_dir):
            pass
    except OSError as error:
        problems.append(f"the state volume {config.state_dir} is not writable ({error.strerror})")
    body = {"healthy": not problems, "problems": problems, "printer_connected": link.session.connected}
    return JSONResponse(body, status_code=503 if problems else 200)


if __name__ == "__main__":
    link.start()
    mcp.run(transport="streamable-http")
