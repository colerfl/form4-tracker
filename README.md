# Form 4 Insider-Buying Tracker

Watches SEC EDGAR for new Form 4 filings where an insider made an **open-market
purchase** (code `P`) worth **$250,000+**, plus **any** buy by someone on
`watchlist.json` (Gates/Cascade, Buffett/Berkshire, Icahn, Musk, Ackman, ...),
and pushes each one to your phone through **ntfy**.

Every alert is built from the real SEC filing. It includes:
- who bought (and their role), shares, average price, total $, trade date, filed time (ET)
- how much the purchase grew their holdings
- **STREAK**: earlier buys of the same stock by the same insider (last 90 days), or **FIRST** if there were none
- **CLUSTER**: other insiders who bought the same stock (last 90 days)
- whether it was a pre-scheduled 10b5-1 plan buy (a weaker signal)
- buttons to open the filing and a chart

## One-time setup (click by click)

### 1. Phone
Install the **ntfy** app (App Store / Google Play) → tap **+** → topic name =
your topic → **Subscribe**. On iPhone, allow notifications when it asks.

### 2. Make the repository *public*
GitHub gives **public** repos free Actions minutes. A **private** repo only gets
2,000 free minutes a month, and checking every 5 minutes uses about 8,900 a month,
so on a private repo the tracker would stop partway through each month.
Nothing secret lives in the code. Your ntfy topic and email go in **Secrets**,
which stay hidden even on a public repo.

### 3. Add the two secrets
Repo page → **Settings** (top tab) → left sidebar **Secrets and variables** →
**Actions** → green **New repository secret**:

| Name | Value |
|---|---|
| `NTFY_TOPIC` | your ntfy topic |
| `SEC_USER_AGENT` | `Form4Tracker your@email` |

### 4. Allow the workflow to save its memory
**Settings** → **Actions** → **General** → scroll to **Workflow permissions** →
choose **Read and write permissions** → **Save**.

### 5. Turn it on / test it
**Actions** tab (top) → if asked, click **I understand my workflows, go ahead and
enable them** → click **form4-tracker** on the left → **Run workflow** → **Run workflow**.
The first run only records a starting point (no alerts). After that it runs
every ~5 minutes by itself.

### Optional settings (Settings → Secrets and variables → Actions → **Variables** tab)
- `MIN_VALUE`: dollar threshold (default `250000`)
- `LOOP_MINUTES`: e.g. `4` makes each run keep checking every 60 s for 4 minutes
  (closer to real-time, but uses ~5x more runner time; see the notes below)

## Honest limitations
- **Form 4 deadline is 2 business days after the trade.** Nobody can see a buy on
  EDGAR before it's filed. Example: Gates/Cascade's Aug 10, 2026 RSG buys were filed Aug 12.
- **GitHub's 5-minute schedule isn't exact.** Runs often start late and are
  sometimes skipped when GitHub is busy. Expect typical alert delays of about
  5–15 minutes after filing, sometimes more. For truly continuous checking, run
  `LOOP_MINUTES=0 python3 tracker.py` in a loop on an always-on computer or a
  small VPS.
- GitHub may **disable scheduled workflows after 60 days with no repo activity**.
  The tracker commits its state often, which should count as activity, but I
  haven't verified this. If GitHub emails you about it, open the Actions tab and
  re-enable it.
- **Nancy Pelosi / Congress trades are not on Form 4.** They're STOCK Act reports
  filed up to 45 days after the trade, outside EDGAR. Paul Pelosi is on the
  watchlist only for filings where he is a company insider.
- Excluded: companies with no stock ticker (private/non-traded funds), 4/A amendments, option exercises, awards, gifts, derivative purchases.
- If a filing has no price for some rows, the alert says so and the total counts
  priced rows only.

## Run locally / test
```
SEC_USER_AGENT="Form4Tracker you@example.com" python3 tracker.py --no-send \
  --test-filing https://www.sec.gov/Archives/edgar/data/1060391/000110465926107592/0001104659-26-107592-index.htm
```
