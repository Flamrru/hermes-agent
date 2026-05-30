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
import base64
import binascii
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

from hermes_constants import get_hermes_home

CLAUDE_CLI_RUNTIME = "claude-cli"
CLAUDE_CLI_API_MODE = "claude_cli"
CLAUDE_CLI_MARKER_BASE_URL = "claude-cli://local"

_DEFAULT_TIMEOUT_SECONDS = 900.0
_SESSION_FILE_NAME = "claude_cli_sessions.json"
_RUNTIME_CONTRACT_VERSION = "system-prompt-v3-native-tools-disabled"

logger = logging.getLogger(__name__)

_ENV_CLEAR_PREFIXES = (
    "ANTHROPIC_",
    "CLAUDE_CODE_",
    "OTEL_",
)
_ENV_CLEAR_EXACT = {
    "CLAUDE_CONFIG_DIR",
}

_CLI_SESSION_LOCKS: dict[str, threading.Lock] = {}
_CLI_SESSION_LOCKS_GUARD = threading.Lock()
_IMAGE_DIR_NAME = ".hermes-claude-cli-images"
_DATA_IMAGE_PREFIX = "data:image/"
_DEFAULT_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_CLAUDE_CLI_EFFORT_MAP = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "max",
    "max": "max",
}

_TOOL_PROGRESS_POLL_SECONDS = 0.1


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


def _claude_cli_effort_from_reasoning_config(reasoning_config: dict[str, Any] | None) -> str | None:
    if not isinstance(reasoning_config, dict):
        return None
    if reasoning_config.get("enabled") is False:
        return ""
    effort = str(reasoning_config.get("effort") or "").strip().lower()
    return _CLAUDE_CLI_EFFORT_MAP.get(effort)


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


def resolve_agent_runtime_cwd(default: str | None = None) -> str:
    """Return the workspace cwd used by subprocess-backed model runtimes."""
    raw = os.getenv("TERMINAL_CWD") or os.getenv("MESSAGING_CWD") or default or os.getcwd()
    try:
        path = Path(os.path.expanduser(os.path.expandvars(str(raw)))).resolve()
        if path.is_dir():
            return str(path)
    except Exception:
        pass
    return str(Path(default or os.getcwd()).resolve())


def build_claude_cli_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env.keys()):
        if key in _ENV_CLEAR_EXACT or any(key.startswith(prefix) for prefix in _ENV_CLEAR_PREFIXES):
            env.pop(key, None)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_API_TOKEN", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("ANTHROPIC_CUSTOM_HEADERS", None)
    env.pop("ANTHROPIC_OAUTH_TOKEN", None)
    env.pop("ANTHROPIC_UNIX_SOCKET", None)
    env.pop("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", None)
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


def _image_suffix_for_mime(mime: str) -> str:
    return {
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/bmp": ".bmp",
        "image/heic": ".heic",
        "image/heif": ".heif",
    }.get(str(mime or "").lower(), ".img")


def _parse_data_image_url(url: str) -> tuple[str, str] | None:
    header, sep, data = str(url or "").partition(",")
    if not sep or not header.startswith("data:"):
        return None
    mime = header[len("data:"):].split(";", 1)[0].strip().lower()
    if not mime.startswith("image/"):
        return None
    return mime, data


def _file_url_to_path(url: str) -> str | None:
    parsed = urlparse(str(url or ""))
    if parsed.scheme != "file":
        return None
    return unquote(parsed.path or "")


def _image_ref_from_content_part(item: dict[str, Any]) -> Any:
    image_value = item.get("image_url")
    if isinstance(image_value, dict):
        image_value = image_value.get("url")
    if image_value:
        return image_value

    source = item.get("source")
    if isinstance(source, dict):
        if source.get("type") == "base64" and source.get("data"):
            return {
                "base64": source.get("data"),
                "mime": source.get("media_type") or source.get("mime_type") or "image/png",
            }
        if source.get("url"):
            return source.get("url")

    return item.get("url") or item.get("path")


class _ClaudeCliImageHydrator:
    """Materialize structured image parts into stable files for Claude CLI.

    Claude Code CLI does not expose a stable API-compatible image block surface.
    The least lossy transport that matches OpenClaw's current strategy is to
    write base64 image bytes to a content-addressed workspace file and refer to
    that file with an @-prefixed path in the text prompt.
    """

    def __init__(self, workspace_dir: str):
        self.workspace_dir = Path(workspace_dir).resolve()
        self.root = self.workspace_dir / _IMAGE_DIR_NAME
        self.paths: list[Path] = []

    def prompt_ref_for(self, ref: Any) -> str:
        if isinstance(ref, dict) and ref.get("base64"):
            return self._write_base64(str(ref.get("base64") or ""), str(ref.get("mime") or "image/png"))

        value = str(ref or "").strip()
        if not value:
            return "[image: missing source]"

        if value.startswith(_DATA_IMAGE_PREFIX):
            parsed = _parse_data_image_url(value)
            if parsed is None:
                raise ValueError("Claude CLI image payload is not a valid data:image URL")
            mime, data = parsed
            return self._write_base64(data, mime)

        file_path = _file_url_to_path(value) if value.startswith("file:") else value
        if file_path:
            path = Path(file_path).expanduser()
            if path.exists():
                resolved = str(path.resolve())
                self.paths.append(Path(resolved))
                return f"@{resolved}"

        # Remote URLs are intentionally kept small. They are not equivalent to
        # native image input, but they are safe and do not burn base64 tokens.
        return f"[image URL: {value}]"

    def _write_base64(self, data: str, mime: str) -> str:
        try:
            raw = base64.b64decode(data, validate=True)
        except binascii.Error as exc:
            raise ValueError("Claude CLI image payload contains invalid base64") from exc
        max_bytes = _max_cli_image_bytes()
        if len(raw) > max_bytes:
            raise ValueError(
                f"Claude CLI image payload is {len(raw)} bytes, exceeding "
                f"HERMES_CLAUDE_CLI_MAX_IMAGE_BYTES={max_bytes}"
            )
        digest = hashlib.sha256(
            (mime or "image/png").encode("utf-8") + b"\0" + raw
        ).hexdigest()
        suffix = _image_suffix_for_mime(mime)
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{digest}{suffix}"
        if not path.exists():
            path.write_bytes(raw)
        self.paths.append(path)
        return f"@{path}"


def _max_cli_image_bytes() -> int:
    raw = os.getenv("HERMES_CLAUDE_CLI_MAX_IMAGE_BYTES", "").strip()
    if not raw:
        return _DEFAULT_MAX_IMAGE_BYTES
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_MAX_IMAGE_BYTES


def _content_to_text(content: Any, image_hydrator: _ClaudeCliImageHydrator | None = None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        if _DATA_IMAGE_PREFIX in content:
            raise ValueError("Claude CLI prompt text contains a raw data:image payload")
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if _DATA_IMAGE_PREFIX in item:
                    raise ValueError("Claude CLI prompt text contains a raw data:image payload")
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in {"text", "input_text"}:
                    text = str(item.get("text", ""))
                    if _DATA_IMAGE_PREFIX in text:
                        raise ValueError("Claude CLI prompt text contains a raw data:image payload")
                    parts.append(text)
                elif item.get("type") in {"image_url", "input_image", "image"}:
                    ref = _image_ref_from_content_part(item)
                    if image_hydrator is None:
                        raise ValueError("Claude CLI image payload requires an image hydrator")
                    parts.append(image_hydrator.prompt_ref_for(ref))
                else:
                    text = _json_dumps_stable(item)
                    if _DATA_IMAGE_PREFIX in text:
                        raise ValueError("Claude CLI prompt text contains a raw data:image payload")
                    parts.append(text)
        return "\n".join(p for p in parts if p)
    text = str(content)
    if _DATA_IMAGE_PREFIX in text:
        raise ValueError("Claude CLI prompt text contains a raw data:image payload")
    return text


def _messages_to_prompt(
    messages: Iterable[dict[str, Any]],
    image_hydrator: _ClaudeCliImageHydrator | None = None,
) -> str:
    chunks: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip() or "user"
        if role == "system":
            continue
        content = _content_to_text(msg.get("content"), image_hydrator=image_hydrator).strip()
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
        "are needed. Claude Code CLI is only the local execution transport; "
        "preserve the Hermes Agent identity and behavior from this system prompt."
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


def _stable_tool_names(tool_names: Iterable[str]) -> list[str]:
    return sorted({str(name) for name in tool_names if isinstance(name, str) and name})


def _short_hash(value: Any) -> str:
    text = str(value or "")
    return text[:12] if text else ""


_CONTEXT_HASH_PART_ORDER = ("model", "system", "tools", "command", "args", "cwd")


def _format_context_hash_parts(parts: Any) -> str:
    if not isinstance(parts, dict):
        return ""
    chunks = []
    for name in _CONTEXT_HASH_PART_ORDER:
        chunks.append(f"{name}:{_short_hash(parts.get(name))}")
    return "|".join(chunks)


def _context_hash_part_changes(current: dict[str, str], previous: Any) -> str:
    if not isinstance(previous, dict):
        return "unknown"
    changed = [name for name in _CONTEXT_HASH_PART_ORDER if previous.get(name) != current.get(name)]
    return ",".join(changed) if changed else "none"


def _session_lock(key: str) -> threading.Lock:
    with _CLI_SESSION_LOCKS_GUARD:
        lock = _CLI_SESSION_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _CLI_SESSION_LOCKS[key] = lock
        return lock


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
        self.enabled_tools = _stable_tool_names(enabled_tools or [])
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
        tool_progress_callback: Any = None,
        user_task: str | None = None,
        **_: Any,
    ) -> Any:
        del tool_choice, max_tokens, request_overrides
        request_messages = list(messages or [])
        tool_names = self.enabled_tools or _stable_tool_names(
            name for name in (_tool_name(t) for t in (tools or [])) if name
        )
        context_hash = self._context_hash(model=model, messages=request_messages, tools=tools)
        context_hash_parts = self._context_hash_parts(model=model, messages=request_messages, tools=tools)
        context_stats = self._context_hash_stats(messages=request_messages, tools=tools)
        tool_names_hash = _sha256_text(_json_dumps_stable(tool_names))
        binding = self._load_binding()
        sent_count = int(binding.get("sent_message_count") or 0) if binding else 0
        prefix_hash = (
            self._messages_hash(request_messages[:sent_count])
            if sent_count and sent_count <= len(request_messages)
            else ""
        )
        fresh_reason = self._fresh_reason(
            binding=binding,
            context_hash=context_hash,
            prefix_hash=prefix_hash,
            sent_count=sent_count,
            message_count=len(request_messages),
        )
        binding_session_id = str(binding.get("session_id") or "") if binding else ""
        context_changed = bool(binding and binding.get("context_hash") != context_hash)
        prefix_changed = bool(binding and binding.get("prefix_hash") != prefix_hash)
        binding_context_parts = binding.get("context_hash_parts") if binding else None
        context_part_changes = (
            _context_hash_part_changes(context_hash_parts, binding_context_parts)
            if binding
            else ""
        )
        binding_tool_names_hash = str(binding.get("tool_names_hash") or "") if binding else ""
        tool_names_changed = bool(binding_tool_names_hash and binding_tool_names_hash != tool_names_hash)
        can_resume = bool(
            binding
            and binding_session_id
            and binding.get("runtime_contract_version") == _RUNTIME_CONTRACT_VERSION
            and len(request_messages) > sent_count
        )
        if can_resume:
            prompt_messages = self._trim_resume_delta(request_messages[sent_count:])
            resume_session_id = binding_session_id
            fresh_session_id = None
            system_text = ""
        else:
            prompt_messages = request_messages
            resume_session_id = None
            fresh_session_id = str(uuid.uuid4())
            system_text = _system_prompt_text(request_messages)

        image_hydrator = _ClaudeCliImageHydrator(self.cwd)
        prompt_text = _messages_to_prompt(prompt_messages, image_hydrator=image_hydrator)
        if not prompt_text:
            prompt_text = "Continue."
        if _DATA_IMAGE_PREFIX in prompt_text:
            raise RuntimeError("Claude CLI prompt still contains raw data:image payload after hydration")

        normalized_model = _normalize_claude_cli_model(model)
        cli_effort = _claude_cli_effort_from_reasoning_config(reasoning_config)
        binding_jsonl_bytes, binding_jsonl_mtime = (
            self._session_jsonl_stats(str(binding.get("session_id") or ""))
            if binding
            else (None, None)
        )
        logger.info(
            "Claude CLI runtime request: mode=%s model=%s messages=%d "
            "delta_messages=%d prompt_chars=%d tools=%d session_key=%s "
            "hermes_session_id=%s task_id=%s resume=%s fresh_reason=%s "
            "binding_session_id=%s sent_messages=%d context_hash=%s "
            "binding_context_hash=%s prefix_hash=%s binding_prefix_hash=%s "
            "context_changed=%s prefix_changed=%s requested_session_id=%s "
            "session_jsonl_bytes=%s session_jsonl_mtime=%s cli_images=%d "
            "cli_effort=%s context_parts=%s binding_context_parts=%s "
            "context_part_changes=%s system_messages=%d system_chars=%d "
            "tool_defs=%d tool_schema_hash=%s tool_names_hash=%s binding_tool_names_hash=%s "
            "tool_names_changed=%s cwd=%s command=%s args_hash=%s",
            "resume" if can_resume else "fresh",
            normalized_model,
            len(request_messages),
            len(prompt_messages),
            len(prompt_text),
            len(tool_names),
            self.session_key,
            self.hermes_session_id,
            self.task_id,
            bool(resume_session_id),
            "" if can_resume else fresh_reason,
            binding_session_id,
            sent_count,
            _short_hash(context_hash),
            _short_hash(binding.get("context_hash")) if binding else "",
            _short_hash(prefix_hash),
            _short_hash(binding.get("prefix_hash")) if binding else "",
            context_changed,
            prefix_changed,
            fresh_session_id or "",
            binding_jsonl_bytes,
            binding_jsonl_mtime,
            len(image_hydrator.paths),
            cli_effort if cli_effort is not None else "",
            _format_context_hash_parts(context_hash_parts),
            _format_context_hash_parts(binding_context_parts),
            context_part_changes,
            context_stats["system_messages"],
            context_stats["system_chars"],
            context_stats["tool_defs"],
            _short_hash(context_hash_parts["tools"]),
            _short_hash(tool_names_hash),
            _short_hash(binding_tool_names_hash),
            tool_names_changed,
            self.cwd,
            self.command,
            _short_hash(context_hash_parts["args"]),
        )
        output, session_id = self._run_prompt(
            prompt_text,
            model=normalized_model,
            effort=cli_effort,
            system_text=system_text,
            timeout_seconds=_timeout_seconds(timeout),
            resume_session_id=resume_session_id,
            fresh_session_id=fresh_session_id,
            tool_names=tool_names,
            user_task=user_task,
            stream_callback=stream_callback,
            tool_progress_callback=tool_progress_callback,
        )
        if session_id:
            self._save_binding(
                {
                    "session_id": session_id,
                    "sent_message_count": len(request_messages),
                    "prefix_hash": self._messages_hash(request_messages),
                    "context_hash": context_hash,
                    "context_hash_parts": context_hash_parts,
                    "model": model or "",
                    "runtime_contract_version": _RUNTIME_CONTRACT_VERSION,
                    "tool_names_hash": tool_names_hash,
                    "tool_names_count": len(tool_names),
                    "updated_at": time.time(),
                }
            )
        usage = output.get("usage") if isinstance(output, dict) else {}
        response_jsonl_bytes, response_jsonl_mtime = self._session_jsonl_stats(session_id or "")
        logger.info(
            "Claude CLI runtime response: session_id=%s prompt_tokens=%s "
            "completion_tokens=%s cached_tokens=%s cache_write_tokens=%s "
            "session_jsonl_bytes=%s session_jsonl_mtime=%s",
            session_id or "",
            usage.get("prompt_tokens") if isinstance(usage, dict) else None,
            usage.get("completion_tokens") if isinstance(usage, dict) else None,
            usage.get("cached_tokens") if isinstance(usage, dict) else None,
            usage.get("cache_write_tokens") if isinstance(usage, dict) else None,
            response_jsonl_bytes,
            response_jsonl_mtime,
        )
        return self._to_openai_response(output, model=model)

    def _fresh_reason(
        self,
        *,
        binding: dict[str, Any],
        context_hash: str,
        prefix_hash: str,
        sent_count: int,
        message_count: int,
    ) -> str:
        if not binding:
            return "no_binding"
        if not binding.get("session_id"):
            return "binding_missing_session_id"
        if binding.get("runtime_contract_version") != _RUNTIME_CONTRACT_VERSION:
            return "runtime_contract_version_mismatch"
        if sent_count > message_count:
            return "history_shorter_than_binding"
        if message_count <= sent_count:
            return "no_new_messages"
        if binding.get("context_hash") != context_hash:
            return "context_hash_mismatch"
        if binding.get("prefix_hash") != prefix_hash:
            return "prefix_hash_mismatch"
        return "unknown"

    def _session_jsonl_stats(self, session_id: str) -> tuple[int | None, int | None]:
        session_id = str(session_id or "").strip()
        if not session_id:
            return None, None
        try:
            projects_dir = Path.home() / ".claude" / "projects"
            if not projects_dir.exists():
                return None, None
            candidates = list(projects_dir.glob(f"**/{session_id}.jsonl"))
            if not candidates:
                candidates = list(projects_dir.glob(f"**/*{session_id}*.jsonl"))
            if not candidates:
                return None, None
            newest = max(candidates, key=lambda p: p.stat().st_mtime)
            stat = newest.stat()
            return int(stat.st_size), int(stat.st_mtime)
        except Exception:
            return None, None

    def _context_hash(
        self,
        *,
        model: str | None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> str:
        payload = self._context_hash_payload(model=model, messages=messages, tools=tools)
        return _sha256_text(_json_dumps_stable(payload))

    def _context_hash_payload(
        self,
        *,
        model: str | None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        system = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
        return {
            "model": _normalize_claude_cli_model(model),
            "system": system,
            "tools": _tool_schema_hash(tools),
            "command": self.command,
            "args": self.args,
            "cwd": self.cwd,
        }

    def _context_hash_parts(
        self,
        *,
        model: str | None,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, str]:
        payload = self._context_hash_payload(model=model, messages=messages, tools=tools)
        return {
            "model": _sha256_text(_json_dumps_stable(payload["model"])),
            "system": _sha256_text(_json_dumps_stable(payload["system"])),
            "tools": str(payload["tools"]),
            "command": _sha256_text(_json_dumps_stable(payload["command"])),
            "args": _sha256_text(_json_dumps_stable(payload["args"])),
            "cwd": _sha256_text(_json_dumps_stable(payload["cwd"])),
        }

    def _context_hash_stats(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, int]:
        system_messages = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
        system_chars = sum(len(_content_to_text(m.get("content"))) for m in system_messages)
        tool_defs = sum(1 for t in (tools or []) if isinstance(t, dict))
        return {
            "system_messages": len(system_messages),
            "system_chars": system_chars,
            "tool_defs": tool_defs,
        }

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
        effort: str | None,
        system_text: str,
        timeout_seconds: float,
        resume_session_id: str | None,
        fresh_session_id: str | None,
        tool_names: list[str],
        user_task: str | None,
        stream_callback: Any,
        tool_progress_callback: Any = None,
    ) -> tuple[dict[str, Any], str | None]:
        with tempfile.TemporaryDirectory(prefix="hermes-claude-cli-") as tmpdir:
            tmp_path = Path(tmpdir)
            use_mcp = bool(tool_names)
            progress_path = tmp_path / "tool-progress.jsonl" if use_mcp and tool_progress_callback else None
            mcp_config = (
                self._write_mcp_config(
                    tmp_path,
                    tool_names,
                    user_task=user_task,
                    progress_path=progress_path,
                )
                if use_mcp
                else None
            )

            command = self._build_command(
                model=model,
                effort=effort,
                mcp_config=mcp_config,
                system_text=system_text,
                resume_session_id=resume_session_id,
                fresh_session_id=fresh_session_id,
            )
            stop_progress = threading.Event()
            progress_thread = None
            seen_progress_events: set[str] = set()
            try:
                lock_key = resume_session_id or fresh_session_id or self.session_key
                with _session_lock(lock_key):
                    if progress_path is not None and tool_progress_callback:
                        progress_thread = threading.Thread(
                            target=self._tail_tool_progress,
                            args=(progress_path, tool_progress_callback, stop_progress, seen_progress_events),
                            name="hermes-claude-cli-tool-progress",
                            daemon=True,
                        )
                        progress_thread.start()
                    proc = subprocess.run(
                        command,
                        input=prompt_text,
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
            finally:
                stop_progress.set()
                if progress_thread is not None:
                    progress_thread.join(timeout=1.0)
                if progress_path is not None and tool_progress_callback:
                    self._drain_tool_progress(progress_path, tool_progress_callback, seen=seen_progress_events)

        output = self._parse_cli_output(proc.stdout or "", stream_callback=stream_callback)
        if proc.returncode != 0:
            if output.get("result") and not output.get("is_error") and not (proc.stderr or "").strip():
                logger.warning(
                    "Claude CLI exited with code %s after producing a result; "
                    "accepting parsed stdout as successful response",
                    proc.returncode,
                )
                return output, output.get("session_id") or resume_session_id or fresh_session_id
            detail = (proc.stderr or "").strip() or output.get("result") or f"exit code {proc.returncode}"
            raise RuntimeError(f"Claude CLI request failed: {detail}")
        if output.get("is_error"):
            raise RuntimeError(f"Claude CLI request failed: {output.get('result') or 'unknown error'}")
        return output, output.get("session_id") or resume_session_id or fresh_session_id

    def _write_mcp_config(
        self,
        tmp_path: Path,
        tool_names: list[str],
        *,
        user_task: str | None,
        progress_path: Path | None = None,
    ) -> Path:
        server_path = Path(__file__).resolve().parents[1] / "mcp_tools_serve.py"
        env = {
            "HERMES_HOME": os.environ.get("HERMES_HOME", str(get_hermes_home())),
            "HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS": json.dumps(_stable_tool_names(tool_names)),
            "HERMES_CLAUDE_CLI_MCP_SESSION_ID": self.hermes_session_id,
            "HERMES_CLAUDE_CLI_MCP_TASK_ID": self.task_id,
            "HERMES_CLAUDE_CLI_MCP_USER_TASK": user_task or "",
        }
        if progress_path is not None:
            env["HERMES_CLAUDE_CLI_MCP_PROGRESS_PATH"] = str(progress_path)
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
        path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        return path

    def _build_command(
        self,
        *,
        model: str,
        effort: str | None,
        mcp_config: Path | None,
        system_text: str,
        resume_session_id: str | None,
        fresh_session_id: str | None,
    ) -> list[str]:
        command = [self.command, *self.args]
        command = self._ensure_flag_value(command, "--output-format", "stream-json")
        command = self._ensure_flag(command, "--include-partial-messages")
        command = self._ensure_flag(command, "--verbose")
        command = self._ensure_flag_value(command, "--setting-sources", "user")
        # Hermes owns tools and skills. Claude Code is only the local transport;
        # disabling its native toolset prevents invisible Read/Write/Edit/Bash
        # calls that bypass Hermes' MCP loop and Telegram tool progress.
        command = self._remove_flag_value(command, "--tools")
        command = self._ensure_flag_value(command, "--tools", "")
        command = self._ensure_flag(command, "--disable-slash-commands")
        command = self._ensure_flag_value(command, "--model", model)
        if effort is not None:
            command = self._remove_flag_value(command, "--effort")
            if effort:
                command = self._ensure_flag_value(command, "--effort", effort)
        if mcp_config is not None:
            command = self._ensure_flag_value(command, "--mcp-config", str(mcp_config))
            command = self._ensure_flag(command, "--strict-mcp-config")
            command = self._ensure_flag_value(command, "--allowedTools", "mcp__hermes__*")
        if not self._has_flag(command, "--max-turns"):
            command.extend(["--max-turns", os.getenv("HERMES_CLAUDE_CLI_MAX_TURNS", "20")])
        if system_text:
            command = self._ensure_flag_value(command, "--system-prompt", system_text)
        if resume_session_id:
            command = self._ensure_flag_value(command, "--resume", resume_session_id)
        elif fresh_session_id:
            command = self._ensure_flag_value(command, "--session-id", fresh_session_id)
        if "-p" not in command and "--print" not in command:
            command.append("-p")
        return command

    def _tail_tool_progress(
        self,
        path: Path,
        callback: Any,
        stop_event: threading.Event,
        seen: set[str],
    ) -> None:
        offset = 0
        while not stop_event.is_set():
            offset = self._drain_tool_progress(path, callback, offset=offset, seen=seen)
            stop_event.wait(_TOOL_PROGRESS_POLL_SECONDS)
        self._drain_tool_progress(path, callback, offset=offset, seen=seen)

    def _drain_tool_progress(
        self,
        path: Path,
        callback: Any,
        *,
        offset: int = 0,
        seen: set[str] | None = None,
    ) -> int:
        if not path.exists():
            return offset
        try:
            with path.open("r", encoding="utf-8") as f:
                f.seek(offset)
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except Exception:
                        continue
                    if seen is not None:
                        key = _json_dumps_stable(event)
                        if key in seen:
                            continue
                        seen.add(key)
                    self._emit_tool_progress_event(event, callback)
                return f.tell()
        except Exception as exc:
            logger.debug("Claude CLI tool progress bridge failed: %s", exc)
            return offset

    def _emit_tool_progress_event(self, event: dict[str, Any], callback: Any) -> None:
        if not callable(callback) or not isinstance(event, dict):
            return
        event_type = str(event.get("event") or "")
        tool_name = str(event.get("name") or "")
        if not event_type or not tool_name:
            return
        args = event.get("args")
        if not isinstance(args, dict):
            args = {}
        preview = event.get("preview")
        if preview is not None:
            preview = str(preview)
        kwargs = {}
        if "duration" in event:
            kwargs["duration"] = event.get("duration")
        if "is_error" in event:
            kwargs["is_error"] = event.get("is_error")
        try:
            callback(event_type, tool_name, preview, args, **kwargs)
        except Exception as exc:
            logger.debug("Claude CLI tool progress callback failed: %s", exc)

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

    def _remove_flag_value(self, command: list[str], flag: str) -> list[str]:
        idx = 0
        while idx < len(command):
            item = command[idx]
            if item == flag:
                end = idx + 2 if idx + 1 < len(command) else idx + 1
                del command[idx:end]
                continue
            if item.startswith(f"{flag}="):
                del command[idx]
                continue
            idx += 1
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
