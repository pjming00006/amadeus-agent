Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Local model provider (`local`: Codex on the model gateway)

Layer 3 of the on-demand personal LLM ([model-gateway.md](model-gateway.md)): an agent harness that talks only to
the gateway, so the model behind it (the self-hosted `local-qwen` or OpenAI's `luna`) is a setting, not code.
`host/providers/local/` reuses the codex provider for everything but the model: it sources
`providers/codex/provider.sh` and wraps it. Same pinned `codex` binary, bubblewrap sandbox, exec-policy rule for
`sudo ra-*`, MCP servers, images, tool trace events, session resume and `provider_chat` JSON contract.
The `deepseek` provider is this one under another name, with hosted DeepSeek aliases
([deepseek-provider.md](deepseek-provider.md#how-the-two-providers-share-code)).

```mermaid
flowchart LR
  tg["Telegram chat<br/>/new local"] --> br["chat bridge<br/>provider_chat"]
  br --> cx["Codex App Server or exec<br/>CODEX_HOME=~/.codex-local"]
  cx -->|"POST /v1/responses<br/>model = alias<br/>x-ra-trace-id"| gw["model gateway<br/>127.0.0.1:39200"]
  gw --> vllm["vLLM on the GPU box<br/>(local-qwen)"]
  gw --> oa["OpenAI (luna)"]
  br -.->|"safe_retry"| fb["Next eligible profile"]
```

#### Picking it

- Not the default agent: `/new local` in a chat, or `--profile local` on a scheduled task (`agent-tasks`). `/agent`
  lists it with its features (images, documents; no usage).
- It only works while the gateway is on (`agent_settings.model_gateway = "on"`). Then `agentctl install` (every
  deploy) installs it, gives its account the MCP servers and skills, and `agentctl status` shows a line for it.
  agentctl finds such providers by `USES_MODEL_GATEWAY=1` in their `provider.sh` (`gateway_providers`), so
  agentctl itself stays provider-neutral.
- No login (`agentctl login local` only explains that). `provider_status` is "logged in" while the gateway is on;
  an alias that isn't set up is shown, and its turns fall back.

#### The GPU box's warming-up notice

While the alias is self-hosted, `provider_features` prints `local-model` (`images documents local-model`; with
`luna` just `images documents`). The bridge then checks the GPU box before each turn and, when it has to start
it, sends `🧠 Local model warming up` first and passes `RA_GPU_READY=1`, so the provider skips its own wake
([gpu-model.md](gpu-model.md#the-local-model-turn-hook-contract-for-the-provider)). If the box doesn't get
healthy, the bridge doesn't call the provider and the turn falls back as below, with the reason
`the GPU box didn't start: <why>`; the provider's own wake (dev jobs, or when the bridge couldn't ask ra-gpu)
fails with the same words.

#### Settings (`agent_settings`)

- `local_model_alias`: the gateway alias every turn asks for (default `local-qwen`; `luna` for the comparison).
  It's read per turn, so switching it needs a deploy but no restart; a running conversation continues on the
  new alias.
- `local_chat_sandbox`: deprecated default for profiles with no [sandbox override](../setup/agent-profiles.md#sandbox).
- `local_turn_timeout_minutes`: a turn running longer is stopped and falls back (default 15).
- `local_wake_timeout_minutes`: how long to wait for the GPU box to be healthy (default 10).
- `tool_trace`: shared with codex.
- `local_prompt_profile`: `lean` (default, from `PROMPT_PROFILE=lean` in provider.sh) or `full` (below).
- `local_mcp_servers`: the MCP servers registered for it, comma-separated; `all` or `none`. Default with the lean
  profile: `browser`; with `full`: every server meant for `local`. Takes effect at the next deploy's MCP sync.

#### Context window and compaction

Codex doesn't know the self-hosted model, so it assumed a huge window (a live session logged
`model_context_window: 258400` while vLLM serves 45,056) and never compacted: a 15-min light session grew the
prompt from 12K to 38K tokens. Every run now gets, as per-run `-c` options (not `config.toml`, which deploys
rewrite):

- `model_context_window=<window>`: the alias's `context_window` in `host/gateway/models.json`, passed through the
  gateway's client file (`context_windows`). For `local-qwen` it's 45056, the box's `MAX_MODEL_LEN`
  (`scripts/gpu-model/settings.env`); `tests/test_gpu_model.py` keeps the two equal, so change both together.
- `model_auto_compact_token_limit=<2/3 of it>` (30,037): Codex compacts the conversation past that. Chat turns
  use the owner's `chat_compact_at_tokens` instead, with 2/3 of the window as the upper bound
  ([Chat compaction](chat-compaction.md#compaction-point)). Other turns keep 2/3.

Both option names are in the pinned Codex 0.173.0 binary's config schema (checked in the binary, not run
against the model). An alias without a configured window (`luna`) uses the CLI's window. Its chat compaction
point uses the last window reported by the CLI, with the 128,000-token cap while the window is unknown. If the box
falls back to the 16-bit KV cache (`FALLBACK_MAX_MODEL_LEN` 28,672), the threshold is above the real window and a
long conversation can still hit vLLM's limit (a plain 4xx error).

#### Lean prompt

Every turn's prompt starts with Codex's own instructions, the host's instructions, the memory rules and every
registered MCP server's tool schemas, before the owner's message. With the full set that was more than the
self-hosted model's whole window (first live test: ≥ 28,673 tokens refused at `MAX_MODEL_LEN` 28,672). So the
local provider uses the **lean profile** (`lib/prompt_profile.py`):

- instructions: `lib/prompts/agent-tasks-lean.md` (reply rules, the host tools by name, and the paths of the core
  and of each tool's file: the agent reads a tool's file before it uses the tool) instead of `agent-tasks.md`
  ([host-instructions.md](host-instructions.md#host-instructions-core--on-demand-tool-files));
- memory: `lib/prompts/agent-memory-lean.md` (short rules; the agent reads `MEMORY.md` itself when the message
  may need it) instead of the full rules with the whole index inline;
- MCP: only `local_mcp_servers` (default `browser`), in `providers/local/mcp.py`; the other servers' tables are
  removed from its `config.toml` at the next sync.
- a few lines learned in live tests: the harness runs on the main host and only the model on the GPU box;
  "turn yourself off" is `sudo ra-gpu stop` (never `ra-sleep`), as the very last action after the reply; project
  notes go where the owner says, not into memory; no hand-edited `modified:` timestamps; small tool output.

`scripts/prompt-size.py [--profile local]` (on the host) prints each part's size for both profiles: Codex's base
prompt, skills list and environment from the newest session in `~/.codex-local`, MCP tool schemas from each
server's `tools/list` on 127.0.0.1, tokens estimated from characters. Measured 2026-12-06: about 45K tokens with
`full`, 11.9K with `lean`. Any provider can opt in (`PROMPT_PROFILE=lean`, or
`agent_settings.<agent>_prompt_profile`).

#### How a turn runs

1. The message is read first, whatever happens next.
2. Checks, each with a plain reason when it fails: the gateway's client file (`/etc/remote-agent/model-gateway.json`,
   root:agent `0640`) is readable, has the alias, and the alias is ready (the client file says why not, e.g.
   `agent_settings.local_model_base_url isn't set`).
3. For a self-hosted alias (the client file's `self_hosted` list, from the gateway's `BACKENDS`), and only if
   `/usr/local/bin/ra-gpu` exists: `sudo -n ra-gpu start --wait`, at most `local_wake_timeout_minutes`. Skipped
   when the bridge already did it (`RA_GPU_READY=1`, below). Without the tool it just tries the gateway.
4. The gateway's liveness probe (`/health/liveliness`, no key) answers within 5 s. While the gateway is still
   starting, the turn waits for it, up to 120 s ([model-gateway.md](model-gateway.md#readiness) "Readiness").
5. `gateway_config.py` keeps one marked table in the account's `config.toml`, where it already is (other lines,
   e.g. the MCP tables, are left alone; a same-named table that isn't ours is never overwritten). Ours is the
   marked table or, if an MCP sync lost the marker, the table named "remote-agent model gateway"; a second copy
   is removed (an older MCP sync dropped the marker, and the appended copy broke the file after every deploy).
   The codex MCP sync keeps comments right above a table with that table, so it no longer drops the marker:

   ```toml
   # remote-agent model gateway (host/providers/local; changes are overwritten)
   [model_providers.ra-gateway]
   name = "remote-agent model gateway"
   base_url = "http://127.0.0.1:39200/v1"
   env_key = "RA_GATEWAY_API_KEY"
   wire_api = "responses"
   env_http_headers = { "x-ra-trace-id" = "RA_TRACE_ID" }
   request_max_retries = 1
   stream_max_retries = 1
   ```

6. The shared `codex_chat` runner uses [App Server for live previews](chat-channels.md#live-progress-and-stop)
   and `codex exec` otherwise. Both use the same gateway provider, model alias and `RA_GATEWAY_API_KEY`.
   `timeout --foreground` keeps the process in the turn's group so `/new` still stops it.
7. For interactive local and DeepSeek turns, both commands override `request_max_retries` and
   `stream_max_retries` to zero and disable `features.unbounded_connection_retries`.
   Otherwise Codex could [repeat an HTTP request](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/codex-client/src/retry.rs#L84-L116)
   after an ambiguous 503 or [reconnect](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/core/src/responses_retry.rs#L108-L178)
   before the wrapper sees a budget refusal. Unattended turns keep the file settings.

**Wire API: `responses`.** The pinned Codex (0.173.0) refuses `wire_api = "chat"` ("no longer supported", checked
in the binary), so the Responses API is the only choice, and it's the one the gateway allows besides
`/v1/chat/completions`. For `luna` LiteLLM passes it to OpenAI's own Responses API. For `local-qwen` (vLLM)
LiteLLM bridges a Responses request to chat completions; tool calls then rely on vLLM's `qwen3_coder` tool
parser. That path is **unverified** (see below).

**The key.** The only credential is the gateway's client key. It never goes into `config.toml` (`env_key`), and
Codex's shell commands don't get it: their environment leaves out `*KEY*` names by default, and
`shell_environment_policy.exclude` names it as well. The real backend keys stay root-only in the gateway.

**Accounts.** `ACCOUNT_DIR=.codex-local`: its own `CODEX_HOME` (`~/.codex-local`), so its sessions, config and
rules never mix with the codex provider's ChatGPT login in `~/.codex`. lib/accounts.py leaves `CODEX_HOME`
unset for the default account (that would be the CLI's default dir), so the provider always sets it itself.
There is no other login; another account would just get its own empty dir.

**Memory.** It does not declare `provider_native_memory`, so every chat turn and dev job gets the shared-memory
rules in its instructions (`lib/agent_memory.py`; `tests/test_local_provider.py` checks it): the lean ones,
without the index, unless `local_prompt_profile = "full"`. Memory text then goes to the model inside prompts, as for codex.

**Tracing.** The bridge's turn event as for every provider (`provider: local`); tool events from the codex stream
tracer with `provider: local`; the gateway's `model_call` events carry the turn's trace id from the
`x-ra-trace-id` header. A turn that fell back is `outcome: error, reason: unavailable`, followed by the fallback's
own turn event (`fallback: true`), whether the provider or the bridge's GPU wake found the model down (the
bridge's wake adds its `bridge.gpu_wake` action with the result).

#### Fallback when the model is unavailable

`provider_chat` reports `unavailable` with a short reason for these failures.

- the gateway is off, isn't answering (after the wait for one that is still starting), or has no such alias;
  the alias isn't set up;
- the GPU box didn't become healthy, or didn't start in time (the bridge's wake reports this the same way);
- during the turn: a 5xx from the gateway (its 503 for an alias that isn't ready, a backend failure), no
  connection, a cut stream;
- the turn ran longer than `local_turn_timeout_minutes` (its partial work isn't kept).

A confirmed quota rejection such as HTTP 429 sets `limited`. Gateway profiles have no plan reset
time to report. A bad request or a full context window stays a plain error.

For [HTTP 500](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/codex-api/src/api_bridge.rs#L227-L228),
App Server reports `internalServerError` and exec reports
[high demand](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/protocol/src/error.rs#L243-L244).
Both give the same server error notice in chat. The bridge keeps the unanswered message
without switching profiles, even if no tool ran.

**The box went away mid-turn.** With a stopped box Codex said only "We're currently experiencing high demand".
So after a failed turn on a self-hosted alias, provider_chat asks `sudo -n ra-gpu status --json` once. Not
`healthy` (stopped, stopping, starting, running without vLLM):

- With no reply yet the bridge reports the GPU box's state.
- the model had already replied (e.g. it ran `sudo ra-gpu stop` last, as its rules say): the reply is kept with
  one line, `The local model box is <state>, so this turn ended here.`, and nothing falls back (its tool calls
  aren't repeated by another agent).

If the box is healthy, absent or unreachable, the original failure category stays.

**Chat fallback.** Only `safe_retry` lets [routing](routing.md) advance to another profile.
This covers failed preflight checks and verified refusals before work. After a tool call or
an ambiguous 503, the bridge shows the availability or quota notice and keeps the unanswered
message. It never retries that turn automatically. The same rule applies with previews off.

#### Unverified until run live

Checked offline only (fake `codex`, gateway and `sudo`): config generation, settings, fallback decisions, the
bridge's handoff. Not yet run against the real gateway, LiteLLM or the GPU box:

- Codex's tool calls through LiteLLM's Responses → chat completions bridge with Qwen3.6-27B and vLLM's
  `qwen3_coder` parser (shell, file edits, MCP calls; multi-turn with tool results).
- Whether Codex sends Responses features this path doesn't support for an unknown model id (reasoning
  settings, encrypted reasoning, its built-in web search tool).
- `env_http_headers` reaching the gateway as `x-ra-trace-id` (the field is in the binary's config schema).
- Images: `--image` goes out as Responses `input_image`; a text-only served model would refuse it.
- The exact error texts Codex prints for a 503 or a refused connection (the patterns are a best guess and are
  covered by tests).
- `ra-gpu start --wait`'s exit codes in the provider's own wake: anything but 0 counts as "didn't start".
- That Codex 0.173.0 honours `model_context_window` / `model_auto_compact_token_limit` for a custom provider's
  model and compacts through LiteLLM's Responses bridge (the names are in the binary; not run live).
- That Codex's error after the box stops mid-turn is always a failed turn (the box-state check runs only then).

What to try first, after the gateway and the GPU box are up: `/new local`, a plain question; then one that needs
a shell command (`ls ~/workspace`); then a file edit; then an MCP tool; then `local_model_alias = "luna"` and the
same four, to tell harness problems from model problems. The fixed comparison on the host's own workload is
[llm-eval.md](llm-eval.md) (`scripts/llm-eval/run.py`).
