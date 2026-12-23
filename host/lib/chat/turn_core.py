"""The chat bridge's neutral turn core: chat state, running an agent turn and saving it.

Platform-neutral: a turn talks to a turn_channel.TurnChannel. lib/chat/chat_bridge.py's Bridge (the queue loop)
runs handle() on its workers; lib/chat/telegram_bridge.py builds the Telegram channel and starts it.

Each chat keeps a current conversation and its profile ID. /new PROFILE switches the selection.

Except for /reasoning, slash commands (COMMANDS: /new, /agent, /host, /usage, /jobs, /job, /stopjob, /overview ...) are answered straight
away, even while an agent turn runs; /new also throws away the chat's unfinished turn. Agent work runs on MAX_TURNS
worker threads: different chats run at the same time, one chat's turns stay in message order, one at a time (see
"Main loop" in lib/chat/chat_bridge.py). Every message to an agent starts with a fresh "[Now: …]" line.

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
Keep-awake hold: while turns are queued or running the bridge keeps one hold (Workers.awake_tick,
lib/awake_holds.py), which `agentctl idle-check` counts as activity.

Chat fallback: a replay-safe refusal (quota included) or a preflight skip switches the chat at once to the next
eligible profile of the message's plan (lib/chat/chat_turn.py continue_route), on any login: a new conversation
with a handoff pointer to the stalled one, whose history goes with the stalled message through the transcript store
(lib/chat/chat_handoff.py), as after Switch model ▸. The switch notice names the profile to return to with /new. At
the end of the walk one notice (limit_notice), no buttons; the message stays stalled.

Email/Drive share approvals, /sendas taps and status requests (signed by the Lambda) and new repos the owner
approved (ra-repo) go to lib/chat/email_relay.py.

Files ("file": photo/document metadata): lib/chat/chat_files.py; an album's photos (same "media_group_id") run
as one turn: lib/chat/chat_album.py. Replies/quotes ("reply_to"): lib/chat/chat_quotes.py.

Conversations (lib/chat/conversations.py): a chat keeps every conversation, the current one inline. Replying to
a message of another conversation (agent replies, task results, the owner's own messages are indexed by
message_id) switches to it: a notice with a "stay" button goes out first, then the turn runs there. /here
never switches; /new or /here sent as a reply hands the quote on (bare: to the next message, chat "carry").
/where shows the current one. Idle notice: lib/chat/chat_idle.py. Buttons, /new, /here, /where: lib/chat/bridge_controls.py.
Emoji reactions ("reaction", private chats and groups): stored, then context lines on that conversation's next turn
(lib/chat/chat_reactions.py). Owner decisions the Lambda pushes ("activity_event"): the same kind of line, at once
(lib/chat/chat_decisions.py receive); a chat turn reads any newer ones first (catch_up) before it takes its lines.
The "[Feed since …]" line summarizes other conversations in owner chats (lib/chat/chat_elsewhere.py).
Open loops (lib/board/) goes before it when the adapter shares the list (lib/chat/board_share.py).

provider_chat contract (in host/providers/<name>/provider.sh):
  provider_chat [CONVERSATION_ID]   message on stdin (first line "[Now: <local time> <tz>]", then "[Chat: …]");
                                    runs in its own process group (/new kills it); prints one JSON line:
                                    {"session_id": "...", "text": "...", "error": null|"..."}
                                    plus "limited": true, "resets": "<text>" when the
                                    provider's usage limit is hit, or "unavailable": "<plain reason>"
                                    when it couldn't reach its model (then the fallback answers).
                                    A failed subscription resume sets "session_gone": true only
                                    when the native session is missing.
  Environment it gets:
    RA_INSTRUCTIONS   extra instructions for the agent (lib/prompts/agent-tasks.md, filled in, plus
                      lib/prompts/agent-memory.md unless provider.sh defines provider_native_memory);
                      pass them however the CLI supports (system prompt, instructions file)
    RA_CHAT_ID, RA_USER_ID, RA_AGENT   used by the agent-tasks and tg-send tools; RA_CHAT_ID is also kept
                      by sudo for the ra-* tools, whose approval requests go back to this chat
                      (scheduled tasks: the task's chat; dev jobs: none); RA_CONV_ID (chat turns): agent-dev, ra-*
    RA_PLATFORM       the chat platform of RA_CHAT_ID ("telegram"; unset with no chat): agent-tasks sends it with
                      the chat id, tg-send picks its notice adapter by it (docs/architecture/chat-channels.md)
    RA_TASK_KIND      "task", "followup" (no follow-up chains), "jobfail", "decision", "mail", "peer_mail", "prsub";
                      root records the kind before the prompt goes out (lib/tracing/turn_record.py)
    RA_READONLY       1 for PR subscriptions. These require provider_chat_no_tools.
    RA_TASK_ID        a scheduled run's task id (task, followup, checkin): root records it with the turn, and signs
                      it with agent-tasks requests (the wake bot checks that task's grants, never this variable)
    RA_IMAGES         paths (one per line) of images sent with this message, for CLIs with an image flag
    RA_GPU_READY      1 when the bridge saw the GPU box healthy, or woke it (lib/chat/gpu_wake.py): don't wake it again
    RA_TRACE_ID       the request's trace id (lib/tracing/tracing.py): inherited by the agent's commands, kept by
                      sudo for the ra-* tools (their action events carry it)
  The JSON line may also carry "metrics" ({model, duration_ms, num_turns, total_cost_usd, usage}): the
  bridge writes one turn trace event per call (lib/tracing/tracing.py, docs/ARCHITECTURE.md "Tracing").
"""

from copy import deepcopy
import json
import pathlib
import sys
import time

import named_profiles
import accounts  # same directory
import agent_memory  # same directory
import prompt_profile
import route_dispatch
from chat import chat_decisions, chat_elsewhere, chat_reactions
from chat import board_share, live_reply, recall_shadow
from board import context as board_context
from chat import chat_idle, chat_selection, chat_titles, conversations
from chat.chat_reply import NO_UPDATE, NOW_LINE, limit_note, no_update, parse_reply, usage_limit  # noqa: F401
from chat.chat_reply import final_text, profile_error, start_failure, unavailable_before_dispatch
from chat.chat_turn import RUN_TIMEOUT, Turn, collect, current_turn, kill_group, set_current_turn  # noqa: F401
from chat.chat_turn import (attempt_of, continue_route, guard_replay, keep_for_stay, load_route_state, plan_route, ran,
                            provider_result, run_with_typing)
from chat.chat_turn import dispatch as dispatch_chat
from chat.chat_history import HISTORY_CHARS, HISTORY_MAX, remember  # noqa: F401
from chat import chat_handoff
from chat import DEFAULT_PLATFORM, channel_platform, gpu_wake
import host_config  # same directory
import job_routes
from devjobs import job_failures, pr_sub_turns
from chat import mail_turns
from chat import chat_files, chat_quotes, reply_prefix
from ra_common import Failed, destinations
from tracing import tracing, turn_record
from chat import chat_reply, owner_notice, reasoning, task_execution, transcript_record, unattended_turn
from chat import turn_channel as turn_channel_api
from chat.notice_format import notice
from chat import bridge_buttons
from chat.bridge_controls import COMMANDS, command_name  # noqa: F401
from chat.chat_quotes import send_turn_reply
from chat.text_turn import InboundText

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
RA_NAME = host_config.ra_name()
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
KILL_WAIT = 10  # after killing provider_chat, wait at most this long for its output pipes to close
TIMEZONE = "UTC"  # legacy fallback and standalone callers
_runtime_settings = False  # telegram_bridge.main() turns it on: the owner's time zone from the runtime settings

log = host_config.log


def default_agent():
    return host_config.default_agent()


def fallback_agents():
    """agent_settings.chat_fallback: providers the chat falls back to when an agent hits its usage limit."""
    return host_config.chat_fallback()


def logged_in(agent, account=None):
    return accounts.logged_in(agent, account or accounts.default())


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

def timezone_name():
    return host_config.owner_tz_name() if _runtime_settings else TIMEZONE


def now_text(tz_name=None):
    return chat_files.local_now(tz_name or timezone_name()).strftime("%A %Y-%m-%d %H:%M")


NOTICES = None  # the bridge's main channel (Bridge sets it): side notices of a run_agent outside a bridge turn


def turn_channel():
    """The channel of the turn this worker thread runs (Bridge.dispatch_turn sets Turn.channel: its body's platform's),
    else the bridge's main one: where run_agent's side notices (gpu_wake's) go."""
    return getattr(current_turn(), "channel", None) or NOTICES


def turn_platform():
    """The chat platform of the turn being run (its channel's), for RA_PLATFORM."""
    return channel_platform(turn_channel())


def agent_features(agent, model=None, *, timeout=10):  # optional provider_features, as a set; model: the conversation's
    return chat_files.provider_features(RA_ROOT, agent, model=chat_selection.model_env(agent, model), timeout=timeout)


def instructions(agent=None):
    """lib/prompts/agent-tasks.md filled in, plus lib/prompts/agent-memory.md (+ MEMORY.md) for agents without native
    memory; the shorter lean files for an agent with that profile (lib/prompt_profile.py)."""
    tz_name = timezone_name()
    text = prompt_profile.instructions(agent, tz_name, now_text(tz_name), chat_files.FILES_DIR)
    return agent_memory.with_memory(agent, text) if agent else text


def with_now(text, chat_id=None, platform=DEFAULT_PLATFORM):
    """Every message to an agent starts with a fresh "[Now: …]" line, then "[Chat: …]" (chat_line).
    RA_INSTRUCTIONS has {NOW} too, but some CLIs apply instructions only when a conversation starts (codex's
    developer_instructions): on a resumed one the agent would see when it began and get "today" wrong."""
    tz_name = timezone_name()
    return f"[Now: {now_text(tz_name)} {tz_name}]\n" + chat_line(chat_id, platform) + text


def chat_line(chat_id, platform=DEFAULT_PLATFORM):
    """'[Chat: …]\n' for the agent's message, '' with no chat. Group titles, their cache and lookups, and the
    private/group rule are Telegram's (lib/chat/chat_titles.py): another platform's chat is named by its platform and
    id only, never looked up or cached as a Telegram chat."""
    if platform == DEFAULT_PLATFORM:
        return chat_titles.context_line(chat_id, end="\n")
    chat = chat_titles.clean(chat_id)
    return f"[Chat: {platform} chat {chat}]\n" if chat else ""


@host_config.turn_settings()
def run_agent(agent, session, text, chat_id=None, user_id=None, turn=None, images=(), account=None, trace=None,
              task_kind=None, conv_id=None, model=None, destination=None, execution_defaults=None, ordered=False,
              replay_check=None, sandbox=None, reply_texts=False, final_out=None):
    """Run one provider turn. Return (session_id, reply, limit) and update the caller's trace. reply_texts: an
    owner chat turn, whose reply has every assistant message of the turn (RA_REPLY_TEXTS, chat_reply.Reply).
    final_out: a dict that gets "text", the provider's own final text before display cleanup (or None)."""
    caller, trace = trace, dict(trace or {}, provider=agent,
                                account=job_routes.binding(agent, account or accounts.default(), RA_ROOT),
                                message_chars=len(text or ""))
    trace.update(Turn.queue_of(turn or current_turn()))  # queue_ms, slot_wait_ms, concurrency (Bridge.next_message)
    trace["trace_id"] = tracing.valid_trace_id(trace.get("trace_id")) or tracing.new_trace_id()
    trace.setdefault("attachments", len(images or ()))
    trace["resumed"] = bool(session)
    sandbox = accounts.codex_sandbox(agent, sandbox or (destination.sandbox if destination else None),
                                     readonly=task_kind in turn_record.SUB_KINDS)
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
    if reply_texts:
        launch["reply_texts"] = True
    if ordered:
        launch["ordered"] = True
        if replay_check is not None:
            launch["replay_check"] = replay_check
        if task_kind and not session and turn is None:
            turn = current_turn()
    if task_kind in turn_record.TASK_KINDS and trace.get("task_id"):
        launch["task_id"] = trace["task_id"]  # root records the firing task with the turn (its grants: wake-bot)
    result, outcome, reason, out = _run_agent(agent, session, text, chat_id, user_id, turn, images, account,
                                              trace["trace_id"], task_kind, conv_id or getattr(turn, "conv_id", None),
                                              model, **launch)
    if (preview := getattr(turn, "preview", None)) and outcome == "ok" and not turn.aborted:
        try:
            preview.resolved(getattr(result[1], "final", result[1]))
        except Exception:  # noqa: BLE001 (preview metrics must not break final delivery)
            tracing.write_action("bridge", "bridge.preview", "error", "metrics_failed", trace["trace_id"])
    trace["requested_model"] = model
    tracing.write_bridge_turn(trace, result[0], outcome, reason, out, started)
    turn_record.kill_strays(trace["trace_id"])  # nothing the turn started outlives it detached
    if final_out is not None:
        final_out["text"] = final_text(out) if outcome == "ok" else None
    if preview and (turn.aborted or result[2] is not None):
        live_reply.discard(turn, continuing=not turn.aborted)
    (caller if isinstance(caller, dict) else {}).update(trace_id=trace["trace_id"], outcome=outcome, reason=reason,
                                                        error=result[1] if outcome == "error" else None,
                                                        execution=trace.get("execution") or None)
    if turn is not None:
        turn.metrics = tracing.metrics_from_reply(out)  # context size for the idle notice (lib/chat/chat_idle.py)
    return result


def _run_agent(agent, session, text, chat_id, user_id, turn, images, account, trace_id, task_kind=None, conv_id=None,
               model=None, execution=None, ordered=False, replay_check=None, sandbox=None, reply_texts=False,
               task_id=None):
    """run_agent's work -> ((session_id, reply, limit), outcome, reason, stdout) for the turn event."""
    unattended = ordered and bool(task_kind) and not session
    check_abort = turn and (unattended or reply_texts)
    if check_abort and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, ""
    extra = dict(RA_INSTRUCTIONS=instructions(agent), RA_AGENT=agent, RA_TRACE_ID=trace_id,
                 RA_CHAT_ID=str(chat_id or ""), RA_PLATFORM=turn_platform() if chat_id else None,
                 RA_USER_ID=str(user_id or ""), RA_IMAGES="\n".join(images),
                 RA_TASK_KIND=task_kind or None, RA_TASK_ID=task_id or None, RA_CONV_ID=conv_id or None,
                 RA_MODEL=model or None,
                 RA_CODEX_SANDBOX=sandbox,
                 RA_ORDERED_ROUTE="1" if ordered else None,
                 RA_REPLY_TEXTS="1" if reply_texts else None,
                 RA_UNATTENDED_ROUTE="1" if unattended else None)  # None: unset
    subscription = task_kind in turn_record.SUB_KINDS
    if subscription:
        extra["RA_READONLY"] = "1"
    timeout = task_execution.launch_options(execution, extra, RUN_TIMEOUT)
    # A subscription may stay silent or deliver one fallback notice. Still check GPU readiness.
    notices = None if subscription else turn_channel()
    with live_reply.launch(turn if reply_texts and not task_kind else None, extra, trace_id) as preview_options:
        if check_abort and turn.aborted:
            return (None, "", None), "aborted", turn.abort_reason, ""
        down = gpu_wake.wait_for_turn(turn, RA_ROOT, agent, notices, chat_id, trace_id, extra)
        if check_abort and turn.aborted:
            return (None, "", None), "aborted", turn.abort_reason, ""
        if down:  # same fallback as a provider refusal before dispatch
            if execution:
                execution.clear()
            return unavailable_before_dispatch(agent, down, ordered), "error", "unavailable", ""
        try:
            legacy_resume = not task_kind and accounts.saved_gateway_session(agent, account, session, RA_ROOT)
            if check_abort and turn.aborted:
                return (None, "", None), "aborted", turn.abort_reason, ""
            p = accounts.start_chat(agent, account or accounts.default(), session, extra, RA_ROOT,
                                    legacy_gateway_resume=legacy_resume, errors="replace", **preview_options)
        except (ValueError, OSError) as e:
            return start_failure(agent, e, unattended, ordered and not task_kind)
        if turn:
            turn.started(p)
            body = getattr(turn, "body", None) or {}
            request = body.get("setting_request")
            if (reply_texts and not task_kind and isinstance(request, str) and turn.kind == "chat"
                    and not images and not any(body.get(k) for k in ("reply_to", "command", "file", "files"))):
                # Only the bridge can register this child. Missing evidence leaves settings behind a tap.
                turn_record.record(turn_record.OWNER_TEXT, p.pid, origin=request, trace_id=trace_id)
        prompt = "" if check_abort and turn.aborted else with_now(text, chat_id, turn_platform())
        if replay_check and (blocked := guard_replay(p, replay_check, turn, KILL_WAIT)):
            return blocked
        out, err, timed_out = collect(p, prompt, turn, timeout, KILL_WAIT)
        if turn and turn.aborted:
            return (None, "", None), "aborted", turn.abort_reason, out
        completed = provider_result(agent, p, out, err, timed_out, timeout)
        if reply_texts and turn is not None:
            # Publish a confirmed refusal before leaving launch, including on fallback.
            limit = completed[0][2]
            with turn.lock:
                if not turn.aborted:
                    turn.replay_allowed = (limit or {}).get("safe_retry") in route_dispatch.SAFE_RETRY_REASONS
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, out
    return completed


def labeled(profile, reply):
    """Unattended replies keep their inline profile label."""
    return f"{reply_prefix.Prefix(profile).label()} {reply}"


def answer_of(reply, prefix=None, history_note=None):
    """Apply the same prefix and history note to the final answer and the joined fallback text.
    The channel gets the final answer and, when present, the earlier messages as a Process."""
    def decorate(text):
        return chat_handoff.with_noted(history_note, prefix.apply(text) if prefix else text)

    kept = getattr(reply, "process", ())
    if not kept:
        return decorate(str(reply)), None
    return decorate(reply.final), turn_channel_api.Process(tuple(kept), decorate(str(reply)))


# --- Messages ----------------------------------------------------------------

UNKNOWN = notice("❓ Unknown command", "Send /help for the list.")


def new_chat(agent=None, account=None):
    return {"profile_id": chat_selection.legacy_id(agent or default_agent(), account or accounts.default()), "session": None}


@host_config.turn_settings()
def handle(channel, allowed, state, msg, turn=None):
    """Runs one message on the worker thread: a chat turn or a scheduled task. Reasoning controls share the chat lane.
    The main loop answers other commands (Bridge.command). channel: turn_channel.TurnChannel, the platform the turn talks to.
    turn: see Turn (left out in some tests)."""
    chat_id, text = msg["chat_id"], (msg.get("text") or "").strip()
    if str(msg.get("user_id")) not in allowed:
        log(f"ignored message from user {msg.get('user_id')}")
        return "refused", "not_allowed"
    key = str(chat_id)
    turn = turn or Turn(key, turn_kind(msg), body=msg)
    timezone_name()
    agents = chat_agents()

    task = msg.get("task")
    if task:
        run_task(channel, agents, msg, task, state, turn.lock, getattr(turn, "sent", None))
        return
    if msg.get(chat_decisions.KIND):
        return chat_decisions.run(sys.modules[__name__], channel, agents, msg, state, turn.lock)
    if msg.get("jobfail"):
        return job_failures.run(sys.modules[__name__], channel, agents, msg, state, turn.lock)
    if msg.get(pr_sub_turns.KIND):
        return pr_sub_turns.run(sys.modules[__name__], channel, agents, msg, state, turn.lock)
    if msg.get("mail"):
        return mail_turns.run(sys.modules[__name__], channel, agents, msg, state, turn.lock)
    inbound = None
    if text and not (msg.get("command") or msg.get("here") or text.startswith("/")
                     or msg.get("file") or msg.get("files") or msg.get("media_group_id")):
        inbound = chat_quotes.inbound_text(msg, RA_NAME, channel.platform)
        key, text = inbound.destination.chat_id, inbound.text
    trace_id = (inbound.trace_id if inbound else tracing.valid_trace_id(msg.get("trace_id"))) or tracing.new_trace_id()
    if msg.get("reasoning") and not text:
        return reasoning.control(sys.modules[__name__], channel, state, key, msg, turn)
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
        attachments = r.get("attachment_count") or len(saved_files or r.get("saved_paths") or images)
        return chat_turn(channel, state, key, msg, turn, sel, r.get("prompt") or "", r.get("brief"), images,
                         r.get("need"), attachments=attachments,
                         message=r.get("message"), saved_files=saved_files, saved_paths=r.get("saved_paths") or (),
                         route_state=route_state, trace_id=trace_id, agents=agents)
    file = msg.get("file") if isinstance(msg.get("file"), dict) else None
    files = [f for f in msg.get("files") or [] if isinstance(f, dict)] or ([file] if file else [])  # album
    if not text and not files:
        return "noop", "empty_message"

    with live_reply.interactive(turn, channel, msg):
        return interactive_message(channel, state, key, msg, turn, agents, files, text, inbound, route_state,
                                   preserve_route, trace_id)


def interactive_message(channel, state, key, msg, turn, agents, files, text, inbound, route_state,
                        preserve_route, trace_id):
    chat_id = msg["chat_id"]
    tb = sys.modules[__name__]
    with turn.lock:
        if turn.aborted or older_than_new(state, key, turn):
            return "refused", "stopping" if turn.aborted and turn.abort_reason == "stopping" else "superseded"
        sw, note = chat_quotes.route_reply(tb, state, key, msg, turn, agents,
                                           preserve_route=preserve_route, inbound=inbound)
        agent, session, account = current_selection(state, key, preserve_route=preserve_route)
        if files:
            conv_id = state[key].get("conv_id")
            profile_id = chat_selection.profile_id(state[key], default_agent())
    if note:  # the switch notice goes out before anything runs
        channel.send_text(owner_notice.Origin(chat_id), note[0], reply_to=msg.get("message_id"), buttons=note[1])
    if turn.aborted:
        return "refused", "superseded"
    images, saved_files = [], []
    if files:
        now = chat_files.local_now(timezone_name())
        saved_files = [(str(path), item) for path, item in chat_files.save_many(channel, msg, files, now)]
        images = [path for path, item in saved_files if chat_files.is_image(item)]
        if not saved_files:
            result = sw and keep_for_stay(tb, channel, state, key, msg, turn, sw, None, None, (), None)
            transcript_record.record(channel, key, "chat", {"trace_id": trace_id}, msg.get("text") or "",
                                     agent=agent, profile_id=profile_id, conv_id=conv_id,
                                     outcome="error", attachment_count=len(files))
            return result
    message = text  # Context-free text. Ordered attachments are added after preflight.
    if saved_files:
        brief = None
    else:
        text, brief = chat_quotes.prompt_and_brief(message, msg.get("reply_to"), agents)
    back = sw and keep_for_stay(tb, channel, state, key, msg, turn, sw, text, brief, images, None, message,
                               preserve_route=preserve_route, saved_files=saved_files, attachment_count=len(files))
    if back:  # "stay" was tapped while the file downloaded: run it in the previous conversation
        sw, (agent, session, account) = None, back
        trace_id = tracing.valid_trace_id(msg.get("trace_id")) or trace_id
    return chat_turn(channel, state, key, msg, turn, (agent, session, account), text, brief, images, None,
                     len(files), message=message, saved_files=saved_files,
                     route_state=route_state, trace_id=trace_id, inbound=inbound, agents=agents)


def turn_kind(body):
    """"task" (never aborted by /new; task idle clock): scheduled, mail, jobfail, decision and PR subscription
    turns; else "chat"."""
    return "task" if any(body.get(k) for k in ("task", "mail", "jobfail", chat_decisions.KIND,
                                               pr_sub_turns.KIND)) else "chat"


def current_selection(state, key, *, preserve_route=False):
    """(agent, session, account) of the chat's current conversation (made one if new). Caller holds the lock."""
    chat = conversations.ensure(state.setdefault(key, {}), default_agent())
    dest = chat_selection.current(chat)
    return dest.agent if dest else "", chat["session"], chat_selection.resume_account(chat)


def chat_turn(channel, state, key, msg, turn, sel, text, brief, images, need, attachments=0, *,
              message=None, saved_files=(), saved_paths=(), route_state, trace_id, agents,
              inbound: InboundText | None = None):
    """Run, save and index a turn in the selected conversation."""
    agent, session, account = sel
    trace = {"trace_id": trace_id, "entry": "telegram", "attachments": attachments}
    ordered = route_state is not None
    with turn.lock:
        chat = state.get(key) or {}
        turn.conv_id = chat.get("conv_id")  # RA_CONV_ID: agent-dev records it (lib/devjobs/job_failures.py)
        default = default_agent()
        profile_id = chat_selection.profile_id(chat, default)
        context = chat_idle.context_line(chat.get("ctx"))
        handoff = chat_handoff.pending(chat)  # Switch model ▸: the history goes with this message
        before = recall_shadow.first_turn(chat, msg, session, turn.sent)
        initial_conv = turn.conv_id  # an automatic fallback may change it
    user_text = (message if msg.get("command") == "stay" else msg.get("text")) or ""
    paths = tuple(path for path, _ in saved_files) or saved_paths or images

    def record(outcome, reply_text=""):
        turn.transcript_recorded = True
        transcript_record.record(channel, key, "chat", trace, user_text, agent=agent, profile_id=profile_id,
                                 conv_id=turn.conv_id, outcome=outcome, reply_text=reply_text,
                                 paths=paths, attachment_count=attachments)

    if turn.aborted:
        record("aborted")
        return "refused", "superseded"
    live_reply.open_preview(turn, trace_id)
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
    # reply_texts: the owner sees the final answer and the turn's earlier messages (chat_reply.Reply, answer_of).
    options = dict(named_profiles.launch_args(profiles, dest), ordered=True, reply_texts=True)
    if not unavailable:
        if not dest:
            unavailable = "The profile is unavailable."
        elif accounts.saved_gateway_session(agent, account, session, RA_ROOT):
            try:
                chat_selection.check_account_dir(agent, account, RA_ROOT)
                options.pop("destination", None)
            except ValueError as e:
                unavailable = str(e)
        else:
            explicit_chain = route_state is not None and route_state.get("chain") is not None
            unavailable = turn_channel_api.wait_for_readiness(
                lambda: job_routes.problem(selected, agents, check_login=explicit_chain, root=RA_ROOT),
                turn.interrupted if explicit_chain else None)
            if turn.aborted:
                record("aborted")
                return "refused", "superseded"
    if unavailable and turn.preview:
        live_reply.discard(turn, continuing=True)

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
            message, images, needs = chat_files.prepare_saved(
                channel, msg, saved_files, message, selector, targets, features_of, check_features=not unavailable)
            if message is None:
                job_routes.record(selected, "refused", "unsupported_attachment", trace_id)
                record("refused")
                return "refused", "unsupported_attachment"
            text, brief = chat_quotes.prompt_and_brief(message, msg.get("reply_to"), agents)
        elif need not in features_of(selector):
            job_routes.record(selected, "refused", "unsupported_attachment", trace_id)
            chat_files.send_unsupported(channel, msg, selector, need, saved_paths, targets, features_of)
            record("refused")
            return "refused", "unsupported_attachment"
    if text != message:  # prompt_and_brief added a quote, even if the reply didn't switch conversations
        before = None
    chat_decisions.catch_up(state)  # a tap a moment ago: its line in this turn, not the next one
    prompt = chat_reactions.for_turn(state, key, turn, text, timezone_name(), save_state)  # + the owner's reactions
    prompt = chat_elsewhere.for_turn(state, key, turn, prompt, timezone_name(), save_state, trace["trace_id"],
                                     platform=channel_platform(channel))
    prompt = board_context.for_turn(prompt, board_share.shares(channel_platform(channel), key), timezone_name(),
                                    trace["trace_id"])  # the open-loops board, when this chat shares it
    if turn.aborted:
        record("aborted")
        return "refused", "superseded"
    if unavailable == f"{agent} isn't available on this host":
        unavailable = "The profile is unavailable on this host."
    with_history, history_note, carried = chat_handoff.at_turn(key, handoff)

    with turn.lock:
        if turn.aborted or state[key].get("conv_id") != turn.conv_id:
            return "refused", "superseded"
        chat = state[key]
        override = reasoning.snapshot(chat, msg)
        if chat.get("next_effort"):
            updated = dict(chat)
            updated.pop("next_effort")
            save_chat(state, key, updated)
    reasoning.apply(trace, override)

    def attempt(sel, step):
        step.started()
        reply = run_with_typing(run_agent, channel, agent, session,
                                context + with_history(prompt),
                                msg, turn, images, account, trace, model, **options)
        return attempt_of(turn, reply, trace)

    problem = route_dispatch.Skip(unavailable, "provider_preflight") if unavailable else None
    try:
        result, walk_note = dispatch_chat(sys.modules[__name__], route, selected, problem, attempt, needs, agents,
                                          None if catalog_failed else registry, trace["trace_id"])
    except Exception:
        record("error")
        raise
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
        if "effort_launch" in trace:
            chat["last_effort"] = trace["effort_launch"]
        if limit is not None:  # keep the unanswered message (and its file) for the fallback's next hop
            chat["stalled"] = {"text": prompt, "resets": limit.get("resets"), "images": images,
                               "need": need, "brief": brief, "trace_id": trace["trace_id"]}
            if override:
                chat["stalled"]["effort_override"] = override
            if saved_files or route is not None:
                chat["stalled"]["needs"] = sorted(needs)
            if route is not None:
                chat["stalled"]["route"] = route
                chat["stalled"]["message"] = message
            elif route_state is None:
                chat["stalled"]["route"] = {}
            if paths:
                chat["stalled"]["attachment_paths"] = list(paths)
                chat["stalled"]["attachment_count"] = attachments
                chat["stalled"]["caption"] = user_text
        else:
            chat.pop("stalled", None)  # answered
            if trace.get("outcome") != "error" and carried and chat_handoff.pending(chat):
                chat["handoff"] = chat_handoff.done(chat["handoff"])
            remember(chat, "user", brief)
            remember(chat, "assistant", reply, profile_id)
        conv = conversations.record(chat, default_agent(), msg.get("text") or brief,
                                    chat_idle.context_of(turn.metrics) if limit is None else None)
    if not commit_turn(state, key, turn, agent, account, session, "turn", update, final=limit is None):
        record("aborted")
        return
    ids, parts, display, outcome, buttons, process = [], [], "", "error", None, None
    try:
        if limit is not None:
            if route is None:
                limit_notice(channel, msg, label, limit, note=fallback_note, last=history_note)
        else:
            prefix = reply_prefix.for_attempt(label, trace)
            display, process = answer_of(reply, prefix, history_note)
            buttons = answer_buttons(channel, failed)
            answer = send_turn_reply(channel, msg, display, inbound, buttons=buttons, process=process,
                                     preview=turn.preview)
            ids, parts = answer.ids, answer.parts
            chat_reply.reply_event(trace["trace_id"], reply, truncated=answer.process_truncated)
        outcome = transcript_record.reply_outcome(trace, limited=limit is not None, delivered=bool(ids))
        conversations.save_reply(state, key, turn.lock, save_state, conv, [msg.get("message_id")])
        conversations.save_reply(state, key, turn.lock, save_state, conv, ids, reply, parts, bool(buttons))
        if route is not None and limit is not None:
            return continue_route(sys.modules[__name__], channel, state, key, msg, agents, turn, route,
                                  label, limit, fallback_note, trace["trace_id"], inbound=inbound,
                                  last=history_note)
    finally:
        if not turn.transcript_recorded:  # An automatic fallback can finish and record this turn.
            record("aborted" if turn.aborted else outcome, transcript_record.delivered_text(parts, display, process) if ids else "")
        if before is not None and not turn.aborted:
            recall_shadow.measure(user_text, channel_platform(channel), key, initial_conv, trace_id, before)
    if limit is None and trace.get("outcome") != "error":
        chat_idle.nudge(channel, state, key, turn, save_state, msg["chat_id"], conv, trace["trace_id"])


def answer_buttons(channel, failed):
    """The stateless New Conversation / Switch model ▸ pair (lib/chat/bridge_buttons.py) for a chat turn's answer. None
    on an error reply, and on another platform's channel than the main one: host button taps are the main channel's
    only (chat_bridge.turn_only), so a tap there would be refused."""
    if failed or channel_platform(channel) != channel_platform(NOTICES or channel):
        return None
    return bridge_buttons.reply_buttons()


def other_channel_platform():
    """The platform of this turn's channel when it isn't the bridge's main one (None otherwise): a chat of another
    channel names it in its state, so the main channel's idle notices leave it alone (Bridge.mark_platform)."""
    channel = turn_channel()
    return channel_platform(channel) if channel is not NOTICES else None


def commit_turn(state, key, turn, agent, account, session, what, update, *, final=True):
    platform = other_channel_platform()

    def marked(chat):  # saved with the session it commits, before any reply is sent
        update(chat)
        if platform:
            chat["platform"] = platform
    return conversations.commit_turn(state, key, turn, new_chat(agent, account), session, what,
                                     marked if platform else update, save_state, final=final)


def limit_notice(channel, msg, profile, limit, *, note=None, last=None):
    """The one notice for a stalled turn the fallback can't move on (chain exhausted, fallback off, rules or profiles
    unreadable, a refusal that isn't replay-safe): no buttons. note: why it stopped. last: a line the notice ends with
    (a carried history that couldn't be read: chat_handoff.at_turn), after its fields: the title stays first."""
    if limit.get("unavailable"):
        head = notice("⚠️ Profile unavailable", ("Profile", profile), ("Reason", limit["unavailable"]))
    else:
        head = notice("⏳ Usage limit reached", ("Profile", profile), ("Resets", limit.get("resets")))
    channel.send_text(owner_notice.Origin(msg["chat_id"]), chat_handoff.with_noted_last(last, notice(head, note)),
                      reply_to=msg.get("message_id"))


def older_than_new(state, key, turn):
    """True for a chat message sent before the chat's latest /new
    (SQS can deliver it after the /new): it belongs to the thrown-away conversation."""
    new_at = (state.get(key) or {}).get("new_at") or 0
    if turn.sent and turn.sent < new_at:
        log(f"chat {key}: dropped a message sent before the latest /new")
        return True
    return False


def new_conversation(state, key, profile_id, sent=0, *, carry=None):
    """Save a fresh conversation before publishing it to the workers. Caller holds the state lock."""
    chat = fresh_conversation(state.get(key, {}), profile_id, sent, carry=carry)
    save_chat(state, key, chat)


def fresh_conversation(previous, profile_id, sent, *, carry=None):
    chat = deepcopy(previous)
    conversations.start_new(chat, profile_id)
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


def fast_reply(text, bridge_note=None, chat=None):
    cmd = "/" + command_name(text)
    if cmd == "/host":
        import host_status  # same directory; lazy, like dev_jobs below
        return host_status.report(bridge_note)
    if cmd == "/usage":
        import usage_limits  # same directory; lazy, so a bug there can't break chat
        return usage_limits.chat_report(chat, chat_agents(), fallback_agents(), timezone_name(), default_agent())
    return job_command(text)


def job_command(text, on_outcome=None):
    """/jobs, /job <id>, /stopjob <id>: background dev jobs (lib/devjobs/dev_jobs.py)."""
    from devjobs import dev_jobs  # imported lazily so a job-module bug can't stop chat
    return dev_jobs.telegram_command(text, timezone_name(), on_outcome=on_outcome)


def run_task(channel, agents, msg, task, state=None, lock=None, queued=None):
    return unattended_turn.run_task(sys.modules[__name__], channel, agents, msg, task, state, lock, queued)
