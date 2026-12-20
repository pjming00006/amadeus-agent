"""Host button taps: one platform-neutral entry for the buttons on the chat bridge's own messages (every agent answer,
conversation notices, /chats, dev-job and PR sync cards, the /agent card).

A tap is a dict body: {"command": <action>, "chat_id", "user_id", "token", "trace_id", ...}. The Lambda queues it
for Telegram taps (terraform/modules/wake-bot/src/bridge_taps.py; the queue loop in lib/chat/chat_bridge.py hands
it here); another chat platform hands its own taps to the same entry, without the queue (receipt None: nothing to
delete).

  handle(bridge, body, mid, receipt, sent)  the queue loop's entry: False when the body isn't a host button tap
                        (then it goes on as any other message); else the settings barrier where the action takes
                        it, then tap()
  tap(bridge, body, mid, receipt, sent)     the button step alone: delete the queue message, check who tapped,
                        run the action (Controls.button calls it)

ACTIONS is the one table. Per action:
  call       (bridge, Tap) -> (fn, *args): what runs
  via        "control" (bridge.control: traced with the action's name), "answer" (bridge.answer: fn's text is sent
             to the chat under `name`) or None (fn itself)
  barrier    for an allowed user: "setting" runs it through bridge.start_setting (stay, go, new: they change
             the chat's conversation), "lane" queues it in the chat's turn lane
             through bridge.queue_lane_turn with no settings deadline (switch_model: it waits for any running turn,
             then acts on the conversation current then), None runs it now
  thread     run on its own short-lived thread (GitHub calls, dev-job commands)
  owner_only only the owner may tap it (decide_job); anyone else is refused like a user not allowed
  delete     "first": the queue message goes before anything runs; "after": once the command ran (decide_job: a
             restart before it ran sees the tap again); "confirmed": keep it queued on errors (Revoke)
  reply      the BUTTON name of its label when the button goes on every agent answer (reply_buttons(): new,
             switch_menu). Such a button carries no state: a tap acts on the chat as it is when the
             bridge handles it. Adding one: an entry here with reply set, its callback data in the chat adapter
             (telegram_notices.CALLBACK_DATA) and its verb in the Lambda (bridge_taps.REPLY_VERBS).
Switch model ▸ (lib/chat/chat_handoff.py): switch_menu and switch_back redraw the tapped answer's buttons (the menu of
profiles, or the reply buttons again); switch_model (a profile's button, its ID as the token) runs in the chat's turn
lane (bridge_handoff.run_switch_model, which checks the owner).
A command not in the table is refused as out of date in tap(), changing nothing (STALE; handle() leaves it to the
loop). So are the idle notice's old idle_new / idle_summary taps, which may still be queued from before a deploy.

Refusals: a user not in bridge.allowed, or decide_job from anyone but the owner, is ignored with a
bridge.<action> refused not_allowed trace. A body without a valid trace id gets a new one.
"""

import threading
from dataclasses import dataclass
from typing import Callable

from chat import chat_handoff
from chat.notice_format import BUTTON
from chat.owner_notice import CommandButton
from devjobs import dev_job_gates, job_failures, pr_sub_turns, pr_sync
from host_config import log
from tracing import tracing

SETTING, LANE = "setting", "lane"
FIRST, AFTER, CONFIRMED = "first", "after", "confirmed"


@dataclass(frozen=True)
class Tap:
    """What an action's call gets: the tap's body (with its trace id), the queue message id, when it was sent."""

    action: str
    body: dict
    mid: str
    sent: int
    trace_id: str

    @property
    def token(self):
        return str(self.body.get("token") or "")


@dataclass(frozen=True)
class Action:
    call: Callable
    via: str | None = "control"
    name: str | None = None
    barrier: str | None = None
    thread: bool = False
    owner_only: bool = False
    delete: str = FIRST
    reply: str | None = None


def new(bridge, t):
    return bridge.tap_new, t.body, t.mid, t.sent


def lane_turn(bridge, t):
    """A Switch model ▸ profile tap: a turn in the chat's lane (bridge_workers.dispatch_turn)."""
    return bridge.queue_lane_turn, t.body, t.mid, None, t.sent  # tap() already deleted the queue message


def stale(bridge, t):
    return bridge.tap_idle_new, t.body, t.mid, t.sent


STALE = Action(stale)


def retry_job(bridge, t):
    def retry(job):
        try:
            return job_failures.retry(job, trace_id=t.trace_id)
        except Exception:
            tracing.write_action("bridge", "bridge.retry_job", "error", "retry_failed", t.trace_id)
            raise

    return retry, t.token


def stop_reply(bridge, t):
    def stop():
        with bridge.lock, bridge.cond:
            turn = bridge.running.get(str(t.body.get("chat_id")))
            control = turn and turn.stop_control
            if (not control or turn.kind != "chat" or turn.committed or turn.aborted
                    or turn.preview_channel is not bridge.channel_of(t.body)
                    or not control.matches(t.token, t.body.get("message_id"))):
                return "refused", "stale_reply"
            turn.abort("owner_stop")
            return "ok", None

    return (stop,)


ACTIONS = {
    "stop_reply": Action(stop_reply, owner_only=True, delete=AFTER),
    "stay": Action(lambda b, t: (b.tap_stay, t.body, t.mid, t.sent), barrier=SETTING),
    "idle_new": STALE,
    "idle_summary": STALE,
    "new": Action(new, barrier=SETTING, reply="new_conversation"),
    # Switch model ▸ (lib/chat/chat_handoff.py): the menu and Back redraw the tapped answer's buttons; a profile's
    # button hands the conversation over in the chat's lane (bridge_handoff.run_switch_model).
    chat_handoff.MENU: Action(lambda b, t: (b.show_switch_menu, t.body), thread=True, reply="switch_model"),
    chat_handoff.BACK: Action(lambda b, t: (b.hide_switch_menu, t.body), thread=True),
    chat_handoff.SWITCH: Action(lane_turn, barrier=LANE),
    "go": Action(lambda b, t: (b.switch_to, t.body["chat_id"], t.token), barrier=SETTING),
    "retry_job": Action(retry_job, via="answer", name="retry", thread=True),
    "decide_job": Action(lambda b, t: (job_failures.tap_decision, b.notices, t.body), name="decide", thread=True,
                         owner_only=True, delete=AFTER),
    "release_job": Action(lambda b, t: (dev_job_gates.request_release, t.body), via="answer", name="release"),
    "sync_pr": Action(lambda b, t: (pr_sync.tap, t.body), via="answer", name="sync", thread=True),
    # The wake bot already acknowledged the request on the card.
    "sync_ignore": Action(lambda b, t: (pr_sync.ignore, t.body, b.notices, getattr(b, "owner", None)), via=None,
                          thread=True),
    "capabilities": Action(lambda b, t: (b.show_capabilities, t.body)),
    # Finish Revoke in the poll thread before the decision and subscription ticks can queue work.
    pr_sub_turns.REVOKE: Action(lambda b, t: (pr_sub_turns.revoke, t.body, b.notices), owner_only=True,
                               delete=CONFIRMED),
}


def reply_buttons():
    """The buttons on the last part of every agent answer, in table order: neutral commands without a token."""
    return [CommandButton(BUTTON[spec.reply], action, "") for action, spec in ACTIONS.items() if spec.reply]


def handle(bridge, body, mid, receipt, sent):
    """Run a host button tap with its settings barrier; False when `body` isn't one."""
    action = body.get("command")
    spec = ACTIONS.get(action)
    if spec is None:
        return False
    allowed = str(body.get("user_id")) in bridge.allowed
    if spec.barrier == LANE and allowed:
        bridge.queue_lane_turn(body, mid, receipt, sent)
        return True
    if spec.barrier == SETTING and allowed:
        bridge.start_setting(body, sent, action, lambda: tap(bridge, body, mid, receipt, sent), receipt)
    else:
        tap(bridge, body, mid, receipt, sent)
    return True


def tap(bridge, body, mid, receipt, sent):
    """The button step: refusals, then the action. Returns its control() result where the barrier needs it."""
    action = body.get("command")
    spec = ACTIONS.get(action) or STALE
    if spec.delete == FIRST:
        bridge.delete(receipt)
    trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
    body = dict(body, trace_id=trace_id)
    user_id = str(body.get("user_id"))
    if user_id not in bridge.allowed or (spec.owner_only and user_id != str(bridge.owner)):
        if spec.delete != FIRST:
            bridge.delete(receipt)
        tracing.write_action("bridge", f"bridge.{action}", "refused", "not_allowed", trace_id)
        log(f"ignored a button from user {body.get('user_id')}")
        return None
    fn, *args = spec.call(bridge, Tap(action, body, mid, sent, trace_id))
    if spec.via == "control":
        target, args = bridge.control, (body, action, fn, *args)
    elif spec.via == "answer":
        target, args = bridge.answer, (body["chat_id"], spec.name, fn, *args)
    else:
        target = fn
    if spec.delete != FIRST:
        target, args = then_delete(spec.name or action, target, args, lambda: bridge.delete(receipt),
                                   keep_on_error=spec.delete == CONFIRMED), ()
    if not spec.thread:
        return target(*args)
    threading.Thread(target=target, **({"args": tuple(args)} if args else {}), daemon=True).start()
    return None


def then_delete(name, command, args, delete, *, keep_on_error=False):
    """command(*args), then delete the queue message: a tap kept queued until its command has run."""
    def run():
        result = command(*args)
        if not keep_on_error or (result and result[0] in ("ok", "refused")):
            delete()
        return result

    run.__name__ = run.__qualname__ = name  # the thread's target is named after the action ("decide")
    return run
