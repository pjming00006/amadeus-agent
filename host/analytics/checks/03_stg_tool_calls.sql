-- Checks on staging.stg_tool_calls, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.
-- Raw-value checks warn instead of failing: a new outcome or entry in the JSONL (a newer schema) must not
-- stop the marts from building. Key checks fail the build.

select 'stg_tool_calls.event_date.not_null' as check_name, 'error' as severity, count(*) as failures
from staging.stg_tool_calls where event_date is null
union all
select 'stg_tool_calls.tool_name.not_null', 'error', count(*)
from staging.stg_tool_calls where tool_name is null
union all
select 'stg_tool_calls.kind.accepted_values', 'warn', count(*) from (
  select distinct kind from staging.stg_tool_calls where kind not in (
    'shell', 'file', 'mcp', 'web', 'agent', 'other'
  )
)
union all
select 'stg_tool_calls.outcome.not_null', 'error', count(*)
from staging.stg_tool_calls where outcome is null
union all
select 'stg_tool_calls.outcome.accepted_values', 'warn', count(*) from (
  select distinct outcome from staging.stg_tool_calls where outcome not in (
    'ok', 'error', 'denied', 'unfinished'
  )
)
union all
select 'stg_tool_calls.reason.accepted_values', 'warn', count(*) from (
  select distinct reason from staging.stg_tool_calls where reason not in (
    'interrupted', 'classifier', 'permission', 'blocked', 'unfinished', 'declined'
  )
)
union all
select 'stg_tool_calls.memory_op.accepted_values', 'warn', count(*) from (
  select distinct memory_op from staging.stg_tool_calls where memory_op not in (
    'read', 'write'
  )
)
