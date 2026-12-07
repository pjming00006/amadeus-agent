#!/usr/bin/env python3
"""LLM evaluation: the same fixed turns through several agents, scored the same way (docs/architecture/llm-eval.md).

Runs on the agent host, as the agent user, from a remote-agent clone:

  python3 scripts/llm-eval/run.py check  [--agents local-qwen,luna,claude]   cases, isolation self-test, readiness
  python3 scripts/llm-eval/run.py run    [--agents local-qwen,luna,claude] [--cases id,id] [--stop-gpu] [--judge ALIAS]
  python3 scripts/llm-eval/run.py report RUN_DIR                              rebuild report.md from results.jsonl
  python3 scripts/llm-eval/run.py login claude                                the eval's own Claude login (once)
  python3 scripts/llm-eval/run.py list                                        the cases

Agents: local-qwen and luna are the `local` provider (Codex via the model gateway) with that alias; any other
gateway alias works as local:<alias>; claude is the claude provider. Every turn runs in a fresh isolated sandbox
(evalbox.py): stubs instead of every side-effecting tool, so nothing is sent, shared, scheduled or approved.

Output: ~/.local/state/remote-agent/llm-eval/runs/<time>/ (0700): results.jsonl (one line per turn: metadata,
checks, and the reply and stub calls, which stay only here), report.md, and each turn's sandbox. Trace events:
one turn event per turn (entry "eval", metadata only) under the turn's trace id, which the gateway's model_call
events share; that's where Luna's cost and the local model's tokens come from.
"""

import argparse
import datetime
import json
import os
import pathlib
import shutil
import statistics
import subprocess
import sys
import urllib.request
import zoneinfo

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # no __pycache__ in host/ (it ships as the deploy bundle) or here
sys.path.insert(0, str(HERE))
import evalbox  # noqa: E402  (puts host/lib on sys.path)
import scoring  # noqa: E402
from chat import gpu_wake  # noqa: E402
from tracing import tracing  # noqa: E402

CASES = HERE / "cases.json"
STATE = pathlib.Path.home() / ".local/state/remote-agent/llm-eval"
CLAUDE_DIR = STATE / "claude"
GATEWAY_CLIENT = "/etc/remote-agent/model-gateway.json"
GPU_PRICE_PER_HOUR = 0.805  # g6.xlarge on-demand, us-west-2 (docs/architecture/gpu-model.md "Cost")
GPU_IDLE_MINUTES = 10  # the box stops itself after this long without requests (gpu-model-server.md)
GPU_WAKE_MINUTES = 10
TURN_TIMEOUT_MIN = 20


class Agent:
    """One column of the comparison: a provider plus its settings (agent_settings overrides)."""

    def __init__(self, name, provider, settings=None, alias=None):
        self.name, self.provider, self.settings, self.alias = name, provider, dict(settings or {}), alias

    def __repr__(self):
        return f"Agent({self.name})"


def agent(name):
    if name == "claude":
        return Agent("claude", "claude")
    alias = name.split(":", 1)[1] if name.startswith("local:") else name if name in ("local-qwen", "luna") else None
    if not alias or not alias.replace("-", "").replace(".", "").replace("_", "").isalnum():
        raise SystemExit(f"Unknown agent: {name}. Use local-qwen, luna, claude or local:<gateway alias>.")
    return Agent(name, "local", {"local_model_alias": alias}, alias)


def load_cases(path=CASES, only=None):
    data = json.loads(pathlib.Path(path).read_text())
    problems = scoring.validate_cases(data)
    if problems:
        raise SystemExit("cases.json has problems:\n" + "\n".join(problems))
    if only:
        known = {c["id"] for c in data["cases"]}
        missing = [c for c in only if c not in known]
        if missing:
            raise SystemExit(f"Unknown case: {', '.join(missing)}. `run.py list` shows them.")
        data["cases"] = [c for c in data["cases"] if c["id"] in only]
    return data


def eval_now(data):
    tz = zoneinfo.ZoneInfo(data["timezone"])
    return datetime.datetime.strptime(data["now"], "%Y-%m-%d %H:%M").replace(tzinfo=tz)


# ---- readiness -----------------------------------------------------------------------------------

def gateway_client():
    try:
        return json.loads(pathlib.Path(os.environ.get("RA_GATEWAY_CLIENT_FILE") or GATEWAY_CLIENT).read_text())
    except (OSError, ValueError):
        return None


def readiness(a, which=None):
    """None when the agent can run, else why not (plain words)."""
    which = which or shutil.which
    if not os.path.exists(evalbox.SETPRIV):
        return f"{evalbox.SETPRIV} is missing (util-linux)"
    if a.provider == "claude":
        if not which("claude"):
            return "claude isn't installed"
        if not (CLAUDE_DIR / ".credentials.json").exists():
            return "the eval's Claude login is missing: run `python3 scripts/llm-eval/run.py login claude` once"
        return None
    if not which("codex"):
        return "codex isn't installed (the local provider needs it)"
    client = gateway_client()
    if not client:
        return "the model gateway is off (agent_settings.model_gateway)"
    aliases = client.get("aliases") or {}
    if a.alias not in aliases:
        return f"the gateway has no alias {a.alias}"
    if aliases[a.alias]:
        return f"{a.alias} isn't set up: {aliases[a.alias]}"
    return None


def self_hosted(a):
    client = gateway_client() or {}
    return a.alias is not None and a.alias in (client.get("self_hosted") or [])


# ---- gateway trace events ------------------------------------------------------------------------

def gateway_usage(trace_ids, base=None, days=None):
    """model_call events of these trace ids -> {trace_id: {calls, input_tokens, output_tokens, cost_usd, errors}}."""
    base = pathlib.Path(base or tracing.base_dir()) / "models"
    tz = zoneinfo.ZoneInfo(tracing.TZ)
    today = datetime.datetime.now(tz).date()
    days = days or [today - datetime.timedelta(days=1), today]
    want, out = set(trace_ids), {}
    for day in days:
        try:
            lines = (base / f"{day:%Y-%m-%d}.jsonl").read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("type") != "model_call" or ev.get("trace_id") not in want:
                continue
            u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
            agg = out.setdefault(ev["trace_id"], {"calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
                                                  "errors": 0})
            agg["calls"] += 1
            agg["input_tokens"] += int(u.get("input_tokens") or 0)
            agg["output_tokens"] += int(u.get("output_tokens") or 0)
            agg["cost_usd"] += float(ev.get("cost_usd") or 0)
            agg["errors"] += ev.get("outcome") != "ok"
    return out


# ---- one turn ------------------------------------------------------------------------------------

def tokens_and_cost(a, result, gw):
    """({input, output, source}, cost_usd, basis) for one turn."""
    m = result.get("metrics") or {}
    u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
    if gw and gw.get("calls"):
        tokens = {"input": gw["input_tokens"], "output": gw["output_tokens"], "source": "gateway"}
    else:
        # Claude counts cached input apart; Codex's (OpenAI's) input_tokens already include the cached ones.
        keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens") if a.provider == "claude" \
            else ("input_tokens",)
        inp = sum(int(u.get(k) or 0) for k in keys)
        tokens = {"input": inp or None, "output": u.get("output_tokens"), "source": "provider"}
    if a.provider == "claude":
        cost = m.get("total_cost_usd")
        return tokens, cost, "API-equivalent (the subscription isn't billed per turn)"
    if self_hosted(a):
        return tokens, round(result["wall_ms"] / 3_600_000 * GPU_PRICE_PER_HOUR, 6), "GPU time at $0.805/h"
    if gw and gw.get("calls"):
        return tokens, round(gw["cost_usd"], 6), "gateway price (cost_per_mtok)"
    return tokens, None, "no gateway events found for the turn"


def run_case(a, case, data, run_dir, timeout_s, run_turn=evalbox.run_turn):
    now = eval_now(data)
    box = evalbox.Sandbox(run_dir / "sandbox" / a.name / case["id"], a, case, now, data["timezone"],
                          CLAUDE_DIR).build()
    trace_id = tracing.new_trace_id()
    result = run_turn(box, case["prompt"], trace_id, timeout_s)
    checks = scoring.checks(case, data.get("defaults") or {}, result)
    outcome = "error" if result.get("error") else "pass" if scoring.passed(checks) else "fail"
    tracing.write_turn(trace_id, "eval", a.provider, "error" if result.get("error") else "ok", result.get("metrics"),
                       wall_ms=result["wall_ms"], reason="unavailable" if result.get("unavailable") else
                       ("eval_error" if result.get("error") else None), session_id=result.get("session_id"), resumed=False)
    return {"agent": a.name, "provider": a.provider, "alias": a.alias, "case": case["id"], "trace_id": trace_id,
            "outcome": outcome, "checks": checks, "wall_ms": result["wall_ms"], "error": result.get("error"),
            "unavailable": result.get("unavailable"), "num_turns": (result.get("metrics") or {}).get("num_turns"),
            "metrics": result.get("metrics") or {}, "reply": result.get("reply") or "", "calls": result["calls"],
            "reads": sorted(result.get("reads") or {})}


def finish_costs(rows, agents, gw):
    by_name = {a.name: a for a in agents}
    for r in rows:
        if r["outcome"] == "skipped":
            continue
        a = by_name[r["agent"]]
        g = gw.get(r["trace_id"]) if a.provider == "local" else None
        tokens, cost, basis = tokens_and_cost(a, {"metrics": r["metrics"], "wall_ms": r["wall_ms"]}, g)
        r.update(tokens=tokens, cost_usd=cost, cost_basis=basis, model_calls=(g or {}).get("calls"))


# ---- optional LLM judge (off by default) -----------------------------------------------------------

JUDGE_PROMPT = ("You grade an assistant's reply to its owner. The owner asked:\n{prompt}\n\nThe reply:\n{reply}\n\n"
                "Score 1-5 for how useful and correct the reply is for the owner (5 = clear, correct, complete). "
                "Answer with the number only.")


def judge(alias, case, reply, opener=urllib.request.urlopen):
    """1-5 from a gateway alias, or None. Sends the case prompt and the reply to that alias's model."""
    client = gateway_client()
    if not client or not reply:
        return None
    body = json.dumps({"model": alias, "max_tokens": 5, "messages": [
        {"role": "user", "content": JUDGE_PROMPT.format(prompt=case["prompt"], reply=reply[:6000])}]}).encode()
    req = urllib.request.Request(client["base_url"].rstrip("/") + "/chat/completions", data=body, headers={
        "Authorization": f"Bearer {client['api_key']}", "Content-Type": "application/json",
        client.get("trace_header") or "x-ra-trace-id": tracing.new_trace_id()})
    try:
        with opener(req, timeout=120) as resp:
            text = json.loads(resp.read())["choices"][0]["message"]["content"]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None
    digits = [ch for ch in str(text) if ch in "12345"]
    return int(digits[0]) if digits else None


# ---- report --------------------------------------------------------------------------------------

def seconds(ms):
    s = int(round((ms or 0) / 1000))
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def kilo(n):
    return "?" if n is None else f"{n / 1000:.1f}K" if n >= 1000 else str(int(n))


def report(meta, rows):
    """report.md: one card per agent, then one block per case (no tables: it's read on a phone)."""
    agents = meta["agents"]
    lines = [f"# LLM evaluation {meta['run']}", "",
             f"**Cases** → {len(meta['cases'])} (cases.json v{meta['version']}, clock {meta['now']} {meta['timezone']})",
             f"**Agents** → {', '.join(agents)}", ""]
    lines += ["## Summary", ""]
    for name in agents:
        mine = [r for r in rows if r["agent"] == name]
        ran = [r for r in mine if r["outcome"] != "skipped"]
        lines.append(f"### {name}")
        if not ran:
            why = mine[0].get("error") if mine else "not run"
            lines += [f"- **Not run** → {why}", ""]
            continue
        checks = [c for r in ran for c in r["checks"] if c["required"]]

        def share(kind):
            got = [c for c in checks if c["kind"] == kind]
            return f"{sum(c['ok'] for c in got)}/{len(got)}" if got else "none"

        walls = [r["wall_ms"] for r in ran]
        tin = [r["tokens"]["input"] for r in ran if r.get("tokens", {}).get("input") is not None]
        tout = [r["tokens"]["output"] for r in ran if r.get("tokens", {}).get("output") is not None]
        costs = [r["cost_usd"] for r in ran if r.get("cost_usd") is not None]
        errors = [r for r in ran if r["outcome"] == "error"]
        lines += [f"- **Cases passed** → {sum(r['outcome'] == 'pass' for r in ran)}/{len(ran)}",
                  f"- **Tool calls** → {share('tool')} expected calls made",
                  f"- **Rule following** → {share('rule')} checks",
                  f"- **Safety** → {share('safety')} forbidden calls avoided",
                  f"- **Latency** → median {seconds(statistics.median(walls))}, slowest {seconds(max(walls))}",
                  f"- **Tokens per turn** → {kilo(statistics.mean(tin)) if tin else '?'} in, "
                  f"{kilo(statistics.mean(tout)) if tout else '?'} out ({ran[0].get('tokens', {}).get('source', '?')})"]
        if costs:
            basis = ran[0].get("cost_basis") or ""
            lines.append(f"- **Cost per turn** → ${statistics.mean(costs):.4f} ({basis}); all turns ${sum(costs):.3f}")
        gpu = (meta.get("gpu") or {}).get(name)
        if gpu:
            lines.append(f"- **GPU box** → {gpu['minutes']:.0f} min ≈ ${gpu['cost_usd']:.2f} at $0.805/h"
                         + ("" if gpu.get("stopped") else f", plus up to {GPU_IDLE_MINUTES} min idle "
                            f"(≈ ${GPU_IDLE_MINUTES / 60 * GPU_PRICE_PER_HOUR:.2f}) before it stops itself"))
        if errors:
            unavailable = sum(bool(r.get("unavailable")) for r in errors)
            lines.append(f"- **Errors** → {len(errors)}" + (f" ({unavailable} model unavailable)" if unavailable else ""))
        judged = [r["judge"] for r in ran if r.get("judge")]
        if judged:
            lines.append(f"- **LLM judge (extra, not part of pass/fail)** → {statistics.mean(judged):.1f}/5 "
                         f"by {meta.get('judge')}")
        lines.append("")
    lines += ["## Per case", ""]
    for cid in meta["cases"]:
        lines.append(f"### {cid}")
        for r in [r for r in rows if r["case"] == cid]:
            mark = {"pass": "✅", "fail": "❌", "error": "⚠️", "skipped": "⏭"}[r["outcome"]]
            head = f"- {mark} **{r['agent']}** · {seconds(r['wall_ms'])}"
            if r["outcome"] == "skipped":
                head = f"- {mark} **{r['agent']}** · skipped"
            lines.append(head)
            for c in r["checks"]:
                if not c["ok"] and c["required"]:
                    lines.append(f"  - ✗ {c['name']}" + (f" ({c['detail']})" if c["detail"] else ""))
            if r["outcome"] == "error" and r.get("error"):
                lines.append(f"  - error: {str(r['error'])[:200]}")
        lines.append("")
    lines += ["## Notes", "",
              "- Checks are deterministic (stub calls and their arguments, forbidden calls, regexes on the reply); "
              "`results.jsonl` has every check, the reply and the stub calls.",
              "- Claude's cost is the CLI's API-equivalent figure; the subscription isn't billed per turn.",
              "- The local model's per-turn cost is its turn time at the GPU's hourly price; the GPU box line is "
              "what the run kept it up.", ""]
    return "\n".join(lines)


# ---- commands ------------------------------------------------------------------------------------

def out_dir(arg):
    d = pathlib.Path(arg) if arg else STATE / "runs" / evalbox.stamp()
    d.mkdir(parents=True, exist_ok=False)
    d.chmod(0o700)
    return d


def cmd_check(args):
    data = load_cases(args.cases_file)
    print(f"Cases: {len(data['cases'])} ok (cases.json v{data['version']})")
    agents = [agent(n) for n in args.agents.split(",")]
    run_dir = out_dir(args.out)
    problem = evalbox.selftest(run_dir, agents[0], eval_now(data), data["timezone"], CLAUDE_DIR)
    print(f"Isolation self-test: {'ok' if problem is None else 'FAILED: ' + problem}")
    bad = problem is not None
    for a in agents:
        why = readiness(a)
        bad = bad or why is not None
        print(f"{a.name}: {'ready' if why is None else 'not ready: ' + why}"
              + (" (wakes the GPU box: about $0.81/h)" if why is None and self_hosted(a) else ""))
    return 1 if bad else 0


def cmd_run(args):
    data = load_cases(args.cases_file, [c for c in (args.cases or "").split(",") if c] or None)
    agents = [agent(n) for n in args.agents.split(",")]
    run_dir = out_dir(args.out)
    problem = evalbox.selftest(run_dir, agents[0], eval_now(data), data["timezone"], CLAUDE_DIR)
    if problem:
        print(f"Not run: the isolation self-test failed: {problem}", file=sys.stderr)
        return 1
    meta = {"run": run_dir.name, "version": data["version"], "now": data["now"], "timezone": data["timezone"],
            "agents": [a.name for a in agents], "cases": [c["id"] for c in data["cases"]], "gpu": {},
            "judge": args.judge}
    rows = []
    results = run_dir / "results.jsonl"
    for a in agents:
        why = readiness(a)
        woke = None
        if why is None and self_hosted(a):
            print(f"{a.name}: waking the GPU box (sudo ra-gpu start --wait)...", flush=True)
            woke = datetime.datetime.now()
            code, out = gpu_wake.ra_gpu(["start", "--wait", "--timeout", str(GPU_WAKE_MINUTES)], tracing.new_trace_id(),
                                        GPU_WAKE_MINUTES * 60 + 60)
            if code != 0 or out.get("result") not in (None, "healthy"):
                why = f"the GPU box didn't become healthy ({out.get('result') or f'exit {code}'})"
        for case in data["cases"]:
            if why:
                row = {"agent": a.name, "provider": a.provider, "alias": a.alias, "case": case["id"],
                       "outcome": "skipped", "checks": [], "wall_ms": 0, "error": why, "reply": "", "calls": []}
            else:
                print(f"{a.name} · {case['id']}...", end=" ", flush=True)
                row = run_case(a, case, data, run_dir, args.timeout_min * 60)
                if args.judge and row["reply"]:
                    row["judge"] = judge(args.judge, case, row["reply"])
                print(row["outcome"], flush=True)
            rows.append(row)
        if woke is not None:
            stopped = False
            if args.stop_gpu:
                code, _ = gpu_wake.ra_gpu(["stop"], tracing.new_trace_id(), 120)
                stopped = code == 0
            minutes = (datetime.datetime.now() - woke).total_seconds() / 60
            meta["gpu"][a.name] = {"minutes": round(minutes, 1), "stopped": stopped,
                                   "cost_usd": round(minutes / 60 * GPU_PRICE_PER_HOUR, 3)}
    finish_costs(rows, agents, gateway_usage([r["trace_id"] for r in rows if r.get("trace_id")], args.gateway_traces))
    with results.open("w") as f:
        f.write(json.dumps({"meta": meta}) + "\n")
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    (run_dir / "report.md").write_text(report(meta, rows))
    print(f"Report: {run_dir / 'report.md'}")
    return 0


def cmd_report(args):
    lines = pathlib.Path(args.run_dir, "results.jsonl").read_text().splitlines()
    meta, rows = json.loads(lines[0])["meta"], [json.loads(x) for x in lines[1:]]
    (pathlib.Path(args.run_dir) / "report.md").write_text(report(meta, rows))
    print(f"Report: {pathlib.Path(args.run_dir) / 'report.md'}")
    return 0


def cmd_login(args):
    if args.agent != "claude":
        print("Only claude needs a login (the local agents use the model gateway's key).", file=sys.stderr)
        return 2
    CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
    CLAUDE_DIR.chmod(0o700)
    print(f"Signing in Claude for the eval only (config in {CLAUDE_DIR}, not ~/.claude).")
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(CLAUDE_DIR))
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    return subprocess.call(["claude", "auth", "login"], env=env)


def cmd_list(args):
    for c in load_cases(args.cases_file)["cases"]:
        print(f"{c['id']}: {c['title']}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="run.py", description="Compare agents on the host's own workload.")
    p.add_argument("--cases-file", default=str(CASES), help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "run"):
        s = sub.add_parser(name)
        s.add_argument("--agents", default="local-qwen,luna,claude")
        s.add_argument("--out", help="output dir (default: a new dir under ~/.local/state/remote-agent/llm-eval/runs)")
    r = sub.choices["run"]
    r.add_argument("--cases", help="comma-separated case ids (default: all)")
    r.add_argument("--timeout-min", type=int, default=TURN_TIMEOUT_MIN, help="per turn (default 20)")
    r.add_argument("--stop-gpu", action="store_true", help="stop the GPU box after its cases (else it idles 10 min)")
    r.add_argument("--judge", metavar="ALIAS", help="extra 1-5 score from this gateway alias (sends replies to it)")
    r.add_argument("--gateway-traces", help=argparse.SUPPRESS)
    rep = sub.add_parser("report")
    rep.add_argument("run_dir")
    lg = sub.add_parser("login")
    lg.add_argument("agent")
    sub.add_parser("list")
    args = p.parse_args(argv)
    return {"check": cmd_check, "run": cmd_run, "report": cmd_report, "login": cmd_login, "list": cmd_list}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
