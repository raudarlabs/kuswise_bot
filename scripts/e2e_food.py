"""Run with qa_local.py only: authenticated requests, isolated Postgres."""
import json
import re
from datetime import datetime, timedelta, timezone

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import database


def main():
    with database.get_conn() as conn:
        database.init_db(conn)
        base = m.serve(app)
        uid = e.UID
        for owner in (uid, uid + 1):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done")

        def call(action, user=uid, expected=200, **kwargs):
            code, data = a.call(base, "tma " + m.init_data(user), dict(action=action, **kwargs))
            assert code == expected, (action, code)
            return data

        def save(**kwargs):
            return call("food_save", type="breakfast", **kwargs)

        items = [{"code": "rud-sirniki", "grams": 150}, {"code": "stella-free", "grams": 330}]
        assert not call("food_library")["usual"]
        for days in (2, 1):
            ids = save(items=items)["ids"]
            when = datetime.now(timezone.utc) - timedelta(days=days)
            with conn.cursor() as cur:
                cur.execute("UPDATE meals SET date=(date::date-%s)::text, eaten_at=%s "
                            "WHERE user_id=%s AND id=ANY(%s)", (days, when.isoformat(), uid, ids))
            conn.commit()
            if days == 2:
                assert not call("food_library")["usual"]
        result = call("food_library")
        assert result["usual"]["days"] == 2
        assert len(result["usual"]["items"]) == 2
        assert all(r["count"] == 2 for r in result["history"])
        assert not call("food_library", user=uid + 1)["history"]
        save(items=[items[0], {"id": ids[1], "grams": 250}], user=uid + 1, expected=400)
        assert not call("food_library", user=uid + 1)["history"]
        call("food_hide", key=result["usual"]["key"], user=uid + 1, expected=404)
        call("food_hide", key=result["usual"]["key"])
        assert not call("food_library")["usual"]
        call("meal_favourite", id=ids[0], on=True)
        assert call("food_library")["favourites"][0]["id"] == ids[0]
        new = save(items=[{"id": ids[0], "grams": 200}, {"id": ids[1], "grams": 500}])["ids"]
        assert len(new) == 2
        rows = call("food_library")["history"]
        assert {r["kcal"] for r in rows} == {400, 90}
        assert {r["grams"] for r in rows} == {200, 500}
        assert call("food_library", user=uid + 1)["usual"] is None
        # Several favourite diary entries collapse into one food card.
        call("meal_favourite", id=new[0], on=True)
        own = save(items=[items[0]], user=uid + 1)["ids"][0]
        call("meal_favourite", user=uid + 1, id=own, on=True)
        call("food_unfavourite", user=uid + 1, id=ids[0], expected=404)
        call("food_unfavourite", id=True, expected=400)
        call("food_unfavourite", id=0, expected=400)
        assert len(call("food_library")["favourites"]) == 1
        before = call("meal_get", id=ids[0])["meal"]
        call("food_unfavourite", id=new[0])
        call("food_unfavourite", id=new[0])  # retry is safe
        assert not call("food_library")["favourites"]
        assert not any(r["favourite"] for r in call("food_library")["history"])
        assert len(call("food_library", user=uid + 1)["favourites"]) == 1
        after = call("meal_get", id=ids[0])["meal"]
        assert before["kcal"] == after["kcal"] and before["id"] == after["id"]
        assert before["favourite"] is True and after["favourite"] is False
        call("food_history_hide", id=True, expected=400)
        call("food_history_hide", user=uid+1, id=new[0], expected=404)
        call("meal_favourite", id=new[0], on=True)
        call("food_history_hide", id=new[0])
        assert len(call("food_library")["history"]) == 1
        assert len(call("food_library")["favourites"]) == 1
        assert len(call("food_library", user=uid+1)["history"]) == 1
        assert call("meal_get", id=new[0])["meal"]["kcal"] == 400
        latest = save(items=[items[0]])["ids"][0]
        call("food_history_hide", id=new[0])
        assert any(r["id"] == latest and r["count"] == 1 for r in call("food_library")["history"])
        # A meal added later but for yesterday has a higher id and an older date.
        late = save(items=[items[1]], user=uid + 1)["ids"][0]
        behind = save(items=[items[1]], user=uid + 1)["ids"][0]
        with conn.cursor() as cur:
            cur.execute("UPDATE meals SET date=(date::date-1)::text WHERE id=%s", (behind,))
        conn.commit()
        card = next(r for r in call("food_library", user=uid + 1)["history"] if r["product"] == "stella-free")
        assert card["id"] == late and card["count"] == 2 and behind > late
        call("food_history_hide", user=uid + 1, id=card["id"])
        assert not any(r["product"] == "stella-free" for r in call("food_library", user=uid + 1)["history"])
        # A scanned drink keeps millilitres and can be repeated with another amount.
        third = uid + 2
        database.ensure_profile_row(conn, third)
        database.update_profile(conn, third, age=29, lang="uk", onboarding_step="done")
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT ai_raw_response FROM meals WHERE id=%s", (ids[1],))
            analysis = cur.fetchone()[0]
        analysis = json.loads(analysis) if isinstance(analysis, str) else analysis
        for key in ("catalog_id", "off_amount", "label_amount"):
            analysis.pop(key, None)
        analysis.update(dish_name="Квас", estimated_portion="250 ml", portion_unit="ml", ingredients=[])
        drink = save(items=[items[1]], user=third)["ids"][0]
        with conn.cursor() as cur:
            cur.execute("UPDATE meals SET ai_raw_response=%s, ingredients='[]', calories=100 WHERE id=%s",
                        (json.dumps(analysis), drink))
        conn.commit()
        row = call("food_library", user=third)["history"][0]
        assert (row["grams"], row["unit"], row["product"]) == (250, "ml", None), row
        save(items=[{"id": drink, "grams": 500}], user=third)
        # The same food logged again without its product code stays on one card.
        code = save(items=[items[0]], user=third)["ids"][0]
        with conn.cursor() as cur:
            cur.execute("UPDATE meals SET ai_raw_response=(ai_raw_response::jsonb - 'catalog_id')::text WHERE id=%s", (code,))
        conn.commit()
        save(items=[items[0]], user=third)
        cards = [r for r in call("food_library", user=third)["history"] if r["product"] == "rud-sirniki"]
        assert [r["count"] for r in cards] == [2], cards
        # Five kilograms is a typo: refused with the reason, nothing is saved.
        before = len(call("day", user=third)["meals"])
        refused = save(items=[{"code": "rud-sirniki", "grams": 5000}], user=third, expected=400)
        assert re.search("[а-яі]", refused.get("text") or refused.get("message") or ""), refused
        assert len(call("day", user=third)["meals"]) == before
        print("ok food shortcuts and grouped favourite removal")


if __name__ == "__main__":
    main()
