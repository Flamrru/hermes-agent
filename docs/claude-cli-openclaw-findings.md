# Claude CLI / OpenClaw Findings

This document preserves the current analysis around running Hermes through Claude Code CLI with low token/usage waste. It is intentionally written as a working log so future context compaction does not lose the important findings.

## Goal

The goal is to make Hermes route Anthropic/Claude work through the logged-in Claude Code CLI instead of direct Anthropic API calls, while keeping behavior as close as possible to the normal Hermes API path:

- good main-model output quality, especially Opus 4.7
- low avoidable token/usage burn
- reliable tool support
- easy updates when Hermes changes upstream
- minimal invasive changes to Hermes
- no dependency on banned direct Anthropic API access

The target behavior is not "generic OpenAI-compatible wrapper around Claude". The target is a first-class Claude CLI runtime that preserves Claude Code session state and avoids replaying full context every turn.

## Finding 0: 2026-05-18 API-Parity Gap Found In System Prompt And Tool Progress

After the first live Telegram tests, the Claude CLI route could answer and use MCP tools, but it was still not equivalent to the normal Hermes API path:

- The model did not reliably behave as the Hermes agent.
- Telegram did not show tool calls the same way the API path does.

Root causes found in the code:

1. `agent/claude_cli_runtime.py` skipped `role=system` messages from stdin, which is correct, but then sent the collected Hermes system prompt through `--append-system-prompt-file`.
2. The installed Claude Code CLI documented `--append-system-prompt` and `--system-prompt`, but not `--append-system-prompt-file`.
3. Claude CLI MCP tools executed in `mcp_tools_serve.py`, outside Hermes' normal direct tool-call loop, so Hermes' existing `tool_progress_callback` did not see those calls.

Patch direction:

- Pass Hermes' fresh-session system prompt through Claude CLI's supported `--append-system-prompt` flag.
- Keep resume turns system-prompt-free so Claude CLI session state and prompt cache remain useful.
- Add one central progress bridge from `mcp_tools_serve.py` to `ClaudeCliRuntime` via a temporary JSONL file.
- Forward those MCP tool events into Hermes' existing `tool_progress_callback`; do not patch each tool separately.

Validation added:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py agent/claude_cli_client.py mcp_tools_serve.py run_agent.py
venv/bin/python -m pytest -n0 tests/agent/test_claude_cli_runtime.py tests/test_mcp_tools_serve.py tests/gateway/test_reasoning_command.py -q
45 passed
```

## Finding 0B: `--append-system-prompt` Was Still Not Native Enough

A later identity probe after `/new` returned:

```text
Ich bin Claude, Anthropics CLI-Assistent, hier in deiner Hermes-Agent-Umgebung.
```

The logs showed this was a fresh Claude CLI session, so the issue was not stale
resume. The problem was priority: `--append-system-prompt` preserves Claude
Code's own default system identity first and only appends Hermes afterward.
That is useful for native Claude Code behavior, but it is not equivalent to
Hermes' API path, where Hermes' system prompt is the primary system prompt.

Patch direction:

- Use Claude CLI's supported `--system-prompt` for fresh sessions.
- Keep resume turns system-prompt-free.
- Add a Claude CLI runtime contract version to saved bindings so sessions
  created under the older appended-prompt behavior are not resumed.
- Keep a small transport note in the system prompt: Claude Code CLI is the
  local execution transport, but the assistant identity and behavior must stay
  Hermes Agent.

Live test follow-up:

- `HERMES_CLI_PARITY_02` showed Telegram tool-progress bubbles for terminal,
  write_file, read_file, search_files, browser_navigate, and browser_vision.
- The main fresh turn was expected after `/new` and used `prompt_chars=1128`.
- Vision auxiliary used `cli_images=1` and `prompt_chars=560`, so screenshot
  base64 was not replayed as text.
- The model correctly saw Hermes/Gateway identity in the system context.
- Remaining cost issue: background `title_generation` still tried Opus via
  Claude CLI after the user-visible answer, timed out after 30s, then retried
  via a fallback Claude CLI auxiliary. This is nonessential and wastes usage.

Mitigation added:

- `auxiliary.title_generation.provider: auto` remains normal Hermes auto for
  non-Claude-CLI main runtimes, so other agents such as OpenAI GPT coding
  agents are not globally forced onto Claude.
- When the current main runtime is `provider=anthropic` + `api_mode=claude_cli`
  and title generation is left at `auto`/`main`, the title generator locally
  routes only that cheap background title call to Anthropic/Claude CLI Haiku
  instead of Opus.
- `auxiliary.title_generation.model` can override that Claude-CLI title model
  if needed.
- `auxiliary.title_generation.enabled: false` disables it globally.

## Finding 1: Current Hermes Claude CLI Path Was Functionally Working But Wasting Usage

Hermes was able to call Claude Code CLI and receive answers, including through Telegram. However, the audit logs showed that main chat turns were starting fresh instead of resuming the existing Claude CLI session.

Example from the Hermes logs:

```text
mode=fresh model=claude-opus-4-7 messages=2 delta_messages=2 prompt_chars=43 tools=29
resume=False fresh_reason=context_hash_mismatch
```

Then the next user turn in the same chat also used fresh mode:

```text
mode=fresh model=claude-opus-4-7 messages=4 delta_messages=4 prompt_chars=106 tools=29
resume=False fresh_reason=context_hash_mismatch
```

This is the central problem. If every turn becomes fresh, Claude Code CLI cannot use its session state properly. That creates excessive usage burn, especially with Opus.

The audit patch added logging for:

- fresh/resume mode
- `fresh_reason`
- Hermes session/task ids
- sent message count
- context/prefix hashes
- Claude CLI JSONL size/mtime
- correct usage fields:
  - `prompt_tokens`
  - `completion_tokens`
  - `cached_tokens`
  - `cache_write_tokens`

Tests after the audit patch passed:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py tests/agent/test_claude_cli_runtime.py
venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py -q
8 passed
```

Earlier broader run after the audit patch also passed:

```text
206 passed
```

## Finding 2: Hermes Resume Gate Is Too Strict For Claude CLI

Hermes currently treats context drift as a reason to avoid resume. The observed failure reason was `context_hash_mismatch`.

This is too strict for a Claude CLI runtime.

The Claude CLI session already owns the prior transcript. If Hermes blocks resume whenever its own system prompt, tool schema hash, or message-prefix hash changes, it forces avoidable fresh sessions. That defeats the main benefit of Claude Code CLI: stable session continuation.

The current Hermes-style checks are closer to stateless API safety checks. For Claude CLI they are expensive and counterproductive unless the changed item truly invalidates the Claude CLI session.

Important implication:

- `context_hash` should remain useful diagnostic logging.
- It should not be a hard blocker for Claude CLI resume.
- Same for strict prefix matching, unless history length clearly went backwards or the conversation identity changed.

## Finding 3: Aux Work Was Also Routed Through Opus

Hermes auxiliary work such as `title_generation` was also routed through the Claude CLI provider and therefore through Opus 4.7.

Example log:

```text
Auxiliary title_generation: using auto (claude-opus-4-7) at claude-cli://local
```

This creates extra Opus usage for non-critical work. For the user's goal, main answers should use Opus 4.7, but auxiliary work should not blindly burn Opus quota.

Recommended direction:

- title generation should be disabled, cheap, or routed to a cheaper model/provider
- compression/summarization should be explicitly audited before enabling through Opus
- main-agent quality should not be sacrificed, but auxiliary jobs should be cost-controlled

## Finding 4: Local OpenClaw Was Behind Upstream

Local OpenClaw checkout:

```text
/Users/dio/Clawd/openclaw-fix
branch: gateway
origin:   https://github.com/Flamrru/openclaw.git
upstream: https://github.com/openclaw/openclaw.git
```

Local branch was at:

```text
b17c4c6250 fix(agents): preserve cli runtime routing on 2026.5.12
```

After a read-only fetch, upstream `main` had advanced:

```text
1a5548203e..1f9d8c1e9d main -> upstream/main
```

The upstream history included relevant newer fixes such as:

```text
8ba2dfa76a Fix message tool session-key route drift (#83004)
0fd152b286 fix(cli): isolate gateway model run sessions
```

No Hermes changes were made during this OpenClaw investigation. Only remote refs in the OpenClaw checkout were updated by fetch.

## Finding 5: OpenClaw Has A First-Class Claude CLI Backend

Current OpenClaw upstream has a real Claude CLI backend under:

```text
extensions/anthropic/cli-backend.ts
extensions/anthropic/cli-shared.ts
extensions/anthropic/cli-constants.ts
extensions/anthropic/cli-catalog.ts
src/agents/cli-runner.ts
src/agents/cli-runner/prepare.ts
src/agents/cli-runner/execute.ts
src/agents/cli-runner/helpers.ts
src/agents/cli-session.ts
src/config/sessions/types.ts
```

This is not just a generic OpenAI-compatible HTTP wrapper.

OpenClaw's backend is explicitly identified as:

```text
id: "claude-cli"
```

It uses Claude Code CLI roughly like this:

```text
claude -p --output-format stream-json --include-partial-messages --verbose ...
```

The important part is not the `claude -p` command itself. The important part is the surrounding session architecture.

## Finding 6: OpenClaw Uses Stable CLI Sessions

OpenClaw starts a new Claude CLI session with a controlled session id:

```text
--session-id <uuid>
```

For later turns it uses:

```text
--resume {sessionId}
```

OpenClaw's config includes:

```text
sessionMode: "always"
resumeArgs: [..., "--resume", "{sessionId}"]
sessionArg: "--session-id"
```

This means OpenClaw does not wait for Claude CLI to invent session continuity indirectly. It creates and persists the binding itself.

For Hermes, this means the runtime should:

- generate or persist a Claude CLI session id on the first turn
- pass it via `--session-id` on fresh run
- use `--resume <sessionId>` for later turns
- keep that binding per Hermes conversation/session key

## Finding 7: OpenClaw Sends Prompt Via Stdin

OpenClaw uses:

```text
input: "stdin"
```

That means the prompt is sent through standard input instead of being appended as a giant shell argument.

For Hermes, this is cleaner and closer to OpenClaw:

- build command args without the prompt text at the end
- pass the prompt text as subprocess stdin
- keep logs focused on prompt size and hashes, not huge command lines

## Finding 8: OpenClaw Sends System Prompt Only On First Run

OpenClaw config includes:

```text
systemPromptFileArg: "--append-system-prompt-file"
systemPromptMode: "append"
systemPromptWhen: "first"
```

## Finding 9: Current OpenClaw Upstream Still Confirms The Same Architecture

Checked current OpenClaw upstream docs/source again on 2026-05-18:

- `docs.openclaw.ai/gateway/cli-backends`
- `openclaw/openclaw/extensions/anthropic/cli-backend.ts`
- `openclaw/openclaw/src/agents/cli-runner/helpers.ts`
- `openclaw/openclaw/src/agents/cli-runner/prepare.ts`

Relevant current OpenClaw defaults for `claude-cli`:

```text
claude -p --output-format stream-json --include-partial-messages --verbose
input: stdin
output: jsonl
sessionArg: --session-id
resumeArgs: ... --resume {sessionId}
sessionMode: always
systemPromptFileArg: --append-system-prompt-file
systemPromptWhen: first
imageArg: @
imagePathScope: workspace
bundleMcp: true
serialize: true
```

The docs explicitly describe this as a CLI backend with session reuse, generated MCP config, and image pass-through by writing base64 images to files/paths. This matches the Hermes direction we implemented: Claude CLI is the execution runtime, Hermes remains the orchestrator, and images are not dumped into the prompt as base64.

OpenClaw also treats CLI backends as not receiving native OpenClaw tool calls directly. Tools are exposed through a loopback/bundled MCP bridge. This supports the Hermes approach of exposing Hermes tools through `mcp_tools_serve.py` instead of trying to force Claude CLI to emit Hermes-native tool-call JSON.

## Finding 10: Hermes Upstream Still Has No Native Claude CLI Runtime

Checked current `NousResearch/hermes-agent` upstream source/docs on 2026-05-18:

- `agent/auxiliary_client.py`
- `run_agent.py`
- `hermes_cli/runtime_provider.py`
- `website/docs/developer-guide/provider-runtime.md`

Hermes upstream still describes provider routing primarily through API clients and `api_mode` values such as Chat Completions, Anthropic Messages, Codex Responses, custom endpoints, and auxiliary routing. I did not find a native OpenClaw-style `claude-cli` backend in upstream Hermes.

Implication: our branch is necessarily a local runtime extension. To keep it updateable, the extension should stay concentrated in:

- `agent/claude_cli_runtime.py`
- `agent/claude_cli_client.py`
- small routing hooks in `run_agent.py`
- small aux hooks in `agent/auxiliary_client.py`
- MCP bridge in `mcp_tools_serve.py`

Avoid scattering per-tool special cases. The only format-specific exception currently justified is image hydration, because Claude CLI wants file/path references (`@path`) and sending raw base64 caused massive usage burn.

## Finding 11: Image Hydration Fixed The Biggest Observed Token Waste

Before the image hydration patch, browser vision sent raw image data into Claude CLI:

```text
2026-05-18 17:12:05 prompt_chars=693526 cli_images missing
cache_write_tokens=660976
```

After the patch, the same kind of browser vision task used a materialized image file:

```text
2026-05-18 17:29:48 prompt_chars=632 cli_images=1 cache_write_tokens=8552
```

After the aux task-scoping patch, the latest live test used a separate vision session:

```text
2026-05-18 17:59:54 task_id=auxiliary:vision
mode=fresh
prompt_chars=544
cli_images=1
cache_write_tokens=8539
```

The corresponding main response continued on the main Claude CLI session:

```text
2026-05-18 17:59:41 mode=resume task_id=040d3ea152e49bef40a6cf37 prompt_chars=382
2026-05-18 18:00:29 session_id=846e8430-62a3-4ab0-8ce5-74046f494203
```

This is the desired pattern:

- main chat resumes the main Claude CLI session
- vision uses a separate auxiliary session
- images are file references, not prompt blobs
- Hermes tool orchestration remains Hermes-owned

## Finding 12: Automated Test Coverage After Current Patch Set

Local validation on 2026-05-18:

```text
py_compile:
agent/claude_cli_runtime.py
agent/claude_cli_client.py
agent/auxiliary_client.py
run_agent.py
mcp_tools_serve.py
```

Focused Claude CLI / aux test:

```text
tests/agent/test_auxiliary_client.py
156 passed
```

Core Claude CLI, aux, MCP, compression, vision, background-review matrix:

```text
335 passed
```

Gateway/API/Telegram/model-switch/title/tool-loop matrix:

```text
428 passed, 1 skipped
```

Telegram/browser/vision/media matrix:

```text
301 passed, 28 skipped
```

Two test-only isolation fixes were added:

- `tests/agent/test_auxiliary_client.py` now resets aux unhealthy cache/runtime-main state between tests.
- `tests/run_agent/test_provider_parity.py` resets aux unhealthy cache/runtime-main/client cache for provider priority tests.

These were not runtime behavior changes. They prevent the user's real config and process-global aux unhealthy TTL cache from contaminating unit tests.

## Finding 13: Gateway Message Injection Status

The running gateway currently has Telegram connected, but the local API server is not listening:

```text
curl http://127.0.0.1:8642/v1/capabilities
curl: Failed to connect
```

Config currently shows:

```text
display.platforms: {}
```

No local API server listener was found via `lsof`. Sending a Telegram bot message with the bot token would be outbound bot traffic, not an inbound user message, so it would not exercise the same gateway path.

For fully automated live gateway prompts, enable the Hermes `api_server` platform and restart the gateway. Until then, true live tests must be sent by the user through Telegram.

## Finding 14: Broad Agent/Run-Agent Test Sweep

After the focused suites, a broad local sweep was run:

```text
venv/bin/python -m pytest -n0 tests/agent tests/run_agent -q
```

Result:

```text
4328 passed, 10 skipped, 13 failed
```

Failures were investigated:

- 5 LSP e2e tests failed because `tests/conftest.py` live-system guard blocked `os.kill()` against subprocess PIDs it did not recognize as test-subtree children. This is unrelated to Claude CLI routing.
- 3 Anthropic OAuth setup tests failed because a broad `subprocess.run` mock made keychain JSON reads return `MagicMock` instead of string JSON. This is unrelated to Claude CLI runtime behavior.
- 1 model metadata test failed because `qwen3.5:27b` context lookup returned 131072 instead of mocked endpoint 32768. Unrelated to Claude CLI routing.
- 1 inline-shell skill timeout test failed because expected timeout marker was absent. Unrelated to Claude CLI routing.
- 1 async client cache test failed because the test hard-coded the old `_client_cache` tuple shape. This was updated to use `_client_cache_key()`.
- 2 context-compressor continuity tests failed because tiny fixtures were fully protected by the newer token-budget tail protection. The tests were updated to force a small tail budget and now exercise the intended continuity behavior.

Follow-up targeted runs after the related test fixes:

```text
tests/run_agent/test_async_httpx_del_neuter.py::TestClientCacheBoundedGrowth
3 passed

tests/agent/test_claude_cli_runtime.py
tests/agent/test_auxiliary_client.py
tests/run_agent/test_async_httpx_del_neuter.py::TestClientCacheBoundedGrowth
tests/run_agent/test_background_review.py
tests/run_agent/test_provider_parity.py::TestAuxiliaryClientProviderPriority
186 passed

tests/agent/test_context_compressor_summary_continuity.py
tests/agent/test_context_compressor.py
tests/run_agent/test_context_token_tracking.py
tests/run_agent/test_compression_persistence.py
tests/run_agent/test_compression_boundary.py
tests/run_agent/test_413_compression.py
114 passed
```

Current conclusion: the Claude CLI changes are covered by focused passing tests. The remaining broad-suite failures should not block this branch because they are unrelated existing/environmental failures, but they should not be hidden if this branch is later cleaned up for CI.

## Finding 15: Live Telegram Stress Test With Tools + Browser Vision

Live Telegram test on 2026-05-18:

```text
CLI_STRESS_REALTEST
```

Requested Hermes MCP tools:

- terminal
- write_file
- read_file
- search_files
- browser_navigate
- browser_vision

User reported:

```text
CLI_STRESS_REALTEST OK
Verwendete Hermes MCP Tools:
- mcp__hermes__terminal
- mcp__hermes__write_file
- mcp__hermes__read_file
- mcp__hermes__search_files
- mcp__hermes__browser_navigate
- mcp__hermes__browser_vision
```

Relevant live log lines:

```text
18:26:04 Claude CLI runtime request:
mode=resume
model=claude-opus-4-7
messages=6
delta_messages=1
prompt_chars=723
tools=29
task_id=040d3ea152e49bef40a6cf37
resume=True
context_changed=False
prefix_changed=False
cli_images=0

18:26:53 Auxiliary vision:
task_id=auxiliary:vision
prompt_chars=583
cli_images=1
cache_write_tokens=8639

18:27:29 Main response:
session_id=846e8430-62a3-4ab0-8ce5-74046f494203
prompt_tokens=29
completion_tokens=2221
cached_tokens=599595
cache_write_tokens=32174
```

Interpretation:

- Main Telegram conversation correctly resumed the existing Claude CLI session.
- Main prompt stayed small (`prompt_chars=723`) despite a complex task with multiple tool calls.
- Tool calls flowed through the Hermes MCP bridge; Hermes logged multiple `CallToolRequest` entries.
- Browser vision used the auxiliary vision path and sent `cli_images=1`, not raw base64.
- No recurrence of the pre-patch `prompt_chars=693526` / `cache_write_tokens=660976` image-bloat failure.
- The main `cache_write_tokens=32174` is not zero, but for this task it reflects real new work/tool/browser context, not full-history replay. The important signal is the small prompt delta plus high cached token count.

## Finding 16: Larger Live Telegram Full Realtest

Live Telegram test on 2026-05-18:

```text
HERMES_CLI_FULL_REALTEST_01
```

User reported success with:

- terminal
- read_file
- write_file
- search_files
- browser_navigate
- browser_vision

Created files:

- `/tmp/hermes-cli-full-realtest-01/seed.txt`
- `/tmp/hermes-cli-full-realtest-01/report.md`
- `/tmp/hermes-cli-full-realtest-01/browser_summary.txt`

Relevant live log lines:

```text
18:33:55 Main request:
mode=resume
model=claude-opus-4-7
messages=8
delta_messages=1
prompt_chars=1315
tools=29
resume=True
context_changed=False
prefix_changed=False
cli_images=0

18:34:23 Vision request:
task_id=auxiliary:vision
prompt_chars=574
cli_images=1
cache_write_tokens=8619

18:34:58 Main response:
session_id=846e8430-62a3-4ab0-8ce5-74046f494203
prompt_tokens=20
completion_tokens=1915
cached_tokens=539600
cache_write_tokens=7619
```

Interpretation:

- Main conversation continued to resume correctly after the prior stress run.
- `delta_messages=1` and `prompt_chars=1315` show no full-history replay.
- Browser vision again used file-backed image hydration (`cli_images=1`) with no raw base64 bloat.
- Main `cache_write_tokens=7619` was much lower than the previous complex stress run (`32174`) while still executing multiple tools and browser vision.
- This is the strongest live confirmation so far that the current Claude CLI path preserves context better and stays close to Hermes' intended tool orchestration.

On resume, OpenClaw does not resend the full system prompt. The Claude CLI session already has the prior state.

For Hermes, this means:

- fresh run may send the full system prompt/context bootstrap
- resume run should send only the new user delta or minimal needed delta
- repeatedly sending the system prompt during resume is a usage smell

## Finding 9: OpenClaw Does Not Invalidate Resume On Full Context Hash

This is the most important architectural difference.

OpenClaw persists `CliSessionBinding` with fields like:

```text
sessionId
forceReuse
authProfileId
authEpoch
authEpochVersion
extraSystemPromptHash
mcpConfigHash
mcpResumeHash
```

OpenClaw invalidates CLI reuse for stable reasons such as:

- auth profile mismatch
- auth epoch mismatch
- extra static system prompt hash mismatch
- MCP config/resume hash mismatch
- missing Claude CLI transcript

It does not use the full system prompt, full tool schema, or full message-prefix hash as a normal hard blocker.

This is why the current Hermes behavior is not OpenClaw-like. Hermes observed `context_hash_mismatch` and started fresh. OpenClaw would generally keep the CLI session and resume unless one of the stable invalidation reasons applied.

## Finding 10: OpenClaw Has Bounded Reseed Only When Resume Is Not Available

OpenClaw has:

```text
reseedFromRawTranscriptWhenUncompacted: true
```

When no reusable Claude CLI session exists, OpenClaw can build a bounded history prompt from raw transcript/session history. But this is a recovery/fallback path, not the default every-turn behavior.

The desired shape is:

```text
normal turn:
  send delta through --resume

lost session / missing transcript:
  bounded reseed from transcript

never:
  replay giant full context on every normal turn
```

## Finding 11: OpenClaw Sanitizes Claude CLI Environment More Aggressively

OpenClaw clears more environment variables than the current Hermes runtime.

Important examples include:

```text
ANTHROPIC_API_KEY
ANTHROPIC_API_TOKEN
ANTHROPIC_AUTH_TOKEN
ANTHROPIC_BASE_URL
ANTHROPIC_CUSTOM_HEADERS
ANTHROPIC_OAUTH_TOKEN
ANTHROPIC_UNIX_SOCKET
CLAUDE_CONFIG_DIR
CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST
CLAUDE_CODE_USE_BEDROCK
CLAUDE_CODE_USE_FOUNDRY
CLAUDE_CODE_USE_VERTEX
OTEL_*
```

OpenClaw also explicitly deletes:

```text
CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST
```

For Hermes, this matters because accidental API/proxy/provider environment variables can change how Claude CLI authenticates or routes.

## Finding 12: OpenClaw Serializes Same-Session CLI Runs

OpenClaw derives a CLI run queue key from session/workspace and serializes runs. This prevents overlapping Claude CLI calls against the same session.

For Hermes, this matters because Telegram or agent loops can create overlapping requests. Parallel requests against one Claude CLI session can cause:

- context drift
- wrong resume state
- interleaved turns
- extra retries/fresh starts
- inflated usage

Recommended direction:

- serialize by Claude CLI session id
- allow unrelated sessions to run separately if safe
- keep Opus concurrency very low, usually 1

## Finding 13: OpenClaw Maps Opus 4.7 To Claude CLI Alias

OpenClaw's Anthropic CLI constants include Claude CLI model aliases.

The important mapping:

```text
claude-opus-4-7 -> opus
opus-4.7 -> opus
```

OpenClaw exposes/defaults model refs like:

```text
claude-cli/claude-opus-4-7
```

For Hermes, this means the user can keep selecting an Anthropic-ish model name, while the CLI runtime translates it into the Claude CLI alias that Claude Code expects.

## Current Recommendation For Hermes

Hermes should not try to emulate stateless Anthropic API calls through Claude CLI. That causes avoidable replay and usage burn.

Hermes should add an OpenClaw-style Claude CLI runtime contract:

1. Stable per-conversation Claude CLI session binding.
2. Fresh run passes `--session-id`.
3. Later turns use `--resume`.
4. Prompt is sent via stdin.
5. System prompt is sent only on fresh/new session.
6. Resume is not blocked by full context hash or strict prefix hash.
7. Context/prefix hash drift is logged as diagnostics only.
8. Invalidation uses stable OpenClaw-like reasons:
   - auth profile/epoch changed
   - static extra system prompt changed
   - MCP config/resume changed
   - transcript/session missing
   - Hermes conversation reset/history went backwards
9. Bounded reseed exists only as fallback when resume is impossible.
10. Same Claude CLI session is serialized.
11. Environment variables are sanitized like OpenClaw.
12. Auxiliary tasks do not blindly use Opus 4.7.

## Patch Direction For Hermes

Likely primary file:

```text
agent/claude_cli_runtime.py
```

Likely test file:

```text
tests/agent/test_claude_cli_runtime.py
```

Patch steps:

1. Add `--session-id` support for fresh runs.
2. Use subprocess stdin for the prompt instead of appending prompt text as an argv argument.
3. Change resume decision:
   - require same Hermes session binding
   - require existing Claude CLI `session_id`
   - require message history not shorter than previously sent
   - do not require full `context_hash` equality
   - do not require strict prefix hash equality for normal resume
4. Keep logging:
   - `context_changed=true/false`
   - `prefix_changed=true/false`
   - `fresh_reason`
   - `resume_reason`
5. Expand env sanitization using OpenClaw's list.
6. Add session-level serialization.
7. Add tests that prove:
   - context hash mismatch still resumes
   - prefix hash mismatch still resumes when history only grows
   - shorter history starts fresh
   - fresh run includes `--session-id`
   - resume run includes `--resume`
   - prompt goes through stdin

## Aux Recommendation

Auxiliary jobs must be separated from main model routing.

Problem seen:

```text
title_generation -> claude-opus-4-7
```

Recommended policy:

```text
main chat model:
  Opus 4.7 through Claude CLI

title generation:
  disabled or cheap model

summaries/compression:
  only after explicit audit

tool-heavy main tasks:
  Claude CLI session resume, not fresh replay
```

This protects the user's Claude Max/Opus usage while keeping the main chat high quality.

## Bottom Line

OpenClaw's current upstream confirms the right direction:

- Claude CLI should be treated as a stateful native runtime.
- The runtime should preserve Claude Code session state.
- Full-context replay should not be the normal path.
- Resume should be blocked only by stable invalidation reasons, not by normal context hash drift.
- Hermes' current strict `context_hash_mismatch` behavior is the main known reason for waste.

The next implementation should port the OpenClaw-style session behavior into Hermes with minimal invasive changes, mostly inside `agent/claude_cli_runtime.py` plus focused tests.

## Follow-Up Audit: OpenClaw Plugin And Runtime Details

This section was added after a second, deeper read-only audit of current OpenClaw upstream.

Upstream was fetched again and had advanced to:

```text
2c9f68f42b changelog: note qa-lab tool coverage command
```

This means the earlier local OpenClaw checkout was definitely not current. The relevant Claude CLI architecture remains the same, but the docs now make some details clearer.

## Finding 14: Anthropic Is A Plugin That Registers Both Provider And CLI Backend

OpenClaw's Anthropic extension manifest is:

```text
extensions/anthropic/openclaw.plugin.json
```

Important manifest entries:

```text
"id": "anthropic"
"providers": ["anthropic"]
"cliBackends": ["claude-cli"]
"syntheticAuthRefs": ["claude-cli"]
```

This is important architecturally. OpenClaw does not treat `claude-cli` as a normal provider with a separate model namespace only. The preferred modern config is:

```text
model: anthropic/claude-opus-4-7
agentRuntime.id: claude-cli
```

Legacy model refs like this still work:

```text
claude-cli/claude-opus-4-7
```

But OpenClaw's current design separates:

- logical model provider: `anthropic`
- execution runtime: `claude-cli`

Hermes should copy this idea conceptually: keep Hermes model selection normal, then choose Claude CLI as the transport/runtime for Anthropic models.

## Finding 15: OpenClaw's Claude CLI Backend Is Registered By A Plugin Builder

The backend is built in:

```text
extensions/anthropic/cli-backend.ts
```

Important config:

```text
id: "claude-cli"
bundleMcp: true
bundleMcpMode: "claude-config-file"
nativeToolMode: "always-on"
command: "claude"
output: "jsonl"
liveSession: "claude-stdio"
input: "stdin"
sessionArg: "--session-id"
sessionMode: "always"
reseedFromRawTranscriptWhenUncompacted: true
systemPromptFileArg: "--append-system-prompt-file"
systemPromptMode: "append"
systemPromptWhen: "first"
serialize: true
```

Fresh args include:

```text
-p
--output-format stream-json
--include-partial-messages
--verbose
--setting-sources user
--allowedTools mcp__openclaw__*
```

Resume args include the same plus:

```text
--resume {sessionId}
```

The backend also normalizes custom configs so Claude CLI still gets safe defaults such as `--setting-sources user`.

## Finding 16: Warm Claude Stdio Is Now The Default Path

OpenClaw docs now say the bundled `claude-cli` backend keeps a Claude stdio process alive per OpenClaw session and sends follow-up turns over stream-json stdin.

The code path is:

```text
src/agents/cli-runner/claude-live-session.ts
```

OpenClaw uses live sessions when:

```text
backend id == claude-cli
liveSession == claude-stdio
output == jsonl
input == stdin
```

This is more advanced than repeatedly spawning `claude -p` for every turn. The warm process behavior matters for token/usage and quality because it preserves Claude Code runtime continuity more directly.

Important implementation details:

- Live sessions are keyed by agent account, agent id, auth profile, session id, and session key.
- A live session is reused if its fingerprint matches.
- It closes on idle after about 10 minutes.
- Max active live sessions default to 16.
- Output is guarded by raw char and line limits.
- Follow-up turns are written as stream-json user input messages to stdin.
- If the fingerprint changes, OpenClaw restarts the live process.

For Hermes, first implementation can use normal process spawn with `--session-id` and `--resume`, but the best target is a warm `claude-stdio` style session if Claude Code CLI supports it reliably in our environment.

## Finding 17: OpenClaw Does Not Pass OpenClaw Tools Directly To CLI Backend

OpenClaw docs explicitly say CLI backends do not receive OpenClaw tool calls directly.

Instead, backends can opt into bundled MCP:

```text
bundleMcp: true
```

For `claude-cli`, the mode is:

```text
bundleMcpMode: "claude-config-file"
```

The implementation is in:

```text
src/agents/cli-runner/bundle-mcp.ts
src/agents/cli-runner/bundle-mcp-claude.ts
```

For Claude, OpenClaw writes a generated strict MCP config file and injects:

```text
--strict-mcp-config
--mcp-config <temp mcp.json>
```

The MCP config includes a loopback MCP server that exposes OpenClaw gateway tools to Claude CLI.

OpenClaw also computes two hashes:

```text
mcpConfigHash
mcpResumeHash
```

`mcpResumeHash` canonicalizes the loopback URL port so a harmless port change does not unnecessarily kill session reuse.

For Hermes, this means our tool path should be explicit:

- either keep Hermes tools outside Claude CLI and let Hermes execute tool calls itself
- or expose Hermes tools to Claude CLI via a Claude-compatible MCP config

The OpenClaw-like design is the MCP bridge, not fake direct tool injection.

## Finding 18: OpenClaw Passes Skills To Claude CLI Two Ways

OpenClaw uses both:

1. compact skills catalog in the system prompt
2. a temporary Claude Code plugin passed with:

```text
--plugin-dir <temp plugin dir>
```

The code is:

```text
src/agents/cli-runner/claude-skills-plugin.ts
```

It creates a temporary Claude plugin:

```text
openclaw-skills/
  .claude-plugin/plugin.json
  skills/<selected-skill-dirs>
```

Only eligible skills for the current agent/session are linked or copied into that plugin. This lets Claude Code's native skill resolver see the same filtered skill set OpenClaw advertises.

For Hermes, this only matters if we want Claude Code native skill resolution. Hermes likely does not need to copy this immediately unless Hermes has a skill system that Claude CLI should see natively. But if Hermes has tool/skill content that bloats the system prompt, this pattern is useful: keep prompt compact, put large skill bodies behind native file/plugin access.

## Finding 19: OpenClaw Maps Exec Policy To Claude Permission Mode

OpenClaw does not add a separate Claude-specific permission setting.

It maps OpenClaw's effective exec policy:

```text
tools.exec.security: "full"
tools.exec.ask: "off"
```

to Claude CLI:

```text
--permission-mode bypassPermissions
```

Custom raw backend args can override this, for example:

```text
--permission-mode default
--permission-mode acceptEdits
```

For Hermes, the equivalent should be a deliberate mapping from Hermes tool/approval policy into Claude CLI permission mode. Do not blindly run with a permissive mode unless Hermes' own config says that is intended.

## Finding 20: OpenClaw Maps Thinking Level To Claude `--effort`

OpenClaw maps `/think` levels to Claude Code CLI's native `--effort` flag:

```text
minimal -> low
low     -> low
adaptive -> medium
medium   -> medium
high   -> high
xhigh  -> xhigh
max    -> max
```

The code is in:

```text
extensions/anthropic/cli-shared.ts
```

For Hermes, this means model-switching is not enough. If Hermes has thinking/reasoning controls, the Claude CLI runtime should translate them to `--effort`.

For Opus 4.7 with token pressure, this is important. Running every request with maximum effort can burn usage fast. Hermes should make effort explicit and visible.

## Finding 21: OpenClaw Sanitizes Claude Environment To Avoid Wrong Usage Tier

OpenClaw aggressively clears Anthropic and Claude Code environment variables before spawning Claude CLI:

```text
ANTHROPIC_API_KEY
ANTHROPIC_API_TOKEN
ANTHROPIC_AUTH_TOKEN
ANTHROPIC_BASE_URL
ANTHROPIC_CUSTOM_HEADERS
ANTHROPIC_OAUTH_TOKEN
ANTHROPIC_UNIX_SOCKET
CLAUDE_CONFIG_DIR
CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR
CLAUDE_CODE_ENTRYPOINT
CLAUDE_CODE_OAUTH_REFRESH_TOKEN
CLAUDE_CODE_OAUTH_SCOPES
CLAUDE_CODE_OAUTH_TOKEN
CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR
CLAUDE_CODE_PLUGIN_CACHE_DIR
CLAUDE_CODE_PLUGIN_SEED_DIR
CLAUDE_CODE_REMOTE
CLAUDE_CODE_USE_COWORK_PLUGINS
CLAUDE_CODE_USE_BEDROCK
CLAUDE_CODE_USE_FOUNDRY
CLAUDE_CODE_USE_VERTEX
OTEL_*
```

It also explicitly deletes:

```text
CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST
```

The code comment says this marker can route runs into Anthropic's separate host-managed usage tier instead of normal CLI subscription behavior.

For Hermes, this is high priority because the user's observed error mentioned extra usage. The runtime must avoid inherited env steering Claude CLI into the wrong account/provider/usage tier.

## Finding 22: OpenClaw Handles Missing Claude CLI Transcript Before Resume

OpenClaw probes whether a saved Claude CLI session id has an existing readable transcript on disk before trying resume.

If the transcript is missing, it invalidates with:

```text
missing-transcript
```

This avoids repeatedly retrying a dead `--resume` id.

For Hermes, this should become a resume guard:

- if Claude CLI transcript exists: resume
- if missing: fresh session and persist the new id

This is safer than using context hash mismatch as the reason to fresh-start.

## Finding 23: OpenClaw Uses Bounded Reseed Carefully

OpenClaw docs clarify:

- fresh CLI sessions normally reseed only from compaction summary plus post-compaction tail
- raw transcript reseed is bounded
- raw reseed is used only for safe invalidations such as missing transcript, system-prompt/MCP changes, or session-expired retry
- auth profile or credential epoch changes do not reseed raw transcript history

For Hermes, this means:

- do not replay entire chat every turn
- do not replay raw transcript after auth identity changes
- build a bounded recovery prompt only when actual resume is impossible

## Finding 24: OpenClaw Simple Completion Is Separate From CLI Runtime

OpenClaw has a separate simple-completion runtime:

```text
src/agents/simple-completion-runtime.ts
```

Discord thread title generation uses it:

```text
extensions/discord/src/monitor/thread-title.ts
```

Thread title generation:

- truncates source text to 600 chars
- uses max tokens 512
- has a 10 second timeout
- uses the agent's selected model unless a `modelRef` override is passed

This means OpenClaw does not automatically solve aux cost by architecture alone. If the selected agent model is expensive Opus through CLI, aux can still become expensive unless config overrides it or the channel feature is disabled/cheap.

For Hermes, we should not copy that blindly. For the user's usage goal, Hermes should have a deliberate aux policy:

```text
main model: Opus 4.7 through Claude CLI
aux title/labels: disabled or cheap model
aux compression: explicit, audited, bounded
```

## Finding 25: OpenClaw's Runtime Contract Is The Real Thing To Copy

The important implementation to copy is not one file. It is the contract between these pieces:

```text
Anthropic plugin manifest
  -> registers provider and claude-cli backend

cli-backend config
  -> declares args, resumeArgs, session mode, stdin, jsonl, liveSession, MCP, env clears

prepare step
  -> resolves auth, model alias, system prompt, skills, MCP config, reusable session

execute step
  -> builds args, stdin, env, queue key, live session/process, output parser

session binding
  -> stores session id plus stable invalidation hashes

context/reseed
  -> uses delta normally, bounded reseed only when resume impossible
```

For Hermes, the cleanest implementation is a smaller Python version of this contract, not a line-by-line port.

## Updated Hermes Implementation Plan

Recommended order:

1. Fix session reuse first.
   - Add `--session-id` on fresh.
   - Use `--resume` on follow-up.
   - Stop blocking resume on full context/prefix hash drift.
   - Keep drift logs.

2. Fix prompt transport.
   - Send prompt via stdin.
   - Send system prompt only on fresh.

3. Fix env isolation.
   - Port OpenClaw's Claude env clear list.
   - Explicitly remove `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST`.

4. Fix tool strategy.
   - Decide whether Hermes tools remain outside CLI or are exposed via MCP.
   - If exposing to Claude CLI, use OpenClaw's strict MCP config pattern.

5. Fix aux cost.
   - Do not route title generation and similar jobs through Opus by default.

6. Add tests around:
   - fresh includes `--session-id`
   - resume includes `--resume`
   - prompt is stdin
   - context hash mismatch still resumes
   - missing/shorter history starts fresh
   - env keys are cleared
   - aux model policy does not accidentally choose Opus

7. Optional later improvement:
   - implement warm `claude-stdio` live session, if normal process-spawn resume still wastes too much or latency is bad.

## Updated Bottom Line

OpenClaw is more advanced than a `claude -p` wrapper. It has a native runtime layer with:

- canonical model selection plus runtime selection
- synthetic Claude CLI auth
- stable session binding
- warm `claude-stdio`
- strict MCP config overlay
- temporary Claude Code skills plugin
- env isolation
- bounded reseed
- session serialization
- effort mapping

For Hermes, the minimal high-value patch should start with stable session reuse, stdin, system-prompt-first-only, and env isolation. MCP/plugin/warm-stdio can be added after that if Hermes needs full native Claude Code parity.

## Implemented Patch 1: Small Hermes Claude CLI Runtime Alignment

Implemented in:

```text
agent/claude_cli_runtime.py
tests/agent/test_claude_cli_runtime.py
```

Scope:

- no gateway restart
- no live Claude request
- no warm `claude-stdio` yet
- no broad Hermes rewrite

Changes made:

1. Fresh Claude CLI runs now include:

```text
--session-id <uuid>
```

2. Follow-up turns resume by session id:

```text
--resume <sessionId>
```

3. `context_hash` and `prefix_hash` drift no longer block resume when the Hermes message history has only grown. They are still logged as diagnostics:

```text
context_changed=True/False
prefix_changed=True/False
```

4. Shorter/reset history still starts fresh:

```text
fresh_reason=history_shorter_than_binding
```

5. Prompt text is now sent through subprocess stdin instead of being appended as an argv argument.

6. System prompt remains fresh-only because `_run_prompt` only writes `--append-system-prompt-file` when `system_text` is present, and resume calls pass empty `system_text`.

7. Claude CLI subprocess env clearing was expanded:

```text
ANTHROPIC_*
CLAUDE_CODE_*
OTEL_*
CLAUDE_CONFIG_DIR
CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST
```

The explicit `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST` removal follows OpenClaw's warning that it can route Claude CLI into a host-managed usage tier instead of normal CLI subscription behavior.

8. Same-session subprocess calls are serialized inside the Python process with a session-keyed lock.

Local Claude CLI help confirms the installed CLI supports the required flags:

```text
--session-id <uuid>
--resume [value]
--mcp-config <configs...>
--strict-mcp-config
--setting-sources <sources>
```

Verification:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py tests/agent/test_claude_cli_runtime.py
venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py -q
10 passed
```

Expected live-test signal after gateway restart:

```text
Turn 1:
  mode=fresh
  requested_session_id=<uuid>
  --session-id used

Turn 2:
  mode=resume
  resume=True
  --resume <same session id>
  context_changed may be True, but it must not force fresh
```

The specific bad old signal to avoid:

```text
mode=fresh ... fresh_reason=context_hash_mismatch
```

Remaining future work:

- decide/patch aux policy so title generation does not burn Opus
- add missing-transcript preflight if resume ever retries dead Claude session ids
- optionally implement warm `claude-stdio` if process-spawn resume is still not good enough

## Implemented Patch 2: Keep CLI Proxy Semantics For Aux

After live testing, the main chat path resumed correctly, but `title_generation` showed this bad pattern:

```text
mode=resume
delta_messages=0
prompt_chars=9
```

That meant an aux request with the same two messages as the previous title-generation binding was resumed and sent as `Continue.`.

This is not how Hermes native API providers behave. Native API aux calls are independent completions for the provided messages; they do not continue a previous aux title session when there are no new messages.

Patch:

```text
can_resume now requires len(request_messages) > sent_message_count
```

This keeps the intended behavior:

- main chat with appended user turn resumes
- reset/shorter history starts fresh
- same-message-count aux-style calls start fresh and send their actual messages

Verification:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py tests/agent/test_claude_cli_runtime.py
venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py -q
11 passed
```

Policy decision:

For now, Hermes Claude CLI should mimic native Hermes provider behavior as much as possible. That means the CLI runtime acts as a transport/proxy for the same Hermes model and auxiliary routing policy. Aux cost policy can still be changed later through Hermes config or a separate policy patch, but the CLI runtime itself should not special-case aux away from the main model unless explicitly configured.

## Modalities And Context-Management Test Matrix

Goal:

Keep Hermes behavior as native as possible while routing Anthropic generation through Claude CLI. The CLI layer should act like a transport/proxy, not as a separate agent policy engine.

Important parity boundary:

Native API providers return structured `tool_calls` to Hermes, and Hermes executes tool calls in its own loop. Claude CLI cannot be a perfect API proxy there. The current Hermes Claude CLI path exposes Hermes tools to Claude Code through an MCP server. Claude CLI executes those tools internally and returns final text to Hermes. Hermes therefore sees fewer structured tool-call messages, but the user-facing tool capability can still work.

Current modality status:

```text
Text chat:
  Supported.
  Fresh uses --session-id.
  Follow-up with appended messages uses --resume.
  System prompt is fresh-only.
  Prompt is stdin.

Aux text calls:
  Supported as Hermes-native routing policy.
  Same-message-count calls now fresh-start instead of resuming Continue.
  Cost depends on Hermes auxiliary config; auto uses main model.

Tool calls:
  Supported through MCP bridge, not native Hermes structured tool_calls.
  mcp_tools_serve.py exposes model_tools definitions.
  Agent-loop tools are deliberately excluded:
    todo, memory, session_search, delegate_task
  This avoids Claude CLI bypassing Hermes-owned loop semantics.

Images / vision:
  Not full parity yet.
  Current Claude CLI runtime converts image content blocks to text markers like [image: url].
  It does not yet materialize images and pass Claude CLI @file image refs like OpenClaw does.
  This needs a separate patch before claiming multimodal parity.

Prompt caching:
  Native Anthropic API uses Hermes cache_control markers from agent/prompt_caching.py.
  Claude CLI does not receive those API cache_control markers.
  Claude CLI cost optimization instead relies on Claude Code session state, --session-id, --resume, and avoiding full replay.

Compression/context:
  Hermes compression remains Hermes-owned.
  Claude CLI runtime should not decide compression policy.
  Need tests that compression/session reset starts a fresh Claude CLI session or safe reseed, not stale resume.

Session reset/new chat:
  Should fresh-start because message history is shorter than binding.
  Current patch covers shorter history fresh-start.

Model switching:
  Should pass the selected model via --model on each run.
  Need test that switching model still sends --model and does not break session semantics unexpectedly.

Env/auth:
  Claude CLI subprocess env is sanitized to avoid accidental direct API/proxy/host-managed routing.
```

Recommended no-token unit tests:

```text
1. Text fresh:
   assert --session-id, no --resume, prompt via stdin.

2. Text follow-up:
   assert --resume, only new user delta in stdin.

3. Context drift:
   assert context_changed=True but mode=resume.

4. Same-message aux:
   assert fresh, no --resume, real aux prompt in stdin, not Continue.

5. Reset/shorter history:
   assert fresh, new --session-id.

6. MCP tool bridge:
   assert generated mcp.json points to mcp_tools_serve.py.
   assert enabled tools are passed in HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS.
   assert agent-loop tools are not exposed by mcp_tools_serve.py.

7. Env:
   assert ANTHROPIC_*, CLAUDE_CODE_*, OTEL_*, CLAUDE_CONFIG_DIR,
   and CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST are removed.

8. Image blocks:
   current regression test should document existing behavior:
   image blocks become text markers.
   A later image-parity patch should change this to @file refs.

9. Model switch:
   assert --model reflects requested Hermes model each call.

10. Compression/reset:
   simulate binding with sent_message_count > new message count and assert fresh.
```

Recommended low-token live tests:

```text
A. Two-turn text audit:
   Turn 1 fresh, turn 2 resume.

B. Small harmless tool test:
   Ask for a simple local/context tool that returns tiny output.
   Confirm Claude CLI can call MCP and answer.
   Confirm no API-style Hermes tool_calls are expected.

C. Aux title test:
   Trigger title_generation and confirm it fresh-starts real prompt,
   not mode=resume delta_messages=0 Continue.

D. Reset/new-session test:
   Start a new Telegram session or reset context.
   Confirm first turn fresh-starts because history is shorter/new.

E. Image test:
   Only after image parity is patched.
   Current image behavior should not be treated as full support.
```

Optimization rule:

Do not optimize costs by changing Hermes policy invisibly. First mimic Hermes-native behavior; then add explicit config/policy choices for expensive aux or modality-specific routing.

## Implemented Patch 3: No-Token Parity Tests

Added tests for the current Hermes Claude CLI transport contract.

Covered now:

```text
Text fresh:
  --session-id is passed
  prompt is stdin
  system prompt is not appended to user stdin

Text follow-up:
  --resume is passed
  only the new user delta is sent

Context drift:
  context_changed=True does not block resume

Aux same-message-count:
  fresh-starts and sends real prompt
  no resume Continue behavior

Shorter/reset history:
  fresh-starts with new --session-id

MCP bridge:
  mcp.json points to mcp_tools_serve.py
  enabled tools are passed through env
  session/task/user-task context is passed through env
  --allowedTools mcp__hermes__* is set

MCP exposed tools:
  agent-loop-owned tools are excluded:
    todo, memory, session_search, delegate_task
  enabled-tool filter is honored

Env:
  Anthropic/Claude/OTEL steering env vars are cleared

Current image behavior:
  image blocks become [image: ...] text markers
  no @file image refs yet

Model switch:
  --model reflects the requested Hermes model on each call,
  including resumed calls
```

Verification:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py tests/agent/test_claude_cli_runtime.py mcp_tools_serve.py
venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py -q
16 passed
```

Meaning:

The current transport is now more explicitly tested as a Hermes-compatible Claude CLI proxy. It does not claim perfect Anthropic API parity for tool-call internals or images. Those are documented gaps.

## 2026-05-18 - MCP Toolset Stability Patch

Found Hermes-side churn risk:

- `run_agent.py` forwarded `enabled_tools=list(self.valid_tool_names)` from a Python `set`.
- `ClaudeCliRuntime` accepted `enabled_tools` and request-derived tool names in caller order.
- `_write_mcp_config()` serialized that list directly into `HERMES_CLAUDE_CLI_MCP_ENABLED_TOOLS`.

That does not change which tools are available, but it can produce different MCP config JSON for the same logical Hermes toolset. For Claude Code CLI caching, avoidable MCP/tool config churn is bad, especially after the observed `tools_changed` cache miss on first forced MCP tool use.

Patch made:

- Added stable tool-name normalization in `agent/claude_cli_runtime.py`: de-duplicate and sort names.
- Runtime constructor now stores `enabled_tools` sorted.
- Request-derived tool list is sorted before MCP config generation.
- `_write_mcp_config()` serializes sorted tool names defensively.
- `_write_mcp_config()` writes canonical JSON with sorted keys.
- `run_agent.py` now passes `sorted(self.valid_tool_names)` to fallback tool execution paths.
- Added test coverage for duplicate/unsorted runtime tools and request-derived tools.

This is intentionally small and Hermes-native: no policy change, no tool enablement change, no OpenClaw dependency. It just makes the Claude CLI transport see a stable logical toolset.

Verification:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py tests/agent/test_claude_cli_runtime.py mcp_tools_serve.py run_agent.py
venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py -q
17 passed
```

## 2026-05-18 - Post-Patch Live Telegram Tool Cache Test

After gateway restart, user sent:

```text
Audit B1: antworte nur OK B1

Du musst das Hermes MCP Tool read_file verwenden. Lies die Datei /Users/dio/.hermes/hermes-agent/README.md,
  nur die ersten 3 Zeilen. Antworte danach exakt mit TOOL OK B2.

Du musst wieder das Hermes MCP Tool read_file verwenden. Lies die Datei /Users/dio/.hermes/hermes-agent/
  README.md, nur die ersten 3 Zeilen. Antworte danach exakt mit TOOL OK B3.
```

Hermes runtime logs:

```text
B1 request: mode=resume messages=14 delta_messages=1 context_changed=False prefix_changed=False
B1 response: cached_tokens=18492 cache_write_tokens=9146

B2 request: mode=resume messages=16 delta_messages=1 context_changed=False prefix_changed=False
B2 response: prompt_tokens=12 completion_tokens=126 cached_tokens=55383 cache_write_tokens=545

B3 request: mode=resume messages=18 delta_messages=1 context_changed=False prefix_changed=False
B3 response: prompt_tokens=7 completion_tokens=167 cached_tokens=56480 cache_write_tokens=433
```

Claude JSONL confirmed:

- B2 used `mcp__hermes__read_file` directly.
- B3 used `mcp__hermes__read_file` directly.
- No `ToolSearch` happened for B2/B3.
- No `tools_changed` cache miss happened for B2/B3.
- B2 and B3 both returned the expected final text.

Interpretation:

The first-ever tool activation earlier in the same Claude session still had the expected Claude Code deferred-tool `tools_changed` miss. After that activation, the post-patch repeated MCP tool calls are stable and cheap: hundreds of cache-write tokens instead of tens of thousands, with high cache-read tokens.

B1 had `previous_message_not_found` in Claude diagnostics and wrote 9146 tokens. That appears tied to resuming an old Claude leaf after the long gap/restart, not to MCP tools. The Hermes runtime still resumed the same session and did not replay the full conversation.

## 2026-05-18 - Real-Life Multi-Tool Telegram Test

User sent one realistic task that required creating a temp workspace, writing files, reading files, searching, running terminal, writing a summary, and reading it back. The assistant replied:

```text
Verwendete Hermes MCP Tools: `terminal`, `write_file`, `read_file`, `search_files`.

REALTEST OK
```

Filesystem result verified:

```text
/tmp/hermes-cli-realtest/notes.txt
alpha
beta
gamma

/tmp/hermes-cli-realtest/summary.txt
notes.txt enthaelt drei Zeilen: alpha, beta, gamma.
```

Main Hermes runtime:

```text
request: mode=resume messages=20 delta_messages=1 prompt_chars=761 tools=29
context_changed=False prefix_changed=False

response: prompt_tokens=24 completion_tokens=1088
cached_tokens=284802 cache_write_tokens=4696
```

Claude JSONL confirmed seven direct MCP tool calls in the main session:

- `mcp__hermes__terminal` for `mkdir -p /tmp/hermes-cli-realtest`
- `mcp__hermes__write_file` for `notes.txt`
- `mcp__hermes__read_file` for `notes.txt`
- `mcp__hermes__search_files` for `notes.txt`
- `mcp__hermes__terminal` for `wc -l`
- `mcp__hermes__write_file` for `summary.txt`
- `mcp__hermes__read_file` for `summary.txt`

No `tools_changed` diagnostics were observed in the main run. The tool flow is functionally good and cache behavior is acceptable for a multi-step Opus run: large cache-read, moderate write.

Important follow-up finding:

Immediately after the successful main response, Hermes launched a background memory-review turn:

```text
Review the conversation above and consider saving to memory if appropriate.
```

That auxiliary/memory-review call used a separate old Claude CLI session:

```text
request: mode=resume messages=22 delta_messages=19 prompt_chars=2378 tools=35
session_key=c5e0dd1b9a02a3c10d90bc3c
binding_session_id=99ebf597-cfcc-450e-80e5-d229ca10b3bc
context_changed=True prefix_changed=True

response: cached_tokens=18492 cache_write_tokens=26620
diagnostics: previous_message_not_found
```

Interpretation:

The main user-facing Claude CLI transport now behaves well for multi-tool work. The next real cost risk is not the main MCP bridge but Hermes auxiliary/background tasks, especially memory review, because it can replay a large conversation excerpt into a stale/old Claude CLI session and write ~26k cache tokens just to answer `Nothing to save.`

Potential next patch target:

- Give memory-review/title/compression auxiliary tasks stable, task-specific session keys that do not reuse old unrelated background sessions.
- For one-shot review tasks, prefer fresh session over resuming an ancient background session when `context_changed=True` and `prefix_changed=True`.
- Optionally route cheap auxiliary tasks to a cheaper configured model or disable CLI routing for memory review if no cheap provider exists.
- Ensure auxiliary calls preserve Hermes behavior but avoid carrying old stale Claude session baggage.

## 2026-05-18 - Background Review Claude CLI Session-Key Patch

Patch made for the observed memory-review cost issue:

- Background review forks now receive a task-scoped `gateway_session_key`.
- Key shape:

```text
<parent_gateway_session_key or parent_session_id>:background_review:<memory|skills|memory_skills>
```

Why:

Before this patch, the review fork did not pass `gateway_session_key` into `AIAgent`. When the fork used `api_mode=claude_cli`, `ClaudeCliRuntime` fell back to the process cwd as its session key. That caused unrelated background review jobs to share the same Claude CLI binding, for example `session_key=c5e0dd1b9a02a3c10d90bc3c`, and resume old stale Claude sessions such as `99ebf597-cfcc-450e-80e5-d229ca10b3bc`.

Observed bad behavior before patch:

```text
request: mode=resume messages=22 delta_messages=19 prompt_chars=2378
session_key=c5e0dd1b9a02a3c10d90bc3c
context_changed=True prefix_changed=True
response: cached_tokens=18492 cache_write_tokens=26620
diagnostics: previous_message_not_found
```

Expected effect:

Background memory/skill reviews remain Hermes-native, but their Claude CLI cache bindings are isolated per parent chat/session and per review type. They should no longer resume ancient unrelated background sessions keyed only by cwd.

Additional bug fixed while testing:

- The background-review success summary code read `_session_messages` after `review_agent = None`, so summaries could be silently lost. It now snapshots `review_messages` before closing/nulling the review agent.

Verification:

```text
venv/bin/python -m py_compile run_agent.py tests/run_agent/test_background_review.py
venv/bin/python -m pytest tests/run_agent/test_background_review.py tests/run_agent/test_background_review_cache_parity.py tests/run_agent/test_background_review_toolset_restriction.py -q
10 passed

venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py tests/run_agent/test_background_review.py tests/run_agent/test_background_review_cache_parity.py tests/run_agent/test_background_review_toolset_restriction.py -q
27 passed
```

## 2026-05-18 - Post-Restart AUX Tool Test

User sent a real Telegram task after gateway restart. The agent used:

```text
Verwendete Hermes MCP Tools: terminal, write_file, read_file.

AUXTEST OK
```

Verified filesystem output:

```text
/tmp/hermes-cli-aux-test/data.txt
one
two
three
```

Main Hermes run:

```text
request: mode=resume model=claude-opus-4-7 messages=22 delta_messages=1 prompt_chars=529 tools=29
session_key=040d3ea152e49bef40a6cf37
context_changed=False prefix_changed=False

response:
prompt_tokens=10 completion_tokens=442
cached_tokens=154073
cache_write_tokens=15801
```

Claude JSONL showed direct MCP calls:

- `mcp__hermes__terminal` for `mkdir`
- `mcp__hermes__write_file` for `data.txt`
- `mcp__hermes__read_file` for `data.txt`
- `mcp__hermes__terminal` for `wc -l`

No `tools_changed` diagnostics were observed after the earlier stable-toolset patch.

One cache diagnostic appeared on the first tool step:

```text
cache_miss_reason={"type":"system_changed","cache_missed_input_tokens":13589}
```

Interpretation:

The user-facing main route is working: it resumes the intended chat session, sends only one new user message, invokes Hermes MCP tools directly, and does not fall back to deferred `ToolSearch` or tool-list churn.

The ~15.8k cache write on this first post-restart tool turn is probably restart/system-prompt related, not a repeated full-history replay. Subsequent tool steps inside the same Claude run had small cache writes. This should be watched across the next same-context message; if the next message has no restart/system change, cache writes should drop back to small deltas.

Background memory review did not trigger during this AUX test, so the new background-review session-key patch is covered by unit tests but not yet live-observed. Importantly, no new post-patch log entry used the old cwd-based background session key `c5e0dd1b9a02a3c10d90bc3c` or old Claude session `99ebf597-cfcc-450e-80e5-d229ca10b3bc`.

## 2026-05-18 - Delayed Same-Context Follow-Up CHECK2

User waited roughly 46 minutes after `AUXTEST OK`, then sent a same-chat follow-up:

```text
Bitte lies nochmal /tmp/hermes-cli-aux-test/data.txt, zähle die Zeilen mit terminal und antworte nur mit CHECK2 OK plus verwendete Tools.
```

Observed Hermes request:

```text
request: mode=resume model=claude-opus-4-7 messages=24 delta_messages=1 prompt_chars=145 tools=29
session_key=040d3ea152e49bef40a6cf37
binding_session_id=d96fea05-8f21-44af-a475-aeffd808787c
sent_messages=22
context_changed=False prefix_changed=False

response:
prompt_tokens=8 completion_tokens=227
cached_tokens=103304
cache_write_tokens=450
```

Claude JSONL showed direct MCP calls:

- `mcp__hermes__read_file`
- `mcp__hermes__terminal`

Per-step Claude usage:

```text
read_file: cache_creation_input_tokens=125 cache_read_input_tokens=34293
terminal:  cache_creation_input_tokens=175 cache_read_input_tokens=34418
final:     cache_creation_input_tokens=150 cache_read_input_tokens=34593
```

Interpretation:

This is the desired behavior. The delay did not force a fresh session, did not trigger `previous_message_not_found`, did not trigger `system_changed`, and did not replay the full conversation. Cache writes were small deltas only. The post-restart `system_changed` cost from the previous test was a one-time restart/system cache effect, not a persistent bug in the same-context Claude CLI route.

## 2026-05-18 - Browser Realtest

User sent a more complex Telegram task requiring browser/web, file, and terminal tools.

Assistant response:

```text
Verwendete Hermes MCP Tools: terminal, browser_navigate, write_file, read_file.

BROWSER REALTEST OK
```

Hermes log confirms a local browser session was created:

```text
tools.browser_tool: Created local browser session h_b035bc3d36 for task 040d3ea152e49bef40a6cf37
```

Main Hermes request:

```text
request: mode=resume model=claude-opus-4-7 messages=26 delta_messages=1 prompt_chars=1169 tools=29
session_key=040d3ea152e49bef40a6cf37
binding_session_id=d96fea05-8f21-44af-a475-aeffd808787c
context_changed=False prefix_changed=False

response:
prompt_tokens=18 completion_tokens=1163
cached_tokens=318022
cache_write_tokens=10762
latency=43.5s
```

Generated file:

```text
/tmp/hermes-browser-realtest/report.md
```

Finding:

The browser really ran through Hermes/Claude CLI. It may not show a visible browser window because Hermes creates a controlled local browser session for the task, often effectively headless or not user-visible.

Cost issue:

Browser tool output is much larger than file/terminal output. The Python downloads page snapshot contained around 988 elements and the tool result included a long accessibility snapshot. That caused a meaningful cache write:

```text
browser/downloads step: cache_creation_input_tokens=4189 cache_read_input_tokens=40271
aggregate turn: cache_write_tokens=10762
```

This is not a resume/cache-routing failure. It is tool-result bloat from rich browser snapshots. The main route still resumed correctly and no `tools_changed`, `system_changed`, or `previous_message_not_found` diagnostics were observed for this browser turn.

Potential optimization target:

- Add a Claude CLI browser-output compaction/filter layer for `browser_navigate`/`browser_snapshot`.
- Preserve Hermes tool semantics, but cap or summarize very large snapshots before they enter Claude CLI context.
- Prefer extracting title, URL, key headings, visible button/link matches, and a bounded number of relevant lines over passing the full accessibility tree when the page is large.
- Keep an opt-in escape hatch for full snapshots when needed.

## 2026-05-18 - Browser Vision Realtest

User sent a real Telegram task requiring `browser_navigate`, `browser_vision`, file tools, and terminal.

Assistant response:

```text
Verwendete Hermes MCP Tools: terminal, browser_navigate, browser_vision, write_file, read_file.

BROWSER VISION OK
```

Main Hermes route:

```text
request: mode=resume model=claude-opus-4-7 messages=28 delta_messages=1 prompt_chars=875 tools=29
session_key=040d3ea152e49bef40a6cf37
binding_session_id=d96fea05-8f21-44af-a475-aeffd808787c
context_changed=False prefix_changed=False
```

The main route was still healthy. However, `browser_vision` exposed a serious auxiliary-route cost issue.

During the `browser_vision` tool call, Hermes routed the internal vision analysis through `claude_cli`:

```text
Auxiliary vision: using anthropic (claude-opus-4-7) at claude-cli://local
Claude CLI runtime request:
mode=fresh model=claude-opus-4-7 messages=1 delta_messages=1
prompt_chars=693526 tools=0

response:
prompt_tokens=7 completion_tokens=996
cached_tokens=697661
cache_write_tokens=660976
```

Interpretation:

This is not acceptable for real-life Opus Max usage. The browser screenshot was converted into a huge image payload in the auxiliary vision request. Because the configured auxiliary vision model auto-detected the main Anthropic/Claude route and used `claude_cli`, the Claude CLI transport received a huge prompt payload. This is different from the normal main chat path and can burn usage very fast.

This is also likely not semantically equivalent to a native vision-capable API path. Hermes' `browser_vision` is designed to capture a screenshot and send it as an image part to a vision model, returning a text analysis plus `screenshot_path`. The Claude CLI bridge currently does not provide a proven native image-part path for these auxiliary vision calls; it risks treating the image data as prompt text.

Required before real-life use:

- Do not route auxiliary vision through `claude_cli` unless the bridge supports image parts in a bounded, native way.
- Prefer Hermes-native vision routing for `browser_vision`: use configured `auxiliary.vision` provider/model if available, or fail clearly with an instruction to configure a real vision provider.
- Keep main chat Claude CLI routing unchanged.
- Add a regression test that `browser_vision`/vision auxiliary does not pass huge data URLs through `ClaudeCliRuntime._format_messages`.

Operational guidance until patched:

- Avoid `browser_vision` with the Claude CLI route.
- `browser_navigate`/text snapshots are acceptable and Hermes-native.
- File/terminal/browser text tools remain healthy.

## 2026-05-18 - Hermes Routing Map for Claude CLI Compatibility

The correct target architecture is not many one-off patches. Hermes has a central auxiliary router plus the main agent runtime. Claude CLI should sit behind the same runtime interface and only add transport/session safety.

Relevant central files:

- Main agent runtime: `run_agent.py`
- Claude CLI transport: `agent/claude_cli_runtime.py`
- Claude CLI OpenAI-style client shim for auxiliary calls: `agent/claude_cli_client.py`
- Auxiliary router: `agent/auxiliary_client.py`
- Tool dispatcher: `model_tools.py`
- Browser tool implementation: `tools/browser_tool.py`

Current configured main runtime:

```text
model.provider: anthropic
model.api_mode: claude_cli
auxiliary.vision.provider: auto
auxiliary.*.provider: auto
```

Main route:

```text
Telegram/Gateway
  -> AIAgent._run()
  -> api_mode=claude_cli
  -> ClaudeCliRuntime.complete()
  -> Claude Code CLI
```

This route is healthy after patches:

- Stable session key per Telegram chat/session.
- `--session-id` for fresh.
- `--resume` for resume.
- Sends only delta messages after resume.
- Stable sorted MCP tools.
- No `tools_changed` after toolset stabilization.

Tool route:

```text
Claude Code CLI
  -> Hermes MCP bridge (`mcp_tools_serve.py`)
  -> model_tools.handle_function_call()
  -> tools.registry.dispatch()
  -> tool result back to Claude Code CLI
```

This route preserves Hermes semantics. Tool results are the same string payloads Hermes would append for API providers, subject to existing Hermes tool-result storage/truncation. Normal file/terminal/browser text tools are healthy.

Browser route:

```text
browser_navigate
  -> tools/browser_tool.py
  -> opens local/managed browser session
  -> returns JSON with URL/title and compact text snapshot
```

`browser_navigate` is Hermes-native and should not be Claude-CLI-special-cased. It does not send a screenshot/image to the main model. It returns a text snapshot, already capped/truncated by Hermes (`SNAPSHOT_SUMMARIZE_THRESHOLD = 8000`).

Browser vision route:

```text
browser_vision
  -> screenshot capture
  -> agent.auxiliary_client.call_llm(task="vision", messages=[text, image_url])
  -> returns text analysis + screenshot_path to main agent
```

This is the problem path today. With `auxiliary.vision.provider: auto` and main provider `anthropic` + `api_mode=claude_cli`, `resolve_vision_provider_client()` explicitly chooses Claude CLI:

```text
Vision auto-detect: routing main provider anthropic (...) through claude_cli
```

That caused the screenshot data URL to be flattened by `ClaudeCliRuntime._content_to_text()` into:

```text
[image: data:image/png;base64,...]
```

and produced:

```text
prompt_chars=693526
cache_write_tokens=660976
```

This is not a normal main-route resume/cache issue. It is a multimodal auxiliary-routing issue.

Text auxiliary route:

```text
compression / web_extract / title_generation / session_search / skills_hub / memory review
  -> agent.auxiliary_client.call_llm() or async_call_llm()
  -> _resolve_task_provider_model(task)
  -> _get_cached_client(...)
```

For text tasks, auto mode currently starts with the main provider/model. Therefore, when main provider is Anthropic through Claude CLI, text auxiliaries can also route through Claude CLI. This may be acceptable for small text tasks but can be expensive for large compression/web extraction. Background review already had a stale-session issue and was patched with task-scoped `gateway_session_key`.

Compression route:

```text
AIAgent context_compressor
  -> auxiliary_client.get_text_auxiliary_client("compression")
  -> likely main provider in auto mode unless configured
```

This needs controlled testing, not live Opus spam. It may be okay if session keys are stable, but if compression sends huge text through Claude CLI it can be expensive. This is Hermes behavior in auto mode, but users may want a cheaper explicit `auxiliary.compression` backend.

Routing principle going forward:

- Do not rewrite Hermes tool outputs in the Claude CLI bridge.
- Do not add browser-specific filtering in Claude CLI.
- Add a late transport safety fuse in `ClaudeCliRuntime` so unsupported/huge image data URLs cannot silently burn usage.
- Fix central auxiliary vision routing so `task="vision"` does not auto-route to Claude CLI unless a real bounded/native image path exists.
- Keep text auxiliary routing Hermes-compatible, but consider explicit config recommendations for cheaper aux tasks.

Minimal safe patch targets:

1. `agent/claude_cli_runtime.py`: detect `data:image/` and oversized prompt payloads before invoking Claude CLI; fail clearly instead of spending tokens.
2. `agent/auxiliary_client.py`: in `resolve_vision_provider_client(auto)`, skip `main_provider == "anthropic" and main_api_mode == "claude_cli"` for vision and fall through to OpenRouter/Nous/custom/native Anthropic API backends. If none exist, fail with a clear "configure auxiliary.vision" error.
3. Tests: assert vision auto with Anthropic+Claude CLI does not build a Claude CLI auxiliary client; assert runtime fuse blocks huge data URLs.

## 2026-05-18 - OpenClaw Reference Check for CLI Images / Browser / Media

Official OpenClaw docs checked:

- `https://docs.openclaw.ai/gateway/cli-backends`
- `https://docs.openclaw.ai/tools/browser`
- `https://docs.openclaw.ai/nodes/media-understanding`
- GitHub issue: `openclaw/openclaw#4` ("Images not passed to Claude CLI - only path reference in text")

Findings:

OpenClaw's CLI backend is capability-aware, not a raw "dump every API payload into prompt text" bridge.

CLI backend behavior:

- CLI backends select a provider prefix such as `codex-cli/...`.
- They build the normal OpenClaw prompt/workspace context.
- They execute the CLI with a session id when supported.
- They persist session ids so follow-up turns resume.
- Current docs describe `bundleMcp: true` for exposing gateway tools through a generated MCP bridge.

Images:

- OpenClaw writes base64 images to temp files.
- If the backend has `imageArg`, those temp file paths are passed as CLI args.
- If `imageArg` is missing, OpenClaw may append file paths to the prompt as path injection.
- It does not intentionally inline giant `data:image/...base64` strings into the text prompt.
- A GitHub issue explicitly identified plain text path references as insufficient for Claude CLI image visibility and suggested passing image paths via an image flag instead.

Browser:

- OpenClaw browser uses text snapshots for agent navigation.
- Snapshot modes include AI snapshot, ARIA/accessibility snapshot, role snapshots, compact/efficient modes, and optional labels.
- Screenshots are separate from snapshots.
- `--labels` adds a viewport screenshot with overlayed refs, but normal snapshots remain text/ref based.

Media understanding:

- OpenClaw can pre-digest inbound media before the reply pipeline.
- It preserves original media delivery to the model where applicable.
- Recommended `maxChars` is 500 for image/video summaries.
- If the active primary image model supports native vision, OpenClaw skips the summary block and passes the original image to the model instead.
- Auto-detect order for image understanding includes active reply model, `agents.defaults.imageModel`, and provider auth fallbacks.
- CLI media entries use file-path templates such as `{{MediaPath}}`, not base64 prompt blobs.

Conclusion for Hermes Claude CLI:

Our observed `prompt_chars=693526` / `cache_write_tokens=660976` browser_vision run is not aligned with OpenClaw's documented pattern. The OpenClaw-like approach is:

- Convert base64 image payloads to temp files if a CLI image path mechanism exists.
- Otherwise do not silently flatten the image into text.
- Keep browser snapshots as bounded text.
- Keep media/vision summaries bounded.
- Use capability routing and explicit image/vision backends instead of treating Claude CLI as a raw multimodal API endpoint.

## 2026-05-18 - OpenClaw GitHub Code Check: Claude CLI Backend Internals

GitHub source checked on `openclaw/openclaw` `main`:

- `extensions/anthropic/cli-backend.ts`
- `src/agents/cli-runner/prepare.ts`
- `src/agents/cli-runner/execute.ts`
- `src/agents/cli-runner/helpers.ts`
- `src/agents/cli-runner/bundle-mcp.ts`
- `src/agents/cli-session.ts`
- `src/agents/cli-runner.helpers.test.ts`
- `src/plugins/cli-backend.types.ts`

Important Claude CLI backend defaults:

- Provider id is `claude-cli`.
- Command is `claude`.
- Fresh args use `-p --output-format stream-json --include-partial-messages --verbose --setting-sources user --allowedTools mcp__openclaw__*`.
- Resume args are the same plus `--resume {sessionId}`.
- Input is `stdin`.
- Output is `jsonl`.
- Model is passed with `--model`.
- New sessions use `--session-id`.
- System prompt is written to a file and passed with `--append-system-prompt-file`.
- System prompt is only sent on the first/new session.
- `bundleMcp: true`, `bundleMcpMode: "claude-config-file"`.
- Native tools are marked `always-on`.
- `imageArg: "@"`, `imagePathScope: "workspace"`.
- `serialize: true`.

Session/cache strategy found in code:

- OpenClaw stores a CLI session binding per provider.
- Session reuse is invalidated by:
  - auth profile mismatch,
  - auth epoch mismatch,
  - system prompt hash mismatch,
  - MCP config/resume hash mismatch,
  - missing Claude CLI transcript.
- Static system-prompt hash excludes per-message inbound metadata, so normal message metadata does not churn the Claude session.
- MCP config hash is canonicalized for resume: the loopback port is normalized to `<openclaw-loopback>`, so changing local MCP ports does not reset the session.
- If no reusable session exists, OpenClaw can reseed from the raw OpenClaw transcript (`reseedFromRawTranscriptWhenUncompacted: true` for Claude CLI).
- Claude CLI runs are serialized by session id on resumed sessions and by workspace on fresh runs.

Image/media handling found in code:

- `prepareCliPromptImagePayload()` is the central image bridge for CLI runs.
- Images are discovered from prompt refs or passed explicitly as `ImageContent`.
- Images are sanitized with `MAX_IMAGE_BYTES`.
- `writeCliImages()` decodes base64 into real files.
- Paths are content-addressed by SHA-256 of mime type + base64 data, so the same image gets the same path across runs.
- For workspace-scoped backends, files are written under `.openclaw-cli-images` in the workspace.
- If the backend has a real image arg like `--image`, OpenClaw passes image paths as argv.
- If the backend is stdin or `imageArg` is `"@"`, OpenClaw appends file paths, optionally `@`-prefixed, to the prompt.
- The tests explicitly assert that hydrated media refs become image paths and that the CLI prompt/argv contains `openclaw-cli-images`, not the original base64.

MCP/tool bridge found in code:

- `prepareCliBundleMcpConfig()` merges configured MCP servers plus the OpenClaw loopback server.
- For Claude, it writes a temporary `mcp.json` and injects Claude MCP config args.
- It computes both a raw MCP config hash and a canonical resume hash.
- The canonical resume hash normalizes localhost loopback port churn, which is important for avoiding unnecessary Claude CLI session resets.
- Env passed to the CLI includes OpenClaw MCP token/session/agent/channel metadata.
- Env cleanup explicitly deletes `CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST` before spawning Claude CLI.

Execution flow found in code:

```text
prepareCliRunContext()
  -> resolve backend/config/auth/session reuse
  -> prepare bundled MCP config
  -> build system prompt
  -> prepare optional history reseed prompt
  -> executePreparedCliRun()
       -> first run: send history prompt/system prompt/session id
       -> resume: send only current prompt with --resume
       -> prepareCliPromptImagePayload()
       -> resolve stdin/argv
       -> spawn CLI and parse JSONL
```

Conclusion from GitHub code:

OpenClaw does not model Claude CLI as an OpenAI/Anthropic API clone where every message block is converted into text. It has a generic CLI runner with backend capability flags. For Claude CLI it relies on:

- Claude's own session ids and `--resume`.
- Stable system-prompt-on-first-session behavior.
- Stable/canonical MCP config hashing.
- A bundled MCP bridge for tools.
- Stable image files/paths instead of base64 text blobs.
- Serialization around Claude CLI sessions.

Hermes implication:

Our current Hermes Claude CLI path is already close on core chat/tools/session behavior:

- `--session-id` fresh and `--resume` follow-up.
- stdin prompt.
- system prompt file only on fresh.
- MCP tools exposed to Claude.
- serialized same-session calls.
- env cleanup for Anthropic/Claude variables.

The largest divergence is image/vision:

- OpenClaw writes image bytes to stable files and passes paths/args.
- Hermes currently flattens `image_url` data URLs into text in `ClaudeCliRuntime._content_to_text()`.
- This caused the expensive `browser_vision` run.

Most OpenClaw-aligned next patch:

1. Add a central Claude CLI payload guard: structured image parts or `data:image/...base64` must not be flattened into prompt text.
2. For `auxiliary.vision.provider=auto`, do not select Claude CLI unless Hermes has a native image-file path transport for Claude CLI.
3. Optional later: implement OpenClaw-style stable image file hydration and path injection if the installed Claude CLI supports image path input reliably.
4. Keep browser navigation snapshots text-based and bounded; do not special-case browser output inside the Claude CLI bridge.

## 2026-05-18 - Hermes Patch: OpenClaw-Style Image Hydration for Claude CLI

Implemented in `agent/claude_cli_runtime.py`:

- Added `_ClaudeCliImageHydrator`.
- Structured image parts are no longer flattened as `[image: data:image/png;base64,...]`.
- `data:image/...;base64,...` payloads are decoded to stable content-addressed files under:

```text
<Claude CLI cwd>/.hermes-claude-cli-images/<sha256>.<ext>
```

- Claude CLI prompt now receives `@/absolute/path/to/image.png`.
- Existing `file://...` or local path image refs are converted to `@/absolute/path`.
- Remote image URLs stay as short text refs (`[image URL: ...]`) so they do not burn base64 tokens.
- A safety fuse rejects any raw `data:image/` that would still remain in prompt text after hydration.
- Default raw image byte ceiling is 20 MB and can be overridden by `HERMES_CLAUDE_CLI_MAX_IMAGE_BYTES`.

Why this matches OpenClaw:

- OpenClaw writes CLI images to stable files instead of inlining base64.
- OpenClaw's Claude CLI backend uses stdin and `imageArg: "@"`, causing image paths to appear in the prompt as `@path`.
- Hermes now follows the same broad shape for Claude CLI, while keeping Hermes routing and aux/tool behavior intact.

Tests added/updated:

- File image refs become `@path`.
- Data image refs are materialized to `.hermes-claude-cli-images`.
- Data URL/base64 text no longer appears in Claude CLI stdin.

Validation:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py tests/agent/test_claude_cli_runtime.py
venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py -q
# 18 passed

venv/bin/python -m pytest tests/agent/test_claude_cli_runtime.py tests/run_agent/test_background_review.py tests/run_agent/test_background_review_cache_parity.py tests/run_agent/test_background_review_toolset_restriction.py -q
# 28 passed
```

## 2026-05-18 - Hermes Patch: Task-Scoped Claude CLI Auxiliary Sessions

Problem found after the image-hydration test:

- `browser_vision` correctly used Claude CLI with `cli_images=1`.
- Immediately after, `title_generation` reused/resumed the same generic auxiliary Claude CLI session.
- This did not reintroduce base64 bloat, but it was bad context hygiene: vision, title generation, compression, etc. could bleed into one another's Claude session.

Implemented:

- `ClaudeCLIClient` now accepts `session_key` and `task_id`.
- `_build_claude_cli_auxiliary_client(..., task=...)` scopes Claude CLI auxiliary sessions to:

```text
auxiliary:vision
auxiliary:title_generation
auxiliary:compression
auxiliary:web_extract
...
```

- `call_llm(task=...)`, `async_call_llm(task=...)`, `_get_cached_client(...)`, `resolve_provider_client(...)`, `_resolve_auto(...)`, and `resolve_vision_provider_client(...)` now propagate the task name when building Claude CLI auxiliary clients.
- The auxiliary client cache key now includes the task scope, so task-scoped Claude CLI clients do not collapse into one shared generic aux client.

Related robustness fix:

- Codex auxiliary timeout handling now closes/evicts the poisoned client even when the synchronous deadline check fires before the background timeout timer.

Validation:

```text
venv/bin/python -m py_compile agent/claude_cli_client.py agent/auxiliary_client.py tests/agent/test_auxiliary_client.py
venv/bin/python -m pytest tests/agent/test_auxiliary_client.py::TestClaudeCliAuxiliarySessions tests/agent/test_claude_cli_runtime.py -q
# 19 passed

venv/bin/python -m pytest tests/agent/test_auxiliary_client.py tests/agent/test_claude_cli_runtime.py tests/run_agent/test_background_review.py tests/run_agent/test_background_review_cache_parity.py tests/run_agent/test_background_review_toolset_restriction.py -q
# 184 passed
```

Expected live log after restart:

- Browser vision auxiliary call: `task_id=auxiliary:vision`, `cli_images=1`.
- Title generation auxiliary call: `task_id=auxiliary:title_generation`, `cli_images=0`.
- Title generation should not resume the vision auxiliary Claude CLI session.

## 2026-05-18 - Live Test: Telegram `/new` Creates Fresh Claude CLI Session

User first ran the new-session test without sending `/new`; logs showed the old Hermes
session and Claude CLI resumed the existing Claude session. User then sent `/new` and
repeated the same test.

Confirmed after real `/new`:

```text
Hermes session: 20260518_221939_001b648f
Gateway inbound NEW_SESSION_CLI_TEST: 2026-05-18 22:19:52
run_agent history=0
Claude CLI request:
  mode=fresh
  model=claude-opus-4-7
  messages=2
  delta_messages=2
  prompt_chars=361
  hermes_session_id=20260518_221939_001b648f
  fresh_reason=history_shorter_than_binding
  previous binding_session_id=846e8430-62a3-4ab0-8ce5-74046f494203
  requested_session_id=81055b69-55b2-4124-b22d-e0c9807263f7
```

Second message in the new Telegram context:

```text
Gateway inbound NEW_SESSION_RESUME_CHECK: 2026-05-18 22:20:11
run_agent history=2
Claude CLI request:
  mode=resume
  messages=4
  delta_messages=1
  prompt_chars=262
  binding_session_id=81055b69-55b2-4124-b22d-e0c9807263f7
  context_changed=False
  prefix_changed=False
Claude CLI response:
  cached_tokens=48219
  cache_write_tokens=11413
```

Conclusion:

- Telegram `/new` did create a new Hermes session.
- The Claude CLI runtime detected the shorter history and started a fresh Claude CLI
  session instead of continuing the old one.
- The following message resumed that new Claude CLI session and sent only one delta
  message.
- This matches the intended session behavior.

## 2026-05-18 - Hermes Patch: `/reasoning` Maps to Claude CLI `--effort`

Problem:

- Hermes already loads `agent.reasoning_effort` and gateway `/reasoning` session
  overrides into `reasoning_config`.
- The Claude CLI runtime accepted `reasoning_config` but discarded it, so Telegram
  `/reasoning high` did not affect the actual Claude Code CLI process.

Implemented:

- Claude CLI runtime now translates Hermes reasoning effort into the CLI flag:

```text
minimal -> --effort low
low     -> --effort low
medium  -> --effort medium
high    -> --effort high
xhigh   -> --effort max
max     -> --effort max
none    -> remove configured --effort for that call
```

- The effort level is passed only as a command argument, never injected into the
  prompt text.
- For Claude CLI / Opus, prefer `/reasoning max`. Hermes `/reasoning xhigh`
  remains accepted as a compatibility alias.
- Effort is intentionally not part of the Claude CLI context/session hash, so
  switching effort does not force a full-history replay by itself.
- Runtime request logs now include `cli_effort=<value>` for verification.
- `ClaudeCLIClient` forwards `reasoning_config` into the runtime so auxiliary or
  OpenAI-facade paths do not drop it.

Validation:

```text
venv/bin/python -m py_compile agent/claude_cli_runtime.py agent/claude_cli_client.py
venv/bin/python -m pytest -n0 tests/agent/test_claude_cli_runtime.py -q
# 22 passed

venv/bin/python -m pytest -n0 \
  tests/agent/test_claude_cli_runtime.py \
  tests/agent/test_auxiliary_client.py \
  tests/gateway/test_reasoning_command.py \
  tests/test_hermes_constants.py \
  -q
# 230 passed
```

## Update Strategy for This Private Claude CLI Patch

Goal:

- Keep Hermes as close to upstream as possible.
- Keep the Claude Code CLI workaround isolated behind provider/runtime adapter code.
- Avoid patching many individual feature paths unless the native Hermes path already
  needs a bridge into Claude CLI.

Current local branch:

```text
codex/claude-cli-provider
```

Recommended update flow:

```bash
git fetch origin
git checkout codex/claude-cli-provider
git rebase origin/main
```

If conflicts happen, resolve in this order:

1. Preserve upstream Hermes behavior first.
2. Reapply only the Claude CLI adapter/runtime bridge.
3. Keep image handling as `@/absolute/path` file hydration, not base64 prompt text.
4. Keep auxiliary Claude CLI sessions task-scoped (`auxiliary:vision`,
   `auxiliary:title_generation`, etc.).
5. Keep `/new` behavior: shorter/new Hermes history must create a fresh Claude CLI
   session, then later turns resume that new session.

Files that intentionally contain most of the patch surface:

```text
agent/claude_cli_runtime.py
agent/claude_cli_client.py
agent/auxiliary_client.py
run_agent.py
mcp_tools_serve.py
.gitignore
tests/agent/test_claude_cli_runtime.py
tests/agent/test_auxiliary_client.py
tests/run_agent/test_background_review.py
tests/run_agent/test_provider_parity.py
tests/run_agent/test_async_httpx_del_neuter.py
tests/agent/test_context_compressor_summary_continuity.py
```

Post-update validation checklist:

```bash
venv/bin/python -m py_compile \
  agent/claude_cli_runtime.py \
  agent/claude_cli_client.py \
  agent/auxiliary_client.py \
  run_agent.py \
  mcp_tools_serve.py

venv/bin/python -m pytest -n0 \
  tests/agent/test_claude_cli_runtime.py \
  tests/agent/test_auxiliary_client.py \
  tests/run_agent/test_background_review.py \
  tests/run_agent/test_provider_parity.py \
  tests/run_agent/test_async_httpx_del_neuter.py \
  tests/agent/test_context_compressor_summary_continuity.py \
  -q
```

Live smoke test after restart:

1. Send a normal Telegram message that uses terminal/read/write/search.
2. Check logs for main Claude CLI:

```text
mode=resume
delta_messages=1
context_changed=False
prefix_changed=False
```

3. Send a browser vision test.
4. Check logs for vision:

```text
task_id=auxiliary:vision
cli_images=1
prompt_chars should stay small
no raw data:image payload
```

5. Send `/new`, then one follow-up test.
6. Check logs:

```text
first turn after /new: mode=fresh
second turn after /new: mode=resume
```

Red flags after future updates:

- `prompt_chars` suddenly hundreds of thousands for vision.
- `data:image/...base64` appears in Claude CLI stdin/log diagnostics.
- title/compression/web_extract resumes the vision auxiliary session.
- `/new` continues the old Claude CLI session.
- `delta_messages` grows unexpectedly for normal follow-up turns.

Git safety:

- Do not push this branch to `origin` (`NousResearch/hermes-agent`).
- Push only to a private remote or a private repository controlled by the user.
- At the time this note was written, `fork` pointed at `Flamrru/hermes-agent`, which
  GitHub reported as a public fork. Treat that as not private unless its visibility
  is changed or a separate private remote is created.
