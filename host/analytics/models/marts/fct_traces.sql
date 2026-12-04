-- One row per request (trace_id): a Telegram chat turn, a scheduled task run (and its fallback run)
-- or a dev job (all its dev and review turns). Events without a trace id (Remote Control, SSM shells,
-- Telegram approval taps) aren't requests and are left out, and so are traces with only the bridge's or
-- runners' housekeeping actions (stg_actions.counts_as_request false: an overview refresh, a PR scan);
-- on a trace that is a request, those count in its actions.
--   outcome: the last turn's outcome; no_turn when only actions or tool calls were recorded (a turn
--            still running, or its event lost).
--   duration_ms: summed wall time of the trace's turns (what the caller waited).

with turns as (
  select * from {{ ref('stg_turns') }} where trace_id is not null
),

actions as (
  select * from {{ ref('stg_actions') }} where trace_id is not null
),

tools as (
  select * from {{ ref('stg_tool_calls') }} where trace_id is not null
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
    arg_min(entry, event_at) as entry,
    arg_min(provider, event_at) as provider,
    string_agg(distinct provider, ',' order by provider) as providers,
    arg_min(account, event_at) as account,
    any_value(task_id) as task_id,
    any_value(job_id) as job_id,
    count(*) as turn_count,
    sum(cost_usd) as total_cost_usd,
    count_if(cost_usd is null) as turns_without_cost,
    sum(input_tokens) as input_tokens,
    sum(output_tokens) as output_tokens,
    sum(cache_read_tokens) as cache_read_tokens,
    sum(cache_creation_tokens) as cache_creation_tokens,
    sum(wall_ms) as duration_ms,
    sum(duration_ms) as provider_duration_ms,
    arg_max(outcome, event_at) as outcome,
    count_if(outcome = 'error') as error_turns,
    bool_or(outcome = 'limited') as hit_usage_limit,
    bool_or(is_fallback) as used_fallback
  from turns
  group by trace_id
),

tool_agg as (
  select
    trace_id,
    count(*) as tool_calls,
    count_if(outcome = 'error') as tool_errors,
    count_if(outcome = 'denied') as tool_denied,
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
    count_if(outcome = 'error') as actions_failed,
    count_if(action = 'email.send' and outcome = 'ok') as emails_sent,
    count_if(action = 'email.propose' and outcome = 'pending_approval') as emails_pending_approval,
    count_if(action_family = 'mail') as mail_actions,
    count_if(action_family = 'drive') as drive_actions,
    count_if(action = 'tg.send_file' and outcome = 'ok') as files_sent
  from actions
  group by trace_id
)

select
  spine.trace_id,
  spine.trace_date,
  spine.first_event_at,
  spine.last_event_at,
  coalesce(turn_agg.entry, 'unknown') as entry,
  turn_agg.provider,
  turn_agg.providers,
  turn_agg.account,
  turn_agg.task_id,
  turn_agg.job_id,
  coalesce(turn_agg.turn_count, 0)::bigint as turn_count,
  turn_agg.total_cost_usd,
  coalesce(turn_agg.turns_without_cost, 0)::bigint as turns_without_cost,
  coalesce(turn_agg.input_tokens, 0)::bigint as input_tokens,
  coalesce(turn_agg.output_tokens, 0)::bigint as output_tokens,
  coalesce(turn_agg.cache_read_tokens, 0)::bigint as cache_read_tokens,
  coalesce(turn_agg.cache_creation_tokens, 0)::bigint as cache_creation_tokens,
  turn_agg.duration_ms,
  turn_agg.provider_duration_ms,
  coalesce(tool_agg.tool_calls, 0)::bigint as tool_calls,
  coalesce(tool_agg.tool_errors, 0)::bigint as tool_errors,
  coalesce(tool_agg.tool_denied, 0)::bigint as tool_denied,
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
  coalesce(turn_agg.outcome, 'no_turn') as outcome,
  coalesce(turn_agg.error_turns, 0)::bigint as error_turns,
  coalesce(turn_agg.hit_usage_limit, false) as hit_usage_limit,
  coalesce(turn_agg.used_fallback, false) as used_fallback
from spine
left join turn_agg using (trace_id)
left join tool_agg using (trace_id)
left join action_agg using (trace_id)
