"""MCP's Streamable HTTP transport, as labb's MCP servers serve it (labb_mcp.py, storage_mcp.py):
without sessions, each POST a JSON-RPC message (or a batch) answered as JSON, notifications with 202,
and no server-sent stream (GET and DELETE are 405). Only tools: initialize, ping, tools/list and
tools/call. Who's asking is checked before this, by each server."""

from dataclasses import dataclass
from typing import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

from labb import remote


@dataclass
class Server:
    name: str
    title: str
    instructions: str
    # The tools as MCP lists them: name, title, description, inputSchema, annotations
    tools: Callable[[], list[dict]]
    # (tool name, arguments, who's asking) → (the result's text, whether it failed)
    call: Callable[[str, dict, dict], Awaitable[tuple[str, bool]]]

    async def answer(self, message, context: dict) -> dict | None:
        """The answer to one JSON-RPC message; None for a notification"""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return error(message.get("id") if isinstance(message, dict) else None, -32600, "Not a JSON-RPC 2.0 request")
        method, message_id, params = message["method"], message.get("id"), message.get("params") or {}
        if "id" not in message:
            return None
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[-1]
            result = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": self.name, "title": self.title, "version": remote.version()},
                      "instructions": self.instructions}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name not in {tool["name"] for tool in self.tools()}:
                return error(message_id, -32602, f"No tool called {name}")
            if not isinstance(args, dict):
                return error(message_id, -32602, "arguments should be an object")
            text, failed = await self.call(name, args, context)
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        else:
            return error(message_id, -32601, f"No method {method}")
        return {"jsonrpc": "2.0", "id": message_id, "result": result}

    async def handle(self, request: Request, context: dict) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(error(None, -32700, "Not JSON"), status_code=400)
        if isinstance(body, list):
            answers = [found for message in body if (found := await self.answer(message, context)) is not None]
            return JSONResponse(answers) if answers else Response(status_code=202)
        found = await self.answer(body, context)
        return JSONResponse(found) if found is not None else Response(status_code=202)


def error(message_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}


def no_stream() -> Response:
    """No server-sent stream and no sessions to end: every answer comes with its request"""
    return Response(status_code=405, headers={"Allow": "POST"})
