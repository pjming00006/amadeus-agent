-- Scheduled provider attempts with CLI metrics and attempt-correlated tool counts.
-- Aggregate child events before joining. Gateway calls must carry both IDs to contribute.
create or replace table marts.fct_execution_attempts as
with tools as (
  select trace_id, attempt_id, count(*) as tool_calls
  from staging.stg_tool_calls
  where attempt_id is not null
  group by trace_id, attempt_id
),

models as (
  select trace_id, attempt_id, alias,
         count(*) as model_calls, sum(latency_ms) as model_latency_ms,
         sum(input_tokens) as input_tokens, sum(output_tokens) as output_tokens, sum(cost_usd) as cost_usd
  from staging.stg_model_calls
  where trace_id is not null and attempt_id is not null
  group by trace_id, attempt_id, alias
)

select t.trace_id, t.attempt_id, t.task_id, t.event_at, t.execution_config_id, t.destination_id,
       t.provider, t.account, t.execution ->> 'model_alias' as model_alias,
       t.is_fallback, t.outcome, t.reason, t.wall_ms, t.duration_ms,
       case when t.provider in ('local', 'deepseek') then models.cost_usd else t.cost_usd end as cost_usd,
       case when t.provider in ('local', 'deepseek') then models.input_tokens
            else t.reported_input_tokens end as reported_input_tokens,
       case when t.provider in ('local', 'deepseek') then models.output_tokens else t.output_tokens end as output_tokens,
       models.model_calls, models.model_latency_ms,
       coalesce(tools.tool_calls, 0) as tool_calls,
       t.execution -> 'requested' as requested,
       t.execution -> 'effective' as effective,
       t.execution -> 'sources' as sources,
       t.execution -> 'reasons' as settings_reasons
from staging.stg_turns t
left join tools using (trace_id, attempt_id)
left join models on models.trace_id = t.trace_id and models.attempt_id = t.attempt_id
                and models.alias = (t.execution ->> 'model_alias') and t.provider in ('local', 'deepseek')
where t.attempt_id is not null
