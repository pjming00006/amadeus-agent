"""Email approvals for the chat bridge (host/lib/chat/chat_bridge.py).

A tap on Send / Discard under an ra-email draft reaches the wake-bot Lambda, which signs it and queues
{"email_approval": {...}, "chat_id": ...}. The bridge hands it to root-run `sudo -n ra-email --approval`
(token on stdin) in a thread, at once (never queued behind an agent turn). ra-email checks the signature,
the draft and single use, sends, and tells the owner the outcome itself; this only reports when ra-email
couldn't. The bridge is just a courier: the signature is the authority (host/bin/ra-email).
/sendas taps travel the same way (same key, own signing domain). {"sendas_status": true} (the Lambda's
/sendas, host running) asks for the current setting: `sudo -n ra-email --sendas-status`, display only.
Google Drive share taps ({"drive_approval": {...}}, same key, own signing domain) go to
`sudo -n ra-drive --approval` the same way, and app request taps ({"app_approval": {...}}, own signing domain)
to `sudo -n ra-app --approval` (a longer timeout: it may build a venv or run the app's apply step), and
Google Calendar change taps ({"calendar_approval": {...}}, own signing domain) to `sudo -n ra-calendar --approval`.
A new GitHub repo the owner approved ({"repo_created": {"id", "owner", "name"}}, queued by the Lambda after it
created the repo; nothing to sign: it only names a repo to clone) goes to `sudo -n ra-repo --created`, which
clones it if it's one of the host's own waiting requests; the bridge sends the owner its outcome line.
Home-line taps and /homeline on|off ({"homeline_approval": {...}}, signed by the Lambda in their own domains) go to
`sudo -n ra-homeline --approval`, which replies through the bridge (/laptop on|off too: "act": "laptop");
{"homeline_status": true} (/homeline status, host running) to `sudo -n ra-homeline --status`, display only;
with "laptop": true (/laptop status) to `--laptop-status`.
Job routing ({"routes_approval": {...}}: the owner's /routes set|reset, signed by the Lambda, or an Approve / Discard
tap under an agent's proposal) goes to `sudo -n ra-routes --approval`; {"routes_status": true} (/routes, host
running) is answered here from root's rules file (lib/job_routes.py), display only.
The owner's idle settings ({"idle_approval": {...}}: /idle, signed by the Lambda) go to `sudo -n ra-idle --approval`.
Scheduled task lists with pins ({"task_list": {...}}) use the host's current profile catalog.
"""

import json
import os
import re
import subprocess

from chat import owner_notice
from ra_common.text import clip_units
from chat.notice_format import Detailed, notice
from tracing import tracing
from host_config import log  # noqa: F401  (same directory)

RA_MAIL = "/usr/local/bin/ra-mail"
RA_EMAIL = "/usr/local/bin/ra-email"
RA_DRIVE = "/usr/local/bin/ra-drive"
RA_REPO = "/usr/local/bin/ra-repo"
RA_APP = "/usr/local/bin/ra-app"
RA_CALENDAR = "/usr/local/bin/ra-calendar"
RA_HOMELINE = "/usr/local/bin/ra-homeline"
RA_ROUTES = "/usr/local/bin/ra-routes"
RA_IDLE = "/usr/local/bin/ra-idle"
TRACED_APPROVALS = ("email_approval", "drive_approval", "calendar_approval", "app_approval", "repo_created",
                    "routes_approval", "idle_approval")


def stderr_tail(p, chars):
    """The end of a finished root-run tool's stderr for the owner, else its exit status."""
    stderr = p.stderr.decode("utf-8", "replace").strip()
    if not stderr:
        return f"exit {p.returncode}"
    return ("… " if len(stderr) > chars else "") + stderr[-chars:]


def run_email_approval(notices, body, runner=subprocess.run, tool=RA_EMAIL, key="email_approval",
                       failed="❌ Email approval failed", flag="--approval", timeout=300, *, complete=None):
    """Pass a signed approval to root-run ra-email (or ra-drive, ra-app, or a created repo to ra-repo); tell the
    owner if the tool couldn't, or what it reports when it doesn't notify them itself."""
    chat_id = body.get("chat_id")
    token = body[key]
    trace_id = None
    request_id = None
    env = {}
    quota_result = None
    if key in TRACED_APPROVALS:
        trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
        candidate = token.get("id") if isinstance(token, dict) else None
        if isinstance(candidate, str) and re.fullmatch(r"[0-9a-f]{12}", candidate):
            request_id = candidate
        env["env"] = dict(os.environ, RA_TRACE_ID=trace_id)

    def record(action, outcome, reason=None, **meta):
        if trace_id:
            tracing.write_action("bridge", action, outcome, reason, trace_id, request_id=request_id,
                                 kind=key, **meta)

    try:
        p = runner(["sudo", "-n", tool, flag], input=json.dumps(token).encode(),
                   capture_output=True, timeout=timeout, **env)
        out = p.stdout.decode("utf-8", "replace").strip().splitlines()
        try:
            result = json.loads(out[-1]) if out else {}
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        log(f"{key.replace('_', ' ')}: exit {p.returncode}, notified {result.get('notified')}")
        outcome = "ok" if p.returncode == 0 else "refused" if p.returncode == 3 else "error"
        record("bridge.approval_relay", outcome, None if outcome == "ok" else "tool_exit")
        send_result = not complete or complete(outcome, None if outcome == "ok" else "tool_exit")
        if result.get("ok") and body.get("keep_approval") and chat_id and body.get("message_id"):
            try:
                notices.edit_buttons(owner_notice.Origin(chat_id), body["message_id"])
            except Exception as e:  # noqa: BLE001
                log(f"{key}: could not remove approval buttons ({e.__class__.__name__})")
        if not send_result:
            return
        if "notified" in result and result["notified"] is None:
            record("bridge.approval_notice", "error", "delivery_unconfirmed", via="root")
            return
        if result.get("notified"):
            record("bridge.approval_notice", "ok", via="root")
            return
        if result.get("quota_refusal"):
            quota_result = result
        structured = result.get("notice")
        if structured:
            text = notice(structured["title"], *(tuple(line) if isinstance(line, list) else line
                                                 for line in structured["lines"]))
        else:
            text = result.get("text") or Detailed.build(failed, stderr_tail(p, 500))
            if result.get("detailed") is True:
                text = Detailed.restore(text)
    except Exception as e:  # noqa: BLE001
        log(f"{key.replace('_', ' ')} error: {e!r}")
        record("bridge.approval_relay", "error",
               "timeout" if isinstance(e, subprocess.TimeoutExpired) else "relay_failed")
        if complete and not complete("error", "relay_failed"):
            return
        text = Detailed.build(failed, clip_units(f"Host error: {e}", 500))
    if chat_id:
        try:
            origin = owner_notice.Origin(chat_id)
            message_id = body.get("message_id")
            if quota_result and message_id and body.get("card_buttons") and quota_result.get("quota_hash"):
                footer = quota_result["quota_footer"]
                digest = quota_result["quota_hash"]
                card = "\n".join(filter(None, (quota_result["preview"], body.get("routing_footer"), footer)))
                buttons = [[(label, cb.rsplit(":", 1)[0] + ":" + digest) for label, cb in row]
                           for row in body["card_buttons"]]
                try:
                    edited = token["h"] == digest or notices.edit_text(origin, message_id, card, buttons=buttons)
                except Exception:  # noqa: BLE001 (reply if the card is no longer editable)
                    edited = None
                if edited is None:
                    record("bridge.approval_notice", "error", "delivery_unconfirmed", via="bridge")
                    return
                if edited:
                    record("bridge.approval_notice", "ok", via="bridge")
                    return
            options = {"reply_to": message_id} if quota_result and message_id else {}
            delivered = notices.send_text(origin, text, **options).complete
        except Exception:
            record("bridge.approval_notice", "error", "send_failed", via="bridge")
            raise
        record("bridge.approval_notice", "ok" if delivered else "error", None if delivered else "send_failed", via="bridge")
    else:
        record("bridge.approval_notice", "refused", "no_chat")


def run_sendas_status(notices, body, runner=subprocess.run):
    """/sendas: report who external mail is From now (read-only; the buttons are on the Lambda's message)."""
    chat_id = body.get("chat_id")
    try:
        p = runner(["sudo", "-n", RA_EMAIL, "--sendas-status"], input=b"", capture_output=True, timeout=60)
        out = p.stdout.decode("utf-8", "replace").strip()
        text = (f"✉️ Sender setting\n{out}" if p.returncode == 0 and out else
                Detailed.build("❌ Couldn't read the sender setting", stderr_tail(p, 300)))
    except Exception as e:  # noqa: BLE001
        text = Detailed.build("❌ Couldn't read the sender setting", clip_units(str(e), 300))
    if chat_id:
        notices.send_text(owner_notice.Origin(chat_id), text)


def run_drive_approval(notices, body, runner=subprocess.run):
    """Pass a signed Drive share approval to root-run ra-drive."""
    run_email_approval(notices, body, runner, RA_DRIVE, "drive_approval", "❌ Drive share approval failed")


def run_app_approval(notices, body, runner=subprocess.run):
    """Pass a signed app request approval to root-run ra-app (venv build / apply can take a while)."""
    run_email_approval(notices, body, runner, RA_APP, "app_approval", "❌ App request failed", timeout=3600)


def run_calendar_approval(notices, body, runner=subprocess.run):
    """Pass a signed Google Calendar change approval to root-run ra-calendar."""
    run_email_approval(notices, body, runner, RA_CALENDAR, "calendar_approval", "❌ Calendar approval failed")


def run_homeline_approval(notices, body, runner=subprocess.run):
    """Pass a signed /homeline on|off or home-line page approval to root-run ra-homeline."""
    run_email_approval(notices, body, runner, RA_HOMELINE, "homeline_approval", "❌ Home line change failed")


def run_homeline_status(notices, body, runner=subprocess.run):
    """/homeline status or /laptop status ("laptop": true): what root-run ra-homeline reports (read-only)."""
    chat_id = body.get("chat_id")
    title, name, flag = (("💻 Laptop browser", "the laptop browser", "--laptop-status") if body.get("laptop") is True
                         else ("🏠 Home line", "the home line", "--status"))
    try:
        p = runner(["sudo", "-n", RA_HOMELINE, flag], input=b"", capture_output=True, timeout=60)
        out = p.stdout.decode("utf-8", "replace").strip()
        if p.returncode == 0 and out:
            summary, endpoints = [title], []
            for line in out.splitlines():
                state, sep, endpoint = line.partition(" (Mac ")
                summary.append(state)
                if sep:
                    endpoints.append(f"{state.partition(':')[0]}: Mac {endpoint.removesuffix(')')}")
            text = Detailed.build("\n".join(summary), "\n".join(endpoints))
        else:
            text = Detailed.build(f"❌ Couldn't read {name}", stderr_tail(p, 300))
    except Exception as e:  # noqa: BLE001
        text = Detailed.build(f"❌ Couldn't read {name}", clip_units(str(e), 300))
    if chat_id:
        notices.send_text(owner_notice.Origin(chat_id), text)


def run_routes_approval(notices, body, runner=subprocess.run, *, complete=None):
    """Pass a signed /routes set|reset or a routing proposal's tap to root-run ra-routes."""
    run_email_approval(notices, body, runner, RA_ROUTES, "routes_approval", "❌ Routing not changed", complete=complete)


def run_routes_status(notices, body, agents=None):
    """/routes: the rules from root's file and whether each can run now (read-only)."""
    import job_routes  # host/lib
    import named_profiles
    from ra_common import Failed

    trace_id = tracing.new_trace_id()
    try:
        state = job_routes.load()
        profiles_unreadable = False
        try:
            profiles = named_profiles.load()
        except Failed:
            profiles = {}
            profiles_unreadable = True
        registry = named_profiles.registry(profiles)
        lines = job_routes.status_lines(job_routes.chat_capable() if agents is None else agents, state=state,
                                        registry=registry)
        lines += named_profiles.route_status(profiles, state, registry)
        if profiles_unreadable:
            lines.append("⚠️ Saved profiles are unreadable.")
        text = notice("🧭 Job routing", *lines, "Set route: /routes set KIND PROFILE [down|top|none]",
                      "Set chat fallback: /routes set chat down|top|none",
                      "Set order: /routes set chain PROFILE …", "Reset order: /routes reset chain")
        chain = state.get("chain")
        tracing.write_action("bridge", "route.status", "ok", None, trace_id, rules=len(state["rules"]),
                             chain_configured=chain is not None, candidates=len(chain or ()),
                             profiles_unreadable=profiles_unreadable)
    except job_routes.RouteError as e:
        text = notice("❌ Routing rules unreadable", ("Reason", str(e)))
        tracing.write_action("bridge", "route.status", "error", "unreadable", trace_id)
    if body.get("chat_id"):
        notices.send_text(owner_notice.Origin(body["chat_id"]), text)


def run_profiles_status(notices, body):
    from chat import chat_selection
    from ra_common import Failed

    trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
    try:
        _, registry = chat_selection.catalog()
        text = notice("🤖 Profiles", *chat_selection.choices(registry), "Switch with /new PROFILE.",
                      "/profiles create PROFILE NAME", "/profiles rename PROFILE NAME")
        outcome, reason = "ok", None
    except Failed:
        text = notice("⚠️ Profile catalog unavailable")
        outcome, reason = "error", "catalog_unreadable"
    sent = notices.send_text(owner_notice.Origin(body["chat_id"]), text).complete
    tracing.write_action("bridge", "route.profiles_status", outcome if sent else "error",
                         reason if sent else "send_failed", trace_id)


def run_task_list(notices, body):
    from named_profiles import task_list_catalog
    from ra_common.destinations import task_list_text

    trace_id = tracing.valid_trace_id(body.get("trace_id")) or tracing.new_trace_id()
    task_list = body["task_list"]
    catalog = task_list_catalog()
    text = task_list_text(task_list["heading"], task_list["cards"], catalog)
    sent = notices.send_text(owner_notice.Origin(body["chat_id"]), text).complete
    tracing.write_action("bridge", "bridge.tasks_list", "ok" if sent else "error",
                         None if sent else "send_failed", trace_id, catalog_available=catalog is not None)


def run_repo_created(notices, body, runner=subprocess.run):
    """The owner tapped Create and the Lambda made the repo: root-run ra-repo clones it."""
    run_email_approval(notices, body, runner, RA_REPO, "repo_created", "❌ Cloning the new repo failed", "--created")


def run_idle_approval(notices, body, runner=subprocess.run):
    """Pass the owner's signed /idle change to root-run ra-idle."""
    run_email_approval(notices, body, runner, RA_IDLE, "idle_approval", "❌ Idle settings not changed")


def changes_routing(body):
    token = body.get("routes_approval")
    return isinstance(token, dict) and (token.get("act") == "routes" or token.get("a") == "approve")


def wanted(body):
    """True for the bodies relay() handles (the bridge runs them at once, never queued behind a turn)."""
    return isinstance(body, dict) and ("email_approval" in body or "drive_approval" in body
                                       or "app_approval" in body or "calendar_approval" in body
                                       or "repo_created" in body or "homeline_approval" in body
                                       or "routes_approval" in body or bool(body.get("routes_status"))
                                       or "idle_approval" in body
                                       or bool(body.get("profiles_status")) or bool(body.get("task_list"))
                                       or "peer_approval" in body or bool(body.get("peer_status"))
                                       or bool(body.get("sendas_status")) or bool(body.get("homeline_status")))


def relay(notices, body):
    """The bridge's entry point (in a thread): a signed approval / tap, or a /sendas status request."""
    if "peer_approval" in body:
        run_email_approval(notices, body, tool=RA_MAIL, key="peer_approval", failed="❌ Mail change failed")
    elif body.get("peer_status"):
        try:
            p = subprocess.run(["sudo", "-n", RA_MAIL, "peers"], capture_output=True, timeout=60)
            text = notice("📨 Mail correspondents", p.stdout.decode("utf-8", "replace").strip()) if p.returncode == 0 \
                else notice("❌ Mail status unavailable")
        except (OSError, subprocess.TimeoutExpired):
            text = notice("❌ Mail status unavailable")
        notices.send_text(owner_notice.Origin(body["chat_id"]), text)
    elif "email_approval" in body:
        run_email_approval(notices, body)
    elif "drive_approval" in body:
        run_drive_approval(notices, body)
    elif "app_approval" in body:
        run_app_approval(notices, body)
    elif "calendar_approval" in body:
        run_calendar_approval(notices, body)
    elif "repo_created" in body:
        run_repo_created(notices, body)
    elif "homeline_approval" in body:
        run_homeline_approval(notices, body)
    elif body.get("homeline_status"):
        run_homeline_status(notices, body)
    elif "routes_approval" in body:
        run_routes_approval(notices, body)
    elif "idle_approval" in body:
        run_idle_approval(notices, body)
    elif body.get("profiles_status"):
        run_profiles_status(notices, body)
    elif body.get("routes_status"):
        run_routes_status(notices, body)
    elif body.get("task_list"):
        run_task_list(notices, body)
    else:
        run_sendas_status(notices, body)
