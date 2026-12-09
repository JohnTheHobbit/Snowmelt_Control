#!/usr/bin/env python3
"""
Snowmelt Control - MCP server for AI agents (official MCP Python SDK, stdio)

Runs on the agent host (e.g. Paperclip) and wraps the Pi's REST API.
The token's role decides which tools exist: the server calls
/api/v1/whoami and lists only tools the role may use, so an observer
agent never sees write tools. Tool logic lives in snowmelt_tools.py.

Requires: Python 3.10+, pip install -r requirements.txt  (mcp>=1.10,<2)

Environment:
  SNOWMELT_API_URL   e.g. http://snowmelt.boydclan.org:8088   (required)
  SNOWMELT_TOKEN     bearer token from scripts/make_token.py  (required)
  SNOWMELT_CA_FILE   CA bundle if the API uses TLS with a private CA (optional)
  SNOWMELT_TIMEOUT   HTTP timeout seconds (default 10)

Run:  python snowmelt_mcp.py
"""

import logging
import os
import sys
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from typing import Any, Dict, List, Optional

try:  # written against the 1.x SDK API; 2.x changed packaging and APIs
    _MCP_VERSION = _pkg_version('mcp')
except PackageNotFoundError:
    _MCP_VERSION = None
if _MCP_VERSION is None or not _MCP_VERSION.startswith('1.'):
    sys.stderr.write(f"snowmelt_mcp needs mcp 1.x (>=1.10), found {_MCP_VERSION or 'none'}.\n"
                     "Fix: pip install -r requirements.txt   (pins mcp>=1.10,<2)\n")
    sys.exit(2)

import anyio
import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from snowmelt_tools import SnowmeltClient, ToolRouter, ToolSpec, to_json

SERVER_NAME = 'snowmelt-control'
SERVER_VERSION = '2.0.0'

log = logging.getLogger('snowmelt_mcp')


class ToolError(Exception):
    """Raised from the call handler; the SDK turns it into an isError result."""


def _tool(spec: ToolSpec) -> types.Tool:
    return types.Tool(
        name=spec.name,
        description=f'{spec.description} [requires {spec.role}]',
        inputSchema=spec.schema,
        annotations=types.ToolAnnotations(
            readOnlyHint=spec.read_only,
            destructiveHint=spec.destructive,
            idempotentHint=spec.idempotent,
            openWorldHint=False,
        ),
    )


def build_server(router: ToolRouter) -> Server:
    # Low-level Server rather than FastMCP: the tool list is decided at runtime
    # by the token's role, and the JSON schemas already exist in snowmelt_tools.
    server = Server(SERVER_NAME, version=SERVER_VERSION, instructions=router.instructions())

    @server.list_tools()
    async def list_tools() -> List[types.Tool]:
        specs = await anyio.to_thread.run_sync(router.allowed)
        return [_tool(s) for s in specs]

    async def call_tool(name: str, arguments: Optional[Dict[str, Any]]) -> List[types.TextContent]:
        had_role = router.role is not None
        payload, is_error = await anyio.to_thread.run_sync(router.call, name, arguments)
        if not had_role and router.role:
            # API became reachable: more tools are now available
            try:
                await server.request_context.session.send_tool_list_changed()
            except Exception as e:  # notification is best effort
                log.debug('tool list_changed notification failed: %s', e)
        text = to_json(payload)
        if is_error:
            raise ToolError(text)
        return [types.TextContent(type='text', text=text)]

    try:  # mcp >= 1.10 validates arguments against inputSchema before calling us
        server.call_tool(validate_input=True)(call_tool)
    except TypeError:
        server.call_tool()(call_tool)
    return server


async def serve(server: Server):
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options(
            notification_options=NotificationOptions(tools_changed=True)))


def main():
    # stdout carries the MCP protocol: logs must go to stderr
    logging.basicConfig(stream=sys.stderr, level=os.environ.get('SNOWMELT_LOG_LEVEL', 'WARNING'))
    url, token = os.environ.get('SNOWMELT_API_URL'), os.environ.get('SNOWMELT_TOKEN')
    if not url or not token:
        sys.stderr.write('SNOWMELT_API_URL and SNOWMELT_TOKEN must be set\n')
        sys.exit(2)
    client = SnowmeltClient(url, token, os.environ.get('SNOWMELT_CA_FILE'),
                            float(os.environ.get('SNOWMELT_TIMEOUT', '10')))
    anyio.run(serve, build_server(ToolRouter(client)))


if __name__ == '__main__':
    main()
