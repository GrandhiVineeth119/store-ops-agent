"""MCP server exposing the store operations tools over stdio.

A thin adapter, and deliberately so: it translates MCP requests into
`src.tools.registry.call_tool` and does nothing else. All behaviour lives in
the registry, so what an MCP client sees is exactly what the agent loop and the
eval harness see. Adding a tool means adding one entry to the registry; this
file does not change.

It uses the low-level `Server` rather than the higher-level `MCPServer`
decorator API on purpose. The high-level API derives each tool's JSON Schema
from a Python function signature, which would mean writing every schema twice:
once in the registry and once as a wrapper signature here. Registering the
list/call handlers directly lets the registry's schemas be served verbatim.

Run with:  python -m src.mcp_server.server
"""

from __future__ import annotations

import asyncio
import json
import logging

import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from src.db.session import create_all, get_engine
from src.tools.registry import TOOLS, call_tool

# stdout carries the MCP protocol, so logging must go to stderr.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("store-ops-mcp")

SERVER_NAME = "store-ops"
SERVER_VERSION = "0.1.0"

INSTRUCTIONS = (
    "Workforce and store operations tools for a multi-store retail chain. "
    "Reads are direct. Every write is two-phase: call propose_action to get a "
    "diff and a rule check, show that diff to a human, and only call "
    "commit_action once they approve it. A proposal with committable=false "
    "must not be forced through."
)

server: Server = Server(SERVER_NAME, version=SERVER_VERSION, instructions=INSTRUCTIONS)

_engine = None


def engine():
    """Lazily built so importing this module does not touch the database."""
    global _engine
    if _engine is None:
        _engine = create_all(get_engine())
    return _engine


# Handlers take (context, params) and return the result model itself; the
# runner serialises it.

async def _handle_list_tools(ctx, params) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[
            types.Tool(
                name=t.name,
                description=t.description,
                input_schema=t.input_schema,
                annotations=types.ToolAnnotations(
                    read_only_hint=not t.writes,
                    # propose_action is safely repeatable. commit_action is not
                    # marked idempotent here because its guarantee comes from
                    # the caller-supplied idempotency key, not from the
                    # protocol hint.
                    idempotent_hint=not t.writes,
                ),
            )
            for t in TOOLS
        ]
    )


async def _handle_call_tool(ctx, params) -> types.CallToolResult:
    name = params.name
    arguments = params.arguments or {}

    # Dispatch is synchronous and database-bound, so it runs in a worker thread
    # to keep the event loop free for the transport.
    payload = await asyncio.to_thread(call_tool, engine(), name, arguments)

    ok = bool(payload.get("ok"))
    if not ok:
        log.warning("%s -> %s: %s", name, payload.get("error"), payload.get("message"))

    return types.CallToolResult(
        content=[
            types.TextContent(
                type="text", text=json.dumps(payload, default=str, indent=2)
            )
        ],
        # Reports tool-level failure to the client without killing the session,
        # which is what lets a caller read the error and self-correct.
        is_error=not ok,
    )


# tools/list carries pagination params; tools/call carries the tool name and
# arguments. The params model is what incoming requests are validated against
# before the handler runs.
server.add_request_handler("tools/list", types.PaginatedRequestParams, _handle_list_tools)
server.add_request_handler("tools/call", types.CallToolRequestParams, _handle_call_tool)


async def main() -> None:
    async with stdio_server() as (reader, writer):
        await server.run(
            reader,
            writer,
            server.create_initialization_options(
                notification_options=NotificationOptions()
            ),
        )


if __name__ == "__main__":
    asyncio.run(main())
