"""Profile settings: timezone, language, health profile, nudges, goals.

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
    calorie_target_from_profile,
    macro_gram_targets_from_profile,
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
    _VALID_GOALS,
    _goal_label,
    _parse_float,
    _parse_int,
    _t,
)



def handle_timezone_callback(conn, cb: dict, profile: dict) -> None:
    """Handle /timezone keyboard taps (callbacks prefixed `tz:set:`)."""
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    if not chat_id:
        answer_callback_query(cb_id)
        return
    if not data.startswith("tz:set:"):
        answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return
    tz_value = data.split(":", 2)[2]
    if tz_value == "custom":
        set_awaiting_input(conn, user_id, "timezone")
        answer_callback_query(cb_id, _t("toast.waiting_zone", profile))
        send_message(chat_id, _t("timezone.custom_prompt", profile))
        return
    if not is_valid_tz(tz_value):
        answer_callback_query(cb_id, _t("toast.unknown_zone", profile))
        return
    update_profile(conn, user_id, tz=tz_value)
    set_awaiting_input(conn, user_id, None)
    answer_callback_query(cb_id, _t("toast.saved_check", profile))
    send_message(
        chat_id,
        _t("timezone.saved", profile, tz=tz_value),
        reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
    )


def handle_timezone_input(conn, chat_id: int, user_id: int, text: str) -> None:
    """Free-text IANA timezone input from /timezone → Other zone."""
    profile = get_profile(conn, user_id)
    cleaned = text.strip()
    if cleaned.lower() in ("/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(
            chat_id,
            _t("timezone.cancelled", profile),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return
    if not is_valid_tz(cleaned):
        send_message(chat_id, _t("onboarding.tz_invalid", profile))
        return
    update_profile(conn, user_id, tz=cleaned)
    set_awaiting_input(conn, user_id, None)
    send_message(
        chat_id,
        _t("timezone.saved", profile, tz=cleaned),
        reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
    )


# ---------- Health profile (F-1) ----------

def _send_health_menu(conn, chat_id: int, user_id: int) -> None:
    profile = get_profile(conn, user_id)
    h = get_health_profile(conn, user_id) or {"allergens": [], "conditions": []}
    locale_for_health = i18n_mod.locale_of(profile)
    send_message(
        chat_id,
        _t(
            "health.header", profile,
            allergens=render_health_labels(h["allergens"], "allergens", locale=locale_for_health),
            conditions=render_health_labels(h["conditions"], "conditions", locale=locale_for_health),
        ),
        reply_markup=health_menu_keyboard(locale=locale_for_health),
    )


def handle_health_callback(conn, cb: dict, profile: dict) -> None:
    """Handle /health menu taps (callbacks prefixed `h:`)."""
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    if not chat_id:
        answer_callback_query(cb_id)
        return
    if data == "h:set:allergens":
        set_awaiting_input(conn, user_id, "health_allergens")
        answer_callback_query(cb_id, _t("toast.waiting_list", profile))
        send_message(chat_id, _t("health.allergens_prompt", profile))
        return
    if data == "h:set:conditions":
        set_awaiting_input(conn, user_id, "health_conditions")
        answer_callback_query(cb_id, _t("toast.waiting_list", profile))
        send_message(chat_id, _t("health.conditions_prompt", profile))
        return
    if data == "h:clear":
        clear_health_profile(conn, user_id)
        set_awaiting_input(conn, user_id, None)
        answer_callback_query(cb_id, _t("toast.cleared", profile))
        send_message(chat_id, _t("health.cleared", profile))
        _send_health_menu(conn, chat_id, user_id)
        return
    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


def handle_language_callback(conn, cb: dict, profile: dict) -> None:
    """Handle /language keyboard taps (callbacks prefixed `lang:set:`)."""
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    if not chat_id:
        answer_callback_query(cb_id)
        return
    if not data.startswith("lang:set:"):
        answer_callback_query(cb_id, "?")
        return
    lang = data.split(":", 2)[2]
    if lang not in i18n_mod.supported_langs():
        answer_callback_query(cb_id, "?")
        return
    update_profile(conn, user_id, lang=lang)
    answer_callback_query(cb_id, "✅")
    label = i18n_mod.t(f"lang_label_{lang}", locale=lang)
    # Attach the new locale's reply keyboard to the confirmation message so
    # the bottom-bar labels (Ask AI / Favorites / +250ml / etc.) flip
    # immediately instead of waiting for the user's next interaction.
    send_message(
        chat_id,
        i18n_mod.t("language_saved", locale=lang, lang=label),
        reply_markup=main_menu_keyboard(locale=lang),
    )
    # Pin a chat-scoped `/` command menu in the user's chosen language.
    # Telegram's setMyCommands lookup picks the chat-scope registration
    # over any language_code match, so this overrides whatever the
    # client's UI language would otherwise serve.
    try:
        set_my_commands(
            commands=build_commands(locale=lang, user_id=user_id),
            scope={"type": "chat", "chat_id": chat_id},
        )
    except Exception as e:
        print("set_my_commands (lang switch) error:", e, flush=True)
    # Re-register the persistent chat menu button so its Mini App URL
    # carries the new ?lang= query param. Telegram caches the registered
    # URL until we call setChatMenuButton again, so a stale UA URL would
    # otherwise keep opening the dashboard in the old locale.
    try:
        set_chat_menu_button(chat_id=chat_id, locale=lang)
    except Exception as e:
        print("set_chat_menu_button (lang switch) error:", e, flush=True)


def handle_nudge_callback(conn, cb: dict, profile: dict) -> None:
    """One-tap opt-out from the inactivity-nudge inline keyboard."""
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb.get("data", "")

    if data == "nudge:off":
        set_nudge_optout(conn, user_id, True)
        answer_callback_query(cb_id, _t("toast.nudge_off", profile))
        send_message(chat_id, _t("nudge.opted_out", profile))
        return

    answer_callback_query(cb_id)


def handle_health_input(conn, chat_id: int, user_id: int, text: str, kind: str) -> None:
    """Free-text input for /health → set allergens / conditions.

    ``kind`` is "health_allergens" or "health_conditions" — picked up from
    the user's ``awaiting_input_type``.
    """
    profile = get_profile(conn, user_id)
    cleaned = text.strip()
    if cleaned.lower() in ("/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(
            chat_id,
            _t("health.cancelled", profile),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    is_allergens = kind == "health_allergens"
    registry = HEALTH_ALLERGENS if is_allergens else HEALTH_CONDITIONS

    if is_clear_keyword(cleaned):
        if is_allergens:
            set_health_allergens(conn, user_id, [])
        else:
            set_health_conditions(conn, user_id, [])
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("health.cleared", profile))
        _send_health_menu(conn, chat_id, user_id)
        return

    canon, unknown = parse_health_csv(cleaned, registry)
    if not canon:
        send_message(chat_id, _t("health.invalid_all", profile))
        return

    if is_allergens:
        set_health_allergens(conn, user_id, canon)
    else:
        set_health_conditions(conn, user_id, canon)
    set_awaiting_input(conn, user_id, None)

    saved = render_health_labels(canon, "allergens" if is_allergens else "conditions", locale=i18n_mod.locale_of(profile))
    if unknown:
        send_message(
            chat_id,
            _t("health.saved_with_hints", profile, saved=saved, unknown=", ".join(unknown)),
        )
    else:
        send_message(chat_id, _t("health.saved", profile, saved=saved))
    _send_health_menu(conn, chat_id, user_id)


def handle_water_target_input(
    conn,
    chat_id: int,
    user_id: int,
    text: str,
) -> None:
    """Process a manual water-goal reply (ml) from the /profile → Water goal flow."""
    profile = get_profile(conn, user_id) or {}
    cleaned = text.strip().lower().replace("мл", "").replace("ml", "").strip()  # noqa: i18n
    if cleaned in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("common.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    ml = _parse_int(cleaned)
    if ml is None:
        send_message(chat_id, _t("profile.water_invalid_int", profile))
        return
    if not (1500 <= ml <= 4000):
        send_message(chat_id, _t("profile.water_range", profile))
        return

    set_water_target(conn, user_id, ml, overridden=True)
    set_awaiting_input(conn, user_id, None)
    locale = i18n_mod.locale_of(profile)
    total = get_water_today(conn, user_id)
    send_message(
        chat_id,
        _t("water.goal_saved", profile, target=ml) + "\n\n" + format_water(total, ml, locale=locale),
        reply_markup=water_keyboard(locale=locale),
    )


def handle_target_weight_input(
    conn,
    chat_id: int,
    user_id: int,
    text: str,
    profile: dict,
) -> None:
    """Process a target-weight reply from the /profile → Target weight flow."""
    cleaned = text.strip().lower().replace("кг", "").replace("kg", "").strip()  # noqa: i18n
    if cleaned in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("common.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    tw = _parse_float(cleaned)
    if tw is None:
        send_message(chat_id, _t("weight.not_a_number", profile))
        return
    if not (30 <= tw <= 300):
        send_message(chat_id, _t("target_weight.invalid", profile))
        return
    current_w = profile.get("weight_kg")
    goal = profile.get("goal") or "maintain"
    if current_w is not None:
        if goal == "lose" and tw >= float(current_w):
            send_message(chat_id, _t("target_weight.lose_mismatch", profile, current=current_w))
            return
        if goal == "gain" and tw <= float(current_w):
            send_message(chat_id, _t("target_weight.gain_mismatch", profile, current=current_w))
            return

    update_profile(conn, user_id, target_weight_kg=float(tw))
    # A lower target changes the "lose" norm (it is based on the target
    # weight). Recompute unless the user set their own calorie number.
    if goal == "lose" and current_w is not None:
        old_rec = profile.get("recommended_calorie_target")
        rec = calorie_target_from_profile(float(current_w), goal, float(tw), profile.get("age"))
        fields = {"recommended_calorie_target": rec}
        if not profile.get("daily_calorie_target") or profile.get("daily_calorie_target") == old_rec:
            fields["daily_calorie_target"] = rec
        update_profile(conn, user_id, **fields)
    set_awaiting_input(conn, user_id, None)
    send_message(
        chat_id,
        _t("target_weight.saved", profile, target=tw),
        reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
    )


def handle_weekly_delta_input(
    conn,
    chat_id: int,
    user_id: int,
    text: str,
    profile: dict,
) -> None:
    """Process a weekly_delta_kg reply from the /goals (or /profile) edit flow.

    The user types an unsigned magnitude (e.g. "0.5"); we sign it based on the
    profile's goal direction so they don't have to think about minus signs.
    """
    cleaned = (
        text.strip().lower()
            .replace("кг", "")  # noqa: i18n
            .replace("kg", "")
            .replace(",", ".")
            .strip()
    )
    if cleaned in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("common.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    raw = _parse_float(cleaned)
    if raw is None:
        send_message(chat_id, _t("goals.weekly_invalid", profile))
        return

    magnitude = abs(raw)
    if not (0.1 <= magnitude <= 2.0):
        send_message(chat_id, _t("goals.weekly_invalid", profile))
        return

    goal = profile.get("goal") or "maintain"
    if goal == "maintain":
        send_message(chat_id, _t("goals.weekly_not_for_maintain", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        set_awaiting_input(conn, user_id, None)
        return

    # The prompt + WRONG_SIGN copy both ask the user to type a POSITIVE number;
    # we apply the sign automatically based on goal direction.
    #   - lose: + (as instructed) or − (already-signed) both accepted.
    #   - gain: − is wrong-direction (wants up, typed down) → reject.
    if raw < 0 and goal == "gain":
        send_message(chat_id, _t("goals.weekly_wrong_sign", profile))
        return

    signed = -magnitude if goal == "lose" else magnitude
    update_profile(conn, user_id, weekly_delta_kg=float(signed))
    set_awaiting_input(conn, user_id, None)
    send_message(
        chat_id,
        _t("goals.weekly_saved", profile, delta=signed),
        reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
    )


def handle_profile_edit_callback(conn, cb: dict, profile: dict) -> None:
    """Handle inline buttons from the /profile screen: weight / goal / water edit."""
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)

    # The four sections of /profile (prof:sec:*, prof:go:*, prof:restart).
    from lib.handlers import profile_menu
    if profile_menu.handle(conn, cb, profile):
        return

    # prof:weight → prompt for new weight, FSM picks it up via awaiting_input_type.
    if data == "prof:weight":
        answer_callback_query(cb_id, _t("toast.waiting_weight", profile))
        set_awaiting_input(conn, user_id, "weight")
        send_message(chat_id, _t("weight.input_prompt", profile))
        return

    # prof:goal → show the goal picker.
    if data == "prof:goal":
        answer_callback_query(cb_id)
        send_message(chat_id, _t("goal.update_prompt", profile), reply_markup=profile_goal_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # prof:goal:<lose|maintain|gain> → apply the goal change.
    if data.startswith("prof:goal:"):
        new_goal = data.split(":", 2)[2]
        if new_goal not in _VALID_GOALS:
            answer_callback_query(cb_id, _t("toast.invalid", profile))
            return
        weight = profile.get("weight_kg") or 70
        new_cal = calorie_target_from_profile(float(weight), new_goal, age=profile.get("age"))
        # Any goal change invalidates the motivation target — clear it.
        # For lose/gain we'll prompt for a fresh one right after.
        update_profile(
            conn, user_id,
            goal=new_goal,
            daily_calorie_target=new_cal,
            recommended_calorie_target=new_cal,
            target_weight_kg=None,
        )
        answer_callback_query(cb_id, _t("toast.goal_updated", profile))
        macros = macro_gram_targets_from_profile(float(weight), new_goal, age=profile.get("age"))
        locale = i18n_mod.locale_of(profile)
        goal_label = _goal_label(new_goal, locale=locale)
        send_message(
            chat_id,
            f"{_t('goal.updated', profile, goal=goal_label)}\n"
            + _t("profile.recompute_msg", profile, cal=new_cal, p=macros["protein"], c=macros["carbs"], f=macros["fat"]),
            reply_markup=main_menu_keyboard(locale=locale),
        )
        if new_goal in ("lose", "gain"):
            set_awaiting_input(conn, user_id, "target_weight")
            prompt = _t("target_weight.ask_lose" if new_goal == "lose" else "target_weight.ask_gain", profile)
            send_message(chat_id, prompt)
        else:
            send_message(chat_id, _t("target_weight.cleared", profile))
        return

    # prof:target_weight → prompt for the motivation target.
    if data == "prof:target_weight":
        goal = profile.get("goal") or "maintain"
        if goal == "maintain":
            answer_callback_query(cb_id, _t("toast.not_needed_for_goal", profile))
            send_message(chat_id, _t("target_weight.cleared", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return
        answer_callback_query(cb_id, _t("toast.waiting_target_number", profile))
        set_awaiting_input(conn, user_id, "target_weight")
        send_message(chat_id,
                     _t("target_weight.ask_lose" if goal == "lose" else "target_weight.ask_gain", profile))
        return

    # F-5: prof:weekly_delta → prompt for kg/week target.
    if data == "prof:weekly_delta":
        goal = profile.get("goal") or "maintain"
        if goal == "maintain":
            answer_callback_query(cb_id, _t("toast.not_needed_for_goal", profile))
            send_message(chat_id, _t("goals.weekly_not_for_maintain", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return
        answer_callback_query(cb_id, _t("toast.waiting_pace_number", profile))
        set_awaiting_input(conn, user_id, "weekly_delta")
        send_message(
            chat_id,
            _t("goals.weekly_ask_lose" if goal == "lose" else "goals.weekly_ask_gain", profile),
        )
        return

    # prof:water → show preset picker (reuses the existing water_goal_keyboard).
    if data == "prof:water":
        answer_callback_query(cb_id)
        send_message(chat_id, _t("water.goal_prompt", profile), reply_markup=water_goal_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # prof:water:custom → prompt for manual ml entry, FSM picks it up.
    if data == "prof:water:custom":
        answer_callback_query(cb_id, _t("toast.waiting_water_number", profile))
        set_awaiting_input(conn, user_id, "water_target")
        send_message(chat_id, _t("profile.water_prompt", profile))
        return

    # prof:lang → open the language picker (same flow as the /language
    # command). Surfaced on the /profile screen so users discover it
    # without having to type the typed command. The actual switch
    # happens via the existing `lang:set:*` callback handled by
    # `handle_language_callback`.
    if data == "prof:lang":
        answer_callback_query(cb_id)
        lang = i18n_mod.locale_of(profile)
        cur_label = i18n_mod.t(f"lang_label_{lang}", locale=lang)
        send_message(
            chat_id,
            i18n_mod.t("language_prompt", locale=lang, current=cur_label),
            reply_markup=language_keyboard(),
        )
        return

    # prof:timezone → open the timezone picker (same flow as the
    # /timezone command). Surfaced on /profile because onboarding no
    # longer asks for timezone (defaults to Europe/Kyiv). The actual
    # switch happens via the existing `tz:set:*` callback handled by
    # `handle_timezone_callback`.
    if data == "prof:timezone":
        answer_callback_query(cb_id)
        cur = (profile or {}).get("tz") or "Europe/Kyiv"
        send_message(
            chat_id,
            _t("timezone.prompt", profile, current=cur),
            reply_markup=tz_keyboard(prefix="tz:set", locale=i18n_mod.locale_of(profile)),
        )
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))
