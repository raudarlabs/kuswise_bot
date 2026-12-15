"""/ask: AI chat with the day's context (text and photo).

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
    MAX_PHOTO_BYTES,
    _enforce_quota,
    _t,
)



# ---------- /ask chat mode ----------

def handle_ask(conn, user_id: int, chat_id: int, question: str, profile: dict) -> None:
    if not _enforce_quota(conn, chat_id, user_id, "ask"):
        return
    send_message(chat_id, _t("ask.thinking", profile))
    try:
        today_log = get_today_log(conn, user_id)
        today_meals = get_meals_for_day(conn, user_id, today_log["date"])
        history = get_chat_history(conn, user_id, limit=10, minutes=60)
        answer = ask_chat(question, history, today_log, today_meals, profile, language=language_for_locale(i18n_mod.locale_of(profile)))
    except Exception as e:
        print("ask_chat error:", traceback.format_exc(), flush=True)
        send_message(chat_id, _t("ask.error", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    append_chat_message(conn, user_id, "user", question)
    append_chat_message(conn, user_id, "assistant", answer)
    # Mark the thread active so the next plain-text / voice message continues
    # the conversation instead of falling through to meal logging. Cleared by
    # /cancel, /ask_new, or any slash command other than /ask.
    set_awaiting_input(conn, user_id, "ask_thread")
    # Thread indicator: gate at n>=4 (= 2 user-turns + 2 assistant-turns) so the
    # very first reply doesn't get cluttered.
    n = count_chat_messages(conn, user_id, minutes=60)
    footer = ("\n\n" + _t("ask.thread_footer", profile, n=n)) if n >= 4 else ""
    # FIX_PLAN 1.5: model text is plain text; escape it for parse_mode=HTML.
    send_message(chat_id, _html.escape(answer or "", quote=False) + footer,
                 reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))


def handle_ask_photo(conn, message: dict, profile: dict) -> None:
    """Vision-aware /ask: photo replied to ask.prompt → vision Q&A.
    Caption (if any) is the question; missing caption uses the default
    `ask.photo_default_question` i18n key."""
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    if not _enforce_quota(conn, chat_id, user_id, "ask"):
        return
    photos = message.get("photo") or []
    largest = photos[-1] if photos else {}
    file_id = largest.get("file_id")
    if not file_id:
        return
    file_size = int(largest.get("file_size") or 0)
    if file_size > MAX_PHOTO_BYTES:
        send_message(chat_id, _t("errors.photo_too_large", profile))
        return
    caption = (message.get("caption") or "").strip() \
        or _t("ask.photo_default_question", profile)
    send_message(chat_id, _t("ask.thinking", profile))
    try:
        image_bytes = get_file_bytes(file_id)
    except Exception as e:
        error("ask_photo_getfile_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("ask.error", profile),
                     reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    try:
        today_log = get_today_log(conn, user_id)
        today_meals = get_meals_for_day(conn, user_id, today_log["date"])
        history = get_chat_history(conn, user_id, limit=10, minutes=60)
        answer = ask_chat_with_photo(
            image_bytes, caption, history, today_log, today_meals, profile,
            language=language_for_locale(i18n_mod.locale_of(profile)),
        )
    except Exception as e:
        error("ask_photo_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("ask.error", profile),
                     reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    append_chat_message(conn, user_id, "user", f"[photo] {caption}")
    append_chat_message(conn, user_id, "assistant", answer)
    set_awaiting_input(conn, user_id, "ask_thread")
    n = count_chat_messages(conn, user_id, minutes=60)
    footer = ("\n\n" + _t("ask.thread_footer", profile, n=n)) if n >= 4 else ""
    # FIX_PLAN 1.5: model text is plain text; escape it for parse_mode=HTML.
    send_message(chat_id, _html.escape(answer or "", quote=False) + footer,
                 reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
