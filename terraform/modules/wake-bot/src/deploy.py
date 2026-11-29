"""Telegram /deploy: start the deployer's CodeBuild project (terraform/modules/deployer),
which reports the result in this chat.

  /deploy               shows main's head and what's new since the last Telegram deploy,
                        with "🚀 Deploy <short>" / "… now" buttons bound to that exact SHA
  /deploy <sha> [now]   deploys that commit directly
  button tap            callback_data "deploy:<40-hex sha>[:now]" (64-byte limit: fits)

Only allowlisted Telegram users get here (handler checks messages; handle_callback
checks taps). The host can invoke this Lambda, but not with the webhook secret.

GitHub access (main's head, the compare list) uses the host's fine-grained PR token
from SSM (GITHUB_TOKEN_PARAMETER), read-only use. Without it, or if GitHub fails,
/deploy falls back to the plain reply (last deploy + review link, no buttons).
"""

import html
import json
import os
import re
import urllib.request

import boto3

import handler as h
from tgfmt import kept_bold, notice

DEPLOY_PROJECT = os.environ.get("DEPLOY_PROJECT", "")
DEPLOY_PARAMETERS = os.environ.get("DEPLOY_PARAMETERS", "")
DEPLOY_REPO = os.environ.get("DEPLOY_REPO", "")
GITHUB_TOKEN_PARAMETER = os.environ.get("GITHUB_TOKEN_PARAMETER", "")
BRANCH = "main"
MAX_SUBJECTS = 10

USAGE = (
    "/deploy <commit>  apply it; if the agent must restart, that waits until it's idle\n"
    "/deploy <commit> now  restart right away if the change needs it"
)
CALLBACK_RE = re.compile(r"deploy:([0-9a-f]{40})(:now)?")

_token = {}


# --- GitHub ----------------------------------------------------------------

def github_token():
    """The host's PR token (SSM SecureString), cached per execution environment. None if absent
    (not cached, so a token stored later works without a cold start)."""
    if "v" not in _token:
        if not GITHUB_TOKEN_PARAMETER:
            return None
        try:
            r = h.ssm.get_parameter(Name=GITHUB_TOKEN_PARAMETER, WithDecryption=True)
        except h.ssm.exceptions.ParameterNotFound:
            return None
        _token["v"] = r["Parameter"]["Value"]
    return _token["v"]


def github_get(path, token):
    req = urllib.request.Request(f"https://api.github.com/repos/{DEPLOY_REPO}/{path}", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "remote-agent-wake-bot",
    })
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def main_head(token):
    """(sha, subject) of main's head."""
    c = github_get(f"commits/{BRANCH}", token)
    return c["sha"], subject(c)


def subject(commit):
    s = (commit.get("commit") or {}).get("message", "").split("\n", 1)[0].strip()
    return s if len(s) <= 80 else s[:79] + "…"


# --- /deploy ---------------------------------------------------------------

def last_deployed():
    try:
        return h.ssm.get_parameter(Name=f"{DEPLOY_PARAMETERS}/last-sha")["Parameter"]["Value"]
    except h.ssm.exceptions.ParameterNotFound:
        return None


def review_link(last, head=BRANCH):
    base = f"https://github.com/{DEPLOY_REPO}"
    return f"{base}/compare/{last}...{head}" if last else f"{base}/commits/{head}"


def plain_reply(last, reason=None):
    """Today's reply: no GitHub lookup, no buttons."""
    return notice("🚀 Deploy", ("Last deploy", last[:7] if last else "none yet"),
                  ("Review", review_link(last) if DEPLOY_REPO else None), USAGE,
                  reason and f"No deploy buttons: {reason}.")


def buttons(sha):
    short = sha[:7]
    return {"inline_keyboard": [[
        {"text": f"Deploy {short}", "callback_data": f"deploy:{sha}"},
        {"text": f"Deploy {short} Now", "callback_data": f"deploy:{sha}:now"},
    ]]}


def main_reply(last, token):
    """(html_text, reply_markup) for main's head. Raises on any GitHub error."""
    sha, subj = main_head(token)
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("unexpected SHA from GitHub")
    e = html.escape
    lines = ["🚀 <b>Deploy main</b>", f"Main: <b>{sha[:7]}</b> {e(subj)}", f"Commit: <code>{sha}</code>",
             f"Last deploy: {e(last[:7]) if last else 'none yet'}", ""]
    if not last:
        lines.append("No Telegram deploy yet.")
    elif last == sha:
        lines.append("Nothing new since the last deploy.")
    else:
        cmp = github_get(f"compare/{last}...{sha}", token)
        commits = cmp.get("commits") or []
        n = cmp.get("ahead_by", len(commits))
        status = cmp.get("status")
        if status in ("behind", "diverged"):
            lines.append(f"⚠️ The last deploy ({e(last[:7])}) isn't an ancestor of main ({status}).")
        lines.append(f"{n} commit{'' if n == 1 else 's'} since the last deploy:")
        for c in reversed(commits[-MAX_SUBJECTS:]):  # newest first
            lines.append(f"• {e(subject(c))}")
        if n > MAX_SUBJECTS:
            lines.append(f"…and {n - MAX_SUBJECTS} more")
    lines.append(f"Review: {e(review_link(last, sha))}")
    return "\n".join(lines), buttons(sha)


def do_deploy(text, chat_id):
    """/deploy [<sha> [now]]: returns a webhook response."""
    if not DEPLOY_PROJECT:
        return h.telegram_reply(chat_id, notice("⚠️ Telegram deploys are off", "Turn on telegram_deploy in terraform.tfvars."))
    args = text.split()[1:]
    if not args:
        return h.telegram_reply(chat_id, **deploy_overview())
    sha = args[0].lower()
    now = args[1:] == ["now"]
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha) or (len(args) > 1 and not now):
        return h.telegram_reply(chat_id, notice("ℹ️ /deploy", USAGE))
    _, reply = start_build(sha, now, chat_id)
    return h.telegram_reply(chat_id, reply)


def deploy_overview():
    """kwargs for telegram_reply: the main-head reply with buttons, or the plain fallback."""
    last = last_deployed()
    if not DEPLOY_REPO:
        return {"text": plain_reply(last, "github_repo isn't set")}
    try:
        token = github_token()
    except Exception as e:  # noqa: BLE001
        print(f"github token: {e!r}")
        token, reason = None, "can't read the GitHub token"
    else:
        reason = "no GitHub token (make github-pr-token)"
    if not token:
        return {"text": plain_reply(last, reason)}
    try:
        text, markup = main_reply(last, token)
    except Exception as e:  # noqa: BLE001
        print(f"github lookup: {e!r}")
        return {"text": plain_reply(last, f"GitHub lookup failed ({type(e).__name__})")}
    return {"text": text, "parse_mode": "HTML", "reply_markup": markup}


def start_build(sha, now, chat_id):
    """Start the deploy build. Returns (started, reply)."""
    try:
        boto3.client("codebuild").start_build(projectName=DEPLOY_PROJECT, environmentVariablesOverride=[
            {"name": "SHA", "value": sha, "type": "PLAINTEXT"},
            {"name": "NOW", "value": "1" if now else "0", "type": "PLAINTEXT"},
            {"name": "CHAT_ID", "value": str(chat_id), "type": "PLAINTEXT"},
        ])
    except Exception as e:  # botocore ClientError; not imported so tests run without botocore
        if (getattr(e, "response", None) or {}).get("Error", {}).get("Code") == "AccountLimitExceededException":
            return False, notice("⏳ A deploy is already running", "Wait for its result.")
        raise
    when = "Restarts right away if needed." if now else "If the agent must restart, that waits until it's idle."
    return True, notice(f"🚀 Deploying {sha[:7]}", "Plan, apply, update the host.", when, "Result here in ~3-5 min.")


# --- Button tap --------------------------------------------------------------

def handle_callback(cq):
    """🚀 Deploy buttons: deploy exactly the SHA the button was made for."""
    user_id = str((cq.get("from") or {}).get("id", ""))
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    m = CALLBACK_RE.fullmatch(cq.get("data") or "")
    if user_id not in h.ALLOWED_USER_IDS or not m or not chat_id:
        print(f"rejected deploy callback from {user_id}")
        h.answer_callback(cq, "Not allowed.")
        return h.http(200, "ok")
    if not DEPLOY_PROJECT:
        h.answer_callback(cq, "⚠️ Telegram deploys are off")
        return h.http(200, "ok")
    sha, now = m[1], bool(m[2])
    started, result = start_build(sha, now, chat_id)
    if started and not is_main_head(sha):
        result = f"{result}\n⚠️ {sha[:7]} is older than main's head: this rolls back to it."
    h.answer_callback(cq, result.split("\n")[0])
    if not started:
        return h.http(200, "ok")  # keep the buttons for a retry
    # Editing without reply_markup removes the buttons, so the message can't be tapped twice.
    return h.http(200, json.dumps({"method": "editMessageText", "chat_id": chat_id,
                                   "message_id": msg.get("message_id"), "disable_web_page_preview": True,
                                   "entities": kept_bold(msg),
                                   "text": f"{msg.get('text', '')}\n\n{result}"[:4096]}), "application/json")


def is_main_head(sha):
    """One GitHub call; True when unknown, so a failed lookup never blocks or alarms."""
    try:
        token = github_token()
        return not token or main_head(token)[0] == sha
    except Exception as e:  # noqa: BLE001
        print(f"main head check: {e!r}")
        return True
