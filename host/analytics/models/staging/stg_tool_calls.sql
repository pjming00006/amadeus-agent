-- One row per tool call (tools/; Claude hooks, Codex exec --json): outcome ok | error | denied (never
-- ran: reason classifier | permission | blocked) | unfinished (no result ever came). Empty while tools/ has
-- no files. trace_id is NULL for Remote Control sessions and SSM shells: they count in the daily
-- tool numbers but belong to no trace.
{% set cols = trace_base_columns() -%}
{%- do cols.update({'provider': 'VARCHAR', 'session_id': 'VARCHAR', 'tool_use_id': 'VARCHAR',
                    'tool_name': 'VARCHAR', 'kind': 'VARCHAR', 'duration_ms': 'BIGINT', 'outcome': 'VARCHAR',
                    'reason': 'VARCHAR', 'attempt_id': 'VARCHAR', 'input_chars': 'BIGINT', 'response_chars': 'BIGINT', 'meta': 'JSON'}) %}

with raw as (
  select * from {{ read_traces('tools', cols) }}
)

select
  trace_id,
  attempt_id,
  {{ event_at() }} as event_at,
  {{ event_date() }} as event_date,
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
  meta ->> 'mcp_server' as mcp_server
from raw
-- Rows without a parsable time or outcome are dropped (tools/ is agent-writable).
where type = 'tool' and outcome is not null
  and {{ event_date() }} is not null and {{ event_at() }} is not null
