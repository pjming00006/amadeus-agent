-- Checks on marts.mart_turn_start_context, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.

select 'mart_turn_start_context.row(turn_date, entry, role, provider, model).unique' as check_name,
  'error' as severity, count(*) as failures from (
  select turn_date, entry, role, provider, model from marts.mart_turn_start_context
  group by all having count(*) > 1
)
union all
select 'mart_turn_start_context.turn_date.not_null', 'error', count(*)
from marts.mart_turn_start_context where turn_date is null
union all
select 'mart_turn_start_context.provider.not_null', 'error', count(*)
from marts.mart_turn_start_context where provider is null
union all
select 'mart_turn_start_context.turns.not_null', 'error', count(*)
from marts.mart_turn_start_context where turns is null
union all
select 'mart_turn_start_context.measured_turns.not_null', 'error', count(*)
from marts.mart_turn_start_context where measured_turns is null
union all
select 'mart_turn_start_context.cache_read_measured_turns.not_null', 'error', count(*)
from marts.mart_turn_start_context where cache_read_measured_turns is null
union all
select 'mart_turn_start_context.source.not_null', 'error', count(*)
from marts.mart_turn_start_context where source is null
union all
select 'mart_turn_start_context.source.accepted_values', 'error', count(*) from (
  select distinct source from marts.mart_turn_start_context where source not in (
    'gateway', 'gateway_partial', 'gateway_unavailable', 'cli_turn_only'
  )
)
