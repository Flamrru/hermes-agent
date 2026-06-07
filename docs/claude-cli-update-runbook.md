# Claude CLI Patch Update Runbook

This repo carries a private Claude Code CLI routing patch for Hermes.

The goal is:

- Keep Hermes close to upstream.
- Keep Claude CLI support isolated behind adapter/runtime code.
- Preserve token efficiency: no full-history replay, no base64 image prompts, task-scoped auxiliary sessions.
- Never push this private patch to upstream Hermes.

## Current State Snapshot

Last curated update: 2026-06-07, branch `codex/claude-cli-provider`.

Use this section first after compaction or when another agent takes over. Keep
the detailed chronology below, but do not duplicate it here.

- Private branch only. Push only to `private` (`Flamrru/hermes-agent-private`),
  never to `origin` (`NousResearch/hermes-agent`).
- Main Claude turns are routed through Claude CLI as a provider adapter:
  Hermes system prompt via `--system-prompt`, Claude Code native tools disabled,
  follow-ups through `--resume`, normal follow-ups with `delta_messages=1`.
- Hermes still owns tool execution. Claude CLI sees Hermes tools through MCP,
  and the parent-tool proxy routes actual execution back into the live
  `AIAgent` so callbacks, approvals, guardrails, checkpoints, `todo`,
  `clarify`, `delegate_task`, memory, and tool progress stay native Hermes.
- Claude CLI stdout is consumed as `stream-json` live output. Visible assistant
  text streams into Hermes/Gateway; raw reasoning is not exposed.
- Claude CLI internal Hermes MCP tool calls/results are shadow-persisted into
  `state.db` as observed `claude-cli:*` rows for audit/session_search, but are
  not replayed into the next Claude CLI prompt because Claude CLI owns the
  resume transcript.
- Legacy visible Hermes XML tool markup such as
  `<invoke name="hermes:bash">...</invoke>` is not a real MCP tool call. The
  Claude CLI bridge strips that obsolete markup from assistant history and
  visible stream/final text, and treats CLI JSONL sessions containing it as
  stale so future turns restart cleanly instead of imitating the bad format.
- Image bridge behavior fixed 2026-06-05:
  - Existing Claude CLI image hydration remains correct: structured image parts
    are materialized to files and passed as `@/absolute/path`, not raw base64.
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
    For that current image turn, do not advertise `vision_analyze` in the main
    request; it is a fallback/tool path, not the first-choice path for user
    attachments the main model can already see.
  - `vision_analyze` keeps native multimodal tool results for native API
    providers, but the Claude CLI tool-result path is forced through the
    auxiliary text path. The Claude-CLI parent tool proxy also strips any
    future `data:image` text result before it can enter Claude Code history.
- Remote Hermes Desktop on Dio's MacBook is deployable from the Mac Mini:
  - Use SSH alias `macbook` (`flamurrrustemi@100.64.172.55`), not the
    Tailscale device name `macbook-pro-3`.
  - Fresh local Desktop bundle path after build/pack:
    `apps/desktop/release/mac-arm64/Hermes.app`.
  - If normal Electron packaging fails on macOS signing, build the directory
    bundle with ad-hoc signing disabled:
    `CSC_IDENTITY_AUTO_DISCOVERY=false npm run builder -- --dir`.
  - Check the deployed build with
    `/Applications/Hermes.app/Contents/Resources/install-stamp.json`.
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
    `system-prompt-v4-native-tools-disabled-opus-1m`.
  - Claude Code internal compact/sidechain transcript events are filtered from
    live streaming, final text fallback, and shadow tool-event ingestion. Bound
    CLI sessions whose JSONL already contains `isCompactSummary`,
    `isVisibleInTranscriptOnly`, `Conversation compacted`, or `agent-acompact`
    are treated as stale and restarted fresh. If a new CLI session compacts
    during the call, its binding is not saved.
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
- Built-in Hermes memory is callable and writes to `~/.hermes/memories`.
  Memory-full is expected bounded-memory behavior; failed adds return
  `current_entries`, recovery guidance, and next actions so the model can
  consolidate by replace/remove and retry instead of giving up.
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
- Claude CLI must run from Hermes' active workspace cwd, not the agent repo cwd.
  `run_agent.py` resolves this from `TERMINAL_CWD` / `MESSAGING_CWD` and passes
  that cwd into both the main `ClaudeCliRuntime` and the `ClaudeCLIClient`
  auxiliary shim.

Image and browser vision behavior:

- Structured image parts must not become raw base64 prompt text.
- Data images must be written as content-addressed files under `.hermes-claude-cli-images/`.
- Claude CLI prompt should receive image refs as `@/absolute/path/to/image.png`.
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
- Claude Code's native toolset and slash-command skills must stay disabled
  (`--tools ""` and `--disable-slash-commands`). Claude CLI is only the local
  model transport; filesystem/shell/browser actions must happen through Hermes
  MCP so Telegram/API tool progress and Hermes approvals remain authoritative.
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
- Claude CLI `stream-json` stdout must be read live, not only after process
  exit. Visible assistant text deltas should flow into Hermes'
  `stream_delta_callback`, while tool-use boundaries should close the current
  streamed segment so Telegram progress/tool bubbles stay in order.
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

## Live Smoke Test

After restarting Hermes, test through Telegram.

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
rg -n "Claude CLI runtime request|Claude CLI runtime response|mode=|delta_messages|cli_images|fresh_reason|cache_write_tokens|cached_tokens" ~/.hermes/logs/agent.log | tail -n 120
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

- Disable Claude Code native tools and slash commands (`--tools ""`,
  `--disable-slash-commands`).
- Runtime contract `system-prompt-v4-native-tools-disabled-opus-1m`.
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

- Claude CLI command still enforces `--tools ""` and
  `--disable-slash-commands`.
- Claude CLI MCP still uses `--allowedTools mcp__hermes__*`.
- Runtime contract remains `system-prompt-v4-native-tools-disabled-opus-1m`.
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

- Claude CLI runtime still disables Claude Code native tools and slash commands.
- Runtime contract still includes Opus 1M routing:
  `system-prompt-v4-native-tools-disabled-opus-1m`.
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
