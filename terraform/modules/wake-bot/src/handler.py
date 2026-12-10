"""Wake bot: start/stop/inspect the agent host from a phone, and chat with it.

Three entry points on one Lambda Function URL:
  POST /telegram   Telegram webhook. Checked with the webhook secret header and an
                   allowlist of Telegram user IDs. Every slash command is in the
                   COMMANDS table (answered here, or queued for the chat bridge on
                   the host, host/lib/chat/telegram_bridge.py); unknown ones are answered
                   here. Plain text is queued for the bridge, waking the host if
                   it's stopped. So are photos and documents (file_of): only their
                   Telegram file_id and metadata, never the bytes; the bridge
                   downloads them. /deploy and its 🚀 buttons are handled in deploy.py,
                   /bill (Cost Explorer) in bill.py.
  GET  /shortcut   For an iOS Shortcut / Siri. ?action=wake|status|sleep, with the
                   X-Wake-Token header.
  POST /github     GitHub webhook of an allowlisted repo (github_webhook.py): signed with its own
                   Lambda-only secret; a push to main or an agent PR's change queues one coalesced
                   "pr_rescan" for the bridge (never wakes the host).

Inline buttons (callback_query): owner cards' handlers get the neutral tap (cards.py; telegram_cards.parse), the
bridge's buttons ("chat", "joblease", "gcard", "todo") the callback query.
"task:..." -> tasks.handle_callback (Confirm/Cancel; Cancel on a follow-up; Confirm/Cancel on a move card,
task:mv2 / task:mvno2, or task:mv / task:mvno on older cards);
"chat:..." -> handle_chat_callback (usage-limit fallback, reply-switch "stay", idle "New conversation", a failed
dev job's Retry: the bridge's);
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
ALLOWED_UPDATES is the update list Telegram sends us; ensure_webhook() re-registers it once per cold start when
the webhook has an older list, so a new update type needs no manual `make telegram-setup`.

Direct invocations (no URL):
  {"scheduled_task": ...}   EventBridge Scheduler firing a task (tasks.py): only its id is used, the
                            task itself is read from the stored schedule (tasks.fired)
  {"task_request": ...}     the host's agent-tasks tool (create/followup/list/cancel/chats/move), and the bridge's
                            chat_gone report (a task's chat is gone or migrated: tasks.chat_gone_request)
  {"follow_up_chat_id": n}  async: report when the host is up
  {"ensure_running": true, "wake_trace_id": ..., "origin_trace_id": ...}  async: start the host once it has
                            finished stopping
  {"webhook_check": true}   async: make the webhook's allowed_updates match ALLOWED_UPDATES (and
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
/stopjob, /here, /chats <n>, /devchat here|off, /overview on|off and /agent once queued: forward_command) records one event in the activity bucket,
which the host can read but not write. One way to write: activity.record(..., who(user_id), ...).
The host's repo_discard (the agent dropping its own request) is recorded too (repo_create.handle_discard).

Secrets live in SSM SecureString parameters under SECRETS_PREFIX, created by
`make telegram-setup` / `make wake-shortcut`, never by Terraform.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import boto3

import activity
from activity_event import valid_trace_id
from commands import HELP
from owner_decision import same
from tgfmt import BUTTON, kept_bold, notice, split_messages, title_entities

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
# The update types Telegram sends to the webhook (scripts/wake-setup.sh registers the same list; a test checks).
ALLOWED_UPDATES = ["message", "callback_query", "message_reaction", "my_chat_member"]

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
lam = boto3.client("lambda")
sqs = boto3.client("sqs")

_secrets = {}
_secret_read_at = {}  # name -> monotonic time of the SSM read behind _secrets[name]
_secret_rechecked = {}  # name -> monotonic time of the last re-read after a mismatch
SECRET_TTL = 300  # a warm environment reads a secret again after 5 min: a rotated-out one stops working
SECRET_RECHECK_SECONDS = 30  # at most one mismatch re-read per secret per 30 s: a flood can't drive SSM calls
_webhook_checked = False  # ensure_webhook() asked for in this execution environment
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


# --- Telegram --------------------------------------------------------------

UNKNOWN = notice("❓ Unknown command", "Send /help for the list.")
STATE_EMOJI = {"stopped": "💤", "stopping": "💤", "pending": "⏳", "running": "🟢"}
TG_DOWNLOAD_LIMIT = 20 * 1024 * 1024  # Bot API getFile refuses bigger files


def telegram_api(method, **params):
    token = secret("telegram-bot-token")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


def telegram_answer(method, **params):
    """telegram_api, but a refusal (HTTP 4xx) comes back as Telegram's JSON answer ({"ok": false, "description",
    "parameters": {"migrate_to_chat_id"}}) instead of raising. None when Telegram couldn't be reached."""
    try:
        return telegram_api(method, **params)
    except urllib.error.HTTPError as e:
        try:
            answer = json.loads(e.read())
        except Exception:  # noqa: BLE001
            answer = None
        return answer if isinstance(answer, dict) else {"ok": False, "error_code": e.code,
                                                        "description": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        print(f"{method} failed: {e.__class__.__name__}")
        return None


def answer_callback(cq, text):
    """Acknowledge a button tap (Telegram shows `text` as a toast; it allows 200 characters)."""
    return telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text=text[:190])


def titled(text, extra):
    """The system-message title (first line) in bold (tgfmt), unless the text has its own markup
    (parse_mode / entities) or title=False."""
    if extra.pop("title", True) and "parse_mode" not in extra and "entities" not in extra:
        bold = title_entities(text)
        if bold:
            extra["entities"] = bold
    return extra


def telegram_send(chat_id, text, **extra):
    """sendMessage (no link previews, bold title) -> the Bot API's answer. extra: reply_markup, title=False, ..."""
    return telegram_api("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True,
                        **titled(text, extra))


def telegram_reply(chat_id, text, **extra):
    # Telegram accepts a Bot API call as the webhook's response body, so a
    # reply needs no extra request (and no bot token). extra: parse_mode, reply_markup, title=False.
    return webhook_call("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True,
                        **titled(text, extra))


def webhook_call(method, **params):
    """A Bot API call as the webhook's response body (no extra request, no bot token)."""
    return http(200, json.dumps({"method": method, **params}), "application/json")


def callback_parts(cq):
    """A button tap -> (user_id as str, the message it was under (dict), that message's chat id or None)."""
    msg = cq.get("message") or {}
    return str((cq.get("from") or {}).get("id", "")), msg, (msg.get("chat") or {}).get("id")


def who(user_id):
    """The activity actor of a tap or command: "owner" for an allowlisted Telegram user, else "system" (someone
    else's tap, refused)."""
    return "owner" if str(user_id) in ALLOWED_USER_IDS else "system"


def answer_ok(cq, text):
    """Acknowledge a tap with a toast and nothing else (the message and its buttons stay)."""
    answer_callback(cq, text)
    return http(200, "ok")


def append_result(chat_id, msg, result, **extra):
    """Edit the tapped message to its text plus "\n\n<result>" (its bold title kept); without
    reply_markup in extra that also removes its buttons, so they can't be tapped twice."""
    return webhook_call("editMessageText", chat_id=chat_id, message_id=msg.get("message_id"),
                        entities=kept_bold(msg), text=f"{msg.get('text', '')}\n\n{result}", **extra)


def chat_body(chat_id, user_id, msg, text, **extra):
    """An SQS body for the bridge about a Telegram message (or the message a button was under)."""
    if group_chat(msg.get("chat")) and not msg.get("sender_chat"):
        extra["group_interaction"] = True
    return {"chat_id": chat_id, "user_id": user_id, "text": text,
            "message_id": msg.get("message_id"), "date": msg.get("date"), **extra}


def send_to_bridge(body):
    """Put body on the chat queue (nothing else: queue_for_bridge also wakes the host)."""
    sqs.send_message(QueueUrl=CHAT_QUEUE_URL, MessageBody=json.dumps(body))


def callback_handler(module, name):
    """A CALLBACKS entry, imported on first use: a bridge button's handler here gets the callback query; an owner
    card's handler in `module` gets the neutral tap (telegram_cards.parse: cards.py)."""
    def run(cq, headers):
        if module is None:
            return globals()[name](cq)
        import telegram_cards
        return getattr(__import__(module), name)(telegram_cards.parse(cq, headers))
    return run


# Every button prefix ("<prefix>:..." callback data), its handler and its activity source. Anything else goes
# to tasks.handle_callback (it refuses what isn't "task:"). tests/test_activity.py taps each prefix and checks
# it records its own activity events.
CALLBACKS = {
    "chat": (callback_handler(None, "handle_chat_callback"), "chat"),
    "joblease": (callback_handler(None, "handle_job_release_callback"), "job"),
    "gcard": (callback_handler(None, "handle_group_card_callback"), "chat"),
    "todo": (callback_handler(None, "handle_todo_callback"), "chat"),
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


def handle_callback_query(cq, headers):
    """Route a button tap by its prefix; a handler that recorded no activity gets a plain "tap" event."""
    data = cq.get("data") or ""
    prefix = data.split(":", 1)[0]
    run, source = CALLBACKS.get(prefix, CALLBACKS["task"])
    activity.begin()
    try:
        result = run(cq, headers)
        if prefix not in ("gcard", "todo") and any(
                e["action"] != "cancel_intent"
                and e["outcome"] in ("done", "started", "approved", "confirmed", "cancelled", "discarded", "noop", "sent")
                for e in activity.RECORDED):
            user_id, msg, _ = callback_parts(cq)
            observe_group(msg, user_id, date=int(time.time()))
        return result
    finally:
        if not activity.RECORDED:
            activity.record(source, "tap", "noop", actor=who((cq.get("from") or {}).get("id", "")),
                            subject="button tap (no detail recorded)", details={"prefix": prefix[:32]})


def handle_telegram(event, headers):
    if not matches_secret(headers.get("x-telegram-bot-api-secret-token"), "telegram-webhook-secret"):
        return http(401, "unauthorized")
    check_webhook_once()
    update = json.loads(body_of(event) or "{}")
    if update.get("callback_query"):
        return handle_callback_query(update["callback_query"], headers)
    if update.get("message_reaction"):
        return handle_reaction(update["message_reaction"])
    if update.get("my_chat_member"):
        return handle_bot_membership(update["my_chat_member"], update.get("update_id"))
    msg = update.get("message") or {}
    if msg.get("migrate_to_chat_id") or msg.get("migrate_from_chat_id"):
        if not forward_group_migration(msg, update.get("update_id")):
            return http(503, "try again")
        import chats
        import tasks  # a group became a supergroup: its tasks follow (tasks.py confirms it first)
        if moved := chats.parse_move(msg):
            tasks.chat_migrated(*moved)
        return http(200, "ok")
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = str((msg.get("from") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    file = file_of(msg)
    if file:
        text = (msg.get("caption") or "").strip()
    if not chat_id or not (text or file):
        return http(200, "ok")  # voice, video, stickers, edits...: not handled (yet)

    if user_id not in ALLOWED_USER_IDS:
        if not file and command_name(text) == "settings":
            import telegram_settings
            telegram_settings.record("set" if len(text.split()) > 1 else "show", "refused", "system",
                                     reason="not_owner")
        print(f"rejected telegram user {user_id}")
        return telegram_reply(chat_id, notice("⛔ Not authorized", ("Your Telegram user ID", user_id)))

    update_id = update.get("update_id")
    group_order = {"update_id": update_id} if group_chat(msg.get("chat")) else {}
    if file:
        if (file.get("size") or 0) > TG_DOWNLOAD_LIMIT:
            mb = file["size"] / (1024 * 1024)
            return telegram_reply(chat_id, notice("❌ File too big", ("Size", f"{mb:.1f} MB"),
                                                  ("Limit", f"{TG_DOWNLOAD_LIMIT // (1024 * 1024)} MB (bot downloads)"),
                                                  "Nothing was sent to the agent."))
        return forward_to_chat(chat_id, user_id, msg, text, file, **group_order)  # a caption is never a command
    if not text.startswith("/"):
        return forward_to_chat(chat_id, user_id, msg, text, **group_order)  # chat: the agent answers, in order
    where, run = COMMANDS.get(command_name(text), (None, None))
    if where != BRIDGE:
        observe_group(msg, user_id, update_id)
    if where == LAMBDA:
        if run is cmd_settings:
            return run(text, chat_id, user_id, msg.get("date"), update_id, headers)
        if run is cmd_peer:
            return run(text, chat_id, user_id, msg.get("date"), update_id)
        return run(text, chat_id, user_id)
    if where == BRIDGE:
        return forward_command(chat_id, user_id, msg, text, update_id)
    if where == BRIDGE_IF_UP:
        return host_report(chat_id, user_id, msg, text)
    return telegram_reply(chat_id, UNKNOWN)


GROUP_TYPES = ("group", "supergroup")
REACTIONS_MAX = 5  # Telegram allows up to 3 per user (Premium); anything past this is dropped


def group_id(cid):
    return type(cid) is int and cid < 0


def group_chat(chat):
    return isinstance(chat, dict) and chat.get("type") in GROUP_TYPES and group_id(chat.get("id"))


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


def observe_group(msg, user_id, update_id=None, date=None):
    """Some commands and taps finish in the Lambda; pass their owner interaction on without waking."""
    from email_approval import is_owner
    chat = msg.get("chat")
    if not CHAT_QUEUE_URL or not group_chat(chat) or msg.get("sender_chat") or not is_owner(user_id):
        return
    try:
        send_to_bridge({"group_card_event": "observe", "chat_id": chat["id"], "user_id": user_id,
                        "date": date if date is not None else msg.get("date"), "update_id": update_id})
    except Exception as e:  # noqa: BLE001 (an optional refresh must not break an existing route)
        print(f"group card: interaction not queued ({type(e).__name__})")


def handle_bot_membership(change, update_id):
    """Only my_chat_member from the secret-verified webhook can reach this route."""
    from email_approval import is_owner
    chat, actor = change.get("chat"), change.get("from") or {}
    after, before = change.get("new_chat_member") or {}, change.get("old_chat_member") or {}
    bot, old_bot = after.get("user") or {}, before.get("user") or {}
    if (not CHAT_QUEUE_URL or not group_chat(chat) or type(update_id) is not int
            or type(change.get("date")) is not int or bot.get("is_bot") is not True
            or type(bot.get("id")) is not int or old_bot.get("id") != bot["id"]):
        return http(200, "ok")
    user_id = str(actor.get("id", ""))
    status = after.get("status")
    if status not in ("administrator", "member", "restricted", "left", "kicked"):
        return http(200, "ok")
    present = status not in ("left", "kicked") and (status != "restricted" or after.get("is_member") is True)
    can_pin = status == "administrator" and after.get("can_pin_messages") is True
    was_admin = before.get("status") == "administrator"
    had_pin = was_admin and before.get("can_pin_messages") is True
    permission_changed = before.get("status") in ("administrator", "member", "restricted") and had_pin != can_pin
    if not is_owner(user_id) and present and not permission_changed:
        return http(200, "ok")
    queued = queue_group_event("membership", {"chat_id": chat["id"], "user_id": user_id, "present": present,
                                               "date": change["date"], "update_id": update_id},
                               present=present, can_pin=can_pin)
    return http(200, "ok") if queued else http(503, "try again")


def forward_group_migration(msg, update_id):
    chat = msg.get("chat") or {}
    if not CHAT_QUEUE_URL or not group_chat(chat):
        return True
    old, new = ((chat["id"], msg.get("migrate_to_chat_id")) if chat["type"] == "group" else
                (msg.get("migrate_from_chat_id"), chat["id"]))
    if not (group_id(old) and group_id(new) and old != new):
        return True
    return queue_group_event("migration", {"old": old, "new": new, "date": msg.get("date"),
                                           "update_id": update_id}, migrated=True)


def handle_group_card_callback(cq):
    from email_approval import is_owner
    user_id, msg, chat_id = callback_parts(cq)
    data = cq.get("data") or ""
    match = re.fullmatch(r"gcard:([a-f0-9]{12}):(conversations|usage|todos|back|(?:go|open|clear|resend|page):([a-f0-9]{1,16}))",
                         data)
    actor = "owner" if is_owner(user_id) else "system"
    if (actor != "owner" or user_id not in ALLOWED_USER_IDS or not group_chat(msg.get("chat"))
            or type(msg.get("message_id")) is not int or not msg.get("date") or not match):
        activity.record("chat", "group_card_tap", "refused", actor=actor, details={"reason": "not_allowed"})
        return answer_ok(cq, "Not allowed.")
    if not CHAT_QUEUE_URL or instance()["State"]["Name"] != "running":
        activity.record("chat", "group_card_tap", "refused", actor=actor, details={"reason": "host_unavailable"})
        return answer_ok(cq, "Send /wake, then tap again.")
    action = match[2].split(":", 1)[0]
    body = {"chat_id": chat_id, "user_id": user_id, "message_id": msg["message_id"],
            "event_date": int(time.time()), "revision": match[1], "action": action, "target": match[3]}
    if not queue_group_event("tap", body, button=action):
        return answer_ok(cq, "Could not reach the host. Tap again.")
    return answer_ok(cq, "")


def handle_todo_callback(cq):
    """Clear on a to-do's own card (host lib/chat/todos.py), in a group or the owner's private chat. Only the owner's
    tap is queued, with the card's chat and message id: the host clears the occurrence only for a card it sent for
    it in that chat. A host that is off is started for it (the tap waits in the queue), since the owner asked."""
    from email_approval import is_owner
    user_id, msg, chat_id = callback_parts(cq)
    match = re.fullmatch(r"todo:clear:([a-f0-9]{12})", cq.get("data") or "")
    actor = "owner" if is_owner(user_id) else "system"
    chat = msg.get("chat") or {}
    where_ok = group_chat(chat) or (chat.get("type") == "private" and str(chat.get("id")) == user_id)
    if (actor != "owner" or user_id not in ALLOWED_USER_IDS or not where_ok or not match
            or type(msg.get("message_id")) is not int or not CHAT_QUEUE_URL):
        activity.record("chat", "group_card_todo_clear", "refused", actor=actor, details={"reason": "not_allowed"})
        return answer_ok(cq, "Not allowed.")
    body = {"chat_id": chat_id, "user_id": user_id, "message_id": msg["message_id"],
            "event_date": int(time.time()), "occurrence": match[1]}
    if not queue_group_event("todo_clear", body):
        return answer_ok(cq, "Could not reach the host. Tap again.")
    state = instance()["State"]["Name"]
    if state == "running":
        return answer_ok(cq, "")
    if state == "stopped":
        ec2.start_instances(InstanceIds=[INSTANCE_ID])
    return answer_ok(cq, "Clears when the host is up.")


def reaction_labels(reactions):
    """A list of ReactionType -> short labels: the emoji itself, "[custom emoji]" (its picture isn't in the
    update), "[paid ⭐]"."""
    out = []
    for r in reactions if isinstance(reactions, list) else []:
        kind = r.get("type") if isinstance(r, dict) else None
        label = (r.get("emoji") if kind == "emoji" else "[custom emoji]" if kind == "custom_emoji" else
                 "[paid ⭐]" if kind == "paid" else None)
        if isinstance(label, str) and label.strip():
            out.append(label.strip()[:16])
    return out[:REACTIONS_MAX]


def handle_reaction(r):
    """The owner reacted to (or un-reacted) a message in their private chat with the bot or in a group: queue
    it for the bridge (lib/chat/chat_reactions.py), which keeps it for the next turn of that chat's conversation.
    Groups count like messages do: an allowed user's (the bridge ignores a chat it doesn't know); Telegram only
    sends them while the bot is an administrator there. Never wakes the host and never answers; while the host is
    off it waits in the queue (retention: 1 day). Anyone else's reaction, an anonymous one (actor_chat, no user),
    a channel's or a private chat that isn't the user's own is dropped silently."""
    chat, user = r.get("chat") or {}, r.get("user") or {}
    user_id, mid, kind = str(user.get("id", "")), r.get("message_id"), chat.get("type")
    where_ok = (kind == "private" and str(chat.get("id")) == user_id) or (
        kind in GROUP_TYPES and isinstance(chat.get("id"), int) and chat["id"] < 0)
    if (not where_ok or user_id not in ALLOWED_USER_IDS or r.get("actor_chat")
            or not isinstance(mid, int) or not CHAT_QUEUE_URL):
        return http(200, "ok")
    send_to_bridge({"chat_id": chat["id"], "user_id": user_id, "message_id": mid, "date": r.get("date"),
                    "reaction": {"message_id": mid, "emoji": reaction_labels(r.get("new_reaction")),
                                 "old": reaction_labels(r.get("old_reaction")), "date": r.get("date")}})
    return http(200, "ok")


def check_webhook_once():
    """Ask (async) for ensure_webhook() once per execution environment. Only in a real Lambda."""
    global _webhook_checked
    if _webhook_checked or not os.environ.get("AWS_LAMBDA_FUNCTION_NAME"):
        return
    _webhook_checked = True
    try:
        invoke_self({"webhook_check": True})
    except Exception as e:  # noqa: BLE001  (a reply to the owner matters more)
        print(f"webhook check not started: {e!r}")


def ensure_webhook():
    """Re-register the webhook (same URL and secret) when Telegram's allowed_updates lacks one of
    ALLOWED_UPDATES, e.g. message_reaction on an install set up before reactions. No drop_pending_updates:
    nothing queued at Telegram is lost. -> True if it re-registered."""
    info = telegram_api("getWebhookInfo").get("result") or {}
    url, have = info.get("url") or "", info.get("allowed_updates")
    if not url.endswith("/telegram") or (have and set(ALLOWED_UPDATES) <= set(have)):
        return False
    r = telegram_api("setWebhook", url=url, secret_token=secret("telegram-webhook-secret"),
                     allowed_updates=ALLOWED_UPDATES)
    print(f"webhook re-registered with allowed_updates {ALLOWED_UPDATES}: {r.get('ok')}")
    return bool(r.get("ok"))


def command_name(text):
    """'/Usage@my_bot now' -> 'usage'."""
    return text.split()[0].split("@")[0].lstrip("/").lower()


def cmd_wake(text, chat_id, user_id):
    reply, started = do_wake()
    if started:
        invoke_self({"follow_up_chat_id": chat_id})
    return telegram_reply(chat_id, reply)


def cmd_sleep(text, chat_id, user_id):
    return telegram_reply(chat_id, do_sleep())


def cmd_task(text, chat_id, user_id):
    import tasks
    reply = tasks.handle_command(command_name(text), text, chat_id, user_id)
    return telegram_reply_parts(chat_id, reply) if reply is not None else http(200, "ok")


def telegram_reply_parts(chat_id, text):
    """A reply too long for one message (a long /tasks list): the first parts sent now, the last as the webhook
    response (Telegram runs it after this invocation, so the parts stay in order). Split between cards."""
    parts = split_messages(text, REPLY_TEXT_MAX) or [text]
    for n, part in enumerate(parts[:-1]):
        telegram_send(chat_id, part, title=n == 0)
    return telegram_reply(chat_id, parts[-1], **({} if len(parts) == 1 else {"title": False}))


def cmd_deploy(text, chat_id, user_id):
    import deploy
    return deploy.do_deploy(text, chat_id)


def cmd_bill(text, chat_id, user_id):
    import bill
    return telegram_reply(chat_id, bill.report())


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
    return lambda text, chat_id, user_id: telegram_reply(chat_id, fn())


# Every slash command, in one place, and where it runs:
#   LAMBDA        answered here (EC2, Scheduler, Cost Explorer, /deploy): works while the host is down or broken
#   BRIDGE        queued for the host's chat bridge, which answers it as soon as it arrives, even
#                 while an agent turn runs; wakes a stopped host
#   BRIDGE_IF_UP  same, but only while the host runs; otherwise answered here: nothing queued, no wake
# Anything else starting with "/" gets UNKNOWN right here. Plain text is chat: queued for the
# bridge, which runs it in order (one agent turn at a time). The bridge's own table is COMMANDS
# in host/lib/chat/telegram_bridge.py; the menu and /help text are in commands.py.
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


def file_of(msg):
    """A photo or document in the message -> {"kind", "file_id", "name", "mime", "size"} (what the
    bridge needs to download it; never the bytes), else None. A photo comes in several sizes:
    take the largest. Voice, video, stickers etc. aren't handled yet."""
    photos = [p for p in msg.get("photo") or [] if isinstance(p, dict) and p.get("file_id")]
    if photos:
        p = max(photos, key=lambda p: (p.get("file_size") or 0, (p.get("width") or 0) * (p.get("height") or 0)))
        return {"kind": "photo", "file_id": p["file_id"], "name": None, "mime": "image/jpeg",
                "size": p.get("file_size")}
    doc = msg.get("document")
    if isinstance(doc, dict) and doc.get("file_id"):
        return {"kind": "document", "file_id": doc["file_id"], "name": doc.get("file_name"),
                "mime": doc.get("mime_type"), "size": doc.get("file_size")}
    return None


REPLY_TEXT_MAX = 4000  # Telegram caps a message at 4096 chars; the bridge shortens it further for the agent
MEDIA_KINDS = ("photo", "video", "animation", "audio", "voice", "video_note", "sticker", "location", "poll",
               "contact")


def reply_of(msg):
    """The message the owner replied to (quoted), as context for the agent, or None:
    {"from": "bot"|"owner"|"other", "name": str|None, "text": str, "partial": bool, "media": str|None,
     "message_id": int|None}. message_id (a message in this chat only) lets the bridge continue the
    conversation that message belongs to (host/lib/chat/conversations.py).
    "text" is the quote when Telegram sends one (partial=True only if the owner picked it: is_manual),
    else the replied-to message's text or caption. A forwarded message counts as its origin's ("other"). "media" describes a photo/file/etc. ("[photo]", "[file: a.pdf]").
    external_reply (a message from another chat) carries no text: only a selected quote and its media.
    Only ever context: commands are parsed from the owner's own text, never from this."""
    inner = msg.get("reply_to_message")
    external = msg.get("external_reply")
    quote = msg.get("quote") if isinstance(msg.get("quote"), dict) else {}
    message_id = None
    if isinstance(inner, dict) and not inner.get("forum_topic_created"):
        source, message_id = inner, inner.get("message_id")
        sender = inner.get("from") or {}
        who = ("other" if inner.get("forward_origin") else "bot" if sender.get("is_bot") else
               "owner" if str(sender.get("id", "")) == str((msg.get("from") or {}).get("id", "")) else "other")
        name = None if who != "other" else (origin_name(inner.get("forward_origin"))
                                            or sender.get("first_name") or sender.get("username"))
    elif isinstance(external, dict):
        source, who, name = external, "other", origin_name(external.get("origin"))
    else:
        return None
    text = (quote.get("text") or "").strip()
    partial = bool(text and quote.get("is_manual"))
    if not text:
        text = (source.get("text") or source.get("caption") or "").strip()
    doc = source.get("document")
    media = (f"[file: {doc.get('file_name') or 'unnamed'}]" if isinstance(doc, dict) else
             next((f"[{k.replace('_', ' ')}]" for k in MEDIA_KINDS if source.get(k)), None))
    if not text and not media:
        return None
    return {"from": who, "name": name, "text": text[:REPLY_TEXT_MAX], "partial": partial, "media": media,
            "message_id": message_id if isinstance(message_id, int) else None}


def origin_name(origin):
    """A MessageOrigin (forward_origin / external_reply.origin) -> who wrote it, or None."""
    if not isinstance(origin, dict):
        return None
    user = origin.get("sender_user") or {}
    return (user.get("first_name") or user.get("username") or origin.get("sender_user_name")
            or (origin.get("chat") or origin.get("sender_chat") or {}).get("title"))


def forward_to_chat(chat_id, user_id, msg, text, file=None, **extra):
    """Queue a chat message (and/or a file's metadata) for the host's bridge; wake the host if it's down."""
    if not CHAT_QUEUE_URL:
        return telegram_reply(chat_id, HELP)
    body = chat_body(chat_id, user_id, msg, text, **extra)
    if file:
        body["file"] = file
        if msg.get("media_group_id"):  # one photo of an album: the bridge merges them into one turn
            body["media_group_id"] = str(msg["media_group_id"])
    reply = reply_of(msg)
    if reply:
        body["reply_to"] = reply
    note = queue_for_bridge(body)
    return telegram_reply(chat_id, note) if note else http(200, "ok")  # running: the bridge replies


# Bridge commands that change something (or that the owner's rule wants seen), recorded here when the queue
# has them: the bridge runs as the agent's user, which may never write the activity log, so the Lambda records
# the command and the bridge carries it out ("started": it may still refuse, e.g. an account that can't be
# used, or a /stopjob for a job that's done). Metadata only, never the message text: /new's account word,
# /stopjob's job id, /chats' number, /devchat's word and chat id, /overview's word, whether text or a quote came
# along. /where, /jobs, /job, /chats (the list), a bare /devchat or /overview, /host and /usage only report, like
# /status, and aren't recorded.
STOPJOB_ID = re.compile(r"[a-z0-9]{6}")


def bridge_command_event(text, msg):
    """(action, outcome, request_id, subject, details) for a recorded bridge command, else None."""
    name, words = command_name(text), text.split()[1:]
    reply = bool(msg.get("reply_to_message") or msg.get("external_reply") or msg.get("quote"))
    if name == "new":
        return "new", "started", None, "new conversation", {"args": bool(words), "reply": reply}
    if name == "stopjob":
        jid = words[0].lower() if words and STOPJOB_ID.fullmatch(words[0].lower()) else None
        return "stopjob", "started", jid, "stop a dev job", {"args": bool(words)}
    if name == "here":
        return "here", "started", None, "answer in the current conversation", {"with_message": bool(words), "reply": reply}
    if name == "chats" and words:
        pick = words[0] if words[0].isdigit() and len(words[0]) <= 3 else None
        return "go", "started", None, "switch conversation (/chats)", {"pick": pick}
    if name == "agent":
        return "agent", "noop", None, "agent report", {}
    if name == "devchat" and words and words[0].lower() in ("here", "off"):
        word = words[0].lower()
        chat = (msg.get("chat") or {}).get("id")
        return ("devchat", "started", None, "dev chat here" if word == "here" else "dev chat off",
                {"set": word, "chat": str(chat) if chat is not None else None})
    if name == "mailchat" and len(words) == 1 and words[0].lower() in ("here", "off"):
        return "mailchat", "started", None, "", {"set": words[0].lower()}
    if name == "overview" and words and words[0].lower() in ("on", "off"):
        word = words[0].lower()
        chat = msg.get("chat")
        details = {"set": word}
        if group_chat(chat):
            details["chat"] = chat["id"]
        return "overview", "started", None, f"pinned overview {word}", details
    return None


def forward_command(chat_id, user_id, msg, text, update_id=None):
    """Queue a bridge command and record changes when queued. /mailchat carries Telegram's update id: the
    bridge orders routing changes by (date, update id), as /peer does."""
    extra = {}
    name = command_name(text)
    if name == "overview" and group_chat(msg.get("chat")):
        from email_approval import is_owner
        if not is_owner(user_id) or msg.get("sender_chat"):
            activity.record("chat", "overview", "refused", actor=who(user_id), details={"reason": "not_owner"})
            return telegram_reply(chat_id, notice("⛔ Owner only"))
        extra["update_id"] = update_id
    if name == "mailchat":
        from email_approval import is_owner
        if not is_owner(user_id):
            activity.record("chat", "mailchat", "refused", actor=who(user_id), details={"reason": "not_owner"})
            return telegram_reply(chat_id, notice("⛔ Owner only"))
        if type(update_id) is int:
            extra["update_id"] = update_id
    if command_name(text) in ("new", "here", "chats", "where", "agent", "stopjob"):
        extra["trace_id"] = activity.new_trace_id()
    event = bridge_command_event(text, msg)
    if not event or not CHAT_QUEUE_URL:
        return forward_to_chat(chat_id, user_id, msg, text, **extra)
    action, outcome, rid, subject, details = event
    if name == "overview" and group_chat(msg.get("chat")):
        extra["trace_id"] = activity.new_trace_id()
    if extra.get("trace_id"):
        details["trace_id"] = extra["trace_id"]
    try:
        reply = forward_to_chat(chat_id, user_id, msg, text, **extra)
    except Exception as e:
        activity.record("chat", action, "failed", rid, who(user_id), subject,
                        dict(details, reason=e.__class__.__name__))
        raise
    activity.record("chat", action, outcome, rid, who(user_id), subject, details)
    return reply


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


def msg_button(cq):
    """The label of the tapped button ("2" on the /chats list), else "it"."""
    data = cq.get("data")
    rows = (((cq.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard")) or []
    return next((f"number {b.get('text')}" for row in rows for b in row if b.get("callback_data") == data), "it")


def handle_chat_callback(cq):
    """Buttons the bridge puts under its messages:
    chat:fallback:<agent>[:<offer>]  queue a command to continue with the offered agent or destination
    chat:wait              just acknowledge; the user sends the message again later
    chat:stay:<id>         (reply-switch notice) queue {"command": "stay"}: back to the previous conversation
    chat:idlenew:<token>   (conversation notice) queue {"command": "idle_new"}: start fresh, same agent + account
    chat:idlesummary:<token> queue {"command": "idle_summary"}: summarize before starting fresh
    chat:go:<conv_id>      (/chats list) queue {"command": "go"}: make that conversation current
    chat:retry:<job id>    (failed dev job) queue {"command": "retry_job"}: the bridge re-queues the job once
    chat:sync:..., chat:syncignore:...  (PR conflicts card) handle_sync_callback
    The bridge checks conversation and retry taps against its state (an out-of-date one changes nothing)."""
    if cq.get("data") == "chat:capabilities":
        return handle_capabilities_callback(cq)
    if (cq.get("data") or "").startswith(("chat:sync:", "chat:syncignore:")):
        return handle_sync_callback(cq)
    user_id, msg, chat_id = callback_parts(cq)
    data = cq.get("data") or ""
    routed = re.fullmatch(r"(chat:fallback:[a-z0-9_-]{1,32}):([0-9a-f]{8})", data)
    m = re.fullmatch(r"chat:(?:(fallback):([a-z0-9_-]{1,32})|(wait)|(stay|idlenew|idlesummary|go):([0-9a-f]{1,16})|"
                     r"(retry):([a-z0-9]{6}))", routed[1] if routed else data)
    if user_id not in ALLOWED_USER_IDS or not m or not chat_id:
        activity.record("chat", "tap", "refused", actor=who(user_id), subject="Not allowed")
        return answer_ok(cq, "Not allowed.")
    note = None
    verb, token = (m[4], m[5]) if m[4] else (m[6], m[7])
    if not chat_button_ok(msg, cq.get("data"), verb or ("fallback" if m[1] else "wait"), token or m[2]):
        print(f"chat callback {cq.get('data')} on a message that isn't the bridge's own card")
        activity.record("chat", "tap", "refused", actor=who(user_id), subject="not the bridge's own card")
        return answer_ok(cq, NOT_OWN_CARD)
    action = {"idlenew": "new_conversation", "idlesummary": "new_with_summary",
              "retry": "retry_job"}.get(verb, verb) or m[3] or "fallback"

    trace_id = activity.new_trace_id() if m[1] or verb else None
    profile = next((line.removeprefix("Next profile: ") for line in (msg.get("text") or "").splitlines()
                    if line.startswith("Next profile: ")), m[2]) if routed else m[2]

    def record(outcome, **why):
        activity.record("chat", action, outcome, token if verb == "retry" else None, who(user_id),
                        f"continue with {profile}" if m[1] else "wait for the usage-limit reset" if m[3] else "",
                        {"profile_id" if routed else "agent": m[2], "conversation": token if verb in ("stay", "go") else None,
                         "trace_id": trace_id, **why})

    if (m[1] or verb) and not CHAT_QUEUE_URL:
        record("failed", reason="chat not set up")
        result = "⚠️ Telegram chat isn't set up"
    elif m[1] or verb:
        body = (chat_body(chat_id, user_id, msg, "", token=token,
                          command={"idlenew": "idle_new", "idlesummary": "idle_summary",
                                   "retry": "retry_job"}.get(verb, verb)) if verb else
                chat_body(chat_id, user_id, msg, "", command="fallback", agent=m[2]))
        body["trace_id"] = trace_id
        if routed:
            body["route_offer"] = routed[2]
        try:
            note = queue_for_bridge(body)
        except Exception as e:  # noqa: BLE001 (SQS/EC2 trouble: say so, and record it as failed)
            print(f"chat callback {cq.get('data')}: not queued: {e!r}")
            record("failed", reason=e.__class__.__name__)
            return answer_ok(cq, "❌ Not sent to the host. Nothing changed; tap again in a minute.")
        record("started")  # handed to the bridge, which checks it against its state and does it
        result = {"stay": "↩️ Going back to the previous conversation…", "go": f"↩️ Switching to {msg_button(cq)}…",
                  "idlesummary": "⏳ Summarizing the conversation…",
                  "retry": "🛠 Retrying the job…", None: f"🔀 Continuing with {profile}…"}.get(
                      verb, "🆕 Starting a new conversation…")
    else:
        record("done")
        result = "⏳ Waiting: send your message again after the reset"
    if verb in CONVERSATION_NOTICE_VERBS and notice_on_reply(msg):
        # Preserve the agent reply's formatting. Remove its buttons and show the result as a toast.
        answer_callback(cq, result + (f" {note.splitlines()[0]}" if note else ""))
        return webhook_call("editMessageReplyMarkup", chat_id=chat_id, message_id=msg.get("message_id"),
                            reply_markup={"inline_keyboard": []})
    answer_callback(cq, result)
    return append_result(chat_id, msg, result + (f"\n\n{note}" if note else ""))  # the choice replaces the buttons


def handle_capabilities_callback(cq):
    """Open the read-only capability card for the chat's current selection."""
    user_id, msg, chat_id = callback_parts(cq)
    trace_id = activity.new_trace_id()
    kwargs = {"actor": who(user_id), "details": {"trace_id": trace_id}}
    if user_id not in ALLOWED_USER_IDS or not chat_id:
        activity.record("chat", "capabilities", "refused", **kwargs)
        return answer_ok(cq, "Not allowed.")
    if not chat_button_ok(msg, "chat:capabilities", "capabilities", None):
        activity.record("chat", "capabilities", "refused", **kwargs)
        return answer_ok(cq, NOT_OWN_CARD)
    try:
        body = chat_body(chat_id, user_id, msg, "", command="capabilities")
        note = queue_for_bridge(dict(body, trace_id=trace_id))
    except Exception as e:  # noqa: BLE001
        print(f"capabilities callback: not queued: {type(e).__name__}")
        activity.record("chat", "capabilities", "failed", **kwargs)
        return answer_ok(cq, "❌ Not sent to the host")
    activity.record("chat", "capabilities", "started", **kwargs)
    return answer_ok(cq, note or "Opening capabilities…")


NOT_OWN_CARD = "This button isn't on the card it names. Nothing was done."
CONVERSATION_NOTICE_VERBS = ("idlenew", "idlesummary")
CONVERSATION_NOTICE_TITLE = re.compile(r"💤 Conversation idle|💬 Long conversation")
# First lines of the bridge's cards (host/lib modules; tests/test_chat_buttons.py renders the real ones).
CHAT_CARD_TITLES = {
    "capabilities": re.compile(r"🤖 (?:Agents|Chat profile)"),
    "fallback": re.compile(r"⏳ Usage limit reached|⚠️ Profile unavailable"),       # telegram_bridge.offer_fallback
    "wait": re.compile(r"⏳ Usage limit reached|⚠️ Profile unavailable"),
    "stay": re.compile(r"↩️ Switched conversation"),         # conversations.switch_notice
    **dict.fromkeys(CONVERSATION_NOTICE_VERBS, CONVERSATION_NOTICE_TITLE),  # chat_idle.card (silent fallback)
    "go": re.compile(r"💬 Recent conversations"),           # conversations.chats_report
    "sync": re.compile(r"⚠️ PRs? conflicts? with \S.*"),      # pr_sync.card_message
    "syncignore": re.compile(r"⚠️ PRs? conflicts? with \S.*"),
}


# A notice appended to an agent reply (host lib/chat/chat_idle.py line()).
CONVERSATION_NOTICE_LINE = re.compile(r"💤 Idle \d+ min(?: · .*)?|💬 Long conversation · context ~\d+k tokens per call")


def notice_on_reply(msg):
    """The tapped message is an agent reply carrying a conversation notice as its last line."""
    text = msg.get("text") if isinstance(msg, dict) else None
    return isinstance(text, str) and bool(CONVERSATION_NOTICE_LINE.fullmatch(text.rsplit("\n", 1)[-1]))


def chat_button_ok(msg, data, verb, arg):
    """The tapped chat: button is one the bridge made: its label says what it does (the bridge's BUTTON
    names) and it sits under that card (its first line; a job's Retry under that job's failure message;
    a PR's Sync under the card that lists it; New Conversation also under an agent reply whose last line is the
    idle line). With the bot token the agent could put chat: data under a
    look-alike button or message ("Got it" that queues a sync job and is logged as the owner's choice),
    as for the email and deploy buttons. Not a MAC: the bridge runs as the agent's user, so no key there
    would be secret from it; the agent can still copy a whole card, and then the owner sees what it does."""
    import telegram_cards  # lazily, like the other callbacks (it imports this module)
    labels = telegram_cards.tapped_labels(msg, data)
    text = msg.get("text") if isinstance(msg, dict) else None
    if not labels or not isinstance(text, str) or not text:
        return False
    first = text.split("\n", 1)[0]
    if verb == "retry":
        title_ok = first.startswith(f"🛠 Job {arg} failed")  # job_failures: the label of its reply or notice
    elif verb in CONVERSATION_NOTICE_VERBS and notice_on_reply(msg):
        title_ok = True
    else:
        title_ok = bool(CHAT_CARD_TITLES[verb].fullmatch(first))
    if verb == "sync":
        want = lambda x: x == f"Sync #{arg}" and f"\n#{arg} · " in text  # noqa: E731
    elif verb == "go":
        want = lambda x: x.isdigit() and f"\n{x}. " in text  # noqa: E731
    elif verb == "fallback":
        if re.search(r":[0-9a-f]{8}$", data) and f"Profile ID: {arg}" in text.splitlines():
            offered = next((line.removeprefix("Next profile: ") for line in text.splitlines()
                            if line.startswith("Next profile: ")), "")
            want = f"Continue with {offered}".__eq__ if offered else lambda _: False
        else:
            want = lambda x: x == f"Continue with {arg}" or x.startswith(f"Continue with {arg} (")  # noqa: E731
    else:
        want = {"wait": BUTTON["wait"], "stay": BUTTON["stay"], "idlenew": BUTTON["new_conversation"],
                "idlesummary": BUTTON["new_summary"],
                "capabilities": BUTTON["capabilities"], "retry": BUTTON["retry"], "syncignore": BUTTON["ignore"]}[verb].__eq__
    return title_ok and all(isinstance(x, str) and want(x) for x in labels)


JOB_RELEASE_DATA = re.compile(r"joblease:(lease|after):([a-z0-9]{6})")


def handle_job_release_callback(cq):
    user_id, msg, chat_id = callback_parts(cq)
    data = cq.get("data") or ""
    match = JOB_RELEASE_DATA.fullmatch(data)
    kind, jid = match.groups() if match else (None, None)
    action = "release_dependencies" if kind == "after" else "release_lease"
    actor = who(user_id)
    subject = "Release job dependencies" if kind == "after" else "Release PR lease"
    if user_id not in ALLOWED_USER_IDS or not match or not chat_id:
        activity.record("job", action, "refused", jid, actor, subject, {"reason": "not_allowed"})
        return answer_ok(cq, "Not allowed.")
    import telegram_cards
    labels = telegram_cards.tapped_labels(msg, data)
    first = (msg.get("text") or "").split("\n", 1)[0]
    titles = ({f"🛠 Job {jid} dependencies"} if kind == "after" else
              {f"⚠️ Job {jid} {status}" for status in ("done with findings", "needs attention")}
              | {f"❌ Job {jid} failed", f"🛠 Job {jid} lease"})
    if first not in titles or not labels or any(label != BUTTON["release"] for label in labels):
        activity.record("job", action, "refused", jid, actor, subject, {"reason": "wrong_card"})
        return answer_ok(cq, NOT_OWN_CARD)
    trace_id = activity.new_trace_id()
    details = {"trace_id": trace_id}
    if not CHAT_QUEUE_URL:
        activity.record("job", action, "failed", jid, actor, subject, dict(details, reason="not_setup"))
        return answer_ok(cq, "Telegram chat isn't set up.")
    try:
        note = queue_for_bridge(chat_body(chat_id, user_id, msg, "", command="release_job",
                                         token=jid, release_kind=kind, trace_id=trace_id))
    except Exception:  # noqa: BLE001
        activity.record("job", action, "failed", jid, actor, subject, dict(details, reason="dispatch_failed"))
        return answer_ok(cq, "❌ Release request failed. Try again.")
    activity.record("job", action, "started", jid, actor, subject, details)
    answer_callback(cq, "Release requested")
    return append_result(chat_id, msg, "⏳ Release requested" + (f"\n{note}" if note else ""))


SYNC_DATA = re.compile(r"chat:sync:([0-9a-f]{8}):([0-9]{1,6}|all)|chat:syncignore:([0-9a-f]{8})")


def handle_sync_callback(cq):
    """The PR conflicts card (host lib/devjobs/pr_sync.py: one PR per card), owner only:
    chat:sync:<card>:<N>     queue {"command": "sync_pr", "token": "<card>:<N>"} (waking the host): the bridge
                             queues a sync job for PR #N if the card is still current; the buttons go
    chat:syncignore:<card>   queue {"command": "sync_ignore", "token": "<card>"} without waking the host: the bridge
                             skips that PR at this main commit and shows the next conflicting PR; the buttons go
    chat:sync:<card>:all     (Sync All, only on cards from before one-card-at-a-time) refused: out of date
    Every tap is recorded in the activity log (source "job": the host's chat bridge tells the dev job's
    conversation, host/lib/chat/chat_decisions.py); a sync only once the bridge has it (failed if the queue refused)."""
    user_id, msg, chat_id = callback_parts(cq)
    m = SYNC_DATA.fullmatch(cq.get("data") or "")
    if user_id not in ALLOWED_USER_IDS or not m or not chat_id:
        activity.record("job", "ignore" if m and m[3] else "sync", "refused", m and (m[3] or m[1]), who(user_id),
                        "Not allowed")
        return answer_ok(cq, "Not allowed.")
    if m[2] == "all":
        activity.record("job", "sync", "refused", m[1], who(user_id), "Sync All: card out of date")
        answer_callback(cq, CARD_OUT_OF_DATE)
        return append_result(chat_id, msg, f"🗑 {CARD_OUT_OF_DATE}")
    if not chat_button_ok(msg, cq.get("data"), "syncignore" if m[3] else "sync", m[2]):
        print(f"sync callback {cq.get('data')} on a message that isn't the PR conflicts card")
        activity.record("job", "ignore" if m[3] else "sync", "refused", m[3] or m[1], who(user_id),
                        "not the PR conflicts card")
        return answer_ok(cq, NOT_OWN_CARD)
    if m[3]:
        activity.record("job", "ignore", "discarded", m[3], who(user_id), "PR conflicts card")
        if CHAT_QUEUE_URL:
            try:  # the host shows the next conflicting PR; it doesn't need to wake for that
                send_to_bridge(chat_body(chat_id, user_id, msg, "", command="sync_ignore", token=m[3]))
            except Exception as e:  # noqa: BLE001 (the next scan sends the same card again; nothing else lost)
                print(f"sync ignore {m[3]}: not queued: {e!r}")
        answer_callback(cq, "Ignored")
        return append_result(chat_id, msg, "🗑 Ignored. No sync job queued.")
    card, which = m[1], m[2]
    subject, details = f"sync #{which}", {"card": card, "pr": which}
    if not CHAT_QUEUE_URL:
        activity.record("job", "sync", "failed", card, who(user_id), subject, dict(details, reason="chat not set up"))
        return append_result(chat_id, msg, "⚠️ Telegram chat isn't set up")
    try:
        note = queue_for_bridge(chat_body(chat_id, user_id, msg, "", command="sync_pr", token=f"{card}:{which}"))
    except Exception as e:  # noqa: BLE001 (SQS/EC2 trouble: the buttons stay, so the owner can tap again)
        print(f"sync callback {cq.get('data')}: not queued: {e!r}")
        activity.record("job", "sync", "failed", card, who(user_id), subject,
                        dict(details, reason=e.__class__.__name__))
        return answer_ok(cq, "❌ Not sent to the host. Nothing changed; tap again in a minute.")
    activity.record("job", "sync", "started", card, who(user_id), subject, details)
    result = f"🛠 Queuing a sync job for #{which}…"
    answer_callback(cq, result)
    return append_result(chat_id, msg, result + (f"\n\n{note}" if note else ""))


CARD_OUT_OF_DATE = "Card out of date. Nothing was queued; a new card comes if a PR still conflicts."


def host_report(chat_id, user_id, msg, text):
    """/host, /usage: the bridge on the host answers them (it reads /proc and the agents'
    logins there), but only a running host can. Don't queue them or wake the host just
    to report on it."""
    if not CHAT_QUEUE_URL:
        return telegram_reply(chat_id, notice("⚠️ Telegram chat isn't set up", "The host can't report. Try /status."))
    state = instance()["State"]["Name"]
    if state != "running":
        cmd = text.split()[0].split("@")[0]  # as typed (not command_name: keeps its case)
        hint = f"Try {cmd} in a minute." if state == "pending" else "Send /wake to start it."
        return telegram_reply(chat_id, notice(f"{STATE_EMOJI.get(state, '⚪')} Host {state}", ("Host", HOST_LABEL), hint))
    send_to_bridge(chat_body(chat_id, user_id, msg, text))
    return http(200, "ok")  # the bridge replies within seconds, even mid agent turn


def invoke_self(payload):
    lam.invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"], InvocationType="Event",
               Payload=json.dumps(payload).encode())


def ensure_running(trace_id=None, via="schedule", origin=None):
    """Start the host, waiting out a shutdown in progress first (async path, up to ~4 min).

    origin: the trace id of the task or message that needs the host (origin_trace_id on the wake's events)."""
    waiting = valid_trace_id(trace_id)
    trace_id = waiting or activity.new_trace_id()
    origin = valid_trace_id(origin)
    state = queued_host_state(trace_id, via, origin)
    if state == "stopping":
        try:
            ec2.get_waiter("instance_stopped").wait(InstanceIds=[INSTANCE_ID],
                                                    WaiterConfig={"Delay": 5, "MaxAttempts": 48})
        except Exception:
            queued_wake_event(trace_id, via, "failed", "wait_failed", origin_trace_id=origin)
            raise
        state = queued_host_state(trace_id, via, origin)
    if state == "stopped":
        start_queued_host(trace_id, via, origin)
    elif state not in ("running", "pending"):
        queued_wake_event(trace_id, via, "refused", "state_unstartable", origin_trace_id=origin)
    elif waiting:
        queued_wake_event(trace_id, via, "noop", "already_starting_or_running", origin_trace_id=origin)


def handle_scheduled(event_task):
    """EventBridge Scheduler fired a task: queue its prompt, then make sure the host runs.

    The host's role may invoke this function too, so event_task is not trusted: only its id is used, and the
    task that runs is the stored schedule's (tasks.fired: in the task group, active, due now). Anything else
    is refused: logged and recorded (id + reason code), nothing queued."""
    import eventbridge_schedules
    import tasks
    found, reason = tasks.fired(event_task)
    if found is None:
        print(f"refused scheduled task: {reason}")
        tasks.refused_fire(event_task, reason)
        eventbridge_schedules.migrate_one_time()
        return
    s, task = found
    trace_id = activity.new_trace_id()
    kind = "followup" if task.get("kind") == "followup" else "task"
    origin_trace_id = task.get("origin_trace_id")
    details = {"trace_id": trace_id, "origin_trace_id": origin_trace_id}
    if tasks.is_todo(task):
        # A to-do runs no agent: the host's bridge sends its card and keeps the occurrence (lib/chat/todos.py).
        details["kind"] = "todo"
        try:
            send_to_bridge(tasks.todo_body(s, task, trace_id))
        except Exception:
            activity.record(kind, "fire", "failed", task["id"], "system", details=dict(details, reason="dispatch_failed"))
            raise
        activity.record(kind, "fire", "started", task["id"], "system", details=details)
        print(f"queued to-do {task['id']}")
        tasks.after_fire(s, task)
        ensure_running()
        eventbridge_schedules.migrate_one_time()
        return
    try:
        state, _ = tasks.task_settings.read(s, task) if kind == "task" else ({}, None)
        preferences = tasks.task_settings.effective(s, task, state) if kind == "task" else {}
        send_to_bridge({
            "chat_id": task["chat_id"], "user_id": task.get("user_id"), "text": task["prompt"], "trace_id": trace_id,
            "task": {"id": task["id"], **tasks.task_settings.routing(task, state),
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
    tasks.after_fire(s, task)
    ensure_running(origin=trace_id)
    eventbridge_schedules.migrate_one_time()


def follow_up(chat_id):
    """Async: wait for the instance to run, then tell the user where to go."""
    try:
        ec2.get_waiter("instance_running").wait(
            InstanceIds=[INSTANCE_ID], WaiterConfig={"Delay": 5, "MaxAttempts": 36})
    except Exception as e:  # noqa: BLE001
        telegram_send(chat_id, notice("❌ Host didn't start", ("Host", HOST_LABEL), ("Reason", e), "Try /status."))
        return
    # The agent service needs a little longer to boot and reconnect.
    time.sleep(40)
    telegram_send(chat_id, notice("🟢 Host is up", ("Host", HOST_LABEL), ("Open", OPEN_URL),
                                  "Remote Control should be connected now."))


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
        ensure_webhook()
        import eventbridge_schedules
        eventbridge_schedules.migrate_one_time()
        return None
    if "scheduled_task" in event:
        handle_scheduled(event["scheduled_task"])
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
            return handle_telegram(event, headers)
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
