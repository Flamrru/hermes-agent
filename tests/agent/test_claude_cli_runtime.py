from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.claude_cli_client import ClaudeCLIClient, _normalize_claude_cli_model
from agent.claude_cli_runtime import ClaudeCliRuntime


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
    assert "--tools" not in cmd
    assert "read_file" not in cmd[-1]
    assert "stable system" not in cmd[-1]
    assert captured["kwargs"]["cwd"] == str(tmp_path)
    assert response.choices[0].message.content == "hello from claude"
    assert response.usage.prompt_tokens == 10
    assert response.usage.prompt_tokens_details.cached_tokens == 6


def test_runtime_resumes_with_delta_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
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

    assert "--resume" not in calls[0]
    assert calls[1][calls[1].index("--resume") + 1] == "sess-1"
    second_prompt = calls[1][-1]
    assert "second" in second_prompt
    assert "stable system" not in second_prompt
    assert "ok 1" not in second_prompt


def test_runtime_context_change_starts_fresh_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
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

    assert "--resume" not in calls[1]
    assert "changed" not in calls[1][-1]
    assert "first" in calls[1][-1]


def test_runtime_raises_with_cli_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="Not logged in")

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
