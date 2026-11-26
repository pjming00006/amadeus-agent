"""Email approvals for the chat bridge (host/lib/telegram_bridge.py).

A tap on Send / Discard under an ra-email draft reaches the wake-bot Lambda, which signs it and queues
{"email_approval": {...}, "chat_id": ...}. The bridge hands it to root-run `sudo -n ra-email --approval`
(token on stdin) in a thread, at once (never queued behind an agent turn). ra-email checks the signature,
the draft and single use, sends, and tells the owner the outcome itself; this only reports when ra-email
couldn't. The bridge is just a courier: the signature is the authority (host/bin/ra-email).
"""

import json
import subprocess


def log(msg):
    print(msg, flush=True)


RA_EMAIL = "/usr/local/bin/ra-email"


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
        text = result.get("text") or ("✉️ Email approval failed: "
                                      + (p.stderr.decode("utf-8", "replace").strip()[-500:] or f"exit {p.returncode}"))
    except Exception as e:  # noqa: BLE001
        log(f"email approval error: {e!r}")
        text = f"✉️ Email approval failed on the host: {e}"
    if chat_id:
        tg.send(chat_id, text)
