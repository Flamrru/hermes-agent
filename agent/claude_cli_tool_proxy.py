"""Parent-agent tool proxy for Claude CLI MCP calls.

Claude Code CLI can only see tools through an MCP server process.  This proxy
keeps Claude CLI as the token/cache runtime while routing the actual tool
execution back into the live Hermes ``AIAgent`` so agent-owned state,
callbacks, approvals, guardrails, checkpoints, memory, todo, clarify, and
delegate_task stay on the native Hermes side.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

from agent.tool_dispatch_helpers import _multimodal_text_summary
from tools.thread_context import propagate_context_to_thread

logger = logging.getLogger(__name__)

_DATA_IMAGE_RE = re.compile(r"data:image/[^;\s]+;base64,[A-Za-z0-9+/=\s]+")
_IMAGE_PART_TYPES = {"image", "image_url", "input_image"}
_TEXT_PART_TYPES = {"text", "input_text", "output_text"}


def _strip_data_image_text(text: Any) -> str:
    return _DATA_IMAGE_RE.sub("[image omitted]", str(text if text is not None else ""))


def _content_list_text_fallback(parts: list[Any]) -> str:
    chunks: list[str] = []
    omitted_images = 0
    for item in parts:
        if isinstance(item, str):
            value = _strip_data_image_text(item).strip()
            if value:
                chunks.append(value)
            continue
        if not isinstance(item, dict):
            continue
        part_type = str(item.get("type") or "")
        if part_type in _TEXT_PART_TYPES:
            value = _strip_data_image_text(item.get("text") or item.get("content") or "").strip()
            if value:
                chunks.append(value)
            continue
        if part_type in _IMAGE_PART_TYPES:
            omitted_images += 1
            continue
        try:
            value = _strip_data_image_text(json.dumps(item, ensure_ascii=False))
        except Exception:
            value = _strip_data_image_text(item)
        if value.strip():
            chunks.append(value.strip())
    if omitted_images:
        chunks.append(
            f"[{omitted_images} image attachment omitted from Claude CLI MCP text result]"
        )
    return "\n".join(chunks).strip() or "[multimodal tool result omitted]"


def _result_text(value: Any) -> str:
    if isinstance(value, str):
        return _strip_data_image_text(value)
    if isinstance(value, list):
        return _content_list_text_fallback(value)
    try:
        return _strip_data_image_text(_multimodal_text_summary(value))
    except Exception:
        try:
            return _strip_data_image_text(json.dumps(value, ensure_ascii=False))
        except Exception:
            return _strip_data_image_text(value)


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class ClaudeCliParentToolProxy:
    """Small loopback HTTP server that executes tools on the parent agent."""

    def __init__(self, agent: Any, *, task_id: str | None = None):
        self._strong_agent = agent
        try:
            self.agent = weakref.proxy(agent)
        except TypeError:
            self.agent = agent
        self.task_id = task_id or getattr(agent, "session_id", "") or "claude-cli"
        self.token = secrets.token_urlsafe(32)
        self._lock = threading.RLock()
        self._dispatch = propagate_context_to_thread(self._dispatch_tool)
        self._server = self._build_server()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.05),
            name="hermes-claude-cli-parent-tool-proxy",
            daemon=True,
        )
        self._started = False
        self._closed = False

    def __enter__(self) -> "ClaudeCliParentToolProxy":
        self.start(retain_agent=True)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def start(self, *, retain_agent: bool = False) -> None:
        if self._started:
            return
        self._started = True
        self._thread.start()
        if not retain_agent:
            self._strong_agent = None
        logger.info("Claude CLI parent tool proxy listening on %s", self.url)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()
            if self._started:
                self._thread.join(timeout=1.0)

    def update_agent(self, agent: Any, *, task_id: str | None = None) -> None:
        """Point a persistent session proxy at the current Hermes agent."""
        with self._lock:
            try:
                self.agent = weakref.proxy(agent)
                self._strong_agent = None
            except TypeError:
                self.agent = agent
                self._strong_agent = agent
            if task_id:
                self.task_id = task_id

    def _build_server(self) -> ThreadingHTTPServer:
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802 - stdlib hook
                if self.path != "/call":
                    _json_response(self, 404, {"ok": False, "error": "not found"})
                    return
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {proxy.token}":
                    _json_response(self, 403, {"ok": False, "error": "forbidden"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    _json_response(self, 400, {"ok": False, "error": "invalid json"})
                    return
                try:
                    result = proxy._dispatch(payload)
                except Exception as exc:
                    logger.exception("Claude CLI parent tool proxy failed")
                    _json_response(
                        self,
                        500,
                        {"ok": False, "error": f"Error executing parent tool: {exc}"},
                    )
                    return
                _json_response(self, 200, {"ok": True, "result": result})

        return ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def _dispatch_tool(self, payload: dict[str, Any]) -> str:
        if not isinstance(payload, dict):
            return json.dumps({"error": "invalid parent proxy payload"}, ensure_ascii=False)

        name = str(payload.get("name") or "").strip()
        arguments = payload.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        tool_call_id = str(payload.get("tool_call_id") or "").strip()
        if not tool_call_id:
            tool_call_id = f"claude_cli_proxy_{int(time.time() * 1000)}"

        with self._lock:
            valid_names = set(getattr(self.agent, "valid_tool_names", set()) or set())
            if valid_names and name not in valid_names:
                repair = getattr(self.agent, "_repair_tool_call", None)
                repaired = repair(name) if callable(repair) else None
                if repaired:
                    name = repaired
                else:
                    available = ", ".join(sorted(valid_names))
                    return json.dumps(
                        {"error": f"Tool '{name}' does not exist. Available tools: {available}"},
                        ensure_ascii=False,
                    )

            tool_call = SimpleNamespace(
                id=tool_call_id,
                type="function",
                function=SimpleNamespace(
                    name=name,
                    arguments=json.dumps(arguments, ensure_ascii=False),
                ),
            )
            assistant_message = SimpleNamespace(tool_calls=[tool_call])
            messages = list(getattr(self.agent, "_session_messages", None) or [])
            before_len = len(messages)
            self.agent._execute_tool_calls(assistant_message, messages, self.task_id)

            for msg in reversed(messages[before_len:]):
                if isinstance(msg, dict) and msg.get("role") == "tool":
                    if msg.get("tool_call_id") == tool_call_id or msg.get("name") == name:
                        return _result_text(msg.get("content"))
            return json.dumps({"error": f"Tool '{name}' produced no result"}, ensure_ascii=False)
