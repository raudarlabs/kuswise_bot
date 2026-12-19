"""Delivery stamps must never replace an inline action or acknowledge a failed delivery."""
from unittest.mock import MagicMock

import pytest

from lib import database, telegram_helpers as tg, ui_sync

UID = 87654


@pytest.fixture
def profile(monkeypatch):
    monkeypatch.setenv("FEATURES", "ui_sync=on,app_ui=on")
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "bot.example.org")
    monkeypatch.setenv("VERCEL_GIT_COMMIT_SHA", "12345678abcdef")
    data = dict(user_id=UID, lang="uk", daily_calorie_target=2000, onboarding_step="done")
    monkeypatch.setattr(database, "get_profile", lambda *_: data)
    monkeypatch.setattr(tg, "_call", MagicMock(return_value={"ok": True}))
    yield data
    ui_sync.begin(None, None)


def test_native_menu_and_keyboard_once(profile):
    db = MagicMock()
    ui_sync.begin(UID, UID, profile)
    tg.send_message(UID, "ok")
    ui_sync.finish(db)
    assert [c.args[0] for c in tg._call.call_args_list] == ["sendMessage", "setChatMenuButton", "setMyCommands"]
    payloads = [c.kwargs["json"] for c in tg._call.call_args_list]
    assert payloads[0]["reply_markup"] == tg.main_menu_keyboard("uk")
    assert payloads[1]["menu_button"]["web_app"]["url"] == "https://bot.example.org/app/?v=12345678&lang=uk"
    assert payloads[2]["scope"] == {"type": "chat", "chat_id": UID}
    menu, keyboard, uid = db.execute.call_args.args[1]
    assert uid == UID and menu and keyboard
    profile.update(tg_menu_rev=menu, tg_keyboard_rev=keyboard)
    tg._call.reset_mock()
    ui_sync.begin(UID, UID, profile)
    tg.send_message(UID, "again")
    ui_sync.finish(db)
    assert tg._call.call_count == 1
    assert "reply_markup" not in tg._call.call_args.kwargs["json"]
    assert db.execute.call_count == 1


def test_no_cross_chat_or_override_and_retry(profile):
    db = MagicMock()
    ui_sync.begin(UID, UID, profile)
    tg.send_message(UID + 1, "other")
    assert "reply_markup" not in tg._call.call_args.kwargs["json"]
    kb = {"inline_keyboard": []}
    tg.send_message(UID, "edit", kb)
    assert tg._call.call_args.kwargs["json"]["reply_markup"] == kb
    tg._call.return_value = {"ok": False}
    tg.send_message(UID, "fail")
    ui_sync.finish(db)
    db.execute.assert_not_called()
    assert ui_sync.pending_for(UID) is None
    tg._call.return_value = {"ok": True}
    ui_sync.finish(db, miniapp_uid=UID)
    assert db.execute.call_args.args[1][1] is None


def test_no_delivery_when_ineligible(profile, monkeypatch):
    db = MagicMock()
    ui_sync.begin(UID, 42, profile)
    ui_sync.finish(db)
    profile["awaiting_input_type"] = "weight"
    ui_sync.begin(UID, UID, profile)
    assert ui_sync.pending_for(UID) is None
    profile["blocked_at"] = "today"
    ui_sync.finish(db)
    monkeypatch.setenv("FEATURES", "ui_sync=off")
    profile.pop("blocked_at")
    ui_sync.finish(db, miniapp_uid=UID)
    tg._call.assert_not_called()
    db.execute.assert_not_called()
