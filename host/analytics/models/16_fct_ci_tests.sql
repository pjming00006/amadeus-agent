-- Include untimed suite fixture failures. A case reported in both failure lists counts once per run.
-- The test ids come from the files one event at a time, not from mart_ci_runs' lists:
-- a lateral unnest over those copied every run's full lists into each of its test rows (GBs per build).
create or replace table marts.fct_ci_tests as
with entries as (
  select trace_id, recorded_at, passed_tests is not null as passed_known,
    unnest(list_concat(
      list_transform(map_entries(test_durations), lambda x: {'test_id': x.key, 'list': 'durations', 'duration_s': x.value}),
      list_transform(failed_tests, lambda x: {'test_id': x, 'list': 'failed', 'duration_s': null::double}),
      list_transform(errored_tests, lambda x: {'test_id': x, 'list': 'errors', 'duration_s': null::double}),
      list_transform(passed_tests, lambda x: {'test_id': x, 'list': 'passed', 'duration_s': null::double})
    ), recursive := true)
  from (
    select trace_id, try_cast(ts as timestamptz) as recorded_at,
      meta.tests.passed_tests,
      meta.tests.failed as failed_tests,
      meta.tests.errors as errored_tests,
      meta.tests.durations as test_durations
    from read_json(getvariable('turns_files'), format = 'newline_delimited', union_by_name = true,
      ignore_errors = true, columns = {
        'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'action': 'VARCHAR',
        'outcome': 'VARCHAR',
        'meta': 'STRUCT(tests STRUCT(passed_tests VARCHAR[], failed VARCHAR[], errors VARCHAR[], '
          'durations MAP(VARCHAR, DOUBLE)))'
      })
    where type = 'action' and action = 'ci.run' and outcome is not null
      and try_cast(ts as timestamptz) is not null
      and cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) is not null
  ) lists
), observations as (
  select r.run_key, e.test_id,
    -- A map key appears once per run, so this is the run's duration for the case or NULL.
    max(e.duration_s) as duration_s,
    case when bool_or(e.passed_known) then bool_or(e.list = 'passed') end as passed,
    bool_or(e.list = 'failed') as failed,
    bool_or(e.list = 'errors') as errored
  from entries e
  join marts.mart_ci_runs r using (trace_id, recorded_at)
  where r.summary_status = 'ok' and e.test_id is not null
  group by r.run_key, e.test_id
  having bool_or(e.list <> 'passed')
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
join marts.mart_ci_runs r using (run_key)
window reruns as (partition by r.rerun_key, r.workflow, r.job, t.test_id)
