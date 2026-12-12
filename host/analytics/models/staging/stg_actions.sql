-- One row per action event: the root tools' (actions/, root-written: the agent can't forge them) and
-- the agent's own (turns/, agent-writable: tg-send, agent-tasks, the chat bridge, the dev-job runner, PR
-- sync/validate, the pre-push guard). `writer` comes from the directory, never from the event, and turns/
-- contributes only actions whose family is on agent_action_families() (macros/action_families.sql): a
-- line there claiming to be an email.send (or any other root tool's family) or writer "root" counts
-- nowhere. Rows without a parsable time, action or outcome are dropped too (turns/ is agent-writable:
-- one bad line must not stop the marts from building).
-- counts_as_request includes root actions, agent side effects (tg-send, agent-tasks, ra-sandbox), terminal
-- job timing and scheduled refusals. Bridge and runner housekeeping alone does not count as a request, nor do
-- idle stop, GPU stop observation and memory backup.
-- meta stays JSON; the few keys the marts use get columns. A meta over 64 KiB (a ci.run's test lists: mart_ci_runs
-- reads those from the files itself) becomes NULL, checked by byte length without parsing: every JSON
-- function on it would parse whole 2048-row vectors of such documents at once and run out of memory.
{% set cols = trace_base_columns() -%}
{%- do cols.update({'writer': 'VARCHAR', 'tool': 'VARCHAR', 'action': 'VARCHAR', 'outcome': 'VARCHAR',
                    'reason': 'VARCHAR', 'meta': 'JSON'}) %}

with raw_all as (
  select * replace ('root' as writer) from {{ read_traces('actions', cols) }}
  union all by name
  select * replace ('agent' as writer)
  from {{ read_traces('turns', cols) }}
  where split_part(action, '.', 1) in (
    {%- for f in agent_action_families() %}'{{ f }}'{{ ", " if not loop.last }}{% endfor -%}
  )
), raw as (
  select * replace (case when strlen(meta::varchar) <= 65536 then meta end as meta) from raw_all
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
  writer = 'agent' and action = 'bridge.scheduled' and outcome = 'refused' as is_scheduled_refusal,
  (writer = 'root' and action not in ('power.idle_stop', 'gpu.refresh', 'github.validate-result')) or action = 'dev_job.timing' or is_scheduled_refusal or split_part(action, '.', 1) in (
    {%- for f in agent_request_families() %}'{{ f }}'{{ ", " if not loop.last }}{% endfor -%}
  ) as counts_as_request,
  outcome,
  reason,
  meta ->> 'via' as via,
  try_cast(meta ->> 'recipients' as integer) as recipients,
  try_cast(meta ->> 'external' as integer) as external_recipients,
  meta
from raw
where type = 'action' and action is not null and outcome is not null
  and {{ event_date() }} is not null and {{ event_at() }} is not null
