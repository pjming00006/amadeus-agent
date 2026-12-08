-- Use an attempt ID when present. Older trace IDs can span multiple invocations, so use
-- unkeyed calls only when the trace has a single gateway turn (including across days).
with turns as (
  select event_date, entry, role, provider, model, trace_id, attempt_id,
         count(*) filter (where provider in {{ gateway_providers() }})
           over (partition by trace_id) as gateway_turns,
         count(*) filter (where provider in {{ gateway_providers() }})
           over (partition by trace_id, attempt_id) as gateway_attempt_turns
  from {{ ref('stg_turns') }}
),

first_calls as (
  select trace_id, attempt_id,
         case when count(*) = 1 then any_value(alias) end as alias,
         -- A failed gateway request can report zero when LiteLLM has no usage.
         case when count(*) = 1
              then max(input_tokens) filter (where outcome = 'ok' or input_tokens > 0) end as input_tokens,
         case when count(*) = 1 then any_value(cache_read_tokens) end as cache_read_tokens
  from (
    select trace_id, attempt_id, event_at, alias, input_tokens, cache_read_tokens, outcome
    from {{ ref('stg_model_calls') }}
    where trace_id is not null and outcome in ('ok', 'error')
    qualify event_at = min(event_at) over (partition by trace_id, attempt_id)
  )
  group by trace_id, attempt_id
),

turn_context as (
  select t.event_date as turn_date, t.entry, t.role, t.provider,
         coalesce(m.alias, t.model) as model, m.input_tokens,
         case when m.input_tokens > 0 then m.cache_read_tokens end as cache_read_tokens
  from turns t
  left join first_calls m
    on t.provider in {{ gateway_providers() }}
   and t.trace_id = m.trace_id
   and t.attempt_id is not distinct from m.attempt_id
   and t.gateway_attempt_turns = 1
   and (t.attempt_id is not null or t.gateway_turns = 1)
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
