"""One label for everyone (lib/product_labels.py) and packages in ordinary photos
(lib/packages.py). Pure checks; scripts/e2e_product_labels.py runs it on a real Postgres."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from lib import config, image_router, packages, product_labels as labels
from lib.handlers import barcode_flow

EAN = "4006381333931"
CARD = {"name": "Kefir", "brand": "Oak", "unit": "ml", "kcal": 51, "protein": 3, "fat": 2.5, "carbs": 4}


def test_draft_keeps_the_pack_only_in_the_labels_unit():
    assert labels.draft({**CARD, "pack": 870, "pack_unit": "ml", "drink": True})["pack"] == 870
    assert "pack" not in labels.draft({**CARD, "pack": 900, "pack_unit": "g"})
    assert "pack" not in labels.draft({**CARD, "pack": -1}) and "drink" not in labels.draft({**CARD, "drink": 1})


def test_same_facts_allows_rounding_only():
    assert labels.same_facts(CARD, {**CARD, "kcal": 52, "fat": 2.6, "name": "KEFIR 2,5%"})
    assert not labels.same_facts(CARD, {**CARD, "kcal": 54})
    assert not labels.same_facts(CARD, {**CARD, "carbs": 4.4})
    assert not labels.same_facts(CARD, {**CARD, "unit": "g"})


def test_guess_needs_a_name_and_never_carries_nutrition_details():
    typical = {"unit": "g", "kcal": 540, "protein": 6, "fat": 32, "carbs": 55}
    front = {"name": "Milk chocolate", "brand": "Roshen", "unit": None, "typical": typical, "pack": 90, "pack_unit": "g"}
    guess = labels.usual(front, labels.draft(front))
    assert guess["kcal"] == 540 and guess["pack"] == 90 and "details" not in guess
    assert labels.usual({**front, "name": None}, labels.draft({**front, "name": None})) is None
    assert labels.usual({**front, "typical": {**typical, "kcal": 5000}}, labels.draft(front)) is None
    # A guess is never mixed into the label's own fields.
    assert not labels.valid_panel(labels.draft(front))


def test_receipt_holds_numbers_name_account_and_time(monkeypatch):
    monkeypatch.setattr(config, "WEBHOOK_SECRET", "s")
    digest, expires = "a" * 64, int(time.time()) + 600
    r = dict(digest=digest, expires=expires, name="Kefir", brand="Oak",
             signature=labels.proof(1, EAN, CARD, digest, expires, 0, ["Kefir", "Oak"]))
    assert labels.evidence(1, EAN, CARD, r, 0) == (digest, "Kefir", "Oak")
    assert labels.evidence(1, EAN, {**CARD, "name": "typed", "pack": 500}, r, 0)      # facts, not the name
    for uid, card, receipt, rev in ((2, CARD, r, 0), (1, {**CARD, "kcal": 50}, r, 0), (1, CARD, r, 1),
                                    (1, CARD, {**r, "name": "Other"}, 0), (1, CARD, {**r, "expires": 1}, 0),
                                    (1, CARD, None, 0), (1, CARD, {**r, "name": 5}, 0)):
        assert labels.evidence(uid, EAN, card, receipt, rev) is None


YES, NO = '{"name": true, "numbers": true}', '{"name": false, "numbers": true}'


@pytest.mark.parametrize("answer, typed, printed", [
    (YES, True, True), (NO, False, False), ('{"name": true, "numbers": false}', False, True),
    ('{"name": "yes", "numbers": true}', False, False), ("[]", False, True), ("no", False, True)])
def test_a_name_is_checked_before_everyone_sees_it(monkeypatch, answer, typed, printed):
    monkeypatch.setattr("lib.openai_client.chat_completion", lambda **kw: answer)
    monkeypatch.setattr("lib.quotas.consume", lambda *a: SimpleNamespace(allowed=True))
    name = (CARD["name"], CARD["brand"])
    assert labels._public_name(None, 1, CARD, None) == (name if typed else None)
    # A photo proves the numbers, and a broken check does not stop it.
    assert labels._public_name(None, 1, CARD, ("d", *name)) == (name if printed else None)


def test_a_bad_typed_name_gives_way_to_the_printed_one(monkeypatch):
    monkeypatch.setattr("lib.openai_client.chat_completion",
                        lambda **kw: NO if "rude" in kw["messages"][1]["content"] else YES)
    monkeypatch.setattr("lib.quotas.consume", lambda *a: SimpleNamespace(allowed=True))
    typed = {**CARD, "name": "rude"}
    assert labels._public_name(None, 1, typed, ("d", "Kefir", "Oak")) == ("Kefir", "Oak")
    assert labels._public_name(None, 1, typed, ("d", "t.me/x", "")) is None
    assert labels._public_name(None, 1, typed, ("d", "", "")) is None


@pytest.mark.parametrize("name", ["<b>x</b>", "write to @someone", "www.site", "call 0501234567", "a\u202eb"])
def test_names_with_links_and_contacts_are_refused(name):
    assert labels.checked({**CARD, "name": name}) is None


@pytest.mark.parametrize("product, last, grams", [
    ({"pack_g": 45}, None, [45, 23]), ({"pack_g": 870, "drink": True}, None, [200, 50, 100]),
    ({"pack_g": 400}, None, [50, 100, 400]), ({}, None, [50, 100, 200]), ({"serving_size_g": 30}, 70, [70, 30, 50]),
    ({"pack_g": 100}, 100, [100, 50])])
def test_portions_fit_the_package(product, last, grams):
    assert [g for g, _ in labels.portions(product, last)] == grams


def test_meal_from_a_label_and_from_a_guess():
    real = labels.eaten(CARD, EAN, 200, "uk")
    assert real["nutrition"]["calories"] == 102 and real["portion_unit"] == "ml"
    assert real["_source"] == {"kind": "barcode", "ean": EAN, "grams": 200, "eaten": [102, 6, 5, 8]}
    guess = labels.eaten(CARD, EAN, 200, "uk", guess=True)
    assert guess["_source"] == {"kind": "package", "guess": True}    # never the product's own meal
    assert labels.eaten({**CARD, "kcal": 900, "fat": 100}, "", 2000, "uk") is None


# ---------- lookup order ----------

@pytest.fixture
def base(monkeypatch):
    from lib import off
    env = {"own": None, "live": None}
    monkeypatch.setattr(labels, "personal", lambda ctx, ean: env["own"])

    def live(ean, strict=False):
        if isinstance(env["live"], Exception):
            raise env["live"]
        return env["live"]
    monkeypatch.setattr(off, "lookup_product", live)
    env["off"] = off
    return env


def test_typed_product_is_the_last_resort(base):
    ctx = SimpleNamespace(conn=None, user_id=1)
    typed, label = ({"source": s} for s in ("manual", "label"))
    base["own"], base["live"] = typed, {"source": "off"}
    assert labels.find(ctx, EAN)["source"] == "off"
    for miss in (None, base["off"].LookupUnavailable("x"), base["off"].IncompleteProduct("x")):
        base["live"] = miss
        assert labels.find(ctx, EAN)["source"] == "manual"
    base["own"] = label
    assert labels.find(ctx, EAN)["source"] == "label"
    base["own"] = None
    with pytest.raises(base["off"].IncompleteProduct):
        labels.find(ctx, EAN)


# ---------- ordinary photos ----------

@pytest.mark.parametrize("kind, sure, read", [("label", .9, True), ("package", .9, True), ("label", .3, False),
                                              ("food", .99, False), ("barcode", .9, False)])
def test_only_a_clear_package_is_read(monkeypatch, kind, sure, read):
    monkeypatch.setattr(packages, "_small", lambda b: b)
    monkeypatch.setattr(image_router, "classify_image", lambda b, caption="": {"kind": kind, "confidence": sure})
    monkeypatch.setattr(labels, "readable", lambda b: {"name": "x"})
    assert packages.look(b"x") == ({"name": "x"} if read else None)


def test_a_failed_look_never_breaks_the_meal(monkeypatch):
    monkeypatch.setattr(packages, "_small", lambda b: 1 / 0)
    assert packages.Look(b"x").result() is None


def test_package_photo_needs_both_flags(monkeypatch):
    for value, on in (("image_router=on,package_photo=on", True), ("image_router=on", False), ("package_photo=on", False)):
        monkeypatch.setenv("FEATURES", value)
        assert packages.enabled(1) is on


# ---------- chat ----------

@pytest.fixture
def chat(monkeypatch):
    env = {"sent": [], "state": [], "pending": [], "known": None, "obj": {}, "allowed": True}
    monkeypatch.setenv("FEATURES", "image_router=on,package_photo=on")
    monkeypatch.setattr(config, "WEBHOOK_SECRET", "s")
    monkeypatch.setattr(barcode_flow, "send_message", lambda c, text, reply_markup=None, **kw: env["sent"].append((text, reply_markup)))
    monkeypatch.setattr(barcode_flow, "send_chat_action", lambda *a: None)
    monkeypatch.setattr(barcode_flow, "get_file_bytes", lambda f: b"img")
    monkeypatch.setattr(barcode_flow, "_enforce_quota", lambda *a: True)
    monkeypatch.setattr("lib.quotas.consume", lambda *a: SimpleNamespace(allowed=env["allowed"], reason="ok"))
    monkeypatch.setattr(barcode_flow, "set_awaiting_input", lambda c, u, s: env["state"].append(s))
    monkeypatch.setattr(barcode_flow, "_meal_type_by_local_hour", lambda p: "snack")
    monkeypatch.setattr(barcode_flow, "save_pending_analysis", lambda c, u, mt, pseudo, **kw: env["pending"].append(pseudo))
    monkeypatch.setattr(barcode_flow, "get_pending_analysis",
                        lambda c, u: {"analysis": env["pending"][-1]} if env["pending"] else None)
    monkeypatch.setattr(barcode_flow, "find_product", lambda c, u, ean: env["known"])
    monkeypatch.setattr("lib.app_api_more._last_grams", lambda ctx, ean: None)
    monkeypatch.setattr("lib.handlers.recognition.remember_photo", lambda *a: None)
    monkeypatch.setattr(labels, "readable", lambda b: env["obj"])
    monkeypatch.setattr(labels, "sharing", lambda c, u: None)
    monkeypatch.setattr("lib.quota_ledger.settle", lambda *a, **k: None)
    return env


class _Conn:
    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a):
        pass

    def fetchone(self):
        return None

    def commit(self):
        pass

    rollback = commit


MESSAGE = {"chat": {"id": 1}, "from": {"id": 1}, "photo": [{"file_id": "f", "file_size": 1000}]}
UK = {"lang": "uk", "user_id": 1}


def _buttons(sent):
    return [b["callback_data"] for row in sent[-1][1]["inline_keyboard"] for b in row]


def test_chat_label_opens_the_portion_picker(chat):
    chat["obj"] = {**CARD, "ean": EAN, "pack": 870, "pack_unit": "ml", "drink": True}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is True
    text, _ = chat["sent"][-1]
    assert "51" in text and "100 мл" in text and "≈" not in text
    assert _buttons(chat["sent"])[:3] == ["barcode:g:200", "barcode:g:50", "barcode:g:100"]
    pseudo = chat["pending"][-1]
    assert pseudo["card"]["pack"] == 870 and pseudo["receipt"]["signature"] and pseudo["ean"] == EAN


def test_chat_front_side_is_an_estimate_and_waits_for_the_table(chat):
    chat["obj"] = {"name": "Oat bar", "ean": None, "typical": {"unit": "g", "kcal": 400, "protein": 7, "fat": 12, "carbs": 64}}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is True
    assert "≈" in chat["sent"][-1][0] and "img:food" in _buttons(chat["sent"])
    assert chat["pending"][-1]["guess"] is True and chat["state"][-1] == labels.PHOTO_STATE
    # The table alone: the name comes from the front side.
    chat["obj"] = {**CARD, "name": None, "brand": None}
    waits = {**UK, "awaiting_input_type": labels.PHOTO_STATE}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), waits, asked=True) is True
    assert chat["pending"][-1]["card"]["name"] == "Oat bar" and chat["pending"][-1]["guess"] is False
    # Nobody waits for that table any more: this one is of another product.
    chat["pending"].append({**chat["pending"][0]})
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is True
    assert chat["state"][-1] == "label_name" and not chat["pending"][-1]["card"]["name"]


def test_chat_table_without_a_name_asks_for_it(chat):
    chat["obj"] = {**CARD, "name": None}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK, ean=EAN, asked=True) is True
    assert chat["state"][-1] == "label_name"
    barcode_flow.handle_label_name(_Conn(), 1, 1, "Кефір", UK)
    assert chat["pending"][-1]["card"]["name"] == "Кефір" and chat["pending"][-1]["ean"] == EAN


def test_chat_unreadable_label_falls_through_unless_asked(chat):
    chat["obj"] = {"name": None}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is False and not chat["sent"]
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK, asked=True) is True and chat["sent"]
    chat["allowed"] = False
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is False


def test_chat_known_product_beats_an_estimate(chat):
    chat["obj"] = {"name": "Oat bar", "ean": EAN, "typical": {"unit": "g", "kcal": 400, "protein": 7, "fat": 12, "carbs": 64}}
    chat["known"] = labels.as_product(EAN, CARD, "label")
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is True
    assert "≈" not in chat["sent"][-1][0] and "card" not in chat["pending"][-1]


def test_chat_unreadable_table_keeps_the_way_to_the_meal(chat):
    chat["obj"] = {"name": None}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK, asked=True) is True
    assert "img:food" in _buttons(chat["sent"])


def test_chat_other_barcode_in_the_photo_is_looked_up_or_asked_about(chat):
    chat["obj"] = {"name": "Oat bar", "ean": EAN}
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is False
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK, asked=True) is True
    assert chat["state"][-1] == labels.PHOTO_STATE + EAN
    chat["known"] = labels.as_product(EAN, CARD, "label")
    assert barcode_flow.handle_label_photo(_Conn(), dict(MESSAGE), UK) is True and "51" in chat["sent"][-1][0]


def test_chat_name_question_never_swallows_other_words(chat):
    chat["pending"].append({"_pending_kind": "barcode", "ean": EAN})
    assert barcode_flow.handle_label_name(_Conn(), 1, 1, "борщ 300 г", dict(UK)) is False  # noqa: i18n
    assert chat["state"][-1] is None and not chat["sent"]


def test_an_old_portion_button_cannot_log_a_nameless_label(chat):
    pending = {"meal_type": "snack", "analysis": {"_pending_kind": "barcode", "ean": EAN, "card": {**CARD, "name": ""}}}
    barcode_flow._save_barcode_meal(_Conn(), 1, 1, None, UK, pending, 100)
    assert chat["state"] == ["label_name"] and len(chat["sent"]) == 1


@pytest.mark.parametrize("kind, sure, code, state, asked, reads", [
    ("barcode", .95, EAN, "label_photo:", None, False),             # another product: to the lookup
    ("barcode", .95, EAN, "label_photo:" + EAN, True, True), ("label", .95, None, "label_photo:", True, True),
    ("food", .4, None, "label_photo:", False, True), ("other", .95, None, "label_photo:", False, True),
    ("food", .95, None, "label_photo:", None, False), ("package", .95, None, "", False, True)])
def test_the_router_while_a_table_is_wanted(monkeypatch, kind, sure, code, state, asked, reads):
    monkeypatch.setenv("FEATURES", "image_router=on,package_photo=on")
    calls, dropped = [], []
    monkeypatch.setattr(barcode_flow, "handle_label_photo", lambda *a, **kw: calls.append(kw) or False)
    monkeypatch.setattr(barcode_flow, "set_awaiting_input", lambda *a: dropped.append(1))
    ctx = {"profile": {"lang": "uk", "awaiting_input_type": state}}
    assert image_router._package(ctx, None, MESSAGE, 1, {"kind": kind, "confidence": sure, "barcode": code}) is False
    assert bool(calls) is reads and (not reads or calls[0]["asked"] is asked)
    assert bool(dropped) is (bool(state) and not reads)


def test_a_table_beside_a_barcode_without_the_label_reader(monkeypatch):
    monkeypatch.setenv("FEATURES", "image_router=on")
    result = {"kind": "label", "confidence": .95, "barcode": EAN}
    assert image_router._package({}, None, MESSAGE, 1, result) is False and result["kind"] == "barcode"


@pytest.mark.parametrize("text, amount", [("250 мл", 250), ("250ml", 250), ("180 г", 180), ("1,5 g", 1.5), ("90 гр.", 90)])  # noqa: i18n
def test_amounts_are_read_with_their_unit(chat, monkeypatch, text, amount):
    saved = []
    chat["pending"].append({"_pending_kind": "barcode", "unit": "ml"})
    monkeypatch.setattr(barcode_flow, "_save_barcode_meal", lambda *a: saved.append(a[-1]))
    barcode_flow.handle_barcode_grams_input(_Conn(), 1, 1, None, text, UK)
    assert saved == [amount]
    barcode_flow.handle_barcode_grams_input(_Conn(), 1, 1, None, "many", UK)
    assert "мл" in chat["sent"][-1][0]  # noqa: i18n


def test_strings_are_bilingual():
    uk, en = (json.load(open(f"lib/i18n/{lang}/labels.json", encoding="utf-8")) for lang in ("uk", "en"))
    assert set(uk) == set(en)
