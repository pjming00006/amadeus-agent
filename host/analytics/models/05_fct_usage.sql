-- Additive usage records with one row per non-local CLI invocation or gateway call linked to a local trace.
-- The additive ledger: one row per non-gateway CLI invocation or attributable gateway call.
-- Keep the missing rows for coverage. A gateway turn's (local, deepseek) CLI usage never enters this ledger.
-- ('local', 'deepseek'), here and in the other models: the providers on the model gateway (USES_MODEL_GATEWAY=1 in
-- providers/*/provider.sh; tests/test_trace_analytics.py checks every list).
create or replace table marts.fct_usage as
with local_traces as (
  select trace_id,
         any_value(provider) as provider,
         case when count(distinct coalesce(role, 'unknown')) = 1 then any_value(role)
              else 'unattributed_gateway' end as role,
         case when count(distinct job_id) = 1 then any_value(job_id) end as job_id
  from staging.stg_turns
  where trace_id is not null and provider in ('local', 'deepseek')
  group by trace_id
),

cli as (
  select *,
         provider = 'claude' or (provider = 'codex' and resumed is false) as additive
  from staging.stg_turns
  where provider not in ('local', 'deepseek')
)

select
  trace_id, event_at, event_date, job_id, role, provider, model,
  case
    when provider = 'claude' then 'claude_cli'
    when provider = 'codex' and resumed is false then 'codex_cli_fresh'
    when provider = 'codex' and resumed is true then 'codex_cli_resumed'
    when provider = 'codex' then 'codex_cli_unknown'
    else 'unknown_cli'
  end as usage_source,
  true as usage_expected,
  case when provider = 'claude' then input_tokens + cache_read_tokens + cache_creation_tokens
       when additive then reported_input_tokens end as processed_input_tokens,
  case when additive then input_tokens end as uncached_input_tokens,
  case when additive then output_tokens end as output_tokens,
  case when additive then cache_read_tokens end as cache_read_tokens,
  case when provider = 'claude' then cache_creation_tokens end as cache_creation_tokens
from cli

union all

select m.trace_id, m.event_at, m.event_date, t.job_id, t.role, t.provider, m.alias, 'gateway',
       m.outcome <> 'refused', case when m.outcome <> 'refused' then m.input_tokens end,
       null, case when m.outcome <> 'refused' then m.output_tokens end, null, null
from staging.stg_model_calls m
join local_traces t using (trace_id)
