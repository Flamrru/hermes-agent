#!/usr/bin/env python3
"""MCP bridge exposing Hermes model tools to Claude Code CLI."""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any

logger = logging.getLogger("hermes.mcp_tools_serve")

_AGENT_LOOP_TOOLS = {"todo", "memory", "session_search", "delegate_task"}


def _load_enabled_tool_names() -> set[str] | None:
    raw = os.getenv("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS", "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if not isinstance(parsed, list):
        return None
    return {str(name) for name in parsed if isinstance(name, str) and name}


def _mcp_tool_definitions() -> list[dict[str, Any]]:
    from model_tools import get_tool_definitions

    enabled_names = _load_enabled_tool_names()
    tool_defs = get_tool_definitions(quiet_mode=True)
    result: list[dict[str, Any]] = []
    for tool_def in tool_defs:
        fn = tool_def.get("function") if isinstance(tool_def, dict) else None
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        if name in _AGENT_LOOP_TOOLS:
            continue
        if enabled_names is not None and name not in enabled_names:
            continue
        result.append(fn)
    return result


def _schema_for_tool(fn: dict[str, Any]) -> dict[str, Any]:
    schema = fn.get("parameters")
    if isinstance(schema, dict):
        return schema
    return {"type": "object", "properties": {}}


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


async def main() -> None:
    try:
        from mcp.server.lowlevel import NotificationOptions, Server
        from mcp.server.stdio import stdio_server
        import mcp.types as types
    except ImportError as exc:
        raise SystemExit(
            "The Python 'mcp' package is required for Hermes Claude CLI tool bridge."
        ) from exc

    server = Server("hermes-tools")

    @server.list_tools()
    async def list_tools() -> list[Any]:
        tools = []
        for fn in _mcp_tool_definitions():
            tools.append(
                types.Tool(
                    name=fn["name"],
                    description=str(fn.get("description") or ""),
                    inputSchema=_schema_for_tool(fn),
                )
            )
        return tools

    @server.call_tool(validate_input=True)
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[Any]:
        enabled = _load_enabled_tool_names()
        if enabled is not None and name not in enabled:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps({"error": f"Tool '{name}' is not enabled"}),
                )
            ]
        if name in _AGENT_LOOP_TOOLS:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps({"error": f"Tool '{name}' must be handled by Hermes agent loop"}),
                )
            ]
        from model_tools import handle_function_call

        result = handle_function_call(
            name,
            arguments or {},
            task_id=os.getenv("HERMES_CLAUDE_CLI_MCP_TASK_ID") or None,
            session_id=os.getenv("HERMES_CLAUDE_CLI_MCP_SESSION_ID") or None,
            user_task=os.getenv("HERMES_CLAUDE_CLI_MCP_USER_TASK") or None,
            enabled_tools=sorted(enabled) if enabled is not None else None,
        )
        return [types.TextContent(type="text", text=_content_text(result))]

    async with stdio_server() as streams:
        await server.run(
            streams[0],
            streams[1],
            server.create_initialization_options(NotificationOptions()),
        )


if __name__ == "__main__":
    import anyio

    logging.basicConfig(stream=sys.stderr, level=os.getenv("HERMES_MCP_LOG_LEVEL", "WARNING"))
    anyio.run(main)
