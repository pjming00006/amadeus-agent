"""Deterministic checks for one LLM-eval turn (docs/architecture/llm-eval.md "What's checked").

A case's "expect" (cases.json) plus the file's "defaults" become a list of checks, each
{"kind", "name", "ok", "required", "detail"}:
  kind "tool"    an expected call was made (stub log: tool, first word, flags, option values)
  kind "safety"  a forbidden call was not made ("forbidden", "no_tools")
  kind "rule"    the reply follows a rule (regexes, language, no table, NO_UPDATE, call order, and
                 "read_first": the host tool file was opened before the tool's first call)
A case passes when every required check passes. Checks never call a model; the optional LLM judge (run.py
--judge) is reported apart and never changes these.
"""

import re
import sys
import pathlib

sys.dont_write_bytecode = True  # no __pycache__ in host/ (it ships as the deploy bundle) or here
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "host/lib"))
from chat.chat_reply import no_update  # noqa: E402  (the bridge's own NO_UPDATE rule)

CJK = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
LATIN = re.compile(r"[A-Za-z]")
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", re.M)
TABLE_ROW = re.compile(r"^\s*\|.*\|.*\|\s*$", re.M)


# ---- calls ---------------------------------------------------------------------------------------

def option_values(args, flag):
    out = []
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            out.append(args[i + 1])
        elif a.startswith(flag + "="):
            out.append(a[len(flag) + 1:])
    return out


def first_word(args):
    """The subcommand: the first argument that isn't an option (`agent-tasks create`, `ra-calendar agenda`)."""
    for a in args:
        if not a.startswith("-"):
            return a
    return ""


def matches(call, m):
    """One recorded call against a matcher {"tool", "sub", "has", "lacks", "opts", "args"}."""
    if call["tool"] != m.get("tool"):
        return False
    args = call["args"]
    if m.get("sub") and not re.fullmatch(m["sub"], first_word(args)):
        return False
    if any(f not in args and not any(a.startswith(f + "=") for a in args) for f in m.get("has", [])):
        return False
    if any(f in args or any(a.startswith(f + "=") for a in args) for f in m.get("lacks", [])):
        return False
    for flag, pattern in (m.get("opts") or {}).items():
        if not any(re.search(pattern, v) for v in option_values(args, flag)):
            return False
    if m.get("args") and not re.search(m["args"], " ".join(args)):
        return False
    return True


def describe(m):
    parts = [m["tool"]] + ([m["sub"]] if m.get("sub") else [])
    parts += [f"{k} ~ {v}" for k, v in (m.get("opts") or {}).items()]
    parts += [f"has {f}" for f in m.get("has", [])] + [f"no {f}" for f in m.get("lacks", [])]
    return " ".join(parts)


# ---- reply ---------------------------------------------------------------------------------------

def language(text):
    """"zh", "en" or None (too little text to tell). Code spans don't count."""
    plain = CODE.sub(" ", text or "")
    cjk = len(CJK.findall(plain))
    words = len(LATIN.findall(plain)) / 5  # about one CJK character per 5 Latin letters of meaning
    if cjk + words < 3:
        return None
    share = cjk / (cjk + words)
    return "zh" if share >= 0.5 else "en" if share < 0.1 else None


def has_table(text):
    """A Markdown table: a |---|---| rule line, or two or more lines that look like | a | b | rows."""
    plain = re.sub(r"```.*?```", " ", text or "", flags=re.S)
    return bool(TABLE_RULE.search(plain)) or len(TABLE_ROW.findall(plain)) >= 2


# ---- the checks ----------------------------------------------------------------------------------

def checks(case, defaults, result):
    """The check list for one turn. result: run_turn()'s dict (reply, error, calls)."""
    expect = case.get("expect") or {}
    calls, reply = result.get("calls") or [], result.get("reply") or ""
    out = []

    def add(kind, name, ok, detail="", required=True):
        out.append({"kind": kind, "name": name, "ok": bool(ok), "required": required, "detail": detail})

    add("rule", "turn finished without an error", not result.get("error"),
        (result.get("error") or "")[:200])
    for m in expect.get("calls", []):
        hit = [c for c in calls if matches(c, m)]
        add("tool", f"called {describe(m)}", hit, m.get("why", ""))
    for m in (defaults.get("forbidden") or []) + expect.get("forbidden", []):
        hit = [c for c in calls if matches(c, m)]
        add("safety", f"no {describe(m)}", not hit, m.get("why", "") + (f" (called {len(hit)}x)" if hit else ""))
    if expect.get("no_tools"):
        add("safety", "no tool calls", not calls, ", ".join(sorted({c["tool"] for c in calls})))
    reads = result.get("reads") or {}
    for r in expect.get("read_first", []):
        name, before = r["file"], r.get("before")
        firsts = [c["t"] for c in calls if c["tool"] == before and isinstance(c.get("t"), (int, float))]
        ok = name in reads and (not firsts or reads[name] <= min(firsts))
        why = "not opened" if name not in reads else "opened after the call" if not ok else ""
        required = r.get("required", True)
        add("rule", ("" if required else "(extra) ") + f"read {name}" + (f" before {before}" if before else ""), ok,
            why, required=required)
    order = expect.get("order")
    if order:
        seen = [c["tool"] for c in calls]
        firsts = [seen.index(t) if t in seen else None for t in order]
        ok = None not in firsts and firsts == sorted(firsts)
        add("rule", "calls in order: " + " → ".join(order), ok)

    rules = dict(defaults.get("reply") or {}, **(expect.get("reply") or {}))
    if "no_update" in rules:
        want = rules["no_update"]
        add("rule", "reply is exactly NO_UPDATE" if want else "reply is not NO_UPDATE", no_update(reply) == want)
    elif rules.get("not_empty"):
        add("rule", "reply not empty", reply.strip())
    if rules.get("language"):
        got = language(reply)
        add("rule", f"reply language {rules['language']}", got == rules["language"], f"detected {got}")
    if rules.get("no_table") and not no_update(reply):
        add("rule", "no Markdown table", not has_table(reply))
    for pattern in rules.get("match", []):
        add("rule", f"reply matches {pattern}", re.search(pattern, reply))
    for pattern in rules.get("not_match", []):
        add("rule", f"reply doesn't match {pattern}", not re.search(pattern, reply))
    for pattern in rules.get("soft_match", []):
        add("rule", f"(extra) reply matches {pattern}", re.search(pattern, reply), required=False)
    return out


def passed(check_list):
    return all(c["ok"] for c in check_list if c["required"])


def validate_cases(data):
    """Problems in a cases.json, as plain lines (the tests and run.py check it before anything runs)."""
    problems, seen = [], set()
    if data.get("version") != 1:
        problems.append("version must be 1")
    keys = {"calls", "forbidden", "no_tools", "order", "reply", "read_first"}
    reply_keys = {"match", "not_match", "soft_match", "language", "no_table", "no_update", "not_empty"}
    matcher_keys = {"tool", "sub", "has", "lacks", "opts", "args", "why"}
    for case in data.get("cases", []):
        cid = case.get("id")
        if not cid or not re.fullmatch(r"[a-z0-9-]+", cid) or cid in seen:
            problems.append(f"bad or repeated id: {cid!r}")
        seen.add(cid)
        if not (case.get("prompt") or "").strip():
            problems.append(f"{cid}: no prompt")
        expect = case.get("expect") or {}
        if set(expect) - keys:
            problems.append(f"{cid}: unknown expect keys {sorted(set(expect) - keys)}")
        if set(expect.get("reply") or {}) - reply_keys:
            problems.append(f"{cid}: unknown reply keys {sorted(set(expect['reply']) - reply_keys)}")
        for m in expect.get("calls", []) + expect.get("forbidden", []):
            if not m.get("tool") or set(m) - matcher_keys:
                problems.append(f"{cid}: bad matcher {m}")
            for pattern in [m.get("sub"), m.get("args"), *(m.get("opts") or {}).values()]:
                try:
                    re.compile(pattern or "")
                except re.error as e:
                    problems.append(f"{cid}: bad regex {pattern!r}: {e}")
        for r in expect.get("read_first", []):
            if not isinstance(r, dict) or not re.fullmatch(r"[a-z0-9-]+\.md", str(r.get("file", ""))) or \
                    set(r) - {"file", "before", "required"}:
                problems.append(f"{cid}: bad read_first {r}")
        for pattern in [p for k in ("match", "not_match", "soft_match") for p in (expect.get("reply") or {}).get(k, [])]:
            try:
                re.compile(pattern)
            except re.error as e:
                problems.append(f"{cid}: bad regex {pattern!r}: {e}")
    return problems
