"""Run with qa_local.py only: authenticated requests, isolated Postgres."""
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
        print("ok food shortcuts")


if __name__ == "__main__":
    main()
