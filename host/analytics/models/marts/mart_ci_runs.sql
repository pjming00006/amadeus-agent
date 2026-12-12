-- One row per Actions attempt or host pre-merge check. Use GitHub's completion time even if delivery was delayed.
-- Reads ci.run from the files with typed meta (macros/ci_runs.sql); stg_actions drops its large meta. The
-- per-test lists stay out of this table (fct_ci_tests reads them from the files, one row per case): with every
-- test id of every run, storing them, or sorting them in the windows below, took more memory than the build has.
{%- set scalar_keys = ['completed_at', 'source', 'repo', 'pr', 'head_sha', 'base_sha', 'branch', 'dev_job', 'dev_job_id',
  'workflow', 'job', 'event', 'run_id', 'attempt', 'job_id', 'job_status', 'pr_status', 'conclusion',
  'workflow_conclusion', 'failed_step', 'duration_ms', 'job_duration_ms', 'failed_step_duration_ms', 'summary_status'] %}
{%- set test_count_keys = ['ran', 'passed', 'failed_count', 'errors_count', 'skipped', 'duration_s'] %}
{%- set small = trace_base_columns() %}
{%- do small.update({'action': 'VARCHAR', 'outcome': 'VARCHAR', 'meta':
  'STRUCT(' ~ scalar_keys | join(' VARCHAR, ') ~ ' VARCHAR, pr_numbers BIGINT[], tests STRUCT('
  ~ test_count_keys | join(' VARCHAR, ') ~ ' VARCHAR, slowest JSON))'}) %}

with events as (
  select
    trace_id,
    {{ event_at() }} as recorded_at,
    coalesce(try_cast(meta.completed_at as timestamptz), {{ event_at() }}) as completed_at,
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
  from {{ read_traces('turns', small) }}
  where {{ ci_run_where() }} and meta.source in ('github', 'host')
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
