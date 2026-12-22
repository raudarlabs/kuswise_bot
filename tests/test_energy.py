"""The energy contract for the bot, Mini App and native client."""
from datetime import date, timedelta
from pathlib import Path

import pytest

from lib import energy, energy_review, targets

P = dict(user_id=14, age=40, sex="male", weight_kg=80, height_cm=180, goal="maintain",
         energy_activity="sedentary")
TODAY = date(2026, 12, 11)


def test_online_paths_never_use_the_old_workbook():
    root = Path(__file__).resolve().parents[1]
    for path in [*root.joinpath("lib").rglob("*.py"), *root.joinpath("api").rglob("*.py")]:
        if path.name != "config.py":
            assert "calorie_target_from_profile(" not in path.read_text()
            assert "macro_gram_targets_from_profile(" not in path.read_text()


@pytest.mark.parametrize("goal,rest", [("lose", 1661), ("maintain", 2076), ("gain", 2284)])
def test_rest_day_current_weight_and_single_bonus(goal, rest):
    p = dict(P, goal=goal, target_weight_kg=67)
    assert energy.estimate(p)["bmr"] == 1730
    assert energy.reference(p) == rest
    train = targets.profile_with(p, True)
    assert train["daily_calorie_target"] == rest + 320
    assert targets.profile_with(train, True) == train
    assert targets.profile_with(train, False)["daily_calorie_target"] == rest
    assert targets.macros_for(train) == targets.day_targets(p, rest, True)
    assert targets.macros_for(train)["fat"] == targets.macros_for(p)["fat"]


def test_adults_with_complete_profiles_only():
    for key in ("age", "sex", "height_cm", "weight_kg", "goal"):
        assert energy.estimate({**P, key: None}) is None
    assert not energy.ready(dict(P, age=None, daily_calorie_target=2000))
    assert energy.estimate(dict(P, age=17)) is None
    assert energy.estimate(dict(P, age=91)) is None
    assert energy.estimate(dict(P, energy_activity="other")) is None
    p = dict(P, age=30, sex="female", height_cm=170, weight_kg=82.5, goal="lose")
    assert energy.reference(p) == 1513
    assert energy.reference(dict(p, energy_activity="moderate")) == 1955
    assert energy.reference(dict(p, weight_kg=40, energy_offset=-100)) == 1200
    assert energy.reference(dict(P, age=None, daily_calorie_target=1830)) == 1830


def test_existing_targets():
    p = dict(P, daily_calorie_target=2408, recommended_calorie_target=2408)
    assert energy.reference(p) == 2076
    assert energy.reference(dict(p, daily_calorie_target=1830)) == 1830
    assert energy.reference(dict(p, daily_calorie_target=2000, recommended_calorie_target=None)) == 2076
    assert energy.reference(dict(p, energy_manual=True)) == 2408
    assert energy.reference(dict(p, energy_offset=100)) == 2176
    assert energy.reference(dict(p, weight_kg=81, energy_offset=100)) == 2188


def _check(p=P, days=16, first=79, last=80, actual=2076, omit=()):
    entries = {TODAY - timedelta(days=i): (actual, 2076) for i in range(days + 1)}
    weights = {TODAY - timedelta(days=i): first if i > 7 else last
               for i in (2, 4, 18, 20) if i not in omit}
    return energy_review.evaluate(p, TODAY, entries, weights)


def test_review_uses_complete_days_weeks_and_rejects_outliers():
    assert _check(days=15)["status"] == "collect"
    assert _check(omit=(18,))["status"] == "collect"
    assert _check(omit=(2,))["status"] == "collect"
    assert _check(last=79)["status"] == "steady"
    assert _check(last=83)["status"] == "check"
    assert _check(actual=1800)["status"] == "check"
    assert _check(dict(P, energy_manual=True))["status"] == "unavailable"
    assert _check(dict(P, age=16))["status"] == "unavailable"
    assert _check(dict(P, energy_offset=-200))["status"] == "check"


def test_review_reversible_direction_and_token_bound_to_inputs():
    result = _check()
    assert result["next"] == 1976 and result["days"] == 16
    assert _check(first=81)["next"] == 2176
    assert _check(dict(P, user_id=2))["token"] != result["token"]
    assert _check(dict(P, weight_kg=81))["token"] != result["token"]
    assert "energy_offset" not in P


def _old_weigh_in(p, new_weight):
    """What the bot stored before 2026-12-22: only the daily target moved."""
    from lib.config import calorie_target_from_profile as old
    rec = old(p["weight_kg"], p["goal"], p.get("target_weight_kg"), p.get("age"))
    daily = old(new_weight, p["goal"], p.get("target_weight_kg"), p.get("age"))
    assert rec != daily
    return dict(p, weight_kg=new_weight, daily_calorie_target=daily, recommended_calorie_target=rec)


@pytest.mark.parametrize("goal,target", [("lose", None), ("lose", 55), ("maintain", None), ("gain", 90)])
def test_old_weigh_in_does_not_freeze_the_target(goal, target):
    start = dict(P, goal=goal, target_weight_kg=None)
    p = dict(_old_weigh_in(start, 70), target_weight_kg=target)
    assert not energy.manual(p)
    assert energy.reference(p) == energy.estimate(p)["kcal"]
    # A number the person typed stays theirs.
    assert energy.reference(dict(p, daily_calorie_target=1777)) == 1777
    assert energy.reference(dict(p, energy_manual=True)) == p["daily_calorie_target"]


def test_custom_target_has_a_way_back(monkeypatch):
    from lib.handlers import energy as handler
    sent, saved = [], []
    custom = dict(P, daily_calorie_target=1777, recommended_calorie_target=2076, energy_manual=True, lang="en")
    monkeypatch.setattr(handler, "send_message", lambda uid, text, reply_markup=None: sent.append((text, reply_markup)))
    monkeypatch.setattr(handler, "answer_callback_query", lambda *a: None)
    monkeypatch.setattr(handler.energy_review, "review", lambda conn, p: {
        "status": "manual" if energy.manual(p) else "waiting"})
    monkeypatch.setattr(handler, "update_profile", lambda conn, uid, **kw: saved.append((uid, kw)))
    monkeypatch.setattr(handler, "get_profile", lambda conn, uid: energy.apply(dict(custom, energy_manual=False)))
    monkeypatch.setattr(handler, "_dashboard_url", lambda **kw: "https://example.test/app")
    handler.show(None, 14, custom)
    assert sent[-1][1]["inline_keyboard"][0][0]["callback_data"] == "energy:auto"
    cb = {"id": "1", "data": "energy:auto", "from": {"id": 14}, "message": {"chat": {"id": 14}}}
    handler.callback(None, cb, custom)
    assert saved == [(14, {"energy_manual": False, "manual_macros": None})]
    assert "2076" in sent[-1][0] and "energy:auto" not in str(sent[-1][1])
