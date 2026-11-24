#!/usr/bin/env python3
"""Telegram chat bridge (runs on the host as the agent user, via systemd).

Long-polls the SQS queue that the wake-bot Lambda fills with Telegram messages,
runs the chosen agent headless, and replies through the Bot API. Outbound
traffic only; no inbound ports.

Each Telegram chat has a current agent (any provider whose provider.sh defines
provider_chat) and a conversation ID, so follow-up messages continue the same
conversation until /new.

Scheduled tasks arrive on the same queue with a "task" field; each run gets a
fresh conversation with the task's agent and the reply is labeled with the task.

provider_chat contract (in host/providers/<name>/provider.sh):
  provider_chat [CONVERSATION_ID]   message on stdin; prints one JSON line:
                                    {"session_id": "...", "text": "...", "error": null|"..."}
  Environment it gets:
    RA_INSTRUCTIONS   extra instructions for the agent (lib/agent-tasks.md, filled in);
                      pass them however the CLI supports (system prompt, instructions file)
    RA_CHAT_ID, RA_USER_ID, RA_AGENT   used by the agent-tasks tool
"""

import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

import boto3

RA_ROOT = pathlib.Path(__file__).resolve().parent.parent
RA_NAME = os.environ.get("RA_NAME", "remote-agent")
HOST_CONFIG = pathlib.Path("/etc/remote-agent/config.json")
STATE_FILE = pathlib.Path.home() / ".local/state/remote-agent/telegram-chats.json"
RUN_TIMEOUT = 30 * 60
TG_LIMIT = 4000  # Telegram caps messages at 4096 characters
INSTRUCTIONS = RA_ROOT / "lib/agent-tasks.md"
TIMEZONE = "UTC"  # replaced from the chat config at startup

ssm = boto3.client("ssm")
sqs = boto3.client("sqs")


def log(msg):
    print(msg, flush=True)


def load_chat_config():
    try:
        v = ssm.get_parameter(Name=f"/{RA_NAME}/chat")["Parameter"]["Value"]
    except ssm.exceptions.ParameterNotFound:
        return None
    return json.loads(v)


def default_agent():
    try:
        return json.loads(HOST_CONFIG.read_text()).get("provider") or "claude"
    except (OSError, ValueError):
        return "claude"


def chat_agents():
    """Providers that implement provider_chat."""
    found = []
    for p in sorted((RA_ROOT / "providers").glob("*/provider.sh")):
        if re.search(r"^provider_chat\(\)", p.read_text(), re.M):
            found.append(p.parent.name)
    return found


# --- State -------------------------------------------------------------------

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


# --- Telegram ----------------------------------------------------------------

class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method, **params):
        req = urllib.request.Request(f"{self.base}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req, timeout=20).read())
        except Exception as e:  # noqa: BLE001
            log(f"telegram {method} failed: {e}")
            return None

    def send(self, chat_id, text, reply_to=None):
        text = text.strip() or "(empty reply)"
        for i in range(0, len(text), TG_LIMIT):
            params = {"chat_id": chat_id, "text": text[i:i + TG_LIMIT], "disable_web_page_preview": True}
            if reply_to and i == 0:
                params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            self.call("sendMessage", **params)

    def typing_while(self, chat_id, stop):
        while not stop.wait(0):
            self.call("sendChatAction", chat_id=chat_id, action="typing")
            stop.wait(4.5)


# --- Agent -------------------------------------------------------------------

def instructions():
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(TIMEZONE))
    except Exception:  # noqa: BLE001
        now = datetime.now()
    return (INSTRUCTIONS.read_text().replace("{TIMEZONE}", TIMEZONE)
            .replace("{NOW}", now.strftime("%A %Y-%m-%d %H:%M")))


def run_agent(agent, session, text, chat_id=None, user_id=None):
    script = (
        "set -euo pipefail; "
        f". '{RA_ROOT}/lib/common.sh'; . '{RA_ROOT}/providers/{agent}/provider.sh'; "
        'cd ~; provider_chat "$1"'
    )
    try:
        env = dict(os.environ, RA_INSTRUCTIONS=instructions(), RA_AGENT=agent,
                   RA_CHAT_ID=str(chat_id or ""), RA_USER_ID=str(user_id or ""))
        p = subprocess.run(["bash", "-c", script, "_", session or ""], input=text, capture_output=True,
                           text=True, timeout=RUN_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return None, f"{agent} took longer than {RUN_TIMEOUT // 60} min and was stopped."
    lines = [ln for ln in p.stdout.strip().splitlines() if ln.startswith("{")]
    if not lines:
        tail = (p.stderr or p.stdout).strip()[-800:]
        return None, f"{agent} failed (exit {p.returncode}):\n{tail}"
    out = json.loads(lines[-1])
    if out.get("error"):
        return out.get("session_id"), f"{agent} error: {out['error']}"
    return out.get("session_id"), out.get("text") or ""


# --- Messages ----------------------------------------------------------------

def handle(tg, allowed, state, msg):
    chat_id, text = msg["chat_id"], (msg.get("text") or "").strip()
    if str(msg.get("user_id")) not in allowed:
        log(f"ignored message from user {msg.get('user_id')}")
        return
    key = str(chat_id)
    chat = state.setdefault(key, {"agent": default_agent(), "session": None})
    agents = chat_agents()

    task = msg.get("task")
    if task:
        run_task(tg, agents, msg, task)
        return

    command = text.startswith("/")
    if re.match(r"^/new(@\w+)?(\s|$)", text):
        # /new [agent] [message]: the first word picks the agent only if it names one.
        rest = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
        first = rest.split(None, 1)[0].lower() if rest else ""
        if first in agents:
            want, rest = first, rest[len(first):].strip()
        else:
            want = chat["agent"] if chat["agent"] in agents else default_agent()
        chat = state[key] = {"agent": want, "session": None}
        save_state(state)
        if not rest:
            tg.send(chat_id, f"New conversation with {want}.")
            return
        text, command = rest, False
    if command and re.match(r"^/(jobs|job|stopjob)(@\w+)?(\s|$)", text):
        tg.send(chat_id, job_command(text))
        return
    if command and text.startswith("/agent"):
        tg.send(chat_id, f"Agent: {chat['agent']}\nConversation: {chat['session'] or '(new)'}\n"
                         f"Available: {', '.join(agents) or 'none'}\nSwitch with /new <agent>.")
        return
    if command:
        tg.send(chat_id, "Unknown command. Send /help.")
        return
    if chat["agent"] not in agents:
        tg.send(chat_id, f"Agent '{chat['agent']}' can't chat. Use /new with one of: {', '.join(agents)}")
        return

    stop = threading.Event()
    threading.Thread(target=tg.typing_while, args=(chat_id, stop), daemon=True).start()
    try:
        session, reply = run_agent(chat["agent"], chat["session"], text, chat_id, msg.get("user_id"))
    finally:
        stop.set()
    if session:
        chat["session"] = session
        save_state(state)
    tg.send(chat_id, reply, reply_to=msg.get("message_id"))


def job_command(text):
    """/jobs, /job <id>, /stopjob <id>: background dev jobs (lib/dev_jobs.py)."""
    import dev_jobs  # same directory; imported lazily so a job-module bug can't stop chat
    parts = text.split()
    cmd = parts[0].split("@")[0]
    try:
        if cmd == "/jobs":
            return dev_jobs.jobs_summary()
        if len(parts) < 2:
            return f"Usage: {cmd} <job id> (see /jobs)"
        if cmd == "/job":
            return dev_jobs.describe(dev_jobs.load_job(parts[1]), verbose=True)
        return dev_jobs.request_cancel(parts[1])
    except (ValueError, FileNotFoundError):
        return f"No job '{parts[1]}'. See /jobs."


def run_task(tg, agents, msg, task):
    """A scheduled task fired: fresh conversation with the task's agent, labeled reply."""
    chat_id = msg["chat_id"]
    label = f"⏰ {task.get('id')} · {task.get('summary') or ''}".strip(" ·")
    agent = task.get("agent") or default_agent()
    if agent not in agents:
        tg.send(chat_id, f"{label}\n\nCan't run: agent '{agent}' isn't available here ({', '.join(agents)}).")
        return
    log(f"running task {task.get('id')} with {agent}")
    _, reply = run_agent(agent, None, msg.get("text") or "", chat_id, msg.get("user_id"))
    tg.send(chat_id, f"{label}\n\n{reply}")


def main():
    global TIMEZONE
    cfg = load_chat_config()
    if not cfg:
        log(f"no /{RA_NAME}/chat parameter (wake bot not deployed); idling")
        time.sleep(600)
        return 0
    TIMEZONE = cfg.get("timezone") or "UTC"
    token = ssm.get_parameter(Name=cfg["bot_token_parameter"], WithDecryption=True)["Parameter"]["Value"]
    tg = Telegram(token)
    allowed = {str(u) for u in cfg.get("telegram_user_ids", [])}
    state = load_state()
    log(f"bridge up: queue {cfg['queue_url']}, agents {chat_agents()}, default {default_agent()}")

    refreshed = time.monotonic()
    while True:
        # Pick up allowlist changes from `make apply` without a restart.
        if time.monotonic() - refreshed > 300:
            allowed = {str(u) for u in (load_chat_config() or cfg).get("telegram_user_ids", [])}
            refreshed = time.monotonic()
        r = sqs.receive_message(QueueUrl=cfg["queue_url"], MaxNumberOfMessages=1, WaitTimeSeconds=20)
        for m in r.get("Messages", []):
            # Delete first: a crash mid-run shouldn't replay the prompt to the agent.
            sqs.delete_message(QueueUrl=cfg["queue_url"], ReceiptHandle=m["ReceiptHandle"])
            try:
                handle(tg, allowed, state, json.loads(m["Body"]))
            except Exception as e:  # noqa: BLE001
                log(f"error handling message: {e!r}")


if __name__ == "__main__":
    sys.exit(main())
