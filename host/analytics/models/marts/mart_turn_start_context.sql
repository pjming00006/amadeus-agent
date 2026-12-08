with turns as (
  select event_date, event_at, entry, role, provider, model, trace_id, attempt_id,
         row_number() over () as turn_row,
         case when wall_ms > 0 then try(event_at - to_milliseconds(wall_ms)) end as window_start,
         count(*) filter (where provider in {{ gateway_providers() }})
           over (partition by trace_id) as gateway_turns
  from {{ ref('stg_turns') }}
),

calls as (
  select trace_id, attempt_id, event_at, alias, input_tokens, cache_read_tokens, outcome,
         row_number() over () as call_row,
         -- Older events were stamped in the completion callback. Their start is approximate.
         coalesce(case when started_at <= event_at then started_at end,
                  try(event_at - to_milliseconds(latency_ms))) as request_at
  from {{ ref('stg_model_calls') }}
  where trace_id is not null and outcome in ('ok', 'error')
),

candidates as (
  select t.turn_row, m.*,
         count(*) over (partition by m.call_row) as matching_turns,
         count(*) over (partition by t.turn_row) as candidate_calls,
         rank() over (partition by t.turn_row order by m.request_at nulls first) as start_rank,
         t.window_start is not null as has_window,
         t.attempt_id is null and t.gateway_turns > 1 as needs_window
  from turns t
  join calls m
    on t.trace_id = m.trace_id
   and t.attempt_id is not distinct from m.attempt_id
  where t.provider in {{ gateway_providers() }}
    and (t.attempt_id is not null or t.gateway_turns = 1
         -- Untimed calls and missing windows remain potential matches. They can make
         -- the first call ambiguous, but cannot supply a shared trace measurement.
         or (coalesce(m.request_at, m.event_at) >= t.window_start or t.window_start is null)
            and (m.request_at <= t.event_at or m.request_at is null))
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

turn_context as (
  select t.event_date as turn_date, t.entry, t.role, t.provider,
         coalesce(m.alias, t.model) as model, m.input_tokens,
         case when m.input_tokens > 0 then m.cache_read_tokens end as cache_read_tokens
  from turns t
  left join first_calls m using (turn_row)
  where t.entry is distinct from 'eval'
)

select turn_date, entry, role, provider, model,
       count(*) as turns,
       count(input_tokens) as measured_turns,
       median(input_tokens) as input_tokens_p50,
       quantile_cont(input_tokens, 0.9) as input_tokens_p90,
       count(cache_read_tokens) as cache_read_measured_turns,
       {{ safe_ratio('sum(cache_read_tokens)', 'sum(input_tokens) filter (where cache_read_tokens is not null)') }} as cache_read_share,
       case
         when provider not in {{ gateway_providers() }} then 'cli_turn_only'
         when count(input_tokens) = 0 then 'gateway_unavailable'
         when count(input_tokens) < count(*) then 'gateway_partial'
         else 'gateway'
       end as source
from turn_context
group by turn_date, entry, role, provider, model
