from unittest.mock import Mock

from api import admin_menu as menu, app
from lib import flags, referrals, telegram_helpers as tg


def test_menu_credentials_separate(monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setenv("VERCEL_GIT_COMMIT_REF", "staging")
    monkeypatch.setenv("STAGING_MENU_SYNC", "9999999999.test")
    header = {"Authorization": "Bearer test"}
    assert menu.target({}) is None
    assert menu.target(header) == "food_djini_bot"
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setattr(menu.cronkit, "CRON_SECRET", "prod")
    assert menu.target(header) is None
    assert menu.target({"Authorization": "Bearer prod"}) == "kuswise_bot"
    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setenv("STAGING_MENU_SYNC", "1.test")
    assert menu.target(header) is None


def test_global_and_personal_menu_use_same_app(monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "kuswise-bot.vercel.app")
    monkeypatch.setenv("FEATURES", "growth=on")
    assert flags.mode("ui_sync") == "on"
    assert tg._dashboard_url("uk") == "https://kuswise-bot.vercel.app/app/"
    assert tg._dashboard_url("uk", 123).split("?")[0] == tg._dashboard_url("uk")
    monkeypatch.setenv("FEATURES", "app_ui=off")
    assert "/api/dashboard?" in tg._dashboard_url("uk")


def test_migrate_only_menu_with_readback(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_ui=on")
    responses = {}
    def telegram(method, json, timeout):
        uid = json.get("chat_id")
        if method == "getChatMenuButton":
            return {"ok": True, "result": responses.get(uid, {"type": "default"})}
        assert method == "setChatMenuButton"
        if uid != 99:
            responses[uid] = json["menu_button"]
        return {"ok": True}
    monkeypatch.setattr(tg, "_call", telegram)
    assert menu.ensure_menu(None, "en") == "updated"
    assert menu.ensure_menu(42, "uk") == "updated"
    assert menu.ensure_menu(42, "uk") == "current"
    assert menu.ensure_menu(99, "en") == "failed"


def test_referral_only_from_signed_launch(monkeypatch):
    from lib import database
    attach = Mock()
    monkeypatch.setattr(referrals, "attach", attach)
    monkeypatch.setattr(database, "get_profile", lambda *_: {})
    app._attach_invite(None, {"id": 1}, "start_param=history")
    attach.assert_not_called()
    code = "ref_" + referrals._CODE_ALPHABET[0] * referrals.CODE_LEN
    app._attach_invite(None, {"id": 1}, "start_param=" + code)
    attach.assert_called_once_with(None, 1, code, {}, via="miniapp")
