"""Draft hand edits become corrections (lib/meal_drafts.py); failed
correction writes are logged without the user's food (lib/personalization.py).
The database flow is in scripts/e2e_draft_corrections.py."""
from __future__ import annotations

from lib import meal_drafts, personalization


class _Boom:
    def cursor(self):
        raise RuntimeError("Borscht 350 g")

    def rollback(self):
        pass

    def commit(self):
        pass


def test_failed_correction_write_is_logged_without_food(monkeypatch):
    seen = []
    monkeypatch.setattr("lib.log.warn", lambda event, **f: seen.append((event, f)))
    personalization.record_correction(_Boom(), 7, "manual", {"dish_name": "Borscht"},
                                      {"dish_name": "Borscht", "nutrition": {"calories": 300}})
    events = [e for e, _ in seen]
    assert "correction_write_failed" in events and "alias_write_failed" in events
    assert all(f == {"error_type": "RuntimeError", "user_id": 7} for _, f in seen)
    assert "Borscht" not in repr(seen)


def test_no_correction_when_nothing_changed(monkeypatch):
    calls = []
    monkeypatch.setattr(personalization, "record_correction", lambda *a, **k: calls.append(k) or True)
    same = {"nutrition": {"calories": 300}, "asks": [{"id": "fat"}]}
    assert meal_drafts._record_edits(None, 1, dict(same), {"nutrition": {"calories": 300}}) is False
    assert meal_drafts._record_edits(None, 1, None, same) is False
    assert meal_drafts._record_edits(None, 1, '{"nutrition": {"calories": 500}}', same) is True
    assert calls[0]["source"] == "manual" and "asks" not in calls[0]["corrected"]
    assert calls[0]["original"] == {"nutrition": {"calories": 500}}


def test_scaled_back_from_zero_uses_the_base():
    from lib.app_api import _scaled
    base = {"nutrition": {"calories": 420, "protein_g": 20},
            "ingredients": [{"estimated_grams": 300, "estimated_calories": 300},
                            {"estimated_grams": 60, "estimated_calories": 120}]}
    zero = _scaled(base, [0, 60])
    assert zero["nutrition"]["calories"] == 120
    back = _scaled(zero, [300, 60], base=base)
    assert back["nutrition"]["calories"] == 420 and back["ingredients"][0]["estimated_calories"] == 300
    all_zero = _scaled(base, [0, 0])
    assert _scaled(all_zero, [300, 60], base=base)["nutrition"] == {"calories": 420, "protein_g": 20.0,
                                                                   "carbs_g": 0.0, "fat_g": 0.0,
                                                                   "fiber_g": 0.0, "sugar_g": 0.0}


def test_rounding_is_not_a_correction():
    a = {"nutrition": {"calories": 431.0}, "ingredients": [{"estimated_grams": 350}]}
    b = {"nutrition": {"calories": 432.4}, "ingredients": [{"estimated_grams": 350.2}]}
    assert meal_drafts._same_food(a, b)
    assert not meal_drafts._same_food(a, {"nutrition": {"calories": 431}, "ingredients": [{"estimated_grams": 351}]})
