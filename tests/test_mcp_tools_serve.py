import json
import time

import mcp_tools_serve


def test_mcp_tool_filter_excludes_agent_loop_tools(monkeypatch):
    defs = [
        {"type": "function", "function": {"name": "read_file", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "memory", "description": "", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "delegate_task", "description": "", "parameters": {"type": "object"}}},
    ]
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda quiet_mode=True: defs)
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS", json.dumps(["read_file", "memory", "delegate_task"]))

    tools = mcp_tools_serve._mcp_tool_definitions()

    assert [tool["name"] for tool in tools] == ["read_file", "memory"]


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
