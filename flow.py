"""
Whale options flow for swing trades, from Schwab end-of-day option chains.

Two passes a day:
  scan     after the close: every contract 30+ days out whose day volume is
           >= 3x its open interest and whose premium (volume x price x 100) is
           >= $2M becomes a candidate.
  confirm  next morning, once OCC open interest has updated: a candidate whose
           OI rose by at least half its volume was opened and held overnight,
           not day-traded or closed out. Only those are reported.

Schwab chains carry volume and OI but not trade-by-trade side, so "bought at
the ask" can't be known; the last trade's spot in the bid/ask is a weak hint.
Thresholds come from env vars so they can be tuned without a code change.
"""

import concurrent.futures as cf
import os
from datetime import date, datetime, timedelta

MIN_DTE = int(os.environ.get("FLOW_MIN_DTE", "30"))
MAX_DTE = int(os.environ.get("FLOW_MAX_DTE", "800"))
MIN_PREMIUM = float(os.environ.get("FLOW_MIN_PREMIUM", "2e6"))
MIN_VOLUME = int(os.environ.get("FLOW_MIN_VOLUME", "500"))
VOL_OI_RATIO = float(os.environ.get("FLOW_VOL_OI_RATIO", "3"))
# Deep in-the-money contracts trade in size for dividend capture, financing and
# deep-ITM spreads; their premium is mostly intrinsic value, not a bet.
MAX_ITM_PCT = float(os.environ.get("FLOW_MAX_ITM_PCT", "10"))
CONFIRM_SHARE = float(os.environ.get("FLOW_CONFIRM_SHARE", "0.5"))
WATCHLIST = [t.strip().upper() for t in os.environ.get(
    "FLOW_WATCHLIST", "SNDK,IONQ,BFLY,ONDS,TSLA,SPCX,PRME,PLTR,MSTR,COIN,HOOD,SMCI,ARM,RKLB,SOFI").split(",") if t.strip()]
WORKERS = 6


def universe():
    """S&P 500 plus the watchlist. Wikipedia failing just shrinks it to the watchlist."""
    try:
        import screener
        base = screener.fetch_sp1500_universe(("S&P 500",))
    except Exception as ex:
        print(f"S&P 500 list failed ({ex}); watchlist only")
        base = []
    return sorted(set(base) | set(WATCHLIST))


def _side_hint(c):
    bid, ask, last = c.get("bid") or 0, c.get("ask") or 0, c.get("last") or 0
    if not (last and ask > bid > 0):
        return ""
    pos = (last - bid) / (ask - bid)
    return "ask" if pos >= 0.75 else "bid" if pos <= 0.25 else "mid"


def _contracts(chain):
    for key, kind in (("callExpDateMap", "C"), ("putExpDateMap", "P")):
        for strikes in (chain.get(key) or {}).values():
            for lst in strikes.values():
                for c in lst:
                    yield kind, c


def scan_ticker(client, ticker, today):
    """Candidates for one underlying, plus its total option volume (0 = market was shut)."""
    ch = client.chain(ticker, (today + timedelta(days=MIN_DTE)).isoformat(),
                      (today + timedelta(days=MAX_DTE)).isoformat())
    if ch.get("status") != "SUCCESS":
        return [], 0
    spot = ch.get("underlyingPrice") or (ch.get("underlying") or {}).get("last") or 0
    busy, total = [], 0
    for kind, c in _contracts(ch):
        vol, oi = int(c.get("totalVolume") or 0), int(c.get("openInterest") or 0)
        total += vol
        if vol < MIN_VOLUME or c.get("nonStandard"):   # adjusted contracts after splits/mergers
            continue
        price = c.get("last") or c.get("mark") or 0
        busy.append((kind, c, vol, oi, price))
    rows = []
    for kind, c, vol, oi, price in busy:
        prem = vol * price * 100
        if prem < MIN_PREMIUM or vol < VOL_OI_RATIO * max(oi, 1):
            continue
        strike, exp = float(c["strikePrice"]), str(c.get("expirationDate", ""))[:10]
        # Another strike/type at the same expiry with about the same volume is
        # likely the other leg of a spread, collar or risk reversal.
        legs = [f"{k}{float(o['strikePrice']):g}" for k, o, v, _, _ in busy
                if o is not c and str(o.get("expirationDate", ""))[:10] == exp and 0.8 * vol <= v <= 1.25 * vol]
        otm = None
        if spot:
            otm = (strike / spot - 1) * 100 if kind == "C" else (1 - strike / spot) * 100
            if otm < -MAX_ITM_PCT:
                continue
        rows.append({
            "ticker": ticker, "symbol": c["symbol"], "type": kind, "strike": strike, "expiry": exp,
            "dte": c.get("daysToExpiration"), "volume": vol, "oi": oi, "price": price,
            "premium": round(prem), "spot": spot, "otm_pct": None if otm is None else round(otm, 1),
            "iv": c.get("volatility"), "delta": c.get("delta"), "side": _side_hint(c),
            "legs": legs[:3],
        })
    return rows, total


def scan(client, tickers, today):
    rows, total, errors = [], 0, []
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(scan_ticker, client, t, today): t for t in tickers}
        for f in cf.as_completed(futs):
            try:
                r, v = f.result()
                rows += r
                total += v
            except Exception as e:
                if type(e).__name__ == "AuthExpired":
                    raise
                errors.append(futs[f])
    rows.sort(key=lambda r: -r["premium"])
    return rows, total, errors


def confirm(client, rows):
    """Re-read open interest. Returns (confirmed, dropped), or None when OI has not
    updated yet (no contract's OI moved at all: too early, or a market holiday)."""
    q = client.quotes([r["symbol"] for r in rows])
    moved, out, dropped = False, [], []
    for r in rows:
        new_oi = ((q.get(r["symbol"]) or {}).get("quote") or {}).get("openInterest")
        if new_oi is None:
            dropped.append(r)
            continue
        new_oi = int(new_oi)
        moved |= new_oi != r["oi"]
        r = {**r, "oi_after": new_oi, "oi_added": new_oi - r["oi"]}
        (out if r["oi_added"] >= CONFIRM_SHARE * r["volume"] else dropped).append(r)
    return (out, dropped) if moved else None


def tag_repeats(confirmed, history, as_of):
    """How many earlier days in the history saw a confirmed position on the same
    ticker and side; repeated buying over days is the stronger signal."""
    for r in confirmed:
        days = {h["date"] for h in history
                if h["ticker"] == r["ticker"] and h["type"] == r["type"] and h["date"] != as_of}
        r["repeat_days"] = len(days)
    return confirmed


def contract_label(r):
    d = datetime.strptime(r["expiry"], "%Y-%m-%d")
    return f"{d:%b} {d.day} '{d:%y} ${r['strike']:g} {'call' if r['type'] == 'C' else 'put'}"


def money(n):
    return f"${n / 1e6:.1f}M" if n >= 1e6 else f"${n / 1e3:.0f}K"
