-- One row per shared agent-memory file name seen in tool events (stg_tool_calls.memory_files: Claude's file
-- tools and shell calls of both providers): how often agents read and wrote it, in how many CLI sessions, and
-- the first and last local day. "*" is the whole folder (grep, ls, a glob), "other" a subfolder or odd name.
-- Per-day counts: unnest stg_tool_calls.memory_files grouped by event_date. tools/ is agent-writable.
create or replace table marts.mart_memory_files as
with touches as (
  select unnest(memory_files) as file, memory_op, session_id, event_date
  from staging.stg_tool_calls
  where memory_op is not null and memory_files is not null
)

select
  file,
  count_if(memory_op = 'read') as reads,
  count_if(memory_op = 'write') as writes,
  count(distinct session_id) as sessions,
  min(event_date) as first_date,
  max(event_date) as last_date
from touches
group by file
