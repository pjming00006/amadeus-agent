"""Wake bot: start/stop/inspect the agent host from a phone, and chat with it.

Three entry points on one Lambda Function URL:
  POST /telegram   Telegram webhook: telegram_bot.py (the Telegram adapter: the Bot API client, the webhook
                   secret header, update parsing, ALLOWED_UPDATES; none of that is here). The user is checked
                   against an allowlist of Telegram user IDs. Every slash command is in the
                   COMMANDS table (answered here, or queued for the chat bridge on
                   the host, host/lib/chat/telegram_bridge.py); unknown ones are answered
                   here. Plain text is queued for the bridge, waking the host if
                   it's stopped. So are photos and documents: only their
                   Telegram file_id and metadata, never the bytes; the bridge
                   downloads them. telegram_inbound.py turns an update into a
                   neutral event (inbound.py), inbound_rules.py decides. /deploy and its 🚀 buttons are handled in deploy.py,
                   /bill (Cost Explorer) in bill.py.
  GET  /shortcut   For an iOS Shortcut / Siri. ?action=wake|status|sleep, with the
                   X-Wake-Token header.
  POST /github     GitHub webhook of an allowlisted repo (github_webhook.py): signed with its own
                   Lambda-only secret; a push to main or an agent PR's change queues one coalesced
                   "pr_rescan" for the bridge (never wakes the host).

Inline buttons: the adapter parses a tap once (telegram_cards.parse) and hands the neutral cards.Tap to handle_tap,
which routes it by its kind (CALLBACKS) and records the activity:
"task:..." -> tasks.handle_callback (Confirm/Cancel; Cancel on a follow-up; Confirm/Cancel on a move card,
task:mv2 / task:mvno2, or task:mv / task:mvno on older cards);
"chat:...", "joblease:...", "jobdecision:...", "gcard:...", "todo:..." -> bridge_taps.py (the bridge's own buttons:
usage-limit fallback, reply-switch "stay", idle "New conversation", a failed dev job's Retry, PR sync, job leases
and decisions, the group card and to-dos);
"email:..." -> email_approval.handle_callback (Send/Discard for an email off the allowlist);
"sendas:..." -> email_approval.handle_sendas_callback (/sendas Bot/Me);
"drive:..." -> email_approval.handle_drive_callback (Share/Discard for a Google Drive share, ra-drive);
"app:..." -> email_approval.handle_app_callback (Approve/Discard for an app's new commit or apply step, ra-app);
"calendar:..." -> email_approval.handle_calendar_callback (Approve/Discard for a Google Calendar change, ra-calendar).
"homeline:..." -> email_approval.handle_homeline_callback (Approve/Discard for a page via the home line, ra-homeline).
"routes:..." -> email_approval.handle_routes_callback (Approve/Discard for an agent's job routing proposal, ra-routes).
"repo:..." -> repo_create.handle_callback (Create/Discard for a new private GitHub repo, ra-repo).

Emoji reactions (message_reaction): the owner's (ALLOWED_USER_IDS), in their private chat with the bot or in a
group/supergroup, are queued for the bridge (lib/chat/chat_reactions.py: context for the next turn of that
message's conversation) without waking the host or answering. Groups are allowed like messages are: by the user
(the bridge keeps only chats it knows). Telegram sends group reactions only when the bot is an administrator
there. Anyone else's, anonymous ones and channels' are dropped. Not in the activity log: a reaction changes nothing.

A group that became a supergroup (Telegram's service message with migrate_to_chat_id / migrate_from_chat_id, from
anyone): tasks.chat_migrated moves its tasks to the new id once Telegram confirms it for the old id (activity log).
Owner decisions (task/followup/repo/deploy/job events) are also pushed to the bridge by activity.push().

Direct invocations (no URL):
  {"scheduled_task": ...}   EventBridge Scheduler firing a task (tasks.py): only its id is used, the
                            task itself is read from the stored schedule (tasks.fired)
  {"task_request": ...}     the host's agent-tasks tool (create/followup/list/cancel/chats/move), and the bridge's
                            chat_gone report (a task's chat is gone or migrated: tasks.chat_gone_request)
  {"follow_up_chat_id": n}  async: report when the host is up
  {"ensure_running": true, "wake_trace_id": ..., "origin_trace_id": ...}  async: start the host once it has
                            finished stopping
  {"webhook_check": true}   async: make the webhook's allowed_updates match telegram_bot.ALLOWED_UPDATES (and
                            eventbridge_schedules.migrate_one_time: older one-time tasks kept until they fire)
  {"email_proposal": ...}   host's ra-email: show a draft for approval (email_approval.py)
  {"email_notice": ...}     host's ra-email: the outcome of an approved email
  {"drive_proposal": ...}   host's ra-drive: show a share request for approval (email_approval.py)
  {"drive_notice": ...}     host's ra-drive: the outcome of an approved share
  {"app_proposal": ...}     host's ra-app: show a new commit / apply step for approval (email_approval.py)
  {"app_notice": ...}       host's ra-app: the outcome of an approved request
  {"calendar_proposal": ...} host's ra-calendar: show an event change for approval (email_approval.py)
  {"calendar_notice": ...}  host's ra-calendar: the outcome of an approved change
  {"homeline_proposal": ...} host's ra-homeline: show an over-budget home-line page open for approval
  {"routes_proposal": ...}  host's ra-routes: show an agent's job routing proposal for approval
  {"repo_proposal": ...}    host's ra-repo: show a new-repo request for approval (repo_create.py)
  {"repo_discard": ...}     host's ra-repo: drop a waiting new-repo request
  {"gpu_request": ...}      host's ra-gpu: status/start/stop of the GPU model box, root-signed (gpu.py)
The host role may invoke this function, so nothing in a direct invocation is trusted as the owner.

Activity log (activity.py): every button tap (CALLBACKS) and every command that changes something (/wake,
/sleep, /deploy, /sendas, /homeline, /laptop, /routes, /idle, /cancel, /at, /every; the Shortcut's wake/sleep too; the bridge's /new,
/stopjob, /here, /chats <n>, /devchat here|off, /overview on|off and /agent once queued:
inbound_rules.forward_command) records one event in the activity bucket,
which the host can read but not write. One way to write: activity.record(..., who(user_id), ...).
The host's repo_discard (the agent dropping its own request) is recorded too (repo_create.handle_discard).

Secrets live in SSM SecureString parameters under SECRETS_PREFIX, created by
`make telegram-setup` / `make wake-shortcut`, never by Terraform.
"""

import json
import os
import time
from datetime import datetime, timezone

import boto3

import activity
import cards
import chats
from activity_event import valid_trace_id
from commands import HELP
from owner_decision import same
from tgfmt import notice

INSTANCE_ID = os.environ["INSTANCE_ID"]
SECRETS_PREFIX = os.environ["SECRETS_PREFIX"].rstrip("/")


def allowed_user_ids(environ=None):
    """ALLOWED_USER_IDS as a list of strings, in the configured order (the first is the owner)."""
    return [s.strip() for s in (os.environ if environ is None else environ).get("ALLOWED_USER_IDS", "").split(",")
            if s.strip()]


ALLOWED_USER_IDS = set(allowed_user_ids())
OPEN_URL = os.environ.get("OPEN_URL", "https://claude.ai/code")
HOST_LABEL = os.environ.get("HOST_LABEL", "agent host")
IDLE_STOP_MINUTES = int(os.environ.get("IDLE_STOP_MINUTES", "0") or 0)
CHAT_QUEUE_URL = os.environ.get("CHAT_QUEUE_URL", "")

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
lam = boto3.client("lambda")
sqs = boto3.client("sqs")

_secrets = {}
_secret_read_at = {}  # name -> monotonic time of the SSM read behind _secrets[name]
_secret_rechecked = {}  # name -> monotonic time of the last re-read after a mismatch
SECRET_TTL = 300  # a warm environment reads a secret again after 5 min: a rotated-out one stops working
SECRET_RECHECK_SECONDS = 30  # at most one mismatch re-read per secret per 30 s: a flood can't drive SSM calls
FUNCTION_ARN = ""  # set per invocation; scheduled tasks target this function


def ssm_value(name, decrypt=True):
    """An SSM parameter's value (SecureString decrypted), or None when it doesn't exist. Shared by
    secret() and deploy.py / email_approval.py (GitHub token, last deployed SHA, approval key)."""
    kw = {"WithDecryption": True} if decrypt else {}
    try:
        return ssm.get_parameter(Name=name, **kw)["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return None


def _clock():
    return time.monotonic()


def secret(name):
    """SSM SecureString value under SECRETS_PREFIX, cached for SECRET_TTL seconds per execution environment."""
    now = _clock()
    if name not in _secrets or now - _secret_read_at.setdefault(name, now) >= SECRET_TTL:
        _secrets[name] = ssm_value(f"{SECRETS_PREFIX}/{name}")
        _secret_read_at[name] = now
    return _secrets[name]


def recheck_secret(name):
    """After a mismatch: secret(name) read again from SSM (a rotation?), or None when it was re-read in the
    last SECRET_RECHECK_SECONDS. Rate-limited, so a flood of bad requests costs at most one SSM call per window."""
    now = _clock()
    last = _secret_rechecked.get(name)
    if last is not None and now - last < SECRET_RECHECK_SECONDS:
        return None
    _secret_rechecked[name] = now
    _secrets.pop(name, None)
    return secret(name)


def matches_secret(value, name):
    """value equals secret(name). On a mismatch the secret is read once more (recheck_secret, rate-limited),
    so a rotated secret (make telegram-setup, make wake-shortcut FLAGS=--rotate) works at once; a rotated-out
    one stops working within SECRET_TTL."""
    if not value:
        return False
    if same(value, secret(name)):
        return True
    return same(value, recheck_secret(name))


# --- Host actions ----------------------------------------------------------

def instance():
    r = ec2.describe_instances(InstanceIds=[INSTANCE_ID])
    return r["Reservations"][0]["Instances"][0]


def ago(dt):
    mins = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    return f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m"


def do_status():
    i = instance()
    state = i["State"]["Name"]
    if state == "running":
        return notice("🟢 Host running", ("Host", HOST_LABEL), ("Up", ago(i["LaunchTime"])),
                      ("Idle stop", f"after {IDLE_STOP_MINUTES} min without activity (deploy default; /host shows "
                                    "the current setting)" if IDLE_STOP_MINUTES else None),
                      ("Open", OPEN_URL))
    return notice(f"{STATE_EMOJI.get(state, '⚪')} Host {state}", ("Host", HOST_LABEL))


def do_wake(via="telegram"):
    """Returns (reply, started). started=True means a follow-up should report readiness."""
    state = instance()["State"]["Name"]
    outcome = "started" if state == "stopped" else "noop" if state in ("running", "pending") else "refused"
    activity.record("power", "wake", outcome, subject=f"host was {state}", details={"via": via})
    if state in ("running", "pending"):
        return do_status(), False
    if state == "stopping":
        return notice("⏳ Host still stopping", ("Host", HOST_LABEL), "Try again in a minute."), False
    if state != "stopped":
        return notice("❌ Can't start the host", ("Host", HOST_LABEL), ("State", state)), False
    ec2.start_instances(InstanceIds=[INSTANCE_ID])
    return notice("🚀 Starting host", ("Host", HOST_LABEL),
                  "It takes about a minute; I'll message you when it's up."), True


def do_sleep(via="telegram"):
    state = instance()["State"]["Name"]
    activity.record("power", "sleep", "noop" if state in ("stopped", "stopping") else "started",
                    subject=f"host was {state}", details={"via": via})
    if state in ("stopped", "stopping"):
        return notice(f"💤 Host already {state}", ("Host", HOST_LABEL))
    ec2.stop_instances(InstanceIds=[INSTANCE_ID])
    return notice("💤 Stopping host", ("Host", HOST_LABEL), "Open sessions end; your login and workspaces are kept.")


# --- commands, taps and the bridge (platform-neutral; Telegram itself is telegram_bot.py) ----------------

UNKNOWN = notice("❓ Unknown command", "Send /help for the list.")
STATE_EMOJI = {"stopped": "💤", "stopping": "💤", "pending": "⏳", "running": "🟢"}


def who(user_id):
    """The activity actor of a tap or command: "owner" for an allowlisted Telegram user, else "system" (someone
    else's tap, refused)."""
    return "owner" if str(user_id) in ALLOWED_USER_IDS else "system"


def bridge_message(chat_id, user_id, text, message_id=None, date=None, /, **extra):
    """An SQS body for the bridge: a chat, the user, a text and the message it is about (none for a signed command).
    A button's is telegram_bot.chat_body, a chat message's inbound_rules.body."""
    return {"chat_id": chat_id, "user_id": user_id, "text": text, "message_id": message_id, "date": date, **extra}


def send_to_bridge(body):
    """Put body on the chat queue (nothing else: queue_for_bridge also wakes the host)."""
    sqs.send_message(QueueUrl=CHAT_QUEUE_URL, MessageBody=json.dumps(body))


def callback_handler(module, name):
    """A CALLBACKS entry, imported on first use: the handler `name` in `module` gets the neutral tap (cards.py),
    for an owner card's buttons and the bridge's own (bridge_taps.py) alike."""
    def run(tap):
        return getattr(__import__(module), name)(tap)
    return run


# Every button kind ("<kind>:..." action data), its handler and its activity source. Anything else goes
# to tasks.handle_callback (it refuses what isn't "task:"). tests/test_activity.py taps each kind and checks
# it records its own activity events.
CALLBACKS = {
    "chat": (callback_handler("bridge_taps", "handle_chat_callback"), "chat"),
    "joblease": (callback_handler("bridge_taps", "handle_job_release_callback"), "job"),
    "jobdecision": (callback_handler("bridge_taps", "handle_job_decision_callback"), "job"),
    "gcard": (callback_handler("bridge_taps", "handle_group_card_callback"), "chat"),
    "todo": (callback_handler("bridge_taps", "handle_todo_callback"), "chat"),
    "deploy": (callback_handler("deploy", "handle_callback"), "deploy"),
    "email": (callback_handler("email_approval", "handle_callback"), "email"),
    "peer": (callback_handler("email_approval", "handle_peer_callback"), "peer"),
    "sendas": (callback_handler("email_approval", "handle_sendas_callback"), "sendas"),
    "drive": (callback_handler("email_approval", "handle_drive_callback"), "drive"),
    "app": (callback_handler("email_approval", "handle_app_callback"), "app"),
    "calendar": (callback_handler("email_approval", "handle_calendar_callback"), "calendar"),
    "homeline": (callback_handler("email_approval", "handle_homeline_callback"), "homeline"),
    "settings": (callback_handler("telegram_settings", "handle_callback"), "settings"),
    "routes": (callback_handler("email_approval", "handle_routes_callback"), "routes"),
    "repo": (callback_handler("repo_create", "handle_callback"), "repo"),
    "task": (callback_handler("tasks", "handle_callback"), "task"),
}
# Outcomes of a finished tap: one in a group is something the owner did there (observe_group).
FINISHED = ("done", "started", "approved", "confirmed", "cancelled", "discarded", "noop", "sent")


def handle_tap(tap):
    """Route a button tap (a cards.Tap from a chat adapter: telegram_bot.py) by its kind; a handler that recorded no
    activity gets a plain "tap" event. The owner's finished tap in a group is observed (observe_group)."""
    run, source = CALLBACKS.get(tap.kind, CALLBACKS["task"])
    activity.begin()
    try:
        result = run(tap)
        if tap.kind not in ("gcard", "todo") and any(
                e["action"] != "cancel_intent" and e["outcome"] in FINISHED for e in activity.RECORDED):
            observe_group(tap, int(time.time()))
        return result
    finally:
        if not activity.RECORDED:
            record_plain_tap(source, tap.kind, tap.actor)


def record_plain_tap(source, kind, actor):
    activity.record(source, "tap", "noop", actor=who(actor),
                    subject="button tap (no detail recorded)", details={"prefix": kind[:32]})


def unreadable_tap(kind, actor):
    """A tap whose adapter couldn't build the cards.Tap (it raises next): the plain "tap" event handle_tap would have
    recorded, under the source its kind routes to."""
    _, source = CALLBACKS.get(kind, CALLBACKS["task"])
    activity.begin()
    record_plain_tap(source, kind, actor)


def queue_group_event(kind, body, **details):
    """Activity and queue handoff share a trace ID. Lifecycle events never wake the host."""
    from email_approval import is_owner
    trace = activity.new_trace_id()
    actor = "owner" if is_owner(body.get("user_id")) else "system"
    body.update(group_card_event=kind, trace_id=trace)
    try:
        send_to_bridge(body)
    except Exception as e:  # noqa: BLE001 (a verified lifecycle update can be retried by Telegram)
        activity.record("chat", f"group_card_{kind}", "failed", actor=actor,
                        details={"trace_id": trace, "reason": type(e).__name__, **details})
        return False
    activity.record("chat", f"group_card_{kind}", "started", actor=actor,
                    details={"trace_id": trace, **details})
    return True


def queue_observation(body):
    """The owner did something in a group that the Lambda finished itself: tell the bridge, without waking."""
    try:
        send_to_bridge({"group_card_event": "observe", **body})
    except Exception as e:  # noqa: BLE001 (an optional refresh must not break an existing route)
        print(f"group card: interaction not queued ({type(e).__name__})")


def observe_group(tap, date):
    """queue_observation for a button tap on a card in a group, not posted as a chat (a command's is
    inbound_rules.observe)."""
    from email_approval import is_owner
    if CHAT_QUEUE_URL and tap.place == cards.GROUP and not tap.posted_as_chat and is_owner(tap.actor):
        queue_observation({"chat_id": cards.bridge_chat(tap), "user_id": tap.actor, "date": date, "update_id": None})


def command_name(text):
    """'/Usage@my_bot now' -> 'usage'."""
    return text.split()[0].split("@")[0].lstrip("/").lower()


def cmd_wake(text, chat_id, user_id):
    reply, started = do_wake()
    if started:
        invoke_self({"follow_up_chat_id": chat_id})
    return cards.answer(chat_id, reply)


def cmd_sleep(text, chat_id, user_id):
    return cards.answer(chat_id, do_sleep())


def cmd_task(text, chat_id, user_id):
    import tasks
    reply = tasks.handle_command(command_name(text), text, chat_id, user_id)
    return cards.answer_long(chat_id, reply) if reply is not None else http(200, "ok")


def cmd_deploy(text, chat_id, user_id):
    import deploy
    return deploy.do_deploy(text, chat_id)


def cmd_bill(text, chat_id, user_id):
    import bill
    return cards.answer(chat_id, bill.report())


def cmd_peer(text, chat_id, user_id, date, update_id):
    import email_approval
    return email_approval.cmd_peer(text, chat_id, user_id, date, update_id)


def cmd_sendas(text, chat_id, user_id):
    import email_approval
    return email_approval.cmd_sendas(text, chat_id, user_id)


def cmd_homeline(text, chat_id, user_id):
    import homeline
    return homeline.cmd_homeline(text, chat_id, user_id)


def cmd_laptop(text, chat_id, user_id):
    import homeline
    return homeline.cmd_laptop(text, chat_id, user_id)


def cmd_idle(text, chat_id, user_id):
    import idle
    return idle.cmd_idle(text, chat_id, user_id)


def cmd_profiles(text, chat_id, user_id):
    import routes
    return routes.cmd_profiles(text, chat_id, user_id)


def cmd_settings(text, chat_id, user_id, date, update_id, headers):
    import telegram_settings
    return telegram_settings.command(text, chat_id, user_id, date, update_id, headers)


def cmd_routes(text, chat_id, user_id):
    import routes
    return routes.cmd_routes(text, chat_id, user_id)


def cmd_reply(fn):
    return lambda text, chat_id, user_id: cards.answer(chat_id, fn())


# Every slash command, in one place, and where it runs:
#   LAMBDA        answered here (EC2, Scheduler, Cost Explorer, /deploy): works while the host is down or broken
#   BRIDGE        queued for the host's chat bridge, which answers it as soon as it arrives, even
#                 while an agent turn runs; wakes a stopped host
#   BRIDGE_IF_UP  same, but only while the host runs; otherwise answered here: nothing queued, no wake
# Anything else starting with "/" gets UNKNOWN right here. Plain text is chat: queued for the
# bridge, which runs it in order (one agent turn at a time). The bridge's own table is COMMANDS
# in host/lib/chat/bridge_controls.py; the menu and /help text are in commands.py.
# tests/test_commands.py checks that all four agree.
LAMBDA, BRIDGE, BRIDGE_IF_UP = "lambda", "bridge", "bridge-if-up"
COMMANDS = {
    **dict.fromkeys(("wake", "up", "on"), (LAMBDA, cmd_wake)),
    **dict.fromkeys(("status", "state"), (LAMBDA, cmd_reply(lambda: do_status()))),
    **dict.fromkeys(("sleep", "stop", "off"), (LAMBDA, cmd_sleep)),
    **dict.fromkeys(("help", "start"), (LAMBDA, cmd_reply(lambda: HELP))),
    "deploy": (LAMBDA, cmd_deploy),
    "bill": (LAMBDA, cmd_bill),
    "sendas": (LAMBDA, cmd_sendas),
    "peer": (LAMBDA, cmd_peer),
    "homeline": (LAMBDA, cmd_homeline),
    "laptop": (LAMBDA, cmd_laptop),
    "routes": (LAMBDA, cmd_routes),
    "settings": (LAMBDA, cmd_settings),
    "idle": (LAMBDA, cmd_idle),
    "profiles": (LAMBDA, cmd_profiles),
    **dict.fromkeys(("tasks", "cancel", "at", "every"), (LAMBDA, cmd_task)),
    **dict.fromkeys(("new", "agent", "jobs", "job", "stopjob", "here", "where", "chats", "devchat", "mailchat", "overview"),
                    (BRIDGE, None)),
    **dict.fromkeys(("host", "usage"), (BRIDGE_IF_UP, None)),
}


def queue_for_bridge(body):
    """Sends body to the chat queue and makes sure the host will run. Returns a note for
    the user when the host isn't running yet, else None."""
    send_to_bridge(body)
    return wake_for_bridge(body.get("trace_id"))


def queue_approval(body, source, request_id, **links):
    """Record SQS acceptance before attempting to wake the host."""
    details = dict(links, trace_id=body["trace_id"])
    try:
        send_to_bridge(body)
    except Exception:
        activity.record(source, "dispatch", "failed", request_id, "system",
                        details=dict(details, reason="queue_failed"))
        raise
    activity.record(source, "dispatch", "done", request_id, "system", details=details)
    try:
        return wake_for_bridge(body["trace_id"])
    except Exception:
        activity.record(source, "wake", "failed", request_id, "system",
                        details=dict(details, reason="wake_failed"))
        raise


def notify_approval(source, request_id, trace_id, reason, send, **links):
    """A Telegram notification cannot change an approval's delivery or execution outcome."""
    try:
        if (send() or {}).get("ok"):
            return
    except Exception as e:  # noqa: BLE001
        print(f"approval notification failed: {type(e).__name__}")
    activity.record(source, "notify", "failed", request_id, "system",
                    details=dict(links, trace_id=trace_id, reason=reason))


def queued_wake_event(trace_id, via, outcome, reason=None, action="wake", origin_trace_id=None):
    """The wake keeps its own trace id; origin_trace_id ties it to the message or task that caused it."""
    details = {"trace_id": trace_id, "via": via, "reason": reason}
    if valid_trace_id(origin_trace_id):
        details["origin_trace_id"] = origin_trace_id
    activity.record("power", action, outcome, trace_id, "system", details=details)


def queued_host_state(trace_id, via, origin=None):
    try:
        return instance()["State"]["Name"]
    except Exception:
        queued_wake_event(trace_id, via, "failed", "describe_failed", origin_trace_id=origin)
        raise


def start_queued_host(trace_id, via, origin=None):
    try:
        ec2.start_instances(InstanceIds=[INSTANCE_ID])
    except Exception:
        queued_wake_event(trace_id, via, "failed", "start_failed", origin_trace_id=origin)
        raise
    queued_wake_event(trace_id, via, "started", origin_trace_id=origin)


def wake_for_bridge(origin=None):
    """Make sure the host runs after queueing. Return a note if it isn't running yet.

    origin: the queued body's trace id, recorded as origin_trace_id on the wake's events."""
    trace_id, via = activity.new_trace_id(), "queue"
    origin = valid_trace_id(origin)
    state = queued_host_state(trace_id, via, origin)
    if state == "running":
        return None
    if state == "stopped":
        start_queued_host(trace_id, via, origin)
        return notice("⏳ Waking the host", ("Host", HOST_LABEL), "I'll answer in a minute or two.")
    if state == "pending":
        return notice("⏳ Host starting", ("Host", HOST_LABEL), "I'll answer shortly.")
    if state == "stopping":
        try:
            invoke_self({"ensure_running": True, "wake_trace_id": trace_id,
                         **({"origin_trace_id": origin} if origin else {})})
        except Exception:
            queued_wake_event(trace_id, via, "failed", "invoke_failed", action="wake_wait", origin_trace_id=origin)
            raise
        queued_wake_event(trace_id, via, "started", action="wake_wait", origin_trace_id=origin)
        return notice("⏳ Host shutting down", ("Host", HOST_LABEL),
                      "I'll start it again right after and answer in a few minutes.")
    queued_wake_event(trace_id, via, "refused", "state_unstartable", origin_trace_id=origin)
    return notice(f"⚪ Host {state}", ("Host", HOST_LABEL), "Your message is queued.")


def invoke_self(payload):
    lam.invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"], InvocationType="Event",
               Payload=json.dumps(payload).encode())


def wait_for_host_stop(trace_id, via, origin, max_attempts=48):
    try:
        ec2.get_waiter("instance_stopped").wait(InstanceIds=[INSTANCE_ID],
                                               WaiterConfig={"Delay": 5, "MaxAttempts": max_attempts})
    except Exception:
        queued_wake_event(trace_id, via, "failed", "wait_failed", origin_trace_id=origin)
        raise


def ensure_running(trace_id=None, via="schedule", origin=None, *, wait_for_shutdown=True):
    """Start the host, waiting out a shutdown in progress first (async path, up to ~4 min).

    Return False if the caller will wait outside its lock.
    origin: the trace id of the task or message that needs the host (origin_trace_id on the wake's events)."""
    waiting = valid_trace_id(trace_id)
    trace_id = waiting or activity.new_trace_id()
    origin = valid_trace_id(origin)
    state = queued_host_state(trace_id, via, origin)
    if state == "stopping":
        if not wait_for_shutdown:
            return False
        wait_for_host_stop(trace_id, via, origin)
        state = queued_host_state(trace_id, via, origin)
    if state == "stopped":
        start_queued_host(trace_id, via, origin)
    elif state not in ("running", "pending"):
        queued_wake_event(trace_id, via, "refused", "state_unstartable", origin_trace_id=origin)
    elif waiting:
        queued_wake_event(trace_id, via, "noop", "already_starting_or_running", origin_trace_id=origin)
    return True


CHECKIN_LOCK_WAIT_SECONDS = 45  # two lock waits plus the shutdown wait fit the 300s Lambda timeout


def dispatch_checkin(event_task, firing_key, scheduled_time):
    """Authenticate before waiting, then verify again while serializing cancellation and dispatch."""
    import settings_runtime
    import tasks

    def occurrence():
        return tasks.fired(event_task, firing_key=firing_key, scheduled_time=scheduled_time)

    found, reason = occurrence()
    if found is None:
        queue_scheduled(event_task, found, reason)
        return
    # A shutdown wait can take minutes. Release admission while waiting, then reread the occurrence.
    for waited in (False, True):
        with settings_runtime.admission(wait_seconds=CHECKIN_LOCK_WAIT_SECONDS, poll_seconds=1):
            found, reason = occurrence()
            queued, trace_id = queue_scheduled(event_task, found, reason)
            if not queued:
                return
            schedule, task, _ = found
            task = tasks.finish_checkin_dispatch(schedule, task, trace_id)
            wake_trace_id = activity.new_trace_id()
            if ensure_running(wake_trace_id, origin=trace_id, wait_for_shutdown=False):
                tasks.finish_checkin_dispatch(schedule, task, trace_id, wake_handled=True)
                return
        if not waited:
            wait_for_host_stop(wake_trace_id, "schedule", trace_id, max_attempts=32)
    raise RuntimeError("Host is still stopping after the check-in wake wait")


def handle_scheduled(event_task, *, firing_key=None, scheduled_time=None):
    """EventBridge Scheduler fired a task: queue its prompt, then make sure the host runs.

    The host's role may invoke this function too. Use the stored task and authenticate Scheduler's
    occurrence time before using it (tasks.fired). Refusals are recorded with an id and reason code."""
    import eventbridge_schedules
    import tasks

    task_id = event_task.get("id") if isinstance(event_task, dict) else None
    if tasks.is_checkin_id(task_id):
        dispatch_checkin(event_task, firing_key, scheduled_time)
    else:
        found, reason = tasks.fired(event_task, firing_key=firing_key, scheduled_time=scheduled_time)
        queued, trace_id = queue_scheduled(event_task, found, reason)
        if queued:
            if trace_id:
                ensure_running(origin=trace_id)
            else:
                ensure_running()
    eventbridge_schedules.migrate_one_time()


def retry_checkin(event, error):
    """Resubmit contention long enough to outlast an abandoned lease, and retry other errors twice."""
    import settings_runtime
    import tasks

    task = event["scheduled_task"]
    task_id = task.get("id") if isinstance(task, dict) else None
    busy = isinstance(error, settings_runtime.AdmissionBusy)
    retry_key = "checkin_lock_retry" if busy else "checkin_retry"
    attempt = event.get(retry_key, 0)
    limit = settings_runtime.ADMISSION_LEASE_SECONDS // CHECKIN_LOCK_WAIT_SECONDS if busy else 2
    firing_key, scheduled_time = event.get("firing_key"), event.get("scheduled_time")
    if (not tasks.is_checkin_id(task_id) or not firing_key or not scheduled_time
            or type(attempt) is not int or not 0 <= attempt < limit):
        return
    details = {"kind": tasks.CHECKIN, "trace_id": activity.new_trace_id(), "attempt": attempt + 1,
               "cause": "admission_busy" if busy else "dispatch_failed"}
    payload = {"scheduled_task": {"id": task_id}, "firing_key": firing_key, "scheduled_time": scheduled_time,
               "checkin_retry": event.get("checkin_retry", 0), "checkin_lock_retry": event.get("checkin_lock_retry", 0)}
    payload[retry_key] = attempt + 1
    try:
        invoke_self(payload)
    except Exception:
        activity.record("task", "fire", "failed", task_id, "system", details=dict(details, reason="retry_invoke_failed"))
        raise
    activity.record("task", "fire", "done", task_id, "system", details=dict(details, reason="retry_queued"))


def queue_scheduled(event_task, found, reason):
    """Queue the stored occurrence, or return its trace for a wake retry."""
    import tasks

    if found is None:
        print(f"refused scheduled task: {reason}")
        tasks.refused_fire(event_task, reason)
        return False, None
    s, task, occurrence = found
    trace_id = task.get("dispatch_trace_id") or activity.new_trace_id()
    kind = "followup" if task.get("kind") == "followup" else "task"
    checkin = task.get("kind") == tasks.CHECKIN
    origin_trace_id = task.get("origin_trace_id")
    details = {"trace_id": trace_id, "origin_trace_id": origin_trace_id}
    if checkin:
        details["kind"] = tasks.CHECKIN
        if task.get("wake_handled"):
            activity.record(kind, "fire", "done", task["id"], "system", details=dict(details, reason="already_woken"))
            return False, None
        if task.get("fired"):
            return True, trace_id  # retry the wake after a successful enqueue
    if tasks.is_todo(task):
        # A to-do runs no agent: the host's bridge sends its card and keeps the occurrence (lib/chat/todos.py).
        details["kind"] = "todo"
        try:
            send_to_bridge(tasks.todo_body(s, task, trace_id, occurrence))
        except Exception:
            activity.record(kind, "fire", "failed", task["id"], "system", details=dict(details, reason="dispatch_failed"))
            raise
        activity.record(kind, "fire", "started", task["id"], "system", details=details)
        print(f"queued to-do {task['id']}")
        tasks.after_fire(s, task)
        return True, None
    stored_settings = kind == "task" and not checkin
    try:
        if checkin:
            task = tasks.claim_checkin(s, task, trace_id)
        state, _ = tasks.task_settings.read(s, task) if stored_settings else ({}, None)
        preferences = tasks.task_settings.effective(s, task, state) if stored_settings else {}
        send_to_bridge({
            "chat_id": task["chat_id"], "platform": chats.from_stored(task).platform, "user_id": task.get("user_id"),
            "text": task["prompt"], "trace_id": trace_id,
            "task": {"id": task["id"], **tasks.task_settings.routing(task, state),
                     **({"occurrence_id": trace_id} if checkin else {}),
                     **({"chat_title": task["chat_title"]} if task.get("chat_title") else {}),
                     **({"preferences": preferences} if preferences else {}),
                     "summary": task.get("summary"), "kind": task.get("kind") or "task",
                     **({"origin_trace_id": origin_trace_id} if origin_trace_id else {})},
        })
    except Exception:
        activity.record(kind, "fire", "failed", task["id"], "system", details=dict(details, reason="dispatch_failed"))
        raise
    activity.record(kind, "fire", "started", task["id"], "system", details=details)
    print(f"queued task {task['id']}")
    if not checkin:
        tasks.after_fire(s, task)
    return True, trace_id


def follow_up(chat_id):
    """Async: wait for the instance to run, then tell the user where to go."""
    try:
        ec2.get_waiter("instance_running").wait(
            InstanceIds=[INSTANCE_ID], WaiterConfig={"Delay": 5, "MaxAttempts": 36})
    except Exception as e:  # noqa: BLE001
        cards.send(cards.Card(chat_id, notice("❌ Host didn't start", ("Host", HOST_LABEL), ("Reason", e), "Try /status."),
                              style=cards.TITLED))
        return
    # The agent service needs a little longer to boot and reconnect.
    time.sleep(40)
    cards.send(cards.Card(chat_id, notice("🟢 Host is up", ("Host", HOST_LABEL), ("Open", OPEN_URL),
                                          "Remote Control should be connected now."), style=cards.TITLED))


# --- Shortcut --------------------------------------------------------------

def handle_shortcut(event, headers):
    if not matches_secret(headers.get("x-wake-token"), "wake-token"):
        return http(401, "unauthorized")
    action = ((event.get("queryStringParameters") or {}).get("action") or "status").lower()
    if action == "wake":
        reply, _ = do_wake("shortcut")
    elif action == "sleep":
        reply = do_sleep("shortcut")
    elif action == "status":
        reply = do_status()
    else:
        return http(400, "action must be wake, status or sleep")
    return http(200, reply)


# --- Plumbing --------------------------------------------------------------

def http(status, body, content_type="text/plain; charset=utf-8"):
    return {"statusCode": status, "headers": {"Content-Type": content_type}, "body": body}


def body_of(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        body = base64.b64decode(body).decode()
    return body


def handler(event, context):
    import settings_runtime

    snapshot = settings_runtime.begin()
    try:
        return dispatch(event, context)
    finally:
        settings_runtime.end(snapshot)


def dispatch(event, context):
    global FUNCTION_ARN
    FUNCTION_ARN = context.invoked_function_arn.split(":function:")[0] + ":function:" + \
        context.function_name if context else FUNCTION_ARN
    if "follow_up_chat_id" in event:
        follow_up(event["follow_up_chat_id"])
        return None
    if "ensure_running" in event:
        ensure_running(event.get("wake_trace_id"), via="queue", origin=event.get("origin_trace_id"))
        return None
    if "webhook_check" in event:
        import telegram_bot
        telegram_bot.ensure_webhook()
        import eventbridge_schedules
        eventbridge_schedules.migrate_one_time()
        return None
    if "scheduled_task" in event:
        try:
            handle_scheduled(event["scheduled_task"], firing_key=event.get("firing_key"),
                             scheduled_time=event.get("scheduled_time"))
        except Exception as error:
            retry_checkin(event, error)
            raise
        return None
    if "task_request" in event:
        import tasks
        return tasks.handle_request(event["task_request"])
    if "email_proposal" in event:
        import email_approval
        return email_approval.handle_proposal(event["email_proposal"])
    if "email_notice" in event:
        import email_approval
        return email_approval.handle_notice(event["email_notice"])
    if "drive_proposal" in event:
        import email_approval
        return email_approval.handle_proposal(event["drive_proposal"], "drive")
    if "drive_notice" in event:
        import email_approval
        return email_approval.handle_notice(event["drive_notice"], "drive")
    if "app_proposal" in event:
        import email_approval
        return email_approval.handle_proposal(event["app_proposal"], "app")
    if "app_notice" in event:
        import email_approval
        return email_approval.handle_notice(event["app_notice"], "app")
    if "calendar_proposal" in event:
        import email_approval
        return email_approval.handle_proposal(event["calendar_proposal"], "calendar")
    if "calendar_notice" in event:
        import email_approval
        return email_approval.handle_notice(event["calendar_notice"], "calendar")
    if "homeline_proposal" in event:
        import email_approval
        return email_approval.handle_proposal(event["homeline_proposal"], "homeline")
    if "homeline_notice" in event:
        import email_approval
        return email_approval.handle_notice(event["homeline_notice"], "homeline")
    if "settings_commitment_count" in event:
        import settings_host
        return settings_host.report(event["settings_commitment_count"])
    if "settings_admission" in event:
        import settings_host
        return settings_host.admit(event["settings_admission"])
    if "settings_proposal" in event:
        import telegram_settings
        return telegram_settings.propose(event["settings_proposal"])
    if "routes_proposal" in event:
        import email_approval
        return email_approval.handle_proposal(event["routes_proposal"], "routes")
    if "repo_proposal" in event:
        import repo_create
        return repo_create.handle_proposal(event["repo_proposal"])
    if "repo_discard" in event:
        import repo_create
        return repo_create.handle_discard(event["repo_discard"])
    if "gpu_request" in event:
        import gpu
        return gpu.handle_request(event["gpu_request"])
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    path = event.get("rawPath", "/").rstrip("/")
    try:
        if path == "/telegram":
            import telegram_bot
            return telegram_bot.handle_telegram(event, headers)
        if path == "/shortcut":
            return handle_shortcut(event, headers)
        if path == "/github":
            import github_webhook
            return github_webhook.handle(event, headers)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e!r}")
        # 200 for Telegram so it doesn't retry the same update forever.
        return http(200 if path == "/telegram" else 500, "error")
    return http(404, "not found")
