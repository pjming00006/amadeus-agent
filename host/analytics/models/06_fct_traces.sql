-- One row per request (trace_id): a Telegram chat turn, a scheduled task run (and its fallback run)
-- or a dev job (all its dev and review turns). Events without a trace id (Remote Control, SSM shells,
-- Telegram approval taps) aren't requests and are left out, and so are traces with only the bridge's or
-- runners' housekeeping actions (stg_actions.counts_as_request false: an overview refresh, a PR scan);
-- on a trace that is a request, those count in its actions.
--   outcome: a terminal scheduled refusal, or the last turn's outcome.
--            Other requests without a recorded turn have outcome no_turn.
--   duration_ms: summed wall time of the trace's turns (what the caller waited).
-- Columns:
--   outcome: The last turn's outcome, refused for a schedule blocked before its first turn, or no_turn for other
--     requests without a turn.
create or replace table marts.fct_traces as
with turns as (
  select * from staging.stg_turns where trace_id is not null
),

actions as (
  select * from staging.stg_actions where trace_id is not null
),

tools as (
  select * from staging.stg_tool_calls where trace_id is not null
),

trace_ids as (
  select trace_id, event_at, event_date from turns
  union all select trace_id, event_at, event_date from actions where counts_as_request
  union all select trace_id, event_at, event_date from tools
),

spine as (
  select
    trace_id,
    min(event_at) as first_event_at,
    max(event_at) as last_event_at,
    arg_min(event_date, event_at) as trace_date
  from trace_ids
  group by trace_id
),

turn_agg as (
  select
    trace_id,
    arg_min(entry, event_at) as turn_entry,
    first(provider order by event_at, is_fallback, provider, model) as provider,
    first(model order by event_at, is_fallback, provider, model) as first_model,
    first(is_fallback order by event_at, is_fallback, provider, model) as starts_with_fallback,
    string_agg(distinct provider, ',' order by provider) as providers,
    string_agg(distinct model, ',' order by model) as models,
    first(account order by event_at, is_fallback, provider, model) as account,
    any_value(task_id) as task_id,
    any_value(job_id) as job_id,
    count(*) as turn_count,
    sum(cost_usd) as total_cost_usd,
    count_if(cost_usd is null) as turns_without_cost,
    count_if(provider in ('local', 'deepseek')) as local_turns,
    count(wall_ms) as timed_turns,
    sum(wall_ms) as duration_ms,
    sum(duration_ms) as provider_duration_ms,
    sum(queue_ms) as bridge_queue_ms,
    sum(slot_wait_ms) as slot_wait_ms,
    arg_max(outcome, event_at order by is_fallback desc) as turn_outcome,
    count_if(outcome = 'error') as error_turns,
    bool_or(outcome = 'limited') as hit_usage_limit,
    bool_or(is_fallback) as used_fallback
  from turns
  group by trace_id
),

usage_agg as (
  select
    trace_id,
    string_agg(distinct usage_source, ',' order by usage_source) as usage_sources,
    count_if(usage_expected) as usage_records_expected,
    count(processed_input_tokens) as input_records_measured,
    count(output_tokens) as output_records_measured,
    count(cache_read_tokens) as cache_read_records_measured,
    count(cache_creation_tokens) as cache_write_records_measured,
    sum(processed_input_tokens) as processed_input_tokens,
    sum(uncached_input_tokens) as input_tokens,
    sum(output_tokens) as output_tokens,
    sum(cache_read_tokens) as cache_read_tokens,
    sum(cache_creation_tokens) as cache_creation_tokens
  from marts.fct_usage
  where trace_id is not null
  group by trace_id
),

model_agg as (
  select
    trace_id,
    string_agg(distinct alias, ',' order by alias) as gateway_aliases,
    string_agg(distinct backend, ',' order by backend) as gateway_backends,
    count(*) as model_calls,
    count_if(outcome = 'refused') as model_refusals,
    count_if(outcome = 'error') as model_errors,
    count(latency_ms) as timed_model_calls,
    sum(latency_ms) as model_duration_ms,
    sum(cost_usd) as gateway_cost_usd,
    count(cost_usd) as priced_model_calls
  from staging.stg_model_calls
  where trace_id is not null
  group by trace_id
),

tool_agg as (
  select
    trace_id,
    count(*) as tool_calls,
    count_if(outcome = 'error') as tool_errors,
    count_if(outcome = 'denied') as tool_denied,
    count(duration_ms) as timed_tool_calls,
    sum(duration_ms) as tool_duration_ms
  from tools
  group by trace_id
),

action_agg as (
  select
    trace_id,
    count(*) as action_count,
    histogram(action) as action_counts,
    count_if(outcome = 'refused') as actions_refused,
    count_if(outcome in ('error', 'failed')) as actions_failed,
    count_if(action = 'email.send' and outcome = 'ok') as emails_sent,
    count_if(action = 'email.propose' and outcome = 'pending_approval') as emails_pending_approval,
    count_if(action_family = 'mail') as mail_actions,
    count_if(action_family = 'drive') as drive_actions,
    count_if(action = 'tg.send_file' and outcome = 'ok') as files_sent,
    arg_max(meta ->> 'automatic', event_at)
      filter (where action = 'bridge.fallback' and outcome = 'ok') as bridge_fallback_automatic,
    bool_or(is_scheduled_refusal) as scheduled_refused,
    arg_max(nullif(meta ->> 'task_id', ''), event_at) filter (where is_scheduled_refusal) as scheduled_task_id,
    arg_max(meta ->> 'job_id', event_at) filter (where action = 'dev_job.timing') as job_id,
    arg_max(meta ->> 'status', event_at) filter (where action = 'dev_job.timing') as job_status,
    arg_max_null(try_cast(meta ->> 'queue_ms' as bigint), event_at)
      filter (where action = 'dev_job.timing') as job_queue_ms,
    arg_max_null(try_cast(meta ->> 'duration_ms' as bigint), event_at)
      filter (where action = 'dev_job.timing') as job_execution_ms
  from actions
  group by trace_id
)

select
  spine.trace_id,
  spine.trace_date,
  spine.first_event_at,
  spine.last_event_at,
  coalesce(turn_agg.turn_entry, case
    when action_agg.scheduled_refused then 'scheduled'
    when action_agg.job_id is not null then 'dev_job'
    else 'unknown'
  end) as entry,
  case when entry in ('telegram', 'scheduled', 'dev_job') then entry else 'other' end as workload,
  turn_agg.provider,
  case when not turn_agg.starts_with_fallback or action_agg.bridge_fallback_automatic = 'false'
    then turn_agg.provider end as starting_provider,
  case when not turn_agg.starts_with_fallback or action_agg.bridge_fallback_automatic = 'false'
    then turn_agg.first_model end as starting_model,
  turn_agg.providers,
  turn_agg.models,
  turn_agg.account,
  coalesce(turn_agg.task_id, action_agg.scheduled_task_id) as task_id,
  coalesce(turn_agg.job_id, action_agg.job_id) as job_id,
  action_agg.job_status,
  coalesce(turn_agg.turn_count, 0)::bigint as turn_count,
  turn_agg.total_cost_usd,
  coalesce(turn_agg.turns_without_cost, 0)::bigint as turns_without_cost,
  usage_agg.* exclude (trace_id, usage_records_expected, input_records_measured, output_records_measured,
                       cache_read_records_measured, cache_write_records_measured),
  coalesce(usage_agg.usage_records_expected, 0) as usage_records_expected,
  coalesce(usage_agg.input_records_measured, 0) as input_records_measured,
  coalesce(usage_agg.output_records_measured, 0) as output_records_measured,
  coalesce(usage_agg.cache_read_records_measured, 0) as cache_read_records_measured,
  coalesce(usage_agg.cache_write_records_measured, 0) as cache_write_records_measured,
  coalesce(turn_agg.local_turns, 0) as local_turns,
  coalesce(turn_agg.local_turns, 0) > 0 and model_agg.model_calls is null as missing_gateway_trace,
  not missing_gateway_trace and coalesce(usage_agg.usage_records_expected > 0
    and usage_agg.input_records_measured = usage_agg.usage_records_expected, false) as input_covered,
  not missing_gateway_trace and coalesce(usage_agg.usage_records_expected > 0
    and usage_agg.output_records_measured = usage_agg.usage_records_expected, false) as output_covered,
  model_agg.gateway_aliases,
  model_agg.gateway_backends,
  coalesce(model_agg.model_calls, 0) as model_calls,
  coalesce(model_agg.model_refusals, 0) as model_refusals,
  coalesce(model_agg.model_errors, 0) as model_errors,
  coalesce(model_agg.timed_model_calls, 0) as timed_model_calls,
  model_agg.model_duration_ms,
  model_agg.gateway_cost_usd,
  coalesce(model_agg.priced_model_calls, 0) as priced_model_calls,
  coalesce(turn_agg.timed_turns, 0) as timed_turns,
  turn_agg.duration_ms,
  turn_agg.provider_duration_ms,
  turn_agg.bridge_queue_ms,
  turn_agg.slot_wait_ms,
  action_agg.job_queue_ms,
  action_agg.job_execution_ms,
  coalesce(tool_agg.tool_calls, 0)::bigint as tool_calls,
  coalesce(tool_agg.tool_errors, 0)::bigint as tool_errors,
  coalesce(tool_agg.tool_denied, 0)::bigint as tool_denied,
  coalesce(tool_agg.timed_tool_calls, 0) as timed_tool_calls,
  tool_agg.tool_duration_ms,
  coalesce(action_agg.action_count, 0)::bigint as action_count,
  coalesce(action_agg.action_counts, map()) as action_counts,
  coalesce(action_agg.actions_refused, 0)::bigint as actions_refused,
  coalesce(action_agg.actions_failed, 0)::bigint as actions_failed,
  coalesce(action_agg.emails_sent, 0)::bigint as emails_sent,
  coalesce(action_agg.emails_pending_approval, 0)::bigint as emails_pending_approval,
  coalesce(action_agg.mail_actions, 0)::bigint as mail_actions,
  coalesce(action_agg.drive_actions, 0)::bigint as drive_actions,
  coalesce(action_agg.files_sent, 0)::bigint as files_sent,
  case when action_agg.scheduled_refused then 'refused'
       else coalesce(turn_agg.turn_outcome, 'no_turn') end as outcome,
  case
    when workload = 'dev_job' and job_status in ('done', 'failed', 'cancelled') then job_status = 'done'
    when workload <> 'dev_job' and outcome in ('ok', 'error', 'limited', 'aborted', 'refused') then outcome = 'ok'
  end as run_completed,
  coalesce(turn_agg.error_turns, 0)::bigint as error_turns,
  coalesce(turn_agg.hit_usage_limit, false) as hit_usage_limit,
  coalesce(turn_agg.used_fallback, false) as used_fallback,
  case
    when used_fallback and action_agg.bridge_fallback_automatic = 'false' then 'manual'
    when used_fallback and (action_agg.bridge_fallback_automatic = 'true'
      or not turn_agg.starts_with_fallback) then 'automatic'
    when used_fallback then 'unlinked'
  end as fallback_kind
from spine
left join turn_agg using (trace_id)
left join usage_agg using (trace_id)
left join model_agg using (trace_id)
left join tool_agg using (trace_id)
left join action_agg using (trace_id)
