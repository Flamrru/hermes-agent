# Claude CLI Live Audit Findings

Private Dio Hermes fork notes for follow-up fixes. Do not use this file as an
upstream PR checklist without re-auditing against the private branch.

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
