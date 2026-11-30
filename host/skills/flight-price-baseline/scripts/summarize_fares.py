#!/usr/bin/env python3
"""Summarize Google Flights calendar fares into a price baseline (Markdown for the vault note).

Input: a TSV file (header required), one row per priced date from search_dates:
  route   depart      return      price
  HNL     2027-02-10  2027-02-16  317
  route  = a short label per destination (e.g. HNL, DEN); one section per route, in input order
  depart = YYYY-MM-DD; return = YYYY-MM-DD or empty (one-way); price = whole USD
Duplicate (route, depart, return) rows keep the lowest price (overlapping ranges, re-runs).

Output: per route, monthly bullets (range, typical = median, cheapest dates), a rule of thumb
(good <= 20th percentile, expensive >= 80th), the coverage (priced dates / months with no data),
then a folded raw-data callout so later runs can compare date by date.
"""
import argparse, csv, statistics
from collections import OrderedDict
from datetime import date


def load(path):
    best = OrderedDict()
    with open(path, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            r = {k.strip(): (v or "").strip() for k, v in r.items()}
            if not r.get("price"):
                continue
            key = (r["route"], r["depart"], r.get("return", ""))
            price = round(float(r["price"]))
            if key not in best or price < best[key]:
                best[key] = price
    routes = OrderedDict()
    for (route, dep, ret), price in best.items():
        routes.setdefault(route, []).append((date.fromisoformat(dep), ret, price))
    return routes


def pct(values, p):
    """Nearest-rank percentile (p in 0..100) of a non-empty list."""
    s = sorted(values)
    return s[max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))]


def md(d):
    return f"{d.month}/{d.day}"


def trip(dep, ret):
    return f"{md(dep)}–{md(date.fromisoformat(ret))}" if ret else md(dep)


def months_between(a, b):
    y, m = a.year, a.month
    while (y, m) <= (b.year, b.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def section(route, rows, label, window):
    rows.sort()
    prices = [p for _, _, p in rows]
    good, high = pct(prices, 20), pct(prices, 80)
    out = [f"## {label or route} (as of {window['asof']})", ""]
    by_month = OrderedDict()
    for dep, ret, p in rows:
        by_month.setdefault((dep.year, dep.month), []).append((dep, ret, p))
    first = date.fromisoformat(window["start"]) if window["start"] else rows[0][0]
    last = date.fromisoformat(window["end"]) if window["end"] else rows[-1][0]
    missing = []
    for ym in months_between(first, last):
        name = date(ym[0], ym[1], 1).strftime("%b %Y")
        items = by_month.get(ym)
        if not items:
            missing.append(name)
            continue
        ps = [p for _, _, p in items]
        cheap = sorted(items, key=lambda t: (t[2], t[0]))[:2]
        cheap_txt = ", ".join(f"{trip(d, r)} ${p}" for d, r, p in cheap)
        rng = f"${min(ps)}" if min(ps) == max(ps) else f"${min(ps)}–{max(ps)}"
        out.append(f"- **{name}:** {rng}, typical ${round(statistics.median(ps))} "
                   f"({len(ps)} dates). Cheapest: {cheap_txt}")
    out += ["", f"**Rule of thumb:** under ~${good} is a good price, ~${round(statistics.median(prices))} "
            f"is typical, over ~${high} is expensive (20th / 50th / 80th percentile of {len(prices)} "
            "priced dates)."]
    best = sorted(rows, key=lambda t: (t[2], t[0]))[:3]
    out.append("**Cheapest overall:** " + ", ".join(f"{trip(d, r)} **${p}**" for d, r, p in best))
    if missing:
        out.append(f"**No data for:** {', '.join(missing)} (blocked, not on sale yet, or no fare "
                   "returned; a gap is not a high price)")
    out += ["", f"> [!data]- Raw {route} fares ({window['asof']}, depart / return / USD)"]
    out += [f"> {d.isoformat()} {r or '-'} {p}" for d, r, p in rows]
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tsv")
    ap.add_argument("--asof", required=True, help="search time label, e.g. '2026-11-29 23:10 PT'")
    ap.add_argument("--start", default="", help="first departure date searched (YYYY-MM-DD)")
    ap.add_argument("--end", default="", help="last departure date searched (YYYY-MM-DD)")
    ap.add_argument("--label", action="append", default=[],
                    help="ROUTE=heading, e.g. 'HNL=Honolulu (HNL), 6-night round trip' (repeatable)")
    a = ap.parse_args()
    labels = dict(x.split("=", 1) for x in a.label)
    routes = load(a.tsv)
    if not routes:
        print("NO_RESULTS: no priced rows in the TSV")
        return
    window = {"asof": a.asof, "start": a.start, "end": a.end}
    print("\n\n".join(section(r, rows, labels.get(r), window) for r, rows in routes.items()))


if __name__ == "__main__":
    main()
