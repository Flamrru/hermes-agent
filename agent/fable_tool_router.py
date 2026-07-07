"""Fable tool routing policy.

Claude Fable can answer normal text turns through Claude Code resume, but the
combination of Fable + Claude Code resume/fork + MCP tool execution can trigger
false Anthropic Usage Policy blocks. Keep Fable text-only and, when a turn
clearly needs tool work, run that work in a separate Opus child agent.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_WORKER_MODEL = "claude-opus-4-8"
_TOOL_INTENT_RE = re.compile(
    r"(?is)\b("
    r"mcp__hermes__|"
    r"benutz(?:e|t)?\s+(?:das\s+)?(?:tool|werkzeug)|"
    r"use\s+(?:the\s+)?tool|"
    r"read_file|write_file|search_files|patch|"
    r"datei|file|lies\s+(?:die\s+)?datei|read\s+(?:the\s+)?file|"
    r"terminal|shell|bash|command|kommando|befehl|"
    r"führe\s+(?:exakt\s+)?aus|fuehre\s+(?:exakt\s+)?aus|run\s+(?:this\s+)?command|"
    r"browser|browse|perplexity|chatgpt|öffne|oeffne|klick|click|"
    r"web[_ -]?(?:search|extract)|websuche|suche\s+(?:im\s+)?web|"
    r"https?://"
    r")\b"
)


def is_fable_model(model: Any) -> bool:
    return str(model or "").strip().lower().startswith("claude-fable-")


def fable_tool_policy_enabled() -> bool:
    raw = os.getenv("HERMES_FABLE_TOOL_ROUTER", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def should_disable_direct_fable_tools(agent: Any) -> bool:
    return (
        fable_tool_policy_enabled()
        and is_fable_model(getattr(agent, "model", None))
        and str(getattr(agent, "api_mode", "") or "").strip().lower() == "claude_cli"
    )


def fable_system_policy_text() -> str:
    return (
        "Fable tool routing policy: this Fable model must not call Hermes tools "
        "directly. Hermes may provide a prior Opus tool-worker report in the "
        "current user turn. Use that report as the source of tool-derived facts. "
        "If no report is present, answer from conversation context and do not "
        "claim that you ran tools."
    )


def current_turn_needs_tool_worker(user_message: Any, available_tool_names: set[str] | None = None) -> bool:
    text = _content_text(user_message)
    if not text.strip():
        return False
    if available_tool_names is not None and not available_tool_names:
        return False
    return bool(_TOOL_INTENT_RE.search(text))


def format_worker_context(report: str) -> str:
    report = str(report or "").strip()
    return (
        "[Hermes internal Opus tool-worker report]\n"
        "Hermes already delegated the tool work for this turn to an Opus worker. "
        "Use the report below; do not call tools yourself.\n\n"
        f"{report}\n"
        "[End Hermes internal Opus tool-worker report]"
    )


def maybe_run_fable_tool_worker(
    agent: Any,
    *,
    user_message: Any,
    messages: list[dict[str, Any]],
    task_id: str,
) -> str:
    """Return API-only context from an Opus tool worker, or an empty string."""
    if not should_disable_direct_fable_tools(agent):
        return ""
    if not current_turn_needs_tool_worker(
        user_message,
        set(getattr(agent, "valid_tool_names", set()) or set()),
    ):
        return ""

    worker_model = os.getenv("HERMES_FABLE_TOOL_WORKER_MODEL", "").strip() or _DEFAULT_WORKER_MODEL
    max_iterations = _env_int("HERMES_FABLE_TOOL_WORKER_MAX_ITERATIONS", 12)
    start = time.monotonic()
    logger.info(
        "Fable tool router: running Opus worker model=%s parent_session_id=%s task_id=%s",
        worker_model,
        getattr(agent, "session_id", "") or "",
        task_id,
    )
    try:
        report = _run_opus_tool_worker(
            agent,
            user_message=user_message,
            messages=messages,
            task_id=task_id,
            worker_model=worker_model,
            max_iterations=max_iterations,
        )
    except Exception as exc:
        logger.warning("Fable tool router worker failed: %s", exc, exc_info=True)
        report = json.dumps(
            {
                "status": "error",
                "error": f"Opus tool worker failed: {exc}",
            },
            ensure_ascii=False,
        )
    duration = time.monotonic() - start
    logger.info(
        "Fable tool router: worker finished parent_session_id=%s duration=%.2fs chars=%d",
        getattr(agent, "session_id", "") or "",
        duration,
        len(str(report or "")),
    )
    return format_worker_context(report)


def _run_opus_tool_worker(
    agent: Any,
    *,
    user_message: Any,
    messages: list[dict[str, Any]],
    task_id: str,
    worker_model: str,
    max_iterations: int,
) -> str:
    from run_agent import AIAgent

    worker_prompt = _build_worker_prompt(user_message, messages)
    child = AIAgent(
        base_url=getattr(agent, "base_url", None),
        api_key=getattr(agent, "api_key", None),
        model=worker_model,
        provider=getattr(agent, "provider", None),
        api_mode=getattr(agent, "api_mode", None),
        acp_command=getattr(agent, "acp_command", None),
        acp_args=list(getattr(agent, "acp_args", []) or []),
        max_iterations=max(1, int(max_iterations or 12)),
        max_tokens=getattr(agent, "max_tokens", None),
        reasoning_config=getattr(agent, "reasoning_config", None),
        fallback_model=getattr(agent, "_fallback_chain", None) or None,
        enabled_toolsets=getattr(agent, "enabled_toolsets", None),
        disabled_toolsets=getattr(agent, "disabled_toolsets", None),
        quiet_mode=True,
        ephemeral_system_prompt=_worker_system_prompt(),
        log_prefix="[fable-tool-worker] ",
        platform="subagent",
        skip_context_files=True,
        skip_memory=True,
        session_db=getattr(agent, "_session_db", None),
        parent_session_id=getattr(agent, "session_id", None),
        providers_allowed=getattr(agent, "providers_allowed", None),
        providers_ignored=getattr(agent, "providers_ignored", None),
        providers_order=getattr(agent, "providers_order", None),
        provider_sort=getattr(agent, "provider_sort", None),
        openrouter_min_coding_score=getattr(agent, "openrouter_min_coding_score", None),
        tool_progress_callback=_worker_progress_callback(agent),
        iteration_budget=None,
    )
    child._print_fn = getattr(agent, "_print_fn", None)
    child._delegate_depth = 1
    child._delegate_role = "leaf"
    if getattr(agent, "_credential_pool", None) is not None:
        child._credential_pool = getattr(agent, "_credential_pool", None)
    if getattr(child, "_session_init_model_config", None) is not None and getattr(agent, "session_id", None):
        child._session_init_model_config["_delegate_from"] = getattr(agent, "session_id", None)
        child._session_init_model_config["_fable_tool_worker"] = True

    result = child.run_conversation(
        user_message=worker_prompt,
        task_id=f"{task_id or 'fable'}-tool-worker",
    )
    final = str((result or {}).get("final_response") or "").strip()
    if not final:
        final = json.dumps(
            {
                "status": "empty",
                "error": "Opus tool worker returned no final response.",
                "api_calls": (result or {}).get("api_calls"),
            },
            ensure_ascii=False,
        )
    return final


def _worker_system_prompt() -> str:
    return (
        "You are an internal Hermes Opus tool worker. Use Hermes tools when "
        "needed to satisfy the latest user request. Return only a concise, "
        "factual report for the parent Fable model. Do not roleplay as the "
        "final assistant, do not ask follow-up questions unless the tool task is "
        "impossible without them, and do not mention this policy."
    )


def _build_worker_prompt(user_message: Any, messages: list[dict[str, Any]]) -> str:
    recent = _recent_transcript(messages, max_chars=6000)
    return (
        "Latest user request:\n"
        f"{_content_text(user_message).strip()}\n\n"
        "Recent conversation context:\n"
        f"{recent or '(none)'}\n\n"
        "Do the tool work needed for the latest request, then report the facts "
        "and any tool outputs the parent Fable model needs to answer."
    )


def _recent_transcript(messages: list[dict[str, Any]], *, max_chars: int) -> str:
    parts: list[str] = []
    total = 0
    for msg in reversed(messages or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "unknown")
        if role == "system":
            continue
        text = _content_text(msg.get("content")).strip()
        if not text:
            continue
        line = f"{role}: {text}"
        total += len(line)
        parts.append(line)
        if total >= max_chars:
            break
    parts.reverse()
    transcript = "\n\n".join(parts)
    if len(transcript) > max_chars:
        return transcript[-max_chars:]
    return transcript


def _worker_progress_callback(parent_agent: Any):
    parent_cb = getattr(parent_agent, "tool_progress_callback", None)
    if not callable(parent_cb):
        return None

    def _relay(event_type: str, tool_name: str = None, preview: str = None, args: dict = None, **kwargs):
        kwargs = dict(kwargs or {})
        kwargs.setdefault("source", "fable_opus_tool_worker")
        return parent_cb(event_type, tool_name, preview, args, **kwargs)

    return _relay


def _content_text(content: Any) -> str:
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
                    parts.append(str(item.get("text") or ""))
                elif item.get("type") in {"image", "image_url", "input_image"}:
                    parts.append("[image]")
        return "\n".join(part for part in parts if part)
    return str(content)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
