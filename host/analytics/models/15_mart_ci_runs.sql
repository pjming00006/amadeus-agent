-- One row per Actions attempt or host pre-merge check. Use GitHub's completion time even if delivery was delayed.
-- Reads ci.run from the files with a typed meta; stg_actions drops its large meta. The
-- per-test lists stay out of this table (fct_ci_tests reads them from the files, one row per case): with every
-- test id of every run, storing them, or sorting them in the windows below, took more memory than the build has.
create or replace table marts.mart_ci_runs as
with events as (
  select
    trace_id,
    try_cast(ts as timestamptz) as recorded_at,
    coalesce(try_cast(meta.completed_at as timestamptz), try_cast(ts as timestamptz)) as completed_at,
    meta.source,
    meta.repo,
    try_cast(meta.pr as bigint) as pr,
    meta.pr_numbers,
    meta.head_sha,
    meta.base_sha,
    meta.branch,
    try_cast(meta.dev_job as boolean) as dev_job,
    meta.dev_job_id,
    meta.workflow,
    meta.job,
    meta.event as trigger_event,
    try_cast(meta.run_id as bigint) as run_id,
    try_cast(meta.attempt as integer) as attempt,
    try_cast(meta.job_id as bigint) as job_id,
    meta.job_status,
    meta.pr_status,
    meta.conclusion,
    meta.workflow_conclusion,
    meta.failed_step,
    try_cast(meta.duration_ms as bigint) as duration_ms,
    try_cast(meta.job_duration_ms as bigint) as job_duration_ms,
    try_cast(meta.failed_step_duration_ms as bigint) as failed_step_duration_ms,
    meta.summary_status,
    try_cast(meta.tests.ran as integer) as ran,
    try_cast(meta.tests.passed as integer) as passed,
    try_cast(meta.tests.failed_count as integer) as failed_count,
    try_cast(meta.tests.errors_count as integer) as errors_count,
    try_cast(meta.tests.skipped as integer) as skipped,
    try_cast(meta.tests.duration_s as double) as test_duration_s,
    meta.tests.slowest
  from read_json(getvariable('turns_files'), format = 'newline_delimited', union_by_name = true,
    ignore_errors = true, columns = {
      'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'action': 'VARCHAR',
      'outcome': 'VARCHAR',
      'meta': 'STRUCT(completed_at VARCHAR, source VARCHAR, repo VARCHAR, pr VARCHAR, head_sha VARCHAR, '
        'base_sha VARCHAR, branch VARCHAR, dev_job VARCHAR, dev_job_id VARCHAR, workflow VARCHAR, job '
        'VARCHAR, event VARCHAR, run_id VARCHAR, attempt VARCHAR, job_id VARCHAR, job_status VARCHAR, '
        'pr_status VARCHAR, conclusion VARCHAR, workflow_conclusion VARCHAR, failed_step VARCHAR, '
        'duration_ms VARCHAR, job_duration_ms VARCHAR, failed_step_duration_ms VARCHAR, '
        'summary_status VARCHAR, pr_numbers BIGINT[], tests STRUCT(ran VARCHAR, passed VARCHAR, '
        'failed_count VARCHAR, errors_count VARCHAR, skipped VARCHAR, duration_s VARCHAR, slowest '
        'JSON))'
    })
  where type = 'action' and action = 'ci.run' and outcome is not null
    and try_cast(ts as timestamptz) is not null
    and cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) is not null
    and meta.source in ('github', 'host')
), keyed as (
  select *,
    case when source = 'github' then concat_ws('/', source, repo, run_id, attempt)
      else concat_ws('/', source, repo, pr, head_sha, base_sha, trace_id) end as run_key,
    -- A rerun must test the same inputs, including the base of a host merge.
    case when source = 'github' then concat_ws('/', source, repo, head_sha, run_id)
      else concat_ws('/', source, repo, pr, head_sha, base_sha) end as rerun_key,
    case when source = 'github' then attempt else epoch_ms(completed_at) end as rerun_order
  from events
), runs as (
  select *, conclusion in ('failure', 'timed_out', 'startup_failure') as failed
  from keyed
  qualify row_number() over (partition by run_key
    order by (summary_status = 'ok') desc nulls last, (job_status = 'ok') desc nulls last,
      len(pr_numbers) desc nulls last, recorded_at desc) = 1
)
select *,
  failed and coalesce(max(rerun_order) filter (where conclusion = 'success') over (
    partition by rerun_key, workflow, job
  ) > rerun_order, false) as flaky
from runs
