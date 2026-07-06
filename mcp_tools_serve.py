#!/usr/bin/env python3
"""MCP bridge exposing Hermes model tools to Claude Code CLI."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

logger = logging.getLogger("hermes.mcp_tools_serve")

_AGENT_LOOP_ONLY_TOOLS = {"todo", "clarify", "delegate_task"}


def _parent_tool_proxy_url() -> str:
    return os.getenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_URL", "").strip()


def _parent_tool_proxy_token() -> str:
    return os.getenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_TOKEN", "").strip()


def _parent_tool_proxy_enabled() -> bool:
    return bool(_parent_tool_proxy_url() and _parent_tool_proxy_token())


def _load_json_string_list_env(name: str) -> list[str] | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if not isinstance(parsed, list):
        return None
    return [str(item) for item in parsed if isinstance(item, str) and item]


def _load_enabled_tool_names() -> set[str] | None:
    parsed = _load_json_string_list_env("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS")
    if parsed is None:
        return None
    return set(parsed)


def _load_enabled_toolsets() -> list[str] | None:
    return _load_json_string_list_env("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLSETS")


def _load_disabled_toolsets() -> list[str] | None:
    return _load_json_string_list_env("HERMES_CLAUDE_CLI_MCP_DISABLED_TOOLSETS")


def _load_parent_tool_definitions() -> list[dict[str, Any]] | None:
    """Load the exact Hermes tool schemas captured by the parent agent.

    The Claude CLI bridge runs in its own short-lived Python process.  External
    MCP tools are registered in the parent Gateway/agent process during normal
    Hermes startup, so recomputing the catalog here can drop tools such as
    ``mcp_recraft_*`` unless this subprocess performs its own MCP handshake.
    Prefer the parent-provided schema snapshot: execution still routes back
    through the parent tool proxy, while Claude Code sees the same tool surface
    Hermes assembled for the turn.
    """
    path = os.getenv("HERMES_CLAUDE_CLI_MCP_TOOL_DEFS_PATH", "").strip()
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:
        logger.warning("Could not load parent Hermes tool definitions from %s: %s", path, exc)
        return None

    if isinstance(raw, dict):
        raw_items = raw.get("tools")
    else:
        raw_items = raw
    if not isinstance(raw_items, list):
        logger.warning("Parent Hermes tool definition file %s did not contain a list", path)
        return None

    tools: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        tools.append(fn)
    return tools


def _mcp_tool_definitions() -> list[dict[str, Any]]:
    from model_tools import get_tool_definitions

    enabled_names = _load_enabled_tool_names()
    enabled_toolsets = _load_enabled_toolsets()
    disabled_toolsets = _load_disabled_toolsets()
    parent_tool_defs = _load_parent_tool_definitions()
    if parent_tool_defs is not None:
        tool_defs = parent_tool_defs
    else:
        if enabled_toolsets is not None or disabled_toolsets is not None:
            tool_defs = get_tool_definitions(
                enabled_toolsets=enabled_toolsets,
                disabled_toolsets=disabled_toolsets,
                quiet_mode=True,
            )
        else:
            tool_defs = get_tool_definitions(quiet_mode=True)
    result: list[dict[str, Any]] = []
    for tool_def in tool_defs:
        fn = tool_def.get("function") if isinstance(tool_def, dict) else None
        if fn is None and isinstance(tool_def, dict) and isinstance(tool_def.get("name"), str):
            fn = tool_def
        if not isinstance(fn, dict):
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        if name in _AGENT_LOOP_ONLY_TOOLS and not _parent_tool_proxy_enabled():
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


def _call_session_search_tool(arguments: dict[str, Any]) -> str:
    """Run Hermes' native session_search recall layer from the MCP bridge.

    In the in-process provider path this tool is intercepted by the agent loop
    so it can pass the current SessionDB and session id.  Claude CLI tool calls
    arrive in this separate MCP server process, so mirror that interception
    here instead of falling through to model_tools.handle_function_call().
    """
    from tools.session_search_tool import session_search

    def _int_arg(name: str, default: int) -> int:
        value = arguments.get(name, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    return session_search(
        query=str(arguments.get("query") or ""),
        role_filter=arguments.get("role_filter"),
        limit=_int_arg("limit", 3),
        session_id=arguments.get("session_id"),
        around_message_id=arguments.get("around_message_id"),
        window=_int_arg("window", 5),
        sort=arguments.get("sort"),
        current_session_id=os.getenv("HERMES_CLAUDE_CLI_MCP_SESSION_ID") or None,
    )


def _call_parent_tool_proxy(name: str, arguments: dict[str, Any]) -> str:
    base_url = _parent_tool_proxy_url()
    token = _parent_tool_proxy_token()
    if not base_url or not token:
        return json.dumps({"error": "Claude CLI parent tool proxy is not configured"}, ensure_ascii=False)
    url = base_url.rstrip("/") + "/call"
    payload = {
        "name": name,
        "arguments": arguments if isinstance(arguments, dict) else {},
        "tool_call_id": f"claude_cli_mcp_{uuid.uuid4().hex}",
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        timeout = float(os.getenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_TIMEOUT_SECONDS", "1800"))
    except ValueError:
        timeout = 1800.0
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return json.dumps({"error": f"Parent tool proxy call failed: {exc}"}, ensure_ascii=False)
    try:
        parsed = json.loads(raw)
    except Exception:
        return raw
    if isinstance(parsed, dict) and parsed.get("ok") is True:
        return _content_text(parsed.get("result"))
    if isinstance(parsed, dict):
        return json.dumps({"error": parsed.get("error") or "Parent tool proxy call failed"}, ensure_ascii=False)
    return _content_text(parsed)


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


def _start_parent_proxy_progress_heartbeat(name: str, arguments: dict[str, Any]):
    stop = threading.Event()
    start = time.time()

    def _heartbeat() -> None:
        while not stop.wait(30.0):
            elapsed = int(time.time() - start)
            _emit_progress(
                "tool.activity",
                name,
                arguments,
                description=f"{name} running via Hermes parent tool proxy ({elapsed}s elapsed)",
                proxied=True,
            )

    thread = threading.Thread(
        target=_heartbeat,
        name="hermes-parent-tool-proxy-progress",
        daemon=True,
    )
    thread.start()

    def _clear() -> None:
        stop.set()
        thread.join(timeout=1.0)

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
        use_parent_proxy = _parent_tool_proxy_enabled()
        if name in _AGENT_LOOP_ONLY_TOOLS and not use_parent_proxy:
            return [
                types.TextContent(
                    type="text",
                    text=json.dumps({"error": f"Tool '{name}' must be handled by Hermes agent loop"}),
                )
            ]
        from model_tools import handle_function_call

        enabled_toolsets = _load_enabled_toolsets()
        disabled_toolsets = _load_disabled_toolsets()
        if use_parent_proxy:
            _emit_progress("tool.started", name, arguments, proxied=True)
            clear_activity_progress = _start_parent_proxy_progress_heartbeat(name, arguments)
        else:
            _emit_progress("tool.started", name, arguments)
            clear_activity_progress = _install_tool_activity_progress(name, arguments)
        start = time.time()
        is_error = False
        try:
            if use_parent_proxy:
                result = _call_parent_tool_proxy(name, arguments)
            elif name == "memory":
                result = _call_memory_tool(arguments)
            elif name == "session_search":
                result = _call_session_search_tool(arguments)
            else:
                result = handle_function_call(
                    name,
                    arguments,
                    task_id=os.getenv("HERMES_CLAUDE_CLI_MCP_TASK_ID") or None,
                    session_id=os.getenv("HERMES_CLAUDE_CLI_MCP_SESSION_ID") or None,
                    user_task=os.getenv("HERMES_CLAUDE_CLI_MCP_USER_TASK") or None,
                    enabled_tools=sorted(enabled) if enabled is not None else None,
                    enabled_toolsets=enabled_toolsets,
                    disabled_toolsets=disabled_toolsets,
                )
        except Exception as exc:
            is_error = True
            result = {"error": f"Error executing tool '{name}': {exc}"}
        finally:
            clear_activity_progress()
            if use_parent_proxy:
                _emit_progress(
                    "tool.completed",
                    name,
                    arguments,
                    duration=time.time() - start,
                    is_error=is_error,
                    proxied=True,
                )
            else:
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
