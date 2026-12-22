"""Common registration floor. Adult-only features have separate rules."""
from lib import flags

MIN_AGE = 13
MAX_AGE = 100


def valid(age):
    return type(age) is int and MIN_AGE <= age <= MAX_AGE


def needs_age(profile, uid):
    age = (profile or {}).get("age")
    if age is None:
        return flags.is_enabled("age_check", uid) or pilot(uid)
    return not valid(age)


def pilot(uid):
    import os
    return os.getenv("VERCEL_ENV") != "production" and flags.is_enabled("teen_mode", uid)


def teen(age):
    return valid(age) and age < 18


def restricted(profile, uid):
    return pilot(uid) and teen((profile or {}).get("age"))


def protected_profile(profile):
    """Mask legacy targets before serving a profile. Do not mutate stored data."""
    if not profile or not pilot(profile.get("user_id")):
        return profile
    age = profile.get("age")
    if valid(age) and age >= 18:
        return profile
    from lib.teen_energy import estimate
    kcal = estimate(profile) if teen(age) else None
    return dict(profile, goal="maintain", target_weight_kg=None, weekly_delta_kg=None,
                daily_calorie_target=kcal, recommended_calorie_target=kcal, _protected=True)


def denied(profile, uid, action, body):
    """Use stored and proposed age. Check before quotas, saves or model calls."""
    if not pilot(uid):
        return False
    old = (profile or {}).get("age")
    new = body.get("age", old) if action == "profile_set" else old
    if teen(old) and valid(new) and new >= 18:
        # No trusted transition flow yet. A profile patch cannot authorize it.
        return True
    if not (teen(old) or teen(new)):
        return False
    if action == "apple_health_set" and body.get("on") is False:
        return False
    # The preview exposes only reviewed routes. New adult actions stay off.
    if action not in {
        "me", "day", "month", "meal_add", "meal_photo", "meal_get", "meal_delete",
        "meal_confirm", "meal_edit", "meal_favourite", "meals_saved", "meal_relog",
        "water_add", "water_undo", "profile_get", "profile_set", "settings_set",
        "weight_add", "training_get", "training_set", "account_export", "account_delete",
        "chat_clear", "memory_clear", "memory_delete", "consent_set", "push_unregister",
        "auth_logout", "iap_verify",
    }:
        return True
    if action == "meal_edit" and body.get("nutrition") is not None:
        return True
    if action in ("profile_set", "settings_set"):
        return ("goals" in body or body.get("goal") not in (None, "keep", "maintain", "diary")
                or any(body.get(key) is not None for key in (
                    "target_weight_kg", "weekly_delta_kg", "daily_calorie_target",
                    "target_date", "deficit", "calorie_target")))
    return False
