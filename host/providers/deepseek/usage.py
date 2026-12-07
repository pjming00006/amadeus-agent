"""DeepSeek: Telegram /usage shows this month's spend so far (contract in host/lib/usage_limits.py).

DeepSeek has no plan limits and no API for spend history: GET /user/balance returns the current balance only
(api-docs.deepseek.com, read 2026-12-07). So this is a gateway estimate, summed from the gateway's model_call
trace events (/srv/agent/traces/models/, every caller of the host's gateway: chats, tasks, jobs) for both
aliases, from the 1st of the month 00:00 in the owner's time zone. Nothing is sent anywhere; no key is read.

Price per call (docs/architecture/deepseek-provider.md "Cost"):
- With the cache-hit count (usage.cache_hit_tokens, written by the gateway since it records it): hits at the
  cache-hit rate, the rest of the input at the cache-miss rate, output at the output rate, all at the peak or
  off-peak rate by the call's UTC time. Chinese public holidays (off-peak at DeepSeek) are priced as peak.
- Without it (older events, or the backend didn't say): all input at the cache-miss rate. An upper bound,
  shown as such.
- A finished call without token counts can't be priced: counted as "not counted", so the total is too low.
Spend is "unavailable" when the trace dir can't be read, and $0.00 only when it was read and had no calls.
"""

import datetime
import json

NAME = "DeepSeek"

# USD per million tokens at peak: cache hit, cache miss, output (api-docs.deepseek.com/quick_start/pricing,
# read 2026-12-07). Off-peak is half. The peak miss/output rates equal models.json's cost_per_mtok (a test
# keeps them in step).
PEAK_PER_MTOK = {
    "deepseek-flash": (0.006, 0.30, 1.20),
    "deepseek-pro": (0.044, 1.32, 3.96),
}
OFF_PEAK_FACTOR = 0.5
# Peak: Mon-Fri 01:00-04:00 and 06:00-10:00 UTC.
PEAK_HOURS_UTC = frozenset(range(1, 4)) | frozenset(range(6, 10))


def peak(t):
    t = t.astimezone(datetime.timezone.utc)
    return t.weekday() < 5 and t.hour in PEAK_HOURS_UTC


def price(alias, t, tokens_in, tokens_out, hits):
    """(USD, exact) for one call. exact False: no cache data, all input priced as cache misses."""
    hit, miss, out = (r * (1 if peak(t) else OFF_PEAK_FACTOR) for r in PEAK_PER_MTOK[alias])
    exact = hits is not None
    hits = hits if exact else 0
    return (hits * hit + (tokens_in - hits) * miss + tokens_out * out) / 1_000_000, exact


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def month_start(now, tz):
    local = datetime.datetime.fromtimestamp(now, tz)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def events(models_dir, start, end):
    """(model_call events of the files that can hold [start, end], unreadable file count). The files are
    named by the gateway's local date, so one day either side is read and the events are cut by ts."""
    first, last = (start - datetime.timedelta(days=1)).date(), (end + datetime.timedelta(days=1)).date()
    out, unreadable = [], 0
    for path in sorted(models_dir.iterdir()):  # raises when the dir can't be listed
        if path.suffix != ".jsonl":
            continue
        try:
            day = datetime.date.fromisoformat(path.stem)
        except ValueError:
            continue
        if not first <= day <= last:
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            unreadable += 1
            continue
        for line in text.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "model_call" and ev.get("alias") in PEAK_PER_MTOK:
                out.append(ev)
    return out, unreadable


def spend(models_dir, start, end):
    """Sum this window's DeepSeek calls. None when the trace dir can't be read at all."""
    if not models_dir.is_dir():
        return None
    try:
        found, unreadable = events(models_dir, start, end)
    except OSError:
        return None
    totals = {alias: {"usd": 0.0, "calls": 0} for alias in PEAK_PER_MTOK}
    upper = {"usd": 0.0, "calls": 0}
    unpriced = 0
    for ev in found:
        try:
            t = datetime.datetime.fromisoformat(ev["ts"])
        except (KeyError, TypeError, ValueError):
            unpriced += 1
            continue
        if t.tzinfo is None or not start <= t <= end:
            continue
        usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        tokens_in, tokens_out = _int(usage.get("input_tokens")), _int(usage.get("output_tokens"))
        if tokens_in is None or tokens_out is None:
            if ev.get("outcome") == "ok":
                unpriced += 1  # finished, billed, but no token counts
            continue  # a refusal or a failure without tokens costs nothing
        hits = _int(usage.get("cache_hit_tokens"))
        usd, exact = price(ev["alias"], t, tokens_in, tokens_out, hits if hits is not None and hits <= tokens_in
                           else None)
        totals[ev["alias"]]["usd"] += usd
        totals[ev["alias"]]["calls"] += 1
        if not exact:
            upper["usd"] += usd
            upper["calls"] += 1
    return {"aliases": totals, "upper": upper, "unpriced": unpriced, "unreadable": unreadable}


def usd(x):
    return "$0.00" if x == 0 else "< $0.01" if x < 0.01 else f"${x:,.2f}"


def calls(n):
    return f"{n} call{'' if n == 1 else 's'}"


def lines(result, start):
    since = f"Since: {start:%b} 1 00:00 {start:%Z}"
    if result is None:
        return ["Spend this month: unavailable (gateway traces not readable)", since]
    total = sum(a["usd"] for a in result["aliases"].values())
    count = sum(a["calls"] for a in result["aliases"].values())
    out = [f"Spend this month: {usd(total)} (gateway estimate)", since]
    if not count and not result["unpriced"] and not result["unreadable"]:
        out.append("No DeepSeek calls this month.")
    for alias, a in result["aliases"].items():
        if a["calls"]:
            out.append(f"{alias}: {usd(a['usd'])} · {calls(a['calls'])}")
    if result["upper"]["calls"]:
        out.append(f"Upper bound: {usd(result['upper']['usd'])} of it, {calls(result['upper']['calls'])} "
                   "without cache data")
    if result["unpriced"]:
        out.append(f"Not counted: {calls(result['unpriced'])} without token counts")
    if result["unreadable"]:
        n = result["unreadable"]
        out.append(f"Not counted: {n} unreadable trace file{'' if n == 1 else 's'}")
    out.append("Not DeepSeek's bill: check platform.deepseek.com for that.")
    return out


def owner_zone(tz):
    if tz is not None:
        return tz
    import host_config  # host/lib, on sys.path in the bridge
    return host_config.zone(host_config.owner_tz_name())


def models_dir():
    from tracing import tracing  # host/lib
    return tracing.base_dir() / "models"


def usage(fetch, config_dir, now, tz=None):
    tz = owner_zone(tz)
    start = month_start(now, tz)
    result = spend(models_dir(), start, datetime.datetime.fromtimestamp(now, tz))
    report = {"lines": lines(result, start)}
    if result is not None:
        aliases = result["aliases"]
        report["by_alias"] = {
            alias: [f"Estimated spend this month: {usd(entry['usd'])} · {calls(entry['calls'])}"]
            for alias, entry in aliases.items() if entry["calls"] or not (result["unpriced"] or result["unreadable"])
        }
        report["shared_lines"] = [line for line in report["lines"] if line.startswith(
            ("Since:", "Not counted:"))]
        if result["upper"]["calls"]:
            report["shared_lines"].append(f"Cache-miss rate assumed for {calls(result['upper']['calls'])}")
    else:
        report["shared_lines"] = report["lines"]
    return report
