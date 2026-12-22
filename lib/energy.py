"""Mifflin–St Jeor for adults. Keep the numerical contract in sync with web/calories.ts.
Activity describes ordinary movement EXCLUDING workouts. The bonus is added last.
"""
from __future__ import annotations

from math import floor, isfinite

ACTIVITY = {"sedentary": 1.2, "light": 1.375, "moderate": 1.55, "active": 1.725, "athlete": 1.9}
DEFAULT_ACTIVITY = "sedentary"
FACTORS = {"lose": 0.8, "maintain": 1.0, "gain": 1.1}
FLOOR = {"male": 1500, "female": 1200}


def rounded(value):
    return floor(value + 0.500000001)


def estimate(p):
    """Return a base for a rest day. Never invent a missing age, weight, height or sex."""
    try:
        w, h, age = (float(p[k]) for k in ("weight_kg", "height_cm", "age"))
        sex, goal = p["sex"], p["goal"]
        factor = ACTIVITY[p.get("energy_activity") or DEFAULT_ACTIVITY]
        if not (30 <= w <= 300 and 100 <= h <= 250 and 18 <= age <= 90 and sex in FLOOR):
            return None
        bmr = 10 * w + 6.25 * h - 5 * age + (5 if sex == "male" else -161)
        tdee = bmr * factor
        raw = tdee * FACTORS[goal]
        if not isfinite(raw) or bmr <= 0:
            return None
        base = max(FLOOR[sex], rounded(raw))
        offset = max(-200, min(200, int(p.get("energy_offset") or 0)))
        return {"bmr": rounded(bmr), "tdee": rounded(tdee), "base": base,
                "kcal": max(FLOOR[sex], base + offset), "limited": raw < FLOOR[sex]}
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def manual(p):
    if p.get("energy_manual") is not None:
        return bool(p["energy_manual"])
    daily, rec = p.get("daily_calorie_target"), p.get("recommended_calorie_target")
    # The initial diary placeholder (2000, no recommendation) is not a custom target.
    if not daily or daily == rec or (not rec and daily == 2000):
        return False
    # Before 2026-12-22 a weigh-in stored the computed norm in the daily target
    # only. Such a mismatch is not the owner's choice.
    from lib.config import workbook_targets
    return daily not in workbook_targets(p)


def apply(p):
    """Materialize the effective rest target on read, including existing profiles.
    An incomplete profile keeps its saved value until the owner supplies details.
    """
    calc = estimate(p)
    if calc:
        custom = manual(p)
        p["recommended_calorie_target"] = calc["kcal"]
        if not custom:
            p["daily_calorie_target"] = calc["kcal"]
        p["energy_manual"] = custom
    return p


def ready(p):
    """The user's own macros or target, or a calculable adult profile. Never a
    setup placeholder. A teenager's estimate has its own rules (teen_energy)."""
    from lib.targets import manual_macros
    return bool(p.get("_protected") or manual_macros(p) or manual(p) or estimate(p))


def reference(p):
    return int(apply(dict(p)).get("daily_calorie_target") or 0)


def macros(p, kcal):
    """Anchor protein and fat to current weight. Carbs use the remaining budget."""
    from lib.config import MACRO_PER_KG, MIN_FAT_G, macro_gram_targets
    if not kcal or not p.get("weight_kg") or p.get("goal") not in MACRO_PER_KG:
        return macro_gram_targets(kcal)
    w = float(p["weight_kg"])
    coeff = MACRO_PER_KG[p["goal"]]
    protein = rounded(w * coeff["protein"])
    fat = max(MIN_FAT_G, rounded(w * coeff["fat"]))
    if 4 * protein + 9 * fat > kcal:
        fat = max(MIN_FAT_G, rounded(0.5 * w), floor((kcal - 4 * protein) / 9))
        protein = min(protein, floor((kcal - 9 * fat) / 4))
        if protein < rounded(1.6 * w):
            protein, fat = rounded(kcal * .30 / 4), rounded(kcal * .30 / 9)
    return {"protein": protein, "fat": fat, "carbs": rounded((kcal - 4 * protein - 9 * fat) / 4)}


def profile_macros(p):
    from lib.targets import macros_for
    day = macros_for(p)
    return {k: day[k] for k in ("protein", "carbs", "fat")}
