# Form 4 insider-buying tracker: rules for every Claude session

## Non-negotiable rules (from the owner)
1. **Never lie or make anything up.** Use only verified, real data pulled from
   SEC EDGAR (or another primary source). If something wasn't checked, say so.
2. **Say plainly** when you're unsure, when something won't work, or when the data
   has gaps or delays. Don't play down limitations.
3. **Test against real past Form 4 filings** and send the owner a sample alert
   (title prefixed `[TEST]`) before switching on any change that affects alerts.
4. The owner is new to GitHub: give click-by-click instructions for anything they
   have to do in the GitHub website or app.
5. Times shown to the owner are **US Eastern**.

## What the tracker does
- `tracker.py` polls EDGAR's "latest filings" Atom feed for form type exactly `4`
  (the feed's `type=4` filter is a prefix match and also returns 424B2 etc.).
- Parses each Form 4 XML. An alert fires when the filing's **open-market purchases**
  (non-derivative, transaction code `P`, acquired `A`) total **>= MIN_VALUE**
  (default $250,000, summed across all P rows in that one filing), or when any
  reporting owner is in `watchlist.json` (any size, urgent priority).
- Each alert adds context from real filings: this insider's earlier buys of the
  same stock (STREAK / FIRST) and other insiders buying it (CLUSTER) over 90 days.
- Filers in watchlist.json "muted" (e.g. Saba Capital) never alert unless also watchlisted.
- Excluded on purpose: issuers with no ticker (non-traded funds; REQUIRE_TICKER=0 to include), 4/A amendments, Form 5, derivative-table rows, and
  non-P codes (grants A, option exercises M, gifts G, etc.).
- State (`state/seen.json`) is committed back to the repo by the workflow so
  filings are not alerted twice. The first run with no state only records a
  baseline and sends nothing.

## Secrets / config (never commit these; the repo may be public)
- GitHub Actions secrets: `NTFY_TOPIC`, `SEC_USER_AGENT` ("Name email").
- Optional repo variables: `MIN_VALUE`, `LOOP_MINUTES`.

## Known limitations (tell the owner, don't hide them)
- Insiders have **2 business days** to file a Form 4, so every alert is at least
  that far behind the actual trade.
- GitHub Actions cron (every 5 min) often runs late or skips runs under load.
- **Congress trades (e.g. Nancy Pelosi) are NOT Form 4s.** They're STOCK Act
  reports filed up to 45 days late with the House/Senate, not EDGAR.
- SEC fair-access limit: <= 10 requests/second with a real User-Agent.

## Testing
```
SEC_USER_AGENT="Name email" python3 tracker.py --no-send --test-filing <EDGAR -index.htm URL>
```
Real reference filing (Cascade/Gates buying RSG, $129.31M, filed 2026-09-14):
https://www.sec.gov/Archives/edgar/data/1060391/000110465926107592/0001104659-26-107592-index.htm

## Owner's decisions (2026-12-04)
- Threshold $250K per filing. Urgent alerts ring 24/7 (no quiet hours).
- Keep 10% owners/funds; mute noisy repeat small buyers case by case (`muted` list).
- Watchlist includes activists (Peltz/Trian, Starboard, Elliott, ValueAct, Jana).
  Every CIK must be verified on data.sec.gov before it is added.

## Owner's other builds (overview, 2026-12-07)
The owner runs three separate alert builds. Each has its own ntfy topic. **Don't change
one build while working on another.**
| Build | Where it lives | Schedule |
|---|---|---|
| RMT (Reverse Morris Trust) monitor | Claude scheduled task "RMT filing monitor (weekdays 7:15 AM ET)"; backup copy of its prompt + script in repo `colerfl/rmt-monitor` | Weekdays 7:15 AM ET |
| Form 4 insider-buying tracker | GitHub repo `colerfl/form4-tracker` (GitHub Actions) | ~hourly (cron every 5 min) |
| Tender offer tracker | GitHub repo `colerfl/tender-tracker` (GitHub Actions) | ~hourly (cron every 10 min) |

**ntfy topic names act like passwords: never write them into any repo file**
(these repos are public). They live only in GitHub Actions secrets and the scheduled task.
