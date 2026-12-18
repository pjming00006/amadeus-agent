-- One row per model gateway request, including refusals and requests without a matching trace.
-- One row per model_call in models/. Egress action events use a different grain.
-- Columns:
--   cache_read_tokens: Prompt tokens served from cache when the gateway reports a count within total input tokens.
--   started_at: Request start reported by LiteLLM. Older gateway records omit it.
create or replace table staging.stg_model_calls as

select
  case when regexp_full_match(trace_id, 't_[0-9a-f]{8,32}') then trace_id end as trace_id,
  case when regexp_full_match(attempt_id, 't_[0-9a-f]{8,32}') then attempt_id end as attempt_id,
  try_cast(ts as timestamptz) as event_at,
  cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) as event_date,
  case when start_epoch_s > 0 and isfinite(start_epoch_s)
       then try(to_timestamp(start_epoch_s)) end as started_at,
  v as schema_version,
  alias,
  backend,
  call_type,
  stream,
  outcome,
  reason,
  status,
  case when usage.input_tokens >= 0 then usage.input_tokens end as input_tokens,
  case when usage.output_tokens >= 0 then usage.output_tokens end as output_tokens,
  case when usage.cache_hit_tokens between 0 and usage.input_tokens then usage.cache_hit_tokens end as cache_read_tokens,
  case when latency_ms >= 0 then latency_ms end as latency_ms,
  case when ttft_ms >= 0 then ttft_ms end as ttft_ms,
  case when cost_usd >= 0 and isfinite(cost_usd) then cost_usd end as cost_usd
from read_json(getvariable('models_files'), format = 'newline_delimited', union_by_name = true,
    ignore_errors = true, columns = {
      'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'attempt_id': 'VARCHAR',
      'alias': 'VARCHAR', 'backend': 'VARCHAR', 'call_type': 'VARCHAR', 'stream': 'BOOLEAN',
      'outcome': 'VARCHAR', 'reason': 'VARCHAR', 'status': 'INTEGER',
      'usage': 'STRUCT(input_tokens BIGINT, output_tokens BIGINT, cache_hit_tokens BIGINT)',
      'start_epoch_s': 'DOUBLE', 'latency_ms': 'BIGINT', 'ttft_ms': 'BIGINT', 'cost_usd': 'DOUBLE'
    })
where type = 'model_call' and nullif(outcome, '') is not null
  and try_cast(ts as timestamptz) is not null
  and cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) is not null
