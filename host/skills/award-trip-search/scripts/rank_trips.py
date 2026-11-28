#!/usr/bin/env python3
"""Pair outbound and return award flights into round trips and rank them.

Input: a TSV file (header required) with one row per candidate one-way flight:
  dir  date  dep  arr  flight  carrier  origin  dest  cabin  miles  taxes  seats  age_min  ref
  dir     = out | ret
  date    = YYYY-MM-DD (local departure date)
  dep/arr = HH:MM local; arr may carry a "+1" suffix for next-day arrival
  taxes   = USD number (5.60)
  age_min = seats.aero minutes_old
Output (--format telegram, default): one Markdown blockquote card per trip (bold header with total,
stay and airline; two lines per leg: date route · miles / times · flight; a 💡 why line). --format markdown: a compact table (去 / 回 rows) plus a "why" bullet per trip.
"""
import argparse, csv
from datetime import date

def load(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            r = {k.strip(): (v or "").strip() for k, v in r.items()}
            r["d"] = date.fromisoformat(r["date"])
            r["miles"] = int(r["miles"])
            r["taxes"] = float(r.get("taxes") or 0)
            r["seats"] = int(r.get("seats") or 0)
            r["age_min"] = int(r.get("age_min") or 0)
            rows.append(r)
    return rows

def age_txt(m):
    if m < 60: return f"{m}分钟前"
    if m < 1440: return f"{m/60:.0f}小时前"
    return f"{m/1440:.1f}天前"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tsv")
    ap.add_argument("--min-gap", type=int, required=True, help="min days between departure dates (inclusive)")
    ap.add_argument("--max-gap", type=int, required=True, help="max days (inclusive)")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--seats", type=int, default=1, help="party size; drops flights with fewer seats")
    ap.add_argument("--per-date-pair", type=int, default=1,
                    help="max trips kept for the same (out date, ret date); keeps the list diverse")
    ap.add_argument("--stale-min", type=int, default=1440, help="flag data older than this")
    ap.add_argument("--fresh-k", type=int, default=1500,
                    help="ranking penalty in miles per day of data age, per leg (0 = ignore freshness)")
    ap.add_argument("--fresh-cap", type=float, default=3.0, help="max days of age that count")
    ap.add_argument("--format", choices=["telegram", "markdown"], default="telegram",
                    help="telegram = one blockquote card per trip (default; reads well on a phone); "
                         "markdown = compact table + why list (wide screens / Markdown UIs)")
    a = ap.parse_args()

    rows = [r for r in load(a.tsv) if r["seats"] == 0 or r["seats"] >= a.seats]
    outs = [r for r in rows if r["dir"] == "out"]
    rets = [r for r in rows if r["dir"] == "ret"]
    if not outs or not rets:
        print("NO_RESULTS: missing outbound or return candidates"); return

    trips = []
    for o in outs:
        for r in rets:
            gap = (r["d"] - o["d"]).days
            if a.min_gap <= gap <= a.max_gap:
                trips.append((o, r, gap))
    if not trips:
        print(f"NO_RESULTS: no pair within {a.min_gap}-{a.max_gap} days"); return

    def age_pen(leg):
        return round(a.fresh_k * min(leg["age_min"] / 1440, a.fresh_cap))

    def score(t):
        """Ranking score in 'miles': real miles + a freshness penalty (older cache = less likely
        to still be bookable)."""
        o, r, _ = t
        return o["miles"] + r["miles"] + age_pen(o) + age_pen(r)

    def key(t):
        o, r, _ = t
        redeye = int("+1" in o["arr"]) + int("+1" in r["arr"])
        return (score(t), o["taxes"] + r["taxes"], redeye,
                -min(o["seats"] or 9, r["seats"] or 9), o["d"], r["d"])
    trips.sort(key=key)

    best_total = min(o["miles"] + r["miles"] for o, r, _ in trips)
    cheapest_out = min(o["miles"] for o, _, _ in trips)
    cheapest_ret = min(r["miles"] for _, r, _ in trips)
    seen, picked = {}, []
    for t in trips:
        o, r, _ = t
        k = (o["d"], r["d"])
        if seen.get(k, 0) >= a.per_date_pair: continue
        seen[k] = seen.get(k, 0) + 1
        picked.append(t)
        if len(picked) >= a.top: break

    # count same-price alternatives per date pair (other airport / time, same total)
    same_price = {}
    for o, r, _ in trips:
        k = (o["d"], r["d"], o["miles"] + r["miles"])
        same_price[k] = same_price.get(k, 0) + 1

    rendered = []
    for i, (o, r, gap) in enumerate(picked, 1):
        total = o["miles"] + r["miles"]
        why = []
        if total == best_total: why.append("总里程最低")
        else: why.append(f"比最低多 {(total-best_total)/1000:g}k")
        if o["miles"] == cheapest_out: why.append("去程最低档")
        if r["miles"] == cheapest_ret: why.append("回程最低档")
        if a.format == "markdown": why.append(f"住 {gap} 天")
        n_alt = same_price[(o["d"], r["d"], total)] - 1
        if n_alt > 0: why.append(f"同日同价还有 {n_alt} 种航班组合")
        for leg, nm in ((o, "去程"), (r, "回程")):
            if leg["seats"] and leg["seats"] <= 2: why.append(f"{nm}仅剩 {leg['seats']} 座")
            if leg["age_min"] > a.stale_min: why.append(f"{nm}数据{age_txt(leg['age_min'])}，需核实")
        if "+1" in r["arr"] or "+1" in o["arr"]: why.append("含红眼/次日到达")
        rendered.append((i, o, r, gap, total, "；".join(why), score((o, r, gap))))

    def md(leg): return leg["date"][5:].replace("-", "/")
    if a.format == "markdown":
        # The Telegram bridge renders pipe tables as an aligned monospace <pre>: keep it narrow
        # (phone width), no inline Markdown inside cells, and put the long "why" text below as a list.
        print("| # | 段 | 日期 | 时间 | 航线 | 航班 | 里程 | 合计 |")
        print("|---|---|---|---|---|---|---|---|")
        for i, o, r, gap, total, why_s, sc in rendered:
            for j, (leg, nm) in enumerate(((o, "去"), (r, "回"))):
                print("| {} | {} | {} | {}–{} | {}→{} | {} | {:g}k | {} |".format(
                    i if j == 0 else "", nm, md(leg), leg["dep"], leg["arr"],
                    leg["origin"], leg["dest"], leg["flight"], leg["miles"]/1000,
                    f"{total/1000:g}k+${o['taxes']+r['taxes']:.0f}" if j == 0 else ""))
        print()
        for i, o, r, gap, total, why_s, sc in rendered:
            carriers = "/".join(dict.fromkeys(x for x in (o["carrier"], r["carrier"]) if x))
            print(f"- **#{i}** {carriers} · 排序分 {sc/1000:.1f}k · {why_s}")
    else:
        # Cards: one Markdown blockquote per trip (Telegram shows it as a shaded block). Each leg is
        # split into two short lines on purpose so nothing wraps on a phone screen.
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        for i, o, r, gap, total, why_s, sc in rendered:
            carriers = "/".join(dict.fromkeys(x for x in (o["carrier"], r["carrier"]) if x))
            head = f"{medals.get(i, '#' + str(i))} {total/1000:g}k + ${o['taxes']+r['taxes']:.0f} · 住 {gap} 天"
            print(f"> **{head}{' · ' + carriers if carriers else ''}**")
            for leg, nm in ((o, "去"), (r, "回")):
                print(f"> {nm} {md(leg)} {leg['origin']}→{leg['dest']} · {leg['miles']/1000:g}k")
                print(f"> {leg['dep']}–{leg['arr']} · {leg['flight']}")
            print(f"> 💡 {why_s}")
            print()
    print()
    if a.fresh_k:
        print(f"排序分 = 总里程 + 每程按数据年龄扣分（每天 {a.fresh_k/1000:g}k，最多 {a.fresh_cap:g} 天）；越低越好。")
    print(f"共 {len(trips)} 个符合 {a.min_gap}–{a.max_gap} 天的组合，显示前 {len(picked)} 个（每个日期组合只保留 {a.per_date_pair} 个）。")
    refs = [(i, o["ref"], r["ref"]) for i, (o, r, _) in enumerate(picked, 1) if o.get("ref")]
    if refs:
        print("REFS (for get_flight_details links): " + " ".join(f"#{i}:{a_}/{b}" for i, a_, b in refs[:3]))

if __name__ == "__main__":
    main()
