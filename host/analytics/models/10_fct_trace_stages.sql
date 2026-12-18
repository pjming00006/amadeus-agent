-- Observed turn, queue, runner, tool and model timing records keyed by trace ID. Stages can overlap.
-- Timeline of observed stages. Items nest and can overlap. Keep untimed calls, including refusals.
create or replace table marts.fct_trace_stages as
with turns as (
  select * from staging.stg_turns where trace_id is not null
),

actions as (
  select trace_id, event_at, action, outcome, reason,
         try_cast(meta ->> case action
            when 'bridge.gpu_wake' then 'waited_ms'
            when 'browser.full_browser' then 'load_ms'
            else 'duration_ms'
          end as bigint) as duration_ms,
         try_cast(meta ->> 'queue_ms' as bigint) as queue_ms
  from staging.stg_actions
  where trace_id is not null and action in ('dev_job.timing', 'dev_job.check', 'bridge.gpu_wake', 'browser.full_browser')
)

select trace_id, attempt_id, event_at, 'turn' as stage, coalesce(role, entry) as name,
       provider, model, session_id, outcome, reason, wall_ms as duration_ms
from turns
union all by name
select trace_id, attempt_id, event_at, 'provider' as stage, coalesce(role, entry) as name,
       provider, model, session_id, outcome, reason, duration_ms
from turns where duration_ms is not null
union all by name
select trace_id, attempt_id, event_at, 'bridge_queue' as stage, queue_ms as duration_ms
from turns where queue_ms is not null
union all by name
select trace_id, attempt_id, event_at, 'tool' as stage, tool_name as name, provider, session_id, outcome, reason, duration_ms
from staging.stg_tool_calls where trace_id is not null
union all by name
select trace_id, attempt_id, event_at, 'model' as stage, call_type as name, backend as provider, alias as model,
       outcome, reason, latency_ms as duration_ms
from staging.stg_model_calls where trace_id is not null
union all by name
select trace_id, event_at, 'job_queue' as stage, queue_ms as duration_ms
from actions where action = 'dev_job.timing' and queue_ms is not null
union all by name
select trace_id, event_at,
       case when starts_with(action, 'dev_job.') then 'runner' else 'action' end as stage,
       action as name, outcome, reason, duration_ms
from actions
