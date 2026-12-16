{#
  Action families (the part of `action` before the first dot) that stg_actions takes from turns/, the
  agent-writable directory. Each is written by the agent user (lib/tracing/tracing.py write_action, or
  `tracing.py action` from shell): tg-send, agent-tasks, the chat bridge, the dev-job runner, PR sync and
  validate, the pre-push guard, site-ladder, ra-sandbox, memory backup, capability reads, job routing (route.*),
  keep-awake holds (awake.*), host notices (owner_notice.*) and transcript searches (recall.*). Families omitted here are dropped from turns/,
  including the root tools' own
  (email, mail, drive, calendar, app, repo, turn, homeline, github, routes, idle): those count only from the root-owned
  actions/. tests/test_trace_analytics.py checks this list against the code's write_action calls.
#}
{% macro agent_action_families() %}
  {{ return(['tg', 'tasks', 'chats', 'devchat', 'mailchat', 'peer', 'overview', 'group_card', 'chat', 'bridge', 'elsewhere', 'decision',
             'dev_job', 'pr_validate', 'pr_sync', 'ci', 'git', 'site_ladder', 'sandbox', 'memory_backup', 'route', 'capabilities',
             'mcp', 'vault', 'awake', 'owner_notice', 'recall']) }}
{% endmacro %}

{#
  The agent families whose actions are a request's own side effect (tg-send's file, agent-tasks' call), so
  their trace counts as a request in fct_traces even without a turn, like a root action's. The rest are the
  bridge's and runners' housekeeping (their own new trace ids): counted on a trace that has a turn, tool call
  or side effect, never a request of their own.
#}
{% macro agent_request_families() %}
  {{ return(['tg', 'tasks', 'sandbox']) }}
{% endmacro %}
