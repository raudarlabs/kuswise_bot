"""Shared helpers for the Telegram handlers: localization, quotas, intent
classification, parsing, the meal-analysis preview, input-state constants.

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
    safe_rollback,
    set_pending_preview_message,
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



def _t(key: str, profile=None, **kwargs):
    """Localize ``key`` against the user's profile language.

    Convenience wrapper for the very common
    ``i18n_mod.t(key, locale=i18n_mod.locale_of(profile), **kwargs)``
    pattern used at every send_message site that supports both UA + EN.
    """
    return i18n_mod.t(key, locale=i18n_mod.locale_of(profile), **kwargs)
# All HEALTH_* string constants migrated to lib/i18n keys (F-2b Phase 3 — health.*)


# auth.* keys live in lib/i18n; callers use i18n_mod.t("auth.foo", locale=...).


def _is_allowed(user_id: int | None) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    return user_id in ALLOWED_USER_IDS


# Per-user daily caps on OpenAI-spending actions. Tuned so a single Telegram
# user costs at most ~$0.50/day in worst-case OpenAI usage. The bot is public
# (no allowlist), so these caps are the primary defense against cost abuse.
DAILY_QUOTAS: dict[str, int] = {
    "meal_analysis": 50,    # photo + text + voice meal logging (vision/text model)
    "voice_transcribe": 30, # voice transcription (cheap but bandwidth-heavy)
    "ask": 50,              # /ask chat
    "suggest": 20,          # /suggest_meal recipe generator
    "menu_ocr": 5,          # F-9: /menu restaurant menu scan (vision, multi-image)
    "plan_generate": 3,     # F-10: /plan 3-day meal plan (JSON, ~1800 tokens)
}

def _enforce_quota(conn, chat_id: int, user_id: int, action: str) -> bool:
    """Atomically increment the quota counter; if over limit, send a friendly
    locale-aware reject message and return False. Returns True when allowed.

    Errors talking to the DB fall open (return True) so a transient quota-table
    failure doesn't break the bot for legitimate users — the daily limit is a
    cost guardrail, not a security boundary.
    """
    limit = DAILY_QUOTAS.get(action)
    if not limit or not user_id:
        return True
    try:
        new_count = consume_quota(conn, user_id, action)
    except Exception as e:
        # FIX_PLAN 1.9: roll back, or the "fail open" path leaves the
        # connection aborted and the very next query of this request fails.
        safe_rollback(conn)
        error("quota_check_failed", exc=e, user_id=user_id, action=action)
        return True
    if new_count > limit:
        # Locale resolved per-call from profile so cron contexts work too.
        profile = get_profile(conn, user_id) or {}
        locale = i18n_mod.locale_of(profile)
        label = i18n_mod.t(f"quota.kind_{action}", locale=locale) or action
        send_message(chat_id, i18n_mod.t("quota.daily_limit_message", locale=locale, action=label, limit=limit))
        return False
    return True


# AI menu smart intent: question prefixes the classifier recognizes.
# Heuristic only — no model call. Falls through to "suggest" on ambiguity.
_INTENT_QUESTION_PREFIXES: tuple[str, ...] = (
    "how ", "why ", "what ", "when ", "where ", "can ", "is ",
    "should ", "could ", "do ", "does ", "are ", "will ", "would ",
    "як ",  "чому ", "що ", "коли ", "де ", "чи ", "скільки ",  # noqa: i18n
    "хочу знати", "розкажи",  # noqa: i18n
)


def _is_reply_to_ask_prompt(message: dict) -> bool:
    """True if the user is replying to one of our /ask prompts (UA or EN).
    Used by the photo and voice routers to dispatch to the Q&A handlers
    instead of the default meal-logging path."""
    reply_to = message.get("reply_to_message") or {}
    if not reply_to.get("from", {}).get("is_bot"):
        return False
    text = reply_to.get("text") or ""
    prompts = (
        i18n_mod.t("ask.prompt", "uk"),
        i18n_mod.t("ask.prompt", "en"),
    )
    return text in prompts


def _classify_ai_intent(text: str) -> str:
    """Return one of: 'ask' / 'fridge' / 'suggest'.

    Used by the AI-menu chooser when the user types or speaks instead of
    tapping a button. Falls through to 'suggest' on ambiguity — the
    safest default since /suggest_meal accepts free-form `extra_hint`.
    """
    s = (text or "").strip().lower()
    if not s:
        return "suggest"
    if "?" in s or any(s.startswith(p) for p in _INTENT_QUESTION_PREFIXES):
        return "ask"
    if s.count(",") >= 2:
        return "fridge"
    return "suggest"


# ---------- Calorie target (new weight×goal formula) ----------
#
# We keep collecting age / sex / height / gym_per_week in onboarding because
# they add useful context to AI prompts — but the calorie target itself is
# computed purely from bodyweight and goal per the product spreadsheet.
# See MACRO_PER_KG in lib/config.py.

_VALID_GYM_FREQ = {"0", "1-2", "3-4", "5-6", "7"}
_VALID_GOALS = {"lose", "maintain", "gain"}

# Awaiting-input states whose user-side expectation is *text*. When a photo
# arrives in any of these states, we treat it as an implicit abandonment of
# the prompt and clear the state (otherwise the next text reply gets trapped
# by the input handler — same Sergey-family trap as commit 0e46a66). Keep
# this in sync with the dispatcher's `awaiting_input_type` branches at the
# top of `do_POST`. Photo-expecting states (menu_photo / fridge_ingredients
# / plan_pantry) intentionally NOT in this set — they're handled by their
# own specific branches earlier in the dispatch order.
_TEXT_INPUT_STATES = frozenset({
    "weight", "water_target", "target_weight", "weekly_delta",
    "barcode_grams", "barcode_manual", "timezone",
    "health_allergens", "health_conditions",
})


def _reject_cb(cb: dict) -> None:
    message = cb.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    if chat_id:
        send_message(chat_id, i18n_mod.t("auth.not_authorized", locale="en"))
    answer_callback_query(cb["id"], i18n_mod.t("auth.unavailable_short", locale="en"))


def cb_int(data: str, index: int) -> int | None:
    """FIX_PLAN 1.4: the ``index``-th ``:``-separated field of a
    callback_data string as an int, or None when it is missing or not a
    number (old client, forged or truncated data). Use instead of a bare
    ``int(data.split(":")[n])`` in callback handlers."""
    try:
        return int((data or "").split(":")[index])
    except (ValueError, IndexError, TypeError):
        return None


def escape_ai(text: str | None) -> str:
    """FIX_PLAN 1.5: escape model / user text before it goes into an HTML
    message (`<`, `>`, `&`). Template markup from i18n stays outside."""
    return _html.escape(text or "", quote=False)


def _remember_preview(conn, user_id: int, resp) -> None:
    """Store the preview's message_id on the pending analysis so the router
    can refuse ✅ / ✏️ / ❌ taps on an older preview (FIX_PLAN 1.10)."""
    if not isinstance(resp, dict) or not resp.get("ok"):
        return
    message_id = (resp.get("result") or {}).get("message_id")
    if not message_id:
        return
    try:
        set_pending_preview_message(conn, user_id, message_id)
    except Exception as exc:
        error("remember_preview_failed", exc=exc, user_id=user_id)


def _parse_int(text: str) -> int | None:
    try:
        return int(text.strip().replace(",", "."))
    except (ValueError, AttributeError):
        return None


def _parse_float(text: str) -> float | None:
    try:
        return float(text.strip().replace(",", "."))
    except (ValueError, AttributeError):
        return None


def _meal_to_analysis(meal: dict) -> dict:
    """Synthesize an ``analysis`` dict the AI can patch from a saved meal row.

    Used by the ``/meals`` → ✏️ Edit path so the modification prompt has full
    context of the existing meal when the user types a delta. Prefer the
    original raw AI JSON (richer schema) and fall back to a column-derived
    shape for migrated rows where ``ai_raw_response`` is absent or has a
    different schema (Iryna's Food-imported meals fall through to the
    fallback because Food's prompt produced a slimmer JSON).
    """
    raw = meal.get("ai_raw_response") or ""
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed.get("ingredients"):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return {
        "dish_name":   meal.get("description") or "",
        "description": meal.get("description") or "",
        "ingredients": meal.get("ingredients") or [],
        "nutrition": {
            "calories":  meal.get("calories")  or 0,
            "protein_g": meal.get("protein_g") or 0,
            "carbs_g":   meal.get("carbs_g")   or 0,
            "fat_g":     meal.get("fat_g")     or 0,
            "fiber_g":   meal.get("fiber_g")   or 0,
            "sugar_g":   meal.get("sugar_g")   or 0,
        },
        "allergen_flags": meal.get("allergen_warnings") or [],
        "crohn_flags":    meal.get("crohn_warnings")    or [],
    }


# ---------- Photo / text entry ----------

# Hard cap on photo size before we pay to download the file from Telegram and
# ship it to the vision model. The largest entry in `photo[]` is the highest-
# resolution version Telegram is willing to surface.
MAX_PHOTO_BYTES = 5 * 1024 * 1024


def _send_analysis_preview(
    conn,
    chat_id: int,
    user_id: int,
    meal_type: str,
    analysis: dict,
    photo_file_id: str | None,
    text_description: str | None,
    raw: str,
    replaces_meal_id: int | None = None,
) -> None:
    """F-6: dispatch to alternates picker (when ambiguous) or normal preview.

    Single source of truth for "show the user what we got and ask them to
    confirm". Persists pending state in either branch so the moderation /
    pick callbacks can find it.

    ``replaces_meal_id`` carries the /meals → ✏️ Edit replacement target
    through the AI patch / recalc round-trip. Default None keeps every
    fresh-meal caller (photo upload, menu OCR pick, alternates pick)
    behaving as before. Callers that already have a `pending` in scope
    (handle_manual_text_input, the recalc handler) MUST forward
    `pending.get("replaces_meal_id")` so the field survives until the
    user taps ✅ — otherwise the replace-on-confirm logic in mod:accept
    sees None and the new meal lands as a duplicate next to the old one.
    """
    profile = get_profile(conn, user_id)
    candidates = normalize_candidates(analysis)
    if is_ambiguous(candidates):
        save_pending_analysis(
            conn, user_id, meal_type, analysis,
            photo_file_id, text_description, raw,
            candidates=candidates,
            replaces_meal_id=replaces_meal_id,
        )
        resp = send_message(
            chat_id,
            format_alternates_intro(meal_type, candidates, locale=i18n_mod.locale_of(profile)),
            reply_markup=alternates_keyboard(candidates, locale=i18n_mod.locale_of(profile)),
        )
        _remember_preview(conn, user_id, resp)
        return
    save_pending_analysis(
        conn, user_id, meal_type, analysis,
        photo_file_id, text_description, raw,
        replaces_meal_id=replaces_meal_id,
    )
    resp = send_message(
        chat_id,
        format_meal_preview(meal_type, analysis, locale=i18n_mod.locale_of(profile)),
        reply_markup=moderation_keyboard(locale=i18n_mod.locale_of(profile)),
    )
    _remember_preview(conn, user_id, resp)


# ---------- Favorites / Recent / Undo callbacks ----------

def _meal_type_by_local_hour(profile: dict | None = None) -> str:
    """Pick a default meal type from the user's local clock.

    When ``profile`` carries a ``tz`` field, use it; otherwise fall back to
    Europe/Kyiv via ``now_user(None)``.
    """
    h = now_user(profile).hour
    if 6 <= h < 11:
        return "breakfast"
    if 11 <= h < 16:
        return "lunch"
    if 16 <= h < 21:
        return "dinner"
    return "snack"


# ---------- Weight / goal edit ----------

def _goal_label(goal: str, locale: str = "en") -> str:
    """Locale-aware goal label, reused from goal_keyboard.* dict keys."""
    return i18n_mod.t(f"goal_keyboard.{goal}", locale=locale)
