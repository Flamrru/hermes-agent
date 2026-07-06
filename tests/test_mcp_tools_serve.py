import json
import time

import mcp_tools_serve


def test_mcp_tool_filter_includes_native_session_search_bridge(monkeypatch):
    defs = [
        {"type": "function", "function": {"name": "read_file", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "memory", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "session_search", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "clarify", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "delegate_task", "description": "", "parameters": {"type": "object"}}},
    ]
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda quiet_mode=True: defs)
    monkeypatch.setenv(
        "HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS",
        json.dumps(["read_file", "memory", "session_search", "clarify", "delegate_task"]),
    )

    tools = mcp_tools_serve._mcp_tool_definitions()

    assert [tool["name"] for tool in tools] == ["read_file", "memory", "session_search"]


def test_mcp_tool_filter_exposes_agent_loop_tools_when_parent_proxy_enabled(monkeypatch):
    defs = [
        {"type": "function", "function": {"name": "read_file", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "clarify", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "delegate_task", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "todo", "description": "", "parameters": {"type": "object"}}},
    ]
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda quiet_mode=True: defs)
    monkeypatch.setenv(
        "HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS",
        json.dumps(["read_file", "clarify", "delegate_task", "todo"]),
    )
    monkeypatch.setenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_URL", "http://127.0.0.1:1234")
    monkeypatch.setenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_TOKEN", "token")

    tools = mcp_tools_serve._mcp_tool_definitions()

    assert [tool["name"] for tool in tools] == ["read_file", "clarify", "delegate_task", "todo"]


def test_mcp_tool_definitions_pass_toolset_scope(monkeypatch):
    captured = {}

    def fake_get_tool_definitions(**kwargs):
        captured.update(kwargs)
        return [
            {"type": "function", "function": {"name": "read_file", "description": "", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "write_file", "description": "", "parameters": {"type": "object"}}},
        ]

    monkeypatch.setattr("model_tools.get_tool_definitions", fake_get_tool_definitions)
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS", json.dumps(["read_file"]))
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLSETS", json.dumps(["file"]))
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_DISABLED_TOOLSETS", json.dumps(["terminal"]))

    tools = mcp_tools_serve._mcp_tool_definitions()

    assert [tool["name"] for tool in tools] == ["read_file"]
    assert captured == {
        "enabled_toolsets": ["file"],
        "disabled_toolsets": ["terminal"],
        "quiet_mode": True,
    }


def test_mcp_tool_definitions_prefers_parent_schema_file(monkeypatch, tmp_path):
    schema_path = tmp_path / "tool-defs.json"
    schema_path.write_text(
        json.dumps(
            {
                "tools": [
                    {"name": "read_file", "description": "", "parameters": {"type": "object"}},
                    {"name": "mcp_recraft_list_styles", "description": "", "parameters": {"type": "object"}},
                ]
            }
        ),
        encoding="utf-8",
    )

    def fail_get_tool_definitions(**_kwargs):
        raise AssertionError("parent schema snapshot should be used")

    monkeypatch.setattr("model_tools.get_tool_definitions", fail_get_tool_definitions)
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_TOOL_DEFS_PATH", str(schema_path))
    monkeypatch.setenv(
        "HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS",
        json.dumps(["read_file", "mcp_recraft_list_styles"]),
    )

    tools = mcp_tools_serve._mcp_tool_definitions()

    assert [tool["name"] for tool in tools] == ["read_file", "mcp_recraft_list_styles"]


def test_mcp_memory_tool_uses_profile_memory_store(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"memory": {"memory_enabled": True, "memory_char_limit": 2200, "user_char_limit": 1375}},
    )

    raw = mcp_tools_serve._call_memory_tool(
        {"action": "add", "target": "memory", "content": "MCP memory smoke"}
    )

    payload = json.loads(raw)
    assert payload["success"] is True
    assert "MCP memory smoke" in (tmp_path / "memories" / "MEMORY.md").read_text(encoding="utf-8")


def test_mcp_session_search_tool_uses_native_recall_layer(monkeypatch):
    captured = {}

    def fake_session_search(**kwargs):
        captured.update(kwargs)
        return json.dumps({"success": True, "mode": "discover", "results": []})

    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_SESSION_ID", "sess-current")
    monkeypatch.setattr("tools.session_search_tool.session_search", fake_session_search)

    raw = mcp_tools_serve._call_session_search_tool(
        {
            "query": "zigarren guide",
            "limit": "5",
            "sort": "newest",
            "role_filter": "user,assistant",
        }
    )

    payload = json.loads(raw)
    assert payload["success"] is True
    assert captured == {
        "query": "zigarren guide",
        "role_filter": "user,assistant",
        "limit": 5,
        "session_id": None,
        "around_message_id": None,
        "window": 5,
        "sort": "newest",
        "current_session_id": "sess-current",
    }


def test_mcp_parent_tool_proxy_forwards_call(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({"ok": True, "result": "proxied ok"}).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_TOKEN", "secret")
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    raw = mcp_tools_serve._call_parent_tool_proxy("terminal", {"command": "pwd"})

    assert raw == "proxied ok"
    assert captured["url"] == "http://127.0.0.1:9999/call"
    assert captured["headers"]["Authorization"] == "Bearer secret"
    assert captured["payload"]["name"] == "terminal"
    assert captured["payload"]["arguments"] == {"command": "pwd"}


def test_mcp_progress_event_writes_jsonl(monkeypatch, tmp_path):
    progress_path = tmp_path / "progress.jsonl"
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_PROGRESS_PATH", str(progress_path))

    mcp_tools_serve._emit_progress(
        "tool.started",
        "terminal",
        {"command": "pwd"},
    )

    payload = json.loads(progress_path.read_text(encoding="utf-8"))
    assert payload["event"] == "tool.started"
    assert payload["name"] == "terminal"
    assert payload["preview"] == "pwd"
    assert payload["args"] == {"command": "pwd"}


def test_mcp_parent_proxy_progress_marks_events_as_proxied(monkeypatch, tmp_path):
    progress_path = tmp_path / "progress.jsonl"
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_PROGRESS_PATH", str(progress_path))

    mcp_tools_serve._emit_progress(
        "tool.started",
        "terminal",
        {"command": "pwd"},
        proxied=True,
    )

    payload = json.loads(progress_path.read_text(encoding="utf-8"))
    assert payload["event"] == "tool.started"
    assert payload["proxied"] is True


def test_mcp_tool_activity_callback_writes_heartbeat_progress(monkeypatch, tmp_path):
    progress_path = tmp_path / "progress.jsonl"
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_PROGRESS_PATH", str(progress_path))

    clear = mcp_tools_serve._install_tool_activity_progress(
        "terminal",
        {"command": "sleep 120"},
    )
    try:
        from tools.environments.base import touch_activity_if_due

        state = {
            "last_touch": 0.0,
            "start": time.monotonic() - 12.0,
            "interval": 0.0,
        }
        touch_activity_if_due(state, "terminal command running")
    finally:
        clear()

    payload = json.loads(progress_path.read_text(encoding="utf-8"))
    assert payload["event"] == "tool.activity"
    assert payload["name"] == "terminal"
    assert payload["args"] == {"command": "sleep 120"}
    assert "terminal command running" in payload["description"]
