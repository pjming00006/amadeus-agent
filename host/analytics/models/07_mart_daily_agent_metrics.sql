-- One row per day in the owner's time zone with any event. Rates are NULL on a day with nothing
-- to divide by; for a longer window, re-divide the summed counts (lib/tracing/trace_analytics.py does).
--   latency: wall time of each provider_chat call (turn), all entries and Telegram only
--   tool numbers: every tool call that day, Remote Control sessions included
--   emails needing approval: drafts proposed for a Telegram tap, out of those plus direct sends
--     (an approved draft's own email.send, via telegram_approval, isn't counted twice)
create or replace table marts.mart_daily_agent_metrics as
with turns as (
  select * from staging.stg_turns
),

actions as (
  select * from staging.stg_actions
),

tools as (
  select * from staging.stg_tool_calls
),

traces as (
  select * from marts.fct_traces
),

days as (
  select event_date as metric_date from turns
  union select event_date from actions
  union select event_date from tools
  union select event_date from staging.stg_model_calls
),

turn_day as (
  select
    event_date as metric_date,
    count(*) as turns,
    count_if(entry = 'telegram') as telegram_turns,
    count_if(entry = 'scheduled') as scheduled_turns,
    count_if(entry = 'dev_job') as dev_job_turns,
    sum(cost_usd) as cost_usd,
    count_if(cost_usd is null) as turns_without_cost,
    quantile_cont(wall_ms, 0.5) as latency_p50_ms,
    quantile_cont(wall_ms, 0.95) as latency_p95_ms,
    quantile_cont(wall_ms, 0.5) filter (where entry = 'telegram') as telegram_latency_p50_ms,
    quantile_cont(wall_ms, 0.95) filter (where entry = 'telegram') as telegram_latency_p95_ms,
    count_if(outcome = 'ok') as ok_turns,
    count_if(outcome = 'error') as error_turns,
    count_if(outcome = 'limited') as limited_turns,
    count_if(outcome = 'aborted') as aborted_turns,
    count_if(is_fallback) as fallback_turns
  from turns
  group by event_date
),

usage_day as (
  select event_date as metric_date,
    sum(processed_input_tokens) as processed_input_tokens,
    sum(uncached_input_tokens) as input_tokens,
    sum(output_tokens) as output_tokens,
    sum(cache_read_tokens) as cache_read_tokens,
    sum(cache_creation_tokens) as cache_creation_tokens,
    count_if(usage_expected) as usage_records_expected,
    count(processed_input_tokens) as input_records_measured,
    count(output_tokens) as output_records_measured,
    count(cache_read_tokens) as cache_read_records_measured,
    count(cache_creation_tokens) as cache_write_records_measured
  from marts.fct_usage
  group by event_date
),

trace_day as (
  select
    trace_date as metric_date,
    count(*) as traces,
    count_if(entry = 'telegram') as telegram_traces,
    count_if(entry = 'scheduled') as scheduled_traces,
    count_if(entry = 'dev_job') as dev_job_traces
  from traces
  group by trace_date
),

tool_day as (
  select
    event_date as metric_date,
    count(*) as tool_calls,
    count_if(outcome = 'error') as tool_errors,
    count_if(outcome = 'denied') as tool_denied,
    count_if(outcome = 'unfinished') as tool_unfinished
  from tools
  group by event_date
),

action_day as (
  select
    event_date as metric_date,
    count(*) as actions,
    histogram(action) as action_counts,
    count_if(outcome = 'refused') as actions_refused,
    count_if(outcome in ('error', 'failed')) as actions_failed,
    count_if(action = 'email.send' and outcome = 'ok') as emails_sent,
    count_if(action = 'email.send' and outcome = 'ok' and coalesce(via, 'cli') <> 'telegram_approval') as emails_sent_direct,
    count_if(action = 'email.propose' and outcome = 'pending_approval') as emails_needing_approval,
    count_if(action = 'tg.send_file' and outcome = 'ok') as files_sent
  from actions
  group by event_date
)

select
  days.metric_date,
  coalesce(trace_day.traces, 0)::bigint as traces,
  coalesce(trace_day.telegram_traces, 0)::bigint as telegram_traces,
  coalesce(trace_day.scheduled_traces, 0)::bigint as scheduled_traces,
  coalesce(trace_day.dev_job_traces, 0)::bigint as dev_job_traces,
  coalesce(turn_day.turns, 0)::bigint as turns,
  coalesce(turn_day.telegram_turns, 0)::bigint as telegram_turns,
  coalesce(turn_day.scheduled_turns, 0)::bigint as scheduled_turns,
  coalesce(turn_day.dev_job_turns, 0)::bigint as dev_job_turns,
  coalesce(turn_day.cost_usd, 0) as cost_usd,
  coalesce(turn_day.turns_without_cost, 0)::bigint as turns_without_cost,
  usage_day.* exclude (metric_date, usage_records_expected, input_records_measured, output_records_measured,
                       cache_read_records_measured, cache_write_records_measured),
  coalesce(usage_day.usage_records_expected, 0) as usage_records_expected,
  coalesce(usage_day.input_records_measured, 0) as input_records_measured,
  coalesce(usage_day.output_records_measured, 0) as output_records_measured,
  coalesce(usage_day.cache_read_records_measured, 0) as cache_read_records_measured,
  coalesce(usage_day.cache_write_records_measured, 0) as cache_write_records_measured,
  turn_day.latency_p50_ms,
  turn_day.latency_p95_ms,
  turn_day.telegram_latency_p50_ms,
  turn_day.telegram_latency_p95_ms,
  coalesce(turn_day.ok_turns, 0)::bigint as ok_turns,
  coalesce(turn_day.error_turns, 0)::bigint as error_turns,
  coalesce(turn_day.limited_turns, 0)::bigint as limited_turns,
  coalesce(turn_day.aborted_turns, 0)::bigint as aborted_turns,
  coalesce(turn_day.fallback_turns, 0)::bigint as fallback_turns,
  case when coalesce(turn_day.turns, 0) = 0 then null
    else (turn_day.error_turns)::double / (turn_day.turns) end as error_rate,
  case when coalesce(turn_day.turns, 0) = 0 then null
    else (turn_day.limited_turns)::double / (turn_day.turns) end as usage_limit_rate,
  case when coalesce(turn_day.turns, 0) = 0 then null
    else (turn_day.fallback_turns)::double / (turn_day.turns) end as fallback_rate,
  coalesce(tool_day.tool_calls, 0)::bigint as tool_calls,
  coalesce(tool_day.tool_errors, 0)::bigint as tool_errors,
  coalesce(tool_day.tool_denied, 0)::bigint as tool_denied,
  coalesce(tool_day.tool_unfinished, 0)::bigint as tool_unfinished,
  case when coalesce(tool_day.tool_calls, 0) = 0 then null
    else (tool_day.tool_errors)::double / (tool_day.tool_calls) end as tool_failure_rate,
  coalesce(action_day.actions, 0)::bigint as actions,
  coalesce(action_day.action_counts, map()) as action_counts,
  coalesce(action_day.actions_refused, 0)::bigint as actions_refused,
  coalesce(action_day.actions_failed, 0)::bigint as actions_failed,
  coalesce(action_day.emails_sent, 0)::bigint as emails_sent,
  coalesce(action_day.emails_sent_direct, 0)::bigint as emails_sent_direct,
  coalesce(action_day.emails_needing_approval, 0)::bigint as emails_needing_approval,
  case when coalesce(action_day.emails_needing_approval + action_day.emails_sent_direct, 0) = 0 then null
    else (action_day.emails_needing_approval)::double
      / (action_day.emails_needing_approval + action_day.emails_sent_direct) end as email_approval_share,
  coalesce(action_day.files_sent, 0)::bigint as files_sent
from days
left join turn_day using (metric_date)
left join usage_day using (metric_date)
left join trace_day using (metric_date)
left join tool_day using (metric_date)
left join action_day using (metric_date)
order by days.metric_date
