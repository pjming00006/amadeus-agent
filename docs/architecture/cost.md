Part of the architecture reference. Index: [docs/ARCHITECTURE.md](../ARCHITECTURE.md).

## 8. Cost

us-west-2, on-demand prices, November 2026.

| Item | Rate | Bills when |
|---|---|---|
| EC2 t4g.medium (2 vCPU / 4 GiB) | $0.0336/h | running |
| Public IPv4 address | $0.005/h | running (released when stopped) |
| EBS gp3, 16 GB root + 20 GB data | $0.08/GB-month = **$2.88/mo** | always |
| Lambda, Function URL | free tier: 1M requests + 400k GB-s/month | — (uses well under 1%) |
| SQS | free tier: 1M requests/month | — (bridge long-polls ~130k/month if always on) |
| EventBridge Scheduler | free tier: 14M invocations/month | — |
| SSM Parameter Store (standard), CloudWatch Logs (14-day retention), S3 bundle, AWS Budgets | free or cents | — |
| S3 activity bucket (one tiny object per tap/command, 400-day lifecycle; `activity` lists and reads them) | $0.005/1k PUT, $0.0004/1k GET/LIST, KB-sized objects | per tap and per `activity` run (≈ cents/year) |
| CodeBuild (Telegram `/deploy`, ARM small) | ≈ $0.003/build-minute, ~5 min per deploy | per deploy (≈ 2¢) |
| EBS snapshots of the data volume (DLM daily, keep 7) | $0.05/GB-month of stored, changed blocks (incremental) ≈ **$0.25–0.75/mo** | always (once applied) |
| Cost Explorer API (Telegram `/bill`) | $0.01 per call, 2 calls per `/bill` | per `/bill` (2¢) |
| Tailscale (browser home line, optional): free Personal plan; tailscaled on the host ≈ 30 MB RAM; traffic goes out the host's normal egress (direct UDP or Tailscale's DERP relays over 443) | free | — |
| Telegram bot, GitHub private repo, Gmail API (`ra-email`, `ra-mail`), Drive API (`ra-drive`), Calendar API (`ra-calendar`), wake-bot repo-request parameters (SSM standard, `ra-repo`) | free | — |
| GPU model box (optional, `gpu_model_enabled`, off by default; [GPU model box](gpu-model.md#cost)) | g6.xlarge $0.805/h + IPv4 $0.005/h; 80 GB gp3 $6.40/mo; throughput above 125 MB/s $0.04 per MB/s-month | running; disk while the box exists; nothing when off |
| **Claude Pro** (outside AWS) | **$20/month** | always; chats and tasks use its limits |

Running costs **$0.0386/hour**. Shared MCP servers add no AWS cost (RAM: about 140 MB for Nitan, 230 MB for Google Flights, 225 MB for Google Hotels, 60 MB for the browser server idle and up to 1.5 GB (3 conversations' tabs) for 5 minutes after a browser call). Monthly AWS total by how much the host is on:

| Usage pattern | Hours on / month | AWS / month | With Claude Pro |
|---|---|---|---|
| Always on (`idle_stop_minutes = 0`) | 730 | **≈ $31** | ≈ $51 |
| Heavy: ~6 h/day of use + 1 h idle tail | ~210 | **≈ $11** | ≈ $31 |
| Light: ~2 h/day of use + 1 h idle tail | ~90 | **≈ $6.35** | ≈ $26.35 |
| Stopped all month | 0 | **≈ $2.90** | ≈ $22.90 |
| Each daily scheduled task that has to wake the host | +~8 | **+≈ $0.30** | |

A task that wakes the host for nothing else stops it `task_idle_stop_minutes` (10 by default) after it,
about 15 min on per run with boot and the 5-minute check (it was ~35 h/month, ≈ $1.35, with the full idle
tail; `task_idle_stop_minutes = 0` brings that back). The idle tail is `idle_stop_minutes` (60 by default)
after the last activity. A lower value saves a little
per wake; a higher one avoids waiting for boots. `envs/account` emails you when **total** account spend
passes $25 and $50 in a month (an always-on host alone now passes $25).

### Per-turn LLM cost

Every turn event (traces `turns/`, [Tracing](tracing.md)) records `total_cost_usd` with a `cost_kind`, so
reports can sum like with like:

- `reported`: the agent CLI reported the cost itself.
- `billed_estimate`: a metered API (for example a model behind the model gateway) priced from the turn's tokens.
  Close to the bill, but the vendor's bill is the real number.
- `subscription_equivalent`: a subscription login priced at the API list price for the same tokens. An estimate
  of the value used; nobody is billed per token.

`cost_status` says why a cost is null: `unknown_model` (the turn didn't say which model ran), `unpriced_model`
(no price data), `no_usage` (no token counts), `price_error`. The trace is written either way.

One provider-neutral step prices a turn (`host/lib/tracing/turn_cost.py`): the CLI's own cost, else the
provider's optional hook `host/providers/<name>/cost.py` (`COST_KIND`, `INPUT_INCLUDES_CACHE_READS`, an
optional `price()`), else the price data. It prices the turn's `usage`, or `cost_usage` when the provider
sets it because its `usage` is a running session total (Codex). Prices are data, never code, each with its source URL and read
date:

- `host/gateway/model_prices.json`: models agent CLIs call directly (list prices).
- `host/gateway/models.json`: the gateway's aliases (`price_source`, `price_read`). The gateway meters calls
  with the same rates and formula (`lib/gateway/gateway_pricing.py`); a test keeps a model priced in both files
  at the same rates.

To add a provider's prices: add its models to `model_prices.json` (or a gateway alias to `models.json`) with
`cost_per_mtok` [input, output] in USD per million tokens, `cost_per_mtok_cache_hit` if cached input is
cheaper, and `source` / `read`. If the provider isn't a subscription login, or its CLI counts input tokens
without the cache reads, add `cost.py` to its directory. No tracing or chat code changes.

Prices are standard-tier, short-context rates read on the date given; they go stale when a vendor changes
them. Long-context surcharges aren't applied (a turn sums many requests).
