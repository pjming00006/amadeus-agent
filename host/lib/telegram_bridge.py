#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd).

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages,
runs the chosen agent headless, and replies through the Bot API. Outbound
traffic only; no inbound ports.

Each Telegram chat has its own agent (any provider whose provider.sh defines provider_chat),
account (main | alt, lib/accounts.py) and conversation ID, so follow-up messages continue
the same conversation until /new. Chats are independent: one can talk to claude/personal while
another talks to claude/work. /new [agent] [account] picks both (lib/chat_selection.py).

Slash commands (COMMANDS: /new, /agent, /host, /usage, /jobs, /job, /stopjob) are
answered straight away, even while an agent turn runs; /new also throws away the
chat's unfinished turn. Agent work runs in one worker thread in message order (see
"Main loop" below). Every message to an agent starts with a fresh "[Now: …]" line.

Scheduled tasks arrive on the same queue with a "task" field; each run gets a
fresh conversation and the reply is labeled with the task. Agent "auto" means the
default agent at run time; if the agent hits its usage limit, the fallback runs it.
The run gets RA_TASK_KIND (task | followup: agent-tasks refuses a follow-up from a follow-up's
run, so they can't chain). A run whose whole reply is NO_UPDATE sends nothing (logged only):
"nothing changed" for follow-ups and tasks that report only changes.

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

Accounts (lib/accounts.py): every turn runs on the chat's account, set by /new and kept in the
chat state, so a conversation never changes account. The usage-limit fallback runs on the same
account when the fallback provider has it (else personal, and then without the history; tasks never
leave their account).
Scheduled tasks run on the account they were created with (task "account", default main).
Replies on a alt account are labeled "[claude (alt)]".

Email/Drive share approvals, /sendas taps and status requests (signed by the Lambda) go to lib/email_relay.py.

Files ("file": photo/document metadata): lib/telegram_files.py; an album's photos (same
"media_group_id") run as one turn: lib/chat_album.py. Replies/quotes ("reply_to"): lib/telegram_reply.py.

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
    RA_CHAT_ID, RA_USER_ID, RA_AGENT   used by the agent-tasks and tg-send tools
    RA_TASK_KIND      scheduled-task runs only: "task" or "followup" (agent-tasks: no follow-up chains)
    RA_IMAGES         paths (one per line) of images sent with this message, for CLIs with an image flag
    RA_TRACE_ID       the request's trace id (lib/tracing.py): inherited by the agent's commands, kept by
                      sudo for the ra-* tools (their action events carry it)
  The JSON line may also carry "metrics" ({model, duration_ms, num_turns, total_cost_usd, usage}): the
  bridge writes one turn trace event per call (lib/tracing.py, docs/ARCHITECTURE.md "Tracing").
"""

import collections
import json
import pathlib
import re
import subprocess
import sys
import threading
import time

import boto3

import accounts  # same directory
import agent_memory  # same directory
import chat_album  # same directory
import chat_selection  # same directory
from chat_reply import NO_UPDATE, NOW_LINE, no_update, parse_reply, usage_limit  # noqa: F401  (same directory)
from chat_turn import Turn, collect, kill_group  # noqa: F401  (same directory)
from chat_history import HISTORY_CHARS, HISTORY_MAX, handoff_prompt, remember  # noqa: F401  (same directory)
import email_relay  # same directory
import host_config  # same directory
import idle_stop  # same directory
import telegram_files, telegram_reply  # noqa: E401  (same directory)
import tracing  # same directory
from telegram_api import TG_LIMIT, Telegram  # noqa: F401  (same directory; dev_jobs uses tb.Telegram)

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
RA_NAME = host_config.ra_name()
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
RUN_TIMEOUT = 30 * 60
KILL_WAIT = 10  # after killing provider_chat, wait at most this long for its output pipes to close
INSTRUCTIONS = RA_ROOT / "lib/agent-tasks.md"
TIMEZONE = "UTC"  # replaced from the chat config at startup

ssm = boto3.client("ssm")
sqs = boto3.client("sqs")
log = host_config.log


def load_chat_config():
    try:
        v = ssm.get_parameter(Name=f"/{RA_NAME}/chat")["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return None
    return json.loads(v)


def default_agent():
    return host_config.default_agent()


def fallback_agents():
    """agent_settings.chat_fallback: providers to offer when an agent hits its usage limit."""
    return host_config.chat_fallback()


def logged_in(agent, account=accounts.DEFAULT):
    """provider_status exits 0 when the provider's account is logged in."""
    return accounts.logged_in(agent, account)


def pick_fallback(current, agents, account=accounts.DEFAULT, same_account=False):
    """First configured fallback that isn't the current agent, can chat and is logged in on
    account (or main, when it has only that; never with same_account, for unattended
    task runs). -> (agent, account) or (None, None)."""
    for a in fallback_agents():
        if a != current and a in agents:
            acct = accounts.pick(a, account)
            if same_account and acct != account:
                continue
            if logged_in(a, acct):
                return a, acct
    return None, None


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
    host_config.write_json(STATE_FILE, state, indent=1)


# --- Agent -------------------------------------------------------------------

def now_text():
    return telegram_files.local_now(TIMEZONE).strftime("%A %Y-%m-%d %H:%M")


def agent_features(agent):
    return telegram_files.provider_features(RA_ROOT, agent)  # optional provider_features, as a set


def instructions(agent=None):
    """lib/agent-tasks.md filled in, plus lib/agent-memory.md (+ MEMORY.md) for agents without native memory."""
    text = (INSTRUCTIONS.read_text().replace("{TIMEZONE}", TIMEZONE).replace("{NOW}", now_text())
            .replace("{FILES_DIR}", str(telegram_files.FILES_DIR)))
    return agent_memory.with_memory(agent, text) if agent else text


def with_now(text):
    """Every message to an agent starts with a fresh "[Now: …]" line. RA_INSTRUCTIONS has
    {NOW} too, but some CLIs apply instructions only when a conversation starts (codex's
    developer_instructions), so on a resumed conversation the agent would see the time the
    conversation began and get "today" or "in an hour" wrong."""
    return f"[Now: {now_text()} {TIMEZONE}]\n{text}"


def run_agent(agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None, trace=None,
              task_kind=None):
    """One provider_chat turn -> (session_id, reply text, limit). limit is None, or
    {"resets": "<text>"|None} when the provider reported its usage limit.
    provider_chat runs in its own process group, so turn.abort() can stop all of it. images: RA_IMAGES.
    account: lib/accounts.py account (default main).
    trace: {"trace_id", "entry" (telegram | scheduled), "fallback", "attachments", "task_id"}; the
    trace id goes to the agent as RA_TRACE_ID (a new one when missing) and one turn event is written.
    task_kind: RA_TASK_KIND for a scheduled-task run (task | followup); unset for chat turns."""
    trace = dict(trace or {}, provider=agent, account=account or accounts.DEFAULT, message_chars=len(text or ""))
    trace["trace_id"] = tracing.valid_trace_id(trace.get("trace_id")) or tracing.new_trace_id()
    trace.setdefault("attachments", len(images or ()))
    started = time.monotonic()
    result, outcome, reason, out = _run_agent(agent, session, text, chat_id, user_id, turn, images, account,
                                              trace["trace_id"], task_kind)
    tracing.write_bridge_turn(trace, result[0], outcome, reason, out, started)
    return result


def _run_agent(agent, session, text, chat_id, user_id, turn, images, account, trace_id, task_kind=None):
    """run_agent's work -> ((session_id, reply, limit), outcome, reason, stdout) for the turn event."""
    script = (
        "set -euo pipefail; "
        f". '{RA_ROOT}/lib/common.sh'; . '{RA_ROOT}/providers/{agent}/provider.sh'; "
        'cd ~; provider_chat "$1"'
    )
    try:
        env = accounts.env(agent, account or accounts.DEFAULT)
    except ValueError as e:
        return (None, f"{agent} couldn't start: {e}", None), "error", "start_failed", ""
    env.update(RA_INSTRUCTIONS=instructions(agent), RA_AGENT=agent, RA_TRACE_ID=trace_id,
               RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""), RA_IMAGES="\n".join(images))
    env.pop("RA_TASK_KIND", None)
    if task_kind:
        env["RA_TASK_KIND"] = task_kind
    try:
        p = subprocess.Popen(["bash", "-c", script, "_", session or ""], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                             env=env, start_new_session=True)
    except OSError as e:
        return (None, f"{agent} couldn't start: {e}", None), "error", "start_failed", ""
    if turn:
        turn.started(p)
    out, err, timed_out = collect(p, with_now(text), turn, RUN_TIMEOUT, KILL_WAIT)
    if turn and turn.aborted:
        return (None, "", None), "aborted", "new", out
    if timed_out:
        return (None, f"{agent} took longer than {RUN_TIMEOUT // 60} min and was stopped.", None), "error", \
            "timeout", out
    result = parse_reply(agent, p.returncode, out, err)
    return (result, *tracing.reply_outcome(out, result[2] is not None), out)


def labeled(agent, reply, account=None):
    """Show which agent answered when it isn't the default one, or not on the main account."""
    if account and account != accounts.DEFAULT:
        return f"[{accounts.label(agent, account)}] {reply}"
    return reply if agent == default_agent() else f"[{agent}] {reply}"


# --- Messages ----------------------------------------------------------------

UNKNOWN = "Unknown command, send /help."


def chat_account(chat):
    """The chat's account (lib/chat_selection.py), with this module's default agent."""
    return chat_selection.chat_account(chat, default_agent())


def new_chat(agent=None, account=accounts.DEFAULT):
    return {"agent": agent or default_agent(), "account": account, "session": None}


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
    file = msg.get("file") if isinstance(msg.get("file"), dict) else None
    files = [f for f in msg.get("files") or [] if isinstance(f, dict)] or ([file] if file else [])  # album
    file = files[0] if files else None
    if not text and not file:
        return

    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            return
        chat = state.setdefault(key, new_chat())
        agent, session, account = chat["agent"], chat["session"], chat_account(chat)
    # An album is photos or documents only (Telegram doesn't mix them), so one feature covers it.
    images, need = [], (telegram_files.needed_feature(file) if file else None)
    if file:
        now = telegram_files.local_now(TIMEZONE)
        text, images = telegram_files.receive_many(tg, msg, files, text, agent, agents, agent_features, now)
        if text is None:
            return
    text, brief = telegram_reply.prompt_and_brief(text, msg.get("reply_to"), agents)  # context, never a command
    if agent not in agents:
        tg.send(chat_id, f"Agent '{agent}' can't chat. Use /new with one of: {', '.join(agents)}")
        return

    trace = {"trace_id": tracing.new_trace_id(), "entry": "telegram", "attachments": len(files)}
    session, reply, limit = run_with_typing(tg, agent, session, text, msg, turn, images, account, trace)
    # Worked out before committing (logged_in can take seconds), so the offer goes out right
    # after the commit and can't trail a /new that arrives in the meantime.
    fb = pick_fallback(agent, agents, account) if limit is not None and not turn.aborted else (None, None)
    with turn.lock:
        if turn.aborted:  # /new threw this turn away while it ran
            log(f"chat {key}: turn stopped by /new; nothing sent or saved")
            return
        turn.committed = True
        chat = state.setdefault(key, new_chat(agent, account))
        if session:
            chat["session"], chat["account"] = session, account
        if limit is not None:  # keep the unanswered message (and its file) for "Continue with <fallback>"
            chat["stalled"] = {"text": text, "agent": agent, "resets": limit.get("resets"), "images": images,
                               "need": need, "brief": brief}
        else:
            chat.pop("stalled", None)  # answered: an old "Continue with" button is now stale
            remember(chat, "user", brief)
            remember(chat, "assistant", reply, agent)
        save_state(state)
    if limit is not None:
        offer_fallback(tg, msg, agent, limit, fb, account)
        return
    tg.send(chat_id, labeled(agent, reply, account), reply_to=msg.get("message_id"), markdown=True)


def run_with_typing(tg, agent, session, text, msg, turn=None, images=(), account=None, trace=None):
    """run_agent with a typing indicator."""
    stop = threading.Event()
    threading.Thread(target=tg.typing_while, args=(msg["chat_id"], stop), daemon=True).start()
    try:
        extra = {"images": images} if images else {}
        if account:
            extra["account"] = account
        if trace:
            extra["trace"] = trace
        return run_agent(agent, session, text, msg["chat_id"], msg.get("user_id"), turn=turn, **extra)
    finally:
        stop.set()


def limit_note(agent, limit):
    resets = (limit or {}).get("resets")
    return f"{agent} hit its usage limit{f' (resets {resets})' if resets else ''}"


def no_fallback_reason(agent):
    configured = [a for a in fallback_agents() if a != agent]
    return (f"Fallback {', '.join(configured)} isn't available (not logged in?)." if configured else
            "No fallback agent is set up (agent_settings.chat_fallback).")


def offer_fallback(tg, msg, agent, limit, fb, account=accounts.DEFAULT):
    """The agent hit its usage limit (the unanswered message is already kept as "stalled"):
    offer to continue with fb (pick_fallback's (agent, account), or (None, None)). The button
    carries only the agent (the tap re-picks the account from the chat's when it's handled);
    its text names the account when it isn't the chat's own, so leaving it is a visible choice."""
    head = limit_note(agent, limit) + "."
    fb, fb_account = fb
    if fb:
        text = f"Continue with {fb}" if fb_account == account else f"Continue with {accounts.label(fb, fb_account)}"
        tg.send(msg["chat_id"], head, reply_to=msg.get("message_id"),
                buttons=[(text, f"chat:fallback:{fb}"), ("Wait", "chat:wait")])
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
        stalled, current = old.get("stalled"), old.get("agent") or default_agent()
        old_account = chat_account(old)
        account = accounts.pick(agent, old_account)
        need = (stalled or {}).get("need")
        refused = need if need and need not in agent_features(agent) else None  # its file is unreadable there
        if stalled and not refused:
            prev = stalled.get("agent") or old.get("agent") or default_agent()
            # History goes only to the same kind of account it was written on (main vs alt).
            same = account == old_account
            history = list(old.get("history") or []) if same else []
            last = stalled.get("text")
            state[key] = dict(new_chat(agent, account), history=list(history))
            if old.get("new_at"):
                state[key]["new_at"] = old["new_at"]
            save_state(state)
    if refused:
        tg.send(chat_id, f"{agent} can't read {refused}, so it can't answer that file. Still chatting with "
                         f"{current}; the file stays in ~/files.")
        return
    if not stalled:
        tg.send(chat_id, "Nothing is waiting for an answer, so that button is out of date. "
                         f"Still chatting with {current}; /new <agent> switches.")
        return
    resets = stalled.get("resets")
    back = f"{prev} resets {resets}; " if resets else ""
    # The chat now runs on `account`, so going back names the old one too (else /new prev
    # would keep the fallback's account).
    back_cmd = f"/new {prev}" + (f" {old_account}" if old_account != account else "")
    moved = "" if same else f" {agent} has no {old_account} account, so this runs on {account}."
    if turn.aborted:  # a /new came in since: don't announce a switch it already undid
        return
    tg.send(chat_id, f"Switched to {agent}, with the last {len(history)} messages as context.{moved} "
                     f"{back}{back_cmd} switches back.")
    images = stalled.get("images") or []
    trace = {"trace_id": tracing.new_trace_id(), "entry": "telegram", "fallback": True,
             "attachments": 1 if stalled.get("need") or images else 0}
    session, reply, limit = run_with_typing(tg, agent, None, handoff_prompt(prev, history, last), msg, turn, images,
                                            account, trace)
    with turn.lock:
        if turn.aborted:
            log(f"chat {key}: handoff stopped by /new; nothing sent or saved")
            return
        turn.committed = True
        chat = state.setdefault(key, new_chat(agent, account))
        if session:
            chat["session"], chat["account"] = session, account
        if limit is not None:
            if last:
                chat["stalled"] = dict(stalled, agent=agent, resets=limit.get("resets"))
        else:
            if last:
                remember(chat, "user", stalled.get("brief") or last)
            remember(chat, "assistant", reply, agent)
        save_state(state)
    tg.send(chat_id, labeled(agent, reply, account), markdown=True)


def older_than_new(state, key, turn):
    """True for a chat message or "Continue with" tap sent before the chat's latest /new
    (SQS can deliver it after the /new): it belongs to the thrown-away conversation."""
    new_at = (state.get(key) or {}).get("new_at") or 0
    if turn.sent and turn.sent < new_at:
        log(f"chat {key}: dropped a message sent before the latest /new")
        return True
    return False


def parse_new(text, agents):
    """'/new [agent] [account] [message]' -> (agent or None, account or None, message or "")."""
    return chat_selection.parse_new(text, agents)


def new_conversation(state, key, text, agents, sent=0, picked=None):
    """/new [agent] [account] [message]: resets the chat (new conversation, no history, nothing
    stalled) on the (agent, account) chat_selection.choose picks. Returns (agent, account,
    message or ""); raises ValueError, changing nothing, when that account can't be used.
    sent (the /new's SentTimestamp) is kept as the chat's "new_at" watermark: anything sent
    before it is dropped. picked: the (agent, account) the caller already chose (Bridge.cmd_new,
    which validates before it stops anything). The caller holds the state lock."""
    want, want_account, rest = parse_new(text, agents)
    agent, account = picked or chat_selection.choose(state.get(key), agents, want, want_account, default_agent())
    state[key] = new_chat(agent, account)
    if sent:
        state[key]["new_at"] = sent
    save_state(state)
    return agent, account, rest


def agent_report(chat, agents, features=None, checker=None):
    """/agent: the chat's agent and account, the fallback, every agent's accounts and features
    ({agent: set}; default: ask provider.sh). Checks logins (seconds): answered on a thread."""
    features = features if features is not None else {a: agent_features(a) for a in agents}
    return chat_selection.agent_report(chat, agents, fallback_agents(), features, checker, default_agent())


# Slash commands the bridge answers (name -> Bridge.cmd_<value>). The main loop answers all
# of them as soon as they arrive (Bridge.command), even while an agent turn runs, so none
# waits behind one. Anything else starting with "/" gets UNKNOWN at once. Only chat text,
# "Continue with" taps and scheduled tasks go to the worker. Which commands reach the bridge
# at all is the Lambda's table (COMMANDS in terraform/modules/wake-bot/src/handler.py).
#   new     resets the chat now (and picks its agent/account): stops its running turn, drops
#           its waiting messages
#   agent   copies the chat state (under the lock, so it's right straight after /new), then
#           checks logins (seconds) on its own short-lived thread
#   report  local reads, well under a second: answered inline
#   slow    /usage asks the providers' usage APIs (up to ~10 s): its own short-lived thread
COMMANDS = {"new": "new", "agent": "agent", "host": "report", "jobs": "report", "job": "report",
            "stopjob": "report", "usage": "slow"}


def command_name(text):
    """'/Usage@my_bot now' -> 'usage'."""
    return text.split()[0].split("@")[0].lstrip("/").lower()


def fast_reply(text, bridge_note=None, chat=None):
    cmd = "/" + command_name(text)
    if cmd == "/host":
        import host_status  # same directory; lazy, like dev_jobs below
        return host_status.report(bridge_note)
    if cmd == "/usage":
        import usage_limits  # same directory; lazy, so a bug there can't break chat
        return usage_limits.report(chat_agents(), current=chat_selection.chat_agent(chat, default_agent()),
                                   current_account=chat_account(chat), fallbacks=fallback_agents(),
                                   tz_name=TIMEZONE)
    return job_command(text)


def job_command(text):
    """/jobs, /job <id>, /stopjob <id>: background dev jobs (lib/dev_jobs.py)."""
    import dev_jobs  # same directory; imported lazily so a job-module bug can't stop chat
    return dev_jobs.telegram_command(text)


def run_task(tg, agents, msg, task):
    """A scheduled task fired: fresh conversation, labeled reply. Agent "auto" (or none) is
    the default agent now, not when the task was created. It runs on the task's account
    (agent-tasks: the creating chat's; personal when unset or the agent lacks it). If the agent
    hits its usage limit, the configured fallback runs it instead (no buttons: nobody is there
    to tap them). A follow-up's run gets RA_TASK_KIND=followup; a NO_UPDATE reply sends nothing."""
    chat_id, prompt = msg["chat_id"], msg.get("text") or ""
    kind = "followup" if task.get("kind") == "followup" else "task"
    label = f"⏰ {task.get('id')} · {task.get('summary') or ''}".strip(" ·")
    pinned = task.get("agent")
    agent = default_agent() if pinned in (None, "", "auto") else pinned
    if agent not in agents:
        tg.send(chat_id, f"{label}\n\nCan't run: agent '{agent}' isn't available here ({', '.join(agents)}).")
        return
    account = accounts.pick(agent, task.get("account"))
    log(f"running task {task.get('id')} with {accounts.label(agent, account)}")
    trace = {"trace_id": tracing.new_trace_id(), "entry": "scheduled", "task_id": str(task.get("id") or ""),
             "attachments": 0}
    _, reply, limit = run_agent(agent, None, prompt, chat_id, msg.get("user_id"), account=account, trace=trace,
                                task_kind=kind)
    note = ""
    if limit is not None:
        hit = limit_note(agent, limit)
        # Unattended, so never onto another account (an alt task stays on alt logins).
        fb, fb_account = pick_fallback(agent, agents, account, same_account=True)
        if not fb:
            why = (no_fallback_reason(agent) if account == accounts.DEFAULT else
                   f"No fallback is logged in on the {account} account.")
            tg.send(chat_id, f"{label}\n\nDidn't run: {hit}. {why}")
            return
        log(f"task {task.get('id')}: {agent} hit its limit, running on {fb}")
        account = fb_account
        _, reply, limit = run_agent(fb, None, prompt, chat_id, msg.get("user_id"), account=account,
                                    trace=dict(trace, fallback=True), task_kind=kind)
        if limit is not None:
            tg.send(chat_id, f"{label}\n\nDidn't run: {hit}, and {limit_note(fb, limit)} too.")
            return
        note, agent = f" ({agent} hit its limit, ran on {fb})", fb
    if no_update(reply):
        log(f"task {task.get('id')}: {NO_UPDATE}, nothing sent")
        return
    tg.send(chat_id, f"{label}{note}\n\n{labeled(agent, reply, account)}", markdown=True)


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
        self.album_seen = {}            # chat_album.key -> monotonic arrival of its latest photo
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
        if email_relay.wanted(body):
            self.delete(receipt)
            threading.Thread(target=email_relay.relay, args=(self.tg, body), daemon=True).start()
            return
        sent = int((m.get("Attributes") or {}).get("SentTimestamp") or 0)
        text = (body.get("text") or "").strip()
        task = body.get("task")
        if task:
            activity = self.activity()  # outside the lock: runs provider.sh
        elif str(body.get("user_id")) in self.allowed:
            with self.cond:
                self.mark(idle_stop.on_owner(self.marker, int(time.time())))
        if not task and not body.get("file") and text.startswith("/"):  # a file's caption is never a command
            try:
                self.command(body, text, mid, receipt, sent)
            except Exception as e:  # noqa: BLE001
                log(f"error answering {text.split()[0]}: {e!r}")
            return
        with self.cond:
            self.pending[mid] = {"handle": receipt, "sent": sent, "body": body}
            chat_album.arrived(self.album_seen, body)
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

    def cmd_agent(self, chat_id, text):  # login checks take seconds: own thread, like /usage
        chat = self.chat_copy(chat_id)  # now, so it's right straight after a /new
        threading.Thread(target=self.answer, args=(chat_id, "/agent", agent_report, chat, chat_agents()),
                         daemon=True).start()

    def answer(self, chat_id, name, fn, *args):
        try:
            self.tg.send(chat_id, fn(*args))
        except Exception as e:  # noqa: BLE001
            log(f"error answering {name}: {e!r}")

    def cmd_report(self, chat_id, text):
        self.answer_fast(chat_id, text, self.bridge_note(), self.chat_copy(chat_id))

    def cmd_slow(self, chat_id, text):
        args = (chat_id, text, self.bridge_note(), self.chat_copy(chat_id))
        threading.Thread(target=self.answer_fast, args=args, daemon=True).start()

    def cmd_new(self, body, text, mid, receipt, sent):
        """/new [agent] [account] [message]: one conversation per chat, so this throws away
        whatever is unfinished right now: the chat's running turn and its waiting messages
        (sent before this /new). Scheduled task runs and dev jobs aren't touched. Other chats
        aren't either: each has its own agent and account. An account that can't be used is
        refused before anything is thrown away."""
        chat_id = body["chat_id"]
        key, agents, dropped, stopped = str(chat_id), chat_agents(), [], False
        w_agent, w_account, rest = parse_new(text, agents)
        with self.lock:
            new_at = (self.state.get(key) or {}).get("new_at") or 0
            if sent and sent <= new_at:
                # Older than the chat's latest /new (SQS reordering), or this very /new again
                # after a bridge restart: never reset a conversation a newer message started.
                # A repeated "/new <message>" whose message hasn't run yet still queues it.
                # Checked before the account: a replay was valid when it was applied.
                rest = rest if sent == new_at else ""
                if rest:
                    with self.cond:
                        self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest)}
                        self.cond.notify()
                else:
                    self.delete(receipt)
                log(f"chat {key}: ignored a /new {'already applied' if sent == new_at else 'older than the latest'}")
                return
            try:  # before anything is stopped or dropped: a refused /new changes nothing
                picked = chat_selection.choose(self.state.get(key), agents, w_agent, w_account, default_agent())
            except ValueError as e:
                self.delete(receipt)
                self.tg.send(chat_id, f"Nothing changed: {e}\n{chat_selection.NEW_USAGE}")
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
            want, account, rest = new_conversation(self.state, key, text, agents, sent, picked)
            if rest:  # the message after /new is the conversation's first turn
                with self.cond:
                    self.pending[mid] = {"handle": receipt, "sent": sent, "body": dict(body, text=rest)}
                    self.cond.notify()
        for h in dropped:
            if h:  # None: an in-memory re-run (see above), nothing in SQS
                self.delete(h)
        if not rest:
            self.delete(receipt)
        reply = f"New conversation with {accounts.label(want, account)}."
        if stopped:
            reply += " Stopped the unfinished reply."
        if dropped:
            reply += f" Dropped {len(dropped)} waiting message{'s' if len(dropped) > 1 else ''}."
        log(f"chat {key}: /new with {accounts.label(want, account)}{', stopped a turn' if stopped else ''}"
            f"{f', dropped {len(dropped)}' if dropped else ''}")
        self.tg.send(chat_id, reply)

    def answer_fast(self, chat_id, text, note, chat):
        try:
            self.tg.send(chat_id, fast_reply(text, note, chat))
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
            if chat_album.key(body):  # one photo of an album: wait for the rest, run them as one turn
                item = chat_album.gather(self, item, mid, self.current)
            return item, self.current


    def work(self):
        while True:
            item, turn = self.next_message()
            # Delete first: a crash mid-run shouldn't replay the prompt to the agent.
            for h in item.get("handles") or [item["handle"]]:
                if h:
                    self.delete(h)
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
