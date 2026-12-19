"""Telegram /deploy: start the deployer's CodeBuild project (terraform/modules/deployer),
which reports the result in this chat.

  /deploy               shows main's head and what's new since the last Telegram deploy, what the
                        deploy restarts and whether "now" is worth it (restarts.py), with
                        "🚀 Deploy <short>" / "… now" buttons bound to that exact SHA
  /deploy <sha> [now]   deploys that commit directly
  button tap            card action "deploy", action d (when idle) or n (now), request id the 40-hex sha,
                        token the MAC (cards.py; Telegram's callback data limit of 64 bytes fits it)

Only allowlisted Telegram users get here (handler checks messages; handle_callback
checks taps). The host can invoke this Lambda, but not with the webhook secret.

The agent holds the bot token, so it could put a deploy button for any SHA under any bot message
(by editing a card's buttons), labelled anything. So the Lambda binds its buttons to itself: <mac> is
an HMAC-SHA256 of "<sha>[:now]" and the complete overview text under the webhook secret (Lambda-only: the host role is denied it,
chat.tf), base64url, cut to 12 characters (72 bits; every guess costs the owner a tap). A tap is
accepted only with a valid MAC, a label that is exactly that button's ("Deploy <short>" / "… Now")
and a message that is a /deploy overview for that SHA. Buttons from before a webhook secret
rotation stop working: send /deploy again.

The overview warns about commits on main's first-parent line that GitHub didn't make (pushed, not
merged): the deployer refuses them (terraform/modules/deployer/check-commits.sh decides; this is a hint).
If main no longer contains the last deploy (rewritten: compare says behind/diverged, or GitHub doesn't know
last-sha any more), the deployer refuses every Telegram deploy, so the overview says so and has no buttons.

GitHub access (main's head, the compare list) uses the host's fine-grained PR token
from SSM (GITHUB_TOKEN_PARAMETER), read-only use. Without it, or if GitHub fails,
/deploy falls back to the plain reply (last deploy + review link, no buttons).

Activity log: every start (command or tap, with the SHA and whether it rolls back) and every refused tap is
recorded here; the deployer's build records the result (deploy.sh), and the host its own update/rollback.
All of them use the commit's full 40-hex SHA as the request id, so they line up (activity merge, the host's
chat_decisions): /deploy <short> is resolved to the full SHA on GitHub first (full_sha) and the build gets
the full one. Only when GitHub can't be asked (no token, GitHub down) does a short SHA go through as typed
(the build still resolves it; details "resolved": false says the ids won't match).
"""

import json
import os
import re
import unicodedata
import urllib.error
import urllib.request

import boto3

import activity
import cards
import handler as h
import owner_decision
import restarts
from tgfmt import notice

DEPLOY_PROJECT = os.environ.get("DEPLOY_PROJECT", "")
DEPLOY_PARAMETERS = os.environ.get("DEPLOY_PARAMETERS", "")
DEPLOY_REPO = os.environ.get("DEPLOY_REPO", "")
GITHUB_TOKEN_PARAMETER = os.environ.get("GITHUB_TOKEN_PARAMETER", "")
AGENT_PROVIDER = os.environ.get("AGENT_PROVIDER", "")  # whose provider.sh restarts the agent (restarts.py)
BRANCH = "main"
MAX_SUBJECTS = 10

USAGE = (
    "/deploy <commit>  apply it; if the agent must restart, that waits until it's idle\n"
    "/deploy <commit> now  restart right away if the change needs it"
)
SHA_RE = re.compile(r"[0-9a-f]{40}")
MAC_RE = re.compile(owner_decision.DEPLOY_SIGNATURE)
NOW_ACTIONS = {"d": False, "n": True}  # card action -> deploy now
OVERVIEW_TITLE = "🚀 Deploy main"

_token = {}


# --- GitHub ----------------------------------------------------------------

def github_token():
    """The host's PR token (SSM SecureString), cached per execution environment. None if absent
    (not cached, so a token stored later works without a cold start)."""
    if "v" not in _token:
        if not GITHUB_TOKEN_PARAMETER:
            return None
        value = h.ssm_value(GITHUB_TOKEN_PARAMETER)
        if value is None:
            return None
        _token["v"] = value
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
    s = "".join("�" if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in s)
    return s if len(s) <= 80 else s[:79] + "…"


# --- /deploy ---------------------------------------------------------------

def last_deployed():
    return h.ssm_value(f"{DEPLOY_PARAMETERS}/last-sha", decrypt=False)


def review_link(last, head=BRANCH):
    base = f"https://github.com/{DEPLOY_REPO}"
    return f"{base}/compare/{last}...{head}" if last else f"{base}/commits/{head}"


def plain_reply(last, reason=None):
    """Today's reply: no GitHub lookup, no buttons."""
    return notice("🚀 Deploy", ("Last deploy", last[:7] if last else "none yet"),
                  ("Review", review_link(last) if DEPLOY_REPO else None), USAGE,
                  reason and f"No deploy buttons: {reason}.")


def label(sha, now):
    return f"Deploy {sha[:7]}{' Now' if now else ''}"


def buttons(sha, key, text=""):
    """The card's one row: Deploy and Deploy Now for sha, each bound to it by its MAC."""
    return (tuple(cards.Action(label(sha, now), "deploy", action, sha,
                               owner_decision.sign("deploy", key.encode(), {"sha": sha, "now": now, "text": text}))
                  for action, now in NOW_ACTIONS.items()),)


def main_reply(last, token, key):
    """(plain text, card action rows) for main's head, buttons signed with key (() when main was rewritten:
    the deployer would refuse them). Raises on any other GitHub error."""
    sha, subj = main_head(token)
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("unexpected SHA from GitHub")
    lines = [OVERVIEW_TITLE, f"Main: {sha[:7]}", f"Last deploy: {last[:7] if last else 'none yet'}",
             f"Repo: {DEPLOY_REPO}", "Deploy applies infrastructure changes and updates the host."]
    detail = [f"Commit: {sha}", f"Subject (unverified): {subj}"]
    if not last:
        lines.append("No Telegram deploy yet.")
    elif last == sha:
        lines.append("Nothing new since the last deploy.")
        lines += [f"{k}: {v}" for k, v in restarts.forecast([], AGENT_PROVIDER)]
    else:
        try:
            cmp = github_get(f"compare/{last}...{sha}", token)
        except urllib.error.HTTPError as err:
            if err.code != 404:  # 404: GitHub doesn't know last-sha any more
                raise
            cmp = {"status": "gone"}
        if cmp.get("status") in ("behind", "diverged", "gone"):
            # check-commits.sh refuses every deploy until main contains last-sha again: no buttons.
            lines += [f"⚠️ Main was rewritten: it no longer contains the last deploy ({last[:7]}).",
                      "/deploy will refuse it. Review main, then deploy from the laptop (make deploy) "
                      "and run make deploy-mark SHA=<sha>.",
                      f"Review: {review_link(None, sha)}"]
            return "\n".join(lines), ()
        commits = cmp.get("commits") or []
        n = cmp.get("ahead_by", len(commits))
        lines.append(f"{n} commit{'' if n == 1 else 's'} since the last deploy.")
        for c in reversed(commits[-MAX_SUBJECTS:]):  # newest first
            detail.append(f"• {subject(c)}")
        if n > min(len(commits), MAX_SUBJECTS):
            detail.append(f"…and {n - min(len(commits), MAX_SUBJECTS)} more")
        files = cmp.get("files") or []
        paths = [p for f in files for p in (f.get("filename"), f.get("previous_filename")) if p]
        lines += [f"{k}: {v}" for k, v in
                  restarts.forecast(paths, AGENT_PROVIDER, complete=len(files) < restarts.GITHUB_FILES_MAX)]
        unmerged = not_merged_on_github(commits, sha)
        if unmerged:
            lines.append(f"⚠️ Not merged on GitHub: {', '.join(c[:7] for c in unmerged[:5])}"
                         f"{'…' if len(unmerged) > 5 else ''}. The deploy will refuse "
                         f"{'it' if len(unmerged) == 1 else 'them'}.")
    detail.append(f"Review: {review_link(last, sha)}")
    text = "\n".join([*lines, "── Details ──", *detail])
    return text, buttons(sha, key, text)


def not_merged_on_github(commits, head):
    """SHAs on head's first-parent line (within the compare list) that GitHub didn't make: committer
    not noreply@github.com or no verified signature. A hint only; the deployer's check-commits.sh
    decides, offline against the pinned web-flow keys."""
    by_sha = {c.get("sha"): c for c in commits}
    out, sha = [], head
    while sha in by_sha:
        c = by_sha.pop(sha)
        info = c.get("commit") or {}
        if not ((info.get("verification") or {}).get("verified")
                and (info.get("committer") or {}).get("email") == "noreply@github.com"):
            out.append(sha)
        sha = ((c.get("parents") or [{}])[0]).get("sha")
    return out


def do_deploy(text, chat_id):
    """/deploy [<sha> [now]]: returns a webhook response."""
    if not DEPLOY_PROJECT:
        return cards.answer(chat_id, notice("⚠️ Telegram deploys are off", "Turn on telegram_deploy in terraform.tfvars."))
    args = text.split()[1:]
    if not args:
        return cards.reply(deploy_overview(chat_id))
    sha = args[0].lower()
    now = args[1:] == ["now"]
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha) or (len(args) > 1 and not now):
        return cards.answer(chat_id, notice("ℹ️ /deploy", USAGE))
    full, missing = full_sha(sha)
    if missing:
        record(sha, now, "refused", "command", reason="commit not found on GitHub")
        return cards.answer(chat_id, notice("❌ Not deployed", ("Commit", sha),
                                            ("Reason", "not found on GitHub (or the short SHA is ambiguous)"),
                                            "Send /deploy for main's head."))
    extra = {} if full else {"resolved": False}
    _, reply = start_build(full or sha, now, chat_id, via="command", **extra)
    return cards.answer(chat_id, reply)


def full_sha(sha):
    """(the full 40-hex SHA of a commit typed as 7-40 hex, missing): (full, False) from GitHub; (None, True)
    when GitHub says there's no such commit (or a short SHA matches several); (None, False) when GitHub can't
    be asked (no repo or token, a network error): the caller goes on with the SHA as typed."""
    if re.fullmatch(r"[0-9a-f]{40}", sha):
        return sha, False
    if not DEPLOY_REPO:
        return None, False
    try:
        token = github_token()
        if not token:
            return None, False
        got = str(github_get(f"commits/{sha}", token).get("sha") or "")
    except urllib.error.HTTPError as e:
        if e.code in (404, 422):
            return None, True
        print(f"resolve {sha}: {e!r}")
        return None, False
    except Exception as e:  # noqa: BLE001 (SSM, network: deploy anyway, the build resolves it)
        print(f"resolve {sha}: {e!r}")
        return None, False
    if re.fullmatch(r"[0-9a-f]{40}", got) and got.startswith(sha):
        return got, False
    return None, True


def deploy_overview(chat_id):
    """The /deploy reply card: main's head with buttons, or the plain fallback."""
    last = last_deployed()

    def plain(reason):
        return cards.Card(chat_id, plain_reply(last, reason), style=cards.TITLED)

    if not DEPLOY_REPO:
        return plain("github_repo isn't set")
    try:
        token = github_token()
    except Exception as e:  # noqa: BLE001
        print(f"github token: {e!r}")
        token, reason = None, "can't read the GitHub token"
    else:
        reason = "no GitHub token (make github-pr-token)"
    if not token:
        return plain(reason)
    key = h.secret("telegram-webhook-secret")
    if not key:
        return plain("no webhook secret to sign the buttons (make telegram-setup)")
    try:
        text, rows = main_reply(last, token, key)
    except Exception as e:  # noqa: BLE001
        print(f"github lookup: {e!r}")
        return plain(f"GitHub lookup failed ({type(e).__name__})")
    return cards.Card(chat_id, text, rows, cards.TITLED, cards.detail_section(text))


def record(sha, now, outcome, via, **details):
    activity.record("deploy", "deploy", outcome, sha, subject=f"{sha[:7]}{' now' if now else ''}",
                    details={"now": now, "via": via, **details})


def start_build(sha, now, chat_id, via="button", rollback=None, **details):
    """Start the deploy build. Returns (started, reply). sha: the full SHA (a short one only when full_sha
    couldn't ask GitHub; details then say "resolved": false)."""
    try:
        boto3.client("codebuild").start_build(projectName=DEPLOY_PROJECT, environmentVariablesOverride=[
            {"name": "SHA", "value": sha, "type": "PLAINTEXT"},
            {"name": "NOW", "value": "1" if now else "0", "type": "PLAINTEXT"},
            {"name": "CHAT_ID", "value": str(chat_id), "type": "PLAINTEXT"},
        ])
    except Exception as e:  # botocore ClientError; not imported so tests run without botocore
        if (getattr(e, "response", None) or {}).get("Error", {}).get("Code") == "AccountLimitExceededException":
            record(sha, now, "refused", via, reason="a deploy is already running", **details)
            return False, notice("⏳ A deploy is already running", "Wait for its result.")
        record(sha, now, "failed", via, reason=e.__class__.__name__, **details)
        raise
    record(sha, now, "started", via, rollback=rollback, **details)
    when = "Restarts right away if needed." if now else "If the agent must restart, that waits until it's idle."
    return True, notice(f"🚀 Deploying {sha[:7]}", "Plan, apply, update the host.", when, "Result here in ~3-5 min.")


# --- Button tap --------------------------------------------------------------

def handle_callback(tap):
    """🚀 Deploy buttons: deploy exactly the SHA the button was made for."""
    user_id, chat_id = tap.actor, tap.destination
    ok = (tap.kind == "deploy" and tap.action in NOW_ACTIONS and bool(SHA_RE.fullmatch(tap.request_id))
          and bool(MAC_RE.fullmatch(tap.token)))
    if user_id not in h.ALLOWED_USER_IDS or not ok or not chat_id:
        print(f"rejected deploy callback from {user_id}")
        activity.record("deploy", "deploy", "refused", tap.request_id if ok else None, h.who(user_id), "Not allowed")
        return cards.ack(tap, "Not allowed.")
    sha, now = tap.request_id, NOW_ACTIONS[tap.action]
    if not DEPLOY_PROJECT:
        record(sha, now, "refused", "button", reason="Telegram deploys are off")
        return cards.ack(tap, "⚠️ Telegram deploys are off")
    if not is_own_button(tap, sha, now):
        print(f"deploy callback for {sha[:7]} on a message that isn't a /deploy overview")
        record(sha, now, "refused", "button", reason="not a /deploy overview button")
        return cards.ack(tap, "This message can't deploy. Send /deploy.")
    older = not is_main_head(sha)
    started, result = start_build(sha, now, chat_id, rollback=older or None)
    if started and older:
        result = f"{result}\n⚠️ {sha[:7]} is older than main's head: this rolls back to it."
    cards.toast(tap, result.split("\n")[0])
    if not started:
        return h.http(200, "ok")  # keep the buttons for a retry
    return cards.finish(tap, result)  # the buttons go, so the card can't be tapped twice


def is_own_button(tap, sha, now):
    """The tapped button is one main_reply made: its MAC, its exact label, under an overview for that SHA."""
    key = h.secret("telegram-webhook-secret")
    text = tap.text
    if (not key or not tap.label_is(label(sha, now)) or not text or not text.startswith(OVERVIEW_TITLE + "\n")
            or f"\nCommit: {sha}\n" not in text):
        return False
    token = {"sha": sha, "now": now, "sig": tap.token}
    if owner_decision.verify("deploy", key.encode(), dict(token, text=text)):
        return tap.markup in (cards.PLAIN, cards.TITLED) or cards.matches_detail(
            tap, cards.detail_section(text), titled=True)
    # Old menus signed the target alone. Never allow a fold on one of those buttons.
    return (not cards.detail_section(text) and owner_decision.verify("deploy", key.encode(), token) and
            cards.adapter(tap.platform).legacy_deploy_markup(tap, sha))


def is_main_head(sha):
    """One GitHub call; True when unknown, so a failed lookup never blocks or alarms."""
    try:
        token = github_token()
        return not token or main_head(token)[0] == sha
    except Exception as e:  # noqa: BLE001
        print(f"main head check: {e!r}")
        return True
