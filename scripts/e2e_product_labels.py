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
            return call("label_save", user, expected, confirmed=True, ean=code, card=item, receipt=receipt,
                        **({} if share is None else {"share": share}))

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
        def shared():
            row = conn.execute("SELECT state,card,revision FROM agreed_products WHERE ean=%s", (ean,)).fetchone()
            conn.commit()
            return row

        # One photo of a label: the next person finds the product.
        seen = photo(u, card, b"a")
        first = seen["receipt"]
        assert seen["first"] is True and first
        assert save(u, card, None, first)["status"] == "pending"
        assert shared()[0] == "label" and shared()[1]["name"] == "KusTest"
        assert photo(u, card, b"a")["first"] is False
        assert call("barcode_lookup", w, ean=ean)["product"]["source"] == "label"
        assert call("food_search", w, q="KusTest")["items"]
        # The same person never confirms their own product.
        assert save(u, card, True, photo(u, card, b"a2")["receipt"])["status"] == "pending"
        assert save(u, card, True, photo(u, card, b"a")["receipt"])["status"] == "pending"
        # Somebody else's receipt, or the same picture from a second account, proves nothing.
        assert save(v, card, True, first)["status"] == "pending"
        assert save(v, card, True, photo(v, card, b"a")["receipt"])["status"] == "pending"
        assert shared()[0] == "label"
        # The second person's own photo, a digit rounded and another spelling: confirmed.
        second = dict(card, kcal=66, name="KUS TEST 3%")
        assert save(v, second, True, photo(v, second, b"b")["receipt"])["status"] == "verified"
        assert shared()[0] == "verified" and shared()[1]["name"] == "KusTest" and shared()[1]["kcal"] == 65
        assert call("barcode_lookup", w, ean=ean)["product"]["source"] == "verified"
        # Confirmed numbers change only when two new photos agree. A typed one changes nothing.
        with patch.object(labels, "decent", return_value=True):
            assert save(w, dict(card, kcal=90), True)["status"] == "pending"
        newer = dict(card, kcal=70)
        for user, tag, expected in ((u, b"c", "pending"), (v, b"d", "verified")):
            assert save(user, newer, True, photo(user, newer, tag)["receipt"])["status"] == expected
            assert shared()[1]["kcal"] == (65 if user == u else 70)
        save(w, newer)
        # Typed by hand: an AI check first, open bases before it, a label photo replaces it.
        typed = "5901234123457"
        with patch.object(labels, "decent", return_value=False):
            save(u, card, True, code=typed)
            call("barcode_lookup", w, 404, ean=typed)
        with patch.object(labels, "decent", return_value=True):
            save(u, card, True, code=typed)
            assert call("barcode_lookup", w, ean=typed)["product"]["source"] == "manual"
            save(v, dict(card, kcal=80), True, code=typed)      # another typed one never replaces it
            assert call("barcode_lookup", w, ean=typed)["product"]["kcal_100g"] == 65
            save(u, dict(card, kcal=68), True, code=typed)      # its author can correct it
            assert call("barcode_lookup", w, ean=typed)["product"]["kcal_100g"] == 68
        # «Don't share»: what only this person has added leaves, confirmed products stay.
        assert call("me", u)["settings"]["share_products"] is True
        call("settings_set", u, 400, share_products="no")
        call("settings_set", u, share_products=False)
        assert call("me", u)["settings"]["share_products"] is False
        call("barcode_lookup", w, 404, ean=typed)
        assert call("barcode_lookup", u, ean=typed)["product"]["source"] == "private"
        assert shared()[0] == "verified"
        assert save(u, card, None, photo(u, card, b"e")["receipt"])["status"] == "private"
        call("settings_set", u, share_products=True)
        save(u, newer)

        # One step from the label to the diary; a repeated request saves once.
        def log(user, status=200, **kw):
            return call("label_log", user, status, **kw)

        code2 = "4820000000024"
        body2 = code2[:-1]
        code2 = body2 + str(-sum(int(n) * (3 if i % 2 else 1) for i, n in enumerate(body2)) % 10)
        with patch.object(labels, "readable", return_value=dict(card, ean=code2, pack=870, pack_unit="ml", drink=True)):
            got = call("label_read", v, photo=base64.b64encode(b"\xff\xd8\xffn").decode(), guess=True)
        assert got["ean"] == code2 and got["card"]["pack"] == 870 and got["guess"] is False
        same = dict(ean=code2, card=got["card"], receipt=got["receipt"], grams=200, operation_id="label-1")
        meal2 = log(v, **same)
        assert log(v, **same)["id"] == meal2["id"]
        assert meal2["kcal"] == 130
        found = call("barcode_lookup", w, ean=code2)["product"]
        assert (found["source"], found["pack_g"], found["drink"], found["last_g"]) == ("label", 870, True, None)
        assert call("barcode_lookup", v, ean=code2)["product"]["last_g"] == 200
        # The answer to a lookup, with last_g in it, is accepted back.
        call("barcode_log", v, ean=code2, grams=100, expected=call("barcode_lookup", v, ean=code2)["product"])
        # An estimate and a label without a code go to the diary only.
        code3 = "5449000000996"
        log(v, ean=code3, card=card, grams=50, guess=True)
        log(v, card=card, grams=50)
        assert not conn.execute("SELECT 1 FROM product_labels WHERE ean=%s", (code3,)).fetchone()
        conn.commit()
        log(v, 400, card=card, grams=0)
        log(v, 400, card=dict(card, name=""), grams=50)
        front = dict(name="Oat bar", typical=dict(unit="g", kcal=400, protein=7, fat=12, carbs=64))
        with patch.object(labels, "readable", return_value=front):
            img = base64.b64encode(b"\xff\xd8\xffq").decode()
            assert call("label_read", w, photo=img, guess=True)["guess"] is True
            old = call("label_read", w, photo=img)      # an older build never sees a guess as a label
            assert old["guess"] is False and old["card"]["kcal"] is None and old["receipt"] is None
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
        assert receipt and not labels.evidence(u,ean,dict(rich,details={"calcium_mg":140}),receipt,shared()[2])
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
        print("ok one shared label, second-person checks, the sharing switch, revisions, diary snapshots and open catalogues")


if __name__ == "__main__":
    main()
