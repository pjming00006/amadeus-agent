-- Checks on staging.stg_turns, run after the build (lib/tracing/trace_analytics.py).
-- One row per check: any failures fail the build, or only warn where severity is 'warn'.
-- Raw-value checks warn instead of failing: a new outcome or entry in the JSONL (a newer schema) must not
-- stop the marts from building. Key checks fail the build.

select 'stg_turns.event_date.not_null' as check_name, 'error' as severity, count(*) as failures
from staging.stg_turns where event_date is null
union all
select 'stg_turns.entry.accepted_values', 'warn', count(*) from (
  select distinct entry from staging.stg_turns where entry not in (
    'telegram', 'scheduled', 'mail', 'peer_mail', 'jobfail', 'decision', 'prsub', 'dev_job', 'eval'
  )
)
union all
select 'stg_turns.role.accepted_values', 'warn', count(*) from (
  select distinct role from staging.stg_turns where role not in (
    'dev', 'review', 'sync'
  )
)
union all
select 'stg_turns.provider.not_null', 'error', count(*)
from staging.stg_turns where provider is null
union all
select 'stg_turns.outcome.not_null', 'error', count(*)
from staging.stg_turns where outcome is null
union all
select 'stg_turns.outcome.accepted_values', 'warn', count(*) from (
  select distinct outcome from staging.stg_turns where outcome not in (
    'ok', 'error', 'limited', 'aborted'
  )
)
union all
select 'stg_turns.cost_kind.accepted_values', 'warn', count(*) from (
  select distinct cost_kind from staging.stg_turns where cost_kind not in (
    'reported', 'billed_estimate', 'subscription_equivalent'
  )
)
