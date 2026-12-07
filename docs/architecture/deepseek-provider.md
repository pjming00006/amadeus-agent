Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### DeepSeek provider (`deepseek`: Codex on the model gateway, DeepSeek's API)

A cheap pay-as-you-go agent for chats and scheduled tasks: Codex, through the model gateway
([model-gateway.md](model-gateway.md)), on DeepSeek's hosted API. No GPU box. It is the
[local provider](local-provider.md) under another name: `host/providers/deepseek/provider.sh` sources
`providers/local/provider.sh` and sets its own name, aliases and account dir. Everything else is shared: the pinned
`codex`, sandbox, gateway config table, readiness checks, the fallback, tool traces and session resume.

```mermaid
flowchart LR
  tg["Telegram chat<br/>/new deepseek"] --> br["chat bridge<br/>provider_chat"]
  br --> cx["codex exec<br/>CODEX_HOME=~/.codex-deepseek"]
  cx -->|"POST /v1/responses<br/>model = deepseek-flash | deepseek-pro"| gw["model gateway<br/>127.0.0.1:39200"]
  gw -->|"chat completions<br/>via the egress proxy"| ds["api.deepseek.com"]
  br -.->|"unavailable"| fb["chat_fallback (claude)<br/>same message, one line why"]
```

#### Picking it

- Not the default agent and not a usage-limit fallback: `/new deepseek` in a chat (or `/new deepseek flash`,
  `/new deepseek pro`: below), or `--agent deepseek` on a scheduled task (`agent-tasks`). No dev jobs on it.
- Like `local`, only while `agent_settings.model_gateway = "on"`: `agentctl install` finds it by
  `USES_MODEL_GATEWAY=1` (`gateway_providers`), installs it, gives its account the MCP servers and skills, and
  `agentctl status` and `/agent` list it.
- No login. `provider_status` says `deepseek (deepseek-flash): ready (no login needed)`, or why the alias isn't
  set up (e.g. its key).

#### Aliases

In `host/gateway/models.json`, both on the `deepseek` backend with the key `deepseek_api_key`:

- `deepseek-flash` → `deepseek/deepseek-flash` (DeepSeek-V4.1-Flash): reads images. The default.
- `deepseek-pro` → `deepseek/deepseek-v4-pro`: text only (`"vision": false`).

LiteLLM's `deepseek/` prefix needs no `api_base`: its default is `https://api.deepseek.com/beta`, a host the
egress proxy lets through for this backend (checked in the pinned 1.112.1's code).

**Thinking.** The gateway sends `thinking: {"type": "enabled"}` on every DeepSeek call (`BACKENDS["deepseek"]
["params"]`). Thinking is on by default at DeepSeek anyway. DeepSeek refuses a multi-turn request whose earlier
assistant turns lack `reasoning_content`. LiteLLM puts it back only when the request enables thinking itself: it
replays Codex's earlier `reasoning` items, or a one-space placeholder when there are none.

**Images.** `provider_features` drops `images` while the alias is text-only (the gateway's client file lists
those as `text_only`). The bridge then says the agent can't take images, instead of LiteLLM silently dropping
them (it turns image parts into text for a model without vision).

**Cost.** `cost_per_mtok` is DeepSeek's peak-hour cache-miss price (official pricing, read 2026-12-06), so the
trace events' `cost_usd` and the gateway's daily budget are an upper bound:

- flash: input 0.30, output 1.20 USD per million tokens (off-peak 0.15 / 0.60; cache hit 0.003 to 0.006).
- pro: input 1.32, output 3.96 (off-peak 0.66 / 1.98; cache hit 0.022 to 0.044).

Peak is 01:00-04:00 and 06:00-10:00 UTC, Mon-Fri. Codex resends the whole conversation on every model call, so
most input tokens are cache hits and the real bill is much lower than the estimate. The default daily budget
($2 per alias) is reached early because of this: raise `model_gateway_daily_usd_deepseek-flash` (or `-pro`)
if it gets in the way. Also set a spending limit on the DeepSeek account (top up small amounts).

The budget stays on these flat rates. Telegram `/usage` shows a closer estimate (next section).

#### Monthly spend in /usage

DeepSeek has no usage limits, so `/usage` shows its spend this month instead (`providers/deepseek/usage.py`).
DeepSeek's API has no spend history: `GET /user/balance` returns the current balance only (API docs, read
2026-12-07). So it is a gateway estimate:

- Estimated per alias from the gateway's `model_call` events (`/srv/agent/traces/models/`). That covers every
  caller of the host's gateway (chats, tasks, any harness), not only the `deepseek` provider.
- From the 1st of the month, 00:00 in the owner's time zone (the chat config's `timezone`).
- Per call, with `usage.cache_hit_tokens`: hits at the cache-hit rate, the rest of the input at the cache-miss
  rate, output at the output rate, each at the peak or off-peak rate by the call's UTC time. The rates are in
  `PEAK_PER_MTOK` (a test keeps the miss and output rates equal to `cost_per_mtok`). Chinese public holidays are
  off-peak at DeepSeek but priced as peak here.
- Calls without the cache count (events from before the gateway recorded it, or the backend didn't say) price
  all input as cache misses. A shared note gives the number of calls that use this estimate.
- A finished call without token counts, or a trace file that can't be read, is listed under `Not counted:`, so
  the total is too low. A refused call, or a failed one without tokens, costs nothing.
- A shared availability note appears when the trace directory cannot be read.

Example:

```
▶ DeepSeek Flash
Estimated spend this month: $1.20 · 410 calls · Shared: Since: Dec 1 00:00 PST · Cache-miss rate assumed for 190 calls
DeepSeek Pro
Estimated spend this month: $0.64 · 12 calls
```

Not covered: calls the gateway didn't trace (a failed trace write), DeepSeek's non-model charges (search, OCR),
and any price change after 2026-12-07. Unverified until run live: that a streamed Responses call through
LiteLLM 1.112.1 carries DeepSeek's cache count into the event (checked offline: LiteLLM maps
`prompt_cache_hit_tokens` to `prompt_tokens_details.cached_tokens`, and a Responses usage back to chat usage).

**Context window: 262,144 tokens** (256K) for both, though DeepSeek serves 1M. Codex compacts at 2/3 of it
(174,762). Why not more:

- Every model call resends the whole prompt. At 175K tokens a call costs up to $0.05 (flash) or $0.23 (pro) at
  the budget's rates. A longer window means fewer, larger calls against the $2 daily budget.
- 256K is about Codex's own default window (a live `local` session logged 258,400), so it compacts where it
  would for OpenAI's models. Long-context quality is unverified at either size.

#### Per-conversation model

`/new deepseek flash [message]` and `/new deepseek pro [message]` pick the alias for that conversation only. Both
aliases are live on the gateway at once, under the one `deepseek` provider (same account dir, turn events say
`provider: deepseek`, budgets stay per alias), so two chats can use different models side by side and no
setting changes.

- `providers/deepseek/provider.sh` lists them: `CHAT_MODELS="flash=deepseek-flash pro=deepseek-pro"` (word=alias,
  the first is the default) and `CHAT_MODEL_SETTING=deepseek_model_alias`. `lib/chat/chat_selection.py` reads
  both lines (`models_of`, `default_model`); any provider can offer models the same way.
- Put the model word right after the agent (`/new deepseek pro hi`). New DeepSeek chats
  use the shared gateway credential, including when switching from Claude Work.
  The legacy `/new deepseek pro personal` spelling still works.
- The alias is stored as the conversation's `model` and restored on reply-to-switch, `/chats`,
  or Stay in Previous. `/new deepseek` uses the configured default. A bare `/new` keeps the
  current alias. Saved Work sessions keep their original directory when resumed.
- Each turn in the conversation passes `RA_MODEL=<alias>` to `provider_chat` (and to `provider_features` for
  the file check: Pro gets the usual "can't read images" reply). `local_alias` takes `RA_MODEL` only when it is
  one of `LOCAL_ALIASES`. Turns that resume the conversation unattended (owner decisions, peer mail, a failed
  job's check) use it too. Background routing can pick either exact alias for a fresh attempt
  ([job routing](routing.md)). DeepSeek has a single gateway credential binding.
- Shown as `Model: deepseek-pro` (or `deepseek-flash (default)`) in the 🆕 notice and `/agent`.

#### Settings (`agent_settings`)

- `deepseek_model_alias`: `deepseek-flash` (default) or `deepseek-pro`, for conversations without their own
  model and for unqualified background routes. An invalid setting is reported as unavailable (it never uses
  `local-qwen` or `luna`).
- `deepseek_chat_sandbox`, `deepseek_turn_timeout_minutes`: as `local_*` (defaults `workspace-write`, 15).
- `deepseek_mcp_servers`: `all` (default), `none`, or names (`providers/deepseek/mcp.py`).
- `deepseek_prompt_profile`: `full` (default; its window is big) or `lean`.
- `model_gateway_daily_usd_<alias>`: the gateway's daily budget per alias (default `2`).

#### How the two providers share code

`providers/local/provider.sh` reads three variables that a sourcing provider sets after it:

- `LOCAL_AGENT`: the name in messages and tool trace events (`codex/tool_trace.py` `PROVIDERS`), and the
  settings prefix (`<name>_model_alias`, `_chat_sandbox`, `_turn_timeout_minutes`, `_wake_timeout_minutes`).
- `LOCAL_ALIAS_DEFAULT`: the alias when the setting is unset.
- `LOCAL_ALIASES`: the aliases the setting may name (empty: any).

The GPU wake and the `local-model` feature follow the client file's `self_hosted` list, so a hosted alias never
wakes the box. `providers/deepseek/mcp.py` runs `local/mcp.py`'s code with `PROVIDER = "deepseek"`. The literal
lines other code greps for (`ACCOUNT_DIR=.codex-deepseek`, `USES_MODEL_GATEWAY=1`, `SKILLS_DIR`, `CLI_COMMAND`,
`provider_chat()`) are in its own `provider.sh`. It has no `PROMPT_PROFILE` line, so it gets the full profile.

**Tracing.** Turn events say `provider: deepseek`, tool events too, and the gateway's `model_call` events carry
the alias. The analytics count it as a gateway provider (`host/analytics/macros/gateway_providers.sql`).

**Fallback.** As for `local`: gateway off or not answering, no such alias, the key not set, a 5xx or a cut
stream, or a turn over the timeout → `unavailable` with a plain reason, and the bridge runs the message on
`chat_fallback` with one line, e.g. `deepseek isn't available (deepseek-flash isn't set up: its key isn't set
(make gateway-secret NAME=deepseek_api_key)), so claude answers this.` A daily budget refusal (429) is a plain
error, not a fallback.

#### Unverified until run live

Checked offline: config, settings, fallback decisions, and LiteLLM 1.112.1's translation of a Codex-shaped
Responses request (tools, a tool result, a reasoning item, an image) to the chat completions body, against a
local fake server. Not run against DeepSeek (no key on the host):

- That Codex 0.173.0's real requests (all fields, streaming) go through the bridge without a 400, and that
  `deepseek-flash` / `deepseek-v4-pro` answer on `https://api.deepseek.com/beta`.
- Whether Codex sends its earlier `reasoning` items back (else the placeholder; quality may drop over turns).
- Whether Codex sends a `web_search` tool to a custom provider: LiteLLM would turn it into
  `web_search_options`, which DeepSeek may refuse.
- Tool-call reliability over long sessions, and quality near the 256K window.
- Images through `--image` with flash.

What to try first: `make gateway-status`, then `/new deepseek`, a plain question, a shell command
(`ls ~/workspace`), a file edit, an MCP tool, a photo; then `/new deepseek pro` (a photo gets the "can't read
images" reply). Read the
gateway's `model_call` events (`/srv/agent/traces/models/`) for status codes and tokens.
