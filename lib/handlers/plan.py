"""/plan, fridge/pantry photos, /suggest_meal, AI and recipes menus.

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
    _send_analysis_preview,
    _t,
)

from lib.quotas import photo_too_large  # noqa: E402  stream C
from lib.security import MAX_SAVED_RECIPES, trim_list  # noqa: E402  stream C


def handle_ai_menu_callback(conn, cb: dict, profile: dict) -> None:
    """Combined-AI-helper chooser. Routes to existing /ask, /suggest_meal,
    or fridge-mode handlers — no new flows underneath."""
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb.get("data", "")

    # Always clear the transient ai_menu FSM state so the smart-intent
    # text/voice classifier doesn't fire on the user's next message
    # after they've explicitly picked a branch.
    if (profile or {}).get("awaiting_input_type") == "ai_menu":
        set_awaiting_input(conn, user_id, None)

    if data == "ai:cancel":
        answer_callback_query(cb_id, _t("toast.cancelled", profile))
        return

    if data == "ai:ask":
        answer_callback_query(cb_id)
        from lib.handlers.common import ask_prompt_text
        send_message(
            chat_id,
            ask_prompt_text((cb.get("from") or {}).get("id"), profile),
            reply_markup={"force_reply": True, "selective": True},
        )
        return

    if data == "ai:suggest":
        answer_callback_query(cb_id)
        start_cook_chat(conn, chat_id, user_id, profile)
        return

    if data == "ai:fridge":
        answer_callback_query(cb_id, _t("toast.waiting_pantry", profile))
        set_awaiting_input(conn, user_id, "fridge_ingredients")
        send_message(chat_id, _t("fridge.prompt", profile))
        return

    answer_callback_query(cb_id)


def handle_recipes_callback(conn, cb: dict, profile: dict) -> None:
    """Saved-recipes browser callbacks: rec:show:<id> and rec:del:<id>."""
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb.get("data", "")

    if data.startswith("rec:show:"):
        try:
            rec_id = int(data.split(":", 2)[2])
        except (ValueError, IndexError):
            answer_callback_query(cb_id, _t("toast.unknown_action", profile))
            return
        rec = get_recipe(conn, user_id, rec_id)
        if not rec:
            answer_callback_query(cb_id, _t("toast.unknown_action", profile))
            return
        answer_callback_query(cb_id)
        send_message(chat_id, _html.escape(rec["body"] or "", quote=False))
        return

    if data.startswith("rec:del:"):
        try:
            rec_id = int(data.split(":", 2)[2])
        except (ValueError, IndexError):
            answer_callback_query(cb_id, _t("toast.unknown_action", profile))
            return
        ok = delete_recipe(conn, user_id, rec_id)
        if ok:
            answer_callback_query(cb_id, _t("toast.cleared", profile))
        else:
            answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return

    answer_callback_query(cb_id)


# ---------- F-10: 3-day meal plans ----------

def _build_and_send_plan(
    conn,
    chat_id: int,
    user_id: int,
    profile: dict,
    pantry: str,
) -> None:
    """Generate a plan, persist it, send the day-1 message + day keyboard.

    Pulled out so both ``handle_plan_pantry_input`` (typed list) and the
    "Skip list" callback can share the heavy lifting.
    """
    if not _enforce_quota(conn, chat_id, user_id, "plan_generate"):
        set_awaiting_input(conn, user_id, None)
        return

    set_awaiting_input(conn, user_id, None)
    send_message(chat_id, _t("plan.generating", profile))

    from lib import targets as targets_mod
    cal_target = targets_mod.norm(profile) or 2000
    weight_kg = profile.get("weight_kg")
    goal = profile.get("goal") or "maintain"
    if targets_mod.manual_macros(profile):
        macros = targets_mod.manual_macros(profile)
    elif weight_kg:
        macros = macro_gram_targets_from_profile(weight_kg, goal, profile.get("target_weight_kg"), profile.get("age"))
    else:
        macros = macro_gram_targets(cal_target)

    today_log = get_today_log(conn, user_id) or {}
    remaining = {
        "calories": max(0, cal_target           - int(today_log.get("calories", 0))),
        "protein":  max(0, int(macros["protein"]) - int(today_log.get("protein", 0))),
        "fat":      max(0, int(macros["fat"])     - int(today_log.get("fat", 0))),
        "carbs":    max(0, int(macros["carbs"])   - int(today_log.get("carbs", 0))),
    }
    from lib.health import prompt_addendum
    health_ctx = prompt_addendum(conn, user_id)

    try:
        plan = _k_generate_plan(  # stream K: priced plan + budget when the flag is on
            conn, chat_id, user_id, profile,
            cal_target=cal_target,
            p_target=int(macros["protein"]),
            c_target=int(macros["carbs"]),
            f_target=int(macros["fat"]),
            remaining=remaining,
            goal=goal,
            pantry=pantry,
            health_addendum=health_ctx,
            language=language_for_locale(i18n_mod.locale_of(profile)),
        )
    except Exception as e:
        error("plan_generate_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("plan.failed", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    try:
        plan_id = save_meal_plan(conn, user_id, plan)
    except Exception as e:
        error("plan_save_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("plan.failed", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    from lib import quota_ledger
    quota_ledger.settle(conn, "success")
    _send_plan_day(chat_id, plan_id, plan, day_idx=0, locale=i18n_mod.locale_of(profile))


def _send_plan_day(chat_id: int, plan_id: int, plan: dict, day_idx: int, locale: str = "en") -> None:
    """Render one day of a saved plan + the per-day inline keyboard."""
    days = plan.get("days") or []
    if day_idx < 0 or day_idx >= len(days):
        return
    day = days[day_idx]
    body = format_meal_plan_day(day, day_idx, locale)
    if day_idx == 0 and plan.get("notes"):
        body = i18n_mod.t("plan.header_notes", locale, notes=plan["notes"]) + body
    # The `locale` parameter is already in scope; the previous code referenced
    # an undefined `profile` here which crashed every /plan day render with
    # NameError. Use the parameter directly.
    keyboard = plan_day_keyboard(plan_id, day_idx, day, locale=locale)
    if plan.get("cost"):  # stream K: priced plan (flag image_router)
        body, keyboard = _k_cost_and_budget(plan_id, plan, body, keyboard, locale)
    send_message(chat_id, body, reply_markup=keyboard)


def handle_plan_pantry_input(
    conn,
    chat_id: int,
    user_id: int,
    text: str,
    profile: dict,
) -> None:
    """Capture optional pantry list and trigger plan generation."""
    cleaned = text.strip()
    if cleaned.lower() in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    if len(cleaned) > 200:
        send_message(chat_id, _t("plan.pantry_too_long", profile))
        return
    set_awaiting_input(conn, user_id, None)  # stream C (FIX_PLAN 2.1)
    _build_and_send_plan(conn, chat_id, user_id, profile, pantry=cleaned)


def handle_plan_callback(conn, cb: dict, profile: dict) -> None:
    """F-10: callbacks under /plan and per-day messages.

    Shapes:
        plan:nopantry                — "skip pantry list, just generate"
        plan:cancel                  — close
        plan:view:<plan_id>:<day>    — paginate to a different day
        plan:log:<plan_id>:<day>:<slot> — add a slot's meal to today's log
    """
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb["data"]

    if data == "plan:cancel":
        answer_callback_query(cb_id, _t("toast.closed", profile))
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return

    if data == "plan:nopantry":
        answer_callback_query(cb_id, _t("toast.preparing", profile))
        _build_and_send_plan(conn, chat_id, user_id, profile, pantry="")
        return

    if data.startswith(("plan:bud:", "plan:bset:")):  # stream K: budget mode
        _k_budget_callback(conn, cb, profile)
        return

    parts = data.split(":")
    # Both view + log forms have plan_id at index 2 and day at index 3.
    if len(parts) < 4:
        answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return

    try:
        plan_id = int(parts[2])
        day_idx = int(parts[3])
    except ValueError:
        answer_callback_query(cb_id, _t("toast.unknown_action", profile))
        return

    plan = get_meal_plan(conn, plan_id, user_id)
    if not plan:
        answer_callback_query(cb_id)
        send_message(chat_id, _t("plan.failed", profile))
        return

    if data.startswith("plan:view:"):
        answer_callback_query(cb_id)
        _send_plan_day(chat_id, plan_id, plan, day_idx, locale=i18n_mod.locale_of(profile))
        return

    if data.startswith("plan:log:"):
        if len(parts) < 5:
            answer_callback_query(cb_id, _t("toast.error", profile))
            return
        slot_key = parts[4]
        days = plan.get("days") or []
        if day_idx < 0 or day_idx >= len(days):
            answer_callback_query(cb_id, _t("toast.out_of_range", profile))
            return
        slot = (days[day_idx].get("slots") or {}).get(slot_key)
        if not slot:
            answer_callback_query(cb_id, _t("toast.meal_type_unavailable", profile))
            return
        answer_callback_query(cb_id, f"➕ {slot.get('name', '')[:32]}")
        analysis = mealplan_mod.slot_to_analysis(slot)
        meal_type = slot_key  # planner slots match the meal_type enum exactly
        # Route through standard preview so the user can ✏️ edit / 🔄 recalc
        # before commiting.
        _send_analysis_preview(
            conn, chat_id, user_id, meal_type, analysis,
            photo_file_id=None,
            text_description=slot.get("name", ""),
            raw="",
        )
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


# ---------- F-11: /suggest_meal extensions (fridge + variation) ----------

def suggest_text(conn, user_id: int, profile: dict, pantry: str = "",
                 extra_hint: str = "", user_hint: str = "") -> str | None:
    """The recipe idea as plain text (quota already spent); None = failed.
    Shared by the chat and the app API (lib/app_api.py), so every path gets
    the same context: today's targets with a training day, the routine slot
    and interview facts, the health profile (one consent policy) and the
    no-numbers mode. ``user_hint`` is the user's own words (untrusted)."""
    from lib import routine
    from lib import targets as targets_mod
    from lib.health import prompt_addendum
    from lib.summary import hide_numbers
    log = get_today_log(conn, user_id)
    meals = get_meals_for_day(conn, user_id, log["date"])
    if not extra_hint.startswith("Suggest a") and routine.enabled(user_id):
        try:
            extra_hint = (routine.suggest_hint(conn, user_id, profile) + " " + extra_hint).strip()
        except Exception as exc:
            error("suggest_routine_hint_failed", exc=exc, user_id=user_id)
            conn.rollback()
    from lib import about, flags
    if flags.is_enabled("memory", user_id):
        # After the routine's "Suggest a <slot>." (suggest_meal reads it first).
        extra_hint = (extra_hint + " " + about.hint(conn, user_id)).strip()
    try:
        return suggest_meal(
            log, meals, targets_mod.profile_for_day(conn, user_id, profile),
            pantry=pantry,
            extra_hint=extra_hint,
            user_hint=user_hint,
            health_addendum=prompt_addendum(conn, user_id),
            language=language_for_locale(i18n_mod.locale_of(profile)),
            no_numbers=hide_numbers(conn, profile),
        ) or ""
    except Exception as e:
        print("suggest error:", e, flush=True)
        return None


def start_cook_chat(conn, chat_id: int, user_id: int, profile: dict) -> None:
    """The meal idea starts as a chat: Kus asks what food is at home and
    the reply (text or voice) gets a recipe from it (lib/cook.py)."""
    from lib import cook
    text = cook.start(conn, user_id, profile)
    set_awaiting_input(conn, user_id, "ask_thread")
    send_message(chat_id, _html.escape(text, quote=False),
                 reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))


def _run_suggest_meal(
    conn,
    chat_id: int,
    user_id: int,
    profile: dict,
    pantry: str = "",
    extra_hint: str = "",
    user_hint: str = "",
) -> None:
    """Shared body for /suggest_meal, the fridge handler, and "different version".

    Always reuses the existing ``suggest`` quota counter — fridge / variation
    are not separate buckets to keep the cost surface predictable.
    """
    if not _enforce_quota(conn, chat_id, user_id, "suggest"):
        return
    send_message(chat_id, _t("suggest.thinking", profile))
    recipe = suggest_text(conn, user_id, profile, pantry=pantry, extra_hint=extra_hint,
                          user_hint=user_hint)
    if not (recipe or "").strip():
        send_message(chat_id, _t("suggest.failed", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    # FIX_PLAN 1.5: model text is plain text; escape it for parse_mode=HTML.
    from lib import quota_ledger
    quota_ledger.settle(conn, "success")
    send_message(chat_id, _html.escape(recipe or "", quote=False),
                 reply_markup=suggest_followup_keyboard(locale=i18n_mod.locale_of(profile),
                                                        from_pantry=bool(pantry.strip())))


def handle_fridge_input(
    conn,
    chat_id: int,
    user_id: int,
    text: str,
    profile: dict,
) -> None:
    """F-11: user typed their fridge ingredients — generate a recipe with them."""
    cleaned = text.strip()
    if cleaned.lower() in ("/skip", "skip", "/cancel", "cancel"):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("meals_mgmt.cancelled", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    if len(cleaned) > 300:
        send_message(chat_id, _t("fridge.too_long", profile))
        return
    set_awaiting_input(conn, user_id, None)
    _run_suggest_meal(conn, chat_id, user_id, profile, pantry=cleaned, extra_hint="")


def _handle_pantry_photo(
    conn,
    message: dict,
    profile: dict,
    delegate,
) -> None:
    """Shared body for fridge / plan pantry photo OCR.

    Quota (stream C, FIX_PLAN 2.1): the vision call has its own
    ``pantry_photo`` counter, checked before the file is downloaded; the
    delegate then runs its own ``suggest`` / ``plan_generate`` counter.
    Every early exit clears the awaiting state so the user is never stuck
    in pantry-input mode.
    """
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    photos = message.get("photo") or []
    largest = photos[-1] if photos else {}
    file_id = largest.get("file_id")
    if not file_id:
        return
    if photo_too_large(largest, require_size=True):
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("errors.photo_too_large", profile))
        return
    if not _enforce_quota(conn, chat_id, user_id, "pantry_photo"):
        set_awaiting_input(conn, user_id, None)
        return
    send_chat_action(chat_id, "typing")
    try:
        image_bytes = get_file_bytes(file_id)
    except Exception as e:
        print("pantry photo getFile error:", e, flush=True)
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("errors.photo_analysis_failed", profile))
        return
    try:
        pantry = extract_pantry_from_photo(
            image_bytes,
            language=language_for_locale(i18n_mod.locale_of(profile)),
        )
    except Exception as e:
        print("pantry photo OCR error:", e, flush=True)
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("errors.photo_analysis_failed", profile))
        return
    if not pantry or len(pantry.strip()) < 2:
        # Clear FSM so the user isn't stuck in pantry-input mode after a
        # bad photo; main_menu_keyboard surfaces the standard buttons again.
        set_awaiting_input(conn, user_id, None)
        send_message(
            chat_id,
            _t("pantry.photo_no_food", profile),
            reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)),
        )
        return
    # The typed-list handlers cap length (200 / 300 chars) and would refuse
    # a long OCR list without clearing the state — trim it to fit.
    pantry = trim_list(pantry, 200)
    # Echo the extracted list so the user has feedback before the recipe /
    # plan response lands. If they spot an error, /cancel mid-flow has no
    # effect (delegate already cleared FSM); they re-trigger from menu.
    send_message(
        chat_id,
        _t("pantry.photo_extracted", profile, items=_html.escape(pantry, quote=False)),
    )
    delegate(conn, chat_id, user_id, pantry, profile)


def handle_fridge_photo(conn, message: dict, profile: dict) -> None:
    """F-11 extension: photo of the fridge → OCR → /suggest_meal recipe."""
    _handle_pantry_photo(conn, message, profile, handle_fridge_input)


def handle_plan_pantry_photo(conn, message: dict, profile: dict) -> None:
    """F-10 extension: photo of the pantry → OCR → /plan with that list."""
    _handle_pantry_photo(conn, message, profile, handle_plan_pantry_input)


def handle_suggest_callback(conn, cb: dict, profile: dict) -> None:
    """F-11: callbacks under /suggest_meal results.

    Shapes:
        suggest:fridge    — set FSM, prompt for ingredients
        suggest:variation — re-run with a "make this different" hint
    """
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id", user_id)
    data = cb["data"]

    if data == "suggest:fridge":
        answer_callback_query(cb_id, _t("toast.waiting_pantry", profile))
        set_awaiting_input(conn, user_id, "fridge_ingredients")
        send_message(chat_id, _t("fridge.prompt", profile))
        return

    if data in ("suggest:variation", "suggest:variation:f"):
        # Audit 2026-12-19: "different version" lost the fridge and did not
        # know what to differ from. The previous recipe is the message itself.
        answer_callback_query(cb_id, _t("toast.preparing_other", profile))
        previous = ((message or {}).get("text") or "").strip()
        dish = previous.split("\n", 1)[0].strip()[:80]
        pantry = ""
        if data.endswith(":f"):
            pantry = ", ".join(ln.strip()[2:].split(" — ")[0].split(" (")[0].strip()
                               for ln in previous.splitlines() if ln.strip().startswith("- "))[:300]
        hint = i18n_mod.t("fridge.variation_hint", locale="en")
        if dish:
            hint += " The previous suggestion was: " + dish
        _run_suggest_meal(conn, chat_id, user_id, profile, pantry=pantry, extra_hint=hint)
        return

    if data == "suggest:save":
        body = (message or {}).get("text") or ""
        if not body.strip():
            answer_callback_query(cb_id, _t("toast.something_wrong", profile))
            return
        # Stream C (FIX_PLAN 2.16): bounded number of saved recipes.
        try:
            at_limit = len(list_recipes(conn, user_id, limit=MAX_SAVED_RECIPES)) >= MAX_SAVED_RECIPES
        except Exception:
            at_limit = False
        if at_limit:
            answer_callback_query(cb_id)
            send_message(chat_id, _t("security_c.recipes_limit", profile, limit=MAX_SAVED_RECIPES))
            return
        try:
            save_recipe(conn, user_id, body[:4000], pantry="")
            answer_callback_query(cb_id, _t("toast.recipe_saved", profile))
        except Exception as e:
            error("save_recipe_failed", exc=e, user_id=user_id)
            answer_callback_query(cb_id, _t("toast.something_wrong", profile))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", profile))


# ---------- Stream K (N17): budget mode and plan cost ----------

def _k_priced(user_id: int) -> bool:
    from lib import flags
    return flags.is_enabled("image_router", user_id)


def _k_budget_label(budget: int, locale: str) -> str:
    if not budget:
        return i18n_mod.t("recognition_k.plan_budget_none", locale)
    return i18n_mod.t("recognition_k.plan_budget_value", locale, n=int(budget))


def _k_budget_allowed(conn, user_id: int, prefs: dict) -> tuple[bool, bool]:
    """(may use budget mode, this would be the free sample). Premium always
    may; everyone else gets one budget plan (``budget_trial_used_at``)."""
    from lib import billing
    try:
        if billing.is_premium(conn, user_id):
            return True, False
    except Exception as exc:
        error("plan_is_premium_failed", exc=exc, user_id=user_id)
    if prefs.get("trial_used"):
        return False, False
    return True, True


def _k_premium_markup(conn, user_id: int, profile: dict) -> dict | None:
    """Stream D's /premium buttons under the upsell, when billing is on."""
    from lib import flags
    if not flags.is_enabled("billing", user_id):
        return None
    try:
        from lib.handlers.payments import premium_screen
        return premium_screen(conn, user_id, profile)[1]
    except Exception as exc:
        error("plan_premium_markup_failed", exc=exc, user_id=user_id)
        return None


def _k_generate_plan(conn, chat_id: int, user_id: int, profile: dict, **kw) -> dict:
    """The model call behind /plan. Flag off: the old plan, unchanged. Flag
    on: ingredients priced from the table, plus the user's daily budget if
    they may use budget mode (else the budget is dropped and they are told)."""
    if not _k_priced(user_id):
        return mealplan_mod.generate_meal_plan(**kw)
    prefs = mealplan_mod.get_plan_prefs(conn, user_id)
    budget = prefs["budget_uah_day"]
    trial = False
    if budget:
        allowed, trial = _k_budget_allowed(conn, user_id, prefs)
        if not allowed:
            budget = 0
            send_message(chat_id, _t("recognition_k.plan_budget_premium", profile),
                         reply_markup=_k_premium_markup(conn, user_id, profile))
    plan = mealplan_mod.generate_priced_plan(budget_uah_day=budget, **kw)
    if budget and trial:
        try:
            mealplan_mod.mark_budget_trial_used(conn, user_id)
        except Exception as exc:
            error("plan_budget_trial_stamp_failed", exc=exc, user_id=user_id)
        plan["budget_trial"] = True
    return plan


def _k_cost_and_budget(plan_id: int, plan: dict, body: str, keyboard: dict, locale: str) -> tuple[str, dict]:
    """Cost lines under the day text and a budget button above "Close"."""
    cost = plan["cost"]
    budget = int(plan.get("budget_uah_day") or 0)
    lines = [i18n_mod.t("recognition_k.plan_cost", locale, total=cost["total"], per_day=cost["avg_per_day"])]
    if cost.get("unpriced"):
        lines.append(i18n_mod.t("recognition_k.plan_cost_partial", locale, n=cost["unpriced"]))
    if budget and cost["avg_per_day"] > budget * 1.1:
        lines.append(i18n_mod.t("recognition_k.plan_over_budget", locale, per_day=cost["avg_per_day"], budget=budget))
    lines.append(i18n_mod.t("recognition_k.plan_cost_note", locale, date=mealplan_mod.prices_date()))
    if plan.get("budget_trial"):
        lines.append(i18n_mod.t("recognition_k.plan_budget_trial", locale))
    body = body.rstrip() + "\n\n" + "\n".join(lines)
    rows = list((keyboard or {}).get("inline_keyboard") or [])
    button = [{"text": i18n_mod.t("recognition_k.plan_btn_budget", locale, label=_k_budget_label(budget, locale)),
               "callback_data": f"plan:bud:{int(plan_id)}"}]
    rows.insert(max(0, len(rows) - 1), button)
    return body, {"inline_keyboard": rows}


def _k_budget_callback(conn, cb: dict, profile: dict) -> None:
    """``plan:bud:<plan_id>`` — show the budget options;
    ``plan:bset:<plan_id>:<uah>`` — save it and rebuild the plan with the
    same pantry list."""
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    chat_id = (cb.get("message") or {}).get("chat", {}).get("id", user_id)
    parts = cb["data"].split(":")
    locale = i18n_mod.locale_of(profile)
    plan_id = int(parts[2])

    if parts[1] == "bud":
        answer_callback_query(cb_id)
        current = mealplan_mod.get_plan_prefs(conn, user_id)["budget_uah_day"]
        row = []
        for option in mealplan_mod.BUDGET_OPTIONS:
            label = _k_budget_label(option, locale)
            row.append({"text": ("✓ " if option == current else "") + label,
                        "callback_data": f"plan:bset:{plan_id}:{option}"})
        send_message(chat_id, _t("recognition_k.plan_budget_prompt", profile),
                     reply_markup={"inline_keyboard": [row[:2], row[2:]]})
        return

    budget = int(parts[3])
    if budget not in mealplan_mod.BUDGET_OPTIONS:
        answer_callback_query(cb_id, _t("toast.invalid_amount", profile))
        return
    prefs = mealplan_mod.get_plan_prefs(conn, user_id)
    if budget and not _k_budget_allowed(conn, user_id, prefs)[0]:
        answer_callback_query(cb_id)
        send_message(chat_id, _t("recognition_k.plan_budget_premium", profile),
                     reply_markup=_k_premium_markup(conn, user_id, profile))
        return
    mealplan_mod.set_budget(conn, user_id, budget)
    answer_callback_query(cb_id, _t("recognition_k.plan_budget_set", profile, label=_k_budget_label(budget, locale)))
    old = get_meal_plan(conn, plan_id, user_id) or {}
    _build_and_send_plan(conn, chat_id, user_id, profile, pantry=str(old.get("pantry") or ""))
