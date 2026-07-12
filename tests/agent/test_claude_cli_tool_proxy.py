import json
import urllib.request
from types import SimpleNamespace

from agent.claude_cli_tool_proxy import ClaudeCliParentToolProxy


def test_parent_tool_proxy_executes_tool_on_agent():
    class FakeAgent:
        valid_tool_names = {"terminal"}
        _session_messages = [{"role": "user", "content": "hello"}]
        session_id = "sess-1"

        def _execute_tool_calls(self, assistant_message, messages, effective_task_id):
            call = assistant_message.tool_calls[0]
            args = json.loads(call.function.arguments)
            messages.append(
                {
                    "role": "tool",
                    "name": call.function.name,
                    "tool_call_id": call.id,
                    "content": f"{effective_task_id}:{args['command']}",
                }
            )

    with ClaudeCliParentToolProxy(FakeAgent(), task_id="task-1") as proxy:
        payload = json.dumps(
            {
                "name": "terminal",
                "arguments": {"command": "pwd"},
                "tool_call_id": "toolu_1",
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            proxy.url + "/call",
            data=payload,
            headers={
                "Authorization": f"Bearer {proxy.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))

    assert body == {"ok": True, "result": "task-1:pwd"}


def test_parent_tool_proxy_rejects_unknown_tools():
    class FakeAgent:
        valid_tool_names = {"read_file"}
        _session_messages = []
        session_id = "sess-1"

        def _repair_tool_call(self, name):
            return None

        def _execute_tool_calls(self, *_args):
            raise AssertionError("unknown tool should not execute")

    with ClaudeCliParentToolProxy(FakeAgent(), task_id="task-1") as proxy:
        payload = json.dumps({"name": "terminal", "arguments": {}}).encode("utf-8")
        request = urllib.request.Request(
            proxy.url + "/call",
            data=payload,
            headers={"Authorization": f"Bearer {proxy.token}"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))

    assert body["ok"] is True
    result = json.loads(body["result"])
    assert "does not exist" in result["error"]


def test_parent_tool_proxy_omits_multimodal_base64_text_results():
    class FakeAgent:
        valid_tool_names = {"vision_analyze"}
        _session_messages = []
        session_id = "sess-1"

        def _execute_tool_calls(self, assistant_message, messages, effective_task_id):
            call = assistant_message.tool_calls[0]
            messages.append(
                {
                    "role": "tool",
                    "name": call.function.name,
                    "tool_call_id": call.id,
                    "content": [
                        {"type": "text", "text": "Image text fallback"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AAAA"},
                        },
                    ],
                }
            )

    with ClaudeCliParentToolProxy(FakeAgent(), task_id="task-1") as proxy:
        payload = json.dumps(
            {
                "name": "vision_analyze",
                "arguments": {"image_url": "/tmp/x.png", "question": "?"},
                "tool_call_id": "toolu_vision",
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            proxy.url + "/call",
            data=payload,
            headers={
                "Authorization": f"Bearer {proxy.token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read().decode("utf-8"))

    assert body["ok"] is True
    assert "Image text fallback" in body["result"]
    assert "data:image" not in body["result"]
    assert "image attachment omitted" in body["result"]


def test_interruptible_claude_cli_call_passes_parent_proxy_to_runtime():
    from agent import chat_completion_helpers as h

    captured = {}
    sentinel = object()

    class FakeRuntime:
        def complete(self, **kwargs):
            captured.update(kwargs)
            return sentinel

    agent = SimpleNamespace(
        api_mode="claude_cli",
        _claude_cli_runtime=FakeRuntime(),
        provider="anthropic",
        model="claude-opus-4-8",
        stream_delta_callback=None,
        _interrupt_requested=False,
        _current_task_id="task-1",
        session_id="sess-1",
        _compute_non_stream_stale_timeout=lambda _payload: 30.0,
        _touch_activity=lambda _desc: None,
        _execute_tool_calls=lambda *_args, **_kwargs: None,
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
    assert captured["parent_tool_proxy_url"].startswith("http://127.0.0.1:")
    assert captured["parent_tool_proxy_token"]


def test_live_session_manager_reuses_runtime_across_rebuilt_agents():
    from agent import chat_completion_helpers as h

    class FakeRuntime:
        session_key = "stable-session-key"

        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class FakeAgent:
        session_id = "sess-live"

        def __init__(self, marker):
            self.marker = marker

    h._close_all_claude_cli_live_sessions()
    first_runtime = FakeRuntime()
    second_runtime = FakeRuntime()
    first_agent = FakeAgent("first")
    second_agent = FakeAgent("second")
    try:
        acquired_first, first_proxy = h._acquire_claude_cli_live_session(
            first_agent, first_runtime, "task-1"
        )
        acquired_second, second_proxy = h._acquire_claude_cli_live_session(
            second_agent, second_runtime, "task-2"
        )

        assert acquired_first is first_runtime
        assert acquired_second is first_runtime
        assert second_proxy is first_proxy
        assert second_proxy.agent.marker == "second"
        assert second_proxy.task_id == "task-2"
        assert second_runtime.closed is False
    finally:
        h._close_all_claude_cli_live_sessions()

    assert first_runtime.closed is True
