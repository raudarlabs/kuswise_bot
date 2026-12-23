"""Stream K (recognition and planning): photo router, barcode in chat,
delivery screenshots, Ukrainian dish variants, /plan budget mode.

Nothing here talks to Telegram, OpenAI or Postgres: model calls, Telegram
sends and DB helpers are monkeypatched; SQL goes to a recording fake
connection.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

import pytest

from lib import dishes, hooks, i18n, image_router, privacy
from lib.handlers import barcode_flow, recognition

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UID = 4242


# ---------- fakes ----------

class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        sql_n = " ".join(sql.split())
        self.conn.executed.append((sql_n, params))
        res = self.conn.responder(sql_n, params) or {}
        self._one = res.get("one")
        self._all = res.get("all", [])

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Conn:
    def __init__(self, responder=None):
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.responder = responder or (lambda sql, params: None)

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def sql(self, needle):
        return [(s, p) for s, p in self.executed if needle in s]


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv("FEATURES", "image_router=testers")
    monkeypatch.setenv("FEATURE_TESTERS", str(UID))


@pytest.fixture
def flag_off(monkeypatch):
    monkeypatch.delenv("FEATURES", raising=False)


@pytest.fixture
def sent(monkeypatch):
    """Capture Telegram calls made by the K modules."""
    out = {"messages": [], "toasts": [], "markups": [], "actions": []}

    def send_message(chat_id, text, reply_markup=None):
        out["messages"].append({"chat_id": chat_id, "text": text, "markup": reply_markup})
        return {"ok": True, "result": {"message_id": 99}}

    def answer(cb_id, text=None):
        out["toasts"].append(text)
        return {"ok": True}

    def edit_markup(chat_id, message_id, markup):
        out["markups"].append((chat_id, message_id, markup))
        return {"ok": True}

    for mod in (recognition, barcode_flow):
        monkeypatch.setattr(mod, "send_message", send_message)
        monkeypatch.setattr(mod, "answer_callback_query", answer, raising=False)
        monkeypatch.setattr(mod, "send_chat_action",
                            lambda chat_id, a: out["actions"].append(a), raising=False)
    monkeypatch.setattr(recognition, "edit_message_reply_markup", edit_markup)
    return out


def _photo_message(caption=None, uid=UID):
    msg = {
        "message_id": 7,
        "chat": {"id": uid},
        "from": {"id": uid, "first_name": "T"},
        "photo": [
            {"file_id": "small", "width": 90, "height": 120, "file_size": 2000},
            {"file_id": "mid", "width": 320, "height": 427, "file_size": 20000},
            {"file_id": "big", "width": 960, "height": 1280, "file_size": 200000},
        ],
    }
    if caption:
        msg["caption"] = caption
    return msg


PROFILE = {"user_id": UID, "lang": "uk", "daily_calorie_target": 2000, "timezone": "Europe/Kyiv"}


# ---------- dishes: lookup ----------

def test_find_dish_by_name_synonym_and_variant():
    assert dishes.find_dish("Борщ")[0]["id"] == "borshch"
    d, v = dishes.find_dish("борщ пісний")
    assert (d["id"], v["id"]) == ("borshch", "pisnyi")
    d, v = dishes.find_dish("Вареники з вишнею")
    assert (d["id"], v["id"]) == ("varenyky", "z_vyshneyu")
    assert dishes.find_dish("borscht")[0]["id"] == "borshch"
    assert dishes.find_dish("салат олів’є з куркою")[0]["id"] == "olivie"
    assert dishes.find_dish("pizza margherita") is None
    assert dishes.find_dish("") is None


def test_normalize_unifies_apostrophes_and_and_words():
    assert dishes.normalize("Олів’є") == dishes.normalize("олів'є") == dishes.normalize("ОЛІВʼЄ")
    assert dishes.normalize("картопля та гриби") == dishes.normalize("картопля й гриби")


def test_find_whole_dish_rejects_mixed_plates():
    assert dishes.find_whole_dish("Борщ зі сметаною")[0]["id"] == "borshch"
    assert dishes.find_whole_dish("Домашні вареники з картоплею")[1]["id"] == "z_kartopleyu"
    assert dishes.find_whole_dish("борщ з пампушками і салом") is None
    assert dishes.find_whole_dish("Котлета по-київськи з пюре") is None


def test_every_dish_variant_has_numbers_for_the_card():
    for d in dishes.all_dishes():
        assert dishes.default_variant(d) in d["variants"]
        for v in d["variants"]:
            assert v["per_100g"]["kcal"] > 0
            assert v.get("portion_g")


def test_dish_callback_data_fits_telegram_limit_for_every_variant():
    for d in dishes.all_dishes():
        for idx, _ in enumerate(d["variants"]):
            data = dishes.callback_data(9_999_999_999, dishes.MAX_PORTION_G, d["id"], idx)
            assert len(data.encode()) <= 64, data


def test_grams_from_text_and_estimate():
    assert dishes.grams_from_text("~300 г") == 300
    assert dishes.grams_from_text("1 bowl (350 g)") == 350
    assert dishes.grams_from_text("1 тарілка") is None
    assert dishes.grams_from_text("5 g") is None  # below the plausible bound
    v = dishes.default_variant(dishes.dish_by_id("borshch"))
    assert dishes.estimate_grams(v["per_100g"]["kcal"] * 3, v) == 300
    assert dishes.estimate_grams(0, v) == v["portion_g"]
    assert dishes.estimate_grams(100000, v) == v["portion_g"]


# ---------- dishes: analysis integration ----------

def _analysis(name, kcal=400, portion="~300 г"):
    return {"dish_name": name, "description": name, "estimated_portion": portion,
            "nutrition": {"calories": kcal, "protein_g": 10, "carbs_g": 40, "fat_g": 20,
                          "fiber_g": 1, "sugar_g": 5}}


def test_apply_reference_off_without_flag(flag_off):
    assert dishes.apply_reference(_analysis("Борщ"), None, UID) is None


def test_apply_reference_uses_named_variant_and_model_grams(flag_on):
    conn = _Conn()
    out = dishes.apply_reference(_analysis("Борщ пісний"), conn, UID)
    pisnyi = dishes.variant_by_id(dishes.dish_by_id("borshch"), "pisnyi")
    assert out["_dish"] == {"id": "borshch", "variant": "pisnyi", "grams": 300, "remembered": None}
    assert out["nutrition"]["calories"] == round(pisnyi["per_100g"]["kcal"] * 3, 1)
    assert out["nutrition"]["sugar_g"] == 5.0  # the model's sugar is kept


def test_apply_reference_prefers_remembered_choice(flag_on):
    conn = _Conn(lambda sql, p: {"one": ("z_kvasoleyu",)} if "FROM dish_choices" in sql else None)
    out = dishes.apply_reference(_analysis("Борщ"), conn, UID)
    assert out["_dish"]["variant"] == "z_kvasoleyu"
    assert out["_dish"]["remembered"] == "z_kvasoleyu"


def test_apply_reference_leaves_unknown_and_mixed_meals(flag_on):
    assert dishes.apply_reference(_analysis("Піца маргарита"), _Conn(), UID) is None
    assert dishes.apply_reference(_analysis("Борщ з пампушками і салом"), _Conn(), UID) is None


def test_set_choice_upserts():
    conn = _Conn()
    dishes.set_choice(conn, UID, "borshch", "pisnyi")
    sql, params = conn.sql("INSERT INTO dish_choices")[0]
    assert "ON CONFLICT (user_id, dish_id)" in sql
    assert params == (UID, "borshch", "pisnyi")
    assert conn.commits == 1


# ---------- dishes: meal card buttons ----------

def test_variant_rows_on_saved_meal(flag_on):
    meal = {"id": 55, "user_id": UID, "description": "Борщ", "calories": 159}
    rows = dishes.variant_rows(meal, PROFILE)
    buttons = [b for r in rows for b in r]
    assert len(buttons) == len(dishes.dish_by_id("borshch")["variants"])
    assert all(len(r) <= 2 for r in rows)
    assert buttons[0]["text"].startswith("✓ ")  # default variant is current
    assert buttons[0]["callback_data"] == "dish:s:55:300:borshch:0"


def test_variant_rows_marks_applied_and_remembered(flag_on):
    meal = {"id": 55, "user_id": UID, "description": "Борщ (пісний)",
            "_dish": {"id": "borshch", "variant": "pisnyi", "grams": 350,
                      "remembered": "z_myasom"}}
    rows = dishes.variant_rows(meal, PROFILE)
    by_id = {b["callback_data"].rsplit(":", 1)[1]: b["text"] for r in rows for b in r}
    texts = list(by_id.values())
    assert any(t.startswith("✓ ") and "пісний" in t for t in texts)
    assert any(t.startswith("⭐ ") for t in texts)
    assert all(":350:" in b["callback_data"] for r in rows for b in r)


def test_variant_rows_none_without_id_flag_or_dish(flag_on, monkeypatch):
    assert dishes.variant_rows({"description": "Борщ"}, PROFILE) is None
    assert dishes.variant_rows({"id": 1, "user_id": UID, "description": "Піца"}, PROFILE) is None
    monkeypatch.delenv("FEATURES")
    assert dishes.variant_rows({"id": 1, "user_id": UID, "description": "Борщ"}, PROFILE) is None


def test_extra_rows_hook_registered_and_isolated(flag_on):
    hooks.register("meal_card.extra_rows", dishes._extra_rows_provider)
    assert dishes._extra_rows_provider in hooks.providers("meal_card.extra_rows")
    out = hooks.collect("meal_card.extra_rows", {"id": 3, "user_id": UID, "description": "Сирники"}, PROFILE)
    assert out and out[0][0][0]["callback_data"].startswith("dish:s:3:")


# ---------- image router: pure parts ----------

def test_caption_rules():
    assert image_router.caption_kind("штрихкод") == "barcode"
    assert image_router.caption_kind("Меню") == "menu"
    assert image_router.caption_kind("холодильник, що приготувати?") == "pantry"
    # a meal can be captioned with these, so they only hint the model
    assert image_router.caption_kind("Glovo, доставка") is None
    assert image_router.caption_kind("обід з меню") is None
    assert image_router.caption_kind("bean salad") is None
    assert image_router.caption_kind(None) is None


def test_ean_checksum():
    assert image_router.ean_checksum_ok("5449000000996")
    assert image_router.ean_checksum_ok("96385074")
    assert not image_router.ean_checksum_ok("5449000000997")
    assert not image_router.ean_checksum_ok("12345")
    assert image_router.clean_barcode("5 449000 000996") == "5449000000996"
    assert image_router.clean_barcode("") is None


def test_parse_classification_degrades_to_food():
    ok = image_router.parse_classification(
        '{"kind": "barcode", "confidence": 0.93, "barcode": "5449000000996", "service": ""}')
    assert ok == {"kind": "barcode", "confidence": 0.93, "barcode": "5449000000996", "service": None}
    assert image_router.parse_classification("nonsense")["kind"] == "food"
    assert image_router.parse_classification('{"kind": "rocket"}')["confidence"] == 0.0
    assert image_router.parse_classification('```json\n{"kind":"menu","confidence":2}\n```') == \
        {"kind": "menu", "confidence": 1.0, "barcode": None, "service": None}


def test_parse_delivery_bounds_and_drops_bad_rows():
    raw = json.dumps({"service": "glovo", "items": [
        {"name": "Піца Маргарита", "qty": 2, "grams": 900, "calories": 2100,
         "protein_g": 90, "carbs_g": 250, "fat_g": 80},
        {"name": "", "calories": 100},
        {"name": "Доставка", "calories": 0},
        {"name": "x" * 200, "qty": 999, "calories": 99999, "grams": -5, "fat_g": "NaN"},
    ] + [{"name": f"n{i}", "calories": 10} for i in range(30)]})
    order = image_router.parse_delivery(raw)
    assert order["service"] == "glovo"
    assert order["items"][0]["qty"] == 2
    big = order["items"][1]
    assert len(big["name"]) == 80 and big["qty"] == image_router.MAX_ITEM_QTY
    assert big["calories"] == image_router.MAX_ITEM_KCAL and big["grams"] == 0 and big["fat_g"] == 0
    assert len(order["items"]) <= image_router.MAX_DELIVERY_ITEMS
    assert image_router.parse_delivery("[]") == {"service": "other", "items": []}


def test_pick_thumb_prefers_small_but_readable():
    msg = _photo_message()
    assert image_router.pick_thumb(msg["photo"])["file_id"] == "mid"
    assert image_router.pick_thumb(msg["photo"][:1])["file_id"] == "small"
    assert image_router.pick_thumb([]) == {}


def test_classify_call_is_low_detail_and_small(monkeypatch):
    seen = {}

    def fake_completion(**kw):
        seen.update(kw)
        return '{"kind": "delivery", "confidence": 0.8, "service": "bolt"}'

    monkeypatch.setattr(image_router, "chat_completion", fake_completion)
    out = image_router.classify_image(b"\xff\xd8jpeg", caption="Bolt")
    assert out["kind"] == "delivery" and out["service"] == "bolt"
    assert seen["max_output_tokens"] <= 100
    assert seen["response_format"] == {"type": "json_object"}
    parts = seen["messages"][1]["content"]
    assert parts[-1]["image_url"]["detail"] == "low"
    assert "Caption (data)" in parts[0]["text"]


# ---------- image router: the hook ----------

@pytest.fixture
def router(monkeypatch, flag_on):
    """route_photo with Telegram download, model and handlers stubbed."""
    calls = {"download": [], "classify": [], "handled": []}
    result = {"kind": "food", "confidence": 0.9, "barcode": None, "service": None}

    monkeypatch.setattr("lib.telegram_helpers.get_file_bytes",
                        lambda fid: calls["download"].append(fid) or b"img")

    def fake_classify(image, caption=""):
        calls["classify"].append(caption)
        return dict(result)

    monkeypatch.setattr(image_router, "classify_image", fake_classify)
    monkeypatch.setattr("lib.quotas.consume", lambda conn, uid, action: _quota(True))
    monkeypatch.setattr(barcode_flow, "handle_barcode_photo",
                        lambda conn, m, p, digits_hint=None, image_bytes=None:
                        calls["handled"].append(("barcode", digits_hint)))
    monkeypatch.setattr("lib.handlers.menu.handle_menu_photo",
                        lambda conn, m, p: calls["handled"].append(("menu",)))
    monkeypatch.setattr(recognition, "handle_delivery_photo",
                        lambda conn, m, p, image_bytes=None: calls["handled"].append(("delivery",)))
    monkeypatch.setattr(recognition, "offer_pantry_choice",
                        lambda conn, m, p: calls["handled"].append(("pantry",)))
    hooks.register("photo.route", image_router.route_photo)
    calls["result"] = result
    return calls


def _quota(allowed, reason="ok"):
    from lib.quotas import QuotaResult
    return QuotaResult(allowed, reason, "legacy", limit=60, used=1)


def _ctx(message=None):
    return {"conn": _Conn(), "message": message or _photo_message(), "profile": PROFILE,
            "chat_id": UID, "user_id": UID}


def test_router_food_returns_false_and_reports_kind(router):
    ctx = _ctx()
    assert hooks.first_true("photo.route", ctx) is False
    assert ctx["image_kind"] == "food"
    assert router["download"] == ["mid"]  # the small thumbnail, not the full photo
    assert router["handled"] == []


@pytest.mark.parametrize("kind", ["barcode", "menu", "delivery", "pantry"])
def test_router_dispatches_each_kind(router, kind):
    router["result"].update(kind=kind, barcode="5449000000996" if kind == "barcode" else None)
    assert image_router.route_photo(_ctx()) is True
    assert router["handled"][0][0] == kind
    if kind == "barcode":
        assert router["handled"][0][1] == "5449000000996"


def test_router_low_confidence_goes_to_meal_analysis(router):
    router["result"].update(kind="delivery", confidence=0.4)
    assert image_router.route_photo(_ctx()) is False
    assert router["handled"] == []


def test_router_caption_decides_without_model(router):
    assert image_router.route_photo(_ctx(_photo_message(caption="меню"))) is True
    assert router["classify"] == [] and router["download"] == []
    assert router["handled"] == [("menu",)]


def test_router_off_skip_limit_and_errors(router, monkeypatch):
    # flag off for another user
    other = _photo_message(uid=1)
    assert image_router.route_photo({"conn": _Conn(), "message": other, "user_id": 1}) is False
    # a message K re-sent to the meal flow is not routed again
    skip = dict(_photo_message(), **{image_router.SKIP_KEY: True})
    assert image_router.route_photo(_ctx(skip)) is False
    # over the daily classification limit or at the spend cap: no model call
    seen = []
    monkeypatch.setattr("lib.quotas.consume",
                        lambda conn, uid, action: seen.append(action) or _quota(False, "over"))
    assert image_router.route_photo(_ctx()) is False
    assert seen == ["image_route"]
    # quota table down: fail closed (no model call), photo goes on
    monkeypatch.setattr("lib.quotas.consume", lambda conn, uid, action: _quota(True, "error"))
    assert image_router.route_photo(_ctx()) is False
    monkeypatch.setattr("lib.quotas.consume", lambda *a: 1 / 0)
    assert image_router.route_photo(_ctx()) is False
    assert router["classify"] == []
    # classifier error: photo goes on to the meal analysis
    monkeypatch.setattr("lib.quotas.consume", lambda conn, uid, action: _quota(True))
    monkeypatch.setattr(image_router, "classify_image", lambda *a, **k: 1 / 0)
    assert hooks.first_true("photo.route", _ctx()) is False


# ---------- pending store ----------

def test_pending_pop_claims_once_and_expires():
    now = datetime.now(timezone.utc)
    rows = [("delivery", json.dumps({"items": []}), now)]

    def responder(sql, params):
        if sql.startswith("DELETE FROM image_route_pending"):
            return {"one": rows.pop(0) if rows else None}
        return None

    conn = _Conn(responder)
    assert recognition.pop_pending(conn, UID, ("delivery",)) == {"items": [], "_kind": "delivery"}
    assert recognition.pop_pending(conn, UID, ("delivery",)) is None  # double tap
    rows.append(("pantry", "{}", now - timedelta(seconds=recognition.PENDING_TTL_S + 5)))
    assert recognition.pop_pending(conn, UID, ("pantry",)) is None
    sql, params = conn.sql("DELETE FROM image_route_pending")[0]
    assert "kind = ANY" in sql and params == (UID, ["delivery"])


# ---------- delivery (N18) ----------

ORDER = {"service": "glovo", "items": [
    {"name": "Піца <Маргарита>", "qty": 2, "grams": 900, "calories": 2100,
     "protein_g": 90, "carbs_g": 250, "fat_g": 80},
    {"name": "Кола", "qty": 1, "grams": 500, "calories": 210,
     "protein_g": 0, "carbs_g": 53, "fat_g": 0},
]}


def test_delivery_photo_preview(monkeypatch, sent):
    saved = {}
    monkeypatch.setattr(recognition, "_enforce_quota", lambda c, ch, u, a: a == "meal_photo")
    monkeypatch.setattr(recognition, "get_file_bytes", lambda fid: b"big")
    monkeypatch.setattr(recognition.image_router, "read_delivery", lambda b, language: ORDER)
    monkeypatch.setattr(recognition, "_meal_type_by_local_hour", lambda p: "lunch")
    monkeypatch.setattr(recognition, "save_pending",
                        lambda conn, uid, kind, payload: saved.update(kind=kind, payload=payload))
    recognition.handle_delivery_photo(_Conn(), _photo_message(), PROFILE)
    assert saved["kind"] == "delivery" and saved["payload"]["meal_type"] == "lunch"
    preview = sent["messages"][-1]
    assert "Glovo" in preview["text"]
    assert "&lt;Маргарита&gt;" in preview["text"] and "×2" in preview["text"]
    assert "2310" in preview["text"]  # total kcal
    assert preview["markup"]["inline_keyboard"][0][0]["callback_data"] == "img:dlv:ok"


def test_delivery_photo_without_items_offers_food_analysis(monkeypatch, sent):
    remembered = []
    monkeypatch.setattr(recognition, "_enforce_quota", lambda *a: True)
    monkeypatch.setattr(recognition, "get_file_bytes", lambda fid: b"big")
    monkeypatch.setattr(recognition.image_router, "read_delivery",
                        lambda b, language: {"service": "other", "items": []})
    monkeypatch.setattr(recognition, "save_pending",
                        lambda conn, uid, kind, payload: remembered.append(kind))
    recognition.handle_delivery_photo(_Conn(), _photo_message(), PROFILE)
    assert remembered == ["photo"]
    assert sent["messages"][-1]["markup"]["inline_keyboard"][0][0]["callback_data"] == "img:food"


def test_delivery_respects_photo_quota(monkeypatch, sent):
    monkeypatch.setattr(recognition, "_enforce_quota", lambda *a: False)
    monkeypatch.setattr(recognition.image_router, "read_delivery",
                        lambda *a, **k: pytest.fail("model called over quota"))
    recognition.handle_delivery_photo(_Conn(), _photo_message(), PROFILE)
    assert sent["messages"] == []


def _cb(data, message_extra=None):
    message = {"message_id": 99, "chat": {"id": UID}}
    message.update(message_extra or {})
    return {"id": "cb1", "from": {"id": UID, "first_name": "T"}, "data": data, "message": message}


def test_delivery_log_all_saves_tagged_meals(monkeypatch, sent):
    meals, logs = [], []
    pending = [{**ORDER, "meal_type": "dinner", "_kind": "delivery"}]
    monkeypatch.setattr(recognition, "pop_pending",
                        lambda conn, uid, kinds: pending.pop(0) if pending else None)
    monkeypatch.setattr(recognition, "save_meal",
                        lambda conn, uid, mt, a, photo_file_id, raw_response:
                        meals.append((mt, a, json.loads(raw_response))) or len(meals))
    monkeypatch.setattr(recognition, "upsert_daily_log_from_meal", lambda c, u, a: logs.append(a))
    monkeypatch.setattr(recognition, "update_streak_for_meal", lambda c, u, d: {})
    monkeypatch.setattr(recognition, "get_today_log", lambda c, u: {"calories": 2310})
    recognition.handle_callback(_Conn(), _cb("img:dlv:ok"), PROFILE)
    assert len(meals) == 2 and len(logs) == 2
    mt, analysis, raw = meals[0]
    assert mt == "dinner"
    assert analysis["description"] == "Піца <Маргарита> ×2 · доставка"
    assert analysis["nutrition"]["calories"] == 2100.0
    assert raw["_source"] == {"kind": "delivery", "service": "glovo"}
    assert "2310" in sent["messages"][-1]["text"]
    # a second tap finds nothing to save
    recognition.handle_callback(_Conn(), _cb("img:dlv:ok"), PROFILE)
    assert len(meals) == 2
    assert sent["toasts"][-1] == i18n.t("recognition_k.pending_expired", locale="uk")


# ---------- pantry choice and "it's my food" ----------

def test_pantry_choice_buttons(monkeypatch, sent):
    saved = {}
    monkeypatch.setattr(recognition, "save_pending",
                        lambda conn, uid, kind, payload: saved.update(kind=kind, payload=payload))
    recognition.offer_pantry_choice(_Conn(), _photo_message(), PROFILE)
    assert saved["kind"] == "pantry"
    assert saved["payload"]["message"]["photo"][-1]["file_id"] == "big"
    data = [b["callback_data"] for r in sent["messages"][-1]["markup"]["inline_keyboard"] for b in r]
    assert data == ["img:pan:cook", "img:pan:plan", "img:food", "img:cancel"]


@pytest.mark.parametrize("data,target", [
    ("img:pan:cook", "lib.handlers.plan.handle_fridge_photo"),
    ("img:pan:plan", "lib.handlers.plan.handle_plan_pantry_photo"),
    ("img:food", "lib.handlers.meal_flow.handle_photo"),
])
def test_pantry_buttons_hand_the_photo_on(monkeypatch, sent, data, target):
    got = []
    msg = recognition._slim_message(_photo_message())
    monkeypatch.setattr(recognition, "pop_pending",
                        lambda conn, uid, kinds: {"message": dict(msg), "_kind": kinds[0]})
    if target.endswith("handle_photo"):
        monkeypatch.setattr(target, lambda conn, m: got.append(m))
    else:
        monkeypatch.setattr(target, lambda conn, m, p: got.append(m))
    recognition.handle_callback(_Conn(), _cb(data), PROFILE)
    assert got and got[0]["photo"][-1]["file_id"] == "big"
    if data == "img:food":
        assert got[0][image_router.SKIP_KEY] is True  # not routed a second time


def test_img_callback_expired_and_cancel(monkeypatch, sent):
    monkeypatch.setattr(recognition, "pop_pending", lambda conn, uid, kinds: None)
    recognition.handle_callback(_Conn(), _cb("img:pan:cook"), PROFILE)
    assert sent["toasts"][-1] == i18n.t("recognition_k.pending_expired", locale="uk")
    recognition.handle_callback(_Conn(), _cb("img:cancel"), PROFILE)
    assert sent["toasts"][-1] == i18n.t("toast.cancelled", locale="uk")


# ---------- dish variant button ----------

def test_dish_callback_rewrites_meal_and_remembers(monkeypatch, sent, flag_on):
    recalcs = []
    monkeypatch.setattr(recognition, "get_meal_by_id",
                        lambda conn, mid, uid: {"id": mid, "date": "2026-12-16", "calories": 159})
    monkeypatch.setattr("lib.database.recalc_daily_log", lambda c, u, d: recalcs.append(d))
    conn = _Conn()
    card_markup = {"inline_keyboard": [
        [{"text": "E", "callback_data": "meal:x"}],
        [{"text": "a", "callback_data": "dish:s:55:300:borshch:0"},
         {"text": "b", "callback_data": "dish:s:55:300:borshch:1"}],
        [{"text": "c", "callback_data": "dish:s:55:300:borshch:2"}],
        [{"text": "F", "callback_data": "wb:y"}],
    ]}
    recognition.handle_callback(conn, _cb("dish:s:55:300:borshch:2", {"reply_markup": card_markup}), PROFILE)
    upd_sql, upd = conn.sql("UPDATE meals SET")[0]
    pisnyi = dishes.variant_by_id(dishes.dish_by_id("borshch"), "pisnyi")
    assert upd[1] == round(pisnyi["per_100g"]["kcal"] * 3, 1)
    assert upd[-2:] == (55, UID) and "WHERE id = %s AND user_id = %s" in upd_sql
    assert recalcs == ["2026-12-16"]
    assert conn.sql("INSERT INTO dish_choices")[0][1] == (UID, "borshch", "pisnyi")
    _, _, markup = sent["markups"][-1]
    rows = markup["inline_keyboard"]
    assert rows[0][0]["callback_data"] == "meal:x" and rows[-1][0]["callback_data"] == "wb:y"
    dish_buttons = [b for r in rows[1:-1] for b in r]
    assert len(dish_buttons) == len(dishes.dish_by_id("borshch")["variants"])
    assert [b for b in dish_buttons if b["text"].startswith("✓ ")][0]["callback_data"].endswith(":2")
    assert "300" in sent["messages"][-1]["text"]


def test_dish_callback_stale_or_forged(monkeypatch, sent):
    monkeypatch.setattr(recognition, "get_meal_by_id", lambda conn, mid, uid: None)
    conn = _Conn()
    recognition.handle_callback(conn, _cb("dish:s:55:300:borshch:0"), PROFILE)
    recognition.handle_callback(conn, _cb("dish:s:55:300:no_such_dish:0"), PROFILE)
    assert sent["toasts"] == [i18n.t("core_a.button_outdated", locale="uk")] * 2
    assert conn.sql("UPDATE meals") == []
    with pytest.raises(ValueError):  # the router answers "button out of date"
        recognition.handle_callback(conn, _cb("dish:s:x:300:borshch:0"), PROFILE)


# ---------- barcode from a chat photo (N15) ----------

PRODUCT = {"ean": "5449000000996", "name": "Coca-Cola <Zero>", "brand": "Coca-Cola",
           "per_100g": {"calories": 0.4, "protein_g": 0, "carbs_g": 0, "fat_g": 0},
           "serving_size_g": 330}


@pytest.fixture
def barcode_env(monkeypatch, sent):
    env = {"pending": [], "lookups": [], "reads": 0, "quota": []}
    monkeypatch.setattr(barcode_flow, "_enforce_quota",
                        lambda c, ch, u, action: env["quota"].append(action) or True)
    monkeypatch.setattr(barcode_flow, "_meal_type_by_local_hour", lambda p: "snack")
    monkeypatch.setattr(barcode_flow, "get_file_bytes", lambda fid: b"big")
    monkeypatch.setattr(barcode_flow, "save_pending_analysis",
                        lambda conn, uid, mt, pseudo, **kw: env["pending"].append((mt, pseudo)))
    monkeypatch.setattr(barcode_flow.off_mod, "lookup_product",
                        lambda ean, **kw: env["lookups"].append(ean) or env.get("product", PRODUCT))
    monkeypatch.setattr("lib.product_labels.personal", lambda ctx, ean: None)

    def read(b):
        env["reads"] += 1
        return env.get("read")

    monkeypatch.setattr(image_router, "read_barcode", read)
    monkeypatch.setattr(recognition, "save_pending",
                        lambda conn, uid, kind, payload: env.setdefault("remembered", []).append(kind))
    return env


def test_barcode_photo_with_valid_hint_skips_second_read(barcode_env, sent):
    barcode_flow.handle_barcode_photo(_Conn(), _photo_message(), PROFILE, digits_hint="5449000000996")
    assert barcode_env["reads"] == 0 and barcode_env["quota"] == ["barcode"]
    assert barcode_env["lookups"] == ["5449000000996"]
    mt, pseudo = barcode_env["pending"][0]
    assert mt == "snack" and pseudo["_pending_kind"] == "barcode"
    msg = sent["messages"][-1]
    assert "&lt;Zero&gt;" in msg["text"]
    data = [b["callback_data"] for r in msg["markup"]["inline_keyboard"] for b in r]
    assert "barcode:g:330" in data and "barcode:g:custom" in data


def test_barcode_photo_bad_hint_reads_full_photo(barcode_env, sent):
    barcode_env["read"] = "5449000000996"
    barcode_flow.handle_barcode_photo(_Conn(), _photo_message(), PROFILE, digits_hint="5449000000997")
    assert barcode_env["reads"] == 1 and barcode_env["lookups"] == ["5449000000996"]
    assert barcode_env["quota"] == ["meal_photo"]


def test_barcode_photo_unreadable_or_unknown_offers_fallbacks(barcode_env, sent):
    barcode_flow.handle_barcode_photo(_Conn(), _photo_message(), PROFILE)
    assert barcode_env["lookups"] == []
    data = [b["callback_data"] for r in sent["messages"][-1]["markup"]["inline_keyboard"] for b in r]
    assert data == ["img:food", "barcode:manual"]
    barcode_env["product"] = None
    barcode_flow.handle_barcode_photo(_Conn(), _photo_message(), PROFILE, digits_hint="96385074")
    assert "96385074" in sent["messages"][-1]["text"]
    assert barcode_env["remembered"] == ["photo", "photo"]
    assert barcode_env["pending"] == []


# ---------- wiring, strings, schema ----------

def _src(*parts):
    return open(os.path.join(ROOT, *parts), encoding="utf-8").read()


def test_webhook_wires_stream_k():
    src = _src("api", "webhook.py")
    assert re.search(r"from lib\.handlers import recognition as recognition_handlers .*# stream K", src)
    assert "data.startswith(recognition_handlers.PREFIXES)" in src
    assert recognition.PREFIXES == ("img:", "dish:")


def test_importing_recognition_registers_both_hooks():
    import importlib
    hooks._reset_for_tests()
    importlib.reload(image_router)
    importlib.reload(dishes)
    assert any(getattr(f, "__name__", "") == "route_photo" for f in hooks.providers("photo.route"))
    assert any(getattr(f, "__name__", "") == "_extra_rows_provider"
               for f in hooks.providers("meal_card.extra_rows"))


def test_recognition_strings_bilingual_and_render():
    uk = json.loads(_src("lib", "i18n", "uk", "recognition_k.json"))
    en = json.loads(_src("lib", "i18n", "en", "recognition_k.json"))
    assert set(uk) == set(en)
    assert all(k.startswith("recognition_k.") for k in uk)
    for key in uk:
        fields = set(re.findall(r"{(\w+)}", uk[key]))
        assert fields == set(re.findall(r"{(\w+)}", en[key])), key
        kw = {f: "1" for f in fields}
        assert i18n.t(key, locale="uk", **kw) and i18n.t(key, locale="en", **kw)


def test_stream_k_migrations_in_range_and_registered():
    from lib.migrations import RANGES, discover
    lo, hi = RANGES["K"]
    mine = [(i, n) for i, n in discover() if lo <= i <= hi]
    assert [n for _, n in mine] == ["m280_dish_choices", "m281_image_route_pending", "m282_plan_prefs"]
    for table in ("dish_choices", "image_route_pending", "plan_prefs"):
        assert privacy.USER_TABLES.get(table) == "user_id"
    for _, name in mine:
        src = _src("lib", "migrations", name + ".py")
        assert "DROP" not in src.upper() and "IF NOT EXISTS" in src


def test_callback_prefixes_are_owned():
    for src in (_src("lib", "dishes.py"), _src("lib", "handlers", "recognition.py")):
        for data in re.findall(r'"callback_data": "([a-z_]+:)', src):
            assert data in ("img:", "dish:", "barcode:"), data


# ---------- /plan budget mode (N17) ----------

from lib import mealplan  # noqa: E402
from lib.handlers import plan as plan_handlers  # noqa: E402

RAW_PLAN = {"days": [
    {"date_label": "Today", "slots": {
        "breakfast": {"name": "Вівсянка", "calories": 350, "protein_g": 12, "carbs_g": 55, "fat_g": 8,
                      "recipe": "...", "ingredients": [{"id": "oats", "g": 80}, {"id": "milk_2_5", "g": 200},
                                                       {"id": "Banana", "g": 100}]},
        "lunch": {"name": "Гречка з куркою", "calories": 600, "protein_g": 40, "carbs_g": 60, "fat_g": 15,
                  "recipe": "...", "ingredients": [{"id": "buckwheat", "g": 90},
                                                   {"id": "chicken_drumstick", "g": 200},
                                                   {"id": "other", "g": 10},
                                                   {"id": "eggs", "g": "x"}, {"id": "salt", "g": -1}]},
    }},
    {"date_label": "Tomorrow", "slots": {"dinner": {"name": "Яйця", "calories": 300, "ingredients":
                                                    [{"id": "eggs", "g": 120}]}}},
]}


def test_prices_table_helpers():
    assert mealplan.prices_date() == "16.12.2026"
    idx = mealplan.price_index()
    assert mealplan.unit_grams(idx["dill"]) == 70.0  # "Кріп 70 г"
    assert mealplan.unit_grams(idx["eggs"]) == 600.0
    assert mealplan.ingredient_cost("buckwheat", 1000) == pytest.approx(idx["buckwheat"]["price_uah"])
    assert mealplan.ingredient_cost("eggs", 60) == pytest.approx(idx["eggs"]["price_uah"] / 10)
    assert mealplan.ingredient_cost("caviar", 10) is None
    block = mealplan.price_list_block()
    assert block.count("\n") == len(idx) - 1 and "buckwheat (" in block


def test_attach_ingredients_and_cost():
    plan = mealplan.attach_ingredients(RAW_PLAN, mealplan.normalize_plan(RAW_PLAN))
    lunch = plan["days"][0]["slots"]["lunch"]["ingredients"]
    assert [i["id"] for i in lunch] == ["buckwheat", "chicken_drumstick", "other"]  # bad grams dropped
    assert plan["days"][0]["slots"]["breakfast"]["ingredients"][2]["id"] == "banana"
    assert plan["days"][2]["slots"]["breakfast"] is None
    cost = mealplan.plan_cost(plan)
    idx = mealplan.price_index()
    day0 = (idx["oats"]["price_uah"] * 0.08 + idx["milk_2_5"]["price_uah"] * 0.2
            + idx["banana"]["price_uah"] * 0.1 + idx["buckwheat"]["price_uah"] * 0.09
            + idx["chicken_drumstick"]["price_uah"] * 0.2)
    assert cost["per_day"][0] == round(day0)
    assert cost["per_day"][2] == 0 and cost["unpriced"] == 1
    assert cost["avg_per_day"] == round((day0 + idx["eggs"]["price_uah"] * 0.2) / 2)


def test_generate_priced_plan_prompt_and_budget(monkeypatch):
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return json.dumps(RAW_PLAN)

    monkeypatch.setattr(mealplan, "chat_completion", fake)
    plan = mealplan.generate_priced_plan(
        cal_target=2000, p_target=120, c_target=200, f_target=70,
        remaining={"calories": 1500}, goal="maintain", pantry="гречка", budget_uah_day=150)
    user = seen["messages"][1]["content"]
    assert "PRICE LIST" in user and "BUDGET" in user and "150 UAH" in user
    assert '"ingredients"' in seen["messages"][0]["content"]
    assert seen["max_output_tokens"] == mealplan.PRICED_PLAN_MAX_TOKENS
    assert plan["budget_uah_day"] == 150 and plan["pantry"] == "гречка" and plan["cost"]["total"] > 0
    mealplan.generate_priced_plan(cal_target=2000, p_target=1, c_target=1, f_target=1,
                                  remaining={}, goal="x")
    assert "BUDGET" not in seen["messages"][1]["content"]


def test_plan_prefs_sql():
    conn = _Conn(lambda sql, p: {"one": (250, None)} if "FROM plan_prefs" in sql else None)
    assert mealplan.get_plan_prefs(conn, UID) == {"budget_uah_day": 250, "trial_used": False}
    mealplan.set_budget(conn, UID, 150)
    mealplan.mark_budget_trial_used(conn, UID)
    assert conn.sql("INSERT INTO plan_prefs")[0][1] == (UID, 150)
    assert "COALESCE(plan_prefs.budget_trial_used_at, NOW())" in conn.sql("budget_trial_used_at, updated_at)")[0][0]
    assert mealplan.get_plan_prefs(_Conn(lambda s, p: 1 / 0), UID) == {"budget_uah_day": 0, "trial_used": False}


@pytest.fixture
def plan_env(monkeypatch, flag_on):
    env = {"messages": [], "toasts": [], "generated": [], "trial": [], "built": [],
           "prefs": {"budget_uah_day": 150, "trial_used": False}, "premium": False}
    monkeypatch.setattr(plan_handlers, "send_message",
                        lambda chat_id, text, reply_markup=None: env["messages"].append((text, reply_markup)))
    monkeypatch.setattr(plan_handlers, "answer_callback_query", lambda cb_id, text=None: env["toasts"].append(text))
    monkeypatch.setattr(mealplan, "get_plan_prefs", lambda conn, uid: dict(env["prefs"]))
    monkeypatch.setattr(mealplan, "set_budget", lambda conn, uid, b: env["prefs"].update(budget_uah_day=b))
    monkeypatch.setattr(mealplan, "mark_budget_trial_used", lambda conn, uid: env["trial"].append(uid))
    monkeypatch.setattr("lib.billing.is_premium", lambda conn, uid: env["premium"])

    def priced(budget_uah_day=None, **kw):
        env["generated"].append(("priced", budget_uah_day))
        plan = mealplan.attach_ingredients(RAW_PLAN, mealplan.normalize_plan(RAW_PLAN))
        plan.update(cost=mealplan.plan_cost(plan), budget_uah_day=budget_uah_day or 0)
        return plan

    monkeypatch.setattr(mealplan, "generate_priced_plan", priced)
    monkeypatch.setattr(mealplan, "generate_meal_plan",
                        lambda **kw: env["generated"].append(("plain", None)) or {"days": []})
    return env


KW = dict(cal_target=2000, p_target=1, c_target=1, f_target=1, remaining={}, goal="x")


def test_plan_flag_off_keeps_old_generator(plan_env, monkeypatch):
    monkeypatch.delenv("FEATURES")
    plan_handlers._k_generate_plan(_Conn(), UID, UID, PROFILE, **KW)
    assert plan_env["generated"] == [("plain", None)]


def test_budget_free_sample_then_premium_only(plan_env):
    plan = plan_handlers._k_generate_plan(_Conn(), UID, UID, PROFILE, **KW)
    assert plan_env["generated"] == [("priced", 150)] and plan_env["trial"] == [UID]
    assert plan["budget_trial"] is True
    plan_env["prefs"]["trial_used"] = True
    plan_handlers._k_generate_plan(_Conn(), UID, UID, PROFILE, **KW)
    assert plan_env["generated"][-1] == ("priced", 0)  # budget dropped, still priced
    assert plan_env["messages"][-1][0] == i18n.t("recognition_k.plan_budget_premium", locale="uk")
    plan_env["premium"] = True
    plan_handlers._k_generate_plan(_Conn(), UID, UID, PROFILE, **KW)
    assert plan_env["generated"][-1] == ("priced", 150) and plan_env["trial"] == [UID]


def test_plan_day_shows_cost_and_budget_button(plan_env):
    plan = plan_handlers._k_generate_plan(_Conn(), UID, UID, PROFILE, **KW)
    plan_handlers._send_plan_day(UID, 77, plan, 0, locale="uk")
    text, kb = plan_env["messages"][-1]
    assert f"₴{plan['cost']['total']}" in text and "16.12.2026" in text
    assert i18n.t("recognition_k.plan_budget_trial", locale="uk") in text
    rows = kb["inline_keyboard"]
    assert rows[-2][0]["callback_data"] == "plan:bud:77"
    assert rows[-1][0]["callback_data"] == "plan:cancel"
    # an old plan without cost renders exactly as before
    plan_handlers._send_plan_day(UID, 78, {"days": plan["days"]}, 0, locale="uk")
    assert all("plan:bud" not in b["callback_data"] for r in plan_env["messages"][-1][1]["inline_keyboard"] for b in r)


def test_budget_callbacks(plan_env, monkeypatch):
    monkeypatch.setattr(plan_handlers, "get_meal_plan", lambda conn, pid, uid: {"pantry": "курка, рис"})
    monkeypatch.setattr(plan_handlers, "_build_and_send_plan",
                        lambda conn, chat, uid, profile, pantry: plan_env["built"].append(pantry))
    plan_handlers.handle_plan_callback(_Conn(), _cb("plan:bud:77"), PROFILE)
    kb = plan_env["messages"][-1][1]["inline_keyboard"]
    data = [b["callback_data"] for r in kb for b in r]
    assert data == [f"plan:bset:77:{n}" for n in mealplan.BUDGET_OPTIONS]
    assert [b["text"] for r in kb for b in r if b["text"].startswith("✓")] == ["✓ ₴150/день"]
    plan_handlers.handle_plan_callback(_Conn(), _cb("plan:bset:77:250"), PROFILE)
    assert plan_env["prefs"]["budget_uah_day"] == 250 and plan_env["built"] == ["курка, рис"]
    # forged amount
    plan_handlers.handle_plan_callback(_Conn(), _cb("plan:bset:77:5"), PROFILE)
    assert plan_env["built"] == ["курка, рис"]
    # after the free sample, a non-Premium user cannot switch budget on
    plan_env["prefs"]["trial_used"] = True
    plan_handlers.handle_plan_callback(_Conn(), _cb("plan:bset:77:400"), PROFILE)
    assert plan_env["prefs"]["budget_uah_day"] == 250
    assert plan_env["messages"][-1][0] == i18n.t("recognition_k.plan_budget_premium", locale="uk")
    # switching it off is always allowed
    plan_handlers.handle_plan_callback(_Conn(), _cb("plan:bset:77:0"), PROFILE)
    assert plan_env["prefs"]["budget_uah_day"] == 0 and len(plan_env["built"]) == 2


def test_plan_callback_data_fits():
    for option in mealplan.BUDGET_OPTIONS:
        assert len(f"plan:bset:{2**63}:{option}".encode()) <= 64


def test_router_actions_are_priced_in_every_tier():
    from lib import quotas
    from lib.config import COST_RATES
    for tier in ("legacy", "free", "premium"):
        assert quotas.TIER_LIMITS[tier]["image_route"] > 0
    assert COST_RATES["image_route"] > 0
    for action in ("meal_photo", "barcode", "pantry_photo", "menu_ocr", "plan_generate"):
        assert quotas.limit_in_tier("legacy", action) is not None


def test_budget_upsell_carries_premium_buttons_when_billing_on(plan_env, monkeypatch):
    monkeypatch.setenv("FEATURES", "image_router=testers,billing=testers")
    monkeypatch.setattr("lib.handlers.payments.premium_screen",
                        lambda conn, uid, profile: ("t", {"inline_keyboard": [[{"text": "M", "callback_data": "pay:b:m"}]]}))
    plan_env["prefs"]["trial_used"] = True
    plan_handlers.handle_plan_callback(_Conn(), _cb("plan:bset:77:150"), PROFILE)
    assert plan_env["messages"][-1][1]["inline_keyboard"][0][0]["callback_data"] == "pay:b:m"


def test_photo_without_size_is_refused_before_quota(barcode_env, sent):
    msg = _photo_message()
    msg["photo"][-1].pop("file_size")
    barcode_flow.handle_barcode_photo(_Conn(), msg, PROFILE)
    assert barcode_env["quota"] == [] and barcode_env["reads"] == 0
    assert sent["messages"][-1]["text"] == i18n.t("errors.photo_too_large", locale="uk")


def test_menu_photo_through_router_reaches_real_menu_handler(monkeypatch, flag_on):
    """/menu without the command: a menu photo is routed to the existing
    F-9 OCR handler, which shows one "log" button per dish."""
    from lib.handlers import menu as menu_mod
    out, quota = [], []
    monkeypatch.setattr("lib.quotas.consume", lambda conn, uid, action: _quota(True))
    monkeypatch.setattr("lib.telegram_helpers.get_file_bytes", lambda fid: b"thumb")
    monkeypatch.setattr(image_router, "classify_image",
                        lambda image, caption="": {"kind": "menu", "confidence": 0.95,
                                                   "barcode": None, "service": None})
    monkeypatch.setattr(menu_mod, "_enforce_quota", lambda c, ch, u, a: quota.append(a) or True)
    monkeypatch.setattr(menu_mod, "get_file_bytes", lambda fid: b"full")
    monkeypatch.setattr(menu_mod, "set_awaiting_input", lambda c, u, s: None)
    monkeypatch.setattr(menu_mod, "analyze_menu", lambda imgs, language, allergens=None: (
        [{"name": "Борщ", "calories": 320, "protein_g": 12, "carbs_g": 30, "fat_g": 15,
          "confidence": 0.8}], "{}"))
    monkeypatch.setattr(menu_mod, "save_menu_ocr_result", lambda c, u, d: None)
    monkeypatch.setattr(menu_mod, "send_message",
                        lambda chat_id, text, reply_markup=None: out.append((text, reply_markup)))
    assert image_router.route_photo(_ctx()) is True
    assert quota == ["menu_ocr"]
    text, kb = out[-1]
    assert "Борщ" in text and kb["inline_keyboard"][0][0]["callback_data"] == "menu:log:0"
