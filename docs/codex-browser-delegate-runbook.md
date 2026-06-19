# Codex Browser Delegate Runbook / PRD

Status: implemented on private Hermes branch; targeted tests passing.  
Date: 2026-06-19  
Branch context: private Hermes branch `codex/claude-cli-provider`

## Goal

Route browser-heavy work through Codex/GPT while keeping Hermes and Opus as the
main orchestrator.

The target shape:

```text
Opus / Claude CLI Orchestrator
  -> Hermes tool: browser_delegate
    -> Codex child agent
      -> existing Hermes browser tools
        -> existing Hermes browser backend: Camofox/local/Browser Use/Browserbase
```

Opus decides what should happen. Codex performs the browser loop. Hermes remains
the owner of tools, browser sessions, config, logs, approvals, and safety.

## Non-Goals

- Do not switch the whole Hermes session to Codex.
- Do not replace Claude CLI / Opus as orchestrator.
- Do not build a second browser stack.
- Do not bypass Hermes tool routing, Camofox state, session DB, or policies.
- Do not give Codex terminal/file/memory/send-message access for browser tasks.

## Native Hermes Design

Hermes exposes one high-level tool:

```text
browser_delegate
```

The tool is a thin, opinionated wrapper around Hermes subagent delegation.

It starts a child `AIAgent` routed to Codex/OpenAI and restricts that child to
browser-safe toolsets only:

```text
provider: openai-codex
toolsets: ["browser", "web", "vision"]
skip_memory: true
skip_context_files: true
no_terminal: true
no_file_tools: true
no_send_message: true
no_recursive_delegation: true
```

The child uses the existing Hermes tools:

```text
browser_navigate
browser_snapshot
browser_click
browser_type
browser_scroll
browser_back
browser_press
browser_get_images
browser_vision
browser_console
web_search
web_extract
vision_analyze
```

The parent may expose the `browser_delegate` toolset. That toolset includes the
high-level `browser_delegate` tool plus the low-level browser/web/vision tools
needed for Hermes' normal child-toolset intersection. Generic subagents are
still blocked from receiving the `browser_delegate` toolset, so the browser
worker cannot recursively spawn more browser delegates.

Browser backend selection stays exactly where it is today: Hermes config and
environment. If the profile uses Camofox, Codex drives Camofox through Hermes.
If the profile later uses Browser Use, Browserbase, or local CDP, Codex still
uses the same `browser_*` tool surface.

## Tool Contract

Input:

```json
{
  "goal": "What Codex should accomplish in the browser",
  "context": "Relevant context from Opus/user",
  "allowed_domains": ["optional domain allowlist"],
  "mode": "research | fill_form | checkout_prepare | checkout_execute",
  "requires_user_confirmation": true,
  "max_steps": 30
}
```

Output:

```json
{
  "status": "completed | needs_confirmation | blocked | failed",
  "summary": "Short result for Opus",
  "findings": [],
  "urls": [],
  "prices": [],
  "current_page": "",
  "screenshots": [],
  "requires_confirmation": false,
  "next_action": "",
  "error": ""
}
```

## Confirmation Policy

Codex may:

- search, browse, compare, summarize
- open product pages
- add items to a cart when requested
- fill forms when the user has already provided the data
- prepare checkout

Codex must stop and return `needs_confirmation` before:

- placing an order
- submitting payment
- sending a message/email
- changing account settings
- accepting contracts/subscriptions
- any irreversible or costly action

Opus asks the user. Only after explicit user approval may Opus call
`browser_delegate` again with `mode: "checkout_execute"`.

## Current Local Fit

Current preferred Hermes profile shape:

```text
model.api_mode: claude_cli
model.provider: anthropic
browser.engine: camofox
browser.cloud_provider: local
browser.camofox.managed_persistence: true
CAMOFOX_URL: set in profile .env
```

This is a good fit:

- Opus/Claude CLI remains the reasoning/orchestration layer.
- Codex burns the browser-loop tokens.
- Camofox keeps persistent login/cookie/cart state.
- Hermes keeps the browser tool implementation and safety checks.

## Implementation Steps

1. Added a registered Hermes tool named `browser_delegate`.
2. Added a dedicated `browser_delegate` toolset.
3. Implemented it as a wrapper around child `AIAgent` construction/delegation.
4. Child provider/model come from config, with Codex defaults:

```yaml
browser_delegate:
  provider: openai-codex
  model: ""
  api_mode: codex_responses
  max_steps: 30
  require_confirmation_for_checkout: true
```

5. Child toolsets are forced to `["browser", "web", "vision"]`.
6. Child prompt is browser-agent specific:

```text
You are a browser execution agent. Use Hermes browser tools to complete the
delegated browser task. Return a compact structured report. Do not take final
purchase, payment, messaging, account-change, or irreversible actions without
explicit confirmation.
```

7. The tool returns only the structured summary plus routing/tokens metadata to Opus.
8. Screenshots are expected as paths/artifacts, not raw base64 in text.
9. Browser backend/session identity stays in existing Hermes browser tooling.
10. Added non-live tests for routing, multistep compaction, and confirmation policy.

```text
Ask Opus to call browser_delegate to research beginner cigars, compare prices,
and stop before checkout.
```

## Acceptance Criteria

- Opus can call one tool for a browser task.
- Codex child is routed with `provider=openai-codex` and `api_mode=codex_responses`.
- Codex child receives only `browser`, `web`, and `vision` toolsets.
- Browser actions use existing Hermes `browser_*` tools.
- Camofox/local/Browser Use/Browserbase selection remains normal Hermes config.
- Final result is compact and structured.
- Checkout/payment/account-change actions stop for user confirmation.
- Terminal/file/memory/send-message/delegation tools are not part of the browser child scope.
- Returned metadata includes `routed_tokens_to`, `child_provider`, `child_api_mode`, and child token counts.

## Activation Check

Restart every long-lived process that owns tool discovery after this patch:
default Gateway, profile gateways, and the TUI/Desktop dashboard backend. A
stale dashboard process can keep the old tool surface (`tools=29`) even though a
fresh local import exposes `browser_delegate` (`tools=30` for `hermes-cli`).

## Verification

Targeted tests:

```text
uv run --extra dev python -m pytest \
  tests/tools/test_browser_delegate_tool.py \
  tests/tools/test_delegate.py \
  tests/tools/test_delegate_toolset_scope.py \
  tests/tools/test_delegate_composite_toolsets.py \
  tests/test_toolsets.py \
  tests/test_toolset_distributions.py \
  tests/hermes_cli/test_codex_runtime_switch.py \
  tests/hermes_cli/test_auth_codex_provider.py -q
```

Result:

```text
303 passed
```

Focused browser-delegate tests prove:

- `browser_delegate` is registered under the `browser_delegate` toolset.
- An Anthropic/Claude-CLI parent builds a Codex child with `openai-codex` and `codex_responses`.
- The child receives only browser/web/vision scope.
- Multistep browser traces are compacted into one parent-facing result.
- Returned token metadata is attributed to the Codex child route.
- Checkout preparation returns `needs_confirmation` before final purchase.

Live non-mutating smoke:

```text
Parent context:
  provider: anthropic
  api_mode: claude_cli

Task:
  browser_delegate opens https://example.com, inspects it, and returns JSON.

Observed result:
  status: completed
  child_provider: openai-codex
  child_api_mode: codex_responses
  child_model: gpt-5.5
  routed_tokens_to: openai-codex
  tokens: input=10805, output=156
  api_calls: 3
  tool_trace: browser_navigate, browser_snapshot
```

This proves the browser loop and token accounting are on the Codex child route
while the parent orchestration context remains Claude CLI shaped.

Full Hermes one-shot / Claude-CLI parent smoke:

```text
Command shape:
  hermes -z "<prompt instructing parent to use browser_delegate>" -t browser_delegate

Observed final answer:
  child_provider: openai-codex
  child_api_mode: codex_responses
  child_model: gpt-5.5
  routed_tokens_to: openai-codex
  tokens: input=15055, output=299
  api_calls: 4
  tool_trace: browser_navigate, browser_snapshot, browser_console
```

This is the full requested path: a Claude-CLI parent turn calls the Hermes
`browser_delegate` tool, Hermes spawns the Codex child, the child drives native
Hermes browser tools, and the returned token metadata is on the Codex route.

## Preferred First Test

Prompt to Opus:

```text
Use browser_delegate to research beginner-friendly cigars available online.
Compare 3-5 options with prices and stop before buying anything.
```

Expected result:

```text
Opus calls browser_delegate.
Codex browses via Hermes/Camofox.
Opus receives a compact report with products, URLs, prices, and recommendation.
No purchase is made.
```
