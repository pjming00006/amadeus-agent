-- Include untimed suite fixture failures. A case reported in both failure lists counts once per run.
with observations as (
  select r.run_key, test_id,
    map_extract_value(r.test_durations, test_id) as duration_s,
    coalesce(list_contains(r.failed_tests, test_id), false) as failed,
    coalesce(list_contains(r.errored_tests, test_id), false) as errored
  from {{ ref('mart_ci_runs') }} r,
  unnest(list_distinct(list_concat(map_keys(r.test_durations), r.failed_tests, r.errored_tests))) tests(test_id)
  where r.summary_status = 'ok'
)
select r.run_key, r.repo, r.source, r.completed_at, t.test_id, t.duration_s, t.failed, t.errored,
  -- A timed case without a reported failure on the passing attempt is our best available evidence of recovery.
  (t.failed or t.errored) and r.flaky and coalesce(max(r.rerun_order) filter (
    where t.duration_s is not null and not (t.failed or t.errored) and r.conclusion = 'success'
  ) over (partition by r.rerun_key, r.workflow, r.job, t.test_id) > r.rerun_order, false) as flaky
from observations t
join {{ ref('mart_ci_runs') }} r using (run_key)
