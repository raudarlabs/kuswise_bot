"""QA candidate for ages 13–17. Not a prescription or a limit.

Health Canada, Dietary reference intakes tables, EER equations, ages 9 to
<14 and 14 to <19. Activity includes training. Do not infer it from gym days.
https://www.canada.ca/en/health-canada/services/food-nutrition/healthy-eating/dietary-reference-intakes/tables/equations-estimate-energy-requirement.html
"""
from math import isfinite

from lib.age_policy import teen

ACTIVITIES = ("inactive", "low_active", "active", "very_active")
# Intercept, coefficient for height (cm), coefficient for weight (kg).
_COEFFICIENTS = {
    "male": ((-447.51, 13.01, 13.15), (19.12, 8.62, 20.28),
             (-388.19, 12.66, 20.46), (-671.75, 15.38, 23.25)),
    "female": ((55.59, 8.43, 17.07), (-297.54, 12.77, 14.73),
               (-189.55, 11.74, 18.34), (-709.59, 18.22, 14.25)),
}


def estimate(profile):
    age, sex = profile.get("age"), profile.get("sex")
    activity = profile.get("activity_level")
    if not teen(age) or sex not in ("male", "female") or activity not in ACTIVITIES:
        return None
    height, weight = profile.get("height_cm"), profile.get("weight_kg")
    if isinstance(height, (str, bool)) or isinstance(weight, (str, bool)):
        return None
    try:
        h, w = float(height), float(weight)
    except (ValueError, TypeError, OverflowError):
        return None
    if not (isfinite(h) and isfinite(w) and 100 <= h <= 250 and 30 <= w <= 300):
        return None
    base, per_cm, per_kg = _COEFFICIENTS[sex][ACTIVITIES.index(activity)]
    growth = (25 if sex == "male" else 30) if age == 13 else 20
    per_year = 3.68 if sex == "male" else -22.25
    return round(base + per_year * age + per_cm * h + per_kg * w + growth)
