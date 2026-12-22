"""/start and the onboarding questionnaire.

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
from lib.handlers import diary as diary_handlers
from lib.handlers.common import (  # noqa: F401
    _VALID_GOALS,
    _VALID_GYM_FREQ,
    _parse_float,
    _parse_int,
    _t,
)



# ---------- Onboarding ----------

def handle_start(
    conn,
    chat_id: int,
    user_id: int,
    first_name: str | None,
    profile: dict | None,
    language_code: str | None = None,
) -> None:
    # diary_v2 (3.1, N1): no questionnaire before the first meal.
    if diary_handlers.enabled(user_id):
        diary_handlers.start(conn, chat_id, user_id, first_name, profile, language_code)
        return
    try:
        set_chat_menu_button(chat_id=chat_id, locale=i18n_mod.locale_of(profile))
    except Exception as e:
        print("set_chat_menu_button error:", e, flush=True)

    if profile_is_complete(profile):
        send_message(chat_id, welcome_message(first_name, locale=i18n_mod.locale_of(profile)), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # 2026-05: dedupe rapid `/start` re-taps mid-onboarding. If the
    # user already received the intro+Q1 in the last 30 seconds (e.g.
    # double-tapped /start by accident), don't reset their state and
    # re-fire the whole sequence — they'd see a confusing duplicate
    # welcome AND lose any in-progress answers. The first /start's
    # keyboard is still active; they can just tap an answer.
    if profile and (profile.get("onboarding_step") or "") not in ("", "done"):
        from datetime import datetime as _dt, timezone as _tz
        last = profile.get("updated_at")
        if last:
            try:
                last_dt = _dt.fromisoformat(str(last).replace("Z", "+00:00"))
                if (_dt.now(_tz.utc) - last_dt).total_seconds() < 30:
                    return  # Rapid re-tap — silent no-op
            except Exception:
                pass  # Bad timestamp, fall through to the reset path

    # Fresh user or unfinished profile: kick off onboarding.
    profile = ensure_profile_row(conn, user_id)
    reset_onboarding(conn, user_id)

    # 2026-05: dropped the explicit "EN/UK?" confirmation step that
    # used to live here — 39% of new users bounced on that screen.
    # We already know Telegram's `language_code`, so we auto-detect,
    # advance straight to the first real onboarding question, and
    # piggyback a tiny inline language-switcher on the welcome
    # message for the mis-detection rescue path. Single tap fixes
    # any wrong guess; the common (correct) case requires no taps.
    detected = i18n_mod.normalize_lang(language_code) if language_code else "en"
    _enter_onboarding_first_question(conn, chat_id, user_id, detected)


def _enter_onboarding_first_question(
    conn,
    chat_id: int,
    user_id: int,
    lang: str,
) -> None:
    """Set the user to ``awaiting_sex`` in ``lang``, sync the chat-menu
    button + slash-command autocomplete to that language, send the
    welcome intro, then send the first question (sex) with its
    keyboard.

    2026-05: sex moved from question 2 to question 1 — answering it
    with a single tap (button vs. typing age first) is meaningfully
    less friction for the very first interaction. Age is now Q2.

    Shared by:
      * ``handle_start`` — fresh user, ``lang`` auto-detected from
        Telegram's language_code.
      * ``onb:lang:*`` callback — the legacy stuck-user cohort
        (cached `lang_confirm_keyboard` taps) routes here for an
        identical end state.

    Idempotent: safe to call on a user who is already at
    ``awaiting_sex`` — they just see the welcome + sex question
    again in the chosen language.
    """
    from datetime import datetime as _dt, timezone as _tz
    update_profile(
        conn, user_id,
        lang=lang,
        lang_confirmed_at=_dt.now(_tz.utc).isoformat(),
        onboarding_step="awaiting_sex",
    )
    # Pin a chat-scoped `/` command menu in the chosen language so
    # autocomplete flips immediately (otherwise an EN-UI user whose
    # Telegram is EN would keep seeing the EN menu after switching).
    try:
        set_my_commands(
            commands=build_commands(locale=lang),
            scope={"type": "chat", "chat_id": chat_id},
        )
    except Exception as e:
        print("set_my_commands (onb_intro) error:", e, flush=True)
    # Re-register the persistent chat menu button so its Mini App URL
    # carries the new ?lang= query param.
    try:
        set_chat_menu_button(chat_id=chat_id, locale=lang)
    except Exception as e:
        print("set_chat_menu_button (onb_intro) error:", e, flush=True)
    # Welcome intro + sex question, both in the auto-detected
    # language. No inline language picker — users who want to switch
    # discover it under /profile → 🌐 Language (or via the typed
    # /language command). Trade-off accepted: Russian/Belarusian
    # Telegram users land in Ukrainian onboarding by default, and
    # their recourse is the Profile button.
    send_message(
        chat_id,
        i18n_mod.t("onboarding.intro", locale=lang),
    )
    send_message(
        chat_id,
        i18n_mod.t("onboarding.ask_sex", locale=lang),
        reply_markup=sex_keyboard(locale=lang),
    )


def _finalize_onboarding(conn, chat_id: int, user_id: int, first_name: str | None) -> None:
    """Tail of the onboarding flow: estimate water target, send done message.

    Called from both terminal paths (timezone preset tap and custom IANA text)
    once the profile is fully populated and ``onboarding_step`` is ``done``.
    """
    profile = get_profile(conn, user_id) or {}
    cal = profile.get("daily_calorie_target") or 2000
    try:
        w = profile.get("weight_kg")
        water = upsert_water_target_from_profile(conn, user_id, float(w)) if w else None
    except Exception as e:
        error("water_target_upsert_failed", exc=e, user_id=user_id)
        water = None
    # Variant A copy: cal + water targets are inlined into `onboarding.done`
    # itself so the activation CTA stays at the bottom of the message instead
    # of being buried by appended target lines. Fall back to a reasonable
    # water default in the rare case the upsert failed.
    done_text = _t(
        "onboarding.done",
        profile,
        name=first_name or _t("onboarding.default_name", profile),
        cal=cal,
        water=water or 2000,
    )
    send_message(chat_id, done_text, reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))

    # Best-effort admin-channel notification. Wrapped to never affect the user.
    # On success, stamp `admin_notified_at` so finalisation-from-script
    # paths (the backfill script) know not to re-notify.
    try:
        if _notify_admin_new_user(conn, user_id, first_name):
            from datetime import datetime as _dt, timezone as _tz
            update_profile(conn, user_id,
                           admin_notified_at=_dt.now(_tz.utc).isoformat())
    except Exception:
        # Deliberately no detail in the log — the chat id and any underlying
        # send error must not leak into Vercel logs.
        print("admin notify dispatch failed", flush=True)


def _notify_admin_new_user(conn, user_id: int, first_name: str | None) -> bool:
    """Post a freshly-onboarded user's id and goal to the configured admin channel.

    Returns ``True`` when the message was accepted by Telegram, ``False``
    otherwise (no chat id configured, bad chat id format, exception
    during send, or Telegram returned ``ok: false``). The caller uses
    this signal to decide whether to stamp ``admin_notified_at`` — we
    only mark a user as "admin has seen them" when the post actually
    landed, so a future retry can still happen.

    No-op when ``ADMIN_NOTIFY_CHAT_ID`` is unset. Never logs the chat id
    or Telegram error bodies — keeps the destination secret even on
    failures.
    """
    if not ADMIN_NOTIFY_CHAT_ID:
        return False
    try:
        chat_id = int(ADMIN_NOTIFY_CHAT_ID)
    except (TypeError, ValueError):
        print("admin notify: invalid chat id format", flush=True)
        return False
    try:
        profile = get_profile(conn, user_id) or {}
        # stream G (FIX_PLAN 3.5): only id + goal go to the channel; name,
        # @username, weight, height, age, sex stay in the admin panel.
        from lib.privacy import admin_new_user_text
        text = admin_new_user_text(profile)
        resp = send_message(chat_id, text)
        if isinstance(resp, dict) and resp.get("ok"):
            return True
        # Generic log only — no chat id, no response body.
        print("admin notify: telegram returned non-ok", flush=True)
        return False
    except Exception:
        print("admin notify: send failed", flush=True)
        return False


def handle_onboarding_text(conn, chat_id: int, user_id: int, first_name: str | None,
                           text: str, profile: dict | None) -> None:
    if profile is None:
        profile = ensure_profile_row(conn, user_id)
    step = profile.get("onboarding_step") or "awaiting_age"

    if step == "awaiting_age":
        age = _parse_int(text)
        if age is None:
            send_message(chat_id, _t("onboarding.invalid_number", profile))
            return
        from lib.age_policy import valid
        if not valid(age):
            send_message(chat_id, _t("onboarding.age_range", profile))
            return
        if age < 18:
            send_message(chat_id, _t("age.guidance", profile))
        # 2026-05: sex moved to Q1, so age (Q2) advances to weight (Q3).
        update_profile(conn, user_id, age=age, onboarding_step="awaiting_weight")
        send_message(chat_id, _t("onboarding.ask_weight", profile))

    elif step == "awaiting_sex":
        send_message(chat_id, _t("onboarding.need_button", profile), reply_markup=sex_keyboard(locale=i18n_mod.locale_of(profile)))

    elif step == "awaiting_weight":
        w = _parse_float(text)
        if w is None:
            send_message(chat_id, _t("onboarding.invalid_number", profile))
            return
        if not (30 <= w <= 300):
            send_message(chat_id, _t("onboarding.weight_range", profile))
            return
        # 2026-12-17 (owner): height and trainings-per-week are no longer
        # asked — neither fed the norm. Users already parked on those
        # steps are still handled below.
        insert_weight(conn, user_id, w, source="onboarding")
        update_profile(conn, user_id, weight_kg=w, onboarding_step="awaiting_goal")
        send_message(chat_id, _t("onboarding.ask_goal", profile),
                     reply_markup=goal_keyboard(locale=i18n_mod.locale_of(profile)))

    elif step == "awaiting_height":
        h = _parse_int(text)
        if h is None:
            send_message(chat_id, _t("onboarding.invalid_number", profile))
            return
        if not (100 <= h <= 250):
            send_message(chat_id, _t("onboarding.height_range", profile))
            return
        update_profile(conn, user_id, height_cm=h, onboarding_step="awaiting_gym")
        send_message(chat_id, _t("onboarding.ask_gym", profile), reply_markup=gym_keyboard())

    elif step == "awaiting_gym":
        send_message(chat_id, _t("onboarding.need_button", profile), reply_markup=gym_keyboard())

    elif step == "awaiting_goal":
        send_message(chat_id, _t("onboarding.need_button", profile), reply_markup=goal_keyboard(locale=i18n_mod.locale_of(profile)))

    elif step == "awaiting_target_weight":
        tw = _parse_float(text)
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
        # 2026-05: skip both `awaiting_confirm` and `awaiting_tz` —
        # auto-accept the calculated target, default tz to Kyiv, and
        # finalise immediately. Same rationale as the maintain
        # branch in the goal callback: each extra step at the finish
        # line was bouncing users.
        rec = calorie_target_from_profile(float(current_w or 70), goal, float(tw), profile.get("age"))
        update_profile(
            conn, user_id,
            target_weight_kg=float(tw),
            recommended_calorie_target=rec,
            daily_calorie_target=rec,
            tz="Europe/Kyiv",
            onboarding_step="done",
        )
        send_message(chat_id, _t("target_weight.saved", profile, target=tw))
        _finalize_onboarding(conn, chat_id, user_id, first_name)

    elif step == "awaiting_confirm":
        send_message(chat_id, _t("onboarding.need_button", profile), reply_markup=confirm_calories_keyboard(locale=i18n_mod.locale_of(profile)))

    elif step == "awaiting_custom_cal":
        cal = _parse_int(text)
        if cal is None:
            send_message(chat_id, _t("onboarding.invalid_number", profile))
            return
        if not (1000 <= cal <= 6000):
            send_message(chat_id, _t("onboarding.custom_cal_range", profile))
            return
        update_profile(
            conn, user_id,
            daily_calorie_target=cal,
            onboarding_step="awaiting_tz",
        )
        send_message(chat_id, _t("onboarding.ask_tz", profile), reply_markup=tz_keyboard(prefix="onb:tz", locale=i18n_mod.locale_of(profile)))

    elif step == "awaiting_tz":
        # User typed instead of tapping a preset — reshow the keyboard.
        send_message(chat_id, _t("onboarding.need_button", profile), reply_markup=tz_keyboard(prefix="onb:tz", locale=i18n_mod.locale_of(profile)))

    elif step == "awaiting_tz_custom":
        tz_input = text.strip()
        if tz_input.lower() in ("/cancel", "cancel"):
            update_profile(conn, user_id, onboarding_step="awaiting_tz")
            send_message(chat_id, _t("onboarding.ask_tz", profile), reply_markup=tz_keyboard(prefix="onb:tz", locale=i18n_mod.locale_of(profile)))
            return
        if not is_valid_tz(tz_input):
            send_message(chat_id, _t("onboarding.tz_invalid", profile))
            return
        update_profile(conn, user_id, tz=tz_input, onboarding_step="done")
        send_message(chat_id, _t("onboarding.tz_saved", profile, tz=tz_input))
        _finalize_onboarding(conn, chat_id, user_id, first_name)

    else:
        # Unexpected state — restart from Q1 (sex).
        reset_onboarding(conn, user_id)
        send_message(chat_id, _t("onboarding.ask_sex", profile),
                     reply_markup=sex_keyboard(locale=i18n_mod.locale_of(profile)))


def handle_onboarding_callback(conn, cb: dict) -> None:
    cb_id = cb["id"]
    data = cb["data"]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)

    # diary_v2: purpose and the questions that follow it (N1).
    # "Start over" from /profile asks the purpose again instead of the
    # old six questions.
    if data.startswith(diary_handlers.ONB_PREFIX) or (
            data == "onb:restart" and diary_handlers.enabled(user_id)):
        diary_handlers.handle_onb_callback(conn, cb)
        return

    profile = ensure_profile_row(conn, user_id)
    step = profile.get("onboarding_step") or "awaiting_age"

    # Allow restart from the profile screen regardless of step.
    # Starts at Q1 (sex) after the 2026-05 question reorder.
    if data == "onb:restart":
        answer_callback_query(cb_id, _t("toast.restart", profile))
        reset_onboarding(conn, user_id)
        send_message(chat_id, _t("onboarding.intro", profile))
        send_message(chat_id, _t("onboarding.ask_sex", profile),
                     reply_markup=sex_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # Onboarding language switcher — covers the legacy
    # `lang_confirm_keyboard` taps cached in any stuck user's chat
    # history from before the 2026-05 simplification removed that
    # step. Lang persisted, step advanced to `awaiting_sex` (or
    # kept there), intro + first question (Q1 = sex) re-sent in the
    # chosen language.
    if data.startswith("onb:lang:"):
        chosen = data.split(":", 2)[2]
        if chosen not in i18n_mod.supported_langs():
            answer_callback_query(cb_id, "?")
            return
        ack_key = "lang_confirm_saved_" + chosen
        answer_callback_query(cb_id, i18n_mod.t(ack_key, locale=chosen))
        _enter_onboarding_first_question(conn, chat_id, user_id, chosen)
        return

    if data.startswith("onb:sex:"):
        if step != "awaiting_sex":
            answer_callback_query(cb_id, _t("toast.already_answered", profile))
            return
        sex = data.split(":", 2)[2]
        if sex not in ("male", "female"):
            answer_callback_query(cb_id, _t("toast.invalid", profile))
            return
        # 2026-12-17 (owner): the basic survey is sex → weight → goal. Age
        # and the target weight moved to the extended onboarding
        # (lib/routine.py), so the first photo comes sooner.
        update_profile(conn, user_id, sex=sex, onboarding_step="awaiting_weight")
        answer_callback_query(cb_id, _t("toast.saved", profile))
        send_message(chat_id, _t("onboarding.ask_weight", profile))
        return

    if data.startswith("onb:gym:"):
        if step != "awaiting_gym":
            answer_callback_query(cb_id, _t("toast.already_answered", profile))
            return
        freq = data.split(":", 2)[2]
        if freq not in _VALID_GYM_FREQ:
            answer_callback_query(cb_id, _t("toast.invalid", profile))
            return
        update_profile(conn, user_id, gym_per_week=freq, onboarding_step="awaiting_goal")
        answer_callback_query(cb_id, _t("toast.saved", profile))
        send_message(chat_id, _t("onboarding.ask_goal", profile), reply_markup=goal_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if data.startswith("onb:goal:"):
        if step != "awaiting_goal":
            answer_callback_query(cb_id, _t("toast.already_answered", profile))
            return
        goal = data.split(":", 2)[2]
        if goal not in _VALID_GOALS:
            answer_callback_query(cb_id, _t("toast.invalid", profile))
            return
        updated = get_profile(conn, user_id) or {}
        if not updated.get("weight_kg"):
            reset_onboarding(conn, user_id)
            answer_callback_query(cb_id, _t("toast.something_wrong", profile))
            # Restart from Q1 (sex) after the 2026-05 question reorder.
            send_message(chat_id, _t("onboarding.ask_sex", profile),
                         reply_markup=sex_keyboard(locale=i18n_mod.locale_of(profile)))
            return

        # 2026-12-17 (owner): lose / gain no longer stop for a target weight
        # here — it is asked in the extended onboarding or set in /goals.
        # (Users already parked on awaiting_target_weight are still handled
        # in handle_onboarding_text.)

        # maintain → compute target, default tz to Kyiv, finalise
        # immediately. 2026-05: removed both the `awaiting_confirm`
        # review screen AND the `awaiting_tz` picker because each
        # was bouncing users at the finish line. Defaults are good
        # enough; the user can change timezone via /profile or the
        # daily_calorie_target via the same screen later.
        rec = calorie_target_from_profile(float(updated["weight_kg"]), goal, age=updated.get("age"))
        update_profile(
            conn, user_id,
            goal=goal,
            target_weight_kg=None,
            recommended_calorie_target=rec,
            daily_calorie_target=rec,
            tz="Europe/Kyiv",
            onboarding_step="done",
        )
        answer_callback_query(cb_id, _t("toast.saved", profile))
        _finalize_onboarding(conn, chat_id, user_id, first_name)
        return

    if data == "onb:cal:accept":
        if step != "awaiting_confirm":
            answer_callback_query(cb_id, _t("toast.already_accepted", profile))
            return
        profile_after = get_profile(conn, user_id) or {}
        rec = profile_after.get("recommended_calorie_target") or 2000
        update_profile(
            conn, user_id,
            daily_calorie_target=rec,
            onboarding_step="awaiting_tz",
        )
        answer_callback_query(cb_id, _t("toast.accepted", profile))
        send_message(chat_id, _t("onboarding.ask_tz", profile), reply_markup=tz_keyboard(prefix="onb:tz", locale=i18n_mod.locale_of(profile)))
        return

    if data.startswith("onb:tz:"):
        if step != "awaiting_tz":
            answer_callback_query(cb_id, _t("toast.already_answered", profile))
            return
        tz_value = data.split(":", 2)[2]
        if tz_value == "custom":
            update_profile(conn, user_id, onboarding_step="awaiting_tz_custom")
            answer_callback_query(cb_id, _t("toast.waiting_zone", profile))
            send_message(chat_id, _t("onboarding.tz_custom_prompt", profile))
            return
        if not is_valid_tz(tz_value):
            answer_callback_query(cb_id, _t("toast.unknown_zone", profile))
            return
        update_profile(conn, user_id, tz=tz_value, onboarding_step="done")
        answer_callback_query(cb_id, _t("toast.saved_check", profile))
        send_message(chat_id, _t("onboarding.tz_saved", profile, tz=tz_value))
        _finalize_onboarding(conn, chat_id, user_id, first_name)
        return

    if data == "onb:cal:custom":
        if step != "awaiting_confirm":
            answer_callback_query(cb_id, _t("toast.already_accepted", profile))
            return
        update_profile(conn, user_id, onboarding_step="awaiting_custom_cal")
        answer_callback_query(cb_id, _t("toast.waiting_number", profile))
        send_message(chat_id, _t("onboarding.custom_cal_prompt", profile))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))
