"""One unattended agent turn in the bridge (nobody is there to tap a button): a scheduled task or
follow-up (telegram_bridge.run_task), a forwarded-email turn (lib/chat/mail_turns.py) or a failed dev job's
investigation in a fresh conversation (lib/devjobs/job_failures.py).

run() takes it from the first provider_chat call: a usage limit (or an unavailable model) goes to the fallback on the same account
(never another one: a work task stays on alt logins), else "❌ Not run"; a NO_UPDATE reply sends nothing;
otherwise the labeled reply goes out and its conversation is parked in the chat state (the owner replies
to it to go on). `run` is the caller's bookkeeping: task_alerts.Run (failure emails), mail_turns.Run or
job_failures.Run. buttons: under the reply (job_failures: Retry).
A chat that's gone (group deleted, bot removed, group migrated): lib/chat/chat_delivery.py sends the reply to the new
supergroup or the owner's private chat (msg["user_id"]), the conversation is parked where it went, and
run.chat_gone(delivery) (task_alerts: the failure email) is told.
The bridge's functions are reached through `tb` (the bridge module), so tests that patch them still work.
"""

from chat import chat_delivery
from chat.telegram_format import md_escape


def send(tb, tg, chat_id, label, note, agent, reply, account, buttons=None, owner=None, what=None,
         check_migration=None):
    """The labeled reply: bold label, an optional note line, the agent's reply. owner, what: chat_delivery.send's
    fallback (owner None: none). -> chat_delivery.Delivery (ids: the sent message ids, chat_id: where)."""
    head = f"**{md_escape(label)}**" + (f"\n{md_escape(note)}" if note else "")
    return chat_delivery.send(tg, chat_id, f"{head}\n\n{tb.labeled(agent, reply, account)}", owner,
                              what or ("task", "?"), check_migration=check_migration, markdown=True, buttons=buttons)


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


def run(tb, tg, agents, msg, run, label, prompt, agent, account, trace, task, task_kind=None, state=None,
        lock=None, buttons=None, chat_note=None):
    """chat_note: a line under the label saying why it's in this chat (lib/chat/dev_chat.py away_note)."""
    chat_id = msg["chat_id"]
    session, reply, limit = tb.run_agent(agent, None, prompt, chat_id, msg.get("user_id"), account=account,
                                         trace=trace, task_kind=task_kind)
    note = chat_note or ""
    if limit is not None:
        hit = tb.limit_note(agent, limit)
        ran_why = hit if limit.get("unavailable") else f"{agent} hit its usage limit"
        fb, fb_account = tb.pick_fallback(agent, agents, account, same_account=True)
        if not fb:
            run.fallback_note = why = (tb.no_fallback_reason(agent) if account == tb.accounts.DEFAULT else
                                       f"No fallback is logged in on the {account} account.")
            return run.not_run(tg, chat_id, label, hit, why, trace=trace)
        tb.log(f"task {task.get('id')}: {agent} {'unavailable' if limit.get('unavailable') else 'hit its limit'}, running on {fb}")
        account, trace = fb_account, run.use_fallback(fb, fb_account, trace)
        session, reply, limit = tb.run_agent(fb, None, prompt, chat_id, msg.get("user_id"), account=account,
                                             trace=trace, task_kind=task_kind)
        if limit is not None:
            return run.not_run(tg, chat_id, label, f"{hit}, and {tb.limit_note(fb, limit)} too", trace=trace)
        note, agent = "\n".join(filter(None, (chat_note, f"Ran on {fb}: {ran_why}."))), fb
    if tb.no_update(reply):
        tb.log(f"task {task.get('id')}: {tb.NO_UPDATE}, nothing sent")
        return
    reply_chat = run.reply_chat(tg, chat_id) if hasattr(run, "reply_chat") else chat_id
    sent = send(tb, tg, reply_chat, label, note, agent, reply, account, buttons, msg.get("user_id"),
                (task_kind or "mail", task.get("id")), check_migration=getattr(run, "check_migration", None))
    if sent.reason and hasattr(run, "chat_gone"):
        run.chat_gone(sent, trace)  # the stored chat is gone: task_alerts emails the owner
    run.finished(trace)  # a failed turn (start_failed, timeout, provider error): the caller's alert
    if session and sent.ids and state is not None:
        with lock:
            tb.conversations.add_task(state.setdefault(sent.chat_id, {}), task, agent, account, session, prompt,
                                      reply, sent.ids, tb.TIMEZONE)
            tb.save_state(state)
