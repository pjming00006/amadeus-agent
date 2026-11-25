#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd).

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages,
runs the chosen agent headless, and replies through the Bot API. Outbound
traffic only; no inbound ports.

Each Telegram chat has a current agent (any provider whose provider.sh defines
provider_chat) and a conversation ID, so follow-up messages continue the same
conversation until /new.

Commands the bridge owns (/host, /usage, /jobs, /job, /stopjob) are answered straight
away, even while an agent turn runs; agent work runs in one worker thread in
message order (see "Main loop" below).

Scheduled tasks arrive on the same queue with a "task" field; each run gets a
fresh conversation with the task's agent and the reply is labeled with the task.

Usage-limit fallback: each chat keeps its last HISTORY_MAX messages (truncated) in
the state file. When an agent's reply says "limited", and agent_settings.chat_fallback
names a provider that can chat and is logged in, the bridge offers "Continue with
<fallback>" / "Wait" buttons. The tap reaches the wake-bot Lambda, which queues a
{"command": "fallback", "agent": ...} message; the bridge then starts a new
conversation with that agent, hands over the history (labeled as context) plus the
unanswered message, and answers. /new <agent> switches back.

provider_chat contract (in host/providers/<name>/provider.sh):
  provider_chat [CONVERSATION_ID]   message on stdin; prints one JSON line:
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
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

import boto3

import agent_memory  # same directory

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
RA_NAME = os.environ.get("RA_NAME", "remote-agent")
HOST_CONFIG = pathlib.Path("/etc/remote-agent/config.json")
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
RUN_TIMEOUT = 30 * 60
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

def instructions(agent=None):
    """lib/agent-tasks.md filled in, plus the shared-memory section (lib/agent-memory.md,
    with the current ~/agent-memory/MEMORY.md) for agents without native memory."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(TIMEZONE))
    except Exception:  # noqa: BLE001
        now = datetime.now()
    text = (INSTRUCTIONS.read_text().replace("{TIMEZONE}", TIMEZONE)
            .replace("{NOW}", now.strftime("%A %Y-%m-%d %H:%M")))
    return agent_memory.with_memory(agent, text) if agent else text


def run_agent(agent, session, text, chat_id=None, user_id=None):
    """One provider_chat turn -> (session_id, reply text, limit). limit is None, or
    {"resets": "<text>"|None} when the provider reported its usage limit."""
    script = (
        "set -euo pipefail; "
        f". '{RA_ROOT}/lib/common.sh'; . '{RA_ROOT}/providers/{agent}/provider.sh'; "
        'cd ~; provider_chat "$1"'
    )
    try:
        env = dict(os.environ, RA_INSTRUCTIONS=instructions(agent), RA_AGENT=agent,
                   RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""))
        p = subprocess.run(["bash", "-c", script, "_", session or ""], input=text, capture_output=True,
                           text=True, errors="replace", timeout=RUN_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return None, f"{agent} took longer than {RUN_TIMEOUT // 60} min and was stopped.", None
    return parse_reply(agent, p.returncode, p.stdout, p.stderr)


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
    return out.get("session_id"), out.get("text") or "", limit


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

def handle(tg, allowed, state, msg):
    chat_id, text = msg["chat_id"], (msg.get("text") or "").strip()
    if str(msg.get("user_id")) not in allowed:
        log(f"ignored message from user {msg.get('user_id')}")
        return
    key = str(chat_id)
    chat = state.setdefault(key, {"agent": default_agent(), "session": None})
    agents = chat_agents()

    task = msg.get("task")
    if task:
        run_task(tg, agents, msg, task)
        return
    if msg.get("command") == "fallback":
        switch_agent(tg, state, key, msg, agents)
        return

    command = text.startswith("/")
    if re.match(r"^/new(@\w+)?(\s|$)", text):
        # /new [agent] [message]: the first word picks the agent only if it names one.
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        first = rest.split(None, 1)[0].lower() if rest else ""
        if first in agents:
            want, rest = first, rest[len(first):].strip()
        else:
            want = chat["agent"] if chat["agent"] in agents else default_agent()
        chat = state[key] = {"agent": want, "session": None}
        save_state(state)
        if not rest:
            tg.send(chat_id, f"New conversation with {want}.")
            return
        text, command = rest, False
    if command and FAST_COMMAND.match(text):  # normally answered by the main loop already
        tg.send(chat_id, fast_reply(text, chat_agent=chat["agent"]))
        return
    if command and text.startswith("/agent"):
        tg.send(chat_id, f"Agent: {chat['agent']}\nConversation: {chat['session'] or '(new)'}\n"
                         f"Available: {', '.join(agents) or 'none'}\n"
                         f"Usage-limit fallback: {', '.join(fallback_agents()) or 'none'}\n"
                         "Switch with /new <agent>.")
        return
    if command:
        tg.send(chat_id, "Unknown command. Send /help.")
        return
    if chat["agent"] not in agents:
        tg.send(chat_id, f"Agent '{chat['agent']}' can't chat. Use /new with one of: {', '.join(agents)}")
        return

    agent = chat["agent"]
    session, reply, limit = turn(tg, agent, chat["session"], text, msg)
    if session:
        chat["session"] = session
    if limit is not None:
        offer_fallback(tg, state, chat, msg, text, limit)
        return
    chat.pop("stalled", None)  # answered normally: an old "Continue with" button is now stale
    remember(chat, "user", text)
    remember(chat, "assistant", reply, agent)
    save_state(state)
    tg.send(chat_id, labeled(agent, reply), reply_to=msg.get("message_id"))


def turn(tg, agent, session, text, msg):
    """run_agent with a typing indicator."""
    stop = threading.Event()
    threading.Thread(target=tg.typing_while, args=(msg["chat_id"], stop), daemon=True).start()
    try:
        return run_agent(agent, session, text, msg["chat_id"], msg.get("user_id"))
    finally:
        stop.set()


def offer_fallback(tg, state, chat, msg, text, limit):
    """The agent hit its usage limit: keep the unanswered message and offer the fallback."""
    agent, resets = chat["agent"], limit.get("resets")
    chat["stalled"] = {"text": text, "agent": agent, "resets": resets}
    save_state(state)
    head = f"{agent} hit its usage limit{f' (resets {resets})' if resets else ''}."
    fb = pick_fallback(agent, chat_agents())
    if fb:
        tg.send(msg["chat_id"], head, reply_to=msg.get("message_id"),
                buttons=[(f"Continue with {fb}", f"chat:fallback:{fb}"), ("Wait", "chat:wait")])
        return
    configured = [a for a in fallback_agents() if a != agent]
    hint = (f"Fallback {', '.join(configured)} isn't available (not logged in?)." if configured else
            "No fallback agent is set up (agent_settings.chat_fallback).")
    tg.send(msg["chat_id"], f"{head} {hint}", reply_to=msg.get("message_id"))


def switch_agent(tg, state, key, msg, agents):
    """'Continue with <agent>' was tapped: new conversation with it, history as context,
    then the message the previous agent couldn't answer. A stale button (the stalled message
    was answered since, or /new reset the chat) changes nothing."""
    chat_id, agent = msg["chat_id"], msg.get("agent") or ""
    old = state.get(key) or {}
    if agent not in agents:
        tg.send(chat_id, f"Agent '{agent}' can't chat here ({', '.join(agents)}).")
        return
    stalled = old.get("stalled")
    if not stalled:
        current = old.get("agent") or default_agent()
        tg.send(chat_id, "Nothing is waiting for an answer, so that button is out of date. "
                         f"Still chatting with {current}; /new <agent> switches.")
        return
    prev = stalled.get("agent") or old.get("agent") or default_agent()
    history = old.get("history") or []
    last = stalled.get("text")
    chat = state[key] = {"agent": agent, "session": None, "history": list(history)}
    save_state(state)
    resets = stalled.get("resets")
    back = f"{prev} resets {resets}; " if resets else ""
    tg.send(chat_id, f"Switched to {agent}, with the last {len(history)} messages as context. "
                     f"{back}/new {prev} switches back.")
    session, reply, limit = turn(tg, agent, None, handoff_prompt(prev, history, last), msg)
    if session:
        chat["session"] = session
    if limit is not None:
        if last:
            chat["stalled"] = {"text": last, "agent": agent, "resets": limit.get("resets")}
        save_state(state)
        tg.send(chat_id, labeled(agent, reply))
        return
    if last:
        remember(chat, "user", last)
    remember(chat, "assistant", reply, agent)
    save_state(state)
    tg.send(chat_id, labeled(agent, reply))


# Commands the bridge answers itself, straight from the main loop (Bridge.dispatch),
# even while an agent turn is running: they only read local state and finish in
# well under a second. /usage asks the providers' usage APIs (up to ~10 s), so it's
# answered on a short-lived thread of its own to keep the main loop polling. /new and /agent stay in the ordered worker queue because
# they belong to the conversation (/agent after /new must show the new agent).
FAST_COMMAND = re.compile(r"^/(host|usage|jobs|job|stopjob)(@\w+)?(\s|$)")


def fast_reply(text, bridge_note=None, chat_agent=None):
    cmd = text.split()[0].split("@")[0]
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
    cmd = parts[0].split("@")[0]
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
    """A scheduled task fired: fresh conversation with the task's agent, labeled reply."""
    chat_id = msg["chat_id"]
    label = f"⏰ {task.get('id')} · {task.get('summary') or ''}".strip(" ·")
    agent = task.get("agent") or default_agent()
    if agent not in agents:
        tg.send(chat_id, f"{label}\n\nCan't run: agent '{agent}' isn't available here ({', '.join(agents)}).")
        return
    log(f"running task {task.get('id')} with {agent}")
    _, reply, _ = run_agent(agent, None, msg.get("text") or "", chat_id, msg.get("user_id"))
    tg.send(chat_id, f"{label}\n\n{reply}")


# --- Main loop -----------------------------------------------------------------
# Two threads, so a long agent turn doesn't hold up commands like /host:
#   main loop (Bridge.poll)  long-polls SQS. FAST_COMMANDs are answered right away;
#                            everything else (chat, /new, /agent, tasks) is added to
#                            `pending`.
#   worker (Bridge.work)     runs pending messages one at a time, oldest first (by
#                            SQS SentTimestamp). One worker = one agent turn at a time:
#                            chat order is kept and the small host never runs two
#                            chat turns at once.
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
#   - Fast commands are deleted on receipt, then answered.

class Bridge:
    def __init__(self, tg, sqs_client, queue_url, allowed, state):
        self.tg, self.sqs, self.queue_url = tg, sqs_client, queue_url
        self.allowed = allowed          # replaced (not mutated) by main() on refresh
        self.state = state              # chat state: only the worker touches it
        self.pending = {}               # MessageId -> {"handle", "sent", "body"}
        self.done = collections.deque(maxlen=500)  # MessageIds already taken by the worker
        self.cond = threading.Condition()  # guards pending/done; wakes the worker
        self.busy_since = None          # monotonic start of the current worker message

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
        text = (body.get("text") or "").strip()
        if not body.get("task") and FAST_COMMAND.match(text):
            self.delete(receipt)
            if str(body.get("user_id")) not in self.allowed:
                log(f"ignored command from user {body.get('user_id')}")
                return
            chat = self.state.get(str(body["chat_id"])) or {}  # read-only, display only
            args = (body["chat_id"], text, self.bridge_note(), chat.get("agent"))
            if text.split()[0].split("@")[0] == "/usage":
                threading.Thread(target=self.answer_fast, args=args, daemon=True).start()
            else:
                self.answer_fast(*args)
            return
        sent = int((m.get("Attributes") or {}).get("SentTimestamp") or 0)
        with self.cond:
            self.pending[mid] = {"handle": receipt, "sent": sent, "body": body}
            self.cond.notify()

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
        """Blocks until something is pending; takes the oldest one."""
        with self.cond:
            while not self.pending:
                self.cond.wait()
            mid = min(self.pending, key=lambda k: self.pending[k]["sent"])  # dicts keep arrival order on ties
            item = self.pending.pop(mid)
            self.done.append(mid)
            self.busy_since = time.monotonic()
        return item

    def work(self):
        while True:
            item = self.next_message()
            # Delete first: a crash mid-run shouldn't replay the prompt to the agent.
            self.delete(item["handle"])
            try:
                handle(self.tg, self.allowed, self.state, item["body"])
            except Exception as e:  # noqa: BLE001
                log(f"error handling message: {e!r}")
            finally:
                self.busy_since = None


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
                    {str(u) for u in cfg.get("telegram_user_ids", [])}, load_state())
    bridge.start()
    log(f"bridge up: queue {cfg['queue_url']}, agents {chat_agents()}, default {default_agent()}")

    def refresh_allowed():
        # Picks up allowlist changes from `make apply` without a restart.
        bridge.allowed = {str(u) for u in (load_chat_config() or cfg).get("telegram_user_ids", [])}

    bridge.run(refresh_allowed)


if __name__ == "__main__":
    sys.exit(main())
