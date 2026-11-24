"""Wake bot: start/stop/inspect the agent host from a phone.

Two entry points on one Lambda Function URL:
  POST /telegram   Telegram webhook. Checked with the webhook secret header and an
                   allowlist of Telegram user IDs. Replies in the webhook response.
  GET  /shortcut   For an iOS Shortcut / Siri. ?action=wake|status|sleep, with the
                   X-Wake-Token header.

Secrets live in SSM SecureString parameters under SECRETS_PREFIX, created by
`make telegram-setup` / `make wake-shortcut`, never by Terraform.
"""

import hmac
import json
import os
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

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
lam = boto3.client("lambda")

_secrets = {}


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


# --- Telegram --------------------------------------------------------------

HELP = (
    "Commands:\n"
    "/wake  start the host\n"
    "/status  is it running?\n"
    "/sleep  stop the host"
)


def telegram_send(chat_id, text):
    token = secret("telegram-bot-token")
    body = json.dumps({"chat_id": chat_id, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=10).read()


def telegram_reply(chat_id, text):
    # Telegram accepts a Bot API call as the webhook's response body, so a
    # reply needs no extra request (and no bot token).
    return http(200, json.dumps({"method": "sendMessage", "chat_id": chat_id, "text": text,
                                 "disable_web_page_preview": True}), "application/json")


def handle_telegram(event, headers):
    if not same(headers.get("x-telegram-bot-api-secret-token"), secret("telegram-webhook-secret")):
        return http(401, "unauthorized")
    update = json.loads(body_of(event) or "{}")
    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    user_id = str((msg.get("from") or {}).get("id", ""))
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return http(200, "ok")

    if user_id not in ALLOWED_USER_IDS:
        print(f"rejected telegram user {user_id}")
        return telegram_reply(chat_id, f"Not authorized. Your Telegram user ID is {user_id}.")

    cmd = text.split()[0].split("@")[0].lstrip("/").lower()
    if cmd in ("wake", "up", "on"):
        reply, started = do_wake()
        if started:
            lam.invoke(FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"], InvocationType="Event",
                       Payload=json.dumps({"follow_up_chat_id": chat_id}).encode())
    elif cmd in ("status", "state"):
        reply = do_status()
    elif cmd in ("sleep", "stop", "off"):
        reply = do_sleep()
    else:
        reply = HELP
    return telegram_reply(chat_id, reply)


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


def handler(event, _context):
    if "follow_up_chat_id" in event:
        follow_up(event["follow_up_chat_id"])
        return None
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
