"""Portion memory and the nightly habits digest on a throwaway local
Postgres (see scripts/e2e_smoke.py). Never run against Neon.

A user logs meals through the bot, corrects one ingredient in the app,
then: the correction must be learned (ingredient + dish, corrected first in
the analysis prompt), the evening digest must pick the user, write notes
(model faked), show them on /memory and in the app, and a note the user
removes must never come back.
Usage: .venv/bin/python scripts/e2e_habits.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import e2e_app_api as a  # noqa: E402
import e2e_miniapp as m  # noqa: E402
import e2e_smoke as e  # noqa: E402

call, check, FAIL = a.call, a.check, a.FAIL


def main():
    from api import app as app_http
    from lib import cohorts, habits, personalization
    from lib.cronkit import TimeBudget
    from lib.database import get_conn, init_db
    conn = get_conn()
    init_db(conn)
    e.text("/start")
    for meal in ("омлет з двох яєць", "омлет з двох яєць", "борщ з хлібом"):  # noqa: i18n
        e.text(meal)
        for data, mid in e.buttons_since(0)[:8]:
            if "purp" in data or "skip" in data:
                e.press(data, mid)
    base = m.serve(app_http)
    auth = "tma " + m.init_data(e.UID)

    added = check("meal_add", call(base, auth, {"action": "meal_add", "text": "омлет з двох яєць"}),  # noqa: i18n
                  pred=lambda b: len(b["meal"]["items"]) == 3)
    meal = added.get("meal") or {}
    first = (meal.get("items") or [{}])[0]
    grams = [it["grams"] for it in meal.get("items") or []]
    fixed = [max(1, round(grams[0] / 2))] + grams[1:]
    check("meal_edit halves the first item", call(base, auth, {"action": "meal_edit", "id": meal.get("id"),
                                                               "grams": fixed}))
    learned = {g["label"].lower(): g for g in personalization.usual_ingredients(conn, e.UID, limit=50)}
    item = learned.get(str(first.get("name", "")).lower())
    check("ingredient learned from the correction", (200, item or {}),
          pred=lambda g: g.get("corrections") == 1 and g["grams"] < grams[0] * 0.7)
    block = personalization.aliases_prompt_block(conn, e.UID)
    check("prompt shows it, corrected", (200, {"block": block[:300]}),
          pred=lambda _: "corrected by the user" in block and str(first.get("name")) in block)

    # ---- the evening digest
    seen: list = []

    def fake_completion(**kw):
        seen.append(kw["messages"])
        return json.dumps({"notes": ["Omelette: always 2 eggs, a little oil", "Has diabetes",
                                     "Borscht with 1 slice of bread"]})
    import lib.openai_client as oc
    real = oc.chat_completion
    oc.chat_completion = fake_completion
    window = cohorts.SUMMARY_WINDOW
    cohorts.SUMMARY_WINDOW = (0, 24)        # every local hour is "evening" for this run
    try:
        who = habits.cohort(conn)
        check("cohort picks the user", (200, {"cohort": who}), pred=lambda _: any(u == e.UID for u, _d, _l in who))
        counters: dict = {}
        habits.run(conn, TimeBudget(120), counters)
        check("digest ran", (200, counters), pred=lambda c: c.get("habits_updated", 0) >= 1)
        check("cohort empty after the stamp", (200, {}), pred=lambda _: all(u != e.UID for u, _d, _l in habits.cohort(conn)))
        prompt = seen[0][1]["content"] if seen else ""
        check("prompt has meals and the correction", (200, {}),
              pred=lambda _: "MEALS" in prompt and "  →  " in prompt and "borscht" in prompt.lower())
        notes = [n["text"] for n in habits.notes(conn, e.UID)]
        check("notes saved, health dropped", (200, {"notes": notes}),
              pred=lambda _: len(notes) == 2 and not any("diabetes" in n for n in notes))
        check("notes in the analysis prompt", (200, {}),
              pred=lambda _: "habit: Omelette" in personalization.aliases_prompt_block(conn, e.UID))
        mem = check("memory_list shows habits", call(base, auth, {"action": "memory_list"}),
                    pred=lambda b: sum(f["kind"] == "habit" for f in b["facts"]) == 2)
        hid = next((f["id"] for f in mem.get("facts", []) if f["kind"] == "habit"), 0)
        check("memory_delete a habit", call(base, auth, {"action": "memory_delete", "id": hid}))
        check("removed habit gone", call(base, auth, {"action": "memory_list"}),
              pred=lambda b: sum(f["kind"] == "habit" for f in b["facts"]) == 1)
        with conn.cursor() as cur:   # a second run the same day: the 1/day quota would refuse it
            cur.execute("DELETE FROM usage_quota WHERE user_id = %s", (e.UID,))
        conn.commit()
        out = habits.digest_user(conn, e.UID, who[0][1] if who else "", "uk")
        prompt2 = seen[-1][1]["content"] if seen else ""
        notes2 = [n["text"] for n in habits.notes(conn, e.UID)]
        check("removed note is never written again", (200, {"out": out, "notes": notes2}),
              pred=lambda _: "Omelette: always 2 eggs, a little oil" not in notes2
              and "REMOVED" in prompt2 and "Omelette" in prompt2.split("REMOVED")[1][:400])
        sent_before = len(e.SENT)
        e.text("/memory")
        card = " ".join(str(x.get("payload", {}).get("text", "")) for x in e.SENT[sent_before:])
        check("/memory card shows notes and portions", (200, {"card": card[:200]}),
              pred=lambda _: "Кусь помітив" in card or "Kus noticed" in card)  # noqa: i18n
    finally:
        oc.chat_completion = real
        cohorts.SUMMARY_WINDOW = window
    conn.close()
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err)
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
