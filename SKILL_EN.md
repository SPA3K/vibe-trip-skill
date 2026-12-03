# vibe-trip-skill — English quick reference

> Full documentation (Chinese): [SKILL.md](SKILL.md). This file is the condensed English edition for English-speaking agents and users.
> Docs: [README_EN.md](README_EN.md) · [中文 README](README.md)

## What this skill does

One-stop travel skill driven by travel personality, needs, and budget together. It covers the whole chain: discover preferences → pick a destination behind a two-layer safety gate → structure the trip → verify hotels → compare prices across platforms → keep watching prices until departure.

Use it when the user wants to plan a trip, compare flight/hotel prices, or watch prices over time. Do not use it for used-goods monitoring (use `xianyu-monitoring`) or generic scraping advice (use `web-price-monitoring`).

## The ten-step flow

1. **Personality and preference discovery.** Travel pace, planner vs. spontaneous, photo/food/experience focus, risk tolerance. Do not ask for a destination first.
2. **Needs collection.** Dates, party size, total budget, priorities, explicit dislike list. Record budget, dates, and party size as separate hard facts.
3. **Destination selection.** Score 2-3 options against the total budget (other countries always stay in the candidate set). Apply the safety gate in order: CDC disease layer can veto outright; political layer checked at booking time and re-checked 15 days before departure. Never substitute embassy advisories with "I heard".
4. **Structure and budget.** Allocate the hotel budget by function (city self-check stays cheap; island splurge lands on the stay itself). Keep a nine-line budget table and recalibrate it on every itinerary change. `scripts/trip_budget.py` computes the live version in one command.
5. **Hotel four-axis verification.** Official info × guest reviews × map location × like-for-like price comparison, plus the identity hard rules: ownership group ≠ brand, same hotel name in two cities is not the same hotel.
6. **Daily itinerary.** Transport first (cluster by geography, longest leg first), resort days stay unpacked.
7. **Price lookup.** See the toolbox below.
8. **Continuous price watch.** Deploy `vibe_trip_monitor.py` through cron; silent contract applies.
9. **Pre-departure double re-check** at 15 days out: political/flight/hotel/health, four items each. One item failing pauses the plan.
10. **Delivery and retro.** Itinerary, budget, hotel cards; ask the user for post-trip feedback.

## Toolbox (`scripts/`, all standalone CLI)

| Script | What it does | Python |
|---|---|---|
| `ctrip_lowest_price.py` | Ctrip fare calendar: 366 days of daily lows per city pair. Login-free and key-free as of 2026-11 (third-party endpoint), stdlib only. Pass **city codes, not airport codes** (Beijing = BJS; PEK returns all zeros) | any |
| `ctrip_flight_list.py` | Ctrip list page: flight numbers, times, through-itinerary segments; degrades gracefully when the login wall appears | playwright |
| `hotel_price_check.py` | Booking/Agoda hotel prices: by name (`--ss`, auto-resolves the property URL) or by property `--url`; `--room-must` filters room types; `--currency` for display | playwright |
| `trip_budget.py` | Trip budget estimate: live flight + hotel prices plus your daily estimates → total range and per-person | playwright |
| `vibe_trip_monitor.py` | Multi-leg + multi-hotel watchdog: record-low state machine, per-order totals, same-aircraft pairing, rebook alerts. Empty stdout means nothing changed | playwright |
| `vibe_trip_entry.py` | Cron entry for environments where the scheduler has no bash (bridges to a Python that has playwright) | stdlib |

## Key facts (verified 2026-11)

- Ctrip fare calendar API returns daily lows for any city pair in one call, no key, no login. CNY only.
- Ctrip list pages for international routes can flip behind a login wall; the monitor detects `needUserLogin` and falls back to the calendar API so price tracking never stops.
- Booking's **search results page lies to automation** (reports "no availability" even for hotels that have rooms). Read the property page room table (`#hprt-table`) instead; `--ss` resolves the URL from search and then reads the property page.
- Browser scripts attach to local Chrome over CDP (default `http://127.0.0.1:9333`), reusing one QR-code login across runs.

## Watch deployment (silent contract)

```bash
# POSIX cron: twice a day
30 9,21 * * * cd /path/to/vibe-trip-skill && python3 scripts/vibe_trip_monitor.py
```

State lives in `vibe_trip_state.json` (record lows, alerted keys). Copy `scripts/config.example.json` → `vibe_trip_config.json` locally; real itinerary parameters never enter the repo. The example config documents every field: legs, orders (per-person totals vs. grand total), pairing (shared-flight recommendation + same-aircraft match), reference price, hotels (`alert_below` = rebook threshold), and budget.

## Briefing format (five rules)

The monitor's stdout *is* the briefing the user reads — format is part of the product:

1. Header alerts never repeat what the body already shows (demote to `--verbose` notes); keep only events the body does not cover: big alarm / record low / on-sale / parse error.
2. Lists show only strictly-qualifying items — print "no qualifying items this round" rather than entries marked ⚠/✗.
3. The flight block has three nevers: no daily minimum (may be a red-eye), no already-booked leg (drop it from monitoring), not just the target flight — list flights near the target time that meet the arrival hard constraint, tagging baggage allowance and departure airport per flight (twin-airport cities can halve the fare).
4. When an alert is suppressed, body prices must同步 be cleared (sold out → show "—"), or the body shows stale numbers.
5. Every change gets an end-to-end rerun (a no_agent round takes 15–25 min); "it should work" is not acceptance.

**Trend forecast (model-free)**: append each reading to `*_history.jsonl` (separate from state) → least-squares slope over a window → 7-day linear extrapolation **clipped to the observed range** → sample gate (fewer than 3 points and under 1 day of span prints nothing). Verdicts: daily slope ≥±1.5% of the mean → rising-book now / falling-wait; price at window low → at window low; otherwise flat. Reset a key's baseline once when its measurement rule changes, or the first reading under the new rule fires a fake "record low".

## Domestic China OTA status (verified 2026-12, China network)

| Platform | Logged-out price check | Finding |
|---|---|---|
| Ctrip flights list | ❌ login wall | Desktop `batchSearch` always returns `needUserLogin:true` (all date ranges, domestic + international) → reuse a logged-in profile; only the calendar floor-price API stays logged-out |
| Ctrip calendar API | ✅ | 366 days of daily lows per call; **city codes ≠ airport codes**; `price=0` means no flight *or* no data (indistinguishable) |
| Ctrip QR login | ⚠️ gotchas | `passport.ctrip.com/member/account/login.html` renders only the footer → use the header "Login" popup on `ctrip.com` (component in an iframe); QR screenshot must be `page.screenshot()` bytes written by hand |
| Qunar | ❌ web shut down | Old URLs 301; root path returns 2 bytes `ok`; no public API; **App only** — user screenshots from the App can be logged in as a reference source |
| Meituan hotels | ❌ WAF 403 | openresty 403 even in a real browser (mobile UA too); third-party tools say "403 → open a headed browser for the user to scan", and login does not guarantee it works |
| Fliggy | ⚠️ half-open | `www.fliggy.com/jiudian/` hotel search works logged-out (`hotel_list3.htm?city=<id>&checkIn=&checkOut=`); clicking through to detail redirects to `login.taobao.com` — price is behind Taobao login |
| Trip.com (Ctrip intl) | ✅ | Property page `?checkin=&checkout=&display_currency=CNY` gives tax-in totals and rooms left; flights via `showfarefirst?ddate=`; list-page `?keyword=` hotel search always returns 0 |
| Booking / Agoda | ✅ (after consent wall) | See Gotchas: PIPL five-step bypass, Agoda locale redirect, search page lies about availability to automation |

**Selection**: international hotel prices → Booking / Agoda / Trip.com logged-out; domestic comparison → Ctrip calendar API + logged-in list pages; Qunar / Meituan → user screenshots or one QR scan stored in a profile (skill `qr-login-state`), don't count on logged-out access.

## Gotchas that matter

- Script output is Chinese; common setup errors print bilingually.
- The monitor must live next to `vibe_trip_config.json` / `vibe_trip_state.json` (same directory).
- Safety gate order (disease before political) and the 15-day political re-check are mandatory in this skill; do not skip them because "news seems quiet".
- Numbers: budgets from real quotes or labeled estimates; all converted into the user's budget currency.

## Acknowledgment

The sentinel-cron / state-cursor / silent-contract design borrows from the Xianyu price-watch skill built on [ai-goofish-monitor](https://github.com/Usagi-org/ai-goofish-monitor).

## License

MIT.
