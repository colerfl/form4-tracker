#!/usr/bin/env python3
"""Form 4 insider-buying tracker.

Polls SEC EDGAR's "latest filings" feed for new Form 4s, parses each one, and
sends an ntfy push for open-market purchases (transaction code "P") whose total
value is at least MIN_VALUE, or any purchase by someone on the watchlist.

Standard library only. Configuration comes from environment variables:
  NTFY_TOPIC       ntfy topic to publish to (required to send)
  SEC_USER_AGENT   "AppName email@example.com" (required by SEC)
  MIN_VALUE        dollar threshold, default 250000
  LOOP_MINUTES     keep polling for this many minutes (0 = single poll)
  POLL_SECONDS     seconds between polls in loop mode, default 60
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
SEEN_FILE = STATE_DIR / "seen.json"
HEALTH_FILE = STATE_DIR / "health.json"
ALERT_LOG = STATE_DIR / "alerts.jsonl"
WATCHLIST_FILE = ROOT / "watchlist.json"

ET_TZ = ZoneInfo("America/New_York")
ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}
FEED_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent"
            "&type=4&owner=include&count=100&start={start}&output=atom")
FEED_MAX_PAGES = 15          # 1,500 feed entries per poll at most
OVERLAP = timedelta(minutes=15)  # re-scan this much before the last poll
SEEN_KEEP_DAYS = 3
HISTORY_DAYS = 90            # look-back for "repeat buyer" / cluster context
HISTORY_MAX_FILINGS = 60     # cap on Form 4s fetched for that context
FORM_TYPES = {"4"}           # amendments (4/A) intentionally excluded

MIN_VALUE = float(os.environ.get("MIN_VALUE", "250000"))
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()
# Skip issuers with no exchange ticker (private/non-traded funds you can't buy).
REQUIRE_TICKER = os.environ.get("REQUIRE_TICKER", "1") != "0"
NO_TICKER = {"", "NONE", "N/A", "NA", "-"}

_last_request = 0.0


def log(msg: str) -> None:
    print(f"[{datetime.now(ET_TZ):%Y-%m-%d %H:%M:%S %Z}] {msg}", flush=True)


# --------------------------------------------------------------------------- HTTP
def sec_get(url: str, retries: int = 4) -> bytes:
    """GET from SEC with the required User-Agent, <=8 req/s, and retries."""
    global _last_request
    if not USER_AGENT:
        raise SystemExit("SEC_USER_AGENT is not set (SEC requires 'Name email').")
    for attempt in range(retries):
        wait = 0.125 - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(2 ** attempt)
    raise RuntimeError(f"SEC request failed after {retries} tries: {url} ({err})")


def ntfy_send(title: str, message: str, priority: int = 4, tags=None,
              click: str | None = None, actions=None) -> None:
    if not NTFY_TOPIC:
        log("NTFY_TOPIC not set; would have sent:\n" + title + "\n" + message)
        return
    body = {"topic": NTFY_TOPIC, "title": title, "message": message,
            "priority": priority, "tags": tags or []}
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions
    req = urllib.request.Request(NTFY_SERVER, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
                return
        except Exception as e:  # noqa: BLE001
            log(f"ntfy send failed (attempt {attempt + 1}): {e}")
            time.sleep(2 ** attempt)
    raise RuntimeError("ntfy send failed")


# --------------------------------------------------------------------------- feed
def poll_feed(cutoff: datetime) -> tuple[list[dict], bool]:
    """Return Form 4 entries newer than cutoff, newest first, and whether the
    scan reached the cutoff (False = possible gap: too many filings to page)."""
    found: dict[str, dict] = {}
    reached = False
    for page in range(FEED_MAX_PAGES):
        root = ET.fromstring(sec_get(FEED_URL.format(start=page * 100)))
        entries = root.findall("a:entry", ATOM_NS)
        if not entries:
            reached = True
            break
        oldest = None
        for e in entries:
            updated = datetime.fromisoformat(e.findtext("a:updated", "", ATOM_NS))
            oldest = updated if oldest is None else min(oldest, updated)
            cat = e.find("a:category", ATOM_NS)
            form = cat.get("term") if cat is not None else ""
            if form not in FORM_TYPES or updated < cutoff:
                continue
            m = re.search(r"accession-number=([\d-]+)", e.findtext("a:id", "", ATOM_NS))
            link = e.find("a:link", ATOM_NS)
            if not m or link is None:
                continue
            acc = m.group(1)
            found.setdefault(acc, {"accession": acc, "form": form, "accepted": updated,
                                   "index_url": link.get("href")})
        if oldest is not None and oldest < cutoff:
            reached = True
            break
    return sorted(found.values(), key=lambda x: x["accepted"], reverse=True), reached


# --------------------------------------------------------------------------- parse
def _txt(node, path: str) -> str:
    if node is None:
        return ""
    v = node.findtext(path)
    return v.strip() if v else ""


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", "")) if s else None
    except ValueError:
        return None


def _flag(node, path: str) -> bool:
    return _txt(node, path).lower() in ("1", "true")


def fetch_form4_xml(index_url: str) -> bytes:
    """Given a filing's -index.htm URL, return the ownership XML document."""
    m = re.search(r"/data/(\d+)/(?:\d{18}/)?(\d{10}-\d{2}-\d{6})", index_url)
    if not m:
        raise RuntimeError(f"unrecognised filing URL: {index_url}")
    folder = (f"https://www.sec.gov/Archives/edgar/data/{m.group(1)}/"
              f"{m.group(2).replace('-', '')}")
    listing = json.loads(sec_get(folder + "/index.json"))
    names = [i["name"] for i in listing["directory"]["item"]
             if i["name"].lower().endswith(".xml")]
    for name in names:
        data = sec_get(f"{folder}/{name}")
        if b"<ownershipDocument" in data[:5000]:
            return data
    raise RuntimeError(f"no ownershipDocument XML in {folder}")


def parse_form4(xml_bytes: bytes) -> dict:
    x = ET.fromstring(xml_bytes)
    owners = []
    for o in x.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        roles = []
        if _flag(rel, "isDirector"):
            roles.append("Director")
        if _flag(rel, "isOfficer"):
            roles.append(_txt(rel, "officerTitle") or "Officer")
        if _flag(rel, "isTenPercentOwner"):
            roles.append("10% owner")
        if _flag(rel, "isOther"):
            roles.append(_txt(rel, "otherText") or "Other")
        owners.append({"name": _txt(o, "reportingOwnerId/rptOwnerName"),
                       "cik": _txt(o, "reportingOwnerId/rptOwnerCik").lstrip("0"),
                       "roles": roles})
    purchases = []
    for t in x.findall("nonDerivativeTable/nonDerivativeTransaction"):
        if _txt(t, "transactionCoding/transactionCode") != "P":
            continue
        if _txt(t, "transactionAmounts/transactionAcquiredDisposedCode/value") != "A":
            continue
        shares = _num(_txt(t, "transactionAmounts/transactionShares/value")) or 0.0
        price = _num(_txt(t, "transactionAmounts/transactionPricePerShare/value"))
        purchases.append({
            "date": _txt(t, "transactionDate/value"),
            "security": _txt(t, "securityTitle/value"),
            "shares": shares,
            "price": price,
            "value": shares * price if price else None,
            "owned_after": _num(_txt(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")),
            "nature": _txt(t, "ownershipNature/directOrIndirectOwnership/value"),
        })
    return {
        "doc_type": _txt(x, "documentType"),
        "issuer_name": _txt(x, "issuer/issuerName"),
        "issuer_cik": _txt(x, "issuer/issuerCik").lstrip("0"),
        "ticker": _txt(x, "issuer/issuerTradingSymbol").upper(),
        "owners": owners,
        "purchases": purchases,
        "plan_10b5_1": _flag(x, "aff10b5One"),
        "total_shares": sum(p["shares"] for p in purchases),
        "total_value": sum(p["value"] or 0 for p in purchases),
        "missing_price": any(p["price"] in (None, 0) for p in purchases),
    }


# --------------------------------------------------------------------------- context
def load_watchlist() -> list[dict]:
    if WATCHLIST_FILE.exists():
        return json.loads(WATCHLIST_FILE.read_text()).get("people", [])
    return []


def load_muted() -> list[dict]:
    if WATCHLIST_FILE.exists():
        return json.loads(WATCHLIST_FILE.read_text()).get("muted", [])
    return []


def watch_match(f: dict, watchlist: list[dict]) -> dict | None:
    for w in watchlist:
        ciks = {str(c).lstrip("0") for c in w.get("owner_ciks", [])}
        subs = [s.upper() for s in w.get("name_contains", [])]
        for o in f["owners"]:
            if o["cik"] in ciks or any(s in o["name"].upper() for s in subs):
                return w
    return None


def issuer_buy_history(f: dict, exclude_acc: str, before: datetime) -> dict:
    """Open-market purchases on this issuer in the last HISTORY_DAYS, from real
    EDGAR filings (data.sec.gov submissions + each Form 4's XML)."""
    out = {"same_owner": [], "other_buyers": {}, "checked": 0, "capped": False, "error": None}
    try:
        sub = json.loads(sec_get(
            f"https://data.sec.gov/submissions/CIK{int(f['issuer_cik']):010d}.json"))
        r = sub["filings"]["recent"]
        since = (before - timedelta(days=HISTORY_DAYS)).date().isoformat()
        rows = [(r["filingDate"][i], r["accessionNumber"][i], r["primaryDocument"][i])
                for i in range(len(r["form"]))
                if r["form"][i] == "4" and since <= r["filingDate"][i] <= before.date().isoformat()
                and r["accessionNumber"][i] != exclude_acc]
        if len(rows) > HISTORY_MAX_FILINGS:
            out["capped"] = True
            rows = rows[:HISTORY_MAX_FILINGS]
        my_ciks = {o["cik"] for o in f["owners"]}
        for fdate, acc, doc in rows:
            url = (f"https://www.sec.gov/Archives/edgar/data/{f['issuer_cik']}/"
                   f"{acc.replace('-', '')}/{doc.split('/')[-1]}")
            try:
                g = parse_form4(sec_get(url))
            except Exception:  # noqa: BLE001  (non-XML/odd docs: skip, but count)
                continue
            out["checked"] += 1
            if not g["purchases"]:
                continue
            g_ciks = {o["cik"] for o in g["owners"]}
            entry = {"filed": fdate, "value": g["total_value"],
                     "first_trade": min(p["date"] for p in g["purchases"])}
            if g_ciks & my_ciks:
                out["same_owner"].append(entry)
            else:
                name = g["owners"][0]["name"] if g["owners"] else "?"
                out["other_buyers"].setdefault(name, []).append(entry)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    return out


# --------------------------------------------------------------------------- format
def money(v: float) -> str:
    if v >= 1e9:
        return f"${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"${v / 1e6:.2f}M"
    return f"${v / 1e3:,.0f}K"


def build_alert(f: dict, meta: dict, watch: dict | None, hist: dict | None) -> dict:
    p = f["purchases"]
    who = "; ".join(f"{o['name']} ({', '.join(o['roles']) or 'role n/a'})" for o in f["owners"])
    dates = sorted({x["date"] for x in p})
    date_str = dates[0] if len(dates) == 1 else f"{dates[0]} to {dates[-1]}"
    priced = [x for x in p if x["price"]]
    avg = (sum(x["value"] for x in priced) / sum(x["shares"] for x in priced)) if priced else None
    accepted = meta["accepted"].astimezone(ET_TZ)
    tick = f["ticker"] or "n/a"

    lines = [f"{f['issuer_name']} ({tick})",
             f"Who: {who}",
             f"Bought: {f['total_shares']:,.0f} sh"
             + (f" @ avg ${avg:,.2f}" if avg else "")
             + f" = {money(f['total_value'])}",
             f"Trade date: {date_str}",
             f"Filed: {accepted:%a %b %d %I:%M %p} ET"]
    if f["missing_price"]:
        lines.append("NOTE: some rows have no price; total counts priced rows only.")
    # holdings change, only when unambiguous (one security, one ownership nature)
    if p and len({(x["security"], x["nature"]) for x in p}) == 1 and p[-1]["owned_after"]:
        after = p[-1]["owned_after"]
        before_amt = after - f["total_shares"]
        if before_amt > 0:
            lines.append(f"Holdings: {after:,.0f} sh after (+{f['total_shares'] / before_amt * 100:.1f}%)")
        elif before_amt == 0:
            lines.append(f"Holdings: {after:,.0f} sh after (NEW position)")
    if f["plan_10b5_1"]:
        lines.append("10b5-1 plan: YES (pre-scheduled buy, weaker signal)")
    if hist:
        if hist["error"]:
            lines.append(f"History: unavailable ({hist['error'][:80]})")
        else:
            scope = f"last {HISTORY_DAYS}d" + (f", newest {hist['checked']} filings only" if hist["capped"] else "")
            so = hist["same_owner"]
            if so:
                tot = sum(e["value"] for e in so)
                first = min(e["first_trade"] for e in so)
                lines.append(f"STREAK: {len(so)} earlier buy filing(s) by this insider "
                             f"since {first} ({money(tot)}) [{scope}]")
            else:
                lines.append(f"FIRST open-market buy by this insider [{scope}]")
            if hist["other_buyers"]:
                lines.append(f"CLUSTER: {len(hist['other_buyers'])} other insider(s) also bought "
                             f"[{scope}]: " + ", ".join(list(hist["other_buyers"])[:4]))
    if watch:
        lines.insert(0, f"WATCHLIST: {watch['label']}")

    title = f"{'⭐ ' if watch else ''}INSIDER BUY {money(f['total_value'])} {tick}"
    big = f["total_value"] >= 1_000_000
    return {
        "title": title,
        "message": "\n".join(lines),
        "priority": 5 if (watch or f["total_value"] >= 5_000_000) else (4 if big else 3),
        "tags": ["moneybag"] + (["star"] if watch else []),
        "click": meta["index_url"],
        "actions": [{"action": "view", "label": "Filing", "url": meta["index_url"]}]
                   + ([{"action": "view", "label": "Chart",
                        "url": f"https://finance.yahoo.com/quote/{tick}"}] if f["ticker"] else []),
    }


# --------------------------------------------------------------------------- state
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(path)


def qualifies(f: dict, watch: dict | None) -> bool:
    if f["doc_type"] not in FORM_TYPES or not f["purchases"]:
        return False
    if REQUIRE_TICKER and f["ticker"] in NO_TICKER and watch is None:
        return False
    if watch is None and watch_match(f, load_muted()):
        return False
    return f["total_value"] >= MIN_VALUE or watch is not None


def process(meta: dict, watchlist, send: bool, test_prefix: str = "") -> dict | None:
    f = parse_form4(fetch_form4_xml(meta["index_url"]))
    watch = watch_match(f, watchlist)
    if not qualifies(f, watch):
        return None
    hist = issuer_buy_history(f, meta["accession"], meta["accepted"]) if f["issuer_cik"] else None
    alert = build_alert(f, meta, watch, hist)
    alert["title"] = test_prefix + alert["title"]
    log(f"ALERT {meta['accession']}: {alert['title']}\n{alert['message']}")
    if send:
        ntfy_send(alert["title"], alert["message"], alert["priority"], alert["tags"],
                  alert["click"], alert["actions"])
    return {"accession": meta["accession"], "accepted": meta["accepted"].isoformat(),
            "ticker": f["ticker"], "issuer": f["issuer_name"],
            "owners": [o["name"] for o in f["owners"]], "value": round(f["total_value"], 2),
            "watchlist": watch["label"] if watch else None}


def run_once(state: dict, watchlist, send: bool) -> None:
    now = datetime.now(timezone.utc)
    first_run = not state.get("last_poll")
    cutoff = (datetime.fromisoformat(state["last_poll"]) - OVERLAP) if not first_run \
        else now - timedelta(minutes=30)
    entries, reached = poll_feed(cutoff)
    seen = state.setdefault("seen", {})
    new = [e for e in entries if e["accession"] not in seen]
    log(f"feed: {len(entries)} Form 4s since {cutoff.astimezone(ET_TZ):%H:%M %Z}, {len(new)} new"
        + (" (first run: baseline only, no alerts)" if first_run else ""))
    if not reached:
        log("WARNING: feed paging limit hit before cutoff; some filings may be missed")
        state["gap_warnings"] = state.get("gap_warnings", 0) + 1
    stats = state.setdefault("stats", {})
    today = datetime.now(ET_TZ).date().isoformat()
    if stats.get("date") != today:
        stats.clear()
        stats.update({"date": today, "checked": 0, "alerts": 0, "errors": 0})
    for meta in reversed(new):  # oldest first
        if first_run:
            seen[meta["accession"]] = now.isoformat()
            continue
        try:
            rec = process(meta, watchlist, send)
            stats["checked"] += 1
            if rec:
                stats["alerts"] += 1
                with ALERT_LOG.open("a") as fh:
                    fh.write(json.dumps(rec) + "\n")
            seen[meta["accession"]] = now.isoformat()
        except Exception as e:  # noqa: BLE001 - leave unseen so next run retries
            stats["errors"] += 1
            log(f"error on {meta['accession']}: {e}")
            fails = state.setdefault("fail_counts", {})
            fails[meta["accession"]] = fails.get(meta["accession"], 0) + 1
            if fails[meta["accession"]] >= 5:  # give up, but say so
                seen[meta["accession"]] = now.isoformat()
                if send:
                    ntfy_send("Form4 tracker: could not parse a filing",
                              f"Skipped {meta['accession']} after 5 tries: {e}\n{meta['index_url']}",
                              priority=2, tags=["warning"], click=meta["index_url"])
    state["last_poll"] = now.isoformat()
    keep_after = (now - timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v >= keep_after}
    state["fail_counts"] = {k: v for k, v in state.get("fail_counts", {}).items() if k not in state["seen"]}

    # once-a-day "still alive" summary after 8 PM ET
    local = datetime.now(ET_TZ)
    if send and local.hour >= 20 and state.get("heartbeat_date") != today:
        ntfy_send("Form4 tracker: daily check-in",
                  f"{today}: checked {stats['checked']} new Form 4s, sent {stats['alerts']} alerts, "
                  f"{stats['errors']} errors (retried).", priority=1, tags=["white_check_mark"])
        state["heartbeat_date"] = today


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-send", action="store_true", help="print alerts, don't push")
    ap.add_argument("--test-filing", help="process one past filing: URL of its -index.htm page")
    ap.add_argument("--test-prefix", default="[TEST] ")
    args = ap.parse_args()
    send = not args.no_send
    watchlist = load_watchlist()

    if args.test_filing:
        acc = re.search(r"(\d{10}-\d{2}-\d{6})", args.test_filing).group(1)
        page = sec_get(args.test_filing).decode("utf-8", "replace")
        m = re.search(r"Accepted</div>\s*<div class=\"info\">([\d-]+ [\d:]+)", page)
        accepted = (datetime.fromisoformat(m.group(1)).replace(tzinfo=ET_TZ)
                    if m else datetime.now(timezone.utc))
        meta = {"accession": acc, "index_url": args.test_filing, "accepted": accepted}
        rec = process(meta, watchlist, send, args.test_prefix)
        if not rec:
            log("filing does not qualify (no open-market buy at/above threshold, no ticker, or muted filer)")
        return

    loop_minutes = float(os.environ.get("LOOP_MINUTES", "0") or 0)
    poll_seconds = float(os.environ.get("POLL_SECONDS", "60") or 60)
    deadline = time.monotonic() + loop_minutes * 60
    health = load_json(HEALTH_FILE, {})
    while True:
        state = load_json(SEEN_FILE, {})
        try:
            run_once(state, watchlist, send)
            save_json(SEEN_FILE, state)
            health["consecutive_failures"] = 0
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            health["consecutive_failures"] = health.get("consecutive_failures", 0) + 1
            last = health.get("last_failure_alert", "")
            stale = not last or datetime.fromisoformat(last) < datetime.now(timezone.utc) - timedelta(hours=6)
            if send and health["consecutive_failures"] >= 3 and stale:
                try:
                    ntfy_send("Form4 tracker: having trouble",
                              f"{health['consecutive_failures']} failed polls in a row. Latest: {e}",
                              priority=3, tags=["warning"])
                    health["last_failure_alert"] = datetime.now(timezone.utc).isoformat()
                except Exception:  # noqa: BLE001
                    pass
        save_json(HEALTH_FILE, health)
        if time.monotonic() + poll_seconds >= deadline:
            break
        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
