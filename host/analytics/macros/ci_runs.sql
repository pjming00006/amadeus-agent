{#
  ci.run actions (lib/devjobs/ci_results.py) as mart_ci_runs and fct_ci_tests read them: straight from turns/,
  where the agent writes them, with the row checks stg_actions applies. Their meta holds every test id and
  duration (~0.5 MB per run), so it is typed in the JSON reader, which parses a bounded buffer at a time:
  JSON functions or casts on a JSON column parse a whole 2048-row vector of these documents at once and ran
  out of the 256 MB DuckDB limit. A field of another type reads as NULL (as try_cast did); the line stays.
#}
{% macro ci_run_where() -%}
  type = 'action' and action = 'ci.run' and outcome is not null
    and {{ event_date() }} is not null and {{ event_at() }} is not null
{%- endmacro %}

{# The test lists of each ci.run event, keyed by (trace_id, recorded_at): unique per event. #}
{% macro ci_run_test_lists() -%}
  {%- set cols = trace_base_columns() -%}
  {%- do cols.update({'action': 'VARCHAR', 'outcome': 'VARCHAR', 'meta':
    'STRUCT(tests STRUCT(passed_tests VARCHAR[], failed VARCHAR[], errors VARCHAR[], durations MAP(VARCHAR, DOUBLE)))'}) -%}
  select trace_id, {{ event_at() }} as recorded_at,
    meta.tests.passed_tests,
    meta.tests.failed as failed_tests,
    meta.tests.errors as errored_tests,
    meta.tests.durations as test_durations
  from {{ read_traces('turns', cols) }}
  where {{ ci_run_where() }}
{%- endmacro %}
