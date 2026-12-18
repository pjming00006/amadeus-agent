-- Checks on marts.dim_execution_configs, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.

select 'dim_execution_configs.execution_config_id.not_null' as check_name, 'error' as severity, count(*) as failures
from marts.dim_execution_configs where execution_config_id is null
union all
select 'dim_execution_configs.execution_config_id.unique', 'error', count(*) from (
  select execution_config_id from marts.dim_execution_configs where execution_config_id is not null
  group by all having count(*) > 1
)
