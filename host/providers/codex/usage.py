"""ChatGPT-plan (Codex) usage for Telegram /usage (see host/lib/usage_limits.py for the contract).

Live: GET https://chatgpt.com/backend-api/wham/usage with the Codex login's token and
account ID (auth.json in the account's config dir, see lib/accounts.py). The response has "plan_type" and "rate_limit":
{"allowed", "limit_reached", "primary_window": {"used_percent", "limit_window_seconds",
"reset_at"}, "secondary_window": ... | null}. Enterprise/workspace plans (e.g. "ent26") have
"rate_limit": null and a USD budget instead: "spend_control": {"reached", "individual_limit":
{"limit", "used", "used_percent", "reset_at"}}, plus "credits": {"overage_limit_reached"}.
It also holds the e-mail and user/account IDs: only the fields above are used.

Fallback when that fails: the newest "rate_limits" snapshot Codex itself wrote to
<config dir>/sessions/**/*.jsonl ({"primary"/"secondary": {"used_percent", "window_minutes",
"resets_at"}, "plan_type"}), labeled with the time of that Codex run.
The token is only read, never refreshed: the next Codex run refreshes it.
"""

import json
from datetime import datetime

NAME = "Codex"
URL = "https://chatgpt.com/backend-api/wham/usage"
EXPIRED = "login token expired; it refreshes on the next Codex run"
SESSION_FILES = 20  # newest session files searched for a snapshot


def usage(fetch, config_dir, now):
    try:
        tokens = json.loads((config_dir / "auth.json").read_text())["tokens"]
        token, account = tokens["access_token"], tokens["account_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": "not logged in (no ChatGPT login in auth.json)", "logged_out": True}
    try:
        status, data = fetch(URL, {"Authorization": f"Bearer {token}", "ChatGPT-Account-Id": account,
                                   "User-Agent": "codex-cli"})
    except (OSError, ValueError) as e:
        status, data, why = None, None, "timed out" if "timed out" in str(e) else type(e).__name__
    else:
        why = EXPIRED if status in (401, 403) else f"HTTP {status}"
    if status == 200 and isinstance(data, dict) and (
            isinstance(data.get("rate_limit"), dict) or isinstance(data.get("spend_control"), dict)):
        return from_api(data)
    snap = from_sessions(config_dir)
    if snap:
        snap["note"] = f"(live check failed: {why})"
        return snap
    if status in (401, 403):
        return {"error": EXPIRED}
    return {"error": f"usage request failed ({why})"}


def from_api(data):
    rl = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else {}
    windows = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if isinstance(w, dict) and isinstance(w.get("used_percent"), (int, float)):
            windows.append({"window_seconds": w.get("limit_window_seconds") or 0,
                            "used_percent": w["used_percent"], "resets_at": w.get("reset_at")})
    out = {"plan": plan(data.get("plan_type")), "windows": windows, "error": None}
    if rl.get("limit_reached") or rl.get("allowed") is False:
        out["limited"] = True
    sc = data.get("spend_control") if isinstance(data.get("spend_control"), dict) else {}
    il = sc.get("individual_limit")
    if isinstance(il, dict) and isinstance(il.get("used_percent"), (int, float)):
        line = {"label": "spend limit", "used_percent": il["used_percent"], "resets_at": il.get("reset_at")}
        used, limit = money(il.get("used")), money(il.get("limit"))
        if used is not None and limit is not None and il.get("unit", "usd") == "usd":
            line["label"] = f"spend limit (${used:.2f} of ${limit:.2f})"
        windows.append(line)
    credits = data.get("credits") if isinstance(data.get("credits"), dict) else {}
    if sc.get("reached") or credits.get("overage_limit_reached"):
        out["limited"] = True
    return out


def money(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def plan(p):
    return p if isinstance(p, str) and p else None


def from_sessions(config_dir):
    """The newest rate_limits snapshot in the session logs, or None."""
    try:
        files = sorted((config_dir / "sessions").rglob("*.jsonl"), key=lambda p: p.stat().st_mtime,
                       reverse=True)[:SESSION_FILES]
    except OSError:
        return None
    for path in files:
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            rl = (event.get("payload") or {}).get("rate_limits") if isinstance(event, dict) else None
            if not isinstance(rl, dict):
                continue
            when = iso_epoch(event.get("timestamp")) or path.stat().st_mtime
            windows = []
            for key in ("primary", "secondary"):
                w = rl.get(key)
                if isinstance(w, dict) and isinstance(w.get("used_percent"), (int, float)):
                    resets = w.get("resets_at")
                    if not isinstance(resets, (int, float)) and isinstance(w.get("resets_in_seconds"), (int, float)):
                        resets = when + w["resets_in_seconds"]
                    windows.append({"window_seconds": int((w.get("window_minutes") or 0) * 60),
                                    "used_percent": w["used_percent"],
                                    "resets_at": resets if isinstance(resets, (int, float)) else None})
            out = {"plan": plan(rl.get("plan_type")), "windows": windows, "error": None,
                   "as_of": when, "as_of_label": "last Codex run"}
            if rl.get("rate_limit_reached_type"):
                out["limited"] = True
            return out
    return None


def iso_epoch(iso):
    if not isinstance(iso, str):
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
