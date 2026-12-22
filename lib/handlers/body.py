"""Weight and water logging.

Moved verbatim from api/webhook.py (2.0 foundation, see WORKSTREAMS.md).
"""
# ruff: noqa: F401
import hmac
import html as _html
import json
import os
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from lib.config import (
    WEBHOOK_SECRET,
    ALLOWED_USER_IDS,
    ADMIN_NOTIFY_CHAT_ID,
    macro_gram_targets,
    language_for_locale,
    recalc_prompt,
)
from lib import config as config_mod
from lib.database import (
    consume_quota,
    get_conn,
    init_db,
    upsert_user,
    save_pending_photo,
    save_pending_text,
    pop_pending_entry,
    cleanup_stale_pending,
    cleanup_stale_analyses,
    save_pending_analysis,
    get_pending_analysis,
    pop_pending_analysis,
    set_awaiting_manual,
    save_meal,
    upsert_daily_log_from_meal,
    get_today_log,
    get_history,
    get_meals_for_day,
    delete_meal,
    recalc_daily_log,
    get_chat_history,
    append_chat_message,
    cleanup_stale_chat,
    get_log_for_date,
    get_profile,
    ensure_profile_row,
    update_profile,
    profile_is_complete,
    reset_onboarding,
    toggle_favorite,
    set_favorite,
    get_meal_by_id,
    get_recent_meals,
    get_favorites,
    clone_meal_for_today,
    add_water,
    remove_last_water_today,
    get_water_today,
    get_water_target,
    set_water_target,
    upsert_water_target_from_profile,
    insert_weight,
    set_awaiting_input,
    set_nudge_optout,
    count_chat_messages,
    clear_chat_history,
    save_recipe,
    list_recipes,
    get_recipe,
    delete_recipe,
)
from lib.telegram_helpers import (
    send_message,
    send_photo,
    answer_callback_query,
    get_file_bytes,
    edit_message_text,
    edit_message_reply_markup,
    send_chat_action,
    meal_type_keyboard,
    moderation_keyboard,
    alternates_keyboard,
    scanner_inline_keyboard,
    menu_log_keyboard,
    plan_pantry_keyboard,
    plan_day_keyboard,
    suggest_followup_keyboard,
    meals_list_keyboard,
    main_menu_keyboard,
    dashboard_inline_keyboard,
    set_chat_menu_button,
    set_my_commands,
    sex_keyboard,
    gym_keyboard,
    goal_keyboard,
    confirm_calories_keyboard,
    profile_edit_keyboard,
    profile_goal_keyboard,
    goals_edit_keyboard,
    cancel_only_keyboard,
    recent_meals_keyboard,
    meal_logged_actions_keyboard,
    undo_relog_keyboard,
    water_keyboard,
    water_goal_keyboard,
    tz_keyboard,
    health_menu_keyboard,
    language_keyboard,
    lang_confirm_keyboard,
    nudge_optout_keyboard,
    ai_menu_keyboard,
)
from lib.openai_vision import (
    analyze_photo,
    analyze_text,
    normalize_candidates,
    is_ambiguous,
    candidate_to_analysis,
    analyze_menu,
    extract_pantry_from_photo,
)
from lib.openai_voice import transcribe_voice
from lib.openai_nutrition import suggest_meal
from lib.openai_chat import ask_chat, ask_chat_with_photo
from lib.log import setup_sentry, http_handler, error
from lib.formatters import (
    welcome_message,
    help_message,
    format_today_progress,
    format_streak_summary,
    format_yesterday,
    format_history,
    format_day_detail,
    format_meal_logged,
    format_meal_preview,
    format_new_user_notification,
    format_alternates_intro,
    format_aliases,
    # BARCODE_*, MENU_* migrated to lib/i18n keys (F-2b Phase 3).
    # Use _t("barcode.foo", profile) / _t("menu.foo", profile) at call sites.
    format_menu_dishes_intro,
    format_menu_dish_row,
    # PLAN_* migrated to lib/i18n keys (F-2b Phase 3 + Chunk 4 — plan.*)
    format_meal_plan_day,
    # FRIDGE_*, SUGGEST_VARIATION_HINT migrated to lib/i18n (F-2b Phase 3 — fridge.*)
    format_meals_list,
    format_profile,
    format_recommendation,
    # Bulk error/prompt/weight constants migrated to lib/i18n (F-2b Chunk 3).
    # Use _t("section.key", profile) at call sites.
    btn_label,
    menu_button_labels,
    button_text_to_command,
    format_water,
    format_meal_list_entry,
    # FAV_*, RECENT_EMPTY_LIST, RELOG_*, UNDO_*, WATER_* migrated to
    # lib/i18n keys (F-2b Chunk 4b) — favorite.* / relog.* / undo.* / water.*
    # TARGET_WEIGHT_* migrated to lib/i18n keys (F-2b Phase 3 — target_weight.*)
    # WEEKLY_DELTA_* + GOALS_* migrated to lib/i18n (F-2b Phase 3 — goals.*)
    format_goals,
    format_projection_line,
    # ONBOARDING_TZ_* + TIMEZONE_* migrated to lib/i18n (F-2b Phase 2/3 — timezone.*)
)
from lib.datehelpers import is_valid_tz, now_user, today_str_user
from lib.database import (
    get_health_profile,
    set_health_allergens,
    set_health_conditions,
    clear_health_profile,
    get_streak,
    update_streak_for_meal,
    get_weight_history,
    save_menu_ocr_result,
    get_menu_ocr_result,
    save_meal_plan,
    get_meal_plan,
    get_meals_in_range,
)
from lib import goals as goals_mod
from lib import personalization as personalization_mod
from lib import off as off_mod
from lib import mealplan as mealplan_mod
from lib import recap as recap_mod
from lib.health import (
    ALLERGENS as HEALTH_ALLERGENS,
    CONDITIONS as HEALTH_CONDITIONS,
    addendum_for_profile,
    is_clear_keyword,
    parse_csv as parse_health_csv,
    render_labels as render_health_labels,
)
from lib import i18n as i18n_mod
from lib.bot_commands import build_commands
from lib.handlers.common import (  # noqa: F401
    _parse_float,
    _t,
)



# ---------- Water callbacks ----------

def handle_water_quickadd(conn, chat_id: int, user_id: int, amount_ml: int) -> None:
    profile = get_profile(conn, user_id) or {}
    total = add_water(conn, user_id, amount_ml)
    target = get_water_target(conn, user_id)
    send_message(chat_id, format_water(total, target, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))


def handle_water_callback(conn, cb: dict) -> None:
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    message_id = message.get("message_id")
    profile = get_profile(conn, user_id) or {}

    parts = data.split(":")
    # Forms: water:add:<ml>, water:undo, water:goal, water:goal:set:<ml>, water:back
    sub = parts[1] if len(parts) > 1 else ""

    if sub == "today" and len(parts) == 3:
        # "+250 ml" under /today: add, then redraw the same /today message.
        from lib.handlers.today import WATER_CALLBACK, today_view
        if data != WATER_CALLBACK:
            answer_callback_query(cb_id, _t("toast.invalid_short", profile))
            return
        ml = int(parts[2])
        add_water(conn, user_id, ml)
        answer_callback_query(cb_id, _t("toast.water_added_ml", profile, ml=ml))
        text, markup = today_view(conn, user_id, profile, (cb.get("from") or {}).get("first_name"))
        if message_id:
            edit_message_text(chat_id, message_id, text, reply_markup=markup)
        else:
            send_message(chat_id, text, reply_markup=markup)
        return

    if sub == "add" and len(parts) == 3:
        try:
            ml = int(parts[2])
        except ValueError:
            answer_callback_query(cb_id, _t("toast.error", profile))
            return
        if ml not in (200, 250, 300, 500, 750):
            answer_callback_query(cb_id, _t("toast.invalid_short", profile))
            return
        total = add_water(conn, user_id, ml)
        target = get_water_target(conn, user_id)
        answer_callback_query(cb_id, _t("toast.water_added_ml", profile, ml=ml))
        if message_id:
            edit_message_text(chat_id, message_id, format_water(total, target, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))
        else:
            send_message(chat_id, format_water(total, target, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if sub == "undo":
        new_total = remove_last_water_today(conn, user_id)
        if new_total is None:
            answer_callback_query(cb_id, _t("water.undo_empty", profile))
            return
        target = get_water_target(conn, user_id)
        answer_callback_query(cb_id, _t("toast.reverted", profile))
        if message_id:
            edit_message_text(chat_id, message_id, format_water(new_total, target, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if sub == "goal" and len(parts) == 2:
        answer_callback_query(cb_id)
        if message_id:
            edit_message_text(chat_id, message_id, _t("water.goal_prompt", profile), reply_markup=water_goal_keyboard(locale=i18n_mod.locale_of(profile)))
        else:
            send_message(chat_id, _t("water.goal_prompt", profile), reply_markup=water_goal_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if sub == "goal" and len(parts) == 4 and parts[2] == "set":
        try:
            ml = int(parts[3])
        except ValueError:
            answer_callback_query(cb_id, _t("toast.error", profile))
            return
        set_water_target(conn, user_id, ml, overridden=True)
        answer_callback_query(cb_id, _t("water.goal_saved", profile, target=ml))
        total = get_water_today(conn, user_id)
        if message_id:
            edit_message_text(chat_id, message_id, format_water(total, ml, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if sub == "back":
        answer_callback_query(cb_id)
        total = get_water_today(conn, user_id)
        target = get_water_target(conn, user_id)
        if message_id:
            edit_message_text(chat_id, message_id, format_water(total, target, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


def _apply_new_weight(conn, user_id: int, new_weight: float, goal: str, source: str,
                      target_weight_kg: float | None = None, age=None, profile=None) -> dict:
    """Persist a weight change: history + profile + calorie + water recompute."""
    insert_weight(conn, user_id, new_weight, source=source)
    from lib import energy
    p = energy.apply({**(profile or {}), "weight_kg": new_weight, "goal": goal, "age": age})
    new_cal = energy.reference(p) if energy.ready(p) else None
    update_profile(conn, user_id, weight_kg=float(new_weight))
    # Auto-recompute water target (30 ml/kg) unless user has manually overridden.
    try:
        upsert_water_target_from_profile(conn, user_id, float(new_weight))
    except Exception as e:
        print("water recompute after weight change failed:", e, flush=True)
    return {
        "calories": new_cal,
        "macros": energy.macros(p, new_cal),
    }


def _weight_change_reply(
    new_weight: float,
    old_weight: float | None,
    new_cal: int | None,
    macros: dict,
    goal: str | None = None,
    target_weight: float | None = None,
    locale: str = "en",
) -> str:
    lines = []
    if old_weight:
        delta_kg = float(new_weight) - float(old_weight)
        delta_g = round(delta_kg * 1000)
        if delta_g == 0:
            delta_txt = i18n_mod.t("weight.recap_no_change", locale=locale)
        else:
            delta_txt = i18n_mod.t(
                "weight.recap_delta_g", locale=locale,
                sign="+" if delta_g > 0 else "",
                delta_g=delta_g,
            )
        lines.append(i18n_mod.t("weight.recap_logged", locale=locale, weight=new_weight, delta_txt=delta_txt))
    else:
        lines.append(i18n_mod.t("weight.recap_logged_simple", locale=locale, weight=new_weight))

    if target_weight and goal in ("lose", "gain"):
        delta = float(new_weight) - float(target_weight)  # + = need to lose, − = need to gain
        if goal == "lose":
            togo = max(0.0, delta)
            reached = togo <= 0.05
            tail = i18n_mod.t("weight.recap_target_done", locale=locale) if reached \
                else i18n_mod.t("weight.recap_target_lose", locale=locale, togo=f"{togo:.1f}")
        else:
            togo = max(0.0, -delta)
            reached = togo <= 0.05
            tail = i18n_mod.t("weight.recap_target_done", locale=locale) if reached \
                else i18n_mod.t("weight.recap_target_gain", locale=locale, togo=f"{togo:.1f}")
        lines.append(i18n_mod.t("weight.recap_target_line", locale=locale, target=target_weight, tail=tail))

    if not new_cal:
        lines.append(i18n_mod.t("energy.missing", locale=locale))
        return "\n".join(lines)
    lines.append(i18n_mod.t("weight.recap_new_target", locale=locale, cal=new_cal))
    lines.append(i18n_mod.t("weight.recap_macros", locale=locale, p=macros["protein"], c=macros["carbs"], f=macros["fat"]))
    return "\n".join(lines)


def handle_weight_input(
    conn,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    text: str,
    profile: dict,
) -> None:
    """Process a weight reply from either the Monday check-in or /profile edit."""
    cleaned = text.strip()
    if cleaned.lower() in ("/skip", "skip"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("weight.checkin_skipped", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    new_weight = _parse_float(cleaned)
    if new_weight is None:
        send_message(chat_id, _t("weight.not_a_number", profile))
        return
    if not (30 <= new_weight <= 300):
        send_message(chat_id, _t("weight.invalid", profile))
        return

    old_weight = profile.get("weight_kg")
    goal = profile.get("goal") or "maintain"
    target_weight = profile.get("target_weight_kg")
    source = "checkin"  # cron + /profile edit both call us; treat as checkin by default

    result = _apply_new_weight(conn, user_id, float(new_weight), goal, source,
                               (profile or {}).get("target_weight_kg"), (profile or {}).get("age"), profile=profile)
    set_awaiting_input(conn, user_id, None)

    body = _weight_change_reply(
        float(new_weight), old_weight,
        result["calories"], result["macros"],
        goal=goal, target_weight=target_weight,
        locale=i18n_mod.locale_of(profile),
    )

    # F-5: append a one-line projection / on-track-ness summary when meaningful.
    try:
        # `profile` is stale (still has old weight); patch the new weight in
        # so projection_for_profile uses the freshly-saved value.
        live_profile = {**profile, "weight_kg": float(new_weight)}
        projection = goals_mod.projection_for_profile(live_profile)
        actual = None
        status = None
        try:
            history = get_weight_history(conn, user_id, limit=20)
            actual = goals_mod.actual_weekly_delta(history, window_weeks=4)
            if actual is not None:
                status = goals_mod.classify_actual_vs_target(
                    actual, projection.weekly_delta_kg
                )
        except Exception as _hx:
            error("goals_history_failed", exc=_hx, user_id=user_id)
        line = format_projection_line(projection, status=status, locale=i18n_mod.locale_of(profile))
        if line:
            body = body + "\n" + line
    except Exception as _px:
        error("goals_projection_failed", exc=_px, user_id=user_id)

    send_message(
        chat_id,
        body,
        reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
    )
