#!/usr/bin/env python3
"""BOT_RETRY_PENDING_09DEC2026 (COO 9 Dec 2026): "Retry the pending MTN Share transactions on the Admin".

The admin bot's retry command. Two modes, both print JSON on stdout:

  retry_pending.py list [words...]   pending orders (code 300/301/1003, parent rows, last 72 h) whose
                                     category matches every network/kind word given, e.g. "mtn share".
  retry_pending.py run <item_id>...  one manual retry each, oldest first, through the Admin's own
                                     retry endpoint (the same one as the Retry button). Each order is
                                     re-checked first and skipped if it is no longer pending, already
                                     has a delivered retry, or a retry is already running.

The API does the biller verify and the double-delivery guards; this script never sends to a biller
itself. It signs in with the retry robot's account (auth.get_token), so it works even when a staff
member's own Admin sign-in has expired.
"""
import sys, json, time, re, datetime as dt
import requests
from pymongo import MongoClient

sys.path.insert(0, "/var/www/honour_world")
from config_utils import mongo_url  # noqa: E402
from auth import get_token, get_api_headers  # noqa: E402
from constants import HW_API_BASE_URL  # noqa: E402

UTC = dt.timezone.utc
WAT = dt.timezone(dt.timedelta(hours=1))
PENDING = [300, 301, 1003]
MAX_LIST = 20

NETWORK_WORDS = {"mtn": "MTN", "mn": "MTN", "airtel": "AIRTEL", "glo": "GLO", "9mobile": "9MOBILE",
                 "etisalat": "9MOBILE", "t2": "9MOBILE", "t2mobile": "9MOBILE"}
KIND_WORDS = ["share", "awoof", "sme", "gifting", "cg", "dg", "corporate", "social", "airtime",
              "electricity", "cable", "data"]


def _db():
    return MongoClient(mongo_url(), serverSelectionTimeoutMS=8000).get_database()


def _filters(words):
    text = " ".join(words).lower()
    tokens = re.findall(r"[a-z0-9]+", text)
    nets = sorted({NETWORK_WORDS[t] for t in tokens if t in NETWORK_WORDS})
    kinds = [k for k in KIND_WORDS if k in tokens]
    return nets, kinds


def _matches(t, nets, kinds):
    ttype = str(t.get("transactionType") or "").upper()
    usage = str(t.get("type") or "").lower()
    net = str((t.get("properties") or {}).get("network") or "").upper()
    if nets and not any(n in ttype or n == net or (n == "9MOBILE" and ("T2" in ttype or "ETISALAT" in ttype)) for n in nets):
        return False
    for k in kinds:
        if k in ("airtime", "electricity", "cable", "data"):
            if k != usage and k.upper() not in ttype:
                return False
        elif k.upper() not in ttype:
            return False
    return True


def _when(d):
    d = d if d.tzinfo else d.replace(tzinfo=UTC)
    return d.astimezone(WAT).strftime("%-d %b, %-I:%M %p")


def cmd_list(words):
    db = _db()
    nets, kinds = _filters(words)
    since = dt.datetime.now(UTC) - dt.timedelta(hours=72)
    rows = db.transactions.find(
        {"code": {"$in": PENDING}, "originalTransaction": {"$exists": False}, "createdAt": {"$gte": since}},
        {"item_id": 1, "transactionType": 1, "type": 1, "provider": 1, "amount": 1, "createdAt": 1,
         "properties.phone": 1, "properties.network": 1, "description": 1, "retryInProgress": 1},
    ).sort("createdAt", 1).limit(400)
    out = []
    for t in rows:
        if not _matches(t, nets, kinds):
            continue
        out.append({
            "ref": t["item_id"],
            "short": "|".join(str(t["item_id"]).split("|")[:3]),
            "category": str(t.get("transactionType") or t.get("type") or "").replace("_", " "),
            "number": (t.get("properties") or {}).get("phone") or "",
            "when": _when(t["createdAt"]),
            "busy": bool(t.get("retryInProgress")),
        })
    print(json.dumps({"filters": {"networks": nets, "kinds": kinds}, "total": len(out), "orders": out[:MAX_LIST]}))


def cmd_run(refs):
    db = _db()
    token = get_token()
    results = []
    for ref in refs:
        t = db.transactions.find_one({"item_id": ref}, {"code": 1, "retryInProgress": 1})
        if not t:
            results.append({"ref": ref, "result": "skipped", "why": "not found"}); continue
        if t.get("code") not in PENDING:
            results.append({"ref": ref, "result": "skipped", "why": f"no longer pending (code {t.get('code')})"}); continue
        if t.get("retryInProgress"):
            results.append({"ref": ref, "result": "skipped", "why": "a retry is already running"}); continue
        if db.transactions.find_one({"originalTransaction": t["_id"], "code": {"$in": [200, 1002]}}, {"_id": 1}):
            results.append({"ref": ref, "result": "skipped", "why": "already has a delivered retry"}); continue
        t0 = time.time()
        try:
            r = requests.post(f"{HW_API_BASE_URL}/api/v2/admin/retry-transaction",
                              json={"transactionRef": ref, "manualRetry": True},
                              headers=get_api_headers(token), timeout=240)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            msg = body.get("msg") or body.get("message") or ""
            if not msg and isinstance(body.get("error"), list) and body["error"]:
                msg = body["error"][0].get("msg") or ""
            after = db.transactions.find_one({"item_id": ref}, {"code": 1}) or {}
            results.append({"ref": ref, "http": r.status_code, "code": after.get("code"),
                            "result": "delivered" if after.get("code") == 200 else ("failed" if after.get("code") == 400 else "not delivered"),
                            "msg": str(msg)[:200], "took": round(time.time() - t0, 1)})
        except Exception as e:  # unclear outcome: never retried again here
            results.append({"ref": ref, "result": "unclear", "why": str(e)[:160]})
        time.sleep(2)
    print(json.dumps({"results": results}))


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("list", "run"):
        print("usage: retry_pending.py list [words...] | run <item_id>...", file=sys.stderr); sys.exit(2)
    if sys.argv[1] == "list":
        cmd_list(sys.argv[2:])
    else:
        cmd_run(sys.argv[2:])
