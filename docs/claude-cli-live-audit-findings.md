# Claude CLI Live Audit Findings

Private Dio Hermes fork notes for follow-up fixes. Do not use this file as an
upstream PR checklist without re-auditing against the private branch.

## 2026-06-08 Claude CLI Tool-Simulation Recovery

Status: root cause found; second runtime fix implemented locally after direct
tool-surface repro. Gateway restart and multi-turn live smokes still pending.

Trigger:

- Telegram usage/skill turns on 2026-06-08 regressed after the visible
  tool-markup fixes. Hermes still launched Claude CLI with `tools=30`,
  `--mcp-config`, and `--allowedTools mcp__hermes__*`, but Claude emitted no
  structured `tool_use` blocks and instead produced visible text such as
  `<system>Tool ran without output.</system>` hundreds of times.
- The bad turn burned roughly 30K completion tokens for only a short visible
  answer. Hermes logged `tool_turns=0`, proving this was not a real Hermes MCP
  execution path.
- Earlier false answers claiming "only LSP / no terminal" came from Claude
  Code self-model contamination, not from the Hermes tool catalog. The runtime
  logs for those turns still showed `tools=30`.

Plan:

1. Stop treating visible Claude-Code-style tool text as recoverable execution.
   Real work must come through structured MCP `tool_use` blocks.
2. Treat visible `<system>Tool ran without output.</system>`, repeated
   no-output system markers, and false "only LSP / no terminal" tool-denial
   claims as Claude CLI transcript poison. Strip them from visible output,
   mark the CLI session stale, and avoid saving/resuming that binding.
3. Narrow or remove broad visible-text-to-tool-call salvage so normal Hermes
   behavior stays native: Claude must call Hermes MCP tools, not simulate tool
   output in assistant text.
4. Add regression tests that prove the poison text is not streamed/finalized as
   a successful answer and that clean structured MCP tool calls still pass.
5. Restart Gateway only after local tests pass, then run several natural
   Telegram-shaped turns that include skill loading, terminal/file/search,
   `/new` resume behavior, and a human-style usage/debug request. Evidence must
   show real `tool_turns > 0` where tools are expected and normal
   `mode=resume`/`delta_messages=1` on follow-ups.

Progress:

- 2026-06-08 06:xx: Reproduced from logs/state DB/Claude JSONL. Root issue is
  visible Claude CLI tool simulation, not missing Hermes MCP registration.
- 2026-06-08 06:xx: Removed broad visible-text-to-`tool_calls` salvage. Main
  Hermes turns now suppress visible tool-simulation text, drop the poisoned CLI
  binding, and retry once fresh. Repeated poison raises instead of saving a bad
  session. Tool-less auxiliary calls still strip visible tool text without MCP
  args or execution.
- 2026-06-08 06:xx: `tests/agent/test_claude_cli_runtime.py -q` passed
  (`57 passed`). Live Gateway smokes still need to validate the running
  service process.
- 2026-06-08 06:40: First post-restart smoke proved the guard works but also
  exposed the underlying prompt issue: Claude Code 2.1.168 repeatedly emitted
  malformed XML `<invoke name="bash">` / `<invoke name="hermes - Bash (MCP)">`
  text with `stop_reason=tool_use` instead of structured MCP `tool_use`.
  Runtime contract bumped to `system-prompt-v5-native-mcp-tools-opus-1m`; the
  Claude CLI system-prompt layer now lists exact `mcp__hermes__...` tool names
  and explicitly rejects `bash`, `terminal`, `hermes - Bash`, XML invoke blocks,
  Markdown tool fences, JSON snippets, and shell-code fences as execution.
- 2026-06-08 06:44: A follow-up internal smoke reused an older synthetic
  session that already contained visible Bash-fence tool simulation. The guard
  was extended to treat shell-code fences plus tool self-comments such as "nur
  Text statt echte Tool-Calls" or "Hermes MCP Tools" as poison too, so old
  smoke/user transcripts do not keep teaching Claude the fake format. Runtime
  tests: `61 passed`.
- 2026-06-08 07:xx: Direct Claude CLI 2.1.168 repro isolated the actual flag
  regression. With Hermes MCP enabled and the old command shape
  `--tools "" --disable-slash-commands --mcp-config ... --allowedTools
  mcp__hermes__*`, Claude produced **zero** structured MCP `tool_use` events
  and wrote visible fake tool text (`mcp__hermes__write_file`,
  `function_results:`); the marker file was not created. The same prompt with
  `--tools ""` removed produced real structured calls:
  `mcp__hermes__write_file`, `mcp__hermes__read_file`, and
  `mcp__hermes__search_files`, and the marker existed. Intermediate runtime
  fix: tool-enabled Claude CLI calls omitted `--tools` and relied on
  `--strict-mcp-config` + `--allowedTools mcp__hermes__*`; tool-less auxiliary
  calls still passed `--tools ""`. This restored MCP but exposed native Bash,
  so it was superseded by the `--tools ToolSearch` v7 fix below.
- 2026-06-08 07:xx: Second direct Claude CLI 2.1.168 tool-surface repro tested
  four flag shapes. `--tools ToolSearch`, `--tools ToolSearch,LSP`,
  `--disallowedTools Bash`, and a broader native-tool disallow list all
  preserved structured Hermes MCP calls. The smallest parity-preserving choice
  is `--tools ToolSearch`: Claude can inspect the MCP surface, but native
  Bash/Read/Write/Edit/browser tools are not exposed. Runtime fix: tool-enabled
  Claude CLI MCP calls now pass `--tools ToolSearch`, plus `--mcp-config`,
  `--strict-mcp-config`, and `--allowedTools mcp__hermes__*`. Tool-less
  auxiliary calls still pass `--tools ""`. Runtime contract bumped to
  `system-prompt-v7-mcp-toolsearch-opus-1m`.
- 2026-06-08 07:05-07:12: Gateway restarted and live synthetic Telegram
  smokes passed through the running Gateway/Claude-CLI/Hermes-MCP pipeline.
  Markers: `HERMES_V7_CLEAN_01`, `HERMES_V7_FOLLOWUP_02`,
  `HERMES_V7_NEW_03`, `HERMES_V7_RESUME_AFTER_NEW_04`,
  `HERMES_V7_SKILL_05`, `HERMES_V7_BROWSER_06`,
  `HERMES_V7_SESSION_SEARCH_07`, `HERMES_V7_FINAL_RESUME_08`.
  Covered file write/read/search, follow-up resume, `/new` approval/reset,
  post-reset resume, `skills_list`/`skill_view`, `browser_navigate`,
  `session_search`, title auxiliary, and background skill review scheduling.
  Healthy log shape: normal follow-ups used `mode=resume` and
  `delta_messages=1` with `context_changed=False` / `prefix_changed=False`.
  Claude JSONL for the long test session contained only `ToolSearch` and
  `mcp__hermes__...` structured tool calls, with no native bad tools, no
  visible `<invoke>`/`function_results` artifacts, and no compact events.
  Final health sample: `status=healthy`, cache share 89.5%. Background skill
  review triggered after the tool counter threshold and completed with no
  actions.

## 2026-06-07 Visible Tool-Markup Regression

Source logs:

- `/Users/dio/.hermes/logs/agent.log`
- `/Users/dio/.claude/projects/-Users-dio-clawd/*.jsonl`

Finding:

- Claude CLI 2.1.168 can still make real Hermes MCP tool calls. A healthy
  routed session (`832615d9-ce0b-4ef1-8d76-3084374e2ea6`) produced structured
  `tool_use` entries such as `mcp__hermes__terminal` and
  `mcp__hermes__skill_manage`.
- The broken turns were not missing MCP globally. They contained visible
  assistant text that imitated tools instead of calling them:
  `<invoke name="hermes:terminal">...`,
  `<invoke name="terminal">...`, `<invoke name="mcp__hermes__...">...`,
  Markdown `tool` fences, and visible shell-code fences followed by text like
  `Lass mich das ausführen`.
- Claude CLI then injected an internal meta user message:
  `Your tool call was malformed and could not be parsed. Please retry.`
- Because those assistant-visible artifacts can be replayed on a later fresh
  Claude CLI session, they poison the model toward writing fake tool syntax
  instead of using the live MCP bridge.

Fix landed:

- Keep the Hermes-native architecture unchanged: `--system-prompt`, Claude Code
  slash commands disabled, Hermes MCP bridge enabled. For MCP-enabled turns,
  never use `--tools ""`; with Claude Code 2.1.168 use `--tools ToolSearch`
  plus the MCP allowlist so actual execution stays in Hermes MCP.
- Extend Claude CLI text-artifact hygiene so visible `mcp__hermes__` XML,
  naked `<invoke name="terminal">` XML, Markdown tool fences, and
  malformed-tool meta messages are stripped from assistant history, live
  stream, and final text.
- Superseded by the 2026-06-08 recovery: an initial fix converted legacy
  visible tool markup into normal Hermes `tool_calls` when the tool name was
  enabled. That proved too permissive because it let poisoned Claude Code
  self-simulation survive as a seemingly valid turn. The runtime now requires
  structured MCP `tool_use` events and retries fresh on visible tool
  simulation instead of executing visible text.
- Treat Claude JSONL sessions containing those artifacts as stale, so Gateway
  starts a clean CLI session instead of resuming poisoned context.
- Add a soft execution contract to the Claude CLI system prompt: visible shell
  commands/code/XML/JSON are not tool execution, and filesystem/shell/browser
  work may only be claimed after a real Hermes tool result.
- Structured JSONL `tool_use` events named `mcp__hermes__...` remain valid and
  are still shadow-persisted/audited as real Hermes MCP tool calls.
- Tool-less auxiliary calls such as title generation strip visible tool text
  but never execute it.

## 2026-05-31 Audit

Source logs:

- `/Users/dio/.hermes/logs/agent.log`
- `/Users/dio/.hermes/logs/gateway.log`
- `/Users/dio/.hermes/sessions/request_dump_20260530_121536_f55d840b_*`

Observed good state:

- Main Telegram Claude CLI turns are mostly `mode=resume` with
  `delta_messages=1`.
- Claude CLI main turns use Hermes MCP tools (`tools=29`, `tool_defs=29`).
- Auxiliary/title-generation calls are tool-less (`tools=0`, `tool_defs=0`).
- Title generation uses Haiku via Claude CLI.
- Vision/image turns use `cli_images=1` or `cli_images=4`; prompt text stays
  small, no raw data-URL prompt bloat observed in the audited lines.
- Prompt caching is active and strong: 2026-05-30 production-ish runtime logs
  showed roughly 21.7M cached tokens vs 1.3M cache-write tokens and 273k
  completion tokens across parsed responses.

Fixes landed on 2026-05-31:

- Claude CLI stdout streaming parity:
  - `ClaudeCliRuntime` now tails Claude CLI `stream-json` stdout while the
    process is still running instead of waiting for process exit.
  - Visible assistant text is emitted as incremental deltas into Hermes'
    `stream_delta_callback`.
  - Repeated Claude CLI partial-message snapshots are de-duplicated by keeping
    the last full assistant text and emitting only the new suffix.
  - Tool-use snapshots emit a stream segment boundary (`None`) so Telegram can
    place assistant text, Hermes MCP progress, and later text in separate
    ordered segments.
  - Final stdout parsing no longer replays stream callbacks when live stdout was
    already consumed, preventing duplicate streamed/final text.
  - Reasoning/thinking remains filtered by the normal Hermes stream path; this
    change is for visible intent/status text only.
- Gateway self-smoke:
  - `hermes gateway smoke` can inject a Telegram-shaped turn into the running
    gateway and can optionally `--deliver-response` through the live platform
    adapter.
  - Delivery failures now fail the smoke (`missing_adapter` / `delivery_failed`)
    instead of silently succeeding.
  - Telegram topic targets now default to the same `SessionSource` shape as the
    live adapter: negative chat IDs with a thread are `chat_type=forum`, while
    positive DM-topic targets stay `chat_type=dm`.
  - For self-tests without a real sender identity, use `--internal`. For a
    Telegram-shaped group/topic user turn, pass a real approved `--user-id`.
  - The 2026-05-31 real Telegram delivery smoke used chat
    `-1003728516880`, thread `82`, session `20260531_224402_6deb0a3b`, and
    returned `HERMES_TELEGRAM_DELIVERY_AUDIT_03 OK`.
  - The 2026-05-31 streaming smoke used chat `-1003728516880`, thread `82`,
    session `20260531_233903_9ededa67`, and returned
    `HERMES_CLI_STREAMING_SMOKE_01 OK`. Logs showed Hermes MCP tool calls
    (`terminal`, `write_file`, `read_file`) and normal final-send suppression
    because the final answer was already delivered by streaming:
    `streamed=True`, `content_delivered=True`.
- Gateway streaming config:
  - `/Users/dio/.hermes/config.yaml` was changed to:
    `streaming.enabled: true`, `streaming.transport: auto`.
  - Gateway still needs a restart before this config and the live-stdout code
    affect the long-running service process.

Open findings to fix or decide:

1. `thinking` / `redacted_thinking` 400s recur.
   - Seen 2026-05-30 17:29:47 in background review.
   - Seen 2026-05-31 11:25:04 in a main Telegram turn.
   - Error: latest assistant message contains thinking/redacted_thinking blocks
     that were modified during replay/reconstruction.
   - Likely fix area: sanitize or preserve Anthropic thinking blocks before
     sending reconstructed history through Claude CLI.

2. Hard Claude CLI subprocess timeout still kills very long active runs.
   - Seen 2026-05-30 20:32:06.
   - The call had MCP activity shortly before the timeout, then hit
     `timed out after 900.0 seconds`.
   - The earlier 300s stale watchdog was fixed to keep waiting while the CLI
     process is alive; the separate 900s subprocess timeout remains a limit.
   - Need decide whether to extend, make inactivity-based, or surface a better
     user-facing status before it kills the call.

3. Long-running Telegram progress visibility: fixed for visible Claude CLI
   stdout deltas on 2026-05-31, with one natural limitation.
   - Gateway has heartbeat support (`Working -- N min`) controlled by
     `long_running_notifications` and `HERMES_AGENT_NOTIFY_INTERVAL`.
   - Claude CLI MCP bridge forwards tool.started/tool.completed.
   - Claude CLI visible text deltas now stream into the same Gateway stream
     consumer, so user-facing "I am checking..." style intent/status text can
     appear during long calls.
   - This does not expose hidden reasoning, and it cannot invent status text if
     the model remains silent between tool calls.

4. Provider overload is real but external.
   - Seen 2026-05-30 15:14:17: Claude CLI returned Anthropic 529 overloaded.
   - Not a Hermes routing bug, but Hermes could retry/fallback more gracefully
     if desired.

5. Missing optional/runtime deps show up in logs.
   - `No module named 'ruamel'` when saving config.
   - `No module named 'psutil'` during browser cleanup.
   - Not the main chat failure cause, but should be fixed to reduce noise and
     avoid cleanup gaps.

6. Message alternation repairs are frequent.
   - Many `Repaired 1 message-alternation violations before request` lines.
   - They are currently informational and usually recover, but they correlate
     with queued/follow-up runs and may be related to the thinking-block replay
     failure.

7. Current live run on 2026-05-31 around 11:25 was very long.
   - Gateway PID: 58649.
   - Claude PID observed: 54902 with MCP child 54936.
   - MCP tool activity continued at least through 11:32:59.
   - Do not kill automatically just because wall time is high; inspect
     activity/heartbeat behavior first.

8. Live tool progress exists, but Telegram likely hides ongoing activity.
   - The Claude CLI bridge wrote `tool.started`, `tool.completed`, and
     repeated `tool.activity` events into
     `/var/folders/.../hermes-claude-cli-i3o6v6ol/tool-progress.jsonl`.
   - Gateway `progress_callback` currently only renders `tool.started`; it
     explicitly ignores `tool.activity`, `tool.completed`, and reasoning events.
   - This means long terminal calls can look silent after the first bubble even
     while Hermes receives liveness updates every 10 seconds.
   - Candidate fix area: render throttled `tool.activity` updates into the
     editable Telegram progress bubble, or include the latest `tool.activity`
     description in the heartbeat.

9. Live run launched broad searches and package installs through Hermes tools.
   - Example long terminal call: recursive `grep -rli` across `/Users/dio/clawd`
     and `/Users/dio/.hermes`, with a 120 second timeout.
   - Example install: `pip3 install ocrmac -q ...` from the Hermes workspace.
   - These explain some long visible waits. They are real Claude-requested tool
     work, not a Gateway process hang.
   - Candidate policy/fix area: add clearer visible progress for long terminal
     tools and consider whether package installs should require stronger
     visibility or confirmation in Telegram.

10. The long Telegram run did complete; Gateway was not stuck.
   - 2026-05-31 11:25 turn completed at 11:39:11 after 830.1s and sent a short
     response.
   - A follow-up around 11:40 completed at 11:50:02 after 555.4s.
   - Later turns completed in 40.5s, 227.2s, 157.8s, and 40.1s.
   - At 13:01 only Gateway and Dashboard were still running; no active
     Claude CLI process remained.

11. Hardline safety blocked Claude Code project memory writes.
   - 2026-05-31 11:56:38 blocked `mv /tmp/feedback_vision_tokens.md` into
     `/Users/dio/.claude/projects/-Users-dio-Clawd/memory/...`.
   - 2026-05-31 11:56:44 blocked redirection into the same Claude project
     memory path.
   - This is likely from the terminal-path hardening. It protects Claude Code
     project state, but it may also prevent the routed agent from persisting
     feedback/memory there.
   - Candidate decision: either keep this hard block and accept that CLI-side
     Claude project memory is not writable through Hermes, or add a narrow,
     explicit allow path if Hermes is expected to write those memory files.

12. CLI route visibility differs from native/API streaming. Fixed 2026-05-31.
   - Claude CLI is launched with `--output-format stream-json` and
     `--include-partial-messages`.
   - Before the fix, `ClaudeCliRuntime._run_subprocess` waited with
     `communicate()` and `_parse_cli_output()` ran only after process exit.
   - The fix adds live stdout reading, incremental visible-text de-duplication,
     and stream segment boundaries on CLI tool-use events.
   - The live signal during long runs is now both visible assistant text
     emitted by Claude CLI and Hermes MCP tool progress.
   - Native/API path can stream token deltas when top-level
     `streaming.enabled` or a per-platform streaming override enables it, and
     it can show interim assistant messages before tool calls.

13. Gateway config explains part of the "silent" feeling. Fixed 2026-05-31.
   - `/Users/dio/.hermes/config.yaml` has `display.streaming: true`, but
     Gateway intentionally ignores global `display.streaming` for token
     streaming.
   - Gateway follows top-level `streaming.enabled` unless
     `display.platforms.<platform>.streaming` overrides it.
   - Top-level `streaming.enabled` is now set to `true` with
     `transport: auto`.
   - `display.interim_assistant_messages: true` is enabled, but the Claude CLI
     route only surfaces interim assistant text live after the service has been
     restarted onto the live-stdout code.

14. Memory-full is native bounded-memory behavior, not a routing failure.
   - Active default memory files are already near/over the configured limits:
     `MEMORY.md` ~2237 bytes vs `memory_char_limit: 2200`, `USER.md` ~2027
     bytes vs `user_char_limit: 1375`.
   - The memory tool rejects writes that exceed the limit and returns
     `current_entries` so the model can replace/remove/consolidate.
   - Native Hermes does not silently evict old memory because that risks
     losing user-owned facts; curation has to be explicit.

15. Memory-review prompt lacked full-memory recovery guidance.
   - Background review said to save with the memory tool, but did not tell the
     reviewer what to do when `add` fails because memory is full.
   - Candidate fix: prompt the reviewer to consolidate by replacing long or
     overlapping entries and removing obsolete task-state entries before retrying.

16. Native Hermes session recall was missing from the Claude CLI MCP bridge.
   - `session_search` is part of the native Hermes recall layer and is enabled
     in the default CLI/Telegram tool surface.
   - The Claude CLI bridge treated it as agent-loop-only and filtered it out,
     so routed Claude turns could not use native session recall even though the
     system prompt told Hermes to use `session_search` for past conversations.
   - Fix area: bridge `session_search` in `mcp_tools_serve.py` the same way the
     bridge already special-cases `memory`, passing the Hermes session id as
     `current_session_id`.

17. `clarify` was exposed to Claude CLI but cannot work from the stateless MCP
    process.
   - Native Hermes handles `clarify` inside the parent `AIAgent` with a
     Gateway callback that sends buttons/text prompts to the user and blocks
     until a response arrives.
   - The Claude CLI MCP bridge runs in a separate process and only had the
     registry fallback, which calls `clarify_tool(..., callback=None)` and
     returns "Clarify tool is not available in this execution context."
   - Fix area: hide `clarify` from the Claude CLI MCP tool list until there is
     a real Gateway/parent-agent IPC callback. This is less native than full
     structured clarify, but avoids advertising a broken tool.

18. Tool Search bridge scope did not carry native toolset restrictions into the
    Claude CLI MCP process.
   - Native Hermes scopes `tool_search` / `tool_call` against the current
     agent's `enabled_toolsets` / `disabled_toolsets` before allowing deferred
     tools.
   - The Claude CLI MCP bridge only carried visible tool names. If Tool Search
     activates in a restricted session, the MCP-side `model_tools` fallback
     could rebuild the catalog without the parent session's toolset scope.
   - Fix area: pass `HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLSETS` and
     `HERMES_CLAUDE_CLI_MCP_DISABLED_TOOLSETS` from `ClaudeCliRuntime` and use
     them when listing/dispatching MCP tools.

19. Claude CLI internal tool transcripts are not native Hermes conversation
    messages.
   - Claude Code writes internal `mcp__hermes__...` `tool_use` and
     `tool_result` turns into its own `~/.claude/projects/*.jsonl`.
   - The parent Hermes conversation usually receives only the final assistant
     response plus progress events, not the assistant tool-call messages and
     tool-result messages that the native API loop appends to Hermes history.
   - Consequences: native `session_search` over Hermes `state.db` can recall
     the final answer, but may miss exact intermediate tool outputs unless the
     model summarized them; Hermes' context compressor and turn-level tool
     guardrails also cannot reason over those internal tool-result messages the
     same way they do in native API mode.
   - Candidate fix area: ingest a sanitized summary of Claude CLI JSONL tool
     events into Hermes session metadata/history, or rework routing so Hermes
     owns the tool loop instead of Claude CLI. This is a larger design change.

20. Shadow transcript parity layer implemented for Claude CLI MCP internals.
   - Claude CLI `stream-json` output is parsed for `mcp__hermes__...`
     `tool_use` and `tool_result` blocks.
   - These events are persisted as observed Hermes `assistant(tool_calls)` and
     `tool` rows with `platform_message_id` prefixed by `claude-cli:`.
   - Replay builders skip those shadow rows, so Claude CLI resume still owns
     its internal transcript and Hermes does not feed duplicate tool results
     back into the next prompt.
   - This makes intermediate tool calls/results searchable/auditable in
     `state.db` while keeping runtime behavior close to native Hermes.

21. Parent-agent tool proxy implemented for Claude CLI MCP calls.
   - Claude CLI still owns the model session, `--resume`, and prompt caching,
     so token/cache behavior stays in the CLI runtime.
   - The MCP server can now forward tool calls over a token-protected loopback
     proxy to the live Hermes `AIAgent`; the parent executes the tool via the
     native tool executor.
   - This restores parent-side callbacks, approvals, guardrails, checkpoints,
     `todo`, `clarify`, `delegate_task`, memory-manager tools, and tool
     progress visibility without sending Hermes tool history back as prompt
     context.
   - `HERMES_CLAUDE_CLI_PARENT_TOOL_PROXY=0` disables the proxy and falls back
     to the older stateless MCP bridge.

22. Background self-improvement observability was too weak.
   - Prior audits could prove visible successful action summaries and failures,
     but could not prove a review was scheduled, started, or completed with no
     actions. That made "recursive learning did not run" and "it ran and found
     nothing" look the same in logs.
   - The conversation loop now logs `Background review scheduled` with memory
     and skill trigger booleans before spawning the fork.
   - The review worker now logs start, completion with actions, completion with
     no actions, and failure, including the review gateway session key.
   - This intentionally does not change memory/skill behavior; it only makes the
     native Hermes self-improvement layer auditable under Claude CLI routing.

23. Skill-review cadence could be lost across Gateway fresh-agent rebuilds.
   - Native cached agents keep `_iters_since_skill` in memory. Gateway cache
     misses, restarts, and config-signature rebuilds create a fresh `AIAgent`,
     so the skill-review counter could reset to zero every turn.
   - This explains the observed "more than enough chats happened, but no skill
     curation fired" symptom: the native trigger was present, but the counter
     state was not durable enough under Claude CLI/Gateway routing.
   - This matters more under Claude CLI because Hermes tool calls are
     shadow-persisted as observed `claude-cli:*` rows and intentionally excluded
     from prompt replay. Counting only replay history misses those tool rows.
   - The conversation loop now hydrates the skill-review counter from `state.db`
     tool-call rows, with a durable per-session cursor written when a skill
     review is scheduled. This keeps the native `skills.creation_nudge_interval`
     trigger reachable without replaying shadow tool rows into Claude CLI.
   - Follow-up fix: warm cached Claude CLI agents now also count internal Hermes
     MCP tool-call events from the current turn before checking the skill
     trigger. If `skill_manage` ran in the foreground, the counter resets just
     like native Hermes.
   - Live status 2026-06-01: GREEN for Gateway runtime. Logs showed a real
     post-patch skill review scheduled and started; the review used
     `skill_manage` and patched a local skill. The only follow-up bug was that
     the completion summary initially missed Claude CLI internal tool results;
     item 25 covers that fix.

24. Direct Memory-full recovery was too easy for the model to abandon.
   - Live E2E showed the memory tool correctly rejected an over-limit add and
     returned `current_entries`, but the foreground model chose "keep it
     session-local" instead of consolidating existing entries and retrying.
   - The memory tool schema and over-limit response now make the recovery path
     explicit: use `current_entries`, replace long/overlapping entries or
     remove obsolete task-state entries, then retry the add only if the fact is
     durable.
   - Background memory/combined review prompts carry the same recovery rule.
   - Live status 2026-06-01: GREEN for Gateway runtime. A natural durable
     preference turn hit the full-memory path, consolidated existing entries,
     retried, and wrote the shorter durable memory entry.

25. Background review action summaries missed Claude CLI internal tool results.
   - Live skill review did patch a skill, but the parent log said
     `completed with no actions` because Claude CLI internal MCP tool results
     are attached as `_claude_cli_internal_tool_events`, not as native
     `role=tool` messages.
   - `summarize_background_review_actions` now scans those internal tool-result
     events and recognizes `patched` skill-manager messages, so future review
     completions can report actual memory/skill actions.
   - Unit status: covered by a focused background-review test. Live status is
     YELLOW only for the summary line until the next real action-producing
     background review runs after this fix.

26. Curator auth depended on process context.
   - Direct `hermes curator run --sync --dry-run` from the Codex/shell process
     still fails Claude CLI auth with `Not logged in`.
   - Isolated reproduction: `cd /Users/dio/clawd && claude -p ...` from this
     Codex shell also returns `Not logged in`, so the failure is below Hermes
     and specific to this process/auth context.
   - The curator now applies configured `terminal.cwd` before constructing its
     review agent, matching Gateway's workspace rule.
   - Gateway-context dry-run on 2026-06-01 succeeded and produced
     `/Users/dio/.hermes/logs/curator/20260601-090055/REPORT.md`. It made no
     mutations because only one agent-created umbrella skill was eligible.
   - Status: GREEN for Gateway/LaunchAgent runtime. Direct manual shell runs
     from this Codex context are an operational auth limitation, not a Hermes
     runtime parity blocker.

27. Live parity matrix after Memory/Skill/Curator fixes.
   - Gateway was restarted on 2026-06-01 and synthetic Gateway-smoke turns were
     injected through the running Gateway process, not through direct local
     agent calls.
   - Fresh/tool test `E2E_PARITY_01_FRESH_TOOLS`: new Telegram-shaped session,
     `mode=fresh`, `cwd=/Users/dio/clawd`, Hermes `write_file` and
     `search_files` completed.
   - Resume/context test `E2E_PARITY_02_RESUME_CONTEXT`: same session,
     `mode=resume`, `delta_messages=1`, `context_changed=False`, Hermes tools
     completed.
   - Memory recall test `E2E_PARITY_03_MEMORY_RECALL`: fresh chat recalled
     `Ampel-Audit → Findings → Evidenz → Tests → Fazit` from Hermes memory.
   - Memory-full recovery test `E2E_PARITY_04_MEMORY_RECOVERY`: fresh chat hit
     the full-memory path, saw add/replace failures, then completed a memory
     write by consolidating `Ampel-Audit` and `Kantencheck` into one compact
     USER entry.
   - Skill cadence tests `E2E_PARITY_05_SKILL_LOOP` and
     `E2E_PARITY_06_SKILL_TRIGGER`: warm Claude CLI internal tool calls counted
     up to `counter=15`; background review scheduled and started with
     `review_skills=True`. It correctly rejected synthetic E2E marker content
     as a non-durable session artifact and made no skill change.
   - Skill write test `E2E_PARITY_07_SKILL_CORRECTION`: a real durable user
     correction patched `~/.hermes/skills/devops/hermes-claude-cli-health/SKILL.md`
     through Hermes `skill_manage`.
   - Curator tests `E2E_PARITY_08_CURATOR_GATEWAY` and
     `E2E_PARITY_09_CURATOR_GATEWAY_SAFE`: Gateway-context dry-runs exited 0
     and produced reports, latest
     `/Users/dio/.hermes/logs/curator/20260601-091931/`.
   - A transient `Not logged in` report at
     `/Users/dio/.hermes/logs/curator/20260601-091615/` was caused by the test
     harness using shell backticks inside a double-quoted smoke prompt, which
     executed `hermes curator run --sync --dry-run` in the Codex/shell context
     before the Gateway smoke was injected. The safe no-backtick Gateway smoke
     immediately afterward passed.
   - Memory post-recovery recall `E2E_PARITY_10_KANTENCHECK_RECALL`: fresh chat
     recalled `Kantencheck → Risiko → Evidenz → nächster Fix`.

## 2026-06-04 Claude CLI Compaction Audit

28. Claude Code CLI auto-compacted routed sessions before Hermes did.
   - Symptom: Telegram showed a raw compact-summary style chunk containing
     sections such as `Problem Solving` and `All user messages`.
   - Source was Claude Code CLI internal auto-compaction, not Hermes native
     context compression.
   - Main affected live Claude CLI sessions:
     - `93516a34-492a-4cea-abe1-a14145dc277d`
       (`~/.claude/projects/-Users-dio-Clawd/93516a34-492a-4cea-abe1-a14145dc277d.jsonl`)
       received a compact handoff at `2026-06-04T19:43:44Z`
       (`2026-06-04 21:43:44` Europe/Zurich), line 317.
     - `6e203be5-de94-48e3-8322-4a71bc7b15a9`
       (`~/.claude/projects/-Users-dio-Clawd/6e203be5-de94-48e3-8322-4a71bc7b15a9.jsonl`)
       received a compact handoff at `2026-06-04T19:44:47Z`
       (`2026-06-04 21:44:47` Europe/Zurich), line 260.
   - Claude Code marked those injected handoff messages with
     `isCompactSummary: true` and `isVisibleInTranscriptOnly: true`; the text
     begins `This session is being continued from a previous conversation that
     ran out of context...`.
   - The associated sidechain files were:
     - `.../93516a34-492a-4cea-abe1-a14145dc277d/subagents/agent-acompact-34d9b9fec6e5a31b.jsonl`
     - `.../6e203be5-de94-48e3-8322-4a71bc7b15a9/subagents/agent-acompact-a6ca06e474f7f3c6.jsonl`
   - Hermes bindings did not rotate after the CLI compact:
     - `8b5958e6ac91bba8e0be1c8e -> 93516a34-492a-4cea-abe1-a14145dc277d`
     - `040d3ea152e49bef40a6cf37 -> 6e203be5-de94-48e3-8322-4a71bc7b15a9`
   - Hermes logs showed continued `mode=resume` against those same Claude
     session IDs after the compact marker, so the bridge treated Claude Code's
     internal compaction as if it were just normal resume state.

29. The compact trigger is unresolved; do not treat 165K as the Opus 4.8 window.
   - Hermes model metadata has `claude-opus-4-8: 1000000`, so with
     `compression.threshold: 0.5` the built-in compressor waits until roughly
     500K tokens.
   - The affected Claude Code JSONLs show internal compact happening while the
     largest visible request usage snapshots were much lower:
     - `93516a34...`: `cache_read_input_tokens=163710`,
       `cache_creation_input_tokens=1216`, input sum `~164928`.
     - `6e203be5...`: `cache_read_input_tokens=166275`,
       `cache_creation_input_tokens=1089`, input sum `~167366`.
   - Older routed Claude CLI sessions show the same pattern:
     `589d1f30...`, `0dfd9344...`, and `9d1c71c8...` compacted around
     `~163K-171K` visible cached-context snapshots.
   - User correction on 2026-06-04: direct Claude Code CLI with Opus 1M can run
     much longer before compaction, so the observed 165K compacts must not be
     documented as the true Claude CLI Opus context window.
   - Current safer interpretation: in this Hermes headless Claude CLI route
     (`--print`, stream-json, resume, MCP bridge, disabled native tools), Claude
     Code decided to auto-compact for an unresolved reason. Possible causes
     include CLI-mode heuristics, transcript/tool-loop state, hidden accounting,
     or a route-specific setting/bug. More instrumentation or a minimal repro is
     needed before lowering the effective Opus 4.8 context limit.

30. Hermes token accounting is wrong for Claude CLI usage.
   - `ClaudeCliRuntime` logs raw CLI usage such as `cached_tokens` and
     `cache_write_tokens`, but the conversation loop normalizes usage with
     `provider=anthropic` and `api_mode=claude_cli`.
   - `normalize_usage()` currently checks `provider == "anthropic"` before
     handling `api_mode=claude_cli`, so it reads Anthropic-style top-level
     fields from an OpenAI-shaped `SimpleNamespace` and returns zeros.
   - Result observed in logs/state: `API call #... in=0 out=0 total=0` and
     `state.db` session token columns stayed zero for sessions that clearly had
     large Claude CLI cache reads/writes.
   - This means Hermes cannot currently use provider-reported CLI usage to
     decide when to compact or rotate. Fix usage normalization first.

31. The visible compact-summary leak is a streaming filter bug.
   - `ClaudeCliRuntime._extract_text_delta()` extracts `message.content[].text`
     from any CLI event without rejecting `isSidechain`, `agentId`,
     `isCompactSummary`, `isVisibleInTranscriptOnly`, or compact sidechain
     events.
   - The bridge must never stream/finalize Claude Code internal compact
     summaries. Those summaries are Claude Code's private transcript handoff,
     not user-visible Hermes output and not Hermes native compression.
   - Candidate fix: add a strict `_is_internal_claude_cli_transcript_event()`
     filter and apply it before streaming text, final result fallback parsing,
     and internal tool event extraction.

32. Required parity fix direction.
   - Keep caching: normal follow-ups still resume the per-Hermes-thread Claude
     CLI session and send only `delta_messages=1`.
   - Do not blindly lower `claude-opus-4-8` to a 200K context limit. Main model
     selection is correct and direct Claude Code CLI may have the 1M Opus
     window.
   - Fix usage normalization so Hermes has real Claude CLI usage data, then add
     explicit instrumentation around Claude Code compact markers before choosing
     any preemptive Hermes compression threshold.
   - When Hermes compression succeeds, invalidate/rotate the Claude CLI binding
     so the next model call starts a fresh Claude CLI session seeded with
     Hermes' compacted context. This preserves cache within each epoch while
     preventing Claude Code from owning compaction.
   - If a bound Claude session JSONL already contains `isCompactSummary`, treat
     that binding as stale and start fresh rather than resuming through a
     Claude Code compacted transcript.
   - Do not change native Anthropic/API mode context behavior: direct API Opus
     4.8 can still be 1M. Any lower Claude-CLI-specific horizon must be proven
     by route-specific evidence, not inferred from the 165K compact events alone.

33. Main model selection is correct, but one title-generation path regressed.
   - Active config on 2026-06-04 is:
     `model.default: claude-opus-4-8`, `model.provider: anthropic`,
     `model.runtime: claude-cli`, `model.api_mode: claude_cli`.
   - Recent main chat `Claude CLI runtime request` logs and the corresponding
     `~/.claude/projects/-Users-dio-Clawd/*.jsonl` files report
     `claude-opus-4-8`; this is not merely a Hermes config value.
   - The CLI bridge passes the normalized Hermes model through as
     `--model claude-opus-4-8`, so main-chat Opus routing is correct.
   - That still does not prove Hermes is selecting the 1M Opus variant. The
     Claude CLI bridge currently passes only `--model claude-opus-4-8`; it does
     not pass `--betas context-1m-2025-08-07`, a `:1m`/`@default` variant suffix,
     or any other explicit long-context selector.
   - Local catalogs list `claude-opus-4-8` / `anthropic/claude-opus-4.8` as
     1M-capable, but the Claude Code JSONL only records the model slug, not the
     effective context variant. If Claude Code distinguishes 200K vs 1M by
     account setting, beta header, alias, or UI selector, Hermes currently
     delegates that choice to Claude Code's default behavior.
   - The unresolved issue is not the model ID; it is why Claude Code compacted
     routed Hermes sessions around 165K visible input even though Opus 4.8 is
     configured and direct Claude Code Opus 1M can run much longer.
   - Separate cost regression found in the TUI/dashboard path:
     `tui_gateway/server.py` calls `maybe_auto_title()` without `main_runtime`,
     so the title auxiliary can resolve `auto` to main Opus 4.8. Log evidence:
     `2026-06-04 22:13:19` title generation used `claude-opus-4-8` with
     `tools=0`. Gateway/Telegram and CLI paths already pass `main_runtime` and
     therefore can use the Claude-CLI title Haiku override.

34. 2026-06-04 patch for 1M selection, compact leaks, usage accounting, and
    TUI title parity.
   - Claude Code's documented long-context selector is `[1m]`. The bridge now
     normalizes Opus 4.6/4.7/4.8 full model IDs to
     `claude-opus-4-{6,7,8}[1m]` for Claude CLI, unless
     `CLAUDE_CODE_DISABLE_1M_CONTEXT=1` is set in the Hermes process
     environment. This is intentionally Opus-only; Sonnet 1M can still be
     requested explicitly as `sonnet[1m]` or a full Sonnet model with `[1m]`.
   - Runtime contract was bumped at that point so old bare-Opus CLI bindings do
     not silently resume into the previous context variant. The current
     contract is recorded in the runbook snapshot.
   - Claude Code internal compact transcript events are filtered before live
     streaming, final text fallback, and shadow tool-event ingestion. Bound
     sessions whose JSONL already contains compact markers are started fresh;
     sessions that compact during a call are not saved as future resume
     bindings.
   - `normalize_usage()` now handles `api_mode=claude_cli` before
     `provider=anthropic`, so Claude Code's non-cache `input_tokens` plus
     cache-read/cache-write buckets feed real usage into Hermes.
   - TUI/dashboard auto-title now passes `main_runtime` to `maybe_auto_title()`
     and therefore follows the same Claude-CLI Haiku override as
     Gateway/Telegram.
   - Focused validation:
     `py_compile` for touched runtime/usage/TUI/test files passed;
     `pytest -n0 tests/agent/test_claude_cli_runtime.py
     tests/agent/test_usage_pricing.py
     tests/test_tui_gateway_server.py::test_prompt_submit_auto_titles_session_on_complete
     -q` passed with `52 passed, 1 warning`.
   - Live Gateway still needs restart/re-smoke before claiming production
     green. Expected post-restart evidence: `model=claude-opus-4-8[1m]`,
     normal follow-ups `mode=resume delta_messages=1`, no compact-summary
     Telegram chunks, and nonzero Hermes token/cache buckets.

35. 2026-06-05 image/vision bridge incident.
   - User sent a Desktop/TUI example image from a MacBook path:
     `@file:/Users/flamurrrustemi/Downloads/asdsad.png`.
   - Claude Code recorded it only as a context warning: path outside allowed
     workspace. The main Hermes Claude CLI request logged `cli_images=0`, so no
     structured image attachment reached the model.
   - The agent manually copied the file to the Mac Mini with SSH/rsync. The
     resulting `/tmp/rav_npa/asdsad.png` was only 67 KB, so the later failure
     was not an image-size problem.
   - `vision_analyze` used its native fast-path and returned a multimodal image
     envelope. Through the Claude CLI MCP bridge this became a text tool result
     containing `data:image/png;base64,...`; Claude Code saved it to
     `tool-results/mcp-hermes-vision_analyze-*.txt` because the result was
     91,869 characters.
   - Existing Claude CLI image hydration for normal message image parts must
     still avoid raw data URLs: data images become stable local files, but the
     later 2026-06-08 audit showed `@/absolute/path` text alone is not a
     reliable direct image attachment for Claude Code `--print`.
   - Fix direction:
     keep native API multimodal fast-paths, but prevent Claude-CLI MCP tool
     results from serializing image/base64 envelopes as text. Separately,
     Desktop-Web/browser clipboard paste needs a byte-upload fallback when the
     Electron `saveImageBuffer` bridge is unavailable.
   - Patch applied:
     `vision_analyze` skips native image tool-result envelopes when the main
     runtime is `api_mode=claude_cli`; `ClaudeCliParentToolProxy` strips any
     future `data:image` multimodal result down to text; Gateway `image.upload`
     stores remote browser clipboard bytes under `~/.hermes/images`; the
     desktop composer uses that upload fallback when the Electron
     `saveImageBuffer` bridge is unavailable.
   - Follow-up fix on 2026-06-05:
     remote Hermes Desktop still has `saveImageBuffer`, but it writes to the
     MacBook's `~/Library/Application Support/...`, not to the Mac Mini
     Gateway host. Composer paste, picker, and OS drag/drop image paths now
     upload bytes/data URLs to Gateway first and only use Electron-local saved
     paths as fallback.
   - Second follow-up hardening:
     the Desktop submit path retries `image.attach` after `image not found` by
     uploading the image attachment's preview/data URL or Electron-readable
     local file to Gateway first. This covers stale Composer attachments that
     were already holding a MacBook-local path.
   - Operational follow-up:
     the MacBook Desktop app was updated, but the Mac Mini dashboard process on
     port 9119 was still the old `hermes dashboard` instance from the previous
     day. That stale `/api/ws` handler returned `unknown method: image.upload`.
     Restarting `com.hermes.dashboard` loaded the current method table; a live
     WebSocket RPC to `image.upload` then returned `uploaded=True` and wrote the
     file under `/Users/dio/.hermes/images`.
   - Clipboard duplicate follow-up:
     macOS/Electron can expose one pasted clipboard image through both
     `DataTransfer.items` and `DataTransfer.files`, and can also dispatch a
     near-duplicate paste event. The Desktop composer now prefers clipboard
     items over files and guards recent identical image bytes before upload.
     The MacBook `/Applications/Hermes.app` was rebuilt/redeployed from commit
     `ee4fe5b3d` with install-stamp `dirty=false`; the follow-up smoke showed
     one pasted image arriving as `cli_images=1`, `mode=resume`,
     `delta_messages=1`, and a small prompt, with tools still routed through
     Hermes MCP.
   - 2026-06-08 regression:
     latest TUI image turn had valid Mac Mini image files and logged
     `cli_images=1`, but Claude Code's SDK/print transcript stored only the
     text prompt plus `@/Users/dio/.hermes-claude-cli-images/...png`. The model
     replied that it could not open the image and that only LSP/code tools were
     available. Cause: `@path` prompt hydration kept token use low but did not
     prove to be a reliable native image attachment in Claude Code
     `--print`/stream-json mode. A `vision_analyze` fallback was considered and
     rejected because the target behavior is direct Opus multimodal analysis,
     not an auxiliary text description. Fix direction: use Claude Code
     streaming input with SDK `image` blocks for image turns while keeping
     text-only turns on the existing text stdin path.
   - 2026-06-08 live validation after Gateway/dashboard restart:
     Dashboard image E2E `HERMES_IMAGE_DIRECT_03` used `image.attach_bytes`
     then `prompt.submit`; the main Claude CLI request logged
     `input_format=stream-json`, `cli_images=1`, `tools=29`, and answered
     `HERMES_IMAGE_DIRECT_03 OK`. Claude JSONL contained a user message with
     `["text", "image"]` parts and an `image/png` base64 source. No
     `vision_analyze` call or "can't open image" fallback appeared.

## 2026-06-09 Gateway Transcript Persistence Audit

1. Symptom:
   - A Telegram turn streamed and delivered a valid final answer, but the next
     turn behaved as if that answer had not happened.
   - The follow-up also started fresh with `fresh_reason=no_new_messages`
     instead of a normal one-message resume, and some assistant text looked like
     stale tool/CLI guidance.

2. Root cause:
   - Hermes can repair or shrink the in-memory message list after the current
     user row has already been flushed to `state.db`.
   - `_flush_messages_to_session_db()` still trusted the old
     `_last_flushed_db_idx` / `conversation_history` length. When the repaired
     list ended at the same or shorter length, the final assistant row and
     Claude-CLI shadow tool rows were skipped.
   - Gateway correctly used `skip_db=True` to avoid duplicate writes because
     the agent owns SQLite persistence, so there was no fallback write for the
     delivered final.

3. Fix:
   - The agent now stores a fingerprint for the last flushed tail row.
   - If the flush cursor is beyond the current list, or the stored tail no
     longer matches the same index after message repair, the agent recovers by
     diffing normalized message fingerprints against current `state.db` rows.
   - Claude-CLI internal MCP tool events are still persisted through their
     stable `claude-cli:*` platform IDs, so recovery does not duplicate shadow
     tool audit rows.

4. Validation:
   - Added regression coverage for stale `conversation_history` recovery and
     same-length tail replacement after message repair.
   - Focused validation passed for session dedup, compression persistence,
     Gateway duplicate-write guards, 413 compression, provider parity, and
     context-summary continuity.
   - Follow-up audit found Claude Code `ToolSearch` discovery result rows being
     shadow-persisted without Hermes tool names. Those are now filtered from
     Claude-CLI internal tool events while real `mcp__hermes__*` tool calls and
     results remain shadow-persisted.
     Telegram-shaped smokes `HERMES_IMAGE_BRIDGE_TOOL_04/05` also passed:
     structured JSONL tool calls were `ToolSearch` plus
     `mcp__hermes__terminal`, `write_file`, `read_file`, and `search_files`;
     follow-up used `mode=resume`, `delta_messages=1`, `context_part_changes=none`.

5. 2026-06-09 follow-up regression:
   - Session `20260607_195931_9dacc1cc` showed rows `7090`-`7098` appended as
     active `user` rows even though they were old/repaired prompt fragments.
     The corresponding Claude CLI binding
     `db6c3bee0414f898708be305` had fallen back to `mode=fresh`,
     `delta_messages=38`, `fresh_reason=no_new_messages`.
   - Cause: the recovery diff guarded exact duplicate fingerprints, but a
     repaired/merged user prompt has a different fingerprint from the original
     persisted user rows. Recovery then treated old user text as new history.
   - Fix: recovery-by-diff skips all `user` payloads and only appends missing
     assistant/final rows plus real Claude-CLI Hermes MCP shadow tool events.
     Tool shadow rows are written only after the assistant payload is known not
     to be an existing duplicate.
   - Live cleanup: rows `7090`-`7098` were set `active=0`, the bad binding
     was removed from `~/.hermes/claude_cli_sessions.json`, and duplicate SK
     one-shot crons `dd9244113ca8` / `cf5075075302` were paused. The current
     file-backed SK reminder `bf82e289f511` remains enabled.

6. 2026-06-09 follow-up before private push:
   - User reported full/ugly tool-call dumps visible in Telegram. Audit found
     two related issues:
     - Claude-CLI shadow tool rows were correctly marked `observed=1`, but
       replay/gateway guards were too dependent on perfect `claude-cli:*`
       platform ids. Legacy observed assistant/tool rows without those ids
       could still enter replay as rich tool messages.
     - Normal Gateway `tool_progress=all/new` rendered terminal commands as
       full fenced `bash` blocks on Markdown-capable platforms such as
       Telegram. Full commands belong only in `verbose`; normal progress should
       be compact and one-line.
   - Fixes:
     - `state.db` conversation replay skips all observed assistant/tool rows,
       while keeping observed user rows for Telegram group context.
     - Assistant replay strips legacy Claude-CLI visible artifacts (`<invoke>`,
       Markdown `tool` fences, `function_results:`, local-command caveats) and
       drops the row if only artifact residue remains.
     - Gateway history builder also skips observed assistant/tool rows even if
       legacy rows lack a shadow platform id.
     - Gateway progress normalizes `all/new` previews to one line and clips
       them; full terminal code blocks remain available in `verbose` only.
   - Additional live-root cause found in the same session: after row `7229`,
     several assistant finals existed without intervening persisted user rows.
     Cause was the previous recovery rule skipping all user payloads. During
     early turn-start persistence, Gateway has already delegated SQLite writes
     to the agent, so the current user row must still be persisted even when
     the flush cursor is stale. Recovery now skips only historic/repaired user
     fragments and allows the current user row via `_persist_user_message_idx`.

## 2026-06-09 Remote Desktop File Preview Audit

1. Symptom:
   - MacBook Hermes Desktop showed `File preview failed: file does not exist`
     for files produced/read on the Mac Mini.

2. Root cause:
   - `LocalFilePreview` always used Electron IPC
     `readFileDataUrl` / `readFileText`. In remote Desktop mode those IPC calls
     read the MacBook filesystem, while Hermes agent files live under the Mac
     Mini workspace (`terminal.cwd`, currently `/Users/dio/clawd`).

3. Fix:
   - Dashboard gained authenticated `GET /api/file-preview?path=...` for text
     previews, capped at 512 KiB and restricted to `terminal.cwd` plus Hermes
     media/cache roots.
   - `/api/media` now also allows image files under `terminal.cwd`, still with
     image-extension allowlist and 25 MiB cap.
   - Remote Desktop preview first uses the Gateway REST bridge; local Electron
     IPC remains fallback for local/older cases.

## 2026-06-18 Long-Session Memory / Interrupt Parity Audit

Status: audit and fix plan only. No code changes were made in this pass.

1. Parity boundary:
   - Preserve upstream Hermes behavior. Claude CLI remains only the model
     transport; Hermes must still own tools, SessionDB history, memory, skills,
     Gateway routing, and user-visible progress.
   - Fixes should harden the Claude-CLI adapter and Gateway around existing
     Hermes mechanisms. Do not add a second agent loop, tool journal, memory
     system, or provider-specific workflow.

2. Evidence from the 2026-06-18 Airbnb/Zigarren confusion:
   - The Airbnb Telegram thread and the Zigarren thread are distinct Hermes
     sessions in `state.db`:
     - Airbnb: `20260606_094914_efc94606`, key
       `agent:main:telegram:group:-1003728516880:508`, title
       `Basel Airbnb Nachrichten ueberwachen`.
     - Zigarren: `20260614_124446_76d1deb3`, title
       `Setting Up Cigar Collection Tracking`.
   - Around 09:18 local time, an Airbnb turn executed a Hermes MCP
     `execute_code` side effect and the external API returned success. Do not
     expose the raw secret that appeared in the Claude CLI transcript.
   - The same turn hit bounded memory full
     (`2,198/2,200` chars) and the foreground model then replaced an unrelated
     Zigarren memory entry. This is global memory curation leaking into a live
     task scope, not proof that the two chat sessions were merged.
   - Around 09:19 local time a new user message interrupted the still-running
     Claude CLI process. Logs then showed:
     `Session DB flush cursor invalid after message repair ... recovering
     assistant/tool rows by diff`, followed by a new `mode=fresh` request with
     `delta_messages=77` and `fresh_reason=no_new_messages`.
   - No Claude Code compact marker was found in that slice. The visible issue
     was an interrupt/message-repair/fresh-replay edge, not confirmed Claude
     CLI compaction.
   - Later audit turns produced normal Claude-CLI shadow tool rows in
     `state.db`, but the earlier side effect was not cleanly represented as a
     durable observed Hermes tool row before the interrupt/fresh replay.
   - One Gateway log line tagged cache invalidation for the Airbnb key with the
     Zigarren session id. Treat this as a possible logging context or cache
     isolation bug until proven otherwise; it is not enough evidence to claim a
     real DB session mix.

3. Native/upstream comparison:
   - Upstream Hermes memory is bounded and already returns `current_entries`
     plus instructions to consolidate by replace/remove when full.
   - The private Claude-CLI branch adds richer memory-full recovery guidance and
     background-review prompting. That is useful for background review, but it
     can make live foreground turns over-eager to edit unrelated global memory.
   - Therefore "memory is full" is not itself a bug. The parity gap is scoped
     recovery behavior inside live turns, especially after interrupts.

4. Core parity-preserving fixes:
   - Claude-CLI shadow tool durability: persist completed
     `mcp__hermes__*` tool call/result observations through the existing
     `SessionDB.append_message(... observed=True, platform_message_id=
     "claude-cli:...")` path as soon as they are known or during abort cleanup.
     Do not wait only for the final assistant message.
   - Interrupt finalization contract: if Claude CLI is interrupted after a
     Hermes tool side effect or parseable stdout, the adapter must either
     finalize and persist that turn deterministically or discard/invalidate the
     partial result and binding consistently. It must not leave a state where a
     side effect happened but the next fresh replay cannot see it.
   - Foreground memory-full scope: do not hard-code chat/domain classes into the
     memory tool. Upstream memory is global. First make the private foreground
     recovery guidance less aggressive, or keep richer consolidation guidance
     mainly in background review. A live foreground turn should consolidate only
     when an overlapping/stale entry is obvious; otherwise it should skip or ask
     instead of editing unrelated memories just to fit a new fact. Reproduce
     against upstream-native behavior before changing core memory semantics.
   - Gateway cache/session invariant: before reusing a cached agent, verify the
     cached agent session id still matches the current `SessionEntry` session
     id. If not, evict and rebuild. Also reset logging context around cache
     invalidation and runner dispatch so cross-session log prefixes cannot
     hide real bugs.
   - Damaged-session hygiene: old sessions that need repeated
     message-alternation repair should be cleaned by a native-style offline
     repair or clean handoff. Do not rely on per-turn repair forever for a
     production Telegram thread.

5. Non-core workflow hardening:
   - Business send wrapper and secret hygiene: Smoobu/Airbnb guest replies
     should go through the project wrapper/skill with idempotency and audit
     logging. Raw external API keys must not be embedded in arbitrary
     `execute_code` snippets or persisted Claude CLI transcripts. This belongs
     in the business-agent workflow/skill layer, not in Hermes core.

6. Validation before calling it fixed:
   - Unit/integration coverage for interrupt-after-tool, stale flush cursor,
     cache session-id mismatch, foreground memory-full scoping, and repeated
     repair sessions.
   - Real Telegram-shaped Gateway turns after the code change: a normal
     multi-turn tool flow, an interrupted long tool flow, a memory-full
     scenario, and a follow-up that proves the previous turn's side effects are
     visible without starting an unrelated fresh session.
