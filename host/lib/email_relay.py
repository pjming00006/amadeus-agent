"""Email approvals for the chat bridge (host/lib/telegram_bridge.py).

A tap on Send / Discard under an ra-email draft reaches the wake-bot Lambda, which signs it and queues
{"email_approval": {...}, "chat_id": ...}. The bridge hands it to root-run `sudo -n ra-email --approval`
(token on stdin) in a thread, at once (never queued behind an agent turn). ra-email checks the signature,
the draft and single use, sends, and tells the owner the outcome itself; this only reports when ra-email
couldn't. The bridge is just a courier: the signature is the authority (host/bin/ra-email).
/sendas taps travel the same way (same key, own signing domain). {"sendas_status": true} (the Lambda's
/sendas, host running) asks for the current setting: `sudo -n ra-email --sendas-status`, display only.
"""

import json
import subprocess

from host_config import log  # noqa: F401  (same directory)

RA_EMAIL = "/usr/local/bin/ra-email"


def stderr_tail(p, chars):
    """The end of a finished ra-email run's stderr for the owner, else its exit status."""
    return p.stderr.decode("utf-8", "replace").strip()[-chars:] or f"exit {p.returncode}"


def run_email_approval(tg, body, runner=subprocess.run):
    """Pass a signed approval to root-run ra-email; tell the owner if ra-email couldn't."""
    chat_id = body.get("chat_id")
    try:
        p = runner(["sudo", "-n", RA_EMAIL, "--approval"], input=json.dumps(body["email_approval"]).encode(),
                   capture_output=True, timeout=300)
        out = p.stdout.decode("utf-8", "replace").strip().splitlines()
        try:
            result = json.loads(out[-1]) if out else {}
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        log(f"email approval: exit {p.returncode}, notified {result.get('notified')}")
        if result.get("notified"):
            return
        text = result.get("text") or f"✉️ Email approval failed: {stderr_tail(p, 500)}"
    except Exception as e:  # noqa: BLE001
        log(f"email approval error: {e!r}")
        text = f"✉️ Email approval failed on the host: {e}"
    if chat_id:
        tg.send(chat_id, text)


def run_sendas_status(tg, body, runner=subprocess.run):
    """/sendas: report who external mail is From now (read-only; the buttons are on the Lambda's message)."""
    chat_id = body.get("chat_id")
    try:
        p = runner(["sudo", "-n", RA_EMAIL, "--sendas-status"], input=b"", capture_output=True, timeout=60)
        out = p.stdout.decode("utf-8", "replace").strip()
        text = (f"Current setting (reported by the host):\n{out}" if p.returncode == 0 and out else
                f"Couldn't read the current setting: {stderr_tail(p, 300)}")
    except Exception as e:  # noqa: BLE001
        text = f"Couldn't read the current setting: {e}"
    if chat_id:
        tg.send(chat_id, text)


def relay(tg, body):
    """The bridge's entry point (in a thread): a signed approval / tap, or a /sendas status request."""
    if "email_approval" in body:
        run_email_approval(tg, body)
    else:
        run_sendas_status(tg, body)
