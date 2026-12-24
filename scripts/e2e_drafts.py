"""Meal drafts (lib/meal_drafts.py) end to end on a throwaway local Postgres
(see scripts/e2e_smoke.py: Telegram and OpenAI are faked). Never Neon.

Chat: a meal becomes a draft card (not counted), a question's answer
changes the numbers, «ще …» patches the draft, «Записати» saves it and the
card becomes the short saved card, the next meal saves an open draft,
«Не записувати» discards, the 10-minute auto-save, quick logging.
App: meal_add {draft: true}, the day list, meal_answer / meal_edit /
meal_fix on a draft, meal_confirm (twice), meal_delete, settings.
Usage: .venv/bin/python scripts/e2e_drafts.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import e2e_app_api as a  # noqa: E402
import e2e_miniapp as m  # noqa: E402
import e2e_smoke as e  # noqa: E402

call, check, FAIL = a.call, a.check, a.FAIL

ASKS = [
    {"id": "fat", "question": "На чому смажили?", "options": [  # noqa: i18n
        {"id": "oil", "label": "Олія", "ingredient": "олія", "grams": 10, "calories": 90,  # noqa: i18n
         "protein_g": 0, "carbs_g": 0, "fat_g": 10, "fiber_g": 0, "sugar_g": 0},
        {"id": "none", "label": "Без олії", "calories": 0}]},  # noqa: i18n
    {"id": "portion", "question": "Порція?", "options": [  # noqa: i18n
        {"id": "less", "label": "Менша", "scale": 0.75},  # noqa: i18n
        {"id": "same", "label": "Як на фото", "scale": 1},  # noqa: i18n
        {"id": "more", "label": "Більша", "scale": 1.3}]},  # noqa: i18n
    {"id": "third", "question": "Too many", "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]},
]
# The owner's bug (22.12): «сир», "which cheese?" answered with an added
# amount the old way, and with "replaces" the new way.
CHEESE = {"is_food": True, "dish_name": "Сир", "description": "Сир",  # noqa: i18n
          "estimated_portion": "~100 г, умовно прийнята порція",  # noqa: i18n
          "ingredients": [{"name": "Сир невизначеного виду", "estimated_grams": 100, "estimated_calories": 330}],  # noqa: i18n
          "nutrition": {"calories": 330, "protein_g": 25, "carbs_g": 1, "fat_g": 25, "fiber_g": 0, "sugar_g": 1},
          "glycemic_index": {"level": "low", "note": "-"}, "confidence": 0.6}


def cheese_asks(new_form: bool) -> list:
    rep = {"replaces": "Сир невизначеного виду"} if new_form else {}  # noqa: i18n
    return [{"id": "kind", "question": "Який сир?", "options": [  # noqa: i18n
        {"id": "cottage", "label": "Кисломолочний", **rep, "ingredient": "кисломолочний сир", "grams": 100,  # noqa: i18n
         "calories": 120, "protein_g": 17, "carbs_g": 3, "fat_g": 5, "fiber_g": 0, "sugar_g": 3},
        {"id": "hard", "label": "Твердий", **rep, "ingredient": "твердий сир", "grams": 100,  # noqa: i18n
         "calories": 360, "protein_g": 25, "carbs_g": 0, "fat_g": 29, "fiber_g": 0, "sugar_g": 0}]}]


CHEESE_FORM = {"new": False}
_orig_create = e._Completions.create


def _create(self, **kw):
    every = json.dumps(kw.get("messages"), ensure_ascii=False, default=str)
    user = " ".join(str(x.get("content")) for x in kw.get("messages") or [] if x.get("role") == "user").lower()
    if "QUESTIONS THAT CHANGE THE NUMBERS" in every and re.search(r"\bсир\b", user):  # noqa: i18n
        e.OPENAI_CALLS.append("asks")
        return e._Completion(json.dumps({**CHEESE, "asks": cheese_asks(CHEESE_FORM["new"])}, ensure_ascii=False))
    if "QUESTIONS THAT CHANGE THE NUMBERS" in every:
        e.OPENAI_CALLS.append("asks")
        return e._Completion(json.dumps({**e.ANALYSIS, "asks": ASKS}))
    return _orig_create(self, **kw)


e._Completions.create = _create


def last_markup():
    for s in reversed(e.SENT):
        rm = (s["payload"] or {}).get("reply_markup")
        if isinstance(rm, str):
            rm = json.loads(rm)
        if isinstance(rm, dict) and rm.get("inline_keyboard"):
            return s, [b["callback_data"] for row in rm["inline_keyboard"] for b in row if b.get("callback_data")]
    return None, []


def last_text():
    for s in reversed(e.SENT):
        t = (s["payload"] or {}).get("text")
        if t:
            return t
    return ""


def q(conn, sql, *p):
    with conn.cursor() as cur:
        cur.execute(sql, p)
        r = cur.fetchone()
    conn.commit()
    return r


def ok(name, cond, detail=""):
    check(name, (200, {"detail": str(detail)[:160]}), pred=lambda _: bool(cond))


def main():
    from api import app as app_http
    from lib import meal_drafts
    from lib.database import get_conn, init_db
    conn = get_conn()
    init_db(conn)
    uid = e.UID
    e.text("/start")
    meals = lambda: q(conn, "SELECT COUNT(*) FROM meals WHERE user_id = %s", uid)[0]  # noqa: E731
    day_kcal = lambda: float(q(conn, "SELECT COALESCE(SUM(total_calories),0) FROM daily_logs WHERE user_id = %s",  # noqa: E731
                               uid)[0])

    # ---- chat: draft, answer, addition, save
    e.text("борщ з хлібом")  # noqa: i18n
    for data, mid in e.buttons_since(0)[:8]:
        if "purp" in data or ":p:" in data:
            e.press(data, mid)
            break
    d1 = meal_drafts.newest_open(conn, uid)
    ok("a draft, not a meal", d1 and meals() == 0 and day_kcal() == 0, (d1 or {}).get("id"))
    did = int(d1["id"]) if d1 else 0
    from unittest.mock import patch
    with patch.object(meal_drafts, "photo_of", side_effect=RuntimeError("interrupted")):
        try:
            meal_drafts.confirm(conn, uid, did)
        except RuntimeError as exc:
            assert str(exc) == "interrupted"
        else:
            raise AssertionError("failure point not reached")
    ok("interrupted save rolls back meal and totals",
       meals() == 0 and day_kcal() == 0 and meal_drafts.get(conn, uid, did)["status"] == "open")
    card = int(d1.get("card_message_id") or 0) if d1 else 0
    ok("draft card text", any("Чернетка" in (s["payload"].get("text") or "") for s in e.SENT), last_text()[:80])  # noqa: i18n
    ok("at most two questions kept", len(d1["analysis"].get("asks") or []) == 2 if d1 else False)
    datas = [b for s in e.SENT[-6:] for b in re.findall(r'"callback_data": "([^"]+)"', json.dumps(s["payload"]))]
    ok("draft buttons", f"md:ok:{did}" in datas and f"md:a:{did}:0:0" in datas and f"md:del:{did}" in datas, datas)
    e.press(f"md:a:{did}:0:0", card)
    a1 = meal_drafts.get(conn, uid, did)["analysis"]
    ok("oil answer adds 90 kcal", round(a1["nutrition"]["calories"]) == 510, a1["nutrition"]["calories"])
    e.press(f"md:a:{did}:0:1", card)
    ok("a question answers once", round(meal_drafts.get(conn, uid, did)["analysis"]["nutrition"]["calories"]) == 510)
    e.press(f"md:a:{did}:1:2", card)
    ok("portion scale x1.3", round(meal_drafts.get(conn, uid, did)["analysis"]["nutrition"]["calories"]) == 663)
    n = len(e.SENT)
    e.text("ще скибка хліба")  # noqa: i18n
    d1b = meal_drafts.get(conn, uid, did)
    ok("«ще …» patches the draft, no new one", d1b and d1b["status"] == "open" and len(meal_drafts.open_drafts(conn, uid)) == 1
       and meals() == 0, len(meal_drafts.open_drafts(conn, uid)))
    ok("fix clears the questions", not meal_drafts.open_asks(d1b["analysis"]))
    ok("new draft card sent", any("Чернетка" in (s["payload"].get("text") or "") for s in e.SENT[n:]))  # noqa: i18n
    card = int(d1b["card_message_id"])
    n = len(e.SENT)
    e.press(f"md:ok:{did}", card)
    ok("saved: one meal, counted", meals() == 1 and day_kcal() == 420, (meals(), day_kcal()))
    edits = [s for s in e.SENT[n:] if s["method"] == "editMessageText"]
    ok("card became the saved card", edits and "Записано" in edits[-1]["payload"].get("text", ""),  # noqa: i18n
       [s["method"] for s in e.SENT[n:]])
    saved_btns = re.findall(r'"callback_data": "([^"]+)"', json.dumps(edits[-1]["payload"])) if edits else []
    mid1 = q(conn, "SELECT MAX(id) FROM meals WHERE user_id = %s", uid)[0]
    ok("saved card: fix + earlier only", f"meal:fix:{mid1}" in saved_btns and f"meal:when:{mid1}:open" in saved_btns
       and not any(b.startswith("wb:d:") or b.startswith(f"meal:del:{mid1}") for b in saved_btns), saved_btns)
    ok("draft remembers its meal", meal_drafts.get(conn, uid, did)["saved_meal_id"] == mid1)
    e.press(f"md:ok:{did}", card)
    ok("tap again: still one meal", meals() == 1)
    n = len(e.SENT)
    e.press(f"meal:when:{mid1}:open", card)
    ok("🕐 opens the when row", any("meal:when:%s:30m" % mid1 in json.dumps(s["payload"]) for s in e.SENT[n:]))

    # ---- the next meal saves an open draft; discard
    e.text("омлет з двох яєць")  # noqa: i18n
    d2 = meal_drafts.newest_open(conn, uid)
    n = len(e.SENT)
    e.text("гречка з котлетою")  # noqa: i18n
    ok("next meal saved the open draft", meal_drafts.get(conn, uid, int(d2["id"]))["status"] == "saved" and meals() == 2)
    ok("…and its card says so", any("автоматично" in (s["payload"].get("text") or "") for s in e.SENT[n:]))  # noqa: i18n
    d3 = meal_drafts.newest_open(conn, uid)
    e.press(f"md:del:{int(d3['id'])}", int(d3["card_message_id"] or 0))
    ok("discarded: gone, not counted", meal_drafts.get(conn, uid, int(d3["id"])) is None and meals() == 2)
    e.press(f"md:ok:{int(d3['id'])}", int(d3["card_message_id"] or 0))
    ok("save after discard does nothing", meals() == 2)

    # ---- the 10-minute auto-save
    e.text("салат цезар")  # noqa: i18n
    d4 = meal_drafts.newest_open(conn, uid)
    ok("not due yet", meal_drafts.save_due_everywhere(conn) == 0 and meals() == 2)
    with conn.cursor() as cur:
        cur.execute("UPDATE meal_drafts SET updated_at = now() - INTERVAL '11 minutes' WHERE id = %s", (d4["id"],))
    conn.commit()
    from lib import scheduler
    job = scheduler.Job(id=0, kind=meal_drafts.AUTOSAVE_KIND, user_id=uid, due_at=None,
                        payload={"draft_id": int(d4["id"])})
    meal_drafts._autosave_job(conn, job)
    ok("auto-saved after 10 minutes", meal_drafts.get(conn, uid, int(d4["id"]))["status"] == "saved" and meals() == 3)
    ok("scheduler knows the job kind", scheduler.get_handler(meal_drafts.AUTOSAVE_KIND) is not None)

    # ---- "fix" button on a draft, then words
    e.text("каша вівсяна")  # noqa: i18n
    d5 = meal_drafts.newest_open(conn, uid)
    e.press(f"md:fix:{int(d5['id'])}", int(d5["card_message_id"] or 0))
    e.text("там було 200 г")  # noqa: i18n
    ok("✏️ then words fixes the draft", meal_drafts.get(conn, uid, int(d5["id"]))["status"] == "open"
       and len(meal_drafts.open_drafts(conn, uid)) == 1 and meals() == 3)
    e.press(f"md:ok:{int(d5['id'])}", int(meal_drafts.get(conn, uid, int(d5["id"]))["card_message_id"] or 0))

    # ---- words about the open draft never save it (the owner's report, 24.12)
    for words in ("це не індичка, це курка", "менше хліба", "я зʼїв половину"):  # noqa: i18n
        e.text("борщ з хлібом")  # noqa: i18n
        d6 = meal_drafts.newest_open(conn, uid)
        before = meals()
        e.text(words)
        ok(f"«{words}» corrects the draft and saves nothing",
           meal_drafts.get(conn, uid, int(d6["id"]))["status"] == "open"
           and len(meal_drafts.open_drafts(conn, uid)) == 1 and meals() == before, (before, meals()))
        e.press(f"md:del:{int(d6['id'])}", int(meal_drafts.get(conn, uid, int(d6["id"]))["card_message_id"] or 0))

    # ---- quick logging
    n = len(e.SENT)
    e.text("/profile")
    e.press("prof:sec:talk", e._mid[0])  # quick logging lives in "reminders and chat"
    ok("/profile has the quick-log button", any("md:quick:1" in json.dumps(s["payload"]) for s in e.SENT[n:]))
    e.press("md:quick:1", 1)
    ok("quick logging on", meal_drafts.quick_log(conn, uid))
    before = meals()
    e.text("яблуко")  # noqa: i18n
    ok("quick logging saves at once", meals() == before + 1 and not meal_drafts.open_drafts(conn, uid))
    e.press("md:quick:0", 1)
    ok("quick logging off", not meal_drafts.quick_log(conn, uid))

    # ---- app
    base = m.serve(app_http)
    tma = "tma " + m.init_data(uid)
    day0 = call(base, tma, {"action": "day"})[1]
    add = check("meal_add draft", call(base, tma, {"action": "meal_add", "text": "борщ з хлібом", "draft": True}),  # noqa: i18n
                pred=lambda b: b["meal"]["draft"] is True and b["meal"]["id"] < 0
                and [x["id"] for x in b["asks"]] == ["fat", "portion"] and b["asks"][0]["options"][0] == {
                    "id": "oil", "label": "Олія"})  # noqa: i18n
    dmid = (add.get("meal") or {}).get("id", 0)
    check("fractional draft id rejected", call(base, tma, {"action": "meal_delete", "id": dmid - 0.2}), 400)
    check("day lists the draft, totals unchanged", call(base, tma, {"action": "day"}),
          pred=lambda b: any(x["id"] == dmid and x["draft"] for x in b["meals"])
          and b["totals"]["kcal"] == day0["totals"]["kcal"])
    check("meal_get draft", call(base, tma, {"action": "meal_get", "id": dmid}), pred=lambda b: b["meal"]["draft"])
    check("meal_answer oil", call(base, tma, {"action": "meal_answer", "id": dmid, "ask": "fat", "value": "oil"}),
          pred=lambda b: b["meal"]["kcal"] == 510 and [x["id"] for x in b["asks"]] == ["portion"])
    check("meal_answer unknown -> 400", call(base, tma, {"action": "meal_answer", "id": dmid, "ask": "fat",
                                                         "value": "oil"}), 400)
    check("meal_answer old code on a draft -> 400", call(base, tma, {"action": "meal_answer", "id": dmid,
                                                                     "ask": "hc", "value": "oil"}), 400)
    check("meal_edit grams on a draft", call(base, tma, {"action": "meal_edit", "id": dmid, "grams": [350, 60, 20, 10]}),
          pred=lambda b: b["meal"]["draft"] and b["meal"]["kcal"] > 0)
    check("meal_fix on a draft", call(base, tma, {"action": "meal_fix", "id": dmid, "text": "без хліба"}),  # noqa: i18n
          pred=lambda b: b["meal"]["draft"] and b["asks"] == [])
    conf = check("meal_confirm", call(base, tma, {"action": "meal_confirm", "id": dmid}),
                 pred=lambda b: b["meal"]["id"] > 0 and b["meal"]["draft"] is False)
    from lib.database import get_conn as _gc
    _c = _gc()
    with _c.cursor() as _cur:
        _cur.execute("SELECT payload FROM scheduled_jobs WHERE kind = 'wellbeing.ask' AND status = 'pending'")
        _ids = [int(x) for (pl,) in _cur.fetchall()
                for x in ((pl if isinstance(pl, dict) else json.loads(pl)).get("meal_ids") or [])]
    _c.close()
    check("confirmed app draft plans the wellbeing question", (200, {"ids": _ids}),
          pred=lambda b: (conf.get("meal") or {}).get("id") in _ids)
    check("meal_confirm again: the same meal", call(base, tma, {"action": "meal_confirm", "id": dmid}),
          pred=lambda b: b["meal"]["id"] == (conf.get("meal") or {}).get("id"))
    check("day counts it now", call(base, tma, {"action": "day"}),
          pred=lambda b: b["totals"]["kcal"] == day0["totals"]["kcal"] + 420 and not any(x["draft"] for x in b["meals"]))
    for new_form in (False, True):
        CHEESE_FORM["new"] = new_form
        how = "replaces" if new_form else "old add form"
        d = call(base, tma, {"action": "meal_add", "text": "сир", "draft": True})[1]  # noqa: i18n
        cid = (d.get("meal") or {}).get("id", 0)
        check(f"cheese draft asks which kind ({how})", (200, d),
              pred=lambda b: [x["id"] for x in b.get("asks") or []] == ["kind"])
        check(f"answering the kind replaces the cheese ({how})",
              call(base, tma, {"action": "meal_answer", "id": cid, "ask": "kind", "value": "cottage"}),
              pred=lambda b: b["meal"]["kcal"] == 120 and len(b["meal"]["items"]) == 1
              and b["meal"]["portion"] == "~100 г")  # noqa: i18n
        check(f"the same answer again changes nothing ({how})",
              call(base, tma, {"action": "meal_answer", "id": cid, "ask": "kind", "value": "cottage"}), 400)
        check(f"meal_get shows one cheese ({how})", call(base, tma, {"action": "meal_get", "id": cid}),
              pred=lambda b: b["meal"]["kcal"] == 120 and len(b["meal"]["items"]) == 1)
        call(base, tma, {"action": "meal_delete", "id": cid})
    # The app now sends typed grams (meal_edit) right before an answer.
    CHEESE_FORM["new"] = True
    d = call(base, tma, {"action": "meal_add", "text": "сир", "draft": True})[1]  # noqa: i18n
    cid = (d.get("meal") or {}).get("id", 0)
    check("typed grams on the cheese", call(base, tma, {"action": "meal_edit", "id": cid, "grams": [200]}),
          pred=lambda b: b["meal"]["portion"] == "~200 г")  # noqa: i18n
    check("the kind keeps the typed grams", call(base, tma, {"action": "meal_answer", "id": cid, "ask": "kind",
                                                              "value": "cottage"}),
          pred=lambda b: b["meal"]["kcal"] == 240 and [i["grams"] for i in b["meal"]["items"]] == [200]
          and b["meal"]["portion"] == "~200 г")  # noqa: i18n
    call(base, tma, {"action": "meal_delete", "id": cid})
    CHEESE_FORM["new"] = False
    d = call(base, tma, {"action": "meal_add", "text": "борщ з хлібом", "draft": True})[1]  # noqa: i18n
    bid = (d.get("meal") or {}).get("id", 0)
    g0 = [i["grams"] for i in d["meal"]["items"]]
    call(base, tma, {"action": "meal_edit", "id": bid, "grams": [x * 2 for x in g0]})
    check("typed grams, then a bigger portion: scaled once, portion line follows",
          call(base, tma, {"action": "meal_answer", "id": bid, "ask": "portion", "value": "more"}),
          pred=lambda b: b["meal"]["kcal"] == round(420 * 2 * 1.3)
          and b["meal"]["portion"].startswith(f"~{sum(i['grams'] for i in b['meal']['items'])} "))
    call(base, tma, {"action": "meal_delete", "id": bid})

    # A change made from an older state of the draft is not written over a newer one.
    d = call(base, tma, {"action": "meal_add", "text": "борщ з хлібом", "draft": True})[1]  # noqa: i18n
    sid = -int((d.get("meal") or {}).get("id", 0))
    stale = meal_drafts.get(conn, uid, sid)
    check("answer to the draft", call(base, tma, {"action": "meal_answer", "id": -sid, "ask": "fat", "value": "oil"}),
          pred=lambda b: b["meal"]["kcal"] == 510)
    late = meal_drafts.apply_option(stale["analysis"], "portion", "more")
    ok("a change from the older state is refused",
       meal_drafts.update(conn, uid, sid, late, since=stale["updated_at"]) is False
       and round(meal_drafts.get(conn, uid, sid)["analysis"]["nutrition"]["calories"]) == 510)
    check("order: oil then bigger", call(base, tma, {"action": "meal_answer", "id": -sid, "ask": "portion",
                                                     "value": "more"}), pred=lambda b: b["meal"]["kcal"] == 663)
    saved = call(base, tma, {"action": "meal_confirm", "id": -sid})[1]
    smid = (saved.get("meal") or {}).get("id", 0)
    ok("answer after the save is refused", meal_drafts.update(conn, uid, sid, late) is False)
    kcal0 = (saved.get("meal") or {}).get("kcal", 0)
    check("hidden oil on a saved meal", call(base, tma, {"action": "meal_answer", "id": smid, "ask": "hc", "value": "oil"}))
    check("hidden oil again -> 400", call(base, tma, {"action": "meal_answer", "id": smid, "ask": "hc", "value": "oil"}), 400)
    check("hidden oil counted once", call(base, tma, {"action": "meal_get", "id": smid}),
          pred=lambda b: b["meal"]["kcal"] == kcal0 + 90)
    call(base, tma, {"action": "meal_delete", "id": smid})
    add2 = call(base, tma, {"action": "meal_add", "text": "омлет", "draft": True})[1]  # noqa: i18n
    check("meal_delete a draft", call(base, tma, {"action": "meal_delete", "id": add2["meal"]["id"]}))
    check("…gone", call(base, tma, {"action": "meal_get", "id": add2["meal"]["id"]}), 404)
    check("meal_add without draft flag saves at once (older app)",
          call(base, tma, {"action": "meal_add", "text": "омлет"}),  # noqa: i18n
          pred=lambda b: b["meal"]["id"] > 0 and b["meal"]["draft"] is False)
    check("settings: quick_log + wellbeing_delay in me", call(base, tma, {"action": "me"}),
          pred=lambda b: b["settings"]["quick_log"] is False and b["settings"]["wellbeing_delay"] in (15, 60, 120, 0))
    check("settings_set quick_log", call(base, tma, {"action": "settings_set", "quick_log": True}),
          pred=lambda b: b["quick_log"] is True)
    check("quick_log: draft flag ignored, saved", call(base, tma, {"action": "meal_add", "text": "омлет",  # noqa: i18n
                                                                   "draft": True}),
          pred=lambda b: b["meal"]["draft"] is False and b["meal"]["id"] > 0)
    call(base, tma, {"action": "settings_set", "quick_log": False})
    check("settings_set wellbeing_delay 15", call(base, tma, {"action": "settings_set", "wellbeing_delay": 15}),
          pred=lambda b: b["wellbeing_delay"] == 15)
    check("settings_set wellbeing_delay 0 = off", call(base, tma, {"action": "settings_set", "wellbeing_delay": 0}),
          pred=lambda b: b["wellbeing_delay"] == 0)
    check("settings_set wellbeing_delay 7 -> 400", call(base, tma, {"action": "settings_set", "wellbeing_delay": 7}), 400)
    call(base, tma, {"action": "meal_add", "text": "омлет", "draft": True})  # noqa: i18n
    # Confirm a yesterday draft from six independent connections. A concurrent
    # tap must return the same saved meal, never a transient "not found".
    from concurrent.futures import ThreadPoolExecutor
    from datetime import date, timedelta
    from threading import Barrier
    yesterday = (date.fromisoformat(day0["date"]) - timedelta(days=1)).isoformat()
    race_id = meal_drafts.create(conn, uid, {"dish_name": "race", "nutrition": {"calories": 123}},
                                  "{}", source="app", meal_type="lunch")
    q(conn, "UPDATE meal_drafts SET created_at = now() - interval '24 hours' WHERE id = %s RETURNING id",
      race_id)
    before, kcal_before = meals(), day_kcal()
    barrier = Barrier(6)

    def concurrent_save(_):
        c = get_conn()
        try:
            barrier.wait(timeout=10)
            return meal_drafts.confirm(c, uid, race_id)
        finally:
            c.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(concurrent_save, range(6)))
    ok("parallel taps return the same meal",
       all(results) and len({r["meal_id"] for r in results}) == 1
       and sum(not r["already"] for r in results) == 1)
    ok("parallel taps count once", meals() == before + 1 and round(day_kcal() - kcal_before) == 123)
    ok("previous day and explicit type survive save", q(
        conn, "SELECT date, meal_type FROM meals WHERE id = %s", results[0]["meal_id"]) == (yesterday, "lunch"))
    # First entry just before local midnight, confirmed on another date.
    from lib.database import get_streak
    other = uid + 17
    e.text("/start", uid=other)
    late_id = meal_drafts.create(conn, other, {"description": "late", "nutrition": {"calories": 123}},
                                 "{}", source="app")
    q(conn, "UPDATE meal_drafts SET created_at='2024-02-29 21:58:00+00' WHERE id=%s RETURNING id", late_id)
    late = meal_drafts.confirm(conn, other, late_id, {"tz": "Europe/Kyiv"})
    ok("late first entry and streak agree on leap day",
       q(conn, "SELECT date FROM meals WHERE id=%s", late["meal_id"])[0] == "2024-02-29"
       and get_streak(conn, other)["last_log_date"] == "2024-02-29")
    check("account_delete removes drafts", call(base, tma, {"action": "account_delete", "confirm": "DELETE"}))
    ok("no drafts left", q(conn, "SELECT COUNT(*) FROM meal_drafts WHERE user_id = %s", uid)[0] == 0)

    conn.close()
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err)
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
