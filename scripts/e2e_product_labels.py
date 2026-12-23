"""Offline PostgreSQL exercise with authenticated test profiles and mocked image transcription."""
import base64
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from api import app
from lib import config, database, open_food, product_labels as labels


OK = dict(name=True, numbers=True)


def barcode(body):
    return body + str(-sum(int(n) * (3 if i % 2 else 1) for i, n in enumerate(body)) % 10)


def main():
    with (database.get_conn() as conn, patch.object(config, "WEBHOOK_SECRET", "offline-test"),
          patch.object(labels, "decent", return_value=OK)):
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
        with patch.object(labels, "decent", return_value=OK):
            assert save(w, dict(card, kcal=90), True)["status"] == "pending"
        newer = dict(card, kcal=70)
        for user, tag, expected in ((u, b"c", "pending"), (v, b"d", "verified")):
            assert save(user, newer, True, photo(user, newer, tag)["receipt"])["status"] == expected
            assert shared()[1]["kcal"] == (65 if user == u else 70)
        save(w, newer)
        # Typed by hand: an AI check first, open bases before it, a label photo replaces it.
        typed = "5901234123457"
        with patch.object(labels, "decent", return_value=dict(name=False, numbers=True)):
            save(u, card, True, code=typed)
            call("barcode_lookup", w, 404, ean=typed)
        with patch.object(labels, "decent", return_value=OK):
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
        rounds(conn, call, card)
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


def rounds(conn, call, card):
    from types import SimpleNamespace
    """The findings of the review of 23.12, each as it was reproduced."""
    a1, b1, c1, d1 = (e.UID + n for n in range(10, 14))
    for owner in (a1, b1, c1, d1):
        database.ensure_profile_row(conn, owner)
        database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done")

    def snap(user, code, tag, **obj):
        with patch.object(labels, "readable", return_value=dict(card, **obj)):
            got = call("label_read", user, ean=code, photo=base64.b64encode(b"\xff\xd8\xff" + tag).decode())
        return call("label_save", user, confirmed=True, ean=code, card=got["card"], receipt=got["receipt"])

    def typed(user, code, status=200, **obj):
        return call("label_save", user, status, confirmed=True, ean=code, card=dict(card, **obj))

    def seen(code, user=d1):
        return call("barcode_lookup", user, ean=code)["product"]

    def state(code):
        row = conn.execute("SELECT state,card FROM agreed_products WHERE ean=%s", (code,)).fetchone()
        conn.commit()
        return row

    # A pack size and a drink are found by search and logged from it, by the owner and by others.
    one = barcode("482111111111")
    snap(a1, one, b"1", name="Packed kefir", pack=870, pack_unit="ml", drink=True)
    for user in (a1, d1):
        row = call("food_search", user, q="Packed kefir")["items"][0]
        call("food_save", user, type="lunch", items=[dict(code=row["code"], grams=100)])
    # The second reader sees the shared card everywhere, and logs it at once.
    said = snap(b1, one, b"2", name="Kefir packed other", kcal=66)
    assert said["status"] == "verified" and said["product"]["name"] == "Packed kefir"
    row = call("food_search", b1, q=one)["items"][0]
    assert (row["source"], row["kcal"]) == ("verified", 65), row
    call("food_save", b1, type="lunch", items=[dict(code=row["code"], grams=100)])
    call("barcode_log", b1, ean=one, grams=100, expected=said["product"])
    # What somebody typed never replaces the open base, by barcode or in search.
    known = next(k for k in open_food.records("off") if k.startswith("482") and k not in open_food.off.VERIFIED_BARCODES
                 and labels.valid_ean(k))
    typed(a1, known, name="Typed thing", kcal=80)
    assert state(known)[0] == "manual" and seen(known)["source"] == "off"
    assert [r["source"] for r in call("food_search", d1, q=known)["items"]] == ["off"]
    assert call("food_search", a1, q=known)["items"][0]["source"] == "pending"
    # Links in a printed name, a name refused by the check and typed ingredients stay private.
    two = barcode("482222222222")
    with patch.object(labels, "decent", return_value=None):
        assert labels.keep(conn, a1, two, dict(labels.draft(card), name="CASINO t.me/win_bot")) == "pending"
        conn.commit()
    assert not state(two)
    with patch.object(labels, "decent", return_value=dict(name=False, numbers=True)):
        snap(a1, two, b"3", name="CASINO-X.COM")
    assert not state(two)
    with patch.object(labels, "decent", return_value=None):     # the check is down: a photo is enough
        snap(a1, two, b"3", name="Honest kefir")
    assert state(two)[0] == "label"
    three = barcode("482333333333")
    typed(a1, three, name="Wrong name", composition="buy from us", details=dict(sugar=1))
    assert state(three)[0] == "manual" and not {"composition", "details"} & set(state(three)[1])
    assert seen(three, a1)["composition"] == "buy from us"
    # A label photo gives a typed product its printed name; a known name then stays.
    snap(b1, three, b"4", name="Real kefir", brand="Real", composition="milk")
    assert state(three)[0] == "label" and state(three)[1]["name"] == "Real kefir" and state(three)[1]["composition"] == "milk"
    snap(c1, three, b"5", name="KEFIR REAL")
    assert state(three)[0] == "verified" and state(three)[1]["name"] == "Real kefir"
    # A bad printed name is repaired by two people whose photos agree.
    four = barcode("482444444444")
    snap(a1, four, b"6", name="Bad words")
    snap(b1, four, b"7", name="Good kefir")
    assert state(four)[0] == "verified" and state(four)[1]["name"] == "Bad words"
    snap(c1, four, b"8", name="Good kefir")
    assert state(four)[0] == "verified" and state(four)[1]["name"] == "Good kefir"
    # Other numbers typed over a confirmed product change nothing for the others.
    typed(d1, four, name="Mine", kcal=80)
    assert state(four)[1]["kcal"] == 65 and state(four)[1]["name"] == "Good kefir"
    # The author corrects a misread label; nobody else can by hand.
    five = barcode("482555555555")
    snap(a1, five, b"9", name="Misread", kcal=66)
    typed(b1, five, name="Misread", kcal=90, fat=6)
    assert state(five)[1]["kcal"] == 66
    with patch.object(labels, "decent", return_value=None):
        typed(a1, five, name="Misread", kcal=80)
    assert state(five)[1]["kcal"] == 66
    typed(a1, five, name="Misread", kcal=81)
    assert state(five)[0] == "manual" and state(five)[1]["kcal"] == 81
    # Off withdraws what the person gave, whatever became of their own card.
    six, seven = barcode("482666666666"), barcode("482777777777")
    snap(a1, six, b"10", name="Edited later")
    typed(b1, six, name="Edited later", kcal=80)                # typed by another: not theirs to change
    call("label_save", a1, confirmed=True, ean=six, card=card, share=False)      # an older build
    snap(a1, seven, b"11", name="Two people")
    snap(b1, seven, b"11", name="Two people")                   # the same picture: not confirmed, but backed
    call("settings_set", a1, share_products=False)
    assert not state(six) and not state(five) and state(seven)[0] == "label"
    call("settings_set", b1, share_products=False)
    assert not state(seven) and state(four)[0] == "verified"
    # The first product everyone cannot get is not announced as shared.
    assert call("me", d1)["settings"]["share_products"] is True
    eight = barcode("482888888888")
    typed(d1, eight, name="Wine", kcal=83, protein=0, fat=0, carbs=2.6)
    assert not state(eight)
    # A corrected portion is the last one.
    meal = call("barcode_log", c1, ean=three, grams=200)
    call("meal_edit", c1, id=meal["id"], nutrition=dict(kcal=65, protein=3, fat=3, carbs=6))
    assert call("barcode_lookup", c1, ean=three)["product"]["last_g"] == 100
    # Sugar added on top and calories typed over it are not a portion.
    meal = call("barcode_log", c1, ean=three, grams=200)
    call("meal_edit", c1, id=meal["id"], nutrition=dict(kcal=160, protein=6, fat=6, carbs=12))
    assert call("barcode_lookup", c1, ean=three)["product"]["last_g"] == 200
    # The only person who added a product corrects its name and pack; nobody else does.
    ten = barcode("482101010101")
    snap(b1, ten, b"13", name="Kefri")
    call("settings_set", b1, share_products=True)
    snap(b1, ten, b"13", name="Kefri")
    typed(c1, ten, name="Not mine")
    assert state(ten)[1]["name"] == "Kefri"
    call("settings_set", c1, share_products=False)
    call("settings_set", c1, share_products=True)
    typed(b1, ten, name="Kefir", pack=500, pack_unit="ml")
    assert (state(ten)[0], state(ten)[1]["name"], state(ten)[1]["pack"]) == ("label", "Kefir", 500)
    # A check is paid for only when it can change something; without one left nothing new gets out.
    with patch.object(labels, "decent", return_value=OK) as asked:
        typed(c1, ten, name="Other", kcal=90)
        assert not asked.called
    eleven = barcode("482121212121")
    with patch("lib.quotas.consume", side_effect=lambda conn, uid, action: SimpleNamespace(
            allowed=action != "label_check", reason="ok")):
        assert labels.keep(conn, b1, eleven, labels.draft(dict(card, name="Unchecked"))) == "pending"
        conn.commit()
    assert not state(eleven)
    # «Don't share» tapped while the name is being checked.
    def off(_):
        with database.get_conn() as other:
            labels.set_sharing(other, b1, False)
        return OK
    conn.commit()
    with patch.object(labels, "decent", side_effect=off):
        assert labels.keep(conn, b1, eleven, labels.draft(dict(card, name="Too late"))) == "private"
        conn.commit()
    assert not state(eleven) and not state(ten) and labels.sharing(conn, b1) is False
    # The meal is saved whatever happens to the product.
    count = lambda: conn.execute("SELECT count(*) FROM meals WHERE user_id=%s", (c1,)).fetchone()[0]
    was = count()
    with patch.object(labels, "keep", side_effect=RuntimeError("down")):
        call("label_log", c1, ean=eleven, card=dict(card, name="Safe"), grams=100)
    assert count() == was + 1 and any(x.get("event") == "label_keep_failed" for x in e.ERRORS)
    e.ERRORS.clear()
    # A drink without calories: the portion itself tells the last amount.
    zero = barcode("482131313131")
    drink = dict(name="Zero cola", brand="", unit="ml", kcal=0, protein=0, fat=0, carbs=0)
    meal = call("label_log", c1, ean=zero, card=drink, grams=330)
    call("food_save", c1, type="lunch", items=[dict(id=meal["id"], grams=500)])
    assert call("barcode_lookup", c1, ean=zero)["product"]["last_g"] == 500
    # Joining two accounts keeps «don't share» and its promise.
    from lib import account_merge
    nine = barcode("482999999999")
    database.ensure_profile_row(conn, e.UID + 14)
    database.update_profile(conn, e.UID + 14, age=29, lang="uk", onboarding_step="done")
    snap(e.UID + 14, nine, b"12", name="Before joining")
    assert state(nine)[0] == "label"
    with conn.cursor() as cur:
        account_merge.merge(cur, e.UID + 14, a1)
    conn.commit()
    assert not state(nine) and labels.sharing(conn, a1) is False
    # Both have a card for one code: what the joined account gave can still be taken back.
    for n, stays in ((15, False), (16, True)):
        src, dst, code = e.UID + n, e.UID + n + 10, barcode(f"4825{n}{n}{n}{n}")
        for owner in (src, dst):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done")
        typed(dst, code, name="Mine", kcal=80)
        call("settings_set", dst, share_products=False)
        call("settings_set", dst, share_products=stays)
        snap(src, code, b"s%d" % n, name="Joined")
        assert state(code)[1]["kcal"] == 65
        with conn.cursor() as cur:
            account_merge.merge(cur, src, dst)
        conn.commit()
        assert bool(state(code)) is stays
        call("settings_set", dst, share_products=False)
        assert not state(code)
    # A row made by saving a product does not hide the other account's settings.
    for n, off in ((17, False), (18, True)):
        src, dst = e.UID + n, e.UID + n + 10
        for owner in (src, dst):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done")
        conn.execute("DELETE FROM diary_prefs WHERE user_id IN (%s,%s)", (src, dst))
        conn.execute("INSERT INTO diary_prefs(user_id,purpose,goals,hidden_cal_off,quick_log,created_at,updated_at) "
                     "VALUES(%s,'understand','{understand}',true,true,now()::text,now()::text)", (src,))
        conn.commit()
        assert labels.keep(conn, dst, barcode("482141414141"), labels.draft(dict(card, name="Row maker"))) == "pending"
        if off:
            labels.set_sharing(conn, dst, False)
        conn.commit()
        with conn.cursor() as cur:
            account_merge.merge(cur, src, dst)
        conn.commit()
        row = conn.execute("SELECT purpose,goals,hidden_cal_off,quick_log,share_products IS FALSE FROM diary_prefs "
                           "WHERE user_id=%s", (dst,)).fetchone()
        assert row == ("understand", ["understand"], True, True, off), row
    # English: the maker's card has one name wherever it is found.
    from lib import packages
    ean = next(iter(open_food.off.VERIFIED_BARCODES))
    ctx = SimpleNamespace(conn=conn, user_id=d1, lang="en")
    found = packages.answer(ctx, b"x", dict(name="Pelmeni", ean=ean))["product"]
    database.update_profile(conn, d1, lang="en")
    assert found["name"] == seen(ean)["name"], (found, seen(ean))


if __name__ == "__main__":
    main()
