"""The bot's /today: today's meals (edit / delete buttons) and the day's
card, with water right under the calories and one "+250 ml" button that
updates this same message (``water:today:250``, lib/handlers/body.py)."""
from __future__ import annotations

from lib import diary as diary_mod
from lib import i18n as i18n_mod
from lib.database import get_meals_for_day, get_streak, get_today_log, get_water_target, get_water_today
from lib.formatters import (
    format_day_plain,
    format_meals_list,
    format_today_progress,
    water_line,
)
from lib.log import error
from lib.telegram_helpers import meals_list_keyboard

WATER_STEP_ML = 250
WATER_CALLBACK = f"water:today:{WATER_STEP_ML}"


def _water(conn, user_id: int) -> tuple[int, int] | None:
    try:
        return get_water_today(conn, user_id), get_water_target(conn, user_id)
    except Exception as exc:
        error("today_water_failed", exc=exc, user_id=user_id)
        conn.rollback()
        return None


def today_view(conn, user_id: int, profile: dict | None, first_name: str | None) -> tuple[str, dict]:
    """(text, inline keyboard) of the /today message."""
    locale = i18n_mod.locale_of(profile)
    cal_target = (profile or {}).get("daily_calorie_target") or 2000
    log = get_today_log(conn, user_id)
    meals = get_meals_for_day(conn, user_id, log["date"])
    water = _water(conn, user_id)
    rows: list[list[dict]] = list(meals_list_keyboard(meals, locale=locale).get("inline_keyboard") or []) \
        if meals else []
    bottom = [{"text": i18n_mod.t("today.water_btn", locale=locale, ml=WATER_STEP_ML),
               "callback_data": WATER_CALLBACK}]

    if diary_mod.enabled(user_id) and not diary_mod.shows_calorie_target(diary_mod.get_prefs(conn, user_id), profile):
        # diary_v2, purpose not about weight: the day without a calorie
        # target (calories are the engine, not the headline).
        body = format_day_plain(log, locale=locale)
        if water:
            body += "\n" + water_line(water[0], water[1], locale)
        if meals:
            body = format_meals_list(meals, locale=locale) + "\n\n" + body
        return body, {"inline_keyboard": rows + [bottom]}

    streak_row = None
    try:
        streak_row = get_streak(conn, user_id)
    except Exception as exc:  # don't block the view on streak issues
        error("streak_fetch_failed", exc=exc, user_id=user_id)

    # Training day: a higher norm and a one-tap switch for this date.
    day_targets = None
    try:
        from lib import targets as _targets
        from lib.handlers import training as _training
        day_targets = _targets.for_day(conn, user_id, profile, log["date"], cal_target)
        training_row = _training.today_row(conn, user_id, profile, log["date"], locale)
        if training_row:
            bottom = bottom + list(training_row)
    except Exception as exc:
        error("today_training_failed", exc=exc, user_id=user_id)
    card = format_today_progress(log, cal_target, first_name, profile=profile, streak=streak_row,
                                 day_targets=day_targets, water=water)
    text = (format_meals_list(meals, locale=locale) + "\n\n" + card) if meals else card
    return text, {"inline_keyboard": rows + [bottom]}
