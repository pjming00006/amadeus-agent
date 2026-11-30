---
name: flight-price-baseline
description: Build or refresh a cash-fare price baseline ("what does this route usually cost") with the google-flights MCP over the widest date range Google Flights sells (about 11 months ahead), summarize it by month with a good / typical / expensive rule of thumb, and save it as a dated snapshot in the owner's my-vault vault. Use when the owner asks for typical or baseline flight prices for a route or for a few trip ideas (e.g. "查一下 SFO/SJC 去 Honolulu 和 Denver 一般多少钱，存个 baseline", "看看这条线什么时候便宜"), asks to refresh or compare against an existing baseline, or asks whether a fare they found is a good deal. Not for picking or booking a specific flight (use search_flights directly) or for award/points prices (award-trip-search).
---

# Flight price baseline: widest range, saved as a dated snapshot

Goal: one note per trip idea that answers "is this price good?" for any month. Fares go stale, so every
snapshot carries its search time and new runs add a new snapshot instead of overwriting the old one.

## 1. Parameters

Take them from the request or the chat. Ask **one** short question only if the route is missing.

- **Origins:** comma-separated IATA codes. A metro means all of its airports (Bay Area = `SFO,SJC`, add `OAK`
  only if the owner says so).
- **Destinations:** one route per destination. Use a short route label (`HNL`, `DEN`) for the TSV and the note.
- **Trip length:** round trip with fixed nights. If the owner doesn't say, use 6 nights for Hawaii, long-haul
  or international trips and 4 nights for domestic city or ski trips, and state the choice in the note.
- **Cabin / passengers / stops:** economy, 1 adult, any stops unless the owner says otherwise. Prices are per person.
- **Date range (default: the widest):** departures from **tomorrow** to **today + 330 days − trip length**.
  Google Flights sells about 11 months ahead and the return has to be on sale too. Use a shorter range only
  if the owner asks for one.

## 2. Search (google-flights MCP, `search_dates`)

Tool names: Claude sees `mcp__google-flights__search_dates`, Codex sees `google-flights/search_dates`. In
Claude, load it with ToolSearch (`select:mcp__google-flights__search_dates`). Call it with `origin`,
`destination`, `start_date`, `end_date`, `is_round_trip: true` and `trip_duration` = nights.

Each date in a range costs Google page fetches. After roughly 500 fetches in one evening, Google started
refusing this host for a while (every call fails with `parse_error` "no ds:1 payload", even for dates that
worked before). So:

- **Chunks of at most 31 dates.** A 93-date range timed out once.
- **Run one call at a time, never in parallel.** Go **near to far**, and **alternate routes per chunk** (HNL
  Dec, DEN Dec, HNL Jan, ...). Then a block leaves every route with the same months covered.
- **Thin chunks are normal.** The calendar prices only some days, so 5–20 dates per month is fine. Don't
  re-run a chunk because it has gaps.
- **When Google blocks you:** if a `parse_error` comes back for a range the nearer chunks covered, test one
  near date. If that fails too, Google is blocking the host: **stop searching**. Save what you have and list the missing months. Tell
  the owner it can be refreshed in a few hours ("补上缺的月份"). If only the far end fails while near dates
  still work, those dates aren't on sale yet: the range ends there.
- One full run for 2 routes is about 22 calls and roughly 650 fetches, which is at the edge of the limit.
  For 3 or more routes, warn the owner first: either it takes two sessions, or each route gets a shorter range.

## 3. Summarize with the script (don't hand-compute)

Write every priced date to a TSV file, all routes in one file, and keep the rows exactly as returned:

```
mkdir -p /tmp/flight-price-baseline
# /tmp/flight-price-baseline/fares.tsv, tab-separated, header required:
# route  depart      return      price
# HNL    2027-02-10  2027-02-16  317
python3 -I ~/.claude/skills/flight-price-baseline/scripts/summarize_fares.py /tmp/flight-price-baseline/fares.tsv \
  --asof "2026-11-29 23:10 PT" --start 2026-12-01 --end 2027-10-19 \
  --label "HNL=Honolulu (HNL), 6-night round trip" --label "DEN=Denver (DEN), 4-night round trip"
```

(Codex: the same script under `~/.codex/skills/flight-price-baseline/scripts/`.) `--asof` is the local time
the searches **started**, in the owner's zone (never UTC). `--start`/`--end` = the departure range you
meant to cover, so months with no data are listed as gaps. The output is Markdown, one section per route:

- monthly bullets (range, typical = median, how many priced dates, the 2 cheapest trips)
- a rule of thumb (20th / 50th / 80th percentile)
- the 3 cheapest trips overall
- a "No data for" line
- a folded raw-data callout with every row, so later snapshots can be compared date by date

## 4. Save to the vault

The vault is `~/workspace/my-vault` (Obsidian; read its `CLAUDE.md` first: notes in English, keep
the frontmatter). One note per trip idea at the vault root, named
`Flight Price Baseline <origin label> to <destinations>.md`, e.g.
`Flight Price Baseline Bay Area to Honolulu and Denver.md`. `git pull` first and check whether the note exists.

**New note:**
```
---
categories:
  - "[[Life]]"
topics:
  - "[[Travel]]"
  - "[[<destination>]]"   (one per destination)
created: <today>
searched: <YYYY-MM-DDTHH:MM local>
tags:
  - notes
---
```
Then, in this order:
1. The title.
2. A staleness callout: `> [!warning] Searched <date time zone>, prices go stale fast`. Say it's a snapshot
   that is stale after about a month, or once departure is within about 2 months.
3. A short intro and the **search setup**: origins, trip length, cabin, passengers, stops, departure range,
   source (Google Flights calendar, some dates only, a gap is not a high price).
4. The script output.
5. `## Observations`: 2–4 bullets you write yourself, e.g. the cheapest season for each route, how much
   summer costs vs the low, holiday spikes, and "award prices not compared yet" if true.
6. `## Revisit log`: one line, `<date time> PT: first baseline (<range>)`.

**Existing note (refresh):**
1. Never rewrite the old snapshot. Update `searched:` and the warning callout's date.
2. Insert the new script output as a new dated snapshot above the old one, under a
   `## Snapshot <date>` heading. Demote the script's route headings to `###`.
3. Add 1–3 bullets on what changed vs the last snapshot (compare the raw rows for the same months).
4. Add a Revisit log line.
5. To fill missing months after a block, search only those months, merge the old raw rows with the new
   ones into one TSV, and re-run the script for the same snapshot.

Add a diary bullet in `Diary/YYYY/YYYY-MM-DD.md` (PT date, `- [HH:MM] ...`, link the note). Then follow
the host's rules for the vault: on this host, commit and push right away.

## 5. Reply (Telegram, owner's language)

Use bold label → value lines, never tables (docs/STYLE.md):
1. Lead with a one-line result: saved to which note (and the commit), plus the search time.
2. Per route, a small card: the cheapest season with its typical price and the cheapest trip, then normal and
   expensive months, then the rule of thumb (good / typical / expensive).
3. One line of caveats: a snapshot, only some dates priced, gaps (or blocked months) named.
4. Offer the next step in one line: a monthly refresh task (only create it if the owner says yes, with
   `agent-tasks create`), or an award comparison with seats.aero.

Use only facts from the tool results. Never invent fares or dates.
