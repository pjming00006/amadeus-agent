Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

### Model gateway (LiteLLM on the host)

The on-demand personal LLM has three separate layers, so the agent harness and the model can change on their own:

1. **Model server**: vLLM on the GPU box (normally stopped), or a hosted API (OpenAI, later others).
2. **Model gateway** (this page): LiteLLM proxy on the host, `127.0.0.1:39200` only. It maps **aliases** to
   backends and holds the backends' real keys.
3. **Agent harness**: a provider (`host/providers/<name>/provider.sh`) pointed at the gateway, never at a
   model directly: `local`, Codex on the gateway ([local-provider.md](local-provider.md)), and `deepseek`, the
   same harness on DeepSeek's aliases ([deepseek-provider.md](deepseek-provider.md)).

Why a gateway: a harness only knows "the model `local-qwen` at the gateway". Switching the model behind an alias,
comparing it with another (`luna`), or adding a backend is a config change, not a harness change. The real API
keys stay root-only; harnesses get one gateway key. Every call is traced the same way, whatever the backend.

```mermaid
flowchart LR
  h["harness (agent user)<br/>client key"] -->|"127.0.0.1:39200<br/>alias: local-qwen, luna"| gw["ra-gateway.service<br/>LiteLLM as ra-gateway"]
  gw -->|"direct (IPAddressAllow)"| vllm["vLLM on the GPU box<br/>private VPC address"]
  gw -->|"HTTPS_PROXY 127.0.0.1:39201"| eg["ra-gateway-egress.service<br/>hostname allowlist"]
  eg --> oa["api.openai.com"]
  gw -->|"model_call events"| tr["/srv/agent/traces/models/"]
```

- **Off by default.** Only with `agent_settings.model_gateway = "on"` does `agentctl install` (every deploy) set it
  up; "off" stops and removes both units and deletes the venv (keys and traces stay). Nothing here starts the GPU
  box or calls a paid API by itself: calls happen only when a harness sends one.
- **Code.** `host/lib/gateway/model_gateway.py` (install, config, keys, status; stdlib, runs as root),
  `gateway_hooks.py` (loaded inside LiteLLM: auth and trace events), `egress.py` (the egress proxy). Units:
  `host/systemd/ra-gateway.service`, `ra-gateway-egress.service`; install writes a drop-in per unit
  (`50-gateway.conf`: the venv's `ExecStart`, the self-hosted backends' addresses, a hash of the code each unit
  runs, so a code change restarts it).

#### Aliases

`host/gateway/models.json`, one entry per alias:

- `local-qwen` → `hosted_vllm/<model>` at `agent_settings.local_model_base_url` (the GPU box, PR 1/2), key
  `vllm_api_key`. The served model name defaults to `qwen3.6-27b`; `agent_settings.local_model_name` overrides
  it (it must match vLLM's `--served-model-name`).
- `luna` → OpenAI `gpt-6-luna` (OpenAI's model page lists that id), key `openai_api_key`, for the comparison.
- `deepseek-flash` → `deepseek/deepseek-flash`, `deepseek-pro` → `deepseek/deepseek-v4-pro`, key
  `deepseek_api_key`, for the `deepseek` provider. Both use cache-hit and off-peak rates.
  `deepseek-pro` has `"vision": false`. See [DeepSeek pricing](deepseek-provider.md#aliases).

An alias that isn't ready (no base URL yet, an invalid one, or its key not set) stays listed, and every request
for it gets a 503 that says why, e.g. `local-qwen isn't set up yet: agent_settings.local_model_base_url isn't set`.
Any other model name gets a 400 listing the aliases.

The base URL must be `http(s)://<private IP>:<port>/v1`: an IP literal in a private range, no credentials or
query. It's what the gateway unit may reach directly (`IPAddressAllow=`, and `NO_PROXY` so the egress proxy isn't
asked), so a hostname or a public address is refused. The GPU box keeps its private IP across stop/start. The
address goes into the unit's drop-in as soon as the base URL is set, even while the alias still waits for its key,
and storing a key (`make gpu-key`, `make gateway-secret`, i.e. `agentctl gateway secret`) rewrites the drop-in
too: a key set after the deploy works without another deploy (first live test: requests went to the egress
proxy and got 403).

The gateway prices successful calls for `model_call.cost_usd` and the daily budget ledger using these alias fields.

- `cost_per_mtok` gives the input cache-miss and output rates as `[input, output]`, in USD per million tokens.
- Optional `cost_per_mtok_cache_hit` gives the cached input rate in the same units. Without it, all input uses
  the input rate in `cost_per_mtok`. Missing cache-hit counts are priced as all misses. Reported hits are capped
  at the input token count.
- Optional `discount_schedule` names a schedule from `gateway_pricing.py`. `deepseek_offpeak` halves all token
  rates off-peak, based on the call's start time in UTC. Missing start times use peak rates.

All rates must be finite and non-negative. The formula is
`(miss tokens × miss rate + hit tokens × hit rate + output tokens × output rate) × schedule factor / 1,000,000`.
The factor defaults to 1. The gateway uses its configured rates in LiteLLM offline mode.
`local-qwen` costs zero per token. Its cost comes from the GPU's hours.

`vision: false` marks an alias whose model can't read images; the client file lists those as `text_only`, and a
harness doesn't take images for them. `BACKENDS[...]["params"]` are fixed LiteLLM params for every call of a
backend (deepseek: `thinking` enabled, see [deepseek-provider.md](deepseek-provider.md#aliases)).

#### Adding a backend or alias

1. A new kind of backend: one `BACKENDS` entry in `model_gateway.py` (LiteLLM's provider prefix and the API's
   hostnames for the egress allowlist, or `self_hosted` for a private address). Anthropic is there already.
2. One alias in `models.json`: `backend`, `model`, `key` (a new secret name), `cost_per_mtok`.
3. `make gateway-secret NAME=<key>` and a deploy. The new key name is accepted as soon as the alias is deployed.

#### Keys

All in `/srv/agent/secrets/model-gateway/` (root `0700`, files `0600`), never in the repo, SSM or `~`:

- the backends' keys (`openai_api_key`, `vllm_api_key`, ...): set by the owner with `make gateway-secret` from the
  laptop. Root on the host and the laptop agree on a key by Diffie-Hellman (`ra_common/sealed.py`, as
  `make app-secret` and `make home-line-setup`); only public values and the sealed key cross SSM. Root checks the
  name against the aliases and the shape (no spaces or quotes), stores it, and records the name in the activity
  log (`gateway secret`) and trace (`model-gateway`, `gateway.secret`). When the gateway is enabled, the upload
  restarts egress before LiteLLM. If activation fails, the command exits with an error and the key stays stored.
- `master_key`: LiteLLM's admin key, generated at install. It never leaves this directory, and the custom auth
  refuses it anyway.
- `client_key`: the harnesses' key, generated at install.
- `gateway.env`: the above as `KEY=value` lines; systemd reads it as root (`EnvironmentFile=`) and passes them to
  LiteLLM. LiteLLM's `config.yaml` only refers to them (`os.environ/OPENAI_API_KEY`).

Harnesses get only `/etc/remote-agent/model-gateway.json` (root:agent `0640`): `base_url`
(`http://127.0.0.1:39200/v1`), `api_key` (the client key), the aliases with why each isn't ready, `self_hosted`
(the aliases served by the GPU box, so a harness knows to wake it first) and `trace_header`. Shell form: `eval "$(agentctl gateway client-env)"` gives `RA_GATEWAY_BASE_URL` and
`RA_GATEWAY_API_KEY`. A harness sends its turn's trace id as `x-ra-trace-id: $RA_TRACE_ID`.

To rotate the client key: delete `client_key` in the secrets dir and run `sudo agentctl gateway install`.

#### What the client key can do

`gateway_hooks.auth` is LiteLLM's `custom_auth`: it runs before LiteLLM's own key checks on every authenticated
route. Only the client key passes, and only on `/v1/chat/completions`, `/v1/responses`, `/v1/models` (and their
forms without `/v1`). Everything else, including the master key and every admin route (`/key/*`, `/model/*`,
`/config/*`, the UI, spend logs), gets a 401. LiteLLM itself refuses `api_base` or `api_key` in a request body
(no client-side credentials unless the config opts in, which it doesn't). LiteLLM serves `/health/liveliness`
and `/health/readiness` without a key (`readiness` says `healthy` and the DB state); both are 127.0.0.1 only.

#### Hosted model budgets

Hosted aliases default to $2 USD each per day, based on the alias's token rates. Set
`agent_settings.model_gateway_daily_usd_<alias>` to override it. For example, use
`model_gateway_daily_usd_luna = "0.75"` or `"0"` to pause that alias. The ledger resets at midnight Pacific
time. The self-hosted alias uses the GPU runtime cap.

The gateway admits up to `model_gateway_max_inflight` requests per hosted alias at once (an owner setting,
`/settings`: default 4, 1 to 16, the same number for each alias). It admits a request while the day's estimated
spend is under the cap and no call has an unknown cost, and records a reservation before anything goes upstream.
A request that finds every slot taken waits up to 120 s for one, oldest first. It checks the ledger every half
second, holding the file lock only for each check, so the gateway keeps serving other calls meanwhile. After
120 s it gets a 429 `budget_busy`. A request cancelled while it waits gives its place up.

Each call is charged to its start day. A call still running after midnight keeps its slot, and its cost
stays with the day it started. The gateway estimates successful calls from token usage and preserves costs
reported for failed calls. A failed call with no token usage or cost settles at zero. A success or a failure
with token usage still closes the day's budget if its cost cannot be determined. A reservation older than
20 minutes closes the budget if it is from today (its cost is unknown) and is dropped if it is from an earlier
day. Calls already in flight when the cap is reached still finish, so the estimate can go over the cap by up
to `model_gateway_max_inflight` calls (owner decision 2026-12-19: a followup). A ledger written before several
calls per alias (a single `pending` request) is read as one reservation.
The private `/var/lib/ra-gateway` ledger survives gateway restarts. Requests refused at the cap return
429 and emit a `daily_budget` trace. Client logging options cannot suppress budget settlement or
metadata-only model call traces. The bridge sends one notice per refusal date to the owner's private
chat and retries if Telegram has yet to confirm delivery, including after midnight. Background
requests and client routing overrides are refused.

Set a provider-side spend limit on the upstream key's project too. The gateway uses token rates to estimate
spend, and the provider may also charge for services such as hosted tools.

#### Network

LiteLLM is third-party code that sees every prompt and holds the keys, so its unit runs with `IPAddressDeny=any`:
loopback and the self-hosted backends' addresses only (also no instance metadata, so no host role credentials).
Hosted APIs go through `HTTPS_PROXY=127.0.0.1:39201`, `ra-gateway-egress.service`: `lib/sandbox_net.py`'s proxy
(the one ra-sandbox, the browser and ra-app use) with `allow_hosts` = the hosts of the usable aliases' backends
(`/etc/ra-gateway/egress.json`), public addresses and ports 80/443 only. A stolen key or prompt can't be sent
anywhere else. The proxy runs as its own user `ra-gateway-egress` (in the `ra-gateway` group, to read
`egress.json` and write the trace dir). The proxy reads the allowlist at startup. A deploy restarts it
when the runtime config changes. An interrupted update leaves a marker so the next deploy retries
activation even when the config on disk already matches. Deploy and key upload share a lock through
config writes, service restarts and marker cleanup. A key upload also retries activation.

Other hardening: `ProtectSystem=strict`, `/srv/agent` replaced by an empty read-only tmpfs except its own trace
dir, `/etc/remote-agent` hidden, no capabilities, `NoNewPrivileges`, `@system-service` syscalls.

Nothing phones home: `LITELLM_OFFLINE_MODE=true` (no cost map, blog, beta headers or presets fetched),
`LITELLM_LOCAL_MODEL_COST_MAP=true`, `LITELLM_TELEMETRY_DISABLED=true`, `DISABLE_ADMIN_UI=true`, no docs pages.
With no route to the internet but the allowlist, a fetch these miss would fail rather than leak.

#### Logging (tracing)

Metadata only, into the host's tracing ([tracing.md](tracing.md)): `/srv/agent/traces/models/YYYY-MM-DD.jsonl`
(root:ra-gateway `2775`, daily files `0664`). Both services can append through the shared `ra-gateway`
group. The deploy repairs existing daily files and the trace pruner keeps 90 days. One event per request:

```
{"v": 1, "ts": "...", "trace_id": "t_..." | null, "type": "model_call", "writer": "gateway",
 "alias": "luna", "backend": "openai", "call_type": "acompletion" | "aresponses" | null, "stream": false,
 "outcome": "ok" | "error" | "refused", "reason": null | "<code>", "status": 200, "upstream_status": null,
 "usage": {"input_tokens": 812, "output_tokens": 95, "cache_hit_tokens": 640},
 "start_epoch_s": 1796695200.125, "latency_ms": 1420, "ttft_ms": null,
 "cost_usd": 0.000129}
```

- `start_epoch_s` is LiteLLM's request start in Unix seconds. Older events and gateway refusals omit it.
- `queue_ms`: how long the request waited for a free slot of its alias, on requests that waited (admitted, or
  refused with `budget_busy` or another budget reason after waiting). Requests that didn't wait omit it.
- `usage.cache_hit_tokens`: input tokens the backend served from its cache, from LiteLLM's usage dict
  (`metadata.usage_object`, `prompt_tokens_details.cached_tokens`; for DeepSeek its `prompt_cache_hit_tokens`).
  `null` when the backend didn't say. Events written before this field have no key. `cost_usd` and the daily
  budget don't use it (they stay at the alias's flat rates); DeepSeek's `/usage` spend does.

- `reason` is a fixed code. Refusals include `bad_key`, `route`, `unknown_alias`, `not_set_up`,
  `daily_budget`, `budget_busy`, `budget_unavailable`, `routing_override` and `background`. Failures include `backend_auth`,
  `unreachable`, `timeout`, `rate_limit`, `context_window`, `bad_request`, `rejected` (refused by LiteLLM before
  any backend), `unavailable`, `backend_error` and `payment_required` (HTTP 402). The event includes numeric
  `upstream_status` when the callback exposes it, with LiteLLM's original provider status taking
  precedence over its mapped response. Trace events omit error bodies and messages.
  The gateway's 402 mapping is tested with synthetic callbacks. LiteLLM's handling of a live DeepSeek
  insufficient-balance response remains unverified.
- Never prompts, completions, tool arguments, keys, URLs or key hashes. LiteLLM's own logging of them is off
  (`turn_off_message_logging`, `redact_messages_in_exceptions`, no spend or error logs, no database).
- Egress refusals are events too: `{"type": "egress", "writer": "gateway-egress", "outcome": "refused",
  "host": "...", "reason": "not_listed" | "not_public" | ...}`. Allowed connections only go to the journal.
- `trace_id` is the harness's `x-ra-trace-id` header, when it's a valid id.
- The trace warehouse (`agentctl traces`) doesn't read `models/` yet; the LLM evaluation reads it directly by
  trace id ([llm-eval.md](llm-eval.md)).

#### Memory

Measured with the pinned 1.112.1 on this host's arm64 Python 3.12, one worker, in `ra-sandbox`: about **580 MB
RSS** right after start and after a few calls (no successful completion: no real key in the sandbox), ready
about 12 s after start. The venv is about 850 MB on the root volume (`/opt/ra-gateway/<hash>/venv`). The unit
has `MemoryHigh=750M`, `MemoryMax=900M`; swap stays allowed so a rarely used gateway's idle pages can move out.
On the 4 GB host (about 2.6 GB free) that is the main cost of turning it on: an on-demand start with the GPU box
(PR 4) would avoid it when the local model isn't in use.

#### Supply chain

LiteLLM's PyPI releases were compromised twice in 2026 (1.82.7/1.82.8 in March, 1.107.0 on Oct 21, through its
release pipeline; both shipped Python startup hooks that stole credentials). So:

- Pinned exactly (`host/gateway/litellm.json`), every package hash-locked (`requirements.txt`,
  `scripts/mcp-lock.sh gateway`: wheels only, so no sdist build runs third-party code while locking), installed
  with `pip --require-hashes --no-deps --only-binary=:all:` as the `ra-mcp` build user, then root-owned.
- `litellm-proxy` (pulled in by `litellm[proxy]`) is left out: it only ships a prebuilt, stripped
  `litellm-gateway` binary for LiteLLM's opt-in Rust forwarding mode, which stays off (`litellm.json` "omit").
- Before a bump: check LiteLLM's security notices, prefer a release that is a few days old, check its PyPI
  provenance (published by `BerriAI/project-releaser`'s `release.yml` through Trusted Publishing, digest equal to
  the lock's hash), and scan the wheels for `.pth` files and top-level `sitecustomize`/`usercustomize`.
- Dependabot only raises security updates for this lock (version updates go through the lock script).
- Even so, the network rules above are the backstop: a bad release can't reach anything but the allowlisted APIs.

#### Readiness

`ra-gateway.service` is `Type=simple`, so systemd reports it active as soon as LiteLLM's process starts, while
LiteLLM is still loading. A turn sent right after a host wake can land in that gap.

Before each turn, every gateway provider (`local`, `deepseek`, and any provider that sources
`providers/local/provider.sh`) runs the same check, `local_gateway_wait`:

1. The liveness probe (`/health/liveliness`, no key) answers within 5 s: the turn runs.
2. It doesn't, and `systemctl is-active ra-gateway.service` (no sudo) says `active` or `activating`: one stderr
   line, `waiting for the model gateway to start`, then the probe again about every 2 s
   (`LOCAL_GATEWAY_POLL_MS`), each time only after the unit still reads `active` or `activating`. It stops when
   the probe answers (the turn runs), when the unit is no longer active or activating, or at the ceiling: 120 s
   (`LOCAL_GATEWAY_START_SECONDS`) counted from the first probe. No sleep or probe runs past the ceiling (a
   probe's timeout is cut to the time left), and an answer that comes after it doesn't count.
3. Otherwise the turn falls back as before, with `the model gateway isn't answering`. After a wait the reason
   adds `(waited <N> s for it to start)`.

Nothing is sent to the owner while it waits. Accepted for now (owner decision 2026-12-17): the first turn after
a wake is slower by the gateway's start time, and a gateway that takes longer than the ceiling still fails the
turn.

#### Status

- `sudo agentctl gateway status` (`make gateway-status`): both units with memory, the liveness probe, each alias
  (ready or why not), which keys are set (names only).
- `agentctl status` and Telegram `/host`: one line, `Model gateway: active, local-qwen (not set up), luna`
  (only when it's on).
- `agentctl logs` includes both units.
