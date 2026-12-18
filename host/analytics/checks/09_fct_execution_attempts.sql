-- Checks on marts.fct_execution_attempts, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.

select 'fct_execution_attempts.attempt_id.not_null' as check_name, 'error' as severity, count(*) as failures
from marts.fct_execution_attempts where attempt_id is null
union all
select 'fct_execution_attempts.attempt_id.unique', 'error', count(*) from (
  select attempt_id from marts.fct_execution_attempts where attempt_id is not null
  group by all having count(*) > 1
)
