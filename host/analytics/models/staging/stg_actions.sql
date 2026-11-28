-- One row per action event: the root tools' (actions/, root-written: the agent can't forge them) and
-- tg-send's (turns/, agent-writable). `writer` comes from the directory, never from the event, and
-- turns/ contributes only tg-send's own actions: a line there claiming to be an email.send or
-- writer "root" is dropped. Rows without a parsable time, action or outcome are dropped too
-- (turns/ is agent-writable: one bad line must not stop the marts from building).
-- meta stays JSON; the few keys the marts use get columns.
{% set cols = trace_base_columns() -%}
{%- do cols.update({'writer': 'VARCHAR', 'tool': 'VARCHAR', 'action': 'VARCHAR', 'outcome': 'VARCHAR',
                    'reason': 'VARCHAR', 'meta': 'JSON'}) %}

with raw as (
  select * replace ('root' as writer) from {{ read_traces('actions', cols) }}
  union all by name
  select * replace ('agent' as writer)
  from {{ read_traces('turns', cols) }}
  where tool = 'tg-send' and starts_with(action, 'tg.')
)

select
  trace_id,
  {{ event_at() }} as event_at,
  {{ event_date() }} as event_date,
  v as schema_version,
  writer,
  tool,
  action,
  split_part(action, '.', 1) as action_family,
  outcome,
  reason,
  meta ->> 'via' as via,
  try_cast(meta ->> 'recipients' as integer) as recipients,
  try_cast(meta ->> 'external' as integer) as external_recipients,
  meta
from raw
where type = 'action' and action is not null and outcome is not null
  and {{ event_date() }} is not null and {{ event_at() }} is not null
