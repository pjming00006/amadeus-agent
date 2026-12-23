-- One row per action event: the root tools' (actions/, root-written: the agent can't forge them) and
-- the agent's own (turns/, agent-writable). `writer` comes from the directory, never from the event, and turns/
-- contributes only actions whose family is on the agent action families list below: a line there claiming to be
-- an email.send (or any other root tool's family) or writer "root" counts nowhere. Rows without a parsable time,
-- action or outcome are dropped too (turns/ is agent-writable: one bad line must not stop the marts from building).
--
-- Agent action families (the part of `action` before the first dot): each is written by the agent user
-- (lib/tracing/tracing.py write_action, or `tracing.py action` from shell): tg-send, agent-tasks, the chat bridge,
-- the dev-job runner, PR sync and validate, the pre-push guard, site-ladder, ra-sandbox, memory backup, capability
-- reads, job routing (route.*), keep-awake holds (awake.*), host notices (owner_notice.*), transcript searches
-- (recall.*) and the open-loops board (loops.* from the `loops` command, board.context from the bridge). Families not on the list are dropped from turns/, including the root tools' own (email, mail, drive,
-- calendar, app, repo, turn, homeline, github, routes, idle): those count only from the root-owned actions/.
-- tests/test_trace_analytics.py checks the list against the code's write_action calls.
--
-- counts_as_request includes root actions, agent side effects (the agent request families below: tg-send's file,
-- agent-tasks' call, ra-sandbox), terminal job timing and scheduled refusals. The other agent families are the
-- bridge's and runners' housekeeping (their own new trace ids): counted on a trace that has a turn, tool call or
-- side effect, never a request of their own. Idle stop, GPU stop observation and memory backup don't count either.
-- meta stays JSON; the few keys the marts use get columns. A meta over 64 KiB (a ci.run's test lists: mart_ci_runs
-- reads those from the files itself) becomes NULL, checked by byte length without parsing: every JSON
-- function on it would parse whole 2048-row vectors of such documents at once and run out of memory.
create or replace table staging.stg_actions as

with raw_all as (
  select * replace ('root' as writer)
  from read_json(getvariable('actions_files'), format = 'newline_delimited', union_by_name = true,
    ignore_errors = true, columns = {
      'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'writer': 'VARCHAR',
      'tool': 'VARCHAR', 'action': 'VARCHAR', 'outcome': 'VARCHAR', 'reason': 'VARCHAR', 'meta': 'JSON'
    })
  union all by name
  select * replace ('agent' as writer)
  from read_json(getvariable('turns_files'), format = 'newline_delimited', union_by_name = true,
    ignore_errors = true, columns = {
      'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR', 'writer': 'VARCHAR',
      'tool': 'VARCHAR', 'action': 'VARCHAR', 'outcome': 'VARCHAR', 'reason': 'VARCHAR', 'meta': 'JSON'
    })
  where split_part(action, '.', 1) in (  -- agent action families
    'tg', 'tasks', 'chats', 'devchat', 'mailchat', 'peer', 'overview', 'group_card', 'chat', 'bridge', 'elsewhere',
    'decision', 'dev_job', 'pr_validate', 'pr_sync', 'ci', 'git', 'site_ladder', 'sandbox', 'memory_backup', 'route',
    'capabilities', 'mcp', 'vault', 'awake', 'owner_notice', 'recall', 'loops', 'board', 'pr_sub', 'pr_override'
  )
), raw as (
  select * replace (case when strlen(meta::varchar) <= 65536 then meta end as meta) from raw_all
)

select
  trace_id,
  try_cast(ts as timestamptz) as event_at,
  cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) as event_date,
  v as schema_version,
  writer,
  tool,
  action,
  split_part(action, '.', 1) as action_family,
  writer = 'agent' and action = 'bridge.scheduled' and outcome = 'refused' as is_scheduled_refusal,
  (writer = 'root' and action not in ('power.idle_stop', 'gpu.refresh', 'github.validate-result'))
    or action = 'dev_job.timing' or is_scheduled_refusal
    or split_part(action, '.', 1) in ('tg', 'tasks', 'sandbox')  -- agent request families
    as counts_as_request,
  outcome,
  reason,
  meta ->> 'via' as via,
  try_cast(meta ->> 'recipients' as integer) as recipients,
  try_cast(meta ->> 'external' as integer) as external_recipients,
  meta
from raw
where type = 'action' and action is not null and outcome is not null
  and try_cast(ts as timestamptz) is not null
  and cast(timezone(getvariable('owner_timezone'), try_cast(ts as timestamptz)) as date) is not null
