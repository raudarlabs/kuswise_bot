"""Barcode logging: product lookup, manual entry, portion grams.

Moved verbatim from api/webhook.py (2.0 foundation, see WORKSTREAMS.md).
"""
# ruff: noqa: F401
import hmac
import html as _html
import json
import os
import re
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

    from lib import product_labels
    locale = i18n_mod.locale_of(profile)
    card, guess = pseudo.get("card"), bool(pseudo.get("guess"))
    if card and not card.get("name"):
        # A portion button of an older card, while the name of this label is still unknown.
        set_awaiting_input(conn, user_id, "label_name")
        send_message(chat_id, _t("labels.ask_name", profile))
        return
    product = {k: pseudo.get(k) for k in _PRODUCT_KEYS if pseudo.get(k) is not None}
    product = {"ean": "", "name": "", "brand": "", "per_100g": {}, **product}
    analysis = (product_labels.eaten(card, product["ean"], grams, locale, guess) if card
                else product_labels.meal(product, grams, locale))
    if analysis is None:
        send_message(chat_id, _t("meal_edit.too_much", profile))
        return

    # FIX_PLAN 1.10: claim the pending row BEFORE saving. pop is a single
    # DELETE … RETURNING, so of two fast taps on a portion chip only one
    # gets the row; the other stops here instead of saving a second meal.
    if pop_pending_analysis(conn, user_id) is None:
        return

    meal_id = save_meal(
        conn, user_id, pending["meal_type"], analysis,
        photo_file_id="", raw_response=json.dumps(analysis, ensure_ascii=False),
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
    told = _keep_label(conn, user_id, product["ean"], card, pseudo.get("receipt")) if card and not guess else False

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
    if told:
        send_message(chat_id, _t("labels.shared", profile), reply_markup={"inline_keyboard": [
            [{"text": _t("labels.btn_dont_share", profile), "callback_data": "barcode:share:off"}]]})


def _keep_label(conn, user_id: int, ean: str, card: dict, receipt) -> bool:
    """Save the product for its owner and for everyone (lib/product_labels.py). The meal is
    in the diary already, so a failure here is only logged. True = first shared product: say so."""
    from lib import product_labels
    if not product_labels.valid_ean(ean):
        return False
    try:
        first = product_labels.sharing(conn, user_id) is None
        product_labels.keep(conn, user_id, ean, card, receipt)
        conn.commit()
        return first and product_labels.sharing(conn, user_id) is True
    except Exception as exc:
        conn.rollback()
        error("label_keep_failed", exc=exc, user_id=user_id)
        return False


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

    if data in ("barcode:share:off", "barcode:share:on"):
        from lib import product_labels
        on = data.endswith(":on")
        product_labels.set_sharing(conn, user_id, on)
        answer_callback_query(cb_id)
        send_message(chat_id, _t("labels.share_on" if on else "labels.share_off", profile), reply_markup={
            "inline_keyboard": [[{"text": _t("labels.btn_dont_share" if on else "labels.btn_share", profile),
                                  "callback_data": "barcode:share:off" if on else "barcode:share:on"}]]})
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
        ml = _in_ml(get_pending_analysis(conn, user_id))
        answer_callback_query(cb_id, _t("labels.toast_ml" if ml else "toast.waiting_grams", profile))
        set_awaiting_input(conn, user_id, "barcode_grams")
        send_message(chat_id, _t("labels.ml_prompt" if ml else "barcode.grams_prompt", profile))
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
        answer_callback_query(cb_id, _t("labels.ml_logging" if _in_ml(pending) else "toast.grams_logging", profile, grams=grams))
        _save_barcode_meal(conn, chat_id, user_id, first_name, profile, pending, float(grams))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


def _in_ml(pending: dict | None) -> bool:
    return ((pending or {}).get("analysis") or {}).get("unit") == "ml"


# What a pending product keeps until the portion is chosen.
_PRODUCT_KEYS = ("ean", "name", "brand", "per_100g", "serving_size_g", "unit", "source", "pack_g",
                 "drink", "label_data")


def _portion_keyboard_for_product(product: dict, locale: str = "en", last: int | None = None,
                                  extra: list | None = None) -> dict:
    """The portion picker under a product. Kept here (not in lib/telegram_helpers.py)
    to avoid bloating that module."""
    from lib.product_labels import portions
    unit = i18n_mod.t("labels.unit_ml" if product.get("unit") == "ml" else "labels.unit_g", locale=locale)
    buttons = [{"text": i18n_mod.t(key, locale=locale, grams=grams, unit=unit), "callback_data": f"barcode:g:{grams}"}
               for grams, key in portions(product, last)]
    # Short labels share a row, a long one gets its own.
    rows, short = [], []
    for b in buttons:
        if len(b["text"]) > 9:
            rows.append([b])
        else:
            short.append(b)
    if short:
        rows.append(short)
    rows += [[{"text": i18n_mod.t("barcode.portion_custom", locale=locale), "callback_data": "barcode:g:custom"}],
             *(extra or []),
             [{"text": i18n_mod.t("inline_button.cancel", locale=locale), "callback_data": "barcode:cancel"}]]
    return {"inline_keyboard": rows}


def find_product(conn, user_id: int, ean: str) -> dict | None:
    """The same lookup as in the app: own labels, shared labels, the bundled base, Open Food
    Facts. An incomplete or failed Open Food Facts answer reads as «not found», as before."""
    from types import SimpleNamespace
    from lib import product_labels
    return product_labels.find(SimpleNamespace(conn=conn, user_id=user_id), ean, strict=False)


def _header(product: dict, profile: dict, guess: bool = False) -> str:
    from lib.handlers.diary import _no_numbers
    fields = off_mod.found_header_fields(product)
    source = product.get("source") or "off"
    quiet = _no_numbers(profile)
    if source in ("off", "official") and product.get("unit") != "ml" and not quiet:
        return _t("barcode.found_header", profile, **fields)
    unit = _t("labels.unit_ml" if product.get("unit") == "ml" else "labels.unit_g", profile)
    lines = [_t("labels.title", profile, name=fields["name"]) + (f" · {fields['brand']}" if product.get("brand") else "")]
    if not quiet:
        lines.append(_t("labels.numbers", profile, about="≈" if guess else "", unit=unit,
                        **{k: fields[k] for k in ("kcal", "p", "f", "c")}))
    note = "labels.from_guess" if guess else {
        "read": "labels.from_label", "label": "labels.from_other", "manual": "labels.from_manual",
        "verified": "labels.from_verified", "private": "labels.from_own", "pending": "labels.from_own"}.get(source)
    if note:
        lines.append(f"<i>{_t(note, profile)}</i>")
    return "\n".join(lines) + "\n\n" + _t("labels.how_much", profile)


def offer_product(conn, chat_id: int, user_id: int, profile: dict, product: dict, *, card: dict | None = None,
                  receipt: dict | None = None, guess: bool = False) -> bool:
    """Keep the product as pending and ask for the portion (``barcode:g:*``)."""
    from types import SimpleNamespace
    from lib.app_api_more import _last_grams
    from lib.product_labels import localized
    locale = i18n_mod.locale_of(profile)
    product = localized(product, locale)
    ean = product.get("ean") or ""
    pseudo = {"_pending_kind": "barcode", **{k: product.get(k) for k in _PRODUCT_KEYS}}
    if card:
        pseudo.update(card=card, receipt=receipt, guess=guess)
    try:
        last = _last_grams(SimpleNamespace(conn=conn, user_id=user_id), ean) if ean else None
        save_pending_analysis(
            conn, user_id, _meal_type_by_local_hour(profile), pseudo,
            photo_file_id=None, text_description=None,
            raw_response=json.dumps(product, ensure_ascii=False),
        )
        # Whatever the bot was waiting for belonged to an earlier product.
        set_awaiting_input(conn, user_id, None)
        from lib import quota_ledger
        quota_ledger.settle(conn, "success")
    except Exception as e:
        error("barcode_save_pending_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile))
        return False
    extra = None
    if guess:
        from lib.handlers.recognition import food_fallback_button
        extra = [[food_fallback_button(profile)]]
    send_message(chat_id, _header(product, profile, guess),
                 reply_markup=_portion_keyboard_for_product(product, locale=locale, last=last, extra=extra))
    return True


def can_read_label(user_id: int, ean: str) -> bool:
    from lib import packages, product_labels
    return packages.enabled(user_id) and product_labels.valid_ean(ean)


def ask_for_label(conn, chat_id: int, user_id: int, profile: dict, ean: str, *, keyboard: dict | None = None) -> None:
    """A code nobody has added yet: the next photo is its nutrition table."""
    from lib import product_labels
    set_awaiting_input(conn, user_id, product_labels.PHOTO_STATE + ean)
    send_message(chat_id, _t("labels.new_product", profile, ean=ean),
                 reply_markup=keyboard or cancel_only_keyboard(locale=i18n_mod.locale_of(profile)))


def forget_label(conn, user_id: int, profile: dict | None) -> None:
    """The bot waited for a photo of a label and something else came: the question is dropped."""
    from lib import product_labels
    if str((profile or {}).get("awaiting_input_type") or "").startswith(product_labels.PHOTO_STATE):
        set_awaiting_input(conn, user_id, None)
        profile["awaiting_input_type"] = None


def offer_known(conn, message: dict, profile: dict, ean: str) -> bool:
    """A package whose table was not read, but its barcode was, and somebody has added it already."""
    from lib import quotas
    chat_id, user_id = message["chat"]["id"], message["from"]["id"]
    if message.get("_looked_up") == ean:
        return False        # this very photo, a moment ago
    message["_looked_up"] = ean
    if not quotas.consume(conn, user_id, "barcode").allowed:
        return False
    known = find_product(conn, user_id, ean)
    return bool(known) and offer_product(conn, chat_id, user_id, profile, known)


def handle_label_photo(conn, message: dict, profile: dict, *, ean: str = "", asked: bool = False,
                       image_bytes: bytes | None = None) -> bool:
    """A package in a chat photo: read the label, then the usual portion picker.

    ``ean``: the product the table was asked for. ``asked``: the bot has just asked and this surely
    is a package, so a poor photo gets an answer. Otherwise False sends the photo on to the meal
    analysis."""
    from lib import product_labels as labels, quotas
    from lib.handlers.recognition import remember_photo
    chat_id, user_id = message["chat"]["id"], message["from"]["id"]
    largest = (message.get("photo") or [{}])[-1]
    if not largest.get("file_id") or message.get("_label_read"):
        return False
    if quotas.photo_too_large(largest, require_size=True):
        return False
    if asked:
        if not _enforce_quota(conn, chat_id, user_id, "label_ocr"):
            set_awaiting_input(conn, user_id, None)
            return True
    elif not quotas.consume(conn, user_id, "label_ocr").allowed:
        return False

    def unreadable() -> bool:
        if asked:
            from lib.handlers.recognition import food_fallback_button
            remember_photo(conn, message)
            send_message(chat_id, _t("labels.unreadable", profile),
                         reply_markup={"inline_keyboard": [[food_fallback_button(profile)]]})
        return asked
    send_chat_action(chat_id, "typing")
    message["_label_read"] = True
    try:
        image = image_bytes or get_file_bytes(largest["file_id"])
        obj = labels.readable(image)
    except Exception as e:
        error("label_photo_read_failed", exc=e, user_id=user_id)
        return unreadable()
    out = labels.reading(conn, user_id, image, obj)
    in_photo = out["ean"]
    # The code in the photo is the package in hand; the one asked for only fills in a hidden one.
    if ean and not in_photo:
        out = labels.reading(conn, user_id, image, obj, ean)
    card, guess = out["card"], out["guess"]
    if in_photo and not out["receipt"] and offer_known(conn, message, profile, in_photo):
        return True
    if not labels.valid_panel(card):
        if asked and in_photo and in_photo != ean and can_read_label(user_id, in_photo):
            remember_photo(conn, message)
            ask_for_label(conn, chat_id, user_id, profile, in_photo, keyboard=_photo_fallback_keyboard(profile))
            return True
        return unreadable()
    # Only while the table of that very front side is wanted: a pending estimate may be of another product.
    waits = str(profile.get("awaiting_input_type") or "")
    if not card["name"] and waits.startswith(labels.PHOTO_STATE):
        before = ((get_pending_analysis(conn, user_id) or {}).get("analysis") or {})
        if (before.get("guess") and before.get("ean", "") in ("", out["ean"])
                and waits == labels.PHOTO_STATE + (before.get("ean") or "")):
            card.update(name=before["name"], brand=card["brand"] or before.get("brand") or "")
    if guess:
        remember_photo(conn, message)
    product = labels.as_product(out["ean"], card, "read")
    if not card["name"]:
        save_pending_analysis(conn, user_id, _meal_type_by_local_hour(profile),
                              {"_pending_kind": "barcode", **{k: product.get(k) for k in _PRODUCT_KEYS},
                               "card": card, "receipt": out["receipt"], "guess": False},
                              photo_file_id=None, text_description=None, raw_response="")
        set_awaiting_input(conn, user_id, "label_name")
        send_message(chat_id, _t("labels.ask_name", profile))
        return True
    if offer_product(conn, chat_id, user_id, profile, product, card=card, receipt=out["receipt"], guess=guess) and guess:
        set_awaiting_input(conn, user_id, labels.PHOTO_STATE + out["ean"])
    return True


def handle_label_name(conn, chat_id: int, user_id: int, text: str, profile: dict) -> bool:
    """The name for a label whose photo shows only the table. False = nothing waits for a name
    any more, the text is an ordinary message."""
    from lib import product_labels as labels
    pending = get_pending_analysis(conn, user_id) or {}
    pseudo = pending.get("analysis") or {}
    if pseudo.get("_pending_kind") != "barcode" or not pseudo.get("card"):
        set_awaiting_input(conn, user_id, None)
        profile["awaiting_input_type"] = None
        return False
    card = labels.checked({**pseudo["card"], "name": text})
    if not card:
        send_message(chat_id, _t("labels.ask_name", profile))
        return True
    offer_product(conn, chat_id, user_id, profile, labels.as_product(pseudo.get("ean") or "", card, "read"),
                  card=card, receipt=pseudo.get("receipt"))
    return True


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
        product = find_product(conn, user_id, cleaned)
    except Exception as e:
        error("off_lookup_failed", exc=e, ean=cleaned, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if product is None:
        if can_read_label(user_id, cleaned):
            ask_for_label(conn, chat_id, user_id, profile, cleaned)
        else:
            send_message(chat_id, _t("barcode.not_found", profile, ean=cleaned),
                         reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    offer_product(conn, chat_id, user_id, profile, product)


def handle_barcode_grams_input(
    conn,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    text: str,
    profile: dict,
) -> None:
    """F-8: custom-grams typed reply for a pending barcode lookup."""
    cleaned = re.sub(r"\s*(мл|ml|гр?|g)\.?$", "", text.strip(), flags=re.I).replace(",", ".")  # noqa: i18n
    if cleaned.lower() in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        pop_pending_analysis(conn, user_id)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    grams = _parse_float(cleaned)
    pending = get_pending_analysis(conn, user_id)
    if grams is None or not (1 <= grams <= BARCODE_GRAMS_MAX):
        send_message(chat_id, _t("labels.ml_invalid" if _in_ml(pending) else "barcode.grams_invalid", profile))
        return

    if not pending:
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("barcode.pending_expired", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    _save_barcode_meal(conn, chat_id, user_id, first_name, profile, pending, float(grams))


# ---------- Stream K (N15, plan 3.7): barcode from a chat photo ----------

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
    look the product up (``find_product``) and open the usual portion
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

    message["_looked_up"] = ean
    try:
        product = find_product(conn, user_id, ean)
    except Exception as e:
        error("off_lookup_failed", exc=e, ean=ean, user_id=user_id)
        send_message(chat_id, _t("barcode.lookup_failed", profile),
                     reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    if product is None:
        # The table is often right beside the barcode: read it from the same photo.
        if can_read_label(user_id, ean):
            if handle_label_photo(conn, message, profile, ean=ean, image_bytes=image_bytes):
                return
            remember_photo(conn, message)
            ask_for_label(conn, chat_id, user_id, profile, ean, keyboard=_photo_fallback_keyboard(profile))
            return
        remember_photo(conn, message)
        send_message(chat_id, _t("barcode.not_found", profile, ean=ean),
                     reply_markup=_photo_fallback_keyboard(profile))
        return
    offer_product(conn, chat_id, user_id, profile, product)
