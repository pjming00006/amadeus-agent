-- One row per action event: the root tools' (actions/, writer root, the agent can't forge them) and
-- tg-send's (turns/, writer agent). meta stays JSON; the few keys the marts use get columns.
{% set cols = trace_base_columns() -%}
{%- do cols.update({'writer': 'VARCHAR', 'tool': 'VARCHAR', 'action': 'VARCHAR', 'outcome': 'VARCHAR',
                    'reason': 'VARCHAR', 'meta': 'JSON'}) %}

with raw as (
  select * from {{ read_traces('actions', cols) }}
  union all by name
  select * from {{ read_traces('turns', cols) }}
)

select
  trace_id,
  {{ event_at() }} as event_at,
  {{ event_date() }} as event_date,
  v as schema_version,
  coalesce(writer, 'root') as writer,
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
where type = 'action' and action is not null and {{ event_date() }} is not null
