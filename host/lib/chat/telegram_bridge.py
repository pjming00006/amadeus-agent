#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd).

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages, runs the chosen agent headless,
and replies through the Bot API. Outbound traffic only; no inbound ports.

Each Telegram chat has its own agent (any provider whose provider.sh defines provider_chat), account (main |
alt, lib/accounts.py) and conversation ID, so follow-up messages continue the same conversation until /new. Chats
are independent: one can talk to claude/personal while another talks to claude/work. /new [agent] [account] picks
both (lib/chat/chat_selection.py).

Slash commands (COMMANDS: /new, /agent, /host, /usage, /jobs, /job, /stopjob, /overview ...) are answered straight
away, even while an agent turn runs; /new also throws away the chat's unfinished turn. Agent work runs on MAX_TURNS
worker threads: different chats run at the same time, one chat's turns stay in message order, one at a time (see
"Main loop" below). Every message to an agent starts with a fresh "[Now: …]" line.

Scheduled tasks arrive on the same queue with a "task" field; each run gets a fresh conversation and the reply is
labeled with the task. Agent "auto" means the default agent at run time; if the agent hits its usage limit, the
fallback runs it.
The run gets RA_TASK_KIND (task | followup: agent-tasks refuses a follow-up from a follow-up's
run, so they can't chain). A run whose whole reply is NO_UPDATE sends nothing (logged only):
"nothing changed" for follow-ups and tasks that report only changes.

Forwarded email with an owner's note: lib/chat/mail_turns.py queues ra-mail's spool files as task-like turns.
A failed dev job: lib/devjobs/job_failures.py queues one investigation turn; owner decisions: lib/chat/chat_decisions.py.

Pinned overview (lib/chat/overview.py): one silent, pinned message in the owner's private chat (what waits for
their tap, dev jobs, tasks due), edited on change from the main loop's tick; /overview on|off.
Idle marker: the bridge keeps lib/idle_stop.py's "last turn" marker up to date (a task queued/finished, the owner
active), so `agentctl idle-check` can stop the host after task_idle_stop_minutes when a task was the last thing.

Usage-limit fallback: each chat keeps its last HISTORY_MAX messages (truncated) in the state file. When an agent's
reply says "limited", and agent_settings.chat_fallback names a provider that can chat and is logged in, the bridge
offers "Continue with <fallback>" / "Wait" buttons. The tap reaches the wake-bot Lambda, which queues a {"command":
"fallback", "agent": ...} message; the bridge then starts a new conversation with that agent, hands over the
history (labeled as context) plus the unanswered message, and answers. /new <agent> switches back.
A reply that says "unavailable" (the provider couldn't reach its model: providers/local's gateway is off, its
alias isn't set up, the GPU box didn't start (also from the bridge's own wake, lib/chat/gpu_wake.py), the turn
timed out) does the same handoff at once, without buttons, after one plain line saying why; with no fallback
logged in, a "⚠️ Agent unavailable" notice (the message stays kept as "stalled").

Accounts (lib/accounts.py): every turn runs on the chat's account, set by /new and kept in the chat state, so a
conversation never changes account. The usage-limit fallback runs on the same account when the fallback provider
has it (else personal, and then without the history; tasks never leave their account). Scheduled tasks run on the
account they were created with (task "account", default main). Work replies are labeled "[claude (alt)]".

Email/Drive share approvals, /sendas taps and status requests (signed by the Lambda) and new repos the owner
approved (ra-repo) go to lib/chat/email_relay.py.

Files ("file": photo/document metadata): lib/chat/telegram_files.py; an album's photos (same "media_group_id") run
as one turn: lib/chat/chat_album.py. Replies/quotes ("reply_to"): lib/chat/telegram_reply.py.

Conversations (lib/chat/conversations.py): a chat keeps every conversation, the current one inline. Replying to
a message of another conversation (agent replies, task results, the owner's own messages are indexed by
message_id) switches to it: a notice with a "stay" button goes out first, then the turn runs there. /here
never switches; /new or /here sent as a reply hands the quote on (bare: to the next message, chat "carry").
/where shows the current one. Idle notice: lib/chat/chat_idle.py. Buttons, /new, /here, /where: lib/chat/bridge_controls.py.
Emoji reactions ("reaction", private chats and groups): stored, then context lines on that conversation's next turn
(lib/chat/chat_reactions.py). Owner decisions the Lambda pushes ("activity_event"): the same kind of line, at once
(lib/chat/chat_decisions.py receive); a chat turn reads any newer ones first (catch_up) before it takes its lines.
What happened in other chats since a conversation's last turn: one "[Elsewhere since …]" line first in its
chat turn's prompt, under "[Chat: …]" (lib/chat/chat_elsewhere.py).

provider_chat contract (in host/providers/<name>/provider.sh):
  provider_chat [CONVERSATION_ID]   message on stdin (first line "[Now: <local time> <tz>]", then "[Chat: …]");
                                    runs in its own process group (/new kills it); prints one JSON line:
                                    {"session_id": "...", "text": "...", "error": null|"..."}
                                    plus "limited": true, "resets": "<text>" when the
                                    provider's usage limit is hit, or "unavailable": "<plain reason>"
                                    when it couldn't reach its model (then the fallback answers)
  Environment it gets:
    RA_INSTRUCTIONS   extra instructions for the agent (lib/prompts/agent-tasks.md, filled in, plus
                      lib/prompts/agent-memory.md unless provider.sh defines provider_native_memory);
                      pass them however the CLI supports (system prompt, instructions file)
    RA_CHAT_ID, RA_USER_ID, RA_AGENT   used by the agent-tasks and tg-send tools; RA_CHAT_ID is also kept
                      by sudo for the ra-* tools, whose approval requests go back to this chat
                      (scheduled tasks: the task's chat; dev jobs: none); RA_CONV_ID (chat turns): agent-dev, ra-*
    RA_TASK_KIND      "task", "followup" (no follow-up chains), "jobfail", "decision", "mail", "peer_mail"; root
                      records all but "decision": lib/tracing/turn_record.py
    RA_IMAGES         paths (one per line) of images sent with this message, for CLIs with an image flag
    RA_GPU_READY      1 when the bridge saw the GPU box healthy, or woke it (lib/chat/gpu_wake.py): don't wake it again
    RA_TRACE_ID       the request's trace id (lib/tracing/tracing.py): inherited by the agent's commands, kept by
                      sudo for the ra-* tools (their action events carry it)
  The JSON line may also carry "metrics" ({model, duration_ms, num_turns, total_cost_usd, usage}): the
  bridge writes one turn trace event per call (lib/tracing/tracing.py, docs/ARCHITECTURE.md "Tracing").
"""

import collections
import json
import pathlib
import signal
import sys
import threading
import time

import boto3

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # host/lib (run as a script from its package dir)
import accounts  # same directory
import agent_memory  # same directory
import prompt_profile
from chat import chat_album, chat_decisions, chat_elsewhere, chat_reactions
from chat import chat_idle, chat_selection, chat_titles, conversations, group_cards, overview
from chat.chat_reply import NO_UPDATE, NOW_LINE, limit_note, no_update, parse_reply, usage_limit, unavailable_before_dispatch  # noqa: F401
from chat.chat_turn import Turn, collect, current_turn, kill_group, set_current_turn  # noqa: F401
from chat.chat_history import HISTORY_CHARS, HISTORY_MAX, handoff_prompt, remember  # noqa: F401
from chat.chat_history import with_summary
from chat import email_relay, gateway_budget_notice, gpu_idle_notice, gpu_wake
import host_config  # same directory
import idle_stop
import job_routes
from devjobs import job_failures, pr_sync
from chat import mail_turns
from chat import telegram_files, telegram_reply
from tracing import tracing, turn_record
from chat import task_execution, unattended_turn
from chat.telegram_format import BUTTON, continue_button, notice
from chat.bridge_controls import Controls
from chat.bridge_workers import DRAIN_SECONDS, MAX_TURNS, TASK_TURNS, Workers, exclusive, lane  # noqa: F401
from chat.telegram_api import TG_LIMIT, Telegram  # noqa: F401  (dev_jobs uses tb.Telegram)

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
RA_NAME = host_config.ra_name()
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
RUN_TIMEOUT = 30 * 60
KILL_WAIT = 10  # after killing provider_chat, wait at most this long for its output pipes to close
TIMEZONE = "UTC"  # replaced from the chat config at startup

ssm = boto3.client("ssm")
sqs = boto3.client("sqs")
log = host_config.log


def load_chat_config():
    """The /<name>/chat config, or None when the wake bot isn't deployed."""
    try:
        return host_config.chat_config(ssm)
    except ssm.exceptions.ParameterNotFound:
        return None


def default_agent():
    return host_config.default_agent()


def fallback_agents():
    """agent_settings.chat_fallback: providers to offer when an agent hits its usage limit."""
    return host_config.chat_fallback()


def logged_in(agent, account=accounts.DEFAULT):
    """provider_status exits 0 when the provider's account is logged in."""
    return accounts.logged_in(agent, account)


def pick_fallback(current, agents, account=accounts.DEFAULT, same_account=False, task_account_source=None):
    return task_execution.fallback(current, agents, fallback_agents(), logged_in, account, same_account,
                                   task_account_source, RA_ROOT)


def chat_agents():
    """Providers that implement provider_chat."""
    return job_routes.chat_capable(RA_ROOT)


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


TG = None  # the bridge's Telegram client (Bridge sets it): side notices from run_agent, e.g. gpu_wake's


def agent_features(agent, model=None):  # optional provider_features, as a set; model: the conversation's
    return telegram_files.provider_features(RA_ROOT, agent, model=chat_selection.model_env(agent, model))


def instructions(agent=None):
    """lib/prompts/agent-tasks.md filled in, plus lib/prompts/agent-memory.md (+ MEMORY.md) for agents without native
    memory; the shorter lean files for an agent with that profile (lib/prompt_profile.py)."""
    text = prompt_profile.instructions(agent, TIMEZONE, now_text(), telegram_files.FILES_DIR)
    return agent_memory.with_memory(agent, text) if agent else text


def with_now(text, chat_id=None):
    """Every message to an agent starts with a fresh "[Now: …]" line, then "[Chat: …]" (lib/chat/chat_titles.py).
    RA_INSTRUCTIONS has {NOW} too, but some CLIs apply instructions only when a conversation starts (codex's
    developer_instructions): on a resumed one the agent would see when it began and get "today" wrong."""
    return f"[Now: {now_text()} {TIMEZONE}]\n" + chat_titles.context_line(chat_id, end="\n") + text


def run_agent(agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None, trace=None,
              task_kind=None, conv_id=None, model=None, destination=None, execution_defaults=None, ordered=False):
    """Run one provider turn. Return (session_id, reply, limit) and update the caller's trace."""
    account, model = task_execution.launch_target(agent, account, model, destination, task_kind == "task",
                                                  chat_selection, RA_ROOT)
    caller, trace = trace, dict(trace or {}, provider=agent,
                                account=job_routes.binding(agent, account or accounts.DEFAULT, RA_ROOT),
                                message_chars=len(text or ""))
    trace.update(Turn.queue_of(turn or current_turn()))  # queue_ms, slot_wait_ms, concurrency (Bridge.next_message)
    trace["trace_id"] = tracing.valid_trace_id(trace.get("trace_id")) or tracing.new_trace_id()
    trace.setdefault("attachments", len(images or ()))
    trace["resumed"] = bool(session)
    started = time.monotonic()
    trace.pop("execution", None)
    if task_kind == "task":
        if destination is None:
            destination = job_routes.destination(agent, account or accounts.DEFAULT, model, RA_ROOT)
        if refused := task_execution.begin(trace, caller, agent, account, model, RUN_TIMEOUT,
                                           destination, execution_defaults, RA_ROOT):
            return refused
    launch = {"execution": trace["execution"]} if "execution" in trace else {}
    if ordered:
        launch["ordered"] = True
    result, outcome, reason, out = _run_agent(agent, session, text, chat_id, user_id, turn, images, account,
                                              trace["trace_id"], task_kind, conv_id or getattr(turn, "conv_id", None),
                                              model, **launch)
    tracing.write_bridge_turn(trace, result[0], outcome, reason, out, started)
    turn_record.kill_strays(trace["trace_id"])  # nothing the turn started outlives it detached
    (caller if isinstance(caller, dict) else {}).update(trace_id=trace["trace_id"], outcome=outcome, reason=reason,
                                                        error=result[1] if outcome == "error" else None,
                                                        execution=trace.get("execution") or None)
    if turn is not None:
        turn.metrics = tracing.metrics_from_reply(out)  # context size for the idle notice (lib/chat/chat_idle.py)
    return result


def _run_agent(agent, session, text, chat_id, user_id, turn, images, account, trace_id, task_kind=None, conv_id=None,
               model=None, execution=None, ordered=False):
    """run_agent's work -> ((session_id, reply, limit), outcome, reason, stdout) for the turn event."""
    extra = dict(RA_INSTRUCTIONS=instructions(agent), RA_AGENT=agent, RA_TRACE_ID=trace_id,
                 RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""), RA_IMAGES="\n".join(images),
                 RA_TASK_KIND=task_kind or None, RA_CONV_ID=conv_id or None, RA_MODEL=model or None,
                 RA_ORDERED_ROUTE="1" if ordered else None)  # None: unset
    effective = execution["effective"] if execution else {}
    extra.update(RA_ATTEMPT_ID=execution["attempt_id"] if execution else None,
                 RA_REASONING_EFFORT=effective.get("launch_reasoning_effort"))
    timeout = effective.get("bridge_timeout_seconds", RUN_TIMEOUT)
    down = gpu_wake.before_turn(RA_ROOT, agent, TG, chat_id, trace_id, extra)  # the GPU box of a local-model agent
    if down:  # as if provider_chat said "unavailable": the same fallback (chat_turn, unattended_turn)
        if execution:
            execution.clear()
        return unavailable_before_dispatch(agent, down, ordered), "error", "unavailable", ""
    try:
        p = accounts.start_chat(agent, account or accounts.DEFAULT, session, extra, RA_ROOT, errors="replace")
    except (ValueError, OSError) as e:
        return (None, f"{agent} couldn't start: {e}", None), "error", "start_failed", ""
    if turn:
        turn.started(p)
    out, err, timed_out = collect(p, with_now(text, chat_id), turn, timeout, KILL_WAIT)
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, out
    if timed_out:
        duration = f"{timeout // 60} min" if timeout >= 60 and timeout % 60 == 0 else f"{timeout:g} s"
        return (None, f"{agent} took longer than {duration} and was stopped.", None), "error", \
            "timeout", out
    result = parse_reply(agent, p.returncode, out, err)
    return (result, *tracing.reply_outcome(out, result[2] is not None), out)


def labeled(agent, reply, account=None):
    """Show which agent answered when it isn't the default one, or not on the main account."""
    if account and account != accounts.DEFAULT:
        return f"[{accounts.label(agent, account)}] {reply}"
    return reply if agent == default_agent() else f"[{agent}] {reply}"


# --- Messages ----------------------------------------------------------------

UNKNOWN = notice("❓ Unknown command", "Send /help for the list.")


def chat_account(chat):
    """The chat's account (lib/chat/chat_selection.py), with this module's default agent."""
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
        return "refused", "not_allowed"
    key = str(chat_id)
    turn = turn or Turn(key, turn_kind(msg))
    agents = chat_agents()

    task = msg.get("task")
    if task:
        run_task(tg, agents, msg, task, state, turn.lock, getattr(turn, "sent", None))
        return
    if msg.get("mail") or msg.get("jobfail") or msg.get(chat_decisions.KIND):
        mod = chat_decisions if msg.get(chat_decisions.KIND) else job_failures if msg.get("jobfail") else mail_turns
        return mod.run(sys.modules[__name__], tg, agents, msg, state, turn.lock)
    if msg.get("command") == "fallback":
        switch_agent(tg, state, key, msg, agents, turn)
        return
    if msg.get("command") == "stay":  # lib/chat/bridge_controls.py went back; run the same text here
        r = msg.get("rerun") or {}
        with turn.lock:
            if turn.aborted or older_than_new(state, key, turn):
                return
            sel = current_selection(state, key)
        images = r.get("images") or []
        return chat_turn(tg, state, key, msg, turn, sel, r.get("prompt") or "", r.get("brief"), images,
                         r.get("need"), attachments=len(images))
    file = msg.get("file") if isinstance(msg.get("file"), dict) else None
    files = [f for f in msg.get("files") or [] if isinstance(f, dict)] or ([file] if file else [])  # album
    file = files[0] if files else None
    if not text and not file:
        return "noop", "empty_message"

    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            return "refused", "stopping" if turn.aborted and turn.abort_reason == "stopping" else "superseded"
        sw, note = route_reply(state, key, msg, turn, agents)
        agent, session, account = current_selection(state, key)
        model = chat_selection.chat_model(state.get(key), agent)
    if note:  # the switch notice goes out before anything runs
        tg.send(chat_id, note[0], reply_to=msg.get("message_id"), buttons=note[1])
    # An album is photos or documents only (Telegram doesn't mix them), so one feature covers it.
    images, need = [], (telegram_files.needed_feature(file) if file else None)
    if file:
        now = telegram_files.local_now(TIMEZONE)
        text, images = telegram_files.receive_many(tg, msg, files, text, agent, agents,
                                                   lambda a: agent_features(a, model if a == agent else None), now)
        if text is None:
            return sw and keep_for_stay(tg, state, key, msg, turn, sw, None, None, (), None)
    text, brief = telegram_reply.prompt_and_brief(text, msg.get("reply_to"), agents)  # context, never a command
    back = sw and keep_for_stay(tg, state, key, msg, turn, sw, text, brief, images, need)
    if back:  # "stay" was tapped while the file downloaded: run it in the previous conversation
        sw, (agent, session, account) = None, back
    if agent not in agents:
        tg.send(chat_id, notice("❌ Agent unavailable", ("Agent", agent), f"Use /new with one of: {', '.join(agents)}"))
        return "refused", "agent_unavailable"
    return chat_turn(tg, state, key, msg, turn, (agent, session, account), text, brief, images, need,
                     sw, len(files), images_checked=not back)


def turn_kind(body):
    """"task" (never aborted by /new; task idle clock): scheduled, mail, jobfail and decision turns; else "chat"."""
    return "task" if any(body.get(k) for k in ("task", "mail", "jobfail", chat_decisions.KIND)) else "chat"


def current_selection(state, key):
    """(agent, session, account) of the chat's current conversation (made one if new). Caller holds the lock."""
    chat = conversations.ensure(state.setdefault(key, new_chat()), default_agent())
    return chat["agent"], chat["session"], chat_account(chat)


def route_reply(state, key, msg, turn, agents):
    """An owner message replying to another conversation's message switches to it (lib/chat/conversations.py).
    -> (switch id or None, (notice, buttons) or None). Caller holds the lock."""
    chat = conversations.ensure(state.setdefault(key, new_chat()), default_agent())
    sw, note = conversations.switch_for_reply(chat, msg, turn.sent, agents, TIMEZONE, lambda a, acct: (
        chat_selection.choose(None, agents, a, acct if acct != accounts.DEFAULT else None, default_agent())))
    save_state(state)  # a switch, or a bare /new or /here's carried quote this message took
    if sw:
        log(f"chat {key}: a reply switched to conversation {chat.get('conv_id')}")
    return sw, note


def keep_for_stay(tg, state, key, msg, turn, sw, text, brief, images, need):
    """Keep the switched turn's prompt for its stay button. -> the (agent, session, account) to run
    in when a stay tap came first (while the file downloaded): it went back now and said so."""
    with turn.lock:
        chat = state.get(key) or {}
        switch = chat.get("switch") or {}
        stay_trace_id = tracing.valid_trace_id(switch.get("stay_trace_id")) if switch.get("id") == sw else None
        back = None if turn.aborted else conversations.keep_prompt(chat, sw, text, brief, images, need)
        sel = current_selection(state, key) if back else None
        save_state(state)
    if stay_trace_id:
        tracing.write_action("bridge", "bridge.stay_apply", "ok" if back else "refused",
                             None if back else "superseded", stay_trace_id)
    if back:
        if stay_trace_id:
            msg["trace_id"] = stay_trace_id
        tg.send(msg["chat_id"], conversations.stay_notice(back[1], rerun=text is not None and not images))
    return sel


def chat_turn(tg, state, key, msg, turn, sel, text, brief, images, need, sw=None, attachments=0, *,
              images_checked=False):
    """One chat turn in the chat's current conversation sel = (agent, session, account): run, save,
    reply, index the messages. sw: this turn switched conversations (reply-switch); if the session
    there can't be resumed or is at its usage limit, it goes back and runs in the previous one."""
    agent, session, account = sel
    trace = {"trace_id": tracing.valid_trace_id(msg.get("trace_id")) or tracing.new_trace_id(),
             "entry": "telegram", "attachments": attachments}
    with turn.lock:
        if turn.aborted:
            return "refused", "superseded"
        chat = state.get(key) or {}
        turn.conv_id = chat.get("conv_id")  # RA_CONV_ID: agent-dev records it (lib/devjobs/job_failures.py)
        model = chat_selection.chat_model(chat, agent) if chat.get("agent") == agent else None  # /new deepseek pro
        context = chat_idle.context_line(chat.get("ctx"))
        summary = chat.get("previous_summary")
    # A reply-switch can change destination after the download. Recheck the saved paths
    # for a Stay rerun or automatic return before passing the prompt or images to the agent.
    if images and not images_checked and "images" not in agent_features(agent, model):
        telegram_files.send_unsupported(tg, msg, agent, "images", images, chat_agents(), agent_features)
        return "refused", "unsupported_attachment"
    chat_decisions.catch_up(state)  # a tap a moment ago: its line in this turn, not the next one
    prompt = chat_reactions.for_turn(state, key, turn, text, TIMEZONE, save_state)  # + the owner's reactions
    prompt = chat_elsewhere.for_turn(state, key, turn, prompt, TIMEZONE, save_state, trace["trace_id"])  # other chats
    session, reply, limit = run_with_typing(tg, agent, session, context + with_summary(prompt, summary),
                                            msg, turn, images, account, trace, model)
    if sw and not turn.aborted and (limit is not None or conversations.resume_failed(agent, reply)):
        with turn.lock:
            back = None if turn.aborted else conversations.go_back(state.get(key) or {}, sw)
            if back:
                save_state(state)
                sel = current_selection(state, key)
        if back:
            why = limit_note(agent, limit) if limit is not None else f"the {agent} session can't be resumed"
            tg.send(msg["chat_id"], conversations.went_back_notice(back[0], back[1], why, rerun=not images))
            return chat_turn(tg, state, key, msg, turn, sel, text, brief, images, need, attachments=attachments)
    # Worked out before committing (logged_in can take seconds), so the offer goes out right
    # after the commit and can't trail a /new that arrives in the meantime.
    fb = pick_fallback(agent, chat_agents(), account) if limit is not None and not turn.aborted else (None, None)
    conv = None

    def update(chat):
        nonlocal conv
        if limit is not None:  # keep the unanswered message (and its file) for "Continue with <fallback>"
            chat["stalled"] = {"text": prompt, "agent": agent, "resets": limit.get("resets"), "images": images,
                               "need": need, "brief": brief}
        else:
            chat.pop("stalled", None)  # answered: an old "Continue with" button is now stale
            if trace.get("outcome") != "error":
                chat.pop("previous_summary", None)
            remember(chat, "user", brief)
            remember(chat, "assistant", reply, agent)
        conv = conversations.record(chat, default_agent(), msg.get("text") or brief,
                                    chat_idle.context_of(turn.metrics) if limit is None else None)
    if not commit_turn(state, key, turn, agent, account, session, "turn", update):
        return
    parts = []  # an answered reply's sent parts: its last one carries the idle notice (lib/chat/chat_idle.py)
    auto = limit is not None and limit.get("unavailable") and fb[0]  # its model is down: fall back at once
    if limit is not None:
        if not auto:
            offer_fallback(tg, msg, agent, limit, fb, account)
        ids = []
    else:
        ids = tg.send(msg["chat_id"], labeled(agent, reply, account), reply_to=msg.get("message_id"), markdown=True,
                      sent=parts)
    conversations.save_reply(state, key, turn.lock, save_state, conv, [msg.get("message_id")])
    conversations.save_reply(state, key, turn.lock, save_state, conv, ids or [], reply, parts)
    if limit is None and trace.get("outcome") != "error":
        chat_idle.nudge(tg, state, key, turn, save_state, msg["chat_id"], conv, trace["trace_id"])
    if auto:
        switch_agent(tg, state, key, dict(msg, command="fallback", agent=fb[0]), chat_agents(), turn,
                     why=limit_note(agent, limit), trace_id=trace["trace_id"])


def commit_turn(state, key, turn, agent, account, session, what, update):
    return conversations.commit_turn(state, key, turn, new_chat(agent, account), session, account, what, update,
                                     save_state)


def run_with_typing(tg, agent, session, text, msg, turn=None, images=(), account=None, trace=None, model=None):
    """run_agent with a typing indicator. model: the conversation's (chat_selection.chat_model)."""
    stop = threading.Event()
    threading.Thread(target=tg.typing_while, args=(msg["chat_id"], stop), daemon=True).start()
    try:
        extra = {"images": images} if images else {}
        if account:
            extra["account"] = account
        if trace:
            extra["trace"] = trace
        if model:
            extra["model"] = model
        return run_agent(agent, session, text, msg["chat_id"], msg.get("user_id"), turn=turn, **extra)
    finally:
        stop.set()


def no_fallback_reason(agent):
    configured = [a for a in fallback_agents() if a != agent]
    return (f"Fallback {', '.join(configured)} isn't available (not logged in?)." if configured else
            "No fallback agent is set up (agent_settings.chat_fallback).")


def offer_fallback(tg, msg, agent, limit, fb, account=accounts.DEFAULT):
    """The agent hit its usage limit (the unanswered message is already kept as "stalled"):
    offer to continue with fb (pick_fallback's (agent, account), or (None, None)). The button
    carries only the agent (the tap re-picks the account from the chat's when it's handled);
    its text names the account when it isn't the chat's own, so leaving it is a visible choice."""
    if (limit or {}).get("unavailable"):
        head = notice("⚠️ Agent unavailable", ("Agent", agent), ("Reason", limit["unavailable"]))
    else:
        head = notice("⏳ Usage limit reached", ("Agent", agent), ("Resets", (limit or {}).get("resets")))
    fb, fb_account = fb
    if fb:
        text = continue_button(fb if fb_account == account else accounts.label(fb, fb_account))
        tg.send(msg["chat_id"], head, reply_to=msg.get("message_id"),
                buttons=[(text, f"chat:fallback:{fb}"), (BUTTON["wait"], "chat:wait")])
        return
    tg.send(msg["chat_id"], notice(head, no_fallback_reason(agent)), reply_to=msg.get("message_id"))


def switch_agent(tg, state, key, msg, agents, turn=None, why=None, trace_id=None):
    """'Continue with <agent>' was tapped: new conversation with it, history as context,
    then the message the previous agent couldn't answer. A stale button (the stalled message
    was answered since, or /new reset the chat) changes nothing. why: chat_turn's automatic
    handoff (the agent's model unavailable): one plain line with the reason instead of the notice."""
    turn = turn or Turn(key)
    trace_id = trace_id or tracing.valid_trace_id(msg.get("trace_id")) or tracing.new_trace_id()

    def record(outcome, reason=None):
        tracing.write_action("bridge", "bridge.fallback", outcome, reason, trace_id, automatic=bool(why))

    chat_id, agent = msg["chat_id"], msg.get("agent") or ""
    if agent not in agents:
        record("refused", "agent_unavailable")
        tg.send(chat_id, notice("❌ Agent unavailable", ("Agent", agent), ("Chat agents", ", ".join(agents))))
        return
    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            record("refused", "superseded")
            return
        old = state.get(key) or {}
        stalled, current = old.get("stalled"), old.get("agent") or default_agent()
        old_account = chat_account(old)
        old_model = chat_selection.chat_model(old, current)
        account = accounts.pick(agent, old_account)
        need = (stalled or {}).get("need")
        refused = need if need and need not in agent_features(agent) else None  # its file is unreadable there
        if stalled and not refused:
            prev = stalled.get("agent") or old.get("agent") or default_agent()
            # History goes only to the same kind of account it was written on (main vs alt).
            same = account == old_account
            history = list(old.get("history") or []) if same else []
            summary = old.get("previous_summary") if same else None
            last = stalled.get("text")
            # The limited conversation is parked (reachable by reply); the new one keeps its title.
            conversations.start_new(state.setdefault(key, {}), agent, account, title=old.get("title"),
                                    history=list(history), **({"previous_summary": summary} if summary else {}))
            save_state(state)
    if refused:
        record("refused", "unsupported_attachment")
        tg.send(chat_id, notice("❌ Not switched", ("Agent", agent),
                                f"{agent} can't read {refused}, so it can't answer that file.",
                                f"Still chatting with {current}; the file stays in ~/files."))
        return
    if not stalled:
        record("refused", "nothing_waiting")
        tg.send(chat_id, notice("⚠️ Button out of date", "Nothing is waiting for an answer.",
                                f"Still chatting with {current}; /new <agent> switches."))
        return
    resets = stalled.get("resets")
    back = f"{prev} resets {resets}. " if resets else ""
    # The chat now runs on `account`, so going back names the old one too (else /new prev
    # would keep the fallback's account).
    back_cmd = chat_selection.new_text(prev, old_account if old_account != account else None, old_model)
    moved = None if same else f"{agent} has no {old_account} account, so this runs on {account}."
    if turn.aborted:  # a /new came in since: don't announce a switch it already undid
        record("refused", "superseded")
        return
    record("ok")
    if why:
        tg.send(chat_id, " ".join(filter(None, (f"{why}, so {agent} answers this.", moved,
                                                f"{back_cmd} switches back."))))
    else:
        tg.send(chat_id, notice("🔀 Switched agent", ("Agent", accounts.label(agent, account)),
                                ("Context", f"the last {len(history)} messages"), moved,
                                f"{back}{back_cmd} switches back."))
    images = stalled.get("images") or []
    trace = {"trace_id": trace_id, "entry": "telegram", "fallback": True,
             "attachments": 1 if stalled.get("need") or images else 0}
    turn.conv_id = (state.get(key) or {}).get("conv_id")
    prompt = with_summary(handoff_prompt(prev, history, last), summary)
    session, reply, limit = run_with_typing(tg, agent, None, prompt, msg, turn, images, account, trace)
    conv = None

    def update(chat):
        nonlocal conv
        if limit is not None:
            if last:
                chat["stalled"] = dict(stalled, agent=agent, resets=limit.get("resets"))
        else:
            if trace.get("outcome") != "error":
                chat.pop("previous_summary", None)
            if last:
                remember(chat, "user", stalled.get("brief") or last)
            remember(chat, "assistant", reply, agent)
        conv = conversations.record(chat, default_agent(), last, chat_idle.context_of(turn.metrics)
                                    if limit is None else None)
    if not commit_turn(state, key, turn, agent, account, session, "handoff", update):
        return
    parts = []
    ids = tg.send(chat_id, labeled(agent, reply, account), markdown=True, sent=parts)
    conversations.save_reply(state, key, turn.lock, save_state, conv, ids or [], reply, parts if limit is None else None)
    if limit is None and trace.get("outcome") != "error":
        chat_idle.nudge(tg, state, key, turn, save_state, chat_id, conv, trace["trace_id"])


def older_than_new(state, key, turn):
    """True for a chat message or "Continue with" tap sent before the chat's latest /new
    (SQS can deliver it after the /new): it belongs to the thrown-away conversation."""
    new_at = (state.get(key) or {}).get("new_at") or 0
    if turn.sent and turn.sent < new_at:
        log(f"chat {key}: dropped a message sent before the latest /new")
        return True
    return False


def parse_new(text, agents):
    """'/new [agent [model]] [account] [message]' -> (agent or None, account or None, message or "")."""
    return chat_selection.parse_new(text, agents)


def new_conversation(state, key, text, agents, sent=0, picked=None, *, previous_summary="", model=None):
    """/new [agent [model]] [account] [message]: resets the chat (new conversation, no history, nothing
    stalled) on the (agent, account, model) chat_selection.pick_new picks. Returns (agent, account,
    message or ""); raises ValueError, changing nothing, when that account or model can't be used.
    sent (the /new's SentTimestamp) is kept as the chat's "new_at" watermark: anything sent
    before it is dropped. picked: the (agent, account) the caller already chose (Bridge.cmd_new,
    which validates before it stops anything; with its model). previous_summary is quoted on the first owner
    turn. The caller holds the state lock."""
    agent, account, model, rest = chat_selection.pick_new(state.get(key), agents, text, default_agent(), picked, model)
    conversations.start_new(state.setdefault(key, {}), agent, account, **({"model": model} if model else {}))
    if previous_summary:
        state[key]["previous_summary"] = previous_summary
    if sent:
        state[key]["new_at"] = sent
    save_state(state)
    return agent, account, rest


def agent_report(chat, agents, features=None, checker=None):
    """/agent: the chat's agent, model and account, the fallback, every agent's accounts and features
    ({agent: set}; default: ask provider.sh, with the chat's model). Checks logins (seconds): on a thread."""
    features = features if features is not None else {
        a: agent_features(a, chat_selection.chat_model(chat, a)) for a in agents}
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
#   here    queues its text as a chat message that never switches (bare, as a reply: carry); where: inline
#   chats   the recent conversations (lib/chat/conversations.py), or switches to one: inline; devchat: lib/chat/dev_chat.py
#   overview  /overview [on|off]: the pinned overview in the owner's private chat (lib/chat/overview.py), own thread
# (Their handlers and the conversation buttons: lib/chat/bridge_controls.py.)
COMMANDS = {"new": "new", "agent": "agent", "host": "report", "jobs": "report", "job": "report",
            "stopjob": "report", "usage": "slow", "here": "here", "where": "where",
            "chats": "chats", "devchat": "devchat", "mailchat": "mailchat", "overview": "overview"}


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
        return usage_limits.chat_report(chat, chat_agents(), fallback_agents(), TIMEZONE, default_agent())
    return job_command(text)


def job_command(text, on_outcome=None):
    """/jobs, /job <id>, /stopjob <id>: background dev jobs (lib/devjobs/dev_jobs.py)."""
    from devjobs import dev_jobs  # imported lazily so a job-module bug can't stop chat
    return dev_jobs.telegram_command(text, TIMEZONE, on_outcome=on_outcome)


def run_task(tg, agents, msg, task, state=None, lock=None, queued=None):
    return unattended_turn.run_task(sys.modules[__name__], tg, agents, msg, task, state, lock, queued)


# --- Main loop -----------------------------------------------------------------
# A main loop and MAX_TURNS workers, so a long agent turn doesn't hold up commands like /host or /new,
# or another chat:
#   main loop (Bridge.poll)  long-polls SQS. Slash commands (COMMANDS) are answered right
#                            away; chat text, "Continue with" taps and scheduled tasks are
#                            added to `pending` (and forwarded-email turns: lib/chat/mail_turns.py).
#   workers (Bridge.work)    MAX_TURNS threads (lib/chat/bridge_workers.py): each takes the next pending
#                            message pick() allows: one turn per chat at a time and in order,
#                            different chats at once, at most MAX_TURNS in all, task-kind turns
#                            never the last slot, a read-only turn alone. Running: `running`.
#
# /new (main thread) throws the chat's unfinished conversation away at once: it kills the
# running chat turn of that chat only (provider_chat's process group; Turn.aborted makes its
# worker send and save nothing from it), drops that chat's waiting messages, and resets the
# chat state. Scheduled task runs aren't part of the conversation and are left alone.
# Chat state is shared by all threads, so it's only touched under `lock`. Lock order:
# `lock` before `cond`, never the other way round.
#
# SQS bookkeeping (the queue's visibility timeout is 60 s; only Receive/Delete are used):
#   - A pending message is NOT deleted while it waits. If the bridge stops (deploy
#     restart, crash), it becomes visible again and the next bridge runs it.
#   - While it waits it also becomes visible every 60 s and is received again. We
#     recognise it by MessageId and keep only the newest receipt handle (the one SQS
#     guarantees will delete it).
#   - A worker deletes a message just before running it, as before: a crash mid-turn
#     must not replay the prompt. Its MessageId goes into `done`, so a copy received in
#     the meantime is deleted and dropped instead of run twice.
#   - Commands are deleted on receipt, then answered. Exception: "/new <message>" stays in
#     SQS as the pending turn for <message> (if the bridge restarts first, the /new is simply
#     done again).
#
# Stopping (SIGTERM: deploy restart, power-off): Bridge.drain (lib/chat/bridge_workers.py).


class Bridge(Controls, Workers):
    tb = sys.modules[__name__]  # bridge_controls reaches this module's functions through it

    def __init__(self, tg, sqs_client, queue_url, allowed, state, marker_path=None, activity=None, owner=None):
        self.tg, self.sqs, self.queue_url = tg, sqs_client, queue_url
        self.tb.TG = tg  # run_agent's side notices (gpu_wake)
        self.owner = owner              # the owner's chat (= user) id for forwarded-email turns; None: off
        # idle_stop marker (None: don't keep one, e.g. tests); activity() -> the default
        # agent's last transcript write (epoch), snapshotted when a task is queued.
        self.marker_path, self.activity = marker_path, activity or (lambda: 0)
        self.marker = idle_stop.read_marker(marker_path) if marker_path else {}
        self.allowed = allowed          # replaced (not mutated) by main() on refresh
        self.state = state              # chat state: only under self.lock
        self.lock = threading.RLock()   # guards state (main thread: /new, /agent; workers: turns)
        self.pending = {}               # MessageId -> {"handle", "sent", "body", "at"} (enqueue)
        self.done = collections.deque(maxlen=500)  # MessageIds already taken by a worker
        self.cond = threading.Condition()  # guards pending/done/running/stopping; wakes the workers
        self.running = {}               # lane (chat id) -> the Turn a worker runs there
        self.lane_free = {}             # lane -> monotonic end of its last turn (slot wait, next_message)
        self.stopping = False           # drain(): start nothing new
        self.album_seen = {}            # chat_album.key -> monotonic arrival of its latest photo
        # A busy marker left by a restart or power-off mid-task (nothing runs yet in a new
        # process) has a stale human_at: fall back to the normal clock from now.
        with self.cond:
            self.mark(idle_stop.on_restart(self.marker, int(time.time())))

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
                # spooled turns, decisions, pinned cards, GPU idle and gateway budget notices
                for feature in (mail_turns, job_failures, chat_decisions, overview, group_cards,
                                gpu_idle_notice, gateway_budget_notice):
                    feature.tick(self)
                self.idle_tick()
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
        cards = getattr(self, "group_cards", None)
        if kind := body.get("group_card_event"):
            if cards and kind in ("observe", "membership", "migration", "tap", "todo_fire", "todo_clear"):
                cards.submit(kind, body, receipt)
            else:
                self.delete(receipt)
            return
        if email_relay.wanted(body):
            self.delete(receipt)
            threading.Thread(target=email_relay.relay, args=(self.tg, body), daemon=True).start()
            return
        if ("reaction" in body or chat_decisions.PUSH_KEY in body  # never a turn, a reply or owner activity
                or body.get("command") == "pr_rescan"):
            return self.unattended(body, receipt)
        sent = int((m.get("Attributes") or {}).get("SentTimestamp") or 0)
        text = (body.get("text") or "").strip()
        task = body.get("task")
        if (cards and body.get("group_interaction") and cards.owner(body) and not task
                and not (text.startswith("/") and command_name(text) == "overview")):
            cards.submit("observe", body)
        if task:
            activity = self.activity()  # outside the lock: runs provider.sh
        elif str(body.get("user_id")) in self.allowed:
            with self.cond:
                self.mark(idle_stop.on_owner(self.marker, int(time.time())))
        if body.get("command") in self.BUTTONS:  # buttons: answered now
            self.button(body, mid, receipt, sent)
            return
        if body.get("file") and text.startswith("/") and command_name(text) == "here":  # /here as a caption
            body = dict(body, text="".join(text.split(None, 1)[1:]), here=True)
        elif not task and not body.get("file") and text.startswith("/"):  # other captions are never commands
            try:
                self.command(body, text, mid, receipt, sent)
            except Exception as e:  # noqa: BLE001
                log(f"error answering {text.split()[0]}: {e!r}")
            return
        with self.cond:
            self.enqueue(mid, {"handle": receipt, "sent": sent, "body": body})
            chat_album.arrived(self.album_seen, body)
            if task:
                self.mark(idle_stop.on_task_queued(self.marker, task.get("id"), activity, int(time.time())))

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

    def delete(self, receipt):
        if not receipt:  # an in-memory message (a re-run): nothing in SQS
            return
        try:
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=receipt)
        except Exception as e:  # noqa: BLE001
            log(f"sqs delete failed: {e!r}")

def main():
    global TIMEZONE
    cfg = load_chat_config()
    if not cfg:
        log(f"no /{RA_NAME}/chat parameter (wake bot not deployed); idling")
        time.sleep(600)
        return 0
    TIMEZONE = cfg.get("timezone") or "UTC"
    import host_status  # same directory
    bridge = Bridge(Telegram(host_config.bot_token(cfg, ssm)), sqs, cfg["queue_url"],
                    set(host_config.chat_users(cfg)), load_state(),
                    marker_path=idle_stop.MARKER, activity=host_status.default_agent_activity,
                    owner=next(iter(host_config.chat_users(cfg)), None))
    chat_titles.set_client(bridge.tg)  # "[Chat: …]" lines: group titles via getChat
    bridge.start()
    chat_decisions.start(bridge, cfg)  # decisions made while the bridge was down (a deploy restarts it)
    gpu_idle_notice.start(bridge)  # heads-up before the GPU box stops itself as idle
    bridge.group_cards = group_cards.GroupCards(bridge)
    overview.start(bridge)  # the pinned overview in the owner's private chat: first refresh on the next tick
    log(f"bridge up: queue {cfg['queue_url']}, agents {chat_agents()}, default {default_agent()}")
    threading.Thread(target=pr_sync.scan_all, args=(bridge.tg, bridge.owner), daemon=True).start()  # + webhook rescans

    def refresh_allowed():
        # Picks up allowlist changes from `make apply` without a restart.
        bridge.allowed = set(host_config.chat_users(load_chat_config() or cfg))

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())  # systemd stop: deploy restart, power-off
    bridge.run(refresh_allowed, stop)
    bridge.drain()
    return 0


if __name__ == "__main__":
    sys.exit(main())
