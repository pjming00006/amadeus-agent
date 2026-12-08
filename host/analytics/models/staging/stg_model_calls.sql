-- One row per model_call in models/. Egress action events use a different grain.
{% set cols = trace_base_columns() -%}
{%- do cols.update({
  'attempt_id': 'VARCHAR', 'alias': 'VARCHAR', 'backend': 'VARCHAR', 'call_type': 'VARCHAR', 'stream': 'BOOLEAN',
  'outcome': 'VARCHAR', 'reason': 'VARCHAR', 'status': 'INTEGER',
  'usage': 'STRUCT(input_tokens BIGINT, output_tokens BIGINT, cache_hit_tokens BIGINT)',
  'start_epoch_s': 'DOUBLE', 'latency_ms': 'BIGINT', 'ttft_ms': 'BIGINT', 'cost_usd': 'DOUBLE'
}) %}

select
  case when regexp_full_match(trace_id, 't_[0-9a-f]{8,32}') then trace_id end as trace_id,
  case when regexp_full_match(attempt_id, 't_[0-9a-f]{8,32}') then attempt_id end as attempt_id,
  {{ event_at() }} as event_at,
  {{ event_date() }} as event_date,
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
from {{ read_traces('models', cols) }}
where type = 'model_call' and nullif(outcome, '') is not null
  and {{ event_date() }} is not null and {{ event_at() }} is not null
