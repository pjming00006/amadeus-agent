"""One unattended agent turn in the bridge (nobody is there to tap a button): a scheduled task or
follow-up (telegram_bridge.run_task), a forwarded-email turn (lib/chat/mail_turns.py) or a failed dev job's
investigation in a fresh conversation (lib/devjobs/job_failures.py).

Fresh email, scheduled tasks and follow-ups can use an ordered routing plan. The legacy path retains the
same-account usage fallback for unrouted turns. A NO_UPDATE reply sends nothing.
A labeled reply is sent and its conversation is parked in the chat state (the owner replies
to it to go on). `run` is the caller's bookkeeping: task_alerts.Run (failure emails), mail_turns.Run or
job_failures.Run. buttons: under the reply (job_failures: Retry).
A chat that's gone (group deleted, bot removed, group migrated): lib/chat/chat_delivery.py sends the reply to the new
supergroup or the owner's private chat (msg["user_id"]), the conversation is parked where it went, and
run.chat_gone(delivery) (task_alerts: the failure email) is told.
The bridge's functions are reached through `tb` (the bridge module), so tests that patch them still work.
"""

from dataclasses import replace

import accounts
import job_routes
import named_profiles
import task_alerts
from chat import chat_delivery, task_execution
from chat.chat_reply import SAFE_RETRY_REASONS
from chat.chat_turn import current_turn
import task_preferences
from chat.telegram_format import md_escape
from host_config import log
from tracing import tracing


def send(tb, tg, chat_id, label, note, agent, reply, account, buttons=None, owner=None, what=None,
         check_migration=None, **delivery):
    """The labeled reply: bold label, an optional note line, the agent's reply. owner, what: chat_delivery.send's
    fallback (owner None: none). -> chat_delivery.Delivery (ids: the sent message ids, chat_id: where)."""
    head = f"**{md_escape(label)}**" + (f"\n{md_escape(note)}" if note else "")
    return chat_delivery.send(tg, chat_id, f"{head}\n\n{tb.labeled(agent, reply, account)}", owner,
                              what or ("task", "?"), check_migration=check_migration, markdown=True, buttons=buttons, **delivery)


def park_resumed(tb, state, lock, key, cid, sent, task, agent, account, session, text, reply):
    """After an unattended turn resumed conversation cid of chat `key` (job_failures, chat_decisions) and sent
    its reply (sent: chat_delivery.Delivery): the conversation gets the session and history, and the reply's
    messages are indexed where they went. A conversation that's gone, or a reply that went to another chat
    (the chat is gone): a parked conversation for `task` in the chat that got it."""
    here = sent.chat_id == str(key)
    with lock:
        chat = state.setdefault(str(key), {})
        resumed = tb.conversations.add_turn(chat, cid, session, text, reply, agent, sent.ids if here else [])
        if sent.ids and (not here or not resumed):
            tb.conversations.add_task(state.setdefault(sent.chat_id, {}), task, agent, account, session, text,
                                      reply, sent.ids, tb.TIMEZONE)
        tb.save_state(state)


def scheduled_refusal(trace, reason, **meta):
    """Record a terminal refusal separately from individual candidate skips."""
    tracing.write_action("bridge", "bridge.scheduled", "refused", reason, trace["trace_id"],
                         task_id=trace["task_id"], origin_trace_id=trace.get("origin_trace_id"), **meta)


def run(tb, tg, agents, msg, run, label, prompt, agent, account, trace, task, task_kind=None, state=None,
        lock=None, buttons=None, route=None, candidates=None):
    """Run a turn with its primary route or an ordered routing plan."""
    chat_id = msg["chat_id"]
    note = ""
    model = route.settings.effective_alias if route else None
    if candidates is not None:
        result, reasons = dispatch(tb, agents, msg, run, prompt, trace, task_kind, candidates)
        if result is None:
            if task_kind == "task":
                scheduled_refusal(trace, "no_eligible_candidate")
            run.fallback_note = "Global chain exhausted."
            return run.not_run(tg, chat_id, label, run.fallback_note, *reasons, trace=trace)
        selected, (session, reply, limit), trace = result
        if trace.get("outcome") == "aborted":
            return
        agent, account, model = selected.agent, selected.destination.account, selected.settings.effective_alias
        if limit is not None:
            return run.not_run(tg, chat_id, label, tb.limit_note(selected.label(), limit),
                               *reasons, "The route stopped after dispatch.", trace=trace)
        if reasons or model:
            where = f"Destination: {selected.label()}" if trace.get("outcome") == "error" else (
                f"Ran on {selected.label()}.")
            note = "\n".join(filter(None, (note, where, *reasons)))
    else:
        try:
            launch = named_profiles.route_launch(route) if route and route.rule else {}
        except ValueError as e:
            job_routes.record(route, "refused", "profile_unavailable", trace["trace_id"], task_id=trace.get("task_id"))
            return run.not_run(tg, chat_id, label, str(e), trace=trace)
        if (destination := launch.get("destination")) and named_profiles.is_profile(destination.ref.id):
            account = destination.account
        if model:
            launch["model"] = model
        session, reply, limit = tb.run_agent(agent, None, prompt, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=task_kind, **launch)
        if model and limit is None and trace.get("outcome") != "error":
            note = "\n".join(filter(None, (note, f"Ran on {route.label()}.")))
    if limit is not None and route is not None and route.strict:
        run.fallback_note = why = ("No fallback: a routing rule picked this agent and account." if account
                                   else "No fallback: a routing rule picked this destination.")
        tracing.write_action("bridge", "route.fallback", "refused", "strict_route", trace.get("trace_id"),
                             kind=route.kind, agent=agent, account=account)
        if task_kind == "task" and (reason := limit.get("safe_retry")):
            scheduled_refusal(trace, reason, agent=agent)
        return run.not_run(tg, chat_id, label, tb.limit_note(agent, limit), why, route.note(), trace=trace)
    if limit is not None:
        hit = tb.limit_note(agent, limit)
        ran_why = hit if limit.get("unavailable") else f"{agent} hit its usage limit"
        fallback_options = {}
        if task_kind == "task":
            source = task.get("account_source") or "legacy"
            # Dispatch only admits an explicit accountless task when its saved login was the gateway alias.
            if source == "explicit" and account is None:
                source = "legacy"
            fallback_options["task_account_source"] = source
        fb, fb_account = tb.pick_fallback(agent, agents, account, same_account=True, **fallback_options)
        if not fb:
            run.fallback_note = why = (tb.no_fallback_reason(agent) if account in (None, accounts.DEFAULT) else
                                       f"No fallback is logged in on the {account} account.")
            if task_kind == "task" and (reason := limit.get("safe_retry")):
                scheduled_refusal(trace, reason, agent=agent)
            return run.not_run(tg, chat_id, label, hit, why, trace=trace)
        tb.log(f"task {task.get('id')}: {agent} {'unavailable' if limit.get('unavailable') else 'hit its limit'}, running on {fb}")
        account, trace = fb_account, run.use_fallback(fb, fb_account, trace)
        trace.pop("execution", None)
        session, reply, limit = tb.run_agent(fb, None, prompt, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=task_kind)
        if limit is not None:
            if task_kind == "task" and (reason := limit.get("safe_retry")):
                scheduled_refusal(trace, reason, agent=fb)
            return run.not_run(tg, chat_id, label, f"{hit}, and {tb.limit_note(fb, limit)} too", trace=trace)
        destination_label = (trace.get("execution") or {}).get("model_alias") or fb
        note, agent = f"Ran on {destination_label}: {ran_why}.", fb
    if tb.no_update(reply):
        tb.log(f"task {task.get('id')}: {tb.NO_UPDATE}, nothing sent")
        return
    if execution := trace.get("execution"):
        alias = execution["model_alias"]
        destination_note = (f"Destination: {alias}" if alias and not model and execution["account"] is None
                            and not trace.get("fallback") else None)
        note = "\n".join(filter(None, (note, destination_note, task_execution.result_line(execution))))
    reply_chat, fallback = (run.reply_route(tg, chat_id) if hasattr(run, "reply_route")
                            else (chat_id, msg.get("delivery_fallback")))
    what = getattr(run, "what", (task_kind or "mail", task.get("id")))
    sent = send(tb, tg, reply_chat, label, note, agent, reply, account, buttons, msg.get("user_id"),
                what, check_migration=getattr(run, "check_migration", None), fallback=fallback,
                group_title=task.get("chat_title") or getattr(run, "group_title", None), trace_id=trace.get("trace_id"))
    if sent.reason and hasattr(run, "chat_gone"):
        run.chat_gone(sent, trace)  # the stored chat is gone: task_alerts emails the owner
    run.finished(trace)  # a failed turn (start_failed, timeout, provider error): the caller's alert
    if session and sent.ids and state is not None:
        with lock:
            id_ = (trace.get("execution") or {}).get("destination_id")
            if named_profiles.is_profile(id_):
                task = dict(task, run_profile_id=id_)
            tb.conversations.add_task(state.setdefault(sent.chat_id, {}), task, agent, account, session, prompt,
                                      reply, sent.ids, tb.TIMEZONE, model=model)
            tb.save_state(state)


def dispatch(tb, agents, msg, run, prompt, trace, task_kind, candidates):
    """Return the first terminal attempt. Advance only on preflight or a provider replay-safety signal."""
    reasons = []
    last_rejection = None
    turn = current_turn()

    def check_cancellation():
        return tb.chat_decisions.task_cancelled(task_kind, run.task_id, run.queued or run.started)

    replay_check = check_cancellation if task_kind in ("task", "followup") else None

    for position, sel in enumerate(candidates, 1):
        meta = {"trace_id": trace["trace_id"], "task_id": trace.get("task_id"), "position": position}
        why = job_routes.problem(sel, agents)
        if why:
            job_routes.record(sel, "skipped", job_routes.skip_code(sel, agents), **meta)
            reasons.append(f"Skipped {sel.label()} · {why}")
            continue
        try:
            launch = named_profiles.route_launch(sel)
        except ValueError as e:
            job_routes.record(sel, "skipped", "profile_unavailable", **meta)
            reasons.append(f"Skipped {sel.label()} · {e}")
            continue
        job_routes.record(sel, "started", **meta)
        account = sel.destination.account
        guarded = last_rejection is not None
        if guarded:
            launch["replay_check"] = replay_check
            attempt = dict(trace, fallback=True)
        else:
            attempt = run.use_fallback(sel.agent, account, trace) if reasons else trace
        result = tb.run_agent(sel.agent, None, prompt, msg["chat_id"], msg.get("user_id"), account=account,
                              trace=attempt, task_kind=task_kind, model=sel.settings.effective_alias, ordered=True,
                              **launch)
        limit = result[2]
        outcome = attempt.get("outcome") or ("error" if limit else "ok")
        if guarded and attempt.get("reason") == "cancellation_unverified":
            job_routes.record(sel, "refused", "cancellation_unverified", **meta)
            return last_rejection
        aborted = outcome == "aborted" or (turn and turn.aborted)
        retry = (limit or {}).get("safe_retry")
        cancelled = replay_check() if replay_check and not aborted and retry in SAFE_RETRY_REASONS else False
        if aborted or cancelled is True:
            job_routes.record(sel, "aborted", "cancelled", **meta)
            attempt["outcome"] = "aborted"
            return (sel, result, attempt), reasons
        if guarded:
            run.use_fallback(sel.agent, account, trace).update(attempt)
        if retry in SAFE_RETRY_REASONS and cancelled is False:
            job_routes.record(sel, "retry", retry, **meta)
            if replay_check:
                last_rejection = (sel, result, attempt), reasons.copy()
            reasons.append(tb.limit_note(sel.label(), limit))
            continue
        reason = "replay_unverified" if limit else attempt.get("reason") or "completed"
        if cancelled is None:
            reason = "cancellation_unverified"
        job_routes.record(sel, outcome, reason, **meta)
        return (sel, result, attempt), reasons
    tracing.write_action("bridge", "route.exhausted", "refused", "no_eligible_candidate", trace["trace_id"],
                         kind=candidates[0].kind, task_id=trace.get("task_id"), candidates=len(candidates))
    return None, reasons


def task_choices(task):
    """(explicit agent, explicit account, inherited account) of a stored task. "auto" (or none): no explicit agent.
    account_source (agent-tasks, the Lambda's create()): "explicit" = the owner named it, "inherited" = the creating
    chat's (a routing rule may replace it). Older tasks have no account_source: their stored account (absent =
    personal) is kept as it is, as if explicit, since nothing says where it came from."""
    agent = None if task.get("agent") in (None, "", "auto") else task["agent"]
    stored = task.get("account") or accounts.DEFAULT
    if named_profiles.is_profile(agent) and task.get("account_source") != "explicit":
        return agent, None, None
    if task.get("account_source") == "inherited":
        return agent, None, stored
    return agent, stored, None


def run_task(tb, tg, agents, msg, task, state=None, lock=None, queued=None):
    """Resolve a scheduled task or follow-up and park the conversation that answered it."""
    chat_id, prompt = msg["chat_id"], msg.get("text") or ""
    kind = "followup" if task.get("kind") == "followup" else "task"
    label = f"⏰ {task.get('id')} · {task.get('summary') or ''}".strip(" ·")
    trace = {"trace_id": tracing.valid_trace_id(msg.get("trace_id")) or tracing.new_trace_id(), "entry": "scheduled",
             "task_id": str(task.get("id") or ""), "attachments": 0,
             "origin_trace_id": tracing.valid_trace_id(task.get("origin_trace_id"))}
    if kind == "task":
        try:
            trace["preferences"] = task_preferences.validate(task.get("preferences", {}))
        except ValueError:
            agent = task_choices(task)[0] or tb.default_agent()
            alerts = task_alerts.Run(task, kind, agent, None, tb.TIMEZONE, queued,
                                     owner=msg.get("user_id"))
            scheduled_refusal(trace, "invalid_settings")
            return alerts.not_run(tg, chat_id, label, "The stored task settings are invalid.", trace=trace)
    explicit_agent, explicit_account, inherited = task_choices(task)
    try:
        candidates = named_profiles.plan(kind, tb.default_agent(), explicit_agent, explicit_account, inherited,
                                         keep_account=kind == "task", account_source=task.get("account_source"))
        sel = candidates[0]
    except job_routes.RouteError as e:
        agent = explicit_agent or tb.default_agent()
        account = task.get("account") or accounts.DEFAULT
        if kind == "task":
            account = job_routes.binding(agent, account)
        alerts = task_alerts.Run(task, kind, agent, account, tb.TIMEZONE, queued,
                                 owner=msg.get("user_id"))
        job_routes.record(None, "error", "rules_unreadable", trace["trace_id"], task_id=trace["task_id"])
        return alerts.not_run(tg, chat_id, label, f"the routing rules can't be read ({e})", trace=trace)
    agent = sel.agent
    gateway = kind == "task" and accounts.single_binding(agent)
    account = job_routes.binding(agent, sel.account) if kind == "task" else sel.account
    alerts = task_alerts.Run(task, kind, agent, account, tb.TIMEZONE, queued, owner=msg.get("user_id"))
    if gateway:
        required_login = (explicit_account not in (None, accounts.DEFAULT)
                          or (task.get("account_source") == "explicit" and explicit_agent != agent)
                          or (sel.account_source == "route" and sel.account != accounts.DEFAULT))
    else:
        required_login = (kind == "task" and agent in agents and sel.account_source == "explicit"
                          and sel.account not in accounts.accounts_of(agent))
    if required_login:
        why = "This destination cannot use the required login."
        if not sel.ordered:
            scheduled_refusal(trace, "account_required", agent=agent)
            return alerts.not_run(tg, chat_id, label, why, trace=trace)
        if not sel.blocked:
            candidates = (replace(sel, blocked=why), *candidates[1:])
    if sel.ordered:
        return run(tb, tg, agents, msg, alerts, label, prompt, agent, account, trace, task, kind, state, lock,
                   candidates=candidates)
    why = job_routes.problem(sel, agents)
    if why:
        job_routes.record(sel, "refused", "route_unavailable", trace["trace_id"], task_id=trace["task_id"])
        return alerts.not_run(tg, chat_id, label, f"{sel.label()} can't run it: {why}", sel.note(), trace=trace)
    if agent not in agents:
        scheduled_refusal(trace, "agent_unavailable")
        return alerts.not_run(tg, chat_id, label, f"agent {agent} isn't available here",
                           ("Chat agents", ", ".join(agents)), trace=trace)
    job_routes.record(sel, "ok", None, trace["trace_id"], task_id=trace["task_id"])
    log(f"running task {task.get('id')} with {sel.label()}" + (" (routing rule)" if sel.strict else ""))
    return run(tb, tg, agents, msg, alerts, label, prompt, agent, account, trace, task, kind, state, lock, route=sel)
