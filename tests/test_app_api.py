"""POST /api/app: the shared API of the iPhone app and the Mini App (web build).

Pure checks only; scripts/e2e_app_api.py runs every action on a real local
Postgres."""
from __future__ import annotations

import json

import pytest

from lib import app_api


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
    monkeypatch.setenv("FEATURES", "app_ui=on")
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid, "lang": "uk"})


def test_unknown_action_is_bad_request(on):
    assert app_api.handle(_NoConn(), {"id": 5}, {"action": "drop_tables"}) == (
        400, {"ok": False, "error": "bad_request"})


def test_flag_off_means_unavailable(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_ui=off")
    code, body = app_api.handle(_NoConn(), {"id": 5}, {"action": "me"})
    assert (code, body["error"]) == (403, "unavailable")


@pytest.mark.parametrize("ml", [0, 49, 2001, "x", None, "inf"])
def test_water_amount_is_checked_before_db(on, ml):
    code, body = app_api.handle(_NoConn(), {"id": 5}, {"action": "water_add", "ml": ml})
    assert (code, body["error"]) == (400, "bad_request")


@pytest.mark.parametrize("kg", [29.9, 300.1, "abc", None])
def test_weight_is_checked_before_db(on, kg):
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "weight_add", "kg": kg})
    assert code == 400


@pytest.mark.parametrize("patch", [{"lang": "ru"}, {"goal": "bulk"}, {"tone": "rude"}])
def test_settings_reject_unknown_values(on, patch, monkeypatch):
    monkeypatch.setattr("lib.database.update_profile", lambda *a, **k: None)
    monkeypatch.setattr("lib.diary.set_prefs", lambda *a, **k: None)
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "settings_set", **patch})
    assert code == 400


@pytest.mark.parametrize("mid", [None, 0, "x", True, 1.8, -1.2, 2**63, "1_2"])
def test_meal_id_is_checked(on, mid):
    for action in ("meal_delete", "meal_favourite"):
        code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": action, "id": mid})
        assert code == 400


def test_negative_ids_are_drafts_only_where_a_draft_fits(on):
    # A negative id is a meal draft (lib/meal_drafts.py): never a favourite.
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "meal_favourite", "id": -3})
    assert code == 400
    assert app_api._draft_target({"id": -3}) == 3
    assert app_api._draft_target({"id": 3}) is None and app_api._draft_target({"id": "x"}) is None


def test_errors_never_leak_exceptions(on, monkeypatch):
    def boom(ctx, body):
        raise RuntimeError("secret detail")
    monkeypatch.setitem(app_api.ACTIONS, "me", boom)
    code, body = app_api.handle(_NoConn(), {"id": 5}, {"action": "me"})
    assert (code, body) == (500, {"ok": False, "error": "internal"})
    assert "secret" not in json.dumps(body)


def test_goal_mapping_round_trips():
    for goal in app_api.GOALS:
        assert app_api._PURPOSE_TO_GOAL[app_api._GOAL_TO_PURPOSE[goal]] == goal
    from lib import diary
    assert set(app_api._GOAL_TO_PURPOSE.values()) == set(diary.PURPOSES)


def test_auth_header_only_accepts_tma(monkeypatch):
    from api import app as app_http
    seen = []
    monkeypatch.setattr(app_http, "verify_init_data", lambda s: seen.append(s) or {"id": 1})
    assert app_http.user_from_auth("") is None
    assert app_http.user_from_auth("Bearer abc") is None
    assert app_http.user_from_auth("tma ") is None
    assert app_http.user_from_auth("tma query_id=1&hash=2") == {"id": 1}
    assert seen == ["query_id=1&hash=2"]


def test_menu_button_opens_app_only_with_flag(monkeypatch):
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "VERCEL_URL", "kuswise-bot.vercel.app")
    monkeypatch.delenv("VERCEL_ENV", raising=False)
    monkeypatch.setenv("FEATURES", "app_ui=testers")
    monkeypatch.setenv("FEATURE_TESTERS", "42")
    assert "/app/?" in th._dashboard_url("uk", user_id=42)
    assert "/api/dashboard?" in th._dashboard_url("uk", user_id=7)
    assert "/api/dashboard?" in th._dashboard_url("uk")
    kb = th.dashboard_inline_keyboard("uk", user_id=42)
    assert "/app/?" in kb["inline_keyboard"][0][0]["web_app"]["url"]


def test_app_is_served_as_a_single_page_with_hashed_assets_cached():
    import pathlib
    cfg = json.loads((pathlib.Path(__file__).resolve().parents[1] / "vercel.json").read_text())
    rw = next(r for r in cfg["rewrites"] if r["destination"] == "/app/index.html")
    assert "_expo" in rw["source"]
    login = {r["source"]: r["destination"] for r in cfg["rewrites"]}
    assert login["/app-login"] == "/api/app_login"
    assert login["/.well-known/apple-app-site-association"] == "/api/app_login?page=aasa"
    assert any(h["source"] == "/app/_expo/(.*)" for h in cfg["headers"])


# ------------------------------------------------------------------- v2 --

import base64  # noqa: E402

from lib import quotas  # noqa: E402

_JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 64).decode()


def _call(action, **body):
    return app_api.handle(_NoConn(), {"id": 5}, {"action": action, **body})


@pytest.mark.parametrize("body", [
    {},                                            # nothing
    {"text": "eggs", "photo": _JPEG},              # two inputs at once
    {"text": "x"},                                 # too short
    {"text": "a" * 1001},                          # too long
    {"text": "two eggs", "type": "brunch"},        # unknown meal type
    {"photo": "not base64!!"},
    {"photo": base64.b64encode(b"GIF89a....").decode()},   # not jpeg/png/webp
    {"voice": base64.b64encode(b"abc").decode(), "format": "exe"},
])
def test_meal_add_input_is_checked_before_quota_and_db(on, body):
    code, out = _call("meal_add", **body)
    assert (code, out["error"]) == (400, "bad_request")


def test_photo_over_limit_is_refused():
    big = base64.b64encode(b"\xff\xd8\xff" + b"0" * app_api.PHOTO_MAX_BYTES).decode()
    assert app_api._decode(big, app_api.PHOTO_MAX_BYTES) is None
    assert app_api._decode(_JPEG, app_api.PHOTO_MAX_BYTES)[:3] == b"\xff\xd8\xff"
    assert app_api._decode("data:image/jpeg;base64," + _JPEG, app_api.PHOTO_MAX_BYTES)


def test_body_limit_fits_a_photo_and_vercel():
    from api import app as app_endpoint
    assert app_api.PHOTO_MAX_BYTES * 4 // 3 + 1024 < app_endpoint.MAX_BODY < 4_500_000


@pytest.mark.parametrize("reason,status,code", [
    ("over", 429, "daily_limit"),
    ("premium_only", 403, "premium_required"),
    ("spend_cap", 503, "unavailable"),
    ("error", 503, "unavailable"),
])
def test_quota_refusal_stops_before_the_model(on, monkeypatch, reason, status, code):
    monkeypatch.setattr(quotas, "consume",
                        lambda conn, uid, action: quotas.QuotaResult(False, reason, "free", limit=3))
    monkeypatch.setattr(quotas, "rejection_text", lambda *a: "<b>limit</b> reached")

    def no_model(*a, **k):
        raise AssertionError("model called after a refused quota")
    from lib.handlers import ask, diary, plan
    monkeypatch.setattr(diary, "analyse_meal", no_model)
    monkeypatch.setattr(ask, "compute_answer", no_model)
    monkeypatch.setattr(plan, "suggest_text", no_model)
    monkeypatch.setattr("lib.memory.enabled", lambda uid: False)
    for action, body in (("meal_add", {"text": "two eggs"}), ("meal_add", {"photo": _JPEG}),
                         ("ask", {"message": "what now?"}), ("suggest_meal", {})):
        got, out = _call(action, **body)
        assert (got, out["error"]) == (status, code)
        assert out["message"] == "limit reached"      # plain text, no HTML


def test_meal_add_spends_the_bots_quota_buckets(on, monkeypatch):
    spent = []

    def consume(conn, uid, action):
        spent.append(action)
        return quotas.QuotaResult(False, "over", "free", limit=1)
    monkeypatch.setattr(quotas, "consume", consume)
    monkeypatch.setattr(quotas, "rejection_text", lambda *a: "")
    _call("meal_add", text="two eggs")
    _call("meal_add", photo=_JPEG)
    _call("meal_add", voice=base64.b64encode(b"ogg-bytes").decode(), format="ogg")
    _call("meal_fix", id=7, text="less rice")   # meal lookup comes first -> DB
    assert spent[:3] == ["meal_analysis", "meal_photo", "voice_transcribe"]


def test_voice_goes_through_transcription_then_the_text_bucket(on, monkeypatch):
    spent = []

    def consume(conn, uid, action):
        spent.append(action)
        return quotas.QuotaResult(action == "voice_transcribe", "over", "free", limit=1)
    monkeypatch.setattr(quotas, "consume", consume)
    monkeypatch.setattr(quotas, "rejection_text", lambda *a: "")
    monkeypatch.setattr("lib.openai_voice.transcribe_voice",
                        lambda audio, filename, locale, content_type: "two boiled eggs")
    code, _ = _call("meal_add", voice=base64.b64encode(b"m4a").decode(), format="m4a")
    assert spent == ["voice_transcribe", "meal_analysis"] and code == 429


def test_empty_transcript_is_not_understood(on, monkeypatch):
    monkeypatch.setattr(quotas, "consume", lambda *a: quotas.QuotaResult(True, "ok", "free"))
    monkeypatch.setattr("lib.openai_voice.transcribe_voice", lambda *a, **k: "")
    code, out = _call("meal_add", voice=base64.b64encode(b"m4a").decode())
    assert (code, out["error"]) == (422, "not_understood") and out["message"]


def test_grams_rescale_ingredients_and_totals():
    analysis = {"ingredients": [{"name": "rice", "estimated_grams": 200, "estimated_calories": 260},
                                {"name": "chicken", "estimated_grams": 100, "estimated_calories": 165}],
                "nutrition": {"calories": 425, "protein_g": 36, "carbs_g": 58, "fat_g": 5,
                              "fiber_g": 1, "sugar_g": 0}}
    out = app_api._scaled(analysis, [100, 100])
    assert [i["estimated_calories"] for i in out["ingredients"]] == [130, 165]
    assert out["nutrition"]["calories"] == round(425 * 295 / 425)
    assert analysis["ingredients"][0]["estimated_grams"] == 200        # input untouched
    assert app_api._scaled(analysis, [100]) is None                    # wrong length


@pytest.mark.parametrize("body", [
    {"id": 3},                               # nothing to change
    {"id": 3, "type": "brunch"},
    {"id": 3, "grams": [100, -1]},
    {"id": 3, "grams": [100, 5001]},
    {"id": 3, "grams": [True]},
    {"id": 3, "grams": "100"},
    {"id": "x", "type": "lunch"},
])
def test_meal_edit_is_checked_before_db(on, body):
    assert _call("meal_edit", **body)[0] == 400


@pytest.mark.parametrize("body", [{"id": 3, "ask": "drop"}, {"id": 3}])
def test_meal_answer_only_knows_the_cards_questions(on, body):
    assert _call("meal_answer", **body)[0] == 400


def test_meal_fix_and_ask_check_text_length(on):
    assert _call("meal_fix", id=3, text="a")[0] == 400
    assert _call("meal_fix", id=3, text="a" * 501)[0] == 400
    assert _call("ask", message="")[0] == 400
    assert _call("ask", message="a" * 1001)[0] == 400
    assert _call("suggest_meal", pantry="a" * 301)[0] == 400


def test_alarm_symptoms_answer_without_quota_or_model(on, monkeypatch):
    monkeypatch.setattr("lib.memory.enabled", lambda uid: True)
    monkeypatch.setattr("lib.memory.alarm_symptoms", lambda text: True)
    code, out = _call("ask", message="chest pain after eating")
    assert code == 200 and out["alarm"] is True and out["reply"]


@pytest.mark.parametrize("body", [
    {},
    {"meals": [{"type": "lunch", "time": "25:00"}]},
    {"meals": "13:00"},
    {"water_times": ["10:30", "nope"]},
    {"water_times": ["10:00", "11:00", "12:00", "13:00", "14:00"]},
    {"meals_on": "yes"},
    {"daily_messages": 1},
])
def test_routine_set_is_checked_before_db(on, body):
    assert _call("routine_set", **body)[0] == 400


def test_routine_times_need_the_routine_flag(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_ui=on,routine=off")
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid})
    code, out = _call("routine_set", water_on=True)
    assert (code, out["error"]) == (403, "unavailable")


def test_shared_cores_keep_chat_and_app_on_one_path():
    import inspect
    from lib.handlers import ask, diary, plan
    assert "analyse_meal(" in inspect.getsource(diary.log_meal)
    assert "save_analysed(" in inspect.getsource(diary.log_meal)
    assert "refix_meal(" in inspect.getsource(diary.fix_meal)
    assert "_memory_answer(" in inspect.getsource(ask.handle_ask_memory)
    assert "compute_answer(" in inspect.getsource(ask.handle_ask)
    assert "suggest_text(" in inspect.getsource(plan._run_suggest_meal)
    src = inspect.getsource(app_api)
    for core in ("dh.analyse_meal(", "dh.save_analysed(", "dh.refix_meal(",
                 "ask_handlers.compute_answer(", "suggest_text("):
        assert core in src


# ---------------------------------------------------- meal photos (v2.1) --

def _jpeg(w: int, h: int, orientation: int | None = None) -> bytes:
    import io
    from PIL import Image
    im = Image.new("RGB", (w, h), (200, 60, 40))
    out = io.BytesIO()
    if orientation:
        exif = Image.Exif()
        exif[0x0112] = orientation          # Orientation
        exif[0x8825] = {2: (50.0, 27.0, 0.0)}  # GPS latitude
        im.save(out, "JPEG", exif=exif)
    else:
        im.save(out, "JPEG")
    return out.getvalue()


def test_thumb_is_small_rotated_and_drops_exif():
    import io
    from PIL import Image
    from lib import meal_photos
    jpeg = meal_photos.thumb(_jpeg(2000, 1000, orientation=6))   # 6 = rotate 90°
    with Image.open(io.BytesIO(jpeg)) as im:
        assert im.format == "JPEG"
        assert max(im.size) <= meal_photos.THUMB_SIDE
        assert im.size[1] > im.size[0]                            # portrait after rotation
        assert not im.getexif()                                   # no GPS, no orientation


def test_thumb_of_garbage_is_none():
    from lib import meal_photos
    assert meal_photos.thumb(b"not an image") is None


def test_meal_photo_needs_a_meal_id_before_db(on):
    for body in ({}, {"id": "x"}, {"meal_id": 5}):
        assert _call("meal_photo", **body)[0] == 400


def test_meal_name_is_the_chat_cards_dish_name():
    raw = json.dumps({"dish_name": "Сир кисломолочний 5%",  # noqa: i18n
                      "description": "An unopened package of 5% fat cottage cheese"})
    assert app_api._meal_name({"id": 1, "ai_raw_response": raw,
                               "description": "An unopened package"}) == "Сир кисломолочний 5%"  # noqa: i18n
    assert app_api._meal_name({"id": 1, "description": "Borscht"}) == "Borscht"
    assert app_api._meal_name({"id": 2, "description": "x"}, {2: ("Борщ", True)}) == "Борщ"  # noqa: i18n
    assert app_api._dish_name("{broken") == ""


def test_meal_photos_are_stored_deleted_and_copied():
    import inspect
    from lib import privacy
    tables = list(privacy.USER_TABLES)
    assert tables.index("meal_photos") < tables.index("meals")   # FK: photos first
    assert "meal_photos.save(" in inspect.getsource(app_api.act_meal_add)
    assert "meal_photos.copy(" in inspect.getsource(app_api.act_meal_relog)
    assert app_api.ACTIONS["meal_photo"] is app_api.act_meal_photo


def test_chat_photo_is_fetched_from_telegram_once(monkeypatch):
    from lib import meal_photos
    store: dict[int, bytes] = {}
    fetched = []
    monkeypatch.setattr(meal_photos, "_stored", lambda conn, uid, mid: store.get(mid))

    def fake_save(conn, uid, mid, image):
        store[mid] = meal_photos.thumb(image)
        return True
    monkeypatch.setattr(meal_photos, "save", fake_save)

    def fake_get(file_id, max_bytes):
        fetched.append(file_id)
        return _jpeg(1280, 960)
    monkeypatch.setattr("lib.telegram_helpers.get_file_bytes", fake_get)
    meal = {"id": 7, "photo_file_id": "AgAC-file"}
    first = meal_photos.photo_for(None, 5, meal)
    second = meal_photos.photo_for(None, 5, meal)
    assert first and first == second and fetched == ["AgAC-file"]
    assert meal_photos.photo_for(None, 5, {"id": 8, "photo_file_id": None}) is None


@pytest.mark.parametrize("body", [{}, {"days": "0,1"}, {"days": [7]}, {"days": [-1]},
                                  {"days": [True]}, {"days": list(range(8))}, {"today": "yes"}])
def test_training_set_is_checked_before_db(on, body):
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "training_set", **body})
    assert code == 400


@pytest.mark.parametrize("confirm", [None, "", "delete", "yes", True])
def test_account_delete_needs_the_word(on, confirm):
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "account_delete", "confirm": confirm})
    assert code == 400


def test_parity_actions_are_registered():
    for a in ("training_get", "training_set", "account_export", "account_delete"):
        assert a in app_api.ACTIONS


@pytest.mark.parametrize("body", [{}, {"allergens": "peanut"}, {"allergens": ["unicorn"]},
                                  {"conditions": [1]}])
def test_health_set_is_checked_before_db(on, body):
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "health_set", **body})
    assert code == 400


@pytest.mark.parametrize("decision", [None, "", "yes", "GRANT"])
def test_consent_needs_a_known_decision(on, decision):
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "consent_set", "decision": decision})
    assert code == 400


@pytest.mark.parametrize("body", [{}, {"age": 5}, {"age": "30"}, {"height_cm": 300}, {"sex": "x"},
                                  {"water_ml": 900}, {"timezone": "Mars/Base"}, {"age": True}])
def test_profile_set_is_checked(on, body, monkeypatch):
    monkeypatch.setattr("lib.database.update_profile", lambda *a, **k: pytest.fail("no write"))
    code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": "profile_set", **body})
    assert code == 400


def test_parity_actions_phase1_registered():
    for a in ("health_get", "health_set", "consent_set", "wellbeing_day", "wellbeing_add",
              "wellbeing_edit", "wellbeing_delete",
              "profile_get", "profile_set"):
        assert a in app_api.ACTIONS


@pytest.mark.parametrize("env,ref,mode,query,expected", [
    ("preview", "staging", "on", "", "mobile"),
    ("preview", "staging", "on", "?v=old&lang=uk&initData=private&next=https://example.com",
     "mobile"),
    ("preview", "staging", "on", "?img=token", "image"),
    ("preview", "staging", "on", "?tab=premium", "mobile"),
    ("production", "main", "on", "?tab=history&lang=uk", "mobile"),
    ("production", "main", "on", "?tab=unknown&next=https://example.com", "mobile"),
    ("production", "main", "on", "?tab=invite&img=token", "image"),
    ("preview", "staging", "testers", "", "legacy"),
    ("preview", "staging", "off", "", "legacy"),
    ("preview", "another", "on", "", "legacy"),
    ("production", "main", "on", "", "mobile"),
    ("production", "main", "on", "?v=old&lang=uk", "mobile"),
    ("production", "main", "on", "?tab=premium", "mobile"),
    ("production", "main", "testers", "", "legacy"),
])
def test_staging_dashboard_launch(monkeypatch, env, ref, mode, query, expected):
    from unittest.mock import Mock
    from api import dashboard

    monkeypatch.setenv("VERCEL_ENV", env)
    monkeypatch.setenv("VERCEL_GIT_COMMIT_REF", ref)
    monkeypatch.setenv("VERCEL_GIT_COMMIT_SHA", "aa22bb33cc44")
    monkeypatch.setenv("FEATURES", "app_ui=" + mode)
    req = Mock(path="/api/dashboard" + query)
    req._send_mobile_app.side_effect = lambda: dashboard.handler._send_mobile_app(req)
    dashboard.handler.do_GET(req)
    if expected == "image":
        req._send_share_image.assert_called_once_with("token")
    elif expected == "legacy":
        req._send_html.assert_called_once()
        assert req._send_html.call_args.args[0] == 200
    else:
        req.send_response.assert_called_once_with(200)
        headers = dict(c.args for c in req.send_header.call_args_list)
        assert "Location" not in headers
        assert "no-store" in headers["Cache-Control"]
        html = req.wfile.write.call_args.args[0].decode()
        assert "private" not in html and "example.com" not in html
        target = "/app/"
        if query.startswith("?tab=premium") or query.startswith("?tab=history"):
            target += query.split("&")[0]
        assert f'"{target}" + window.location.hash' in html
        assert html.index("history.replaceState") < html.index("/app/_expo/")
        assert 'id="root"' in html and "/app/_expo/static/js/web/entry-" in html
        req.end_headers.assert_called_once()


@pytest.mark.parametrize("patch", [{"tone": "unknown"}, {"no_numbers": "false"},
                                   {"quick_log": 1}, {"wellbeing_delay": True}])
def test_invalid_patch_never_writes_language(on, patch, monkeypatch):
    writes = []
    monkeypatch.setattr("lib.database.update_profile", lambda *a, **kw: writes.append(kw))
    assert _call("settings_set", lang="en", **patch)[0] == 400
    assert not writes


def test_ids_and_boolean_inputs(on):
    assert app_api._positive_id({"id": "27"}) == 27
    assert app_api._draft_target({"id": "-8"}) == 8
    assert _call("meal_favourite", id=1, on="false")[0] == 400
