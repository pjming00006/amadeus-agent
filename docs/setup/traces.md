Part of the setup and usage guides. Index: [README](../../README.md).

## Reading traces

Every Telegram turn, scheduled task run and dev job gets a trace id; the host writes one JSON line per agent call
to `/srv/agent/traces/turns/YYYY-MM-DD.jsonl` (tokens, cost, duration, outcome) and one per ra-email / ra-mail /
ra-drive / ra-calendar action to `/srv/agent/traces/actions/YYYY-MM-DD.jsonl` (root-written, so the agent can't change it),
and one per tool call (Claude hooks, Codex's event stream) to `/srv/agent/traces/tools/YYYY-MM-DD.jsonl`: tool
name, program name for shell commands, duration, outcome, sizes. Metadata only: no message text, subjects,
bodies, command arguments, file names or full addresses. Kept 90 days. `agent_settings.tool_trace = "off"`
turns the tool events off. Schema and privacy
rule: [docs/ARCHITECTURE.md, "Tracing"](../architecture/tracing.md#tracing).

From `make shell` (or ask the agent, which can read both directories):

```bash
# today's turns: entry, agent, outcome, cost
jq -c '{ts, entry, provider, outcome, total_cost_usd, out: .usage.output_tokens}' \
  /srv/agent/traces/turns/$(TZ=America/Los_Angeles date +%F).jsonl
# everything one request did (turns + root actions), by trace id
grep -h '"trace_id":"t_0123456789abcdef"' /srv/agent/traces/*/*.jsonl | jq -c '{ts, type, action, outcome}'
# refused or failed root actions this week
cat /srv/agent/traces/actions/*.jsonl | jq -c 'select(.outcome == "refused" or .outcome == "error")'
# which tools one request used, in order, with durations (join turns and tools on trace_id + session_id)
jq -c 'select(.trace_id == "t_0123456789abcdef") | {ts, session_id, tool_name, program: .meta.program,
  duration_ms, outcome}' /srv/agent/traces/tools/*.jsonl
# today's slowest and failing shell programs
jq -s -c 'map(select(.kind == "shell")) | group_by(.meta.program) | map({program: .[0].meta.program,
  calls: length, errors: map(select(.outcome == "error")) | length, max_ms: (map(.duration_ms // 0) | max)})
  | sort_by(-.max_ms)' /srv/agent/traces/tools/$(TZ=America/Los_Angeles date +%F).jsonl
```

### Metrics with DuckDB + dbt

Every deploy installs DuckDB and dbt-duckdb for the agent user (pinned, ~190 MB) and the dbt project in
`host/analytics/` turns the files into tables in `/srv/agent/traces/warehouse/warehouse.duckdb`:
`staging.stg_turns`, `staging.stg_actions`, `staging.stg_tool_calls`, `marts.fct_traces` (one row per
request: entry, provider, cost, tokens, duration, tool and action counts, outcome, fallback) and
`marts.mart_daily_agent_metrics` (one row per day: cost, tokens, p50/p95 latency, tool failure, fallback and
usage-limit rates, actions by type, share of emails needing approval). Details: [docs/ARCHITECTURE.md,
"Analytics"](docs/ARCHITECTURE.md#analytics-duckdb--dbt).

```bash
agentctl traces report             # dbt build, then last 7 days as short **label:** value lines
agentctl traces report --days 30   # any window; --no-build reuses the last build, --json the raw numbers
agentctl traces build              # just dbt build (models + tests); prints dbt's summary
agentctl traces status             # venv installed? warehouse size
# read-only SQL on the warehouse (or straight on the files with read_json)
agentctl traces sql "select metric_date, cost_usd, turns, latency_p95_ms, tool_failure_rate
                     from marts.mart_daily_agent_metrics order by metric_date desc limit 7"
agentctl traces sql "select trace_id, entry, provider, total_cost_usd, tool_calls, outcome
                     from marts.fct_traces order by total_cost_usd desc nulls last limit 10"
agentctl traces sql "select entry, provider, count(*) turns, round(sum(total_cost_usd), 2) usd
                     from read_json('/srv/agent/traces/turns/*.jsonl', union_by_name = true)
                     where type = 'turn' group by all order by usd desc"
```

The agent can run all of these too ("how much did the agent cost this week?"). From `make shell` (root),
`sudo agentctl traces …` runs them as the agent. If `traces` says it isn't installed, run
`sudo agentctl traces install` (needs PyPI access; a deploy does it too).

**Weekly report in Telegram.** Nothing is scheduled by default. To get it every Monday morning, ask in
Telegram, e.g. "every Monday at 9:00, run `agentctl traces report` and send me its output as is", or have the
agent run (you still tap Confirm):

```bash
agent-tasks create --schedule 'cron(0 9 ? * MON *)' --summary 'Mondays 09:00: agent metrics' \
  --prompt 'Run `agentctl traces report --days 7` and reply with its output exactly as printed.'
```
