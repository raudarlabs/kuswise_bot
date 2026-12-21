"""Offline PostgreSQL exercise with authenticated test profiles and mocked image transcription."""
import base64
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import config, database, open_food, product_labels as labels


def main():
    with database.get_conn() as conn, patch.object(config, "WEBHOOK_SECRET", "offline-test"):
        database.init_db(conn)
        base = m.serve(app)
        u, v, w = e.UID, e.UID + 1, e.UID + 2
        for owner in (u, v, w):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done")

        def call(action, user=u, status=200, **kwargs):
            code, data = a.call(base, "tma " + m.init_data(user), dict(action=action, **kwargs))
            assert code == status, (action, code, data)
            return data

        ean = "4006381333931"
        card = dict(name="KusTest", brand="Oak", kcal=65, protein=3, fat=3, carbs=6, unit="ml")

        def save(user, item, share=False, receipt=None, expected=200):
            return call("label_save", user, expected, confirmed=True, ean=ean, card=item, share=share, receipt=receipt)

        def photo(user, obj, tag, expected=200):
            with patch.object(labels, "readable", return_value=obj):
                img = base64.b64encode(b"\xff\xd8\xff" + tag).decode()
                return call("label_read", user, expected, ean=ean, photo=img)

        call("label_save", status=400, ean=ean, card=card)
        call("label_save", status=400, ean=ean[:-1]+"7", card=card, confirmed=True)
        for wrong in (dict(protein=None), dict(kcal=-10), dict(unit="portion"), dict(carbs=150)):
            save(u, dict(card, **wrong), expected=400)
        assert save(u, card)["status"] == "private"
        assert not call("food_search", v, q="KusTest")["items"]
        token = call("food_search", q="KusTest")["items"][0]["code"]
        item = [{"code": token, "grams": 200}]
        call("food_save", v, 400, type="lunch", items=item)
        call("food_save", type="lunch", items=item)
        meal = call("barcode_log", ean=ean, grams=200)
        assert meal["kcal"] == 130
        photo(u, dict(card, ean="4823097802847"), b"x", 409)
        assert not photo(u, dict(card, fat=None), b"z")["receipt"]
        first = photo(u, card, b"a")["receipt"]
        assert first and save(u, card, True, first)["status"] == "pending"
        assert save(v, card, True, first)["status"] == "pending"
        assert save(v, card, True, photo(v, card, b"a")["receipt"])["status"] == "pending"
        assert not call("food_search", w, q="KusTest")["items"]
        second = photo(v, card, b"b")["receipt"]
        assert save(v, card, True, second)["status"] == "verified"
        assert call("barcode_lookup", w, ean=ean)["product"]["source"] == "verified"
        newer = dict(card, kcal=70)
        for user, tag, expected in ((u, b"c", "pending"), (v, b"d", "verified")):
            assert save(user, newer, True, photo(user, newer, tag)["receipt"])["status"] == expected
            assert call("barcode_lookup", w, ean=ean)["product"]["kcal_100g"] == (65 if user == u else 70)
        call("food_save", u, 400, type="lunch", items=item)
        call("barcode_log", w, 409, ean=ean, grams=100, expected={"kcal_100g": 65})
        assert call("meal_get", id=meal["id"])["meal"]["kcal"] == 130
        assert all(r["unit"] == "ml" and r["kcal"] == 130 for r in call("food_library")["history"])
        for source in ("off", "usda"):
            key = next(k for k in open_food.records(source) if k not in open_food.off.VERIFIED_BARCODES)
            row = call("food_search", q=key)["items"][0]
            assert row["source"] == source
            call("food_save", type="lunch", items=[dict(code=row["code"], grams=100)])
        print("ok independent label votes, private profiles, revisions, diary snapshots and open catalogues")


if __name__ == "__main__":
    main()
