-- First model call input and coverage by local turn date, entry, role, provider and model. Shared traces without
-- attempt IDs require a recorded request start. Eval turns are excluded.
-- Columns:
--   turn_date: Local date of the turn event.
--   entry: Turn entry from staging. Scheduled tasks and follow-ups both use scheduled.
--   role: Turn role from staging. Dev job phases use dev, review or sync.
--   model: First call gateway alias when available, otherwise the turn's reported model or null.
--   turns: All recorded provider invocations in the group, including those without call usage.
--   measured_turns: Turns with known first call input tokens.
--   input_tokens_p50: Median first call input tokens, including cached input, among measured turns.
--   input_tokens_p90: 90th percentile of first call input tokens, including cached input, among measured turns.
--   cache_read_measured_turns: Turns whose first call has positive input and a known cache read count.
--   cache_read_share: Sum of cache read tokens divided by total input tokens for first calls with known cache
--     reads.
--   feed_chars_per_turn, open_loops_chars_per_turn: Mean characters injected per invocation. Missing blocks
--     count as zero. Automatic fallbacks carry history and the owner's message without these blocks.
--   source: Gateway with full, partial or absent first call input coverage, or CLI turn totals only.
create or replace table marts.mart_turn_start_context as
with turns as (
  select event_date, event_at, entry, role, provider, model, trace_id, attempt_id, is_fallback,
         row_number() over () as turn_row,
         case when wall_ms > 0 then try(event_at - to_milliseconds(wall_ms)) end as window_start,
         count(*) filter (where provider in ('local', 'deepseek'))
           over (partition by trace_id) as gateway_turns
  from staging.stg_turns
),

calls as (
  select trace_id, attempt_id, event_at, alias, input_tokens, cache_read_tokens, outcome,
         row_number() over () as call_row,
         case when started_at <= event_at then started_at end as recorded_start,
         -- Older events were stamped in the completion callback. Their start is approximate.
         try(event_at - to_milliseconds(latency_ms)) as inferred_start
  from staging.stg_model_calls
  where trace_id is not null and outcome in ('ok', 'error')
),

matches as (
  select t.turn_row, m.call_row, m.alias, m.input_tokens, m.cache_read_tokens, m.outcome,
         case when t.attempt_id is null and t.gateway_turns > 1 then m.recorded_start
              else coalesce(m.recorded_start, m.inferred_start) end as request_at,
         t.window_start is not null as has_window,
         t.attempt_id is null and t.gateway_turns > 1 as needs_window
  from turns t
  join calls m
    on t.trace_id = m.trace_id
   and t.attempt_id is not distinct from m.attempt_id
  where t.provider in ('local', 'deepseek')
    and (t.attempt_id is not null or t.gateway_turns = 1
         -- A callback can run after the client exits. Without a recorded start,
         -- its timestamp only rules out turns that started after the callback.
         or (coalesce(m.recorded_start, m.event_at) >= t.window_start or t.window_start is null)
            and (m.recorded_start <= t.event_at or m.recorded_start is null))
),

candidates as (
  select *,
         count(*) over (partition by call_row) as matching_turns,
         count(*) over (partition by turn_row) as candidate_calls,
         rank() over (partition by turn_row order by request_at nulls first) as start_rank
  from matches
),

first_calls as (
  select turn_row, any_value(alias) as alias,
         -- A failed request can report zero when LiteLLM has no usage.
         max(input_tokens) filter (where outcome = 'ok' or input_tokens > 0) as input_tokens,
         any_value(cache_read_tokens) as cache_read_tokens
  from candidates
  where start_rank = 1
  group by turn_row
  -- Keep ambiguous candidates in the ranking so a later call cannot fill the gap.
  having count(*) = 1
     and max(matching_turns) = 1
     and bool_and(case when needs_window then has_window and request_at is not null
                       else request_at is not null or candidate_calls = 1 end)
),

shared_context as (
  select trace_id,
         max(try_cast(meta ->> 'chars' as integer)) filter (where action = 'elsewhere.digest') as feed_chars,
         max(try_cast(meta ->> 'chars' as integer)) filter (where action = 'board.context') as open_loops_chars
  from staging.stg_actions
  where action in ('elsewhere.digest', 'board.context') and outcome = 'ok' and trace_id is not null
  group by trace_id
),

turn_context as (
  select t.event_date as turn_date, t.entry, t.role, t.provider,
         coalesce(m.alias, t.model) as model, m.input_tokens, c.feed_chars, c.open_loops_chars,
         case when m.input_tokens > 0 then m.cache_read_tokens end as cache_read_tokens
  from turns t
  left join first_calls m using (turn_row)
  left join shared_context c on t.trace_id = c.trace_id and not t.is_fallback
  where t.entry is distinct from 'eval'
)

select turn_date, entry, role, provider, model,
       count(*) as turns,
       avg(coalesce(feed_chars, 0)) as feed_chars_per_turn,
       avg(coalesce(open_loops_chars, 0)) as open_loops_chars_per_turn,
       count(input_tokens) as measured_turns,
       median(input_tokens) as input_tokens_p50,
       quantile_cont(input_tokens, 0.9) as input_tokens_p90,
       count(cache_read_tokens) as cache_read_measured_turns,
       case when coalesce(sum(input_tokens) filter (where cache_read_tokens is not null), 0) = 0 then null
         else (sum(cache_read_tokens))::double
           / (sum(input_tokens) filter (where cache_read_tokens is not null)) end as cache_read_share,
       case
         when provider not in ('local', 'deepseek') then 'cli_turn_only'
         when count(input_tokens) = 0 then 'gateway_unavailable'
         when count(input_tokens) < count(*) then 'gateway_partial'
         else 'gateway'
       end as source
from turn_context
group by turn_date, entry, role, provider, model
