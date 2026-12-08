-- Include untimed suite fixture failures. A case reported in both failure lists counts once per run.
with observations as (
  select r.run_key, test_id,
    map_extract_value(r.test_durations, test_id) as duration_s,
    list_contains(r.passed_tests, test_id) as passed,
    coalesce(list_contains(r.failed_tests, test_id), false) as failed,
    coalesce(list_contains(r.errored_tests, test_id), false) as errored
  from {{ ref('mart_ci_runs') }} r,
  unnest(list_distinct(list_concat(map_keys(r.test_durations), r.failed_tests, r.errored_tests))) tests(test_id)
  where r.summary_status = 'ok'
)
select r.run_key, r.repo, r.source, r.completed_at, t.test_id, t.duration_s, t.failed, t.errored,
  -- Only an explicit successful case on a passing attempt demonstrates recovery.
  case when (t.failed or t.errored) and r.flaky then
    case
      when max(r.rerun_order) filter (where t.passed and r.conclusion = 'success')
        over reruns > r.rerun_order then true
      when max(r.rerun_order) filter (where t.passed is not null and r.conclusion = 'success')
        over reruns > r.rerun_order then false
    end
  else false end as flaky
from observations t
join {{ ref('mart_ci_runs') }} r using (run_key)
window reruns as (partition by r.rerun_key, r.workflow, r.job, t.test_id)
