"""The Telegram deploy result (deploy.sh's last message), built for a phone: docs/STYLE.md, bold label → value
lines, plain words, no raw logs (they stay in the build log). Embedded in the CodeBuild project like
check-commits.sh (modules/deployer/main.tf), so a commit can't change it. Stdlib only.

  python3 deploy_notice.py done|failed --chat ID --sha SHA [options]  -> sendMessage JSON on stdout

done:   title, what shipped (PR titles from the merge commits), what restarted / restarts later / stayed up
        (agentctl install's "RA_DEPLOY <what> <unit>" lines), infra changes in plain words, how long it took.
failed: where it stopped, why in one line, what state that leaves (nothing changed / infra updated / host
        rolled back), the log link.
The restart rules are docs/ARCHITECTURE.md §6 "What restarts after a host deploy".
"""

import argparse
import json
import re
import sys

LIMIT = 4000
QUIET_MINUTES = 10  # agentctl RESTART_QUIET_MINUTES
MAX_MORE = 5
UNITS = {"remote-agent-chat": "chat bridge", "remote-agent-jobs": "job worker", "remote-agent": "agent"}
NOTE = re.compile(r"^RA_DEPLOY (\S+) (\S+)$", re.M)
PR_MERGE = re.compile(r"Merge pull request #(\d+) from \S+")
WHERE = {
    "starting": "checking the commit",
    "checking the commit": "checking the commit",
    "checking it was merged on GitHub": "checking it was merged on GitHub",
    "installing terraform": "installing Terraform",
    "planning": "Terraform plan",
    "applying": "Terraform apply",
    "updating the host": "host update",
}
BEFORE_APPLY = ("starting", "checking the commit", "checking it was merged on GitHub", "installing terraform",
                "planning")


def size(text):
    return len(text.encode("utf-16-le")) // 2


def unit_name(unit):
    unit = unit.removesuffix(".service")
    if unit.startswith("ra-mcp@"):
        return "MCP " + unit[len("ra-mcp@"):]
    return UNITS.get(unit, unit)


def duration(seconds):
    """"45s", "1m40s", "1h5m"."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m}m" if m else f"{h}h"


# --- Inputs ---------------------------------------------------------------------------------------

def commit_titles(raw):
    """git log --first-parent --format='%H%x1f%s%x1f%b%x1e' -> ["PR title (#77)" or the subject, ...], newest
    first. A GitHub merge commit's subject is "Merge pull request #77 from owner/branch"; its body's first line
    is the PR title."""
    out = []
    for rec in raw.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 2 or not parts[1].strip():
            continue
        subject, body = parts[1].strip(), (parts[2] if len(parts) > 2 else "")
        m = PR_MERGE.fullmatch(subject)
        if m:
            title = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
            subject = f"{title} (#{m[1]})" if title else f"PR #{m[1]}"
        out.append(" ".join(subject.split()))
    return out


def host_notes(host_out):
    """agentctl install's RA_DEPLOY lines -> {what: [unit, ...]} (the last install in the output wins: a
    rollback reinstalls). Empty when the host code is older than these lines."""
    notes = {}
    for what, unit in NOTE.findall(host_out or ""):
        if what == "restarted" and unit == "remote-agent-chat":  # first line of every install
            notes = {}
        notes.setdefault(what, [])
        if unit not in notes[what]:
            notes[what].append(unit)
    return notes


def infra_text(plan):
    """deploy.sh's plan summary ("1 to add, 3 to change, 0 to destroy" + "bundle=1") -> plain words, not
    counting the host code bundle (replaced on every host/ change, by design)."""
    m = re.search(r"(\d+) to add, (\d+) to change", plan or "")
    if not m:
        return None
    bundle = re.search(r"^bundle=(\d+)$", plan, re.M)
    add, change = int(m[1]), int(m[2]) - (int(bundle[1]) if bundle else 0)
    if add and change:
        return f"{add} resources added, {change} changed" if add > 1 else f"1 resource added, {change} changed"
    n = add or change
    if not n:
        return "no changes"
    return f"{n} resource{'s' * (n > 1)} {'added' if add else 'changed'}"


# --- Messages -------------------------------------------------------------------------------------

def build(title, rows):
    """rows: ("Label", "value") pairs shown as bold "Label → value", or plain strings. -> (text, entities)."""
    lines, entities = [title], [{"type": "bold", "offset": 0, "length": size(title)}]
    offset = size(title) + 1
    for row in rows:
        if not row:
            continue
        if isinstance(row, tuple):
            label, value = row
            if value in (None, ""):
                continue
            line = f"{label} → {value}"
            entities.append({"type": "bold", "offset": offset, "length": size(label)})
        else:
            line = row
        lines.append(line)
        offset += size(line) + 1
    text = "\n".join(lines)
    if size(text) > LIMIT:
        text = text[:LIMIT - 1] + "…"
        entities = [e for e in entities if e["offset"] + e["length"] <= LIMIT - 1]
    return text, entities


def shipped(titles, mode, last):
    """What shipped: the newest title, then the rest (up to MAX_MORE) as "+N more" lines."""
    rows = []
    if mode == "same":
        rows.append("Redeploy: nothing new since the last deploy.")
    elif mode == "older":
        rows.append(f"Rollback: older than the last deploy ({last[:7]}).")
    if titles:
        rows.append(titles[0])
    more = titles[1:]
    if more:
        rows.append(f"+{len(more)} more:")
        rows += [f"• {t}" for t in more[:MAX_MORE]]
        if len(more) > MAX_MORE:
            rows.append(f"• …and {len(more) - MAX_MORE} more")
    return rows


def restart_rows(notes, short):
    if not notes:
        return [("Host", "updated (this version doesn't report restarts; see the log)")]
    restarted = [unit_name(u) for u in notes.get("restarted", [])]
    later = []
    if "remote-agent" in notes.get("deferred", []):
        later.append(f"agent restarts once it's quiet for {QUIET_MINUTES} min (send /deploy {short} now to do it "
                     "right away; that ends an open Remote Control session)")
    if "remote-agent-jobs" in notes.get("later", []):
        later.append("job worker restarts after the running job")
    rows = [("Restarted", ", ".join(restarted) or "nothing")]
    rows += [("Later", x) for x in later]
    if "remote-agent" in notes.get("unchanged", []):
        rows.append(("Agent", "kept running, no restart needed"))
    if "remote-agent" in notes.get("not-logged-in", []):
        rows.append(("Agent", "not logged in: run make login from the laptop"))
    stopped = [unit_name(u) for u in notes.get("stopped", [])]
    if stopped:
        rows.append(("Stopped", ", ".join(stopped)))
    return rows


def done_message(a):
    short = a.sha[:7]
    rows = shipped(commit_titles(a.commits), a.mode, a.last)
    rows += restart_rows(host_notes(a.host), short)
    rows.append(("Infra", infra_text(a.plan)))
    rows.append(("Took", a.seconds and duration(int(a.seconds))))
    if a.woke:
        rows.append("Woke the host for it.")
    rows.append(("Log", a.log))
    return build(f"✅ Deployed {short}", rows)


def host_why(host_out, status):
    """One plain line from the host update's output (the raw tail stays in the log)."""
    m = re.search(r"health check failed: (.+)", host_out or "")
    if m:
        down = [unit_name(u) for u, state in re.findall(r"(\S+) (\S+?)(?:,|$)", m[1]) if state != "active"]
        return ("a service didn't stay up after the update" + (f": {', '.join(down)}" if down else ""))
    m = re.findall(r"^\[agentctl\] error: (.+)$", host_out or "", re.M)
    if m:
        return f"agentctl stopped: {m[-1].strip()}"
    if status == "TimedOut":
        return "the host update didn't finish within 10 min"
    if status in ("Undeliverable", "Terminated"):
        return "the host didn't take the update command (SSM agent offline?)"
    return f"the host update ended with {status}" if status else "the host update failed"


def why_text(a):
    """-> (one-line reason, extra lines to keep, e.g. the commits to allow)."""
    detail = [ln for ln in (a.detail or "").splitlines() if ln.strip()]
    if a.stage == "updating the host" and (a.status or not detail):  # a detail without a status: nothing was sent
        return host_why(a.host, a.status), []
    if a.stage == "checking it was merged on GitHub" and detail and detail[0].startswith("Not merged"):
        return "some commits weren't merged on GitHub (pushed straight to main)", detail[1:]
    if a.stage == "planning" and detail and detail[0].startswith("Plan:"):
        return "the plan would destroy or replace resources", detail
    if detail:
        return detail[0].rstrip("."), detail[1:]
    return {
        "starting": "the build couldn't start",
        "checking the commit": "couldn't fetch the repo or its deploy key",
        "installing terraform": "couldn't download or verify Terraform",
        "planning": "terraform plan failed",
        "applying": "terraform apply failed",
    }.get(a.stage, "the build stopped"), []


def state_text(a):
    if a.stage in BEFORE_APPLY:
        return "Nothing changed: infra and host are as before"
    if a.stage == "applying":
        return "Infra may be partly updated; the host still runs the old version"
    host = a.host or ""
    if "rollback install failed" in host or "rollback impossible" in host:
        return "Infra was updated; the host update failed and the rollback did too: check /host"
    if "rolled back;" in host:
        return "Infra was updated; the host rolled back to the version it ran before"
    return "Infra was updated; the host may be partly updated: check /host"


def failed_message(a):
    why, extra = why_text(a)
    rows = [("Where", WHERE.get(a.stage, a.stage)), ("Why", why), ("State", state_text(a)), *extra]
    if a.woke:
        rows.append("Woke the host for it.")
    rows += [("Log", a.log), "Forward this to the agent to investigate."]
    return build(f"❌ Deploy failed: {a.sha[:7] or '?'}", rows)


def read(path):
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def main(argv=None):
    ap = argparse.ArgumentParser(prog="deploy_notice.py")
    ap.add_argument("result", choices=("done", "failed"))
    ap.add_argument("--chat", required=True)
    ap.add_argument("--sha", default="")
    ap.add_argument("--last", default="", help="the previously deployed SHA")
    ap.add_argument("--mode", default="", help="same (redeploy) | older (rollback) | anything else")
    ap.add_argument("--stage", default="")
    ap.add_argument("--detail", default="")
    ap.add_argument("--status", default="", help="the SSM command status of the host update")
    ap.add_argument("--commits", default="", help="file: git log --first-parent records")
    ap.add_argument("--plan", default="", help="file: the plan summary")
    ap.add_argument("--host", default="", help="file: the host update's output")
    ap.add_argument("--seconds", default="")
    ap.add_argument("--log", default="")
    ap.add_argument("--woke", default="0")
    a = ap.parse_args(argv)
    a.commits, a.plan, a.host = read(a.commits), read(a.plan), read(a.host)
    a.woke = a.woke == "1"
    a.seconds = a.seconds if a.seconds.isdigit() else ""
    text, entities = (done_message if a.result == "done" else failed_message)(a)
    print(json.dumps({"chat_id": a.chat, "text": text, "disable_web_page_preview": True, "entities": entities}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
