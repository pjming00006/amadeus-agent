#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd).

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages,
runs the chosen agent headless, and replies through the Bot API. Outbound
traffic only; no inbound ports.

Each Telegram chat has a current agent (any provider whose provider.sh defines
provider_chat) and a conversation ID, so follow-up messages continue the same
conversation until /new.

Slash commands (COMMANDS: /new, /agent, /host, /usage, /jobs, /job, /stopjob) are
answered straight away, even while an agent turn runs; /new also throws away the
chat's unfinished turn. Agent work runs in one worker thread in message order (see
"Main loop" below). Every message to an agent starts with a fresh "[Now: …]" line.

Scheduled tasks arrive on the same queue with a "task" field; each run gets a
fresh conversation and the reply is labeled with the task. Agent "auto" means the
default agent at run time; if the agent hits its usage limit, the fallback runs it.

Idle marker: the bridge keeps lib/idle_stop.py's "last turn" marker up to date (a task
queued/finished, the owner active), so `agentctl idle-check` can stop the host after
task_idle_stop_minutes when a scheduled task was the last thing that happened.

Usage-limit fallback: each chat keeps its last HISTORY_MAX messages (truncated) in
the state file. When an agent's reply says "limited", and agent_settings.chat_fallback
names a provider that can chat and is logged in, the bridge offers "Continue with
<fallback>" / "Wait" buttons. The tap reaches the wake-bot Lambda, which queues a
{"command": "fallback", "agent": ...} message; the bridge then starts a new
conversation with that agent, hands over the history (labeled as context) plus the
unanswered message, and answers. /new <agent> switches back.

provider_chat contract (in host/providers/<name>/provider.sh):
  provider_chat [CONVERSATION_ID]   message on stdin (first line "[Now: <local time> <tz>]");
                                    runs in its own process group (/new kills it); prints one JSON line:
                                    {"session_id": "...", "text": "...", "error": null|"..."}
                                    plus "limited": true, "resets": "<text>" when the
                                    provider's usage limit is hit
  Environment it gets:
    RA_INSTRUCTIONS   extra instructions for the agent (lib/agent-tasks.md, filled in, plus
                      lib/agent-memory.md unless provider.sh defines provider_native_memory);
                      pass them however the CLI supports (system prompt, instructions file)
    RA_CHAT_ID, RA_USER_ID, RA_AGENT   used by the agent-tasks tool
"""

import collections
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

import boto3

import agent_memory  # same directory
import idle_stop  # same directory

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
RA_NAME = os.environ.get("RA_NAME", "remote-agent")
HOST_CONFIG = pathlib.Path("/etc/remote-agent/config.json")
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
RUN_TIMEOUT = 30 * 60
KILL_WAIT = 10  # after killing provider_chat, wait at most this long for its output pipes to close
TG_LIMIT = 4000  # Telegram caps messages at 4096 characters
INSTRUCTIONS = RA_ROOT / "lib/agent-tasks.md"
TIMEZONE = "UTC"  # replaced from the chat config at startup
HISTORY_MAX = 10      # messages (user + assistant) kept per chat for a fallback handoff
HISTORY_CHARS = 1500  # each one truncated to this

ssm = boto3.client("ssm")
sqs = boto3.client("sqs")


def log(msg):
    print(msg, flush=True)


def load_chat_config():
    try:
        v = ssm.get_parameter(Name=f"/{RA_NAME}/chat")["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return None
    return json.loads(v)


def default_agent():
    try:
        return json.loads(HOST_CONFIG.read_text()).get("provider") or "claude"
    except (OSError, ValueError):
        return "claude"


def host_settings():
    try:
        return json.loads(HOST_CONFIG.read_text()).get("settings") or {}
    except (OSError, ValueError):
        return {}


def fallback_agents():
    """agent_settings.chat_fallback: providers to offer when an agent hits its usage limit."""
    return [a.strip() for a in (host_settings().get("chat_fallback") or "").split(",") if a.strip()]


def logged_in(agent):
    """provider_status exits 0 when the provider is logged in."""
    script = (f". '{RA_ROOT}/lib/common.sh'; . '{RA_ROOT}/providers/{agent}/provider.sh'; "
              "cd ~; provider_status")
    try:
        return subprocess.run(["bash", "-c", script], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def pick_fallback(current, agents):
    """First configured fallback that isn't the current agent, can chat and is logged in."""
    for a in fallback_agents():
        if a != current and a in agents and logged_in(a):
            return a
    return None


def agent_activity():
    """The default agent's last activity (provider_last_activity, epoch), or 0."""
    try:
        import host_status  # same directory
        return host_status.provider_last_activity(default_agent())
    except Exception as e:  # noqa: BLE001
        log(f"agent activity unknown: {e!r}")
        return 0


def chat_agents():
    """Providers that implement provider_chat."""
    found = []
    for p in sorted((RA_ROOT / "providers").glob("*/provider.sh")):
        if re.search(r"^provider_chat\(\)", p.read_text(), re.M):
            found.append(p.parent.name)
    return found


# --- State -------------------------------------------------------------------

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


# --- Telegram ----------------------------------------------------------------

class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method, **params):
        req = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=20).read())
        except Exception as e:  # noqa: BLE001
            log(f"telegram {method} failed: {e}")
            return None

    def send(self, chat_id, text, reply_to=None, buttons=None):
        """buttons: [(label, callback_data), ...] as one row of inline buttons on the last part."""
        text = text.strip() or "(empty reply)"
        for i in range(0, len(text), TG_LIMIT):
            params = {"chat_id": chat_id, "text": text[i:i + TG_LIMIT], "disable_web_page_preview": True}
            if reply_to and i == 0:
                params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            if buttons and i + TG_LIMIT >= len(text):
                params["reply_markup"] = {"inline_keyboard": [
                    [{"text": label, "callback_data": data} for label, data in buttons]]}
            self.call("sendMessage", **params)

    def typing_while(self, chat_id, stop):
        while not stop.wait(0):
            self.call("sendChatAction", chat_id=chat_id, action="typing")
            stop.wait(4.5)


# --- Agent -------------------------------------------------------------------

def now_text():
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(TIMEZONE))
    except Exception:  # noqa: BLE001
        now = datetime.now()
    return now.strftime("%A %Y-%m-%d %H:%M")


def instructions(agent=None):
    """lib/agent-tasks.md filled in, plus the shared-memory section (lib/agent-memory.md,
    with the current ~/agent-memory/MEMORY.md) for agents without native memory."""
    text = INSTRUCTIONS.read_text().replace("{TIMEZONE}", TIMEZONE).replace("{NOW}", now_text())
    return agent_memory.with_memory(agent, text) if agent else text


NOW_LINE = re.compile(r"\A\s*\[Now: [^\]\n]*\][ \t]*(?:\n|\Z)")


def with_now(text):
    """Every message to an agent starts with a fresh "[Now: …]" line. RA_INSTRUCTIONS has
    {NOW} too, but some CLIs apply instructions only when a conversation starts (codex's
    developer_instructions), so on a resumed conversation the agent would see the time the
    conversation began and get "today" or "in an hour" wrong."""
    return f"[Now: {now_text()} {TIMEZONE}]\n{text}"


def kill_group(proc, grace=5):
    """Stop provider_chat's whole process group (bash, the agent CLI and whatever it
    started): SIGTERM now, SIGKILL after `grace` seconds for anything still there."""
    def sig(s):
        try:
            os.killpg(proc.pid, s)
        except (ProcessLookupError, PermissionError):
            pass
    sig(signal.SIGTERM)
    t = threading.Timer(grace, sig, (signal.SIGKILL,))
    t.daemon = True
    t.start()


class Turn:
    """The message the worker is running, so /new (main thread) can throw it away.

    lock guards chat state, shared by the main thread (/new, /agent) and the worker.
    kind is "chat" (a turn of the chat's one conversation; /new aborts it) or "task"
    (a scheduled run: never aborted). sent is the message's SQS SentTimestamp: a /new only
    aborts or drops what was sent before it (SQS doesn't keep order)."""

    def __init__(self, key=None, kind="chat", lock=None, sent=0, body=None):
        self.key, self.kind, self.sent, self.body = key, kind, sent, body
        self.lock = lock or threading.RLock()
        self.aborted = False    # /new threw it away: send nothing, save nothing
        self.committed = False  # its result is already saved: too late to abort
        self.proc = None
        self._plock = threading.Lock()

    def started(self, proc):
        with self._plock:
            self.proc = proc
            aborted = self.aborted
        if aborted:
            kill_group(proc)

    def abort(self):
        with self._plock:
            self.aborted = True
            proc = self.proc
        if proc is not None:
            kill_group(proc)


def run_agent(agent, session, text, chat_id=None, user_id=None, turn=None):
    """One provider_chat turn -> (session_id, reply text, limit). limit is None, or
    {"resets": "<text>"|None} when the provider reported its usage limit.
    provider_chat runs in its own process group, so turn.abort() can stop all of it."""
    script = (
        "set -euo pipefail; "
        f". '{RA_ROOT}/lib/common.sh'; . '{RA_ROOT}/providers/{agent}/provider.sh'; "
        'cd ~; provider_chat "$1"'
    )
    env = dict(os.environ, RA_INSTRUCTIONS=instructions(agent), RA_AGENT=agent,
               RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""))
    try:
        p = subprocess.Popen(["bash", "-c", script, "_", session or ""], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                             env=env, start_new_session=True)
    except OSError as e:
        return None, f"{agent} couldn't start: {e}", None
    if turn:
        turn.started(p)
    out, err, timed_out = collect(p, with_now(text), turn)
    if turn and turn.aborted:
        return None, "", None
    if timed_out:
        return None, f"{agent} took longer than {RUN_TIMEOUT // 60} min and was stopped.", None
    return parse_reply(agent, p.returncode, out, err)


def collect(p, text, turn=None):
    """p.communicate(text) that also gives up on a killed turn: after RUN_TIMEOUT (kills the
    group) or turn.abort(), it waits at most KILL_WAIT for the output pipes to close. A
    descendant that left the process group (setsid) could otherwise hold them open and stall
    the single worker. -> (stdout, stderr, timed_out)."""
    deadline = time.monotonic() + RUN_TIMEOUT
    killed_at, timed_out, data = None, False, text
    while True:
        try:
            out, err = p.communicate(data, timeout=0.5)
            return out, err, timed_out
        except subprocess.TimeoutExpired:
            data = None  # input is sent once; retrying communicate keeps all output
        now = time.monotonic()
        if killed_at is None and now > deadline:
            timed_out = True
            kill_group(p)
        if killed_at is None and (timed_out or (turn and turn.aborted)):
            killed_at = now
        if killed_at is not None and now - killed_at > KILL_WAIT:
            for f in (p.stdin, p.stdout, p.stderr):
                try:
                    if f:
                        f.close()
                except OSError:
                    pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            log(f"provider_chat (pid {p.pid}) left output pipes open after being stopped; gave up on them")
            return "", "", timed_out


def usage_limit(text):
    """Extract a provider usage-limit signal from raw CLI error output.

    Some CLI versions put limit errors on stderr or fail before emitting their JSON result.
    Keep the patterns specific enough that normal assistant text mentioning a limit is ignored.
    """
    text = str(text or "")
    hit = re.search(
        r"(?:you['’]ve|you have)\s+(?:hit|reached)\s+your\s+(?:[\w-]+\s+){0,2}limit"
        r"|(?:usage|rate)\s+limit\s+(?:has\s+been\s+)?(?:reached|exceeded)",
        text, re.I,
    )
    if not hit:
        return None
    resets = None
    m = re.search(r"\b(?:resets?|try again)\s+(?:at\s+)?([^\n.]+)", text[hit.start():], re.I)
    if m:
        resets = m.group(1).strip().rstrip(" ,;") or None
    return {"resets": resets}


def parse_reply(agent, returncode, stdout, stderr):
    lines = [ln for ln in stdout.strip().splitlines() if ln.startswith("{")]
    raw = "\n".join(part for part in (stdout, stderr) if part)
    if not lines:
        tail = (stderr or stdout).strip()[-800:]
        return None, f"{agent} failed (exit {returncode}):\n{tail}", usage_limit(raw)
    try:
        out = json.loads(lines[-1])
    except (TypeError, ValueError):
        tail = raw.strip()[-800:]
        return None, f"{agent} returned invalid JSON (exit {returncode}):\n{tail}", usage_limit(raw)
    limit = {"resets": out.get("resets")} if out.get("limited") else None
    if limit is None and out.get("error"):
        limit = usage_limit(out["error"])
    if out.get("error"):
        return out.get("session_id"), f"{agent} error: {out['error']}", limit
    return out.get("session_id"), NOW_LINE.sub("", out.get("text") or "", count=1), limit


# --- History (for a fallback handoff) ------------------------------------------

def remember(chat, role, text, agent=None):
    """Adds a message to the chat's rolling history (last HISTORY_MAX, each truncated)."""
    text = (text or "").strip()
    if len(text) > HISTORY_CHARS:
        text = text[:HISTORY_CHARS] + " […]"
    entry = {"role": role, "text": text}
    if agent:
        entry["agent"] = agent
    chat["history"] = (chat.get("history") or [])[-(HISTORY_MAX - 1):] + [entry]


def handoff_prompt(prev, history, last):
    """First message to the fallback agent: earlier messages as labeled context, then the
    user's message that the previous agent couldn't answer."""
    lines = [f"[Context handoff] You are taking over a Telegram conversation from {prev}, "
             "which hit its usage limit. The earlier messages are below for context only; "
             "don't reply to them."]
    if history:
        lines.append("\n=== Earlier conversation (oldest first) ===")
        for h in history:
            who = "User" if h.get("role") == "user" else (h.get("agent") or prev)
            lines.append(f"--- {who}:\n{h.get('text', '')}")
        lines.append("=== End of earlier conversation ===")
    else:
        lines.append("(No earlier messages were kept.)")
    if last:
        lines.append(f"\nThe user's latest message, not answered yet. Answer it now:\n\n{last}")
    else:
        lines.append("\nThere's no unanswered message. Reply in one short sentence that you're ready to continue.")
    return "\n".join(lines)


def labeled(agent, reply):
    """Show which agent answered when it isn't the default one."""
    return reply if agent == default_agent() else f"[{agent}] {reply}"


# --- Messages ----------------------------------------------------------------

UNKNOWN = "Unknown command, send /help."


def new_chat(agent=None):
    return {"agent": agent or default_agent(), "session": None}


def handle(tg, allowed, state, msg, turn=None):
    """Runs one message on the worker thread: a chat turn, a "Continue with <agent>" tap
    (command "fallback") or a scheduled task. Slash commands never get here: the main
    loop answers them (Bridge.command). turn: see Turn (left out in some tests)."""
    chat_id, text = msg["chat_id"], (msg.get("text") or "").strip()
    if str(msg.get("user_id")) not in allowed:
        log(f"ignored message from user {msg.get('user_id')}")
        return
    key = str(chat_id)
    turn = turn or Turn(key, "task" if msg.get("task") else "chat")
    agents = chat_agents()

    task = msg.get("task")
    if task:
        run_task(tg, agents, msg, task)
        return
    if msg.get("command") == "fallback":
        switch_agent(tg, state, key, msg, agents, turn)
        return
    if not text:
        return

    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            return
        chat = state.setdefault(key, new_chat())
        agent, session = chat["agent"], chat["session"]
    if agent not in agents:
        tg.send(chat_id, f"Agent '{agent}' can't chat. Use /new with one of: {', '.join(agents)}")
        return

    session, reply, limit = run_with_typing(tg, agent, session, text, msg, turn)
    # Worked out before committing (logged_in can take seconds), so the offer goes out right
    # after the commit and can't trail a /new that arrives in the meantime.
    fb = pick_fallback(agent, agents) if limit is not None and not turn.aborted else None
    with turn.lock:
        if turn.aborted:  # /new threw this turn away while it ran
            log(f"chat {key}: turn stopped by /new; nothing sent or saved")
            return
        turn.committed = True
        chat = state.setdefault(key, new_chat(agent))
        if session:
            chat["session"] = session
        if limit is not None:  # keep the unanswered message for "Continue with <fallback>"
            chat["stalled"] = {"text": text, "agent": agent, "resets": limit.get("resets")}
        else:
            chat.pop("stalled", None)  # answered: an old "Continue with" button is now stale
            remember(chat, "user", text)
            remember(chat, "assistant", reply, agent)
        save_state(state)
    if limit is not None:
        offer_fallback(tg, msg, agent, limit, fb)
        return
    tg.send(chat_id, labeled(agent, reply), reply_to=msg.get("message_id"))


def run_with_typing(tg, agent, session, text, msg, turn=None):
    """run_agent with a typing indicator."""
    stop = threading.Event()
    threading.Thread(target=tg.typing_while, args=(msg["chat_id"], stop), daemon=True).start()
    try:
        return run_agent(agent, session, text, msg["chat_id"], msg.get("user_id"), turn=turn)
    finally:
        stop.set()


def limit_note(agent, limit):
    resets = (limit or {}).get("resets")
    return f"{agent} hit its usage limit{f' (resets {resets})' if resets else ''}"


def no_fallback_reason(agent):
    configured = [a for a in fallback_agents() if a != agent]
    return (f"Fallback {', '.join(configured)} isn't available (not logged in?)." if configured else
            "No fallback agent is set up (agent_settings.chat_fallback).")


def offer_fallback(tg, msg, agent, limit, fb):
    """The agent hit its usage limit (the unanswered message is already kept as "stalled"):
    offer to continue with fb (pick_fallback's choice, or None)."""
    head = limit_note(agent, limit) + "."
    if fb:
        tg.send(msg["chat_id"], head, reply_to=msg.get("message_id"),
                buttons=[(f"Continue with {fb}", f"chat:fallback:{fb}"), ("Wait", "chat:wait")])
        return
    tg.send(msg["chat_id"], f"{head} {no_fallback_reason(agent)}", reply_to=msg.get("message_id"))


def switch_agent(tg, state, key, msg, agents, turn=None):
    """'Continue with <agent>' was tapped: new conversation with it, history as context,
    then the message the previous agent couldn't answer. A stale button (the stalled message
    was answered since, or /new reset the chat) changes nothing."""
    turn = turn or Turn(key)
    chat_id, agent = msg["chat_id"], msg.get("agent") or ""
    if agent not in agents:
        tg.send(chat_id, f"Agent '{agent}' can't chat here ({', '.join(agents)}).")
        return
    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            return
        old = state.get(key) or {}
        stalled = old.get("stalled")
        if stalled:
            prev = stalled.get("agent") or old.get("agent") or default_agent()
            history = list(old.get("history") or [])
            last = stalled.get("text")
            state[key] = {"agent": agent, "session": None, "history": list(history)}
            if old.get("new_at"):
                state[key]["new_at"] = old["new_at"]
            save_state(state)
        else:
            current = old.get("agent") or default_agent()
    if not stalled:
        tg.send(chat_id, "Nothing is waiting for an answer, so that button is out of date. "
                         f"Still chatting with {current}; /new <agent> switches.")
        return
    resets = stalled.get("resets")
    back = f"{prev} resets {resets}; " if resets else ""
    if turn.aborted:  # a /new came in since: don't announce a switch it already undid
        return
    tg.send(chat_id, f"Switched to {agent}, with the last {len(history)} messages as context. "
                     f"{back}/new {prev} switches back.")
    session, reply, limit = run_with_typing(tg, agent, None, handoff_prompt(prev, history, last), msg, turn)
    with turn.lock:
        if turn.aborted:
            log(f"chat {key}: handoff stopped by /new; nothing sent or saved")
            return
        turn.committed = True
        chat = state.setdefault(key, new_chat(agent))
        if session:
            chat["session"] = session
        if limit is not None:
            if last:
                chat["stalled"] = {"text": last, "agent": agent, "resets": limit.get("resets")}
        else:
            if last:
                remember(chat, "user", last)
            remember(chat, "assistant", reply, agent)
        save_state(state)
    tg.send(chat_id, labeled(agent, reply))


def older_than_new(state, key, turn):
    """True for a chat message or "Continue with" tap sent before the chat's latest /new
    (SQS can deliver it after the /new): it belongs to the thrown-away conversation."""
    new_at = (state.get(key) or {}).get("new_at") or 0
    if turn.sent and turn.sent < new_at:
        log(f"chat {key}: dropped a message sent before the latest /new")
        return True
    return False


def parse_new(text, agents):
    """'/new [agent] [message]' -> (agent or None, message or "")."""
    parts = text.split(None, 1)
    rest = parts[1].strip() if len(parts) > 1 else ""
    first = rest.split(None, 1)[0].lower() if rest else ""
    if first in agents:
        return first, rest[len(first):].strip()
    return None, rest


def new_conversation(state, key, text, agents, sent=0):
    """/new [agent] [message]: resets the chat (new conversation, no history, nothing stalled).
    The first word picks the agent only if it names one. Returns (agent, message or "").
    sent (the /new's SentTimestamp) is kept as the chat's "new_at" watermark: anything sent
    before it is dropped. The caller holds the state lock."""
    want, rest = parse_new(text, agents)
    if not want:
        current = (state.get(key) or {}).get("agent")
        want = current if current in agents else default_agent()
    state[key] = new_chat(want)
    if sent:
        state[key]["new_at"] = sent
    save_state(state)
    return want, rest


def agent_report(chat, agents):
    return (f"Agent: {chat.get('agent') or default_agent()}\n"
            f"Conversation: {chat.get('session') or '(new)'}\n"
            f"Available: {', '.join(agents) or 'none'}\n"
            f"Usage-limit fallback: {', '.join(fallback_agents()) or 'none'}\n"
            "Switch with /new <agent>.")


# Slash commands the bridge answers (name -> Bridge.cmd_<value>). The main loop answers all
# of them as soon as they arrive (Bridge.command), even while an agent turn runs, so none
# waits behind one. Anything else starting with "/" gets UNKNOWN at once. Only chat text,
# "Continue with" taps and scheduled tasks go to the worker. Which commands reach the bridge
# at all is the Lambda's table (COMMANDS in terraform/modules/wake-bot/src/handler.py).
#   new     resets the chat now: stops its running turn, drops its waiting messages
#   agent   reads chat state (under the lock, so it's right straight after /new)
#   report  local reads, well under a second: answered inline
#   slow    /usage asks the providers' usage APIs (up to ~10 s): its own short-lived thread
COMMANDS = {"new": "new", "agent": "agent", "host": "report", "jobs": "report", "job": "report",
            "stopjob": "report", "usage": "slow"}


def command_name(text):
    """'/Usage@my_bot now' -> 'usage'."""
    return text.split()[0].split("@")[0].lstrip("/").lower()


def fast_reply(text, bridge_note=None, chat_agent=None):
    cmd = "/" + command_name(text)
    if cmd == "/host":
        import host_status  # same directory; lazy, like dev_jobs below
        return host_status.report(bridge_note)
    if cmd == "/usage":
        import usage_limits  # same directory; lazy, so a bug there can't break chat
        return usage_limits.report(chat_agents(), current=chat_agent or default_agent(),
                                   fallbacks=fallback_agents(), tz_name=TIMEZONE)
    return job_command(text)


def job_command(text):
    """/jobs, /job <id>, /stopjob <id>: background dev jobs (lib/dev_jobs.py)."""
    import dev_jobs  # same directory; imported lazily so a job-module bug can't stop chat
    parts = text.split()
    cmd = "/" + command_name(text)
    try:
        if cmd == "/jobs":
            return dev_jobs.jobs_summary()
        if len(parts) < 2:
            return f"Usage: {cmd} <job id> (see /jobs)"
        if cmd == "/job":
            return dev_jobs.describe(dev_jobs.load_job(parts[1]), verbose=True)
        return dev_jobs.request_cancel(parts[1])
    except (ValueError, FileNotFoundError):
        return f"No job '{parts[1]}'. See /jobs."


def run_task(tg, agents, msg, task):
    """A scheduled task fired: fresh conversation, labeled reply. Agent "auto" (or none) is
    the default agent now, not when the task was created. If the agent hits its usage limit,
    the configured fallback runs it instead (no buttons: nobody is there to tap them)."""
    chat_id, prompt = msg["chat_id"], msg.get("text") or ""
    label = f"⏰ {task.get('id')} · {task.get('summary') or ''}".strip(" ·")
    pinned = task.get("agent")
    agent = default_agent() if pinned in (None, "", "auto") else pinned
    if agent not in agents:
        tg.send(chat_id, f"{label}\n\nCan't run: agent '{agent}' isn't available here ({', '.join(agents)}).")
        return
    log(f"running task {task.get('id')} with {agent}")
    _, reply, limit = run_agent(agent, None, prompt, chat_id, msg.get("user_id"))
    note = ""
    if limit is not None:
        hit = limit_note(agent, limit)
        fb = pick_fallback(agent, agents)
        if not fb:
            tg.send(chat_id, f"{label}\n\nDidn't run: {hit}. {no_fallback_reason(agent)}")
            return
        log(f"task {task.get('id')}: {agent} hit its limit, running on {fb}")
        _, reply, limit = run_agent(fb, None, prompt, chat_id, msg.get("user_id"))
        if limit is not None:
            tg.send(chat_id, f"{label}\n\nDidn't run: {hit}, and {limit_note(fb, limit)} too.")
            return
        note, agent = f" ({agent} hit its limit, ran on {fb})", fb
    tg.send(chat_id, f"{label}{note}\n\n{labeled(agent, reply)}")


# --- Main loop -----------------------------------------------------------------
# Two threads, so a long agent turn doesn't hold up commands like /host or /new:
#   main loop (Bridge.poll)  long-polls SQS. Slash commands (COMMANDS) are answered right
#                            away; chat text, "Continue with" taps and scheduled tasks are
#                            added to `pending`.
#   worker (Bridge.work)     runs pending messages one at a time, oldest first (by
#                            SQS SentTimestamp). One worker = one agent turn at a time:
#                            chat order is kept and the small host never runs two
#                            chat turns at once.
#
# /new (main thread) throws the chat's unfinished conversation away at once: it kills the
# running chat turn of that chat (provider_chat's process group; Turn.aborted makes the
# worker send and save nothing from it), drops that chat's waiting messages, and resets the
# chat state. Scheduled task runs aren't part of the conversation and are left alone.
# Chat state is shared by both threads, so it's only touched under `lock`. Lock order:
# `lock` before `cond`, never the other way round.
#
# SQS bookkeeping (the queue's visibility timeout is 60 s; only Receive/Delete are used):
#   - A pending message is NOT deleted while it waits. If the bridge stops (deploy
#     restart, crash), it becomes visible again and the next bridge runs it.
#   - While it waits it also becomes visible every 60 s and is received again. We
#     recognise it by MessageId and keep only the newest receipt handle (the one SQS
#     guarantees will delete it).
#   - The worker deletes a message just before running it, as before: a crash mid-turn
#     must not replay the prompt. Its MessageId goes into `done`, so a copy received in
#     the meantime is deleted and dropped instead of run twice.
#   - Commands are deleted on receipt, then answered. Exception: "/new <message>" stays in
#     SQS as the pending turn for <message> (if the bridge restarts first, the /new is simply
#     done again).

class Bridge:
    def __init__(self, tg, sqs_client, queue_url, allowed, state, marker_path=None, activity=None):
        self.tg, self.sqs, self.queue_url = tg, sqs_client, queue_url
        # idle_stop marker (None: don't keep one, e.g. tests); activity() -> the default
        # agent's last transcript write (epoch), snapshotted when a task is queued.
        self.marker_path, self.activity = marker_path, activity or (lambda: 0)
        self.marker = idle_stop.read_marker(marker_path) if marker_path else {}
        self.allowed = allowed          # replaced (not mutated) by main() on refresh
        self.state = state              # chat state: only under self.lock
        self.lock = threading.RLock()   # guards state (main thread: /new, /agent; worker: turns)
        self.pending = {}               # MessageId -> {"handle", "sent", "body"}
        self.done = collections.deque(maxlen=500)  # MessageIds already taken by the worker
        self.cond = threading.Condition()  # guards pending/done/current; wakes the worker
        self.current = None             # Turn the worker is running, or None
        self.busy_since = None          # monotonic start of the current worker message
        # A busy marker left by a restart or power-off mid-task (nothing runs yet in a new
        # process) has a stale human_at: fall back to the normal clock from now.
        with self.cond:
            self.mark(idle_stop.on_restart(self.marker, int(time.time())))

    def start(self):
        threading.Thread(target=self.work, name="agent-worker", daemon=True).start()

    # Main thread ------------------------------------------------------------

    def poll(self, wait=20):
        """One SQS long poll; dispatches whatever arrived."""
        r = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=10,
                                     WaitTimeSeconds=wait, AttributeNames=["SentTimestamp"])
        for m in r.get("Messages", []):
            self.dispatch(m)

    def run(self, refresh_allowed=None, stop=None, wait=20, backoff=5):
        """Main loop. Never lets an AWS/network error end the process: the worker may be
        in the middle of an agent turn whose message is already deleted, and exiting
        would lose it. Log, back off briefly, go on; only the worker decides a turn's fate."""
        refreshed = time.monotonic()
        while not (stop and stop.is_set()):
            try:
                if refresh_allowed and time.monotonic() - refreshed > 300:
                    refreshed = time.monotonic()
                    refresh_allowed()
                self.poll(wait)
            except Exception as e:  # noqa: BLE001
                log(f"poll error (retrying in {backoff} s): {e!r}")
                time.sleep(backoff)

    def dispatch(self, m):
        mid, receipt = m["MessageId"], m["ReceiptHandle"]
        with self.cond:
            if mid in self.done:  # re-delivered after the worker took it
                self.delete(receipt)
                return
            if mid in self.pending:  # still waiting: just remember the newest handle
                self.pending[mid]["handle"] = receipt
                return
        try:
            body = json.loads(m["Body"])
        except ValueError:
            log(f"dropping unreadable message {mid}")
            self.delete(receipt)
            return
        sent = int((m.get("Attributes") or {}).get("SentTimestamp") or 0)
        text = (body.get("text") or "").strip()
        task = body.get("task")
        if task:
            activity = self.activity()  # outside the lock: runs provider.sh
        elif str(body.get("user_id")) in self.allowed:
            with self.cond:
                self.mark(idle_stop.on_owner(self.marker, int(time.time())))
        if not task and text.startswith("/"):
            try:
                self.command(body, text, mid, receipt, sent)
            except Exception as e:  # noqa: BLE001
                log(f"error answering {text.split()[0]}: {e!r}")
            return
        with self.cond:
            self.pending[mid] = {"handle": receipt, "sent": sent, "body": body}
            if task:
                self.mark(idle_stop.on_task_queued(self.marker, task.get("id"), activity, int(time.time())))
            self.cond.notify()

    def mark(self, marker):
        """Saves the idle_stop marker. Call with self.cond held, so the main thread and the
        worker write it in order."""
        if marker == self.marker:
            return
        self.marker = marker
        if self.marker_path:
            try:
                idle_stop.write_marker(self.marker_path, marker)
            except OSError as e:
                log(f"couldn't write {self.marker_path}: {e!r}")

    def command(self, body, text, mid, receipt, sent):
        """A slash command: answered now, never queued behind an agent turn."""
        if str(body.get("user_id")) not in self.allowed:
            self.delete(receipt)
            log(f"ignored command from user {body.get('user_id')}")
            return
        how = COMMANDS.get(command_name(text))
        if how == "new":
            self.cmd_new(body, text, mid, receipt, sent)
            return
        self.delete(receipt)
        if how is None:
            self.tg.send(body["chat_id"], UNKNOWN)
            return
        getattr(self, f"cmd_{how}")(body["chat_id"], text)

    def chat_copy(self, chat_id):
        with self.lock:
            return dict(self.state.get(str(chat_id)) or {})

    def cmd_agent(self, chat_id, text):
        self.tg.send(chat_id, agent_report(self.chat_copy(chat_id), chat_agents()))

    def cmd_report(self, chat_id, text):
        self.answer_fast(chat_id, text, self.bridge_note(), self.chat_copy(chat_id).get("agent"))

    def cmd_slow(self, chat_id, text):
        args = (chat_id, text, self.bridge_note(), self.chat_copy(chat_id).get("agent"))
        threading.Thread(target=self.answer_fast, args=args, daemon=True).start()

    def cmd_new(self, body, text, mid, receipt, sent):
        """/new [agent] [message]: one conversation per chat, so this throws away whatever is
        unfinished right now: the chat's running turn and its waiting messages (sent before
        this /new). Scheduled task runs and dev jobs aren't touched."""
        chat_id = body["chat_id"]
        key, agents, dropped, stopped = str(chat_id), chat_agents(), [], False
        with self.lock:
            new_at = (self.state.get(key) or {}).get("new_at") or 0
            if sent and sent <= new_at:
                # Older than the chat's latest /new (SQS reordering), or this very /new again
                # after a bridge restart: never reset a conversation a newer message started.
                # A repeated "/new <message>" whose message hasn't run yet still queues it.
                rest = parse_new(text, agents)[1] if sent == new_at else ""
                if rest:
                    with self.cond:
                        self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest)}
                        self.cond.notify()
                else:
                    self.delete(receipt)
                log(f"chat {key}: ignored a /new {'already applied' if sent == new_at else 'older than the latest'}")
                return
            with self.cond:
                cur = self.current
                if cur and cur.key == key and cur.kind == "chat" and not cur.committed:
                    cur.abort()
                    if cur.sent <= sent:
                        stopped = True
                    else:
                        # Sent after this /new but received first (SQS doesn't keep order):
                        # it belongs to the new conversation, so run it again there. Its SQS
                        # message is already deleted, so this copy lives in memory only.
                        self.pending[f"rerun-{mid}"] = {"handle": None, "sent": cur.sent, "body": cur.body}
                        self.cond.notify()
                for other, item in list(self.pending.items()):
                    b = item["body"]
                    if str(b.get("chat_id")) == key and not b.get("task") and item["sent"] <= sent:
                        del self.pending[other]
                        self.done.append(other)
                        dropped.append(item["handle"])
            want, rest = new_conversation(self.state, key, text, agents, sent)
            if rest:  # the message after /new is the conversation's first turn
                with self.cond:
                    self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest)}
                    self.cond.notify()
        for h in dropped:
            if h:  # None: an in-memory re-run (see above), nothing in SQS
                self.delete(h)
        if not rest:
            self.delete(receipt)
        reply = f"New conversation with {want}."
        if stopped:
            reply += " Stopped the unfinished reply."
        if dropped:
            reply += f" Dropped {len(dropped)} waiting message{'s' if len(dropped) > 1 else ''}."
        log(f"chat {key}: /new with {want}{', stopped a turn' if stopped else ''}"
            f"{f', dropped {len(dropped)}' if dropped else ''}")
        self.tg.send(chat_id, reply)

    def answer_fast(self, chat_id, text, note, agent):
        try:
            self.tg.send(chat_id, fast_reply(text, note, agent))
        except Exception as e:  # noqa: BLE001
            log(f"error answering {text.split()[0]}: {e!r}")

    def bridge_note(self):
        """One line for /host about the chat queue (read without the lock: display only)."""
        waiting = len(self.pending)
        busy = self.busy_since
        if busy is None:
            return f"Chat: idle{f', {waiting} waiting' if waiting else ''}"
        mins = int((time.monotonic() - busy) // 60)
        return f"Chat: agent turn running {mins}m{f', {waiting} waiting' if waiting else ''}"

    def delete(self, receipt):
        try:
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=receipt)
        except Exception as e:  # noqa: BLE001
            log(f"sqs delete failed: {e!r}")

    # Worker thread ----------------------------------------------------------

    def next_message(self):
        """Blocks until something is pending; takes the oldest one as the current Turn."""
        with self.cond:
            while not self.pending:
                self.cond.wait()
            mid = min(self.pending, key=lambda k: self.pending[k]["sent"])  # dicts keep arrival order on ties
            item = self.pending.pop(mid)
            self.done.append(mid)
            body = item["body"]
            self.current = Turn(str(body.get("chat_id")), "task" if body.get("task") else "chat", self.lock,
                                item["sent"], body)
            self.busy_since = time.monotonic()
            return item, self.current

    def work(self):
        while True:
            item, turn = self.next_message()
            # Delete first: a crash mid-run shouldn't replay the prompt to the agent.
            if item["handle"]:
                self.delete(item["handle"])
            try:
                handle(self.tg, self.allowed, self.state, item["body"], turn)
            except Exception as e:  # noqa: BLE001
                log(f"error handling message: {e!r}")
            finally:
                with self.cond:
                    self.current = None
                    self.busy_since = None
                    task = item["body"].get("task") or {}
                    self.mark(idle_stop.on_turn_done(self.marker, turn.kind, task.get("id"),
                                                     not self.pending, int(time.time())))


def main():
    global TIMEZONE
    cfg = load_chat_config()
    if not cfg:
        log(f"no /{RA_NAME}/chat parameter (wake bot not deployed); idling")
        time.sleep(600)
        return 0
    TIMEZONE = cfg.get("timezone") or "UTC"
    token = ssm.get_parameter(Name=cfg["bot_token_parameter"], WithDecryption=True)["Parameter"]["Value"]
    bridge = Bridge(Telegram(token), sqs, cfg["queue_url"],
                    {str(u) for u in cfg.get("telegram_user_ids", [])}, load_state(),
                    marker_path=idle_stop.MARKER, activity=agent_activity)
    bridge.start()
    log(f"bridge up: queue {cfg['queue_url']}, agents {chat_agents()}, default {default_agent()}")

    def refresh_allowed():
        # Picks up allowlist changes from `make apply` without a restart.
        bridge.allowed = {str(u) for u in (load_chat_config() or cfg).get("telegram_user_ids", [])}

    bridge.run(refresh_allowed)


if __name__ == "__main__":
    sys.exit(main())
