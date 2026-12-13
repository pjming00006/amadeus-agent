"""One unattended agent turn in the bridge (nobody is there to tap a button): a scheduled task or
follow-up (turn_core.run_task), a forwarded-email turn (lib/chat/mail_turns.py) or a failed dev job's
investigation in a fresh conversation (lib/devjobs/job_failures.py).

Fresh email, scheduled tasks, follow-ups and investigations walk an ordered candidate chain through the shared
dispatcher (lib/route_dispatch.py). A NO_UPDATE reply sends nothing.
A labeled reply is sent and its conversation is parked in the chat state (the owner replies
to it to go on). `run` is the caller's bookkeeping: task_alerts.Run (failure emails), mail_turns.Run or
job_failures.Run. buttons: under the reply (job_failures: Retry).
A chat that's gone (group deleted, bot removed, group migrated): lib/chat/chat_delivery.py sends the reply to the new
supergroup or the owner's private chat (msg["user_id"]), the conversation is parked where it went, and
run.chat_gone(delivery) (task_alerts: the failure email) is told.
The bridge's functions are reached through `tb` (the bridge module), so tests that patch them still work.
"""

import job_routes
import named_profiles
import route_dispatch
import task_alerts
from chat import chat_delivery, chat_selection, task_execution, transcript_record
from chat.chat_turn import current_turn
import task_preferences
from chat.notice_format import md_escape
from host_config import log
from ra_common import destinations
from tracing import tracing


def send(tb, notices, chat_id, label, note, agent, reply, account, buttons=None, owner=None, what=None,
         check_migration=None, *, profile=None, **delivery):
    """The labeled reply: bold label, an optional note line, the agent's reply. owner, what: chat_delivery.send's
    fallback (owner None: none). -> chat_delivery.Delivery (ids: the sent message ids, chat_id: where)."""
    head = f"**{md_escape(label)}**" + (f"\n{md_escape(note)}" if note else "")
    body = reply if profile else tb.labeled(chat_selection.name(chat_selection.legacy_id(agent, account)), reply)
    return chat_delivery.send(notices, chat_id, f"{head}\n\n{body}", owner,
                              what or ("task", "?"), check_migration=check_migration, markdown=True, buttons=buttons, **delivery)


def park_resumed(tb, state, lock, key, cid, sent, task, agent, account, session, text, reply):
    """After an unattended turn resumed conversation cid of chat `key` (job_failures, chat_decisions) and sent
    its reply (sent: chat_delivery.Delivery): the conversation gets the session and history, and the reply's
    messages are indexed where they went. A conversation that's gone, or a reply that went to another chat
    (the chat is gone): a parked conversation for `task` in the chat that got it."""
    here = sent.chat_id == str(key)
    with lock:
        chat = state.setdefault(str(key), {})
        resumed = tb.conversations.add_turn(chat, cid, session, text, reply, sent.ids if here else [])
        if sent.ids and (not here or not resumed):
            resumed = tb.conversations.add_task(state.setdefault(sent.chat_id, {}), task, agent, account, session, text,
                                                reply, sent.ids, tb.timezone_name())
        tb.save_state(state)
    return resumed


def scheduled_refusal(trace, reason, **meta):
    """Record a terminal refusal separately from individual candidate skips."""
    tracing.write_action("bridge", "bridge.scheduled", "refused", reason, trace["trace_id"],
                         task_id=trace["task_id"], origin_trace_id=trace.get("origin_trace_id"), **meta)


def record_result(notices, chat_id, kind, trace, prompt, *, agent=None, profile_id=None, conv_id=None,
                  sent=None, reply="", outcome=None):
    """Keep the delivered text and destination, or the terminal outcome when there was no reply."""
    if kind == "checkin":
        return
    delivered = bool(sent and sent.ids)
    transcript_record.record(
        notices, (sent.chat_id or chat_id) if delivered else chat_id, kind, trace, prompt,
        agent=agent, profile_id=profile_id, conv_id=conv_id,
        reply_text=transcript_record.delivered_text(sent.parts, reply) if delivered else "",
        outcome=outcome or transcript_record.reply_outcome(trace, delivered=delivered),
    )


def run(tb, notices, agents, msg, run, label, prompt, trace, task, task_kind, state=None,
        lock=None, buttons=None, *, candidates, transcript_prompt=None):
    """Dispatch a fresh turn and deliver its result."""
    chat_id = msg["chat_id"]
    selected, reply = candidates[0], ""

    def record(outcome=None, sent=None, conv_id=None):
        record_result(notices, chat_id, task_kind, trace, transcript_prompt if transcript_prompt is not None else prompt,
                      agent=selected.agent, profile_id=selected.candidate.id if selected.candidate else None,
                      conv_id=conv_id, sent=sent, reply=reply, outcome=outcome)

    try:
        result, reasons = dispatch(tb, agents, msg, run, prompt, trace, task_kind, candidates)
    except Exception:
        record("error")
        raise
    if result is None:
        if task_kind in ("task", "checkin"):
            scheduled_refusal(trace, "no_eligible_candidate")
        run.fallback_note = ("Fallback is disabled." if candidates[0].mode == "none" else "Global chain exhausted.")
        notice_result = run.not_run(notices, chat_id, label, run.fallback_note, *reasons, trace=trace)
        record("refused")
        return notice_result
    selected, (session, reply, limit), trace = result
    if trace.get("outcome") == "aborted":
        record("aborted")
        return
    agent, account = selected.agent, selected.destination.account
    if limit is not None:
        notice_result = run.not_run(notices, chat_id, label, tb.limit_note(selected.label(), limit),
                                    *reasons, "The route stopped after dispatch.", trace=trace)
        record(transcript_record.reply_outcome(trace, limited=True))
        return notice_result
    where = f"Profile: {selected.label()}" if trace.get("outcome") == "error" else f"Ran on {selected.label()}."
    note = "\n".join((where, *reasons))
    if task_kind == "checkin" and trace.get("outcome") == "ok" and (not (reply or "").strip() or tb.no_update(reply)):
        reply = f"How did it go? ({md_escape(task['summary'])})"
        tracing.write_action("bridge", "bridge.checkin_question", "ok", "default_question", trace["trace_id"],
                             task_id=trace["task_id"])
    elif tb.no_update(reply):
        tb.log(f"task {task.get('id')}: {tb.NO_UPDATE}, nothing sent")
        record(trace["outcome"] if trace.get("outcome") in ("error", "refused") else "no_update")
        return
    if execution := trace.get("execution"):
        note = "\n".join(filter(None, (note, task_execution.result_line(execution))))
    reply_chat, fallback = (run.reply_route(notices, chat_id) if hasattr(run, "reply_route")
                            else (chat_id, msg.get("delivery_fallback")))
    what = getattr(run, "what", (task_kind or "mail", task.get("id")))
    sent, conv_id = None, None
    try:
        delivery = dict(fallback=fallback, group_title=task.get("chat_title") or getattr(run, "group_title", None),
                        trace_id=trace.get("trace_id"), check_migration=getattr(run, "check_migration", None))
        if task_kind == "checkin" and trace.get("outcome") == "ok":
            display = reply if selected.candidate.id == chat_selection.legacy_id(tb.default_agent()) else tb.labeled(
                selected.label(), reply)
            sent = chat_delivery.send(notices, reply_chat, display, msg.get("user_id"), what, markdown=True, **delivery)
        else:
            sent = send(tb, notices, reply_chat, label, note, agent, reply, account, buttons, msg.get("user_id"),
                        what, profile=selected.label() if note else None, **delivery)
        if sent.reason and hasattr(run, "chat_gone"):
            run.chat_gone(sent, trace)  # the stored chat is gone: task_alerts emails the owner
        run.finished(trace)  # a failed turn (start_failed, timeout, provider error): the caller's alert
        conv_id = park_reply(tb, state, lock, sent, task, selected, session, prompt, reply)
    finally:
        record(sent=sent, conv_id=conv_id)


def park_reply(tb, state, lock, sent, task, selected, session, prompt, reply):
    if session and sent.ids and state is not None:
        with lock:
            task = dict(task, run_profile_id=selected.candidate.id)
            conv_id = tb.conversations.add_task(state.setdefault(sent.chat_id, {}), task, selected.agent,
                                                selected.destination.account, session, prompt, reply, sent.ids,
                                                tb.timezone_name(), model=selected.settings.effective_alias)
            tb.save_state(state)
            return conv_id


def dispatch(tb, agents, msg, run, prompt, trace, task_kind, candidates):
    """Walk the plan through route_dispatch. -> ((selection, run_agent result, attempt trace), notice lines), or
    (None, notice lines) when no candidate ran to the end. Scheduled work checks for cancellation before a replay."""
    turn = current_turn()
    last_rejection = None

    def check_cancellation():
        source = "task" if task_kind == "checkin" else task_kind
        return tb.chat_decisions.task_cancelled(source, run.task_id, run.queued or run.started)

    replay_check = check_cancellation if task_kind in ("task", "followup", "checkin") else None

    def check(sel):
        why = job_routes.problem(sel, agents)
        if why:
            return route_dispatch.Skip(why, job_routes.skip_code(sel, agents))
        try:
            return named_profiles.route_launch(sel)
        except ValueError as e:
            return route_dispatch.Skip(str(e), "profile_unavailable")

    def attempt(sel, launch, step):
        nonlocal last_rejection
        step.started()
        account = sel.destination.account
        guarded = last_rejection is not None
        if guarded:
            launch["replay_check"] = replay_check
            attempt = dict(trace, fallback=True)
        else:
            attempt = run.use_fallback(sel.agent, account, trace) if step.reasons else trace
        result = tb.run_agent(sel.agent, None, prompt, msg["chat_id"], msg.get("user_id"), account=account,
                              trace=attempt, task_kind=task_kind, model=sel.settings.effective_alias, ordered=True,
                              **launch)
        limit = result[2]
        value = (sel, result, attempt)
        outcome = attempt.get("outcome") or ("error" if limit else "ok")
        if guarded and attempt.get("reason") == "cancellation_unverified":
            previous, reasons = last_rejection
            return route_dispatch.Attempt(previous, "refused", "cancellation_unverified", stop=True, reasons=reasons)
        aborted = outcome == "aborted" or (turn and turn.aborted)
        retry = (limit or {}).get("safe_retry")
        safe = retry in route_dispatch.SAFE_RETRY_REASONS
        cancelled = replay_check() if replay_check and not aborted and safe else False
        if aborted or cancelled is True:
            attempt["outcome"] = "aborted"
            return route_dispatch.Attempt(value, "aborted", "cancelled", stop=True)
        if guarded:
            run.use_fallback(sel.agent, account, trace).update(attempt)
        if (step.reasons or guarded) and replay_check:
            run.fallback_profile = sel.label()
        if safe and cancelled is False:
            if replay_check:
                last_rejection = value, step.reasons.copy()
            return route_dispatch.Attempt(value, retry=retry, note=tb.limit_note(sel.label(), limit))
        reason = "replay_unverified" if limit else attempt.get("reason") or "completed"
        if cancelled is None:
            reason = "cancellation_unverified"
        return route_dispatch.Attempt(value, outcome, reason)

    result = route_dispatch.dispatch(candidates, attempt, trace_id=trace["trace_id"], check=check,
                                     meta={"task_id": trace.get("task_id")})
    return result.value, result.reasons


def task_pin(task):
    """Read a pin, mapping older records without retaining their account constraints."""
    if "profile_id" in task:
        return task["profile_id"]
    if any(key in task for key in ("agent", "account", "account_source")):
        pin = destinations.legacy_task_pin(task)
        hint = " Check whether its old login was intentional." if not pin and (
            destinations.legacy_task_account_unverified(task)) else ""
        log(f"warning: task {task.get('id')} uses legacy routing (profile {pin or 'default'}). Recreate it.{hint}")
        return pin
    return None


def run_task(tb, notices, agents, msg, task, state=None, lock=None, queued=None):
    """Resolve scheduled work and park the conversation that answered it."""
    chat_id, prompt = msg["chat_id"], msg.get("text") or ""
    kind = task.get("kind") if task.get("kind") in ("followup", "checkin") else "task"
    label = f"⏰ {task.get('id')} · {task.get('summary') or ''}".strip(" ·")
    trace = {"trace_id": tracing.valid_trace_id(msg.get("trace_id")) or tracing.new_trace_id(), "entry": "scheduled",
             "task_id": str(task.get("id") or ""), "attachments": 0,
             "origin_trace_id": tracing.valid_trace_id(task.get("origin_trace_id"))}
    if kind == "task":
        try:
            trace["preferences"] = task_preferences.validate(task.get("preferences", {}))
        except ValueError:
            agent = tb.default_agent()
            alerts = task_alerts.Run(task, kind, agent, None, tb.timezone_name(), queued,
                                     owner=msg.get("user_id"), notices=notices)
            scheduled_refusal(trace, "invalid_settings")
            result = alerts.not_run(notices, chat_id, label, "The stored task settings are invalid.", trace=trace)
            record_result(notices, chat_id, kind, trace, prompt, agent=agent, outcome="refused")
            return result
    try:
        pin = task_pin(task)
        candidates = route_dispatch.plan(kind, tb.default_agent(), pin=pin)
    except job_routes.RouteError as e:
        alerts = task_alerts.Run(task, kind, tb.default_agent(), None, tb.timezone_name(), queued, owner=msg.get("user_id"), notices=notices)
        job_routes.record(None, "error", "rules_unreadable", trace["trace_id"], task_id=trace["task_id"])
        result = alerts.not_run(notices, chat_id, label, f"the routing rules can't be read ({e})", trace=trace)
        record_result(notices, chat_id, kind, trace, prompt, outcome="error")
        return result
    sel = candidates[0]
    account = sel.destination.account if sel.destination else None
    task = dict(task, profile_id=pin)
    alerts = task_alerts.Run(task, kind, sel.agent, account, tb.timezone_name(), queued, owner=msg.get("user_id"), notices=notices)
    return run(tb, notices, agents, msg, alerts, label, prompt, trace, task, kind, state, lock, candidates=candidates)
