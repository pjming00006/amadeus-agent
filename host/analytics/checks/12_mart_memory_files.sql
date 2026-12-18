-- Checks on marts.mart_memory_files, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.

select 'mart_memory_files.file.not_null' as check_name, 'error' as severity, count(*) as failures
from marts.mart_memory_files where file is null
union all
select 'mart_memory_files.file.unique', 'error', count(*) from (
  select file from marts.mart_memory_files where file is not null
  group by all having count(*) > 1
)
union all
select 'mart_memory_files.reads.not_null', 'error', count(*)
from marts.mart_memory_files where reads is null
