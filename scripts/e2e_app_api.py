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
    check("bad signature -> 401", call(base, auth[:-2] + ("11" if auth.endswith("00") else "00"),
                                          {"action": "me"}), 401)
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
    check("fractional meal id rejected", call(base, auth, {"action": "meal_delete", "id": mid + 0.8}), 400)
    check("meal preserved", call(base, auth, {"action": "meal_get", "id": mid}))
    check("invalid settings rejected", call(base, auth, {"action": "settings_set", "lang": "en",
                                                        "tone": "bad"}), 400)
    check("language preserved", call(base, auth, {"action": "me"}),
          pred=lambda b: b["user"]["lang"] == me["user"]["lang"])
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
    _c = get_conn()
    with _c.cursor() as _cur:
        _cur.execute("SELECT payload FROM scheduled_jobs WHERE kind = 'wellbeing.ask' AND user_id = %s "
                     "AND status = 'pending'", (e.UID,))
        _jobs = [r[0] for r in _cur.fetchall()]
    _c.close()
    _ids = [int(x) for j in _jobs for x in ((j if isinstance(j, dict) else json.loads(j)).get("meal_ids") or [])]
    check("meal_add plans the wellbeing question", (200, {"jobs": _jobs}),
          pred=lambda b: len(_jobs) == 1 and new_id in _ids)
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
    check("archive chat", call(base, auth, {"action": "chat_archive", "operation": "save"}),
          pred=lambda b: b["messages"] == [])
    saved = check("saved chats", call(base, auth, {"action": "saved_chats"}),
                  pred=lambda b: len(b["chats"]) == 1)
    chat_id = saved["chats"][0]["id"]
    for op in ("open", "restore"):
        check("archive " + op, call(base, auth, {"action": "chat_archive", "operation": op, "id": chat_id}),
              pred=lambda b: len(b["messages"]) >= 2)
    check("delete saved chat", call(base, auth, {"action": "chat_archive", "operation": "delete", "id": chat_id}))
    check("deleted archive", call(base, auth, {"action": "chat_archive", "operation": "open", "id": chat_id}), 404)
    for _ in range(2):
        check("cook opener", call(base, auth, {"action": "cook_start"}),
              pred=lambda b: b["message"]["role"] == "assistant")
    check("one cook question", call(base, auth, {"action": "chat_history"}),
          pred=lambda b: len(b["messages"]) == 3)

    from unittest.mock import patch
    check("empty planner", call(base, auth, {"action": "plan_get"}), pred=lambda b: b["plan"] is None)
    check("invalid plan length", call(base, auth, {"action": "plan_generate", "days": 2}), 400)
    model = {"days": [[["rice", "boil", 250]] * 4], "shopping": ["rice", "rice"]}
    with patch("lib.app_plans.chat_completion", return_value=json.dumps(model)):
        plan = check("generate plan", call(base, auth, {"action": "plan_generate", "days": 1}),
                     pred=lambda b: len(b["plan"]["days"][0]["meals"]) == 4 and b["plan"]["shopping"] == ["rice"])
    check("plan persisted", call(base, auth, {"action": "plan_get"}), pred=lambda b: b["plan"] == plan["plan"])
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
    # ---- parity with the chat: training days, export
    check("training_get empty", call(base, auth, {"action": "training_get"}),
          pred=lambda b: b["days"] == [] and b["today"]["mark"] is None and b["bonus_kcal"] > 0)
    import datetime as _dt
    wd = _dt.date.fromisoformat(today).weekday()
    check("training_set days", call(base, auth, {"action": "training_set", "days": [wd, 0, wd]}),
          pred=lambda b: b["days"] == sorted({wd, 0}) and b["today"]["scheduled"] and b["today"]["trained"])
    check("me knows today is a training day", call(base, auth, {"action": "me"}),
          pred=lambda b: b["training_today"] is True)
    check("training_set today off", call(base, auth, {"action": "training_set", "today": False}),
          pred=lambda b: b["today"]["mark"] is False and b["today"]["trained"] is False)
    check("training_set bad day -> 400", call(base, auth, {"action": "training_set", "days": [9]}), 400)
    import json as _json
    check("account_export", call(base, auth, {"action": "account_export"}),
          pred=lambda b: b["filename"].endswith(".json") and "training_prefs" in _json.loads(
              base64.b64decode(b["json_base64"]))["tables"])
    # ---- parity: health + consent, wellbeing, body profile
    check("health_get no consent", call(base, auth, {"action": "health_get"}),
          pred=lambda b: b["consent"] == "none" and len(b["options"]["allergens"]) > 10)
    check("health_set without consent -> 403",
          call(base, auth, {"action": "health_set", "allergens": ["peanut"]}), 403)
    note = check("day_note_add", call(base, auth, {"action": "day_note_add", "date": today, "text": "гості ввечері",  # noqa: i18n
                                                   "operation_id": "note-1"}),
                 pred=lambda b: [n["text"] for n in b["notes"]] == ["гості ввечері"])["notes"][0]  # noqa: i18n
    check("the same tap adds no second note", call(base, auth, {
        "action": "day_note_add", "date": today, "text": "гості ввечері", "operation_id": "note-1"}),  # noqa: i18n
        pred=lambda b: len(b["notes"]) == 1)
    check("a complaint needs consent -> 403", call(base, auth, {
        "action": "day_note_add", "date": today, "text": "болить живіт"}), 403)  # noqa: i18n
    check("day_note_edit", call(base, auth, {"action": "day_note_edit", "id": note["id"], "text": "гості й торт"}))  # noqa: i18n
    check("the day shows the new text", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: [n["text"] for n in b["notes"]] == ["гості й торт"])  # noqa: i18n
    check("someone else's note -> 404", call(base, auth, {"action": "day_note_delete", "id": note["id"] + 999}), 404)
    check("wellbeing_add without consent -> 403",
          call(base, auth, {"action": "wellbeing_add", "symptom": "heavy"}), 403)
    check("consent grant", call(base, auth, {"action": "consent_set", "decision": "grant"}),
          pred=lambda b: b["consent"] == "granted")
    check("health_set", call(base, auth, {"action": "health_set", "allergens": ["peanut", "dairy"],
                                          "conditions": ["ibs"]}),
          pred=lambda b: b["allergens"] == ["dairy", "peanut"] and b["conditions"] == ["ibs"])
    check("wellbeing_add", call(base, auth, {"action": "wellbeing_add", "symptom": "heavy", "severity": 2}),
          pred=lambda b: b["id"] > 0 and b["red_flag"] is False and b["reply"])
    check("wellbeing_add red flag", call(base, auth, {"action": "wellbeing_add", "symptom": "other",
                                                      "note": "кров у стільці"}),  # noqa: i18n
          pred=lambda b: b["red_flag"] is True and b["reply"])
    check("wellbeing_day", call(base, auth, {"action": "wellbeing_day", "date": today}),
          pred=lambda b: any(m["symptom"] == "heavy" for m in b["marks"]) and b["options"])
    check("a complaint with consent", call(base, auth, {
        "action": "day_note_add", "date": today, "text": "болить живіт"}), pred=lambda b: len(b["notes"]) == 2)  # noqa: i18n
    check("consent revoke deletes health", call(base, auth, {"action": "consent_set", "decision": "revoke"}),
          pred=lambda b: b["consent"] == "declined")
    check("health after revoke", call(base, auth, {"action": "health_get"}),
          pred=lambda b: b["allergens"] == [] and b["consent"] == "declined")
    check("the complaint went with the consent, the guests stayed", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: [n["text"] for n in b["notes"]] == ["гості й торт"])  # noqa: i18n
    check("day_note_delete", call(base, auth, {"action": "day_note_delete", "id": note["id"]}))
    check("no notes left", call(base, auth, {"action": "day", "date": today}), pred=lambda b: b["notes"] == [])
    check("profile_get", call(base, auth, {"action": "profile_get"}),
          pred=lambda b: b["targets"]["kcal"] > 0 and b["timezone"])
    for age in (12, 13.5, True, "17", None):
        check("invalid age", call(base, auth, {"action": "profile_set", "age": age}), 400)
    for age in (13, 17, 18):
        check("valid age", call(base, auth, {"action": "profile_set", "age": age}),
              pred=lambda b: b["age"] == age)
    check("profile_set body", call(base, auth, {"action": "profile_set", "age": 34, "height_cm": 178,
                                                "sex": "m", "water_ml": 2600, "timezone": "Europe/Warsaw"}),
          pred=lambda b: b["age"] == 34 and b["height_cm"] == 178 and b["sex"] == "m"
          and b["water_ml"] == 2600 and b["water_overridden"] and b["timezone"] == "Europe/Warsaw")
    prof = check("profile_get again", call(base, auth, {"action": "profile_get"}))
    w = prof.get("weight_kg") or 70
    check("profile_set target + pace", call(base, auth, {"action": "profile_set",
                                                         "target_weight_kg": w - 5, "weekly_delta_kg": -0.5}),
          pred=lambda b: b["target_weight_kg"] == round(w - 5, 1) and b["projection"]["weeks"] == 10.0)
    check("profile_set wrong sign -> 400",
          call(base, auth, {"action": "profile_set", "weekly_delta_kg": 0.5}), 400)
    check("profile_set clear target", call(base, auth, {"action": "profile_set", "target_weight_kg": None}),
          pred=lambda b: b["target_weight_kg"] is None and b["projection"] is None)
    chat = [x["method"] for x in e.SENT[sent_before:] if x["method"].startswith("send")]
    check("app actions send nothing to the chat", (200 if not chat else 500, {"sent": chat}))
    login_flow(base)
    check("account_delete without the word -> 400",
          call(base, auth, {"action": "account_delete", "confirm": "yes"}), 400)
    check("account_delete", call(base, auth, {"action": "account_delete", "confirm": "DELETE"}))
    check("after delete there is no diary", call(base, auth, {"action": "day", "date": today}),
          pred=lambda b: b["meals"] == [])
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err["event"], (err.get("error") or "")[:200])
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


def _login_button(n: int) -> str:
    """The code from the newest "Open KusWise" URL button sent after SENT[n]."""
    from urllib.parse import parse_qs, urlsplit
    for s in reversed(e.SENT[n:]):
        rm = s["payload"].get("reply_markup")
        rm = json.loads(rm) if isinstance(rm, str) else rm
        for row in (rm or {}).get("inline_keyboard") or []:
            for b in row:
                if "/app-login?c=" in (b.get("url") or ""):
                    return parse_qs(urlsplit(b["url"]).query)["c"][0]
    return ""


def login_flow(base: str) -> None:
    """iPhone login through the bot: /start al_<challenge> -> code -> token."""
    import secrets
    from api import app_login as page_http
    from lib import app_auth
    verifier = secrets.token_urlsafe(32)
    challenge = app_auth.challenge_of(verifier)

    def start() -> str:
        n = len(e.SENT)
        e.text(f"/start {app_auth.START_PREFIX}{challenge}")
        return _login_button(n)
    code = start()
    check("bot sends a login button", (200 if code else 500, {"code": bool(code)}))
    from lib.database import get_conn
    c = get_conn()
    with c.cursor() as cur:
        cur.execute("SELECT source FROM users WHERE user_id = %s", (e.UID,))
        src = (cur.fetchone() or [""])[0] or ""
    c.close()
    check("login link is not a signup source", (200 if not src.startswith("al_") else 500, {"source": src}))
    check("me without auth -> 401", call(base, None, {"action": "me"}), 401)
    check("exchange wrong verifier -> 401", call(base, None, {
        "action": "auth_exchange", "code": code, "verifier": secrets.token_urlsafe(32)}), 401)
    check("code burnt by the wrong try -> 401", call(base, None, {
        "action": "auth_exchange", "code": code, "verifier": verifier}), 401)
    code = start()
    n = len(e.SENT)
    got = check("auth_exchange", call(base, None, {"action": "auth_exchange", "code": code,
                                                   "verifier": verifier, "device": "iPhone 17, iOS 27.3"}),
                pred=lambda b: len(b["token"]) > 30 and b["expires_at"])
    notice = [b for b in e.buttons_since(n) if b[0] == app_auth.CALLBACK_PREFIX + "revoke"]
    check("chat gets a new-login notice", (200 if notice else 500, {"buttons": notice}))
    check("code works once -> 401", call(base, None, {"action": "auth_exchange", "code": code,
                                                       "verifier": verifier}), 401)
    bearer = "Bearer " + got.get("token", "")
    check("me with Bearer", call(base, bearer, {"action": "me"}),
          pred=lambda b: b["user"]["id"] == e.UID)
    check("tma auth_logout -> 400", call(base, "tma " + m.init_data(e.UID), {"action": "auth_logout"}), 400)
    check("auth_logout", call(base, bearer, {"action": "auth_logout"}), pred=lambda b: b["ok"])
    check("me after logout -> 401", call(base, bearer, {"action": "me"}), 401)
    code = start()
    got = check("auth_exchange again", call(base, None, {"action": "auth_exchange", "code": code,
                                                         "verifier": verifier}))
    bearer = "Bearer " + got.get("token", "")
    check("me with the new token", call(base, bearer, {"action": "me"}))
    os.environ["FEATURES"] = os.environ["FEATURES"].replace("app_login=on", "app_login=off")
    check("flag off -> 403", call(base, bearer, {"action": "me"}), 403)
    os.environ["FEATURES"] = os.environ["FEATURES"].replace("app_login=off", "app_login=on")
    if notice:
        e.press(notice[0][0], notice[0][1])
    check("\"end all sign-ins\" button -> 401", call(base, bearer, {"action": "me"}), 401)
    big = {"action": "auth_exchange", "code": "x", "verifier": "y" * 5000}
    check("anonymous big body -> 401", call(base, None, big), 401)
    codes = [call(base, None, {"action": "auth_exchange", "code": "a" * 43, "verifier": "b" * 43})[0]
             for _ in range(12)]
    check("auth_exchange is rate-limited", (200 if 429 in codes else 500, {"codes": codes}))
    pg = m.serve(page_http)

    def get(path: str) -> tuple[int, str, str]:
        try:
            with urllib.request.urlopen(pg + path, timeout=30) as r:
                return r.status, r.headers.get("Content-Type", ""), r.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.headers.get("Content-Type", ""), ""
    st, ct, body = get("/app-login?c=" + "Z" * 43)
    check("fallback page", (st, {}), pred=lambda _: "kuswise://app-login?c=" + "Z" * 43 in body
          and "<script" not in body and ct.startswith("text/html"))
    st, _, body = get("/app-login?c=%22%3E%3Cscript%3E")
    check("fallback page ignores a bad code", (st, {}), pred=lambda _: "kuswise://" not in body
          and "<script>" not in body)
    os.environ.pop("APPLE_APP_IDS", None)
    check("aasa unset -> 404", (get("/app-login?page=aasa")[0], {}), 404)
    os.environ["APPLE_APP_IDS"] = "ABCDE12345.app.kuswise.ios"
    st, ct, body = get("/app-login?page=aasa")
    check("aasa", (st, {}), pred=lambda _: ct == "application/json"
          and json.loads(body)["applinks"]["details"][0]["appIDs"] == ["ABCDE12345.app.kuswise.ios"])


if __name__ == "__main__":
    main()
