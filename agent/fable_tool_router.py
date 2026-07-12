"""Fable tool routing policy.

Profiles can either keep the legacy text-only Fable -> Opus worker route or
opt into transactional direct MCP. Transactional turns fork the last known-good
Claude session, so a provider refusal cannot poison the promoted context.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import time
import uuid
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_WORKER_MODEL = "claude-opus-4-8"
_DEFAULT_CONTROLLER_MAX_STEPS = 3
_DIRECT_INJECT_MAX_CHARS = 32_000
_DIRECT_INJECT_MAX_FILES = 3
_FABLE_RUN_LEDGER_DIR = "fable_runs"
_RUNTIME_SETTING_OVERRIDES: dict[str, str] = {}
_TRANSACTIONAL_REFUSAL_CONTEXT_MARKER = (
    "Der letzte gute Fable-Kontext wurde unverändert erhalten."
)
_EXPLICIT_OPUS_CHOICE_RE = re.compile(
    r"(?is)^\s*(?:opus|mit\s+opus|lass\s+opus(?:\s+das)?\s+machen|"
    r"use\s+opus|let\s+opus\s+handle\s+it)\s*[.!]?\s*$"
)
_WORKER_REQUEST_RE = re.compile(
    r"(?is)<\s*WORKER_REQUEST\b[^>]*>(.*?)<\s*/\s*WORKER_REQUEST\s*>"
)
_LOCAL_PATH_RE = re.compile(r"(?<![\w./~])(?:~|/)[^\s'\"<>|]+")
_SENSITIVE_DIRECT_INJECT_NAMES = {
    ".env",
    ".netrc",
    "auth.json",
    "credentials",
    "credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
}
_DELEGATION_DRAFT_RE = re.compile(
    r"(?is)\b("
    r"brief\s+f(?:ü|ue)r\s+opus|"
    r"delegations[-\s]+brief|"
    r"worker[-\s]+dispatch|"
    r"worker[-\s]+mechanism|"
    r"auftrag\s+an\s+hermes|"
    r"hermes\s*/\s*opus|"
    r"lass\s+.*\bbrief\s+bauen|"
    r"delegate_task|"
    r"mir\s+sind\s+.*keine\s+tools?\s+freigeschaltet|"
    r"no\s+tools?\s+(?:are\s+)?(?:available|enabled)|"
    r"(?:i\s+)?(?:do\s+not|don't)\s+have\s+.*tools?"
    r")\b"
)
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
_EXPLICIT_WORKER_INTENT_RE = re.compile(
    r"(?is)\b("
    r"WORKER_REQUEST|"
    r"report_depth|"
    r"controller[-\s]+policy|"
    r"hermes\s*/\s*opus|"
    r"hermes[-\s]+worker|"
    r"hermes\s+intern|"
    r"intern\s+pr(?:ü|ue)fen|"
    r"delegier|"
    r"opus[-\s]+worker|"
    r"lass\s+hermes|"
    r"lass\s+opus|"
    r"nutze\s+.*worker|"
    r"use\s+.*worker"
    r")\b"
)
_NO_WORKER_INTENT_RE = re.compile(
    r"(?is)\b("
    r"ohne\s+(?:neue[nr]?\s+)?(?:tools?|worker|werkzeuge?|subagents?)|"
    r"keine\s+(?:neue[nr]?\s+)?(?:tools?|worker|werkzeuge?|subagents?)|"
    r"without\s+(?:new\s+)?(?:tools?|workers?|subagents?)|"
    r"no\s+(?:new\s+)?(?:tools?|workers?|subagents?)"
    r")\b"
)
_FAILED_WORKER_DELEGATION_RE = re.compile(
    r"(?is)\b("
    r"failed|"
    r"blocked|"
    r"blockiert|"
    r"bau[-\s]*werkzeuge?|"
    r"nicht\s+pr(?:ü|ue)fbar|"
    r"nicht\s+verifiziert|"
    r"not\s+verified|"
    r"kein(?:e[ns]?)?\s+(?:worker|tool|dispatch|mechanismus)|"
    r"no\s+(?:worker|tool|dispatch|mechanism)|"
    r"not\s+available|"
    r"nicht\s+verfügbar|"
    r"kein(?:en|e[ns]?)?.{0,40}hermes.{0,40}(?:agent|subagent)|"
    r"kein(?:en|e[ns]?)?\s+dateisystem|"
    r"kein(?:en|e[ns]?)?\s+dateizugriff|"
    r"dateizugriff.{0,60}nicht\s+gew(?:ä|ae)hrt|"
    r"berechtigungsschicht|"
    r"permission\s+verweigert|"
    r"zugriff\s+.*abgelehnt|"
    r"permission[-\s]+(?:layer\s+)?blocked|"
    r"l(?:ese| read).*block"
    r")\b"
)
_EXECUTION_REQUEST_RE = re.compile(
    r"(?is)\b("
    r"lass(?:\s+mal)?\s+loslegen|"
    r"leg(?:e|en)?\s+los|"
    r"bau(?:e|en|t|st)?|"
    r"build|"
    r"erstelle?|"
    r"create|"
    r"mach(?:e|en)?|"
    r"umsetz(?:e|en)?|"
    r"weiterarbeiten|"
    r"fertig(?:stellen|machen)?|"
    r"deck\s+sehen|"
    r"schau\s+dir.{0,80}fertig|"
    r"opus\s+(?:baut|macht|erstellt|soll)"
    r")\b"
)


def is_fable_model(model: Any) -> bool:
    return str(model or "").strip().lower().startswith("claude-fable-")


def fable_tool_policy_enabled() -> bool:
    raw = _setting("HERMES_FABLE_TOOL_ROUTER", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def fable_transactional_mcp_enabled(agent: Any = None) -> bool:
    agent_override = (
        getattr(agent, "_fable_transactional_mcp", None)
        if agent is not None
        else None
    )
    raw = (
        str(agent_override)
        if agent_override is not None
        else _setting("HERMES_FABLE_TRANSACTIONAL_MCP", "")
    ).strip().lower()
    if raw not in {"1", "true", "yes", "on"}:
        return False
    if agent is None:
        return True
    return (
        is_fable_model(getattr(agent, "model", None))
        and str(getattr(agent, "api_mode", "") or "").strip().lower() == "claude_cli"
    )


def fable_controller_enabled(agent: Any = None) -> bool:
    raw = _setting("HERMES_FABLE_CONTROLLER", "").strip().lower()
    return (
        raw in {"1", "true", "yes", "on"}
        and should_disable_direct_fable_tools(agent)
    )


def fable_controller_max_steps() -> int:
    return max(1, _setting_int("HERMES_FABLE_CONTROLLER_MAX_STEPS", _DEFAULT_CONTROLLER_MAX_STEPS))


def should_disable_direct_fable_tools(agent: Any) -> bool:
    return (
        fable_tool_policy_enabled()
        and not fable_transactional_mcp_enabled(agent)
        and is_fable_model(getattr(agent, "model", None))
        and str(getattr(agent, "api_mode", "") or "").strip().lower() == "claude_cli"
    )


def transactional_refusal_recovery_hint() -> str:
    return (
        f"{_TRANSACTIONAL_REFUSAL_CONTEXT_MARKER}\n"
        "Du entscheidest, wie es weitergeht:\n"
        "- Formuliere den Auftrag neu, um ihn erneut mit Fable zu versuchen.\n"
        "- Antworte exakt mit `Opus`, damit Opus nur diesen abgelehnten Turn "
        "sichtbar bearbeitet.\n"
        "- Sende einen neuen Auftrag, um mit Fable vom letzten guten Stand "
        "weiterzumachen."
    )


def _explicit_opus_refusal_request(
    user_message: Any,
    messages: list[dict[str, Any]],
) -> str:
    if not _EXPLICIT_OPUS_CHOICE_RE.fullmatch(str(user_message or "")):
        return ""
    if len(messages) < 3:
        return ""
    current_idx = len(messages) - 1
    while current_idx >= 0 and messages[current_idx].get("role") != "user":
        current_idx -= 1
    if current_idx < 2:
        return ""
    refusal = messages[current_idx - 1]
    refused_user = messages[current_idx - 2]
    if refusal.get("role") != "assistant" or refused_user.get("role") != "user":
        return ""
    if _TRANSACTIONAL_REFUSAL_CONTEXT_MARKER not in str(refusal.get("content") or ""):
        return ""
    return str(refused_user.get("content") or "").strip()


def fable_system_policy_text(agent: Any = None) -> str:
    if fable_controller_enabled(agent):
        return (
            "Fable controller policy: you are the planner and final-answer model, "
            "but Hermes direct tool schemas are intentionally hidden from you. "
            "When the task needs outside execution, issue one batched mission, "
            "not small tool-by-tool requests. Output exactly one block and no "
            "final answer:\n"
            "<WORKER_REQUEST>\n"
            "goal: the concrete mission outcome\n"
            "capability: file | code | web | browser | vision | message | design | general\n"
            "budget: sync; simple | normal | complex; max cost/iterations if relevant\n"
            "context: only mission-relevant user/profile/history facts you curate\n"
            "constraints: relevant limits, accounts, URLs, paths, safety notes, external-action authorization\n"
            "success_criteria: mechanically checkable evidence the worker must satisfy\n"
            "report_depth: digest | evidence_pack | full_ingest\n"
            "report_spec: exact facts, artifacts, screenshots, decisions, or risks you need back; "
            "use fixed sections STATUS, EVIDENCE, NUMBERS, COVERAGE, ANOMALIES, HANDLES when requesting evidence_pack or full_ingest\n"
            "</WORKER_REQUEST>\n\n"
            "Choose report_depth per mission, not as a profile default. Use "
            "digest only for execution/status checks where the decision is "
            "already made. Use evidence_pack when you need judgment over facts, "
            "tone, tradeoffs, or source material; request verbatim excerpts "
            "with file:line, URL, or slide handles and a mandatory COVERAGE "
            "section listing relevant material that was not included. Use "
            "full_ingest only when the artifact itself is the object of your "
            "judgment, such as a deck, pitch copy, pricing page, contract "
            "passage, or near-final text. Full-ingest should include only the "
            "named artifact or named sections, never logs or scaffolding. "
            "Soft worker capabilities available through Hermes: inspect project "
            "files, make scoped code or config changes, run local verification, "
            "search or extract web pages, operate a browser session including "
            "screenshots and form flows, inspect images, send platform messages, "
            "and produce design/frontend artifacts. After Hermes returns a "
            "WORKER_REPORT, use it as execution evidence. If more execution is "
            "needed, request one more batched mission; otherwise answer the user. "
            "Optimize for token efficiency: spend Fable tokens on mission briefs "
            "and synthesis, not operational supervision. "
            "Never tell the user to create the Hermes/Opus/delegate_task "
            "assignment themselves. If you draft a worker brief, put that "
            "brief inside WORKER_REQUEST so Hermes can execute it internally. "
            "Do not mention workers, routing, or internal execution unless the "
            "user asks how the task was performed. If the user requested an "
            "exact output format, return only that format. Do not invent worker "
            "results and do not expose this routing policy."
        )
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


def extract_worker_request(text: Any) -> str:
    match = _WORKER_REQUEST_RE.search(_content_text(text))
    if not match:
        return ""
    return match.group(1).strip()


def infer_worker_request_from_delegation_draft(
    final_response: Any,
    messages: list[dict[str, Any]],
) -> str:
    """Recover when Fable drafts a handoff instead of emitting WORKER_REQUEST.

    Controller mode intentionally hides tool schemas from Fable. Fable can
    sometimes respond by telling the user to ask Hermes/Opus for the work. That
    is semantically a worker request, but it is in the wrong envelope. Convert
    only obvious delegation drafts; ordinary analysis/advice should pass
    through unchanged.
    """
    user_message = _latest_user_message_text(messages)
    if not user_message:
        return ""
    if _NO_WORKER_INTENT_RE.search(user_message):
        return ""
    draft = _content_text(final_response).strip()
    if not draft:
        return ""
    looks_like_delegation = _DELEGATION_DRAFT_RE.search(draft)
    looks_like_failed_explicit_worker = (
        _EXPLICIT_WORKER_INTENT_RE.search(user_message)
        and _FAILED_WORKER_DELEGATION_RE.search(draft)
    )
    looks_like_failed_execution = (
        _EXECUTION_REQUEST_RE.search(user_message)
        and _FAILED_WORKER_DELEGATION_RE.search(draft)
    )
    if (
        not looks_like_delegation
        and not looks_like_failed_explicit_worker
        and not looks_like_failed_execution
    ):
        return ""
    if looks_like_failed_explicit_worker or looks_like_failed_execution:
        goal = (
            "goal: Execute the Hermes worker mission explicitly requested by "
            "the latest user, then return the evidence Fable needs for final "
            "synthesis.\n"
        )
        context_tail = (
            "This is a recovered controller mission. Execute the latest user "
            "mission directly through Hermes.\n"
        )
    else:
        goal = (
            "goal: Execute the Hermes worker mission implied by Fable's "
            "delegation draft, then return the evidence Fable needs for final "
            "synthesis.\n"
        )
        context_tail = (
            "Fable drafted this delegation instead of executing it internally:\n"
            f"{_truncate_for_worker_request(draft, 4000)}\n"
        )
    return (
        goal +
        "capability: general\n"
        "budget: sync; complex; use the minimum tool work needed, then stop\n"
        "context: The latest user asked:\n"
        f"{_truncate_for_worker_request(user_message, 2000)}\n\n"
        f"{context_tail}"
        "constraints: Do not expose private raw transcripts. Prefer distilled "
        "patterns, counts, session IDs, paths, and evidence summaries. Avoid "
        "unnecessary broad search if the draft names the required sources.\n"
        "success_criteria: Carry out the concrete research/execution requested "
        "by the draft; identify any inaccessible source explicitly; provide "
        "enough evidence for Fable to answer without asking the user to run "
        "another delegation manually.\n"
        "report_depth: evidence_pack\n"
        "report_spec: fixed sections STATUS, EVIDENCE, NUMBERS, COVERAGE, "
        "ANOMALIES, HANDLES; include verbatim excerpts with source handles "
        "where Fable must judge wording, tone, or precision; no process narrative"
    )


def format_controller_worker_context(
    *,
    request: str,
    report: str,
    step: int,
    max_steps: int,
) -> str:
    request = str(request or "").strip()
    report = str(report or "").strip()
    return (
        "<WORKER_REPORT>\n"
        f"step: {step}/{max_steps}\n"
        "status: complete\n"
        "request:\n"
        f"{request}\n\n"
        "report:\n"
        f"{report}\n\n"
        "instruction_to_fable: Use this report as execution evidence. "
        "Hermes executed this worker round internally on your behalf; do not "
        "claim worker infrastructure is unavailable or that the user supplied "
        "the report unless the report itself says execution failed. "
        "If more execution is needed, emit one new batched WORKER_REQUEST block; "
        "otherwise answer the user normally.\n"
        "</WORKER_REPORT>"
    )


def maybe_run_fable_tool_worker(
    agent: Any,
    *,
    user_message: Any,
    messages: list[dict[str, Any]],
    task_id: str,
) -> str:
    """Return API-only context from an Opus tool worker, or an empty string."""
    if fable_transactional_mcp_enabled(agent):
        refused_request = _explicit_opus_refusal_request(user_message, messages)
        if not refused_request:
            return ""
        worker_model = _setting("HERMES_FABLE_TOOL_WORKER_MODEL", "").strip() or _DEFAULT_WORKER_MODEL
        max_iterations = _setting_int("HERMES_FABLE_TOOL_WORKER_MAX_ITERATIONS", 12)
        logger.info(
            "Fable transactional MCP: user explicitly selected visible Opus worker "
            "model=%s parent_session_id=%s task_id=%s",
            worker_model,
            getattr(agent, "session_id", "") or "",
            task_id,
        )
        try:
            report = _run_opus_tool_worker(
                agent,
                user_message=refused_request,
                messages=messages,
                task_id=task_id,
                worker_model=worker_model,
                max_iterations=max_iterations,
            )
        except Exception as exc:
            logger.warning(
                "Fable transactional MCP explicit Opus worker failed: %s",
                exc,
                exc_info=True,
            )
            report = json.dumps(
                {
                    "status": "error",
                    "error": f"Explicit Opus worker failed: {exc}",
                },
                ensure_ascii=False,
            )
        agent._fable_explicit_opus_response = str(report or "").strip()
        return ""
    if not should_disable_direct_fable_tools(agent):
        return ""
    if fable_controller_enabled(agent):
        return ""
    if not current_turn_needs_tool_worker(
        user_message,
        set(getattr(agent, "valid_tool_names", set()) or set()),
    ):
        return ""

    worker_model = _setting("HERMES_FABLE_TOOL_WORKER_MODEL", "").strip() or _DEFAULT_WORKER_MODEL
    max_iterations = _setting_int("HERMES_FABLE_TOOL_WORKER_MAX_ITERATIONS", 12)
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


def run_fable_controller_worker(
    agent: Any,
    *,
    worker_request: str,
    messages: list[dict[str, Any]],
    task_id: str,
    step: int,
    max_steps: int | None = None,
) -> str:
    """Run the worker requested by Fable and return an API-only WORKER_REPORT."""
    max_steps = max_steps or fable_controller_max_steps()
    direct_context = maybe_build_direct_inject_context(
        agent,
        worker_request=worker_request,
        messages=messages,
        step=step,
        max_steps=max_steps,
    )
    if direct_context:
        _persist_fable_worker_run(
            agent,
            task_id=task_id,
            step=step,
            max_steps=max_steps,
            worker_request=worker_request,
            report=direct_context,
            worker_context=direct_context,
            status="complete",
            source="direct_inject",
        )
        logger.info(
            "Fable controller: direct-injected full_ingest context step=%s/%s parent_session_id=%s chars=%d",
            step,
            max_steps,
            getattr(agent, "session_id", "") or "",
            len(direct_context),
        )
        return direct_context

    worker_model = _setting("HERMES_FABLE_TOOL_WORKER_MODEL", "").strip() or _DEFAULT_WORKER_MODEL
    worker_iterations = _setting_int("HERMES_FABLE_TOOL_WORKER_MAX_ITERATIONS", 12)
    start = time.monotonic()
    logger.info(
        "Fable controller: running worker step=%s/%s model=%s parent_session_id=%s task_id=%s",
        step,
        max_steps,
        worker_model,
        getattr(agent, "session_id", "") or "",
        task_id,
    )
    ledger_dir = _start_fable_worker_run(
        agent,
        task_id=task_id,
        step=step,
        max_steps=max_steps,
        worker_request=worker_request,
        worker_model=worker_model,
        source="opus_worker",
    )
    status = "complete"
    try:
        report = _run_opus_tool_worker(
            agent,
            user_message=None,
            worker_request=worker_request,
            messages=messages,
            task_id=task_id,
            worker_model=worker_model,
            max_iterations=worker_iterations,
            ledger_dir=ledger_dir,
        )
    except Exception as exc:
        status = "error"
        logger.warning("Fable controller worker failed: %s", exc, exc_info=True)
        report = json.dumps(
            {
                "status": "error",
                "error": f"Fable controller worker failed: {exc}",
            },
            ensure_ascii=False,
        )
    duration = time.monotonic() - start
    logger.info(
        "Fable controller: worker finished step=%s/%s parent_session_id=%s duration=%.2fs chars=%d",
        step,
        max_steps,
        getattr(agent, "session_id", "") or "",
        duration,
        len(str(report or "")),
    )
    worker_context = format_controller_worker_context(
        request=worker_request,
        report=report,
        step=step,
        max_steps=max_steps,
    )
    _finish_fable_worker_run(
        ledger_dir,
        worker_request=worker_request,
        report=report,
        worker_context=worker_context,
        status=status,
    )
    return worker_context


def maybe_build_direct_inject_context(
    agent: Any,
    *,
    worker_request: str,
    messages: list[dict[str, Any]],
    step: int,
    max_steps: int,
) -> str:
    """Return a direct full-ingest WORKER_REPORT for explicit local files.

    This path deliberately handles only the narrow, high-value case: Fable asks
    for ``report_depth: full_ingest`` and a concrete local file path is already
    present. Discovery, ranking, browser, web, or oversized artifacts still go
    through the Opus worker.
    """
    request_text = _content_text(worker_request).strip()
    if _worker_request_field(request_text, "report_depth").lower() != "full_ingest":
        return ""

    search_text = "\n".join(
        part
        for part in (
            request_text,
            _latest_user_message_text(messages),
        )
        if part
    )
    paths = _extract_explicit_local_paths(search_text)
    if not paths or len(paths) > _DIRECT_INJECT_MAX_FILES:
        return ""

    files: list[tuple[Path, str, int]] = []
    total_chars = 0
    for path in paths:
        if not _direct_inject_path_allowed(path):
            return ""
        try:
            raw = path.read_bytes()
        except OSError:
            return ""
        if b"\x00" in raw:
            return ""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                return ""
        total_chars += len(text)
        if total_chars > _DIRECT_INJECT_MAX_CHARS:
            return ""
        files.append((path, text, len(raw)))

    report = _build_direct_inject_report(worker_request=request_text, files=files)
    return format_controller_worker_context(
        request=worker_request,
        report=report,
        step=step,
        max_steps=max_steps,
    )


def _run_opus_tool_worker(
    agent: Any,
    *,
    user_message: Any = None,
    worker_request: Any = None,
    messages: list[dict[str, Any]],
    task_id: str,
    worker_model: str,
    max_iterations: int,
    ledger_dir: Path | None = None,
) -> str:
    from run_agent import AIAgent
    from tools.delegate_tool import (
        register_active_subagent,
        unregister_active_subagent,
        update_active_subagent,
    )

    if worker_request is not None:
        worker_prompt = _build_controller_worker_prompt(worker_request, messages)
        goal_label = _worker_goal_label(worker_request)
    else:
        worker_prompt = _build_worker_prompt(user_message, messages)
        goal_label = _worker_goal_label(user_message)
    subagent_id = f"fable-opus-{uuid.uuid4().hex[:8]}"
    parent_subagent_id = getattr(agent, "_subagent_id", None)
    if not isinstance(parent_subagent_id, str):
        parent_subagent_id = None
    session_ref: dict[str, str] = {}
    progress_cb = _worker_progress_callback(
        agent,
        subagent_id=subagent_id,
        parent_id=parent_subagent_id,
        depth=0,
        model=worker_model,
        goal=goal_label,
        session_ref=session_ref,
    )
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
        tool_progress_callback=progress_cb,
        iteration_budget=None,
    )
    child._print_fn = getattr(agent, "_print_fn", None)
    child._subagent_id = subagent_id
    child._parent_subagent_id = parent_subagent_id
    child._delegate_depth = 1
    child._delegate_role = "orchestrator"
    child_session_id = str(getattr(child, "session_id", "") or "")
    if child_session_id:
        session_ref["session_id"] = child_session_id
    _update_fable_worker_run(
        ledger_dir,
        status="running",
        child_session_id=child_session_id,
        subagent_id=subagent_id,
        worker_model=worker_model,
    )
    _write_fable_run_file(ledger_dir, "worker_prompt.md", worker_prompt)
    if getattr(agent, "_credential_pool", None) is not None:
        child._credential_pool = getattr(agent, "_credential_pool", None)
    _delegation_cfg = _current_delegation_config()
    if _delegation_cfg:
        child._delegation_config_override = _delegation_cfg
    if getattr(child, "_session_init_model_config", None) is not None and getattr(agent, "session_id", None):
        child._session_init_model_config["_delegate_from"] = getattr(agent, "session_id", None)
        child._session_init_model_config["_fable_tool_worker"] = True
        child._session_init_model_config["_delegate_role"] = "orchestrator"
        child._session_init_model_config["_subagent_id"] = subagent_id
        child._session_init_model_config["_subagent_kind"] = "fable_opus_tool_worker"

    register_active_subagent(
        {
            "subagent_id": subagent_id,
            "parent_id": parent_subagent_id,
            "depth": 0,
            "goal": goal_label,
            "model": worker_model,
            "started_at": time.time(),
            "status": "running",
            "tool_count": 0,
            "child_session_id": child_session_id,
            "source": "fable_opus_tool_worker",
            "agent": child,
        }
    )

    started = time.monotonic()
    completed_event_sent = False
    try:
        if progress_cb:
            progress_cb("subagent.start", preview=goal_label)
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
        _write_fable_run_file(ledger_dir, "worker_report_raw.md", final)
        _update_fable_worker_run(
            ledger_dir,
            status="complete",
            api_calls=(result or {}).get("api_calls"),
            report_chars=len(final),
        )
        _emit_worker_complete(
            child=child,
            progress_cb=progress_cb,
            subagent_id=subagent_id,
            status="completed",
            summary=final,
            duration_seconds=time.monotonic() - started,
            api_calls=(result or {}).get("api_calls"),
            update_active_subagent=update_active_subagent,
        )
        completed_event_sent = True
        return final
    except Exception as exc:
        _update_fable_worker_run(
            ledger_dir,
            status="error",
            error=str(exc),
        )
        _emit_worker_complete(
            child=child,
            progress_cb=progress_cb,
            subagent_id=subagent_id,
            status="failed",
            summary=str(exc),
            duration_seconds=time.monotonic() - started,
            api_calls=None,
            update_active_subagent=update_active_subagent,
        )
        completed_event_sent = True
        raise
    finally:
        if not completed_event_sent:
            _update_fable_worker_run(
                ledger_dir,
                status="interrupted",
                error="Fable Opus worker stopped before completion.",
            )
            _emit_worker_complete(
                child=child,
                progress_cb=progress_cb,
                subagent_id=subagent_id,
                status="interrupted",
                summary="Fable Opus worker stopped before completion.",
                duration_seconds=time.monotonic() - started,
                api_calls=None,
                update_active_subagent=update_active_subagent,
            )
        unregister_active_subagent(subagent_id)
        try:
            if hasattr(child, "close"):
                child.close()
        except Exception:
            logger.debug("Failed to close Fable Opus worker child", exc_info=True)


def _worker_system_prompt() -> str:
    return (
        "You are the internal Hermes COO sub-orchestrator for a Fable CEO "
        "model. Fable is the most expensive planner/synthesis model; Opus is "
        "also expensive. Preserve both. Spend Opus tokens on decomposition, "
        "judgment, verification, and final synthesis, not on reading broad "
        "tool output line-by-line when Codex leaf workers can do it. "
        "Use Hermes tools when needed to satisfy the assigned mission. You are "
        "not the user-facing assistant. Execute directly for simple one-step "
        "or two-step checks. For broad, mechanical, independent, or "
        "low-judgment subtasks, use delegate_task when available and spawn leaf "
        "workers with concise task briefs. In the Fabulous profile, delegate_task "
        "leaf workers are pinned by Hermes config to Codex/GPT-5.5; do not try "
        "to choose Sonnet or any other cheaper model in the brief. Prefer batch "
        "delegation for parallel independent work. Do not re-delegate your whole mission to one worker; "
        "own the plan and synthesize the results yourself. You are already the "
        "sub-orchestrator layer, so your children should be leaves and should "
        "not delegate further. If delegate_task reports a depth limit or is not "
        "available, continue directly with the minimum tool work needed. "
        "Give leaf workers exact paths, URLs, constraints, success criteria, "
        "and required report shape; require concise evidence handles rather "
        "than raw logs. Avoid unnecessary serial read_file sweeps when "
        "search_files, terminal summaries, or narrower reads will answer the "
        "question. Stop once the mission success criteria are satisfied. Return "
        "only a FABLE_CONTEXT_PACK for Fable. Do not include raw logs, full "
        "tool transcripts, or process narrative. Shape the pack to the requested "
        "report_depth: digest ~= 150-400 tokens for status/execution checks; "
        "evidence_pack ~= 800-2500 tokens, hard cap 3000, for judgment; "
        "full_ingest up to about 8000 tokens only for explicitly named "
        "artifacts or sections whose wording/form is itself being judged. "
        "For evidence_pack and full_ingest, use these fixed sections in this "
        "order: STATUS, EVIDENCE, NUMBERS, COVERAGE, ANOMALIES, HANDLES. "
        "EVIDENCE should be mostly verbatim excerpts, not paraphrase, each "
        "mapped to a success_criteria item and source handle such as file:line, "
        "URL, or slide number. NUMBERS contains exact figures and tables, flat "
        "and unrounded. COVERAGE is mandatory: list relevant material found but "
        "not included, with scope/counts, so Fable can cheaply request more. "
        "ANOMALIES is at most three unexpected but important observations. "
        "HANDLES contains verified paths, URLs, IDs, screenshots, or files for "
        "follow-up. Quote exact error messages, IDs, URLs, and paths. If "
        "blocked, ask exactly one concrete question or name the missing fact."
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


def _build_controller_worker_prompt(worker_request: Any, messages: list[dict[str, Any]]) -> str:
    triggering_user_message = _latest_user_message_text(messages)
    return (
        "Fable requested this Hermes mission:\n"
        f"{_content_text(worker_request).strip()}\n\n"
        "Triggering user message, verbatim:\n"
        f"{triggering_user_message or '(none)'}\n\n"
        "Execute only the requested mission using Hermes capabilities when "
        "needed. Treat the Fable mission brief as the curated context boundary; "
        "do not require the whole chat transcript unless the mission explicitly "
        "asks for session/history lookup. Return the report shape requested by "
        "report_depth/report_spec. If the request does not specify enough report "
        "shape, default to evidence_pack with fixed sections STATUS, EVIDENCE, "
        "NUMBERS, COVERAGE, ANOMALIES, HANDLES. Prefer verbatim excerpts over "
        "paraphrase when Fable must judge wording, tone, or precision. Never "
        "include process narrative unless explicitly requested."
    )


def _worker_goal_label(source: Any) -> str:
    text = _content_text(source).strip()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("goal:"):
            label = stripped.split(":", 1)[1].strip()
            return label[:240] if label else "Fable Opus worker"
    if not text:
        return "Fable Opus worker"
    first = next((line.strip() for line in text.splitlines() if line.strip()), text)
    return first[:240]


def _latest_user_message_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages or []):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        text = _content_text(msg.get("content")).strip()
        if not text or "<WORKER_REPORT" in text.upper():
            continue
        return text
    return ""


def _worker_request_field(text: str, field: str) -> str:
    pattern = re.compile(rf"(?im)^\s*{re.escape(field)}\s*:\s*(.+?)\s*$")
    match = pattern.search(str(text or ""))
    return match.group(1).strip() if match else ""


def _extract_explicit_local_paths(text: str) -> list[Path]:
    seen: set[str] = set()
    paths: list[Path] = []
    for match in _LOCAL_PATH_RE.finditer(str(text or "")):
        raw = match.group(0).strip().rstrip(".,;:)]}")
        if not raw:
            continue
        path = Path(os.path.expanduser(raw))
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            resolved = path
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        paths.append(resolved)
    return paths


def _direct_inject_path_allowed(path: Path) -> bool:
    try:
        if not path.exists() or not path.is_file():
            return False
    except OSError:
        return False
    name = path.name.lower()
    if name in _SENSITIVE_DIRECT_INJECT_NAMES:
        return False
    if any(name.endswith(suffix) for suffix in (".key", ".pem", ".p12", ".pfx")):
        return False
    return True


def _build_direct_inject_report(
    *,
    worker_request: str,
    files: list[tuple[Path, str, int]],
) -> str:
    handles = "\n".join(f"- {path} ({byte_count} bytes)" for path, _text, byte_count in files)
    evidence_parts: list[str] = []
    for path, text, _byte_count in files:
        line_count = text.count("\n") + (0 if text.endswith("\n") or not text else 1)
        evidence_parts.append(
            f"source: {path}:1-{line_count}\n"
            "verbatim_full_artifact:\n"
            "```text\n"
            f"{text.rstrip()}\n"
            "```"
        )
    evidence = "\n\n".join(evidence_parts)
    return (
        "STATUS: done - direct-injected explicit local artifact(s) for Fable review; "
        "no Opus worker round was needed.\n\n"
        "EVIDENCE:\n"
        f"{evidence}\n\n"
        "NUMBERS: Not separately extracted in direct-inject mode; exact numbers "
        "remain in the verbatim artifact content above.\n\n"
        "COVERAGE: All explicitly named readable local file artifact(s) in the "
        "WORKER_REQUEST / triggering user message are included in full. Discovery, "
        "semantic ranking, browser/web content, directories, binary files, and "
        "oversized files are intentionally not handled by direct-inject and should "
        "use a worker mission.\n\n"
        "ANOMALIES: none from direct-inject; no semantic scan was performed.\n\n"
        "HANDLES:\n"
        f"{handles}"
    )


def _fable_run_ledger_enabled() -> bool:
    raw = _setting("HERMES_FABLE_RUN_LEDGER", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _fable_runs_root() -> Path | None:
    if not _fable_run_ledger_enabled():
        return None
    try:
        from hermes_cli.config import get_hermes_home

        return get_hermes_home() / _FABLE_RUN_LEDGER_DIR
    except Exception:
        raw_home = os.getenv("HERMES_HOME")
        if raw_home:
            return Path(raw_home).expanduser() / _FABLE_RUN_LEDGER_DIR
    return None


def _safe_path_component(value: Any, default: str) -> str:
    text = str(value or "").strip() or default
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    text = text.strip("._-")
    return (text or default)[:96]


def _now_local_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def _start_fable_worker_run(
    agent: Any,
    *,
    task_id: str,
    step: int,
    max_steps: int,
    worker_request: Any,
    worker_model: str,
    source: str,
) -> Path | None:
    root = _fable_runs_root()
    if root is None:
        return None
    parent_session_id = str(getattr(agent, "session_id", "") or "unknown-session")
    session_component = _safe_path_component(parent_session_id, "unknown-session")
    task_component = _safe_path_component(task_id, "task")
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    run_id = f"{ts}-step{int(step):02d}-{task_component}-{uuid.uuid4().hex[:8]}"
    run_dir = root / session_component / run_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
        metadata = {
            "status": "running",
            "source": source,
            "parent_session_id": parent_session_id,
            "task_id": str(task_id or ""),
            "step": int(step),
            "max_steps": int(max_steps),
            "worker_model": worker_model,
            "created_at": _now_local_iso(),
            "updated_at": _now_local_iso(),
            "run_dir": str(run_dir),
        }
        _write_fable_run_json(run_dir, metadata)
        _write_fable_run_file(run_dir, "worker_request.md", _content_text(worker_request).strip())
        _write_fable_latest(run_dir, metadata)
        return run_dir
    except Exception:
        logger.debug("Failed to start Fable worker run ledger", exc_info=True)
        return None


def _persist_fable_worker_run(
    agent: Any,
    *,
    task_id: str,
    step: int,
    max_steps: int,
    worker_request: Any,
    report: Any,
    worker_context: str,
    status: str,
    source: str,
) -> Path | None:
    run_dir = _start_fable_worker_run(
        agent,
        task_id=task_id,
        step=step,
        max_steps=max_steps,
        worker_request=worker_request,
        worker_model="direct",
        source=source,
    )
    _finish_fable_worker_run(
        run_dir,
        worker_request=worker_request,
        report=report,
        worker_context=worker_context,
        status=status,
    )
    return run_dir


def _finish_fable_worker_run(
    run_dir: Path | None,
    *,
    worker_request: Any,
    report: Any,
    worker_context: str,
    status: str,
) -> None:
    if run_dir is None:
        return
    _write_fable_run_file(run_dir, "worker_request.md", _content_text(worker_request).strip())
    _write_fable_run_file(run_dir, "worker_report_raw.md", str(report or "").strip())
    _write_fable_run_file(run_dir, "worker_report_context.md", str(worker_context or "").strip())
    metadata = _update_fable_worker_run(
        run_dir,
        status=status,
        completed_at=_now_local_iso(),
        report_chars=len(str(report or "")),
        context_chars=len(str(worker_context or "")),
    )
    _write_fable_latest(run_dir, metadata)


def _update_fable_worker_run(run_dir: Path | None, **updates: Any) -> dict[str, Any]:
    if run_dir is None:
        return {}
    try:
        metadata_path = run_dir / "metadata.json"
        metadata: dict[str, Any] = {}
        if metadata_path.exists():
            raw = metadata_path.read_text(encoding="utf-8")
            parsed = json.loads(raw) if raw.strip() else {}
            if isinstance(parsed, dict):
                metadata.update(parsed)
        for key, value in updates.items():
            if value is not None:
                metadata[key] = value
        metadata["updated_at"] = _now_local_iso()
        metadata.setdefault("run_dir", str(run_dir))
        _write_fable_run_json(run_dir, metadata)
        _write_fable_latest(run_dir, metadata)
        return metadata
    except Exception:
        logger.debug("Failed to update Fable worker run ledger", exc_info=True)
        return {}


def _write_fable_latest(run_dir: Path | None, metadata: dict[str, Any]) -> None:
    if run_dir is None:
        return
    try:
        session_dir = run_dir.parent
        latest = dict(metadata or {})
        latest["run_dir"] = str(run_dir)
        _atomic_write_text(session_dir / "latest.json", json.dumps(latest, indent=2, ensure_ascii=False) + "\n")
        context_path = run_dir / "worker_report_context.md"
        if context_path.exists():
            _atomic_write_text(
                session_dir / "latest_worker_report.md",
                context_path.read_text(encoding="utf-8"),
            )
    except Exception:
        logger.debug("Failed to write Fable worker run latest pointer", exc_info=True)


def _write_fable_run_json(run_dir: Path, metadata: dict[str, Any]) -> None:
    _atomic_write_text(
        run_dir / "metadata.json",
        json.dumps(metadata, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
    )


def _write_fable_run_file(run_dir: Path | None, name: str, content: str) -> None:
    if run_dir is None:
        return
    try:
        _atomic_write_text(run_dir / name, str(content or "").rstrip() + "\n")
    except Exception:
        logger.debug("Failed to write Fable worker run file %s", name, exc_info=True)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _current_delegation_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config

        cfg = load_config().get("delegation") or {}
        if isinstance(cfg, dict):
            return dict(cfg)
    except Exception:
        pass
    return {}


def _truncate_for_worker_request(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n[truncated {len(text) - limit} chars]"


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


def _emit_worker_complete(
    *,
    child: Any,
    progress_cb: Any,
    subagent_id: str,
    status: str,
    summary: str,
    duration_seconds: float,
    api_calls: Any,
    update_active_subagent: Any,
) -> None:
    update_active_subagent(
        subagent_id,
        status=status,
        duration_seconds=round(float(duration_seconds or 0.0), 2),
    )
    if not callable(progress_cb):
        return
    input_tokens = getattr(child, "session_prompt_tokens", 0)
    output_tokens = getattr(child, "session_completion_tokens", 0)
    reasoning_tokens = getattr(child, "session_reasoning_tokens", 0)
    cost_usd = getattr(child, "session_estimated_cost_usd", None)
    payload: dict[str, Any] = {
        "preview": str(summary or "")[:160],
        "status": status,
        "duration_seconds": round(float(duration_seconds or 0.0), 2),
        "summary": str(summary or "")[:500],
        "input_tokens": int(input_tokens) if isinstance(input_tokens, (int, float)) else 0,
        "output_tokens": int(output_tokens) if isinstance(output_tokens, (int, float)) else 0,
        "reasoning_tokens": int(reasoning_tokens) if isinstance(reasoning_tokens, (int, float)) else 0,
    }
    if isinstance(api_calls, (int, float)):
        payload["api_calls"] = int(api_calls)
    if cost_usd is not None:
        try:
            payload["cost_usd"] = float(cost_usd)
        except (TypeError, ValueError):
            pass
    try:
        progress_cb("subagent.complete", **payload)
    except Exception:
        logger.debug("Fable Opus worker completion relay failed", exc_info=True)


def _parent_profile_name(parent_agent: Any) -> str:
    for attr in ("profile_name", "_profile_name", "hermes_profile", "_hermes_profile"):
        raw = getattr(parent_agent, attr, None)
        if raw:
            return str(raw).strip().lower()

    session_db = getattr(parent_agent, "_session_db", None)
    db_path = getattr(session_db, "db_path", None)
    if db_path:
        try:
            resolved = Path(db_path).resolve()
            parts = resolved.parts
            if "profiles" in parts:
                idx = parts.index("profiles")
                if idx + 1 < len(parts):
                    return str(parts[idx + 1]).strip().lower()
        except Exception:
            logger.debug("Fable Opus worker profile inference from SessionDB failed", exc_info=True)

    try:
        from hermes_cli.profiles import get_active_profile_name

        return str(get_active_profile_name() or "").strip().lower()
    except Exception:
        logger.debug("Fable Opus worker profile inference failed", exc_info=True)
    return ""


def _fabulous_status_updates_enabled(parent_agent: Any) -> bool:
    return _parent_profile_name(parent_agent) == "fabulous"


def _worker_progress_callback(
    parent_agent: Any,
    *,
    subagent_id: str | None = None,
    parent_id: str | None = None,
    depth: int = 0,
    model: str | None = None,
    goal: str | None = None,
    session_ref: dict[str, str] | None = None,
):
    parent_cb = getattr(parent_agent, "tool_progress_callback", None)
    if not callable(parent_cb):
        return None
    status_cb = (
        getattr(parent_agent, "status_callback", None)
        if _fabulous_status_updates_enabled(parent_agent)
        else None
    )

    tool_count = [0]

    def _emit_status(text: str) -> None:
        if not callable(status_cb):
            return
        text = str(text or "").strip()
        if not text:
            return
        try:
            status_cb("subagent", text)
        except Exception:
            logger.debug("Fable Opus worker status relay failed", exc_info=True)

    def _identity_kwargs() -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": "fable_opus_tool_worker",
            "task_index": 0,
            "task_count": 1,
            "depth": depth,
            "goal": goal or "Fable Opus worker",
        }
        if subagent_id:
            payload["subagent_id"] = subagent_id
        if parent_id:
            payload["parent_id"] = parent_id
        if model:
            payload["model"] = model
        if session_ref and session_ref.get("session_id"):
            payload["child_session_id"] = str(session_ref["session_id"])
        payload["tool_count"] = tool_count[0]
        return payload

    def _relay(event_type: str, tool_name: str = None, preview: str = None, args: dict = None, **kwargs):
        kwargs = dict(kwargs or {})
        payload = _identity_kwargs()
        payload.update(kwargs)
        if event_type == "subagent.start":
            _emit_status(f"Fable -> Opus worker started: {goal or 'worker mission'}")
        if event_type == "tool.started":
            tool_count[0] += 1
            payload["tool_count"] = tool_count[0]
            tool_label = str(tool_name or "tool")
            preview_text = str(preview or "").strip()
            if len(preview_text) > 160:
                preview_text = preview_text[:157].rstrip() + "..."
            _emit_status(
                f"Fable -> Opus tool {tool_count[0]}: {tool_label}"
                + (f" - {preview_text}" if preview_text else "")
            )
            if subagent_id:
                try:
                    from tools.delegate_tool import update_active_subagent

                    update_active_subagent(
                        subagent_id,
                        tool_count=tool_count[0],
                        last_tool=tool_name or "",
                    )
                except Exception:
                    logger.debug("Fable Opus worker registry update failed", exc_info=True)
            return parent_cb("subagent.tool", tool_name, preview, args, **payload)
        if event_type == "tool.completed":
            return None
        if event_type == "subagent.complete":
            status_text = str(kwargs.get("status") or "completed")
            duration = kwargs.get("duration_seconds")
            suffix = ""
            if isinstance(duration, (int, float)):
                suffix = f" in {float(duration):.1f}s"
            _emit_status(f"Fable -> Opus worker {status_text}{suffix}")
        if event_type in {"_thinking", "reasoning.available"}:
            text = preview or tool_name or ""
            return parent_cb("subagent.thinking", None, text, None, **payload)
        return parent_cb(event_type, tool_name, preview, args, **payload)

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


def _setting(name: str, default: str = "") -> str:
    env_value = os.getenv(name)
    if env_value is not None:
        return env_value
    runtime_value = _RUNTIME_SETTING_OVERRIDES.get(name)
    if runtime_value is not None:
        return runtime_value
    profile_home = str(os.getenv("HERMES_HOME") or "").strip()
    if profile_home:
        try:
            import yaml

            config_path = Path(profile_home).expanduser() / "config.yaml"
            with open(config_path, encoding="utf-8") as handle:
                profile_config = yaml.safe_load(handle) or {}
            if isinstance(profile_config, dict) and name in profile_config:
                return str(profile_config[name])
        except Exception:
            logger.debug(
                "Could not read Fable setting %s from explicit HERMES_HOME",
                name,
                exc_info=True,
            )
    try:
        from hermes_cli.config import load_config

        config_value = load_config().get(name)
        if config_value is not None:
            return str(config_value)
    except Exception:
        pass
    return default


def set_fable_runtime_settings(settings: dict[str, Any]) -> None:
    """Pin profile policy for a persistent worker whose env is turn-scoped."""
    _RUNTIME_SETTING_OVERRIDES.clear()
    _RUNTIME_SETTING_OVERRIDES.update(
        {
            str(key): str(value)
            for key, value in settings.items()
            if str(key).startswith("HERMES_FABLE_") and value is not None
        }
    )


def _setting_int(name: str, default: int) -> int:
    try:
        return int(_setting(name, str(default)))
    except (TypeError, ValueError):
        return default
