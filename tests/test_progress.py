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
