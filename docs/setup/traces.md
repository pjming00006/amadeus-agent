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

From `make shell` (or ask the agent, which can read the trace directories):

```bash
today=$(TZ="$(jq -r . /var/lib/remote-agent/timezone.json)" date +%F)
# today's turns: entry, agent, outcome, cost
jq -c '{ts, entry, provider, outcome, total_cost_usd, out: .usage.output_tokens}' \
  "/srv/agent/traces/turns/$today.jsonl"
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
  | sort_by(-.max_ms)' "/srv/agent/traces/tools/$today.jsonl"
```

### Metrics with DuckDB + dbt

Every deploy installs DuckDB and dbt-duckdb for the agent user (pinned, ~190 MB) and the dbt project in
`host/analytics/` turns the files into tables in `/srv/agent/traces/warehouse/warehouse.duckdb`:
`staging.stg_turns`, `staging.stg_actions`, `staging.stg_tool_calls` and `staging.stg_model_calls` retain
the event grain. The marts below answer questions by run, job and stage.
[Analytics architecture](../architecture/tracing.md#analytics-duckdb--dbt)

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

### Tokens and latency by workload

The report shows per-run p50/p95 for scheduled tasks, Telegram and dev jobs. Its JSON includes the sample
size for each metric, completion and outcome coverage, automatic fallback, manual continuations and runs
with recorded refusals.

```bash
agentctl traces report --days 7 --json | jq '{workloads, gateway}'
```

Use `task_id` for recurring schedules and `trace_id` for individual Telegram requests. Keep a dated list
of cohort members with the rule used to select them. For example, label a schedule simple after checking
that its task definition does one bounded check with a defined answer. Label actual lookup requests after
checking that they ask for a specific fact or record. Use a fixed date range and include successes and
failures. Replace the sample IDs below with that list. Requests without labels give a Telegram baseline.
Prompt length, tool use and low token counts alone do not identify simple work or lookups.

```bash
# One row per observed run. Add a trace_date filter for the comparison window.
agentctl traces sql --json "
select trace_id, workload, task_id, job_id, starting_provider, starting_model, providers, models,
       gateway_aliases, usage_sources,
       turn_count, model_calls, usage_records_expected, input_records_measured, output_records_measured,
       cache_read_records_measured, cache_write_records_measured, missing_gateway_trace,
       processed_input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
       outcome, job_status, run_completed, fallback_kind, model_refusals, tool_denied, actions_refused
from marts.fct_traces
where workload in ('scheduled', 'telegram', 'dev_job')
order by trace_date desc, trace_id limit 20"

# Compare each cohort by the provider and model at the start of the run.
agentctl traces sql --json "
with runs as (
  select *, case
    when workload = 'scheduled' and task_id in ('abc123') then 'scheduled_simple'
    when workload = 'telegram' and trace_id in ('t_0000000000000003') then 'telegram_lookup'
    else workload end as cohort,
    case fallback_kind
      when 'manual' then 'manual_continuation'
      when 'unlinked' then 'unlinked_fallback'
      else 'initial' end as run_kind
  from marts.fct_traces
  where workload in ('scheduled', 'telegram', 'dev_job')
)
select cohort, run_kind, starting_provider, starting_model,
       count(*) as runs, count_if(input_covered) as input_n, count_if(output_covered) as output_n,
       count_if(timed_turns = turn_count and turn_count > 0) as wall_n,
       count(coalesce(job_queue_ms, bridge_queue_ms)) as queue_n, count(job_execution_ms) as job_execution_n,
       quantile_cont(processed_input_tokens, [0.5, 0.95]) filter (where input_covered) as input_p50_p95,
       quantile_cont(output_tokens, [0.5, 0.95]) filter (where output_covered) as output_p50_p95,
       quantile_cont(duration_ms, [0.5, 0.95]) filter (where timed_turns = turn_count) as turn_wall_ms_p50_p95,
       quantile_cont(coalesce(job_queue_ms, bridge_queue_ms), [0.5, 0.95]) as queue_ms_p50_p95,
       quantile_cont(job_execution_ms, [0.5, 0.95]) as job_execution_ms_p50_p95,
       count(*) filter (where run_completed) as completed,
       count(run_completed) as known_outcomes, count(*) - count(run_completed) as unknown_outcomes,
       avg(run_completed::int) as completion_rate,
       count_if(fallback_kind = 'automatic') as automatic_fallback_runs,
       count_if(fallback_kind = 'automatic')::double / count(*) as automatic_fallback_rate,
       count_if(hit_usage_limit) as limited_runs,
       count_if(model_refusals > 0 or tool_denied > 0 or actions_refused > 0) as refused_runs,
       count_if(missing_gateway_trace) as runs_missing_gateway
from runs
group by cohort, run_kind, starting_provider, starting_model
order by cohort, run_kind, starting_provider, starting_model"
```

`starting_provider` and `starting_model` come from the first turn. A missing model stays null even if a
later turn reports a model. Claude reports the model with the largest cost for the invocation and Codex
supplies a configured model, else the one its session's rollout file names. The per-run query also lists the providers, models and gateway
aliases observed across the full route. The cohort query groups automatic fallback with runs that started
on the same provider and model. Its token and timing distributions cover the whole run, including any
fallback work. Manual Telegram continuation starts a separate trace and has its own group. A fallback-only
trace without a bridge action that identifies the switch appears under `unlinked_fallback` with an
unknown starting provider and model. This can occur in older data.

A completed run means the last provider call reported `ok` or the dev runner recorded `done` (which can
include findings or a merge that needs attention). Completion rate uses only known outcomes.
A schedule refused before its agent starts counts as a known non-completion under its task ID.
Its starting provider, model, tokens and timing are unknown. Historical dev traces without a recorded
terminal status and other traces without a recognized outcome stay in the run count and contribute to
`unknown_outcomes`.

### Dev job totals

```bash
agentctl traces sql --json "
select job_id, phase, turns, local_turns, gateway_calls, usage_records_expected,
       input_records_measured, output_records_measured, processed_input_tokens, output_tokens,
       processed_input_tokens + output_tokens as observed_total_tokens,
       cache_read_tokens, cache_creation_tokens, turn_wall_ms
from marts.mart_dev_job_usage
where job_id = 'job123'
order by phase <> 'all', phase"
```

`all` is the job total across the retained data. The other rows are its breakdown. New merge and
post-merge check-fix turns use `sync`. Historical sync work can appear under `dev`. When local turns
span several phases on one trace, gateway usage goes into `unattributed_gateway` and counts once in
`all`. A phase with local turns but no gateway calls can have unknown usage. The total columns sum
observed values. Check both measured-record counts and the local/gateway counts before using a total.

### Slow runs and stages

```bash
# Compare runtime and queue separately. Add a workload or date filter to narrow the list.
agentctl traces sql --json "
select trace_id, workload, job_id, providers, models, gateway_aliases, outcome, job_status,
       coalesce(job_queue_ms, bridge_queue_ms) as queue_ms, slot_wait_ms, job_execution_ms,
       duration_ms as turn_wall_ms, timed_turns, turn_count,
       model_duration_ms, timed_model_calls, model_calls, tool_duration_ms, timed_tool_calls, tool_calls
from marts.fct_traces
order by coalesce(job_execution_ms, duration_ms) desc nulls last, trace_id limit 10"

# Paste a trace ID from the list. Untimed refusals and incomplete calls appear at the end.
agentctl traces sql --json "
select stage, name, provider, model, outcome, reason, duration_ms, event_at
from marts.fct_trace_stages
where trace_id = 't_0123456789abcdef'
order by duration_ms desc nulls last, event_at"
```

`job_execution_ms` covers claim to terminal status, including runner work between calls, with one-second
precision. `job_queue_ms` covers creation to claim. Older jobs and runs stopped without a terminal
event may lack either. `bridge_queue_ms` measures time in the host bridge queue and already includes
`slot_wait_ms`. The bridge clock starts at receipt, so schedule delivery or host wake time before that
is outside its scope. `duration_ms` sums observed turn wall times. The timeline shows reported provider
time, individual tool and gateway times, repo checks and measured GPU waits or browser loads where a
trace ID is available. Stages can nest or run in parallel. Compare them individually without adding them
to wall time. Gaps such as a tool without a start event or an unlinked browser call remain unknown.

### Token sources and coverage

- **Claude CLI.** The bridge reads the invocation's result usage. Processed input is
  `input_tokens + cache_read_input_tokens + cache_creation_input_tokens` when all three are present.
  Cache read and write counts are parts of processed input. The CLI cost is an API-equivalent estimate.
  [Anthropic cache accounting](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)
- **Codex CLI.** The pinned source fills `turn.completed.usage` from thread totals. The warehouse uses
  these counters for explicitly fresh invocations. Resumed or older unmarked invocations retain their
  reported numbers in `staging.stg_turns` for inspection. A retained history can miss prior calls and
  failures, so subtracting successive snapshots is unsafe. Codex reported input includes cached reads.
  Cache writes are unavailable through the host parser. This was checked in source, with no live resume.
  [Pinned Codex exec source](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L120-L130)
- **Gateway.** Each recorded call supplies prompt and completion counts when available, latency and
  streaming time to first token when reported, and optional configured cost. The gateway can report
  refusals before any backend call. Cache breakdown and GPU spend are unavailable here.
  `marts.fct_usage` uses gateway calls for traces with a `local` turn and suppresses that turn's CLI
  counters. A fallback CLI turn can contribute its own usage to the same trace. Calls on other traces
  remain visible for timing and diagnostics. A model event alone never creates a run.
- **Coverage.** A NULL means unknown. An observed zero stays zero. Sums can be partial even when a total
  is displayed. The report's token percentiles use runs where every expected observed record reported
  that field, excluding traces where local usage has no matching gateway event. That coverage cannot
  prove all events reached disk. Gateway refusals do not expect usage. The daily report sums tokens
  by usage event date and run percentiles use the request's first observed date. The report's Cost
  line uses CLI cost. The JSON `gateway` block reports cost and coverage for gateway events separately.

```bash
# Find gateway calls with no request, including calls with no usable trace ID.
agentctl traces sql --json "
select m.event_date, m.alias, m.backend, m.outcome, m.reason, count(*) as calls, count(m.latency_ms) as timed_calls
from staging.stg_model_calls m
anti join marts.fct_traces f using (trace_id)
group by all order by m.event_date desc, calls desc"
```

### Compare a candidate local model

Select dated, curated samples from the simple scheduled, Telegram lookup, day-to-day and dev cohorts.
Use sanitized or synthetic versions and keep the same inputs, tools, initial state and stopping rules
for each candidate. Record the case ID, model and settings, and compare the paired distributions of wall
time, input/output, completion, fallback and refusals alongside the coverage counts.

Score each case independently against an answer key or expected result. For example, check the returned
record and source for a lookup, the exact result or `NO_UPDATE` for a schedule, and the tests and diff for a
dev task. The existing [LLM eval harness](../architecture/llm-eval.md) shows how to use offline fixtures and
check task success. A provider completion or a small observed workload cannot establish answer quality or
the minimum model capability required.

Run totals measure cumulative processed and generated tokens. Model calls can process the same context
again, including cache reads. For context sizing, inspect per-call input and output in
`staging.stg_model_calls` and the largest observed call for each case. The actual peak context or KV usage
requires model-server telemetry, including context growth, compaction and concurrency. Keep cold starts
separate from warm calls when comparing latency.

**Weekly report in Telegram.** Nothing is scheduled by default. To get it every Monday morning, ask in
Telegram, e.g. "every Monday at 9:00, run `agentctl traces report` and send me its output as is", or have the
agent run (you still tap Confirm):

```bash
agent-tasks create --schedule 'cron(0 9 ? * MON *)' --summary 'Mondays 09:00: agent metrics' \
  --prompt 'Run `agentctl traces report --days 7` and reply with its output exactly as printed.'
```
