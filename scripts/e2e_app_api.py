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

    # ---- v2: food entry, card questions, saved meals, assistant, idea, reminders
    import base64
    sent_before = len(e.SENT)
    import io
    from PIL import Image
    _buf = io.BytesIO()
    Image.new("RGB", (1600, 1200), (180, 50, 40)).save(_buf, "JPEG")
    jpeg = base64.b64encode(_buf.getvalue()).decode()
    added = check("meal_add text", call(base, auth, {"action": "meal_add", "text": "омлет з двох яєць"}),  # noqa: i18n
                  pred=lambda b: b["meal"]["kcal"] > 0 and len(b["meal"]["items"]) == 3)
    new_id = (added.get("meal") or {}).get("id", 0)
    photo_meal = check("meal_add photo + type", call(base, auth, {"action": "meal_add", "photo": jpeg,
                                                                  "type": "dinner"}),
                       pred=lambda b: b["meal"]["type"] == "dinner" and b["meal"]["has_photo"])
    photo_id = (photo_meal.get("meal") or {}).get("id", 0)

    def _small_jpeg(b):
        raw = base64.b64decode(b["jpeg"])
        with Image.open(io.BytesIO(raw)) as im:
            return b["mime"] == "image/jpeg" and max(im.size) <= 720 and len(raw) < 200_000
    check("meal_photo of the app photo", call(base, auth, {"action": "meal_photo", "id": photo_id}),
          pred=_small_jpeg)
    check("day lists has_photo", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: any(x["id"] == photo_id and x["has_photo"] for x in b["meals"]))
    photo_copy = check("meal_relog keeps the photo", call(base, auth, {"action": "meal_relog", "id": photo_id}),
                       pred=lambda b: b["meal"]["has_photo"])
    copy_id = (photo_copy.get("meal") or {}).get("id", 0)
    check("meal_photo of the copy", call(base, auth, {"action": "meal_photo", "id": copy_id}),
          pred=_small_jpeg)
    check("meal_delete the copy", call(base, auth, {"action": "meal_delete", "id": copy_id}))
    check("meal_photo after delete -> 404", call(base, auth, {"action": "meal_photo", "id": copy_id}), 404)
    check("meal_photo other user's meal -> 404",
          call(base, auth, {"action": "meal_photo", "id": 99999999}), 404)
    check("meal_add voice", call(base, auth, {"action": "meal_add", "format": "webm",
                                              "voice": base64.b64encode(b"webm-bytes").decode()}),
          pred=lambda b: b["transcript"] and b["meal"]["id"])
    check("meal_add photo not an image -> 400",
          call(base, auth, {"action": "meal_add", "photo": base64.b64encode(b"hello").decode()}), 400)
    check("meal_photo of a text meal -> 404", call(base, auth, {"action": "meal_photo", "id": new_id}), 404)
    check("meal_get", call(base, auth, {"action": "meal_get", "id": new_id}),
          pred=lambda b: b["meal"]["items"][0]["grams"] == 350)
    check("meal_edit grams", call(base, auth, {"action": "meal_edit", "id": new_id,
                                               "grams": [175, 60, 20]}),
          pred=lambda b: b["meal"]["items"][0]["kcal"] == 125 and b["meal"]["kcal"] < 420)
    check("meal_edit wrong length -> 400",
          call(base, auth, {"action": "meal_edit", "id": new_id, "grams": [1]}), 400)
    check("meal_edit type", call(base, auth, {"action": "meal_edit", "id": new_id, "type": "snack"}),
          pred=lambda b: b["meal"]["type"] == "snack")
    check("meal_answer hc oil", call(base, auth, {"action": "meal_answer", "id": new_id,
                                                  "ask": "hc", "value": "oil"}),
          pred=lambda b: len(b["meal"]["items"]) == 4)
    check("meal_answer when 1h", call(base, auth, {"action": "meal_answer", "id": new_id,
                                                   "ask": "when", "value": "1h"}))
    check("meal_answer alt missing -> 400", call(base, auth, {"action": "meal_answer", "id": new_id,
                                                              "ask": "alt", "value": "1"}), 400)
    check("meal_fix", call(base, auth, {"action": "meal_fix", "id": new_id, "text": "без хліба"}),  # noqa: i18n
          pred=lambda b: b["meal"]["id"] == new_id)
    check("meal_fix other user's meal -> 404",
          call(base, auth, {"action": "meal_fix", "id": 99999999, "text": "less"}), 404)
    check("meal_favourite new", call(base, auth, {"action": "meal_favourite", "id": new_id, "on": True}))
    check("meals_saved favourites", call(base, auth, {"action": "meals_saved", "kind": "favourites"}),
          pred=lambda b: any(x["id"] == new_id for x in b["meals"]))
    check("meals_saved recent", call(base, auth, {"action": "meals_saved", "kind": "recent"}),
          pred=lambda b: len(b["meals"]) >= 1)
    relog = check("meal_relog", call(base, auth, {"action": "meal_relog", "id": new_id}),
                  pred=lambda b: b["meal"]["id"] != new_id)
    check("day sums the new meals", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: any(x["id"] == (relog.get("meal") or {}).get("id") for x in b["meals"]))
    check("ask", call(base, auth, {"action": "ask", "message": "що з'їсти на вечерю?"}),  # noqa: i18n
          pred=lambda b: b["reply"] and b["alarm"] is False)
    check("chat_history", call(base, auth, {"action": "chat_history"}),
          pred=lambda b: [x["role"] for x in b["messages"]][-2:] == ["user", "assistant"])
    check("chat_clear", call(base, auth, {"action": "chat_clear"}))
    check("chat_history empty", call(base, auth, {"action": "chat_history"}),
          pred=lambda b: b["messages"] == [])
    check("suggest_meal", call(base, auth, {"action": "suggest_meal"}), pred=lambda b: b["text"])
    check("suggest_meal pantry", call(base, auth, {"action": "suggest_meal", "pantry": "eggs, rice"}),
          pred=lambda b: b["text"])
    check("routine_get", call(base, auth, {"action": "routine_get"}),
          pred=lambda b: b["available"] is True and "meals" in b)
    check("routine_set meals on without times -> 400",
          call(base, auth, {"action": "routine_set", "meals_on": True}), 400)
    check("routine_set meals + water", call(base, auth, {
        "action": "routine_set", "meals_on": True, "water_on": True,
        "meals": [{"type": "breakfast", "time": "08:30"}, {"type": "lunch", "time": "13:00"},
                  {"type": "dinner", "time": "19:00"}]}),
        pred=lambda b: b["meals_on"] and b["water_on"] and len(b["meals"]) == 3 and b["water_times"])
    check("routine_set daily off", call(base, auth, {"action": "routine_set", "daily_messages": False}),
          pred=lambda b: b["daily_messages"] is False)
    check("routine_set water times", call(base, auth, {"action": "routine_set",
                                                       "water_times": ["10:00", "16:00"]}),
          pred=lambda b: b["water_times"] == ["10:00", "16:00"])
    chat = [x["method"] for x in e.SENT[sent_before:] if x["method"].startswith("send")]
    check("app actions send nothing to the chat", (200 if not chat else 500, {"sent": chat}))
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err["event"], (err.get("error") or "")[:200])
    print("FAILED:", FAIL or "none")


if __name__ == "__main__":
    main()
