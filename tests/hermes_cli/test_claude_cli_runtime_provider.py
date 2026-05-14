from unittest.mock import patch


def test_anthropic_runtime_routes_through_claude_cli_without_anthropic_token(monkeypatch):
    monkeypatch.setenv("HERMES_CLAUDE_CLI_COMMAND", "/bin/claude")

    with patch(
        "hermes_cli.runtime_provider._get_model_config",
        return_value={
            "default": "claude-opus-4-7",
            "provider": "anthropic",
            "runtime": "claude-cli",
        },
    ), patch(
        "hermes_cli.runtime_provider.resolve_provider",
        return_value="anthropic",
    ), patch(
        "agent.anthropic_adapter.resolve_anthropic_token",
        side_effect=AssertionError("should not resolve Anthropic token"),
    ):
        from hermes_cli.runtime_provider import resolve_runtime_provider

        runtime = resolve_runtime_provider(requested="anthropic")

    assert runtime["provider"] == "anthropic"
    assert runtime["api_mode"] == "claude_cli"
    assert runtime["runtime"] == "claude-cli"
    assert runtime["base_url"] == ""
    assert runtime["api_key"] == "claude-cli"
    assert runtime["command"] == "/bin/claude"
