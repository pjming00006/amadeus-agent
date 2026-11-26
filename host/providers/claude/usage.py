"""Claude subscription usage for Telegram /usage (see host/lib/usage_limits.py for the contract).

GET https://api.anthropic.com/api/oauth/usage with the account's Claude Code OAuth token
(.credentials.json in its config dir, see lib/accounts.py). The response has windows like "five_hour" and "seven_day"
(plus optional per-model ones, often null), each {"utilization": percent, "resets_at": ISO}.
The token is only read, never refreshed: the next Claude run refreshes it.
"""

import json
from datetime import datetime

NAME = "Claude"
URL = "https://api.anthropic.com/api/oauth/usage"
EXPIRED = "login token expired; it refreshes on the next Claude run"
ORDER = ["five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"]
LABELS = {"five_hour": "5-hour", "seven_day": "7-day", "seven_day_opus": "7-day Opus",
          "seven_day_sonnet": "7-day Sonnet"}


def label(key):
    if key in LABELS:
        return LABELS[key]
    words = key.split("_")
    if len(words) >= 2 and words[0] == "seven" and words[1] == "day":
        return "7-day " + " ".join(words[2:]).capitalize()
    return key.replace("_", " ")


def epoch(iso):
    if not isinstance(iso, str) or not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def usage(fetch, config_dir, now):
    try:
        oauth = json.loads((config_dir / ".credentials.json").read_text())["claudeAiOauth"]
        token = oauth["accessToken"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": "not logged in (no Claude credentials)", "logged_out": True}
    plan = oauth.get("subscriptionType") if isinstance(oauth.get("subscriptionType"), str) else None
    expires = oauth.get("expiresAt")
    if isinstance(expires, (int, float)) and expires / 1000 <= now:
        return {"plan": plan, "error": EXPIRED}
    status, data = fetch(URL, {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})
    if status in (401, 403):
        return {"plan": plan, "error": EXPIRED}
    if status != 200 or not isinstance(data, dict):
        return {"plan": plan, "error": f"usage request failed (HTTP {status})"}
    keys = [k for k in ORDER if k in data] + [k for k in data if k not in ORDER]
    windows = []
    for key in keys:
        w = data[key]
        if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
            windows.append({"label": label(key), "used_percent": w["utilization"],
                            "resets_at": epoch(w.get("resets_at"))})
    return {"plan": plan, "windows": windows, "error": None}
