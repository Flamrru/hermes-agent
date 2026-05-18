"""OpenAI-compatible facade for the Claude Code CLI runtime."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from agent.claude_cli_runtime import (
    CLAUDE_CLI_MARKER_BASE_URL,
    ClaudeCliRuntime,
    _normalize_claude_cli_model,
    resolve_claude_cli_args,
    resolve_claude_cli_command,
)

_DEFAULT_TIMEOUT_SECONDS = 900.0


def _timeout_seconds(timeout: Any) -> float:
    if timeout is None:
        return _DEFAULT_TIMEOUT_SECONDS
    if isinstance(timeout, (int, float)):
        return float(timeout)
    candidates = [
        getattr(timeout, attr, None)
        for attr in ("read", "write", "connect", "pool", "timeout")
    ]
    numeric = [float(v) for v in candidates if isinstance(v, (int, float))]
    return max(numeric) if numeric else _DEFAULT_TIMEOUT_SECONDS


def _resolve_command() -> str:
    return resolve_claude_cli_command()


def _resolve_args() -> list[str]:
    return resolve_claude_cli_args()


class _ClaudeCLIChatCompletions:
    def __init__(self, client: "ClaudeCLIClient"):
        self._client = client

    def create(self, **kwargs: Any) -> Any:
        return self._client._create_chat_completion(**kwargs)


class _ClaudeCLIChatNamespace:
    def __init__(self, client: "ClaudeCLIClient"):
        self.completions = _ClaudeCLIChatCompletions(client)


class _AsyncClaudeCLIChatCompletions:
    def __init__(self, client: "ClaudeCLIClient"):
        self._client = client

    async def create(self, **kwargs: Any) -> Any:
        import asyncio

        return await asyncio.to_thread(self._client._create_chat_completion, **kwargs)


class _AsyncClaudeCLIChatNamespace:
    def __init__(self, client: "ClaudeCLIClient"):
        self.completions = _AsyncClaudeCLIChatCompletions(client)


class ClaudeCLIClient:
    """Minimal OpenAI-client-compatible facade for Claude Code CLI."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        default_headers: dict[str, str] | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        cwd: str | None = None,
        session_key: str | None = None,
        task_id: str | None = None,
        **_: Any,
    ):
        self.api_key = api_key or "claude-cli"
        self.base_url = base_url or CLAUDE_CLI_MARKER_BASE_URL
        self._default_headers = dict(default_headers or {})
        self._command = command or _resolve_command()
        self._args = list(args if args is not None else _resolve_args())
        self._cwd = str(Path(cwd or os.getcwd()).resolve())
        self.chat = _ClaudeCLIChatNamespace(self)
        self.is_closed = False
        self._runtime = ClaudeCliRuntime(
            command=self._command,
            args=list(self._args),
            cwd=self._cwd,
            session_key=session_key or f"legacy-openai-facade:{self._cwd}",
            task_id=task_id,
        )

    def close(self) -> None:
        self.is_closed = True

    def _create_chat_completion(
        self,
        *,
        model: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        reasoning_config: dict[str, Any] | None = None,
        request_overrides: dict[str, Any] | None = None,
        tool_progress_callback: Any = None,
        max_tokens: int | None = None,
        **_: Any,
    ) -> Any:
        del tool_choice
        return self._runtime.complete(
            model=model,
            messages=list(messages or []),
            tools=tools,
            timeout=_timeout_seconds(timeout),
            max_tokens=max_tokens,
            reasoning_config=reasoning_config,
            request_overrides=request_overrides,
            tool_progress_callback=tool_progress_callback,
        )


class AsyncClaudeCLIClient:
    """Async-compatible wrapper around the Claude CLI facade."""

    def __init__(self, sync_client: ClaudeCLIClient):
        self._sync_client = sync_client
        self.api_key = sync_client.api_key
        self.base_url = sync_client.base_url
        self.chat = _AsyncClaudeCLIChatNamespace(sync_client)
        self.is_closed = False

    def close(self) -> None:
        self.is_closed = True
        self._sync_client.close()
