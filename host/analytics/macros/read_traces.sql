{#
  The trace events of one directory (turns | actions | tools | models) as a relation with exactly `columns`
  (an ordered dict: name -> DuckDB type). Explicit columns, so a key no event has yet is just NULL and
  a new key the models don't know is ignored; union_by_name across the daily files; malformed lines
  (e.g. one cut short by a full disk) are skipped. A directory with no *.jsonl yet (tools/ before
  the first tool call, or a host without it) is an empty relation of the same shape, not an error.
#}
{% macro read_traces(kind, columns) %}
  {%- set pattern = var('traces_dir') ~ '/' ~ kind ~ '/*.jsonl' -%}
  {%- set files = 0 -%}
  {%- if execute -%}
    {%- set files = run_query("select count(*) from glob(" ~ dbt.string_literal(pattern) ~ ")").columns[0].values()[0] -%}
  {%- endif -%}
  {%- if files > 0 %}
  read_json(
    {{ dbt.string_literal(pattern) }},
    format = 'newline_delimited',
    union_by_name = true,
    ignore_errors = true,
    columns = {
      {%- for name, type in columns.items() %}
      '{{ name }}': '{{ type }}'{{ "," if not loop.last }}
      {%- endfor %}
    }
  )
  {%- else %}
  (select
    {%- for name, type in columns.items() %}
    cast(null as {{ type }}) as {{ name }}{{ "," if not loop.last }}
    {%- endfor %}
  where false)
  {%- endif %}
{% endmacro %}

{# Columns shared by every event (schema v1, docs/ARCHITECTURE.md "Tracing"). #}
{% macro trace_base_columns() %}
  {{ return({'v': 'INTEGER', 'ts': 'VARCHAR', 'trace_id': 'VARCHAR', 'type': 'VARCHAR'}) }}
{% endmacro %}

{# ts is local America/Los_Angeles time with its offset: the instant, and the local day (= the file's date). #}
{% macro event_at(col='ts') %}try_cast({{ col }} as timestamptz){% endmacro %}
{% macro event_date(col='ts') %}try_cast(left({{ col }}, 10) as date){% endmacro %}

{# a / b as a double, NULL when there is nothing to divide by. #}
{% macro safe_ratio(a, b) %}case when coalesce({{ b }}, 0) = 0 then null else ({{ a }})::double / ({{ b }}) end{% endmacro %}
