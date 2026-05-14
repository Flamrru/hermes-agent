"""Claude Code CLI runtime for native Anthropic models.

This module intentionally keeps Claude CLI as an execution runtime, not as a
Hermes provider. Hermes can keep routing/model semantics as ``anthropic`` while
the actual request is executed through the local ``claude`` binary.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

from hermes_constants import get_hermes_home

CLAUDE_CLI_RUNTIME = "claude-cli"
CLAUDE_CLI_API_MODE = "claude_cli"
CLAUDE_CLI_MARKER_BASE_URL = "claude-cli://local"

_DEFAULT_TIMEOUT_SECONDS = 900.0
_SESSION_FILE_NAME = "claude_cli_sessions.json"

logger = logging.getLogger(__name__)

_ENV_CLEAR_PREFIXES = (
    "ANTHROPIC_",
    "CLAUDE_CODE_",
    "OTEL_",
)


def _json_dumps_stable(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def _normalize_claude_cli_model(model: str | None) -> str:
    name = str(model or "").strip()
    if not name:
        return "sonnet"
    if "/" in name:
        provider, bare = name.split("/", 1)
        if provider.lower() in {"anthropic", "claude", "claude-cli"} and bare:
            name = bare
    if name.startswith("claude-"):
        return name.replace(".", "-")
    return name


def is_claude_cli_runtime_config(model_cfg: dict[str, Any] | None) -> bool:
    if not isinstance(model_cfg, dict):
        return False
    runtime = (
        model_cfg.get("runtime")
        or model_cfg.get("execution_runtime")
        or model_cfg.get("transport_runtime")
    )
    return str(runtime or "").strip().lower() == CLAUDE_CLI_RUNTIME


def resolve_claude_cli_command() -> str:
    return (
        os.getenv("HERMES_CLAUDE_CLI_COMMAND", "").strip()
        or os.getenv("CLAUDE_CLI_PATH", "").strip()
        or "claude"
    )


def resolve_claude_cli_args() -> list[str]:
    raw = os.getenv("HERMES_CLAUDE_CLI_ARGS", "").strip()
    if raw:
        return shlex.split(raw)
    return []


def build_claude_cli_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env.keys()):
        if any(key.startswith(prefix) for prefix in _ENV_CLEAR_PREFIXES):
            env.pop(key, None)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("ANTHROPIC_OAUTH_TOKEN", None)
    if extra:
        env.update({k: v for k, v in extra.items() if v is not None})
    return env


def build_claude_cli_runtime_config(
    *,
    requested_provider: str,
    source: str = "process",
) -> dict[str, Any]:
    return {
        "provider": "anthropic",
        "api_mode": CLAUDE_CLI_API_MODE,
        "base_url": "",
        "api_key": "claude-cli",
        "command": resolve_claude_cli_command(),
        "args": resolve_claude_cli_args(),
        "runtime": CLAUDE_CLI_RUNTIME,
        "source": source,
        "requested_provider": requested_provider,
    }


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


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in {"text", "input_text"}:
                    parts.append(str(item.get("text", "")))
                elif item.get("type") in {"image_url", "input_image", "image"}:
                    url = item.get("image_url")
                    if isinstance(url, dict):
                        url = url.get("url")
                    url = url or item.get("url") or item.get("path") or item.get("source")
                    parts.append(f"[image: {url}]")
                else:
                    parts.append(_json_dumps_stable(item))
        return "\n".join(p for p in parts if p)
    return str(content)


def _messages_to_prompt(messages: Iterable[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip() or "user"
        if role == "system":
            continue
        content = _content_to_text(msg.get("content")).strip()
        if not content:
            continue
        if role == "assistant":
            label = "Assistant"
        elif role == "tool":
            label = f"Tool {msg.get('name') or msg.get('tool_call_id') or ''}".strip()
        else:
            label = "User"
        chunks.append(f"{label}:\n{content}")
    return "\n\n".join(chunks).strip()


def _system_prompt_text(messages: Iterable[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            text = _content_to_text(msg.get("content")).strip()
            if text:
                chunks.append(text)
    chunks.append(
        "Hermes tools are available through the Claude Code MCP server named "
        "'hermes'. Use those MCP tools when external actions or local context "
        "are needed."
    )
    return "\n\n".join(chunks).strip()


def _tool_name(tool_def: dict[str, Any]) -> str | None:
    fn = tool_def.get("function") if isinstance(tool_def, dict) else None
    if isinstance(fn, dict):
        name = fn.get("name")
        if isinstance(name, str) and name:
            return name
    return None


def _tool_schema_hash(tools: list[dict[str, Any]] | None) -> str:
    compact: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function")
        if isinstance(fn, dict):
            compact.append(
                {
                    "name": fn.get("name"),
                    "parameters": fn.get("parameters"),
                }
            )
    return _sha256_text(_json_dumps_stable(compact))


def _session_key_hash(value: str) -> str:
    return _sha256_text(value)[:24]


class ClaudeCliRuntime:
    """Execute one Hermes model turn through the local Claude Code CLI."""

    def __init__(
        self,
        *,
        command: str | None = None,
        args: list[str] | None = None,
        cwd: str | None = None,
        session_key: str | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        enabled_tools: list[str] | None = None,
    ):
        self.command = command or resolve_claude_cli_command()
        self.args = list(args if args is not None else resolve_claude_cli_args())
        self.cwd = str(Path(cwd or os.getcwd()).resolve())
        raw_key = session_key or session_id or self.cwd
        self.session_key = _session_key_hash(raw_key)
        self.hermes_session_id = session_id or ""
        self.task_id = task_id or self.session_key
        self.enabled_tools = list(enabled_tools or [])
        self._session_file = get_hermes_home() / _SESSION_FILE_NAME

    def complete(
        self,
        *,
        model: str | None = None,
        messages: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        timeout: Any = None,
        tool_choice: Any = None,
        max_tokens: int | None = None,
        reasoning_config: dict[str, Any] | None = None,
        request_overrides: dict[str, Any] | None = None,
        stream_callback: Any = None,
        user_task: str | None = None,
        **_: Any,
    ) -> Any:
        del tool_choice, max_tokens, reasoning_config, request_overrides
        request_messages = list(messages or [])
        tool_names = self.enabled_tools or [
            name for name in (_tool_name(t) for t in (tools or [])) if name
        ]
        context_hash = self._context_hash(model=model, messages=request_messages, tools=tools)
        binding = self._load_binding()
        sent_count = int(binding.get("sent_message_count") or 0) if binding else 0
        prefix_hash = (
            self._messages_hash(request_messages[:sent_count])
            if sent_count and sent_count <= len(request_messages)
            else ""
        )
        can_resume = bool(
            binding
            and binding.get("session_id")
            and binding.get("context_hash") == context_hash
            and binding.get("prefix_hash") == prefix_hash
            and len(request_messages) > sent_count
        )
        if can_resume:
            prompt_messages = self._trim_resume_delta(request_messages[sent_count:])
            resume_session_id = str(binding.get("session_id") or "")
            system_text = ""
        else:
            prompt_messages = request_messages
            resume_session_id = None
            system_text = _system_prompt_text(request_messages)

        prompt_text = _messages_to_prompt(prompt_messages)
        if not prompt_text:
            prompt_text = "Continue."

        normalized_model = _normalize_claude_cli_model(model)
        logger.info(
            "Claude CLI runtime request: mode=%s model=%s messages=%d "
            "delta_messages=%d prompt_chars=%d tools=%d session_key=%s resume=%s",
            "resume" if can_resume else "fresh",
            normalized_model,
            len(request_messages),
            len(prompt_messages),
            len(prompt_text),
            len(tool_names),
            self.session_key,
            bool(resume_session_id),
        )
        output, session_id = self._run_prompt(
            prompt_text,
            model=normalized_model,
            system_text=system_text,
            timeout_seconds=_timeout_seconds(timeout),
            resume_session_id=resume_session_id,
            tool_names=tool_names,
            user_task=user_task,
            stream_callback=stream_callback,
        )
        if session_id:
            self._save_binding(
                {
                    "session_id": session_id,
                    "sent_message_count": len(request_messages),
                    "prefix_hash": self._messages_hash(request_messages),
                    "context_hash": context_hash,
                    "model": model or "",
                    "updated_at": time.time(),
                }
            )
        usage = output.get("usage") if isinstance(output, dict) else {}
        logger.info(
            "Claude CLI runtime response: session_id=%s input_tokens=%s "
            "output_tokens=%s cache_read=%s cache_write=%s",
            session_id or "",
            usage.get("input_tokens") if isinstance(usage, dict) else None,
            usage.get("output_tokens") if isinstance(usage, dict) else None,
            usage.get("cache_read_input_tokens") if isinstance(usage, dict) else None,
            usage.get("cache_creation_input_tokens") if isinstance(usage, dict) else None,
        )
        return self._to_openai_response(output, model=model)

    def _context_hash(
        self,
        *,
        model: str | None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> str:
        system = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
        value = {
            "model": _normalize_claude_cli_model(model),
            "system": system,
            "tools": _tool_schema_hash(tools),
            "command": self.command,
            "args": self.args,
            "cwd": self.cwd,
        }
        return _sha256_text(_json_dumps_stable(value))

    def _messages_hash(self, messages: list[dict[str, Any]]) -> str:
        return _sha256_text(_json_dumps_stable(messages))

    def _trim_resume_delta(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        trimmed = list(messages)
        while trimmed and str(trimmed[0].get("role") or "").lower() in {"assistant", "tool"}:
            trimmed.pop(0)
        return trimmed or list(messages)

    def _load_all_bindings(self) -> dict[str, Any]:
        try:
            if self._session_file.exists():
                with open(self._session_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            return {}
        return {}

    def _load_binding(self) -> dict[str, Any]:
        data = self._load_all_bindings()
        binding = data.get(self.session_key)
        return binding if isinstance(binding, dict) else {}

    def _save_binding(self, binding: dict[str, Any]) -> None:
        data = self._load_all_bindings()
        data[self.session_key] = binding
        self._session_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._session_file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        tmp.replace(self._session_file)

    def _run_prompt(
        self,
        prompt_text: str,
        *,
        model: str,
        system_text: str,
        timeout_seconds: float,
        resume_session_id: str | None,
        tool_names: list[str],
        user_task: str | None,
        stream_callback: Any,
    ) -> tuple[dict[str, Any], str | None]:
        with tempfile.TemporaryDirectory(prefix="hermes-claude-cli-") as tmpdir:
            tmp_path = Path(tmpdir)
            mcp_config = self._write_mcp_config(tmp_path, tool_names, user_task=user_task)
            system_file = None
            if system_text:
                system_file = tmp_path / "system-prompt.txt"
                system_file.write_text(system_text, encoding="utf-8")

            command = self._build_command(
                model=model,
                mcp_config=mcp_config,
                system_file=system_file,
                resume_session_id=resume_session_id,
                prompt_text=prompt_text,
            )
            try:
                proc = subprocess.run(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=self.cwd,
                    env=build_claude_cli_subprocess_env(),
                    timeout=timeout_seconds,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"Could not start Claude CLI command '{self.command}'. "
                    "Install Claude Code CLI or set HERMES_CLAUDE_CLI_COMMAND/CLAUDE_CLI_PATH."
                ) from exc

        output = self._parse_cli_output(proc.stdout or "", stream_callback=stream_callback)
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip() or output.get("result") or f"exit code {proc.returncode}"
            raise RuntimeError(f"Claude CLI request failed: {detail}")
        if output.get("is_error"):
            raise RuntimeError(f"Claude CLI request failed: {output.get('result') or 'unknown error'}")
        return output, output.get("session_id")

    def _write_mcp_config(
        self,
        tmp_path: Path,
        tool_names: list[str],
        *,
        user_task: str | None,
    ) -> Path:
        server_path = Path(__file__).resolve().parents[1] / "mcp_tools_serve.py"
        env = {
            "HERMES_HOME": os.environ.get("HERMES_HOME", str(get_hermes_home())),
            "HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS": json.dumps(tool_names),
            "HERMES_CLAUDE_CLI_MCP_SESSION_ID": self.hermes_session_id,
            "HERMES_CLAUDE_CLI_MCP_TASK_ID": self.task_id,
            "HERMES_CLAUDE_CLI_MCP_USER_TASK": user_task or "",
        }
        payload = {
            "mcpServers": {
                "hermes": {
                    "command": sys.executable,
                    "args": [str(server_path)],
                    "env": env,
                }
            }
        }
        path = tmp_path / "mcp.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def _build_command(
        self,
        *,
        model: str,
        mcp_config: Path,
        system_file: Path | None,
        resume_session_id: str | None,
        prompt_text: str,
    ) -> list[str]:
        command = [self.command, *self.args]
        command = self._ensure_flag_value(command, "--output-format", "stream-json")
        command = self._ensure_flag(command, "--include-partial-messages")
        command = self._ensure_flag(command, "--verbose")
        command = self._ensure_flag_value(command, "--setting-sources", "user")
        command = self._ensure_flag_value(command, "--model", model)
        command = self._ensure_flag_value(command, "--mcp-config", str(mcp_config))
        command = self._ensure_flag(command, "--strict-mcp-config")
        command = self._ensure_flag_value(command, "--allowedTools", "mcp__hermes__*")
        if not self._has_flag(command, "--max-turns"):
            command.extend(["--max-turns", os.getenv("HERMES_CLAUDE_CLI_MAX_TURNS", "20")])
        if system_file is not None:
            command = self._ensure_flag_value(command, "--append-system-prompt-file", str(system_file))
        if resume_session_id:
            command = self._ensure_flag_value(command, "--resume", resume_session_id)
        if "-p" not in command and "--print" not in command:
            command.append("-p")
        command.append(prompt_text)
        return command

    def _has_flag(self, command: list[str], flag: str) -> bool:
        return flag in command

    def _ensure_flag(self, command: list[str], flag: str) -> list[str]:
        if flag not in command:
            command.append(flag)
        return command

    def _ensure_flag_value(self, command: list[str], flag: str, value: str) -> list[str]:
        if flag in command:
            idx = command.index(flag)
            if idx + 1 < len(command):
                command[idx + 1] = value
            else:
                command.append(value)
            return command
        command.extend([flag, value])
        return command

    def _parse_cli_output(self, stdout: str, *, stream_callback: Any) -> dict[str, Any]:
        result_text = ""
        delta_text = ""
        usage: dict[str, int] = {}
        session_id = None
        is_error = False
        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except Exception:
                delta_text += raw_line + "\n"
                continue
            if not isinstance(event, dict):
                continue
            session_id = (
                event.get("session_id")
                or event.get("sessionId")
                or event.get("sessionID")
                or session_id
            )
            if event.get("is_error") is True:
                is_error = True
            if isinstance(event.get("usage"), dict):
                usage = self._merge_usage(usage, event["usage"])
            event_type = str(event.get("type") or "")
            if event_type == "result" and isinstance(event.get("result"), str):
                result_text = event["result"]
                continue
            if isinstance(event.get("result"), str) and not result_text:
                result_text = event["result"]
            text_delta = self._extract_text_delta(event)
            if text_delta:
                delta_text += text_delta
                if stream_callback:
                    try:
                        stream_callback(text_delta)
                    except Exception:
                        pass
        return {
            "result": (result_text or delta_text).strip(),
            "usage": usage,
            "session_id": session_id if isinstance(session_id, str) and session_id.strip() else None,
            "is_error": is_error,
        }

    def _extract_text_delta(self, event: dict[str, Any]) -> str:
        delta = event.get("delta")
        if isinstance(delta, dict):
            if isinstance(delta.get("text"), str):
                return delta["text"]
        message = event.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                return "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
        content_block = event.get("content_block")
        if isinstance(content_block, dict) and isinstance(content_block.get("text"), str):
            return content_block["text"]
        return ""

    def _merge_usage(self, current: dict[str, int], raw: dict[str, Any]) -> dict[str, int]:
        merged = dict(current)
        mapping = {
            "input_tokens": "prompt_tokens",
            "inputTokens": "prompt_tokens",
            "output_tokens": "completion_tokens",
            "outputTokens": "completion_tokens",
            "cache_read_input_tokens": "cached_tokens",
            "cacheReadInputTokens": "cached_tokens",
            "cached_input_tokens": "cached_tokens",
            "cache_creation_input_tokens": "cache_write_tokens",
            "cacheCreationInputTokens": "cache_write_tokens",
        }
        for key, target in mapping.items():
            value = raw.get(key)
            if isinstance(value, (int, float)):
                merged[target] = int(value)
        return merged

    def _to_openai_response(self, output: dict[str, Any], *, model: str | None) -> Any:
        usage_raw = output.get("usage") if isinstance(output.get("usage"), dict) else {}
        prompt_tokens = int(usage_raw.get("prompt_tokens") or 0)
        completion_tokens = int(usage_raw.get("completion_tokens") or 0)
        cached_tokens = int(usage_raw.get("cached_tokens") or 0)
        cache_write_tokens = int(usage_raw.get("cache_write_tokens") or 0)
        usage = SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            prompt_tokens_details=SimpleNamespace(
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
            ),
        )
        message = SimpleNamespace(
            content=str(output.get("result") or ""),
            tool_calls=None,
            reasoning=None,
            reasoning_content=None,
            reasoning_details=None,
        )
        return SimpleNamespace(
            id="claude-cli-response",
            model=model or "claude-cli",
            choices=[SimpleNamespace(index=0, message=message, finish_reason="stop")],
            usage=usage,
        )
