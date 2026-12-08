#!/usr/bin/env python3
"""Trace analytics: DuckDB + dbt over the trace JSONL (docs/ARCHITECTURE.md "Tracing", "Analytics").

  trace_analytics.py install                  the pinned venv (analytics/requirements.txt), idempotent
  trace_analytics.py build                    dbt build: staging -> fct_traces -> mart_daily_agent_metrics
  trace_analytics.py report [--days 7]        build, then a short summary for Telegram (bold label -> value)
                    [--no-build] [--json] [--today YYYY-MM-DD]
  trace_analytics.py sql [--json] "select ..."   one read-only query against the warehouse (or read_json on
                                                 the raw files), printed as a table or JSON
  trace_analytics.py status                   install state and warehouse size

Runs as the agent user (agentctl traces ... switches to it). Starts on the system python3 (stdlib
only); report and sql re-run themselves on the venv's python, which has duckdb.

Paths: venv ~/.local/share/remote-agent/analytics/venv (RA_ANALYTICS_VENV), warehouse
/srv/agent/traces/warehouse/warehouse.duckdb with dbt's target/ and logs/ next to it (RA_TRACES
moves the whole base, like lib/tracing/tracing.py). The dbt project (analytics/) stays read-only.
Metadata only, like the traces: the models read no content because the events hold none.
"""

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(RA_ROOT / "lib"))
from tracing import tracing  # noqa: E402

PROJECT = RA_ROOT / "analytics"
REQUIREMENTS = PROJECT / "requirements.txt"
STAMP = ".ra-requirements.sha256"
TZ = "America/Los_Angeles"
SYSTEM_PYTHON = "/usr/bin/python3"
REEXEC = "RA_ANALYTICS_REEXEC"
MEMORY_LIMIT = "256MB"
NOT_INSTALLED = "trace analytics isn't installed: run `sudo agentctl traces install` (deploys do it too)"


def log(msg):
    print(f"[traces] {msg}", file=sys.stderr, flush=True)


# ---- paths ---------------------------------------------------------------------------------------

def traces_base():
    return pathlib.Path(os.environ.get("RA_TRACES") or "/srv/agent/traces")


def warehouse_dir():
    return traces_base() / "warehouse"


def warehouse():
    return warehouse_dir() / "warehouse.duckdb"


def venv_dir():
    default = pathlib.Path.home() / ".local/share/remote-agent/analytics/venv"
    return pathlib.Path(os.environ.get("RA_ANALYTICS_VENV") or default)


def requirements_hash(path=REQUIREMENTS):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def venv_python_version(venv):
    """"3.12" for the interpreter venv/bin/python really runs now (it links to the system python3),
    else None. The venv lives on the data volume: a rebuilt instance with another python3 minor
    version leaves it pointing at an interpreter its site-packages don't fit."""
    real = pathlib.Path(os.path.realpath(pathlib.Path(venv) / "bin/python"))
    m = re.fullmatch(r"python(\d+\.\d+)", real.name)
    return m.group(1) if m and real.is_file() else None


def stamp_text(venv):
    return f"{requirements_hash()} python{venv_python_version(venv)}"


def installed(venv=None):
    """True when the venv was built from the current requirements.txt (and finished) for the python
    it runs on today."""
    venv = pathlib.Path(venv or venv_dir())
    try:
        ver = venv_python_version(venv)
        return bool(ver) and ((venv / STAMP).read_text().strip() == stamp_text(venv)
                              and (venv / "bin/dbt").exists()
                              and (venv / f"lib/python{ver}/site-packages").is_dir())
    except OSError:
        return False


@contextlib.contextmanager
def locked(path, shared=False):
    """flock on path (created if missing): one dbt build at a time, reads wait for a running build."""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---- install -------------------------------------------------------------------------------------

def install(venv=None, python=None, run=subprocess.run):
    """Build the venv from the hash-locked requirements if it isn't current. Returns True if it is
    (now). A failed build leaves no venv behind, so the next install starts clean."""
    venv = pathlib.Path(venv or venv_dir())
    if installed(venv):
        return True
    python = python or (SYSTEM_PYTHON if os.path.exists(SYSTEM_PYTHON) else sys.executable)
    with locked(venv.parent / ".install.lock"):
        if installed(venv):
            return True
        log(f"installing dbt-duckdb into {venv} (pinned, ~200 MB)")
        shutil.rmtree(venv, ignore_errors=True)
        try:
            # A venv path is baked into its scripts: build in place, never move it.
            run([python, "-m", "venv", str(venv)], check=True)
            run([str(venv / "bin/pip"), "install", "--quiet", "--disable-pip-version-check", "--no-cache-dir",
                 "--require-hashes", "--no-deps", "--only-binary=:all:", "-r", str(REQUIREMENTS)], check=True)
        except (OSError, subprocess.CalledProcessError) as e:
            shutil.rmtree(venv, ignore_errors=True)
            log(f"install failed: {e}")
            return False
        (venv / STAMP).write_text(stamp_text(venv) + "\n")
    return True


# ---- dbt -----------------------------------------------------------------------------------------

def dbt_env(environ=None):
    """A small, fixed environment for dbt: our paths, no telemetry, no version check over the network,
    a capped log file."""
    environ = os.environ if environ is None else environ
    wd = warehouse_dir()
    env = {k: environ[k] for k in ("HOME", "LANG", "LC_ALL", "TZ") if k in environ}
    env.update({
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "RA_TRACES": str(traces_base()),
        "RA_WAREHOUSE": str(warehouse()),
        "RA_DUCKDB_MEMORY": environ.get("RA_DUCKDB_MEMORY") or MEMORY_LIMIT,
        "DBT_PROFILES_DIR": str(PROJECT),
        "DBT_TARGET_PATH": str(wd / "dbt/target"),
        "DBT_LOG_PATH": str(wd / "dbt/logs"),
        "DBT_LOG_FILE_MAX_BYTES": "1000000",
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        "DBT_VERSION_CHECK": "false",
        "DBT_USE_COLORS": "false",
        "DBT_PRINTER_WIDTH": "100",
    })
    return env


def build(venv=None, *, select=None):
    """dbt build (models + tests). Returns (ok, warnings, output tail)."""
    venv = pathlib.Path(venv or venv_dir())
    if not installed(venv):
        return False, 0, NOT_INSTALLED
    warehouse_dir().mkdir(parents=True, exist_ok=True)
    cmd = [str(venv / "bin/dbt"), "build", "--project-dir", str(PROJECT)]
    if select:
        cmd += ["--select", select]
    with locked(warehouse_dir() / ".lock"):
        p = subprocess.run(cmd, env=dbt_env(), capture_output=True, text=True, preexec_fn=lambda: os.nice(10))
    out = (p.stdout or "") + (p.stderr or "")
    m = re.search(r"\bWARN=(\d+)", out)
    tail = "\n".join(out.strip().splitlines()[-25:])
    return p.returncode == 0, int(m.group(1)) if m else 0, tail


# ---- metrics (needs duckdb: the venv's python) ---------------------------------------------------

def today_local():
    try:
        import zoneinfo
        return datetime.datetime.now(zoneinfo.ZoneInfo(TZ)).date()
    except Exception:  # noqa: BLE001
        return datetime.date.today()


def connect():
    import duckdb
    con = duckdb.connect(str(warehouse()), read_only=True, config={
        "memory_limit": os.environ.get("RA_DUCKDB_MEMORY") or MEMORY_LIMIT, "threads": 1,
        "autoinstall_known_extensions": False, "autoload_known_extensions": False})
    return con


def _rows(con, sql, params):
    cur = con.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


SUMS = ("traces", "telegram_traces", "scheduled_traces", "dev_job_traces", "turns", "cost_usd",
        "turns_without_cost", "usage_records_expected", "input_records_measured", "output_records_measured",
        "cache_read_records_measured", "cache_write_records_measured",
        "ok_turns", "error_turns", "limited_turns", "aborted_turns", "fallback_turns", "tool_calls",
        "tool_errors", "tool_denied", "tool_unfinished", "actions", "actions_refused", "actions_failed", "emails_sent", "emails_sent_direct",
        "emails_needing_approval", "files_sent")
TOKEN_SUMS = ("processed_input_tokens", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def ratio(a, b):
    return a / b if b else None


def metrics(days=7, today=None, con=None):
    """The window's numbers: sums from the daily mart, rates re-divided from them, percentiles and
    top lists from the staging models (percentiles don't add up across days)."""
    today = today or today_local()
    start = today - datetime.timedelta(days=days - 1)
    con = con or connect()
    p = [start, today]
    mart = "marts.mart_daily_agent_metrics where metric_date between ? and ?"
    totals = [f"coalesce(sum({c}), 0) as {c}" for c in SUMS] + [f"sum({c}) as {c}" for c in TOKEN_SUMS]
    sums = _rows(con, "select " + ", ".join(totals) + f" from {mart}", p)[0]
    m = {"days": days, "start": start.isoformat(), "end": today.isoformat()}
    m.update(sums)
    lat = _rows(con, """select quantile_cont(wall_ms, 0.5) as p50, quantile_cont(wall_ms, 0.95) as p95,
        quantile_cont(wall_ms, 0.5) filter (where entry = 'telegram') as tg_p50,
        quantile_cont(wall_ms, 0.95) filter (where entry = 'telegram') as tg_p95
        from staging.stg_turns where event_date between ? and ?""", p)[0]
    m.update({"latency_p50_ms": lat["p50"], "latency_p95_ms": lat["p95"],
              "telegram_latency_p50_ms": lat["tg_p50"], "telegram_latency_p95_ms": lat["tg_p95"]})
    m["workloads"] = _rows(con, """
        select workload, count(*) as runs,
            count(*) filter (where run_completed) as completed,
            count(run_completed) as known_outcomes, count(*) - count(run_completed) as unknown_outcomes,
            avg(run_completed::int) as completion_rate,
            count_if(used_fallback) as fallback_runs,
            count_if(fallback_kind = 'automatic') as automatic_fallback_runs,
            count_if(fallback_kind = 'manual') as manual_continuations,
            count_if(fallback_kind = 'unlinked') as unlinked_fallback_runs,
            count_if(actions_refused > 0 or tool_denied > 0 or model_refusals > 0) as runs_with_refusals,
            count_if(missing_gateway_trace) as runs_missing_gateway,
            count_if(input_covered) as input_runs, count_if(output_covered) as output_runs,
            count_if(timed_turns = turn_count and turn_count > 0) as timed_runs,
            count(coalesce(job_queue_ms, bridge_queue_ms)) as queued_runs,
            count(job_execution_ms) as jobs_with_execution_time,
            quantile_cont(processed_input_tokens, 0.5) filter (where input_covered) as input_p50,
            quantile_cont(processed_input_tokens, 0.95) filter (where input_covered) as input_p95,
            quantile_cont(output_tokens, 0.5) filter (where output_covered) as output_p50,
            quantile_cont(output_tokens, 0.95) filter (where output_covered) as output_p95,
            quantile_cont(duration_ms, 0.5) filter (where timed_turns = turn_count) as turn_wall_p50_ms,
            quantile_cont(duration_ms, 0.95) filter (where timed_turns = turn_count) as turn_wall_p95_ms,
            quantile_cont(coalesce(job_queue_ms, bridge_queue_ms), 0.5) as queue_p50_ms,
            quantile_cont(coalesce(job_queue_ms, bridge_queue_ms), 0.95) as queue_p95_ms,
            quantile_cont(job_execution_ms, 0.5) as job_execution_p50_ms,
            quantile_cont(job_execution_ms, 0.95) as job_execution_p95_ms
        from marts.fct_traces
        where trace_date between ? and ? and workload <> 'other'
        group by workload order by workload
        """, p)
    m["gateway"] = _rows(con, """
        select count(*) as calls, count(*) filter (where f.trace_id is null) as unmatched_calls,
            count(*) filter (where m.outcome = 'refused') as refusals,
            count(*) filter (where m.outcome = 'error') as errors,
            count(m.latency_ms) as timed_calls, count(m.cost_usd) as priced_calls, sum(m.cost_usd) as priced_cost_usd
        from staging.stg_model_calls m
        left join marts.fct_traces f using (trace_id)
        where m.event_date between ? and ?
        """, p)[0]
    m["error_rate"] = ratio(m["error_turns"], m["turns"])
    m["usage_limit_rate"] = ratio(m["limited_turns"], m["turns"])
    m["fallback_rate"] = ratio(m["fallback_turns"], m["turns"])
    m["tool_failure_rate"] = ratio(m["tool_errors"], m["tool_calls"])
    m["email_approval_share"] = ratio(m["emails_needing_approval"],
                                      m["emails_needing_approval"] + m["emails_sent_direct"])
    m["top_tools"] = [[r["tool_name"], int(r["n"]), int(r["errors"])] for r in _rows(con, """
        select tool_name, count(*) as n, count_if(outcome = 'error') as errors from staging.stg_tool_calls
        where event_date between ? and ? group by tool_name order by n desc, tool_name limit 5""", p)]
    m["action_counts"] = [[r["action"], int(r["n"])] for r in _rows(con, """
        select action, count(*) as n from staging.stg_actions where event_date between ? and ?
        group by action order by n desc, action limit 10""", p)]  # the bridge's housekeeping adds many kinds
    top = _rows(con, f"select metric_date, cost_usd, traces from {mart} order by cost_usd desc, metric_date limit 1", p)
    m["costliest_day"] = ({"date": top[0]["metric_date"].isoformat(), "cost_usd": float(top[0]["cost_usd"]),
                           "traces": int(top[0]["traces"])} if top and top[0]["cost_usd"] else None)
    return m


# ---- report text (plain Python, no duckdb) -------------------------------------------------------

def pct(x):
    return "n/a" if x is None else f"{x * 100:.1f}%"


def tokens(n):
    if n is None:
        return "n/a"
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def secs(ms):
    if ms is None:
        return "n/a"
    s = ms / 1000
    return f"{s:.0f} s" if s < 90 else f"{s / 60:.1f} min"


def parts(pairs):
    """'a 3, b 2' for the non-zero pairs."""
    return ", ".join(f"{k} {v}" for k, v in pairs if v)


def format_report(m, warnings=0):
    """Markdown the Telegram bridge renders: one **label:** value line each, no tables."""
    head = f"**Agent traces, last {m['days']} days** ({m['start']} to {m['end']})"
    gateway = m.get("gateway", {})
    if not (m["turns"] or m["tool_calls"] or m["actions"] or gateway.get("calls")):
        return head + "\nNo trace events in this window."
    lines = [head]
    entries = parts([("Telegram", m["telegram_traces"]), ("scheduled", m["scheduled_traces"]),
                     ("dev jobs", m["dev_job_traces"]),
                     ("other", m["traces"] - m["telegram_traces"] - m["scheduled_traces"]
                      - m["dev_job_traces"])])
    lines.append(f"**Requests:** {m['traces']}" + (f" ({entries})" if entries else ""))
    outcomes = parts([("ok", m["ok_turns"]), ("error", m["error_turns"]), ("usage limit", m["limited_turns"]),
                      ("aborted", m["aborted_turns"])])
    lines.append(f"**Agent calls:** {m['turns']}" + (f" ({outcomes})" if outcomes else ""))
    cost = f"**Cost:** ${m['cost_usd']:.2f}"
    if m["turns_without_cost"]:
        cost += f" ({m['turns_without_cost']} calls report no cost, e.g. Codex)"
    lines.append(cost)
    lines.append(f"**Measured tokens:** {tokens(m['processed_input_tokens'])} in, {tokens(m['output_tokens'])} out, "
                 f"{tokens(m['cache_read_tokens'])} cache read, {tokens(m['cache_creation_tokens'])} cache write")
    expected = m["usage_records_expected"]
    lines.append(f"**Token coverage:** Input {m['input_records_measured']}/{expected}, "
                 f"output {m['output_records_measured']}/{expected} expected usage records")
    if gateway.get("calls"):
        lines.append(f"**Gateway calls:** {gateway['calls']}, {gateway['refusals']} refused, "
                     f"{gateway['errors']} failed, {gateway['unmatched_calls']} without a matching request")
    labels = {"telegram": "Telegram runs", "scheduled": "Scheduled runs", "dev_job": "Dev jobs"}
    for w in m.get("workloads", []):
        lines.append(f"**{labels[w['workload']]}:** {w['runs']} · "
                     f"{w['completed']}/{w['known_outcomes']} completed ({w['unknown_outcomes']} unknown) · "
                     f"p50/p95 wall ({w['timed_runs']}) "
                     f"{secs(w['turn_wall_p50_ms'])} / {secs(w['turn_wall_p95_ms'])} · "
                     f"in ({w['input_runs']}) {tokens(w['input_p50'])} / {tokens(w['input_p95'])}, "
                     f"out ({w['output_runs']}) {tokens(w['output_p50'])} / {tokens(w['output_p95'])}")
    if m["telegram_latency_p50_ms"] is not None:
        lines.append(f"**Telegram reply time:** p50 {secs(m['telegram_latency_p50_ms'])}, "
                     f"p95 {secs(m['telegram_latency_p95_ms'])}")
    if m["latency_p50_ms"] is not None:
        lines.append(f"**All agent calls:** p50 {secs(m['latency_p50_ms'])}, p95 {secs(m['latency_p95_ms'])}")
    lines.append(f"**Usage limits:** {m['limited_turns']} calls ({pct(m['usage_limit_rate'])})")
    lines.append(f"**Fallback agent:** {m['fallback_turns']} calls ({pct(m['fallback_rate'])})")
    tools = f"**Tool calls:** {m['tool_calls']}, {m['tool_errors']} failed ({pct(m['tool_failure_rate'])})"
    if m.get("tool_denied"):
        tools += f", {m['tool_denied']} denied"
    if m.get("tool_unfinished"):
        tools += f", {m['tool_unfinished']} unfinished"
    lines.append(tools)
    if m["top_tools"]:
        lines.append("**Top tools:** " + ", ".join(f"{n} {c}" for n, c, _ in m["top_tools"]))
    if m["action_counts"]:
        lines.append(f"**Actions:** {m['actions']} ({parts(m['action_counts'])})")
        lines.append(f"**Refused / failed actions:** {m['actions_refused']} / {m['actions_failed']}")
    asked = m["emails_needing_approval"] + m["emails_sent_direct"]
    if asked:
        lines.append(f"**Emails needing approval:** {m['emails_needing_approval']} of {asked} "
                     f"({pct(m['email_approval_share'])})")
    if m["costliest_day"]:
        d = m["costliest_day"]
        lines.append(f"**Costliest day:** {d['date']}, ${d['cost_usd']:.2f} ({d['traces']} requests)")
    if warnings:
        lines.append(f"**Data checks:** {warnings} warning(s), see `agentctl traces build`")
    return "\n".join(lines)


# ---- commands ------------------------------------------------------------------------------------

def need_duckdb(argv):
    """Re-run this command on the venv's python if duckdb isn't importable here."""
    try:
        import duckdb  # noqa: F401
        return
    except ImportError:
        pass
    py = venv_dir() / "bin/python"
    if os.environ.get(REEXEC) or not installed() or not py.exists():
        sys.exit(NOT_INSTALLED)
    os.environ[REEXEC] = "1"
    os.execv(str(py), [str(py), "-I", str(pathlib.Path(__file__).resolve()), *argv])


def need_warehouse():
    if not warehouse().exists():
        sys.exit("no warehouse yet: run `agentctl traces build`")


def cmd_build(_args):
    ok, warnings, tail = build()
    print(tail)
    return 0 if ok else 1


def cmd_report(args):
    warnings = 0
    if not args.no_build:
        ok, warnings, tail = build()
        if not ok:
            print(f"trace analytics: dbt build failed\n{tail}", file=sys.stderr)
            return 1
    need_warehouse()
    today = datetime.date.fromisoformat(args.today) if args.today else None
    with locked(warehouse_dir() / ".lock", shared=True):
        m = metrics(args.days, today)
    print(json.dumps(m, indent=2) if args.json else format_report(m, warnings))
    return 0


def cmd_sql(args):
    need_warehouse()
    with locked(warehouse_dir() / ".lock", shared=True):
        con = connect()
        rel = con.sql(args.query)
        if rel is not None and args.json:
            columns = rel.columns
            rows = [dict(zip(columns, row)) for row in rel.fetchall()]
            print(json.dumps(rows, indent=2, default=str))
        elif rel is not None:
            rel.show(max_width=int(os.environ.get("COLUMNS") or 160))
    return 0


def cmd_ci_week(args, argv):
    """Build the CI models and return metrics for the report's exact local week."""
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    reason = "invalid_window"
    try:
        params = [datetime.datetime.fromisoformat(args.start), datetime.datetime.fromisoformat(args.end)]
        if any(dt.utcoffset() is None for dt in params) or params[0] >= params[1]:
            raise ValueError("CI metrics require an increasing window with UTC offsets")
        reason = "dependency_unavailable"
        need_duckdb(argv)
        reason = "build_failed"
        ok, _, tail = build(select="+mart_ci_tests")
        if not ok:
            print(tail, file=sys.stderr)
            return 1
        reason = "query_failed"
        print(json.dumps(ci_week_metrics(params)))
        reason = None
        return 0
    except Exception:  # noqa: BLE001 (errors are traced with fixed reasons and the weekly report can continue)
        print(f"trace analytics: CI metrics unavailable ({reason})", file=sys.stderr)
        return 1
    finally:
        tracing.write_action("trace_analytics", "ci.week", "error" if reason else "ok", reason, trace_id)


def ci_week_metrics(params):
    with locked(warehouse_dir() / ".lock", shared=True), connect() as con:
        counts = _rows(con, """
            select source, count(*) as runs, count_if(failed) as failed, count_if(flaky) as flaky
            from marts.mart_ci_runs where completed_at >= ? and completed_at < ?
            group by source order by source""", params)
        failing = _rows(con, """
            select test_id, count(*) as failures from marts.fct_ci_tests
            where completed_at >= ? and completed_at < ? and (failed or errored)
            group by test_id order by failures desc, test_id limit 3""", params)
        slowest = _rows(con, """
            select test_id, max(duration_s) as seconds from marts.fct_ci_tests
            where completed_at >= ? and completed_at < ? and duration_s is not null
            group by test_id order by seconds desc, test_id limit 5""", params)
    return {"counts": counts, "failing": failing, "slowest": slowest}


def cmd_status(_args):
    w = warehouse()
    print(f"venv: {venv_dir()} ({'installed' if installed() else 'not installed'})")
    print(f"warehouse: {w} ({w.stat().st_size // 1024} KiB)" if w.exists() else f"warehouse: {w} (not built yet)")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    ap = argparse.ArgumentParser(prog="agentctl traces", description="DuckDB + dbt over the trace JSONL")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("install", help="install the pinned dbt-duckdb venv (idempotent)")
    sub.add_parser("build", help="dbt build (models + tests)")
    r = sub.add_parser("report", help="build, then print a short summary")
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--no-build", action="store_true", help="report from the last build")
    r.add_argument("--json", action="store_true", help="the numbers as JSON")
    r.add_argument("--today", help=argparse.SUPPRESS)  # tests: a fixed end date
    s = sub.add_parser("sql", help="one read-only query")
    s.add_argument("--json", action="store_true", help="return all result columns as JSON")
    s.add_argument("query")
    ci = sub.add_parser("ci-week", help="build and read CI metrics for a time window")
    ci.add_argument("start")
    ci.add_argument("end")
    sub.add_parser("status", help="install state and warehouse size")
    args = ap.parse_args(argv)
    if args.cmd == "report" and args.days < 1:
        ap.error("--days must be at least 1")
    if args.cmd == "install":
        return 0 if install() else 1
    if args.cmd == "ci-week":
        return cmd_ci_week(args, argv)
    if args.cmd in ("report", "sql"):
        need_duckdb(argv)
    return {"build": cmd_build, "report": cmd_report, "sql": cmd_sql, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
