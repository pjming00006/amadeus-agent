# Trace analytics golden data

Each folder is a trace base (`turns/`, `actions/`, `tools/`, `models/` JSONL) built by
`tests/test_trace_analytics.py`. `<name>.expected.json` holds what the build must produce from it:
every staging and mart table (columns with types, rows sorted), each data check's status and failing
row count, and the warning count.

- `core`, `workload`, `turn_start`, `recall_memory`: the fixtures of the older tests in
  `tests/test_trace_analytics.py`, including the forged and cut lines `write_fixture` adds.
- `ci`: CI runs at fixed times. "Recent" runs are in 2099 and old ones in October 2026, so
  `mart_ci_tests`' rolling 7- and 30-day windows give the same rows on any day.
- `tokyo`: one turn with the owner time zone set to `Asia/Tokyo`.

The expected files were captured once from the dbt build (dbt-core 1.11.17, dbt-duckdb 1.11.1,
duckdb 2.0.1) on main at 33b1bdd, before the models became plain DuckDB SQL. Timestamps are UTC.

When a model change is meant to change its output, regenerate them with the current build and
review the diff: `RA_UPDATE_GOLDEN=1 make test T="tests/test_trace_analytics.py"`.
