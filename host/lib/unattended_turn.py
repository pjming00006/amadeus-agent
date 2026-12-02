"""One unattended agent turn in the bridge (nobody is there to tap a button): a scheduled task or
follow-up (telegram_bridge.run_task), a forwarded-email turn (lib/mail_turns.py) or a failed dev job's
investigation in a fresh conversation (lib/job_failures.py).

run() takes it from the first provider_chat call: a usage limit goes to the fallback on the same account
(never another one: a work task stays on alt logins), else "❌ Not run"; a NO_UPDATE reply sends nothing;
otherwise the labeled reply goes out and its conversation is parked in the chat state (the owner replies
to it to go on). `run` is the caller's bookkeeping: task_alerts.Run (failure emails), mail_turns.Run or
job_failures.Run. buttons: under the reply (job_failures: Retry).
The bridge's functions are reached through `tb` (the bridge module), so tests that patch them still work.
"""

from telegram_format import md_escape  # same directory


def send(tb, tg, chat_id, label, note, agent, reply, account, buttons=None):
    """The labeled reply: bold label, an optional note line, the agent's reply. -> the sent message ids."""
    head = f"**{md_escape(label)}**" + (f"\n{md_escape(note)}" if note else "")
    return tg.send(chat_id, f"{head}\n\n{tb.labeled(agent, reply, account)}", markdown=True, buttons=buttons) or []


def run(tb, tg, agents, msg, run, label, prompt, agent, account, trace, task, task_kind=None, state=None,
        lock=None, buttons=None):
    chat_id = msg["chat_id"]
    session, reply, limit = tb.run_agent(agent, None, prompt, chat_id, msg.get("user_id"), account=account,
                                         trace=trace, task_kind=task_kind)
    note = ""
    if limit is not None:
        hit = tb.limit_note(agent, limit)
        fb, fb_account = tb.pick_fallback(agent, agents, account, same_account=True)
        if not fb:
            run.fallback_note = why = (tb.no_fallback_reason(agent) if account == tb.accounts.DEFAULT else
                                       f"No fallback is logged in on the {account} account.")
            return run.not_run(tg, chat_id, label, hit, why, trace=trace)
        tb.log(f"task {task.get('id')}: {agent} hit its limit, running on {fb}")
        account, trace = fb_account, run.use_fallback(fb, fb_account, trace)
        session, reply, limit = tb.run_agent(fb, None, prompt, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=task_kind)
        if limit is not None:
            return run.not_run(tg, chat_id, label, f"{hit}, and {tb.limit_note(fb, limit)} too", trace=trace)
        note, agent = f"Ran on {fb}: {agent} hit its usage limit.", fb
    if tb.no_update(reply):
        tb.log(f"task {task.get('id')}: {tb.NO_UPDATE}, nothing sent")
        return
    ids = send(tb, tg, chat_id, label, note, agent, reply, account, buttons)
    run.finished(trace)  # a failed turn (start_failed, timeout, provider error): the caller's alert
    if session and ids and state is not None:
        with lock:
            tb.conversations.add_task(state.setdefault(str(chat_id), {}), task, agent, account, session, prompt,
                                      reply, ids, tb.TIMEZONE)
            tb.save_state(state)
