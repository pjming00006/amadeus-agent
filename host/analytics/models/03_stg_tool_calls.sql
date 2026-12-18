-- One row per tool call (tools/; Claude hooks, Codex exec --json): outcome ok | error | denied (never
-- ran: reason classifier | permission | blocked) | unfinished (no result ever came). Empty while tools/ has
-- no files. trace_id is NULL for Remote Control sessions and SSM shells: they count in the daily
-- tool numbers but belong to no trace. memory_files / memory_op: the shared agent-memory file names a call
-- touched ("*" the whole folder, "other" anything else in it) and read | write; NULL for other calls.
-- Columns:
--   memory_op: read | write when the call touched a shared agent-memory file (memory_files lists the names), else
--     NULL.
create or replace table staging.stg_tool_calls as

with raw as (
  select * from read_json(getvariable('tools_files'), format = 'newline_delimited', union_by_name = true,
    ignore_errors = true, columns = {
      'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'provider': 'VARCHAR',
      'session_id': 'VARCHAR', 'tool_use_id': 'VARCHAR', 'tool_name': 'VARCHAR', 'kind': 'VARCHAR',
      'duration_ms': 'BIGINT', 'outcome': 'VARCHAR', 'reason': 'VARCHAR', 'attempt_id': 'VARCHAR',
      'input_chars': 'BIGINT', 'response_chars': 'BIGINT', 'meta': 'JSON'
    })
)

select
  trace_id,
  attempt_id,
  try_cast(ts as timestamptz) as event_at,
  cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) as event_date,
  v as schema_version,
  provider,
  session_id,
  tool_use_id,
  coalesce(tool_name, '(other)') as tool_name,
  coalesce(kind, 'other') as kind,
  duration_ms,
  outcome,
  reason,
  input_chars,
  response_chars,
  meta ->> 'program' as program,
  meta ->> 'mcp_server' as mcp_server,
  case when json_type(meta -> 'memory_files') = 'ARRAY'
    then list_filter(from_json(meta -> 'memory_files', '["VARCHAR"]'),
                     lambda f: regexp_full_match(f, '[A-Za-z0-9._-]+\.md|\*|other'))
  end as memory_files,
  case when meta ->> 'memory_op' in ('read', 'write') then meta ->> 'memory_op' end as memory_op
from raw
-- Rows without a parsable time or outcome are dropped (tools/ is agent-writable).
where type = 'tool' and outcome is not null
  and try_cast(ts as timestamptz) is not null
  and cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) is not null
