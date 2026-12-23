"""Meal logging: photo/text/voice entry, meal-type pick, preview and
moderation, manual edits, alternates, favourites, relog, undo.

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
from lib import targets as targets_mod  # training-day norm
from lib.bot_commands import build_commands
from lib.handlers.common import (  # noqa: F401
    MAX_PHOTO_BYTES,
    _TEXT_INPUT_STATES,
    _classify_ai_intent,
    _enforce_quota,
    _meal_to_analysis,
    _meal_type_by_local_hour,
    _send_analysis_preview,
    _t,
)
from lib.handlers.ask import (  # noqa: F401
    handle_ask,
)
from lib.handlers.plan import (  # noqa: F401
    _run_suggest_meal,
    handle_fridge_input,
    handle_plan_pantry_input,
)
from lib import diary as diary_mod
from lib.handlers import diary as diary_handlers
from lib.quotas import MAX_VOICE_SECONDS, voice_rejection  # stream C
from lib.security import VALID_MEAL_TYPES  # stream C



def handle_photo(conn, message: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    profile = get_profile(conn, user_id)
    photos = message["photo"]
    largest = photos[-1] if photos else {}
    file_id = largest.get("file_id")
    if not file_id:
        return
    file_size = int(largest.get("file_size") or 0)
    if file_size > MAX_PHOTO_BYTES:
        send_message(chat_id, _t("errors.photo_too_large", profile))
        return
    # Photo router (stream K, hook ``photo.route``): barcode, delivery
    # screenshot, menu… are answered there. Context: see
    # lib.handlers.diary.route_photo.
    if diary_handlers.route_photo(conn, message, profile, file_id):
        return
    if diary_mod.enabled(user_id):
        # diary_v2 (3.2): analyse at once, save, show the card. A photo
        # abandons a pending "✏️ fix" — it is a new meal.
        if (profile or {}).get("awaiting_input_type") == diary_mod.FIX_STATE:
            set_awaiting_input(conn, user_id, None)
        diary_handlers.log_meal(conn, message, profile, file_id=file_id)
        return
    save_pending_photo(conn, user_id, file_id)
    send_message(chat_id, _t("prompts.photo_meal_type", profile), reply_markup=meal_type_keyboard(locale=i18n_mod.locale_of(profile)))


def handle_text_entry(conn, message: dict, text: str) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    profile = get_profile(conn, user_id)
    if diary_mod.enabled(user_id):
        diary_handlers.log_meal(conn, message, profile, text=text)
        return
    save_pending_text(conn, user_id, text)
    send_message(chat_id, _t("prompts.text_meal_type", profile), reply_markup=meal_type_keyboard(locale=i18n_mod.locale_of(profile)))


# ---------- Voice entry (transcription) ----------

def handle_voice(conn, message: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    profile = get_profile(conn, user_id) or {}
    # Stream C (FIX_PLAN 2.4): only real voice notes, at most 90 s / 2 MB;
    # a missing size or duration counts as too long.
    rejection = voice_rejection(message)
    if rejection:
        send_message(chat_id, _t(rejection, profile, seconds=MAX_VOICE_SECONDS))
        return
    voice = message.get("voice") or {}
    file_id = voice.get("file_id")
    if not file_id:
        return

    if not _enforce_quota(conn, chat_id, user_id, "voice_transcribe"):
        return

    send_chat_action(chat_id, "typing")

    try:
        audio_bytes = get_file_bytes(file_id)
    except Exception as e:
        print("voice getFile error:", e, flush=True)
        send_message(chat_id, _t("voice.error", profile))
        return

    try:
        transcript = transcribe_voice(audio_bytes, locale=i18n_mod.locale_of(profile))
    except Exception as e:
        print("transcription error:", e, flush=True)
        send_message(chat_id, _t("voice.error", profile))
        return

    if not transcript or len(transcript) < 3:
        send_message(chat_id, _t("voice.empty", profile))
        return

    safe = _html.escape(transcript, quote=False)
    send_message(chat_id, _t("voice.transcript", profile, text=safe))

    # Re-fetch profile in case state changed during the (potentially
    # seconds-long) transcription call.
    fresh_profile = get_profile(conn, user_id) or profile

    # Meal-edit correction by voice: if the user tapped ✏️ Modify (after
    # a fresh analysis) or ✏️ Edit on /meals, ``pending_analyses`` carries
    # ``awaiting_manual=1`` plus the ``previous_analysis`` and (for the
    # /meals path) ``replaces_meal_id``. The text dispatcher checks this
    # flag and routes to ``handle_manual_text_input``; the voice handler
    # used to fall through to the fresh-meal path instead, so voice edits
    # silently dropped the replacement intent and the AI patch context —
    # AI saw only the transcript ("eggs 150g") and produced a single-
    # ingredient meal, then ``mod:accept`` saw no ``replaces_meal_id`` and
    # left the original in place → duplicate. Mirror the text dispatcher.
    pending = get_pending_analysis(conn, user_id)
    if pending and pending.get("awaiting_manual"):
        handle_manual_text_input(conn, message, transcript, pending, fresh_profile)
        return

    # "Tell me about yourself": a spoken answer is an answer.
    if fresh_profile.get("awaiting_input_type") == "routine_q":
        from lib.handlers import routine as routine_handlers
        if routine_handlers.on_text(conn, chat_id, user_id, transcript, fresh_profile):
            return

    from lib.handlers.barcode_flow import forget_label, handle_label_name
    if (fresh_profile.get("awaiting_input_type") == "label_name"
            and handle_label_name(conn, chat_id, user_id, transcript.rstrip(" ."), fresh_profile)):
        return
    forget_label(conn, user_id, fresh_profile)

    # diary_v2: "✏️ fix" input, a voice reply to a meal card, or a spoken
    # correction ("there were 2 eggs, not 3") of the last meal (N2).
    if diary_handlers.on_text(conn, message, transcript, fresh_profile):
        return

    # F-11 / F-10 extension: a voice message during fridge / plan pantry
    # input is treated as the typed pantry list — same length cap, same
    # downstream handler.
    pantry_state = (fresh_profile or {}).get("awaiting_input_type")
    if pantry_state == "fridge_ingredients":
        handle_fridge_input(conn, chat_id, user_id, transcript, fresh_profile)
        return
    if pantry_state == "plan_pantry":
        handle_plan_pantry_input(conn, chat_id, user_id, transcript, fresh_profile)
        return

    # Active /ask thread: a voice message continues the conversation.
    if pantry_state == "ask_thread" and transcript:
        handle_ask(conn, user_id, chat_id, transcript, fresh_profile)
        return

    # AI menu smart intent: user tapped the merged AI button (or /ai), then
    # sent voice instead of tapping a chooser button. Classify the
    # transcript and route to the right handler.
    if pantry_state == "ai_menu" and transcript:
        set_awaiting_input(conn, user_id, None)
        intent = _classify_ai_intent(transcript)
        if intent == "ask":
            handle_ask(conn, user_id, chat_id, transcript, fresh_profile)
        elif intent == "fridge":
            _run_suggest_meal(conn, chat_id, user_id, fresh_profile,
                              pantry=transcript, extra_hint="")
        else:  # 'suggest'
            _run_suggest_meal(conn, chat_id, user_id, fresh_profile,
                              pantry="", user_hint=transcript)
        return

    # If this voice message is a reply to the /ask prompt OR continues an
    # in-flight /ask thread (reply to any bot message + recent chat_sessions),
    # treat transcript as a chat question instead of a meal log.
    reply_to = message.get("reply_to_message") or {}
    from lib.handlers.common import ask_prompts
    _ask_prompts = ask_prompts()
    replying_to_bot = bool(reply_to.get("from", {}).get("is_bot"))
    replying_to_ask_prompt = replying_to_bot and reply_to.get("text") in _ask_prompts
    in_active_thread = (
        replying_to_bot
        and count_chat_messages(conn, user_id, minutes=60) > 0
    )
    if replying_to_ask_prompt or in_active_thread:
        profile = get_profile(conn, user_id)
        handle_ask(conn, user_id, chat_id, transcript, profile)
        return

    # Mirror the photo guard (~line 525): a voice message that reaches
    # the meal fallthrough while a text-input prompt (e.g. the weekly
    # 'weight' check-in) is pending is an implicit "abandon the prompt"
    # signal — clear the lingering flag so it doesn't trap the user's
    # next typed message. (Scar 5.10.)
    if user_id and (fresh_profile or {}).get("awaiting_input_type") in _TEXT_INPUT_STATES:
        set_awaiting_input(conn, user_id, None)

    if diary_mod.enabled(user_id):
        diary_handlers.log_meal(conn, message, fresh_profile, text=transcript)
        return

    # Otherwise reuse the existing text-entry flow: saves as pending and asks meal type.
    save_pending_text(conn, user_id, transcript)
    send_message(chat_id, _t("prompts.text_meal_type", profile), reply_markup=meal_type_keyboard(locale=i18n_mod.locale_of(profile)))


# ---------- Meal type selection → analyze → show preview ----------

def handle_meal_type_callback(conn, cb: dict, profile: dict) -> None:
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)

    meal_type = data.split(":", 1)[1]
    # Stream C (FIX_PLAN 2.16): callback_data is client-controlled.
    if meal_type != "cancel" and meal_type not in VALID_MEAL_TYPES:
        answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return

    if meal_type == "cancel":
        pop_pending_entry(conn, user_id)  # discard photo/text
        answer_callback_query(cb_id, _t("toast.cancelled", profile))
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    locale_for_toast = i18n_mod.locale_of(profile)
    meal_label = i18n_mod.t(f"meal_type.{meal_type}", locale=locale_for_toast).lower() if meal_type else meal_type
    answer_callback_query(cb_id, _t("toast.analyzing_meal", profile, meal_type=meal_label))

    entry = pop_pending_entry(conn, user_id)
    if entry is None:
        send_message(chat_id, _t("errors.pending_expired", profile))
        return
    file_id, text_description = entry

    # Photos and text have separate limits in the 2.0 tiers (same shared
    # meal_analysis bucket while billing is off) — lib/quotas.py.
    if not _enforce_quota(conn, chat_id, user_id, "meal_photo" if file_id else "meal_analysis"):
        return

    send_message(chat_id, _t("prompts.analyzing", profile))

    health_ctx = addendum_for_profile(get_health_profile(conn, user_id))
    personal_ctx = ""
    try:
        personal_ctx = personalization_mod.aliases_prompt_block(conn, user_id)
    except Exception as _px:
        error("personalization_prompt_failed", exc=_px, user_id=user_id)
    language = config_mod.language_for_locale(i18n_mod.locale_of(profile))
    analysis, raw = None, ""
    try:
        if file_id:
            try:
                image_bytes = get_file_bytes(file_id)
            except Exception as e:
                print("getFile error:", e, flush=True)
                send_message(chat_id, _t("errors.photo_download_failed", profile))
                return
            analysis, raw = analyze_photo(
                image_bytes,
                health_addendum=health_ctx,
                personalization_addendum=personal_ctx,
                language=language,
            )
        elif text_description:
            analysis, raw = analyze_text(
                text_description,
                health_addendum=health_ctx,
                personalization_addendum=personal_ctx,
                language=language,
            )
        else:
            send_message(chat_id, _t("errors.pending_expired", profile))
            return
    except Exception as e:
        print("analysis error:", e, flush=True)
        send_message(chat_id, _t("errors.text_analysis_failed", profile) if text_description else _t("errors.photo_analysis_failed", profile))
        return

    _send_analysis_preview(
        conn, chat_id, user_id, meal_type, analysis,
        photo_file_id=file_id, text_description=text_description, raw=raw,
    )


# ---------- Moderation: Accept / Recalculate / Manual ----------

def handle_moderation_callback(conn, cb: dict, profile: dict) -> None:
    cb_id = cb["id"]
    action = cb["data"].split(":", 1)[1]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)

    if action in ("accept", "accept_fav"):
        as_favorite = (action == "accept_fav")
        toast_key = "favorite.added" if as_favorite else "toast.saved_kg"
        pending = pop_pending_analysis(conn, user_id)
        if not pending:
            answer_callback_query(cb_id)
            send_message(chat_id, _t("errors.pending_expired", profile))
            return
        analysis = pending["analysis"]
        meal_id = save_meal(conn, user_id, pending["meal_type"], analysis, pending["photo_file_id"] or "", pending["raw_response"])
        # FIX_PLAN 1.10: "Saved" only once the meal really is saved.
        answer_callback_query(cb_id, _t(toast_key, profile))
        # ⭐ Save-as-favorite path: stamp the new row immediately. Best-
        # effort — if the favorite flip fails we still keep the meal.
        if as_favorite:
            try:
                set_favorite(conn, meal_id, user_id, True)
            except Exception as _fav_exc:
                error("set_favorite_on_save_failed", exc=_fav_exc, user_id=user_id)
        upsert_daily_log_from_meal(conn, user_id, analysis)
        # /meals → ✏️ Edit replacement: now that the new meal is safely
        # saved, drop the row we're replacing and recompute that date's
        # totals. Single recalc on the old date covers both cases —
        # if old date == today, the recalc subtracts the now-deleted
        # old meal from today's totals (the upsert above already added
        # the new one); if old date != today, today's totals are already
        # correct and only the old date needs subtraction.
        old_meal_id = pending.get("replaces_meal_id")
        if old_meal_id:
            deleted_old = delete_meal(conn, old_meal_id, user_id)
            if deleted_old:
                recalc_daily_log(conn, user_id, deleted_old["date"])
        # F-4: bump engagement streak using the user's local "today".
        try:
            update_streak_for_meal(conn, user_id, today_str_user(profile))
        except Exception as _streak_exc:  # never break the meal-save UX
            error("streak_update_failed", exc=_streak_exc, user_id=user_id)
        # F-7: EWMA-update the user's "usual" portion for this dish.
        try:
            personalization_mod.upsert_alias_from_meal(conn, user_id, analysis)
        except Exception as _alias_exc:
            error("upsert_alias_failed", exc=_alias_exc, user_id=user_id)
        today_log = get_today_log(conn, user_id)
        cal_target = targets_mod.today_calories(conn, user_id, profile)
        # Pass health_profile so the minimal log message renders allergen /
        # Crohn warnings only for users who actually have those configured.
        health_profile = get_health_profile(conn, user_id)
        # 2026-05: 3-message flow collapsed to 2. The confirmation message
        # used to carry inline ⭐ / ✏️ / 🗑 buttons followed by a separate
        # "What's next?" message that re-attached the persistent reply
        # keyboard. We've moved ⭐ to the preview keyboard above and now
        # attach `main_menu_keyboard` directly to this confirmation —
        # one message does both jobs, the "What's next?" follow-up is
        # dropped. Edit / Delete on a saved meal stay reachable via
        # /today and /meals.
        send_message(
            chat_id,
            format_meal_logged(pending["meal_type"], analysis, today_log, cal_target, first_name, locale=i18n_mod.locale_of(profile), health_profile=health_profile),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        # One-off invitation to the extended onboarding (flag `routine`).
        from lib.handlers import routine as routine_handlers
        routine_handlers.maybe_offer(conn, chat_id, user_id, i18n_mod.locale_of(profile))

    elif action == "recalc":
        answer_callback_query(cb_id, _t("toast.recalculating", profile))
        pending = get_pending_analysis(conn, user_id)
        if not pending:
            send_message(chat_id, _t("errors.pending_expired", profile))
            return
        if not _enforce_quota(conn, chat_id, user_id, "meal_analysis"):
            return
        send_message(chat_id, _t("prompts.recalc", profile))

        health_ctx = addendum_for_profile(get_health_profile(conn, user_id))
        personal_ctx = ""
        try:
            personal_ctx = personalization_mod.aliases_prompt_block(conn, user_id)
        except Exception as _px:
            error("personalization_prompt_failed", exc=_px, user_id=user_id)
        language = language_for_locale(i18n_mod.locale_of(profile))
        recalc_text = recalc_prompt(language=language)
        try:
            if pending["photo_file_id"]:
                image_bytes = get_file_bytes(pending["photo_file_id"])
                analysis, raw = analyze_photo(
                    image_bytes,
                    retry_prompt=recalc_text,
                    health_addendum=health_ctx,
                    personalization_addendum=personal_ctx,
                    language=language,
                )
            elif pending["text_description"]:
                analysis, raw = analyze_text(
                    pending["text_description"],
                    retry_prompt=recalc_text,
                    health_addendum=health_ctx,
                    personalization_addendum=personal_ctx,
                    language=language,
                )
            else:
                send_message(chat_id, _t("errors.pending_expired", profile))
                return
        except Exception as e:
            print("recalc error:", e, flush=True)
            send_message(chat_id, _t("errors.photo_analysis_failed", profile))
            return

        # F-7: recalc that produced a *meaningfully different* analysis IS a
        # correction. Skip recording when the model returned the same numbers.
        try:
            original = pending.get("analysis") or {}
            old_kcal = float((original.get("nutrition") or {}).get("calories") or 0)
            new_kcal = float((analysis.get("nutrition")  or {}).get("calories") or 0)
            if original and abs(new_kcal - old_kcal) > max(20.0, 0.05 * old_kcal):
                personalization_mod.record_correction(
                    conn, user_id, source="recalc",
                    original=original, corrected=analysis,
                )
        except Exception as _cx:
            error("record_correction_failed", exc=_cx, user_id=user_id)

        _send_analysis_preview(
            conn, chat_id, user_id, pending["meal_type"], analysis,
            photo_file_id=pending["photo_file_id"],
            text_description=pending["text_description"],
            raw=raw,
            replaces_meal_id=pending.get("replaces_meal_id"),
        )

    elif action == "manual":
        answer_callback_query(cb_id, _t("toast.waiting_text", profile))
        pending = get_pending_analysis(conn, user_id)
        if not pending:
            send_message(chat_id, _t("errors.pending_expired", profile))
            return
        set_awaiting_manual(conn, user_id)
        send_message(chat_id, _t("prompts.manual_input", profile), reply_markup=cancel_only_keyboard(locale=i18n_mod.locale_of(profile)))

    elif action == "cancel":
        answer_callback_query(cb_id, _t("toast.cancelled", profile))
        pop_pending_analysis(conn, user_id)
        pop_pending_entry(conn, user_id)
        # F3: Cancel is the universal escape — also clear any lingering
        # awaiting_input_type (weight, fridge_ingredients, ai_menu, etc.)
        # so the next typed message lands on the default meal-logging path.
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))


def handle_manual_text_input(conn, message: dict, text: str, pending: dict, profile: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]

    if not _enforce_quota(conn, chat_id, user_id, "meal_analysis"):
        return

    send_message(chat_id, _t("prompts.analyzing", profile))

    health_ctx = addendum_for_profile(get_health_profile(conn, user_id))
    personal_ctx = ""
    try:
        personal_ctx = personalization_mod.aliases_prompt_block(conn, user_id)
    except Exception as _px:
        error("personalization_prompt_failed", exc=_px, user_id=user_id)
    # Pass the prior analysis so the AI can PATCH it instead of producing a
    # fresh single-ingredient meal from a delta like "eggs 150g". The
    # `mod:manual` callback is the only path that reaches this handler with
    # a populated `pending["analysis"]`, so non-modify flows are unaffected.
    try:
        analysis, raw = analyze_text(
            text,
            previous_analysis=pending.get("analysis"),
            health_addendum=health_ctx,
            personalization_addendum=personal_ctx,
            language=language_for_locale(i18n_mod.locale_of(profile)),
        )
    except Exception as e:
        print("manual text analysis error:", e, flush=True)
        send_message(chat_id, _t("errors.text_analysis_failed", profile))
        return

    # F-7: a manual text override after a photo IS a correction. Record it
    # for the audit trail + future alias derivation.
    try:
        original = pending.get("analysis") or {}
        if original:  # only record when there was a previous analysis to correct
            personalization_mod.record_correction(
                conn, user_id, source="manual",
                original=original, corrected=analysis,
            )
    except Exception as _cx:
        error("record_correction_failed", exc=_cx, user_id=user_id)

    _send_analysis_preview(
        conn, chat_id, user_id, pending["meal_type"], analysis,
        photo_file_id=pending["photo_file_id"],
        text_description=text,
        raw=raw,
        replaces_meal_id=pending.get("replaces_meal_id"),
    )


def handle_alternates_pick(conn, cb: dict, profile: dict) -> None:
    """F-6: user tapped one of the 1-3 numbered alternate buttons.

    Behaviour:
      1. Pull the chosen ``top_guesses`` candidate from ``pending.candidates``.
      2. Promote it to a full analysis dict (inheriting ingredients/portion
         from the original whenever the picked candidate is the top guess).
      3. Save it as the new pending analysis WITHOUT the candidates list, so
         subsequent moderation taps see a normal single-result preview.
      4. Send the standard meal preview + moderation keyboard.
    """
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)

    try:
        idx = int(cb["data"].split(":", 1)[1])
    except (ValueError, IndexError):
        answer_callback_query(cb_id, _t("toast.unknown_option", profile))
        return

    pending = get_pending_analysis(conn, user_id)
    if not pending:
        answer_callback_query(cb_id)
        send_message(chat_id, _t("errors.pending_expired", profile))
        return

    candidates = pending.get("candidates") or []
    if idx < 0 or idx >= len(candidates):
        answer_callback_query(cb_id, _t("toast.option_unavailable", profile))
        return

    chosen = candidates[idx]
    answer_callback_query(cb_id, f"✓ {chosen.get('name', '')[:40]}")

    new_analysis = candidate_to_analysis(chosen, base=pending.get("analysis"))

    # F-7: picking a non-top alternate is a correction signal — the model's
    # top guess was wrong. idx == 0 means the top stays; skip recording.
    if idx > 0:
        try:
            personalization_mod.record_correction(
                conn, user_id, source="pick_alt",
                original=pending.get("analysis") or {}, corrected=new_analysis,
            )
        except Exception as _cx:
            error("record_correction_failed", exc=_cx, user_id=user_id)

    save_pending_analysis(
        conn, user_id, pending["meal_type"], new_analysis,
        pending.get("photo_file_id"), pending.get("text_description"),
        pending.get("raw_response", ""),
        # Drop candidates so the next "Accept" goes through the normal path.
        candidates=None,
        # Forward the /meals → ✏️ Edit replacement target. Without this the
        # F-6 picker resets the field to NULL and `mod:accept` later skips
        # deleting the old meal — landing the new one as a duplicate next
        # to the original. (Same shape as the leak fixed in 6c5e4cf for
        # _send_analysis_preview.)
        replaces_meal_id=pending.get("replaces_meal_id"),
    )
    send_message(
        chat_id,
        format_meal_preview(pending["meal_type"], new_analysis, locale=i18n_mod.locale_of(profile)),
        reply_markup=moderation_keyboard(locale=i18n_mod.locale_of(profile)),
    )


# ---------- Meal management: Delete / Edit ----------

def handle_meal_manage_callback(conn, cb: dict) -> None:
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    profile = get_profile(conn, user_id)

    if data.startswith("meal_del:"):
        meal_id = int(data.split(":", 1)[1])
        answer_callback_query(cb_id, _t("toast.deleting", profile))
        deleted = delete_meal(conn, meal_id, user_id)
        if not deleted:
            send_message(chat_id, _t("errors.meal_not_found", profile))
            return
        recalc_daily_log(conn, user_id, deleted["date"])
        send_message(
            chat_id,
            _t(
                "meals_mgmt.deleted", profile,
                dish=_html.escape(deleted["description"][:40], quote=False),
                cal=round(deleted["calories"]),
                kcal_unit=i18n_mod.t("macro.calories_short", locale=i18n_mod.locale_of(profile)),
            ),
        )

    elif data.startswith("meal_edit:"):
        meal_id = int(data.split(":", 1)[1])
        answer_callback_query(cb_id, _t("toast.getting_ready_swap", profile))
        meal = get_meal_by_id(conn, meal_id, user_id)
        if not meal:
            send_message(chat_id, _t("errors.meal_not_found", profile))
            return
        # Stage the existing meal as a pending analysis WITHOUT deleting it.
        # The user types a delta ("eggs 150g"); handle_manual_text_input
        # passes this analysis as `previous_analysis` so the AI patches it
        # instead of producing a fresh single-ingredient meal. The original
        # row only gets removed once the user confirms the new analysis —
        # cancellation mid-edit leaves the meal intact.
        save_pending_analysis(
            conn,
            user_id,
            meal_type=meal["meal_type"],
            analysis=_meal_to_analysis(meal),
            photo_file_id=meal.get("photo_file_id"),
            text_description=None,
            raw_response=meal.get("ai_raw_response") or "",
            replaces_meal_id=meal_id,
        )
        set_awaiting_manual(conn, user_id, meal_type=meal["meal_type"])
        # F1: explicit "new flow" — discard any lingering awaiting_input_type
        # (e.g. 'weight' set by the weekly cron and never cleared) so the
        # user's edit text doesn't get intercepted by the weight handler.
        set_awaiting_input(conn, user_id, None)
        send_message(
            chat_id,
            _t(
                "meals_mgmt.edit_prompt", profile,
                dish=_html.escape((meal.get("description") or "")[:40], quote=False),
            ),
            reply_markup=cancel_only_keyboard(locale=i18n_mod.locale_of(profile)),
        )


# _MEAL_TYPE_UA dropped — meal-type label lookups now use lib/i18n meal_type.* keys.


def handle_fav_callback(conn, cb: dict) -> None:
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    message_id = message.get("message_id")
    profile = get_profile(conn, user_id) or {}

    parts = data.split(":")
    if len(parts) != 3:
        answer_callback_query(cb_id, _t("toast.error", profile))
        return
    try:
        meal_id = int(parts[1])
    except ValueError:
        answer_callback_query(cb_id, _t("toast.error", profile))
        return
    target_state = parts[2] == "1"
    ok = set_favorite(conn, meal_id, user_id, target_state)
    if not ok:
        answer_callback_query(cb_id, _t("toast.meal_not_found", profile))
        return
    answer_callback_query(cb_id, _t("favorite.added" if target_state else "favorite.removed", profile))
    if message_id:
        try:
            edit_message_reply_markup(
                chat_id, message_id,
                meal_logged_actions_keyboard(meal_id, is_fav=target_state, locale=i18n_mod.locale_of(profile)),
            )
        except Exception as e:
            print("edit_reply_markup error:", e, flush=True)


def handle_relog_callback(conn, cb: dict) -> None:
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    profile = get_profile(conn, user_id) or {}

    try:
        meal_id = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        answer_callback_query(cb_id, _t("toast.error", profile))
        return

    src = get_meal_by_id(conn, meal_id, user_id)
    if not src:
        answer_callback_query(cb_id, _t("toast.meal_not_found", profile))
        return

    meal_type = _meal_type_by_local_hour(profile)
    new_id = clone_meal_for_today(conn, meal_id, user_id, meal_type)
    if not new_id:
        answer_callback_query(cb_id, _t("toast.failed", profile))
        send_message(chat_id, _t("relog.failed", profile))
        return
    answer_callback_query(cb_id, _t("toast.saved_check", profile))
    locale = i18n_mod.locale_of(profile)
    meal_type_label = i18n_mod.t(f"meal_type.{meal_type}", locale=locale) if meal_type else meal_type
    send_message(
        chat_id,
        _t(
            "relog.done", profile,
            dish=_html.escape((src.get("description") or "—")[:40], quote=False),
            meal_type=meal_type_label,
        ),
        reply_markup=undo_relog_keyboard(new_id, locale=i18n_mod.locale_of(profile)),
    )


def handle_undo_callback(conn, cb: dict) -> None:
    from datetime import datetime, timezone, timedelta
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    message_id = message.get("message_id")
    profile = get_profile(conn, user_id) or {}

    try:
        meal_id = int(data.split(":", 1)[1])
    except (ValueError, IndexError):
        answer_callback_query(cb_id, _t("toast.error", profile))
        return

    meal = get_meal_by_id(conn, meal_id, user_id)
    if not meal:
        answer_callback_query(cb_id, _t("toast.already_gone", profile))
        return

    # 10-min TTL
    try:
        created = datetime.fromisoformat(meal["created_at"].replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created > timedelta(minutes=10):
            answer_callback_query(cb_id, _t("toast.too_late", profile))
            send_message(chat_id, _t("undo.expired", profile))
            return
    except Exception:
        pass

    deleted = delete_meal(conn, meal_id, user_id)
    if not deleted:
        answer_callback_query(cb_id, _t("toast.not_found", profile))
        return
    recalc_daily_log(conn, user_id, deleted["date"])
    answer_callback_query(cb_id, _t("undo.done", profile))
    if message_id:
        try:
            safe_desc = _html.escape(deleted["description"][:40], quote=False)
            edit_message_text(chat_id, message_id, _t("undo.message_text", profile, desc=safe_desc))
        except Exception:
            pass
