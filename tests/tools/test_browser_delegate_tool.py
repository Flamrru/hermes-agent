import json
import threading
from unittest.mock import MagicMock, patch

from tools.browser_delegate_tool import (
    BROWSER_DELEGATE_CHILD_TOOLSETS,
    BROWSER_DELEGATE_SCHEMA,
    browser_delegate,
)


def _make_parent():
    parent = MagicMock()
    parent.base_url = "claude-cli://local"
    parent.api_key = "claude-cli"
    parent.provider = "anthropic"
    parent.api_mode = "claude_cli"
    parent.model = "claude-opus-4-8[1m]"
    parent.platform = "cli"
    parent.providers_allowed = None
    parent.providers_ignored = None
    parent.providers_order = None
    parent.provider_sort = None
    parent._session_db = None
    parent._delegate_depth = 0
    parent.enabled_toolsets = ["hermes-cli"]
    parent.valid_tool_names = []
    parent._active_children = []
    parent._active_children_lock = threading.Lock()
    parent._print_fn = None
    parent.tool_progress_callback = None
    parent.thinking_callback = None
    parent.session_estimated_cost_usd = 0.0
    parent.session_cost_source = "none"
    parent.session_cost_status = "unknown"
    return parent


def _mock_runtime():
    return {
        "provider": "openai-codex",
        "api_mode": "codex_responses",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "api_key": "codex-token",
        "model": "gpt-5.5-codex",
    }


def _mock_runtime_without_model():
    runtime = _mock_runtime()
    runtime["model"] = None
    return runtime


def test_schema_exposes_browser_delegate_contract():
    assert BROWSER_DELEGATE_SCHEMA["name"] == "browser_delegate"
    props = BROWSER_DELEGATE_SCHEMA["parameters"]["properties"]
    assert "goal" in props
    assert "allowed_domains" in props
    assert set(props["mode"]["enum"]) == {
        "checkout_execute",
        "checkout_prepare",
        "fill_form",
        "research",
    }


def test_registry_exposes_browser_delegate_tool():
    from tools.registry import registry
    from toolsets import resolve_toolset

    entry = registry.get_entry("browser_delegate")
    assert entry is not None
    assert entry.toolset == "browser_delegate"
    assert "browser_delegate" in resolve_toolset("browser_delegate")


def test_default_config_accepts_browser_delegate_root():
    from hermes_cli.config import DEFAULT_CONFIG, validate_config_structure

    cfg = DEFAULT_CONFIG["browser_delegate"]
    assert cfg["provider"] == "openai-codex"
    assert cfg["api_mode"] == "codex_responses"
    assert cfg["max_steps"] == 30
    assert validate_config_structure({"browser_delegate": cfg}) == []


def test_requires_parent_agent():
    result = json.loads(browser_delegate(goal="Research something"))
    assert "error" in result
    assert "parent agent" in result["error"]


@patch("tools.delegate_tool._run_single_child")
@patch("tools.delegate_tool._build_child_agent")
@patch("hermes_cli.runtime_provider.resolve_runtime_provider")
@patch("tools.browser_delegate_tool.load_config")
def test_handle_function_call_forwards_parent_agent_to_browser_delegate(
    mock_config,
    mock_resolve,
    mock_build_child,
    mock_run_child,
):
    import model_tools

    mock_config.return_value = {"browser_delegate": {}}
    mock_resolve.return_value = _mock_runtime()
    mock_build_child.return_value = MagicMock()
    mock_run_child.return_value = {
        "task_index": 0,
        "status": "completed",
        "summary": '{"status":"completed","summary":"Done"}',
        "model": "gpt-5.5-codex",
        "tokens": {"input": 10, "output": 2},
    }

    result = json.loads(
        model_tools.handle_function_call(
            "browser_delegate",
            {"goal": "Open example.com"},
            task_id="parent-task",
            session_id="parent-session",
            parent_agent=_make_parent(),
        )
    )

    assert result["error"] == ""
    assert result["child_provider"] == "openai-codex"
    assert result["parent_api_mode"] == "claude_cli"


@patch("tools.delegate_tool._run_single_child")
@patch("tools.delegate_tool._build_child_agent")
@patch("hermes_cli.runtime_provider.resolve_runtime_provider")
@patch("tools.browser_delegate_tool.load_config")
def test_routes_child_to_codex_with_only_browser_toolsets(
    mock_config,
    mock_resolve,
    mock_build_child,
    mock_run_child,
):
    mock_config.return_value = {"browser_delegate": {"max_steps": 12}}
    mock_resolve.return_value = _mock_runtime()
    child = MagicMock()
    mock_build_child.return_value = child
    mock_run_child.return_value = {
        "task_index": 0,
        "status": "completed",
        "summary": json.dumps(
            {
                "status": "completed",
                "summary": "Found three products.",
                "urls": ["https://example.com/a"],
                "requires_confirmation": False,
            }
        ),
        "api_calls": 4,
        "duration_seconds": 8.5,
        "model": "gpt-5.5-codex",
        "tokens": {"input": 1200, "output": 300},
        "tool_trace": [{"tool": "browser_navigate"}, {"tool": "browser_snapshot"}],
    }

    parent = _make_parent()
    result = json.loads(
        browser_delegate(
            goal="Research beginner cigars",
            context="Stop before checkout.",
            allowed_domains=["example.com"],
            mode="research",
            parent_agent=parent,
        )
    )

    assert result["success"] is True
    assert result["child_provider"] == "openai-codex"
    assert result["child_api_mode"] == "codex_responses"
    assert result["routed_tokens_to"] == "openai-codex"
    assert result["parent_provider"] == "anthropic"
    assert result["parent_api_mode"] == "claude_cli"
    assert result["tokens"] == {"input": 1200, "output": 300}
    assert result["tool_trace"][0]["tool"] == "browser_navigate"

    build_kwargs = mock_build_child.call_args.kwargs
    assert build_kwargs["override_provider"] == "openai-codex"
    assert build_kwargs["override_api_mode"] == "codex_responses"
    assert build_kwargs["override_base_url"] == "https://chatgpt.com/backend-api/codex"
    assert build_kwargs["override_api_key"] == "codex-token"
    assert build_kwargs["toolsets"] == BROWSER_DELEGATE_CHILD_TOOLSETS
    assert build_kwargs["max_iterations"] == 12
    assert build_kwargs["role"] == "leaf"


@patch("tools.delegate_tool._run_single_child")
@patch("tools.delegate_tool._build_child_agent")
@patch("hermes_cli.runtime_provider.resolve_runtime_provider")
@patch("tools.browser_delegate_tool.load_config")
def test_empty_browser_delegate_model_uses_codex_provider_default(
    mock_config,
    mock_resolve,
    mock_build_child,
    mock_run_child,
):
    mock_config.return_value = {"browser_delegate": {"model": ""}}
    mock_resolve.return_value = _mock_runtime_without_model()
    mock_build_child.return_value = MagicMock()
    mock_run_child.return_value = {
        "task_index": 0,
        "status": "completed",
        "summary": '{"status":"completed","summary":"Done"}',
        "tokens": {"input": 1, "output": 1},
    }

    result = json.loads(
        browser_delegate(goal="Inspect example.com", parent_agent=_make_parent())
    )

    assert result["child_provider"] == "openai-codex"
    assert result["child_model"] == "gpt-5.5"
    assert mock_build_child.call_args.kwargs["model"] == "gpt-5.5"


@patch("tools.delegate_tool._run_single_child")
@patch("run_agent.AIAgent")
@patch("hermes_cli.runtime_provider.resolve_runtime_provider")
@patch("tools.browser_delegate_tool.load_config")
def test_real_child_builder_receives_codex_runtime_and_browser_scope(
    mock_config,
    mock_resolve,
    mock_agent_cls,
    mock_run_child,
):
    mock_config.return_value = {"browser_delegate": {"max_steps": 9}}
    mock_resolve.return_value = _mock_runtime()
    child = MagicMock()
    child.session_id = "child-session"
    mock_agent_cls.return_value = child
    mock_run_child.return_value = {
        "task_index": 0,
        "status": "completed",
        "summary": '{"status":"completed","summary":"Done"}',
        "model": "gpt-5.5-codex",
        "tokens": {"input": 10, "output": 2},
    }

    result = json.loads(
        browser_delegate(
            goal="Open a page, inspect it, and summarize",
            mode="research",
            parent_agent=_make_parent(),
        )
    )

    assert result["child_provider"] == "openai-codex"
    assert result["tokens"] == {"input": 10, "output": 2}

    agent_kwargs = mock_agent_cls.call_args.kwargs
    assert agent_kwargs["provider"] == "openai-codex"
    assert agent_kwargs["api_mode"] == "codex_responses"
    assert agent_kwargs["base_url"] == "https://chatgpt.com/backend-api/codex"
    assert agent_kwargs["api_key"] == "codex-token"
    assert agent_kwargs["enabled_toolsets"] == BROWSER_DELEGATE_CHILD_TOOLSETS
    assert agent_kwargs["max_iterations"] == 9
    assert agent_kwargs["skip_memory"] is True
    assert agent_kwargs["skip_context_files"] is True
    assert agent_kwargs["platform"] == "subagent"
    assert child._delegate_role == "leaf"
    assert child._browser_delegate is True
    assert child._browser_delegate_provider == "openai-codex"
    assert child._browser_delegate_api_mode == "codex_responses"


@patch("tools.delegate_tool._run_single_child")
@patch("tools.delegate_tool._build_child_agent")
@patch("hermes_cli.runtime_provider.resolve_runtime_provider")
@patch("tools.browser_delegate_tool.load_config")
def test_multistep_browser_result_is_compacted_for_parent(
    mock_config,
    mock_resolve,
    mock_build_child,
    mock_run_child,
):
    mock_config.return_value = {"browser_delegate": {}}
    mock_resolve.return_value = _mock_runtime()
    mock_build_child.return_value = MagicMock()
    mock_run_child.return_value = {
        "task_index": 0,
        "status": "completed",
        "summary": json.dumps(
            {
                "status": "needs_confirmation",
                "summary": "Cart is prepared with two items.",
                "findings": [{"name": "Sampler", "price": "$42"}],
                "urls": ["https://shop.example/cart"],
                "prices": [{"item": "Sampler", "price": "$42"}],
                "current_page": "https://shop.example/cart",
                "screenshots": ["/tmp/cart.png"],
                "requires_confirmation": True,
                "next_action": "Ask user before placing order.",
            }
        ),
        "api_calls": 7,
        "duration_seconds": 18.2,
        "model": "gpt-5.5-codex",
        "tokens": {"input": 2200, "output": 650},
        "tool_trace": [
            {"tool": "browser_navigate"},
            {"tool": "browser_click"},
            {"tool": "browser_type"},
            {"tool": "browser_vision"},
        ],
    }

    result = json.loads(
        browser_delegate(
            goal="Prepare checkout but do not buy",
            mode="checkout_prepare",
            parent_agent=_make_parent(),
        )
    )

    assert result["status"] == "needs_confirmation"
    assert result["requires_confirmation"] is True
    assert result["summary"] == "Cart is prepared with two items."
    assert result["current_page"] == "https://shop.example/cart"
    assert result["screenshots"] == ["/tmp/cart.png"]
    assert [t["tool"] for t in result["tool_trace"]] == [
        "browser_navigate",
        "browser_click",
        "browser_type",
        "browser_vision",
    ]
    assert result["tokens"]["input"] == 2200


@patch("tools.delegate_tool._run_single_child")
@patch("tools.delegate_tool._build_child_agent")
@patch("hermes_cli.runtime_provider.resolve_runtime_provider")
@patch("tools.browser_delegate_tool.load_config")
def test_checkout_prepare_prompt_enforces_confirmation_policy(
    mock_config,
    mock_resolve,
    mock_build_child,
    mock_run_child,
):
    mock_config.return_value = {
        "browser_delegate": {"require_confirmation_for_checkout": True}
    }
    mock_resolve.return_value = _mock_runtime()
    mock_build_child.return_value = MagicMock()
    mock_run_child.return_value = {
        "task_index": 0,
        "status": "completed",
        "summary": '{"status":"needs_confirmation","summary":"Ready","requires_confirmation":true}',
    }

    json.loads(
        browser_delegate(
            goal="Fill cart and stop",
            context="Use my saved profile only if already logged in.",
            allowed_domains=["shop.example"],
            mode="checkout_prepare",
            parent_agent=_make_parent(),
        )
    )

    child_goal = mock_build_child.call_args.kwargs["goal"]
    assert "MODE: checkout_prepare" in child_goal
    assert "ALLOWED DOMAINS: shop.example" in child_goal
    assert "Stop before final purchase/payment/message/account-change actions" in child_goal
    assert "Return your final answer as JSON" in child_goal
