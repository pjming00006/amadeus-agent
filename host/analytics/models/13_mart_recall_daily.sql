-- One row per day in the owner's time zone with a `recall` run (host/bin/recall: the agent searching the
-- 90-day transcript store), to judge whether 90 days of transcripts is enough. Counts come from the agent's own
-- recall.search / recall.day / recall.show action events in turns/ (agent-writable, so forgeable: see docs/architecture/tracing.md).
--   searches, days, shows: runs that printed a result; zero_hit_searches: searches with no hit
--   hits_d*: every hit of the day's searches by its age in days (not only the ones shown)
--   max_oldest_hit_days: the oldest hit any search reached; result_chars: printed characters of all runs
--   failed: runs refused (bad arguments) or failed (store missing or unreadable)
create or replace table marts.mart_recall_daily as
with recall as (
  select event_date, action, outcome, meta
  from staging.stg_actions
  where writer = 'agent' and action_family = 'recall'
),

done as (
  select *, action = 'recall.search' and outcome = 'ok' as is_search
  from recall
)

select
  event_date as metric_date,
  count_if(is_search) as searches,
  count_if(action = 'recall.day' and outcome = 'ok') as days,
  count_if(action = 'recall.show' and outcome = 'ok') as shows,
  count_if(is_search and try_cast(meta ->> 'hits' as bigint) = 0) as zero_hit_searches,
  coalesce(sum(try_cast(meta ->> 'd0_7' as bigint)) filter (where is_search), 0) as hits_d0_7,
  coalesce(sum(try_cast(meta ->> 'd8_30' as bigint)) filter (where is_search), 0) as hits_d8_30,
  coalesce(sum(try_cast(meta ->> 'd31_60' as bigint)) filter (where is_search), 0) as hits_d31_60,
  coalesce(sum(try_cast(meta ->> 'd61_90' as bigint)) filter (where is_search), 0) as hits_d61_90,
  max(try_cast(meta ->> 'oldest_hit_days' as bigint)) filter (where is_search) as max_oldest_hit_days,
  coalesce(sum(try_cast(meta ->> 'result_chars' as bigint)) filter (where outcome = 'ok'), 0) as result_chars,
  count_if(outcome <> 'ok') as failed
from done
group by event_date
