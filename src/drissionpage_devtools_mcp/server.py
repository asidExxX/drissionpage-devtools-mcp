"""Python-only MCP server for deep browser JavaScript debugging."""
from __future__ import annotations

import copy
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import mcp.types as types
from jsonschema import Draft7Validator
from mcp.server.lowlevel.server import Server
from mcp.server.stdio import stdio_server

from . import __version__
from .config import LauncherConfig, parse_args
from .runtime import BrowserRuntime

TOOL_SNAPSHOT_PATH = Path(__file__).with_name("tool_snapshot.json")
NETWORK_TOOLS = {
    "list_network_requests", "get_network_request", "list_websocket_connections", "get_websocket_messages",
    "get_websocket_message", "analyze_websocket_messages",
    "http_request", "wait_for_network_request", "clear_network_requests",
}
log = logging.getLogger(__name__)


def load_tools(config: LauncherConfig) -> list[types.Tool]:
    definitions = json.loads(TOOL_SNAPSHOT_PATH.read_text(encoding="utf-8-sig"))
    return [types.Tool.model_validate(d) for d in definitions if config.category_network or d["name"] not in NETWORK_TOOLS]


def tool_result(value: dict) -> types.CallToolResult:
    if "_image" in value:
        return types.CallToolResult(content=[types.ImageContent(type="image", data=value["_image"], mimeType=value["mimeType"])])
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(value, ensure_ascii=False, default=str))],
                                structuredContent=value, isError=False)


def make_server(runtime: BrowserRuntime) -> Server:
    tools = {t.name: t for t in load_tools(runtime.config)}

    @asynccontextmanager
    async def lifespan(_: Server):
        try:
            yield runtime
        finally:
            await anyio.to_thread.run_sync(runtime.close)

    server = Server(name="drissionpage-devtools", version=__version__,
                    instructions=("Python/DrissionPage CDP debugger. For a site via proxy, use new_page(url, proxy) "
                                  "for an isolated browser or http_request(url, proxy) for standalone GET/HEAD. "
                                  "Select pages, inspect sources, set breakpoints, inspect paused scopes and step."),
                    lifespan=lifespan)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return list(tools.values())

    @server.call_tool()
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        try:
            if name not in tools:
                raise ValueError(f"Unknown or disabled tool: {name}")
            schema = tools[name].inputSchema
            args = copy.deepcopy(arguments or {})
            Draft7Validator(schema).validate(args)
            for key, prop in schema.get("properties", {}).items():
                if key not in args and "default" in prop:
                    args[key] = copy.deepcopy(prop["default"])
            result = await anyio.to_thread.run_sync(runtime.call, name, args)
            return tool_result(result)
        except Exception as exc:
            log.debug("Tool %s failed", name, exc_info=True)
            result = {"tool": name, "error": type(exc).__name__, "message": str(exc)}
            return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                                        structuredContent=result, isError=True)

    return server


async def run_stdio_server(config: LauncherConfig) -> None:
    runtime = BrowserRuntime(config)
    server = make_server(runtime)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    anyio.run(run_stdio_server, parse_args())


if __name__ == "__main__":
    main()
