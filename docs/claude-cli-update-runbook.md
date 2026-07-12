# Claude CLI Patch Update Runbook

This repo carries a private Claude Code CLI routing patch for Hermes.

The goal is:

- Keep Hermes close to upstream.
- Keep Claude CLI support isolated behind adapter/runtime code.
- Preserve token efficiency: no full-history replay, no base64 image prompts, task-scoped auxiliary sessions.
- Never push this private patch to upstream Hermes.

## Current State Snapshot

Last curated update: 2026-07-06, branch `codex/claude-cli-provider`.

Use this section first after compaction or when another agent takes over. Keep
the detailed chronology below, but do not duplicate it here.

- Private branch only. Push only to `private` (`Flamrru/hermes-agent-private`),
  never to `origin` (`NousResearch/hermes-agent`).
- Production multibot state: `default` and `chief_of_staff` are both real
  Hermes profiles with their own gateway processes. This is intentional
  Hermes architecture, not a duplicate process leak. Do not uninstall, stop,
  or delete `chief_of_staff` during updates unless the user explicitly asks for
  that profile to be removed. Manage it with `hermes --profile chief_of_staff
  gateway <status|restart|start|stop>` and keep the default profile managed
  with `hermes gateway <...>`.
- Multi-profile gateway posture: the default profile owns Kanban dispatcher /
  notifier work (`kanban.dispatch_in_gateway: true`). Named bot profiles such
  as `chief_of_staff` should keep `kanban.dispatch_in_gateway: false` so they
  still handle their own Telegram/platform traffic but do not open duplicate
  Kanban dispatcher/watchers. See `docs/kanban/multi-gateway.md`.
- Profile isolation is expected: `default` uses `~/.hermes/`; `chief_of_staff`
  uses `~/.hermes/profiles/chief_of_staff/`. Sessions, memories, logs,
  config, Claude-CLI session bindings, and context/compression state are
  profile-scoped. The bots should have feature parity through the same Hermes
  pipeline, but they should not share conversation context or memory unless the
  profile files are intentionally copied.
- Claude CLI auth for multibot profiles is profile-env based. Hermes persists
  Claude subscription/setup OAuth tokens as `ANTHROPIC_TOKEN`; the private
  Claude CLI runtime maps that value to Claude Code's native
  `CLAUDE_CODE_OAUTH_TOKEN` for the subprocess while still stripping API-key
  and provider-management env vars. Preserve this behavior in
  `agent/claude_cli_runtime.py::build_claude_cli_subprocess_env`. Never print
  token values. If a plain shell `claude auth status` says `loggedIn: false`,
  do not conclude Hermes is broken until the profile `.env` token path and a
  gateway smoke have been checked.
- Secondary Claude account profile: `claude2` is a cloned profile at
  `~/.hermes/profiles/claude2/` for a second Claude subscription/setup-token
  account. It intentionally has its own `.env`, `state.db`, Claude-CLI resume
  bindings, sessions, memories, logs, and config surface. The profile `.env`
  should contain `ANTHROPIC_TOKEN` for the second account and keep
  `ANTHROPIC_API_KEY` blank; never print the token. Desktop can reach it through
  the profile switcher/global remote routing, and CLI access works with
  `hermes --profile claude2 ...` or the local `claude2` alias. Keep the
  `claude2` gateway stopped unless platform/channel secrets are deliberately
  separated, otherwise cloned Telegram/WhatsApp/Kanban settings can conflict
  with the default gateway.
- Main Claude turns are routed through Claude CLI as a provider adapter:
  Hermes system prompt via `--system-prompt`, Hermes tools through MCP,
  follow-ups through `--resume`, normal follow-ups with `delta_messages=1`.
  Exception: `claude-fable-*` turns stay text-only at the Claude CLI boundary.
  Hermes suppresses direct Fable tool schemas, so Fable follow-ups can keep
  using Claude CLI `--resume` together with `--fork-session` and `tools=0`.
  When the current user turn clearly needs file/shell/browser/web work, Hermes
  first spawns an internal Opus tool worker with the normal Hermes MCP tools,
  injects that worker's concise report into the current API-only user message,
  and then asks Fable to answer from the report. This avoids the fragile
  Fable + ToolSearch/MCP + resume/fork path that repeatedly false-blocks as
  cyber before the model makes any real tool call.
  For tool-enabled MCP calls, do **not** pass `--tools ""`: Claude Code
  2.1.168 treats that as disabling MCP tools too and will simulate tool text.
  Instead, pass `--tools ToolSearch` plus `--strict-mcp-config` and
  `--allowedTools mcp__hermes__*`. This keeps MCP discovery alive while keeping
  actual shell/file/browser execution behind Hermes MCP. Tool-less auxiliary
  calls still pass `--tools ""` and receive no MCP bridge.
- Hermes still owns tool execution. Claude CLI sees Hermes tools through MCP,
  and the parent-tool proxy routes actual execution back into the live
  `AIAgent` so callbacks, approvals, guardrails, checkpoints, `todo`,
  `clarify`, `delegate_task`, memory, and tool progress stay native Hermes.
- Model-controlled terminal commands inside the Gateway must not spawn nested
  `hermes chat` / `hermes -z` sessions to call Hermes tools. That creates a
  second unmanaged Hermes/Claude CLI session, bypasses the active turn's
  context/tool-progress/memory ownership, and can spam external MCP sessions
  such as Recraft. `tools/terminal_tool.py` blocks this only on the
  model-controlled terminal path when `_HERMES_GATEWAY=1`; native Hermes
  internals such as Kanban workers may still spawn their own scoped
  `hermes -p <profile> chat -q ...` subprocesses outside the terminal tool.
  For image variants, call the structured Hermes MCP tool directly in the
  active turn, or use `delegate_task`/`browser_delegate` for subwork.
- Claude CLI MCP bridge parity includes external Hermes MCP tools. The bridge
  process receives the exact parent-agent tool schema snapshot via
  `HERMES_CLAUDE_CLI_MCP_TOOL_DEFS_PATH`, so tools registered in the Gateway
  process (for example `mcp_recraft_*`) appear to Claude Code as
  `mcp__hermes__mcp_recraft_*` without a second bridge-local OAuth/MCP
  handshake. Tool execution still goes back through the parent-tool proxy.
- The Claude CLI system-prompt layer must name the exact structured MCP tool
  names (`mcp__hermes__terminal`, `mcp__hermes__read_file`, etc.). Do not rely
  on natural labels such as "bash", "terminal", or "Hermes Bash"; Claude Code
  2.1.168 can otherwise emit malformed XML `<invoke>` text instead of real
  MCP `tool_use` blocks.
- Claude CLI stdout is consumed as `stream-json` live output. Visible assistant
  text streams into Hermes/Gateway; raw reasoning is not exposed.
- Claude CLI internal Hermes MCP tool calls/results are shadow-persisted into
  `state.db` as observed `claude-cli:*` rows for audit/session_search, but are
  not replayed into the next Claude CLI prompt because Claude CLI owns the
  resume transcript. Claude Code's native `ToolSearch` discovery calls are not
  Hermes tool execution and should not be shadow-persisted as session tool
  rows; only resolved `mcp__hermes__*` tool calls/results belong in this audit
  trail.
- Agent SQLite flush state must tolerate Hermes rewriting/repairing the
  in-memory message list before final persistence. If the flush cursor or tail
  fingerprint no longer matches the current list, recover by diffing against
  existing `state.db` rows instead of trusting stale indexes; otherwise streamed
  Telegram finals can be delivered but missing from the next turn's persisted
  history.
- Concrete 2026-06-09 incident: a Telegram final was streamed/delivered, but
  Hermes' `state.db` missed the assistant final and Claude-CLI shadow tool rows
  because message repair changed the list after the current user row had already
  advanced `_last_flushed_db_idx`. The next turn then resumed from incomplete
  persisted history and looked forgetful. Fix was tail-fingerprint validation
  plus DB-diff recovery; Gateway `skip_db=True` stays intact to avoid duplicate
  transcript writes.
- 2026-06-09 follow-up: recovery-by-diff must never append repaired/historic
  `user` messages as new rows. Gateway already wrote user rows before final
  agent persistence; recovery is only for missing assistant rows and real
  Claude-CLI Hermes MCP shadow tool rows. If this regresses, old tasks can
  replay as fresh user turns and create duplicate crons/files.
- 2026-06-09 follow-up: recovery-by-diff must still persist the current turn's
  user row during early turn-start persistence. Gateway skips its own SQLite
  write when the agent has a `SessionDB`, so a stale flush cursor must skip
  old/repaired user fragments but allow the live user row identified by
  `_persist_user_message_idx`. If this regresses, state.db keeps assistant
  finals but misses user turns, causing repeated alternation repair and
  "forgot previous turn" behavior.
- Claude-CLI shadow tool rows are audit/search data only. Replay must skip all
  observed assistant/tool rows even if a legacy row lacks a `claude-cli:*`
  platform id, and assistant replay text must strip stale Claude-CLI artifacts
  such as `<invoke ...>`, `function_results:`, Markdown `tool` fences, and
  local-command caveats.
- Legacy visible Hermes/XML or copied Claude-CLI tool markup such as
  `<invoke name="hermes:bash">...</invoke>`,
  `<invoke name="terminal">...</invoke>`,
  `<invoke name="mcp__hermes__terminal">...</invoke>`, or Markdown `tool` code
  fences are not real MCP tool calls by themselves. Likewise, a visible
  shell-code fence plus text such as "Lass mich das ausführen" is not terminal
  execution. The Claude CLI bridge strips that obsolete/copied markup from
  assistant history and visible stream/final text and treats CLI JSONL sessions
  containing it as stale. If a main turn with Hermes MCP tools enabled emits
  this text, discard that CLI session and retry once fresh; repeated visible
  tool simulation is an error. Do not convert assistant-visible tool text into
  Hermes `tool_calls`. Only structured Claude CLI MCP `tool_use` events are
  real tool calls.
- Claude Code transcript-only caveats such as `<local-command-caveat>` /
  `User:Caveat: The messages below were generated by the user while running
  local commands...` are also internal CLI artifacts. They must be skipped from
  CLI meta-events and stripped from assistant-visible stream/final/history text.
- Image bridge behavior fixed 2026-06-05:
  - Claude CLI image hydration keeps structured image parts out of text
    prompts: data images are materialized to stable files, and image turns are
    sent to Claude Code with `--input-format stream-json` SDK image blocks so
    the main Opus call sees pixels directly.
  - A TUI/Desktop-Web `@file:/Users/.../Downloads/...png` reference from a
    remote MacBook can be blocked as outside the Mac Mini workspace. That means
    the main Claude CLI turn logs `cli_images=0`; the image was not transported
    as an attachment.
  - Remote browser/Desktop-Web clipboard images now have a byte-upload fallback
    to Gateway `image.upload`, then flow through the existing `image.attach`
    path from the Mac Mini filesystem.
  - In remote Hermes Desktop mode, do not prefer Electron-local image paths
    from the MacBook (`~/Library/Application Support/...`, Downloads, picker,
    drag/drop, clipboard). Those paths are not readable by the Mac Mini
    Gateway. Upload image bytes/data URLs to `image.upload` first; only fall
    back to Electron-local saved paths for older/local gateways.
  - Submit must also recover from stale image attachments: if `image.attach`
    fails with `image not found: /Users/<laptop-user>/...`, the Desktop
    submit path should upload the attachment preview/local bytes to
    `image.upload` and retry `image.attach` with the returned Mac Mini path.
  - User-attached images should be shown to the active main model directly
    whenever native image routing is available (`cli_images=1` for Claude CLI).
    For Claude CLI main calls with a vision-capable main model, suppress
    `vision_analyze` consistently across image turns and text follow-ups. This
    keeps Claude Code's tool hash/prompt cache stable while preventing the model
    from detouring current images through auxiliary OCR/vision instead of direct
    Opus pixel input.
  - 2026-06-08 live audit fix: a TUI/SDK-print image turn logged
    `cli_images=1` and wrote a valid `@/absolute/path` image ref, but Claude
    Code treated the ref as text and replied that it could not open the image.
    The fix is structured streaming input, not a silent `vision_analyze`
    fallback.
  - `vision_analyze` keeps native multimodal tool results for native API
    providers, but the Claude CLI tool-result path is forced through the
    auxiliary text path. The Claude-CLI parent tool proxy also strips any
    future `data:image` text result before it can enter Claude Code history.
- Remote Hermes Desktop on Dio's MacBook must be updated after every successful
  private Hermes update/rebase, because this is the Desktop app Dio actually
  uses. Treat the MacBook deploy as part of the update checklist, not as an
  optional follow-up:
  - Use SSH alias `macbook` (`flamurrrustemi@100.64.172.55`), not the
    Tailscale device name `macbook-pro-3`.
  - Fresh local Desktop bundle path after build/pack:
    `apps/desktop/release/mac-arm64/Hermes.app`.
  - If normal Electron packaging fails on macOS signing, build the directory
    bundle with ad-hoc signing disabled:
    `CSC_IDENTITY_AUTO_DISCOVERY=false npm run builder -- --dir`.
  - Check the deployed build with
    `/Applications/Hermes.app/Contents/Resources/install-stamp.json`.
  - The deployed MacBook stamp must match the private branch HEAD commit that
    passed update validation, and the app should be launched after deployment
    so `pgrep -fl "Hermes.app|Hermes Helper"` confirms the new build is live.
  - Do not swap the MacBook Desktop app to a freshly rebased bundle while its
    remote Gateway/dashboard (`127.0.0.1:9119` through the SSH tunnel) is still
    running an older backend contract. Either restart the Mac Mini dashboard
    from the matching checkout first, or keep the previous Desktop bundle in
    place. A `/api/status` response with no desktop contract signal is a skew
    warning for new GUI builds.
  - `com.hermes.dashboard` launchd args must keep global CLI flags before the
    subcommand. Current fixed shape:
    `hermes --tui dashboard --port 9119 --host 127.0.0.1 --no-open --skip-build`.
    The old `hermes dashboard ... --tui ...` exits with argparse code 2 after
    the 2026-06-05 rebase and takes the MacBook Desktop remote backend down.
  - Desktop chat scroll parity depends on two invariants: the latest user
    message container stays sticky (`StickyHumanMessageContainer` plus
    `[data-slot='aui_user-message-root']` CSS), and the custom TanStack
    virtualizer `scrollToFn` must apply `options.adjustments` so resized large
    code blocks do not jump the transcript.
  - Desktop/TUI `session.interrupt` must only call `agent.interrupt()` while
    the session is actually running. Idle stop/cancel events may clear stale
    interrupt state, but must not poison the next real `prompt.submit` into an
    immediate `interrupted_by_user` turn with `api_calls=0`.
  - Desktop/TUI `session.list` / `session.most_recent` are resume-picker
    surfaces, not audit feeds. They must keep resumable user chats from CLI,
    TUI, Telegram, WhatsApp, etc., but deny noisy internal sources such as
    `cron` and `tool` so scheduled runs do not bury older chats. Cron history
    remains in `state.db` for audit/search.
  - Remote Desktop file previews must read gateway-local workspace files over
    authenticated REST, not Electron-local MacBook paths. Current upstream
    Desktop surfaces should use the `/api/fs/*` bridge (`/api/fs/read-text`,
    `/api/fs/read-data-url`, `/api/fs/list`, `/api/fs/git-root`,
    `/api/fs/default-cwd`) through `desktop-fs`; the private
    `/api/file-preview` endpoint stays only as a compatibility wrapper for
    older/private callers. Reads remain confined to `terminal.cwd` plus Hermes
    media/cache roots. A MacBook error such as `File preview failed: file does
    not exist` for a Mac Mini file means the Desktop app/backend contract is
    stale or this bridge regressed.
  - Desktop UI tests must not run Electron/Node `.cjs` tests through Vitest.
    Use `npm --workspace apps/desktop run test:ui` for renderer/UI tests
    (`vitest ... --dir src`) and `node --test apps/desktop/electron/*.test.cjs
    apps/desktop/scripts/*.test.cjs` for Electron/build-script tests. If
    `vitest run` over the whole Desktop package reports `No test suite found`
    for `.cjs` files while all assertions pass, this is test-runner skew, not
    a renderer regression.
- Open context/compaction parity gap found and patched on 2026-06-04:
  - Claude Code CLI auto-compacted two routed live sessions before Hermes
    compressed them. The CLI injected `isCompactSummary: true` /
    `isVisibleInTranscriptOnly: true` transcript-handoff messages into
    `~/.claude/projects/.../*.jsonl`, and one compact summary leaked into
    Telegram streaming.
  - Observed compact events happened around 164K-167K visible cached-context
    tokens in the routed Hermes Claude CLI sessions, but this must not be
    treated as proof that Claude CLI Opus 4.8 only has a 200K window. Direct
    Claude Code CLI with Opus 1M can run much longer before compaction.
  - Hermes currently resolves `claude-opus-4-8` as 1M. Keep that model metadata
    unless a route-specific repro proves the Hermes headless Claude CLI path
    really has a lower effective limit.
  - Claude Code's documented long-context selector is the `[1m]` suffix, not an
    Anthropic API beta header for this first-party CLI route. The bridge now
    normalizes Opus 4.6/4.7/4.8 full model IDs to
    `claude-opus-4-{6,7,8}[1m]` unless `CLAUDE_CODE_DISABLE_1M_CONTEXT=1` is
    set in the Hermes process environment. Existing bare-Opus bindings are
    invalidated by runtime contract
    `system-prompt-v7-mcp-toolsearch-opus-1m`.
  - Claude Code internal compact/sidechain transcript events are filtered from
    live streaming, final text fallback, and shadow tool-event ingestion. Bound
    CLI sessions whose JSONL already contains `isCompactSummary`,
    `isVisibleInTranscriptOnly`, `Conversation compacted`, or `agent-acompact`
    are treated as stale and restarted fresh. If a new CLI session compacts
    during the call, its binding is not saved.
  - 2026-06-19 runtime-status hygiene: Claude CLI must not interpret
    ToolSearch, deferred MCP discovery, pending MCP servers, a changed tool
    list, or an empty `process.list` as evidence of a Gateway reconnect/restart.
    The bridge strips those false visible status claims, treats contaminated
    Claude CLI JSONL sessions as stale, and bumped the runtime contract to
    `system-prompt-v8-mcp-toolsearch-opus-1m-runtime-status-hygiene`. This
    intentionally causes a one-time fresh CLI session for old contaminated
    bindings; normal follow-ups must still use resume/delta and preserve cache
    behavior afterward.
    2026-06-21 fast-follow: also strip/stale hybrid Claude-Code wording such
    as `Hermes reconnectet gerade`, `reconnecting`, `Tools zurückholen`, and
    `Tools reconnecten` when tied to ToolSearch/lazy tool discovery; those are
    not verified Gateway lifecycle events.
  - 2026-06-22 final-response compaction parity: Claude CLI
    `context_pressure_tokens` must trigger Hermes compression after final text
    responses as well as after tool-continuation responses. Preflight also
    treats the last Claude-CLI provider context pressure as a lower bound so a
    small rough Hermes transcript estimate cannot skip needed compaction.
    After manually compacting a live DB session, remove the matching
    `~/.hermes/claude_cli_sessions.json` bindings; otherwise Claude Code may
    resume the old fat JSONL despite Hermes loading compacted DB history.
  - Claude CLI usage normalization now handles `api_mode=claude_cli` before the
    generic Anthropic branch. Claude Code's `input_tokens` bucket stays the
    non-cache input count, while
    `prompt_tokens_details.cached_tokens/cache_write_tokens` are counted as
    cache read/write buckets in Hermes state/logs instead of showing
    `in=0 out=0 total=0`.
  - Cache read/write buckets are usage, cost, and cache diagnostics; they must
    not be blindly reused as Claude-CLI context-window pressure. A 2026-06-07
    audit saw cache-inclusive `prompt_tokens` above the 1M window during
    healthy Claude-CLI resume calls. For Claude CLI responses with cache reads,
    Hermes tracks context pressure from the rough Hermes transcript estimate
    while keeping cache buckets in usage logs.
  - TUI/dashboard auto-title now passes `main_runtime` into `maybe_auto_title()`
    like Gateway/Telegram, so Claude-CLI main sessions keep the Haiku/title
    override instead of resolving `auto` back to main Opus.
  - 2026-06-07 audit found a parallel-runtime leak where Hermes context
    compression resolved `auto` to `claude-cli://local` but kept a stale
    process-global Codex model (`gpt-5.4`) as the final model. That mix is
    invalid and must not recur. For Claude-CLI main sessions,
    `auxiliary.compression.provider: auto` means route the summary call through
    the passed `main_runtime` Claude CLI model (`claude-opus-4-8`, normalized by
    runtime to `[1m]`), not any OpenAI/Codex model unless the task explicitly
    configures one. If GPT/OpenAI is explicitly selected for another route, prefer
    the current GPT catalog (`gpt-5.5`) and never let legacy `gpt-5.4` leak into
    Claude-CLI auxiliary calls.
  - Still verify live after Gateway restart: request logs should show
    `model=claude-opus-4-8[1m]`, normal follow-ups should keep
    `mode=resume`/`delta_messages=1`, and token logs should show real
    cache-read/cache-write buckets.
  - 2026-07-04 upstream carried more native context/compression/prompt-cache
    work. Keep upstream's compressor behavior, but preserve the private
    Claude-CLI pressure bridge: Claude CLI reported `context_pressure_tokens`
    must still feed Hermes compression, DB/session history must still be
    rebased after compression, and compression/title/vision auxiliary calls
    must stay task-scoped so they do not pollute main resume bindings.
- Built-in Hermes memory is callable and writes to `~/.hermes/memories`.
  Memory-full is expected bounded-memory behavior; failed adds return
  `current_entries`, recovery guidance, and next actions so the model can
  consolidate by replace/remove and retry instead of giving up.
- Open 2026-06-18 parity audit: long live sessions can still expose
  interrupt/replay and foreground memory-scope edges. An interrupted Claude-CLI
  turn may complete a Hermes MCP side effect before its shadow tool rows/final
  state are durably represented, and memory-full recovery may overreach into
  unrelated global memories. Fix this inside the Claude-CLI adapter/Gateway
  around existing Hermes SessionDB/tool/memory mechanisms; do not add a
  parallel agent loop or hard-coded memory domains. Details and proposed tests
  are in
  `docs/claude-cli-live-audit-findings.md`.
- Background self-improvement uses the native Hermes mechanisms; Claude CLI is
  only the model transport. Live status as of 2026-06-01:
  - Memory review is turn-based (`memory.nudge_interval`, currently 10). It is
    a model review pass, not a guaranteed write. More than 10 user turns only
    means a review should be scheduled; the review may correctly no-op if
    nothing durable should change. Under Gateway restarts/cache misses the
    memory counter is hydrated from persisted user turns so the cadence is not
    lost. A no-op is valid only when it is logged as scheduled, started, and
    completed. Memory-full recovery was live-proven by consolidating existing
    entries and retrying the durable save.
  - Skill review is tool-iteration-based (`skills.creation_nudge_interval`,
    currently 15). Claude CLI/Gateway now counts internal Hermes MCP tool calls
    on warm agents and hydrates this counter from `state.db` tool rows after
    cache misses/restarts so it can actually reach the nudge. This was the real
    parity gap: before this fix, frequent fresh Gateway agents could reset the
    native in-memory skill counter before it reached the threshold. A live
    Gateway turn proved scheduling, execution, and a `skill_manage` patch.
  - Curator is separate weekly skill-library consolidation, not the 10-turn
    memory review. It now forces the configured Hermes workspace CWD before
    building the review agent. Gateway-context dry-run succeeded on 2026-06-01
    with no mutations because only one agent-created umbrella skill was in
    scope.
- Remaining non-blockers are narrow and documented: direct manual
  `hermes curator run` from this Codex/shell auth context can fail Claude CLI
  auth with `Not logged in` because this shell cannot run `claude -p` logged-in;
  that is not a Gateway/runtime parity blocker. One background-review
  completion-summary line is unit-fixed but waits for the next real
  action-producing review to be live-observed. Runtime Memory/Skill/Curator
  behavior through Gateway is green in the current live matrix.
- Latest live verification on 2026-06-01 restarted Gateway and ran a synthetic
  Gateway-smoke matrix covering fresh/resume routing, Hermes tool execution,
  memory recall, full-memory consolidation, skill patching, skill-review
  triggering, and Gateway-context curator dry-runs. Detailed markers/results
  stay in `docs/claude-cli-live-audit-findings.md`.
- Latest Claude CLI tool-surface verification on 2026-06-08 restarted Gateway
  after the `--tools ToolSearch` v7 fix and ran synthetic Telegram-shaped
  Gateway smokes covering file tools, resume, `/new`, skills, browser,
  session_search, title auxiliary, cache reuse, and background skill review.
  The long test session JSONL contained only `ToolSearch` and structured
  `mcp__hermes__...` calls, no native bad tools, no visible tool artifacts, and
  no compact events.
- After any large Claude-CLI/Gateway/context/tool debugging change, do not
  trust unit tests alone. Spend the tokens on real Telegram-shaped Gateway
  turns before declaring the bot healthy: multi-turn fresh/resume, file/tools,
  skills, browser/vision if touched, session_search, `/new`, caching/resume
  logs, memory/background review if touched, and at least one natural short
  follow-up after a larger tool-heavy turn.
- Detailed audit notes and transient validation results belong in
  `docs/claude-cli-live-audit-findings.md` or the logs. Keep this snapshot
  compact and append only durable architecture/state changes here.

## Remotes

Expected remotes:

```bash
git remote -v
```

Important:

- `origin` is upstream Hermes: `NousResearch/hermes-agent`.
- `private` is the private repo for this patch: `Flamrru/hermes-agent-private`.
- Do not push this branch to `origin`.

## Normal Update Flow

From the patch branch:

```bash
git checkout codex/claude-cli-provider
git fetch origin
git rebase origin/main
```

If rebase is clean, run the validation checklist below.

If there are conflicts, preserve upstream Hermes behavior first and reapply only the private Claude CLI bridge.

## Patch Areas

Most intentional patch surface should stay in these files:

```text
agent/claude_cli_runtime.py
agent/claude_cli_client.py
agent/claude_cli_tool_proxy.py
agent/chat_completion_helpers.py
agent/agent_init.py
agent/agent_runtime_helpers.py
agent/usage_pricing.py
agent/auxiliary_client.py
agent/title_generator.py
hermes_cli/providers.py
hermes_cli/runtime_provider.py
run_agent.py
gateway/run.py
gateway/smoke_control.py
tui_gateway/server.py
mcp_tools_serve.py
.gitignore
tests/agent/test_claude_cli_runtime.py
tests/agent/test_usage_pricing.py
tests/gateway/test_smoke_control.py
tests/agent/test_auxiliary_client.py
tests/agent/test_title_generator.py
tests/gateway/test_title_failure_callback.py
tests/test_tui_gateway_server.py
tests/run_agent/test_background_review.py
tests/run_agent/test_memory_nudge_counter_hydration.py
tests/run_agent/test_run_agent.py
tests/run_agent/test_provider_parity.py
tests/run_agent/test_async_httpx_del_neuter.py
tests/agent/test_context_compressor_summary_continuity.py
tests/hermes_cli/test_kanban_core_functionality.py
docs/claude-cli-openclaw-findings.md
docs/claude-cli-live-audit-findings.md
docs/claude-cli-update-runbook.md
```

Avoid broad rewrites outside these files unless upstream moved the relevant provider/runtime hooks.

## Invariants That Must Survive Updates

Claude CLI session behavior:

- First turn in a new Hermes session must start a fresh Claude CLI session.
- Fresh turns must pass Hermes' system prompt as Claude CLI's primary
  `--system-prompt`, not as `--append-system-prompt`. Appending leaves Claude
  Code's own identity dominant and breaks Hermes API parity on identity
  questions.
- Opus 4.6/4.7/4.8 full model IDs routed through Claude CLI should include the
  documented `[1m]` suffix unless 1M is deliberately disabled for the Hermes
  process. Do not use Anthropic API beta headers for this first-party CLI
  route.
- Do not use `--append-system-prompt-file` unless the installed Claude CLI
  documents/supports it again.
- Follow-up turns in the same Hermes session must use `mode=resume`.
- Normal follow-up turns should send `delta_messages=1`.
- Hermes must compact/rotate Claude CLI sessions before Claude Code's own
  internal auto-compact takes over. Claude Code `isCompactSummary` /
  `isVisibleInTranscriptOnly` transcript handoffs are not Hermes context
  summaries and must not be streamed or replayed as visible assistant text.
- If the Claude CLI prompt contract changes, bump the runtime contract version
  so old Claude CLI sessions are not resumed with stale identity/tool behavior.
- `/new` must cause the next turn to be fresh, then later turns resume that new CLI session.
- `/reasoning <level>` must map to Claude CLI's `--effort` flag and must not be
  written into the prompt text.
- Claude CLI `--max-turns` must follow Hermes' own turn budget
  (`agent.max_turns` propagated as `HERMES_MAX_ITERATIONS`), not a separate
  hard-coded Claude CLI cap.
- Claude CLI main/runtime calls must not get a hidden default wall-clock
  subprocess timeout. If no provider `request_timeout_seconds` is configured,
  pass no subprocess timeout and let Hermes' stale/progress watchdog observe
  the live CLI process. Explicit auxiliary timeouts (for example title
  generation) remain valid and should still be honored.
- Claude CLI must run from Hermes' active workspace cwd, not the agent repo cwd.
  `run_agent.py` resolves this from `TERMINAL_CWD` / `MESSAGING_CWD` and passes
  that cwd into both the main `ClaudeCliRuntime` and the `ClaudeCLIClient`
  auxiliary shim.

Image and browser vision behavior:

- Structured image parts must not become raw base64 prompt text.
- Data images must be written as content-addressed files under `.hermes-claude-cli-images/`.
- Claude CLI image turns must use `--input-format stream-json` with SDK
  `image` blocks. Text-only turns should keep normal text stdin for cache/resume
  stability.
- `vision_analyze` is not a permanent substitute for user-attached image turns
  when the target is direct Opus multimodal analysis.
- Logs for browser vision should show `cli_images=1`.
- `prompt_chars` for vision should stay small, not hundreds of thousands.
- Remote Desktop-Web / browser clipboard images must upload bytes to the
  Gateway or be saved by the Electron bridge before submit. A client-local
  filesystem path from another Mac must not be treated as an available image on
  the Mac Mini.
- Remote Hermes Desktop has an Electron bridge, but that bridge is local to the
  laptop running the UI. Clipboard/picker/drop images from that laptop must
  still be uploaded to Gateway first; otherwise Hermes sees unreadable
  `/Users/<laptop-user>/...` paths.
- The Desktop submit path should treat `image not found` for a laptop-local
  image attachment as recoverable when a preview/data URL or local image bytes
  are available, then retry attach with the server-local upload path.
- Gateway `image.upload` is intentionally sessionless: it only writes uploaded
  browser bytes to `~/.hermes/images` and returns the server-local path. The
  normal per-session attachment still happens later through `image.attach`.
- After changing Desktop/Gateway RPCs, restart the dashboard service that owns
  `/api/ws` (`com.hermes.dashboard` on Dio's Mac Mini). A stale
  `hermes dashboard --port 9119` process will keep old method tables and can
  surface `unknown method: image.upload` even when the source and Desktop app
  are already updated.
- Claude-CLI MCP tool results must never return raw `data:image/...base64` as
  text. If a Hermes tool produces a multimodal image envelope under the bridge,
  return a bounded text fallback or route through an auxiliary/text analysis
  path.

Auxiliary behavior:

- Auxiliary Claude CLI clients must be task-scoped.
- `auxiliary:vision`, `auxiliary:title_generation`, `auxiliary:compression`, etc. must not share one Claude CLI conversation.
- Title generation must not resume the vision auxiliary session.
- With Claude CLI main runtime, `auxiliary.title_generation.provider: auto`
  should not spend Opus Max quota. The title generator locally downgrades that
  background title call to Claude CLI Haiku while keeping normal Hermes `auto`
  behavior for non-Claude-CLI agents.
- All auto-title entry points must pass `main_runtime` into `maybe_auto_title()`;
  otherwise the auxiliary router can resolve `auto` back to main Opus 4.8,
  especially in TUI/dashboard paths.
- Title generation failures for Claude CLI sessions must not be sent back into
  Telegram as user-visible error messages. They may be logged, but chat output
  should stay clean.
- Title generation should remain nonessential. If it times out or fails, Hermes
  should continue without retry loops that burn main-agent usage.
- Tool-less Claude CLI calls such as title generation should not receive
  `--mcp-config`, `--strict-mcp-config`, or `--allowedTools`; the MCP bridge is
  only needed when Hermes tools are actually exposed to Claude CLI.

Reasoning behavior:

- Hermes `minimal` maps to Claude CLI `--effort low`.
- Hermes `low`, `medium`, and `high` map directly.
- Hermes `max` maps directly to Claude CLI `--effort max`.
- Hermes `xhigh` is kept as a compatibility alias and also maps to Claude CLI
  `--effort max`.
- Hermes `none` removes any configured `--effort` argument for that call, falling
  back to Claude CLI's default behavior.
- Changing effort must not change message/session hashes or force full-history
  replay by itself.

Hermes behavior:

- Keep Hermes tool routing intact.
- MCP tool calls should still flow through Hermes' intended tool loop.
- Claude Code slash-command skills must stay disabled
  (`--disable-slash-commands`). For tool-enabled Hermes MCP calls, do not pass
  `--tools ""`; direct Claude CLI 2.1.168 repro proved that it disables MCP
  tools too. Use `--tools ToolSearch` instead, plus `--strict-mcp-config` and
  `--allowedTools mcp__hermes__*`. Claude CLI is only the local model transport;
  filesystem/shell/browser actions must happen through Hermes MCP, so
  Telegram/API tool progress and Hermes approvals remain authoritative.
  Tool-less auxiliary calls such as title generation still pass `--tools ""`.
- Provider selection must not route `claude-cli` through the OpenAI-compatible
  Chat Completions facade. `claude-cli`/`claude-code-cli` selections must resolve
  to `api_mode=claude_cli` and run internally as Anthropic via Claude CLI runtime
  so parent-tool-proxy, 1m context, resume/delta, title-generation, aux/vision,
  and Hermes tool progress all use the same direct bridge path.
- Built-in persistent memory (`memory`) must remain callable through the
  Claude CLI MCP bridge; background review forks should expose only memory/skill
  tools even if they keep the parent tool schema for prompt-cache parity.
- Claude CLI MCP tool calls must bridge `tool.started`/`tool.completed` back
  into Hermes' existing `tool_progress_callback`, so Telegram/API-style tool
  progress stays visible without patching individual tools.
- Parent-tool-proxy MCP progress is a liveness signal. It should be tagged as
  proxied and must not be forwarded as a second visible tool event; the native
  Hermes tool executor already emits the visible start/complete events.
- Telegram/Gateway `tool_progress=all` / `new` should show compact, one-line
  tool previews. Full terminal commands or JSON args are only for
  `tool_progress=verbose`; otherwise long shell scripts/code blocks become
  permanent ugly Telegram bubbles even though the underlying tool call is
  correct.
- Claude CLI `stream-json` stdout must be read live, not only after process
  exit. Visible assistant text deltas should flow into Hermes'
  `stream_delta_callback`, while tool-use boundaries should close the current
  streamed segment so Telegram progress/tool bubbles stay in order.
- Visible shell commands, code fences, XML, JSON, or descriptions of a tool call
  are not tool execution. Claude CLI must call the available Hermes MCP tool
  and wait for a tool result before saying filesystem/shell/browser work was
  done. If Claude CLI still emits legacy visible tool markup in a main tool
  turn, Hermes strips/suppresses the text, drops the CLI session binding, and
  retries once fresh. Tool-less auxiliary calls such as title generation strip
  visible tool text but never execute or retry it. A shell-code fence remains a
  visible example unless Claude calls the structured `mcp__hermes__terminal`
  tool.
- Do not stream or expose raw reasoning/thinking. The live stream is for visible
  assistant intent/status text only; Hermes' existing think/context scrubbers
  must still filter hidden reasoning and memory-context payloads.
- Do not replace Hermes context compression with a separate custom compressor unless strictly necessary.
- The Claude CLI path should act like a provider/runtime bridge, not a forked agent loop.

## Validation After Rebase

Run syntax checks:

```bash
venv/bin/python -m py_compile \
  agent/claude_cli_runtime.py \
  agent/claude_cli_client.py \
  agent/auxiliary_client.py \
  run_agent.py \
  mcp_tools_serve.py
```

Run focused tests:

```bash
venv/bin/python -m pytest -n0 \
  tests/agent/test_claude_cli_runtime.py \
  tests/agent/test_usage_pricing.py \
  tests/agent/test_auxiliary_client.py \
  tests/agent/test_title_generator.py \
  tests/test_tui_gateway_server.py::test_prompt_submit_auto_titles_session_on_complete \
  tests/gateway/test_smoke_control.py \
  tests/gateway/test_title_failure_callback.py \
  tests/test_mcp_tools_serve.py \
  tests/gateway/test_reasoning_command.py \
  tests/run_agent/test_run_agent.py::test_aiagent_uses_claude_cli_client \
  tests/run_agent/test_run_agent.py::test_aiagent_claude_cli_runtime_uses_terminal_cwd \
  tests/run_agent/test_memory_nudge_counter_hydration.py \
  tests/test_hermes_constants.py \
  tests/run_agent/test_background_review.py \
  tests/run_agent/test_provider_parity.py \
  tests/run_agent/test_async_httpx_del_neuter.py \
  tests/agent/test_context_compressor_summary_continuity.py \
  -q
```

Optional broader safety sweep:

```bash
venv/bin/python -m pytest -n0 tests/agent tests/run_agent -q
```

Known note: the broad sweep may include unrelated upstream/local failures. Focus first on failures touching Claude CLI routing, auxiliary clients, browser vision, provider parity, compression, or background review.

Optional tool-surface sweep:

```bash
venv/bin/python -m pytest -n0 \
  tests/tools/test_cronjob_tools.py \
  tests/tools/test_kanban_tools.py \
  tests/tools/test_skill_manager_tool.py \
  tests/tools/test_skills_tool.py \
  tests/test_toolsets.py \
  tests/hermes_cli/test_kanban_core_functionality.py \
  tests/hermes_cli/test_cron.py \
  -q
```

Known note: Kanban fake-PID tests must mock PID liveness. Do not let unit tests
probe arbitrary live-system PIDs through `os.kill(pid, 0)`, because
`tests/conftest.py` intentionally blocks that.

Desktop validation:

```bash
npm --workspace apps/desktop run typecheck
npm --workspace apps/desktop run test:ui
node --test apps/desktop/electron/*.test.cjs apps/desktop/scripts/*.test.cjs
```

Do not use `type-check`; the current Desktop package script is `typecheck`.

## Live Smoke Test

After restarting Hermes, test through Telegram.

For large Claude-CLI/Gateway/tool/context fixes, Telegram-shaped live smokes
are mandatory even if they burn tokens. The bot being reliable matters more
than a cheap but unproven patch. Minimum matrix:

- Fresh multi-tool turn: write/read/search or terminal/file/search.
- Same-chat follow-up: verify `mode=resume`, `delta_messages=1`,
  `context_changed=False`, `prefix_changed=False`.
- `/new` path: reset/approve, then fresh turn, then resume follow-up.
- Skills/self-knowledge: `skills_list` plus `skill_view` for a Hermes-relevant
  skill.
- Browser/vision when touched: browser navigation and, if image/vision changed,
  `cli_images=1` or direct multimodal image evidence with small prompt chars.
- Context/cache: inspect `cached_tokens` / `cache_write_tokens` and
  `context_pressure_tokens` / `context_pressure_source`, not just final text.
- Memory/background review when touched: prove the native nudge/review path is
  scheduled/completed, or clearly document why it no-oped.
- JSONL audit: confirm structured `mcp__hermes__...` tool calls, no native bad
  tools, no visible `<invoke>` / `function_results` / false no-tool artifacts,
  and no unexpected compact events.

### 0. Local Synthetic Bot Turn

If the goal is to test Hermes bot behavior without manually sending a Telegram
message, use the gateway's local smoke-control channel. This injects a
synthetic Telegram `MessageEvent` into the already-running gateway process, so
the real gateway/session/Claude-CLI/tool pipeline runs. It intentionally does
not test Telegram polling/getUpdates.

```bash
hermes gateway smoke --internal --target telegram:FLA "
CLI_LOCAL_SMOKE_01

Arbeite ausschließlich in /tmp/hermes-cli-local-smoke.
Nutze terminal, write_file, read_file und search_files.
Erstelle marker.txt mit CLI_LOCAL_SMOKE_01.
Lies sie wieder, suche nach CLI_LOCAL_SMOKE_01 und antworte:

CLI_LOCAL_SMOKE_01 OK
"
```

Use `--deliver-response` only when the final response should also be posted
through the live platform adapter. Without it, the response is printed to the
CLI while tool/progress behavior still runs through the gateway process.
Use `--internal` for diagnostics when Codex does not have a real platform
sender identity to pass; this bypasses user authorization only, not the
gateway/session/agent/tool pipeline.

For image diagnostics, the same smoke-control server accepts raw payloads with
`message_type=photo`, `media_urls=[...]`, and `media_types=[...]`. Use this for
synthetic Telegram-shaped image smokes when the normal CLI wrapper is not
enough; it still enters the running Gateway as a platform `MessageEvent`.

For Codex-run routine smokes, prefer a synthetic positive DM target such as
`telegram:990104346` with `--internal` and without `--deliver-response`. Do not
use the user's business group/thread as the default automated test sink. For
true Telegram delivery tests, ask the user for a dedicated test chat/thread and
use its explicit `chat_id[:thread_id]`.

For a true Telegram delivery smoke that Codex can trigger without manually
typing into Telegram, use a real chat/thread target and `--deliver-response`.
This exercises Gateway routing, Claude CLI, Hermes MCP tools, and Telegram send:

```bash
hermes gateway smoke \
  --target telegram:-1003728516880:82 \
  --user-id 927418123 \
  --deliver-response "
HERMES_TELEGRAM_DELIVERY_AUDIT_03

Kurzer Gateway-Smoke-Test. Bitte arbeite in /tmp/hermes-telegram-delivery-audit-03.
Nutze terminal, write_file und read_file.
Schreibe marker.txt mit HERMES_TELEGRAM_DELIVERY_AUDIT_03 und lies sie wieder.
Antworte exakt:

HERMES_TELEGRAM_DELIVERY_AUDIT_03 OK
"
```

Telegram smoke target resolution should mirror real Telegram inbound events:
negative chat IDs with a thread default to `chat_type=forum`; positive chat IDs
remain `chat_type=dm`, even with a DM-topic thread. If a smoke finishes in
`0.0s` with `response: null`, it was likely dropped before the agent (usually
authorization/chat-type), so it is not a valid Claude-CLI smoke.

For streaming visibility after the 2026-05-31 CLI stdout fix, make sure the
top-level gateway streaming config is enabled. `display.streaming` alone is a
CLI display setting and does not enable Gateway token streaming.

```yaml
streaming:
  enabled: true
  transport: auto
```

Healthy live behavior on Telegram:

- visible assistant text can appear before or between tool calls;
- tool calls still show as Hermes MCP progress, not Claude Code native tools;
- reasoning/thinking is not shown;
- the final response is not duplicated after a streamed preview.

### 1. Normal Tool Loop

Send:

```text
CLI_UPDATE_SMOKE_01

Arbeite ausschließlich in /tmp/hermes-cli-update-smoke.
Nutze terminal, write_file, read_file und search_files.
Erstelle eine Datei marker.txt mit CLI_UPDATE_SMOKE_01.
Lies sie wieder, suche nach CLI_UPDATE_SMOKE_01 und antworte:

CLI_UPDATE_SMOKE_01 OK

Liste die verwendeten Hermes MCP Tools.
```

Expected logs:

```text
mode=resume
delta_messages=1
context_changed=False
prefix_changed=False
```

### 1b. Reasoning / Thinking Effort

Send:

```text
/reasoning high
```

Then send a small follow-up task. Expected logs:

```text
mode=resume
delta_messages=1
cli_effort=high
```

Then send:

```text
/reasoning max
```

Expected logs on the next task:

```text
cli_effort=max
```

`/reasoning xhigh` is still accepted as an older Hermes alias, but `max` is the
Claude CLI/Opus name to prefer.

Reset to cheaper default when done:

```text
/reasoning medium
```

### 2. Browser Vision

Send:

```text
CLI_UPDATE_VISION_SMOKE_01

Nutze browser_navigate auf https://example.com.
Nutze browser_vision und beschreibe kurz, was sichtbar ist.
Schreibe danach /tmp/hermes-cli-update-smoke/vision.txt.
Antworte:

CLI_UPDATE_VISION_SMOKE_01 OK

Liste die verwendeten Hermes MCP Tools.
```

Expected logs for the vision auxiliary call:

```text
task_id=auxiliary:vision
cli_images=1
prompt_chars small
```

Red flag:

```text
prompt_chars=500000+
data:image/...base64
```

### 3. New Session

Send `/new`, wait for the reset to apply, then send:

```text
CLI_UPDATE_NEW_SESSION_01

Nutze read_file, um /tmp/hermes-cli-update-smoke/marker.txt zu lesen.
Antworte:

CLI_UPDATE_NEW_SESSION_01 OK
```

Expected first turn after `/new`:

```text
mode=fresh
fresh_reason=history_shorter_than_binding
```

Send one follow-up:

```text
CLI_UPDATE_NEW_SESSION_RESUME_01

Lies dieselbe Datei nochmal und antworte:

CLI_UPDATE_NEW_SESSION_RESUME_01 OK
```

Expected:

```text
mode=resume
delta_messages=1
```

## Push After Update

Only push to the private remote:

```bash
git push private codex/claude-cli-provider
```

Do not open a PR to upstream.

Do not push to:

```bash
git push origin codex/claude-cli-provider
```

## Quick Log Checks

Useful log patterns:

```bash
rg -n "Claude CLI runtime request|Claude CLI runtime response|mode=|delta_messages|cli_images|fresh_reason|cache_write_tokens|cached_tokens|context_pressure_tokens|context_pressure_source" ~/.hermes/logs/agent.log | tail -n 120
```

Healthy signs:

- Main follow-up: `mode=resume`, `delta_messages=1`.
- Browser vision: `task_id=auxiliary:vision`, `cli_images=1`.
- `/new`: first turn `mode=fresh`, second turn `mode=resume`.
- `/reasoning high`: runtime request log shows `cli_effort=high`.
- `/reasoning max`: runtime request log shows `cli_effort=max`.
- `/reasoning xhigh`: accepted as compatibility alias and also logs `cli_effort=max`.
- Large cached token counts are okay when cache is being reused.
- Large `cache_write_tokens` can happen on fresh sessions or big tasks, but should not happen every small follow-up.
- Claude CLI context pressure is tracked separately from billing/cache usage.
  For JSONL files at or above `HERMES_CLAUDE_CLI_CONTEXT_PROBE_MIN_JSONL_BYTES`
  (default 256 KiB), Hermes probes Claude Code with `/context` on a forked
  session and logs `context_pressure_source=claude_context`. Smaller sessions
  use the structured JSONL estimate and log `context_pressure_source=jsonl`.
- The `/context` probe must not mutate the original Claude Code session JSONL;
  fork JSONL files are deleted after parsing. Controls:
  `HERMES_CLAUDE_CLI_CONTEXT_PROBE=0` disables it,
  `HERMES_CLAUDE_CLI_CONTEXT_PROBE_TIMEOUT_SECONDS` sets the timeout.
- `context_pressure_tokens` feeds Hermes compression/context tracking for
  `api_mode=claude_cli`; it must not be treated as billable prompt tokens and
  must not disable Claude Code cache benefits.
- `prefix_changed=False` on normal follow-ups means the Claude-CLI prompt
  fingerprint for the already-sent prefix matches. The fingerprint is based on
  the normalized Claude-CLI prompt text, not transient Hermes DB metadata such
  as timestamps or platform message ids. Existing old-format bindings may show
  one transitional `prefix_changed=True`; after one successful turn the binding
  is rewritten in the current format.

Bad signs:

- Repeated full-history replay.
- Very large `prompt_chars` on image/vision turns.
- Raw `data:image` in CLI prompt diagnostics.
- Aux tasks sharing one generic Claude CLI session.
- `/new` resuming the old CLI session.
- Claude CLI answers from the repo cwd (`/Users/dio/.hermes/hermes-agent`) when
  the active user workspace should be different.
- User-visible Telegram messages like `Auxiliary title generation failed`.

## Current Verified Baseline

Latest known good local validation:

```text
522 passed, 1 skipped
```

Covered areas:

- Claude CLI runtime fresh/resume/session binding.
- Primary Hermes system prompt through `--system-prompt`.
- Claude CLI cwd resolution from Hermes workspace.
- Reasoning `/reasoning max` / `xhigh` to `--effort max`.
- MCP bridge and Telegram tool progress.
- Title generation routing/failure visibility.
- Tool-less title calls avoid MCP setup overhead.
- Cronjob, Kanban, Skills, Toolsets.

Latest known good live Telegram behavior:

```text
HERMES_CLI_FULL_CAPABILITY_REALTEST_02
HERMES_CLI_ACCIDENTAL_PROMPT_RECOVERY_01
```

Expected log shape for that recovery follow-up:

```text
mode=resume
delta_messages=1
context_changed=False
prefix_changed=False
```

The full capability test used terminal, file read/write/search, browser,
browser vision, skills, and cron-list paths through Hermes MCP. The follow-up
resumed the same Claude CLI session without full-history replay.

## Post-Rebase Audit 2026-05-20

After rebasing `codex/claude-cli-provider`, the live Telegram session continued
through Claude CLI. Log shape from the user's post-rebase browser tests:

```text
mode=resume
delta_messages=1
context_changed=False
prefix_changed=False
cli_images=1
```

Observed live behavior:

- Main Claude CLI session resumed instead of replaying full history.
- Browser navigation and browser vision worked end-to-end.
- Vision used hydrated image files (`cli_images=1`), not raw base64 prompt bloat.
- Telegram sent the browser screenshot; one oversized screenshot hit
  `photo_invalid_dimensions`, then Hermes fell back to document upload.
- Title generation used the Claude CLI auxiliary path with `tools=0`; no
  user-visible title error appeared in Telegram.

Rebase caveat:

- The currently running gateway process was started before the final import
  validation and logged import warnings for `tools.cronjob_tools` and
  `tools.x_search_tool`. The rebased checkout now imports both cleanly, but a
  gateway restart is required before the live process reloads that fixed tool
  registry state.

Focused validation after rebase:

```text
157 passed
350 passed, 1 skipped
44 passed
py_compile OK for Claude CLI, title, gateway, cron, and xAI files
```

Covered areas:

- Claude CLI runtime, fresh/resume binding, cwd, reasoning, and provider parity.
- Title generation callback behavior.
- Cron jobs, cronjob tool, and Kanban core functionality.
- X Search and tool registry imports.

Full non-integration suite status on this workstation:

```text
24552 passed, 84 skipped, 122 failed
```

The full-suite failures are broad upstream/local-environment failures
(Discord mocks, systemd/gateway-service tests, LSP, file/process/zombie tests,
provider/plugin catalog checks). They are not concentrated in the Claude CLI
runtime, title, cronjob, X Search, Kanban, browser, or context-management path.

## Private Patch Inventory

This branch intentionally keeps the Claude Code CLI path small and Hermes-like:
Hermes still builds the prompts, tools, memory, skills, browser, title, and
context machinery; the private patch only swaps the Anthropic execution
transport to Claude Code CLI where possible.

## Branch/Update Interpretation For Agents

Do not use a stale local `main` branch to decide whether the install is
updatable. The active private branch is:

```text
codex/claude-cli-provider
```

Correct orientation commands:

```bash
git branch --show-current
git status --short
git fetch origin main
git fetch private codex/claude-cli-provider
git rev-list --left-right --count HEAD...origin/main
git rev-list --left-right --count HEAD...private/codex/claude-cli-provider
hermes --version
```

Interpretation:

- `origin` is upstream NousResearch.
- `private` is the private remote for this branch.
- If `HEAD...private/codex/claude-cli-provider` is `0 0`, the private branch is
  pushed.
- If `origin/main` is ahead, there is an upstream update, but it must be applied
  by controlled rebase, not plain `hermes update`.
- `hermes --version` may report "N commits behind"; that is an upstream install
  hint, not a statement that the private branch is disposable.
- A dirty tree blocks update until the local changes are inspected and either
  committed or consciously stashed.

2026-05-22 dirty patch family to preserve:

- For MCP tool calls, use `--tools ToolSearch` and keep
  `--disable-slash-commands`, `--strict-mcp-config`, and
  `--allowedTools mcp__hermes__*`. For tool-less calls, keep `--tools ""` and
  no MCP bridge.
- Runtime contract `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Hermes `memory` callable through the Claude CLI MCP bridge.
- Background-review Claude CLI runtime restricted to memory/skill tools.
- Corresponding tests and docs.

Protect these files during update/rebase conflict resolution:

```text
agent/claude_cli_runtime.py
agent/auxiliary_client.py
agent/title_generator.py
run_agent.py
gateway/run.py
tests/agent/test_claude_cli_runtime.py
tests/agent/test_title_generator.py
tests/gateway/test_title_failure_callback.py
tests/run_agent/test_provider_parity.py
tests/cli/test_cwd_env_respect.py
tests/hermes_cli/test_claude_cli_runtime_provider.py
tests/cron/test_cron_script.py
docs/claude-cli-update-runbook.md
```

Core invariants:

- Main Claude turns use Claude CLI with Hermes' system prompt passed through
  `--system-prompt`.
- Follow-ups use Claude CLI `--resume` and send only the new Hermes message
  delta.
- Hermes MCP tools are exposed through the Claude CLI MCP bridge.
- Browser/vision sends images as local hydrated files (`cli_images=1`), not
  raw base64 prompt bloat.
- Title generation is tool-less (`tools=0`), cheap-model, timeout-bounded, and
  never posts failure text to Telegram.
- Reasoning levels map to Claude CLI `--effort`; `xhigh` is a compatibility
  alias for `max`.
- Runtime cwd comes from canonical `config.yaml` `terminal.cwd`, currently
  `/Users/dio/clawd`; do not reintroduce deprecated `MESSAGING_CWD`.
- Private pushes go to `private` only.

## Local Hermes Health Skill

A local personal skill was added for future agents:

```text
/Users/dio/.hermes/skills/devops/hermes-claude-cli-health/SKILL.md
/Users/dio/.hermes/skills/devops/hermes-claude-cli-health/scripts/claude_cli_health.py
```

Use it when the user asks if Claude CLI routing is still cheap/healthy after an
update, restart, or long run. The bundled script summarizes recent logs:

```bash
python ~/.hermes/skills/devops/hermes-claude-cli-health/scripts/claude_cli_health.py --entries 40
```

Latest sample after the 2026-05-20 restart:

```text
recent_requests=2 recent_responses=2
mode: resume=2 fresh=0
delta_gt_1=0 context_changed=1 prefix_changed=0
tokens: prompt=19 completion=380 cached=143618 cache_write=30049
cache_share_rough=82.7%
status=healthy
```

## 2026-05-26 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`8b69ec03a` (`feat(mcp): Nous-approved MCP catalog with interactive picker`).
The private branch was force-pushed only to `private/codex/claude-cli-provider`
at `123048727`.

Safety anchors created before rebasing:

```text
backup/claude-cli-provider-before-rebase-20260526-224947
backup/claude-cli-provider-with-local-safety-20260526-224947
```

The working tree had a local safety patch before the rebase; it was preserved
as `Protect Claude Code state and HTML documents`. It adds `.html/.htm`
document injection support and blocks Hermes writes/terminal mutations into
`~/.claude/projects`.

Conflicts resolved:

- `agent/background_review.py`: kept upstream `enabled_toolsets` /
  `disabled_toolsets` propagation and preserved private
  `gateway_session_key=review_gateway_session_key`.
- `tests/agent/test_auxiliary_client.py`: kept upstream aux cache isolation and
  private cleanup behavior via `_reset_aux_unhealthy_cache()`.
- `gateway/run.py`: kept upstream `_send_or_update_status_coro()` and preserved
  `_title_failure_callback_for_agent()` so Claude CLI title failures remain
  non-user-visible.
- `agent/file_safety.py`: kept upstream `.config/gcloud` deny prefix and
  private `.claude/projects` deny prefix.

Post-rebase invariants checked:

- Claude CLI tool-enabled commands use `--tools ToolSearch`, keep
  `--disable-slash-commands`, and rely on the MCP allowlist. Tool-less commands
  still enforce `--tools ""`.
- Claude CLI MCP still uses `--allowedTools mcp__hermes__*`.
- Runtime contract remains `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Hermes `memory` remains callable through the Claude CLI MCP bridge.
- Background-review Claude CLI runtime still narrows enabled tools to the
  memory/skills whitelist.

Validation run:

```text
py_compile touched runtime/gateway files: passed
focused Claude CLI/Gateway/MCP/File Safety tests: 546 passed
background-review/run-agent/provider bridge tests: 370 passed
git diff --check: passed
```

Note: `hermes-claude-cli-health` still reported `needs-review` immediately
after the rebase because it reads old live logs from before a gateway restart;
that was not treated as a post-rebase runtime failure.

## 2026-05-30 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`bfc4a2603` (`fix(tools): point email home-channel error at EMAIL_HOME_ADDRESS`).
The first pass landed on `c9e31a8e4`; a final fetch found 9 newer upstream
commits, then a second rebase onto `bfc4a2603` completed conflict-free.

Safety anchors created before rebasing:

```text
backup/claude-cli-provider-before-rebase-20260530-112731
backup/claude-cli-provider-with-local-watchdog-20260530-112731
backup/claude-cli-provider-before-rebase-20260530-latest-113955
```

The working tree had a local watchdog patch before the rebase; it was preserved
as `Keep Claude CLI alive during MCP tools`. It bridges Claude CLI MCP tool
progress into Hermes' stale-call liveness clock, so long Hermes MCP tool calls
inside Claude CLI do not get killed just because the parent process has not
produced final stdout yet. It also adds a safe cwd fallback for terminal config
when the current directory was deleted.

Conflicts resolved:

- `hermes_cli/main.py`: kept upstream provider choice construction and preserved
  `claude-cli` as a provider/runtime choice.
- `tests/hermes_cli/test_model_validation.py`: kept upstream Copilot fallback
  coverage and preserved Claude CLI static alias validation.
- `agent/agent_runtime_helpers.py`: kept upstream atomic model-switch rollback
  and inserted the Claude CLI switch path into that rollback-safe flow. The
  later cwd commit was preserved by using `resolve_agent_runtime_cwd()`.
- `tests/run_agent/test_background_review.py`: kept upstream summary-after-close
  coverage and preserved task-scoped Claude CLI background-review session keys.
- `tests/run_agent/test_background_review_toolset_restriction.py`: preserved the
  Claude CLI enabled-tools narrowing test for background review.
- `agent/chat_completion_helpers.py`: kept Hermes' `_buffer_status()` path and
  preserved provider/MCP activity as the stale watchdog clock for Claude CLI.
- `tools/terminal_tool.py`: preserved `_safe_getcwd()` without importing older
  unrelated Vercel Sandbox changes from the pre-rebase local tree.

Post-rebase invariants checked:

- Claude CLI runtime still supports fresh/resume/session binding.
- Follow-up turns still send message deltas instead of full-history replay.
- Claude CLI main system prompt remains Hermes-primary.
- Claude CLI tools remain routed through Hermes MCP, not Claude Code native
  tools.
- Long MCP tool runs keep the parent Claude CLI call alive through progress
  callbacks.
- Auxiliary/title paths remain isolated from the main session.
- Background review keeps parent tool schema for cache parity while narrowing
  executable Claude CLI MCP tools.

Validation run:

```text
py_compile touched runtime/gateway/tool files: passed
focused Claude CLI/Aux/MCP/Provider/Background/Kanban tests: 802 passed, 1 skipped
run-agent/compression/gateway-title/cwd tests: 374 passed
git diff --check: passed
```

Branch state before final private push:

```text
origin/main...HEAD: 0 behind, 22 ahead
private/codex/claude-cli-provider...HEAD: old private history behind by 21, new rebased history ahead by 31
```

Because this was a rebase over the private patch stack, updating `private`
requires `git push --force-with-lease private codex/claude-cli-provider`.

## 2026-06-02 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`c6501c0f4` (`Merge pull request #37310 from
NousResearch/desktop/consolidate-skills-tools-pane`). The private patch stack
landed at `9cd704946` before this documentation-only record.

Safety anchor created before rebasing and pushed to `private`:

```text
backup/claude-cli-provider-before-update-20260602-130000
```

Conflicts resolved:

- `hermes_cli/models.py`: kept the newer upstream provider catalog wording and
  preserved `claude-cli` as a first-class provider. Also kept the current
  `claude-opus-4-8` model in the Claude CLI fallback list so Opus 4.8 can be
  selected through the CLI route.
- `hermes_cli/setup.py`: kept upstream's simplified setup flow and did not
  reintroduce the older same-provider rotation / vision wizard prompts. The
  Claude CLI route is preserved by provider/runtime config, not by those old
  setup prompts. Also kept `claude-opus-4-8` in the setup fallback list.
- `hermes_cli/gateway.py`: kept upstream gateway lifecycle changes and
  preserved the private `hermes gateway smoke` helpers used for local Gateway
  turn testing without manual Telegram input.

Post-rebase invariants checked:

- Branch is based directly on current `origin/main` (`origin/main...HEAD` was
  `0 behind, 26 ahead` before this documentation-only record).
- Working tree was clean before the documentation record.
- Conflict marker check found no `<<<<<<<` / `>>>>>>>` markers.
- `git diff --check` passed.
- Private remote was updated only via:
  `git push --force-with-lease private codex/claude-cli-provider`.

Validation run:

```text
py_compile touched runtime/gateway/model/setup files: passed
runbook Claude CLI/Gateway/MCP/Background/Provider matrix: 451 passed
supplemental Claude CLI/runtime-provider/model/gateway tests: 406 passed, 1 warning
```

Known note: one manual supplemental test command in this update session first
referenced the old `tests/agent/test_claude_cli_client.py` name. After rebase,
the current coverage lives in `tests/agent/test_claude_cli_runtime.py`,
`tests/agent/test_claude_cli_stale_watchdog.py`,
`tests/agent/test_claude_cli_tool_proxy.py`, and
`tests/hermes_cli/test_claude_cli_runtime_provider.py`.

## 2026-06-07 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`1892e22ac` (`fix(skills): browse shows full catalog, not first 5000
(#41413)`). Upstream moved once during validation, so the update was done in two
passes: first onto `136dae779`, then onto `1892e22ac`.

Safety anchors pushed to `private` before/during the update:

```text
backup/claude-cli-provider-before-update-20260607-115732-local
backup/claude-cli-provider-before-update-20260607-115732-private
backup/claude-cli-provider-before-update-20260607-second-pass
```

Notes on branch state:

- Local `codex/claude-cli-provider` contained newer Desktop/MacBook fixes than
  `private/codex/claude-cli-provider`, while `private` pointed at a different
  older rebase shape. Both tips were backed up before rewriting `private`.
- Final branch state before this documentation-only commit:
  `origin/main...HEAD = 0 behind, 42 ahead`.

Conflicts resolved:

- `agent/agent_runtime_helpers.py`: kept upstream's current
  `run_tool_execution_middleware` path and preserved Hermes tool execution
  tracing. The older private direct `handle_function_call` block was not
  reintroduced.
- `apps/desktop/src/app/chat/hooks/use-composer-actions.ts`: kept upstream
  i18n strings and preserved the private remote image upload fallback through
  `image.upload`, so MacBook-local image bytes can still be relayed to the Mac
  Mini gateway instead of sending unreadable local paths.
- `apps/desktop/src/app/session/hooks/use-prompt-actions.ts`: first pass kept
  the private stale-image retry. Second pass merged upstream's newer remote
  media relay: remote Desktop now uses upstream `image.attach_bytes`; the
  private fallback remains for non-remote `image.attach` failures where a stale
  local path can be recovered from a preview/data URL via `image.upload`.

Post-rebase invariants checked:

- Claude CLI runtime still disables slash commands. MCP-enabled calls use
  `--tools ToolSearch` and rely on `--allowedTools mcp__hermes__*`; tool-less
  calls keep `--tools ""`.
- Runtime contract still includes Opus 1M routing:
  `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Desktop image attach paths still avoid unreadable MacBook file paths in
  remote Gateway mode.
- Conflict marker check found no `<<<<<<<` / `>>>>>>>` markers.
- `git diff --check` passed.

Validation run after the final upstream pass:

```text
py_compile touched runtime/gateway/tool files: passed
npm --workspace apps/desktop run type-check: passed
desktop Vitest focus files: 38 passed
Python Claude CLI/Desktop/Gateway focus matrix: 1432 passed, 1 skipped, 2 warnings
```

Because this was another rebase over the private patch stack and `private` had
an older divergent history, updating `private` requires:

```bash
git push --force-with-lease private codex/claude-cli-provider
```

## 2026-06-08 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`abcf996b1` (`feat(windows): enable dashboard /chat tab via ConPTY
(win_pty_bridge) + tests (#42251)`). The update was staged in the scratch
worktree `/private/tmp/hermes-update-preview-20260608` and then applied to the
private branch after validation.

Safety anchor:

```text
backup/claude-cli-provider-before-update-20260608-old-private
```

Final branch state:

```text
origin/main...HEAD = 0 behind, 50 ahead
private/codex/claude-cli-provider = dbf2779e8 before this documentation commit
```

Conflicts resolved:

- `agent/conversation_loop.py`: kept upstream's extracted turn prologue/finalizer
  structure and preserved the private Claude CLI helper functions used for
  skill-review cursor hydration and internal Hermes MCP tool counting.
- `agent/turn_context.py`: ported private skill-review counter hydration into
  the new upstream prologue location.
- `agent/turn_finalizer.py`: ported private Claude CLI internal-tool accounting,
  background-review logging, and skill-review cursor marking into the new
  upstream finalizer location.
- `tests/run_agent/test_memory_nudge_counter_hydration.py` and
  `tests/tools/test_memory_tool.py`: kept upstream test relocation and private
  regression coverage for Claude CLI skill/memory parity and full-memory
  recovery guidance.
- `gateway/run.py` / `gateway/slash_commands.py`: kept upstream's slash-command
  extraction and ported the private "Always Approve persistence failed" warning
  to the current locations (`/reload-mcp` in `slash_commands.py`, destructive
  slash confirms in `run.py`).

Post-rebase invariants checked:

- Claude CLI image turns still use `--input-format stream-json` with SDK image
  blocks.
- MCP-enabled Claude CLI calls still use `--tools ToolSearch`,
  `--strict-mcp-config`, and `--allowedTools mcp__hermes__*`.
- Opus 4.8 still normalizes to `claude-opus-4-8[1m]`.
- Desktop remote image flows still expose `image.attach_bytes` and preserve the
  private `image.upload` fallback for stale local paths.
- Conflict marker check found no `<<<<<<<` / `>>>>>>>` markers.
- `git diff --check` passed.

Validation run:

```text
py_compile touched runtime/gateway/tool files: passed
Python Claude CLI / Gateway / memory focus matrix: 461 passed
Python Run-Agent / MCP / Gateway broader matrix: 1171 passed, 1 skipped, 1 warning
Desktop type-check: passed
Desktop focused Vitest: 50 passed
Real worktree smoke after applying scratch HEAD: py_compile passed; 82 targeted tests passed
```

MacBook Desktop deploy:

```text
MacBook /Applications/Hermes.app deployed from local release/mac-arm64 bundle
Deployed install-stamp commit: eff3da85126577b69148c6ef8292f087670cb933
Deployed install-stamp branch: codex/claude-cli-provider
Previous MacBook app backup: /Applications/Hermes.app.backup-20260608-210230
MacBook app launched after deploy: passed
MacBook 127.0.0.1:9119 SSH tunnel to Mac Mini dashboard: passed
Mac Mini dashboard /api/status after restart: gateway_running=true
```

Operator note: while applying the tested scratch HEAD, the main worktree was
found on `main` because another session had checked out and fast-forwarded it.
`main` was restored to `origin/main` (`abcf996b1`) before switching back to
`codex/claude-cli-provider`; the private old tip remains backed up at the anchor
above. Push target was `private` only, with `force-with-lease`; nothing was
pushed to `origin`.

## 2026-06-10 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`a72bb0375` in scratch worktree
`/private/tmp/hermes-update-preview-20260610`. The old private/local tip before
this update was `219dba4a6`; preserve it as a rollback anchor:

```text
backup/claude-cli-provider-before-update-20260610-142837
```

Scratch branch before applying to the real checkout:

```text
codex/claude-cli-provider-rebase-preview-20260610
origin/main...HEAD = 54 ahead, 0 behind
```

Conflicts resolved:

- `apps/desktop/src/app/chat/hooks/use-composer-actions.ts` and
  `apps/desktop/src/app/types.ts`: kept upstream's current file attach/image
  type exports and preserved the private byte-upload helpers used by the
  remote MacBook image bridge.
- `apps/desktop/src/app/session/hooks/use-prompt-actions.ts`: ported the
  private stale-image retry into upstream's newer `uploadComposerAttachment`
  path. Remote image submit prefers upstream `image.attach_bytes`; non-remote
  stale `image.attach` failures still recover by uploading preview/data URL
  bytes through `image.upload`.
- `tests/test_tui_gateway_server.py`: kept upstream file attach coverage and
  the private image upload regression coverage.
- `apps/desktop/src/app/chat/right-rail/preview-file.tsx`: preserved pasted or
  dropped image `dataUrl` previews first, falling back to gateway media reads
  for remote files.
- `gateway/run.py` and `tests/gateway/test_run_progress_topics.py`: resolved
  terminal progress rendering to compact single-line previews for normal
  Telegram/Gateway progress, with full fenced command blocks only for verbose
  progress. This keeps progress token/UX cost bounded.

Post-rebase fixes found by validation:

- `apps/desktop/src/app/session/hooks/use-prompt-actions.ts`: cleared stale
  `interrupted` flags on rewrite/drop/error submit-internal paths so a previous
  idle interrupt cannot poison the next real prompt into immediate
  `interrupted_by_user`.
- `agent/anthropic_adapter.py`: refined Claude credential priority so a live
  Keychain token wins, explicit temp-home JSON credentials win over stale
  Keychain in tests/custom homes, and stale Keychain can still be returned for
  refresh when no explicit file exists.
- `agent/codex_runtime.py`: included `context_total_tokens` in usage so the
  context compressor sees reported total/reasoning pressure.
- `run_agent.py`: DB-diff recovery now skips old/repaired user fragments only
  when the session already has persisted rows; compressed summary user rows in
  a new empty session are kept.
- `apps/desktop/src/app/gateway/hooks/use-gateway-boot.ts`: restored the
  prolonged remote-reconnect escape hatch. After enough failed post-boot
  reconnect attempts, Desktop raises a recoverable boot error instead of
  leaving the user stuck behind the connecting overlay forever; a successful
  reconnect still clears it.
- `apps/desktop/src/app/settings/model-settings.tsx`: unconfigured providers
  in the full provider universe show a small `set up` hint in provider menus,
  matching the current inline API-key/OAuth setup flow.
- Desktop test hygiene: `apps/desktop/package.json` now scopes `test:ui` to
  `--dir src`; Electron/build-script `.cjs` tests are Node tests and should be
  run with `node --test`, not through Vitest.

Post-rebase invariants checked:

- Claude CLI main/runtime files still route through the provider adapter.
  Tool-enabled calls still use `--tools ToolSearch`, `--strict-mcp-config`,
  and `--allowedTools mcp__hermes__*`; tool-less auxiliary calls still pass
  `--tools ""`.
- Runtime contract still includes the private MCP/ToolSearch/Opus-1M contract:
  `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Claude CLI replay hygiene still skips observed assistant/tool rows and
  strips legacy visible `<invoke>`/tool artifacts.
- Desktop remote image paths still avoid unreadable MacBook-local paths and
  preserve byte-upload/stale-path recovery.
- Gateway progress remains compact by default so terminal previews do not
  bloat Telegram turns.
- Conflict marker check found no `<<<<<<<` / `>>>>>>>` markers.
- `git diff --check` passed.

Validation run:

```text
py_compile touched runtime/gateway/tool files: passed
Python Claude CLI / Gateway / title / context focus matrix: 533 passed
Python conflict-area matrix: 640 passed
Python tests/agent tests/run_agent: 5772 passed, 4 skipped, 1 warning
Desktop type-check: passed
Desktop focused Vitest before full sweep: 46 passed, then 38 passed
Desktop failing-group regression sweep after fixes: 53 passed
Desktop UI script (`npm --workspace apps/desktop run test:ui`): 78 files passed, 543 tests passed
Electron/build-script Node tests (`node --test electron/*.test.cjs scripts/*.test.cjs`): 133 passed
Conflict marker grep: passed
git diff --check: passed
```

Applied to the real private checkout:

```text
Pushed to private/codex/claude-cli-provider: yes, force-with-lease
Pushed to origin: no
Local Desktop bundle built after code validation: apps/desktop/release/mac-arm64/Hermes.app
Before MacBook deploy, rebuild the bundle from the final private HEAD and verify
its install-stamp matches that HEAD exactly. Rollout documentation commits after
the build intentionally make the existing local bundle stamp older than HEAD.
Mac Mini dashboard /api/status before restart: gateway_running=true, gateway_pid=87451
```

Final real-checkout validation after applying scratch:

```text
py_compile touched runtime/gateway/tool files: passed
Python focused real-checkout smoke: 720 passed
Desktop type-check: passed
Desktop UI script: 78 files passed, 543 tests passed
Electron/build-script Node tests: 133 passed
```

Still required before declaring the update live:

```text
1. Restart Gateway/dashboard only with explicit operator approval so the
   running backend uses the new checkout.
2. Deploy the built MacBook `/Applications/Hermes.app` bundle from this exact
   HEAD after the matching backend is live.
3. Run live Telegram image/tool/resume checks.
```

Current blocker: SSH alias `macbook` timed out on 2026-06-10 while checking the
installed MacBook app stamp (`ssh: connect to host 100.64.172.55 port 22:
Operation timed out`). Do not mark the MacBook Desktop deploy complete until
the machine is reachable and `/Applications/Hermes.app/Contents/Resources/install-stamp.json`
matches the final private branch HEAD being deployed.

## 2026-06-12 Rebase Record

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`4474873d2` (`feat(cli): persist resolved approval/clarify prompts in
scrollback (#44702)`) in scratch worktree
`/private/tmp/hermes-update-preview-20260612-102452`.

Safety anchor:

```text
backup/claude-cli-provider-before-update-20260612-102445
old private/local tip: a5e3e134fb7e7bcc6a662458b980bcd0022446bc
```

Scratch branch before applying to the real checkout:

```text
codex/claude-cli-provider-rebase-preview-20260612-102452
origin/main...HEAD = 57 ahead, 0 behind
```

Conflicts resolved:

- `apps/desktop/src/app/chat/right-rail/preview-file.tsx`: kept upstream's
  current `desktop-fs` remote file bridge as the primary path. The older
  private `/api/file-preview` route is now compatibility only, while pasted or
  dropped image `dataUrl` previews remain preserved.
- `hermes_cli/web_server.py`: kept upstream's broader `/api/fs/*` dashboard
  APIs and re-applied the private workspace-root/media-root restrictions plus
  `/api/file-preview` compatibility wrapper for older/private Desktop callers.
- `gateway/run.py`: kept compact one-line terminal progress for normal
  `all/new` Gateway/Telegram modes. Full fenced terminal command bodies remain
  reserved for `verbose` mode so tool-heavy Claude-CLI turns do not create
  large permanent Telegram bubbles.

Post-rebase fixes found by validation:

- `apps/desktop/src/app/right-sidebar/files/ipc.ts`: normalized Windows-style
  paths before calling `desktopGitRoot()`, so gitignore filtering uses the same
  POSIX-style path representation for cache keys, root lookup, and
  `.gitignore` reads.
- `tests/gateway/test_run_progress_topics.py`: updated the old code-block
  terminal-progress expectation to match the current runbook invariant:
  `all/new` progress is compact; verbose is the opt-in full-command mode.
- `docs/claude-cli-update-runbook.md`: recorded the upstream `/api/fs/*`
  Desktop bridge as the preferred path and kept `/api/file-preview` documented
  as compatibility-only. The current Desktop type-check command is
  `npm --workspace apps/desktop run typecheck`.
- Live synthetic Telegram smoke after restart found one more private-guard
  false positive: Claude CLI completed the structured Hermes MCP tool run and
  returned the expected final text, but the visible-tool-simulation guard
  treated the legitimate final line `Verwendete Hermes MCP Tools:
  mcp__hermes__...` as poison and retried the turn. The guard now allows plain
  final mentions/listings of used `mcp__hermes__...` tools while still blocking
  XML `<invoke>`, Markdown `tool` fences, `function_results:`, JSON tool-call
  snippets, and shell fences that claim execution without structured tool_use.

Post-rebase invariants checked:

- Claude CLI runtime files still route main turns through the provider adapter.
  Tool-enabled calls keep `--tools ToolSearch`, `--strict-mcp-config`, and
  `--allowedTools mcp__hermes__*`; tool-less auxiliary calls still avoid the
  MCP bridge.
- Runtime contract still includes the private MCP/ToolSearch/Opus-1M contract:
  `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Claude CLI replay hygiene still skips observed assistant/tool rows and
  strips legacy visible `<invoke>`/tool artifacts.
- Desktop remote image/file paths still avoid unreadable MacBook-local paths.
- Gateway progress remains compact by default.
- Conflict marker check found no `<<<<<<<` / `>>>>>>>` markers.
- `git diff --check` passed.

Validation run in scratch:

```text
py_compile touched runtime/gateway/tool files: passed
Python Claude CLI runtime/tool-proxy/aux/title/usage focus: 325 passed, 1 warning
Python Gateway progress/group/title/smoke focus: 88 passed
Python Web/TUI file-preview/fs bridge focus: 279 passed, 1 warning
Python Run-Agent/provider/background/memory/dedup focus: 519 passed, 1 warning
Python compression/state/Kanban focus: 433 passed, 1 skipped
Combined CLI/Gateway/TUI regression sweep: 686 passed
Desktop typecheck: passed
Desktop UI script (`npm --workspace apps/desktop run test:ui`): 82 files passed, 588 tests passed
Electron/build-script Node tests (`node --test apps/desktop/electron/*.test.cjs apps/desktop/scripts/*.test.cjs`): 179 passed, 1 skipped
Post-live-smoke Claude CLI guard regression (`tests/agent/test_claude_cli_runtime.py`): 64 passed, 1 warning
```

Real checkout rollout and live-smoke status:

```text
Real checkout was reset to validated scratch HEAD and pushed only to private.
Gateway/dashboard were restarted from the matching checkout.

Synthetic Telegram tool smoke on isolated DM target telegram:990104346:
- Fresh tool turn OK; structured Hermes MCP tools executed.
- Initial post-restart context changed only because the upstream tool schema
  changed; the next follow-up had mode=resume, delta_messages=1,
  context_changed=False, prefix_changed=False, cache=64595/67839 (95%).

Synthetic Telegram browser/vision smoke on telegram:990104346:
- browser_navigate -> browser_vision -> write_file -> read_file OK.
- Main turn reused the Claude CLI session with mode=resume, delta_messages=1,
  context_changed=False, prefix_changed=False.
- Vision auxiliary call used task_id=auxiliary:vision, tools=0, cli_images=1,
  prompt_chars=125, cache_write_tokens=3410.
- Main response reported cache=163100/168541 (97%).
- Resume follow-up after browser/vision had mode=resume, delta_messages=1,
  context_changed=False, prefix_changed=False, cached_tokens=78033,
  cache_write_tokens=3702.

Observed cost caveat:
- The Hermes-native background skill review fired after the browser/vision turn
  because internal tool count crossed the configured interval. It completed
  with no actions, but as a fresh auxiliary review it spent roughly 22k input
  tokens without cache reuse. This is native Hermes behavior rather than a
  rebase breakage, so it was documented but not changed during this update.

MacBook Desktop deployment:
- Desktop pack from the validated private HEAD succeeded with
  `CSC_IDENTITY_AUTO_DISCOVERY=false npm --workspace apps/desktop run --silent pack`.
  A normal signed pack first hit local Keychain `errSecInternalComponent`; this
  is a signing environment issue, not a Desktop code failure.
- The MacBook SSH alias `macbook` was reachable, the previous
  `/Applications/Hermes.app` stamp was older, and the app was not running.
- The freshly built bundle was copied to `/tmp/Hermes.app.new`, its
  `install-stamp.json` was checked, `/Applications/Hermes.app` was backed up,
  the new bundle was moved into place, quarantine attributes were cleared, and
  the app was launched.
- After committing this deployment record, rebuild and redeploy once more from
  the final private HEAD so the deployed install stamp equals the final branch
  HEAD including this record.
```

## 2026-06-12 Follow-Up Upstream Update

After the 2026-06-12 rollout, Desktop correctly reported another upstream
update because `origin/main` advanced by four commits:

```text
88dbf9510 fix(dashboard): profile-scope Channels endpoints and seed per-profile .env (#44792)
e20e0bd74 feat(Yuanbao): support wechat forward msg (#43508)
0fd34e8c5 fix(teams): cache document/video/audio attachments and classify as DOCUMENT (#44778)
7ba5df0d5 feat(billing): /credits command -- balance + portal top-up handoff (#44776)
```

Safety anchor:

```text
backup/claude-cli-provider-before-update-20260612-113149
old private/local tip: c67096c461ea9c6915af5cc62f6bf9528d5aabb5
```

Scratch branch:

```text
codex/claude-cli-provider-rebase-preview-20260612-113158
rebased onto origin/main at 88dbf9510
origin/main...HEAD = 61 ahead, 0 behind
```

Rebase result:

- No merge conflicts.
- The upstream changes touched billing/credits, Teams attachments, Yuanbao,
  and Dashboard profile-scoped Channels endpoints.
- No redundant private Claude-CLI patch was removed in this update; upstream
  did not add a native Claude Code CLI provider or equivalent cache/session
  route.

Post-rebase invariants checked:

- Claude CLI runtime contract remains
  `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Tool-enabled main turns still use `--tools ToolSearch`,
  `--strict-mcp-config`, and `--allowedTools mcp__hermes__*`.
- Tool-less auxiliary calls still avoid the MCP bridge.
- Visible-tool-simulation guard still allows plain final listings of used
  `mcp__hermes__...` tools while blocking structured-looking fake tool text.
- Conflict marker check found no `<<<<<<<` / `>>>>>>>` markers.
- `git diff --check` passed.

Validation run in scratch:

```text
py_compile touched runtime/gateway/upstream files: passed
Python Claude CLI/Gateway focus: 440 passed
Python new-upstream focus (profiles, Channels, Teams, Yuanbao, credits): 469 passed
Python context/background/Kanban/Cron focus: 711 passed, 1 skipped, 1 warning
Desktop typecheck: passed
Desktop UI script (`npm --workspace apps/desktop run test:ui`): 82 files passed, 588 tests passed
Electron/build-script Node tests (`node --test apps/desktop/electron/*.test.cjs apps/desktop/scripts/*.test.cjs`): 179 passed, 1 skipped
Post-guard single regression (`test_runtime_allows_final_text_listing_used_mcp_tools`): passed
```

Still required before declaring this follow-up update live:

```text
1. Apply the validated scratch HEAD to the real private checkout.
2. Push only to private with force-with-lease; never push to origin.
3. Restart Gateway/dashboard from the matching checkout.
4. Run Telegram-shaped tool/resume/browser/vision smoke tests and inspect
   Claude-CLI logs for resume/delta/cache shape.
5. Build and deploy the MacBook Desktop app from the final private HEAD, then
   verify the deployed install-stamp matches that HEAD.
```

Real checkout rollout status:

```text
Real checkout was reset to validated scratch HEAD and pushed only to private.
Gateway/dashboard were restarted from the matching checkout.
Backend update check after restart reported behind=0 and update_available=false.

Synthetic Telegram tool smoke on old isolated DM target telegram:990104346:
- terminal -> write_file -> read_file -> search_files OK.
- Main request used mode=resume, delta_messages=1, context_changed=False,
  prefix_changed=False.
- Follow-up read_file turn also used mode=resume, delta_messages=1,
  context_changed=False, prefix_changed=False.
- Cache-write buckets were high on this old synthetic target because the chat
  already contained many previous update smokes. Treat this target as functional
  coverage, not as a clean token-efficiency benchmark.

Synthetic Telegram browser/vision smoke on fresh DM target telegram:990104812:
- browser_navigate -> browser_vision -> write_file -> read_file OK.
- Fresh main request used prompt_chars=758 and then browser_vision routed
  through task_id=auxiliary:vision with tools=0 and cli_images=1.
- Title generation stayed on the tool-less Haiku auxiliary path; no user-visible
  title error was emitted.
- Resume follow-up used mode=resume, delta_messages=1, context_changed=False,
  prefix_changed=False.
- No visible-tool-simulation warning appeared for the follow-up update smokes.
```

Still required before declaring this follow-up update fully live:

```text
Build and deploy the MacBook Desktop app from the final private HEAD, then
verify the deployed install-stamp matches that HEAD.
```

## 2026-06-14 Upstream Update

Upstream check:

```text
origin/main advanced beyond the private Claude CLI branch.
pre-rebase private tip: 0cc0ee1a006c21deeb8f2913d78d26503ef52c95
backup branch: backup/claude-cli-provider-before-update-20260614-144530
scratch branch: codex/claude-cli-provider-rebase-preview-20260614-144538
scratch result after rebase: 64 ahead, 0 behind origin/main
```

Conflict decisions:

- `tests/hermes_cli/test_model_validation.py`: kept upstream Anthropic/custom
  live-catalog coverage and private Claude CLI static alias validation.
- `tests/agent/test_auxiliary_main_first.py`: kept upstream runtime fallback
  coverage and private Claude CLI main-runtime aux routing/fallback guards.
- `hermes_constants.py`: kept upstream HOME/subprocess helpers and private
  `xhigh`/`max` Claude CLI reasoning aliases.
- `tests/gateway/test_document_cache.py`: merged upstream document allowlist
  with private HTML/Office archive coverage.
- `tests/tools/test_file_operations.py`: kept upstream policy that regular
  Hermes control files are writable, kept OAuth/profile protection, and kept
  the private Claude Code runtime-state write-deny message.
- `apps/desktop/src/components/assistant-ui/thread-virtualizer.tsx`: upstream
  removed the old virtualizer in favor of `thread-list.tsx` with
  `use-stick-to-bottom`, so the old private virtualizer patch was treated as
  redundant. The stale virtualizer import/tests were removed, while remaining
  streaming test stabilization stayed.
- `run_agent.py` / `tests/run_agent/test_compression_persistence.py`: merged
  upstream identity-based session DB flushing with private Claude CLI shadow
  tool persistence, multimodal DB payload normalization, and repair-tail
  fingerprint recovery. Recovery skips repaired historical user rows so old
  prompt fragments do not become new DB/user replay rows.
- `hermes_state.py` / `gateway/run.py`: kept upstream schema version 16 and
  private replay hygiene: Claude CLI shadow `assistant/tool` audit rows remain
  searchable but are not replayed into the next prompt; legacy visible Claude
  tool-simulation artifacts are stripped before replay.
- Desktop settings/test follow-up: fixed an upstream/private race where the
  toolset provider auto-expansion could overwrite a user click. Updated the
  Windows child-process guard test to match upstream's multi-line spawn
  formatting while still requiring `hiddenWindowsChildOptions`.

Scratch validation before touching the real checkout:

```text
py_compile critical runtime/gateway/state/Desktop bridge files: passed
Python Claude CLI/Gateway/MCP/File Safety/Provider focus matrix: 1985 passed
Desktop typecheck: passed
Desktop UI script (`npm --workspace apps/desktop run --silent test:ui`): 94 files passed, 676 tests passed
Electron/build-script Node tests (`node --test apps/desktop/electron/*.test.cjs apps/desktop/scripts/*.test.cjs`): 179 passed, 1 skipped
git diff --check: passed
```

Real checkout rollout and live-smoke status:

```text
Real checkout was reset to the validated scratch HEAD and pushed only to
private. Do not push origin.
Gateway/dashboard were restarted from the matching checkout.
Backend update check reported behind=0 and update_available=false.

Synthetic Telegram-shaped smoke on fresh DM target telegram:990106614:
- terminal -> write_file -> read_file -> search_files OK.
- Follow-up read_file/terminal turn reused the same session.
- Follow-up request logged mode=resume, delta_messages=1,
  context_changed=False, prefix_changed=False.

Synthetic Telegram-shaped browser/vision smoke on fresh DM target
telegram:990106615:
- browser_navigate -> browser_vision -> write_file -> read_file OK.
- Vision auxiliary request logged task_id=auxiliary:vision,
  input_format=stream-json, tools=0, cli_images=1.
- Follow-up read_file/search_files turn logged mode=resume,
  delta_messages=1, context_changed=False, prefix_changed=False.

Synthetic Telegram-shaped capability smoke on fresh DM target telegram:990106616:
- skills_list OK: 24 categories, 127 skills.
- cronjob action=list OK: 9 jobs listed, no jobs created/updated/deleted.

True Telegram delivery smoke on Runbook target telegram:-1003728516880:82:
- terminal -> write_file -> read_file OK.
- `--deliver-response` returned ok=true and response=null because the final was
  sent through the Telegram adapter.
- Gateway logged final delivery already confirmed and response ready for
  chat=-1003728516880, response=107 chars.
- The target had an old Claude CLI binding, so the request correctly restarted
  fresh with fresh_reason=runtime_contract_version_mismatch instead of reusing
  stale tool-contract context.

State persistence check:
- User turns, final assistant rows, and observed Claude-CLI Hermes MCP
  assistant/tool audit rows were present in state.db for the smoke sessions.
- No current 2026-06-14 smoke log contained visible-tool-simulation warnings,
  auxiliary title user-visible failures, or ERROR/WARNING rows.

MacBook Desktop:
- Previous installed stamp before this rollout was
  0cc0ee1a006c21deeb8f2913d78d26503ef52c95.
- Rebuild and deploy the MacBook bundle from the final private HEAD after the
  last runbook update, then verify the remote
  /Applications/Hermes.app/Contents/Resources/install-stamp.json commit equals
  `git rev-parse HEAD`.
```

## 2026-06-16 Upstream Update

Upstream check:

```text
origin/main advanced beyond the private Claude CLI branch.
pre-rebase private tip: d9bcad688f3e6e26a7540a1143a6a3a5942e20ad
origin/main tip: c6b0eb4de0e5010a752e312c0577a4d04d2a08a5
merge-base: 2c174bce2408f5d6810b0f16dbd55cb65cd1c6e3
backup branch: backup/claude-cli-provider-before-update-20260616-132752
scratch branch: codex/claude-cli-provider-rebase-preview-20260616-132752
pre-rebase distance: 67 ahead, 118 behind origin/main
scratch result after rebase: 66 ahead, 0 behind origin/main
```

Conflict decisions:

- `gateway/run.py` during `Keep Claude CLI title failures out of chat`:
  upstream now suppresses Gateway auto-title failures with a local debug-only
  failure callback at the call site. The older private helper
  `_title_failure_callback_for_agent()` and its narrow unit test were treated
  as redundant and removed so upstream's new `_resolve_progress_thread_id()`
  helper stays intact.
- `apps/desktop/src/lib/media.remote.test.ts` during
  `Fix desktop previews and transcript replay hygiene`: kept upstream
  `mediaExternalUrl` authenticated-download coverage and private
  `gatewayFilePreviewPath` / `gatewayFileTextPreview` coverage. This preserves
  both the new upstream remote artifact-download path and the private
  gateway-local text preview compatibility path.

Post-rebase invariants checked in scratch:

- Claude CLI runtime contract remains
  `system-prompt-v7-mcp-toolsearch-opus-1m`.
- Tool-enabled main turns still use `--tools ToolSearch`,
  `--strict-mcp-config`, and `--allowedTools mcp__hermes__*`.
- Tool-less auxiliary calls still avoid the MCP bridge.
- Opus 4.6/4.7/4.8 still normalize to the Claude Code `[1m]` route unless
  `CLAUDE_CODE_DISABLE_1M_CONTEXT=1`.
- Claude CLI usage normalization still surfaces cached/cache-write buckets.
- Compact/sidechain transcript artifacts and visible tool-simulation artifacts
  are still filtered or guarded.
- `git diff --check` passed.

Scratch validation before touching the real checkout:

```text
npm install --ignore-scripts in scratch: passed
py_compile critical runtime/gateway/state/Desktop bridge files: passed
Python Claude CLI/Gateway/MCP/File Safety/Provider focus matrix: 1863 passed
Desktop typecheck: passed
Electron/build-script Node tests: 195 passed, 1 skipped
Desktop UI script (`npm --workspace apps/desktop run --silent test:ui`):
  96 files passed, 695 tests passed
git diff --check: passed
```

Real checkout rollout and live-smoke status:

```text
real checkout reset to validated scratch head: b8c8744f9c460da21cb53f78e2b0dc42d76bd246
private push: passed, force-with-lease to private/codex/claude-cli-provider only
origin push: not performed
Gateway/dashboard restart: passed

synthetic telegram tool/resume smoke:
  target telegram:990106716
  session 20260616_133916_e0f3c7fa
  marker CLI_UPDATE_20260616_TOOL_01 / CLI_UPDATE_20260616_RESUME_02
  tools terminal, write_file, read_file, search_files
  follow-up mode=resume, delta_messages=1, context_changed=False,
  prefix_changed=False

synthetic telegram browser/vision/resume smoke:
  target telegram:990106717
  session 20260616_134028_d8d8be90
  marker CLI_UPDATE_20260616_VISION_03 / CLI_UPDATE_20260616_VISION_RESUME_04
  tools browser_navigate, browser_vision, write_file, read_file, search_files
  vision aux used task_id=auxiliary:vision, input_format=stream-json,
  tools=0, cli_images=1
  follow-up mode=resume, delta_messages=1, context_changed=False,
  prefix_changed=False

synthetic telegram capability smoke:
  target telegram:990106718
  session 20260616_134144_611e709b
  marker CLI_UPDATE_20260616_CAPABILITY_05
  tools skills_list and cronjob action=list
  result technically passed: 24 skill categories observed, cronjob listed
  10 jobs without mutating them
  note: response text had a stray "CLF" prefix before the marker; logs showed
  no runtime/tool/gateway error, so this was treated as model text noise rather
  than a routing failure.

true Telegram delivery smoke:
  target telegram:-1003728516880:82, user 927418123
  marker CLI_UPDATE_20260616_DELIVERY_06
  --deliver-response returned ok=true and response=null because final delivery
  happened through the Telegram adapter
  Gateway logged delivery confirmation and response ready
  runtime used mode=resume and delta_messages=1
  context_changed=True only because upstream changed the advertised Hermes tool
  schema from 33 tools to 31 tools after the update

state/log audit:
  user turns, final assistant rows, and observed claude-cli Hermes MCP
  assistant/tool audit rows were present for the smoke sessions
  no 2026-06-16 smoke log row contained ERROR, WARNING, visible tool
  simulation, auxiliary title user-visible failure, or current-turn failure
  background skill review scheduled after the true delivery smoke and completed
  as a no-op

MacBook Desktop:
  before final deployment, the installed MacBook stamp was still the previous
  private commit d9bcad688f3e6e26a7540a1143a6a3a5942e20ad
  build and deploy the MacBook Desktop bundle from the final private HEAD that
  includes this runbook note, then verify
  /Applications/Hermes.app/Contents/Resources/install-stamp.json equals that
  final private HEAD.
```

## 2026-06-16 Multibot / Chief Of Staff Recovery

What happened:

- The host is intentionally running a multibot setup. `chief_of_staff` is a
  real named Hermes profile, not a stale duplicate of the default gateway.
- Hermes' intended architecture is one gateway process per active profile. On
  this machine the expected running set is currently:
  - `default` via `hermes gateway ...`
  - `chief_of_staff` via `hermes --profile chief_of_staff gateway ...`
- A bad diagnostic path temporarily treated `chief_of_staff` as a possible
  duplicate and stopped/uninstalled it. That was wrong. It was restored with
  `hermes --profile chief_of_staff gateway install/start`.

Correct profile posture:

- Keep both `default` and `chief_of_staff` installed/running unless the user
  explicitly asks to remove a profile.
- `default` owns Kanban dispatcher/notifier.
- `chief_of_staff` keeps:

```yaml
kanban:
  dispatch_in_gateway: false
```

- `chief_of_staff` has its own Telegram bot token and own profile directory.
  Do not merge its sessions/memory/context into `default`.
- `chief_of_staff` currently has WhatsApp disabled; do not infer failure from
  that if Telegram is connected and the profile is intended as a Telegram bot.

Claude CLI auth fix:

- Symptom after restoring/restarting `chief_of_staff`: Telegram connected, but
  Claude CLI model calls failed with `Not logged in - Please run /login`.
- Root cause: new Claude Code CLI subprocesses require
  `CLAUDE_CODE_OAUTH_TOKEN`; Hermes profile envs store the same subscription
  token as `ANTHROPIC_TOKEN`. The default profile had a token, the named
  profile did not.
- Runtime patch committed as
  `b19c5080d Pass Claude CLI OAuth token to subprocesses`:
  `build_claude_cli_subprocess_env()` now captures
  `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_TOKEN` before stripping provider env
  vars, then re-injects only `CLAUDE_CODE_OAUTH_TOKEN` for the Claude CLI
  subprocess. API keys and provider-management env vars remain stripped.
- The `chief_of_staff` profile `.env` was updated locally to contain a set
  `ANTHROPIC_TOKEN` matching the working subscription token. This secret is
  intentionally not committed. Future machines/profiles must have their own
  profile `.env` token populated.

Verification performed after the fix:

```text
Unit tests:
  tests/agent/test_claude_cli_runtime.py::test_claude_cli_env_clears_host_managed_and_provider_vars
  tests/agent/test_claude_cli_runtime.py::test_claude_cli_env_prefers_explicit_claude_code_oauth_token
  result: 2 passed

Gateway state:
  hermes gateway list
  default running
  chief_of_staff running

Default synthetic smoke:
  target telegram:990106730
  response DEFAULT_CLI_AUTH_AFTER_PATCH_01 OK

Chief synthetic smoke:
  target telegram:990106731
  response CHIEF_CLI_AUTH_AFTER_PATCH_01 OK

Chief Hermes MCP tool smoke:
  target telegram:990106732
  requested terminal tool: printf CHIEF_TOOL_AFTER_PATCH_01_OK
  response CHIEF_TOOL_AFTER_PATCH_01 OK

Observed logs:
  chief main call used model=claude-opus-4-8[1m]
  tools=31 through Hermes MCP
  title_generation routed through claude-cli Haiku with tools=0
  terminal tool completed through Hermes MCP
  cached_tokens observed on the Chief tool smoke
```

Next-update checklist for multibot safety:

1. Before update/rebase, run `hermes gateway list` and note every active
   profile. Do not assume extra profiles are duplicates.
2. Preserve `docs/kanban/multi-gateway.md` behavior: one gateway process per
   profile, only one profile dispatches Kanban.
3. Preserve the OAuth mapping in
   `agent/claude_cli_runtime.py::build_claude_cli_subprocess_env`.
4. After restarting, test both default and `chief_of_staff` through gateway
   smoke, not only a plain shell `claude auth status`.
5. For `chief_of_staff`, include at least one Hermes MCP tool smoke so the
   parent-tool-proxy path is verified, not just text completion.
6. Confirm title generation remains non-user-visible on failure and routes
   through Claude CLI auxiliary Haiku with `tools=0`.

## 2026-06-19 Rebase Record

Rebased `codex/claude-cli-provider` onto current `origin/main`.

Safety anchor:

```text
backup/claude-cli-provider-before-rebase-20260619-120553
pre-rebase local tip: 91e477215
post-rebase tip before this record: 783b2851f
origin/main...HEAD after rebase: 0 behind, 71 ahead
```

Conflict decisions:

- `tests/agent/test_auxiliary_main_first.py`: kept upstream fallback-chain
  coverage and preserved private Claude-CLI auxiliary routing coverage.
- `agent/auxiliary_client.py`: merged upstream `task` naming with the private
  `auxiliary_task` alias so task-specific fallback cache and task-scoped
  Claude-CLI aux sessions both survive.
- `gateway/run.py`: kept upstream timestamp/replay behavior while preserving
  Claude-CLI shadow-row filtering, observed-row replay suppression, user
  timestamp injection, reply logging, smoke suppression, and Mattermost
  progress gating.
- `agent/background_review.py`: kept upstream role=`tool` summary handling and
  preserved private Claude-CLI internal Hermes MCP action summaries.
- `tools/memory_tool.py`: kept upstream batch-memory schema/instructions and
  preserved full-memory recovery guidance.
- `run_agent.py`: kept upstream timestamp persistence and preserved
  payload/diff SessionDB recovery, including observed Claude-CLI shadow rows.
- Replay-hygiene tests were updated to compare semantic role/content when
  upstream now persists timestamps in history rows.

Post-rebase invariants checked:

- Claude CLI main turns still use the provider adapter, not the OpenAI-style
  facade.
- Tool-enabled calls keep `--tools ToolSearch`, `--strict-mcp-config`, and
  `--allowedTools mcp__hermes__*`; tool-less auxiliary calls still avoid MCP.
- Opus 4.6/4.7/4.8 still route as Claude Code `[1m]` models unless explicitly
  disabled.
- Hermes system prompt, tools, memory, skills, browser, context compression,
  title generation, usage normalization, and replay hygiene remain Hermes-owned.
- `default` and `chief_of_staff` both remain intentional profile gateway
  processes. `chief_of_staff` was not removed or treated as a duplicate.

Validation run:

```text
py_compile critical Claude CLI/Gateway/runtime files: passed
Claude CLI/Gateway/context/provider/title focus matrix: 858 passed
Tool/Kanban/skills sweep: 532 passed, 1 skipped
Run-agent Claude CLI supplemental nodes: 5 passed
Title command/generator sweep: 40 passed
Desktop typecheck: passed
Desktop UI script: 101 files passed, 751 tests passed
Electron/build-script Node tests: 201 passed, 1 skipped
```

Gateway rollout and synthetic Telegram-shaped smokes:

```text
Active profiles before restart:
  default running
  chief_of_staff running
  coder not running

Restarted:
  hermes gateway restart
  hermes --profile chief_of_staff gateway restart

Default smoke POST_REBASE_DEFAULT_CLI_SMOKE_01:
  target telegram:990104346
  tools write_file, skills_list, read_file, search_files
  result OK

Chief smoke POST_REBASE_CHIEF_CLI_TOOL_SMOKE_01:
  target telegram:990106732
  tool terminal
  result OK

Default browser/vision smoke POST_REBASE_BROWSER_VISION_SMOKE_01:
  target telegram:990104347
  tools browser_navigate, browser_vision
  result OK
```

Log/cache audit:

```text
default smoke:
  model=claude-opus-4-8[1m]
  mode=resume
  delta_messages=1
  cached_tokens=102402
  cache_write_tokens=75165

chief smoke:
  model=claude-opus-4-8[1m]
  mode=resume
  delta_messages=1
  cached_tokens=11567
  cache_write_tokens=11851

browser/vision smoke:
  main mode=resume, delta_messages=1
  vision auxiliary input_format=stream-json, tools=0, cli_images=1
  main cached_tokens=39869, cache_write_tokens=27332

Recent Claude JSONL poison check:
  no recent matches for isCompactSummary, isVisibleInTranscriptOnly,
  function_results:, <invoke name=, or "Tool ran without output"
```

Desktop/MacBook rollout rule for this update:

- The installed MacBook `/Applications/Hermes.app` was still stamped at older
  commit `0d7bf573` before this rebase rollout.
- After committing this record, rebuild the Desktop bundle from the final clean
  private HEAD, restart the matching Mac Mini dashboard backend, deploy the new
  bundle to the MacBook, clear quarantine, launch it, and verify
  `/Applications/Hermes.app/Contents/Resources/install-stamp.json` matches the
  same final private HEAD.
- Push only to `private/codex/claude-cli-provider` with force-with-lease after
  validation. Do not push to `origin`.

## 2026-06-19 Fast-Follow Upstream Rebase

After the first 2026-06-19 rollout, `origin/main` advanced by six small
upstream commits:

```text
5378b9412 Merge pull request #48966 from kshitijk4poor/chore/authmap-tt-a1i
fd27c9087 chore: add tt-a1i to AUTHOR_MAP
df4ca2c5c Merge pull request #48953 from kshitijk4poor/salvage/issue-48848
169952563 fix(tui): route pending-input commands via command.dispatch (#48848)
db57a1a03 Merge pull request #48941 from kshitijk4poor/salvage-48887-backup-exclude-dirs
e738c0833 fix(backup): exclude regeneratable dependency and cache dirs
```

Safety anchor:

```text
backup/claude-cli-provider-before-rebase-20260619-fastfollow-123248
post-fast-follow tip before this record: 5f2ed9f48
origin/main...HEAD after fast-follow rebase: 0 behind, 72 ahead
```

Conflict decisions:

- The fast-follow rebase completed without conflicts.
- One new upstream backup test was made hermetic: it now uses a temporary
  `PATH` so Dio's real `/Users/dio/.local/bin/coder` command does not cause
  the alias-restore test to skip creating the test-only `coder` wrapper. This
  is test isolation only; product behavior still correctly refuses to overwrite
  real commands during backup import.

Validation run:

```text
py_compile critical Claude CLI/Gateway/TUI/backup files: passed
git diff --check: passed
Claude CLI/Gateway/context/provider/title focus matrix: 858 passed
Backup/TUI fast-follow test group: 201 passed, 22 warnings
```

Final rollout status:

```text
Private remote force-with-lease push: passed
Default gateway restart: passed
Chief gateway restart: passed
Dashboard restart: passed

Default tool smoke FASTFOLLOW_DEFAULT_TOOL_01:
  target telegram:990104350
  tools write_file, read_file, search_files
  result OK

Default resume smoke FASTFOLLOW_DEFAULT_RESUME_02:
  same target/session as FASTFOLLOW_DEFAULT_TOOL_01
  mode=resume
  delta_messages=1
  context_changed=False
  result OK

Chief tool smoke FASTFOLLOW_CHIEF_TOOL_01:
  target telegram:990106733
  tool terminal
  result OK

Default browser/vision smoke FASTFOLLOW_BROWSER_VISION_01:
  target telegram:990104351
  tools browser_navigate, browser_vision
  vision auxiliary input_format=stream-json, tools=0, cli_images=1
  result OK

Recent Claude JSONL poison check:
  no matches for isCompactSummary, isVisibleInTranscriptOnly,
  function_results:, <invoke name=, or "Tool ran without output"
```

MacBook Desktop must be rebuilt and redeployed from the final private HEAD that
contains this record, because the first 2026-06-19 rollout stamp pointed at the
pre-fast-follow commit.

## 2026-06-21 Upstream Rebase Preview

Upstream advanced from the 2026-06-19 fast-follow base to `origin/main`
`7b9a0b315`, adding 288 upstream commits beyond the previous private branch.
The private patch stack was rebased in a scratch worktree first:

```text
pre-rebase local tip: 06ad99dc9
backup branch before dirty/local commit: backup/claude-cli-provider-before-update-20260621-125002
backup branch after local usage/status hygiene commit: backup/claude-cli-provider-with-local-usage-hygiene-20260621-125002
scratch branch: codex/claude-cli-provider-rebase-preview-20260621-125022
preview tip after validation fixes: 6adebbb9f
origin/main...preview after rebase: 0 behind, 78 ahead
```

Conflict/fix decisions:

- `hermes_state.py`: kept upstream's shared `_insert_message_rows` flow and
  retained private `message_platform_id_exists` for Claude-CLI shadow
  tool-event dedupe/search audit.
- `run_agent.py`: kept upstream/private `_session_source_for_agent` and added
  private Claude-CLI shadow helpers in the same top-level helper area.
- `gateway/run.py`: upstream introduced the profile-scoping
  `_run_agent`/`_run_agent_inner` split while the private smoke/delivery path
  already had `suppress_platform_delivery`. The preview now passes that flag
  through both wrapper calls and into `_run_agent_inner`; otherwise local
  `hermes gateway smoke` and delivery-suppressed diagnostics fail.
- Desktop UI tests under Vitest 4 passed their assertions but leaked Thread
  renders into jsdom teardown. Added explicit `cleanup()` to
  `block-direction.test.tsx` and `user-message-edit.test.tsx`, matching the
  existing pattern in other Thread tests.
- `package-lock.json` was updated so the Desktop workspace lock entry matches
  the rebased `apps/desktop/package.json` version `0.17.0`.

Pre-rollout validation in scratch:

```text
py_compile critical Claude CLI/Gateway/runtime/state files: passed
Claude CLI/Gateway/context/provider/title focus matrix: 709 passed, 2 warnings
Tool/Cron/Kanban sweep: 550 passed, 1 skipped, 7 warnings
Desktop typecheck: passed
Desktop UI tests: 774 passed
Desktop Electron/script tests: 204 passed, 1 skipped
```

Post-preview rollout still required before declaring the update live:

1. Reset the real `codex/claude-cli-provider` checkout to the validated preview
   tip.
2. Restart default and `chief_of_staff` gateways plus the dashboard from the
   matching checkout.
3. Run synthetic/real Telegram-shaped smokes for default, chief, resume,
   tools, browser/vision, and log/cache/JSONL poison checks.
4. Build and deploy the MacBook `/Applications/Hermes.app` from the final
   private HEAD, verify `install-stamp.json`, and launch it.
5. Push only to `private` with force-with-lease after validation. Do not push
   to `origin`.

## 2026-06-21 Final Rollout + 3-Commit Fast-Follow

After the preview rollout, upstream advanced again by three commits:

```text
44d552ea5 Merge pull request #50115 from NousResearch/salvage/model-switch-preflight-warning
1ca29723f fix(cli): log instead of swallow preflight-warning errors; consistent TUI warning field
04730f32e fix(cli): warn when in-session model switch will preflight-compress
```

These commits only touched model-switch preflight warning surfaces
(`cli.py`, `gateway/slash_commands.py`, `hermes_cli/context_switch_guard.py`,
`tui_gateway/server.py`, tests, and user docs). They do not replace the private
Claude CLI transport. The private branch was rebased again on top of
`origin/main` `44d552ea5`.

Runtime-validated code tip before this documentation-only record:

```text
825a442b2 Record 2026-06-21 rebase preview
origin/main...HEAD at validation time: 0 behind, 79 ahead
```

Important rollout details:

- Cleared only `~/.hermes/.update_check` after the fast-follow rebase because
  Hermes' 6-hour update cache still reported the pre-rebase `3 commits behind`
  value even though git was already `0 behind`. After cache removal,
  `venv/bin/hermes --version` reported `Up to date`.
- Rewrote and reloaded the launchd service definitions for both default and
  `chief_of_staff`. The old service definitions used `.venv/bin/python`; the
  refreshed definitions use `venv/bin/python` and Hermes now reports
  `Service definition matches the current Hermes install`.
- Keep both gateway LaunchAgents. The multibot setup intentionally has one
  process per Hermes profile; do not delete `chief_of_staff`.

Validation after the 3-commit fast-follow:

```text
py_compile: passed
tests/agent/test_claude_cli_runtime.py: passed
tests/gateway/test_reasoning_command.py: passed
tests/hermes_cli/test_context_switch_guard.py: passed
combined targeted pytest result: 90 passed, 2 warnings

default gateway: running, service definition matches current install
chief_of_staff gateway: running, service definition matches current install
dashboard: running on 127.0.0.1:9119, gateway_state=running
```

Live/synthetic Telegram-shaped smokes after restart:

```text
UPDATE_20260621_FASTFOLLOW_DEFAULT_TOOL_01 OK
  target telegram:990104350
  session 20260607_231716_62305d1d
  tools terminal, read_file

UPDATE_20260621_FASTFOLLOW_DEFAULT_RESUME_02 OK
  target telegram:990104350
  same session 20260607_231716_62305d1d
  cache_read 22913, cache_creation 191

UPDATE_20260621_FASTFOLLOW_CHIEF_TOOL_01 OK
  profile chief_of_staff
  target telegram:990106733
  session 20260619_123725_197823c2
  tools terminal, read_file

UPDATE_20260621_FASTFOLLOW_BROWSER_VISION_01 OK
  target telegram:990104351
  session 20260619_123751_4a377f4a
  tools browser_navigate, browser_vision, write_file, read_file
```

Claude Code JSONL cache/poison audit:

```text
default first tool turn: cache_read 18542, cache_creation 2844,
  miss reason tools_changed
default final after tool result: cache_read 21760, cache_creation 225
default resume: cache_read 22913, cache_creation 191
chief first tool turn: cache_read 1258, cache_creation 14276,
  miss reason tools_changed
chief final after tool result: cache_read 15710, cache_creation 225
browser/vision final: cache_read 20927, cache_creation 219

No fresh JSONL matches for:
  isCompactSummary
  isVisibleInTranscriptOnly
  function_results:
  <invoke name=
  Tool ran without output
  Hermes reconnectet
  Tools zurueckholen
  reconnecting
```

Desktop rollout rule for this update:

- Build and deploy the MacBook `/Applications/Hermes.app` from the final
  private HEAD after this record is committed.
- The installed MacBook
  `/Applications/Hermes.app/Contents/Resources/install-stamp.json` must show
  the current private branch and `dirty: false`.
- If the Desktop says "Update is ready" immediately after a private update,
  check `~/.hermes/.update_check` and the local git behind count before
  assuming there is a real upstream update.

## 2026-06-22 Claude CLI Context Pressure + Prefix Fingerprint Follow-Up

Implementation parity notes:

- Claude CLI runtime now emits `context_pressure_tokens` separately from
  billing/cache prompt usage. Large Claude JSONL sessions are probed with
  `/context` via `--fork-session`; small sessions fall back to structured JSONL
  pressure estimation. This protects compression timing without treating Claude
  Code cache/internal resume traffic as billable context.
- Claude CLI resume prefix matching now fingerprints the normalized Claude-CLI
  prompt text for the already-sent prefix instead of raw Hermes/OpenAI message
  dicts. This ignores replay-only metadata like `timestamp` and platform
  `message_id`, while still keeping the separate context hash for model, system,
  tools, command, args, and cwd.

Validation:

```text
tests/agent/test_claude_cli_runtime.py: 73 passed
tests/run_agent/test_context_token_tracking.py tests/agent/test_usage_pricing.py: 20 passed
py_compile agent/claude_cli_runtime.py: passed
git diff --check: passed

default gateway: running after restart
chief_of_staff gateway: running after restart

Synthetic Telegram-shaped smoke:
  target telegram:990107202
  session 20260622_100452_4fc3f63d
  first turn tools: terminal, write_file, read_file, search_files
  follow-up: same Hermes session
  runtime request: mode=resume, delta_messages=1,
    context_changed=False, prefix_changed=False, context_part_changes=none
  JSONL audit: only ToolSearch plus mcp__hermes__... tools;
    no <invoke>, function_results, visible_tool_poison, or compact markers
```

## 2026-06-22 Upstream Rebase Rollout

Rebased `codex/claude-cli-provider` onto upstream `origin/main` at
`75a70d98f` (`feat(relay): forward a stable instance id at self-provision`).
Before rebasing, the dirty Claude CLI context-pressure follow-up was validated,
committed as `451930524` locally, pushed to the private remote, and then carried
through the rebase as `7bcc52936`. The validated code head before this record
was `ff5470902`.

Backup and scratch process:

```text
backup branch: backup/claude-cli-provider-before-update-20260622-133942
scratch worktree: /tmp/hermes-rebase-preview-20260622-133954
scratch branch: codex/claude-cli-provider-rebase-preview-20260622-133954
```

Conflict decisions to preserve next time:

- `claude-cli` remains the protected private runtime. Do not remove it when
  upstream reshuffles runtime/provider helpers.
- Do not restore removed upstream `google-gemini-cli` paths just because old
  private conflict sides mention them; keep upstream removals unless the user
  asks for that runtime back.
- `hermes_cli/runtime_provider.py` must keep Claude CLI normalized as
  `provider=anthropic`, `api_mode=claude_cli`, `runtime=claude-cli`, so Hermes
  still sees Anthropic semantics while execution goes through Claude Code CLI.
- Telegram text injection should use upstream's central
  `_TEXT_INJECT_EXTENSIONS` path, which already includes HTML. Do not regress to
  private hardcoded extension sets.
- `hermes_cli/kanban_db.py` keeps the private gated skill-load behavior for
  `kanban-worker` and `multi-host-discovery`, using
  `_skill_available_at_home`, so profile-isolated workers only load resolvable
  skills.

Validation after rebase:

```text
git diff --check: passed
py_compile critical Claude/gateway files: passed
Claude CLI/provider focus matrix: 282 passed
Tool/Cron/Kanban sweep: 532 passed, 1 skipped
Gateway/Run-Agent/Compaction batch: 898 passed

After upstream fast-follow to 75a70d98f:
  Claude CLI/provider + relay focus matrix: 300 passed
  npm --workspace apps/desktop run typecheck: passed
  npm --workspace apps/desktop run test:ui: 795 passed
  node --test apps/desktop/electron/*.test.cjs apps/desktop/scripts/*.test.cjs:
    238 passed, 1 skipped
```

Desktop note:

- Upstream changed the composer attachment test surface to
  `data-slot="composer-attachments"`. The component was left unchanged; only
  the private test was adjusted in `ff5470902`.

Gateway restart and live-shaped smoke results:

```text
default gateway: running, service definition matches current install
chief_of_staff gateway: running, service definition matches current install
dashboard: running on 127.0.0.1:9119, version 0.17.0

UPDATE_20260622_REBASE_DEFAULT_TOOL_01 OK
  target telegram:990108220
  session 20260622_135159_1692f4a3
  tools terminal, write_file, read_file, search_files

UPDATE_20260622_REBASE_DEFAULT_RESUME_02 OK
  target telegram:990108220
  session 20260622_135159_1692f4a3
  same Hermes session, marker recalled

UPDATE_20260622_REBASE_CHIEF_TOOL_01 OK
  target telegram:990108221
  session 20260622_135244_cd96efd0
  tools terminal, read_file

UPDATE_20260622_REBASE_BROWSER_VISION_01 OK
  target telegram:990108222
  session 20260622_135317_5780e042
  tools browser_navigate, browser_vision, write_file, read_file
```

Claude CLI cache/context audit:

```text
default first turn:
  model claude-opus-4-8[1m], tools 31, mode=fresh
  prompt_tokens 641, completion_tokens 847
  cached_tokens 96486, cache_write_tokens 44781
  context_pressure_tokens 1386, context_pressure_source jsonl

default resume:
  mode=resume, delta_messages=1
  context_changed=False, prefix_changed=False, context_part_changes=none
  prompt_tokens 285, completion_tokens 237
  cached_tokens 12439, cache_write_tokens 13695
  context_pressure_tokens 2221, context_pressure_source jsonl

chief first turn:
  model claude-opus-4-8[1m], tools 31, mode=fresh
  prompt_tokens 639, completion_tokens 778
  cached_tokens 75641, cache_write_tokens 48573
  context_pressure_tokens 1290, context_pressure_source jsonl

browser vision auxiliary:
  task_id=auxiliary:vision, tools=0, cli_images=1
  prompt_tokens 2, completion_tokens 27
  cache_write_tokens 3498, context_pressure_tokens 2784

browser final:
  cached_tokens 154009, cache_write_tokens 7570
  context_pressure_tokens 1859

No fresh JSONL matches for:
  isCompactSummary
  isVisibleInTranscriptOnly
  function_results:
  <invoke name=
  Tool ran without output
  Hermes reconnectet
  Tools zurueckholen
  reconnecting
```

Rollout requirements still apply:

- Push only to `private` with `--force-with-lease` after this record and the
  MacBook Desktop deploy are complete. Never push this private branch to
  upstream `origin`.
- Clear `~/.hermes/.update_check` after the final rebase; `hermes --version`
  should report `Up to date`.
- Build and deploy the MacBook `/Applications/Hermes.app` from the final
  private HEAD that includes this record. The installed
  `install-stamp.json` must match that final commit and show `dirty: false`.

## 2026-06-22 Fast-Follow: Output Token Reservation

Immediately before the private push, upstream advanced from `75a70d98f` to
`a904ff172` with `fix(compress): reserve output tokens in the compaction
threshold`. This is relevant to the Claude CLI work because it improves
Hermes-native compression timing: the compaction threshold is now based on the
effective input budget after reserving `max_tokens` for provider output. That
reduces the chance that a long Opus/large-output session hits the provider
limit before Hermes compacts.

Rebase result:

```text
upstream head after fast-follow: a904ff172
validated private head before this record: 3bc71f115
origin/main...HEAD after rebase: 0 83
conflicts: none
```

Validation:

```text
git diff --check: passed
py_compile agent/context_compressor.py agent/agent_init.py
  agent/claude_cli_runtime.py agent/conversation_loop.py: passed
tests/agent/test_context_compressor.py
tests/run_agent/test_context_token_tracking.py
tests/agent/test_claude_cli_runtime.py
tests/hermes_cli/test_claude_cli_runtime_provider.py:
  200 passed, 3 warnings
```

Rollout note:

- The MacBook Desktop app was already deployed once from `ab1ff9edd`, but this
  fast-follow changes the final commit. Rebuild and redeploy the MacBook app
  again from the post-record private HEAD, then verify `install-stamp.json`
  matches the final commit and `dirty: false`.

## 2026-06-22 Claude CLI Final-Response Compression Fix

Incident:

- Long session `20260604_140855_e4e37b52` (`Medihub Pricing Discussion`) reached
  Claude CLI `context_pressure_tokens` around 550K+ while Hermes DB still showed
  all 236 messages active. The automatic post-response compression path only ran
  on tool-continuation responses, so a final-text turn could end above threshold
  without compacting. The next preflight saw only the smaller rough Hermes
  transcript estimate and did not compact before Claude resumed the fat JSONL.

Patch:

- `agent/conversation_loop.py`: shared post-response compression helper now runs
  after tool turns and after final text responses.
- `agent/turn_context.py`: Claude-CLI preflight uses the last provider
  context-pressure value as a lower bound for compression decisions.
- Targeted regression: `tests/run_agent/test_context_token_tracking.py` covers
  final-response compression from Claude-CLI `context_pressure_tokens`.

Emergency session rescue:

- Backups created:
  `~/.hermes/state.db.backup-pre-cli-compaction-20260622_164101` and
  `~/.hermes/claude_cli_sessions.json.backup-pre-cli-compaction-20260622_164101`.
- `SessionDB.archive_and_compact()` soft-archived the 236 original active rows
  (`active=0, compacted=1`) and inserted one compact live handoff row.
- Removed Claude CLI bindings for old JSONLs
  `b5915ac9-d6d5-49ff-9127-38d7d04a7f77`,
  `6cee6fcd-4b80-4a9c-ad9e-ec33d01e0212`,
  `c2b30e29-4ef1-4dad-b875-7e7baae773a8`, and
  `96de3a4c-158a-4773-9273-355393b426a7`.
- Artifact fact preserved in handoff: final HTML is
  `/Users/dio/clawd/medi/felix-presentation/OFFERS.html` and was written after
  the DB's last live row; use that file as source of truth.

## 2026-06-23 Claude CLI Native-Image Tool-Surface Stabilization

Incident:

- Image turns in the fitness-coach session alternated between a Claude CLI tool
  schema without `vision_analyze` (`tools=30`) and text follow-ups with the full
  schema (`tools=31`). That produced `context_part_changes=tools`,
  `cache_miss_reason=tools_changed`, deferred MCP tool deltas, and occasional
  visible Claude-Code wording such as `Tools reconnecten`.

Patch:

- Claude CLI main calls with a vision-capable main model now suppress
  `vision_analyze` consistently, including image turns and text follow-ups. The
  stable surface avoids image/text tool-hash churn and prevents the model from
  using auxiliary OCR/vision for current attached images.
- During validation, fresh synthetic Opus 4.8 smokes hit Claude provider 500s,
  first on image turns and then on a plain text primer. Anthropic's status page
  showed an active 2026-06-23 elevated-error incident across multiple models in
  the same window, so do not attribute those 500s to Hermes tool filtering
  without retesting after the provider incident clears.
- Runtime-status hygiene also strips/stales false `Tools reconnecten` claims.

Validation required for future edits:

- Run the targeted native-image/tool-schema tests.
- Restart Gateway and perform a real Telegram-shaped multiturn image smoke:
  image turn, text follow-up, second image/follow-up. Confirm `cli_images=1`,
  follow-ups use `mode=resume` with `delta_messages=1`, the advertised tool
  count stays stable across image/text turns, `vision_analyze` is not called for
  current attached images, and no visible reconnect/tool reconnection text
  leaks.

## 2026-06-25 Upstream Rebase

Rebase scope:

```text
upstream head: e62afaca6
old private head / backup: 26c7bb171
scratch branch: codex/claude-cli-provider-rebase-preview-20260625-115210
backup branch: backup/claude-cli-provider-before-update-20260625-115210
rebased head before this runbook record: 8698d712d
origin/main...HEAD after rebase: 0 87
```

Conflicts resolved:

- `tools/file_tools.py`: kept upstream/profile-correct tilde expansion and
  preserved the private macOS temp allowlist for Hermes-generated temp files.
- `tests/run_agent/test_run_agent.py`: combined upstream `MemoryManager`
  imports with the private Claude CLI Hermes identity bridge constants.
- `tui_gateway/server.py`: preserved upstream targeted `save_config_value()`
  writes and kept Claude CLI model switches normalized as
  `provider=anthropic`, `runtime=claude-cli`, `api_mode=claude_cli`; stale
  `base_url` is still cleared outside Claude CLI mode.
- `tools/delegate_tool.py`: kept upstream dynamic blocked-tool derivation and
  preserved explicit blocks for `browser_delegate`, `clarify`, and `memory`.

Rebase validation fixes:

- `tests/agent/test_auxiliary_client.py` now isolates aux tests from the live
  `~/.hermes/config.yaml` Claude CLI main runtime. Production behavior is
  unchanged: real aux calls still route through Claude CLI when the live main
  runtime is Anthropic + `api_mode=claude_cli`.
- `tests/test_tui_gateway_server.py` expects `browser_delegate` to be
  auto-recovered alongside `kanban` and `memory`, matching the current
  platform toolset behavior.
- `_persist_model_switch()` tolerates legacy/mock result objects without
  `api_mode` or `base_url` while preserving Claude CLI runtime normalization.

Validation:

```text
git diff --check: passed
py_compile chat/context/claude_cli/gateway/tui/file/delegate files: passed
Claude CLI focus matrix: 104 passed, 2 warnings
MCP/File/Gateway smoke matrix: 167 passed, 2 warnings
TUI/Provider/runtime matrix: 632 passed, 3 warnings
Run-agent/context/aux/compressor/vision matrix: 773 passed, 3 warnings
```

Desktop fast-follow before MacBook deploy:

- The first full Desktop UI sweep after the rebase failed in four renderer test
  files because `thread-timeline.tsx` assumed `CSS.escape()` existed in jsdom.
  Added a small selector-escape fallback so runtime browsers still use native
  `CSS.escape()` while tests/nonstandard environments do not crash.
- The preview registry now removes `hermes.desktop.sessionPreviews.v1` when the
  registry is empty instead of persisting `{}`. This matches the intended "no
  preview record" state and fixed the preview-routing regression.
- Desktop validation after the fast-follow:

```text
npm --workspace apps/desktop run --silent typecheck: passed
targeted failed UI files: 21 passed
npm --workspace apps/desktop run --silent test:ui: 112 files, 869 tests passed
node --test apps/desktop/electron/*.test.cjs apps/desktop/scripts/*.test.cjs:
  263 passed, 1 skipped
```

Rollout requirements:

- Push only `codex/claude-cli-provider` to `private` with `--force-with-lease`.
  Never push this private branch to upstream `origin`.
- Restart all configured Gateway profiles, including both `default` and
  `chief_of_staff`; multibot profile processes are intentional Hermes
  architecture and must not be deleted to "deduplicate" them.
- Run real Telegram smoke turns after restart: default text, default tool/image
  turn, resume check, and chief-of-staff text/tool smoke.
- Rebuild and deploy the MacBook Desktop app from the final private HEAD that
  includes this record. Verify the installed `install-stamp.json` matches that
  commit and `dirty: false`.

Live rollout verification:

```text
default gateway PID after restart: 97341
chief_of_staff gateway PID after restart: 97388
hermes --version: upstream e62afaca, local a6037acb (+88 carried commits),
  Up to date
```

Synthetic Telegram-shaped smokes through the running Gateway:

```text
CLI_UPDATE_SMOKE_20260625_01: OK
  tools: terminal, write_file, read_file, search_files
  first turn: mode=fresh, tools=30, cwd=/Users/dio/clawd
  response: cached_tokens=84442, cache_write_tokens=53988,
    context_pressure_tokens=2249, context_pressure_source=jsonl

CLI_UPDATE_RESUME_20260625_01: OK
  same session_id=20260625_121607_48138767
  mode=resume, delta_messages=1, context_changed=False,
    prefix_changed=False, prompt_chars=163
  response: cached_tokens=40117, cache_write_tokens=25032,
    context_pressure_tokens=3147, context_pressure_source=jsonl

CLI_UPDATE_VISION_SMOKE_20260625_01: OK
  tools: browser_navigate, browser_vision, write_file
  main prompt_chars=347
  vision auxiliary: input_format=stream-json, tools=0, cli_images=1,
    prompt_chars=120
  response: cached_tokens=157251, cache_write_tokens=8180,
    context_pressure_tokens=2971
  no fresh `data:image` prompt bloat found in logs

CLI_UPDATE_NEW_SESSION_20260625_01: OK
CLI_UPDATE_NEW_SESSION_RESUME_20260625_01: OK
  after /new: first task mode=fresh, follow-up mode=resume,
    delta_messages=1, context_changed=False, prefix_changed=False

CLI_UPDATE_SKILLS_SMOKE_20260625_01: OK
  tools: skills_list, skill_view
  observed: 133 skills in 24 categories; skill_view(hermes-agent) loaded

CHIEF_UPDATE_SMOKE_20260625_01: OK
  profile: chief_of_staff
  tools: terminal, write_file, read_file
  separate profile state and separate
    ~/.hermes/profiles/chief_of_staff/claude_cli_sessions.json
  request: mode=fresh, tools=30, cwd=/Users/dio/clawd, cli_effort=high
  response: cached_tokens=118632, cache_write_tokens=48928,
    context_pressure_tokens=1660
```

Observed non-blockers:

- `Session DB flush cursor invalid after message repair` appeared during
  Claude CLI internal tool shadow-persist. This is the documented recovery
  path that preserves final assistant/tool audit rows after message repair.
- `chief_of_staff` logged WhatsApp as unpaired after restart. Telegram connected
  and the chief synthetic Telegram smoke passed; this is not a Claude CLI or
  multibot regression.

## 2026-07-03 Upstream Rebase Preview

Rebase scope:

- Started from clean private branch `codex/claude-cli-provider` at `41448689f`.
- Pushed backup branch
  `backup/claude-cli-provider-before-update-20260703-112406` to `private`.
- Rebasing was done in scratch worktree
  `/tmp/hermes-rebase-preview-20260703-112406` on branch
  `codex/claude-cli-provider-rebase-preview-20260703-112406`.
- Target upstream was `origin/main` at `1c4cc00f7`. Do not treat this preview
  as live until the scratch branch is fast-forwarded/force-with-lease pushed to
  `private`, gateways are restarted, and MacBook Desktop is redeployed.

Important conflict resolutions:

- Preserved Claude CLI provider invariants: Anthropic `api_mode=claude_cli`,
  Hermes system prompt through `--system-prompt`, MCP tools through Hermes,
  follow-ups through `--resume`, normal follow-ups with `delta_messages=1`,
  no full-history replay, no `data:image` text prompt bloat, and task-scoped
  aux sessions.
- `agent/conversation_loop.py` and `agent/turn_context.py`: kept upstream
  post-response/final-answer compression helpers while preserving our
  `conversation_history_after_compression(...)` rebasing so DB/session history
  does not become stale after compaction.
- `tui_gateway/server.py`: kept upstream `browser_delegate` recovery and kept
  private TUI/Desktop `project` toolset folding; tests now expect
  `["browser_delegate", "kanban", "memory", "project"]`.
- `gateway/run.py`: restored upstream markdown-capable terminal progress blocks
  completely (`_code_block_full` + `_code_block_short`) while keeping the
  private fallback `_terminal_command_preview` for non-codeblock adapters.
- Desktop split hook structure stays upstream-native; do not resurrect the old
  monolithic `apps/desktop/src/app/session/hooks/use-prompt-actions.ts`.
- Desktop tests were updated for upstream behavior that is now intentional:
  pane width overrides persist, browser target titles include the URL path,
  and model settings mocks must include optional MoA config functions.

Scratch validation:

```text
git diff --check: passed
py_compile core agent/gateway/tui files: passed
Claude CLI runtime/tool-proxy/aux/provider: 363 passed
Compression/context tracking matrix: 292 passed
Gateway/TUI/browser_delegate/run_agent matrix: 1091 passed
Desktop typecheck: passed
Desktop renderer UI: 144 files, 1165 tests passed
Desktop Electron/platform tests: 291 passed, 1 skipped
```

Scratch dependency note:

- The rebased upstream Desktop requires newer npm dependencies than the old
  live checkout had installed (`@codemirror/*`, `fflate`, MoA settings support,
  etc.). In scratch, `npm ci --ignore-scripts --no-audit` was required before
  Desktop tests. After the live branch is updated, run `npm ci` or equivalent
  dependency refresh before building/deploying the MacBook Desktop bundle.

Rollout still required after this preview:

- Commit the scratch validation fixes and this runbook record.
- Move `codex/claude-cli-provider` to the validated scratch HEAD.
- Push only to `private` with `--force-with-lease`; never push to upstream
  `origin`.
- Refresh live checkout dependencies, restart both default and
  `chief_of_staff` gateways, then run real Telegram smokes for text, tool,
  resume/delta, `/new`, image/browser vision, skills, and chief-of-staff.
- Rebuild and deploy the MacBook Desktop app from the final private HEAD and
  verify `/Applications/Hermes.app/Contents/Resources/install-stamp.json`
  matches that commit with `dirty: false`.

## 2026-07-03 Security/Desktop Fast-Follow Rebase

The first 2026-07-03 preview above was validated and temporarily rolled out,
but upstream advanced again before the update cycle was closed. A second
scratch rebase was done before final rollout so the private branch also carries
the newer upstream security, browser, dashboard, delegate, and desktop fixes.

Rebase scope:

- Scratch worktree:
  `/tmp/hermes-rebase-preview-20260703-122437`
- Scratch branch:
  `codex/claude-cli-provider-rebase-preview-20260703-122437`
- Target upstream after the final fetch: `origin/main` at `7485fe060`
- Result before this record: `91` private commits ahead, `0` commits behind
  `origin/main`
- Both fast-follow rebases completed without conflicts.

Upstream updates included in this fast-follow:

- Gateway queued/native-image session-key fixes.
- Desktop messaging-session polling and link-title destroyed-window guard.
- Windows update self-healing for half-updated venvs.
- Dashboard/API sensitive-file and media-path hardening.
- Browser private-page input guards.
- Removal of model-controlled delegate ACP transport.
- Matrix dispatch failure isolation.

Private invariants rechecked after the fast-follow:

- Claude CLI remains an Anthropic provider runtime (`api_mode=claude_cli`), not
  a replacement Hermes agent loop.
- Main turns still pass Hermes' system prompt through `--system-prompt`; tools
  still flow through Hermes MCP with `ToolSearch`, strict MCP config, and
  `mcp__hermes__*`.
- Follow-ups still use Claude CLI resume with normal `delta_messages=1`
  behavior; no full-history replay is expected on healthy follow-ups.
- Opus 4.6/4.7/4.8 normalization still appends `[1m]` unless explicitly
  disabled.
- Claude CLI image turns still avoid `data:image` prompt bloat and keep native
  image routing through structured/hydrated image input.
- Auxiliary/title/compression calls remain task-scoped; title failures should
  stay out of user-visible Telegram messages.
- Desktop MacBook deploy remains mandatory after this backend update.

Scratch validation after the final fast-follow:

```text
py_compile Claude CLI / gateway / dashboard / delegate / browser files: passed
Claude CLI runtime/tool-proxy/aux/title/pricing/provider: 409 passed
Gateway native-image/session/TUI/progress/API media matrix: 453 passed
Dashboard update/security/browser/delegate/matrix matrix: 467 passed, 2 warnings
Run-agent/provider/context/compression matrix: 549 passed
Desktop typecheck: passed
Desktop renderer UI: 144 files, 1165 tests passed
Desktop Electron/platform tests: 322 passed, 1 skipped
```

The two warnings were dependency deprecation warnings from the Matrix tests, not
Claude CLI, Gateway, Desktop, or security regressions.

Rollout requirements from this final scratch head:

- Move the live `codex/claude-cli-provider` branch to the validated scratch
  head.
- Push only to `private` with force-with-lease. Never push this branch to
  upstream `origin`.
- Refresh live npm dependencies after the move.
- Restart both default and `chief_of_staff` gateways.
- Rebuild/deploy MacBook Desktop and verify the installed stamp matches the new
  private HEAD with `dirty: false`.
- Run synthetic and real Telegram smokes, including resume/delta, image/browser
  vision, skills, and chief-of-staff, then append the live rollout result below.

Live rollout verification:

```text
validated runtime head: 9b9d9583928e459aaa7ce6c4f92ba696571ac2c0
private backup branch:
  backup/claude-cli-provider-before-fastfollow-20260703-123527
private push:
  codex/claude-cli-provider -> private/codex/claude-cli-provider
  followed by this runbook-only rollout record

default gateway PID after restart: 60874
chief_of_staff gateway PID after restart: 61921
MacBook Desktop installed stamp:
  commit=9b9d9583928e459aaa7ce6c4f92ba696571ac2c0
  branch=codex/claude-cli-provider
  dirty=false
```

Live checkout validation after moving the branch:

```text
npm ci --no-audit: passed
py_compile core Claude CLI / gateway files: passed
Focused Claude CLI/Gateway tests: 413 passed
Desktop typecheck: passed
Live security/gateway matrix: 488 passed, 2 warnings
Desktop production build: passed
Electron dir package for mac-arm64: passed
MacBook deploy to /Applications/Hermes.app: passed
```

The two warnings were Matrix dependency deprecation warnings.

Synthetic Gateway smokes after restart:

```text
CLI_POST_FASTFOLLOW_SMOKE_20260703_01: OK
  tools: terminal, write_file, read_file, search_files, skills_list
  note: cwd/repo reported as /Users/dio/Clawd because that is the active
    Hermes workspace, not the hermes-agent repo.

CLI_POST_FASTFOLLOW_RESUME_20260703_01: OK
  same session_id=20260703_121856_2def2c2a
  request: mode=resume, delta_messages=1, prompt_chars=283,
    context_changed=False, prefix_changed=False
  response: cached_tokens=74609, cache_write_tokens=20204,
    context_pressure_tokens=14474

CLI_POST_FASTFOLLOW_BROWSER_20260703_01: OK
  tools: browser_navigate, browser_vision, write_file, read_file
  main request: mode=resume, delta_messages=1, prompt_chars=481,
    input_format=text, context_changed=False, prefix_changed=False,
    cli_images=0
  auxiliary vision request: task_id=auxiliary:vision, input_format=stream-json,
    tools=0, cli_images=1, prompt_chars=140
  response: cached_tokens=215608, cache_write_tokens=6720,
    context_pressure_tokens=16581, cache=97%
  no `data:image` prompt bloat found in the fresh log window

CHIEF_POST_FASTFOLLOW_SMOKE_20260703_01: OK
  tools: terminal, write_file, read_file
  request: mode=resume, delta_messages=1, prompt_chars=313
  one-time context_changed=True because the chief tool schema changed during
    this upstream update
  response: cached_tokens=149317, cache_write_tokens=75652,
    context_pressure_tokens=15244
```

Real Telegram image turn observed after rollout:

```text
message: "Pistaciova z mali ami torta este" with 1 attached image
session: 20260629_210549_7eb906
request: mode=resume, delta_messages=5, prompt_chars=1452,
  input_format=stream-json, cli_images=1, context_changed=False
tools observed: execute_code, text_to_speech
delivery: streamed content already delivered, normal final send suppressed
response: cached_tokens=316279, cache_write_tokens=187813,
  context_pressure_tokens=116300, cache=63%
fresh log window: no `data:image` prompt bloat
```

This real turn was expensive because it used an old high-context group thread
and produced a very long Opus response. That is distinct from the CLI transport
bug class this runbook defends against: the request did not fall back to
full-history replay because of our provider path, did not lose native image
routing, and did not inline base64 image data into the text prompt.

Restart caution from this rollout:

- The default gateway had an active real Telegram image turn when
  `hermes gateway restart` was issued. The drain waited 180s, then interrupted
  the running Claude CLI call. Hermes auto-resumed and eventually completed the
  user-visible turn, but an orphaned Claude subprocess remained and had to be
  terminated manually after the gateway reported no active task.
- Before future restarts, check for active user turns and for running
  `^claude --output-format stream-json` processes. If a real turn is active,
  prefer waiting for completion unless the user explicitly wants interruption.
- After this restart, a default background review patched
  `~/.hermes/skills/productivity/fitness-coach/SKILL.md` outside this repo.
  That is not part of the hermes-agent branch and was not committed here.

Post-rollout status:

- No Claude CLI subprocesses were left running after the synthetic smokes.
- Default and `chief_of_staff` profiles are separate, intentional Hermes
  multibot processes. Do not delete one to "deduplicate" them.
- The MacBook Desktop app was rebuilt and deployed from the validated runtime
  head. Runbook-only commits after the deploy do not require a Desktop rebuild,
  but any backend or Desktop code rebase must repeat the deploy step.

## 2026-07-04 Context/Compression Upstream Rebase

This update was done because upstream advanced again with context/compression,
prompt-cache, tool-call repair, image/vision, Telegram reconnect/shutdown,
Desktop Capabilities/MCP, console/dashboard, security, custom provider/reasoning,
cron/secret-scope, and optional `security/unbroker` work. The goal was to take
upstream's newer context compressor behavior while defending the private Claude
CLI provider path.

Rebase scope:

```text
backup branch pushed to private:
  backup/claude-cli-provider-before-update-20260704-200918
scratch worktree:
  /tmp/hermes-claude-cli-rebase-20260704-200918
scratch branch:
  scratch/claude-cli-rebase-20260704-200918
target upstream:
  origin/main at 7203898ce47c9ab90e64866d6cff0e6e9ad8d1cc
validated private head:
  1586d4baa520a13a157e750ab1988f0c350bd7d5
result after final fetch:
  95 private commits ahead, 0 commits behind origin/main
```

Important conflict resolutions:

- `agent/auxiliary_client.py`: kept upstream's task fallback
  (`auxiliary_task=task or "vision"`) and preserved the private runtime
  credential/API-mode forwarding (`explicit_base_url`, `explicit_api_key`,
  `api_mode=rpc_api_mode`). This protects title, vision, and compression aux
  calls from silently falling back to the wrong runtime.
- `tests/test_hermes_constants.py`: kept upstream's compact model wording while
  preserving `max` as official and `xhigh` as a compatibility alias.
- `apps/desktop/.../toolset-config-panel.test.tsx`: kept the private
  `pointerType: "mouse"` Radix stability path.
- `tests/tools/test_kanban_tools.py`: added a fixture reset for gateway session
  ContextVars before env-based test setup. This is test isolation only; runtime
  Kanban behavior was not changed.
- `apps/desktop/src/app/settings/model-settings.test.tsx`: updated mocks and
  React Query wrapping after upstream ModelSettings began importing
  `useHermesConfigRecord` and profile-routing helpers.

Private invariants rechecked during this rebase:

- Claude CLI remains an Anthropic provider runtime (`api_mode=claude_cli`), not
  a second Hermes agent loop.
- Hermes still owns system prompt assembly, memory, skills, tool definitions,
  approvals/guardrails, checkpoints, compression policy, and SQLite session
  history. Claude CLI is only the model transport.
- Main turns still use Hermes system prompt through `--system-prompt`, Hermes
  MCP tools through `ToolSearch`/strict MCP/`mcp__hermes__*`, and normal
  follow-ups through `--resume` with `delta_messages=1`.
- Claude CLI context pressure still feeds Hermes compression. Upstream
  compressor changes were kept, but the private post-response/final-response
  pressure bridge and history rebasing must remain in place.
- Structured image routing remains native: image turns use `stream-json`
  image blocks and `cli_images=N`; no `data:image` text prompt bloat should
  appear in fresh runtime logs.
- Auxiliary title/vision/compression sessions remain task-scoped. Title remains
  cheap Haiku where configured, and title failures must not leak into Telegram
  user-visible responses.
- Default and `chief_of_staff` remain intentional separate Hermes profile
  gateways with separate sessions, memories, logs, and Claude CLI bindings.

Scratch validation:

```text
py_compile critical Claude CLI/gateway files: passed
Claude CLI/aux/title/compression/provider/gateway matrix: 760 passed, 2 warnings
Context/compression/prompt-cache/message-repair/image/vision matrix: 456 passed
Gateway/Telegram/MCP/Cron/Kanban matrix: 1203 passed, 1 skipped, 4 warnings
npm ci --no-audit: passed
Desktop typecheck: passed
Desktop renderer UI: 146 files, 1179 tests passed
Desktop Electron/script tests: 322 passed, 1 skipped
```

Productive checkout validation after moving the branch:

```text
npm ci --no-audit: passed
py_compile critical Claude CLI/gateway files: passed
Focused provider/runtime smoke tests: 90 passed
Desktop typecheck: passed
Desktop production build: passed
Electron dir package for mac-arm64: passed
MacBook deploy to /Applications/Hermes.app: passed
```

Gateway rollout:

```text
private push:
  codex/claude-cli-provider -> private/codex/claude-cli-provider
default gateway PID after restart:
  40616
chief_of_staff gateway PID after restart:
  41104
hermes --version after final fetch:
  Hermes Agent v0.18.0 (2026.7.1)
  upstream 7203898c
  local 1586d4ba (+95 carried commits)
  Up to date
```

Live Gateway smokes after restart:

```text
POST_REBASE_CLI_TEXT_SMOKE_20260704: OK
  mode=resume, delta_messages=1, prompt_chars=369, input_format=text
  context_changed=True, prefix_changed=False
  note: first post-update turn had expected system-context change
  response: cached_tokens=46573, cache_write_tokens=36228,
    context_pressure_tokens=8800, context_pressure_source=jsonl

POST_REBASE_CLI_RESUME_SMOKE_20260704: OK
  same session_id=20260703_183947_2e5a2c27
  mode=resume, delta_messages=1, prompt_chars=178, input_format=text
  context_changed=False, prefix_changed=False
  response: cached_tokens=62890, cache_write_tokens=3687,
    context_pressure_tokens=9271, context_pressure_source=jsonl

POST_REBASE_CLI_IMAGE_SMOKE_20260704: OK
  same session_id=20260703_183947_2e5a2c27
  Image routing: native (model supports vision)
  Claude CLI main call suppressed vision_analyze for direct model vision
  mode=resume, delta_messages=1, prompt_chars=284,
    input_format=stream-json, cli_images=1
  context_changed=False, prefix_changed=False
  response: cached_tokens=192433, cache_write_tokens=8856,
    context_pressure_tokens=13926, context_pressure_source=jsonl
  no `data:image` found in relevant runtime logs

CHIEF_POST_REBASE_SMOKE_20260704: OK
  profile=chief_of_staff
  mode=resume, delta_messages=1, prompt_chars=269, input_format=text
  context_changed=False, prefix_changed=False
  response: cached_tokens=168132, cache_write_tokens=83495,
    context_pressure_tokens=15934, context_pressure_source=jsonl
```

Chief also spawned an auxiliary/title-style follow-up with a stale old aux
binding after the main smoke. It resumed as a separate auxiliary task, not as
the main Telegram session, and does not change the main CLI parity result. If
future audits see repeated expensive aux resumes, inspect task-scoped aux
binding eviction before changing main-turn behavior.

MacBook Desktop deployment:

```text
previous installed MacBook app version:
  0.17.0
new installed MacBook app version:
  0.17.0
installed stamp:
  commit=1586d4baa520a13a157e750ab1988f0c350bd7d5
  branch=codex/claude-cli-provider
  dirty=false
MacBook app process after deploy:
  /Applications/Hermes.app/Contents/MacOS/Hermes
```

The Desktop package still reports version `0.17.0` even though the CLI reports
Hermes Agent `v0.18.0`. Do not bump that package version blindly during update
work; use `install-stamp.json` as the authoritative private build identity.

## 2026-07-05 Fable / Claude Code policy-block fix

Fable (`~/.hermes/profiles/fabulator`, model `claude-fable-5`) is not a
separate runtime. Keep it on the normal Claude CLI adapter: Hermes system prompt
via `--system-prompt`, tool-enabled calls via `ToolSearch` +
`mcp__hermes__*`, with Hermes still owning tools and memory. Do not add
Fable-specific provider routing or automatic Opus fallback unless the profile
explicitly configures fallback providers. Runtime exception: Fable follow-ups
must not use plain Claude CLI `--resume` until Claude Code's false AUP behavior
is fixed; Hermes should resume with `--fork-session` so Claude Code continues
from the previous transcript with a new session ID instead of replaying the
full Hermes history.

Observed failure: Claude Code can reject a Fable turn with Anthropic AUP text
like "unable to respond ... Usage Policy" / "violative cyber content". Before
the fix this classified as retryable `unknown`, so Hermes returned a generic
API failure without appending an assistant message. The session then persisted
as `user -> assistant -> user -> user...`, and the next turn's role-repair path
merged user prompts into a larger, worse request.

Current invariant:

- `agent/error_classifier.py` classifies the Claude Code AUP wording as
  `content_policy_blocked`, `retryable=False`, `should_fallback=True`.
- `agent/conversation_loop.py` stores the visible terminal safety-block
  response as an assistant message before persisting the session.
- Fable's profile `SOUL.md` should allow small, bounded Hermes-tool
  verification and Hermes-native orchestration while still forbidding broad
  Fable-side execution, external sends, payments, and cron jobs. The profile
  pins normal `delegate_task` children to Opus 4.8 and keeps browser-heavy work
  on `browser_delegate` / OpenAI Codex GPT 5.5. This is a profile/config policy,
  not a Fable-specific runtime fork: Fable remains the Claude CLI main model,
  Hermes still owns tools, and child model selection stays in config instead
  of being model-selectable per tool call.
- If this area changes, rerun at least:

```text
.venv/bin/pytest -q tests/agent/test_error_classifier.py::TestClassifyApiError::test_claude_code_usage_policy_block_content_policy_blocked \
  tests/run_agent/test_run_agent.py::TestRetryExhaustion::test_content_policy_exception_closes_turn_with_assistant
.venv/bin/pytest -q tests/agent/test_error_classifier.py tests/run_agent/test_18028_content_policy_blocked.py tests/run_agent/test_run_agent.py::TestRetryExhaustion
.venv/bin/pytest -q tests/agent/test_claude_cli_runtime.py
```

Status after this rollout:

- Productive branch `codex/claude-cli-provider` is clean.
- Validated runtime/deployed Desktop head:
  `1586d4baa520a13a157e750ab1988f0c350bd7d5`.
- Later runbook-only commits on `private/codex/claude-cli-provider` do not
  require a Desktop rebuild unless backend or Desktop code changes.
- `origin/main` is only fetched/tracked. No private commits were pushed to
  upstream.
- Default and `chief_of_staff` gateways are running after restart.
- MacBook Desktop was rebuilt and redeployed from the validated private head.

## 2026-07-06 - `claude2` Secondary Claude Account Profile

`claude2` was created with `hermes profile create claude2 --clone-from default`
to run the same Hermes/Claude-CLI stack against a second Claude subscription
account while keeping all persisted state profile-scoped.

Current invariant:

- The second account token lives only in `~/.hermes/profiles/claude2/.env` as
  `ANTHROPIC_TOKEN`; `ANTHROPIC_API_KEY` should stay blank for this profile.
- Direct Claude Code token mapping and Hermes routing were validated:
  `hermes --profile claude2 chat -q "Antworte exakt mit: claude2-ok"` returned
  `claude2-ok`.
- MacBook Desktop profile routing was validated: TUI session
  `20260706_152135_0d8b47` wrote to the `claude2` state DB, not to `default`.
- Do not start a separate long-lived `claude2` gateway unless the profile's
  external platform/channel secrets are intentionally separated. For Desktop
  use, the profile switcher/global remote path is enough.

Follow-up Fable observation in `claude2`:

- Opus turns in `20260706_152135_0d8b47` worked normally.
- After switching that chat to `claude-fable-5`, one short follow-up worked,
  then the next benign follow-up (`und jetzt?`) was rejected by Claude Code's
  Anthropic Usage Policy filter and stored as a visible safety-block assistant
  message.
- A fresh Fable TUI session (`20260706_152509_831857`) also answered once, then
  a benign resume follow-up (`bist du immer noch da?`) hit the same provider
  safety block.
- This means the 2026-07-05 policy-block persistence fix is live: Hermes
  classifies the provider error as `content_policy_blocked` and appends an
  assistant message, so the session does not degrade into `user -> user` role
  alternation. It does **not** mean Hermes has solved Claude Code/Fable's false
  positive itself.
- Current suspected trigger is Fable through Claude CLI `--resume` after either
  a tool-bearing turn or an in-place model switch/role repair. This is not
  `claude2` auth, gateway, Desktop, or profile-routing failure.
- Runtime mitigation added after this finding: Fable resumes stay tool-less.
  Hermes suppresses direct Fable tool schemas in `build_api_kwargs`, appends a
  short Fable system policy, and keeps follow-ups on Claude CLI `--resume`
  plus `--fork-session` with the efficient delta prompt (`delta_messages=1`).
  For obvious tool turns, `agent/fable_tool_router.py` spawns an internal Opus
  child agent with the normal Hermes MCP tools, captures its concise report,
  injects that report into the current API-only user message, and then lets
  Fable produce the final answer without seeing or executing tool schemas.
  This preserves the Claude-Code resume/cache path for Fable text while moving
  fragile MCP execution to Opus. If a tool-less fork-resume still returns the
  AUP block, Hermes deletes only that Claude-CLI binding and retries once fresh
  as a last resort. Because that first fork-resume can emit transient
  refusal/error text before the successful fresh recovery, Hermes suppresses
  live text streaming for the risky Fable resume attempt and only streams the
  recovery/final response. Claude-CLI Hermes MCP tool calls/results are logged
  as individual `tool_call` / `tool_result` events with tool names and IDs but
  without arguments or result bodies.
- Regression coverage:
  `tests/agent/test_fable_tool_router.py`,
  `tests/agent/test_claude_cli_runtime.py::test_runtime_fable_toolless_resume_uses_fork_session_delta`,
  `tests/agent/test_claude_cli_runtime.py::test_runtime_fable_tool_enabled_followup_uses_fresh_session`,
  `tests/agent/test_claude_cli_runtime.py::test_runtime_fable_fork_resume_policy_block_retries_once_fresh`
  and
  `tests/agent/test_claude_cli_runtime.py::test_runtime_non_fable_resume_policy_block_is_not_retried`.

## 2026-07-12 - Fabulous Transactional Direct MCP

The `fabulous` profile now uses Fable directly with the normal Hermes MCP tool
surface. This replaces the mandatory Fable -> Opus controller for routine tool
turns while keeping Opus available only after an explicit user choice.

Profile-scoped configuration:

```yaml
HERMES_FABLE_TOOL_ROUTER: 1
HERMES_FABLE_TRANSACTIONAL_MCP: 1
HERMES_FABLE_RESUME: 0
HERMES_FABLE_CONTROLLER: 0
HERMES_FABLE_TOOL_WORKER_MODEL: claude-opus-4-8
```

Runtime policy:

- A fresh Fable turn creates the initial Claude session normally.
- Transactional resume/fork remains implemented and regression-tested, but the
  `fabulous` production profile currently sets `HERMES_FABLE_RESUME: 0`.
  Anthropic's Fable subscription policy began rejecting every continued
  Desktop Claude-CLI session as cyber content, including a plain second text
  turn. Both `--resume --fork-session` and normal `--resume` reproduced the
  block, while fresh requests with the same system prompt and tool surface
  succeeded.
- With resume disabled, each turn sends the complete Hermes conversation to a
  fresh Claude session. Anthropic prompt caching still reuses the stable system
  prompt, tool schema, and unchanged conversation prefix; this is not an
  uncached replay. A three-turn Desktop validation measured 98%, 98%, and 96%
  cache reads, and the final turn executed `write_file` successfully.
- If Anthropic stops rejecting continued Fable sessions, setting
  `HERMES_FABLE_RESUME: 1` restores delta-only resume and transactional forks.
- In resume mode, the request sends only the new Hermes message delta. The
  stable system prompt, prior transcript, and Claude prompt cache remain owned
  by the parent session.
- A successful child session is atomically saved as the new active binding.
- An Anthropic Usage Policy refusal never deletes the parent binding and never
  retries the full Hermes history in a fresh Claude session. Hermes advances its
  sent-message checkpoint past the refused user turn, keeps the parent Claude
  session active, and returns a visible choice to retry Fable, select Opus for
  that one turn, or continue with a different Fable request.
- Replying exactly `Opus` after that visible refusal runs the existing Opus tool
  worker against the refused request. Opus activity remains visible through the
  existing worker status relay, and the Opus result is returned directly for
  that turn; Fable is not called again. The next ordinary Fable turn absorbs
  the visible `Opus` control turn and response as a small safe delta. Opus is
  never selected automatically.
- If Claude reports the rejected fork session id, Hermes deletes that child
  JSONL while explicitly protecting the parent transcript.

Live validation before rollout used the real Fabulous system prompt, all 39
available Hermes MCP tools, and a session measured by Claude `/context` from
328.7k through 355.9k active tokens. Five successful transactional forks kept
every parent transcript byte-identical. A concentrated educational-biology turn
produced a real Fable AUP refusal in a separate child; the next safe fork resumed
from the unchanged parent, used MCP tools, preserved cache reuse, edited and
verified an HTML artifact, and survived a new runtime/client attach.

Required regression tests:

```text
tests/agent/test_fable_tool_router.py
tests/agent/test_claude_cli_runtime.py::test_runtime_transactional_fable_tool_followup_forks_and_promotes
tests/agent/test_claude_cli_runtime.py::test_runtime_transactional_fable_refusal_preserves_parent_and_skips_failed_turn
tests/run_agent/test_run_agent.py::TestRetryExhaustion::test_content_policy_exception_closes_turn_with_assistant
```

## 2026-07-06 - Nested `hermes chat` Guard for Agent Terminal Runs

Observed failure: during Recraft logo exploration, the active Hermes agent
wrote `run_explore.sh` that generated each image variant by running
`hermes chat -q ...` from the terminal. That made one fresh Hermes/Claude CLI
session per variant under `/private/tmp` and one Recraft MCP handshake per
variant. The actual Recraft MCP bridge worked, but the orchestration was wrong:
it bypassed the active Gateway turn's session/context/tool-progress/memory
ownership and produced noisy Claude/Recraft session churn.

Current invariant:

- Inside a live Gateway (`_HERMES_GATEWAY=1`), model-controlled `terminal`
  commands must not start nested Hermes agent sessions with `hermes chat`,
  `python -m hermes_cli.main chat`, `hermes -z`, or `--oneshot`.
- The guard belongs in `tools/terminal_tool.py`, not in global CLI startup.
  Native Hermes internals, especially Kanban dispatcher workers that spawn
  scoped `hermes -p <profile> chat -q ...` subprocesses directly, must keep
  working.
- Safe diagnostics remain allowed from terminal, for example
  `hermes mcp test recraft`, `hermes gateway status`, and other non-chat
  Hermes commands.
- Image-generation loops should make structured Hermes tool calls in the
  active turn (`mcp__hermes__mcp_recraft_*` through the bridge) or use native
  Hermes delegation, never shell out to fresh Hermes chats for each variant.

Regression coverage lives in
`tests/hermes_cli/test_gateway_restart_loop.py::TestTerminalToolGatewayLifecycleGuard`.

## 2026-07-12 Upstream Rebase

This update rebased the private branch onto upstream `7b5ba2054` in scratch
worktree `/tmp/hermes-claude-cli-rebase-20260712-223320`. The pre-update head
was preserved and pushed privately as
`backup/claude-cli-provider-before-update-20260712-223320`.

Important conflict decisions:

- Upstream centralized non-streaming provider dispatch in
  `agent/chat_completion_helpers.py`. Claude CLI now plugs into that shared
  dispatch instead of restoring the old parallel branch. The Claude path still
  creates `ClaudeCliRuntime` with the Hermes workspace CWD/toolsets, starts the
  parent-tool proxy around tool-enabled calls, forwards MCP progress as
  liveness, and uses Hermes stream-consumer semantics.
- Model switching keeps upstream's fail-loud base-URL validation, but
  `api_mode=claude_cli` normalizes the runtime provider to `anthropic` and
  clears the API base URL.
- Preflight compression keeps upstream Codex app-server native-compaction
  behavior. For Claude CLI only, the last provider context pressure remains a
  lower bound over the rough Hermes estimate before deciding whether Hermes
  compression should run.
- Upstream's profile-aware, read-only delegation config loader is retained.
  A trusted parent agent `_delegation_config_override` takes precedence so the
  `fabulous` Fable -> Opus -> Codex route survives nested delegation without
  falling back to another profile's provider.
- Upstream Desktop profile/workspace helpers were retained while preserving
  private profile routing and remote-workspace behavior. Desktop's TypeScript
  Electron tests now run through the repository's `tsx` loader under Node 22;
  direct `node --test *.ts` could not resolve extensionless TypeScript imports.
- Upstream schema version `20`, compact session rows, resume-picker filtering,
  adapter lookup, and display-suppression behavior were retained while keeping
  Claude-CLI replay sanitization and shadow-row hygiene.

Scratch validation before rollout:

```text
Claude CLI / compression / Fable / gateway focused matrix: 402 passed
MCP bridge matrix: 10 passed
Delegation matrix: 157 passed
Broad provider/session/background/TUI matrix: 1495 passed, 1 skipped
Desktop typecheck: passed
Desktop renderer UI: 158 files, 1264 tests passed
Desktop Electron/platform: 320 passed, 1 skipped
Desktop production build: passed
```

The productive branch, gateways, live Telegram turns, and MacBook Desktop
deployment must still be validated after moving the branch. Do not describe
this scratch result as rolled out until those steps are complete.

Rollout completed later on 2026-07-12:

```text
productive/private head: 42ea55b2672fd0761ad7b76cefb6d00dd066d9d8
default gateway PID: 50291
chief_of_staff gateway PID after service-definition refresh: 73840
fabulator gateway PID: 51716
fabulous gateway PID: 52323
dashboard PID: 54733
MacBook Desktop stamp: commit=42ea55b2672f..., dirty=false
```

Live synthetic Telegram-shaped validation:

```text
POST_REBASE_FRESH_20260712_A OK
  session=20260712_231844_51ac4a6a
  mode=fresh, delta_messages=2, prompt_chars=231
  model=claude-opus-4-8[1m], tools=51
  cached_tokens=92441, cache_write_tokens=46756
  context_pressure_tokens=1384, context_pressure_source=jsonl

POST_REBASE_RESUME_20260712_B OK
  same Hermes and Claude CLI session
  mode=resume, delta_messages=1, prompt_chars=116
  context_changed=False, prefix_changed=False
  cached_tokens=10317, cache_write_tokens=13955
  context_pressure_tokens=2238, context_pressure_source=jsonl

POST_REBASE_IMAGE_20260712 OK
  session=20260712_232119_518847f5
  mode=fresh, input_format=stream-json, cli_images=1
  prompt_chars=199, native vision_analyze suppression active
  cache=20040/22673 (88%), context=10565
```

The SQLite flush-cursor recovery warning appeared during the tool turn, but a
direct DB audit confirmed that both user turns, native tool results,
Claude-CLI shadow audit rows, and both assistant finals were persisted. The
shadow rows remain audit-only and are excluded from replay as intended.

Telegram profile ownership: `fabulator` and `fabulous` share the same Telegram
bot token, so only one profile may poll it. Telegram is intentionally disabled
in `~/.hermes/profiles/fabulator/config.yaml` and enabled in
`~/.hermes/profiles/fabulous/config.yaml`. Both profile gateways may remain
running: `fabulator` serves no messaging platform and continues only for cron
work, while `fabulous` owns the Telegram poller. Do not re-enable Telegram in
`fabulator` unless it first receives a distinct bot token.
