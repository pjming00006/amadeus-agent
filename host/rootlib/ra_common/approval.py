"""Requests the owner approves in Telegram, for the root ra-* tools (ra-email, ra-drive, ra-app, ra-calendar,
ra-homeline; ra-repo uses invoke_bot/chat_config). The tools keep no copies of these (tests/test_root_approval.py).

The flow: the tool freezes a request in a root-only pending dir, renders a deterministic preview and asks the
wake-bot Lambda (invoke_bot) to show it with buttons. The Lambda signs the owner's tap with the shared approval
key (an SSM SecureString the host can't read; root keeps a copy in approval.key) in the tool's own signing
domain, and the chat bridge hands the token to `sudo -n <tool> --approval`. check_token() checks its shape,
signature and expiry; the tool then checks the request is pending, unchanged (request_hash) and that the owner
saw exactly its preview (preview_sha of what Telegram reports), uses it up and carries it out.

Which chat: request_chat() is the Telegram chat the agent's turn came from (RA_CHAT_ID, kept by sudo). The tool
stores it in the request and sends it with the proposal and, via stored_chat(), with the outcome notice
(with_chat). It's only a hint: the Lambda checks it (email_approval.approval_chat) before it sends there.

Stdlib only, except aws() (chat_config, invoke_bot): it imports the system python3-boto3 lazily, after
root_aws_environment(). A bot that answers but doesn't take a payload is Refused (exit 3) in every tool; one
that can't be reached is Failed (exit 1).
The tools pass in their own paths (tests point them elsewhere); nothing here reads one from the environment.
"""

import fcntl
import hashlib
import json
import os
import pwd
import time
import re
import unicodedata

from ra_common import Failed, Refused, files, signed, user_settings
from ra_common.text import Detailed

APPROVAL_TTL = user_settings.APPROVAL_HOUR  # the Lambda's signature is valid this long (email_approval.APPROVAL_TTL)
REQUEST_ID = re.compile(r"[0-9a-f]{12}")
REQUEST_HASH = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}").fullmatch
USER_ID = re.compile(r"[0-9]{1,20}").fullmatch
CHAT_ID = re.compile(r"-?[1-9][0-9]{0,19}").fullmatch


class Lock:
    """Exclusive flock on the file p for the with-block (created root-only, never through a symlink)."""

    def __init__(self, p):
        self.p = p

    def __enter__(self):
        self.fd = os.open(self.p, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


class RateLimited(Refused):
    """A refusal that clears when the rolling window moves."""


def take_slot(p, parent, now, limit, what, window=86400, per="24 hours"):
    """Rolling `window` seconds (default 24 h; `per` names it in the refusal) of requests, kept in the root-only
    file p: Refused when `limit` were made already, else records `now`. Call with the tool's lock held."""
    try:
        times = json.loads(files.read_private(p, parent, text=True)) if os.path.lexists(p) else []
    except ValueError:
        times = []
    times = [t for t in times if isinstance(t, (int, float)) and now - t < window] if isinstance(times, list) else []
    if len(times) >= limit:
        raise RateLimited(f"rate limit: {limit} {what} per {per} already." + rolling_detail(times, limit, window))
    files.write_private(p, json.dumps(times + [now]))


def quota_admission(scope, env_file, secrets_dir):
    """Call under the existing tool lock before storing a new proposal."""
    from ra_common import trace, user_settings

    key = load_approval_key(os.path.join(secrets_dir, "approval.key"), secrets_dir)
    request = {"key": scope, "issued": int(time.time()), "trace_id": trace.current_trace_id()}
    request["sig"] = signed.mac(key, user_settings.ADMISSION_DOMAIN, signed.canonical(request))
    out = invoke_bot({"settings_admission": request}, env_file)
    try:
        pending, daily = out["limits"]
        return (user_settings.validate(f"{scope}_pending", pending),
                user_settings.validate(f"{scope}_proposals", daily))
    except (ValueError, KeyError, TypeError):
        raise Failed("Approval quotas are unavailable. Try again.") from None


def quota_values(env_file, *keys):
    """Load related rolling limits from one settings generation."""
    from ra_common import user_settings

    try:
        store = user_settings.host_store(*aws(env_file))
        state, _ = store.read()
        return tuple(store.effective(key, state)[0] for key in keys)
    except Exception:  # noqa: BLE001 (including SDK and local configuration failures)
        raise Failed("Operational limits are unavailable. Try again.") from None


def rolling_detail(times, limit, window=86400):
    from ra_common import owner_tz, user_settings

    if limit == 0:
        return " The quota is disabled."
    reset = user_settings.rolling_reset(times, limit, window)
    return f" Next slot after {user_settings.local_reset(reset, owner_tz.zone())}." if reset is not None else ""


def check_pending(waiting, limit, label):
    if len(waiting) >= limit:
        detail = rolling_detail([record["expires"] for record in waiting], limit, 0)
        raise RateLimited(f"{label} limit is {limit} waiting at once." + detail)


def request_hash(meta):
    """The first 32 hex digits of the sha256 of the request's canonical JSON: what the buttons carry."""
    canon = json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]


def normalize_preview(text):
    """Same as normalize() in the wake bot's email_approval.py: NFC, whitespace runs collapsed (Telegram trims
    and may rewrite line ends)."""
    return " ".join(unicodedata.normalize("NFC", text).split())


def preview_sha(text):
    return hashlib.sha256(normalize_preview(text).encode("utf-8")).hexdigest()


def matches_preview(expected, digest):
    """Plain fallback keeps the original check. Only root's own Detailed render
    authorizes a folded tap, bound to the exact bytes including the boundary."""
    return (signed.matches(preview_sha(expected), digest)
            or isinstance(expected, Detailed) and signed.matches(expected.digest(), digest))


def load_approval_key(p, parent, private=False):
    """The shared approval key (hex in the root-only file p; parent: its directory, checked first when given;
    private: p may not be group/other-readable either, ra-app's rule)."""
    if not os.path.lexists(p):
        raise Failed(f"{p} is missing: the owner runs `make email-approval-key` (README: Email (Gmail))")
    try:
        key = bytes.fromhex(files.read_private(p, parent, private=private, text=True).strip())
    except ValueError:
        raise Failed(f"{p}: not a hex key; rerun `make email-approval-key`") from None
    if len(key) < 32:
        raise Failed(f"{p}: key too short; rerun `make email-approval-key`")
    return key


def signing_input(domain, t, extra=()):
    """What the Lambda signs for a tap: the tool's own first line (domain), so an approval for one tool can
    never pass for another's."""
    return "\n".join([domain, t["id"], t["h"], t["a"], str(t["exp"]), t["p"], t["u"],
                      *(t[name] for name in extra)]).encode()


def check_token(token, key, now, domain, actions, again="ask the agent to make the request again", *, extra=None):
    """The signed tap {"v", "id", "h", "a", "exp", "p", "u", "sig"} if it is well-formed, signed with key in
    `domain`, for one of `actions` and not expired. If any extension field is present, check and sign all of them."""
    shape = {"v": lambda v: v == 1, "id": REQUEST_ID.fullmatch, "h": REQUEST_HASH.fullmatch,
             "a": tuple(actions).__contains__, "exp": lambda v: type(v) is int, "p": HEX64, "u": USER_ID,
             "sig": HEX64}
    extension = extra if extra and isinstance(token, dict) and token.keys() & extra.keys() else {}
    shape.update(extension)
    if not (isinstance(token, dict) and set(token) == set(shape) and all(
            (isinstance(token[k], str) or k in ("v", "exp")) and ok(token[k]) for k, ok in shape.items())):
        raise Refused("not a well-formed approval")
    if not signed.verify(key, signing_input(domain, token, extension), token["sig"]):
        raise Refused("the approval's signature is wrong (not from the owner's Telegram tap)")
    if token["exp"] <= now:
        raise Refused(f"the approval expired; {again}")
    if token["exp"] > now + APPROVAL_TTL + 300:
        raise Refused("the approval's expiry is too far ahead")
    return token


def check_signed_command(token, key, now, shape, signing_input, command, label):
    """Verify a Lambda-signed command with its own field layout and signing domain."""
    if not (isinstance(token, dict) and set(token) == set(shape) and all(
            (isinstance(token[k], str) or k in ("v", "iat", "exp")) and valid(token[k])
            for k, valid in shape.items())):
        raise Refused(f"not a well-formed {label}")
    if not signed.verify(key, signing_input(token), token["sig"]):
        raise Refused(f"the {label}'s signature is wrong (not from the owner's Telegram)")
    if token["exp"] <= now:
        raise Refused(f"the {label} expired; send {command} again")
    if token["exp"] > now + APPROVAL_TTL + 300:
        raise Refused(f"the {label}'s expiry is too far ahead")
    if token["iat"] > now + 300 or token["exp"] - token["iat"] != APPROVAL_TTL:
        raise Refused(f"the {label}'s times don't add up")
    return token


def request_chat(environ=None):
    """The Telegram chat the agent's turn came from (RA_CHAT_ID: set by the chat bridge, kept through sudo by
    env_keep), as an int, or None. Untrusted (the agent sets its own environment): the Lambda checks it."""
    v = str((os.environ if environ is None else environ).get("RA_CHAT_ID") or "").strip()
    return int(v) if CHAT_ID(v) else None


def notify(invoke, payload):
    """True means delivered, False allows bridge fallback, None withholds a possible duplicate."""
    try:
        invoke(payload)
    except Refused:
        return False
    except Failed:
        return None
    return True


def notice_result(text, code, notified):
    """Carry the same secondary section to the bridge if the direct notice failed."""
    return with_chat({"text": text, "ok": code == 0, "notified": notified}, None)


def with_chat(body, chat, *, trace_id=None):
    """A proposal / notice body for the Lambda, with the request's chat and current trace when available."""
    if isinstance(body.get("text"), Detailed):
        body = dict(body, detailed=True)
    if trace_id:
        body = dict(body, trace_id=trace_id)
    return dict(body, chat=chat) if chat is not None else body


def stored_chat(token, request_file, read):
    """The chat a pending request was made from ("chat" in its JSON), for the outcome notice after the tap;
    None when the token names no readable request or it has no chat. Call it before the request is used up.
    request_file(id) -> path, read(path) -> its text (the tool's own read_private)."""
    rid = token.get("id") if isinstance(token, dict) else None
    if not (isinstance(rid, str) and REQUEST_ID.fullmatch(rid)):
        return None
    try:
        meta = json.loads(read(request_file(rid)))
    except Exception:  # noqa: BLE001 (missing, damaged: the notice goes to the owner's private chat)
        return None
    chat = meta.get("chat") if isinstance(meta, dict) else None
    return chat if type(chat) is int and CHAT_ID(str(chat)) else None


def read_env_file(p):
    """KEY=value lines of /etc/remote-agent/env (AWS_REGION, RA_NAME), {} when unreadable."""
    env = {}
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k and v:
                    env[k] = v
    except OSError:
        pass
    return env


def root_aws_environment():
    """None of the caller's AWS settings may reach boto3 running as root: the instance role only."""
    for k in list(os.environ):
        if k.startswith(("AWS_", "BOTO")):
            del os.environ[k]
    os.environ.update(HOME=pwd.getpwuid(os.geteuid()).pw_dir, AWS_CONFIG_FILE="/dev/null",
                      AWS_SHARED_CREDENTIALS_FILE="/dev/null")


def aws(env_file):
    """(boto3, region, project name) for a call with the instance role only: the caller's AWS settings are
    dropped first (root_aws_environment), then the system python3-boto3 is imported."""
    env = read_env_file(env_file)
    root_aws_environment()
    try:
        import boto3
    except ImportError:
        raise Failed("python3-boto3 is missing (agentctl install adds it)") from None
    return boto3, env.get("AWS_REGION"), env.get("RA_NAME", "remote-agent")


def chat_config(env_file):
    """The bot's /<name>/chat parameter (function_name, github_owner, activity_bucket...)."""
    from ra_common import instance_switches

    try:
        instance_switches.require_telegram()
    except instance_switches.SwitchError as exc:
        raise Failed(str(exc)) from None
    boto3, region, name = aws(env_file)
    try:
        v = boto3.client("ssm", region_name=region).get_parameter(Name=f"/{name}/chat")["Parameter"]["Value"]
        cfg = json.loads(v)
    except Exception as e:  # noqa: BLE001
        raise Failed(f"couldn't read the Telegram bot's config ({e.__class__.__name__}: {e})") from None
    if not isinstance(cfg, dict) or not cfg.get("function_name"):
        raise Failed("the Telegram bot isn't set up (no /<name>/chat config)")
    return cfg


def invoke_options(payload):
    """A lost Lambda response can leave a posted card. Never replay a delivery invocation."""
    task = payload.get("task_request") or {}
    if task.get("action") in signed.SIGNED_ACTIONS or any(key.endswith(("_notice", "_proposal")) for key in payload):
        from botocore.config import Config
        return {"config": Config(retries={"total_max_attempts": 1})}
    return {}


def invoke_bot(payload, env_file, cfg=None):
    """Direct-invoke the wake-bot Lambda (function name from /<name>/chat, or cfg when the tool read it already)
    with the instance role. Returns its reply. Failed when it can't be reached; Refused (exit 3 in every tool)
    when it answered but didn't take the payload."""
    if cfg is None:
        cfg = chat_config(env_file)
    boto3, region, _ = aws(env_file)
    try:
        client = boto3.client("lambda", region_name=region, **invoke_options(payload))
        r = client.invoke(FunctionName=cfg["function_name"], Payload=json.dumps(payload).encode())
        out = json.loads(r["Payload"].read() or b"null")
    except Exception as e:  # noqa: BLE001
        raise Failed(f"couldn't reach the Telegram bot ({type(e).__name__})") from None
    if not isinstance(out, dict) or out.get("ok") is not True:
        if any(key.endswith("_notice") for key in payload) and not (
                isinstance(out, dict) and out.get("ok") is False and out.get("fallback_safe") is True):
            raise Failed("couldn't confirm notice delivery")
        reason = out.get("error") if isinstance(out, dict) else None
        if "settings_proposal" in payload and not (isinstance(out, dict) and out.get("status") == "refused"):
            raise Failed(reason or "Could not confirm the settings request.")
        raise Refused(f"the Telegram bot didn't take it: {reason or 'no confirmation'}")
    return out


def invoke_bot_async(payload, env_file):
    """Fire-and-forget invoke of the wake-bot Lambda (InvocationType Event): returns once Lambda queued it, in a
    few seconds at most (short timeouts, one try), without its answer. For a host that is shutting down (ra-gpu
    stop --host-shutdown). Raises whatever boto3 raises."""
    cfg = chat_config(env_file)
    boto3, region, _ = aws(env_file)
    from botocore.config import Config
    lam = boto3.client("lambda", region_name=region,
                       config=Config(connect_timeout=2, read_timeout=4, retries={"max_attempts": 1}))
    lam.invoke(FunctionName=cfg["function_name"], InvocationType="Event", Payload=json.dumps(payload).encode())
