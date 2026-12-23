"""POST /api/app, more actions (lib/app_api_more.py): barcode, restaurant
menu, report links, patterns, invite link.

Pure checks only; scripts/e2e_app_api_more.py runs every action through
the HTTP handler on a real local Postgres."""
from __future__ import annotations

import base64
import inspect
import json
import re
from datetime import datetime, timezone

import pytest

from lib import app_api, app_api_more, quotas


class _NoConn:
    """Any DB access fails the test: these paths must answer before it."""

    def cursor(self):
        raise AssertionError("no DB access expected")

    def rollback(self):
        pass

    def commit(self):
        pass


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_ui=on,insights=on,growth=on")
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid, "lang": "en"})
    monkeypatch.setattr("lib.product_labels.personal", lambda ctx, ean: None)
    for name, fn in app_api_more.ACTIONS.items():
        monkeypatch.setitem(app_api.ACTIONS, name, fn)


def _call(action, **body):
    return app_api.handle(_NoConn(), {"id": 5}, {"action": action, **body})


def _allow(monkeypatch, spent=None):
    def consume(conn, uid, action):
        if spent is not None:
            spent.append(action)
        return quotas.QuotaResult(True, "ok", "free")
    monkeypatch.setattr(quotas, "consume", consume)


_JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 64).decode()
PRODUCT = {"ean": "4820000000001", "name": "Greek yogurt 2%", "brand": "Halychyna",
           "per_100g": {"calories": 66.0, "protein_g": 8.5, "carbs_g": 3.9, "fat_g": 2.0,
                        "fiber_g": 0.0, "sugar_g": 3.9},
           "serving_size_g": 140.0}


def test_every_action_is_registered_and_named_like_the_app():
    assert set(app_api_more.ACTIONS) == {
        "barcode_lookup", "barcode_log", "menu_read", "menu_log", "report_list",
        "report_create", "report_revoke", "patterns", "referral_get"}
    for fn in app_api_more.ACTIONS.values():
        assert list(inspect.signature(fn).parameters) == ["ctx", "body"]


def test_module_imports_app_api_lazily():
    src = inspect.getsource(app_api_more)
    top = src.split("\ndef ", 1)[0]
    assert "from lib.app_api import" not in top and "import lib.app_api" not in top


def test_actions_reuse_the_chats_functions():
    src = inspect.getsource(app_api_more)
    for core in ("= find(ctx, ean)", "product_labels.meal(", "_spend(ctx, \"barcode\")",
                 "BARCODE_GRAMS_MAX", "_spend(ctx, \"menu_ocr\")", "analyze_menu(",
                 "prompt_allergens(ctx.conn, ctx.user_id)", "validate_analysis(", "dh.save_analysed(",
                 "_meal_type_by_local_hour(", "reports.create_link(", "reports.list_links(",
                 "reports.revoke_link(", "reports.allowed_periods(", "summary.full_access(",
                 "patterns.find_patterns(", "patterns.suspicious_text(", "referrals.summary("):
        assert core in src, core


# ---------------------------------------------------------- validation --

@pytest.mark.parametrize("ean", [None, "", "1234567", "123456789012345", "12345abc",
                                 " 4820 000", 4.5, True, ["4820000000001"]])
def test_barcode_ean_is_checked_before_quota_and_db(on, ean):
    for action in ("barcode_lookup", "barcode_log"):
        code, out = _call(action, ean=ean, grams=100)
        assert (code, out["error"]) == (400, "bad_request")


@pytest.mark.parametrize("grams", [None, 0, 0.5, 2001, -5, 10**400, "100", True, float("nan")])
def test_barcode_grams_are_checked_before_quota_and_db(on, grams):
    code, out = _call("barcode_log", ean="4820000000001", grams=grams)
    assert (code, out["error"]) == (400, "bad_request")


def test_barcode_grams_limit_is_the_chats():
    from lib.handlers.barcode_flow import BARCODE_GRAMS_MAX
    assert BARCODE_GRAMS_MAX == 2000
    assert "BARCODE_GRAMS_MAX" in inspect.getsource(app_api_more.act_barcode_log)


def test_gtin14_without_a_product_is_not_found_without_quota(on, monkeypatch):
    monkeypatch.setattr(quotas, "consume", lambda *a: pytest.fail("quota spent"))
    code, out = _call("barcode_lookup", ean="12345678901234")
    assert (code, out["error"]) == (404, "not_found") and out["message"]


@pytest.mark.parametrize("photo", [None, "", "not base64!!", base64.b64encode(b"GIF89a....").decode()])
def test_menu_photo_is_checked_before_quota(on, monkeypatch, photo):
    monkeypatch.setattr(quotas, "consume", lambda *a: pytest.fail("quota spent"))
    code, out = _call("menu_read", photo=photo)
    assert (code, out["error"]) == (400, "bad_request")


@pytest.mark.parametrize("dish", [
    None, "Borscht", {}, {"name": ""}, {"name": "  "}, {"name": "x" * 121},
    {"name": "Pasta", "kcal": "780"}, {"name": "Pasta", "kcal": True},
    {"name": "Pasta", "kcal": -1}, {"name": "Pasta", "kcal": 5001},
    {"name": "Pasta", "kcal": 700, "fat": 501}, {"name": "Pasta", "kcal": 700, "allergens": "nuts"},
])
def test_menu_dish_is_checked_before_db(on, dish):
    code, out = _call("menu_log", dish=dish)
    assert (code, out["error"]) == (400, "bad_request")


@pytest.mark.parametrize("body,status", [
    ({"kind": "boss", "days": 7}, "bad_kind"),
    ({"days": 7}, "bad_kind"),
    ({"kind": "coach", "days": "7"}, "bad_period"),
    ({"kind": "doctor", "days": True}, "bad_period"),
    ({"kind": "coach"}, "bad_period"),
])
def test_report_create_checks_input_before_db(on, body, status):
    assert _call("report_create", **body) == (200, {"status": status})


@pytest.mark.parametrize("rid", [None, 0, -1, "x", True, 1.8, 2**63, float("inf")])
def test_report_revoke_needs_an_id_before_db(on, rid):
    assert _call("report_revoke", id=rid)[0] == 400


@pytest.mark.parametrize("action,body", [
    ("report_list", {}), ("report_create", {"kind": "coach", "days": 7}),
    ("report_revoke", {"id": 3}), ("patterns", {}), ("referral_get", {}),
])
def test_feature_flags_gate_like_the_chat(monkeypatch, action, body):
    monkeypatch.setenv("FEATURES", "app_ui=on,insights=off,growth=off")
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid})
    monkeypatch.setitem(app_api.ACTIONS, action, app_api_more.ACTIONS[action])
    code, out = _call(action, **body)
    assert (code, out["error"]) == (403, "unavailable")


# ------------------------------------------------------------- quotas --

@pytest.mark.parametrize("reason,status,code", [
    ("over", 429, "daily_limit"), ("premium_only", 403, "premium_required"),
    ("spend_cap", 503, "unavailable"),
])
def test_refused_quota_stops_before_off_and_the_model(on, monkeypatch, reason, status, code):
    spent = []

    def consume(conn, uid, action):
        spent.append(action)
        return quotas.QuotaResult(False, reason, "free", limit=0)
    monkeypatch.setattr(quotas, "consume", consume)
    monkeypatch.setattr(quotas, "rejection_text", lambda *a: "<b>limit</b>")
    monkeypatch.setattr("lib.off.lookup_product", lambda ean, **kw: pytest.fail("OFF called"))
    monkeypatch.setattr("lib.openai_vision.analyze_menu", lambda *a, **k: pytest.fail("model called"))
    for action, body in (("barcode_lookup", {"ean": "4820000000001"}),
                         ("barcode_log", {"ean": "4820000000001", "grams": 140}),
                         ("menu_read", {"photo": _JPEG})):
        got, out = _call(action, **body)
        assert (got, out["error"], out["message"]) == (status, code, "limit")
    assert spent == ["barcode", "barcode", "menu_ocr"]


# ------------------------------------------------------------- shapes --

def test_barcode_lookup_shape(on, monkeypatch):
    spent = []
    _allow(monkeypatch, spent)
    monkeypatch.setattr("lib.off.lookup_product", lambda ean, **kw: dict(PRODUCT, ean=ean))
    code, out = _call("barcode_lookup", ean="04820000000001")       # GTIN-14 -> EAN-13
    assert code == 200 and spent == ["barcode"]
    assert out == {"product": {"ean": "4820000000001", "name": "Greek yogurt 2%", "brand": "Halychyna",
                               "kcal_100g": 66, "protein_100g": 8.5, "carbs_100g": 3.9,
                               "fat_100g": 2, "serving_g": 140, "unit": "g", "source": "off",
                               "pack_g": None, "drink": False, "last_g": None}}


def test_barcode_lookup_without_brand_or_serving(on, monkeypatch):
    _allow(monkeypatch)
    monkeypatch.setattr("lib.off.lookup_product",
                        lambda ean, **kw: dict(PRODUCT, brand="", serving_size_g=None))
    _, out = _call("barcode_lookup", ean="4820000000001")
    assert out["product"]["brand"] is None and out["product"]["serving_g"] is None


def test_barcode_not_found(on, monkeypatch):
    _allow(monkeypatch)
    monkeypatch.setattr("lib.off.lookup_product", lambda ean, **kw: None)
    code, out = _call("barcode_lookup", ean="4820000000001")
    assert (code, out["error"]) == (404, "not_found") and out["message"]


@pytest.fixture
def saved(monkeypatch):
    """Captures what would be saved; the FullMeal is the saved analysis."""
    got: dict = {}

    def save_analysed(conn, uid, profile, analysis, raw, *, note, file_id="", meal_type=None):
        got.update(analysis=analysis, raw=raw, note=note, meal_type=meal_type)
        return {"meal_id": 77, "meal_type": meal_type}
    monkeypatch.setattr("lib.handlers.diary.save_analysed", save_analysed)
    monkeypatch.setattr("lib.diary.get_meal", lambda conn, mid, uid: {"id": mid})
    monkeypatch.setattr("lib.handlers.common._meal_type_by_local_hour", lambda profile: "lunch")
    monkeypatch.setattr(app_api, "_meal_full", lambda ctx, meal: {"id": meal["id"], "full": True})
    return got


def test_barcode_log_saves_the_chats_analysis(on, monkeypatch, saved):
    spent = []
    _allow(monkeypatch, spent)
    monkeypatch.setattr("lib.off.lookup_product", lambda ean, **kw: dict(PRODUCT))
    code, out = _call("barcode_log", ean="4820000000001", grams=140)
    assert (code, out) == (200, {"id": 77, "full": True})          # a bare FullMeal, as the app reads it
    a = saved["analysis"]
    assert a["_source"] == {"kind": "barcode", "ean": "4820000000001", "grams": 140,
                            "eaten": [a["nutrition"][k] for k in ("calories", "protein_g", "fat_g", "carbs_g")]}
    assert a["nutrition"]["calories"] == round(66 * 1.4, 1)
    assert a["dish_name"] == "Halychyna Greek yogurt 2%"
    assert saved["meal_type"] == "lunch" and saved["note"] == ""
    assert json.loads(saved["raw"])["estimated_portion"] == "140g"   # the card keeps the portion
    assert spent == ["barcode"]


def test_barcode_log_refuses_a_portion_over_the_meal_bounds(on, monkeypatch, saved):
    _allow(monkeypatch)
    oil = dict(PRODUCT, per_100g={"calories": 900, "protein_g": 0, "carbs_g": 0, "fat_g": 100,
                                  "fiber_g": 0, "sugar_g": 0})
    monkeypatch.setattr("lib.off.lookup_product", lambda ean, **kw: oil)
    code, out = _call("barcode_log", ean="4820000000001", grams=2000)
    assert (code, out["error"]) == (400, "bad_request") and out["message"]
    assert not saved


def test_menu_read_shape_and_allergens(on, monkeypatch):
    spent, seen = [], {}
    _allow(monkeypatch, spent)
    monkeypatch.setattr("lib.health.prompt_allergens", lambda conn, uid: ["nuts"])

    def analyze_menu(images, language, allergens):
        seen.update(n=len(images), language=language, allergens=allergens)
        return [{"name": "Chicken salad", "calories": 420.4, "protein_g": 34, "carbs_g": 18.2,
                 "fat_g": 22, "confidence": 0.9, "portion_note": "dressing on the side",
                 "allergen_flags": [{"allergen": "nuts", "confidence": "high"}]},
                {"name": "Borscht", "calories": 310, "protein_g": 9, "carbs_g": 32, "fat_g": 15,
                 "confidence": 0.7, "portion_note": ""}], "{}"
    monkeypatch.setattr("lib.openai_vision.analyze_menu", analyze_menu)
    code, out = _call("menu_read", photo=_JPEG)
    assert code == 200 and spent == ["menu_ocr"]
    assert seen == {"n": 1, "language": "English", "allergens": ["nuts"]}
    assert out["dishes"][0] == {"name": "Chicken salad", "kcal": 420, "protein": 34, "carbs": 18,
                                "fat": 22, "note": "dressing on the side", "allergens": ["nuts"],
                                "confidence": 0.9}
    assert out["dishes"][1]["note"] == "" and out["dishes"][1]["allergens"] == []


def test_menu_read_failure_is_a_502_with_the_bots_words(on, monkeypatch):
    _allow(monkeypatch)
    monkeypatch.setattr("lib.health.prompt_allergens", lambda conn, uid: [])

    def boom(*a, **k):
        raise RuntimeError("timeout")
    monkeypatch.setattr("lib.openai_vision.analyze_menu", boom)
    code, out = _call("menu_read", photo=_JPEG)
    assert (code, out["error"]) == (502, "failed") and out["message"]


def test_menu_log_builds_the_chats_dish_analysis(on, saved):
    dish = {"name": "Chicken salad", "kcal": 420, "protein": 34, "carbs": 18, "fat": 22,
            "note": "dressing on the side", "allergens": ["peanut", "peanut", "plutonium"],
            "confidence": 0.9}
    code, out = _call("menu_log", dish=dish)
    assert (code, out) == (200, {"id": 77, "full": True})
    a = saved["analysis"]
    assert a["dish_name"] == a["description"] == "Chicken salad"
    assert a["estimated_portion"] == "dressing on the side"
    assert a["portion_reasoning"].endswith("90%")
    assert a["allergen_flags"] == [{"allergen": "peanut", "confidence": "medium"}]
    assert a["nutrition"] == {"calories": 420.0, "protein_g": 34.0, "carbs_g": 18.0, "fat_g": 22.0,
                              "fiber_g": 0.0, "sugar_g": 0.0}
    assert a["_source"] == {"kind": "menu_ocr"} and saved["meal_type"] == "lunch"


def test_menu_log_mock_shaped_dish_is_enough(on, saved):
    code, _ = _call("menu_log", dish={"name": "Borscht", "kcal": 310, "protein": 9, "carbs": 32,
                                      "fat": 15, "note": None})
    a = saved["analysis"]
    assert code == 200 and a["estimated_portion"] == "restaurant portion" and a["portion_reasoning"] == ""


@pytest.fixture
def reports_on(on, monkeypatch):
    monkeypatch.setattr("lib.summary.full_access", lambda conn, uid: False)
    monkeypatch.setattr("lib.handlers.insights._consent", lambda conn, uid: True)


def test_report_list_shape(reports_on, monkeypatch):
    exp = datetime(2026, 12, 26, 10, 30, tzinfo=timezone.utc)
    monkeypatch.setattr("lib.reports.list_links", lambda conn, uid: [
        {"id": 4, "kind": "doctor", "date_from": "2026-12-13", "date_to": "2026-12-19",
         "expires_at": exp, "views": 2}])
    assert _call("report_list") == (200, {
        "links": [{"id": 4, "kind": "doctor", "date_from": "2026-12-13", "date_to": "2026-12-19",
                   "expires_at": "2026-12-26T10:30:00Z", "views": 2}],
        "periods": [7], "max": 10})


def test_report_create_ok_and_refusals(reports_on, monkeypatch):
    exp = datetime(2026, 12, 26, 10, 30, tzinfo=timezone.utc)
    calls = []

    def create_link(conn, uid, kind, days, today, *, full, consent):
        calls.append((kind, days, full, consent))
        if days != 7:
            return "bad_period", None, None
        return "ok", "T" * 43, {"id": 9, "user_id": uid, "kind": kind, "date_from": "2026-12-13",
                                "date_to": "2026-12-19", "expires_at": exp}
    monkeypatch.setattr("lib.reports.create_link", create_link)
    monkeypatch.setattr("lib.reports.report_url", lambda token: "https://x.test/api/report?t=" + token)
    code, out = _call("report_create", kind="coach", days=7)
    assert code == 200 and out == {"status": "ok", "url": "https://x.test/api/report?t=" + "T" * 43,
                                   "link": {"id": 9, "kind": "coach", "date_from": "2026-12-13",
                                            "date_to": "2026-12-19",
                                            "expires_at": "2026-12-26T10:30:00Z", "views": 0}}
    assert _call("report_create", kind="coach", days=28) == (200, {"status": "bad_period"})
    assert calls == [("coach", 7, False, True), ("coach", 28, False, True)]


def test_report_revoke_unknown_link_is_404(reports_on, monkeypatch):
    monkeypatch.setattr("lib.reports.revoke_link", lambda conn, uid, lid: lid == 4)
    assert _call("report_revoke", id=4) == (200, {"ok": True})
    assert _call("report_revoke", id=5)[0] == 404


def test_patterns_shape(on, monkeypatch):
    from lib import patterns
    monkeypatch.setattr("lib.summary.full_access", lambda conn, uid: True)
    monkeypatch.setattr(patterns, "find_patterns",
                        lambda conn, uid, profile, today: patterns.Analysis(patterns.STATUS_NO_CONSENT))
    code, out = _call("patterns")
    assert code == 200 and out["status"] == "no_consent" and out["text"] and "<" not in out["text"]


def test_patterns_are_premium_like_the_chat(on, monkeypatch):
    monkeypatch.setattr("lib.summary.full_access", lambda conn, uid: False)
    code, out = _call("patterns")
    assert (code, out["error"]) == (403, "premium_required") and out["message"]


def test_referral_shape(on, monkeypatch):
    monkeypatch.setattr("lib.referrals.summary", lambda conn, uid: {
        "link": "https://t.me/kuswise_bot?start=ref_abcdefgh", "invited": 2, "rewarded": 1,
        "pending": 1, "bonus_days": 7, "min_days": 2})
    assert _call("referral_get") == (200, {
        "link": "https://t.me/kuswise_bot?start=ref_abcdefgh", "invited": 2, "rewarded": 1,
        "pending": 1, "bonus_days": 7, "min_days": 2})

@pytest.mark.parametrize("http_status, data, expected, reason", [
    (404, {}, 404, None),
    (200, {"status": 0}, 404, None),
    (429, {}, 502, None),
    (503, {}, 502, None),
    (200, {}, 502, None),
    (200, {"status": 1, "product": {"product_name": "Milk"}}, 404, "incomplete"),
    (200, {"status": 1, "product": {"product_name": "Milk",
        "nutriments": {"energy-kcal_100g": 60}}}, 404, "incomplete"),
])
def test_barcode_misses(on, monkeypatch, http_status, data, expected, reason):
    import httpx
    from lib import off
    _allow(monkeypatch)
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(http_status, json=data))
    for action in ("barcode_lookup", "barcode_log"):
        code, out = _call(action, ean="4820000000001", grams=100)
        assert (code, out.get("reason")) == (expected, reason)
        assert out["message"] and out["error"] == ("failed" if expected == 502 else "not_found")
    if expected == 502:
        assert off.lookup_product("4820000000001") is None


def test_barcode_ukrainian_name_real_zeros_and_timeout(on, monkeypatch):
    import httpx
    _allow(monkeypatch)
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("offline")
    monkeypatch.setattr(httpx, "get", timeout)
    assert _call("barcode_lookup", ean="4820000000001")[0] == 502
    product = {"product_name_uk": "Вода", "nutriments": {
        "energy-kcal_100g": 0, "proteins_100g": 0, "fat_100g": 0, "carbohydrates_100g": 0}}
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json={"status": 1, "product": product}))
    code, out = _call("barcode_lookup", ean="4820000000001")
    assert code == 200 and out["product"]["name"] == "Вода" and out["product"]["kcal_100g"] == 0


def test_rud_barcode_and_search_agree_offline(on, monkeypatch, saved):
    from lib import food_library, off
    _allow(monkeypatch)
    monkeypatch.setattr(off.httpx, "get", lambda *a, **kw: pytest.fail("unexpected remote fetch"))
    assert len(off.VERIFIED_BARCODES) == 8
    for ean, key in off.VERIFIED_BARCODES.items():
        assert len(ean) == 13 and sum(int(n) * (1 if i % 2 == 0 else 3) for i, n in enumerate(ean)) % 10 == 0
        status, data = _call("barcode_lookup", ean=ean)
        assert status == 200
        p = data["product"]
        row = food_library.product(key, "en")
        assert not re.search("[а-яіїєґ]", row["name"].lower())
        assert f"{p['name']} · {p['brand']}" == row["name"]
        for nutrient in ("kcal", "protein", "fat", "carbs"):
            assert p[nutrient + "_100g"] == row[nutrient]
    status, _ = _call("barcode_log", ean="4823097814727", grams=150)
    assert status == 200 and saved["analysis"]["nutrition"]["calories"] == 193.2
