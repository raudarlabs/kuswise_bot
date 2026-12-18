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


@pytest.mark.parametrize("ml", [0, 49, 2001, "x", None])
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


@pytest.mark.parametrize("mid", [None, 0, -3, "x"])
def test_meal_id_is_checked(on, mid):
    for action in ("meal_delete", "meal_favourite"):
        code, _ = app_api.handle(_NoConn(), {"id": 5}, {"action": action, "id": mid})
        assert code == 400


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
    rw = cfg["rewrites"][0]
    assert rw["destination"] == "/app/index.html" and "_expo" in rw["source"]
    assert any(h["source"] == "/app/_expo/(.*)" for h in cfg["headers"])
