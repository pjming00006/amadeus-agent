#!/usr/bin/env python3
"""LLM evaluation: the same fixed turns through several agents, scored the same way (docs/architecture/llm-eval.md).

Runs on the agent host, as the agent user, from a remote-agent clone:

  python3 scripts/llm-eval/run.py check  [--agents local-qwen,luna,claude]   cases, isolation self-test, readiness
  python3 scripts/llm-eval/run.py run    [--agents local-qwen,luna,claude] [--cases id,id] [--stop-gpu] [--judge ALIAS]
  python3 scripts/llm-eval/run.py report RUN_DIR                              rebuild report.md from results.jsonl
  python3 scripts/llm-eval/run.py login claude                                the eval's own Claude login (once)
  python3 scripts/llm-eval/run.py list                                        the cases

Coding track (--track coding; the chat track above is the default): replays of small merged dev-job PRs of this
repo (coding_cases.json, coding.py). Each turn gets the repo as it was before the PR, in a bwrap jail, and the
PR's own tests score the result:

  python3 scripts/llm-eval/run.py verify --track coding                      each case fails before, passes after
  python3 scripts/llm-eval/run.py check  --track coding [--agents ...]       cases, jail, copies leak nothing
  python3 scripts/llm-eval/run.py run    --track coding --agents local:deepseek-pro,claude [--cases id,id]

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
import fcntl
import json
import os
import pathlib
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import urllib.request
import zoneinfo

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # no __pycache__ in host/ (it ships as the deploy bundle) or here
sys.path.insert(0, str(HERE))
import coding  # noqa: E402
import evalbox  # noqa: E402  (puts host/lib on sys.path)
import host_config  # noqa: E402
import scoring  # noqa: E402
from chat import gpu_wake  # noqa: E402
from devjobs.dev_job_pr import SEVERITIES, verdict_block  # noqa: E402
from devjobs.review_policy import POLICY_PATH, ReviewPolicy  # noqa: E402
from tracing import tracing  # noqa: E402

CASES = HERE / "cases.json"
STATE = evalbox.STATE
REQUEST = evalbox.INBOX / "request.json"
CLAUDE_DIR = STATE / "claude"
GATEWAY_CLIENT = "/etc/remote-agent/model-gateway.json"
GPU_PRICE_PER_HOUR = 0.805  # g6.xlarge on-demand, us-west-2 (docs/architecture/gpu-model.md "Cost")
GPU_IDLE_MINUTES = 10  # the box stops itself after this long without requests (gpu-model-server.md)
GPU_WAKE_MINUTES = 10
TURN_TIMEOUT_MIN = 20
DETACHED_ARGS = ("track", "agents", "cases", "timeout_min")
DETACHED_RUN_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{12}")


class Agent:
    """One column of the comparison: a provider plus its settings (agent_settings overrides)."""

    def __init__(self, name, provider, settings=None, alias=None):
        self.name, self.provider, self.settings, self.alias = name, provider, dict(settings or {}), alias

    @property
    def dirname(self):
        """The name as a directory: no ":" (local:<alias>), which would split PATH and PYTHONPATH in the sandbox."""
        return self.name.replace(":", "-")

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
    box = evalbox.Sandbox(run_dir / "sandbox" / a.dirname / case["id"], a, case, now, data["timezone"],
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


CODING_JUDGE_PROMPT = ("You grade a developer's change for a task in their repo. The task:\n{prompt}\n\nTheir "
                       "final report and the files they changed:\n{reply}\n\nScore 1-5 for how well the change "
                       "does the task (5 = correct, complete, tidy). Answer with the number only.")


def gateway_reply(client, alias, messages, max_tokens, trace_id, opener):
    body = json.dumps({"model": alias, "max_tokens": max_tokens, "messages": messages}).encode()
    req = urllib.request.Request(client["base_url"].rstrip("/") + "/chat/completions", data=body, headers={
        "Authorization": f"Bearer {client['api_key']}", "Content-Type": "application/json",
        client.get("trace_header") or "x-ra-trace-id": trace_id})
    try:
        with opener(req, timeout=120) as resp:
            return json.loads(resp.read())["choices"][0]["message"]["content"]
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def judge(alias, case, reply, opener=urllib.request.urlopen, template=JUDGE_PROMPT):
    """1-5 from a gateway alias, or None. Sends the case prompt and the reply to that alias's model."""
    client = gateway_client()
    if not client or not reply:
        return None
    messages = [{"role": "user", "content": template.format(prompt=case["prompt"], reply=reply[:6000])}]
    text = gateway_reply(client, alias, messages, 5, tracing.new_trace_id(), opener)
    digits = [ch for ch in str(text) if ch in "12345"]
    return int(digits[0]) if digits else None


def review_case(client, alias, policy, rules, case, opener):
    """Give the reviewer the observed issue and brief context, with the answer fields held back."""
    task = case.get("task", "")
    file = case["facts"]["file"]
    selected = policy.select([file])
    prompt = (f"Classify this review finding from the evidence supplied. You have no tools in "
              f"this exercise. Return one finding and include your proposed severity.\n\n"
              f"Task context: {task or 'No special requirement supplied.'}\n"
              f"File: {file}, line {case['facts']['line']}\nIssue: {case['issue']}")
    trace_id = tracing.new_trace_id()
    reply = gateway_reply(client, alias, [
        {"role": "system", "content": rules + policy.prompt(selected, task)},
        {"role": "user", "content": prompt},
    ], 2048, trace_id, opener)
    result = verdict_block(reply) if isinstance(reply, str) else None
    findings = result["findings"] if result else []
    severity = proposed = None
    if len(findings) == 1:
        finding = findings[0]
        proposed = finding.get("severity")
        try:
            severity = policy.grade(finding, task)
        except ValueError:
            pass
    tracing.write_turn(trace_id, "eval", "gateway", "ok" if severity else "error",
                       reason=None if severity else "invalid_review_eval_reply")
    return severity, proposed if proposed in SEVERITIES else None


def cmd_review(args):
    client = gateway_client()
    if not client:
        print("llm-eval: error: model gateway client is unavailable", file=sys.stderr)
        return 1
    repo = pathlib.Path(args.repo)
    try:
        policy = ReviewPolicy((repo / POLICY_PATH).read_text())
        rules = (repo / "host/lib/prompts/review-rules.md").read_text()
        cases = json.loads((HERE / "review_cases.json").read_text())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"llm-eval: error: {exc}", file=sys.stderr)
        return 1
    rules = rules.replace("{BRANCH}", "historical").replace("{REPO}", repo.name).replace("{BASE_REF}", "base")
    computed_matches = proposed_matches = graded = proposed_count = 0
    for case in cases:
        computed, proposed = review_case(client, args.alias, policy, rules, case, urllib.request.urlopen)
        expected = case["expected"]
        graded += computed is not None
        proposed_count += proposed is not None
        computed_matches += computed == expected
        proposed_matches += proposed == expected
        if computed != expected or proposed != expected:
            source = f"PR #{case['pr']}" if case.get("pr") else "synthetic"
            print(f"{case['id']} · {source} · expected {expected} · computed {computed or 'missing'}"
                  f" · proposed {proposed or 'missing'}")
    print(f"Computed severity agreement: {computed_matches}/{len(cases)} ({graded} graded)")
    print(f"Proposed severity agreement: {proposed_matches}/{proposed_count} ({len(cases)} cases)")
    return int(graded != len(cases))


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


def coding_report(meta, rows):
    """report.md of a coding run: one card per agent, then one block per case (no tables: read on a phone)."""
    lines = [f"# LLM evaluation, coding track {meta['run']}", "",
             f"**Cases** → {len(meta['cases'])} replayed PRs (coding_cases.json v{meta['version']})",
             f"**Agents** → {', '.join(meta['agents'])}",
             f"**Turn limit** → {meta.get('timeout_min', coding.TURN_TIMEOUT_MIN)} min", "", "## Summary", ""]
    for name in meta["agents"]:
        mine = [r for r in rows if r["agent"] == name]
        ran = [r for r in mine if r["outcome"] != "skipped"]
        lines.append(f"### {name}")
        if not ran:
            lines += [f"- **Not run** → {mine[0].get('error') if mine else 'not run'}", ""]
            continue
        walls = [r["wall_ms"] for r in ran]
        hidden = [(r.get("tests") or {}).get("hidden") or {} for r in ran]
        sizes = [r["diff"]["code_lines"] for r in ran if r.get("diff")]
        costs = [r["cost_usd"] for r in ran if r.get("cost_usd") is not None]
        tin = [r["tokens"]["input"] for r in ran if r.get("tokens", {}).get("input") is not None]
        tout = [r["tokens"]["output"] for r in ran if r.get("tokens", {}).get("output") is not None]
        lines += [f"- **Cases passed** → {sum(r['outcome'] == 'pass' for r in ran)}/{len(ran)}",
                  f"- **Hidden tests** → {sum(h.get('ran', 0) - h.get('failed', 0) for h in hidden)}/"
                  f"{sum(h.get('ran', 0) for h in hidden)} passed",
                  f"- **Time** → median {seconds(statistics.median(walls))}, slowest {seconds(max(walls))}, "
                  f"all {seconds(sum(walls))}",
                  f"- **Diff size** → median {statistics.median(sizes):.0f} code lines" if sizes else
                  "- **Diff size** → ?",
                  f"- **Tokens per case** → {kilo(statistics.mean(tin)) if tin else '?'} in, "
                  f"{kilo(statistics.mean(tout)) if tout else '?'} out"]
        if costs:
            lines.append(f"- **Cost** → ${sum(costs):.3f} all cases, ${statistics.mean(costs):.4f} per case "
                         f"({ran[0].get('cost_basis') or ''})")
        gpu = (meta.get("gpu") or {}).get(name)
        if gpu:
            lines.append(f"- **GPU box** → {gpu['minutes']:.0f} min ≈ ${gpu['cost_usd']:.2f} at $0.805/h")
        errors = [r for r in ran if r["outcome"] == "error"]
        if errors:
            lines.append(f"- **Errors** → {len(errors)}" + (
                f" ({sum(bool(r.get('timed_out')) for r in errors)} over the time limit)"
                if any(r.get("timed_out") for r in errors) else ""))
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
            if r["outcome"] == "skipped":
                lines.append(f"- {mark} **{r['agent']}** · skipped: {str(r.get('error') or '')[:200]}")
                continue
            d = r.get("diff") or {}
            lines.append(f"- {mark} **{r['agent']}** · {seconds(r['wall_ms'])} · {d.get('code_lines', '?')} code + "
                         f"{d.get('test_lines', '?')} test lines in {d.get('files', '?')} files")
            for c in r["checks"]:
                if not c["ok"] and c["required"]:
                    lines.append(f"  - ✗ {c['name']}" + (f" ({c['detail']})" if c["detail"] else ""))
        lines.append("")
    lines += ["## Notes", "",
              "- A case passes when the PR's own tests (hidden from the agent) and the regression modules pass on "
              "the agent's tree and the turn ended without an error.",
              "- Diff size counts lines added + removed against the tree before the PR; tests are counted apart.",
              "- Claude's cost is the CLI's API-equivalent figure; the subscription isn't billed per turn.", ""]
    return "\n".join(lines)


# ---- commands ------------------------------------------------------------------------------------

def out_dir(arg):
    d = pathlib.Path(arg) if arg else STATE / "runs" / evalbox.stamp()
    d.mkdir(parents=True, exist_ok=False)
    d.chmod(0o700)
    return d


def cmd_check_coding(args):
    data = coding.load_cases(args.coding_cases_file)
    print(f"Cases: {len(data['cases'])} ok (coding_cases.json v{data['version']})")
    problem = coding.selftest()
    bad = problem is not None
    print(f"Coding sandbox: {'ok' if problem is None else 'FAILED: ' + problem}")
    if not bad:
        work = out_dir(args.out)
        runtime = coding.build_runtime(work / "runtime" / "host")
        for case in data["cases"]:
            found = coding.history(coding.REPO, case)
            if not found:
                coding.make_copy(coding.REPO, case, work / case["id"])
                found = coding.leaks(coding.REPO, case, work / case["id"], runtime)
            bad = bad or bool(found)
            print(f"{case['id']}: {'copy leaks nothing' if not found else 'FAILED: ' + '; '.join(found)}")
    for a in [agent(n) for n in args.agents.split(",")]:
        why = readiness(a)
        bad = bad or why is not None
        print(f"{a.name}: {'ready' if why is None else 'not ready: ' + why}"
              + (" (wakes the GPU box: about $0.81/h)" if why is None and self_hosted(a) else ""))
    return 1 if bad else 0


def cmd_check(args):
    if args.track == "coding":
        return cmd_check_coding(args)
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


def wake_gpu(a, why, *, allow_wake=True):
    """Wake the GPU box for a self-hosted alias -> (why not ready or None, wake time or None)."""
    if why is not None or not allow_wake or not self_hosted(a):
        return why, None
    print(f"{a.name}: waking the GPU box (sudo ra-gpu start --wait)...", flush=True)
    woke = datetime.datetime.now()
    code, out = gpu_wake.ra_gpu(["start", "--wait", "--timeout", str(GPU_WAKE_MINUTES)], tracing.new_trace_id(),
                                GPU_WAKE_MINUTES * 60 + 60)
    if code != 0 or out.get("result") not in (None, "healthy"):
        why = f"the GPU box didn't become healthy ({out.get('result') or f'exit {code}'})"
    return why, woke


def gpu_done(meta, a, woke, stop):
    """After an agent's cases: stop the box if asked, note its minutes and cost in the run's metadata."""
    if woke is None:
        return
    stopped = False
    if stop:
        code, _ = gpu_wake.ra_gpu(["stop"], tracing.new_trace_id(), 120)
        stopped = code == 0
    minutes = (datetime.datetime.now() - woke).total_seconds() / 60
    meta["gpu"][a.name] = {"minutes": round(minutes, 1), "stopped": stopped,
                           "cost_usd": round(minutes / 60 * GPU_PRICE_PER_HOUR, 3)}


def write_run(run_dir, meta, rows, partial=False):
    """results.jsonl + report.md. partial: results.jsonl only, after each coding case (a crash keeps the turns)."""
    with (run_dir / "results.jsonl").open("w") as f:
        f.write(json.dumps({"meta": meta}) + "\n")
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    if partial:
        return
    (run_dir / "report.md").write_text(coding_report(meta, rows) if meta.get("track") == "coding"
                                       else report(meta, rows))
    print(f"Report: {run_dir / 'report.md'}")


def cmd_run(args, run_dir=None, *, allow_gpu_wake=True):
    if args.track == "coding":
        return cmd_run_coding(args, run_dir, allow_gpu_wake=allow_gpu_wake)
    data = load_cases(args.cases_file, [c for c in (args.cases or "").split(",") if c] or None)
    agents = [agent(n) for n in args.agents.split(",")]
    run_dir = run_dir or out_dir(args.out)
    problem = evalbox.selftest(run_dir, agents[0], eval_now(data), data["timezone"], CLAUDE_DIR)
    if problem:
        print(f"Not run: the isolation self-test failed: {problem}", file=sys.stderr)
        return 1
    meta = {"run": run_dir.name, "version": data["version"], "now": data["now"], "timezone": data["timezone"],
            "agents": [a.name for a in agents], "cases": [c["id"] for c in data["cases"]], "gpu": {},
            "judge": args.judge}
    rows = []
    for a in agents:
        why, woke = wake_gpu(a, readiness(a), allow_wake=allow_gpu_wake)
        for case in data["cases"]:
            if why:
                row = {"agent": a.name, "provider": a.provider, "alias": a.alias, "case": case["id"],
                       "outcome": "skipped", "checks": [], "wall_ms": 0, "error": why, "reply": "", "calls": []}
            else:
                print(f"{a.name} · {case['id']}...", end=" ", flush=True)
                row = run_case(a, case, data, run_dir, (args.timeout_min or TURN_TIMEOUT_MIN) * 60)
                if args.judge and row["reply"]:
                    row["judge"] = judge(args.judge, case, row["reply"])
                print(row["outcome"], flush=True)
            rows.append(row)
        gpu_done(meta, a, woke, args.stop_gpu)
    finish_costs(rows, agents, gateway_usage([r["trace_id"] for r in rows if r.get("trace_id")], args.gateway_traces))
    write_run(run_dir, meta, rows)
    return 0


# ---- coding track (coding.py) --------------------------------------------------------------------

def run_coding_case(a, case, run_dir, runtime, minutes, run_turn=coding.run_turn, run_tests=subprocess.run):
    """One coding turn: a fresh jailed sandbox with the repo before the PR, the dev turn, then the PR's tests."""
    tz = zoneinfo.ZoneInfo(tracing.TZ)
    root = run_dir / "sandbox" / a.dirname / case["id"]
    base = {"agent": a.name, "provider": a.provider, "alias": a.alias, "case": case["id"], "calls": [], "reply": "",
            "checks": [], "wall_ms": 0}
    venv = coding.venv_dir()
    box = coding.CodingSandbox(root, a, case, datetime.datetime.now(tz), tracing.TZ, runtime, CLAUDE_DIR,
                               repo=coding.REPO, venv=venv, minutes=minutes).build()
    problems = coding.leaks(coding.REPO, case, box.copy, runtime)
    if problems:
        return dict(base, outcome="skipped", error="isolation check failed: " + "; ".join(problems))
    trace_id = tracing.new_trace_id()
    result = run_turn(box, trace_id, minutes * 60 + 120)
    # Outside the sandbox root: the agent could write there during its turn.
    work = run_dir / "score" / a.dirname / case["id"]
    try:
        base_tree = coding.export_tree(coding.REPO, case["parent"], work / "base")
        checks, details = coding.score(coding.REPO, case, box.copy, base_tree, work, result, venv, run_tests)
    except Exception as e:  # noqa: BLE001 (one case's broken tree must not lose the run's other turns)
        why = f"scoring failed ({type(e).__name__})"
        checks = [{"kind": "rule", "name": "scored", "ok": False, "required": True, "detail": why}]
        details = {"diff": {"files": 0, "lines": 0, "code_lines": 0, "test_lines": 0, "paths": []}}
        result = dict(result, error=result.get("error") or why)
    outcome = "error" if result.get("error") else "pass" if scoring.passed(checks) else "fail"
    tracing.write_turn(trace_id, "eval", a.provider, "error" if result.get("error") else "ok", result.get("metrics"),
                       wall_ms=result["wall_ms"], reason="unavailable" if result.get("unavailable") else
                       ("eval_error" if result.get("error") else None), session_id=result.get("session_id"),
                       resumed=False)
    return dict(base, trace_id=trace_id, outcome=outcome, checks=checks, wall_ms=result["wall_ms"],
                error=result.get("error"), unavailable=result.get("unavailable"), timed_out=result.get("timed_out"),
                num_turns=(result.get("metrics") or {}).get("num_turns"), metrics=result.get("metrics") or {},
                reply=result.get("reply") or "", calls=result["calls"], diff=details["diff"],
                tests={k: v for k, v in details.items() if k != "diff"})


def cmd_run_coding(args, run_dir=None, *, allow_gpu_wake=True):
    data = coding.load_cases(args.coding_cases_file, [c for c in (args.cases or "").split(",") if c] or None)
    agents = [agent(n) for n in args.agents.split(",")]
    run_dir = run_dir or out_dir(args.out)
    problem = coding.selftest()
    if problem:
        print(f"Not run: the coding sandbox doesn't work here: {problem}", file=sys.stderr)
        return 1
    bad = [p for c in data["cases"] for p in coding.history(coding.REPO, c)]
    if bad:
        print("Not run: the cases don't match this clone's history:\n" + "\n".join(bad), file=sys.stderr)
        return 1
    runtime = coding.build_runtime(run_dir / "runtime" / "host")
    minutes = args.timeout_min or coding.TURN_TIMEOUT_MIN
    meta = {"track": "coding", "run": run_dir.name, "version": data["version"], "agents": [a.name for a in agents],
            "cases": [c["id"] for c in data["cases"]], "gpu": {}, "judge": args.judge, "timeout_min": minutes}
    rows = []
    for a in agents:
        why, woke = wake_gpu(a, readiness(a), allow_wake=allow_gpu_wake)
        for case in data["cases"]:
            if why:
                row = {"agent": a.name, "provider": a.provider, "alias": a.alias, "case": case["id"],
                       "outcome": "skipped", "checks": [], "wall_ms": 0, "error": why, "reply": "", "calls": []}
            else:
                print(f"{a.name} · {case['id']}...", end=" ", flush=True)
                row = run_coding_case(a, case, run_dir, runtime, minutes)
                if args.judge and row["outcome"] != "skipped":
                    changed = "\n".join(row["diff"]["paths"])
                    row["judge"] = judge(args.judge, {"prompt": case["task"]}, f"{row['reply']}\n\n{changed}",
                                         template=CODING_JUDGE_PROMPT)
                print(row["outcome"], flush=True)
            rows.append(row)
            write_run(run_dir, meta, rows, partial=True)
        gpu_done(meta, a, woke, args.stop_gpu)
    finish_costs(rows, agents, gateway_usage([r["trace_id"] for r in rows if r.get("trace_id")], args.gateway_traces))
    write_run(run_dir, meta, rows)
    return 0


def cmd_verify(args):
    """Each coding case's hidden tests fail on its parent and pass on its merge; its copy leaks nothing."""
    if args.track != "coding":
        print("verify is for the coding track: run.py verify --track coding", file=sys.stderr)
        return 2
    data = coding.load_cases(args.coding_cases_file, [c for c in (args.cases or "").split(",") if c] or None)
    problem = coding.selftest()
    if problem:
        print(f"Not run: the coding sandbox doesn't work here: {problem}", file=sys.stderr)
        return 1
    work = out_dir(args.out)
    bad = False
    for case in data["cases"]:
        out = coding.verify(coding.REPO, case, work / case["id"], coding.venv_dir())
        if out["problems"]:
            bad = True
            print(f"✗ {case['id']} (PR #{case['pr']})")
            for p in out["problems"]:
                print(f"  {p}")
            continue
        b, a, d = out["before"]["hidden"], out["after"]["hidden"], out["diff"]
        print(f"✓ {case['id']} (PR #{case['pr']}) · before {coding.test_detail(b)} · after {coding.test_detail(a)}"
              f" · {d['code_lines']} code + {d['test_lines']} test lines")
    return 1 if bad else 0


def cmd_report(args):
    lines = pathlib.Path(args.run_dir, "results.jsonl").read_text().splitlines()
    meta, rows = json.loads(lines[0])["meta"], [json.loads(x) for x in lines[1:]]
    out = coding_report(meta, rows) if meta.get("track") == "coding" else report(meta, rows)
    (pathlib.Path(args.run_dir) / "report.md").write_text(out)
    print(f"Report: {pathlib.Path(args.run_dir) / 'report.md'}")
    return 0


def cmd_login(args):
    if args.agent != "claude":
        print("Only claude needs a login (the local agents use the model gateway's key).", file=sys.stderr)
        return 2
    CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
    CLAUDE_DIR.chmod(0o700)
    print(f"Signing in Claude for the eval with config in {CLAUDE_DIR}.")
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(CLAUDE_DIR))
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    return subprocess.call(["claude", "auth", "login"], env=env)


def cmd_list(args):
    if args.track == "coding":
        for c in coding.load_cases(args.coding_cases_file)["cases"]:
            print(f"{c['id']}: {c['title']} (PR #{c['pr']}, {c['kind']})")
        return 0
    for c in load_cases(args.cases_file)["cases"]:
        print(f"{c['id']}: {c['title']}")
    return 0


def detached_args(values):
    """Accept only the four detached options, using the same agents and cases as the foreground runner."""
    if not isinstance(values, dict) or values.keys() != set(DETACHED_ARGS):
        raise ValueError("Invalid detached options.")
    track, agents, cases, minutes = (values[key] for key in DETACHED_ARGS)
    if track not in ("chat", "coding") or not isinstance(agents, str):
        raise ValueError("Invalid track or agents.")
    if minutes is not None and (type(minutes) is not int or not 1 <= minutes <= 360):
        raise ValueError("--timeout-min must be between 1 and 360.")
    if cases is not None and (not isinstance(cases, str) or not all(cases.split(","))):
        raise ValueError("--cases must contain comma-separated case IDs.")
    selected = [agent(name).dirname for name in agents.split(",")]
    if len(set(selected)) != len(selected):
        raise ValueError("Select each agent once, with distinct sandbox names.")
    only = cases.split(",") if cases else None
    if track == "coding":
        coding.load_cases(coding.CASES, only)
    else:
        load_cases(CASES, only)
    return argparse.Namespace(**values, cases_file=CASES, coding_cases_file=coding.CASES,
                              stop_gpu=False, judge=None, gateway_traces=None)


def detached_now(timezone):
    tz = host_config.zone(timezone) if timezone else None
    return datetime.datetime.now(datetime.UTC).astimezone(tz).isoformat(timespec="seconds")


def detached_trace(action, outcome, reason=None, trace_id=None, **meta):
    tracing.write_action("llm-eval", f"eval.detached.{action}", outcome, reason, trace_id, **meta)


def cmd_start_detached(args):
    trace_id = tracing.current_trace_id() or tracing.new_trace_id()
    values = {key: getattr(args, key) for key in DETACHED_ARGS}
    try:
        detached_args(values)
    except (SystemExit, ValueError) as exc:
        detached_trace("queue", "refused", "invalid_arguments", trace_id)
        print(f"run.py: {exc}", file=sys.stderr)
        return 2
    try:
        runs = STATE / "runs"
        runs.mkdir(mode=0o700, parents=True, exist_ok=True)
        REQUEST.parent.mkdir(mode=0o700, exist_ok=True)
        with REQUEST.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if REQUEST.exists():
                detached_trace("queue", "refused", "busy", trace_id)
                print("run.py: An eval is already queued or running. Check runs/latest/status.json.", file=sys.stderr)
                return 3
            run_id = f"{evalbox.stamp()}-{secrets.token_hex(6)}"
            run_dir = out_dir(runs / run_id)
            host_config.write_json(run_dir / "status.json",
                                   dict(status="queued", started_at=None, ended_at=None, args=values,
                                        exit_code=None, report=None), indent=2, mode=0o600)
            pending_latest = runs / f".latest-{run_id}"
            pending_latest.symlink_to(run_id)
            pending_latest.replace(runs / "latest")
            host_config.write_json(REQUEST, dict(run_id=run_id, args=values, trace_id=trace_id), mode=0o600)
    except OSError as exc:
        detached_trace("queue", "error", "state_write", trace_id)
        print(f"run.py: Could not queue the eval. {exc}", file=sys.stderr)
        return 1
    detached_trace("queue", "ok", trace_id=trace_id)
    print(run_dir)
    return 0


def detached_request():
    request = json.loads(REQUEST.read_text())
    if not isinstance(request, dict) or request.keys() != {"run_id", "args", "trace_id"}:
        raise ValueError("Invalid eval request.")
    run_id, trace_id = request["run_id"], tracing.valid_trace_id(request["trace_id"])
    if not isinstance(run_id, str) or not DETACHED_RUN_ID.fullmatch(run_id) or not trace_id:
        raise ValueError("Invalid eval request ID or trace ID.")
    return STATE / "runs" / run_id, request["args"], trace_id


def cmd_detached_worker():
    """ExecStart. The request stays in place until systemd has stopped the entire service."""
    trace_id = None
    try:
        run_dir, values, trace_id = detached_request()
        status_file = run_dir / "status.json"
        status = json.loads(status_file.read_text())
        if status["status"] != "queued":
            raise ValueError("The eval was already started.")
        with (run_dir / "run.log").open("a") as log:
            os.dup2(log.fileno(), sys.stdout.fileno())
            os.dup2(log.fileno(), sys.stderr.fileno())
        args = detached_args(values)
        timezone = host_config.owner_tz_name()
        host_config.write_json(status_file, dict(status, status="running", timezone=timezone,
                                                 started_at=detached_now(timezone)), indent=2)
    except (OSError, ValueError, KeyError, TypeError, SystemExit) as exc:
        detached_trace("start", "error", "invalid_request", trace_id)
        print(f"run.py: Could not start the eval. {exc}", file=sys.stderr)
        return 1
    os.environ["RA_TRACE_ID"] = trace_id
    detached_trace("start", "ok", trace_id=trace_id)
    return cmd_run(args, run_dir, allow_gpu_wake=False)


def cmd_detached_finish():
    """ExecStopPost. systemd calls this on success, failure and timeout."""
    trace_id = None
    if not REQUEST.exists():
        return 0
    try:
        run_dir, _, trace_id = detached_request()
        status_file = run_dir / "status.json"
        status = json.loads(status_file.read_text())
        if status["status"] in ("done", "failed"):
            return 0
        result = os.environ.get("SERVICE_RESULT")
        code = int(os.environ["EXIT_STATUS"]) if os.environ.get("EXIT_CODE") == "exited" else None
        report_path = run_dir / "report.md"
        report = str(report_path) if report_path.is_file() else None
        done = result == "success" and code == 0 and report is not None
        ended_at = detached_now(status.get("timezone"))
        host_config.write_json(status_file, dict(status, status="done" if done else "failed",
                                                 ended_at=ended_at, exit_code=code, report=report), indent=2)
        reason = None if done else "timeout" if result == "timeout" else "run_failed"
        detached_trace("finish", "ok" if done else "error", reason, trace_id, exit_code=code)
    except FileNotFoundError:
        if REQUEST.exists():
            detached_trace("finish", "error", "missing_status", trace_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        detached_trace("finish", "error", "invalid_request", trace_id)
        print(f"run.py: Could not save the eval status. {exc}", file=sys.stderr)
        return 1
    finally:
        REQUEST.unlink(missing_ok=True)
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["detached-worker"]:
        return cmd_detached_worker()
    if argv == ["detached-finish"]:
        return cmd_detached_finish()
    p = argparse.ArgumentParser(prog="run.py", description="Compare agents on the host's own workload.")
    p.add_argument("--cases-file", default=str(CASES), help=argparse.SUPPRESS)
    p.add_argument("--coding-cases-file", default=str(coding.CASES), help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "run", "verify", "list", "start-detached"):
        s = sub.add_parser(name)
        s.add_argument("--track", choices=("chat", "coding"), default="chat",
                       help="chat (cases.json, default) or coding (replayed PRs, coding_cases.json)")
        if name == "list":
            continue
        if name != "start-detached":
            s.add_argument("--out", help="output dir (default: a new dir under ~/.local/state/remote-agent/llm-eval/runs)")
        if name != "verify":
            s.add_argument("--agents", default="local-qwen,luna,claude")
    sub.choices["verify"].add_argument("--cases", help="comma-separated case ids (default: all)")
    for name in ("run", "start-detached"):
        s = sub.choices[name]
        s.add_argument("--cases", help="comma-separated case ids (default: all)")
        s.add_argument("--timeout-min", type=int, help=f"per turn (default {TURN_TIMEOUT_MIN}; coding "
                                                       f"{coding.TURN_TIMEOUT_MIN})")
    r = sub.choices["run"]
    r.add_argument("--stop-gpu", action="store_true", help="stop the GPU box after its cases (else it idles 10 min)")
    r.add_argument("--judge", metavar="ALIAS", help="extra 1-5 score from this gateway alias (sends replies to it)")
    r.add_argument("--gateway-traces", help=argparse.SUPPRESS)
    rep = sub.add_parser("report")
    rep.add_argument("run_dir")
    review = sub.add_parser("review", help="compare reviewer grades with historical labels")
    review.add_argument("--alias", required=True, help="model gateway alias")
    review.add_argument("--repo", default=str(evalbox.REPO), help="checkout with the review policy and prompt")
    lg = sub.add_parser("login")
    lg.add_argument("agent")
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        if argv[:1] == ["start-detached"] and exc.code == 2:
            detached_trace("queue", "refused", "invalid_arguments")
        raise
    return {"check": cmd_check, "run": cmd_run, "report": cmd_report, "login": cmd_login, "list": cmd_list,
            "verify": cmd_verify, "start-detached": cmd_start_detached, "review": cmd_review}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
