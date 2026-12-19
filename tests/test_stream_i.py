"""Stream I (insights and reports): day score, day review and yesterday's
tip, weekly review, "food -> wellbeing" patterns, report links, seasonal
tips, wiring.

No database: module-level data loaders are replaced, and report links run
against a small in-memory ``report_links`` store.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import string
from datetime import date, datetime, timedelta, timezone

import pytest

from lib import i18n, patterns, reports, seasonal, summary

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UID = 5151
OTHER = 6262
DAY = "2026-12-16"


@pytest.fixture
def flags_on(monkeypatch):
    monkeypatch.setenv("FEATURES", "insights=on,billing=on")
    monkeypatch.delenv("FEATURE_TESTERS", raising=False)


def meal(day=DAY, hour=9, minute=0, ingredients=("egg",), kcal=400, protein=20, fiber=5, **kw):
    return {"date": day, "meal_type": kw.get("meal_type", "lunch"),
            "description": kw.get("description", "dish"),
            "ingredients": [{"name": n} for n in ingredients],
            "calories": kcal, "protein_g": protein, "carbs_g": 40, "fat_g": 10, "fiber_g": fiber,
            "created_at": f"{day}T{hour:02d}:{minute:02d}:00+00:00", "eaten_at": None,
            "id": kw.get("id", 1), "photo_file_id": kw.get("photo")}


# ---------------------------------------------------------------------------
# Day score (N9)
# ---------------------------------------------------------------------------

def _full_day():
    foods = [f"food{i}" for i in range(10)]
    return summary.DayData(DAY, [
        meal(hour=8, ingredients=foods[:4], protein=40, fiber=9, kcal=600),
        meal(hour=13, ingredients=foods[4:7], protein=40, fiber=9, kcal=700),
        meal(hour=19, ingredients=foods[7:], protein=40, fiber=9, kcal=700),
    ], water_ml=2000)


def test_score_never_counts_calories_for_diary_purpose():
    res = summary.day_score(_full_day(), {"daily_calorie_target": 1000, "weight_kg": 80},
                            weight_goal=False, water_tracked=True)
    assert "calories" not in {p["key"] for p in res["parts"]}
    assert res["score"] == 100 and res["focus"] == "keep"


def test_score_counts_calories_for_weight_purpose():
    profile = {"daily_calorie_target": 1000, "weight_kg": 80}
    res = summary.day_score(_full_day(), profile, weight_goal=True, water_tracked=True,
                            water_target=2000)
    cal = next(p for p in res["parts"] if p["key"] == "calories")
    assert cal["ratio"] == 0 and cal["max"] == 20
    assert sum(p["max"] for p in res["parts"]) == 100
    assert res["score"] < 100


def test_score_no_numbers_mode_drops_calories():
    res = summary.day_score(_full_day(), {"daily_calorie_target": 1000}, weight_goal=True,
                            water_tracked=True, no_numbers=True)
    assert "calories" not in {p["key"] for p in res["parts"]}


def test_water_left_out_when_user_does_not_log_water():
    res = summary.day_score(_full_day(), {"weight_kg": 70}, weight_goal=False, water_tracked=False)
    assert "water" not in {p["key"] for p in res["parts"]}
    assert res["excluded"] == ["water"]
    assert 0 <= res["score"] <= 100
    assert "💧" in summary.score_block(res, "uk")


def test_score_focus_is_weakest_component_and_empty_day_is_none():
    day = summary.DayData(DAY, [meal(ingredients=("bread", "cheese", "tomato"), protein=60,
                                     fiber=1, kcal=500)], water_ml=0)
    res = summary.day_score(day, {"weight_kg": 50}, weight_goal=False, water_tracked=False)
    assert res["focus"] == "fiber"
    assert summary.day_score(summary.DayData(DAY, []), {}, weight_goal=False,
                             water_tracked=False) is None


def test_eating_occasions_merge_close_meals():
    meals = [meal(hour=8), meal(hour=8, minute=30), meal(hour=13), meal(hour=19)]
    assert summary.eating_occasions(meals) == 3


def test_ingredient_names_accept_dicts_strings_and_description():
    m = {"ingredients": json.dumps([{"name": "Chicken breast (grilled)"}, "Rice", {"x": 1}])}
    assert summary.ingredient_names(m) == ["chicken breast", "rice"]
    assert summary.ingredient_names({"ingredients": "[]", "description": "Borscht"}) == ["borscht"]


def test_tip_worked_rules():
    good = {"score": 70, "parts": [{"key": "protein", "ratio": 0.85}]}
    bad = {"score": 40, "parts": [{"key": "protein", "ratio": 0.3}]}
    assert summary.tip_worked("protein", good, 0.4) is True
    assert summary.tip_worked("protein", bad, 0.4) is False
    assert summary.tip_worked("protein", {"score": 50, "parts": [{"key": "protein", "ratio": 0.6}]},
                              0.4) is True        # +0.2 vs yesterday
    assert summary.tip_worked("water", good, 0.4) is None   # not scored today
    assert summary.tip_worked("keep", good, None, 70) is True


def test_bands_are_gentle():
    for score in (0, 39, 40, 60, 80, 100):
        for loc in ("uk", "en"):
            text = i18n.t(f"insights_i.band_{summary.band(score)}", locale=loc)
            assert not summary._BANNED_RE.search(text)


# ---------------------------------------------------------------------------
# Evening summary (4.6, N26)
# ---------------------------------------------------------------------------

@pytest.fixture
def summary_env(monkeypatch):
    calls = {"legacy": 0, "ai": 0, "saved": [], "quota": 0}
    monkeypatch.setattr(summary, "generate_daily_summary",
                        lambda *a, **k: calls.__setitem__("legacy", calls["legacy"] + 1) or "LEGACY")
    monkeypatch.setattr(summary, "get_log_for_date", lambda *a: {})
    monkeypatch.setattr(summary, "get_meals_for_day", lambda *a: [])
    monkeypatch.setattr(summary, "extra_sections", lambda *a: [])
    monkeypatch.setattr(summary, "purpose_of", lambda conn, uid, p: "diary")
    monkeypatch.setattr(summary, "hide_numbers", lambda conn, p: False)
    monkeypatch.setattr(summary, "load_meals", lambda conn, uid, a, b: [
        meal(hour=8, ingredients=("oats", "milk"), protein=10, fiber=4),
        meal(hour=13, ingredients=("rice", "chicken"), protein=35, fiber=2)])
    monkeypatch.setattr(summary, "water_by_day", lambda conn, uid, a, b: {})
    monkeypatch.setattr(summary, "water_target", lambda conn, uid: 2000)
    monkeypatch.setattr(summary, "yesterday_tip", lambda conn, uid, day: None)
    monkeypatch.setattr(summary, "save_tip",
                        lambda conn, uid, day, focus, tip, ratio, score: calls["saved"].append((focus, tip)))

    def quota(conn, uid):
        calls["quota"] += 1
        return True
    monkeypatch.setattr(summary, "consume_insight_quota", quota)
    import lib.openai_nutrition as on

    def ai(*a, **k):
        calls["ai"] += 1
        return calls.get("ai_out", ("Good protein at lunch with chicken.", "add beans to lunch"))
    monkeypatch.setattr(on, "generate_day_review", ai)
    return calls


def test_summary_flag_off_is_the_legacy_note(monkeypatch, summary_env):
    monkeypatch.setenv("FEATURES", "")
    assert summary.build_daily_summary(None, UID, DAY, {"lang": "uk"}) == "LEGACY"
    assert summary_env["ai"] == 0 and not summary_env["saved"]


def test_summary_free_tier_is_short_and_calls_no_model(flags_on, monkeypatch, summary_env):
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: False)
    text = summary.build_daily_summary(None, UID, DAY, {"lang": "uk"})
    assert "Оцінка дня" in text and "/premium" in text
    assert summary_env["ai"] == 0 and summary_env["quota"] == 0 and summary_env["legacy"] == 0
    focus, tip = summary_env["saved"][0]
    assert tip == summary.tip_text(focus, "uk", DAY)


def test_summary_premium_gets_ai_review_and_stores_its_tip(flags_on, monkeypatch, summary_env):
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: True)
    text = summary.build_daily_summary(None, UID, DAY, {"lang": "en"})
    assert "Good protein at lunch" in text and "add beans to lunch" in text
    assert "/premium" not in text
    assert summary_env["quota"] == 1 and summary_env["ai"] == 1
    assert summary_env["saved"][0][1] == "add beans to lunch"


def test_summary_unsafe_ai_text_falls_back_to_rule_tip(flags_on, monkeypatch, summary_env):
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: True)
    summary_env["ai_out"] = ("You probably have lactose intolerance.", "skip the cheat meal")
    text = summary.build_daily_summary(None, UID, DAY, {"lang": "en"})
    assert "intolerance" not in text and "cheat" not in text
    focus, tip = summary_env["saved"][0]
    assert tip == summary.tip_text(focus, "en", DAY)


def test_summary_remembers_yesterdays_tip(flags_on, monkeypatch, summary_env):
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: False)
    monkeypatch.setattr(summary, "yesterday_tip", lambda conn, uid, day: {
        "focus": "protein", "tip": "add <eggs>", "ratio": 0.2, "score": 40, "day": "2026-12-15"})
    text = summary.build_daily_summary(None, UID, DAY, {"lang": "uk"})
    assert "Вчора я радив" in text and "&lt;eggs&gt;" in text


def test_summary_insight_error_falls_back_to_legacy(flags_on, monkeypatch, summary_env):
    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(summary, "load_meals", boom)
    assert summary.build_daily_summary(None, UID, DAY, {"lang": "uk"}) == "LEGACY"


def test_yesterday_tip_only_counts_when_that_summary_was_sent():
    src = inspect.getsource(summary.yesterday_tip)
    assert "summary_sent = 1" in src and "JOIN daily_logs" in src


def test_full_access_while_billing_off(monkeypatch):
    monkeypatch.setenv("FEATURES", "insights=on")
    assert summary.full_access(None, UID) is True


# ---------------------------------------------------------------------------
# Patterns (N8, 4.5, 4.10)
# ---------------------------------------------------------------------------

BASE = date(2026, 11, 1)


def _history(kefir_days, bad_days, days=20, bread_every_day=False, lag_hours=1):
    meals, notes = [], []
    for i in range(days):
        d = (BASE + timedelta(days=i)).isoformat()
        foods = ["oats"] + (["kefir"] if i in kefir_days else []) + (["bread"] if bread_every_day else [])
        meals.append(meal(day=d, hour=8, ingredients=foods, id=i + 1))
        meals.append(meal(day=d, hour=13, ingredients=["soup"], id=100 + i))
        hh = 8 + lag_hours
        notes.append({"date": d, "time": f"{hh:02d}:00", "text": "x",
                      "symptom": "bloat" if i in bad_days else "ok"})
    return meals, notes


def test_patterns_need_enough_data_and_show_nothing_otherwise():
    meals, notes = _history({0, 1}, {0, 1}, days=5)
    a = patterns.analyze(meals, notes)
    assert a.status == patterns.STATUS_NEED_DATA and a.patterns == []
    assert a.days_needed == patterns.MIN_DAYS_LOGGED - 5
    assert patterns.patterns_block(a, "uk") is None
    text = patterns.suspicious_text(a, "uk")
    assert "Поки замало даних" in text and "кефір" not in text


def test_patterns_find_food_with_cases_share_and_lift():
    kefir = {2, 5, 8, 11}
    meals, notes = _history(kefir, {2, 5, 8, 15})       # 3 of 4 kefir days were bad
    a = patterns.analyze(meals, notes, timezone.utc)
    keys = {p.key: p for p in a.patterns}
    assert "kefir" in keys and "group:dairy" in keys
    p = keys["kefir"]
    assert (p.cases, p.exposures) == (3, 4) and p.confidence == "low"
    assert "oats" not in keys and "soup" not in keys    # eaten every day: no lift
    block = patterns.patterns_block(a, "uk")
    assert "kefir" in block and "3 з 4" in block
    assert i18n.t("insights_i.pattern_footer", locale="uk") in block
    assert "Впевненість" in block


def test_patterns_below_threshold_are_not_shown():
    meals, notes = _history({2, 5, 8, 11}, {2, 5, 15, 16})   # 2 of 4
    a = patterns.analyze(meals, notes)
    assert a.status == patterns.STATUS_OK and "kefir" not in {p.key for p in a.patterns}


def test_patterns_ignore_marks_outside_the_lag_window():
    # the "bad" mark comes before breakfast (lag < 0): no link to kefir
    meals, notes = _history({2, 5, 8, 11}, {2, 5, 8, 11}, lag_hours=-2)
    a = patterns.analyze(meals, notes)
    assert "kefir" not in {p.key for p in a.patterns}


def test_bad_note_detection():
    assert patterns.is_bad_note({"symptom": "bloat"}) is True
    assert patterns.is_bad_note({"symptom": "ok"}) is False
    assert patterns.is_bad_note({"text": "все ок"}) is False      # noqa: i18n
    assert patterns.is_bad_note({"text": "болить живіт"}) is True  # noqa: i18n
    assert patterns.is_bad_note({"text": ""}) is False


def test_food_groups_skip_lookalike_words():
    assert "group:coffee" in patterns.food_keys({"ingredients": [{"name": "кава з молоком"}]})  # noqa: i18n
    assert "group:coffee" not in patterns.food_keys({"ingredients": [{"name": "кавун"}]})  # noqa: i18n
    assert "group:legumes" not in patterns.food_keys({"ingredients": [{"name": "peach"}]})


def test_find_patterns_reads_nothing_without_consent(monkeypatch):
    import lib.privacy as privacy
    read = []
    monkeypatch.setattr(privacy, "has_health_consent", lambda conn, uid: False)
    monkeypatch.setattr(patterns, "wellbeing_reader", lambda: lambda *a: read.append(a) or [])
    monkeypatch.setattr(summary, "load_meals", lambda *a: read.append(a) or [])
    a = patterns.find_patterns(None, UID, {}, date(2026, 12, 16))
    assert a.status == patterns.STATUS_NO_CONSENT and read == []
    assert "згода" in patterns.suspicious_text(a, "uk")


def test_find_patterns_without_stream_f_reader(monkeypatch):
    import lib.privacy as privacy
    monkeypatch.setattr(privacy, "has_health_consent", lambda conn, uid: True)
    monkeypatch.setattr(patterns, "wellbeing_reader", lambda: None)
    assert patterns.find_patterns(None, UID, {}, date(2026, 12, 16)).status == patterns.STATUS_UNAVAILABLE


def test_find_patterns_uses_stream_f_reader_for_the_window(monkeypatch):
    import lib.privacy as privacy
    seen = {}
    meals, notes = _history({2, 5, 8, 11}, {2, 5, 8, 15})
    monkeypatch.setattr(privacy, "has_health_consent", lambda conn, uid: True)

    def reader(conn, user_id, d_from, d_to):
        seen.update(user_id=user_id, d_from=d_from, d_to=d_to)
        return notes
    monkeypatch.setattr(patterns, "wellbeing_reader", lambda: reader)
    monkeypatch.setattr(summary, "load_meals", lambda conn, uid, a, b: meals)
    today = date(2026, 11, 20)
    a = patterns.find_patterns(None, UID, {"tz": "UTC"}, today)
    assert seen == {"user_id": UID, "d_from": today - timedelta(days=patterns.WINDOW_DAYS - 1),
                    "d_to": today}
    assert "kefir" in {p.key for p in a.patterns}


def test_doctor_questions_are_templates_without_diagnosis():
    from lib.memory import looks_like_diagnosis
    meals, notes = _history({2, 5, 8, 11}, {2, 5, 8, 15})
    a = patterns.analyze(meals, notes)
    for loc in ("uk", "en"):
        qs = patterns.doctor_questions(a, ["bloating"], loc)
        assert 3 <= len(qs) <= 5
        assert not any(looks_like_diagnosis(q) for q in qs)


# ---------------------------------------------------------------------------
# Weekly review (N10, 4.4)
# ---------------------------------------------------------------------------

@pytest.fixture
def week_env(monkeypatch):
    import lib.database as db
    import lib.openai_nutrition as on
    from lib import recap
    calls = {"ai": 0, "goals": [], "patterns": 0}
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: {"lang": "uk", "tz": "Europe/Kyiv"})
    monkeypatch.setattr(summary, "purpose_of", lambda conn, uid, p: "diary")
    monkeypatch.setattr(summary, "hide_numbers", lambda conn, p: False)
    end = date(2026, 12, 14)
    ms = []
    for i in range(10):
        d = (end - timedelta(days=i)).isoformat()
        ms.append(meal(day=d, hour=9, ingredients=("oats", "milk", "apple"), protein=15, fiber=3))
    monkeypatch.setattr(summary, "load_meals", lambda conn, uid, a, b: [m for m in ms if a <= m["date"] <= b])
    monkeypatch.setattr(summary, "water_by_day", lambda *a: {})
    monkeypatch.setattr(summary, "water_target", lambda *a: 2000)
    monkeypatch.setattr(summary, "consume_insight_quota", lambda conn, uid: True)
    monkeypatch.setattr(recap, "_last_goal", lambda conn, uid, end: {
        "week_end": "2026-12-07", "focus": "protein", "goal": "more protein", "ratio": 0.1})
    monkeypatch.setattr(recap, "_save_goal", lambda conn, uid, end, focus, goal, ratio, avg:
                        calls["goals"].append((focus, goal)))
    monkeypatch.setattr(recap, "_wellbeing_week", lambda *a: {"marked_days": 5, "good_days": 4})

    def ai(*a, **k):
        calls["ai"] += 1
        return ("A steady week, Tuesday was the best.", "add vegetables to lunch 4 days")
    monkeypatch.setattr(on, "generate_week_review", ai)

    def fp(*a, **k):
        calls["patterns"] += 1
        return patterns.Analysis(patterns.STATUS_NEED_DATA)
    monkeypatch.setattr(patterns, "find_patterns", fp)
    calls["end"] = end
    return calls


def test_weekly_review_is_none_when_flag_off(monkeypatch, week_env):
    from lib import recap
    monkeypatch.setenv("FEATURES", "")
    assert recap.weekly_review(None, UID, week_env["end"]) is None


def test_weekly_review_free_is_short_rule_based(flags_on, monkeypatch, week_env):
    from lib import recap
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: False)
    text = recap.weekly_review(None, UID, week_env["end"])
    assert "Днів із записами: 7 з 7" in text
    assert "минулого тижня" in text and "/premium" in text
    assert "Мета на наступний тиждень" in text
    assert "4 з 5" in text                     # wellbeing days
    assert week_env["ai"] == 0 and week_env["patterns"] == 0
    focus, goal = week_env["goals"][0]
    assert goal == i18n.t(f"insights_i.goal_{focus}", locale="uk")


def test_weekly_review_premium_adds_ai_and_patterns(flags_on, monkeypatch, week_env):
    from lib import recap
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: True)
    text = recap.weekly_review(None, UID, week_env["end"])
    assert "A steady week" in text and "add vegetables to lunch 4 days" in text
    assert week_env["ai"] == 1 and week_env["patterns"] == 1
    assert "Поки замало даних" not in text     # need-data is never pushed into the review
    assert "/premium" not in text


def test_weekly_goal_check():
    from lib import recap
    this_week = {"avg_score": 70, "avg_ratio": {"protein": 0.85, "fiber": 0.3}}
    assert recap.goal_worked({"focus": "protein", "ratio": 0.4}, this_week) is True
    assert recap.goal_worked({"focus": "fiber", "ratio": 0.4}, this_week) is False
    assert recap.goal_worked({"focus": "water", "ratio": 0.4}, this_week) is None


def test_weekly_cron_calls_review_in_a_stream_i_block():
    import api.cron_weekly_weight_checkin as cron
    src = inspect.getsource(cron.run_weekly_checkin)
    assert "# stream I" in src and "send_weekly_review(" in src
    from lib import recap
    assert callable(recap.weekly_review) and callable(recap.send_weekly_review)


# ---------------------------------------------------------------------------
# Report links (N7, 4.3)
# ---------------------------------------------------------------------------

class _LinkCur:
    def __init__(self, store):
        self.s = store
        self.rowcount = 0
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        q = " ".join(sql.split())
        now = datetime.now(timezone.utc)
        rows = self.s.rows
        active = lambda r: r["revoked_at"] is None and r["expires_at"] > now  # noqa: E731
        if q.startswith("SELECT COUNT(*) FROM report_links"):
            self._one = (sum(1 for r in rows if r["user_id"] == params[0] and active(r)),)
        elif q.startswith("INSERT INTO report_links"):
            rid = len(rows) + 1
            rows.append({"id": rid, "user_id": params[0], "token_hash": params[1], "kind": params[2],
                         "date_from": params[3], "date_to": params[4], "expires_at": params[5],
                         "revoked_at": None, "views": 0, "created_at": now})
            self._one = (rid,)
        elif q.startswith("SELECT id, kind, date_from"):
            self._all = [(r["id"], r["kind"], r["date_from"], r["date_to"], r["expires_at"], r["views"])
                         for r in rows if r["user_id"] == params[0] and active(r)]
        elif q.startswith("UPDATE report_links SET revoked_at"):
            hit = [r for r in rows if r["id"] == params[0] and r["user_id"] == params[1]
                   and r["revoked_at"] is None]
            for r in hit:
                r["revoked_at"] = now
            self.rowcount = len(hit)
        elif q.startswith("SELECT id, user_id, kind"):
            r = next((r for r in rows if r["token_hash"] == params[0]), None)
            self._one = (r["id"], r["user_id"], r["kind"], r["date_from"], r["date_to"],
                         r["expires_at"], r["revoked_at"]) if r else None
        elif q.startswith("UPDATE report_links SET views"):
            for r in rows:
                if r["id"] == params[0]:
                    r["views"] += 1
        else:
            raise AssertionError(f"unexpected SQL: {q[:80]}")

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _LinkConn:
    def __init__(self):
        self.rows = []

    def cursor(self):
        return _LinkCur(self)

    def commit(self):
        pass

    def rollback(self):
        pass


TODAY = date(2026, 12, 16)


def test_token_is_random_and_only_its_hash_is_stored():
    conn = _LinkConn()
    status, token, link = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    assert status == "ok" and reports.valid_token_format(token)
    assert conn.rows[0]["token_hash"] == reports.hash_token(token) != token
    assert token not in json.dumps(conn.rows, default=str)
    assert link["date_from"] == "2026-12-10" and link["date_to"] == "2026-12-16"
    assert conn.rows[0]["expires_at"] - datetime.now(timezone.utc) > timedelta(days=6, hours=23)


def test_link_opens_only_its_owners_data_and_unknown_tokens_fail():
    conn = _LinkConn()
    _, tok_a, _ = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    _, tok_b, _ = reports.create_link(conn, OTHER, "coach", 7, TODAY, full=False, consent=False)
    assert reports.resolve(conn, tok_a)["user_id"] == UID
    assert reports.resolve(conn, tok_b)["user_id"] == OTHER
    assert reports.resolve(conn, reports.new_token()) is None
    assert reports.resolve(conn, tok_a[:-1] + ("A" if tok_a[-1] != "A" else "B")) is None
    assert reports.resolve(conn, "short") is None
    assert reports.resolve(conn, "' OR 1=1 --") is None


def test_revoked_link_stops_working_and_others_cannot_revoke():
    conn = _LinkConn()
    _, tok, link = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    assert reports.revoke_link(conn, OTHER, link["id"]) is False
    assert reports.resolve(conn, tok) is not None
    assert reports.revoke_link(conn, UID, link["id"]) is True
    assert reports.resolve(conn, tok) is None
    assert reports.revoke_link(conn, UID, link["id"]) is False
    assert reports.list_links(conn, UID) == []


def test_expired_link_stops_working():
    conn = _LinkConn()
    _, tok, _ = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    conn.rows[0]["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert reports.resolve(conn, tok) is None


def test_link_rules_by_tariff_and_consent():
    conn = _LinkConn()
    assert reports.create_link(conn, UID, "coach", 28, TODAY, full=False, consent=True)[0] == "bad_period"
    assert reports.create_link(conn, UID, "coach", 28, TODAY, full=True, consent=False)[0] == "ok"
    assert reports.create_link(conn, UID, "doctor", 7, TODAY, full=True, consent=False)[0] == "no_consent"
    assert reports.create_link(conn, UID, "spy", 7, TODAY, full=True, consent=True)[0] == "bad_kind"
    for _ in range(reports.MAX_ACTIVE_LINKS - 1):
        reports.create_link(conn, UID, "coach", 7, TODAY, full=True, consent=False)
    assert reports.create_link(conn, UID, "coach", 7, TODAY, full=True, consent=False)[0] == "too_many"


@pytest.fixture
def report_env(monkeypatch):
    import lib.database as db
    import lib.privacy as privacy
    seen = {"meals_for": [], "reader": 0, "consent": True}
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: {"lang": "uk", "tz": "Europe/Kyiv"})
    monkeypatch.setattr(db, "get_health_profile", lambda conn, uid: {"allergens": ["горіхи"],  # noqa: i18n
                                                                      "conditions": []})
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: False)

    def load(conn, uid, a, b):
        seen["meals_for"].append(uid)
        return [meal(day="2026-12-15", description="<script>alert(1)</script> борщ",  # noqa: i18n
                     photo="AgAD", id=7)]
    monkeypatch.setattr(summary, "load_meals", load)
    monkeypatch.setattr(summary, "water_by_day", lambda *a: {"2026-12-15": 1500})
    monkeypatch.setattr(summary, "weights_between", lambda *a: [{"date": "2026-12-15", "kg": 70.5}])
    monkeypatch.setattr(privacy, "has_health_consent", lambda conn, uid: seen["consent"])

    def reader(conn, uid, a, b):
        seen["reader"] += 1
        return [{"date": "2026-12-15", "time": "14:00", "text": "<b>bloated</b>", "symptom": "bloat"}]
    monkeypatch.setattr(patterns, "wellbeing_reader", lambda: reader)
    monkeypatch.setattr(patterns, "find_patterns", lambda *a, **k: patterns.Analysis(patterns.STATUS_NEED_DATA))
    return seen


def test_report_page_reads_the_link_owner_and_escapes_everything(flags_on, report_env):
    from api.report import open_report
    conn = _LinkConn()
    _, tok, _ = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    status, ctype, body = open_report(conn, tok, nonce="n0nce")
    page = body.decode()
    assert status == 200 and ctype.startswith("text/html")
    assert report_env["meals_for"] == [UID]
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert 'nonce="n0nce"' in page and "noindex" in page
    assert "Самопочуття" not in page and report_env["reader"] == 0   # coach: no health data
    assert "photo=" not in page                                       # photos are Premium
    assert "@kuswise_bot" in page


def test_report_page_404_after_revoke_and_when_flag_off(flags_on, monkeypatch, report_env):
    from api.report import open_report
    conn = _LinkConn()
    _, tok, link = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    monkeypatch.setenv("FEATURES", "")
    assert open_report(conn, tok)[0] == 404
    monkeypatch.setenv("FEATURES", "insights=on")
    assert open_report(conn, tok)[0] == 200
    reports.revoke_link(conn, UID, link["id"])
    status, _, body = open_report(conn, tok)
    assert status == 404 and "борщ".encode() not in body  # noqa: i18n
    assert report_env["meals_for"] == [UID]


def test_doctor_report_shows_wellbeing_only_with_consent_at_view_time(flags_on, report_env):
    from api.report import open_report
    conn = _LinkConn()
    _, tok, _ = reports.create_link(conn, UID, "doctor", 7, TODAY, full=False, consent=True)
    page = open_report(conn, tok)[2].decode()
    assert "Самопочуття" in page and "&lt;b&gt;bloated&lt;/b&gt;" in page
    assert "горіхи" in page and "Питання" in page  # noqa: i18n
    report_env["consent"] = False                  # consent withdrawn after sharing
    reader_calls = report_env["reader"]
    page = open_report(conn, tok)[2].decode()
    assert "bloated" not in page and "горіхи" not in page  # noqa: i18n
    assert report_env["reader"] == reader_calls


def test_report_photo_needs_premium_and_the_owners_meal(flags_on, monkeypatch, report_env):
    from api import report as api_report
    src = inspect.getsource(reports.photo_file_id)
    assert "user_id = %s" in src and "date >= %s" in src
    conn = _LinkConn()
    _, tok, _ = reports.create_link(conn, UID, "coach", 7, TODAY, full=False, consent=False)
    assert api_report.open_report(conn, tok, photo="7")[0] == 404          # free tier
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: True)
    seen = {}

    def photo_id(conn, link, meal_id):
        seen.update(user=link["user_id"], meal=meal_id)
        return "AgAD"
    monkeypatch.setattr(reports, "photo_file_id", photo_id)
    import lib.telegram_helpers as th
    monkeypatch.setattr(th, "get_file_bytes", lambda fid, max_bytes=0: b"JPEG")
    assert api_report.open_report(conn, tok, photo="7") == (200, "image/jpeg", b"JPEG")
    assert seen == {"user": UID, "meal": 7}
    assert api_report.open_report(conn, tok, photo="7;drop")[0] == 404


def test_report_http_headers_are_strict():
    src = inspect.getsource(__import__("api.report", fromlist=["_headers"])._headers)
    for h in ("no-store", "noindex", "no-referrer", "frame-ancestors 'none'", "default-src 'none'"):
        assert h in src


def test_report_tables_are_registered_for_delete_and_export():
    from lib import privacy
    for t in ("report_links", "insight_tips", "insight_weekly", "insight_prefs"):
        assert privacy.USER_TABLES.get(t) == "user_id"


# ---------------------------------------------------------------------------
# Seasonal tips (4.9, N16)
# ---------------------------------------------------------------------------

def test_orthodox_easter():
    assert seasonal.orthodox_easter(2027) == date(2027, 5, 2)   # PLATFORM_CHECKS.md
    assert seasonal.orthodox_easter(2026) == date(2026, 4, 12)
    assert seasonal.orthodox_easter(2025) == date(2025, 4, 20)


def test_seasonal_due_items():
    assert seasonal.due_item(date(2026, 12, 21), None, None)[1]["id"] == "sviatvechir_rizdvo"
    assert seasonal.due_item(date(2026, 12, 21), None, "sviatvechir_rizdvo:2026") is None or \
        seasonal.due_item(date(2026, 12, 21), None, "sviatvechir_rizdvo:2026")[0] != "holiday"
    assert seasonal.due_item(date(2027, 4, 29), "2027-04", None)[1]["id"] == "velykden"
    assert seasonal.due_item(date(2027, 5, 2), "2027-05", None) is None      # the day itself: too late
    kind, item = seasonal.due_item(date(2027, 1, 3), "2026-12", None)
    assert kind == "month" and item["month"] == 1
    assert seasonal.due_item(date(2027, 1, 3), "2027-01", None) is None
    assert seasonal.due_item(date(2027, 1, 15), None, None) is None


def test_seasonal_texts_render_in_both_languages():
    _, item = seasonal.due_item(date(2027, 1, 3), None, None)
    for loc in ("uk", "en"):
        text = seasonal.month_text(item, loc)
        assert item["tip"][loc][:20] in text
        kb = seasonal.keyboard(loc)
        assert kb["inline_keyboard"][0][0]["callback_data"] == "ins:so"
    _, h = seasonal.due_item(date(2027, 4, 29), "2027-04", None)
    assert h["guide"]["uk"]["title"] in seasonal.holiday_text(h, "uk")


def test_seasonal_send_is_noop_with_flag_off(monkeypatch):
    monkeypatch.setenv("FEATURES", "")
    assert seasonal.send_due_seasonal(object()) == {"skipped": "flag_off"}


def test_seasonal_send_stamps_and_sends_once(flags_on, monkeypatch):
    stamps, sent = [], []
    monkeypatch.setattr(seasonal, "cohort", lambda conn: [
        {"user_id": UID, "lang": "uk", "local_date": "2027-01-02", "month_stamp": "2026-12",
         "holiday_stamp": None},
        {"user_id": OTHER, "lang": "en", "local_date": "2027-01-02", "month_stamp": "2027-01",
         "holiday_stamp": None},
    ])
    monkeypatch.setattr(seasonal, "_stamp", lambda conn, uid, kind, value, today: stamps.append((uid, kind, value)))
    import lib.cronkit as ck
    monkeypatch.setattr(ck, "set_blocked", lambda *a: None)
    out = seasonal.send_due_seasonal(object(), sender=lambda uid, text, reply_markup=None:
                                     sent.append(uid) or {"ok": True})
    assert sent == [UID] and stamps == [(UID, "month", "2027-01")]
    assert out["sent_month"] == 1


def test_seasonal_cohort_respects_mute_and_switch_off():
    src = inspect.getsource(seasonal.cohort)
    assert "nudge_optout" in src and "seasonal_off" in src and "seasonal_sent_on" in src


def test_morning_cron_sends_seasonal_in_a_stream_i_block():
    import api.cron_good_morning as gm
    src = inspect.getsource(gm.run_good_morning)
    assert "# stream I" in src and "send_due_seasonal(" in src


# ---------------------------------------------------------------------------
# Wiring, quotas, strings
# ---------------------------------------------------------------------------

def test_report_command_falls_back_to_stub_when_flag_off(monkeypatch):
    from lib.handlers import insights
    monkeypatch.setenv("FEATURES", "")
    msg = {"chat": {"id": UID}, "from": {"id": UID}, "text": "/report"}
    assert insights.handle_report_command(None, msg, {"lang": "uk"}) is False
    src = open(os.path.join(ROOT, "lib", "handlers", "commands.py"), encoding="utf-8").read()
    i = src.index("# stream I: /report")
    assert i < src.index("diary_handlers.stub_command(chat_id, cmd, profile)")


def test_report_command_shows_menu(flags_on, monkeypatch):
    from lib.handlers import insights
    sent = []
    monkeypatch.setattr(insights, "send_message", lambda chat, text, reply_markup=None: sent.append((text, reply_markup)))
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: False)
    msg = {"chat": {"id": UID}, "from": {"id": UID}, "text": "/report"}
    assert insights.handle_report_command(_LinkConn(), msg, {"lang": "uk"}) is True
    text, kb = sent[0]
    data = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert "rep:k:c" in data and "rep:k:d" in data and "ins:sus" in data
    assert all(len(d.encode()) <= 64 for d in data)


def test_free_user_gets_a_7_day_link_from_one_tap(flags_on, monkeypatch):
    from lib.handlers import insights
    sent = []
    monkeypatch.setattr(insights, "send_message", lambda chat, text, reply_markup=None: sent.append((text, reply_markup)))
    monkeypatch.setattr(insights, "answer_callback_query", lambda *a, **k: None)
    monkeypatch.setattr(summary, "full_access", lambda conn, uid: False)
    monkeypatch.setattr(insights, "_consent", lambda conn, uid: False)
    conn = _LinkConn()
    cb = {"id": "1", "data": "rep:k:c", "from": {"id": UID}, "message": {"chat": {"id": UID}, "message_id": 3}}
    insights.handle_callback(conn, cb, {"lang": "uk", "tz": "Europe/Kyiv"})
    assert len(conn.rows) == 1 and conn.rows[0]["user_id"] == UID
    text, kb = sent[-1]
    assert "/api/report?t=" in text and "/premium" in text
    assert kb["inline_keyboard"][0][0]["callback_data"] == f"rep:rv:{conn.rows[0]['id']}"
    # doctor without consent: no link, a consent explanation instead
    cb["data"] = "rep:k:d"
    insights.handle_callback(conn, cb, {"lang": "uk"})
    assert len(conn.rows) == 1 and "згод" in sent[-1][0]


def test_webhook_routes_stream_i_callbacks():
    src = open(os.path.join(ROOT, "api", "webhook.py"), encoding="utf-8").read()
    assert 'data.startswith(("rep:", "ins:"))' in src and "# stream I" in src


def test_insight_quota_in_every_tier_and_costed():
    from lib import quotas
    from lib.config import COST_RATES
    for tier in ("legacy", "free", "premium"):
        assert summary.QUOTA_ACTION in quotas.TIER_LIMITS[tier]
    assert quotas.TIER_LIMITS["free"][summary.QUOTA_ACTION] == 0
    assert COST_RATES[summary.QUOTA_ACTION] > 0


def test_migration_300_is_in_stream_i_range():
    from lib import migrations
    ids = [i for i, _ in migrations.discover() if 300 <= i <= 319]
    assert ids == [300]
    src = open(os.path.join(ROOT, "lib", "migrations", "m300_insights.py"), encoding="utf-8").read()
    for table in ("insight_tips", "insight_weekly", "insight_prefs", "report_links"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in src
    assert re.search(r"token_hash\s+TEXT", src) and not re.search(r"\btoken\s+TEXT", src)


_DYNAMIC = {
    "band_": [f"band_{b}" for _, b in summary.BANDS],
    "part_": [f"part_{k}" for k in summary.POINTS_WEIGHT],
    "tip_": [f"tip_{f}_{v}" for f in (*summary.TIP_FOCUSES, "keep") for v in (1, 2)],
    "goal_": [f"goal_{f}" for f in (*summary.TIP_FOCUSES, "keep")],
    "group_": [f"group_{g}" for g in patterns.GROUPS],
    "confidence_": ["confidence_low", "confidence_medium", "confidence_high"],
    "month_": [f"month_{m}" for m in range(1, 13)],
    "report_link_": ["report_link_coach", "report_link_doctor"],
}


def test_every_insights_string_exists_in_both_languages():
    files = ["lib/summary.py", "lib/patterns.py", "lib/recap.py", "lib/reports.py",
             "lib/seasonal.py", "lib/handlers/insights.py"]
    used: set[str] = set()
    for f in files:
        src = open(os.path.join(ROOT, f), encoding="utf-8").read()
        used |= set(re.findall(r"""_(?:ins_)?t\(\s*["']([a-z_0-9]+)["']""", src))
        used |= set(re.findall(r"""["']([a-z_0-9]+)["']\s+if\s""", src))
        used |= set(re.findall(r"""else\s+["']([a-z_0-9]+)["']""", src))
    for keys in _DYNAMIC.values():
        used |= set(keys)
    used -= {"high", "keep", "seasonal_holiday", "seasonal_month", "uk"}   # not string keys
    dicts = {}
    for lang in ("uk", "en"):
        with open(os.path.join(ROOT, "lib", "i18n", lang, "insights_i.json"), encoding="utf-8") as fh:
            dicts[lang] = json.load(fh)
    missing = [(u, lang) for u in sorted(used) for lang in dicts if f"insights_i.{u}" not in dicts[lang]]
    assert not missing
    # every placeholder matches across the languages
    for key, uk in dicts["uk"].items():
        fields = lambda s: {x[1] for x in string.Formatter().parse(s) if x[1]}  # noqa: E731
        assert fields(uk) == fields(dicts["en"][key]), key


def test_report_strings_avoid_shaming_words():
    for lang in ("uk", "en"):
        with open(os.path.join(ROOT, "lib", "i18n", lang, "insights_i.json"), encoding="utf-8") as fh:
            for key, text in json.load(fh).items():
                assert not summary._BANNED_RE.search(text), key


def test_report_download_rechecks_access_and_consent(flags_on, report_env):
    from api.report import open_report
    conn = _LinkConn()
    _, token, link = reports.create_link(conn, UID, "doctor", 7, TODAY, full=False, consent=True)
    page = open_report(conn, token)[2].decode()
    assert f'/api/report?t={token}&amp;format=pdf' in page
    assert "window.print" not in page
    status, mime, body = open_report(conn, token, pdf=True)
    assert (status, mime) == (200, "application/pdf")
    assert body.startswith(b"%PDF-") and body.rstrip().endswith(b"%%EOF")
    assert token.encode() not in body
    report_env["consent"] = False
    calls = report_env["reader"]
    assert open_report(conn, token, pdf=True)[1] == "application/pdf"
    assert report_env["reader"] == calls
    reports.revoke_link(conn, UID, link["id"])
    assert open_report(conn, token, pdf=True)[0] == 404
    assert open_report(conn, reports.new_token(), pdf=True)[0] == 404


def test_report_domain_scoped_to_staging(monkeypatch):
    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setenv("VERCEL_GIT_COMMIT_REF", "staging")
    token = reports.new_token()
    assert reports.report_url(token) == f"https://reports.kuswise.com/api/report?t={token}"
    monkeypatch.setenv("VERCEL_GIT_COMMIT_REF", "feature")
    assert "reports.kuswise.com" not in reports.report_url(token)
    monkeypatch.setenv("VERCEL_ENV", "production")
    assert "reports.kuswise.com" not in reports.report_url(token)
