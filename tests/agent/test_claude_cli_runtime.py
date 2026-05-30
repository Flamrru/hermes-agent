import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.claude_cli_client import ClaudeCLIClient, _normalize_claude_cli_model
from agent.claude_cli_runtime import (
    _RUNTIME_CONTRACT_VERSION,
    ClaudeCliRuntime,
    build_claude_cli_subprocess_env,
)


def test_normalize_claude_cli_model_strips_anthropic_prefix_and_dots():
    assert _normalize_claude_cli_model("anthropic/claude-sonnet-4.6") == "claude-sonnet-4-6"


def test_runtime_runs_claude_stream_json_with_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '{"type":"system","session_id":"sess-123"}\n'
                '{"type":"result","result":"hello from claude","session_id":"sess-123",'
                '"usage":{"input_tokens":10,"output_tokens":4,"cache_read_input_tokens":6}}\n'
            ),
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="/usr/local/bin/claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        response = runtime.complete(
            model="anthropic/claude-sonnet-4.6",
            messages=[{"role": "system", "content": "stable system"}, {"role": "user", "content": "Say hello"}],
            tools=[{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
        )

    cmd = captured["cmd"]
    assert cmd[:1] == ["/usr/local/bin/claude"]
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-4-6"
    assert "--mcp-config" in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__hermes__*"
    assert "--session-id" in cmd
    assert "--resume" not in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--disable-slash-commands" in cmd
    assert "--system-prompt" in cmd
    system_prompt = cmd[cmd.index("--system-prompt") + 1]
    assert "stable system" in system_prompt
    assert "Hermes tools are available" in system_prompt
    assert "preserve the Hermes Agent identity" in system_prompt
    assert "--append-system-prompt" not in cmd
    assert "--append-system-prompt-file" not in cmd
    assert "read_file" not in captured["kwargs"]["input"]
    assert "stable system" not in captured["kwargs"]["input"]
    assert captured["kwargs"]["input"] == "User:\nSay hello"
    assert captured["kwargs"]["cwd"] == str(tmp_path)
    assert response.choices[0].message.content == "hello from claude"
    assert response.usage.prompt_tokens == 10
    assert response.usage.prompt_tokens_details.cached_tokens == 6


def test_runtime_omits_mcp_for_toolless_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="title-generation")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="claude-haiku-4-5-20251001",
            messages=[{"role": "user", "content": "Generate title"}],
            tools=[],
        )

    cmd = captured["cmd"]
    assert "--mcp-config" not in cmd
    assert "--strict-mcp-config" not in cmd
    assert "--allowedTools" not in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--disable-slash-commands" in cmd


def test_runtime_disables_claude_native_tools_and_skills(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(
        command="claude",
        args=["--tools", "default"],
        cwd=str(tmp_path),
        session_key="chat-1",
    )
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use a tool if needed"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
        )

    cmd = captured["cmd"]
    assert cmd.count("--tools") == 1
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__hermes__*"


def test_runtime_translates_reasoning_effort_to_claude_cli_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "solve it"}],
            tools=[],
            reasoning_config={"enabled": True, "effort": "high"},
        )

    cmd = captured["cmd"]
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert "--effort high" not in captured["input"]


def test_runtime_maps_xhigh_reasoning_effort_to_claude_cli_max(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **_kwargs):
        captured["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "solve it"}],
            tools=[],
            reasoning_config={"enabled": True, "effort": "xhigh"},
        )

    cmd = captured["cmd"]
    assert cmd[cmd.index("--effort") + 1] == "max"


def test_runtime_disabled_reasoning_removes_claude_cli_effort_arg(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **_kwargs):
        captured["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(
        command="claude",
        args=["--effort", "high", "--effort=medium"],
        cwd=str(tmp_path),
        session_key="chat-1",
    )
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "solve it"}],
            tools=[],
            reasoning_config={"enabled": False},
        )

    assert "--effort" not in captured["cmd"]


def test_claude_cli_client_forwards_reasoning_config(tmp_path):
    captured = {}
    client = ClaudeCLIClient(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")

    def fake_complete(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[])

    client._runtime.complete = fake_complete
    client.chat.completions.create(
        model="sonnet",
        messages=[{"role": "user", "content": "hello"}],
        reasoning_config={"enabled": True, "effort": "high"},
    )

    assert captured["reasoning_config"] == {"enabled": True, "effort": "high"}


def test_claude_cli_client_forwards_tool_progress_callback(tmp_path):
    captured = {}
    client = ClaudeCLIClient(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")

    def fake_complete(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(choices=[])

    def progress_callback(*_args, **_kwargs):
        pass

    client._runtime.complete = fake_complete
    client.chat.completions.create(
        model="sonnet",
        messages=[{"role": "user", "content": "hello"}],
        tool_progress_callback=progress_callback,
    )

    assert captured["tool_progress_callback"] is progress_callback


def test_runtime_mcp_config_scopes_enabled_tools_and_session_context(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        mcp_path = Path(cmd[cmd.index("--mcp-config") + 1])
        captured["mcp"] = json.loads(mcp_path.read_text(encoding="utf-8"))
        captured["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(
        command="claude",
        args=[],
        cwd=str(tmp_path),
        session_key="chat-1",
        session_id="hermes-session",
        task_id="task-123",
        enabled_tools=["write_file", "read_file", "read_file"],
    )
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use a tool if needed."}],
            tools=[],
            user_task="audit task",
        )

    hermes_server = captured["mcp"]["mcpServers"]["hermes"]
    assert hermes_server["command"]
    assert hermes_server["args"][0].endswith("mcp_tools_serve.py")
    assert json.loads(hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS"]) == [
        "read_file",
        "write_file",
    ]
    assert hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_SESSION_ID"] == "hermes-session"
    assert hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_TASK_ID"] == "task-123"
    assert hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_USER_TASK"] == "audit task"
    assert captured["cmd"][captured["cmd"].index("--allowedTools") + 1] == "mcp__hermes__*"


def test_runtime_bridges_mcp_tool_progress_to_callback(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    events = []

    def fake_run(cmd, **kwargs):
        mcp_path = Path(cmd[cmd.index("--mcp-config") + 1])
        mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
        progress_path = Path(mcp["mcpServers"]["hermes"]["env"]["HERMES_CLAUDE_CLI_MCP_PROGRESS_PATH"])
        progress_path.write_text(
            json.dumps(
                {
                    "event": "tool.started",
                    "name": "terminal",
                    "args": {"command": "pwd"},
                    "preview": "pwd",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    def progress_callback(event_type, tool_name=None, preview=None, args=None, **kwargs):
        events.append((event_type, tool_name, preview, args, kwargs))

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use terminal"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
            tool_progress_callback=progress_callback,
        )

    assert events == [("tool.started", "terminal", "pwd", {"command": "pwd"}, {})]


def test_runtime_mcp_config_stabilizes_tool_names_from_request_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        mcp_path = Path(cmd[cmd.index("--mcp-config") + 1])
        captured["mcp"] = json.loads(mcp_path.read_text(encoding="utf-8"))
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use a tool if needed."}],
            tools=[
                {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
            ],
        )

    hermes_server = captured["mcp"]["mcpServers"]["hermes"]
    assert json.loads(hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS"]) == [
        "read_file",
        "write_file",
    ]


def test_runtime_logs_resume_audit_fields(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    (claude_session_dir / "sess-123.jsonl").write_text('{"type":"result"}\n', encoding="utf-8")

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '{"type":"result","result":"ok","session_id":"sess-123",'
                '"usage":{"input_tokens":10,"output_tokens":4,'
                '"cache_read_input_tokens":6,"cache_creation_input_tokens":2}}\n'
            ),
            stderr="",
        )

    runtime = ClaudeCliRuntime(
        command="claude",
        args=[],
        cwd=str(tmp_path),
        session_key="chat-1",
        session_id="hermes-1",
    )

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])

    assert "fresh_reason=no_binding" in caplog.text
    assert "hermes_session_id=hermes-1" in caplog.text
    assert "prompt_tokens=10" in caplog.text
    assert "completion_tokens=4" in caplog.text
    assert "cached_tokens=6" in caplog.text
    assert "cache_write_tokens=2" in caplog.text
    assert "session_jsonl_bytes=18" in caplog.text


def test_runtime_resumes_with_delta_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout=f'{{"type":"result","result":"ok {len(calls)}","session_id":"sess-1"}}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "second"},
    ]

    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=first_messages, tools=[])
        runtime.complete(model="sonnet", messages=second_messages, tools=[])

    assert "--session-id" in calls[0]["cmd"]
    assert "--resume" not in calls[0]["cmd"]
    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-1"
    assert "--session-id" not in calls[1]["cmd"]
    second_prompt = calls[1]["input"]
    assert "second" in second_prompt
    assert "stable system" not in second_prompt
    assert "ok 1" not in second_prompt


def test_runtime_contract_change_starts_fresh_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout=f'{{"type":"result","result":"ok {len(calls)}","session_id":"sess-{len(calls)}"}}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "second"},
    ]

    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=first_messages, tools=[])

    bindings = runtime._load_all_bindings()
    bindings[runtime.session_key].pop("runtime_contract_version", None)
    runtime._session_file.write_text(json.dumps(bindings), encoding="utf-8")

    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=second_messages, tools=[])

    assert "--resume" not in calls[1]["cmd"]
    assert "--session-id" in calls[1]["cmd"]
    assert "--system-prompt" in calls[1]["cmd"]
    assert "first" in calls[1]["input"]
    assert "second" in calls[1]["input"]


def test_runtime_old_native_tool_contract_starts_fresh_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    assert _RUNTIME_CONTRACT_VERSION != "system-prompt-v2"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"fresh-sess"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "second"},
    ]
    runtime._save_binding(
        {
            "session_id": "old-native-tools-sess",
            "sent_message_count": 2,
            "prefix_hash": runtime._messages_hash(messages[:2]),
            "context_hash": runtime._context_hash(model="sonnet", messages=messages, tools=[]),
            "runtime_contract_version": "system-prompt-v2",
        }
    )

    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "--system-prompt" in calls[0]["cmd"]
    assert "first" in calls[0]["input"]
    assert "second" in calls[0]["input"]


def test_runtime_context_change_still_resumes_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=[{"role": "system", "content": "a"}, {"role": "user", "content": "first"}], tools=[])
        runtime.complete(
            model="sonnet",
            messages=[
                {"role": "system", "content": "changed"},
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "second"},
            ],
            tools=[],
        )

    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-1"
    assert "changed" not in calls[1]["input"]
    assert "first" not in calls[1]["input"]
    assert "second" in calls[1]["input"]


def test_runtime_logs_context_mismatch_as_resume_diagnostic(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
            runtime.complete(
                model="sonnet",
                messages=[
                    {"role": "system", "content": "a"},
                    {"role": "user", "content": "first"},
                ],
                tools=[],
            )
            runtime.complete(
                model="sonnet",
                messages=[
                    {"role": "system", "content": "changed"},
                    {"role": "user", "content": "first"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": "second"},
                ],
                tools=[],
            )

    assert "mode=resume" in caplog.text
    assert "context_changed=True" in caplog.text
    assert "context_part_changes=system" in caplog.text
    assert "system_chars=" in caplog.text
    assert "binding_context_parts=" in caplog.text


def test_runtime_shorter_history_starts_fresh_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[
                {"role": "system", "content": "a"},
                {"role": "user", "content": "first"},
            ],
            tools=[],
        )
        runtime.complete(
            model="sonnet",
            messages=[
                {"role": "system", "content": "a"},
            ],
            tools=[],
        )

    assert "--resume" not in calls[1]["cmd"]
    assert "--session-id" in calls[1]["cmd"]
    assert calls[1]["input"] == "Continue."


def test_runtime_same_message_count_starts_fresh_instead_of_resume_continue(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="aux-title")
    messages = [
        {"role": "system", "content": "Generate a short title."},
        {"role": "user", "content": "User: hello\n\nAssistant: OK"},
    ]

    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=messages, tools=[])
        runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[1]["cmd"]
    assert "--session-id" in calls[1]["cmd"]
    assert calls[1]["input"] == "User:\nUser: hello\n\nAssistant: OK"


def test_runtime_hydrates_file_image_blocks_for_cli_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}
    image_path = tmp_path / "example.png"
    image_path.write_bytes(b"fake-png")

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="vision-doc")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image."},
                        {"type": "image_url", "image_url": {"url": image_path.as_uri()}},
                    ],
                }
            ],
            tools=[],
        )

    assert f"@{image_path}" in captured["input"]
    assert image_path.as_uri() not in captured["input"]
    assert all(image_path.as_uri() not in arg for arg in captured["cmd"])


def test_runtime_materializes_data_image_blocks_without_prompt_base64(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["input"] = kwargs.get("input")
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="vision-doc")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this image."},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,aGVsbG8="},
                        },
                    ],
                }
            ],
            tools=[],
        )

    assert "data:image" not in captured["input"]
    assert "aGVsbG8=" not in captured["input"]
    assert "@/" in captured["input"]
    hydrated = next((tmp_path / ".hermes-claude-cli-images").glob("*.png"))
    assert hydrated.read_bytes() == b"hello"


def test_runtime_model_switch_passes_requested_model_on_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        runtime.complete(
            model="anthropic/claude-sonnet-4.6",
            messages=[{"role": "user", "content": "first"}],
            tools=[],
        )
        runtime.complete(
            model="anthropic/claude-opus-4.7",
            messages=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": "second"},
            ],
            tools=[],
        )

    assert calls[0]["cmd"][calls[0]["cmd"].index("--model") + 1] == "claude-sonnet-4-6"
    assert calls[1]["cmd"][calls[1]["cmd"].index("--model") + 1] == "claude-opus-4-7"
    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-1"


def test_claude_cli_env_clears_host_managed_and_provider_vars(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-key")
    monkeypatch.setenv("ANTHROPIC_API_TOKEN", "api-token")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "headers")
    monkeypatch.setenv("ANTHROPIC_UNIX_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/claude-config")
    monkeypatch.setenv("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "1")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel")

    env = build_claude_cli_subprocess_env()

    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_API_TOKEN" not in env
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env
    assert "ANTHROPIC_UNIX_SOCKET" not in env
    assert "CLAUDE_CONFIG_DIR" not in env
    assert "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST" not in env
    assert "CLAUDE_CODE_USE_VERTEX" not in env
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env


def test_runtime_raises_with_cli_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="Not logged in")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        with pytest.raises(RuntimeError, match="Not logged in"):
            runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])


def test_runtime_accepts_nonzero_exit_with_valid_result(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout='{"type":"result","result":"valid answer","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with caplog.at_level(logging.WARNING, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
            response = runtime.complete(
                model="sonnet",
                messages=[{"role": "user", "content": "hello"}],
                tools=[],
            )

    assert response.choices[0].message.content == "valid answer"
    assert "accepting parsed stdout" in caplog.text


def test_runtime_rejects_nonzero_exit_with_error_result(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout='{"type":"result","result":"Not logged in","is_error":true}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        with pytest.raises(RuntimeError, match="Not logged in"):
            runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])


def test_legacy_openai_facade_uses_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"facade ok","session_id":"sess-1"}\n',
            stderr="",
        )

    client = ClaudeCLIClient(command="claude", args=[], cwd=str(tmp_path))
    with patch("agent.claude_cli_runtime.subprocess.run", side_effect=fake_run):
        response = client.chat.completions.create(
            model="sonnet",
            messages=[{"role": "user", "content": "hello"}],
        )

    assert response.choices[0].message.content == "facade ok"


def test_mcp_tool_definitions_exclude_hermes_agent_loop_tools(monkeypatch):
    import mcp_tools_serve
    import model_tools

    monkeypatch.delenv("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS", raising=False)
    monkeypatch.setattr(
        model_tools,
        "get_tool_definitions",
        lambda quiet_mode=True: [
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "todo", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "memory", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "session_search", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "delegate_task", "parameters": {"type": "object"}}},
        ],
    )

    names = {tool["name"] for tool in mcp_tools_serve._mcp_tool_definitions()}

    assert names == {"read_file", "memory"}


def test_mcp_tool_definitions_honor_enabled_tool_filter(monkeypatch):
    import mcp_tools_serve
    import model_tools

    monkeypatch.setenv("HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS", json.dumps(["read_file"]))
    monkeypatch.setattr(
        model_tools,
        "get_tool_definitions",
        lambda quiet_mode=True: [
            {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
        ],
    )

    names = {tool["name"] for tool in mcp_tools_serve._mcp_tool_definitions()}

    assert names == {"read_file"}
