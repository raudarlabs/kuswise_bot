"""Cross-stream rules checked at integration (release-2-0, see
RELEASE_2_0_INTEGRATION.md)."""
from datetime import datetime, timezone

from lib import database as db
from lib import privacy


def test_diary_history_is_never_time_limited():
    # Owner decision 2026-12-16: Premium promises the whole history.
    assert not db.DIARY_TABLES & set(db.RETENTION_DAYS)


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.conn.sql.append(sql)
        self._last = sql

    def fetchone(self):
        return (0,)

    def fetchall(self):
        if "inactive_warned_at IS NULL" in self._last:
            return [(1,), (2,)]
        if "inactive_warned_at IS NOT NULL" in self._last:
            return [(3,), (4,)]
        return []


class _Conn:
    def __init__(self):
        self.sql = []

    def cursor(self):
        return _Cur(self)

    def commit(self):
        pass

    def rollback(self):
        pass


def test_premium_users_are_never_purged_as_inactive(monkeypatch):
    monkeypatch.setattr(privacy.flags, "mode", lambda name: "on")
    import lib.billing as billing
    monkeypatch.setattr(billing, "premium_status", lambda conn, uid: {"active": uid in (2, 4), "paid": False})
    warned, deleted = [], []
    monkeypatch.setattr(privacy, "_erase", lambda conn, uid, *, now: deleted.append(uid))
    out = privacy.purge_expired(_Conn(), warn=lambda conn, uid: warned.append(uid) or "sent",
                                now=datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert warned == [1]
    assert deleted == [3]
    assert out["inactive_deleted"] == 1


def test_cross_stream_cron_wiring():
    import inspect
    import api.cron_good_morning as gm
    import api.cron_health_monitor as hm
    import api.cron_midnight_reset as mr
    assert "send_due_notifications" in inspect.getsource(gm.run_good_morning)     # D
    assert "_check_spend" in inspect.getsource(hm._build_report)                  # C
    src = inspect.getsource(mr)
    assert "purge_expired" in src and "cleanup_service_tables" in src             # G, A


def test_spend_check_renders_and_alerts(monkeypatch):
    import api.cron_health_monitor as hm
    from lib import spend
    monkeypatch.setattr(spend, "health_check", lambda conn: {
        "cap_usd": 25, "yesterday": {"calls": 10, "est_usd": 21.5, "blocked_calls": 0},
        "today": None, "alerts": ["spend: yesterday at 86% of cap"]})
    out = hm._check_spend(None)
    assert "$21.50 of $25" in out["lines"][0]
    assert out["alerts"] == ["spend: yesterday at 86% of cap"]


def test_delete_stops_stars_auto_renew_first(monkeypatch):
    import lib.billing as billing
    calls = []
    monkeypatch.setattr(billing, "set_auto_renew",
                        lambda conn, uid, enabled: calls.append((uid, enabled)) or {"ok": True})
    monkeypatch.setattr(privacy, "deletable_tables", lambda: [])
    monkeypatch.setattr(privacy, "_scrub_cron_runs", lambda cur, uid: 0)
    privacy.delete_user_data(_Conn(), 7)
    assert calls == [(7, False)]


def test_delete_proceeds_when_auto_renew_cancel_fails(monkeypatch):
    import lib.billing as billing

    def boom(conn, uid, enabled):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(billing, "set_auto_renew", boom)
    monkeypatch.setattr(privacy, "deletable_tables", lambda: [])
    monkeypatch.setattr(privacy, "_scrub_cron_runs", lambda cur, uid: 0)
    assert "cron_runs.scrubbed" in privacy.delete_user_data(_Conn(), 7)


def test_diary_log_meal_applies_ukrainian_dish_reference():
    # E x K: the diary pipeline must call dishes.apply_reference after the
    # analysis and pass _dish to the card for the variant buttons.
    import inspect
    from lib.handlers import diary
    # The analysis lives in analyse_meal (shared with the app API), the save
    # in save_analysed; log_meal runs them in that order.
    core = inspect.getsource(diary.analyse_meal)
    assert "dishes.apply_reference(analysis, conn, user_id)" in core
    assert "save_meal(" in inspect.getsource(diary.save_analysed)
    src = inspect.getsource(diary.log_meal)
    assert src.index("analyse_meal(") < src.index("save_analysed(")
    assert '"_dish"' in src


def test_dish_reference_replaces_numbers_for_borscht(monkeypatch):
    from lib import dishes
    monkeypatch.setattr(dishes.flags, "is_enabled", lambda name, uid=None: True)
    monkeypatch.setattr(dishes, "get_choice", lambda conn, uid, did: None)
    analysis = {"dish_name": "Борщ", "estimated_portion": "300 г",  # noqa: i18n
                "nutrition": {"calories": 999, "protein_g": 1, "carbs_g": 1,
                              "fat_g": 1, "fiber_g": 0, "sugar_g": 0}}
    out = dishes.apply_reference(analysis, None, 1)
    assert out is not None and out["_dish"]["grams"] == 300
    assert out["nutrition"]["calories"] != 999
    assert 50 < out["nutrition"]["calories"] < 400


def test_free_history_window_is_one_constant():
    import api.dashboard as dash
    from lib import memory
    assert dash.FREE_HISTORY_DAYS == memory.FREE_WINDOW_DAYS == 14


def test_wellbeing_text_is_not_taken_as_meal_fix(monkeypatch):
    from lib import wellbeing
    from lib.handlers import diary
    monkeypatch.setattr(wellbeing, "is_active", lambda uid: True)
    assert diary._is_wellbeing_text(1, "після цього болить живіт") is True  # noqa: i18n
    assert diary._is_wellbeing_text(1, "там було 2 яйця, а не 3") is False  # noqa: i18n


def test_no_numbers_mode_reaches_legacy_summary(monkeypatch):
    from lib import summary
    seen = {}
    monkeypatch.setattr(summary, "enabled", lambda uid: False)
    monkeypatch.setattr(summary, "hide_numbers", lambda conn, profile: True)
    monkeypatch.setattr(summary, "get_log_for_date", lambda conn, uid, day: {})
    monkeypatch.setattr(summary, "get_meals_for_day", lambda conn, uid, day: [])
    monkeypatch.setattr(summary, "extra_sections", lambda uid, day, profile: [])
    monkeypatch.setattr(summary, "generate_daily_summary",
                        lambda meals, log, profile, language, **kw: seen.update(kw) or "ok")
    assert summary.build_daily_summary(None, 1, "2027-01-01", {"lang": "uk"}) == "ok"
    assert seen == {"no_numbers": True}


def test_profile_has_wellbeing_button_and_midnight_runs_growth_jobs():
    import inspect
    import api.cron_midnight_reset as mr
    from lib.handlers import profile_menu
    assert "profile_button" in inspect.getsource(profile_menu.section_keyboard)
    src = inspect.getsource(mr.run_midnight_reset)
    assert "_referrals_sweep" in src and "_refresh_emoji_statuses" in src


def test_profile_card_skips_unanswered_numbers():
    from lib.formatters import format_profile
    text = format_profile({"user_id": 1, "sex": "female", "age": None, "weight_kg": None,
                           "height_cm": None, "goal": "maintain", "daily_calorie_target": None},
                          locale="en")
    assert "None" not in text
    assert "Weight" not in text and "Age" not in text
    full = format_profile({"user_id": 1, "sex": "male", "age": 30, "weight_kg": 80,
                           "height_cm": 180, "goal": "maintain", "daily_calorie_target": 2400},
                          locale="en")
    assert "80" in full and "2400" in full


def test_ask_prompt_mentions_whole_history_with_memory(monkeypatch):
    from lib import memory
    from lib.handlers import common
    monkeypatch.setattr(memory, "enabled", lambda uid: True)
    text = common.ask_prompt_text(1, {"lang": "en"})
    assert "whole" in text
    assert text in common.ask_prompts()
    monkeypatch.setattr(memory, "enabled", lambda uid: False)
    old = common.ask_prompt_text(1, {"lang": "uk"})
    assert old in common.ask_prompts() and old != common.ask_prompt_text.__name__
    msg = {"reply_to_message": {"from": {"is_bot": True}, "text": text}}
    assert common._is_reply_to_ask_prompt(msg)


def test_admin_stats_has_no_literal_nonce_none():
    import inspect
    import api.admin_stats as a
    assert "'nonce-none'" not in a._STRICT_CSP
    assert '_csp_with_nonce("none")' not in inspect.getsource(a)
    assert "default-src 'none'" in a._STRICT_CSP
