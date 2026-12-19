"""New private GitHub repos for the agent, created by this function after the owner taps Create in Telegram.

The host's root-only `ra-repo request NAME` (host/bin/ra-repo) makes the repo's deploy key (agentctl repo-key)
and asks this function to show the request:
  {"repo_proposal": {"name", "description", "pubkey", "chat"?}}   direct invoke: validate, store the proposal
                                (name, description, key, owner, expiry 24 h) under PROPOSALS_PATH in SSM (only this
                                function's role may write there), show it to the owner with Create / Discard
                                buttons ("repo:<c|d>:<id>:<hash>") -> {"ok", "id", "owner", "expires"}; in the
                                chat the owner asked from when email_approval.approval_chat allows it
  {"repo_discard": {"id"}}      direct invoke (ra-repo --discard): drop a waiting proposal, remove its buttons

A tap (handle_callback; the webhook secret, re-read from SSM, and the owner's user ID are checked) is
accepted only if it matches the stored proposal exactly: the id names a stored proposal, the hash is that
proposal's, it hasn't expired, the message the owner tapped under is this function's own rendering of it
(plain text, no hidden formatting) and the tapped button carries the right label. The proposal is deleted
first (single use), then Create runs exactly these GitHub calls with the admin token (an SSM SecureString
only this function's role can read; the host role is denied it, chat.tf), allowlisted in check_request():
  GET  /user                         the token's account must be GITHUB_OWNER
  GET  /repos/<owner>/<name>         must be 404: never touch an existing repo
  POST /user/repos                   private: true (always), auto_init: true, the description
  POST /repos/<owner>/<name>/keys    the proposal's key as a write deploy key, only on the repo just created
Nothing else: no delete, no settings or visibility changes, no collaborators. On success the result is
queued for the host like a chat message ({"repo_created": {"id", "owner", "name"}}, waking it); the bridge
runs `sudo ra-repo --created`, which clones it into ~/workspace/<name>. Threat model: docs/ARCHITECTURE.md,
"New GitHub repos".

Activity log: every tap records one event (activity.py): create done/failed, discarded, expired, or refused;
`ra-repo --history` folds them with the host's own request and clone lines.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
import unicodedata
import urllib.error
import urllib.request

import activity
import cards
from activity_event import valid_trace_id
from chat.chat_delivery import note as delivery_note, with_note
import handler as h
import settings_runtime
import tasks
from ra_common import user_settings
from email_approval import approval_route, is_owner, normalize, send_routed, tell_moved

TOKEN_NAME = "github-repo-admin-token"
PROPOSAL_TTL = user_settings.APPROVAL_DAY
MAX_PENDING = 5
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # same rule as NAME_RE in host/bin/ra-repo
DESCRIPTION_MAX = 200
PUBKEY_RE = re.compile(r"ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [^\n]*)?")
ID_RE = re.compile(r"[0-9a-f]{12}")
HASH_RE = re.compile(r"[0-9a-f]{32}")
LABELS = {"c": "✅ Create private repo", "d": "🗑 Discard"}
KEY_TITLE = "remote-agent (aws)"
API = "https://api.github.com"
SEG = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
ALLOWED = (("GET", re.compile(r"/user")), ("GET", re.compile(rf"/repos/{SEG}/{SEG}")),
           ("POST", re.compile(r"/user/repos")), ("POST", re.compile(rf"/repos/{SEG}/{SEG}/keys")))


class Refused(Exception):
    pass


def owner():
    return os.environ.get("GITHUB_OWNER", "").strip()


def proposals_path():
    return os.environ.get("REPO_PROPOSALS_PATH", "").rstrip("/")


# --- validation (the host checks the same; tests/test_repo_create.py keeps them in step) ---------------

def check_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name) or name.lower().endswith(".git"):
        raise Refused("the name must be 1-64 letters, digits, '.', '_' or '-', start with a letter or digit "
                      "and not end in .git")
    return name


def check_description(text):
    if text is None or text == "":
        return ""
    if not isinstance(text, str) or len(text) > DESCRIPTION_MAX:
        raise Refused(f"the description must be at most {DESCRIPTION_MAX} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in text):
        raise Refused("the description must be one line without control or invisible characters")
    return " ".join(text.split())


def check_pubkey(key):
    """'ssh-ed25519 AAAA... comment' -> 'ssh-ed25519 AAAA...' (an ed25519 public key, comment dropped)."""
    m = PUBKEY_RE.fullmatch(key.strip()) if isinstance(key, str) else None
    blob = base64.b64decode(m[1] + "==") if m else b""
    if len(blob) != 51 or blob[:15] != b"\x00\x00\x00\x0bssh-ed25519" or blob[15:19] != b"\x00\x00\x00\x20":
        raise Refused("pubkey must be one ssh-ed25519 public key")
    return f"ssh-ed25519 {m[1]}"


def fingerprint(pubkey):
    """As `ssh-keygen -lf`: SHA256:<base64 of the key blob's sha256, unpadded>."""
    blob = base64.b64decode(pubkey.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def proposal_hash(p):
    canon = json.dumps({k: p[k] for k in ("id", "owner", "name", "description", "pubkey", "exp")},
                       sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:32]


def render(p):
    """The proposal message. A tap only counts under exactly this text (normalized as for emails)."""
    exp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(p["exp"]))
    if p.get("v", 1) == 1:
        text = ("📦 The agent asks for a NEW GitHub repository\n\n"
                f"Repository: {p['owner']}/{p['name']}\n"
                "Visibility: private\n"
                f"Description: {p['description'] or '(none)'}\n"
                f"Deploy key (write access for the host): {fingerprint(p['pubkey'])}\n"
                f"Request: {p['id']}, expires {exp}\n\n"
                "Create makes this one new private repository and adds that key as a write deploy key on it. "
                "Nothing else: an existing repository is never touched.")
    else:
        text = ("📦 Create a private GitHub repo?\n"
                f"Repository: {p['owner']}/{p['name']}\n"
                "Visibility: private\n"
                f"Deploy key (write access for the host): {fingerprint(p['pubkey'])}\n"
                f"Expires: {exp}\n"
                "Create adds this key to the new repo. An existing repository is never touched.\n"
                f"Description: {p['description'] or '(none)'}\n"
                f"Request: {p['id']}")
    reason = p.get("fallback_reason")
    return with_note(text, delivery_note(("approval", "repo"), reason)) if reason else text


# --- proposals in SSM ----------------------------------------------------------------------------------

def param(pid):
    return f"{proposals_path()}/{pid}"


def load(pid):
    try:
        v = h.ssm.get_parameter(Name=param(pid))["Parameter"]["Value"]
    except h.ssm.exceptions.ParameterNotFound:
        return None
    try:
        p = json.loads(v)
    except ValueError:
        return None
    return p if isinstance(p, dict) else None


def take(pid):
    """Delete the stored proposal; True only for the one caller that deleted it (single use)."""
    try:
        h.ssm.delete_parameter(Name=param(pid))
        return True
    except h.ssm.exceptions.ParameterNotFound:
        return False


def pending():
    """Stored proposals; expired ones are deleted on the way."""
    out, now, token = [], time.time(), None
    while True:
        kw = {"Path": proposals_path(), "MaxResults": 10, **({"NextToken": token} if token else {})}
        r = h.ssm.get_parameters_by_path(**kw)
        for prm in r.get("Parameters") or []:
            try:
                p = json.loads(prm["Value"])
                live = p["exp"] > now
            except (ValueError, KeyError, TypeError):
                p, live = None, False
            if live:
                out.append(p)
            else:
                pid = prm["Name"].rsplit("/", 1)[-1]
                if take(pid) and p and ID_RE.fullmatch(pid):
                    activity.record("repo", "expire", "expired", pid, "system",
                                    details={"origin_trace_id": p.get("origin_trace_id")})
        token = r.get("NextToken")
        if not token:
            return out


def admin_token():
    """The admin token, read on every use (rare; a rotated or deleted token takes effect at once)."""
    try:
        v = h.ssm.get_parameter(Name=f"{h.SECRETS_PREFIX}/{TOKEN_NAME}", WithDecryption=True)["Parameter"]["Value"]
    except h.ssm.exceptions.ParameterNotFound:
        return None
    return v.strip() or None


def handle_proposal(req):
    """Direct invoke from ra-repo: store the proposal and show it to the owner with Create / Discard."""
    req = req if isinstance(req, dict) else {}
    try:
        if not owner() or not proposals_path():
            raise Refused("repo creation isn't set up (github_owner in Terraform; see README \"New GitHub repos\")")
        name = check_name(req.get("name"))
        description = check_description(req.get("description"))
        pubkey = check_pubkey(req.get("pubkey"))
        asked = req.get("chat")
        chat, moved_from, reason = approval_route(asked)
        if not chat:
            raise Refused("no Telegram user is allowlisted")
        if not admin_token():
            raise Refused("the owner hasn't stored the admin token yet (make github-repo-admin-token)")
    except Refused as e:
        return {"ok": False, "error": str(e)}
    try:
        with settings_runtime.admission("repo"):
            waiting = pending()
            if any(p.get("name", "").lower() == name.lower() for p in waiting):
                raise Refused(f"a request for {name} is already waiting for the owner")
            limit, = settings_runtime.values("repo_pending")
            if len(waiting) >= limit:
                reset = user_settings.rolling_reset([item["exp"] for item in waiting], limit, 0)
                shown = user_settings.local_reset(reset, tasks.tz())
                detail = f" Next slot after {shown}." if shown else ""
                detail = f"Repo creation limit is {limit} requests waiting at once.{detail}"
                activity.record("repo", "propose", "refused", None, "agent",
                                details={"reason": "pending_limit", "origin_trace_id": valid_trace_id(req.get("origin_trace_id"))})
                return {"ok": False, "error": detail}
            p = {"v": 2, "id": secrets.token_hex(6), "owner": owner(), "name": name, "description": description,
                 "pubkey": pubkey, "exp": int(time.time()) + PROPOSAL_TTL}
            origin_trace_id = valid_trace_id(req.get("origin_trace_id"))
            if origin_trace_id:
                p["origin_trace_id"] = origin_trace_id
            if reason:
                p["fallback_reason"] = reason
            hp = proposal_hash(p)
            card = cards.Card(chat, render(p), cards.actions("repo", [[(a, LABELS[a]) for a in ("c", "d")]], p["id"], hp))
            r = send_routed(card, asked=asked, kind="repo", reason=reason, trace_id=origin_trace_id)
            if not r.ok:
                return {"ok": False, "error": f"Telegram refused the message: {r.error}"}
            p["chat_id"], p["message_id"] = chat, r.message
            try:
                h.ssm.put_parameter(Name=param(p["id"]), Value=json.dumps(p), Type="String", Overwrite=False)
            except Exception as e:  # noqa: BLE001 (the buttons would point at nothing: take them away)
                print(f"repo request {p['id']}: couldn't store it: {e!r}")
                cards.clear_sent(chat, p["message_id"])
                return {"ok": False, "error": "couldn't store the request"}
    except (Refused, ValueError) as e:
        return {"ok": False, "error": str(e)}
    tell_moved(moved_from)
    print(f"repo request {p['id']} ({p['owner']}/{name}) shown to the owner in chat {chat}")
    return {"ok": True, "id": p["id"], "owner": p["owner"], "expires": p["exp"]}


def handle_discard(req):
    """Direct invoke from ra-repo --discard: drop a waiting proposal. Only ever removes. Recorded in the
    activity log (actor agent: the host role invoked it), refusals too."""
    pid = (req or {}).get("id") if isinstance(req, dict) else None
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid) or not proposals_path():
        activity.record("repo", "discard", "refused", None, "agent", "bad repo_discard")
        return {"ok": False, "error": "bad repo_discard"}
    p = load(pid)
    if not p or not take(pid):
        activity.record("repo", "discard", "noop", pid, "agent", "", {"reason": "not waiting"})
        return {"ok": False, "error": f"request {pid} isn't waiting"}
    activity.record("repo", "discard", "discarded", pid, "agent", f"{p.get('owner') or ''}/{p.get('name') or ''}"
                    if p.get("name") else "", {"via": "ra-repo", "origin_trace_id": p.get("origin_trace_id")})
    if p.get("chat_id") and p.get("message_id"):
        try:
            cards.edit_sent(p["chat_id"], p["message_id"], render(p) + "\n\n🗑 Discarded by the agent.")
        except Exception as e:  # noqa: BLE001
            print(f"repo request {pid}: couldn't update the message: {e!r}")
    print(f"repo request {pid} discarded by the host")
    return {"ok": True}


# --- the tap -------------------------------------------------------------------------------------------

def handle_callback(tap):
    """Create / Discard under a repo proposal."""
    user_id, chat_id = tap.actor, tap.destination
    ok = (tap.kind == "repo" and tap.action in LABELS and bool(ID_RE.fullmatch(tap.request_id))
          and bool(HASH_RE.fullmatch(tap.token)))
    p = None
    trace_id = activity.new_trace_id()

    def record(outcome, reason=None, actor=None):
        activity.record("repo", "discard" if ok and tap.action == "d" else "create", outcome,
                        tap.request_id if ok else None, actor or h.who(user_id),
                        f"{p['owner']}/{p['name']}" if p else "",
                        {"reason": reason, "trace_id": trace_id,
                         "origin_trace_id": p.get("origin_trace_id") if p else None})

    if not cards.authentic(tap):
        print("repo callback with a stale or wrong webhook secret")
        record("refused", "stale webhook secret")
        return h.http(401, "unauthorized")
    if not is_owner(user_id) or not ok or not chat_id or not user_id.isdigit():
        print(f"rejected repo callback from {user_id}")
        record("refused", "not allowed")
        return answer(tap, "Not allowed.")
    action, pid, hp = tap.action, tap.request_id, tap.token
    p = load(pid) if proposals_path() else None
    if not p:
        record("refused", "expired, already used or discarded")
        return answer(tap, "This request expired, was already used or was discarded.", True)
    if (proposal_hash(p) != hp or tap.text is None or normalize(tap.text) != normalize(render(p))
            or tap.markup != cards.PLAIN or not tap.label_is(LABELS[action])):
        print(f"repo callback for {pid} on a message that isn't its proposal")
        record("refused", "not the request's own message")
        return answer(tap, "This message can't create a repository.")
    if not take(pid):
        record("refused", "already used")
        return answer(tap, "This request was already used.", True)
    if p["exp"] <= time.time():
        record("expired", actor="system")
        return answer(tap, "This request expired; ask the agent again.", True)
    if action == "d":
        print(f"repo request {pid} discarded by {user_id}")
        record("discarded")
        return answer(tap, "Discarded.", True, "🗑 Discarded. Nothing was created.")
    record("approved")
    h.notify_approval("repo", pid, trace_id, "ack_failed", lambda: cards.toast(tap, "Creating…"),
                      origin_trace_id=p.get("origin_trace_id"))
    try:
        result = create(p)
    except Refused as e:
        print(f"repo request {pid}: refused: {e}")
        record("failed", "github_refused", actor="system")
        return cards.finish(tap, f"❌ Not created: {e}")
    except Exception as e:  # noqa: BLE001
        print(f"repo request {pid}: failed: {e!r}")
        record("failed", "create_failed", actor="system")
        return cards.finish(tap, f"❌ Failed: {e.__class__.__name__}. Nothing more was tried; see `make wake-logs`.")
    print(f"repo request {pid}: created {result}, approved by {user_id}")
    record("done", actor="system")
    clone_trace = activity.new_trace_id()
    note = h.queue_approval(cards.bridge_body(tap, about_card=False, repo_created={"id": pid, "owner": p["owner"], "name": p["name"]},
                                              trace_id=clone_trace),
                            "repo", pid, origin_trace_id=p.get("origin_trace_id"), decision_trace_id=trace_id)
    return cards.finish(tap, f"✅ Created private repo {result} with the host's deploy key. "
                             f"The host clones it into ~/workspace/{p['name']} and reports here."
                        + (f"\n{note}" if note else ""))


def answer(tap, toast, end=False, line=None):
    """Toast; with end, also end the proposal card (no more buttons)."""
    cards.toast(tap, toast)
    return cards.finish(tap, line or toast) if end else h.http(200, "ok")


# --- GitHub: the only calls this function makes with the admin token ---------------------------------

def check_request(method, path):
    if not any(method == m and rx.fullmatch(path) for m, rx in ALLOWED):
        raise Refused(f"GitHub call not allowed: {method} {path}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx comes back as an HTTPError (a renamed repo's old name counts as taken)


def http_open(req):
    """Tests replace this."""
    return urllib.request.build_opener(NoRedirect).open(req, timeout=15)


def github(token, method, path, body=None):
    """-> (status, parsed JSON or None). Only the ALLOWED calls."""
    check_request(method, path)
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "remote-agent-wake-bot",
                                          **({"Content-Type": "application/json"} if body is not None else {})})
    try:
        with http_open(req) as r:
            status, raw = r.status, r.read(1 << 20)
    except urllib.error.HTTPError as e:
        status, raw = e.code, (e.read(1 << 20) if e.fp else b"")
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def gh_error(what, status, data):
    msg = (data or {}).get("message") if isinstance(data, dict) else None
    return Refused(f"GitHub {what}: HTTP {status}" + (f" ({str(msg)[:200]})" if msg else ""))


def create(p):
    """The proposal, re-validated -> 'owner/name' created private with the key. Refused: nothing (more) done."""
    name, pubkey, who = check_name(p.get("name")), check_pubkey(p.get("pubkey")), owner()
    description = check_description(p.get("description"))
    if p.get("owner") != who:
        raise Refused("the configured owner changed since the request")
    token = admin_token()
    if not token:
        raise Refused("no admin token (make github-repo-admin-token)")
    status, user = github(token, "GET", "/user")
    if status != 200 or not isinstance(user, dict):
        raise gh_error("didn't accept the token", status, user)
    if str(user.get("login", "")).lower() != who.lower():
        raise Refused(f"the token belongs to {user.get('login')!r}, not {who!r}")
    status, data = github(token, "GET", f"/repos/{who}/{name}")
    if status != 404:
        raise Refused(f"{who}/{name} already exists (or can't be checked: HTTP {status}); "
                      "existing repositories are never touched")
    status, repo = github(token, "POST", "/user/repos",
                          {"name": name, "description": description, "private": True, "auto_init": True})
    if status != 201 or not isinstance(repo, dict):
        raise gh_error("didn't create it", status, repo)
    full = f"{who}/{name}"
    if (str(repo.get("full_name", "")).lower() != full.lower() or repo.get("private") is not True
            or str((repo.get("owner") or {}).get("login", "")).lower() != who.lower()):
        raise Refused(f"GitHub created {repo.get('full_name')!r} (private: {repo.get('private')}), not what was "
                      "approved; no deploy key added. Check it on GitHub")
    full = repo["full_name"]
    status, key = github(token, "POST", f"/repos/{full}/keys",
                         {"title": KEY_TITLE, "key": pubkey, "read_only": False})
    if status != 201:
        raise gh_error(f"created {full} but refused the deploy key", status, key)
    return full
