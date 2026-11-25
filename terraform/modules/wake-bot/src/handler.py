"""Wake bot: start/stop/inspect the agent host from a phone, and chat with it.

Two entry points on one Lambda Function URL:
  POST /telegram   Telegram webhook. Checked with the webhook secret header and an
                   allowlist of Telegram user IDs. /wake /status /sleep are handled
                   here; every other message is queued in SQS for the chat bridge
                   on the host (host/lib/telegram_bridge.py), waking the host if
                   it's stopped. /host (resource usage) is queued only while the
                   host runs; otherwise it's answered here and wakes nothing.
  GET  /shortcut   For an iOS Shortcut / Siri. ?action=wake|status|sleep, with the
                   X-Wake-Token header.

Inline buttons (callback_query): "task:..." -> tasks.handle_callback (Confirm/Cancel);
"chat:..." -> handle_chat_callback (usage-limit fallback offered by the bridge).

Direct invocations (no URL):
  {"scheduled_task": ...}   EventBridge Scheduler firing a task (tasks.py)
  {"task_request": ...}     the host's agent-tasks tool (create/list/cancel)
  {"follow_up_chat_id": n}  async: report when the host is up
  {"ensure_running": true}  async: start the host once it has finished stopping

Secrets live in SSM SecureString parameters under SECRETS_PREFIX, created by
`make telegram-setup` / `make wake-shortcut`, never by Terraform.
"""

import hmac
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timezone

import boto3

INSTANCE_ID = os.environ["INSTANCE_ID"]
SECRETS_PREFIX = os.environ["SECRETS_PREFIX"].rstrip("/")
ALLOWED_USER_IDS = {s.strip() for s in os.environ.get("ALLOWED_USER_IDS", "").split(",") if s.strip()}
OPEN_URL = os.environ.get("OPEN_URL", "https://claude.ai/code")
HOST_LABEL = os.environ.get("HOST_LABEL", "agent host")
IDLE_STOP_MINUTES = int(os.environ.get("IDLE_STOP_MINUTES", "0") or 0)
CHAT_QUEUE_URL = os.environ.get("CHAT_QUEUE_URL", "")

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
lam = boto3.client("lambda")
sqs = boto3.client("sqs")

_secrets = {}
FUNCTION_ARN = ""  # set per invocation; scheduled tasks target this function


def secret(name):
    """SSM SecureString value, cached for the life of the execution environment."""
    if name not in _secrets:
        try:
            r = ssm.get_parameter(Name=f"{SECRETS_PREFIX}/{name}", WithDecryption=True)
            _secrets[name] = r["Parameter"]["Value"]
        except ssm.exceptions.ParameterNotFound:
            _secrets[name] = None
    return _secrets[name]


def same(a, b):
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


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
        text = f"{HOST_LABEL} is running (up {ago(i['LaunchTime'])}).\n{OPEN_URL}"
        if IDLE_STOP_MINUTES:
            text += f"\nIt stops itself after {IDLE_STOP_MINUTES} min without activity."
        return text
    return f"{HOST_LABEL} is {state}."


def do_wake():
    """Returns (reply, started). started=True means a follow-up should report readiness."""
    state = instance()["State"]["Name"]
    if state in ("running", "pending"):
        return do_status(), False
    if state == "stopping":
        return f"{HOST_LABEL} is still stopping. Try again in a minute.", False
    if state != "stopped":
        return f"{HOST_LABEL} is {state}; can't start it.", False
    ec2.start_instances(InstanceIds=[INSTANCE_ID])
    return f"Starting {HOST_LABEL}. It takes about a minute; I'll message you when it's up.", True


def do_sleep():
    state = instance()["State"]["Name"]
    if state in ("stopped", "stopping"):
        return f"{HOST_LABEL} is already {state}."
    ec2.stop_instances(InstanceIds=[INSTANCE_ID])
    return f"Stopping {HOST_LABEL}. Open sessions end; your login and workspaces are kept."


# --- Deploy ----------------------------------------------------------------
# /deploy <commit> [now] starts the deployer's CodeBuild project
# (terraform/modules/deployer), which reports the result in this chat.
# Only reachable from an allowlisted Telegram user: the host can invoke this
# Lambda, but not with the webhook secret.

DEPLOY_PROJECT = os.environ.get("DEPLOY_PROJECT", "")
DEPLOY_PARAMETERS = os.environ.get("DEPLOY_PARAMETERS", "")
DEPLOY_REPO = os.environ.get("DEPLOY_REPO", "")

DEPLOY_USAGE = (
    "/deploy <commit>  apply it; if the agent must restart, that waits until it's idle\n"
    "/deploy <commit> now  restart right away if the change needs it"
)


def last_deployed():
    try:
        return ssm.get_parameter(Name=f"{DEPLOY_PARAMETERS}/last-sha")["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return None


def do_deploy(text, chat_id):
    if not DEPLOY_PROJECT:
        return "Telegram deploys are off (telegram_deploy in terraform.tfvars)."
    args = text.split()[1:]
    if not args:
        last = last_deployed()
        lines = [f"Last Telegram deploy: {last[:7] if last else 'none yet'}"]
        if DEPLOY_REPO:
            base = f"https://github.com/{DEPLOY_REPO}"
            lines.append(f"Review: {base}/compare/{last}...main" if last else f"Review: {base}/commits/main")
        lines.append(DEPLOY_USAGE)
        return "\n".join(lines)
    sha = args[0].lower()
    now = args[1:] == ["now"]
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha) or (len(args) > 1 and not now):
        return DEPLOY_USAGE
    import botocore.exceptions
    try:
        boto3.client("codebuild").start_build(projectName=DEPLOY_PROJECT, environmentVariablesOverride=[
            {"name": "SHA", "value": sha, "type": "PLAINTEXT"},
            {"name": "NOW", "value": "1" if now else "0", "type": "PLAINTEXT"},
            {"name": "CHAT_ID", "value": str(chat_id), "type": "PLAINTEXT"},
        ])
    except botocore.exceptions.ClientError as e:
        if e.response["Error"]["Code"] == "AccountLimitExceededException":
            return "A deploy is already running. Wait for its result."
        raise
    when = "Restarts right away if needed." if now else "If the agent must restart, that waits until it's idle."
    return f"Deploying {sha[:7]}: plan, apply, update the host. {when} Result here in ~3-5 min."


# --- Telegram --------------------------------------------------------------

HELP = (
    "Just type to chat with the agent (it wakes the host if needed). "
    "To schedule something, just ask, e.g. \"every weekday at 9 summarize new commits\"; "
    "you'll get a Confirm button.\n\n"
    "/new [agent] [message]  start a fresh conversation\n"
    "/agent  current agent and conversation\n"
    "/jobs  background dev/review jobs (/job <id> details, /stopjob <id> cancel)\n"
    "/tasks  scheduled tasks\n"
    "/cancel <id>  delete a task\n"
    "/at in 2h: <prompt>  one-time task (also: tomorrow 18:00, 2026-12-01 09:00)\n"
    "/every weekday 09:00 until 2026-12-31: <prompt>  recurring task\n"
    "/wake  start the host\n"
    "/status  is it running?\n"
    "/host  RAM, disk, load, jobs and auto-stop (host must be running)\n"
    "/sleep  stop the host\n"
    "/deploy  ship a reviewed commit (if enabled)"
)

HOST_COMMANDS = {"wake", "up", "on", "status", "state", "sleep", "stop", "off", "start", "help", "deploy"}


def telegram_api(method, **params):
    token = secret("telegram-bot-token")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


def telegram_send(chat_id, text):
    telegram_api("sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True)


def telegram_reply(chat_id, text):
    # Telegram accepts a Bot API call as the webhook's response body, so a
    # reply needs no extra request (and no bot token).
    return http(200, json.dumps({"method": "sendMessage", "chat_id": chat_id, "text": text,
                                 "disable_web_page_preview": True}), "application/json")


def handle_telegram(event, headers):
    if not same(headers.get("x-telegram-bot-api-secret-token"), secret("telegram-webhook-secret")):
        return http(401, "unauthorized")
    update = json.loads(body_of(event) or "{}")
    if update.get("callback_query"):
        cq = update["callback_query"]
        if (cq.get("data") or "").startswith("chat:"):
            return handle_chat_callback(cq)
        import tasks
        return tasks.handle_callback(cq)
    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = str((msg.get("from") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return http(200, "ok")

    if user_id not in ALLOWED_USER_IDS:
        print(f"rejected telegram user {user_id}")
        return telegram_reply(chat_id, f"Not authorized. Your Telegram user ID is {user_id}.")

    cmd = text.split()[0].split("@")[0].lstrip("/").lower() if text.startswith("/") else ""
    import tasks
    if cmd in tasks.TASK_COMMANDS:
        return telegram_reply(chat_id, tasks.handle_command(cmd, text, chat_id, user_id))
    if cmd == "host":
        return host_report(chat_id, user_id, msg, text)
    if cmd not in HOST_COMMANDS:
        return forward_to_chat(chat_id, user_id, msg, text)
    if cmd in ("wake", "up", "on"):
        reply, started = do_wake()
        if started:
            invoke_self({"follow_up_chat_id": chat_id})
    elif cmd in ("status", "state"):
        reply = do_status()
    elif cmd in ("sleep", "stop", "off"):
        reply = do_sleep()
    elif cmd == "deploy":
        reply = do_deploy(text, chat_id)
    else:
        reply = HELP
    return telegram_reply(chat_id, reply)


def forward_to_chat(chat_id, user_id, msg, text):
    """Queue a chat message for the host's bridge; wake the host if it's down."""
    if not CHAT_QUEUE_URL:
        return telegram_reply(chat_id, HELP)
    note = queue_for_bridge({
        "chat_id": chat_id, "user_id": user_id, "text": text,
        "message_id": msg.get("message_id"), "date": msg.get("date"),
    })
    return telegram_reply(chat_id, note) if note else http(200, "ok")  # running: the bridge replies


def queue_for_bridge(body):
    """Sends body to the chat queue and makes sure the host will run. Returns a note for
    the user when the host isn't running yet, else None."""
    sqs.send_message(QueueUrl=CHAT_QUEUE_URL, MessageBody=json.dumps(body))
    state = instance()["State"]["Name"]
    if state == "running":
        return None
    if state == "stopped":
        ec2.start_instances(InstanceIds=[INSTANCE_ID])
        return f"{HOST_LABEL} was asleep; waking it. I'll answer in a minute or two."
    if state == "pending":
        return f"{HOST_LABEL} is starting; I'll answer shortly."
    if state == "stopping":
        invoke_self({"ensure_running": True})
        return f"{HOST_LABEL} is shutting down; I'll start it again right after and answer in a few minutes."
    return f"{HOST_LABEL} is {state}; your message is queued."


def handle_chat_callback(cq):
    """Buttons under the bridge's "<agent> hit its usage limit" message:
    chat:fallback:<agent>  queue a command for the bridge to continue with <agent>
    chat:wait              just acknowledge; the user sends the message again later"""
    user_id = str((cq.get("from") or {}).get("id", ""))
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    m = re.fullmatch(r"chat:(?:(fallback):([a-z0-9_-]{1,32})|(wait))", cq.get("data") or "")
    if user_id not in ALLOWED_USER_IDS or not m or not chat_id:
        telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text="Not allowed.")
        return http(200, "ok")
    if m[1] and not CHAT_QUEUE_URL:
        result = "Telegram chat isn't set up."
    elif m[1]:
        agent = m[2]
        note = queue_for_bridge({"chat_id": chat_id, "user_id": user_id, "text": "",
                                 "command": "fallback", "agent": agent,
                                 "message_id": msg.get("message_id"), "date": msg.get("date")})
        result = f"→ Continuing with {agent}…" + (f" {note}" if note else "")
    else:
        result = "OK, waiting. Send your message again after the reset."
    telegram_api("answerCallbackQuery", callback_query_id=cq.get("id"), text=result[:190])
    # Replace the buttons with the choice, so they can't be tapped twice.
    return http(200, json.dumps({"method": "editMessageText", "chat_id": chat_id,
                                 "message_id": msg.get("message_id"),
                                 "text": f"{msg.get('text', '')}\n\n{result}"}), "application/json")


def host_report(chat_id, user_id, msg, text):
    """/host: the bridge on the host answers it (it reads /proc there), but only a
    running host can. Don't queue it or wake the host just to report on it."""
    if not CHAT_QUEUE_URL:
        return telegram_reply(chat_id, "Telegram chat isn't set up, so the host can't report. Try /status.")
    state = instance()["State"]["Name"]
    if state != "running":
        hint = "it's starting; try /host in a minute" if state == "pending" else "/wake to start it"
        return telegram_reply(chat_id, f"{HOST_LABEL} is {state}; {hint}.")
    sqs.send_message(QueueUrl=CHAT_QUEUE_URL, MessageBody=json.dumps({
        "chat_id": chat_id, "user_id": user_id, "text": text,
        "message_id": msg.get("message_id"), "date": msg.get("date"),
    }))
    return http(200, "ok")  # the bridge replies within seconds, even mid agent turn


def invoke_self(payload):
    lam.invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"], InvocationType="Event",
               Payload=json.dumps(payload).encode())


def ensure_running():
    """Start the host, waiting out a shutdown in progress first (async path, up to ~4 min)."""
    state = instance()["State"]["Name"]
    if state == "stopping":
        ec2.get_waiter("instance_stopped").wait(InstanceIds=[INSTANCE_ID],
                                                WaiterConfig={"Delay": 5, "MaxAttempts": 48})
        state = "stopped"
    if state == "stopped":
        ec2.start_instances(InstanceIds=[INSTANCE_ID])
        print("started host")


def handle_scheduled(task):
    """EventBridge Scheduler fired a task: queue its prompt, then make sure the host runs."""
    sqs.send_message(QueueUrl=CHAT_QUEUE_URL, MessageBody=json.dumps({
        "chat_id": task["chat_id"], "user_id": task.get("user_id"), "text": task["prompt"],
        "task": {"id": task["id"], "agent": task.get("agent"), "summary": task.get("summary")},
    }))
    print(f"queued task {task['id']}")
    ensure_running()


def follow_up(chat_id):
    """Async: wait for the instance to run, then tell the user where to go."""
    try:
        ec2.get_waiter("instance_running").wait(
            InstanceIds=[INSTANCE_ID], WaiterConfig={"Delay": 5, "MaxAttempts": 36})
    except Exception as e:  # noqa: BLE001
        telegram_send(chat_id, f"{HOST_LABEL} didn't reach 'running' ({e}). Try /status.")
        return
    # The agent service needs a little longer to boot and reconnect.
    time.sleep(40)
    telegram_send(chat_id, f"{HOST_LABEL} is up. Remote Control should be connected now:\n{OPEN_URL}")


# --- Shortcut --------------------------------------------------------------

def handle_shortcut(event, headers):
    if not same(headers.get("x-wake-token"), secret("wake-token")):
        return http(401, "unauthorized")
    action = ((event.get("queryStringParameters") or {}).get("action") or "status").lower()
    if action == "wake":
        reply, _ = do_wake()
    elif action == "sleep":
        reply = do_sleep()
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
    global FUNCTION_ARN
    FUNCTION_ARN = context.invoked_function_arn.split(":function:")[0] + ":function:" + \
        context.function_name if context else FUNCTION_ARN
    if "follow_up_chat_id" in event:
        follow_up(event["follow_up_chat_id"])
        return None
    if "ensure_running" in event:
        ensure_running()
        return None
    if "scheduled_task" in event:
        handle_scheduled(event["scheduled_task"])
        return None
    if "task_request" in event:
        import tasks
        return tasks.handle_request(event["task_request"])
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    path = event.get("rawPath", "/").rstrip("/")
    try:
        if path == "/telegram":
            return handle_telegram(event, headers)
        if path == "/shortcut":
            return handle_shortcut(event, headers)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e!r}")
        # 200 for Telegram so it doesn't retry the same update forever.
        return http(200 if path == "/telegram" else 500, "error")
    return http(404, "not found")
