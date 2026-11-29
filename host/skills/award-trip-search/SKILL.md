---
name: award-trip-search
description: Find and rank round-trip award (points/miles) itineraries with the seats-aero MCP and present the top results as structured per-trip cards (one blockquote card per trip: total miles + stay + airline, outbound and return legs with date, route, miles, times and flight number, and a "why" line; a compact table is available for wide screens). Use whenever the owner asks for award/里程票 round trips between places with a date window and a trip-length range (e.g. "SFO/SJC 到 HNL 阿拉斯加里程票，隔 5–9 天", "cheapest business award round trip"), or asks to re-rank/re-filter such results.
---

# Award round-trip search → ranked trip cards

Goal: give the owner a ranked **top-N list (default 10)** of complete round trips. #1 is the lowest
total miles that still fits the trip-length rule. Every trip shows its 去 leg and its 回 leg.

## 1. Pin down the parameters

Pull these from the request (or from earlier in the chat). Ask **one** short question only if
something essential is missing (usually the route or the trip-length range):

| Param | Example | Default if not said |
|---|---|---|
| origins | SFO, SJC (a metro means all its airports) | — (ask) |
| destinations | HNL | — (ask) |
| date window | next 60 days | today → today+60 (the non-Pro limit) |
| trip length | 5–9 days, inclusive | — (ask). Gap = return departure date − outbound departure date, in calendar days |
| program(s) | alaska | all programs (don't pass `programs`) |
| cabin | economy / business / first | economy. If the owner asks for "business", also run `first`: for some programs (e.g. Alaska domestic first) the front cabin is filed as business |
| seats | 2 | 1 → `min_seats` |
| nonstop | — | `max_stops` 0. Use 1 only if nonstop gives little or the owner allows it |
| top N | 10 | 10 |

Once the owner has stated a constraint (like "5–9 days only"), keep it for the rest of the chat and
**never** show trips outside it.

## 2. Search (seats-aero MCP)

Tool names: Claude sees `mcp__seats-aero__<tool>`, Codex sees `seats-aero/<tool>`. In Claude, load them with ToolSearch (`select:mcp__seats-aero__get_flights,mcp__seats-aero__get_flight_details,mcp__seats-aero__get_capabilities`).
Call `get_capabilities` once per chat to learn the limits (non-Pro: departures ≤ 60 days out, no live search).

Run **two** `get_flights` calls in parallel, one per direction (out: origins→dest, ret: dest→origins),
with the same window, cabin, program, `min_seats`, `max_results: 50`, `sort: "mileage_cost"`.

- Paging: results are sorted by price, so a page only matters while it is still cheap. If
  `has_more`, fetch the next page only when the last price on this page is < the cheapest price in
  this direction + 30k.
- Sorting by price can still miss a cheap return in the exact gap window. If the cheap outbound dates
  have no return within the gap, run one more narrow return search for those dates
  (start = out date + min gap, end = out date + max gap) **without** `max_points`.
- One-way pricing is assumed (true for Alaska, United, AA, Delta, Aeroplan, etc.). Pair one-ways freely.
- Never run a Pro live search unless the owner asks for one.

## 3. Rank with the script (don't pair by hand)

Write the candidates to a TSV file (only the fields below; ~20–60 rows per direction, the cheapest
plus anything needed to fill the gap window), then run the ranker:

```
mkdir -p /tmp/award-trip-search
# write /tmp/award-trip-search/cands.tsv (tab-separated, header row required)
python3 -I ~/.claude/skills/award-trip-search/scripts/rank_trips.py /tmp/award-trip-search/cands.tsv \
  --min-gap 5 --max-gap 9 --top 10 --seats 1
```

TSV columns (header exactly):
`dir date dep arr flight carrier origin dest cabin miles taxes seats age_min ref`
- `dir` = `out` or `ret`; `date` = local departure date `YYYY-MM-DD`; `dep`/`arr` = `HH:MM`
  (add `+1` to `arr` when `arrives_at` is the next day); `carrier` = airline name (from the
  `operating_carriers` map, e.g. Alaska); `miles` = `miles_price`; `taxes` = USD number;
  `seats` = `remaining_seats`; `age_min` = `minutes_old`; `ref` = `flight_ref`.

The script filters by the gap (inclusive) and ranks by a score = total miles + a freshness penalty
per leg (`--fresh-k` miles per day of `age_min`, default 1500, capped at `--fresh-cap` 3 days), so
newer cache data (more likely still bookable) wins over slightly cheaper stale data; ties go to
taxes → no red-eye → more seats. The owner asked for freshness to count, so keep it on (only
`--fresh-k 0` if they ask for pure price). It
keeps one trip per (outbound date, return date) pair so the list isn't ten copies of one date, and prints the result plus a `REFS` line. Output format: `--format telegram` (default) prints one card per
trip as a Markdown blockquote (`> ` lines, shown by Telegram as a shaded block): a bold header (medal/#N,
total miles + taxes, days of stay, airline), two lines per leg (`去 MM/DD ORG→DST · miles`, then
`dep–arr · flight`; split on purpose so nothing wraps on a phone) and a 💡 why line; a blank line between
cards. The
Telegram bridge renders Markdown, but a pipe table becomes a monospace block that wraps on a phone
(~38 chars) and breaks its columns, so don't use tables in Telegram. `--format markdown` (compact table +
why bullets) is only for wide Markdown UIs (Claude app/desktop/IDE) or when the owner asks for a table. `NO_RESULTS: ...` means nothing fits: say so and offer
the nearest alternative (widen gap, other cabin, other airports, 1 stop).

## 4. Reply format

1. One line on what was searched: route, program, cabin, window, gap rule, data source (seats.aero cache).
2. **The script's output, unchanged in structure** (the cards; or the table + bullets in markdown
   mode). Don't wrap it in a code block. Bold, headings and links are fine in the rest of the reply.
   You may shorten or improve the 💡 why text (e.g. "跨年", "红眼航班回程", "最新鲜的数据"),
   but keep its facts: price vs. the best, days of stay, low seats, and stale data (> 1 day old).
3. Up to 3 bullets of takeaways (e.g. best value, where the price jumps, holiday blackout).
4. Links: call `get_flight_details` for the legs of #1 (and #2 if useful) and give the
   `https://seats.aero/i/...` URLs, plus both `search_url`s.
5. Caveats in one line: cached data can be gone; confirm on the airline site before transferring
   points; non-Pro covers departures within 60 days only.

Reply in the owner's language (Chinese by default here). Use only the facts from the tool results;
never invent flights, times or prices.
