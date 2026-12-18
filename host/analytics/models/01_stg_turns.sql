-- One row per provider_chat invocation. Keep the reported input and the input after cache reads
-- are removed. fct_usage decides which counters are safe to sum.
-- Columns:
--   cost_kind: How cost_usd was found (lib/tracing/turn_cost.py); null on older events and unpriced turns.
create or replace table staging.stg_turns as

with raw as (
  select * from read_json(getvariable('turns_files'), format = 'newline_delimited', union_by_name = true,
    ignore_errors = true, columns = {
      'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'entry': 'VARCHAR',
      'role': 'VARCHAR', 'round': 'INTEGER', 'task_id': 'VARCHAR', 'job_id': 'VARCHAR',
      'provider': 'VARCHAR', 'account': 'VARCHAR', 'model': 'VARCHAR', 'session_id': 'VARCHAR',
      'resumed': 'BOOLEAN', 'duration_ms': 'BIGINT', 'wall_ms': 'BIGINT', 'num_turns': 'INTEGER',
      'total_cost_usd': 'DOUBLE', 'cost_kind': 'VARCHAR', 'cost_status': 'VARCHAR',
      'usage': 'STRUCT(input_tokens BIGINT, output_tokens BIGINT, cache_read_input_tokens BIGINT, '
        'cache_creation_input_tokens BIGINT)',
      'outcome': 'VARCHAR', 'reason': 'VARCHAR', 'fallback': 'BOOLEAN', 'message_chars': 'BIGINT',
      'attachments': 'INTEGER', 'attempt_id': 'VARCHAR', 'execution_config_id': 'VARCHAR',
      'destination_id': 'VARCHAR', 'execution': 'JSON', 'queue_ms': 'BIGINT', 'slot_wait_ms': 'BIGINT',
      'concurrency': 'INTEGER'
    })
)

select
  trace_id,
  try_cast(ts as timestamptz) as event_at,
  cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) as event_date,
  v as schema_version,
  entry,
  role,
  round,
  task_id,
  attempt_id,
  execution_config_id,
  destination_id,
  execution,
  job_id,
  provider,
  account,
  model,
  session_id,
  resumed,
  duration_ms,
  wall_ms,
  num_turns,
  total_cost_usd as cost_usd,
  -- reported / billed_estimate / subscription_equivalent, and why a cost is null (lib/tracing/turn_cost.py)
  cost_kind,
  cost_status,
  usage.input_tokens as reported_input_tokens,
  case
    when provider = 'codex' or provider in ('local', 'deepseek') then
      case when usage.input_tokens >= usage.cache_read_input_tokens
           then usage.input_tokens - usage.cache_read_input_tokens end
    else usage.input_tokens
  end as input_tokens,
  usage.output_tokens as output_tokens,
  usage.cache_read_input_tokens as cache_read_tokens,
  usage.cache_creation_input_tokens as cache_creation_tokens,
  outcome,
  reason,
  coalesce(fallback, false) as is_fallback,
  message_chars,
  coalesce(attachments, 0) as attachments,
  -- The chat bridge's scheduling (null for dev jobs and older events): wait before the turn started, the
  -- part of it spent waiting for a free slot, turns running at its start (itself included).
  queue_ms,
  slot_wait_ms,
  concurrency
from raw
-- Rows without a parsable time, provider or outcome are dropped: turns/ is agent-writable, and one bad
-- line must not stop the marts from building.
where type = 'turn' and provider is not null and outcome is not null
  and try_cast(ts as timestamptz) is not null
  and cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) is not null
