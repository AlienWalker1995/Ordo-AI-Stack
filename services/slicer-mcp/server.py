#!/usr/bin/env python3
"""MCP server that slices 3D models into print files with Bambu Studio's command line (see README.md).

This file only wires things together: it reads the configuration and registers the tools of
`slicer_mcp.tools.SlicerTools` with the MCP SDK.
"""
from __future__ import annotations

import functools
import logging
import os
import tempfile

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from slicer_mcp.config import build_tools, load_config
from slicer_mcp.files import FileStore
from slicer_mcp.tools import FOLDER_FIX, TOOL_NAMES
from starlette.requests import Request
from starlette.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

config = load_config(os.environ)
tools = build_tools(config)
# The shared folder is bind-mounted from the host and nothing in the stack creates it. Say so at
# once, in the log, rather than on the first slice.
folder_problem = FileStore(config.files_dir, config.max_input_bytes).writable_problem()
if folder_problem:
    logging.getLogger("slicer").error("%s: %s", folder_problem, FOLDER_FIX)

# Stateless streamable HTTP on 0.0.0.0:9000 (/mcp). LiteLLM's outbound MCP client opens a fresh
# session per operation (BerriAI/litellm #25128), so the server must not depend on session state.
mcp = FastMCP("slicer", host="0.0.0.0", port=9000, stateless_http=True)

# The one tool that writes a file. The others change nothing.
WRITING_TOOLS = {"slice_model"}


def in_worker_thread(function):
    """A slice takes minutes. Run each tool in a worker thread so the server keeps answering
    (its health probe included) while the slicer works."""
    @functools.wraps(function)
    async def run(*arguments, **named):
        return await anyio.to_thread.run_sync(functools.partial(function, *arguments, **named))
    return run


for tool_name in TOOL_NAMES:
    mcp.add_tool(in_worker_thread(getattr(tools, tool_name)), name=tool_name,
                 annotations=ToolAnnotations(readOnlyHint=tool_name not in WRITING_TOOLS))


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    """The container's health: this server can do its job. That is more than "the process is up":
    the slicer and its presets are in place, and the shared folder and the scratch space take
    writes."""
    problems = []
    if not os.access(config.binary, os.X_OK):
        problems.append(f"the slicer is not executable at {config.binary}")
    if not config.profiles_dir.is_dir():
        problems.append(f"the slicer's presets are missing at {config.profiles_dir}")
    for what, folder in (("shared files folder", config.files_dir), ("scratch space", config.work_dir)):
        try:
            with tempfile.TemporaryFile(dir=folder):
                pass
        except OSError as error:
            problems.append(f"the {what} {folder} is not writable ({error.strerror})")
    return JSONResponse({"healthy": not problems, "problems": problems}, status_code=503 if problems else 200)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
