-- Checks on staging.stg_model_calls, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.
-- Raw-value checks warn instead of failing: a new outcome or entry in the JSONL (a newer schema) must not
-- stop the marts from building. Key checks fail the build.

select 'stg_model_calls.event_date.not_null' as check_name, 'error' as severity, count(*) as failures
from staging.stg_model_calls where event_date is null
union all
select 'stg_model_calls.outcome.not_null', 'error', count(*)
from staging.stg_model_calls where outcome is null
union all
select 'stg_model_calls.outcome.accepted_values', 'warn', count(*) from (
  select distinct outcome from staging.stg_model_calls where outcome not in (
    'ok', 'error', 'refused'
  )
)
