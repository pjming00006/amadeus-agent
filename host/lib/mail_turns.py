"""Proactive agent turns for forwarded email with an owner's note (the chat bridge's side).

`ra-mail archive` (root, systemd remote-agent-mail-archive.timer) archives each new verified forward into
~/mail/archive/ and, when one or more of them carry an owner's note, writes ONE spool file per run into
SPOOL (root:agent 0750, files 0640: the agent can read them but not write one, so it can't forge an
"owner's note"). The bridge checks SPOOL after every SQS poll (tick) and runs each new file as one agent
turn in the owner's chat (the first allowlisted Telegram user) through lib/unattended_turn.py, like a
scheduled task: default agent, main account, fresh conversation, labeled reply, usage-limit fallback,
the task idle clock (lib/idle_stop.py: not owner activity). Unlike a task: no failure emails and not in
the weekly task report (trace entry "mail").

Spool file: {"v": 1, "id": "<time>-<hex>", "created": epoch,
             "forwards": [{"id", "received", "note", "path"}]}
Limits (ra-mail): one file per archive run (all noted forwards of that run in one turn), at most
TURNS_PER_DAY a day, each forward at most once. Here: a file is run at most once (DONE, recorded when the
worker takes it, before the turn: a crash mid-turn doesn't replay it), files older than MAX_AGE are
skipped, at most MAX_FORWARDS forwards go into one prompt.
"""

import json
import pathlib
import re
import time

import host_config  # same directory
import idle_stop  # same directory
import tracing  # same directory
import unattended_turn  # same directory
from telegram_format import notice  # same directory

SPOOL = pathlib.Path("/srv/agent/mail-turns")
DONE = pathlib.Path.home() / ".local/state/remote-agent/mail-turns.json"
PROMPT = pathlib.Path(__file__).resolve().parent / "mail-turn.md"
NAME = re.compile(r"([0-9]{1,12})-[0-9a-f]{8}\.json")
MSG_ID = re.compile(r"[0-9A-Za-z]{1,64}")
MAX_AGE = 3 * 86400       # an older file (the bridge was down that long) is skipped, not run
MAX_FORWARDS = 10
MAX_NOTE = 2000
MAX_FILE = 64 * 1024
DONE_KEEP = 30 * 86400
LABEL = "📨 Forwarded email"
log = host_config.log


def load_done(path=None):
    try:
        v = json.loads(pathlib.Path(path or DONE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: t for k, t in v.items() if isinstance(k, str) and type(t) is int} if isinstance(v, dict) else {}


def mark_done(name, now=None, path=None):
    now = int(now or time.time())
    done = {k: t for k, t in load_done(path).items() if t > now - DONE_KEEP}
    done[name] = now
    host_config.write_json(path or DONE, done)


def parse(text):
    """The spool file's batch, cleaned, or None when it isn't one."""
    try:
        v = json.loads(text)
    except ValueError:
        return None
    if not isinstance(v, dict) or v.get("v") != 1 or not isinstance(v.get("forwards"), list):
        return None
    forwards = []
    for f in v["forwards"][:MAX_FORWARDS]:
        if not isinstance(f, dict) or not MSG_ID.fullmatch(str(f.get("id"))):
            continue
        note = str(f.get("note") or "").strip()[:MAX_NOTE]
        if note:
            forwards.append({"id": f["id"], "note": note, "received": str(f.get("received") or "")[:40],
                             "path": str(f.get("path") or "")[:300]})
    return {"id": str(v.get("id") or "")[:40], "forwards": forwards} if forwards else None


def waiting(now=None, spool=None, done_path=None):
    """[(name, batch)] of spool files not run yet, oldest first."""
    now = int(now or time.time())
    try:
        names = sorted(p.name for p in pathlib.Path(spool or SPOOL).iterdir())
    except OSError:
        return []
    done, out = load_done(done_path), []
    for name in names:
        m = NAME.fullmatch(name)
        if not m or name in done:
            continue
        if int(m.group(1)) < now - MAX_AGE:
            continue
        try:
            text = (pathlib.Path(spool or SPOOL) / name).read_text(encoding="utf-8")[:MAX_FILE]
        except (OSError, UnicodeDecodeError):
            continue
        batch = parse(text)
        if batch:
            out.append((name, batch))
        else:
            log(f"mail turn {name}: not a valid spool file, skipped")
            mark_done(name, now, done_path)
    return out


def quote(text):
    return "\n".join("  > " + line for line in text.splitlines() or [""])


def prompt(batch):
    """The agent's prompt (lib/mail-turn.md filled in)."""
    fw = batch["forwards"]
    items = "\n\n".join(f"- Email {f['id']}" + (f" (received {f['received']})" if f["received"] else "")
                        + f", archived at {f['path']}\n  Owner's note:\n{quote(f['note'])}" for f in fw)
    n = len(fw)
    return (PROMPT.read_text().replace("{COUNT}", f"{n} email{'s' * (n != 1)}")
            .replace("{THEM}", "them" if n != 1 else "it").replace("{FORWARDS}", items))


def task(batch):
    """The task-like dict the bridge's conversation index and trace use."""
    n = len(batch["forwards"])
    return {"id": f"mail-{batch['id']}", "summary": "Forwarded email" + (f" ×{n}" if n > 1 else ""),
            "icon": "📨"}


# --- In the bridge ------------------------------------------------------------------------------

def tick(bridge, now=None):
    """Queue the spooled turns not queued yet (Bridge.run, after each SQS poll). The idle marker gets a
    task, like a scheduled run. bridge.owner None (no allowlisted user): off."""
    if not bridge.owner:
        return
    now = int(now or time.time())
    for name, batch in waiting(now):
        mid = f"mail:{name}"
        with bridge.cond:
            if mid in bridge.pending or mid in bridge.done:
                continue
        activity = bridge.activity()  # outside the lock: runs provider.sh
        with bridge.cond:
            bridge.pending[mid] = {"handle": None, "sent": now * 1000, "mail_name": name,
                                   "body": {"chat_id": bridge.owner, "user_id": bridge.owner, "mail": batch}}
            bridge.mark(idle_stop.on_task_queued(bridge.marker, task(batch)["id"], activity, now))
            bridge.cond.notify()
        log(f"forwarded-email turn {name} queued ({len(batch['forwards'])} email(s))")


def taken(item):
    """The worker took a pending item: a spooled one is recorded as done before it runs."""
    if item.get("mail_name"):
        try:
            mark_done(item["mail_name"])
        except OSError as e:
            log(f"couldn't record forwarded-email turn {item['mail_name']} as done: {e!r}")


class Run:
    """unattended_turn's bookkeeping for a forwarded-email turn: a "❌ Not run" notice, no emails."""

    def __init__(self, batch):
        self.emails = ("Email", ", ".join(f["id"] for f in batch["forwards"]))
        self.fallback_note = None

    def not_run(self, tg, chat_id, label, reason, *extra, trace=None):
        tg.send(chat_id, notice(label, "❌ Not run", ("Reason", reason), self.emails, *extra,
                                "The emails are archived in ~/mail/archive/: ask about them in chat."))

    def use_fallback(self, agent, account, trace):
        return dict(trace, fallback=True)

    def finished(self, trace):
        pass


def run(tb, tg, agents, msg, state=None, lock=None):
    """The worker runs one spooled batch (telegram_bridge.handle)."""
    batch = msg["mail"]
    t, r, agent = task(batch), Run(batch), tb.default_agent()
    if agent not in agents:
        return r.not_run(tg, msg["chat_id"], LABEL, f"agent {agent} isn't available here")
    account = tb.accounts.DEFAULT
    log(f"running forwarded-email turn {t['id']} with {tb.accounts.label(agent, account)}")
    trace = {"trace_id": tracing.new_trace_id(), "entry": "mail", "task_id": t["id"], "attachments": 0}
    unattended_turn.run(tb, tg, agents, msg, r, LABEL, prompt(batch), agent, account, trace, t, None, state, lock)
