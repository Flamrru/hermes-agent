import base64
import json
import logging
import queue
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.claude_cli_client import ClaudeCLIClient, _normalize_claude_cli_model
from agent.claude_cli_runtime import (
    _RUNTIME_CONTRACT_VERSION,
    _parse_claude_cli_context_tokens,
    ClaudeCliRuntime,
    build_claude_cli_subprocess_env,
    _resolve_max_turns_arg,
    _timeout_seconds,
)


def test_normalize_claude_cli_model_strips_anthropic_prefix_and_dots():
    assert _normalize_claude_cli_model("anthropic/claude-sonnet-4.6") == "claude-sonnet-4-6"


def test_normalize_claude_cli_model_enables_opus_1m_context(monkeypatch):
    assert (
        _normalize_claude_cli_model("anthropic/claude-opus-4.8")
        == "claude-opus-4-8[1m]"
    )
    assert _normalize_claude_cli_model("claude-opus-4-8[1m]") == "claude-opus-4-8[1m]"

    monkeypatch.setenv("CLAUDE_CODE_DISABLE_1M_CONTEXT", "1")
    assert _normalize_claude_cli_model("anthropic/claude-opus-4.8") == "claude-opus-4-8"


def test_claude_cli_unconfigured_timeout_has_no_hard_process_cap():
    assert _timeout_seconds(None) is None
    assert _timeout_seconds(object()) is None
    assert _timeout_seconds(42) == 42.0


def test_parse_claude_cli_context_tokens():
    parsed = _parse_claude_cli_context_tokens("**Tokens:** 415.3k / 1m (42%)")
    assert parsed == (415_300, 1_000_000, 42.0)

    parsed = _parse_claude_cli_context_tokens("**Tokens:** 1.4k / 200k (1%)")
    assert parsed == (1_400, 200_000, 1.0)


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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    assert cmd[cmd.index("--tools") + 1] == "ToolSearch"
    assert "--disable-slash-commands" in cmd
    assert "--input-format" not in cmd
    assert "--system-prompt" in cmd
    system_prompt = cmd[cmd.index("--system-prompt") + 1]
    assert "stable system" in system_prompt
    assert "Hermes tools are available only as Claude Code MCP tools" in system_prompt
    assert "Preserve the Hermes Agent identity" in system_prompt
    assert "`mcp__hermes__read_file`" in system_prompt
    assert "`bash`" in system_prompt
    assert "XML `<invoke ...>`" in system_prompt
    assert "Those are not execution" in system_prompt
    assert "native `ToolSearch` may be used only to inspect" in system_prompt
    assert "inspect those image parts yourself" in system_prompt
    assert "instead of routing them through OCR or auxiliary vision" in system_prompt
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    system_prompt = cmd[cmd.index("--system-prompt") + 1]
    assert "No Hermes MCP tools are enabled for this call" in system_prompt
    assert "mcp__hermes__" not in system_prompt


def test_runtime_max_turns_follows_hermes_iteration_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_MAX_ITERATIONS", "90")
    monkeypatch.setenv("HERMES_CLAUDE_CLI_MAX_TURNS", "20")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use tools for a long task"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
        )

    cmd = captured["cmd"]
    assert cmd[cmd.index("--max-turns") + 1] == "90"
    assert _resolve_max_turns_arg() == "90"


def test_runtime_replaces_user_tools_flag_for_mcp_calls_and_restricts_to_toolsearch(tmp_path, monkeypatch):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use a tool if needed"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
        )

    cmd = captured["cmd"]
    assert cmd.count("--tools") == 1
    assert cmd[cmd.index("--tools") + 1] == "ToolSearch"
    assert "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--allowedTools") + 1] == "mcp__hermes__*"


def test_runtime_streams_claude_cli_stdout_without_duplicate_final_parse(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    stdout = "\n".join(
        [
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Ich prüfe"}]}}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Ich prüfe die Datei"}]}}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Ich prüfe die Datei"},'
            '{"type":"tool_use","id":"tool-1","name":"mcp__hermes__read_file","input":{}}]}}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Ich prüfe die Datei. Fertig."}]}}',
            '{"type":"result","result":"Ich prüfe die Datei. Fertig.","session_id":"sess-123"}',
            "",
        ]
    )
    streamed = []

    def fake_run(_cmd, **kwargs):
        for raw_line in stdout.splitlines(True):
            callback = kwargs.get("stdout_line_callback")
            if callback:
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Bitte prüfe kurz eine Datei"}],
            tools=[{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            stream_callback=streamed.append,
        )

    assert streamed == ["Ich prüfe", " die Datei", None, ". Fertig."]
    assert response.choices[0].message.content == "Ich prüfe die Datei. Fertig."


def test_runtime_filters_claude_cli_compact_summary_from_stream(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    compact_text = (
        "This session is being continued from a previous conversation that ran out of context. "
        "Do not show this."
    )
    stdout = "\n".join(
        [
            json.dumps(
                {
                    "type": "user",
                    "isCompactSummary": True,
                    "isVisibleInTranscriptOnly": True,
                    "message": {"content": [{"type": "text", "text": compact_text}]},
                }
            ),
            '{"type":"assistant","message":{"content":[{"type":"text","text":"Sichtbar"}]}}',
            '{"type":"result","result":"Sichtbar","session_id":"sess-compact"}',
            "",
        ]
    )
    streamed = []

    def fake_run(_cmd, **kwargs):
        callback = kwargs.get("stdout_line_callback")
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "weiter"}],
            tools=[],
            stream_callback=streamed.append,
        )

    assert compact_text not in "".join(str(chunk) for chunk in streamed)
    assert streamed == ["Sichtbar"]
    assert response.choices[0].message.content == "Sichtbar"


def test_runtime_strips_legacy_hermes_invoke_markup_from_prompt_stream_and_final(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}
    leaked = (
        'Ich schaue nach.\n\n<invoke name="hermes:bash">\n'
        '<parameter name="command">ls -la</parameter>\n'
        "</invoke>"
    )
    stdout = "\n".join(
        [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": leaked}]}}),
            json.dumps({"type": "result", "result": leaked, "session_id": "sess-legacy"}),
            "",
        ]
    )
    streamed = []

    def fake_run(_cmd, **kwargs):
        captured["input"] = kwargs.get("input") or ""
        callback = kwargs.get("stdout_line_callback")
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": leaked},
                {"role": "user", "content": "second"},
            ],
            tools=[],
            stream_callback=streamed.append,
        )

    assert "<invoke" not in captured["input"]
    assert "<parameter" not in captured["input"]
    assert streamed == ["Ich schaue nach.\n"]
    assert response.choices[0].message.content == "Ich schaue nach."


def test_runtime_strips_false_gateway_restart_status_from_prompt_stream_and_final(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}
    leaked_history = (
        "Berechtigter Zweifel. Hermes verbindet gerade neu — ich hol mir die Tools.\n\n"
        "Lass mich kurz die Tools zurückholen (Hermes reconnectet gerade).\n\n"
        "Tools reconnecten.\n\n"
        "Warum dein Zweifel berechtigt war: der `process list` war leer, weil der "
        "Gateway-Neustart das Tracking gekappt hat."
    )
    leaked_stream = (
        "Los geht's. Lass mich kurz die Tools zurückholen (Hermes reconnectet gerade).\n\n"
        "Tools reconnecten.\n\n"
        "Einziger Haken: die Auto-Benachrichtigung ist durch den Gateway-Neustart tot."
    )
    stdout = "\n".join(
        [
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": leaked_stream}]}}),
            json.dumps({"type": "result", "result": leaked_stream, "session_id": "sess-runtime-status"}),
            "",
        ]
    )
    streamed = []

    def fake_run(_cmd, **kwargs):
        captured["input"] = kwargs.get("input") or ""
        callback = kwargs.get("stdout_line_callback")
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": leaked_history},
                {"role": "user", "content": "second"},
            ],
            tools=[{"type": "function", "function": {"name": "process", "parameters": {"type": "object"}}}],
            stream_callback=streamed.append,
        )

    assert "Hermes verbindet" not in captured["input"]
    assert "Hermes reconnectet" not in captured["input"]
    assert "Tools zurückholen" not in captured["input"]
    assert "Tools reconnecten" not in captured["input"]
    assert "Gateway-Neustart" not in captured["input"]
    assert "Hermes verbindet" not in "".join(streamed)
    assert "Hermes reconnectet" not in "".join(streamed)
    assert "Tools zurückholen" not in "".join(streamed)
    assert "Tools reconnecten" not in "".join(streamed)
    assert "Gateway-Neustart" not in response.choices[0].message.content
    assert response.choices[0].message.content == "Los geht's."


def test_runtime_strips_visible_mcp_tool_text_artifacts_from_prompt_stream_and_final(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}
    leaked_history = (
        "Ich schaue nach.\n\n"
        '<invoke name="mcp__hermes__skill_view">\n'
        '<parameter name="name">claude-code-usage-grab</parameter>\n'
        "</invoke>\n\n"
        "`````tool\n"
        '{"name":"mcp__hermes__terminal","input":{"command":"pwd"}}\n'
        "`````"
    )
    leaked_stream = (
        "Ich schaue nach.\n\n"
        "`````tool\n"
        '{"name":"mcp__hermes__terminal","input":{"command":"pwd"}}\n'
        "`````"
    )
    stdout = "\n".join(
        [
            json.dumps(
                {
                    "type": "user",
                    "isMeta": True,
                    "message": {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": "Your tool call was malformed and could not be parsed. Please retry.",
                            }
                        ],
                    },
                }
            ),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": leaked_stream}]}}),
            json.dumps({"type": "result", "result": leaked_stream, "session_id": "sess-mcp-text"}),
            "",
        ]
    )
    streamed = []

    def fake_run(_cmd, **kwargs):
        captured["input"] = kwargs.get("input") or ""
        callback = kwargs.get("stdout_line_callback")
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": leaked_history},
                {"role": "user", "content": "second"},
            ],
            tools=[],
            stream_callback=streamed.append,
        )

    assert "mcp__hermes__" not in captured["input"]
    assert "<invoke" not in captured["input"]
    assert "```tool" not in captured["input"]
    assert "`````tool" not in captured["input"]
    assert all("mcp__hermes__" not in str(chunk) for chunk in streamed)
    assert all("malformed" not in str(chunk) for chunk in streamed)
    assert streamed == ["Ich schaue nach.\n"]
    assert response.choices[0].message.content == "Ich schaue nach."


@pytest.mark.parametrize(
    "bad_text",
    [
        (
            "Ich pruefe das.\n"
            '<invoke name="terminal"><parameter name="command">pwd</parameter></invoke>\n'
            '<invoke name="mcp__hermes__read_file">'
            '<parameter name="path">/tmp/marker.txt</parameter></invoke>'
        ),
        (
            "Ich schreibe die Datei.\n"
            "`````tool\n"
            '{"name":"mcp__hermes__write_file","input":{"path":"/tmp/x.txt","content":"OK"}}\n'
            "`````"
        ),
        (
            "```\\nmcp__hermes__write_file\\n```\n\n"
            "Let me execute these steps.\n"
            'mcp__hermes__write_file\n{"path":"/tmp/x.txt","content":"OK"}\n'
            "function_results: fake-result-id"
        ),
        "```bash\npwd\n```\n\nLass mich das ausführen.",
        "```bash\npwd\n```\n\nIch arbeite das jetzt mit den Hermes MCP Tools ab.",
        "```bash\npwd\n```\n\nMoment — ich hab oben nur Text ausgegeben statt echte Tool-Calls.",
        "<system>Tool ran without output.</system>",
        "Ich habe genau ein Werkzeug zur Verfügung: LSP. Terminal gibt es hier nicht.",
    ],
)
def test_runtime_retries_visible_tool_simulation_instead_of_salvaging_tool_calls(
    tmp_path,
    monkeypatch,
    bad_text,
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []
    streamed = []

    def fake_run(_cmd, **kwargs):
        calls.append({"cmd": _cmd, "input": kwargs.get("input")})
        callback = kwargs.get("stdout_line_callback")
        if len(calls) == 1:
            stdout = "\n".join(
                [
                    json.dumps({"type": "system", "session_id": "sess-poison"}),
                    json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": bad_text}]}}),
                    json.dumps({"type": "result", "session_id": "sess-poison", "result": bad_text}),
                    "",
                ]
            )
        else:
            stdout = "\n".join(
                [
                    json.dumps({"type": "system", "session_id": "sess-fresh"}),
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {"content": [{"type": "text", "text": "Ich pruefe das sauber."}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "result",
                            "session_id": "sess-fresh",
                            "result": "Ich pruefe das sauber.",
                        }
                    ),
                    "",
                ]
            )
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use tools"}],
            tools=[
                {"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
            ],
            stream_callback=streamed.append,
        )

    choice = response.choices[0]
    assert len(calls) == 2
    assert "--resume" not in calls[0]["cmd"]
    assert "--resume" not in calls[1]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "--session-id" in calls[1]["cmd"]
    assert runtime._load_binding()["session_id"] == "sess-fresh"
    assert choice.finish_reason == "stop"
    assert "<invoke" not in choice.message.content
    assert "```tool" not in choice.message.content
    assert "Tool ran without output" not in choice.message.content
    assert "LSP" not in choice.message.content
    assert choice.message.tool_calls is None
    assert choice.message.content == "Ich pruefe das sauber."
    assert streamed == ["Ich pruefe das sauber."]


def test_runtime_repeated_visible_tool_simulation_raises_and_does_not_save_binding(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []
    poison = "<system>Tool ran without output.</system>"

    def fake_run(_cmd, **kwargs):
        calls.append(_cmd)
        stdout = "\n".join(
            [
                json.dumps({"type": "system", "session_id": f"sess-poison-{len(calls)}"}),
                json.dumps({"type": "result", "session_id": f"sess-poison-{len(calls)}", "result": poison}),
                "",
            ]
        )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        with pytest.raises(RuntimeError, match="visible tool-simulation"):
            runtime.complete(
                model="sonnet",
                messages=[{"role": "user", "content": "Use tools"}],
                tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
            )

    assert len(calls) == 2
    assert runtime._load_binding() == {}


def test_runtime_allows_final_text_listing_used_mcp_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []
    final_text = (
        "CLI_UPDATE_20260612_TOOL_SMOKE_01 OK\n\n"
        "Verwendete Hermes MCP Tools:\n"
        "- `mcp__hermes__terminal`\n"
        "- `mcp__hermes__write_file`\n"
        "- `mcp__hermes__read_file`\n"
        "- `mcp__hermes__search_files`"
    )

    def fake_run(_cmd, **kwargs):
        calls.append(_cmd)
        stdout = "\n".join(
            [
                json.dumps({"type": "system", "session_id": "sess-mcp-list"}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": final_text}]},
                    }
                ),
                json.dumps({"type": "result", "session_id": "sess-mcp-list", "result": final_text}),
                "",
            ]
        )
        callback = kwargs.get("stdout_line_callback")
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    streamed = []
    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use tools and list them"}],
            tools=[
                {"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "search_files", "parameters": {"type": "object"}}},
            ],
            stream_callback=streamed.append,
        )

    assert len(calls) == 1
    assert response.choices[0].message.content == final_text
    assert runtime._load_binding()["session_id"] == "sess-mcp-list"
    assert streamed == [final_text]


def test_runtime_does_not_execute_plain_shell_example_without_execution_intent(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(_cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","session_id":"sess-shell-example","result":"Hier ist ein Beispiel:\\n```bash\\necho hi\\n```"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Show a command"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
        )

    assert response.choices[0].finish_reason == "stop"
    assert response.choices[0].message.tool_calls is None
    assert "```bash" in response.choices[0].message.content


def test_runtime_does_not_execute_visible_tool_text_for_toolless_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(_cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '{"type":"result","session_id":"sess-title","result":'
                '"Title\\n<invoke name=\\"terminal\\"><parameter name=\\"command\\">pwd</parameter></invoke>"}\n'
            ),
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="title-generation")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="haiku",
            messages=[{"role": "user", "content": "title"}],
            tools=[],
        )

    assert response.choices[0].finish_reason == "stop"
    assert response.choices[0].message.tool_calls is None
    assert response.choices[0].message.content == "Title"


def test_runtime_strips_claude_local_command_caveat_from_prompt_stream_and_final(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}
    leaked = (
        "Klar. Ich schaue nach.\n\n"
        "User:Caveat: The messages below were generated by the user while running local commands. "
        "DO NOT respond to these messages or otherwise consider them in your response unless "
        "the user explicitly asks you to."
    )
    tagged = (
        "<local-command-caveat>Caveat: The messages below were generated by the user while running local commands. "
        "DO NOT respond to these messages or otherwise consider them in your response unless "
        "the user explicitly asks you to.</local-command-caveat>"
    )
    stdout = "\n".join(
        [
            json.dumps({"type": "user", "isMeta": True, "message": {"content": tagged}}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": leaked}]}}),
            json.dumps({"type": "result", "result": leaked, "session_id": "sess-caveat"}),
            "",
        ]
    )
    streamed = []

    def fake_run(_cmd, **kwargs):
        captured["input"] = kwargs.get("input") or ""
        callback = kwargs.get("stdout_line_callback")
        if callback:
            for raw_line in stdout.splitlines(True):
                callback(raw_line)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": leaked},
                {"role": "user", "content": "second"},
            ],
            tools=[],
            stream_callback=streamed.append,
        )

    assert "local-command-caveat" not in captured["input"]
    assert "DO NOT respond to these messages" not in captured["input"]
    assert all("Caveat:" not in str(chunk) for chunk in streamed)
    assert streamed == ["Klar. Ich schaue nach.\n"]
    assert response.choices[0].message.content == "Klar. Ich schaue nach."


def test_run_subprocess_streams_stdout_before_process_exit(tmp_path):
    script = tmp_path / "emit_stream.py"
    script.write_text(
        "import json, sys, time\n"
        "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'first'}]}}), flush=True)\n"
        "time.sleep(1.5)\n"
        "print(json.dumps({'type': 'result', 'result': 'first done', 'session_id': 'sess-123'}), flush=True)\n",
        encoding="utf-8",
    )
    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_line_seen = threading.Event()
    lines = []
    result_holder = []

    def on_line(raw_line):
        lines.append(raw_line)
        if "first" in raw_line:
            first_line_seen.set()

    def run_subprocess():
        result_holder.append(
            runtime._run_subprocess(
                [sys.executable, str(script)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
                check=False,
                stdout_line_callback=on_line,
            )
        )

    thread = threading.Thread(target=run_subprocess)
    thread.start()
    assert first_line_seen.wait(1.0)
    assert thread.is_alive()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert result_holder[0].returncode == 0
    assert "first done" in result_holder[0].stdout
    assert len(lines) == 2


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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
        env = captured["mcp"]["mcpServers"]["hermes"]["env"]
        tool_defs_path = Path(env["HERMES_CLAUDE_CLI_MCP_TOOL_DEFS_PATH"])
        captured["tool_defs_payload"] = json.loads(tool_defs_path.read_text(encoding="utf-8"))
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
        enabled_toolsets=["file"],
        disabled_toolsets=["terminal"],
    )
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use a tool if needed."}],
            tools=[
                {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
                {"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}},
            ],
            user_task="audit task",
        )

    hermes_server = captured["mcp"]["mcpServers"]["hermes"]
    assert hermes_server["command"]
    assert hermes_server["args"][0].endswith("mcp_tools_serve.py")
    assert "HERMES_CLAUDE_CLI_MCP_TOOL_DEFS_PATH" in hermes_server["env"]
    assert [tool["name"] for tool in captured["tool_defs_payload"]["tools"]] == [
        "read_file",
        "write_file",
    ]
    assert json.loads(hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS"]) == [
        "read_file",
        "write_file",
    ]
    assert hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_SESSION_ID"] == "hermes-session"
    assert hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_TASK_ID"] == "task-123"
    assert hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_USER_TASK"] == "audit task"
    assert json.loads(hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLSETS"]) == [
        "file",
    ]
    assert json.loads(hermes_server["env"]["HERMES_CLAUDE_CLI_MCP_DISABLED_TOOLSETS"]) == [
        "terminal",
    ]
    assert captured["cmd"][captured["cmd"].index("--allowedTools") + 1] == "mcp__hermes__*"


def test_runtime_mcp_config_includes_parent_tool_proxy_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        del kwargs
        mcp_path = Path(cmd[cmd.index("--mcp-config") + 1])
        captured["mcp"] = json.loads(mcp_path.read_text(encoding="utf-8"))
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-123"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use a tool if needed."}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
            parent_tool_proxy_url="http://127.0.0.1:12345",
            parent_tool_proxy_token="secret-token",
        )

    env = captured["mcp"]["mcpServers"]["hermes"]["env"]
    assert env["HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_URL"] == "http://127.0.0.1:12345"
    assert env["HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY_TOKEN"] == "secret-token"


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
            + "\n"
            + json.dumps(
                {
                    "event": "tool.activity",
                    "name": "terminal",
                    "args": {"command": "pwd"},
                    "preview": "pwd",
                    "description": "terminal command running (12s elapsed)",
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use terminal"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
            tool_progress_callback=progress_callback,
        )

    assert events == [
        ("tool.started", "terminal", "pwd", {"command": "pwd"}, {"source": "claude_cli_mcp"}),
        (
            "tool.activity",
            "terminal",
            "pwd",
            {"command": "pwd"},
            {
                "description": "terminal command running (12s elapsed)",
                "source": "claude_cli_mcp",
            },
        ),
    ]


def test_runtime_captures_internal_hermes_mcp_tool_events(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        del cmd, kwargs
        lines = [
            {"type": "system", "session_id": "sess-tools"},
            {
                "type": "assistant",
                "session_id": "sess-tools",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "mcp__hermes__terminal",
                            "input": {"command": "echo CLI_SHADOW_NEEDLE"},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "session_id": "sess-tools",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_1",
                            "content": "CLI_SHADOW_NEEDLE OK",
                        }
                    ]
                },
            },
            {"type": "result", "result": "done", "session_id": "sess-tools"},
        ]
        return SimpleNamespace(
            returncode=0,
            stdout="\n".join(json.dumps(line) for line in lines) + "\n",
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            response = runtime.complete(
                model="sonnet",
                messages=[{"role": "user", "content": "Use terminal"}],
                tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
            )

    events = response.choices[0].message._claude_cli_internal_tool_events
    assert events == [
        {
            "kind": "tool_call",
            "tool_call_id": "toolu_1",
            "tool_name": "terminal",
            "raw_tool_name": "mcp__hermes__terminal",
            "arguments": {"command": "echo CLI_SHADOW_NEEDLE"},
            "session_id": "sess-tools",
        },
        {
            "kind": "tool_result",
            "tool_call_id": "toolu_1",
            "tool_name": "terminal",
            "content": "CLI_SHADOW_NEEDLE OK",
            "is_error": False,
            "session_id": "sess-tools",
        },
    ]

    from agent.transports.chat_completions import ChatCompletionsTransport

    normalized = ChatCompletionsTransport().normalize_response(response)
    assert normalized.claude_cli_internal_tool_events == events
    assert "Claude CLI Hermes MCP tool_call" in caplog.text
    assert "Claude CLI Hermes MCP tool_result" in caplog.text
    assert "tool=terminal" in caplog.text
    assert "tool_call_id=toolu_1" in caplog.text
    assert "content_chars=20" in caplog.text
    assert "echo CLI_SHADOW_NEEDLE" not in caplog.text
    assert "CLI_SHADOW_NEEDLE OK" not in caplog.text


def test_runtime_ignores_toolsearch_results_in_internal_tool_events(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        del cmd, kwargs
        lines = [
            {
                "type": "assistant",
                "session_id": "sess-tools",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_search",
                            "name": "ToolSearch",
                            "input": {"query": "terminal"},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "session_id": "sess-tools",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_search",
                            "content": "No matching deferred tools found",
                        }
                    ]
                },
            },
            {
                "type": "assistant",
                "session_id": "sess-tools",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_hermes",
                            "name": "mcp__hermes__terminal",
                            "input": {"command": "echo ok"},
                        }
                    ]
                },
            },
            {
                "type": "user",
                "session_id": "sess-tools",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_hermes",
                            "content": "ok",
                        }
                    ]
                },
            },
            {"type": "result", "result": "done", "session_id": "sess-tools"},
        ]
        return SimpleNamespace(
            returncode=0,
            stdout="\n".join(json.dumps(line) for line in lines) + "\n",
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(
            model="sonnet",
            messages=[{"role": "user", "content": "Use terminal"}],
            tools=[{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}],
        )

    events = response.choices[0].message._claude_cli_internal_tool_events
    assert [event["kind"] for event in events] == ["tool_call", "tool_result"]
    assert [event["tool_name"] for event in events] == ["terminal", "terminal"]
    assert {event["tool_call_id"] for event in events} == {"toolu_hermes"}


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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])

    assert "fresh_reason=no_binding" in caplog.text
    assert "hermes_session_id=hermes-1" in caplog.text
    assert "prompt_tokens=10" in caplog.text
    assert "completion_tokens=4" in caplog.text
    assert "cached_tokens=6" in caplog.text
    assert "cache_write_tokens=2" in caplog.text
    assert "session_jsonl_bytes=18" in caplog.text


def test_runtime_exposes_session_jsonl_context_pressure_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    transcript = [
        {
            "type": "user",
            "sessionId": "sess-pressure",
            "message": {"role": "user", "content": "u" * 1200},
        },
        {
            "type": "assistant",
            "sessionId": "sess-pressure",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "a" * 1200}],
            },
        },
    ]
    (claude_session_dir / "sess-pressure.jsonl").write_text(
        "\n".join(json.dumps(item) for item in transcript) + "\n",
        encoding="utf-8",
    )

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '{"type":"result","result":"ok","session_id":"sess-pressure",'
                '"usage":{"input_tokens":10,"output_tokens":4}}\n'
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

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])

    assert response.usage.prompt_tokens == 10
    assert response.usage.context_pressure_tokens >= 600


def test_context_probe_command_is_forked_bare_and_keeps_slash_commands(tmp_path):
    runtime = ClaudeCliRuntime(
        command="claude",
        args=[
            "--disable-slash-commands",
            "--tools",
            "ToolSearch",
            "--mcp-config",
            "mcp.json",
            "--strict-mcp-config",
        ],
        cwd=str(tmp_path),
        session_key="chat-1",
    )

    cmd = runtime._build_context_probe_command(
        session_id="sess-context",
        model="claude-opus-4-8[1m]",
    )

    assert "--bare" in cmd
    assert "--fork-session" in cmd
    assert "--verbose" in cmd
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--resume") + 1] == "sess-context"
    assert cmd[cmd.index("--model") + 1] == "claude-opus-4-8[1m]"
    assert "--disable-slash-commands" not in cmd
    assert "--tools" not in cmd
    assert "--mcp-config" not in cmd
    assert "--strict-mcp-config" not in cmd
    assert cmd[-1] == "/context"


def test_runtime_prefers_forked_context_probe_for_pressure_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.setenv("HERMES_CLAUDE_CLI_CONTEXT_PROBE_MIN_JSONL_BYTES", "1")
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    main_jsonl = claude_session_dir / "sess-context.jsonl"
    main_jsonl.write_text(
        json.dumps({
            "type": "user",
            "sessionId": "sess-context",
            "message": {"role": "user", "content": "x" * 4096},
        }) + "\n",
        encoding="utf-8",
    )
    fork_jsonl = claude_session_dir / "fork-context.jsonl"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "/context" in cmd:
            fork_jsonl.write_text('{"type":"user"}\n', encoding="utf-8")
            return SimpleNamespace(
                returncode=0,
                stdout=(
                    '{"type":"result","result":"## Context Usage\\n\\n'
                    '**Tokens:** 415.3k / 1m (42%)\\n",'
                    '"session_id":"fork-context","usage":{"input_tokens":0,"output_tokens":0}}\n'
                ),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '{"type":"result","result":"ok","session_id":"sess-context",'
                '"usage":{"input_tokens":10,"output_tokens":4}}\n'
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

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])

    assert response.usage.context_pressure_tokens == 415_300
    assert len(calls) == 2
    assert "/context" in calls[1]
    assert "--bare" in calls[1]
    assert "--fork-session" in calls[1]
    assert "--disable-slash-commands" not in calls[1]
    assert main_jsonl.exists()
    assert not fork_jsonl.exists()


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

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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


def test_runtime_fable_toolless_resume_uses_fork_session_delta(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=0,
                stdout='{"type":"result","result":"ok 1","session_id":"sess-fable"}\n',
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"fork ok","session_id":"sess-fork"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "bist du immer noch da?"},
    ]
    with caplog.at_level(logging.WARNING, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="claude-fable-5", messages=first_messages, tools=[])
            response = runtime.complete(model="claude-fable-5", messages=second_messages, tools=[])

    assert len(calls) == 2
    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-fable"
    assert "--fork-session" in calls[1]["cmd"]
    assert "--session-id" not in calls[1]["cmd"]
    assert "--system-prompt" not in calls[1]["cmd"]
    assert "first" not in calls[1]["input"]
    assert "ok 1" not in calls[1]["input"]
    assert "bist du immer noch da?" in calls[1]["input"]
    assert response.choices[0].message.content == "fork ok"
    assert runtime._load_binding()["session_id"] == "sess-fork"
    assert "Fable resume hit Anthropic Usage Policy block" not in caplog.text


def test_runtime_fable_tool_enabled_followup_uses_fresh_session(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=0,
                stdout='{"type":"result","result":"ok 1","session_id":"sess-fable"}\n',
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"fresh ok","session_id":"sess-fresh"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "bist du immer noch da?"},
    ]
    tools = [{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}]

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="claude-fable-5", messages=first_messages, tools=tools)
            response = runtime.complete(model="claude-fable-5", messages=second_messages, tools=tools)

    assert len(calls) == 2
    assert "--resume" not in calls[1]["cmd"]
    assert "--fork-session" not in calls[1]["cmd"]
    assert "--session-id" in calls[1]["cmd"]
    assert "--system-prompt" in calls[1]["cmd"]
    assert "first" in calls[1]["input"]
    assert "ok 1" in calls[1]["input"]
    assert "bist du immer noch da?" in calls[1]["input"]
    assert response.choices[0].message.content == "fresh ok"
    assert runtime._load_binding()["session_id"] == "sess-fresh"
    assert "Fable tool-enabled resume disabled" in caplog.text


def test_runtime_transactional_fable_tool_followup_forks_and_promotes(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_FABLE_TRANSACTIONAL_MCP", "1")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        session_id = "sess-parent" if len(calls) == 1 else "sess-child"
        return SimpleNamespace(
            returncode=0,
            stdout=(
                f'{{"type":"result","result":"ok {len(calls)}",'
                f'"session_id":"{session_id}"}}\n'
            ),
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    tools = [{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}]
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "second"},
    ]

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(model="claude-fable-5", messages=first_messages, tools=tools)
        runtime.complete(model="claude-fable-5", messages=second_messages, tools=tools)

    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-parent"
    assert "--fork-session" in calls[1]["cmd"]
    assert "--system-prompt" not in calls[1]["cmd"]
    assert "second" in calls[1]["input"]
    assert "first" not in calls[1]["input"]
    assert runtime._load_binding()["session_id"] == "sess-child"


def test_runtime_transactional_fable_profile_can_disable_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        return SimpleNamespace(
            returncode=0,
            stdout=(
                f'{{"type":"result","result":"ok {len(calls)}",'
                f'"session_id":"sess-{len(calls)}"}}\n'
            ),
            stderr="",
        )

    runtime = ClaudeCliRuntime(
        command="claude",
        args=[],
        cwd=str(tmp_path),
        session_key="chat-1",
        transactional_fable_mcp=True,
        resume_fable_sessions=False,
    )
    tools = [{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}]
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "second"},
    ]

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(model="claude-fable-5", messages=first_messages, tools=tools)
        runtime.complete(model="claude-fable-5", messages=second_messages, tools=tools)

    assert "--resume" not in calls[1]["cmd"]
    assert "--fork-session" not in calls[1]["cmd"]
    assert "--session-id" in calls[1]["cmd"]
    assert "--system-prompt" in calls[1]["cmd"]
    assert "first" in calls[1]["input"]
    assert "second" in calls[1]["input"]


def test_runtime_fable_live_stdio_reuses_process_and_sends_only_delta(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    class FakeStdin:
        def __init__(self):
            self.lines = []

        def write(self, value):
            self.lines.append(value)

        def flush(self):
            return None

    fake_proc = SimpleNamespace(stdin=FakeStdin(), pid=1234, poll=lambda: None)
    output = queue.Queue()
    output.put('{"type":"result","result":"one","session_id":"live-1"}\n')
    output.put(
        '{"type":"result","result":"two","session_id":"live-1",'
        '"usage":{"input_tokens":20,"cache_read_input_tokens":15}}\n'
    )
    runtime = ClaudeCliRuntime(
        command="claude",
        args=[],
        cwd=str(tmp_path),
        session_key="chat-live",
        live_fable_stdio=True,
    )

    def fake_start(**kwargs):
        runtime._live_proc = fake_proc
        runtime._live_stdout = output
        runtime._live_fingerprint = kwargs["fingerprint"]

    first = [
        {"role": "system", "content": "stable"},
        {"role": "user", "content": "first"},
    ]
    second = first + [
        {"role": "assistant", "content": "one"},
        {"role": "user", "content": "second"},
    ]
    with patch.object(runtime, "_start_live_process", side_effect=fake_start) as start:
        runtime.complete(model="claude-fable-5", messages=first, tools=[])
        response = runtime.complete(model="claude-fable-5", messages=second, tools=[])

    assert start.call_count == 1
    sent = [json.loads(line)["message"]["content"] for line in fake_proc.stdin.lines]
    assert "first" in sent[0]
    assert "second" in sent[1]
    assert "first" not in sent[1]
    assert response.choices[0].message.content == "two"
    assert response.usage.prompt_tokens_details.cached_tokens == 15
    assert runtime._load_binding()["transport"] == "live-stdio"


def test_runtime_fable_live_stdio_policy_block_keeps_process_for_next_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    class FakeStdin:
        def __init__(self):
            self.lines = []

        def write(self, value):
            self.lines.append(value)

        def flush(self):
            return None

    fake_proc = SimpleNamespace(stdin=FakeStdin(), pid=1234, poll=lambda: None)
    output = queue.Queue()
    output.put(
        '{"type":"result","is_error":true,"session_id":"live-1",'
        '"result":"Claude Code is unable to respond; blocked under Anthropic usage policy"}\n'
    )
    output.put('{"type":"result","result":"recovered","session_id":"live-1"}\n')
    runtime = ClaudeCliRuntime(
        command="claude",
        args=[],
        cwd=str(tmp_path),
        session_key="chat-live-policy",
        live_fable_stdio=True,
    )

    def fake_start(**kwargs):
        runtime._live_proc = fake_proc
        runtime._live_stdout = output
        runtime._live_fingerprint = kwargs["fingerprint"]

    first = [{"role": "user", "content": "first"}]
    second = first + [
        {"role": "assistant", "content": "blocked"},
        {"role": "user", "content": "continue harmlessly"},
    ]
    with patch.object(runtime, "_start_live_process", side_effect=fake_start) as start:
        refusal = runtime.complete(model="claude-fable-5", messages=first, tools=[])
        recovered = runtime.complete(model="claude-fable-5", messages=second, tools=[])

    assert start.call_count == 1
    assert "unable to respond" in refusal.choices[0].message.content
    assert recovered.choices[0].message.content == "recovered"


def test_runtime_transactional_fable_refusal_preserves_parent_and_skips_failed_turn(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.setenv("HERMES_FABLE_TRANSACTIONAL_MCP", "1")
    calls = []
    rejected_transcript = (
        tmp_path
        / "user-home"
        / ".claude"
        / "projects"
        / "-tmp-project"
        / "sess-rejected.jsonl"
    )
    aup_error = (
        "API Error: Claude Code is unable to respond to this request, which appears "
        "to violate our Usage Policy."
    )

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=0,
                stdout='{"type":"result","result":"ok 1","session_id":"sess-parent"}\n',
                stderr="",
            )
        if len(calls) == 2:
            rejected_transcript.parent.mkdir(parents=True, exist_ok=True)
            rejected_transcript.write_text('{"type":"user"}\n', encoding="utf-8")
            return SimpleNamespace(
                returncode=1,
                stdout='{"type":"system","session_id":"sess-rejected"}\n',
                stderr=aup_error,
            )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"recovered","session_id":"sess-recovered"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    tools = [{"type": "function", "function": {"name": "terminal", "parameters": {"type": "object"}}}]
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    refused_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "blocked biology turn"},
    ]
    recovery_messages = refused_messages + [
        {
            "role": "assistant",
            "content": "Der letzte gute Fable-Kontext wurde unverändert erhalten.",
        },
        {"role": "user", "content": "safe recovery turn"},
    ]

    with caplog.at_level(logging.WARNING, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="claude-fable-5", messages=first_messages, tools=tools)
            with pytest.raises(RuntimeError, match="Usage Policy"):
                runtime.complete(model="claude-fable-5", messages=refused_messages, tools=tools)
            binding_after_refusal = runtime._load_binding()
            response = runtime.complete(
                model="claude-fable-5",
                messages=recovery_messages,
                tools=tools,
            )

    assert len(calls) == 3
    assert binding_after_refusal["session_id"] == "sess-parent"
    assert binding_after_refusal["sent_message_count"] == len(refused_messages)
    assert not rejected_transcript.exists()
    assert calls[2]["cmd"][calls[2]["cmd"].index("--resume") + 1] == "sess-parent"
    assert "--fork-session" in calls[2]["cmd"]
    assert "safe recovery turn" in calls[2]["input"]
    assert "blocked biology turn" not in calls[2]["input"]
    assert "letzte gute Fable-Kontext" not in calls[2]["input"]
    assert response.choices[0].message.content == "recovered"
    assert runtime._load_binding()["session_id"] == "sess-recovered"
    assert "preserving parent binding" in caplog.text
    assert "retrying once fresh" not in caplog.text


def test_runtime_fable_fork_resume_policy_block_retries_once_fresh(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []
    streamed: list[str] = []
    aup_error = (
        "API Error: Claude Code is unable to respond to this request, which appears "
        "to violate our Usage Policy. This request triggered restrictions on "
        "violative cyber content and was blocked under Anthropic's Usage Policy."
    )

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        stdout_line_callback = kwargs.get("stdout_line_callback")
        if callable(stdout_line_callback):
            stdout_line_callback(
                '{"type":"assistant","message":{"content":[{"type":"text","text":"visible stream"}]}}\n'
            )
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=0,
                stdout='{"type":"result","result":"ok 1","session_id":"sess-fable"}\n',
                stderr="",
            )
        if len(calls) == 2:
            return SimpleNamespace(returncode=1, stdout="", stderr=aup_error)
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"fresh ok","session_id":"sess-fresh"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "first"},
    ]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "bist du immer noch da?"},
    ]
    with caplog.at_level(logging.WARNING, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="claude-fable-5", messages=first_messages, tools=[])
            response = runtime.complete(
                model="claude-fable-5",
                messages=second_messages,
                tools=[],
                stream_callback=streamed.append,
            )

    assert len(calls) == 3
    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-fable"
    assert "--fork-session" in calls[1]["cmd"]
    assert "--resume" not in calls[2]["cmd"]
    assert "--fork-session" not in calls[2]["cmd"]
    assert "--session-id" in calls[2]["cmd"]
    assert "--system-prompt" in calls[2]["cmd"]
    assert "first" in calls[2]["input"]
    assert "ok 1" in calls[2]["input"]
    assert "bist du immer noch da?" in calls[2]["input"]
    assert streamed == ["visible stream"]
    assert response.choices[0].message.content == "fresh ok"
    assert runtime._load_binding()["session_id"] == "sess-fresh"
    assert "Fable resume hit Anthropic Usage Policy block" in caplog.text


def test_runtime_non_fable_resume_policy_block_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    calls = []
    aup_error = (
        "API Error: Claude Code is unable to respond to this request, which appears "
        "to violate our Usage Policy. This request triggered restrictions on "
        "violative cyber content and was blocked under Anthropic's Usage Policy."
    )

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "input": kwargs.get("input")})
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=0,
                stdout='{"type":"result","result":"ok 1","session_id":"sess-sonnet"}\n',
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr=aup_error)

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    first_messages = [{"role": "user", "content": "first"}]
    second_messages = first_messages + [
        {"role": "assistant", "content": "ok 1"},
        {"role": "user", "content": "second"},
    ]

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=first_messages, tools=[])
        with pytest.raises(RuntimeError, match="Usage Policy"):
            runtime.complete(model="sonnet", messages=second_messages, tools=[])

    assert len(calls) == 2
    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-sonnet"
    assert runtime._load_binding()["session_id"] == "sess-sonnet"


def test_runtime_prefix_hash_ignores_replayed_gateway_metadata(tmp_path, monkeypatch, caplog):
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
    second_messages = [
        {"role": "system", "content": "stable system"},
        {
            "role": "user",
            "content": "first",
            "timestamp": 1782077739.0,
            "message_id": "telegram:990107201:1",
        },
        {"role": "assistant", "content": "ok 1", "timestamp": 1782077740.0},
        {"role": "user", "content": "second"},
    ]

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=first_messages, tools=[])
            runtime.complete(model="sonnet", messages=second_messages, tools=[])

    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-1"
    assert "second" in calls[1]["input"]
    assert "stable system" not in calls[1]["input"]
    assert "ok 1" not in calls[1]["input"]
    resume_logs = [
        record.message
        for record in caplog.records
        if "Claude CLI runtime request" in record.message and "mode=resume" in record.message
    ]
    assert resume_logs
    assert "prefix_changed=False" in resume_logs[-1]
    assert "context_changed=False" in resume_logs[-1]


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

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=first_messages, tools=[])

    bindings = runtime._load_all_bindings()
    bindings[runtime.session_key].pop("runtime_contract_version", None)
    runtime._session_file.write_text(json.dumps(bindings), encoding="utf-8")

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "--system-prompt" in calls[0]["cmd"]
    assert "first" in calls[0]["input"]
    assert "second" in calls[0]["input"]


def test_runtime_compacted_binding_starts_fresh_session(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    (claude_session_dir / "old-sess.jsonl").write_text(
        '{"type":"user","isCompactSummary":true,'
        '"isVisibleInTranscriptOnly":true,'
        '"message":{"content":[{"type":"text","text":"This session is being continued from a previous conversation that ran out of context."}]}}\n',
        encoding="utf-8",
    )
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
            "session_id": "old-sess",
            "sent_message_count": 2,
            "prefix_hash": runtime._messages_hash(messages[:2]),
            "context_hash": runtime._context_hash(model="sonnet", messages=messages, tools=[]),
            "runtime_contract_version": _RUNTIME_CONTRACT_VERSION,
        }
    )

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "first" in calls[0]["input"]
    assert "second" in calls[0]["input"]
    assert "fresh_reason=binding_stale_transcript_marker" in caplog.text


def test_runtime_legacy_invoke_binding_starts_fresh_session(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    (claude_session_dir / "old-sess.jsonl").write_text(
        '{"type":"assistant","message":{"content":[{"type":"text",'
        '"text":"<invoke name=\\"hermes:bash\\"><parameter name=\\"command\\">pwd</parameter></invoke>"}]}}\n',
        encoding="utf-8",
    )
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
            "session_id": "old-sess",
            "sent_message_count": 2,
            "prefix_hash": runtime._messages_hash(messages[:2]),
            "context_hash": runtime._context_hash(model="sonnet", messages=messages, tools=[]),
            "runtime_contract_version": _RUNTIME_CONTRACT_VERSION,
        }
    )

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "fresh_reason=binding_stale_transcript_marker" in caplog.text


@pytest.mark.parametrize(
    "bad_text",
    [
        '<invoke name="terminal"><parameter name="command">pwd</parameter></invoke>',
        '<invoke name="mcp__hermes__terminal"><parameter name="command">pwd</parameter></invoke>',
        '`````tool\n{"name":"mcp__hermes__terminal","input":{"command":"pwd"}}\n`````',
        "```bash\npwd\n```\n\nLass mich das ausführen.",
        "```bash\npwd\n```\n\nIch arbeite das jetzt mit den Hermes MCP Tools ab.",
        "```bash\npwd\n```\n\nMoment — ich hab oben nur Text ausgegeben statt echte Tool-Calls.",
        "Your tool call was malformed and could not be parsed. Please retry.",
    ],
)
def test_runtime_mcp_text_artifact_binding_starts_fresh_session(tmp_path, monkeypatch, caplog, bad_text):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    event_type = "user" if "malformed" in bad_text else "assistant"
    role = "user" if event_type == "user" else "assistant"
    (claude_session_dir / "old-sess.jsonl").write_text(
        json.dumps(
            {
                "type": event_type,
                "isMeta": event_type == "user",
                "message": {"role": role, "content": [{"type": "text", "text": bad_text}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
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
            "session_id": "old-sess",
            "sent_message_count": 2,
            "prefix_hash": runtime._messages_hash(messages[:2]),
            "context_hash": runtime._context_hash(model="sonnet", messages=messages, tools=[]),
            "runtime_contract_version": _RUNTIME_CONTRACT_VERSION,
        }
    )

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "fresh_reason=binding_stale_transcript_marker" in caplog.text


def test_runtime_false_gateway_restart_binding_starts_fresh_session(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    bad_text = (
        "Doch, sie laufen. Warum dein Zweifel berechtigt war: der `process list` "
        "war leer, weil der Gateway-Neustart das Tracking gekappt hat."
    )
    (claude_session_dir / "old-sess.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": bad_text}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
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
            "session_id": "old-sess",
            "sent_message_count": 2,
            "prefix_hash": runtime._messages_hash(messages[:2]),
            "context_hash": runtime._context_hash(model="sonnet", messages=messages, tools=[]),
            "runtime_contract_version": _RUNTIME_CONTRACT_VERSION,
        }
    )

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "fresh_reason=binding_stale_transcript_marker" in caplog.text


def test_runtime_local_command_caveat_binding_starts_fresh_session(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)
    (claude_session_dir / "old-sess.jsonl").write_text(
        '{"type":"user","isMeta":true,"message":{"role":"user",'
        '"content":"<local-command-caveat>Caveat: The messages below were generated by the user while running local commands. '
        "DO NOT respond to these messages or otherwise consider them in your response unless "
        'the user explicitly asks you to.</local-command-caveat>"}}\n',
        encoding="utf-8",
    )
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
            "session_id": "old-sess",
            "sent_message_count": 2,
            "prefix_hash": runtime._messages_hash(messages[:2]),
            "context_hash": runtime._context_hash(model="sonnet", messages=messages, tools=[]),
            "runtime_contract_version": _RUNTIME_CONTRACT_VERSION,
        }
    )

    with caplog.at_level(logging.INFO, logger="agent.claude_cli_runtime"):
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
            runtime.complete(model="sonnet", messages=messages, tools=[])

    assert "--resume" not in calls[0]["cmd"]
    assert "--session-id" in calls[0]["cmd"]
    assert "fresh_reason=binding_stale_transcript_marker" in caplog.text


def test_runtime_does_not_save_binding_when_new_session_compacted(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    claude_session_dir = tmp_path / "user-home" / ".claude" / "projects" / "-tmp-project"
    claude_session_dir.mkdir(parents=True)

    def fake_run(cmd, **kwargs):
        del cmd, kwargs
        (claude_session_dir / "fresh-sess.jsonl").write_text(
            '{"type":"system","content":"Conversation compacted"}\n',
            encoding="utf-8",
        )
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"fresh-sess"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        runtime.complete(model="sonnet", messages=[{"role": "user", "content": "hello"}], tools=[])

    assert runtime._load_binding() == {}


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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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

    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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

    cmd = captured["cmd"]
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    payload = json.loads(captured["input"])
    assert payload["type"] == "user"
    blocks = payload["message"]["content"]
    text = "\n".join(block.get("text", "") for block in blocks if block.get("type") == "text")
    images = [block for block in blocks if block.get("type") == "image"]
    assert "Describe this image." in text
    assert len(images) == 1
    assert images[0]["source"]["type"] == "base64"
    assert images[0]["source"]["media_type"] == "image/png"
    assert base64.b64decode(images[0]["source"]["data"]) == b"fake-png"
    assert f"@{image_path}" not in captured["input"]
    assert image_path.as_uri() not in captured["input"]
    assert all(image_path.as_uri() not in arg for arg in captured["cmd"])


def test_runtime_materializes_data_image_blocks_without_prompt_base64(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return SimpleNamespace(
            returncode=0,
            stdout='{"type":"result","result":"ok","session_id":"sess-1"}\n',
            stderr="",
        )

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="vision-doc")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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

    cmd = captured["cmd"]
    assert cmd[cmd.index("--input-format") + 1] == "stream-json"
    assert "data:image" not in captured["input"]
    payload = json.loads(captured["input"])
    blocks = payload["message"]["content"]
    text = "\n".join(block.get("text", "") for block in blocks if block.get("type") == "text")
    images = [block for block in blocks if block.get("type") == "image"]
    assert "aGVsbG8=" not in text
    assert len(images) == 1
    assert images[0]["source"]["media_type"] == "image/png"
    assert images[0]["source"]["data"] == "aGVsbG8="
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    assert calls[1]["cmd"][calls[1]["cmd"].index("--model") + 1] == "claude-opus-4-7[1m]"
    assert calls[1]["cmd"][calls[1]["cmd"].index("--resume") + 1] == "sess-1"


def test_claude_cli_env_clears_host_managed_and_provider_vars(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "api-key")
    monkeypatch.setenv("ANTHROPIC_API_TOKEN", "api-token")
    monkeypatch.setenv("ANTHROPIC_TOKEN", "oauth-token")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "headers")
    monkeypatch.setenv("ANTHROPIC_UNIX_SOCKET", "socket")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/claude-config")
    monkeypatch.setenv("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "1")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel")

    env = build_claude_cli_subprocess_env()

    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_API_TOKEN" not in env
    assert "ANTHROPIC_TOKEN" not in env
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env
    assert "ANTHROPIC_UNIX_SOCKET" not in env
    assert "CLAUDE_CONFIG_DIR" not in env
    assert "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST" not in env
    assert "CLAUDE_CODE_USE_VERTEX" not in env
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-token"


def test_claude_cli_env_prefers_explicit_claude_code_oauth_token(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_TOKEN", "anthropic-oauth-token")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "claude-code-oauth-token")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")

    env = build_claude_cli_subprocess_env()

    assert "ANTHROPIC_TOKEN" not in env
    assert "CLAUDE_CODE_USE_VERTEX" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "claude-code-oauth-token"


def test_runtime_raises_with_cli_stderr(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="Not logged in")

    runtime = ClaudeCliRuntime(command="claude", args=[], cwd=str(tmp_path), session_key="chat-1")
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
        with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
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
    with patch("agent.claude_cli_runtime.ClaudeCliRuntime._run_subprocess", side_effect=fake_run):
        response = client.chat.completions.create(
            model="sonnet",
            messages=[{"role": "user", "content": "hello"}],
        )

    assert response.choices[0].message.content == "facade ok"


def test_mcp_tool_definitions_expose_bridgeable_native_recall_tools(monkeypatch):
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
            {"type": "function", "function": {"name": "clarify", "parameters": {"type": "object"}}},
            {"type": "function", "function": {"name": "delegate_task", "parameters": {"type": "object"}}},
        ],
    )

    names = {tool["name"] for tool in mcp_tools_serve._mcp_tool_definitions()}

    assert names == {"read_file", "memory", "session_search"}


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
