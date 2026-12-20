"""Barcode logging: product lookup, manual entry, portion grams.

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
from lib import targets as targets_mod  # training-day norm
from lib.bot_commands import build_commands
from lib.handlers.common import (  # noqa: F401
    _enforce_quota,
    _meal_type_by_local_hour,
    _parse_float,
    _t,
)



# One packaged product at a time: 2 kg covers a 1.5 l bottle; 5 kg of chocolate
# was accepted before (up to ~47 000 kcal, audit 2026-12-19).
BARCODE_GRAMS_MAX = 2000


def _save_barcode_meal(
    conn,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    profile: dict,
    pending: dict,
    grams: float,
) -> None:
    """F-8: turn a pending barcode lookup + chosen grams into a logged meal.

    Reuses the standard save_meal → daily-log → streak → alias pipeline so
    the barcode entry behaves identically to a photo-analyzed meal.
    """
    pseudo = pending.get("analysis") or {}
    if pseudo.get("_pending_kind") != "barcode":
        send_message(chat_id, _t("barcode.pending_expired", profile))
        return

    product = {
        "ean":            pseudo.get("ean", ""),
        "name":           pseudo.get("name", ""),
        "brand":          pseudo.get("brand", ""),
        "per_100g":       pseudo.get("per_100g", {}) or {},
        "serving_size_g": pseudo.get("serving_size_g"),
    }
    analysis = off_mod.product_to_analysis(product, grams, locale=i18n_mod.locale_of(profile))

    # FIX_PLAN 1.10: claim the pending row BEFORE saving. pop is a single
    # DELETE … RETURNING, so of two fast taps on a portion chip only one
    # gets the row; the other stops here instead of saving a second meal.
    if pop_pending_analysis(conn, user_id) is None:
        return

    meal_id = save_meal(
        conn, user_id, pending["meal_type"], analysis,
        photo_file_id="", raw_response=pending.get("raw_response", ""),
    )
    upsert_daily_log_from_meal(conn, user_id, analysis)
    try:
        update_streak_for_meal(conn, user_id, today_str_user(profile))
    except Exception as _streak_exc:
        error("streak_update_failed", exc=_streak_exc, user_id=user_id)
    try:
        personalization_mod.upsert_alias_from_meal(conn, user_id, analysis)
    except Exception as _alias_exc:
        error("upsert_alias_failed", exc=_alias_exc, user_id=user_id)

    set_awaiting_input(conn, user_id, None)

    today_log = get_today_log(conn, user_id)
    cal_target = targets_mod.today_calories(conn, user_id, profile)
    # Pass health_profile so the minimal log message renders allergen /
    # Crohn warnings only for users who actually have those configured.
    health_profile = get_health_profile(conn, user_id)
    # 2026-05: matches the photo-Accept branch — single confirmation
    # message with the reply keyboard attached, no inline buttons,
    # no separate "What's next?" follow-up. Edit / Delete still
    # reachable via /today and /meals.
    send_message(
        chat_id,
        format_meal_logged(pending["meal_type"], analysis, today_log, cal_target, first_name, locale=i18n_mod.locale_of(profile), health_profile=health_profile),
        reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
    )


def handle_barcode_callback(conn, cb: dict, profile: dict) -> None:
    """F-8: portion-picker buttons under a barcode-found message.

    Callback shapes:
        barcode:g:<int>      — grams (one of the preset chips or serving size)
        barcode:g:custom     — prompt the user to type a number
        barcode:manual       — fallback for when the camera path doesn't work:
                               ask the user to type the EAN digits in chat
        barcode:cancel       — clear pending + go back to main menu
    """
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb["data"]

    if data == "barcode:cancel":
        answer_callback_query(cb_id, _t("toast.cancelled", profile))
        pop_pending_analysis(conn, user_id)
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # Manual EAN entry — fallback for devices where the Mini App camera
    # doesn't work (older iOS, denied camera permission, etc.).
    if data == "barcode:manual":
        answer_callback_query(cb_id, _t("toast.waiting_digits", profile))
        set_awaiting_input(conn, user_id, "barcode_manual")
        send_message(chat_id, _t("barcode.manual_prompt", profile))
        return

    # Scanner-menu merge: route the "📋 Scan restaurant menu" chooser entry
    # to the existing /menu flow (set state + ask for a photo). Identical
    # to the body of `/menu` in handle_command.
    if data == "barcode:menu_ocr":
        answer_callback_query(cb_id)
        set_awaiting_input(conn, user_id, "menu_photo")
        send_message(
            chat_id,
            _t("menu.prompt_intro", profile),
            reply_markup=cancel_only_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    if data == "barcode:g:custom":
        answer_callback_query(cb_id, _t("toast.waiting_grams", profile))
        set_awaiting_input(conn, user_id, "barcode_grams")
        send_message(chat_id, _t("barcode.grams_prompt", profile))
        return

    if data.startswith("barcode:g:"):
        try:
            grams = int(data.split(":", 2)[2])
        except (ValueError, IndexError):
            answer_callback_query(cb_id, _t("toast.invalid_amount", profile))
            return
        if not (1 <= grams <= BARCODE_GRAMS_MAX):
            answer_callback_query(cb_id, _t("toast.invalid_amount", profile))
            return
        pending = get_pending_analysis(conn, user_id)
        if not pending:
            answer_callback_query(cb_id)
            send_message(chat_id, _t("barcode.pending_expired", profile))
            return
        answer_callback_query(cb_id, _t("toast.grams_logging", profile, grams=grams))
        _save_barcode_meal(conn, chat_id, user_id, first_name, profile, pending, float(grams))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


def _portion_keyboard_for_product(product: dict, locale: str = "en") -> dict:
    """Inline keyboard mirroring api/barcode.py's portion picker.

    Kept here (not in lib/telegram_helpers.py) to avoid bloating that
    module — only handle_barcode_manual_input needs it.
    """
    serving = product.get("serving_size_g")
    rows = []
    if serving and 5 <= serving <= 5000:
        rows.append([{
            "text": i18n_mod.t("barcode.portion_label", locale=locale, grams=int(serving)),
            "callback_data": f"barcode:g:{int(serving)}",
        }])
    rows.append([
        {"text": i18n_mod.t("barcode.portion_50g",  locale=locale), "callback_data": "barcode:g:50"},
        {"text": i18n_mod.t("barcode.portion_100g", locale=locale), "callback_data": "barcode:g:100"},
        {"text": i18n_mod.t("barcode.portion_150g", locale=locale), "callback_data": "barcode:g:150"},
        {"text": i18n_mod.t("barcode.portion_200g", locale=locale), "callback_data": "barcode:g:200"},
    ])
    rows.append([{"text": i18n_mod.t("barcode.portion_custom", locale=locale), "callback_data": "barcode:g:custom"}])
    rows.append([{"text": i18n_mod.t("inline_button.cancel",   locale=locale), "callback_data": "barcode:cancel"}])
    return {"inline_keyboard": rows}


def handle_barcode_manual_input(
    conn,
    chat_id: int,
    user_id: int,
    text: str,
    profile: dict,
) -> None:
    """F-8 fallback: user typed an EAN directly instead of using the camera.

    Mirrors the lookup + portion-picker flow in api/barcode.py but skips
    the Mini App and the cookie-jar quota recheck (the same daily quota
    counter under "meal_analysis" already protects this path).
    """
    cleaned = text.strip().replace(" ", "").replace("-", "")
    if cleaned.lower() in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if not off_mod.looks_like_ean(cleaned):
        send_message(chat_id, _t("barcode.manual_invalid", profile))
        return

    if not _enforce_quota(conn, chat_id, user_id, "meal_analysis"):
        set_awaiting_input(conn, user_id, None)
        return

    set_awaiting_input(conn, user_id, None)

    try:
        product = off_mod.lookup_product(cleaned)
    except Exception as e:
        error("off_lookup_failed", exc=e, ean=cleaned, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if product is None:
        send_message(
            chat_id,
            _t("barcode.not_found", profile, ean=cleaned),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    # Stash a barcode-pending analysis so the existing barcode:g:* picker
    # callbacks pick it up (same shape as api/barcode.py's _save).
    meal_type = _meal_type_by_local_hour(profile)
    pseudo = {
        "_pending_kind":  "barcode",
        "ean":            product["ean"],
        "name":           product["name"],
        "brand":          product["brand"],
        "per_100g":       product["per_100g"],
        "serving_size_g": product["serving_size_g"],
    }
    try:
        save_pending_analysis(
            conn, user_id, meal_type, pseudo,
            photo_file_id=None, text_description=None,
            raw_response=json.dumps(product, ensure_ascii=False),
        )
        from lib import quota_ledger
        quota_ledger.settle(conn, "success")
    except Exception as e:
        error("barcode_save_pending_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile))
        return

    send_message(
        chat_id,
        # Stream C (FIX_PLAN 2.13): OFF names are HTML-escaped here.
        _t("barcode.found_header", profile, **off_mod.found_header_fields(product)),
        reply_markup=_portion_keyboard_for_product(product, locale=i18n_mod.locale_of(profile)),
    )


def handle_barcode_grams_input(
    conn,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    text: str,
    profile: dict,
) -> None:
    """F-8: custom-grams typed reply for a pending barcode lookup."""
    cleaned = text.strip().replace(",", ".").replace("г", "").replace("g", "").strip()  # noqa: i18n
    if cleaned.lower() in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        pop_pending_analysis(conn, user_id)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    grams = _parse_float(cleaned)
    if grams is None or not (1 <= grams <= BARCODE_GRAMS_MAX):
        send_message(chat_id, _t("barcode.grams_invalid", profile))
        return

    pending = get_pending_analysis(conn, user_id)
    if not pending:
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("barcode.pending_expired", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    _save_barcode_meal(conn, chat_id, user_id, first_name, profile, pending, float(grams))


# ---------- Stream K (N15, plan 3.7): barcode from a chat photo ----------

def _found_header_fields(product: dict) -> dict:
    """Fields for ``barcode.found_header`` with Open Food Facts text escaped
    for parse_mode=HTML. Uses stream C's ``off.found_header_fields`` once it
    is merged, the same escaping locally until then."""
    shared = getattr(off_mod, "found_header_fields", None)
    if callable(shared):
        return shared(product)
    per = product.get("per_100g") or {}
    return {
        "name": _html.escape(str(product.get("name") or ""), quote=False),
        "brand": _html.escape(str(product.get("brand") or ""), quote=False) or "—",
        "kcal": int(round(float(per.get("calories") or 0))),
        "p": int(round(float(per.get("protein_g") or 0))),
        "f": int(round(float(per.get("fat_g") or 0))),
        "c": int(round(float(per.get("carbs_g") or 0))),
    }


def _photo_fallback_keyboard(profile: dict) -> dict:
    """"Analyse as food" + "type the digits" under a failed barcode photo."""
    from lib.handlers.recognition import food_fallback_button
    return {"inline_keyboard": [
        [food_fallback_button(profile)],
        [{"text": _t("recognition_k.btn_type_digits", profile), "callback_data": "barcode:manual"}],
    ]}


def handle_barcode_photo(
    conn,
    message: dict,
    profile: dict,
    digits_hint: str | None = None,
    image_bytes: bytes | None = None,
) -> None:
    """A photo of a barcode sent in chat (no Mini App): read the digits,
    look the product up on Open Food Facts and open the usual portion
    picker (``barcode:g:*``). Called by ``lib.image_router``.

    ``digits_hint`` is the code the cheap classifier already read from the
    thumbnail; it is used only when its check digit is valid, otherwise the
    full-size photo is read once more at high detail. Counts one
    ``barcode`` (code from the hint) or ``meal_photo`` (one more vision read).
    """
    from lib import image_router
    from lib.handlers.recognition import remember_photo
    from lib.quotas import photo_too_large

    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    photos = message.get("photo") or []
    largest = photos[-1] if photos else {}
    if not largest.get("file_id"):
        return
    ean = image_router.clean_barcode(digits_hint)
    if ean is None and photo_too_large(largest, require_size=True):
        send_message(chat_id, _t("errors.photo_too_large", profile))
        return
    # A valid code from the classifier needs no model call: the lookup counts
    # as "barcode". Reading the full photo is a vision call: "meal_photo".
    if not _enforce_quota(conn, chat_id, user_id, "barcode" if ean else "meal_photo"):
        return
    if ean is None:
        send_chat_action(chat_id, "typing")
        send_message(chat_id, _t("recognition_k.barcode_reading", profile))
        try:
            ean = image_router.read_barcode(image_bytes or get_file_bytes(largest["file_id"]))
        except Exception as e:
            error("barcode_photo_read_failed", exc=e, user_id=user_id)
            ean = None
    if ean is None:
        remember_photo(conn, message)
        send_message(chat_id, _t("recognition_k.barcode_unreadable", profile),
                     reply_markup=_photo_fallback_keyboard(profile))
        return

    try:
        product = off_mod.lookup_product(ean)
    except Exception as e:
        error("off_lookup_failed", exc=e, ean=ean, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile),
                     reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    if product is None:
        remember_photo(conn, message)
        send_message(chat_id, _t("recognition_k.barcode_not_found", profile, ean=ean),
                     reply_markup=_photo_fallback_keyboard(profile))
        return

    meal_type = _meal_type_by_local_hour(profile)
    pseudo = {
        "_pending_kind":  "barcode",
        "ean":            product["ean"],
        "name":           product["name"],
        "brand":          product["brand"],
        "per_100g":       product["per_100g"],
        "serving_size_g": product["serving_size_g"],
    }
    try:
        save_pending_analysis(
            conn, user_id, meal_type, pseudo,
            photo_file_id=None, text_description=None,
            raw_response=json.dumps(product, ensure_ascii=False),
        )
        from lib import quota_ledger
        quota_ledger.settle(conn, "success")
    except Exception as e:
        error("barcode_save_pending_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile))
        return

    send_message(
        chat_id,
        _t("barcode.found_header", profile, **_found_header_fields(product)),
        reply_markup=_portion_keyboard_for_product(product, locale=i18n_mod.locale_of(profile)),
    )
