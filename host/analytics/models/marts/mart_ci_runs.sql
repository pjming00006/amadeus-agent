-- One row per Actions attempt or host pre-merge check. Use GitHub's completion time even if delivery was delayed.
with events as (
  select
    trace_id,
    event_at as recorded_at,
    coalesce(try_cast(meta ->> 'completed_at' as timestamptz), event_at) as completed_at,
    meta ->> 'source' as source,
    meta ->> 'repo' as repo,
    try_cast(meta ->> 'pr' as bigint) as pr,
    try_cast(json_extract(meta, '$.pr_numbers') as bigint[]) as pr_numbers,
    meta ->> 'head_sha' as head_sha,
    meta ->> 'base_sha' as base_sha,
    meta ->> 'branch' as branch,
    try_cast(meta ->> 'dev_job' as boolean) as dev_job,
    meta ->> 'dev_job_id' as dev_job_id,
    meta ->> 'workflow' as workflow,
    meta ->> 'job' as job,
    meta ->> 'event' as trigger_event,
    try_cast(meta ->> 'run_id' as bigint) as run_id,
    try_cast(meta ->> 'attempt' as integer) as attempt,
    try_cast(meta ->> 'job_id' as bigint) as job_id,
    meta ->> 'job_status' as job_status,
    meta ->> 'pr_status' as pr_status,
    meta ->> 'conclusion' as conclusion,
    meta ->> 'workflow_conclusion' as workflow_conclusion,
    meta ->> 'failed_step' as failed_step,
    try_cast(meta ->> 'duration_ms' as bigint) as duration_ms,
    try_cast(meta ->> 'job_duration_ms' as bigint) as job_duration_ms,
    try_cast(meta ->> 'failed_step_duration_ms' as bigint) as failed_step_duration_ms,
    meta ->> 'summary_status' as summary_status,
    try_cast(meta ->> '$.tests.ran' as integer) as ran,
    try_cast(meta ->> '$.tests.passed' as integer) as passed,
    try_cast(meta ->> '$.tests.failed_count' as integer) as failed_count,
    try_cast(meta ->> '$.tests.errors_count' as integer) as errors_count,
    try_cast(meta ->> '$.tests.skipped' as integer) as skipped,
    try_cast(meta ->> '$.tests.duration_s' as double) as test_duration_s,
    try_cast(json_extract(meta, '$.tests.passed_tests') as varchar[]) as passed_tests,
    try_cast(json_extract(meta, '$.tests.failed') as varchar[]) as failed_tests,
    try_cast(json_extract(meta, '$.tests.errors') as varchar[]) as errored_tests,
    json_extract(meta, '$.tests.slowest') as slowest,
    try_cast(json_extract(meta, '$.tests.durations') as map(varchar, double)) as test_durations
  from {{ ref('stg_actions') }}
  where writer = 'agent' and action = 'ci.run' and meta ->> 'source' in ('github', 'host')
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
