"""
Lambda entrypoint for the whale-flow scan (flow.py, data from schwab.py).

Same image and role as the screener; tf/flow.tf points image_config here and
runs it twice each weekday:
  {"mode": "scan"}     after the close: find candidates, save them as pending
  {"mode": "confirm"}  next morning: keep the ones whose open interest rose,
                       email them to the GEX alert subscribers

State (pending candidates, 30 days of confirmed positions, alert dates) lives in
stock-screener/flow.json. It also emails when the weekly Schwab login is about
to lapse or has lapsed.

Manual runs:
  {"mode": "scan", "tickers": ["SNDK"], "dry_run": true}   scan, return rows, save/send nothing
  {"mode": "confirm", "dry_run": true}                     check pending without saving
  {"sample_alert": true}                                   email the last confirmed batch again
"""

import json
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import boto3

import flow
from gex_handler import Email, send

RESULTS_BUCKET = os.environ.get("RESULTS_BUCKET", "patrick-cloud.com")
FLOW_KEY = os.environ.get("FLOW_KEY", "stock-screener/flow.json")
ET = ZoneInfo("America/New_York")
ACCENT, WARN = "#7c3aed", "#dc2626"
HISTORY_DAYS = 30
LOGIN_HINT = "Run python3 schwab_login.py in the patrick-cloud-stock-screener repo (about 30 seconds)."


def load_state(s3):
    try:
        return json.loads(s3.get_object(Bucket=RESULTS_BUCKET, Key=FLOW_KEY)["Body"].read())
    except Exception:
        return {"pending": None, "history": [], "alerts": {}}


def save_state(s3, st):
    st["updated"] = datetime.now(ET).isoformat(timespec="seconds")
    s3.put_object(Bucket=RESULTS_BUCKET, Key=FLOW_KEY, Body=json.dumps(st, default=str),
                  ContentType="application/json", CacheControl="max-age=300")


def once_a_day(st, key, today):
    if st.setdefault("alerts", {}).get(key) == today.isoformat():
        return False
    st["alerts"][key] = today.isoformat()
    return True


def auth_email(title, lead):
    m = Email("Schwab login", title, WARN)
    m.lead(lead)
    m.para(LOGIN_HINT)
    return m


def flow_email(rows, dropped, as_of):
    calls = sum(r["type"] == "C" for r in rows)
    n = len(rows)
    m = Email("Whale flow", f"{n} big options position{'s' if n != 1 else ''} opened {as_of}", ACCENT)
    m.lead(f"These contracts traded at least {flow.VOL_OI_RATIO:g}x their open interest with "
           f"{flow.money(flow.MIN_PREMIUM)}+ in premium, {flow.MIN_DTE}+ days out, and this morning's "
           f"open interest rose by at least {flow.CONFIRM_SHARE:.0%} of that volume: opened and held overnight.")
    m.stats([("Confirmed", n), ("Calls / puts", f"{calls} / {n - calls}"),
             ("Premium", flow.money(sum(r["premium"] for r in rows))), ("Not held", len(dropped))])
    m.table([[r["ticker"], flow.contract_label(r), flow.money(r["premium"]), f"{r['volume']:,}",
              f"+{r['oi_added']:,}", "-" if r["otm_pct"] is None else f"{r['otm_pct']:+.0f}%",
              r["side"] or "-", f"{r['repeat_days'] + 1} days" if r["repeat_days"] else "new"]
             for r in rows],
            head=["", "Contract", "Premium", "Volume", "OI added", "OTM", "Last trade", "Seen"])
    paired = [r for r in rows if r["legs"]]
    if paired:
        m.para("Possible spread legs (same expiry, similar volume): " + "; ".join(
            f"{r['ticker']} {flow.contract_label(r)} with {', '.join(r['legs'])}" for r in paired))
    m.para("Schwab end-of-day chains. Volume and open interest can't show who bought: a big print can be "
           "a hedge or one leg of a spread. A ticker to look at, not a trade.", muted=True)
    names = list(dict.fromkeys(r["ticker"] for r in rows))
    subject = "Whale flow: " + ", ".join(names[:4]) + (f" +{len(names) - 4} more" if len(names) > 4 else "")
    return subject, m


def lambda_handler(event, context):
    event = event if isinstance(event, dict) else {}
    s3 = boto3.client("s3")
    now = datetime.now(ET)
    today = now.date()
    dry = bool(event.get("dry_run"))
    st = load_state(s3)

    if event.get("sample_alert"):
        last = st.get("last_confirmed")
        if not last:
            return {"statusCode": 404, "error": "nothing confirmed yet"}
        send(*flow_email(last["rows"], last.get("dropped", []), last["as_of"]))
        return {"statusCode": 200, "sent": "sample"}

    mode = event.get("mode") or ("confirm" if now.hour < 12 else "scan")
    if today.weekday() >= 5 and not event.get("force"):
        return {"statusCode": 204, "skipped": "weekend"}

    import schwab
    try:
        client = schwab.Schwab()
        age = client.refresh_age_days()
        if age >= schwab.REFRESH_TTL_DAYS:
            raise schwab.AuthExpired(f"refresh token is {age:.1f} days old")
        if age >= schwab.REFRESH_TTL_DAYS - 1.5 and not dry and once_a_day(st, "auth_warn", today):
            send("Schwab login expires within a day",
                 auth_email("Schwab login expires within a day",
                            "The weekly Schwab login runs out soon; after that the whale-flow scan stops."))
        result = scan_mode(client, st, event, today, dry) if mode == "scan" else confirm_mode(client, st, today, dry)
    except schwab.AuthExpired as ex:
        print(f"Schwab auth expired: {ex}")
        if not dry and once_a_day(st, "auth_expired", today):
            send("Schwab login expired: whale flow paused",
                 auth_email("Schwab login expired", "The whale-flow scan can't reach Schwab until you log in again."))
            save_state(s3, st)
        return {"statusCode": 401, "error": "schwab login expired"}

    if not dry:
        save_state(s3, st)
    return {"statusCode": 200, "mode": mode, **result}


def scan_mode(client, st, event, today, dry):
    tickers = [t.upper() for t in event.get("tickers") or []] or flow.universe()
    rows, total, errors = flow.scan(client, tickers, today)
    print(f"Scanned {len(tickers)} tickers, {len(errors)} errors, {len(rows)} candidates")
    out = {"tickers": len(tickers), "errors": len(errors), "candidates": len(rows)}
    if dry:
        return {**out, "rows": rows}
    if total == 0:
        return {**out, "skipped": "no option volume (market closed?)"}
    if st.get("pending") and st["pending"]["as_of"] != today.isoformat():
        print(f"Replacing unconfirmed candidates from {st['pending']['as_of']}")
    st["pending"] = {"as_of": today.isoformat(), "rows": rows}
    return out


def confirm_mode(client, st, today, dry):
    p = st.get("pending")
    if not p or p["as_of"] >= today.isoformat():
        return {"skipped": "nothing pending from an earlier day"}
    if not p["rows"]:
        st["pending"] = None
        return {"confirmed": 0}
    res = flow.confirm(client, p["rows"])
    if res is None:
        if (today - date.fromisoformat(p["as_of"])).days > 4:
            st["pending"] = None
            return {"skipped": "open interest never updated; dropped"}
        return {"skipped": "open interest not updated yet; will retry"}
    rows, dropped = res
    history = [h for h in st.get("history", [])
               if h["date"] >= (today - timedelta(days=HISTORY_DAYS)).isoformat()]
    rows = flow.tag_repeats(rows, history, p["as_of"])
    if dry:
        return {"confirmed": len(rows), "dropped": len(dropped), "rows": rows}
    st["history"] = history + [{**r, "date": p["as_of"]} for r in rows]
    st["pending"] = None
    st["last_confirmed"] = {"as_of": p["as_of"], "rows": rows, "dropped": dropped}
    if rows:
        send(*flow_email(rows, dropped, p["as_of"]))
    return {"confirmed": len(rows), "dropped": len(dropped)}
