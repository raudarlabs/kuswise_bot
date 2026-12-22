"""Daily calorie and macro targets, including training days.

The base norm is grams per kg × goal (``lib/config.py``; for ``lose`` the
target weight, see ``config.basis_weight``). On a training day the norm
gets ``TRAINING_KCAL_PER_KG`` × current weight on top — roughly one hour of
ordinary strength training — mostly as carbohydrates.

A day is a training day when the user marked it with the
"🏋️ Training today" button or Apple Health had a workout
(``training_marks``, lib/apple_health.py), otherwise when its weekday
is one of the usual training days (``training_prefs.days``, Monday = 0).
"""
from __future__ import annotations

from datetime import date, datetime

from lib import config as config_mod
from lib.log import error

TRAINING_KCAL_PER_KG = 4.0
TRAINING_CARB_SHARE = 0.8      # the rest of the bonus goes to protein
WEEKDAYS = tuple(range(7))     # Monday = 0 … Sunday = 6


# ---------- weekday sets ----------

def parse_days(raw: str | None) -> set[int]:
    out = set()
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit() and int(part) in WEEKDAYS:
            out.add(int(part))
    return out


def format_days(days) -> str:
    return ",".join(str(d) for d in sorted(set(days)) if d in WEEKDAYS)


def _weekday(day) -> int | None:
    if isinstance(day, datetime):
        return day.weekday()
    if isinstance(day, date):
        return day.weekday()
    try:
        return datetime.strptime(str(day)[:10], "%Y-%m-%d").weekday()
    except ValueError:
        return None


# ---------- storage ----------

def get_days(conn, user_id: int) -> set[int]:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT days FROM training_prefs WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
        return parse_days(row[0]) if row else set()
    except Exception as exc:
        error("training_days_read_failed", exc=exc, user_id=user_id)
        _rollback(conn)
        return set()


def set_days(conn, user_id: int, days) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO training_prefs (user_id, days, updated_at) VALUES (%s, %s, NOW())
               ON CONFLICT (user_id) DO UPDATE SET days = EXCLUDED.days, updated_at = NOW()""",
            (user_id, format_days(days)),
        )
    conn.commit()


def get_mark(conn, user_id: int, day: str) -> bool | None:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT trained FROM training_marks WHERE user_id = %s AND date = %s",
                        (user_id, day))
            row = cur.fetchone()
        return bool(row[0]) if row else None
    except Exception as exc:
        error("training_mark_read_failed", exc=exc, user_id=user_id)
        _rollback(conn)
        return None


def mark_source(conn, user_id: int, day: str) -> str | None:
    """Who marked the day: ``user`` (the button) or ``health`` (a workout in
    Apple Health, lib/apple_health.py)."""
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT source FROM training_marks WHERE user_id = %s AND date = %s", (user_id, day))
            row = cur.fetchone()
        return row[0] if row else None
    except Exception as exc:
        error("training_source_read_failed", exc=exc, user_id=user_id)
        _rollback(conn)
        return None


def set_mark(conn, user_id: int, day: str, trained: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO training_marks (user_id, date, trained, updated_at) VALUES (%s, %s, %s, NOW())
               ON CONFLICT (user_id, date) DO UPDATE SET trained = EXCLUDED.trained, source = 'user', updated_at = NOW()""",
            (user_id, day, bool(trained)),
        )
    conn.commit()


def get_marks(conn, user_id: int, d_from: str | None = None) -> dict[str, bool]:
    """``{date: trained}`` overrides, optionally from ``d_from`` on."""
    try:
        with conn.cursor() as cur:
            if d_from:
                cur.execute("SELECT date, trained FROM training_marks WHERE user_id = %s AND date >= %s",
                            (user_id, d_from))
            else:
                cur.execute("SELECT date, trained FROM training_marks WHERE user_id = %s", (user_id,))
            rows = cur.fetchall()
        return {str(r[0]): bool(r[1]) for r in rows or []}
    except Exception as exc:
        error("training_marks_read_failed", exc=exc, user_id=user_id)
        _rollback(conn)
        return {}


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


# ---------- rules ----------

def is_training_day(days: set[int], day, mark: bool | None = None) -> bool:
    if mark is not None:
        return mark
    return _weekday(day) in days


def bonus(profile: dict | None) -> dict:
    """Extra kcal / carbs / protein for one training day (current weight)."""
    w = config_mod._clamp_weight((profile or {}).get("weight_kg"))
    kcal = int(round(w * TRAINING_KCAL_PER_KG / 10.0) * 10)
    carbs = round(kcal * TRAINING_CARB_SHARE / 4)
    protein = round(kcal * (1 - TRAINING_CARB_SHARE) / 4)
    return {"kcal": kcal, "carbs": carbs, "protein": protein}


def base_macros(profile: dict | None, daily_cal_target: int | None = None) -> dict:
    p = profile or {}
    if not p.get("_protected") and isinstance(p.get("manual_macros"), dict):
        return dict(p["manual_macros"])
    if p.get("weight_kg") and p.get("goal"):
        return config_mod.macro_gram_targets_from_profile(
            p["weight_kg"], p["goal"], p.get("target_weight_kg"), p.get("age"))
    return config_mod.macro_gram_targets(daily_cal_target)


def manual_macros(profile: dict | None) -> dict | None:
    """The user's own daily protein, fat and carbs, when they set them."""
    p = profile or {}
    own = p.get("manual_macros")
    return own if isinstance(own, dict) and not p.get("_protected") else None


def norm(profile: dict | None) -> int | None:
    """The calorie norm of a rest day: the energy of the user's own macros
    when they set them, else the stored target."""
    own = manual_macros(profile)
    if own:
        from lib.manual_nutrition import energy
        return energy(own)
    return (profile or {}).get("daily_calorie_target")


def day_targets(profile: dict | None, daily_cal_target: int | None, training: bool) -> dict:
    """``{calories, protein, carbs, fat, training, bonus_kcal}`` for one day."""
    if (profile or {}).get("_protected"):
        return {"calories": profile.get("daily_calorie_target"), "protein": None, "carbs": None,
                "fat": None, "training": bool(training), "bonus_kcal": 0}
    manual = (profile or {}).get("manual_macros")
    if isinstance(manual, dict):
        from lib.manual_nutrition import energy
        return {"calories": energy(manual), **manual, "training": bool(training), "bonus_kcal": 0}
    kcal = int(daily_cal_target or 0)
    macros = dict(base_macros(profile, daily_cal_target))
    extra = 0
    if training and kcal:
        b = bonus(profile)
        extra = b["kcal"]
        kcal += extra
        macros["carbs"] = macros.get("carbs", 0) + b["carbs"]
        macros["protein"] = macros.get("protein", 0) + b["protein"]
    return {"calories": kcal, **macros, "training": bool(training), "bonus_kcal": extra}


def for_day(conn, user_id: int, profile: dict | None, day: str,
            daily_cal_target: int | None = None) -> dict:
    """Targets for ``day`` (local ``YYYY-MM-DD``) with the training bonus
    when it applies. Never raises: on a DB error the day counts as rest."""
    target = daily_cal_target if daily_cal_target is not None else (profile or {}).get("daily_calorie_target")
    training = False
    if conn is not None and user_id:
        training = is_training_day(get_days(conn, user_id), day, get_mark(conn, user_id, day))
    return day_targets(profile, target, training)


def for_today(conn, user_id: int, profile: dict | None) -> dict:
    from lib.datehelpers import today_str_user
    return for_day(conn, user_id, profile, today_str_user(profile or {}))


def today_calories(conn, user_id: int, profile: dict | None, default: int = 2000) -> int:
    """Today's calorie norm with the training bonus; ``default`` when the
    user has no norm at all."""
    try:
        kcal = for_today(conn, user_id, profile)["calories"]
    except Exception as exc:
        error("training_today_target_failed", exc=exc, user_id=user_id)
        kcal = int((profile or {}).get("daily_calorie_target") or 0)
    return kcal or default


def profile_for_day(conn, user_id: int, profile: dict | None, day: str | None = None) -> dict:
    """A copy of ``profile`` whose ``daily_calorie_target`` is that day's
    norm. For read-only consumers (assistant context, day score) — never
    write it back."""
    p = dict(profile or {})
    try:
        tg = for_day(conn, user_id, p, day) if day else for_today(conn, user_id, p)
    except Exception as exc:
        error("training_profile_for_day_failed", exc=exc, user_id=user_id)
        return p
    out = profile_with(p, tg["training"])
    if out.get("training_day"):
        from lib.datehelpers import today_str_user
        # A workout from Apple Health is not mentioned in AI prompts.
        if mark_source(conn, user_id, day or today_str_user(p)) == "health":
            out["_training_from_health"] = True
    return out


def profile_with(profile: dict | None, training: bool) -> dict:
    """``profile`` copy with the training bonus applied to the norm."""
    p = dict(profile or {})
    if manual_macros(p):
        p["daily_calorie_target"] = norm(p)
    elif training and p.get("daily_calorie_target"):
        p["daily_calorie_target"] = int(p["daily_calorie_target"]) + bonus(p)["kcal"]
        p["training_day"] = True
    return p


def macros_for(profile: dict | None) -> dict:
    """``{calories, protein, carbs, fat, training, bonus_kcal}`` exactly as the
    dashboard shows them, for a profile from ``profile_for_day`` (or a plain
    profile = a rest day). Every AI prompt takes its targets from here, so the
    assistant and the app never disagree (audit 2026-12-19)."""
    p = profile or {}
    kcal = int(p.get("daily_calorie_target") or 0) or 2000
    training = bool(p.get("training_day"))
    base = kcal - bonus(p)["kcal"] if training else kcal
    return day_targets(p, base, training)


def profiles_by_day(conn, user_id: int, profile: dict | None, days) -> dict[str, dict]:
    """``{day: profile for that day}`` for many days with two queries."""
    days = [str(d) for d in days]
    if not days or conn is None or not user_id:
        return {d: dict(profile or {}) for d in days}
    usual = get_days(conn, user_id)
    marks = get_marks(conn, user_id, min(days))
    return {d: profile_with(profile, is_training_day(usual, d, marks.get(d))) for d in days}


def recompute_norm(conn, user_id: int, profile: dict | None) -> int | None:
    """Recalculate the norm after an input changed (age, target weight).

    ``recommended_calorie_target`` always follows the formula; the daily
    target follows it too unless the user set their own number (then it
    differs from the old recommendation and is left alone). Returns the new
    recommendation, or None when there is no weight to compute from."""
    from lib.database import update_profile
    p = profile or {}
    if p.get("_protected"):
        return p.get("recommended_calorie_target")
    if not p.get("weight_kg"):
        return None
    rec = config_mod.calorie_target_from_profile(
        float(p["weight_kg"]), p.get("goal") or "maintain", p.get("target_weight_kg"), p.get("age"))
    old_rec, daily = p.get("recommended_calorie_target"), p.get("daily_calorie_target")
    fields = {"recommended_calorie_target": rec}
    if not daily or daily == old_rec:
        fields["daily_calorie_target"] = rec
    update_profile(conn, user_id, **fields)
    return rec
