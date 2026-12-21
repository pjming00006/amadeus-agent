"""The chat bridge's running turns (lib/chat/turn_core.py): lets /new on the main thread stop
a worker's provider_chat (its whole process group) and throw its result away; collect() waits
for its output and gives up on a killed one. Each worker thread knows its turn (current_turn()),
so calls that don't pass it along (unattended turns) still trace its queue wait."""

import os
import signal
import subprocess
import threading
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import replace

import job_routes
import named_profiles
import route_dispatch
from chat import owner_notice, reasoning, reply_prefix, turn_channel
from chat import chat_handoff, chat_idle, chat_reply, chat_selection, conversations, transcript_record
from chat.chat_history import remember
from chat.chat_reply import limit_note, parse_reply, profile_error
from chat.text_turn import InboundText
from chat.notice_format import notice
from ra_common import Failed
from tracing import tracing
from host_config import log  # same directory


def kill_group(proc, grace=5, *, wait=False):
    """Send TERM to the group. Chat schedules KILL so its main thread can keep working.
    Jobs drain the wrapper for up to `grace` seconds and kill stragglers before cleanup."""
    def sig(s):
        try:
            os.killpg(proc.pid, s)
        except (ProcessLookupError, PermissionError):
            pass
    sig(signal.SIGTERM)
    if wait:
        try:
            if proc.returncode is None:
                proc.communicate(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            pass
        finally:
            # Even after EOF and wrapper exit, a child with redirected output can still be running.
            sig(signal.SIGKILL)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            _close_and_reap(proc)
        return
    t = threading.Timer(grace, sig, (signal.SIGKILL,))
    t.daemon = True
    t.start()


def _close_and_reap(proc):
    """An escaped child may hold a pipe open even after KILL."""
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe:
            with suppress(OSError):
                pipe.close()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


_local = threading.local()


def current_turn():
    """The Turn this worker thread is running (Bridge.work), or None."""
    return getattr(_local, "turn", None)


def set_current_turn(turn):
    _local.turn = turn


class Turn:
    """A message a worker is running, so /new (main thread) can throw it away.

    lock guards chat state, shared by the main thread (/new, /agent) and the workers.
    kind is "chat" (a turn of the chat's one conversation; /new aborts it) or "task"
    (a scheduled run: never aborted). sent is the message's SQS SentTimestamp: a /new only
    aborts or drops what was sent before it (SQS doesn't keep order)."""

    def __init__(self, key=None, kind="chat", lock=None, sent=0, body=None):
        self.key, self.kind, self.sent, self.body = key, kind, sent, body
        self.lock = lock or threading.RLock()
        self.aborted = False    # /new threw it away: send nothing, save nothing
        self.abort_reason = "new"  # the turn event's reason: "new" (/new, stay) or "stopping" (Bridge.drain)
        self.committed = False  # its result is already saved: too late to abort
        self.replay_allowed = True  # a delayed /new can move a prompt before dispatch
        self.preview_channel = self.preview = self.stop_control = None
        self.handover = None
        self.interrupted = threading.Event()
        self.proc = None
        self.metrics = {}       # the provider's metrics for this turn (run_agent; lib/chat/chat_idle.py)
        self.transcript_recorded = False  # shared with any automatic fallback for this turn
        self.conv_id = None     # the conversation it runs in: RA_CONV_ID (agent-dev's job origin)
        self.started_at = time.monotonic()  # Bridge.next_message: when its worker took it
        self.settings_waited = False
        self.exclusive = False  # a read-only turn that runs alone (Bridge.pick)
        self.queue = {}         # Bridge.next_message: queue_ms, slot_wait_ms, concurrency (turn trace event)
        self.channel = None     # Bridge.dispatch_turn: the channel of its body's platform (turn_core.turn_channel)
        self._plock = threading.Lock()

    @staticmethod
    def queue_of(turn):
        """The turn event's queue fields for the next provider_chat call of `turn` (None: {}). The waits go
        with the first call only (a fallback call didn't wait again); concurrency with every call."""
        q = getattr(turn, "queue", None)
        if not isinstance(q, dict) or not q:
            return {}
        out = dict(q)
        q.pop("queue_ms", None)
        q.pop("slot_wait_ms", None)
        return out

    def started(self, proc):
        """Register the wrapper for cancellation while it still waits for stdin."""
        with self._plock:
            self.proc = proc
            aborted = self.aborted
        if aborted:
            kill_group(proc)

    def dispatch_prompt(self, text):
        """Race cancellation only at the first write. Never hold a lock across communicate()."""
        with self.lock, self._plock:
            if self.aborted:
                return ""
            self.replay_allowed = False
            return text

    def abort(self, reason="new"):
        with self._plock:
            if self.aborted:
                return
            self.aborted, self.abort_reason = True, reason
            self.interrupted.set()
            proc = self.proc
        if proc is not None and proc.poll() is None:
            kill_group(proc)
        if preview := self.preview or self.stop_control:
            preview.cancel()


RUN_TIMEOUT = 30 * 60


def collect(p, text, turn=None, timeout=RUN_TIMEOUT, kill_wait=10):
    """p.communicate(text) that also gives up on a killed turn: after `timeout` s (kills the
    group) or turn.abort(), it waits at most `kill_wait` s for the output pipes to close. A
    descendant that left the process group (setsid) could otherwise hold them open and stall
    its worker. -> (stdout, stderr, timed_out)."""
    deadline = time.monotonic() + timeout
    killed_at, timed_out = None, False
    data = turn.dispatch_prompt(text) if turn and text else text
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
        if killed_at is not None and now - killed_at > kill_wait:
            _close_and_reap(p)
            log(f"provider_chat (pid {p.pid}) left output pipes open after being stopped; gave up on them")
            return "", "", timed_out


def guard_replay(p, replay_check, turn, kill_wait):
    """Stop the wrapper before writing its prompt if cancellation is confirmed or cannot be checked."""
    cancelled = replay_check()
    if cancelled is False and not (turn and turn.aborted):
        return None
    kill_group(p)
    collect(p, "", turn, kill_wait, kill_wait)
    if turn and turn.aborted:
        return (None, "", None), "aborted", turn.abort_reason, ""
    if cancelled is True:
        return (None, "", None), "aborted", "cancelled", ""
    return (None, "", None), "error", "cancellation_unverified", ""


def provider_result(agent, p, out, err, timed_out, timeout):
    """Translate a completed provider call into its reply and trace outcome."""
    if timed_out:
        duration = f"{timeout // 60} min" if timeout >= 60 and timeout % 60 == 0 else f"{timeout:g} s"
        return (None, f"{agent} took longer than {duration} and was stopped.", None), "error", "timeout", out
    result = parse_reply(agent, p.returncode, out, err)
    return (result, *tracing.reply_outcome(out, result[2] is not None), out)


def run_with_typing(run_agent, notices, agent, session, text, msg, turn=None, images=(), account=None, trace=None,
                    model=None, **options):
    """Live previews replace the typing pulse, which would otherwise bypass their rate limit."""
    stop = threading.Event()
    if not getattr(turn, "preview_channel", None):
        threading.Thread(target=notices.typing_while, args=(owner_notice.Origin(msg["chat_id"]), stop),
                         daemon=True).start()
    try:
        extra = dict(options)
        if images:
            extra["images"] = images
        if account:
            extra["account"] = account
        if trace:
            extra["trace"] = trace
        if model:
            extra["model"] = model
        previous = turn.proc if turn else None
        reply = run_agent(agent, session, text, msg["chat_id"], msg.get("user_id"), turn=turn, **extra)
        # A fallback reuses Turn. Only a newly started process received this attempt's CLI settings.
        if turn and not turn.aborted and turn.proc is not previous and trace:
            reasoning.launched(notices, msg, trace)
        return reply
    finally:
        stop.set()


def keep_for_stay(tb, notices, state, key, msg, turn, sw, text, brief, images, need, message=None, *,
                  preserve_route=False, saved_files=(), attachment_count=None):
    """Save the switched turn for Stay in Previous. If the owner already tapped while the files
    were downloading, go back now and return the restored (agent, session, account)."""
    with turn.lock:
        chat = state.get(key) or {}
        switch = chat.get("switch") or {}
        stay_trace_id = tracing.valid_trace_id(switch.get("stay_trace_id")) if switch.get("id") == sw else None
        back = None if turn.aborted else conversations.keep_prompt(
            chat, sw, text, brief, images, need, message, saved_files=saved_files, reply_to=msg.get("reply_to"),
            attachment_count=attachment_count)
        if switch.get("id") == sw and msg.get("reasoning"):
            switch["once_effort"] = msg["reasoning"]["level"]
        sel = tb.current_selection(state, key, preserve_route=preserve_route) if back else None
        tb.save_state(state)
    if stay_trace_id:
        tracing.write_action("bridge", "bridge.stay_apply", "ok" if back else "refused",
                             None if back else "superseded", stay_trace_id)
    if back:
        if stay_trace_id:
            msg["trace_id"] = stay_trace_id
        text_notice = conversations.stay_notice(back[1], rerun=text is not None and not images)
        notices.send_text(owner_notice.Origin(msg["chat_id"]), text_notice)
    return sel


def load_route_state(trace_id):
    """Read one routing snapshot for reply selection and dispatch."""
    try:
        return job_routes.load()
    except job_routes.RouteError:
        job_routes.record(None, "error", "rules_unreadable", trace_id, kind="chat")
        return None


def plan_route(state, selected, registry, account):
    """Snapshot the fallback IDs for this message."""
    profile_id = selected.candidate.id
    ids, mode = chat_selection.fallback_ids(state, profile_id, registry, account)
    return replace(selected, mode=mode), {"mode": mode, "remaining": ids, "start": profile_id}


def dispatch(tb, plan, selected, problem, run, needs, agents, registry, trace_id):
    """Run the chat's chosen profile once through route_dispatch (offer mode). After a preflight skip or a
    replay-safe refusal, the next eligible ID of this message's plan becomes its target (plan target, label), which
    continue_route switches to at once; each checked ID is consumed once. problem: a route_dispatch.Skip for the chosen profile, or None.
    run(sel, step) -> route_dispatch.Attempt. plan None: the rules are unreadable; registry None: saved profiles
    are. -> (route_dispatch.Result, note for the stalled notice or None)."""
    walk = plan is not None and plan["mode"] != "none" and registry is not None
    chain = tuple(job_routes.chat_candidates(plan["remaining"], registry, plan["mode"])) if walk else ()
    if plan is not None:
        plan.pop("target", None)

    def check(sel):
        if sel is selected:
            return problem
        delivery = turn_channel.delivery.get()
        interrupted = delivery.interrupted if delivery else None
        why = turn_channel.wait_for_readiness(lambda: job_routes.problem(sel, agents), interrupted)
        if interrupted and interrupted.is_set():
            return route_dispatch.Skip("Turn stopped", "superseded")
        if why:
            return route_dispatch.Skip(why, job_routes.skip_code(sel, agents))
        if needs and not needs.issubset(tb.agent_features(sel.agent, sel.settings.effective_alias)):
            return route_dispatch.Skip("required attachment support is unavailable", "unsupported_attachment")
        return None

    result = route_dispatch.dispatch((selected, *chain), lambda sel, _, step: run(sel, step), trace_id=trace_id,
                                     check=check, positions=False, offer=True, report_exhausted=walk,
                                     meta={"mode": plan["mode"]} if plan is not None else {})
    if plan is None:
        return result, "The routing rules are unreadable."
    if not result.advanced:
        return result, "The provider did not confirm a safe retry."
    if plan["mode"] == "none":
        return result, "Fallback is off for this chat."
    if registry is None:
        job_routes.record(None, "error", "profiles_unreadable", trace_id, kind="chat", mode=plan["mode"])
        return result, "Saved profiles are unreadable."
    if result.next is None:
        plan["remaining"].clear()
        return result, "Global chain exhausted."
    id_ = plan["remaining"][result.next_index - 1]
    del plan["remaining"][:result.next_index]
    plan.update(target=id_, label=result.next.label())
    return result, None


def ran(result):
    """provider_chat's (session, reply, limit) from the chosen profile, or None when it was skipped."""
    return result.attempt.value if result.attempt is not None else None


def attempt_of(turn, reply, trace):
    """A chat attempt's route_dispatch.Attempt. A replay-safe refusal advances unless the turn was thrown away
    meanwhile; either way it is recorded as a retry."""
    limit = reply[2]
    retry = (limit or {}).get("safe_retry")
    if retry and (turn.aborted or retry not in route_dispatch.SAFE_RETRY_REASONS):
        return route_dispatch.Attempt(reply, "retry", retry, stop=True)
    if retry:
        return route_dispatch.Attempt(reply, retry=retry)
    return route_dispatch.Attempt(reply, trace.get("outcome") or ("error" if limit else "ok"), trace.get("reason"))


def switch_agent(tb, channel, state, key, msg, agents, turn, id_, why, trace_id, *,
                 inbound: InboundText | None = None):
    """Advance a stalled chat turn to id_, its plan's next eligible profile (route target), at once: no button. A new
    conversation on that profile gets a pending handoff pointer to the stalled one (chat_handoff.pointer, chaining
    its own "from", on the same login or another one); its first turn runs the owner's stalled message (with its
    attachments) with that history from the transcript store before it (chat_handoff.at_turn), as after Switch
    model ▸. A profile that fails preflight or also refuses safely walks on (continue_route); the end of the walk
    leaves one notice and the message stalled. why: the Reason line."""
    chat_id = msg["chat_id"]

    def record(outcome, reason=None):
        tracing.write_action("bridge", "bridge.fallback", outcome, reason, trace_id, automatic=True)

    with turn.lock:
        if turn.aborted or tb.older_than_new(state, key, turn):
            record("refused", "superseded")
            return "refused", "superseded"
        old = state.get(key) or {}
        stalled = old.get("stalled") or {}
        route = stalled.get("route") or {}
        if not id_ or id_ != route.get("target"):
            record("refused", "nothing_waiting")
            return "refused", "nothing_waiting"
        route = dict(route, remaining=list(route["remaining"]))
        trace_id = tracing.valid_trace_id(stalled.get("trace_id")) or trace_id
    old_profile = chat_selection.profile_id(old, tb.default_agent())

    needs = set(stalled.get("needs") or ())
    selected = registry = None
    skip_reason = "preflight"
    try:
        catalog = turn_channel.wait_for_readiness(chat_selection.catalog, turn.interrupted)
        if turn.aborted:
            record("refused", "superseded")
            return "refused", "superseded"
        profiles, registry = catalog
        selected, = job_routes.chat_candidates([id_], registry, route["mode"])
        problem = turn_channel.wait_for_readiness(lambda: job_routes.problem(selected, agents), turn.interrupted)
        if turn.aborted:
            record("refused", "superseded")
            return "refused", "superseded"
        if not problem and needs and not needs.issubset(
            tb.agent_features(selected.agent, selected.settings.effective_alias)
        ):
            problem = "required attachment support is unavailable"
            skip_reason = "unsupported_attachment"
        options = named_profiles.launch_args(profiles, selected.destination)
    except (Failed, ValueError) as e:
        problem = str(e)
    if problem:
        record("refused", "profile_unavailable")
        limit = {"unavailable": problem, "safe_retry": "provider_preflight", "resets": stalled.get("resets")}
        why = f"{route['label']} is unavailable ({problem})"
        if selected is None:  # the catalog is unreadable: nothing to walk
            job_routes.record(None, "skipped", skip_reason, trace_id, mode=route["mode"])
            route.pop("target", None)
            job_routes.record(None, "error", "profiles_unreadable", trace_id, kind="chat", mode=route["mode"])
            note = "Saved profiles are unreadable."
        else:
            _, note = dispatch(tb, route, selected, route_dispatch.Skip(problem, skip_reason), None, needs, agents,
                               registry, trace_id)
        with turn.lock:
            if turn.aborted or (state.get(key) or {}).get("stalled") is not stalled:
                return
            stalled["route"] = route
            tb.save_state(state)
        route["reason"] = why
        return continue_route(tb, channel, state, key, msg, agents, turn, route, chat_selection.name(old_profile),
                              limit, note, trace_id, inbound=inbound)

    target = selected.destination
    agent, account, model, label = target.agent, target.account, target.alias, target.label
    old_label = chat_selection.name(old_profile, registry)
    with turn.lock:
        current = state.get(key) or {}
        if turn.aborted or tb.older_than_new(state, key, turn) or current.get("stalled") is not stalled:
            record("refused", "superseded")
            return "refused", "superseded"
        # The history goes through the transcript store (the pointer), never twice: not the chat-state history.
        last = stalled.get("message", stalled.get("text"))  # the owner's own message, not the stalled prompt
        brief = stalled.get("brief") or last
        t = conversations.now()
        handoff = chat_handoff.pointer(current, old_label, t)
        fresh = deepcopy(current)
        fresh.pop("stalled", None)
        conversations.start_new(fresh, id_, t, title=current.get("title"), history=[], handoff=handoff)
        tb.save_chat(state, key, fresh)
    turn.conv_id = fresh["conv_id"]
    if turn.aborted:
        record("refused", "superseded")
        return
    record("ok")
    back_cmd = chat_selection.new_text(route.get("start") or old_profile, registry)
    text = notice("🔀 Switched profile", ("Profile", label), ("Reason", why), f"{back_cmd} switches back.")
    channel.send_text(owner_notice.Origin(chat_id), text)
    if turn.aborted:
        return "refused", "superseded"
    images = stalled.get("images") or []
    paths = stalled.get("attachment_paths") or images
    attachment_count = stalled.get("attachment_count", len(paths) or int(bool(needs)))
    trace = {"trace_id": trace_id, "entry": "telegram", "fallback": True,
             "attachments": attachment_count}
    reasoning.apply(trace, stalled.get("effort_override"))
    with_history, history_note, carried = chat_handoff.at_turn(key, handoff)
    prompt = with_history(last or "")

    def attempt(sel, step):
        step.started()
        reply = run_with_typing(tb.run_agent, channel, agent, None, prompt, msg, turn, images, account,
                                trace, model=model, ordered=True, reply_texts=True, **options)
        if turn.aborted:  # thrown away: nothing recorded, nothing offered
            return route_dispatch.Attempt(reply, None, stop=True)
        return attempt_of(turn, reply, trace)

    def append(outcome, reply_text=""):
        turn.transcript_recorded = True
        transcript_record.record(channel, key, "chat", trace, stalled.get("caption", stalled.get("message")) or "",
                                 agent=agent, profile_id=id_, conv_id=turn.conv_id, outcome=outcome,
                                 reply_text=reply_text, paths=paths, attachment_count=attachment_count)

    try:
        result, note = dispatch(tb, route, selected, None, attempt, needs, agents, registry, trace_id)
    except Exception:
        append("error")
        raise
    session, reply, limit = ran(result)
    failed = limit is None and trace.get("outcome") == "error"
    if failed:
        reply = profile_error(label, trace.get("reason"), model)
    if limit is None or turn.aborted:
        note = None
    else:
        route["reason"] = limit_note(label, limit)
    conv = None

    def update(chat):
        nonlocal conv
        if "effort_launch" in trace:
            chat["last_effort"] = trace["effort_launch"]
        if limit is not None:  # the same stalled message: the next hop runs it again (continue_route)
            chat["stalled"] = dict(stalled, resets=limit.get("resets"), route=route)
        else:
            if trace.get("outcome") != "error" and carried and chat_handoff.pending(chat):
                chat["handoff"] = chat_handoff.done(chat["handoff"])
            if last:
                remember(chat, "user", brief)
            remember(chat, "assistant", reply, id_)
        conv = conversations.record(chat, tb.default_agent(), last, chat_idle.context_of(turn.metrics)
                                    if limit is None else None)
    if not tb.commit_turn(state, key, turn, agent, account, session, "handoff", update, final=limit is None):
        append("aborted")
        return
    display, ids, parts, outcome, process = "", [], [], "error", None
    try:
        if limit is not None:
            outcome = transcript_record.reply_outcome(trace, limited=True)
            return continue_route(tb, channel, state, key, msg, agents, turn, route, label, limit, note, trace_id,
                                  inbound=inbound, last=history_note)
        display, process = tb.answer_of(reply, reply_prefix.for_attempt(label, trace), history_note)
        buttons = tb.answer_buttons(channel, failed)
        answer = tb.send_turn_reply(channel, msg, display, inbound, in_reply_to=False, buttons=buttons,
                                    process=process, preview=turn.preview)
        ids, parts = answer.ids, answer.parts
        chat_reply.reply_event(trace["trace_id"], reply, truncated=answer.process_truncated)
        outcome = transcript_record.reply_outcome(trace, delivered=bool(ids))
        conversations.save_reply(state, key, turn.lock, tb.save_state, conv, ids, reply, parts, bool(buttons))
    finally:
        if not turn.transcript_recorded:
            append("aborted" if turn.aborted else outcome, transcript_record.delivered_text(parts, display, process) if ids else "")
    if limit is None and trace.get("outcome") != "error":
        chat_idle.nudge(channel, state, key, turn, tb.save_state, chat_id, conv, trace["trace_id"])


def continue_route(tb, channel, state, key, msg, agents, turn, route, profile, limit, note, trace_id, *,
                   inbound: InboundText | None = None, last=None):
    """After a replay-safe refusal or a preflight skip: the walk found a next eligible profile (route target), so the
    turn advances to it at once (switch_agent); else one notice (tb.limit_notice: the reason, Resets and note) and
    the message stays stalled."""
    if turn.aborted:
        return "refused", "superseded"
    if route.get("target"):
        return switch_agent(tb, channel, state, key, msg, agents, turn, route["target"], route["reason"], trace_id,
                            inbound=inbound)
    tb.limit_notice(channel, msg, profile, limit, note=note, last=last)
    if limit.get("unavailable"):
        return "refused", "profile_unavailable"
