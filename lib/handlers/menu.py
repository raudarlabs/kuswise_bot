"""/menu: restaurant menu photo -> dish picks.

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
    _enforce_quota,
    _meal_type_by_local_hour,
    _send_analysis_preview,
    _t,
)

from lib.quotas import photo_too_large  # noqa: E402  stream C


def _dish_allergen_flags(dish: dict) -> list[dict]:
    """The menu dish's allergen flags (only the user's allergens are asked
    for, see lib.health.menu_allergen_rule). Before 2026-12-19 always []."""
    return [f for f in (dish.get("allergen_flags") or []) if isinstance(f, dict) and f.get("allergen")]


def handle_menu_photo(conn, message: dict, profile: dict) -> None:
    """F-9: user is in /menu mode and sent a photo — run menu OCR.

    For v1 we accept a single photo per /menu invocation. Multi-photo
    (multi-page menus) is deferred — most users will scan a single page
    and the prompt is already capped at 25 dishes.
    """
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]

    # Stream C (FIX_PLAN 2.4): size check before the quota tick and the
    # download; an unknown size counts as too large.
    photos = message.get("photo") or []
    if photos and photo_too_large(photos[-1], require_size=True):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("errors.photo_too_large", profile))
        return

    if not _enforce_quota(conn, chat_id, user_id, "menu_ocr"):
        # Clear the awaiting state so the user isn't trapped in menu mode.
        set_awaiting_input(conn, user_id, None)
        return

    photos = message.get("photo") or []
    if not photos:
        send_message(chat_id, _t("menu.ocr_failed", profile))
        return

    # Telegram sends multiple resolutions — pick the largest (last entry).
    largest = photos[-1]
    file_id = largest.get("file_id")
    if not file_id:
        send_message(chat_id, _t("menu.ocr_failed", profile))
        return

    send_message(chat_id, _t("menu.reading", profile))

    try:
        image_bytes = get_file_bytes(file_id)
    except Exception as e:
        error("menu_photo_download_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("menu.ocr_failed", profile))
        set_awaiting_input(conn, user_id, None)
        return

    try:
        from lib.health import prompt_allergens
        dishes, _raw = analyze_menu([image_bytes], language=language_for_locale(i18n_mod.locale_of(profile)),
                                    allergens=prompt_allergens(conn, user_id))
    except Exception as e:
        error("menu_analyze_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("menu.ocr_failed", profile))
        set_awaiting_input(conn, user_id, None)
        return

    set_awaiting_input(conn, user_id, None)

    if not dishes:
        send_message(chat_id, _t("menu.no_dishes", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    try:
        save_menu_ocr_result(conn, user_id, dishes)
    except Exception as e:
        error("menu_save_result_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("menu.ocr_failed", profile))
        return

    from lib import quota_ledger
    quota_ledger.settle(conn, "success")
    # Build the results message: header + one line per dish.
    locale = i18n_mod.locale_of(profile)
    lines = [format_menu_dishes_intro(len(dishes), locale)]
    for d in dishes[:15]:  # cap message length; keyboard buttons go up to 25
        lines.append(format_menu_dish_row(d, locale))
    send_message(
        chat_id,
        "\n".join(lines),
        reply_markup=menu_log_keyboard(dishes, locale=i18n_mod.locale_of(profile)),
    )


def handle_menu_callback(conn, cb: dict, profile: dict) -> None:
    """F-9: user tapped one of the menu OCR result buttons.

    ``menu:log:<idx>`` → start the standard meal-confirmation flow with the
    dish name pre-filled (no extra GPT call — we already have macros).
    ``menu:cancel`` → close the menu list.
    """
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb["data"]

    if data == "menu:cancel":
        answer_callback_query(cb_id, _t("toast.closed", profile))
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if not data.startswith("menu:log:"):
        answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return

    try:
        idx = int(data.split(":", 2)[2])
    except (ValueError, IndexError):
        answer_callback_query(cb_id, _t("toast.out_of_range", profile))
        return

    dishes = get_menu_ocr_result(conn, user_id) or []
    if not dishes or idx < 0 or idx >= len(dishes):
        answer_callback_query(cb_id)
        send_message(chat_id, _t("errors.pending_expired", profile))
        return

    chosen = dishes[idx]
    answer_callback_query(cb_id, f"➕ {chosen.get('name', '')[:40]}")

    # Promote the menu dish into a standard analysis dict and route through
    # _send_analysis_preview so the user gets the normal accept/recalc
    # moderation card. We pass NO photo_file_id and a synthetic
    # text_description (so /recalc has something sensible to retry against).
    portion_note = chosen.get("portion_note", "")
    locale_for_menu = i18n_mod.locale_of(profile)
    analysis = {
        "dish_name":         chosen["name"],
        "description":       chosen["name"],
        "estimated_portion": portion_note or i18n_mod.t("menu.restaurant_portion", locale=locale_for_menu),
        "portion_reasoning": i18n_mod.t("menu.ocr_source", locale=locale_for_menu, pct=int(round(chosen.get('confidence', 0) * 100))),
        "ingredients":       [],
        "allergen_flags":    _dish_allergen_flags(chosen),
        "crohn_flags":       [],
        "nutrition": {
            "calories":  float(chosen.get("calories")  or 0),
            "protein_g": float(chosen.get("protein_g") or 0),
            "carbs_g":   float(chosen.get("carbs_g")   or 0),
            "fat_g":     float(chosen.get("fat_g")     or 0),
            "fiber_g":   0.0,
            "sugar_g":   0.0,
        },
        "glycemic_index":     {"level": "", "note": ""},
        "overall_assessment": "",
        "_source": {"kind": "menu_ocr"},
    }

    meal_type = _meal_type_by_local_hour(profile)
    _send_analysis_preview(
        conn, chat_id, user_id, meal_type, analysis,
        photo_file_id=None,
        text_description=chosen["name"],
        raw="",
    )
