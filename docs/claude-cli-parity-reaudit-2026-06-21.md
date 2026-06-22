# Claude CLI Parity Re-Audit - 2026-06-21

Status: research/audit note only. No code changes were made for this audit.

## Scope

Re-check after the branch was rebased onto current upstream. Focus:

- Claude CLI runtime as Hermes provider bridge
- Hermes MCP tool routing
- Browser delegation through Codex/OpenAI
- Research skill browser path
- Web/search/extract tool availability
- Compression, memory, skills, gateway/runtime config

## Repository State

- Branch: `codex/claude-cli-provider`
- Upstream comparison after fetch: `HEAD...origin/main = 80 0`
- Meaning: local branch is ahead of `origin/main` and not missing upstream commits.
- Worktree was clean at audit time.

## Main Conclusion

The upstream parity gap found earlier is mostly resolved. The important upstream features are now present:

- between-turn MCP refresh
- compression interrupt protection
- compression auth-failure abort behavior
- `compression.in_place` support
- MCP elicitation/resource/prompt/keepalive work
- Claude CLI bridge still using Hermes tools through MCP instead of Claude Code native tools
- browser delegation to Codex/OpenAI child still present

The remaining issues are mostly operational/configuration or small contract drift, not a broken Claude CLI bridge.

## Findings

### 1. Browser Delegate Is The Intended Path

`browser_delegate` is working as designed.

It keeps Hermes/Opus/Claude CLI as the parent orchestrator and creates a constrained Codex/OpenAI child for heavy browser work. The child gets Hermes browser/web/vision toolsets and reports back a compact artifact.

This is the right architecture for:

- Perplexity/ChatGPT Deep Research
- complex web-app flows
- multi-step browser work
- checkout preparation
- visual/browser debugging
- any task where Codex is better as the browser operator

This is not a gap.

Relevant code:

- `tools/browser_delegate_tool.py`
- child toolsets: `["browser", "web", "vision"]`
- effective provider: `openai-codex`
- effective model resolved in this environment: `gpt-5.5`

### 2. Direct Browser Tools In Parent Are Okay

The parent Opus/Hermes toolset still includes direct browser tools. That is not a bug.

This is useful for simple browser tasks:

- open a page
- check login state
- inspect a page quickly
- take a screenshot
- simple navigation

Recommended routing policy:

- simple page/browser checks: parent Opus can do directly
- heavy browser operation: `browser_delegate`
- no need to force all browser calls through Codex right now

No action recommended.

### 3. Native Web Search/Extract Is Not Active

Hermes has native `web_search` and `web_extract` tools in code, but they are not currently available at runtime.

Observed tool inventory:

- `web 0 []`
- `hermes-cli` does not expose `web_search` or `web_extract`

Cause:

- `web.backend`, `web.search_backend`, `web.extract_backend` are empty
- no Firecrawl/Tavily/Exa/Parallel backend is configured
- `ddgs` is not installed

Impact:

- Opus cannot currently use native `web_extract`
- Codex browser child also does not receive native web tools in practice
- Research still relies on browser or shell/script fallbacks for retrieval

Current decision:

This is a real availability gap, but not urgent. The current browser/research workflow still works. Do not act unless we want cheaper/faster non-browser retrieval.

If we later act:

- `ddgs` can enable search-only, no API key
- Firecrawl/Tavily/Exa/Parallel are needed for real `web_extract`
- self-hosted Firecrawl is the most Hermes-native non-cloud option

### 4. Memory Contract Drift

Focused test matrix found two failures in `tests/tools/test_memory_tool.py`.

Failures:

- test expects old phrase `FULL MEMORY RECOVERY` in memory tool schema
- test expects successful `add` response to include `entries`

But the current implementation intentionally moved toward batch recovery:

- full memory recovery should happen through one atomic `operations` batch
- success responses no longer echo all entries
- the same test file also contains a newer assertion saying success response should not echo full entries

Assessment:

This is a real test/contract drift, not a browser or Claude CLI bridge bug.

Recommended action:

- reconcile tests and schema around the new batch recovery contract
- keep Claude CLI steering explicit enough that a model knows how to recover when memory is full

### 5. Camofox Config Is Functional But Noisy

Camofox is live through `CAMOFOX_URL` in `~/.hermes/.env`.

Observed:

- Hermes dotenv loader sees `CAMOFOX_URL`
- Camofox health check passes
- browser tools route into Camofox mode

But config has:

```yaml
browser:
  engine: camofox
```

`browser.engine` only accepts:

- `auto`
- `chrome`
- `lightpanda`

So startup/tool generation logs:

```text
Unknown browser engine 'camofox' (valid: auto, chrome, lightpanda), falling back to 'auto'
```

Assessment:

Low priority. It works because Camofox routing is controlled by `CAMOFOX_URL`, not `browser.engine`.

Recommended action when convenient:

- set `browser.engine: auto`
- keep `CAMOFOX_URL` for Camofox

### 6. Compression Parity Looks Good

The earlier compression gaps are resolved in code:

- `aux_interrupt_protection` is present
- auth failures abort compression instead of rotating into a degraded session
- `compression.in_place` exists

Current config:

```yaml
compression:
  enabled: true
  abort_on_summary_failure: false
  in_place: false
```

Assessment:

No urgent action. `in_place` is available but intentionally off. Enable only if we specifically want less session rotation and then test it.

### 7. Profile/Env Caveat

Default gateway mode is not multiplexed, so global `~/.hermes/.env` works for Camofox/OpenAI/Codex.

If multi-profile gateway multiplexing is enabled later, secrets are profile-scoped. Then browser/Codex env may need to exist in each active profile `.env`, or be explicitly treated as deployment-global.

Assessment:

Not an issue right now.

## Verification Run

Focused tests:

```text
tests/agent/test_claude_cli_runtime.py
tests/agent/test_claude_cli_tool_proxy.py
tests/test_mcp_tools_serve.py
tests/tools/test_browser_delegate_tool.py
```

Result:

```text
91 passed
```

MCP late-refresh tests:

```text
tests/agent/test_turn_context.py
tests/tools/test_refresh_agent_mcp_tools.py
```

Result:

```text
23 passed
```

Larger focus matrix:

```text
563 passed, 2 failed
```

The two failures are both memory contract drift, not Claude CLI/MCP/browser delegate failures.

Critical runtime files compile:

```text
py_compile passed
```

## Recommended Priority

1. Fix memory schema/test contract around full-memory recovery.
2. Keep browser routing as-is: Opus direct for simple browser tasks, `browser_delegate` for heavy browser work.
3. Do not act on `web_extract` immediately unless native non-browser retrieval becomes important.
4. Later cleanup: set `browser.engine: auto` to remove the Camofox warning.
5. Optional later: decide whether `compression.in_place` should be enabled after a focused smoke test.

