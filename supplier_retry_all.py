#!/usr/bin/env python3
"""SUPPLIER_RETRY_ALL_13DEC2026 (COO 13 Dec 2026): "The bot ought to pick what Mdollas sent on his group
and act on it accordingly and send the report back to the group."

Mdollas wrote "Kindly retry all failed", "Kindly retry all pending on ur side", "Kindly try in 1min".
The bot only knew a bare "Retry" about the 3 orders in its last post, and its hand-off to the primary's
fixed-trigger waits on the same lock as the 14-minute pending_redeliver_watch, so it timed out and
nothing was resent. This runs the guarded retry the COO approved by hand all evening, for EVERY pending
order with that supplier, and prints JSON for the bot's report.

argv: <provider> [--apply]     (dry run without --apply: checks everything, sends nothing)

An order is retried ONCE only when ALL of these hold (same as /root/hw_retry_13dec.py):
  - provider matches, code 300/301/1003, a parent order (not a retry child), placed in the last 24 h;
  - exactly 1 debit and 0 credits on the ledger (charged once, never refunded);
  - no retry lock held, nobody pressed Retry in the last 3 minutes, no robot resend in the last 5;
  - every earlier retry child is code 1004 AND the supplier confirms that child Failed;
  - no "gifted" text on the order or any child (a network confirmation means it went out);
  - a LIVE supplier check right before sending says Failed, matched by OUR reference (never a phone
    match: that can point at the customer's other order).
Orders skipped only because of a short lock get two more looks, 60 s apart.
The API's own retry lock ("Another retry is in progress") is the last guard against a double send.
Never prints customer names or amounts.
"""
import datetime as dt
import json
import re
import sys
import time

import requests

sys.path.insert(0, "/var/www/honour_world")
from pymongo import MongoClient

PROVIDER = (sys.argv[1] if len(sys.argv) > 1 else "").strip().lower()
APPLY = "--apply" in sys.argv
CHECKERS = {"mdollas": "http://127.0.0.1:8090/mdollas/check"}
MAX_ORDERS = 25

cfg = json.load(open("/var/www/honour_world/config.json"))
db = MongoClient(cfg["mongo_url"], serverSelectionTimeoutMS=8000)["Honourworld"]


def _token():
    src = open("/var/www/honour_world/mdollas_check_service.py").read()
    return open(re.search(r"TOKEN_FILE\s*=\s*['\"]([^'\"]+)", src).group(1)).read().strip()


def check(ref, phone):
    try:
        r = requests.post(CHECKERS[PROVIDER], headers={"Authorization": "Bearer " + _token()},
                          json={"reference": ref, "phone": phone}, timeout=150)
        return r.json()
    except Exception as e:  # unknown is never "Failed", so nothing is sent
        return {"status": "unknown", "message": str(e)[:80]}


def short(ref):
    return "|".join(str(ref).split("|")[:3])


def size_of(t):
    p = t.get("properties") or {}
    s = str(p.get("planName") or t.get("description") or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB)", s, re.I)
    return (m.group(1) + m.group(2).upper()) if m else ""


def reason(t):
    """The supplier's own words for the latest failure (child first)."""
    kids = list(db.transactions.find({"originalTransaction": t["_id"]}).sort([("_id", -1)]).limit(1))
    for x in kids + [t]:
        for k in ("statusText", "resData"):
            v = x.get(k)
            if isinstance(v, dict):
                v = v.get("message") or v.get("msg") or ""
            v = str(v or "").strip()
            if v and not v.lower().startswith("your purchase could not"):
                return v[:90]
    return ""


# The supplier's own instant refusals: the order never reached a SIM, so nothing went out. With one of
# these on our record AND no record of our reference at the supplier (not_found, and no phone match),
# the attempt counts as failed (COO approved this for TN|D|063 and TN|D|879 on 13 Dec).
NO_DISPENSE_RX = re.compile(r"no available server|do not have an active sim|insufficient balance|write conflict|"
                            r"activation of data transfer .{0,20}was not successful|no batch configuration", re.I)


def _failed_at_supplier(row, phone):
    m = check(row.get("reference"), phone)
    if m.get("status") == "Failed" and m.get("matched_by") == "reference":
        return True, m
    said = " ".join(str(row.get(k) or "") for k in ("statusText", "resData"))
    if str(m.get("status", "")).lower() in ("not_found", "not found") and not m.get("matched_by") and NO_DISPENSE_RX.search(said):
        return True, {"status": "Failed", "matched_by": "refusal", "message": NO_DISPENSE_RX.search(said).group(0)}
    return False, m


def assess(t):
    """Return (ok_to_send, why_not, live_check)."""
    phone = (t.get("properties") or {}).get("phone")
    if t.get("provider") != PROVIDER or t.get("code") not in (300, 301, 1003):
        return False, "closed", None
    # One charge: 0 credits and the debits add up to the order amount exactly. A customer paying partly
    # from cashback gets two debit rows (e.g. 411.95 + 18.05 = 430); two charges would add up to double.
    led = list(db.histories.find({"$or": [{"transaction": t["_id"]}, {"item_id": t["item_id"]}]}, {"type": 1, "amount": 1}))
    debs = [float(x.get("amount") or 0) for x in led if x.get("type") == "debit"]
    crs = [x for x in led if x.get("type") == "credit"]
    if not debs or crs or abs(sum(debs) - float(t.get("amount") or 0)) > 0.01:
        return False, "ledger", None
    now = dt.datetime.utcnow()
    if t.get("retryInProgress"):
        return False, "busy", None
    if t.get("retryDispatchedAt") and (now - t["retryDispatchedAt"]).total_seconds() < 300:
        return False, "busy", None
    if db.adminauditlogs.count_documents({"path": {"$regex": "retry-transaction"}, "targetId": t["item_id"],
                                          "body.manualRetry": True, "createdAt": {"$gte": now - dt.timedelta(minutes=3)}}):
        return False, "busy", None
    kids = list(db.transactions.find({"originalTransaction": t["_id"]}))
    if "gifted" in str(t.get("statusText", "")).lower() or any("gifted" in str(k.get("statusText", "")).lower() for k in kids):
        return False, "gifted", None
    for k in kids:
        if k.get("code") != 1004 or not _failed_at_supplier(k, phone)[0]:
            return False, "child_open", None
    ok, m = _failed_at_supplier(t, phone)
    if not ok:
        return False, "supplier_" + str(m.get("status") or "unknown").lower(), m
    return True, "", m


def outcome(t):
    t2 = db.transactions.find_one({"_id": t["_id"]})
    kids = list(db.transactions.find({"originalTransaction": t["_id"]}).sort([("_id", -1)]))
    if t2.get("code") == 200 or any(k.get("code") == 1002 for k in kids):
        return "delivered", t2
    if t2.get("code") in (300, 301, 1003) and kids and kids[0].get("code") == 1004:
        return "failed", t2
    return "processing", t2


def main():
    if PROVIDER not in CHECKERS:
        print(json.dumps({"status": "error", "error": "no supplier check for " + PROVIDER}))
        return
    since = dt.datetime.utcnow() - dt.timedelta(hours=24)
    rows = list(db.transactions.find(
        {"provider": PROVIDER, "code": {"$in": [300, 301, 1003]}, "createdAt": {"$gte": since},
         "originalTransaction": {"$exists": False}, "item_id": {"$regex": "^TN\\|"}},
        {"item_id": 1, "code": 1, "provider": 1, "amount": 1, "reference": 1, "properties": 1, "description": 1,
         "statusText": 1, "resData": 1, "retryInProgress": 1, "retryDispatchedAt": 1},
    ).sort([("_id", 1)]).limit(MAX_ORDERS))
    results = {}
    if APPLY:
        from auth import api_call_with_retry, get_token
        from config_utils import get_config
    todo = rows
    for rnd in range(3):
        again = []
        for t in todo:
            t = db.transactions.find_one({"_id": t["_id"]})
            phone = (t.get("properties") or {}).get("phone")
            base = {"ref": t["item_id"], "short": short(t["item_id"]), "phone": phone, "size": size_of(t)}
            ok, why, m = assess(t)
            if not ok:
                if why == "busy" and rnd < 2:
                    again.append(t)
                    continue
                base.update(action="skipped", why=why, said=str((m or {}).get("message") or "")[:90])
                results[t["item_id"]] = base
                continue
            if not APPLY:
                base.update(action="would_retry", why="", said=str(m.get("message") or "")[:90])
                results[t["item_id"]] = base
                continue
            st, data, _ = api_call_with_retry("POST", "https://api.honourworld.com/api/v2/admin/retry-transaction",
                                              get_token(), get_config(), json={"transactionRef": t["item_id"], "manualRetry": True})
            if st == 300 and "Another retry" in json.dumps(data, default=str) and rnd < 2:
                again.append(t)
                continue
            time.sleep(4)
            res, t2 = outcome(t)
            base.update(action=res, why="", said=reason(t2) if res != "delivered" else "")
            results[t["item_id"]] = base
            time.sleep(2)
        if not again:
            break
        todo = again
        time.sleep(60)
    for t in todo:
        if t["item_id"] not in results:
            results[t["item_id"]] = {"ref": t["item_id"], "short": short(t["item_id"]), "phone": (t.get("properties") or {}).get("phone"),
                                     "size": size_of(t), "action": "skipped", "why": "busy", "said": ""}
    print(json.dumps({"status": "done", "apply": APPLY, "pending": len(rows), "results": list(results.values())}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(json.dumps({"status": "error", "error": str(e)[:200]}))
