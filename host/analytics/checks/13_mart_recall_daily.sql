-- Checks on marts.mart_recall_daily, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.

select 'mart_recall_daily.metric_date.not_null' as check_name, 'error' as severity, count(*) as failures
from marts.mart_recall_daily where metric_date is null
union all
select 'mart_recall_daily.metric_date.unique', 'error', count(*) from (
  select metric_date from marts.mart_recall_daily where metric_date is not null
  group by all having count(*) > 1
)
union all
select 'mart_recall_daily.searches.not_null', 'error', count(*)
from marts.mart_recall_daily where searches is null
