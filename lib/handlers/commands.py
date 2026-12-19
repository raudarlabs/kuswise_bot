"""Slash-command dispatcher (handle_command).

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
    format_day_plain,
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
    _TEXT_INPUT_STATES,
    _t,
)
from lib.handlers.profile import (  # noqa: F401
    _send_health_menu,
)
from lib.handlers.ask import (  # noqa: F401
    handle_ask,
)
from lib.handlers.plan import (  # noqa: F401
    _run_suggest_meal,
)
from lib import diary as diary_mod
from lib.handlers import diary as diary_handlers



# ---------- Commands ----------

def handle_command(conn, message: dict, text: str, first_name: str | None, profile: dict) -> None:
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]

    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    args = parts[1:]

    cal_target = (profile or {}).get("daily_calorie_target") or 2000

    # Any slash command exits the active /ask thread (handle_ask itself
    # re-sets the state if the user reopens the thread). Without this,
    # /today / /water / /profile mid-thread would silently leave the
    # FSM in 'ask_thread' and the next plain text would re-enter chat.
    if cmd != "/ask" and (profile or {}).get("awaiting_input_type") == "ask_thread":
        set_awaiting_input(conn, user_id, None)

    # `/skip` is advertised by the weekly weight check-in prompt
    # ("Or /skip to skip this week"). That command link persists in
    # chat history, so the user can tap it long after the prompt —
    # including after the 'weight' state was already cleared (e.g. they
    # logged a meal, which abandons the prompt). It must ALWAYS resolve
    # gracefully, never fall through to errors.unknown_command.
    #   - while the weight branch in process_update is active, '/skip'
    #     is caught THERE (routes to handle_weight_input) and never
    #     reaches here;
    #   - otherwise (stale link / state already cleared) we land here:
    #     clear any lingering text-input prompt and acknowledge.
    # (Scar 5.10.)
    if cmd == "/skip":
        if (profile or {}).get("awaiting_input_type") in _TEXT_INPUT_STATES:
            set_awaiting_input(conn, user_id, None)
        send_message(
            chat_id,
            _t("weight.checkin_skipped", profile),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    # stream D: /premium, /paysupport (lib/handlers/payments.py); False while
    # the `billing` flag is off, so the command stays "unknown".
    if cmd in ("/premium", "/paysupport"):
        from lib.handlers import payments as _payments
        if _payments.handle_command(conn, message, cmd, profile):
            return

    # stream H: /memory "what I know about you"; False while the `memory`
    # flag is off, so the command stays "unknown".
    if cmd == "/memory":
        from lib.handlers.ask import handle_memory_command
        if handle_memory_command(conn, message, args, profile):
            return

    # stream I: /report (link for a trainer / doctor); False while the
    # `insights` flag is off, so stream E's stub below still answers.
    if cmd == "/report":
        from lib.handlers.insights import handle_report_command
        if handle_report_command(conn, message, profile):
            return

    v2 = diary_mod.enabled(user_id)

    if cmd == "/help":
        help_text = _t("diary_e.help", profile) if v2 else help_message(i18n_mod.locale_of(profile))
        send_message(chat_id, help_text, reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/profile":
        kb = profile_edit_keyboard(locale=i18n_mod.locale_of(profile))
        if v2:
            # diary_v2: "why I use KusWise" can be changed later (N1).
            kb = {"inline_keyboard": [
                [{"text": _t("diary_e.btn_change_purpose", profile),
                  "callback_data": f"{diary_handlers.ONB_PREFIX}repurpose"}],
            ] + list(kb.get("inline_keyboard") or [])}
        # Meal drafts: quick logging on / off (lib/meal_drafts.py).
        if v2:
            try:
                kb = {"inline_keyboard": list(kb.get("inline_keyboard") or [])
                      + [[diary_handlers.quick_log_button(conn, user_id, i18n_mod.locale_of(profile))]]}
            except Exception as exc:
                error("profile_quick_log_button_failed", exc=exc, user_id=user_id)
        # stream F: wellbeing question and assistant tone settings.
        try:
            from lib import wellbeing as _wb
            if _wb.is_enabled(user_id):
                from lib.handlers.wellbeing import profile_button
                kb = {"inline_keyboard": list(kb.get("inline_keyboard") or []) + [[profile_button(profile)]]}
        except Exception as exc:
            error("profile_wellbeing_button_failed", exc=exc, user_id=user_id)
        # Training days: shown in the card, changed with one button.
        training_days = None
        try:
            from lib import targets as _targets
            from lib.handlers import training as _training
            training_days = _targets.get_days(conn, user_id)
            kb = {"inline_keyboard": list(kb.get("inline_keyboard") or [])
                  + [[_training.profile_button(i18n_mod.locale_of(profile))]]}
        except Exception as exc:
            error("profile_training_failed", exc=exc, user_id=user_id)
        try:
            from lib import routine as _rt
            if _rt.enabled(user_id):
                from lib.handlers import routine as _routine
                kb = {"inline_keyboard": list(kb.get("inline_keyboard") or [])
                      + [[_routine.profile_button(i18n_mod.locale_of(profile))]]}
        except Exception as exc:
            error("profile_routine_button_failed", exc=exc, user_id=user_id)
        send_message(chat_id, format_profile(profile, locale=i18n_mod.locale_of(profile),
                                             training_days=training_days), reply_markup=kb)
        return

    if cmd == "/today" or cmd == "/meals":
        # Combined view (formerly split between /meals and /today): the
        # user gets today's meal list (with per-meal edit/delete inline
        # buttons) followed by the rich progress card (calorie bar,
        # macros, streak, quip). `/meals` stays as a typed alias for
        # backwards compat and slash-menu autocomplete.
        log = get_today_log(conn, user_id)
        meals = get_meals_for_day(conn, user_id, log["date"])
        if v2 and not diary_mod.shows_calorie_target(diary_mod.get_prefs(conn, user_id), profile):
            # diary_v2, purpose not about weight: the day without a
            # calorie target (calories are the engine, not the headline).
            locale = i18n_mod.locale_of(profile)
            body = format_day_plain(log, locale=locale)
            if meals:
                body = format_meals_list(meals, locale=locale) + "\n\n" + body
            send_message(chat_id, body, reply_markup=meals_list_keyboard(meals, locale=locale)
                         if meals else main_menu_keyboard(locale=locale))
            return
        streak_row = None
        try:
            streak_row = get_streak(conn, user_id)
        except Exception as _streak_exc:  # don't block the view on streak issues
            error("streak_fetch_failed", exc=_streak_exc, user_id=user_id)

        # Training day: a higher norm and a one-tap switch for this date.
        locale = i18n_mod.locale_of(profile)
        day_targets, training_row = None, None
        try:
            from lib import targets as _targets
            from lib.handlers import training as _training
            day_targets = _targets.for_day(conn, user_id, profile, log["date"], cal_target)
            training_row = _training.today_row(conn, user_id, profile, log["date"], locale)
        except Exception as exc:
            error("today_training_failed", exc=exc, user_id=user_id)
        progress_card = format_today_progress(
            log, cal_target, first_name, profile=profile, streak=streak_row,
            day_targets=day_targets,
        )
        if meals:
            # Build meal list WITHOUT the compact daily-totals header —
            # the progress card below already covers that ground in
            # richer detail, so omitting the args avoids a duplicate.
            meal_list = format_meals_list(meals, locale=locale)
            macros = macro_gram_targets_from_profile(
                (profile or {}).get("weight_kg"),
                (profile or {}).get("goal") or "maintain",
                (profile or {}).get("target_weight_kg"),
                (profile or {}).get("age"),
            )
            # The meals list keyboard powers per-meal edit/delete from
            # inside this combined message, matching the old /meals UX.
            send_message(
                chat_id,
                meal_list + "\n\n" + progress_card,
                reply_markup={"inline_keyboard": list(
                    meals_list_keyboard(meals, locale=locale).get("inline_keyboard") or [])
                    + ([training_row] if training_row else [])},
            )
        else:
            # No meals yet today — show just the progress card with the
            # persistent reply keyboard for quick navigation elsewhere.
            send_message(
                chat_id,
                progress_card,
                reply_markup=({"inline_keyboard": [training_row]} if training_row
                              else main_menu_keyboard(locale=locale)),
            )
        return

    if cmd == "/streak":
        try:
            streak_row = get_streak(conn, user_id)
        except Exception as _streak_exc:
            error("streak_fetch_failed", exc=_streak_exc, user_id=user_id)
            streak_row = None
        send_message(
            chat_id,
            format_streak_summary(streak_row, first_name, locale=i18n_mod.locale_of(profile)),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    # F-8: open the barcode scanner Mini App.
    if cmd == "/scan":
        send_message(
            chat_id,
            _t("barcode.scan_intro", profile),
            reply_markup=scanner_inline_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    # F-9: restaurant menu OCR — set state + ask for a photo.
    if cmd == "/menu":
        set_awaiting_input(conn, user_id, "menu_photo")
        send_message(chat_id, _t("menu.prompt_intro", profile), reply_markup=cancel_only_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # F-10: 3-day meal plan — ask the user for optional pantry items first.
    if cmd == "/plan":
        set_awaiting_input(conn, user_id, "plan_pantry")
        send_message(chat_id, _t("plan.intro", profile), reply_markup=plan_pantry_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    # F-12: shareable PNG recap card on demand.
    if cmd == "/recap":
        from lib.summary import hide_numbers
        if hide_numbers(conn, profile):
            send_message(chat_id, _t("recap.no_numbers", profile),
                         reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return
        try:
            png, caption = recap_mod.build_user_recap(conn, user_id, profile, first_name)
        except Exception as e:
            error("recap_build_failed", exc=e, user_id=user_id)
            send_message(chat_id, _t("errors.recap_render_failed", profile),
                         reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return
        resp = send_photo(chat_id, png, caption=caption)
        if not resp.get("ok"):
            error("recap_send_failed", user_id=user_id, response=resp)
            send_message(chat_id, _t("errors.recap_send_failed", profile))
        return

    # F-7: user's learned food aliases (read-only view; auto-built from accepted meals).
    if cmd == "/aliases":
        try:
            aliases = personalization_mod.recent_aliases(conn, user_id, limit=20)
        except Exception as _ax:
            error("aliases_fetch_failed", exc=_ax, user_id=user_id)
            aliases = []
        send_message(
            chat_id,
            format_aliases(aliases, first_name, locale=i18n_mod.locale_of(profile)),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    # F-5: dedicated goals view + weekly-delta editor.
    if cmd == "/goals":
        if not profile:
            send_message(chat_id, _t("goals.no_profile", profile))
            return
        projection = goals_mod.projection_for_profile(profile)
        # Compute actual weekly delta from recent weight history (best-effort).
        actual = None
        status = None
        try:
            history = get_weight_history(conn, user_id, limit=20)
            actual = goals_mod.actual_weekly_delta(history, window_weeks=4)
            if actual is not None:
                status = goals_mod.classify_actual_vs_target(
                    actual, projection.weekly_delta_kg
                )
        except Exception as _gx:  # never block /goals on history fetch
            error("goals_history_failed", exc=_gx, user_id=user_id)
        send_message(
            chat_id,
            format_goals(profile, projection, actual_weekly_delta=actual,
                         status=status, first_name=first_name,
                         locale=i18n_mod.locale_of(profile)),
            reply_markup=goals_edit_keyboard(
                has_target=bool(profile.get("target_weight_kg")),
                has_delta=profile.get("weekly_delta_kg") is not None,
                locale=i18n_mod.locale_of(profile),
            ),
        )
        return

    if cmd == "/yesterday":
        from datetime import timedelta
        y = (now_user(profile) - timedelta(days=1)).strftime("%Y-%m-%d")
        log = get_log_for_date(conn, user_id, y)
        meals = get_meals_for_day(conn, user_id, y)
        y_targets = None
        try:
            from lib import targets as _targets
            y_targets = _targets.for_day(conn, user_id, profile, y, cal_target)
        except Exception as exc:
            error("yesterday_training_failed", exc=exc, user_id=user_id)
        send_message(chat_id, format_yesterday(log, meals, cal_target, first_name, profile=profile,
                                               day_targets=y_targets), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/history":
        rows = get_history(conn, user_id, days=7)
        send_message(chat_id, format_history(rows, cal_target, locale=i18n_mod.locale_of(profile)), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/history_detail":
        if not args:
            send_message(chat_id, _t("prompts.history_usage", profile))
            return
        date = args[0]
        meals = get_meals_for_day(conn, user_id, date)
        send_message(chat_id, format_day_detail(date, meals, locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/suggest_meal":
        _run_suggest_meal(conn, chat_id, user_id, profile, pantry="", extra_hint="")
        return

    if cmd == "/ask":
        question = " ".join(args).strip()
        if question:
            handle_ask(conn, user_id, chat_id, question, profile)
        else:
            from lib.handlers.common import ask_prompt_text
            send_message(
                chat_id,
                ask_prompt_text(user_id, profile),
                reply_markup={"force_reply": True, "selective": True},
            )
        return

    if cmd == "/fav":
        meals = get_favorites(conn, user_id)
        locale = i18n_mod.locale_of(profile)
        if not meals:
            send_message(chat_id, _t("favorite.empty_list", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return
        lines = [_t("favorite.title", profile), ""] + [f"• {format_meal_list_entry(m, locale=locale)}" for m in meals[:20]]
        lines.append("")
        lines.append(_t("favorite.relog_hint", profile))
        send_message(chat_id, "\n".join(lines), reply_markup=recent_meals_keyboard(meals, variant="fav", locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/recent":
        meals = get_recent_meals(conn, user_id, limit=10)
        locale = i18n_mod.locale_of(profile)
        if not meals:
            send_message(chat_id, _t("favorite.recent_empty_list", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
            return
        lines = [_t("favorite.recent_title", profile), ""] + [f"• {format_meal_list_entry(m, locale=locale)}" for m in meals]
        lines.append("")
        lines.append(_t("favorite.recent_relog_hint", profile))
        send_message(chat_id, "\n".join(lines), reply_markup=recent_meals_keyboard(meals, variant="recent", locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/timezone":
        if not profile_is_complete(profile):
            send_message(chat_id, _t("timezone.not_onboarded", profile))
            return
        cur = (profile or {}).get("tz") or "Europe/Kyiv"
        send_message(
            chat_id,
            _t("timezone.prompt", profile, current=cur),
            reply_markup=tz_keyboard(prefix="tz:set", locale=i18n_mod.locale_of(profile)),
        )
        return

    if cmd == "/health":
        if not profile_is_complete(profile):
            send_message(chat_id, _t("health.not_onboarded", profile))
            return
        _send_health_menu(conn, chat_id, user_id)
        return

    if cmd == "/language":
        lang = (profile or {}).get("lang") or "en"
        if not profile_is_complete(profile):
            send_message(chat_id, i18n_mod.t("language_not_onboarded", locale=lang))
            return
        cur_label = i18n_mod.t(f"lang_label_{lang}", locale=lang)
        send_message(
            chat_id,
            i18n_mod.t("language_prompt", locale=lang, current=cur_label),
            reply_markup=language_keyboard(),
        )
        return

    if cmd == "/water":
        total = get_water_today(conn, user_id)
        target = get_water_target(conn, user_id)
        send_message(chat_id, format_water(total, target, locale=i18n_mod.locale_of(profile)), reply_markup=water_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if cmd == "/quiet":
        # Clear any in-flight free-text input so /quiet can't strand the user.
        if (profile or {}).get("awaiting_input_type"):
            set_awaiting_input(conn, user_id, None)
        currently_off = bool((profile or {}).get("nudge_optout"))
        set_nudge_optout(conn, user_id, not currently_off)
        key = "nudge.opted_in" if currently_off else "nudge.opted_out"
        send_message(
            chat_id,
            _t(key, profile),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return

    if cmd == "/routine":
        # Daily routine and reminders (flag `routine`). A global command: it
        # is advertised inside messages, so the link must always resolve.
        if (profile or {}).get("awaiting_input_type"):
            set_awaiting_input(conn, user_id, None)
        from lib.handlers import routine as _routine
        _routine.send_card(conn, chat_id, user_id, profile)
        return

    if cmd == "/ai":
        # Combined AI helper. Sets transient FSM state so the smart-intent
        # text/voice classifier can fire if the user types instead of tapping.
        set_awaiting_input(conn, user_id, "ai_menu")
        ai_kb = ai_menu_keyboard(locale=i18n_mod.locale_of(profile))
        try:
            from lib import routine as _rt
            if _rt.enabled(user_id):
                from lib.handlers import routine as _routine
                rows = list(ai_kb.get("inline_keyboard") or [])
                # above "cancel": the extended onboarding lives in Ask AI
                rows.insert(max(0, len(rows) - 1), [_routine.start_button(i18n_mod.locale_of(profile))])
                ai_kb = {"inline_keyboard": rows}
        except Exception as exc:
            error("ai_menu_routine_button_failed", exc=exc, user_id=user_id)
        send_message(
            chat_id,
            _t("ai_menu.title", profile),
            reply_markup=ai_kb,
        )
        return

    if cmd == "/ask_new":
        n = clear_chat_history(conn, user_id)
        if (profile or {}).get("awaiting_input_type") == "ask_thread":
            set_awaiting_input(conn, user_id, None)
        key = "ask.thread_cleared" if n > 0 else "ask.thread_already_empty"
        send_message(chat_id, _t(key, profile))
        return

    if cmd == "/recipes":
        rows = list_recipes(conn, user_id, limit=20)
        locale = i18n_mod.locale_of(profile)
        if not rows:
            send_message(chat_id, _t("recipes.empty", profile))
            return
        header = _t("recipes.header", profile, n=len(rows))
        lines = [header]
        kb_rows: list[list[dict]] = []
        for i, r in enumerate(rows, 1):
            when = (r["created_at"] or "")[:10]  # YYYY-MM-DD
            first_line = (r["body"] or "").strip().splitlines()[0] if r["body"] else ""
            preview = first_line[:80]
            lines.append(f"{i}. <i>{_html.escape(when, quote=False)}</i> — {_html.escape(preview, quote=False)}")
            kb_rows.append([
                {"text": _t("recipes.show_full_n", profile, n=i),
                 "callback_data": f"rec:show:{r['id']}"},
                {"text": i18n_mod.t("inline_button.delete_n", locale=locale, n=i),
                 "callback_data": f"rec:del:{r['id']}"},
            ])
        send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": kb_rows})
        return

    # diary_v2 menu (3.8): /report (stream I) and /premium (stream D) are
    # in the 8-command menu before their handlers exist. Their own blocks,
    # placed earlier in this function when they land, take precedence.
    if cmd in ("/report", "/premium"):
        diary_handlers.stub_command(chat_id, cmd, profile)
        return

    send_message(chat_id, _t("errors.unknown_command", profile))
