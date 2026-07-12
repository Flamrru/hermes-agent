import json
from types import SimpleNamespace

from agent.chat_completion_helpers import build_api_kwargs
from agent.fable_tool_router import (
    _build_controller_worker_prompt,
    _run_opus_tool_worker,
    _worker_system_prompt,
    current_turn_needs_tool_worker,
    extract_worker_request,
    fable_controller_enabled,
    fable_transactional_mcp_enabled,
    fable_system_policy_text,
    infer_worker_request_from_delegation_draft,
    maybe_run_fable_tool_worker,
    run_fable_controller_worker,
    transactional_refusal_recovery_hint,
)


def test_setting_prefers_explicit_profile_home_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("HERMES_FABLE_TRANSACTIONAL_MCP: 1\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_FABLE_TRANSACTIONAL_MCP", raising=False)

    from agent.fable_tool_router import _setting

    assert _setting("HERMES_FABLE_TRANSACTIONAL_MCP") == "1"


def test_runtime_settings_survive_scoped_environment(monkeypatch):
    from agent.fable_tool_router import _setting, set_fable_runtime_settings

    monkeypatch.delenv("HERMES_FABLE_TRANSACTIONAL_MCP", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    set_fable_runtime_settings({"HERMES_FABLE_TRANSACTIONAL_MCP": 1})
    try:
        assert _setting("HERMES_FABLE_TRANSACTIONAL_MCP") == "1"
    finally:
        set_fable_runtime_settings({})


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
        "status_callback": None,
        "_profile_name": "fabulous",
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


def test_transactional_fable_keeps_direct_tools_and_disables_controller(monkeypatch):
    monkeypatch.setenv("HERMES_FABLE_TRANSACTIONAL_MCP", "1")
    monkeypatch.setenv("HERMES_FABLE_CONTROLLER", "1")
    agent = _agent()

    kwargs = build_api_kwargs(agent, [{"role": "user", "content": "hi"}])

    assert fable_transactional_mcp_enabled(agent)
    assert kwargs["tools"] == agent.tools
    assert not fable_controller_enabled(agent)
    hint = transactional_refusal_recovery_hint()
    assert "Fable-Kontext wurde unverändert erhalten" in hint
    assert "Antworte exakt mit `Opus`" in hint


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


def test_transactional_fable_runs_opus_only_after_explicit_refusal_choice(monkeypatch):
    calls = []

    def fake_worker(agent, *, user_message, messages, task_id, worker_model, max_iterations):
        calls.append(
            {
                "user_message": user_message,
                "task_id": task_id,
                "worker_model": worker_model,
            }
        )
        return "OPUS_VISIBLE_OK"

    monkeypatch.setenv("HERMES_FABLE_TRANSACTIONAL_MCP", "1")
    monkeypatch.setattr("agent.fable_tool_router._run_opus_tool_worker", fake_worker)
    agent = _agent()
    refusal = (
        "The provider declined this turn.\n\n"
        "Der letzte gute Fable-Kontext wurde unverändert erhalten.\n"
        "Antworte exakt mit `Opus`."
    )
    messages = [
        {"role": "user", "content": "Prüfe den abgelehnten Auftrag."},
        {"role": "assistant", "content": refusal},
        {"role": "user", "content": "Opus"},
    ]

    context = maybe_run_fable_tool_worker(
        agent,
        user_message="Opus",
        messages=messages,
        task_id="turn-opus-choice",
    )

    assert len(calls) == 1
    assert calls[0]["user_message"] == "Prüfe den abgelehnten Auftrag."
    assert calls[0]["worker_model"] == "claude-opus-4-8"
    assert context == ""
    assert agent._fable_explicit_opus_response == "OPUS_VISIBLE_OK"

    calls.clear()
    assert maybe_run_fable_tool_worker(
        agent,
        user_message="Bitte normal mit Fable weitermachen.",
        messages=messages[:-1] + [
            {"role": "user", "content": "Bitte normal mit Fable weitermachen."}
        ],
        task_id="turn-no-opus",
    ) == ""
    assert calls == []


def test_fable_controller_is_opt_in_and_changes_policy(monkeypatch):
    agent = _agent()

    monkeypatch.delenv("HERMES_FABLE_CONTROLLER", raising=False)
    assert not fable_controller_enabled(agent)
    assert "<WORKER_REQUEST>" not in fable_system_policy_text(agent)

    monkeypatch.setenv("HERMES_FABLE_CONTROLLER", "1")
    assert fable_controller_enabled(agent)
    policy = fable_system_policy_text(agent)
    assert "<WORKER_REQUEST>" in policy
    assert "browser session" in policy
    assert "success_criteria" in policy
    assert "report_depth" in policy
    assert "evidence_pack" in policy
    assert "full_ingest" in policy
    assert "COVERAGE" in policy
    assert "token efficiency" in policy
    assert "Never tell the user" in policy


def test_fable_controller_can_be_enabled_from_profile_config(monkeypatch):
    from hermes_cli import config as hermes_config

    agent = _agent()
    monkeypatch.delenv("HERMES_FABLE_CONTROLLER", raising=False)
    monkeypatch.setattr(
        hermes_config,
        "load_config",
        lambda: {"HERMES_FABLE_CONTROLLER": "1"},
    )

    assert fable_controller_enabled(agent)


def test_opus_worker_prompt_routes_leaf_work_to_codex():
    prompt = _worker_system_prompt()

    assert "Codex/GPT-5.5" in prompt
    assert "delegate_task leaf workers are pinned" in prompt
    assert "Sonnet" in prompt
    assert "FABLE_CONTEXT_PACK" in prompt
    assert "COVERAGE is mandatory" in prompt
    assert "full_ingest" in prompt
    assert "mostly verbatim excerpts" in prompt


def test_fable_controller_disables_pre_worker(monkeypatch):
    calls = []

    def fake_worker(**kwargs):
        calls.append(kwargs)
        return "SHOULD_NOT_RUN"

    monkeypatch.setenv("HERMES_FABLE_CONTROLLER", "1")
    monkeypatch.setattr("agent.fable_tool_router._run_opus_tool_worker", fake_worker)
    agent = _agent()

    context = maybe_run_fable_tool_worker(
        agent,
        user_message="Lies die Datei /tmp/x.",
        messages=[{"role": "user", "content": "Lies die Datei /tmp/x."}],
        task_id="turn-controller",
    )

    assert context == ""
    assert calls == []


def test_extract_worker_request_block():
    text = (
        "Kurzer Gedanke.\n"
        "<WORKER_REQUEST>\n"
        "goal: read /tmp/x\n"
        "capability: file\n"
        "</WORKER_REQUEST>"
    )

    assert extract_worker_request(text) == "goal: read /tmp/x\ncapability: file"
    assert extract_worker_request("no request") == ""


def test_infer_worker_request_from_delegation_draft():
    draft = (
        "Mir sind in diesem Call keine Tools freigeschaltet, also ist das dein "
        "Auftrag an Hermes:\n\nDer Brief für Opus: Durchforste Session-Historie "
        "und Memory-Dateien."
    )

    request = infer_worker_request_from_delegation_draft(
        draft,
        [{"role": "user", "content": "Bitte finde Patterns in meinen Sessions."}],
    )

    assert "goal: Execute the Hermes worker mission" in request
    assert "Bitte finde Patterns" in request
    assert "Brief für Opus" in request
    assert "report_depth: evidence_pack" in request
    assert "COVERAGE" in request
    assert "verbatim excerpts" in request
    recovered = infer_worker_request_from_delegation_draft(
        "Status: FAILED - kein Worker-Dispatch möglich. Direkter LSP-Fallback "
        "wurde von der Permission-Schicht blockiert; nicht verifiziert.",
        [
            {
                "role": "user",
                "content": (
                    "Nutze deine WORKER_REQUEST-Controller-Policy: Lass "
                    "Hermes/Opus eine lokale Datei prüfen. report_depth: digest."
                ),
            }
        ],
    )
    assert "Hermes/Opus" in recovered
    assert "report_depth: evidence_pack" in recovered
    assert "kein Worker-Dispatch" not in recovered
    assert "Previous model response" not in recovered
    natural_recovered = infer_worker_request_from_delegation_draft(
        "Status: nicht prüfbar — Permission verweigert. Ich habe in dieser "
        "Session auch keinen „Hermes\"-Subagenten, den ich intern delegieren "
        "könnte.",
        [
            {
                "role": "user",
                "content": (
                    "Bitte lass Hermes intern prüfen, ob eine lokale Datei "
                    "existiert."
                ),
            }
        ],
    )
    assert "Bitte lass Hermes intern prüfen" in natural_recovered
    recovered_build = infer_worker_request_from_delegation_draft(
        "In dieser Session habe ich keine Bau-Werkzeuge — keinen Dateizugriff, "
        "keine Worker, die ich anstossen kann. Ich kann v6 von hier aus nicht "
        "selbst bauen oder delegieren.",
        [
            {
                "role": "user",
                "content": (
                    "Ja, lass mal loslegen. Ich will mal das Deck sehen. In "
                    "einem neuen Gewand unsere Brandings. Ich nehme an Opus "
                    "baut das. Schau dir das dann an und beurteile, wenn es "
                    "noch nicht dem entspricht, lass ihn weiterarbeiten."
                ),
            }
        ],
    )
    assert "lass mal loslegen" in recovered_build
    assert "goal: Execute the Hermes worker mission explicitly requested" in recovered_build
    assert infer_worker_request_from_delegation_draft(
        "Ich habe keinen Hermes-Subagenten und keinen Dateizugriff.",
        [
            {
                "role": "user",
                "content": (
                    "Fasse die bisherigen Live-Tests in drei kurzen "
                    "Bulletpoints zusammen, ohne neue Tools oder Worker."
                ),
            }
        ],
    ) == ""
    assert infer_worker_request_from_delegation_draft(
        "Hier ist eine normale Analyse ohne Delegation.",
        [{"role": "user", "content": "Analysiere kurz."}],
    ) == ""


def test_controller_worker_uses_worker_request(tmp_path, monkeypatch):
    captured = {}

    def fake_worker(
        agent,
        *,
        user_message,
        worker_request,
        messages,
        task_id,
        worker_model,
        max_iterations,
        ledger_dir=None,
    ):
        captured.update(
            {
                "user_message": user_message,
                "worker_request": worker_request,
                "task_id": task_id,
                "worker_model": worker_model,
                "max_iterations": max_iterations,
                "ledger_dir": ledger_dir,
            }
        )
        return "READ_OK"

    monkeypatch.setenv("HERMES_FABLE_CONTROLLER", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.fable_tool_router._run_opus_tool_worker", fake_worker)
    agent = _agent(session_id="parent-session-3")

    report = run_fable_controller_worker(
        agent,
        worker_request="goal: read /tmp/x\ncapability: file",
        messages=[{"role": "user", "content": "Please read it."}],
        task_id="turn-3",
        step=1,
        max_steps=3,
    )

    assert captured["user_message"] is None
    assert captured["worker_request"].startswith("goal: read")
    assert captured["task_id"] == "turn-3"
    assert captured["worker_model"] == "claude-opus-4-8"
    assert captured["max_iterations"] == 12
    assert captured["ledger_dir"] is not None
    assert "<WORKER_REPORT>" in report
    assert "step: 1/3" in report
    assert "READ_OK" in report

    run_dir = captured["ledger_dir"]
    metadata = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "complete"
    assert metadata["parent_session_id"] == "parent-session-3"
    assert metadata["task_id"] == "turn-3"
    assert metadata["step"] == 1
    assert (run_dir / "worker_request.md").read_text(encoding="utf-8").startswith("goal: read")
    assert "READ_OK" in (run_dir / "worker_report_raw.md").read_text(encoding="utf-8")
    assert "<WORKER_REPORT>" in (run_dir / "worker_report_context.md").read_text(encoding="utf-8")
    latest = tmp_path / "fable_runs" / "parent-session-3" / "latest_worker_report.md"
    assert latest.exists()
    assert "READ_OK" in latest.read_text(encoding="utf-8")


def test_controller_worker_direct_injects_full_ingest_file(tmp_path, monkeypatch):
    artifact = tmp_path / "review.md"
    artifact.write_text(
        "# Pricing draft\n\n"
        "Starter: CHF 129\n"
        "CTA: Start now\n",
        encoding="utf-8",
    )

    def fail_worker(*args, **kwargs):
        raise AssertionError("full_ingest direct-inject should not spawn Opus")

    monkeypatch.setenv("HERMES_FABLE_CONTROLLER", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.fable_tool_router._run_opus_tool_worker", fail_worker)
    agent = _agent()

    report = run_fable_controller_worker(
        agent,
        worker_request=(
            "goal: review the pricing draft\n"
            "report_depth: full_ingest\n"
            "report_spec: full local artifact for wording judgment\n"
            f"path: {artifact}\n"
        ),
        messages=[{"role": "user", "content": f"Bitte beurteile {artifact}."}],
        task_id="turn-direct-inject",
        step=1,
        max_steps=3,
    )

    assert "<WORKER_REPORT>" in report
    assert "direct-injected explicit local artifact" in report
    assert f"source: {artifact}:1-4" in report
    assert "Starter: CHF 129" in report
    assert "COVERAGE:" in report
    assert "HANDLES:" in report


def test_controller_worker_prompt_uses_curated_boundary_not_raw_transcript():
    prompt = _build_controller_worker_prompt(
        "goal: inspect current file\nreport_depth: evidence_pack",
        [
            {"role": "user", "content": "old unrelated private history"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "current user request"},
            {
                "role": "assistant",
                "content": "<WORKER_REQUEST>goal: inspect current file</WORKER_REQUEST>",
            },
        ],
    )

    assert "goal: inspect current file" in prompt
    assert "current user request" in prompt
    assert "old unrelated private history" not in prompt
    assert "curated context boundary" in prompt
    assert "STATUS, EVIDENCE, NUMBERS, COVERAGE, ANOMALIES, HANDLES" in prompt
    assert "verbatim excerpts" in prompt


def test_opus_worker_emits_visible_subagent_events_and_registry(tmp_path, monkeypatch):
    from tools.delegate_tool import list_active_subagents

    events = []
    active_during_run = []

    class FakeChild:
        def __init__(self, **kwargs):
            self.model = kwargs["model"]
            self.session_id = "child-session-1"
            self.tool_progress_callback = kwargs["tool_progress_callback"]
            self._session_init_model_config = {}
            self.session_prompt_tokens = 11
            self.session_completion_tokens = 22
            self.session_reasoning_tokens = 3
            self.session_estimated_cost_usd = 0.04
            self.closed = False

        def run_conversation(self, **kwargs):
            active_during_run.extend(
                r
                for r in list_active_subagents()
                if str(r.get("subagent_id", "")).startswith("fable-opus-")
            )
            self.tool_progress_callback(
                "tool.started",
                "read_file",
                "read /tmp/example",
                {"path": "/tmp/example"},
            )
            self.tool_progress_callback(
                "tool.completed",
                "read_file",
                None,
                None,
            )
            return {
                "final_response": "DONE",
                "completed": True,
                "interrupted": False,
                "api_calls": 1,
                "messages": [],
            }

        def close(self):
            self.closed = True

    def progress(event_type, name=None, preview=None, args=None, **kwargs):
        events.append((event_type, name, preview, args, kwargs))

    monkeypatch.setattr("run_agent.AIAgent", FakeChild)
    parent = _agent(
        session_id="parent-session-1",
        tool_progress_callback=progress,
    )

    report = _run_opus_tool_worker(
        parent,
        worker_request="goal: inspect a file\nreport_depth: digest",
        messages=[{"role": "user", "content": "Please inspect it."}],
        task_id="turn-visible",
        worker_model="claude-opus-4-8",
        max_iterations=2,
        ledger_dir=tmp_path,
    )

    assert report == "DONE"
    assert [event[0] for event in events] == [
        "subagent.start",
        "subagent.tool",
        "subagent.complete",
    ]
    start_kwargs = events[0][4]
    tool_kwargs = events[1][4]
    complete_kwargs = events[2][4]
    assert start_kwargs["subagent_id"].startswith("fable-opus-")
    assert start_kwargs["child_session_id"] == "child-session-1"
    assert start_kwargs["model"] == "claude-opus-4-8"
    assert start_kwargs["goal"] == "inspect a file"
    assert start_kwargs["depth"] == 0
    assert events[1][1] == "read_file"
    assert tool_kwargs["tool_count"] == 1
    assert complete_kwargs["status"] == "completed"
    assert complete_kwargs["input_tokens"] == 11
    assert complete_kwargs["output_tokens"] == 22
    assert active_during_run
    assert active_during_run[0]["child_session_id"] == "child-session-1"
    metadata = json.loads((tmp_path / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["status"] == "complete"
    assert metadata["child_session_id"] == "child-session-1"
    assert metadata["subagent_id"].startswith("fable-opus-")
    assert metadata["api_calls"] == 1
    assert "Fable requested this Hermes mission" in (
        tmp_path / "worker_prompt.md"
    ).read_text(encoding="utf-8")
    assert (tmp_path / "worker_report_raw.md").read_text(encoding="utf-8").strip() == "DONE"
    assert not [
        r
        for r in list_active_subagents()
        if str(r.get("subagent_id", "")).startswith("fable-opus-")
    ]


def test_opus_worker_emits_parent_status_updates_without_extra_tool_events(monkeypatch):
    events = []
    statuses = []

    class FakeChild:
        def __init__(self, **kwargs):
            self.session_id = "child-session-status"
            self.tool_progress_callback = kwargs["tool_progress_callback"]
            self._session_init_model_config = {}

        def run_conversation(self, **kwargs):
            self.tool_progress_callback(
                "tool.started",
                "search_files",
                "find deck files in Artefacts",
                {"pattern": "DECK"},
            )
            return {
                "final_response": "DONE",
                "api_calls": 1,
                "messages": [],
            }

    def progress(event_type, name=None, preview=None, args=None, **kwargs):
        events.append((event_type, name, preview, args, kwargs))

    def status(kind, text=None):
        statuses.append((kind, text))

    monkeypatch.setattr("run_agent.AIAgent", FakeChild)
    parent = _agent(
        session_id="parent-session-status",
        tool_progress_callback=progress,
        status_callback=status,
    )

    report = _run_opus_tool_worker(
        parent,
        worker_request="goal: build context pack\nreport_depth: digest",
        messages=[{"role": "user", "content": "Please build it."}],
        task_id="turn-status",
        worker_model="claude-opus-4-8",
        max_iterations=2,
    )

    assert report == "DONE"
    assert [event[0] for event in events] == [
        "subagent.start",
        "subagent.tool",
        "subagent.complete",
    ]
    assert statuses[0] == (
        "subagent",
        "Fable -> Opus worker started: build context pack",
    )
    assert statuses[1] == (
        "subagent",
        "Fable -> Opus tool 1: search_files - find deck files in Artefacts",
    )
    assert statuses[-1][0] == "subagent"
    assert statuses[-1][1].startswith("Fable -> Opus worker completed")


def test_opus_worker_status_updates_are_scoped_to_fabulous(monkeypatch):
    events = []
    statuses = []

    class FakeChild:
        def __init__(self, **kwargs):
            self.session_id = "child-session-other-profile"
            self.tool_progress_callback = kwargs["tool_progress_callback"]
            self._session_init_model_config = {}

        def run_conversation(self, **kwargs):
            self.tool_progress_callback(
                "tool.started",
                "terminal",
                "run harmless command",
                {"cmd": "true"},
            )
            return {
                "final_response": "DONE",
                "api_calls": 1,
                "messages": [],
            }

    def progress(event_type, name=None, preview=None, args=None, **kwargs):
        events.append((event_type, name, preview, args, kwargs))

    def status(kind, text=None):
        statuses.append((kind, text))

    monkeypatch.setattr("run_agent.AIAgent", FakeChild)
    parent = _agent(
        _profile_name="fabulator",
        session_id="parent-session-other-profile",
        tool_progress_callback=progress,
        status_callback=status,
    )

    report = _run_opus_tool_worker(
        parent,
        worker_request="goal: run check\nreport_depth: digest",
        messages=[{"role": "user", "content": "Please check it."}],
        task_id="turn-other-profile",
        worker_model="claude-opus-4-8",
        max_iterations=2,
    )

    assert report == "DONE"
    assert [event[0] for event in events] == [
        "subagent.start",
        "subagent.tool",
        "subagent.complete",
    ]
    assert statuses == []
