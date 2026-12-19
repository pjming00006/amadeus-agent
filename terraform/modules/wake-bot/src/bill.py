"""Telegram /bill: the whole AWS account's cost this month (Cost Explorer).

Answered by the Lambda, so it works while the host is stopped. Two Cost Explorer
calls per /bill (GetCostAndUsage + GetCostForecast), $0.01 each. Cost Explorer
works in UTC dates with an exclusive End, and its data lags about a day.
"""

from datetime import datetime, timedelta, timezone

import boto3

from ra_common.text import Detailed

TOP_N = 5
_ce = None


def ce():
    # Cost Explorer has a single endpoint, in us-east-1.
    global _ce
    if _ce is None:
        _ce = boto3.client("ce", region_name="us-east-1")
    return _ce


def first_of_month(d):
    return d.replace(day=1)


def next_month(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def money(amount, unit):
    return f"${amount:,.2f}" if unit == "USD" else f"{amount:,.2f} {unit}"


def short_service(name):
    for prefix in ("Amazon ", "AWS "):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def period_label(start, end):
    """Inclusive label for [start, end): 'Nov 1–24', 'Nov 1', 'Oct 1–31'."""
    last = end - timedelta(days=1)
    first = f"{start:%b} {start.day}"
    return first if last == start else f"{first}–{last.day}"


def error_text(e):
    code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code")
    return code or type(e).__name__


def costs_by_service(start, end):
    """({service: amount}, unit) for [start, end), UnblendedCost, whole account."""
    totals, unit, token = {}, "USD", None
    while True:
        kw = {"TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
              "Granularity": "MONTHLY", "Metrics": ["UnblendedCost"],
              "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}]}
        if token:
            kw["NextPageToken"] = token
        r = ce().get_cost_and_usage(**kw)
        for period in r.get("ResultsByTime", []):
            for g in period.get("Groups", []):
                m = g["Metrics"]["UnblendedCost"]
                unit = m.get("Unit") or unit
                name = g["Keys"][0]
                totals[name] = totals.get(name, 0.0) + float(m["Amount"])
        token = r.get("NextPageToken")
        if not token:
            return totals, unit


def forecast(start, end):
    r = ce().get_cost_forecast(TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
                               Metric="UNBLENDED_COST", Granularity="MONTHLY")
    return float(r["Total"]["Amount"]), r["Total"].get("Unit", "USD")


def report(today=None):
    today = today or datetime.now(timezone.utc).date()
    month_start = first_of_month(today)
    if today == month_start:
        # Month to date would be empty (Start == End is invalid anyway): show last month.
        start, end, what = first_of_month(today - timedelta(days=1)), today, "last month"
    else:
        start, end, what = month_start, today, "month to date"
    try:
        services, unit = costs_by_service(start, end)
    except Exception as e:  # noqa: BLE001
        return (f"❌ Couldn't read Cost Explorer\nReason: {error_text(e)}\n"
                "Is ce:GetCostAndUsage allowed for the bot's role?")

    total = sum(services.values())
    lines = [f"💵 AWS bill: {money(total, unit)}", f"Period: {period_label(start, end)} ({what}, whole account)"]
    top = sorted(((a, n) for n, a in services.items() if round(a, 2) != 0), reverse=True)
    breakdown = []
    for amount, name in top[:TOP_N]:
        breakdown.append(f"  {money(amount, unit)}  {short_service(name)}")
    if len(top) > TOP_N:
        rest = sum(a for a, _ in top[TOP_N:])
        n = len(top) - TOP_N
        breakdown.append(f"  {money(rest, unit)}  {n} other service{'s' if n > 1 else ''}")

    # Estimate for the whole current month: actuals so far (through yesterday) + forecast from today.
    try:
        rest_of_month, f_unit = forecast(today, next_month(today))
        so_far = total if what == "month to date" else 0.0
        lines.append(f"Forecast (end of {today:%B}): ≈ {money(so_far + rest_of_month, f_unit)}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"Forecast: not available yet ({error_text(e)})")

    lines.append("Cost Explorer data lags ~24h; today isn't included. Each /bill costs $0.02 (2 API calls).")
    return Detailed.build("\n".join(lines), "\n".join(breakdown))
