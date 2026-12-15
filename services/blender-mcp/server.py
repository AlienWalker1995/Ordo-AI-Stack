#!/usr/bin/env python3
"""MCP server that runs headless Blender for an agent (see README.md).

This file only wires things together: it reads the configuration and registers the tools of
`blender_mcp.tools.BlenderTools` with the MCP SDK.
"""
from __future__ import annotations

import logging
import os
import tempfile

import anyio
from blender_mcp.config import build_tools, load_config
from blender_mcp.files import FileStore
from blender_mcp.tools import DEFAULT_SCRIPT_SECONDS, FOLDER_FIX
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

config = load_config(os.environ)
tools = build_tools(config)
# The shared folder is bind-mounted from the host and nothing in the stack creates it. Say so at
# once, in the log, rather than on the first call.
folder_problem = FileStore(config.files_dir, config.max_input_bytes).writable_problem()
if folder_problem:
    logging.getLogger("blender").error("%s: %s", folder_problem, FOLDER_FIX)

# Stateless streamable HTTP on 0.0.0.0:9000 (/mcp). LiteLLM's outbound MCP client opens a fresh
# session per operation (BerriAI/litellm #25128), so the server must not depend on session state.
mcp = FastMCP("blender", host="0.0.0.0", port=9000, stateless_http=True)

# A Blender run takes seconds to minutes. Each tool runs in a worker thread so the server keeps
# answering (its health probe included) meanwhile. The signatures are spelled out here because the
# MCP SDK builds each tool's input schema from them; the descriptions are the methods' own, and a
# test holds this list equal to blender_mcp.tools.TOOL_NAMES.
READ_ONLY = ToolAnnotations(readOnlyHint=True)


@mcp.tool(description=tools.run_script.__doc__)
async def run_script(script: str, timeout_seconds: int = DEFAULT_SCRIPT_SECONDS) -> dict:
    return await anyio.to_thread.run_sync(tools.run_script, script, timeout_seconds)


@mcp.tool(description=tools.inspect_model.__doc__, annotations=READ_ONLY)
async def inspect_model(path: str) -> dict:
    return await anyio.to_thread.run_sync(tools.inspect_model, path)


@mcp.tool(description=tools.export_model.__doc__)
async def export_model(path: str, format: str, output_name: str = "") -> dict:
    return await anyio.to_thread.run_sync(tools.export_model, path, format, output_name)


@mcp.tool(description=tools.render_preview.__doc__, annotations=READ_ONLY)
async def render_preview(path: str, width: int = 768, height: int = 576) -> Image:
    """The picture is returned as an MCP image, not as text."""
    return Image(data=await anyio.to_thread.run_sync(tools.render_preview, path, width, height), format="png")


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    """The container's health: this server can do its job. That is more than "the process is up":
    Blender is in place, the shared folder and the scratch space take writes, and no job has held
    the server long past its time limit (every tool waits for the running one)."""
    problems = []
    stuck = tools.stuck_seconds()
    if stuck:
        problems.append(f"a Blender job has held the server {stuck:.0f} seconds longer than it may")
    if not os.access(config.binary, os.X_OK):
        problems.append(f"Blender is not executable at {config.binary}")
    for what, folder in (("shared files folder", config.files_dir), ("scratch space", config.work_dir)):
        try:
            with tempfile.TemporaryFile(dir=folder):
                pass
        except OSError as error:
            problems.append(f"the {what} {folder} is not writable ({error.strerror})")
    return JSONResponse({"healthy": not problems, "problems": problems}, status_code=503 if problems else 200)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
