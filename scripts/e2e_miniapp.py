"""Mini App smoke on a throwaway local Postgres (see scripts/e2e_smoke.py).

Starts api/dashboard.py and api/scan.py on 127.0.0.1, signs initData with
the fake bot token like Telegram does, and calls every dashboard action.
Usage: .venv/bin/python scripts/e2e_miniapp.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e2e_smoke as e  # noqa: E402  sets env, fakes Telegram/OpenAI

os.environ.setdefault("STREAK_EMOJI_IDS", "0:5368324170671202286,3:5370869711888194012")
TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
FAIL: list[str] = []


def init_data(uid: int, start: str = "", tg_premium: bool = False) -> str:
    u = {"id": uid, "first_name": "Test", "language_code": "uk"}
    if tg_premium:
        u["is_premium"] = True
    user = json.dumps(u, separators=(",", ":"))
    params = {"auth_date": str(int(time.time())), "query_id": "q1", "user": user}
    if start:
        params["start_param"] = start
    dcs = "\n".join(f"{k}={params[k]}" for k in sorted(params))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(params)


def serve(mod):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{srv.server_address[1]}"


def call(base, method, path="/", form=None):
    body = urllib.parse.urlencode(form).encode() if form else None
    req = urllib.request.Request(base + path, data=body, method=method)
    if body:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode("utf-8", "replace")


def check(label, status, body, ok=(200,)):
    flag = "ok " if status in ok else "BAD"
    if status not in ok:
        FAIL.append(label)
    print(f"{flag} {label}: {status} {body[:140]!r}")


def main():
    from api import dashboard, scan
    # A user with a few days of meals (flags on), via the bot itself.
    from lib.database import get_conn, init_db
    c = get_conn()
    init_db(c)
    c.close()
    e.text("/start")
    e.text("борщ з хлібом")  # noqa: i18n
    for data, mid in e.buttons_since(0)[:6]:
        if "purp" in data or "skip" in data:
            e.press(data, mid)
    base = serve(dashboard)
    sbase = serve(scan)
    idata = init_data(e.UID)
    check("GET shell", *call(base, "GET", "/?lang=uk"))
    st, body = call(base, "POST", "/", {"action": "initial_data", "initData": idata})
    check("initial_data", st, body)
    try:
        blob = json.loads(body)
        print("    keys:", sorted(blob)[:25])
    except Exception:
        FAIL.append("initial_data json")
    today = time.strftime("%Y-%m-%d")
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - 20 * 86400))
    check("day_data today", *call(base, "POST", "/", {"action": "day_data", "initData": idata,
                                                      "date": today}))
    st, body = call(base, "POST", "/", {"action": "day_data", "initData": idata, "date": old})
    check("day_data 20 days ago (legacy tier sees all)", st, body)
    for action, extra in (("g_premium", {}), ("g_terms", {"plan": "m"}),
                          ("g_invoice", {"plan": "m"}), ("g_share", {"kind": "week"}),
                          ("g_share", {"kind": "streak"}), ("g_emoji_off", {})):
        st, body = call(base, "POST", "/", {"action": action, "initData": idata, **extra})
        check(f"{action} {extra}", st, body, ok=(200, 400, 409))
    # Emoji status is a Telegram Premium feature: refused without it.
    check("g_emoji_on, no Telegram Premium -> 403",
          *call(base, "POST", "/", {"action": "g_emoji_on", "initData": idata}), ok=(403,))
    check("g_emoji_on, Telegram Premium",
          *call(base, "POST", "/", {"action": "g_emoji_on",
                                    "initData": init_data(e.UID, tg_premium=True)}))
    check("request_recap", *call(base, "POST", "/", {"action": "request_recap",
                                                     "initData": idata}))
    check("bad initData -> 401", *call(base, "POST", "/", {"action": "day_data",
                                                           "initData": idata[:-2] + "00"}),
          ok=(401,))
    check("start_param streak", *call(base, "POST", "/", {"action": "initial_data",
                                                          "initData": init_data(e.UID, "streak")}))
    check("scan GET", *call(sbase, "GET", "/?lang=uk"))
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err["event"], (err.get("error") or "")[:200])
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
