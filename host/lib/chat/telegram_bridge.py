#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd).

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages, runs the chosen agent headless,
and replies through the Bot API. Outbound traffic only; no inbound ports.

Each chat keeps a current conversation and its profile ID. /new PROFILE switches the selection.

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
Keep-awake hold: while turns are queued or running the bridge keeps one hold (awake_tick, lib/awake_holds.py), which
`agentctl idle-check` counts as activity.

Chat fallback starts a new conversation on another profile after a verified rejection. A quota
refusal offers a Continue button bound to the stalled turn and the target ID. Context is carried
only between matching logins. The switch notice names the profile to return to with /new.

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
from copy import deepcopy
import json
import pathlib
import signal
import sys
import threading
import time

import boto3

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))  # host/lib (run as a script from its package dir)
import named_profiles
import accounts  # same directory
import agent_memory  # same directory
import prompt_profile
import route_dispatch
from chat.settings_barrier import SettingsBarrier
from chat import chat_album, chat_decisions, chat_elsewhere, chat_reactions
from chat import chat_idle, chat_selection, chat_titles, conversations, group_cards, overview
from chat.chat_reply import NO_UPDATE, NOW_LINE, limit_note, no_update, parse_reply, usage_limit  # noqa: F401
from chat.chat_reply import profile_error, start_failure, unavailable_before_dispatch
from chat.chat_turn import RUN_TIMEOUT, Turn, collect, current_turn, kill_group, set_current_turn  # noqa: F401
from chat.chat_turn import (attempt_of, continue_route, guard_replay, keep_for_stay, load_route_state, plan_route, ran,
                            provider_result, run_with_typing, switch_agent as switch_chat_agent)
from chat.chat_turn import dispatch as dispatch_chat
from chat.chat_history import HISTORY_CHARS, HISTORY_MAX, handoff_prompt, remember  # noqa: F401
from chat.chat_history import with_summary
from chat import email_relay, gateway_budget_notice, gpu_idle_notice, gpu_wake
import awake_holds  # same directory
import host_config  # same directory
import idle_stop
import job_routes
from devjobs import job_failures, pr_sync
from chat import mail_turns
from chat import telegram_files, telegram_reply
from ra_common import Failed, destinations
from tracing import tracing, turn_record
from chat import task_execution, unattended_turn
from chat.telegram_format import BUTTON, continue_button, notice
from chat.bridge_controls import Controls
from chat.bridge_workers import DRAIN_SECONDS, MAX_TURNS, TASK_TURNS, Workers, exclusive, lane  # noqa: F401
from chat.telegram_api import TG_LIMIT, Telegram  # noqa: F401  (dev_jobs uses tb.Telegram)
from chat.telegram_reply import send_turn_reply
from chat.text_turn import InboundText

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
RA_NAME = host_config.ra_name()
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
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
    return accounts.logged_in(agent, account)


def chat_agents():
    """Providers that implement provider_chat."""
    return job_routes.chat_capable(RA_ROOT)


# --- State -------------------------------------------------------------------

def load_state():
    try:
        state = json.loads(STATE_FILE.read_text())
        if not isinstance(state, dict):
            return {}
        default = default_agent()
        for chat in state.values():
            conversations.migrate_profile(chat, default)
            for parked in (chat.get("convs") or {}).values():
                conversations.migrate_profile(parked, default)
        return state
    except (OSError, ValueError):
        return {}


def save_state(state):
    host_config.write_json(STATE_FILE, state, indent=1)


# --- Agent -------------------------------------------------------------------

def now_text():
    return telegram_files.local_now(TIMEZONE).strftime("%A %Y-%m-%d %H:%M")


TG = None  # the bridge's Telegram client (Bridge sets it): side notices from run_agent, e.g. gpu_wake's


def agent_features(agent, model=None, *, timeout=10):  # optional provider_features, as a set; model: the conversation's
    return telegram_files.provider_features(RA_ROOT, agent, model=chat_selection.model_env(agent, model), timeout=timeout)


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


@host_config.turn_settings()
def run_agent(agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None, trace=None,
              task_kind=None, conv_id=None, model=None, destination=None, execution_defaults=None, ordered=False,
              replay_check=None, sandbox=None):
    """Run one provider turn. Return (session_id, reply, limit) and update the caller's trace."""
    caller, trace = trace, dict(trace or {}, provider=agent,
                                account=job_routes.binding(agent, account or accounts.DEFAULT, RA_ROOT),
                                message_chars=len(text or ""))
    trace.update(Turn.queue_of(turn or current_turn()))  # queue_ms, slot_wait_ms, concurrency (Bridge.next_message)
    trace["trace_id"] = tracing.valid_trace_id(trace.get("trace_id")) or tracing.new_trace_id()
    trace.setdefault("attachments", len(images or ()))
    trace["resumed"] = bool(session)
    sandbox = accounts.codex_sandbox(agent, sandbox or (destination.sandbox if destination else None))
    trace["sandbox"] = sandbox
    started = time.monotonic()
    trace.pop("execution", None)
    if task_kind == "task" or destination is not None:
        account, model, refused = task_execution.begin(trace, caller, agent, account, model, destination,
                                                       RUN_TIMEOUT, execution_defaults, RA_ROOT)
        if refused:
            return refused
    else:
        model = chat_selection.model_env(agent, model)
    launch = {"execution": trace["execution"]} if "execution" in trace else {}
    if sandbox:
        launch["sandbox"] = sandbox
    if ordered:
        launch["ordered"] = True
        if replay_check is not None:
            launch["replay_check"] = replay_check
        if task_kind and not session and turn is None:
            turn = current_turn()
    result, outcome, reason, out = _run_agent(agent, session, text, chat_id, user_id, turn, images, account,
                                              trace["trace_id"], task_kind, conv_id or getattr(turn, "conv_id", None),
                                              model, **launch)
    trace["requested_model"] = model
    tracing.write_bridge_turn(trace, result[0], outcome, reason, out, started)
    turn_record.kill_strays(trace["trace_id"])  # nothing the turn started outlives it detached
    (caller if isinstance(caller, dict) else {}).update(trace_id=trace["trace_id"], outcome=outcome, reason=reason,
                                                        error=result[1] if outcome == "error" else None,
                                                        execution=trace.get("execution") or None)
    if turn is not None:
        turn.metrics = tracing.metrics_from_reply(out)  # context size for the idle notice (lib/chat/chat_idle.py)
    return result


def _run_agent(agent, session, text, chat_id, user_id, turn, images, account, trace_id, task_kind=None, conv_id=None,
               model=None, execution=None, ordered=False, replay_check=None, sandbox=None):
    """run_agent's work -> ((session_id, reply, limit), outcome, reason, stdout) for the turn event."""
    unattended = ordered and bool(task_kind) and not session
    check_abort = turn and (unattended or turn.change is not None)
    if check_abort and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, ""
    extra = dict(RA_INSTRUCTIONS=instructions(agent), RA_AGENT=agent, RA_TRACE_ID=trace_id,
                 RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""), RA_IMAGES="\n".join(images),
                 RA_TASK_KIND=task_kind or None, RA_CONV_ID=conv_id or None, RA_MODEL=model or None,
                 RA_CODEX_SANDBOX=sandbox,
                 RA_ORDERED_ROUTE="1" if ordered else None,
                 RA_UNATTENDED_ROUTE="1" if unattended else None)  # None: unset
    timeout = task_execution.launch_options(execution, extra, RUN_TIMEOUT)
    down = gpu_wake.before_turn(RA_ROOT, agent, TG, chat_id, trace_id, extra)  # the GPU box of a local-model agent
    if check_abort and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, ""
    if down:  # as if provider_chat said "unavailable": the same fallback (chat_turn, unattended_turn)
        if execution:
            execution.clear()
        return unavailable_before_dispatch(agent, down, ordered), "error", "unavailable", ""
    try:
        legacy_resume = not task_kind and accounts.saved_gateway_work(agent, account, session, RA_ROOT)
        p = accounts.start_chat(agent, account or accounts.DEFAULT, session, extra, RA_ROOT,
                                legacy_gateway_resume=legacy_resume, errors="replace")
    except (ValueError, OSError) as e:
        return start_failure(agent, e, unattended, ordered and not task_kind)
    if turn:
        turn.started(p)
    prompt = "" if unattended and turn and turn.aborted else with_now(text, chat_id)
    if replay_check and (blocked := guard_replay(p, replay_check, turn, KILL_WAIT)):
        return blocked
    out, err, timed_out = collect(p, prompt, turn, timeout, KILL_WAIT)
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, out
    return provider_result(agent, p, out, err, timed_out, timeout)


def labeled(profile, reply):
    return f"[{profile}] {reply}"


# --- Messages ----------------------------------------------------------------

UNKNOWN = notice("❓ Unknown command", "Send /help for the list.")


def chat_account(chat):
    """The account of the current session, including saved gateway Work sessions."""
    return chat_selection.resume_account(chat or {}, default_agent())


def new_chat(agent=None, account=accounts.DEFAULT):
    return {"profile_id": chat_selection.legacy_id(agent or default_agent(), account), "session": None}


@host_config.turn_settings()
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
        return switch_agent(tg, state, key, msg, agents, turn)
    inbound = None
    if text and not (msg.get("command") or msg.get("here") or text.startswith("/")
                     or msg.get("file") or msg.get("files") or msg.get("media_group_id")):
        inbound = telegram_reply.inbound_text(msg, RA_NAME)
        key, text = inbound.destination.chat_id, inbound.text
    trace_id = (inbound.trace_id if inbound else tracing.valid_trace_id(msg.get("trace_id"))) or tracing.new_trace_id()
    route_state = load_route_state(trace_id)
    preserve_route = route_state is None or route_state.get("chain") is not None
    if msg.get("command") == "stay":  # lib/chat/bridge_controls.py went back; run the same text here
        r = msg.get("rerun") or {}
        with turn.lock:
            if turn.aborted or older_than_new(state, key, turn):
                return
            sel = current_selection(state, key, preserve_route=preserve_route)
        images = r.get("images") or []
        saved_files = r.get("saved_files") or ()
        if saved_files:
            msg = dict(msg, reply_to=r.get("reply_to"))
        return chat_turn(tg, state, key, msg, turn, sel, r.get("prompt") or "", r.get("brief"), images,
                         r.get("need"), attachments=len(saved_files or r.get("saved_paths") or images),
                         message=r.get("message"), saved_files=saved_files, saved_paths=r.get("saved_paths") or (),
                         route_state=route_state, trace_id=trace_id, agents=agents)
    file = msg.get("file") if isinstance(msg.get("file"), dict) else None
    files = [f for f in msg.get("files") or [] if isinstance(f, dict)] or ([file] if file else [])  # album
    if not text and not files:
        return "noop", "empty_message"

    tb = sys.modules[__name__]
    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            return "refused", "stopping" if turn.aborted and turn.abort_reason == "stopping" else "superseded"
        sw, note = telegram_reply.route_reply(tb, state, key, msg, turn, agents,
                                              preserve_route=preserve_route, inbound=inbound)
        agent, session, account = current_selection(state, key, preserve_route=preserve_route)
    if note:  # the switch notice goes out before anything runs
        tg.send(chat_id, note[0], reply_to=msg.get("message_id"), buttons=note[1])
    images, saved_files = [], []
    if files:
        now = telegram_files.local_now(TIMEZONE)
        saved_files = [(str(path), item) for path, item in telegram_files.save_many(tg, msg, files, now)]
        images = [path for path, item in saved_files if telegram_files.is_image(item)]
        if not saved_files:
            return sw and keep_for_stay(tb, tg, state, key, msg, turn, sw, None, None, (), None)
    message = text  # Context-free text. Ordered attachments are added after preflight.
    if saved_files:
        brief = None
    else:
        text, brief = telegram_reply.prompt_and_brief(message, msg.get("reply_to"), agents)
    back = sw and keep_for_stay(tb, tg, state, key, msg, turn, sw, text, brief, images, None, message,
                               preserve_route=preserve_route, saved_files=saved_files)
    if back:  # "stay" was tapped while the file downloaded: run it in the previous conversation
        sw, (agent, session, account) = None, back
        trace_id = tracing.valid_trace_id(msg.get("trace_id")) or trace_id
    return chat_turn(tg, state, key, msg, turn, (agent, session, account), text, brief, images, None,
                     len(saved_files), message=message,
                     saved_files=saved_files,
                     route_state=route_state, trace_id=trace_id, inbound=inbound, agents=agents)


def turn_kind(body):
    """"task" (never aborted by /new; task idle clock): scheduled, mail, jobfail and decision turns; else "chat"."""
    return "task" if any(body.get(k) for k in ("task", "mail", "jobfail", chat_decisions.KIND)) else "chat"


def current_selection(state, key, *, preserve_route=False):
    """(agent, session, account) of the chat's current conversation (made one if new). Caller holds the lock."""
    chat = conversations.ensure(state.setdefault(key, {}), default_agent())
    dest = chat_selection.current(chat)
    return dest.agent if dest else "", chat["session"], chat_selection.resume_account(chat)


def chat_turn(tg, state, key, msg, turn, sel, text, brief, images, need, attachments=0, *,
              message=None, saved_files=(), saved_paths=(), route_state, trace_id, agents,
              inbound: InboundText | None = None):
    """Run, save and index a turn in the selected conversation."""
    agent, session, account = sel
    trace = {"trace_id": trace_id, "entry": "telegram", "attachments": attachments}
    ordered = route_state is not None
    with turn.lock:
        if turn.aborted:
            return "refused", "superseded"
        chat = state.get(key) or {}
        turn.conv_id = chat.get("conv_id")  # RA_CONV_ID: agent-dev records it (lib/devjobs/job_failures.py)
        profile_id = chat_selection.profile_id(chat, default_agent())
        context = chat_idle.context_line(chat.get("ctx"))
        summary = chat.get("previous_summary")
    unavailable, catalog_failed = None, False
    try:
        profiles, registry = chat_selection.catalog()
    except Failed:
        profiles, registry = {}, named_profiles.registry({})
        unavailable, catalog_failed = "The profile catalog is unreadable.", True
    dest = chat_selection.target(profile_id, registry)
    label = chat_selection.name(profile_id, registry)
    model = dest.alias if dest else None
    selected = job_routes.make_selection("chat", dest, "selected", "selected", ordered=True,
                                         ref=destinations.Ref(profile_id))
    route = None
    if ordered:
        selected, route = plan_route(route_state, selected, registry, account)
    options = dict(named_profiles.launch_args(profiles, dest), ordered=True)
    if not unavailable:
        if not dest:
            unavailable = "The profile is unavailable."
        elif accounts.saved_gateway_work(agent, account, session, RA_ROOT):
            try:
                chat_selection.check_work_dir(agent, account, RA_ROOT)
                options.pop("destination", None)
            except ValueError as e:
                unavailable = str(e)
        else:
            explicit_chain = route_state is not None and route_state.get("chain") is not None
            unavailable = job_routes.problem(selected, agents, check_login=explicit_chain, root=RA_ROOT)

    needs = {need} if need else set()
    if saved_files or (not unavailable and need and saved_paths):
        entries = {d.ref.id: d for d in registry.values() if d.agent in agents}
        if dest:
            entries[profile_id] = dest
        selectors = {id_: chat_selection.new_text(id_, registry).removeprefix("/new ") for id_ in entries}
        targets = {selectors[id_]: d for id_, d in entries.items()}

        def features_of(selector):
            d = targets[selector]
            return agent_features(d.agent, d.alias)

        selector = selectors.get(profile_id, profile_id)
        if saved_files:
            message, images, needs = telegram_files.prepare_saved(
                tg, msg, saved_files, message, selector, targets, features_of, check_features=not unavailable)
            if message is None:
                job_routes.record(selected, "refused", "unsupported_attachment", trace_id)
                return "refused", "unsupported_attachment"
            text, brief = telegram_reply.prompt_and_brief(message, msg.get("reply_to"), agents)
        elif need not in features_of(selector):
            job_routes.record(selected, "refused", "unsupported_attachment", trace_id)
            telegram_files.send_unsupported(tg, msg, selector, need, saved_paths, targets, features_of)
            return "refused", "unsupported_attachment"
    chat_decisions.catch_up(state)  # a tap a moment ago: its line in this turn, not the next one
    prompt = chat_reactions.for_turn(state, key, turn, text, TIMEZONE, save_state)  # + the owner's reactions
    prompt = chat_elsewhere.for_turn(state, key, turn, prompt, TIMEZONE, save_state, trace["trace_id"])  # other chats
    if turn.aborted:
        return "refused", "superseded"
    if unavailable == f"{agent} isn't available on this host":
        unavailable = "The profile is unavailable on this host."

    def attempt(sel, step):
        step.started()
        reply = run_with_typing(run_agent, tg, agent, session, context + with_summary(prompt, summary),
                                msg, turn, images, account, trace, model, **options)
        return attempt_of(turn, reply, trace)

    problem = route_dispatch.Skip(unavailable, "provider_preflight") if unavailable else None
    result, walk_note = dispatch_chat(sys.modules[__name__], route, selected, problem, attempt, needs, agents,
                                      None if catalog_failed else registry, trace["trace_id"])
    reply = ran(result)
    if reply is None:
        _, reply, limit = unavailable_before_dispatch(agent, unavailable, True)
    else:
        session, reply, limit = reply
    fallback_note = None
    failed = limit is None and trace.get("outcome") == "error"
    if failed:
        reply = profile_error(label, trace.get("reason"), model)
    if limit is not None and not turn.aborted:
        if route is not None:
            route["reason"] = limit_note(label, limit)
        fallback_note = walk_note
    conv = None

    def update(chat):
        nonlocal conv
        if limit is not None:  # keep the unanswered message (and its file) for "Continue with <fallback>"
            chat["stalled"] = {"text": prompt, "resets": limit.get("resets"), "images": images,
                               "need": need, "brief": brief, "trace_id": trace["trace_id"]}
            if saved_files or route is not None:
                chat["stalled"]["needs"] = sorted(needs)
            if route is not None:
                chat["stalled"]["route"] = route
                chat["stalled"]["message"] = message
            elif route_state is None:
                chat["stalled"]["route"] = {}
        else:
            chat.pop("stalled", None)  # answered: an old "Continue with" button is now stale
            if trace.get("outcome") != "error":
                chat.pop("previous_summary", None)
            remember(chat, "user", brief)
            remember(chat, "assistant", reply, profile_id)
        conv = conversations.record(chat, default_agent(), msg.get("text") or brief,
                                    chat_idle.context_of(turn.metrics) if limit is None else None)
    if not commit_turn(state, key, turn, agent, account, session, "turn", update):
        return
    parts = []  # an answered reply's sent parts: its last one carries the idle notice (lib/chat/chat_idle.py)
    if limit is not None:
        if route is None:
            offer_fallback(tg, msg, label, limit, note=fallback_note)
        ids = []
    else:
        display = reply if failed or profile_id == chat_selection.legacy_id(default_agent()) else labeled(label, reply)
        ids, parts = send_turn_reply(tg, msg, display, inbound)
    conversations.save_reply(state, key, turn.lock, save_state, conv, [msg.get("message_id")])
    conversations.save_reply(state, key, turn.lock, save_state, conv, ids, reply, parts)
    if limit is None and trace.get("outcome") != "error":
        chat_idle.nudge(tg, state, key, turn, save_state, msg["chat_id"], conv, trace["trace_id"])
    if route is not None and limit is not None:
        return continue_route(sys.modules[__name__], tg, state, key, msg, agents, turn, route,
                              label, limit, fallback_note, trace["trace_id"], inbound=inbound)


def commit_turn(state, key, turn, agent, account, session, what, update):
    return conversations.commit_turn(state, key, turn, new_chat(agent, account), session, what, update, save_state)


def offer_fallback(tg, msg, profile, limit, *, routed=None, note=None):
    """Offer a retry bound to this stalled turn and its target profile ID."""
    if limit.get("unavailable"):
        head = notice("⚠️ Profile unavailable", ("Profile", profile), ("Reason", limit["unavailable"]))
    else:
        head = notice("⏳ Usage limit reached", ("Profile", profile), ("Resets", limit.get("resets")))
    if routed and routed.get("target"):
        id_ = routed["target"]
        tg.send(msg["chat_id"], notice(head, ("Next profile", routed["label"]), ("Profile ID", id_)), reply_to=msg.get("message_id"),
                buttons=[(continue_button(routed["label"]), f"chat:fallback:{id_}:{routed['offer']}"),
                         (BUTTON["wait"], "chat:wait")])
        return
    tg.send(msg["chat_id"], notice(head, note), reply_to=msg.get("message_id"))


def switch_agent(*args, **kwargs):
    return switch_chat_agent(sys.modules[__name__], *args, **kwargs)


def older_than_new(state, key, turn):
    """True for a chat message or "Continue with" tap sent before the chat's latest /new
    (SQS can deliver it after the /new): it belongs to the thrown-away conversation."""
    new_at = (state.get(key) or {}).get("new_at") or 0
    if turn.sent and turn.sent < new_at:
        log(f"chat {key}: dropped a message sent before the latest /new")
        return True
    return False


def new_conversation(state, key, profile_id, sent=0, *, previous_summary="", carry=None):
    """Save a fresh conversation before publishing it to the workers. Caller holds the state lock."""
    chat = fresh_conversation(state.get(key, {}), profile_id, sent, previous_summary=previous_summary, carry=carry)
    save_chat(state, key, chat)


def fresh_conversation(previous, profile_id, sent, *, previous_summary="", carry=None):
    chat = deepcopy(previous)
    conversations.start_new(chat, profile_id)
    if previous_summary:
        chat["previous_summary"] = previous_summary
    if sent:
        chat["new_at"] = sent
    if carry:
        conversations.carry(chat, carry, sent)
    return chat


def save_chat(state, key, chat, *, change=None):
    """Save before publishing. Hold the state lock and, for a change, the queue condition."""
    save_state({**state, key: chat})
    state[key] = chat
    if change:
        change.mark_applied()


def agent_report(chat, agents, checker=None):
    return chat_selection.agent_report(chat, agents, default_agent(), checker)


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
# /new holds later turns while it resolves the requested profile. Once applied, it kills the
# older running chat turn of that chat only (provider_chat's process group; Turn.aborted makes its
# worker send and save nothing from it), drops that chat's older waiting messages, and
# resets the chat state. Scheduled task runs aren't part of the conversation and are left alone.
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
#   - Commands are deleted when handled. Exception: "/new PROFILE -- message" stays in
#     SQS as the pending turn for <message> (if the bridge restarts first, the /new is simply
#     done again).
#
# Stopping (SIGTERM: deploy restart, power-off): Bridge.drain (lib/chat/bridge_workers.py).


def queue_timestamp(message):
    return int((message.get("Attributes") or {}).get("SentTimestamp") or 0)


class Bridge(Controls, Workers):
    tb = sys.modules[__name__]  # bridge_controls reaches this module's functions through it

    def __init__(self, tg, sqs_client, queue_url, allowed, state, marker_path=None, activity=None, owner=None,
                 keep_awake=False):
        self.tg, self.sqs, self.queue_url = tg, sqs_client, queue_url
        self.tb.TG = tg  # run_agent's side notices (gpu_wake)
        self.owner = owner              # the owner's chat (= user) id for forwarded-email turns; None: off
        # idle_stop marker (None: don't keep one, e.g. tests); activity() -> the default
        # agent's last transcript write (epoch), snapshotted when a task is queued.
        self.marker_path, self.activity = marker_path, activity or (lambda: 0)
        self.marker = idle_stop.read_marker(marker_path) if marker_path else {}
        # A keep-awake hold while turns are queued or running (awake_tick; off in tests).
        self.keep_awake, self.awake_busy, self.awake_at = keep_awake, None, 0.0
        self.allowed = allowed          # replaced (not mutated) by main() on refresh
        self.state = state              # chat state: only under self.lock
        self.lock = threading.RLock()   # guards state (main thread: /new, /agent; workers: turns)
        self.pending = {}               # MessageId -> {"handle", "sent", "body", "at"} (enqueue)
        self.done = collections.deque(maxlen=500)  # MessageIds already taken by a worker
        self.cond = threading.Condition()  # guards pending/done/running/stopping; wakes the workers
        self.settings_barrier = SettingsBarrier(self.cond, self.setting_report)
        self.running = {}               # lane (chat id) -> the Turn a worker runs there
        self.lane_free = {}             # lane -> monotonic end of its last turn (slot wait, next_message)
        self.stopping = False           # drain(): start nothing new
        self.init_ci()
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
        for m in sorted(r.get("Messages", []), key=queue_timestamp):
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
                self.ci_tick()
                self.poll(wait)
                # spooled turns, decisions, pinned cards, GPU idle and gateway budget notices
                for feature in (mail_turns, job_failures, chat_decisions, overview, group_cards,
                                gpu_idle_notice, gateway_budget_notice):
                    feature.tick(self)
                self.idle_tick()
                self.awake_tick()
            except Exception as e:  # noqa: BLE001
                log(f"poll error (retrying in {backoff} s): {e!r}")
                time.sleep(backoff)

    def awake_tick(self):
        """Keeps one keep-awake hold (source "bridge", awake_holds) while chat turns, tasks included, are queued or
        running: refreshed every awake_holds.EVERY s, released once nothing waits. agentctl idle-check counts it."""
        if not self.keep_awake:
            return
        with self.cond:
            busy = bool(self.pending or self.running)
        now = time.monotonic()
        if busy == self.awake_busy and now - self.awake_at < awake_holds.EVERY:
            return
        if awake_holds.sync("bridge", {"turns": "chat turns queued or running"} if busy else {}):
            self.awake_busy, self.awake_at = busy, now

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
        sent = queue_timestamp(m)
        cards = getattr(self, "group_cards", None)
        if kind := body.get("group_card_event"):
            if cards and kind in ("observe", "membership", "migration", "tap", "todo_fire", "todo_clear"):
                if kind == "tap" and body.get("action") == "go" and cards.owner(body):
                    body["trace_id"] = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
                    self.settings_barrier.submit(str(body["chat_id"]), sent, body, "go",
                                                 lambda change: cards.submit(kind, body, receipt, change=change),
                                                 skip=lambda: self.delete(receipt))
                else:
                    cards.submit(kind, body, receipt)
            else:
                self.delete(receipt)
            return
        if email_relay.wanted(body):
            if email_relay.changes_routing(body):
                def apply():
                    self.delete(receipt)
                    email_relay.run_routes_approval(self.tg, body, complete=self.setting_result)

                self.start_setting(body, sent, "routing", apply, receipt)
                return
            self.delete(receipt)
            threading.Thread(target=email_relay.relay, args=(self.tg, body), daemon=True).start()
            return
        if ("reaction" in body or chat_decisions.PUSH_KEY in body  # never a turn, a reply or owner activity
                or body.get("command") in ("pr_rescan", "ci_run")):
            return self.unattended(body, receipt)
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
        if (body.get("command") in ("idle_summary", "fallback")
                and str(body.get("user_id")) in self.allowed):
            self.queue_setting_turn(body, mid, receipt, sent)
            return
        if body.get("command") in self.BUTTONS:  # buttons: answered now
            if (str(body.get("user_id")) in self.allowed
                    and body["command"] in ("go", "stay", "idle_new")):
                self.start_setting(body, sent, body["command"], lambda: self.button(body, mid, receipt, sent), receipt)
            else:
                self.button(body, mid, receipt, sent)
            return
        if body.get("file") and text.startswith("/") and command_name(text) == "here":  # /here as a caption
            body = dict(body, text="".join(text.split(None, 1)[1:]), here=True)
        elif not task and not body.get("file") and text.startswith("/"):  # other captions are never commands
            name = command_name(text)
            if str(body.get("user_id")) in self.allowed and (name == "new" or
                                                            name == "chats" and len(text.split()) > 1):
                self.start_setting(body, sent, name, lambda: self.command(body, text, mid, receipt, sent), receipt)
                return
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
    policy = host_config.instance_policy().load()
    required = (policy or {}).get("channels", {}).get("telegram") is True
    cfg = load_chat_config()
    if not cfg:
        if required:
            log(f"Telegram is enabled. Set up the /{RA_NAME}/chat parameter and its bot token.")
            return 1
        log(f"no /{RA_NAME}/chat parameter (wake bot not deployed); idling")
        time.sleep(600)
        return 0
    if required and (not cfg.get("queue_url") or not cfg.get("bot_token_parameter")
                     or not host_config.chat_users(cfg)):
        log(f"Telegram is enabled. Check the queue, bot token and allowed users in /{RA_NAME}/chat.")
        return 1
    token = host_config.bot_token(cfg, ssm)
    if required and not token.strip():
        log("Telegram is enabled. Set its bot token in SSM.")
        return 1
    TIMEZONE = cfg.get("timezone") or "UTC"
    import host_status  # same directory
    bridge = Bridge(Telegram(token), sqs, cfg["queue_url"],
                    set(host_config.chat_users(cfg)), load_state(),
                    marker_path=idle_stop.MARKER, activity=host_status.default_agent_activity,
                    owner=next(iter(host_config.chat_users(cfg)), None), keep_awake=True)
    chat_titles.set_client(bridge.tg)  # "[Chat: …]" lines: group titles via getChat
    bridge.start()
    chat_decisions.start(bridge, cfg)  # decisions made while the bridge was down (a deploy restarts it)
    bridge.init_ci(bridge.activity_bucket, STATE_FILE.with_name("ci-receipts.json"))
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
