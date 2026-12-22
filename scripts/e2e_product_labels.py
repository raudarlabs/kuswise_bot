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

        def save(user, item, share=False, receipt=None, expected=200, code=ean):
            return call("label_save", user, expected, confirmed=True, ean=code, card=item, share=share, receipt=receipt)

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
            key = next(k for k in open_food.records(source) if k not in open_food.off.VERIFIED_BARCODES
                       and not (source == "off" and labels.store_code(k)))
            row = call("food_search", q=key)["items"][0]
            assert row["source"] == source
            call("food_save", type="lunch", items=[dict(code=row["code"], grams=100)])
        # A shop's own number is another product in the next shop: kept private, never looked up.
        body = "210000000123"
        shop = body + str(-sum(int(n) * (3 if i % 2 else 1) for i, n in enumerate(body)) % 10)
        assert labels.valid_ean(shop) and labels.store_code(shop)
        assert save(u, card, True, code=shop)["status"] == "private"
        assert call("barcode_lookup", u, ean=shop)["product"]
        call("barcode_lookup", w, 404, ean=shop)
        assert not labels.store_code(ean) and not labels.store_code("4823097802847")
        assert all(labels.store_code(n) for n in ("0212345678901", "212345678901", "0412345678903", "20000004"))
        # Nutrient review and aggregate counters
        rich=dict(card,composition="milk",details=dict(calcium_mg=120,sat=2,sugar=4,added=0))
        save(u,dict(card,details=dict(sugar=25)),expected=400)
        receipt=photo(u,rich,b"new photo")["receipt"]
        assert receipt and not labels.evidence(u,ean,dict(rich,details={"calcium_mg":140}),receipt,2)
        assert save(u,rich)["status"]=="private"
        assert "label_data" not in call("barcode_lookup",w,ean=ean)["product"]
        logged=call("barcode_log",ean=ean,grams=200)
        details=next(row["details"] for row in call("day")["meals"] if row["id"]==logged["id"])
        assert details["values"]==dict(animal=6,plant=0,sugar=8,sat=4,calcium_mg=240,added=0),details
        code=call("food_search",q="KusTest")["items"][0]["code"]
        call("food_save",type="lunch",items=[dict(code=code,grams=150)])
        assert any(row.get("details",{}).get("values",{}).get("calcium_mg")==180 for row in call("day")["meals"])
        save(u,card)
        assert next(row["details"] for row in call("day")["meals"] if row["id"]==logged["id"])==details
        from lib import stage_qa, nutrient_priority
        with patch.object(stage_qa,"active",return_value=True):
            for n in range(5):
                call("food_save",type="lunch",items=[dict(code="fdc171688",grams=100)])
                gaps=nutrient_priority.backlog(conn)
                if n<4:
                    assert not gaps["priority"]
            assert len(gaps["priority"])==1 and gaps["priority"][0]["hits"]==5,gaps
            assert "added" in gaps["priority"][0]["missing"]
        print("ok independent label votes, private profiles, revisions, diary snapshots and open catalogues")


if __name__ == "__main__":
    main()
