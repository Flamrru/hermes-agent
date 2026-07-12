# Fabulous Profile Runbook

## Purpose

`fabulous` is the Fable-first Hermes profile. Its job is to use Claude Fable as
the top-level model through the user's Claude subscription while preserving
Hermes tools, streaming, conversation continuity, and prompt caching. Fable is
very expensive and very strong; token efficiency is the main design constraint.

The intended shape:

- Fable understands the user, profile, SOUL, memory, and current conversation.
- Fable does strategy, judgment, synthesis, and final answers.
- Fable receives the normal Hermes tool surface through a restricted local MCP
  bridge and can execute tools directly.
- A single Claude CLI `stream-json` process stays alive per Hermes session.
- Follow-up turns are sent over stdin; the normal path does not use `--resume`.
- Opus and Codex remain available for explicit delegation and large missions.

## Persistent Claude CLI Transport

Process-per-turn Claude CLI `--resume` was fragile with Fable and MCP tools:
harmless follow-ups could produce policy-style false positives. Fabulous now
uses the Claude CLI live-stdio protocol instead:

1. Hermes starts Claude CLI with `--input-format stream-json` and
   `--output-format stream-json`.
2. The process and its Hermes MCP child remain alive for the session.
3. Hermes sends only each new turn over stdin.
4. MCP tool results return to the same Fable process and turn.
5. Policy refusals are treated as completed assistant turns, not provider
   failures, so Hermes does not duplicate the user request through retries.
6. If the process dies, the next retry starts fresh from Hermes' persisted
   history. It does not depend on the rejected `--resume` path.

Gateway and Desktop may rebuild their Python `AIAgent` wrapper between turns.
A profile-scoped live-session manager therefore owns the Claude runtime and MCP
proxy by stable Hermes session key, and rebinds the proxy to the current agent.
Idle entries close after two hours; the registry is capped at 64 sessions and
closes the oldest entry before admitting another. Gateway shutdown closes all
remaining live processes through `atexit`.

The MCP allowlist is still `mcp__hermes__*`; Claude Code native shell/file tools
remain disabled. Hermes remains the owner of tool execution, callbacks, status
events, and session persistence.

## Current Profile Config

Profile path:

```text
~/.hermes/profiles/fabulous
```

Expected config:

```text
model.default = claude-fable-5
HERMES_FABLE_TOOL_ROUTER = 1
HERMES_FABLE_TRANSACTIONAL_MCP = 1
HERMES_FABLE_RESUME = 0
HERMES_FABLE_LIVE_STDIO = 1
HERMES_FABLE_CONTROLLER = 0
HERMES_FABLE_CONTROLLER_MAX_STEPS = 3
HERMES_FABLE_TOOL_WORKER_MODEL = claude-opus-4-8
HERMES_FABLE_TOOL_WORKER_MAX_ITERATIONS = 12
delegation.provider = openai-codex
delegation.model = gpt-5.5
delegation.api_mode = codex_responses
delegation.max_spawn_depth = 2
delegation.orchestrator_enabled = true
```

`HERMES_FABLE_CONTROLLER_MAX_STEPS` is intentionally low. Fable tokens are the
scarce resource. The normal target is:

- Fable mission brief
- worker execution
- Fable final synthesis

If the task needs more than a couple of Fable-worker rounds, the mission was
probably cut too small or should become an async/background Hermes task.

`HERMES_FABLE_LIVE_STDIO` is profile-scoped and propagated across Desktop and
worker boundaries. It must not be enabled globally. `HERMES_FABLE_RESUME=0`
remains intentional: live stdin continuity replaces process-per-turn resume.

## Current Implementation Snapshot

As of 2026-07-13, `fabulous` uses this runtime shape:

1. The user talks to Fable (`claude-fable-5`) as the top-level profile model.
2. Hermes starts one persistent Claude CLI process for the Hermes session.
3. Fable calls real Hermes tools through the local MCP bridge.
4. Follow-up messages use the same process and send only the delta.
5. Fable can call `delegate_task` when a mission should go to a worker.
6. In this profile, normal `delegate_task` children are pinned by config to
   `openai-codex` / `gpt-5.5` / `codex_responses`.
7. Opus remains available for design work and as an explicit sub-orchestrator;
   the hidden Fable controller is currently disabled.

The older `WORKER_REQUEST` / `FABLE_CONTEXT_PACK` contract below remains a
supported mission pattern, not the mandatory transport for every tool call.

There is also a recovery path for fragile Fable turns: if Fable answers that it
has no tools, no workers, or no file access after the user gave a concrete
execution/build request, Hermes converts that failed handoff into an internal
`WORKER_REQUEST` instead of showing the user a "do this in Opus yourself"
message. This covers turns like "let's build/show the deck; Opus can build it"
where Fable may otherwise expose the hidden tool boundary.

The Opus worker is intentionally a sub-orchestrator, not just a leaf. It is
registered in the shared active-subagent registry and emits visible
`subagent.start`, `subagent.tool`, and `subagent.complete` events so the UI can
show that a real internal worker is running.

For the `fabulous` profile only, the Fable -> Opus internal worker also mirrors
a small set of parent-session `status.update` events through Hermes'
`status_callback`. The implementation is hard-gated to profile name
`fabulous` so sibling Fable profiles such as `fabulator` do not inherit this UI
behavior.

- worker start: `Fable -> Opus worker started: ...`
- each worker tool start: `Fable -> Opus tool N: <tool> - <preview>`
- worker completion: `Fable -> Opus worker completed ...`

These status events are UI/runtime metadata only. They do not add prompts,
assistant messages, or model calls, so they do not spend Fable, Opus, or Codex
tokens. They exist to make the internal Fable controller path feel closer to a
normal Hermes `delegate_task` run while keeping the routing private and scoped
to this profile path.

`delegation.max_spawn_depth = 2` means:

- depth 0: parent Fable turn
- depth 1: Opus COO worker, allowed to delegate
- depth 2: Codex/GPT-5.5 leaf workers, not allowed to delegate further

This is the intended one-layer-under-Opus design. Do not raise the depth unless
there is a concrete need; deeper trees cost more and are harder to inspect.

## Optional Mission Contract

When Fable needs execution, it should emit exactly one block:

```text
<WORKER_REQUEST>
goal: the concrete mission outcome
capability: file | code | web | browser | vision | message | design | general
budget: sync; simple | normal | complex; max cost/iterations if relevant
context: only mission-relevant user/profile/history facts Fable curates
constraints: limits, accounts, URLs, paths, safety notes, external-action authorization
success_criteria: mechanically checkable evidence the worker must satisfy
report_depth: digest | evidence_pack | full_ingest
report_spec: exact facts, artifacts, screenshots, decisions, risks needed back;
  for evidence_pack/full_ingest require fixed sections STATUS, EVIDENCE,
  NUMBERS, COVERAGE, ANOMALIES, HANDLES
</WORKER_REQUEST>
```

Important rules:

- Fable writes missions, not individual tool calls.
- Fable chooses `report_depth` per mission; it is not a profile default and
  Opus should not guess the decision depth.
- Batch known work into the first mission.
- Fable should not supervise tiny operational steps.
- Fable should curate context instead of dumping raw history to the worker.
- The triggering user message is passed to the worker verbatim.
- For judgment tasks, request verbatim source excerpts instead of Opus
  paraphrase.
- For artifact-review tasks, request full-ingest of the named artifact or named
  sections, not logs or scaffolding.

## Worker Report Contract

Worker reports are `FABLE_CONTEXT_PACK`s. They should be compact where the task
is operational, but generous with source substance where Fable is judging an
artifact.

The mode is declared by Fable in `report_depth`:

- `digest`: roughly 150-400 tokens. Use for status, verification, side-effect
  tasks, binary fact checks, and anything where the decision is already made.
- `evidence_pack`: roughly 800-2500 tokens, hard cap 3000. Default for judgment
  missions. Use verbatim excerpts with source handles; do not substitute
  worker prose for the material Fable needs to judge.
- `full_ingest`: up to about 8000 tokens, only when explicitly requested and
  only when the artifact itself is the object of Fable's judgment. Examples:
  pitch deck copy, pricing page, contract passage, final text, slide
  dramaturgy. If the named artifact exceeds the cap, Opus should pre-rank
  sections and ask Fable for a targeted follow-up instead of dumping raw files.

Fixed pack shape for `evidence_pack` and `full_ingest`:

```text
STATUS: done | partial | blocked | timeout, plus one sentence answering the mission
EVIDENCE: verbatim excerpts mapped to success criteria, each with a source handle
NUMBERS: exact numbers and tables, flat and unrounded
COVERAGE: relevant material found but not included, with scope/counts
ANOMALIES: max three unexpected but important observations
HANDLES: verified paths, URLs, screenshots, files, IDs for follow-up
```

`COVERAGE` is mandatory. Without it, an evidence pack silently becomes a bias
filter: Opus decides what matters and Fable cannot audit what was omitted. The
coverage block makes targeted upgrade requests cheap.

Never include process narrative such as "I searched X then read Y", raw logs,
full tool transcripts, repeated mission briefings, or code unless explicitly
requested. Exact numbers, errors, IDs, URLs, file paths, line numbers, slide
numbers, and quoted source text should be exact.

Upgrade rule:

- Fable may ask for one upgrade: `digest -> evidence_pack` or
  `evidence_pack -> full_ingest` on named sections.
- If a mission class repeatedly needs upgrades, the `report_spec` was too thin;
  fix the mission prompt rather than making Opus guess.

Decision rule:

- If the artifact itself is the object of Fable's judgment, Fable should receive
  the artifact or the named relevant sections.
- If the artifact is only input to execution, Fable should receive no artifact
  content, only `STATUS` and `HANDLES`.

Direct-inject note:

For pure review tasks on small explicit local text artifacts, Hermes now has a
direct-inject route: if Fable requests `report_depth: full_ingest` and names a
readable local file path, Hermes injects the artifact into a
`FABLE_CONTEXT_PACK` without an Opus roundtrip.

Direct-inject is deliberately narrow:

- max 3 explicit local files
- max 32k characters total
- text files only
- no directories, missing files, binary files, or obvious credential/key files
- no discovery, ranking, browser/web fetch, or semantic scan

If those conditions are not met, Hermes falls back to the Opus worker path.

## Roles

### Fable CEO

- user understanding
- strategy
- mission briefs
- final synthesis
- final user voice

Fable is expensive. Do not spend Fable tokens on operational supervision.

### Opus COO Worker

- default operational executor
- uses real Hermes tools
- delegates non-trivial or execution-heavy leaf work to Codex/GPT-5.5 via
  `delegate_task`
- returns executive reports
- does not speak to the user directly

### Codex / GPT-5.5 Muscle

Default leaf worker for `fabulous`. Opus should use Codex for broad,
mechanical, browser, code, UI, implementation, and verification work instead of
spending Opus tokens on raw execution.

Sonnet is intentionally not part of this profile's worker path. If a future
change reintroduces Sonnet, document why and make it explicit in profile config;
do not rely on model text in the task brief.

## Hermes-Native Constraint

Do not build a parallel scheduler or queue unless Hermes lacks the required
primitive. Prefer existing Hermes features:

- profiles
- session DB
- Claude CLI resume/fork behavior
- prompt caching
- `delegate_task`
- browser delegate
- background tasks
- cron
- kanban
- existing gateway/watchdog behavior

The current implementation is intentionally a small controller shim, not a
second agent runtime.

## Persistence And Cache

Internal `WORKER_REQUEST` and `WORKER_REPORT` messages are ephemeral in the
parent Fable transcript. They are not persisted as durable chat history. This
prevents long sessions from filling with operational noise and protects prompt
cache stability.

Implementation detail: Fable controller scaffolding is tagged with
`_fable_controller_synthetic`, which is registered in Hermes' ephemeral
scaffolding flags. That keeps the synthetic assistant `WORKER_REQUEST` and user
`WORKER_REPORT` out of durable parent history.

Durable state today:

- user message
- final Fable answer
- worker subagent sessions in `state.db`
- local file/tool side effects
- compact Fable worker run ledger under
  `~/.hermes/profiles/fabulous/fable_runs/<parent_session_id>/...`

The ledger is a crash-recovery belt, not chat history. Each controller worker
round writes:

- `metadata.json`
- `worker_request.md`
- `worker_prompt.md` when an Opus worker is spawned
- `worker_report_raw.md`
- `worker_report_context.md`

The parent-session directory also gets:

- `latest.json`
- `latest_worker_report.md`

If Dashboard/Gateway dies after a worker round produced a report but before
Fable receives it, recover by taking `latest_worker_report.md` and sending it
back into the same Fable session as a `RECOVERY / WORKER_REPORT` instruction.
Do not ask Fable to rebuild unless the ledger says the worker did not finish.

The ledger can be disabled with:

```text
HERMES_FABLE_RUN_LEDGER = 0
```

Cache expectation:

- Fable should keep a stable prefix because tool schemas are hidden and
  controller scaffolding is ephemeral.
- Opus worker sessions can benefit from their own provider/runtime cache.
- Codex leaf workers use the configured Codex route and have their own cache
  behavior; do not assume Fable cache statistics include Codex worker costs.
- Reports back to Fable must stay compact enough to preserve the Fable context
  budget.

Do not inject a large ledger into every Fable turn by default; that would poison
the cache. Use compact digests or on-demand lookup.

## Live Validation Already Run

Validated live through `fabulous`:

- Fable direct tool schemas suppressed
- Fable emitted worker mission
- Opus worker used real `read_file`
- Opus worker used real `write_file`
- Opus worker used real `terminal`
- multi-step Fable -> worker -> Fable -> worker -> Fable flow worked
- same-agent multi-turn history flow worked
- prompt cache hits appeared in logs for both Fable and Opus routes

Validated by unit tests:

```bash
.venv/bin/pytest -q tests/agent/test_fable_tool_router.py
```

Current expected result:

```text
13 passed
```

Observed in the 2026-07-08 live turn before this runbook update:

- Fable started a tool-less `claude-fable-5` turn.
- Fable controller suppressed direct tool schemas.
- Fable produced a worker mission.
- Hermes started an internal Opus worker session.
- The Opus worker used real tools (`read_file`, `skill_view`, `search_files`).
- No fatal runtime error was visible at that checkpoint.

Not yet a hard guarantee from that observed checkpoint:

- Whether that specific Opus worker chose to spawn a Codex leaf. The profile
  config pins leaf delegation to Codex/GPT-5.5 and the Opus system prompt tells
  it to use Codex for non-trivial leaf work, but trivial work may still be done
  directly by Opus.
- Whether every UI surface shows nested Opus -> Codex workers exactly like a
  normal top-level `delegate_task` tree. The internal Opus worker is registered
  in the shared subagent registry and now mirrors lightweight `status.update`
  progress to the parent session; its own `delegate_task` children should roll
  up through the normal path, but Desktop/TUI rendering should still be checked
  during a real multi-worker task.

Useful DB checks:

```bash
sqlite3 ~/.hermes/profiles/fabulous/state.db \
  "select id, source, model, parent_session_id, api_call_count, message_count, cache_read_tokens, cache_write_tokens, datetime(started_at,'unixepoch') from sessions order by started_at desc limit 10;"

sqlite3 ~/.hermes/profiles/fabulous/state.db \
  "select s.id, s.source, s.model, count(m.id), sum(case when m.role='tool' then 1 else 0 end), group_concat(distinct m.tool_name) from sessions s left join messages m on m.session_id=s.id group by s.id order by s.started_at desc limit 10;"
```

## Rollback

Fast rollback for `fabulous` only:

```bash
hermes --profile fabulous config set HERMES_FABLE_LIVE_STDIO 0
```

Direct Fable tool suppression is controlled separately:

```bash
hermes --profile fabulous config set HERMES_FABLE_TOOL_ROUTER 0
```

Existing non-Fable profiles and the default Opus profile should not depend on
this controller path.

## Operational Checks

Check profile config:

```bash
hermes --profile fabulous config check
```

Check whether a gateway is running:

```bash
hermes gateway list
```

After code changes, restart the relevant running Hermes process or gateway so
the Python module changes are loaded. Pure profile config changes apply to newly
constructed agents, but an already-running process can still hold old imported
code.

When checking a live `fabulous` turn, the most useful logs are:

```bash
tail -n 200 ~/.hermes/profiles/fabulous/logs/agent.log
tail -n 200 ~/.hermes/profiles/fabulous/logs/errors.log
```

Expected log signatures:

```text
Claude CLI live stdio process started pid=...
Claude CLI live stdio request: model=claude-fable-5 ... process_reused=False
Claude CLI live stdio request: model=claude-fable-5 ... process_reused=True
Claude CLI Hermes MCP tool_call: ... tool=...
Claude CLI live stdio response: ... cached_tokens=...
delegate_task ... model=gpt-5.5
```

The first turn normally writes the large stable prompt/tool prefix. Healthy
follow-ups should show `process_reused=True`, `delta_messages=1`, one unchanged
Claude session id, and high cache-read ratios. A Fable policy block may still
occur, but it must be returned as that turn's assistant response; the next turn
must reuse the same process instead of producing `Model provider failed`.

## Next Build Priorities

1. Keep max Fable-worker rounds low (`3` now; consider `2` if costs spike).
2. Keep reports adaptive but structured; never raw tool dumps by default.
3. Keep `fabulous` leaf delegation pinned to Codex/GPT-5.5 unless deliberately
   changed in profile config.
4. Verify one real complex task where Opus delegates to Codex and the nested
   worker is visible in the UI.
5. Add async/background mission handling only through Hermes-native primitives.
6. Consider targeted upstream delegation/dashboard fixes separately; they help
   normal Hermes async delegation but do not replace the Fabulous ledger because
   `agent/fable_tool_router.py` is a local controller path.
