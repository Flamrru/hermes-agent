from types import SimpleNamespace

from agent.chat_completion_helpers import build_api_kwargs
from agent.fable_tool_router import (
    current_turn_needs_tool_worker,
    maybe_run_fable_tool_worker,
)


def _agent(**overrides):
    base = {
        "model": "claude-fable-5",
        "api_mode": "claude_cli",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "parameters": {"type": "object"},
                },
            }
        ],
        "valid_tool_names": {"read_file"},
        "max_tokens": None,
        "reasoning_config": None,
        "request_overrides": None,
        "tool_progress_callback": None,
        "log_prefix": "",
        "_model_supports_vision": lambda: False,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_fable_claude_cli_suppresses_direct_tools_in_api_kwargs(monkeypatch):
    monkeypatch.delenv("HERMES_FABLE_TOOL_ROUTER", raising=False)
    agent = _agent()

    kwargs = build_api_kwargs(agent, [{"role": "user", "content": "hi"}])

    assert kwargs["tools"] == []


def test_non_fable_keeps_tools_in_api_kwargs(monkeypatch):
    monkeypatch.delenv("HERMES_FABLE_TOOL_ROUTER", raising=False)
    agent = _agent(model="claude-opus-4-8")

    kwargs = build_api_kwargs(agent, [{"role": "user", "content": "hi"}])

    assert kwargs["tools"] == agent.tools


def test_fable_tool_intent_detector_is_conservative():
    assert current_turn_needs_tool_worker("Bitte lies die Datei /tmp/x", {"read_file"})
    assert current_turn_needs_tool_worker("Führe aus: printf OK", {"terminal"})
    assert current_turn_needs_tool_worker("Öffne https://example.com", {"browser_navigate"})
    assert not current_turn_needs_tool_worker("Erkläre mir kurz den Unterschied.", {"read_file"})
    assert not current_turn_needs_tool_worker("Bitte lies die Datei /tmp/x", set())


def test_fable_tool_worker_runs_only_for_tool_intent(monkeypatch):
    calls = []

    def fake_worker(agent, *, user_message, messages, task_id, worker_model, max_iterations):
        calls.append(
            {
                "user_message": user_message,
                "task_id": task_id,
                "worker_model": worker_model,
                "max_iterations": max_iterations,
            }
        )
        return "WORKER_OK"

    monkeypatch.setattr("agent.fable_tool_router._run_opus_tool_worker", fake_worker)
    agent = _agent()

    no_context = maybe_run_fable_tool_worker(
        agent,
        user_message="Antworte nur OK.",
        messages=[{"role": "user", "content": "Antworte nur OK."}],
        task_id="turn-1",
    )
    context = maybe_run_fable_tool_worker(
        agent,
        user_message="Lies die Datei /tmp/x.",
        messages=[{"role": "user", "content": "Lies die Datei /tmp/x."}],
        task_id="turn-2",
    )

    assert no_context == ""
    assert len(calls) == 1
    assert calls[0]["task_id"] == "turn-2"
    assert "WORKER_OK" in context
    assert "Hermes internal Opus tool-worker report" in context
