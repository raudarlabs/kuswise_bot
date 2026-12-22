"""A repeated request after a lost answer saves nothing twice (lib/app_once.py).
Run with qa_local.py only."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import app_api, app_once, database, meal_photos, off


def main():
    os.environ["FEATURES"] += ",quota_ledger=on"
    with database.get_conn() as conn:
        database.init_db(conn)
        base = m.serve(app)
        uid = e.UID
        for owner in (uid, uid + 1):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done")

        def call(action, user=uid, expected=200, **kwargs):
            code, data = a.call(base, "tma " + m.init_data(user), dict(action=action, **kwargs))
            assert code == expected, (action, code, data)
            return data

        def meals(user=uid):
            n = conn.execute("SELECT count(*) FROM meals WHERE user_id=%s", (user,)).fetchone()[0]
            conn.commit()
            return n

        one = call("water_add", ml=250, operation_id="w1")
        assert one["water_ml"] == 250
        assert call("water_add", ml=250, operation_id="w1") == one
        assert call("water_add", ml=250, operation_id="w2")["water_ml"] == 500
        assert call("water_add", ml=250)["water_ml"] == 750        # an older app sends no id
        assert call("water_add", user=uid + 1, ml=250, operation_id="w1")["water_ml"] == 250
        call("water_add", ml=1, operation_id="bad", expected=400)
        assert call("water_add", ml=250, operation_id="bad")["water_ml"] == 1000
        call("water_add", ml=250, operation_id="no spaces", expected=400)
        call("water_add", ml=250, operation_id=7, expected=400)
        print("ok water once per operation")

        item = [{"code": "rud-sirniki", "grams": 150}]
        first = call("food_save", type="lunch", items=item, operation_id="f1")
        assert call("food_save", type="lunch", items=item, operation_id="f1") == first and meals() == 1
        again = call("meal_relog", id=first["ids"][0], operation_id="r1")
        assert call("meal_relog", id=first["ids"][0], operation_id="r1")["meal"]["id"] == again["meal"]["id"]
        assert meals() == 2
        product = {"code": "4820000000000", "name": "Йогурт", "brand": "", "kcal_100g": 60, "protein_100g": 3,
                   "carbs_100g": 8, "fat_100g": 2, "fiber_100g": 0, "sugar_100g": 7, "serving_g": 100}
        from lib import app_api_more
        with patch.object(app_api_more, "_lookup", return_value=(product, None)), \
                patch.object(off, "product_to_analysis", return_value={
                    "dish_name": "Йогурт", "description": "Йогурт", "ingredients": [],
                    "nutrition": {"calories": 60, "protein_g": 3, "carbs_g": 8, "fat_g": 2,
                                  "fiber_g": 0, "sugar_g": 7}}):
            code = call("barcode_log", ean="4820000000000", grams=100, operation_id="b1")
            assert call("barcode_log", ean="4820000000000", grams=100, operation_id="b1") == code
        assert meals() == 3
        print("ok food, eat it again and barcode")

        # Saved, then the server broke: nothing of the attempt may block a retry.
        with patch.object(meal_photos, "copy", side_effect=RuntimeError("QA")), \
                patch.object(database, "clone_meal_for_today", side_effect=RuntimeError("QA")):
            call("meal_relog", id=first["ids"][0], operation_id="r2", expected=500)
        call("meal_relog", id=first["ids"][0], operation_id="r2")
        assert meals() == 4

        barrier = Barrier(2)
        def add(ctx, body):
            return 200, {"water_ml": database.add_water(ctx.conn, ctx.user_id, 250)}

        def race(_):
            with database.get_conn() as db:
                ctx = app_api.Ctx(db, {"id": uid + 1}, database.get_profile(db, uid + 1))
                barrier.wait(timeout=5)
                return app_once.run(ctx, "water_add", {"operation_id": "race"}, add)[0]
        with ThreadPoolExecutor(2) as pool:
            codes = sorted(pool.map(race, range(2)))
        assert codes in ([200, 200], [200, 409])
        assert database.get_water_today(conn, uid + 1) == 500
        print("ok failure and race")

        assert app_once.cleanup(conn) == 0
        conn.execute("UPDATE app_operations SET created_at=now()-interval '2 hours'")
        conn.commit()
        assert app_once.cleanup(conn) > 0 and app_once.cleanup(conn) == 0
        call("water_add", ml=250, operation_id="last")
        call("account_delete", confirm="DELETE")
        assert not conn.execute("SELECT 1 FROM app_operations WHERE user_id=%s", (uid,)).fetchone()
        print("ok clean-up and deletion")


if __name__ == "__main__":
    main()
