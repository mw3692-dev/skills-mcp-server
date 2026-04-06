#!/usr/bin/env python3
"""Skills MCP Server - exposes skill tools via MCP protocol over SSE (for Railway deployment)."""

import os
from mcp.server import Server
from mcp.server.sse import SseServerTransport
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from starlette.responses import JSONResponse
import uvicorn

from tools.calendar_availability import register_tools

app = Server("skills-mcp-server")
register_tools(app)

sse = SseServerTransport("/messages/")


async def handle_sse(request):
    async with sse.connect_sse(request.scope, request.receive, request._send) as (
        read_stream,
        write_stream,
    ):
        await app.run(read_stream, write_stream, app.create_initialization_options())


async def health(request):
    return JSONResponse({"status": "ok", "server": "skills-mcp-server"})


starlette_app = Starlette(
    routes=[
        Route("/health", health),
        Route("/sse", endpoint=handle_sse),
        Mount("/messages/", app=sse.handle_post_message),
    ],
)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(starlette_app, host="0.0.0.0", port=port)
