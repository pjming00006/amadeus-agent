-- Rolling 7- and 30-day test metrics by repo and source.
create or replace table marts.mart_ci_tests as
select repo, source, test_id, days,
  count(*) as observations,
  count_if(failed or errored) as failures,
  count_if(flaky) as flaky_count,
  count(duration_s) as timed_runs,
  quantile_cont(duration_s, 0.5) as p50_s,
  max(duration_s) as max_s
from marts.fct_ci_tests
cross join (values (7), (30)) windows(days)
where completed_at >= current_timestamp - days * interval '1 day'
group by repo, source, test_id, days
