from __future__ import annotations

import time
from types import SimpleNamespace


def test_claude_cli_tool_progress_extends_non_stream_stale_window(monkeypatch, tmp_path):
    """A busy Claude CLI MCP run must not be killed by the 90s-style wall clock."""
    from agent import chat_completion_helpers as h

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / ".env").write_text("", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")

    sentinel = SimpleNamespace(ok=True)
    activity: list[str] = []
    seen_callbacks: list[str] = []

    class FakeClaudeCliRuntime:
        def complete(self, **kwargs):
            cb = kwargs.get("tool_progress_callback")
            assert callable(cb)
            time.sleep(0.25)
            cb("tool.started", "terminal", "pwd", {"command": "pwd"})
            seen_callbacks.append("progress")
            time.sleep(0.15)
            return sentinel

    agent = SimpleNamespace(
        api_mode="claude_cli",
        _claude_cli_runtime=FakeClaudeCliRuntime(),
        provider="anthropic",
        model="claude-opus-4-7",
        stream_delta_callback=None,
        _interrupt_requested=False,
        _compute_non_stream_stale_timeout=lambda _payload: 0.2,
        _touch_activity=lambda desc: activity.append(desc),
        _emit_status=lambda *_args, **_kwargs: None,
    )

    response = h.interruptible_api_call(
        agent,
        {
            "model": agent.model,
            "messages": [{"role": "user", "content": "use terminal"}],
            "tools": [{"type": "function", "function": {"name": "terminal"}}],
        },
    )

    assert response is sentinel
    assert seen_callbacks == ["progress"]
    assert any("claude cli tool.started: terminal" in item for item in activity)
