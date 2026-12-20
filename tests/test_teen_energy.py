import pytest

from lib import teen_energy, targets, age_policy


@pytest.mark.parametrize("age, expected", [
    (13, [2364, 2485, 2733, 3024, 1999, 2223, 2347, 2659]),
    (14, [2363, 2484, 2732, 3023, 1966, 2191, 2314, 2627]),
    (17, [2374, 2495, 2743, 3034, 1900, 2124, 2248, 2560]),
])
def test_reference_vectors(age, expected):
    assert [teen_energy.estimate(dict(age=age, sex=sex, height_cm=160, weight_kg=50,
                                      activity_level=level, goal="lose", target_weight_kg=40))
            for sex in ("male", "female") for level in teen_energy.ACTIVITIES] == expected


@pytest.mark.parametrize("invalid", [
    {"age": 12}, {"age": 18}, {"age": True}, {"age": None}, {"age": 13.4},
    {"weight_kg": float("nan")}, {"height_cm": float("inf")}, {"weight_kg": -1},
    {"activity_level": None}, {"activity_level": "gym"}, {"sex": []}, {"height_cm": None},
])
def test_no_adult_default(invalid):
    profile = dict(age=15, sex="female", height_cm=160, weight_kg=50, activity_level="active")
    assert teen_energy.estimate({**profile, **invalid}) is None


def test_legacy_and_training(monkeypatch):
    monkeypatch.setenv("FEATURES", "teen_mode=on")
    monkeypatch.setenv("VERCEL_ENV", "preview")
    legacy = dict(user_id=123, age=17, weight_kg=50, height_cm=160, sex="female",
                  goal="lose", target_weight_kg=40, weekly_delta_kg=-1, daily_calorie_target=1300)
    protected = age_policy.protected_profile(legacy)
    assert protected["target_weight_kg"] is protected["weekly_delta_kg"] is None
    assert targets.day_targets(protected, 1300, True)["calories"] is None
    profile = age_policy.protected_profile(dict(legacy, activity_level="active"))
    assert targets.day_targets(profile, 1300, True)["calories"] == 2248
    assert targets.day_targets(profile, 1300, True)["bonus_kcal"] == 0
    assert legacy["daily_calorie_target"] == 1300
    monkeypatch.setenv("VERCEL_ENV", "production")
    assert not age_policy.pilot(123)
