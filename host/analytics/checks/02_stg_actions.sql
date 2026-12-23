-- Checks on staging.stg_actions, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.
-- Raw-value checks warn instead of failing: a new outcome or entry in the JSONL (a newer schema) must not
-- stop the marts from building. Key checks fail the build.

select 'stg_actions.event_date.not_null' as check_name, 'error' as severity, count(*) as failures
from staging.stg_actions where event_date is null
union all
select 'stg_actions.action.not_null', 'error', count(*)
from staging.stg_actions where action is null
union all
select 'stg_actions.action_family.accepted_values', 'warn', count(*) from (
  select distinct action_family from staging.stg_actions where action_family not in (
    'email', 'mail', 'drive', 'calendar', 'app', 'repo', 'turn', 'homeline', 'github', 'tg', 'tasks', 'chats',
    'devchat', 'mailchat', 'peer', 'overview', 'group_card', 'chat', 'bridge', 'elsewhere', 'decision', 'dev_job',
    'pr_validate', 'pr_sync', 'git', 'site_ladder', 'browser', 'laptop_browser', 'gpu', 'gateway', 'power',
    'sandbox', 'memory_backup', 'recall', 'pr_sub', 'pr_override'
  )
)
union all
select 'stg_actions.counts_as_request.not_null', 'error', count(*)
from staging.stg_actions where counts_as_request is null
union all
select 'stg_actions.writer.accepted_values', 'warn', count(*) from (
  select distinct writer from staging.stg_actions where writer not in (
    'root', 'agent'
  )
)
union all
select 'stg_actions.outcome.not_null', 'error', count(*)
from staging.stg_actions where outcome is null
union all
select 'stg_actions.outcome.accepted_values', 'warn', count(*) from (
  select distinct outcome from staging.stg_actions where outcome not in (
    'ok', 'pending_approval', 'refused', 'error', 'failed', 'noop', 'skipped'
  )
)
