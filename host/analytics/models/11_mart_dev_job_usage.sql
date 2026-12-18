-- Observed usage and coverage per job ID, with one total row and one row for each observed phase.
-- Totals and phase breakdown by job_id. Each turn and usage record contributes once to each grain.
-- The total row has phase = 'all'. Gateway records shared by multiple phases have their own bucket.
create or replace table marts.mart_dev_job_usage as
with turns as (
  select trace_date, t.job_id, coalesce(role, 'unknown') as phase,
         count(*) as turns, count_if(t.provider in ('local', 'deepseek')) as local_turns,
         count_if(t.outcome = 'ok') as ok_turns, count(t.wall_ms) as timed_turns, sum(t.wall_ms) as turn_wall_ms
  from staging.stg_turns t
  left join marts.fct_traces f using (trace_id)
  where t.entry = 'dev_job' and t.job_id is not null
  group by all
),

usage as (
  select trace_date, u.job_id, coalesce(role, 'unknown') as phase,
         count_if(usage_expected) as usage_records_expected,
         count(u.processed_input_tokens) as input_records_measured, count(u.output_tokens) as output_records_measured,
         count(u.cache_read_tokens) as cache_read_records_measured,
         count(u.cache_creation_tokens) as cache_write_records_measured,
         count_if(usage_source = 'gateway') as gateway_calls,
         sum(u.processed_input_tokens) as processed_input_tokens, sum(u.output_tokens) as output_tokens,
         sum(u.cache_read_tokens) as cache_read_tokens, sum(u.cache_creation_tokens) as cache_creation_tokens
  from marts.fct_usage u
  left join marts.fct_traces f using (trace_id)
  where u.job_id is not null
  group by all
),

rows as (
  select * from turns
  union all by name select * from usage
  union all by name
  select trace_date, job_id from marts.fct_traces where entry = 'dev_job' and job_id is not null
)

select
  job_id,
  coalesce(phase, 'all') as phase,
  min(trace_date) as first_trace_date,
  coalesce(sum(turns), 0) as turns,
  coalesce(sum(local_turns), 0) as local_turns,
  coalesce(sum(ok_turns), 0) as ok_turns,
  coalesce(sum(timed_turns), 0) as timed_turns,
  sum(turn_wall_ms) as turn_wall_ms,
  coalesce(sum(usage_records_expected), 0) as usage_records_expected,
  coalesce(sum(input_records_measured), 0) as input_records_measured,
  coalesce(sum(output_records_measured), 0) as output_records_measured,
  coalesce(sum(cache_read_records_measured), 0) as cache_read_records_measured,
  coalesce(sum(cache_write_records_measured), 0) as cache_write_records_measured,
  coalesce(sum(gateway_calls), 0) as gateway_calls,
  sum(processed_input_tokens) as processed_input_tokens,
  sum(output_tokens) as output_tokens,
  sum(cache_read_tokens) as cache_read_tokens,
  sum(cache_creation_tokens) as cache_creation_tokens
from rows
group by grouping sets ((job_id), (job_id, phase))
having grouping(phase) = 1 or phase is not null
