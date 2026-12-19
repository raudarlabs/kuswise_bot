"""The notification gate (lib/notify.py) and app push (lib/push.py).

The SQL paths run in scripts/e2e_notify.py on a local Postgres; here are
the pure parts and the wiring (source-grep, see CLAUDE.md)."""
from __future__ import annotations

import inspect
import json
import os

from lib import flags, notify, privacy, push

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_flag_known_and_categories():
    assert notify.FLAG in flags.KNOWN_FLAGS
    assert set(c for c, _, _ in notify.KINDS.values()) <= set(notify.CATEGORIES)
    assert notify.category_of("billing") == "service"
    assert notify.category_of("unknown_kind") == "service"
    assert notify.group_of("day_nudge") == notify.group_of("day_summary") == "evening"
    assert notify.group_of("weight_checkin") == notify.group_of("weekly") == "weekly"
    assert notify.group_of("idea") == notify.group_of("morning") == "ideas"
    assert notify.group_of("meal_reminder") is None


def test_push_routes_match_the_app_table():
    want = {"meal_reminder": "/add", "water_reminder": "/today/water", "day_summary": "/diary/day",
            "day_nudge": "/diary/day", "weekly": "/progress", "weight_checkin": "/add/weight",
            "idea": "/today/recipe", "morning": "/today", "streak": "/today", "winback": "/today",
            "wellbeing": "/add/mood", "offer": "/profile/premium", "billing": "/profile/subscription"}
    assert {k: notify.KINDS[k][1] for k in want} == want
    assert notify.KINDS["meal_reminder"][2] == notify.KINDS["water_reminder"][2] == 75 * 60


def test_texts_in_both_languages():
    for lang in ("uk", "en"):
        d = json.loads(_src(f"lib/i18n/dict_{lang}.json"))
        assert d["notify.paused"] and d["notify.title_default"]
        for kind in notify.KINDS:
            if kind != "service":
                title = d[f"notify.title_{kind}"]
                assert 0 < len(title) <= push.TITLE_MAX


def test_first_sentence_and_tokens():
    assert notify.first_sentence("<b>Добре!</b> Далі ще.") == "Добре!"  # noqa: i18n
    assert notify.first_sentence("без крапки") == "без крапки"  # noqa: i18n
    assert len(notify.first_sentence("а" * 400)) == 170  # noqa: i18n
    assert push.valid_token("ExponentPushToken[abcdefghijklmnop1234]")
    assert push.valid_token("ExpoPushToken[abcdefghij_-1234]")
    assert not push.valid_token("ExponentPushToken[]") and not push.valid_token("abc")
    assert not push.valid_token("ExponentPushToken[abc def ghi jkl]")


def test_flag_off_is_a_plain_send(monkeypatch):
    monkeypatch.setenv("FEATURES", "notify_hub=off")
    calls = []

    class NoDb:
        def cursor(self):
            raise AssertionError("no SQL with the flag off")

    st, res = notify.send(NoDb(), 1, "idea", telegram=lambda: calls.append(1) or {"ok": True})
    assert (st, res, calls) == ("sent", {"ok": True}, [1])
    assert notify.precheck(NoDb(), 1, "day_summary") == "ok"
    assert notify.allowed_now(NoDb(), 1, "offer")
    notify.touch_active(NoDb(), 1)  # no-op


def test_tables_registered_for_delete_and_export():
    for t in ("notify_log", "notify_state", "notify_prefs", "push_devices", "push_tickets"):
        assert privacy.USER_TABLES[t] == "user_id"
    assert os.path.exists(os.path.join(ROOT, "lib/migrations/m014_notify.py"))


def test_every_proactive_stream_goes_through_the_gate():
    assert 'notify.deliver(conn, uid, "day_nudge"' in _src("api/cron_daily_summary.py")
    assert 'notify.precheck(conn, user_id, "day_summary"' in _src("api/cron_daily_summary.py")
    gm = _src("api/cron_good_morning.py")
    assert '"morning" if done else "winback"' in gm and 'notify.deliver(conn, uid, "winback"' in gm
    assert "push.check_receipts(conn)" in gm
    assert 'notify.deliver(conn, uid, "idea"' in _src("lib/seasonal.py")
    assert 'notify.deliver(conn, user_id, "weight_checkin"' in _src("api/cron_weekly_weight_checkin.py")
    assert '"offer" if n["kind"] == "half_offer" else "billing"' in _src("lib/handlers/payments.py")
    assert 'notify.allowed_now(conn, uid, "offer")' in _src("lib/billing.py")
    r = _src("lib/routine.py")
    assert 'notify.precheck(conn, uid, notify_kind' in r and "notify.send(conn, uid, notify_kind" in r
    w = _src("lib/wellbeing.py")
    assert 'notify.precheck(conn, uid, "wellbeing"' in w and "push_body=push_text(" in w
    assert "push_ok=False" not in w.split("def run_ask", 1)[1]


def test_wellbeing_is_a_followup_outside_the_daily_room():
    # The question the person chose after a meal: night rule only, no
    # "ideas" switch or one-a-day group, and it takes no room from others.
    assert notify.category_of("wellbeing") == "followup"
    assert notify.group_of("wellbeing") is None
    assert "followup" in notify.UNCAPPED and "followup" not in notify.SWITCHES
    src = inspect.getsource(notify.decide)
    assert src.index('"night")') < src.index('category == "followup"') < src.index("SWITCHES")


def test_app_saved_meals_plan_the_wellbeing_question():
    # No chat card for app meals, so every app save path plans it itself.
    hook = "wellbeing.plan_after_app_save("
    assert _src("lib/app_api.py").count(hook) == 3          # meal_add, meal_confirm, meal_relog
    assert hook in _src("lib/app_api_more.py")              # barcode, menu
    d = _src("lib/handlers/diary.py")
    assert hook in d.split("def after_draft_saved", 1)[1].split("\ndef ", 1)[0]


def test_activity_is_recorded():
    wh = _src("api/webhook.py")
    assert "_notify.touch_active(conn, user_id)" in wh
    assert '_notify.touch_active(conn, (cb.get("from") or {}).get("id"))' in wh
    assert _src("api/app.py").count("_touch(conn, user)") == 2


def test_push_devices_end_with_the_login():
    from lib import app_auth
    assert "DELETE FROM push_devices WHERE login_hash" in inspect.getsource(app_auth.logout)
    assert "DELETE FROM push_devices WHERE user_id" in inspect.getsource(app_auth.revoke_all)
    assert '"login_hash": _hash(token)' in inspect.getsource(app_auth.user_for_token)


def test_app_actions_registered():
    from lib import app_api
    for a in ("push_register", "push_unregister", "notify_opened"):
        assert a in app_api.ACTIONS
    src = inspect.getsource(app_api.act_push_register)
    assert 'ctx.user.get("login_hash")' in src
