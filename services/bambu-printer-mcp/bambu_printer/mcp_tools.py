"""Registers the tools of `PrinterTools` with an MCP SDK server: the method name is the tool name,
and the docstring is the description the agent reads.

The tools block: they wait for the printer's confirmation (up to the confirm timeout) and upload
files. The SDK calls a plain function on its event loop, which would stall every other request
for that long, the container's health probe included. So each tool runs in a worker thread.
"""
from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

import anyio.to_thread
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations

from .tools import READ_ONLY_TOOLS, PrinterTools


def register(mcp: FastMCP, tools: PrinterTools, tool_names: tuple[str, ...]) -> None:
    for tool_name in tool_names:
        function = _camera_frame(tools) if tool_name == "get_camera_frame" else getattr(tools, tool_name)
        mcp.add_tool(in_worker_thread(function), name=tool_name,
                     annotations=ToolAnnotations(readOnlyHint=tool_name in READ_ONLY_TOOLS))


def in_worker_thread(function: Callable[..., Any]) -> Callable[..., Any]:
    """`function` as a coroutine function that runs it in a worker thread. It keeps the name, the
    docstring and the signature (with its annotations resolved), from which the SDK builds the
    tool's description and argument schema."""

    @functools.wraps(function)
    async def run(**arguments: Any) -> Any:
        return await anyio.to_thread.run_sync(functools.partial(function, **arguments))

    run.__signature__ = inspect.signature(function, eval_str=True)
    return run


def _camera_frame(tools: PrinterTools) -> Callable[[], Image]:
    def get_camera_frame() -> Image:
        return Image(data=tools.get_camera_frame(), format="jpeg")

    get_camera_frame.__doc__ = PrinterTools.get_camera_frame.__doc__
    return get_camera_frame
