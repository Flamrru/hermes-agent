#!/usr/bin/env python3
"""MCP bridge exposing Hermes model tools to Claude Code CLI."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from typing import Any

logger = logging.getLogger("hermes.mcp_tools_serve")

_AGENT_LOOP_ONLY_TOOLS = {"todo", "session_search", "delegate_task"}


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
        if name in _AGENT_LOOP_ONLY_TOOLS:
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


def _tool_preview(name: str, arguments: dict[str, Any]) -> str:
    args = arguments if isinstance(arguments, dict) else {}
    if name == "terminal":
        return str(args.get("command") or args.get("cmd") or "").strip()
    if name in {"read_file", "write_file", "search_files"}:
        path = args.get("path") or args.get("directory") or args.get("pattern") or ""
        return str(path).strip()
    try:
        return json.dumps(args, ensure_ascii=False, sort_keys=True)[:500]
    except Exception:
        return str(args)[:500]


def _call_memory_tool(arguments: dict[str, Any]) -> str:
    try:
        from hermes_cli.config import load_config

        cfg = load_config() or {}
        mem_cfg = cfg.get("memory", {}) if isinstance(cfg, dict) else {}
    except Exception:
        mem_cfg = {}

    if isinstance(mem_cfg, dict) and mem_cfg.get("memory_enabled") is False:
        return json.dumps({"success": False, "error": "Memory is disabled in config."}, ensure_ascii=False)

    from tools.memory_tool import MemoryStore, memory_tool

    def _cfg_int(name: str, default: int) -> int:
        if not isinstance(mem_cfg, dict):
            return default
        try:
            return int(mem_cfg.get(name, default))
        except (TypeError, ValueError):
            return default

    store = MemoryStore(
        memory_char_limit=_cfg_int("memory_char_limit", 2200),
        user_char_limit=_cfg_int("user_char_limit", 1375),
    )
    store.load_from_disk()
    return memory_tool(
        action=str(arguments.get("action") or ""),
        target=str(arguments.get("target") or "memory"),
        content=arguments.get("content"),
        old_text=arguments.get("old_text"),
        store=store,
    )


def _emit_progress(event: str, name: str, arguments: dict[str, Any] | None = None, **extra: Any) -> None:
    path = os.getenv("HERMES_CLAUDE_CLI_MCP_PROGRESS_PATH", "").strip()
    if not path:
        return
    args = arguments if isinstance(arguments, dict) else {}
    payload = {
        "event": event,
        "name": name,
        "args": args,
        "preview": _tool_preview(name, args),
        **extra,
    }
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
    except Exception as exc:
        logger.debug("Could not write Claude CLI MCP progress event: %s", exc)


def _install_tool_activity_progress(name: str, arguments: dict[str, Any]):
    """Forward long-running tool heartbeats into the Claude CLI progress pipe."""
    try:
        from tools.environments.base import set_activity_callback
    except Exception:
        return lambda: None

    def _activity_callback(desc: str) -> None:
        _emit_progress(
            "tool.activity",
            name,
            arguments,
            description=desc,
        )

    try:
        set_activity_callback(_activity_callback)
    except Exception:
        return lambda: None

    def _clear() -> None:
        try:
            set_activity_callback(None)
        except Exception:
            pass

    return _clear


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
        arguments = arguments or {}
        enabled = _load_enabled_tool_names()
        if enabled is not None and name not in enabled:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps({"error": f"Tool '{name}' is not enabled"}),
                )
            ]
        if name in _AGENT_LOOP_ONLY_TOOLS:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps({"error": f"Tool '{name}' must be handled by Hermes agent loop"}),
                )
            ]
        from model_tools import handle_function_call

        _emit_progress("tool.started", name, arguments)
        clear_activity_progress = _install_tool_activity_progress(name, arguments)
        start = time.time()
        is_error = False
        try:
            if name == "memory":
                result = _call_memory_tool(arguments)
            else:
                result = handle_function_call(
                    name,
                    arguments,
                    task_id=os.getenv("HERMES_CLAUDE_CLI_MCP_TASK_ID") or None,
                    session_id=os.getenv("HERMES_CLAUDE_CLI_MCP_SESSION_ID") or None,
                    user_task=os.getenv("HERMES_CLAUDE_CLI_MCP_USER_TASK") or None,
                    enabled_tools=sorted(enabled) if enabled is not None else None,
                )
        except Exception as exc:
            is_error = True
            result = {"error": f"Error executing tool '{name}': {exc}"}
        finally:
            clear_activity_progress()
            _emit_progress(
                "tool.completed",
                name,
                arguments,
                duration=time.time() - start,
                is_error=is_error,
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
