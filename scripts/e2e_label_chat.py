"""Packages in ordinary photos, through the real webhook and /api/app, on a throwaway Postgres.

The model is faked per prompt: the photo router, the label reader, the meal analysis.
Usage: like scripts/e2e_smoke.py."""
import base64
import io
import json
import os
from unittest.mock import patch

import e2e_app_api as a
import e2e_miniapp as m
import e2e_smoke as e
from PIL import Image
from api import app
from lib import config, database, product_labels as labels

os.environ["FEATURES"] += ",package_photo=on,quota_ledger=on"
KIND, LABEL = {"kind": "food", "confidence": .95}, {}
CALLS = []


def create(self, **kw):
    system = json.dumps(kw["messages"][0], ensure_ascii=False)
    for name, mark, reply in (("route", "Classify", KIND), ("label", "Transcribe the packaged food label", LABEL),
                              ("check", "shared catalogue", {"name": True, "numbers": True})):
        if mark in system or (name == "route" and "food|barcode|label" in system):
            CALLS.append(name)
            return e._Completion(json.dumps(reply))
    CALLS.append("meal")
    return e._Completion(json.dumps(e.ANALYSIS))


def jpeg():
    out = io.BytesIO()
    Image.new("RGB", (900, 700), "#ccaa88").save(out, "JPEG")
    return out.getvalue()


def main():
    e._Completions.create = create
    real_get = e.httpx.Client.get
    picture = jpeg()

    def get(self, url=None, **kw):
        if "api.telegram.org/file" in str(url if url is not None else self):
            return e._Resp({}, content=picture)
        return real_get(self, url, **kw)
    e.httpx.Client.get = e.httpx.get = get
    u, v = e.UID, e.UID + 1
    with database.get_conn() as conn, patch.object(config, "WEBHOOK_SECRET", "offline-test"):
        database.init_db(conn)
        for owner in (u, v):
            database.ensure_profile_row(conn, owner)
            database.update_profile(conn, owner, age=29, lang="uk", onboarding_step="done", sex="female",
                                    weight_kg=60, height_cm=165, goal="maintain", activity="moderate")
        base = m.serve(app)
        ean = "4006381333931"
        card = dict(name="Kefir", brand="Oak", unit="ml", kcal=51, protein=3, fat=2.5, carbs=4, pack=870,
                    pack_unit="ml", drink=True)

        def fresh():
            """The limits of a new day: this script sends more than a person does in a minute."""
            conn.execute("DELETE FROM usage_quota WHERE user_id=%s", (u,))
            conn.execute("DELETE FROM quota_operations WHERE user_id=%s", (u,))

        def say(kind, label=None, sure=.95, **route):
            KIND.clear(), KIND.update(kind=kind, confidence=sure, **route)
            LABEL.clear(), LABEL.update(label or {})
            CALLS.clear()

        def last(uid=u):
            return next(s["payload"] for s in reversed(e.SENT)
                        if s["method"] == "sendMessage" and s["payload"]["chat_id"] == uid)

        def keys(uid=u):
            rm = last(uid).get("reply_markup") or {}
            rm = json.loads(rm) if isinstance(rm, str) else rm
            return [b.get("callback_data") for row in rm.get("inline_keyboard", []) for b in row]

        def one(sql, *args):
            row = conn.execute(sql, args).fetchone()
            conn.commit()
            return row and row[0]

        def meals(uid=u):
            return one("SELECT count(*) FROM meals WHERE user_id=%s", uid)

        def state(uid=u):
            return one("SELECT awaiting_input_type FROM user_profiles WHERE user_id=%s", uid)

        # A label in the chat: card, a glass, the diary, and the shared base.
        say("label", dict(card, ean=ean))
        e.photo()
        assert CALLS == ["route", "label"], CALLS
        assert "Kefir" in last()["text"] and "barcode:g:200" in keys(), last()
        n = len(e.SENT)
        e.press("barcode:g:200", 1)
        assert meals() == 1 and one("SELECT round(calories) FROM meals WHERE user_id=%s", u) == 102
        assert one("SELECT state FROM agreed_products WHERE ean=%s", ean) == "label"
        assert "barcode:share:off" in keys(), [s["payload"].get("text") for s in e.SENT[n:]]
        # The next person types the code and gets the product; no reading is paid for.
        CALLS.clear()
        database.set_awaiting_input(conn, v, "barcode_manual")
        e.text(ean, uid=v)
        assert "Kefir" in last(v)["text"] and "barcode:g:200" in keys(v) and not CALLS
        e.press("barcode:g:custom", 1, uid=v)
        e.text("150", uid=v)
        assert meals(v) == 1
        # Told once only.
        say("label", dict(card, name="Milk", ean="5901234123457"))
        e.photo()
        e.press("barcode:g:100", 1)
        assert "barcode:share:off" not in keys() and meals() == 2
        # An unknown code: the bot asks for the table and joins the two.
        other = "96385074"
        database.set_awaiting_input(conn, u, "barcode_manual")
        e.text(other)
        assert state() == labels.PHOTO_STATE + other, state()
        say("label", dict(card, name=None, ean=None))
        e.photo()
        assert state() == "label_name"
        e.text("Кефір домашній")  # noqa: i18n
        assert "51" in last()["text"]
        e.press("barcode:g:200", 1)
        assert meals() == 3 and one("SELECT card->>'name' FROM agreed_products WHERE ean=%s", other).startswith("К")  # noqa: i18n
        # Words instead of a photo are an ordinary meal, and so is a plate.
        for step in ("text", "plate"):
            database.set_awaiting_input(conn, u, labels.PHOTO_STATE + ean)
            say("food")
            e.text("borscht with bread") if step == "text" else e.photo()
            assert not state() and "meal" in CALLS and "label" not in CALLS, (step, state(), CALLS)
        # Front side: an estimate, then "it's my meal" or the table.
        say("package", dict(name="Oat bar", typical=dict(unit="g", kcal=400, protein=7, fat=12, carbs=64), pack=40, pack_unit="g"))
        count = meals()
        e.photo()
        assert "≈" in last()["text"] and "barcode:g:40" in keys() and state() == labels.PHOTO_STATE
        e.press("barcode:g:40", 1)
        assert meals() == count + 1 and not state()
        assert not one("SELECT 1 FROM agreed_products WHERE card->>'name'='Oat bar'")
        # While a table is wanted: another known barcode is looked up, a doubtful plate is a meal,
        # a poor photo leaves «it's my meal», and that button forgets the question.
        front = dict(name="Oat bar", typical=dict(unit="g", kcal=400, protein=7, fat=12, carbs=64))
        for kind, sure, label, calls in (("barcode", .95, {}, []), ("food", .4, {}, ["label", "meal"]),
                                         ("other", .95, {}, ["label", "meal"]), ("label", .95, {}, ["label"])):
            fresh()
            conn.commit()
            say("package", front)
            e.photo()
            assert state() == labels.PHOTO_STATE
            say(kind, label, sure, **({"barcode": ean} if kind == "barcode" else {}))
            e.photo()
            assert CALLS == ["route", *calls], (kind, CALLS)
            if kind == "barcode":
                assert "Kefir" in last()["text"] and not state(), last()
        assert "img:food" in keys() and state()
        e.press("img:food", 1)
        assert not state() and "meal" in CALLS
        # An estimate left behind never names another product.
        for leave in ("button", "text", "plate"):
            fresh()
            conn.commit()
            say("package", front)
            e.photo()
            if leave == "button":
                e.press("barcode:g:custom", 1)
                assert state() == "barcode_grams"
            say("food")
            count = meals()
            e.press("img:food", 1) if leave == "button" else e.text("borscht with bread") if leave == "text" else e.photo()
            assert not state(), (leave, state())
            if leave == "button":
                count = meals()
                e.text("borscht with bread")
                assert meals() == count + 1, last()
            say("label", dict(card, name=None, brand=None, ean="4820000000024"))
            e.photo()
            assert state() == "label_name", (leave, state(), last())
        # Nor when that product's code was asked for in between, with or without a meal before it.
        for words in ("borscht with bread", None):
            fresh()
            database.set_awaiting_input(conn, u, None)
            say("package", front)
            e.photo()
            if words:
                say("food")
                e.text(words)
            database.set_awaiting_input(conn, u, "barcode_manual")
            with patch("lib.off.lookup_product", return_value=None):
                e.text("4820000000031")
            assert state() == labels.PHOTO_STATE + "4820000000031", (words, state(), last())
            say("label", dict(card, name=None, brand=None, ean=None))
            e.photo()
            assert state() == "label_name", (words, state(), last())
        # The name said aloud.
        with patch("lib.handlers.meal_flow.transcribe_voice", return_value="Kefir home."):
            CALLS.clear()
            e.voice()
        assert "meal" not in CALLS and "barcode:g:200" in keys() and "51" in last()["text"], last()
        # A barcode nobody has: one lookup, one unit.
        from lib import off
        for kind in ("barcode", "package"):
            fresh()
            conn.commit()
            database.set_awaiting_input(conn, u, None)
            say(kind, dict(ean="96385081"), barcode="96385081")
            with patch.object(off, "lookup_product", return_value=None) as asked:
                e.photo()
            assert asked.call_count == 1, (kind, asked.call_count)
            assert one("SELECT count FROM usage_quota WHERE user_id=%s AND action='barcode'", u) == 1
        # While a table is wanted, a barcode the thumbnail could not read goes to the barcode reader.
        database.set_awaiting_input(conn, u, labels.PHOTO_STATE + "96385081")
        say("barcode", {})
        from lib import image_router
        with patch.object(image_router, "read_barcode", return_value=ean):
            e.photo()
        assert "Kefir" in last()["text"] and not state(), last()
        # A package side with a known code, no table: the product, as in the app.
        say("package", dict(name="Kefir", ean=ean))
        e.photo()
        assert "Kefir" in last()["text"] and "barcode:g:200" in keys() and "meal" not in CALLS
        # Millilitres are asked for and understood.
        count = meals()
        e.press("barcode:g:custom", 1)
        e.text("250 мл")  # noqa: i18n
        assert meals() == count + 1
        # Sharing off from the chat.
        e.press("barcode:share:off", 1)
        assert one("SELECT share_products FROM diary_prefs WHERE user_id=%s", u) is False
        assert not one("SELECT 1 FROM agreed_products WHERE ean=%s", other)
        assert "barcode:share:on" in keys()

        # The app: one photo button for everything.
        def add(status=200, **kw):
            code, data = a.call(base, "tma " + m.init_data(v), dict(
                action="meal_add", photo=base64.b64encode(picture).decode(), **kw))
            assert code == status and not e.ERRORS, (code, data, e.ERRORS)
            return data
        say("label", dict(card, ean=ean))
        count = meals(v)
        got = add(packages=True)["package"]
        assert got["card"]["kcal"] == 51 and got["receipt"] and got["ean"] == ean and meals(v) == count
        assert sorted(CALLS) == ["label", "meal", "route"]
        assert one("SELECT count FROM usage_quota WHERE user_id=%s AND action='image_route'", v) == 1
        assert "package" not in add() and CALLS.count("route") == 1        # an older build
        # The first owner took the product back; this reading puts it into the base again.
        code, _ = a.call(base, "tma " + m.init_data(v), dict(
            action="label_log", ean=ean, card=got["card"], receipt=got["receipt"], grams=120))
        assert code == 200 and one("SELECT state FROM agreed_products WHERE ean=%s", ean) == "label"
        say("package", dict(name="Oat bar", ean=ean))
        assert add(packages=True)["package"]["product"]["last_g"] == 120    # a known code beats an estimate
        say("package", dict(name="Oat bar", typical=dict(unit="g", kcal=400, protein=7, fat=12, carbs=64)))
        assert add(packages=True)["package"]["guess"] is True
        say("food")
        assert "meal" in add(packages=True)
        os.environ["FEATURES"] = os.environ["FEATURES"].replace("package_photo=on", "package_photo=off")
        say("label", dict(card, ean=ean))
        assert "meal" in add(packages=True) and CALLS == ["meal"]
        # Off in the chat too: the old words, the old meal analysis.
        database.set_awaiting_input(conn, u, "barcode_manual")
        e.text("4006381333948")
        assert not state()
    bad = e.ERRORS
    print("backend errors:", len(bad), json.dumps(bad, ensure_ascii=False)[:3000] if bad else "")
    assert not bad
    print("ok packages in ordinary photos, chat and app")


if __name__ == "__main__":
    main()
