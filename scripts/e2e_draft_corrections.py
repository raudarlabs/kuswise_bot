"""Hand edits of a draft are remembered as corrections (lib/meal_drafts.py
``edit_base``), on a throwaway local Postgres with the model faked.

Cases: grams edit then save, two edits then save (one correction), a
nutrition edit, no edit, a meal-type change only, an edit then discard,
an edit then autosave, an edit then a fix in words (the edit is recorded
before the fix's own correction, nothing twice on save).
Usage: .venv/bin/python scripts/e2e_draft_corrections.py "<local DATABASE_URL>"
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import e2e_app_api as a  # noqa: E402
import e2e_miniapp as m  # noqa: E402
import e2e_smoke as e  # noqa: E402

call, check, FAIL = a.call, a.check, a.FAIL


def ok(name, cond, detail=""):
    check(name, (200, {"detail": str(detail)[:200]}), pred=lambda _: bool(cond))


def main():
    from api import app as app_http
    from lib import meal_drafts
    from lib.database import get_conn, init_db
    conn = get_conn()
    init_db(conn)
    uid = e.UID
    e.text("/start")

    def q(sql, *p):
        with conn.cursor() as cur:
            cur.execute(sql, p)
            r = cur.fetchall()
        conn.commit()
        return r

    def corrections():
        return q("SELECT source, original_json, corrected_json FROM corrections WHERE user_id = %s ORDER BY id", uid)

    base = m.serve(app_http)
    tma = "tma " + m.init_data(uid)

    def draft():
        b = call(base, tma, {"action": "meal_add", "text": "борщ з хлібом", "draft": True})[1]  # noqa: i18n
        mid = b["meal"]["id"]
        items = call(base, tma, {"action": "meal_get", "id": mid})[1]["meal"]["items"]
        return mid, [int(x["grams"]) for x in items]

    def grams_of(js):
        return [round(float(i.get("estimated_grams") or 0)) for i in json.loads(js).get("ingredients") or []]

    # 1. grams edit, then save: one manual correction, model grams -> saved grams
    n0 = len(corrections())
    mid, g = draft()
    half = [max(1, x // 2) for x in g]
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": half})
    ok("edit alone records nothing yet", len(corrections()) == n0)
    call(base, tma, {"action": "meal_confirm", "id": mid})
    c = corrections()[n0:]
    ok("grams edit -> one correction on save", len(c) == 1 and c[0][0] == "manual", c)
    ok("original is the model's grams, corrected the saved ones",
       c and grams_of(c[0][1]) == g and grams_of(c[0][2]) == half, c and (grams_of(c[0][1]), grams_of(c[0][2])))
    ok("no questions stored in a correction", c and "asks" not in json.loads(c[0][1]))
    alias = q("SELECT corrections, sample_count FROM user_food_aliases WHERE user_id = %s", uid)
    ok("dish learned once, as a correction", alias and alias[0][0] == 1 and alias[0][1] == 1, alias)

    # 2. two edits, then save: still one correction, first -> last
    n0 = len(corrections())
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 2 for x in g]})
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 3 for x in g]})
    call(base, tma, {"action": "meal_confirm", "id": mid})
    c = corrections()[n0:]
    ok("two edits -> one correction", len(c) == 1 and grams_of(c[0][1]) == g
       and grams_of(c[0][2]) == [x * 3 for x in g], c and (grams_of(c[0][1]), grams_of(c[0][2])))

    # 3. nutrition edit
    n0 = len(corrections())
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "nutrition": {
        "kcal": 333, "protein": 10, "fat": 12, "carbs": 40}})
    call(base, tma, {"action": "meal_confirm", "id": mid})
    c = corrections()[n0:]
    ok("nutrition edit -> one correction", len(c) == 1
       and round(json.loads(c[0][2])["nutrition"]["calories"]) == 333, c)

    # 4. no edit; 5. meal type only; 6. edit back to the same grams
    n0 = len(corrections())
    mid, g = draft()
    call(base, tma, {"action": "meal_confirm", "id": mid})
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "type": "dinner"})
    call(base, tma, {"action": "meal_confirm", "id": mid})
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 2 for x in g]})
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": g})
    call(base, tma, {"action": "meal_confirm", "id": mid})
    ok("no edit, type only, edit undone -> nothing", len(corrections()) == n0, corrections()[n0:])

    # 7. edit then discard
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 2 for x in g]})
    call(base, tma, {"action": "meal_delete", "id": mid})
    ok("edit then discard -> nothing", len(corrections()) == n0, corrections()[n0:])

    # 8. edit then autosave
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 2 for x in g]})
    saved = meal_drafts.save_all_open(conn, uid)
    c = corrections()[n0:]
    ok("edit then autosave -> one correction", saved and len(c) == 1 and grams_of(c[0][2]) == [x * 2 for x in g], c)

    # 9. edit, then a fix in words: the edit first (model -> edited), then the fix
    n0 = len(corrections())
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 2 for x in g]})
    call(base, tma, {"action": "meal_fix", "id": mid, "text": "без хліба"})  # noqa: i18n
    c = corrections()[n0:]
    ok("edit is recorded before the fix's correction", len(c) == 2 and c[0][0] == "manual"
       and grams_of(c[0][1]) == g and grams_of(c[0][2]) == [x * 2 for x in g], [(s, grams_of(o), grams_of(n)) for s, o, n in c])
    call(base, tma, {"action": "meal_confirm", "id": mid})
    ok("nothing more on save after the fix", len(corrections()) == n0 + 2, len(corrections()) - n0)

    # 10. an ingredient at 0 g and back: the calories come back, no correction
    n0 = len(corrections())
    mid, g = draft()
    kcal0 = call(base, tma, {"action": "meal_get", "id": mid})[1]["meal"]["kcal"]
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [0] + g[1:]})
    back = call(base, tma, {"action": "meal_edit", "id": mid, "grams": g})[1]["meal"]["kcal"]
    ok("0 g and back restores the calories", abs(back - kcal0) <= 2, (kcal0, back))
    call(base, tma, {"action": "meal_confirm", "id": mid})
    ok("0 g and back is no correction", len(corrections()) == n0, corrections()[n0:])

    # 11. edit, a fix in words that fails, another edit, save: one correction
    from unittest.mock import patch
    from lib.handlers import diary as dh
    n0 = len(corrections())
    mid, g = draft()
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 2 for x in g]})
    with patch.object(dh, "analyze_text", side_effect=RuntimeError("model down")):
        call(base, tma, {"action": "meal_fix", "id": mid, "text": "без хліба"})  # noqa: i18n
    e.ERRORS[:] = [x for x in e.ERRORS if x.get("event") != "diary_fix_failed"]
    call(base, tma, {"action": "meal_edit", "id": mid, "grams": [x * 3 for x in g]})
    call(base, tma, {"action": "meal_confirm", "id": mid})
    c = corrections()[n0:]
    ok("edit, failed fix, edit -> one correction", len(c) == 1 and grams_of(c[0][1]) == g
       and grams_of(c[0][2]) == [x * 3 for x in g], [(s, grams_of(o), grams_of(n)) for s, o, n in c])

    conn.close()
    print(f"\nbackend errors: {len(e.ERRORS)}")
    for err in e.ERRORS[:10]:
        print("  ", err)
    print("FAILED:", FAIL or "none")
    if FAIL or e.ERRORS:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
