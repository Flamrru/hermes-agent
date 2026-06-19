#!/usr/bin/env python3
"""Codex-backed browser delegation tool.

This tool keeps the parent Hermes agent (often Opus via Claude CLI) as the
orchestrator, while routing the browser execution loop into a constrained
Codex/OpenAI child agent. The child still uses Hermes' native browser tools, so
the active browser backend remains Camofox/local/Browserbase/Browser Use based
on normal Hermes configuration.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional

from hermes_cli.config import load_config
from tools.registry import registry, tool_error, tool_result
from utils import is_truthy_value

logger = logging.getLogger(__name__)

BROWSER_DELEGATE_TOOLSET = "browser_delegate"
BROWSER_DELEGATE_CHILD_TOOLSETS = ["browser", "web", "vision"]
BROWSER_DELEGATE_MODES = {
    "research",
    "fill_form",
    "checkout_prepare",
    "checkout_execute",
}

_DEFAULT_PROVIDER = "openai-codex"
_DEFAULT_MODEL = ""
_DEFAULT_API_MODE = "codex_responses"
_DEFAULT_MAX_STEPS = 30


def _load_browser_delegate_config() -> Dict[str, Any]:
    try:
        cfg = load_config().get("browser_delegate") or {}
    except Exception as exc:
        logger.debug("Could not load browser_delegate config: %s", exc)
        cfg = {}
    return cfg if isinstance(cfg, dict) else {}


def _as_string_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if not isinstance(value, list):
        return []
    result: List[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            result.append(text)
    return result


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _resolve_browser_delegate_credentials(cfg: Dict[str, Any], parent_agent: Any) -> Dict[str, Any]:
    provider = str(cfg.get("provider") or _DEFAULT_PROVIDER).strip() or _DEFAULT_PROVIDER
    model = str(cfg.get("model") or _DEFAULT_MODEL).strip() or None
    api_mode = str(cfg.get("api_mode") or "").strip().lower() or None
    base_url = str(cfg.get("base_url") or "").strip() or None
    api_key = str(cfg.get("api_key") or "").strip() or None

    if base_url:
        from hermes_cli.runtime_provider import _detect_api_mode_for_url

        return {
            "provider": "custom",
            "model": model,
            "base_url": base_url,
            "api_key": api_key,
            "api_mode": api_mode or _detect_api_mode_for_url(base_url) or "chat_completions",
            "command": None,
            "args": None,
        }

    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider

        runtime = resolve_runtime_provider(requested=provider, target_model=model)
    except Exception as exc:
        raise ValueError(
            f"Cannot resolve browser_delegate provider '{provider}': {exc}. "
            "Configure browser_delegate.provider/model or provider credentials."
        ) from exc

    resolved_provider = runtime.get("provider") or provider
    resolved_api_mode = api_mode or runtime.get("api_mode") or _DEFAULT_API_MODE
    resolved_key = api_key if api_key is not None else runtime.get("api_key")
    resolved_model = model or runtime.get("model") or None
    if not resolved_model:
        try:
            from hermes_cli.models import get_default_model_for_provider

            resolved_model = get_default_model_for_provider(str(resolved_provider))
        except Exception as exc:
            logger.debug("Could not resolve default model for %s: %s", resolved_provider, exc)
            resolved_model = None
    if not resolved_key and resolved_provider != getattr(parent_agent, "provider", None):
        raise ValueError(
            f"Browser delegate provider '{provider}' resolved without an API key. "
            "Authenticate Codex/OpenAI first or set browser_delegate.api_key."
        )

    return {
        "provider": resolved_provider,
        "model": resolved_model,
        "base_url": runtime.get("base_url"),
        "api_key": resolved_key,
        "api_mode": resolved_api_mode,
        "command": runtime.get("command"),
        "args": runtime.get("args"),
    }


def _build_browser_delegate_goal(
    *,
    goal: str,
    context: str,
    allowed_domains: List[str],
    mode: str,
    requires_user_confirmation: bool,
) -> str:
    domains = ", ".join(allowed_domains) if allowed_domains else "not restricted"
    confirmation = (
        "Stop before final purchase/payment/message/account-change actions and return "
        "status needs_confirmation."
        if requires_user_confirmation
        else "The parent explicitly allowed execution within the requested mode, but still stop for unexpected costly or irreversible actions."
    )

    parts = [
        "You are Codex acting as Hermes' browser execution agent.",
        "",
        "Use only Hermes browser/web/vision tools to complete the delegated browser task.",
        "Return a compact structured report for the parent Opus orchestrator.",
        "",
        f"MODE: {mode}",
        f"ALLOWED DOMAINS: {domains}",
        f"CONFIRMATION POLICY: {confirmation}",
        "",
        "Never use terminal, file, memory, messaging, or recursive delegation tools.",
        "Do not expose raw secrets, payment data, cookies, tokens, or full personal data in the report.",
        "Preserve screenshot references as paths or artifact handles, not raw base64.",
        "",
        "Return your final answer as JSON with these keys:",
        "status, summary, findings, urls, prices, current_page, screenshots, requires_confirmation, next_action, error.",
        "",
        "USER GOAL:",
        goal.strip(),
    ]
    if context.strip():
        parts.extend(["", "CONTEXT:", context.strip()])
    return "\n".join(parts)


def _normalize_child_result(result: Dict[str, Any]) -> Dict[str, Any]:
    raw_summary = result.get("summary") or ""
    parsed_summary: Dict[str, Any] = {}
    if isinstance(raw_summary, str):
        stripped = raw_summary.strip()
        if stripped.startswith("{"):
            try:
                loaded = json.loads(stripped)
                if isinstance(loaded, dict):
                    parsed_summary = loaded
            except json.JSONDecodeError:
                parsed_summary = {}

    status = str(parsed_summary.get("status") or result.get("status") or "completed")
    requires_confirmation = bool(parsed_summary.get("requires_confirmation", False))
    if status == "needs_confirmation":
        requires_confirmation = True

    return {
        "status": status,
        "summary": parsed_summary.get("summary") or raw_summary,
        "findings": parsed_summary.get("findings") or [],
        "urls": parsed_summary.get("urls") or [],
        "prices": parsed_summary.get("prices") or [],
        "current_page": parsed_summary.get("current_page") or "",
        "screenshots": parsed_summary.get("screenshots") or [],
        "requires_confirmation": requires_confirmation,
        "next_action": parsed_summary.get("next_action") or "",
        "error": parsed_summary.get("error") or result.get("error") or "",
        "model": result.get("model"),
        "api_calls": result.get("api_calls", 0),
        "duration_seconds": result.get("duration_seconds", 0),
        "tokens": result.get("tokens") or {"input": 0, "output": 0},
        "tool_trace": result.get("tool_trace") or [],
    }


def browser_delegate(
    *,
    goal: Optional[str] = None,
    context: Optional[str] = None,
    allowed_domains: Optional[List[str]] = None,
    mode: Optional[str] = None,
    requires_user_confirmation: Optional[bool] = None,
    max_steps: Optional[int] = None,
    parent_agent: Any = None,
) -> str:
    if parent_agent is None:
        return tool_error("browser_delegate requires a parent agent context.")

    if not goal or not str(goal).strip():
        return tool_error("browser_delegate requires a non-empty goal.")

    cfg = _load_browser_delegate_config()
    mode = str(mode or "research").strip().lower()
    if mode not in BROWSER_DELEGATE_MODES:
        return tool_error(
            "mode must be one of: " + ", ".join(sorted(BROWSER_DELEGATE_MODES))
        )

    allowed = _as_string_list(allowed_domains)
    default_confirmation = bool(cfg.get("require_confirmation_for_checkout", True))
    confirmation = (
        is_truthy_value(requires_user_confirmation, default=default_confirmation)
        if requires_user_confirmation is not None
        else default_confirmation
    )
    effective_max_steps = _bounded_int(
        max_steps if max_steps is not None else cfg.get("max_steps"),
        default=_DEFAULT_MAX_STEPS,
        minimum=1,
        maximum=100,
    )

    try:
        creds = _resolve_browser_delegate_credentials(cfg, parent_agent)
    except ValueError as exc:
        return tool_error(str(exc))

    child_goal = _build_browser_delegate_goal(
        goal=str(goal),
        context=str(context or ""),
        allowed_domains=allowed,
        mode=mode,
        requires_user_confirmation=confirmation,
    )

    started = time.monotonic()
    try:
        from tools import delegate_tool as _delegate

        child = _delegate._build_child_agent(
            task_index=0,
            goal=child_goal,
            context=None,
            toolsets=list(BROWSER_DELEGATE_CHILD_TOOLSETS),
            model=creds["model"],
            max_iterations=effective_max_steps,
            task_count=1,
            parent_agent=parent_agent,
            override_provider=creds["provider"],
            override_base_url=creds["base_url"],
            override_api_key=creds["api_key"],
            override_api_mode=creds["api_mode"],
            override_acp_command=creds.get("command"),
            override_acp_args=creds.get("args"),
            role="leaf",
        )
        child._browser_delegate = True
        child._browser_delegate_provider = creds["provider"]
        child._browser_delegate_api_mode = creds["api_mode"]

        result = _delegate._run_single_child(
            task_index=0,
            goal=child_goal,
            child=child,
            parent_agent=parent_agent,
        )
    except Exception as exc:
        logger.exception("browser_delegate failed")
        return tool_error(f"browser_delegate failed: {exc}")

    normalized = _normalize_child_result(result if isinstance(result, dict) else {})
    normalized.update(
        {
            "success": normalized["status"] not in {"failed", "error", "timeout"},
            "mode": mode,
            "allowed_domains": allowed,
            "child_provider": creds["provider"],
            "child_api_mode": creds["api_mode"],
            "child_model": creds["model"],
            "child_toolsets": list(BROWSER_DELEGATE_CHILD_TOOLSETS),
            "max_steps": effective_max_steps,
            "routed_tokens_to": creds["provider"],
            "parent_provider": getattr(parent_agent, "provider", None),
            "parent_api_mode": getattr(parent_agent, "api_mode", None),
            "total_duration_seconds": round(time.monotonic() - started, 2),
        }
    )
    return tool_result(normalized)


BROWSER_DELEGATE_SCHEMA = {
    "name": "browser_delegate",
    "description": (
        "Delegate browser-heavy work to a constrained Codex/OpenAI child agent. "
        "The parent remains orchestrator; the child uses Hermes browser/web/vision "
        "tools and returns one compact report."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {
                "type": "string",
                "description": "Self-contained browser task for the Codex child agent.",
            },
            "context": {
                "type": "string",
                "description": "Relevant context from the user or parent orchestrator.",
            },
            "allowed_domains": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional domain allowlist for the browser task.",
            },
            "mode": {
                "type": "string",
                "enum": sorted(BROWSER_DELEGATE_MODES),
                "description": "Task mode. Use checkout_execute only after explicit user confirmation.",
            },
            "requires_user_confirmation": {
                "type": "boolean",
                "description": "Whether the child must stop before irreversible or costly final actions.",
            },
            "max_steps": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "Maximum child-agent iterations for this browser task.",
            },
        },
        "required": ["goal"],
    },
}


def check_browser_delegate_requirements() -> bool:
    return True


registry.register(
    name="browser_delegate",
    toolset=BROWSER_DELEGATE_TOOLSET,
    schema=BROWSER_DELEGATE_SCHEMA,
    handler=lambda args, **kw: browser_delegate(
        goal=args.get("goal"),
        context=args.get("context"),
        allowed_domains=args.get("allowed_domains"),
        mode=args.get("mode"),
        requires_user_confirmation=args.get("requires_user_confirmation"),
        max_steps=args.get("max_steps"),
        parent_agent=kw.get("parent_agent"),
    ),
    check_fn=check_browser_delegate_requirements,
    description="Delegate browser execution to a constrained Codex child agent.",
    emoji="",
)
