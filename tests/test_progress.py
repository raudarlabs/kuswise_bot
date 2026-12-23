"""A period's summary (lib/progress.py) and the averages under /history."""
from __future__ import annotations

from datetime import datetime

from lib import progress
from lib.formatters import format_period_summary


def _fake(monkeypatch, rows, water, weights):
    monkeypatch.setattr(progress, "get_history_range", lambda conn, uid, a, b: rows)
    monkeypatch.setattr(progress, "get_water_range", lambda conn, uid, a, b: water)
    monkeypatch.setattr(progress, "get_weight_history", lambda conn, uid, limit=120: weights)
    monkeypatch.setattr(progress, "targets", lambda conn, uid, profile: {
        "kcal": 1750, "protein": 120, "fat": 48, "carbs": 149, "water_ml": 2100})


def test_averages_count_only_logged_days(monkeypatch):
    rows = [{"date": "2026-12-13", "calories": 1800, "protein": 100, "fat": 60, "carbs": 180, "meal_count": 3},
            {"date": "2026-12-14", "calories": 0, "protein": 0, "fat": 0, "carbs": 0, "meal_count": 0},
            {"date": "2026-12-15", "calories": 1400, "protein": 80, "fat": 40, "carbs": 150, "meal_count": 2}]
    weights = [{"recorded_at": datetime(2026, 12, 15, 8), "weight_kg": 64.5},   # newest first
               {"recorded_at": datetime(2026, 12, 13, 8), "weight_kg": 65.3},
               {"recorded_at": datetime(2026, 11, 1, 8), "weight_kg": 70.0}]  # before the period
    _fake(monkeypatch, rows, {"2026-12-13": 1500, "2026-12-15": 1300}, weights)
    s = progress.summary(None, 1, {}, "2026-12-13", "2026-12-19")
    assert (s["days_logged"], s["avg_kcal"], s["avg_protein"], s["avg_fat"], s["avg_carbs"]) == (2, 1600, 90, 50, 165)
    assert s["avg_water_ml"] == 1400 and s["targets"]["water_ml"] == 2100
    assert [w["kg"] for w in s["weight"]] == [65.3, 64.5] and s["weight_change_kg"] == -0.8
    assert [d["date"] for d in s["kcal_by_day"]] == ["2026-12-13", "2026-12-15"]


def test_today_stays_out_of_the_full_averages(monkeypatch):
    rows = [{"date": "2026-12-13", "calories": 1800, "protein": 100, "fat": 60, "carbs": 180, "meal_count": 3},
            {"date": "2026-12-15", "calories": 300, "protein": 10, "fat": 5, "carbs": 40, "meal_count": 1}]
    weights = [{"recorded_at": datetime(2026, 11, 1, 8), "weight_kg": 70.0}]  # before the period
    _fake(monkeypatch, rows, {"2026-12-13": 1500, "2026-12-15": 300}, weights)
    s = progress.summary(None, 1, {}, "2026-12-13", "2026-12-15", today="2026-12-15")
    assert s["full"] == {"days": 1, "kcal": 1800, "protein": 100, "fat": 60, "carbs": 180, "water_ml": 1500}
    assert s["avg_kcal"] == 1050 and s["days_logged"] == 2, "as before for older apps"
    assert s["weight"] == [] and s["last_weight"] == {"date": "2026-11-01", "kg": 70.0}
    _fake(monkeypatch, rows[1:], {}, [])
    s = progress.summary(None, 1, {}, "2026-12-13", "2026-12-15", today="2026-12-15")
    assert s["full"] is None and s["last_weight"] is None
    assert "full" not in progress.summary(None, 1, {}, "2026-12-13", "2026-12-15"), "/history does not ask"


def test_training_days(monkeypatch):
    from lib import targets
    monkeypatch.setattr(targets, "get_days", lambda conn, uid: {0, 2})  # Monday, Wednesday
    monkeypatch.setattr(targets, "get_marks", lambda conn, uid, frm: {"2026-12-16": False, "2026-12-18": True})
    got = progress.training(None, 1, {"weight_kg": 70}, "2026-12-14", "2026-12-20")
    assert got == {"bonus_kcal": targets.bonus({"weight_kg": 70})["kcal"], "days": ["2026-12-14", "2026-12-18"]}
    hidden = progress.training(None, 1, {"weight_kg": 70}, "2026-12-14", "2026-12-20", keep=lambda d: d > "2026-12-14")
    assert hidden["days"] == ["2026-12-18"]
    own = {"weight_kg": 70, "manual_macros": {"protein": 100, "fat": 60, "carbs": 200}}
    assert progress.training(None, 1, own, "2026-12-14", "2026-12-20")["bonus_kcal"] == 0
    assert progress.training(None, 1, {"weight_kg": 50, "_protected": True}, "2026-12-14", "2026-12-20")["bonus_kcal"] == 0


def test_hidden_days_and_empty_period(monkeypatch):
    rows = [{"date": "2026-12-13", "calories": 1800, "protein": 100, "fat": 60, "carbs": 180, "meal_count": 3}]
    _fake(monkeypatch, rows, {"2026-12-13": 1500}, [{"recorded_at": datetime(2026, 12, 13), "weight_kg": 65}])
    s = progress.summary(None, 1, {}, "2026-12-13", "2026-12-19", keep=lambda d: d != "2026-12-13")
    assert (s["days_logged"], s["avg_kcal"], s["avg_water_ml"], s["weight"], s["weight_change_kg"]) == (0, 0, 0, [], None)


def test_history_summary_text():
    s = {"days_logged": 6, "avg_kcal": 1640, "avg_protein": 92, "avg_fat": 52, "avg_carbs": 165,
         "avg_water_ml": 1400, "targets": {"kcal": 1750, "protein": 120, "fat": 48, "carbs": 149, "water_ml": 2100},
         "weight": [{"date": "x", "kg": 65.3}, {"date": "y", "kg": 64.5}], "weight_change_kg": -0.8}
    uk = format_period_summary(s, 7, "uk")
    assert "6 з 7" in uk and "1640 / 1750" in uk and "1,4 / 2,1 л" in uk and "64,5 кг (−0,8" in uk
    en = format_period_summary(dict(s, avg_water_ml=0, weight_change_kg=None), 7, "en")
    assert "Water" not in en and "Weight" not in en and "92/120 g" in en


class _FirstDay:
    def __init__(self, first):
        self.first = first

    def cursor(self):
        conn = self

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params):
                pass

            def fetchone(self):
                return (conn.first,)
        return _Cur()


def test_bounds_for_every_period():
    from datetime import date
    b = progress.bounds
    today = "2026-12-19"
    assert b(None, 1, {}, today) == ("week", "2026-12-13", today)
    assert b(None, 1, {"period": "bogus"}, today) == ("week", "2026-12-13", today)
    assert b(None, 1, {"period": "month"}, today) == ("month", "2026-11-20", today)
    assert b(_FirstDay(date(2026, 3, 2)), 1, {"period": "all"}, today) == ("all", "2026-03-02", today)
    assert b(_FirstDay(None), 1, {"period": "all"}, today) == ("all", today, today)
    assert b(_FirstDay(date(2020, 1, 1)), 1, {"period": "all"}, today)[1] == "2023-12-16"   # 1100 days
    rng = {"period": "range", "from": "2026-12-01", "to": "2027-02-01"}
    assert b(None, 1, rng, today) == ("range", "2026-12-01", today)                        # clamped
    assert b(None, 1, {"period": "range", "from": "2026-12-01", "to": "2026-12-01"}, today)[1:] == ("2026-12-01", "2026-12-01")
    for bad in ({"from": "2026-12-10", "to": "2026-12-01"}, {"from": "x", "to": "2026-12-01"},
                {"from": "2026-12-01"}, {"from": "2026-12-25", "to": "2026-12-30"}):
        assert b(None, 1, {"period": "range", **bad}, today) is None, bad


def test_weights_stop_at_the_end_of_the_period(monkeypatch):
    weights = [{"recorded_at": datetime(2026, 12, 18), "weight_kg": 64},
               {"recorded_at": datetime(2026, 12, 5), "weight_kg": 65}]
    _fake(monkeypatch, [], {}, weights)
    s = progress.summary(None, 1, {}, "2026-12-01", "2026-12-10")
    assert [w["kg"] for w in s["weight"]] == [65] and s["weight_change_kg"] is None


def test_longest_run():
    assert progress.longest_run([]) == 0
    assert progress.longest_run(["2026-12-01"]) == 1
    assert progress.longest_run(["2026-12-05", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-06"]) == 3
    assert progress.longest_run(["2026-11-30", "2026-12-01"]) == 2
