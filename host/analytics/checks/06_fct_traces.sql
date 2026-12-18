-- Checks on marts.fct_traces, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.

select 'fct_traces.trace_id.not_null' as check_name, 'error' as severity, count(*) as failures
from marts.fct_traces where trace_id is null
union all
select 'fct_traces.trace_id.unique', 'error', count(*) from (
  select trace_id from marts.fct_traces where trace_id is not null
  group by all having count(*) > 1
)
union all
select 'fct_traces.trace_date.not_null', 'error', count(*)
from marts.fct_traces where trace_date is null
union all
select 'fct_traces.outcome.not_null', 'error', count(*)
from marts.fct_traces where outcome is null
union all
select 'fct_traces.outcome.accepted_values', 'warn', count(*) from (
  select distinct outcome from marts.fct_traces where outcome not in (
    'ok', 'error', 'limited', 'aborted', 'refused', 'no_turn'
  )
)
