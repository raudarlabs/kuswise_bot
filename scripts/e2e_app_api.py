"""POST /api/app on a throwaway local Postgres (see scripts/e2e_smoke.py).

Creates a user with meals through the bot itself, then calls every action
of the app API over HTTP with a signed ``Authorization: tma <initData>``.
Usage: .venv/bin/python scripts/e2e_app_api.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e2e_miniapp as m  # noqa: E402  (imports e2e_smoke: env, fake Telegram/OpenAI)
import e2e_smoke as e  # noqa: E402

FAIL: list[str] = []


def call(base: str, auth: str | None, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(base + "/", data=json.dumps(payload).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    if auth:
        req.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def check(label: str, got: tuple[int, dict], want: int = 200, pred=None) -> dict:
    code, body = got
    ok = code == want and (pred is None or pred(body))
    if not ok:
        FAIL.append(label)
    print(f"{'ok ' if ok else 'BAD'} {label}: {code} {json.dumps(body, ensure_ascii=False)[:150]}")
    return body


def main():
    from api import app as app_http
    from lib.database import get_conn, init_db
    c = get_conn()
    init_db(c)
    c.close()
    e.text("/start")
    for meal in ("борщ з хлібом", "омлет з двох яєць"):  # noqa: i18n
        e.text(meal)
        for data, mid in e.buttons_since(0)[:8]:
            if "purp" in data or "skip" in data:
                e.press(data, mid)
    base = m.serve(app_http)
    auth = "tma " + m.init_data(e.UID)

    check("no auth -> 401", call(base, None, {"action": "me"}), 401)
    check("bad signature -> 401", call(base, auth[:-2] + "00", {"action": "me"}), 401)
    check("unknown action -> 400", call(base, auth, {"action": "nope"}), 400)
    me = check("me", call(base, auth, {"action": "me"}),
               pred=lambda b: b["user"]["id"] == e.UID and b["targets"]["water_ml"] > 0)
    today = me.get("today")
    day = check("day today", call(base, auth, {"action": "day", "date": today}),
                pred=lambda b: b["totals"]["meals"] >= 1 and b["meals"][0]["time"])
    check("day bad date -> 400", call(base, auth, {"action": "day", "date": "2026-13-40"}), 400)
    check("month", call(base, auth, {"action": "month", "month": today[:7]}),
          pred=lambda b: today in b["days"])
    check("progress week", call(base, auth, {"action": "progress", "period": "week"}),
          pred=lambda b: b["days_logged"] >= 1)
    check("water_add 250", call(base, auth, {"action": "water_add", "ml": 250}),
          pred=lambda b: b["water_ml"] == 250)
    check("water_add 5000 -> 400", call(base, auth, {"action": "water_add", "ml": 5000}), 400)
    check("water_undo", call(base, auth, {"action": "water_undo"}), pred=lambda b: b["water_ml"] == 0)
    mid = day["meals"][0]["id"] if day.get("meals") else 0
    check("meal_favourite on", call(base, auth, {"action": "meal_favourite", "id": mid, "on": True}),
          pred=lambda b: b["favourite"] is True)
    check("day shows favourite", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: b["meals"][0]["favourite"] is True)
    check("weight_add 70.4", call(base, auth, {"action": "weight_add", "kg": 70.4}))
    check("progress has weight", call(base, auth, {"action": "progress", "period": "month"}),
          pred=lambda b: b["weight"] and b["weight"][-1]["kg"] == 70.4)
    check("settings no_numbers", call(base, auth, {"action": "settings_set", "no_numbers": True}),
          pred=lambda b: b["no_numbers"] is True)
    check("settings tone neutral", call(base, auth, {"action": "settings_set", "tone": "neutral",
                                                      "no_numbers": False}),
          pred=lambda b: b["tone"] == "neutral" and b["no_numbers"] is False)
    check("settings goal lose", call(base, auth, {"action": "settings_set", "goal": "lose"}),
          pred=lambda b: b["goal"] == "lose")
    check("settings lang en", call(base, auth, {"action": "settings_set", "lang": "en"}))
    check("me in English", call(base, auth, {"action": "me"}), pred=lambda b: b["user"]["lang"] == "en")
    check("memory_list", call(base, auth, {"action": "memory_list"}), pred=lambda b: "facts" in b)
    check("memory_delete missing -> 404", call(base, auth, {"action": "memory_delete", "id": 999999}), 404)
    check("meal_delete", call(base, auth, {"action": "meal_delete", "id": mid}))
    check("meal_delete again -> 404", call(base, auth, {"action": "meal_delete", "id": mid}), 404)
    check("day after delete", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: all(x["id"] != mid for x in b["meals"]))
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err["event"], (err.get("error") or "")[:200])
    print("FAILED:", FAIL or "none")


if __name__ == "__main__":
    main()
