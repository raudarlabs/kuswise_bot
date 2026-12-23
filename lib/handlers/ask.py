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
from lib.chat_context import READ_LIMIT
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
from lib import routine as routine_mod  # usual meal times for the assistant
from lib.bot_commands import build_commands
from lib import memory as memory_mod
from lib.handlers.common import (  # noqa: F401
    MAX_PHOTO_BYTES,
    _enforce_quota,
    _t,
)



# ---------- /ask chat mode ----------

class AskAnswer:
    """One answer to a question: the model's plain text, notes to append
    (``(i18n_key, kwargs)``) and the history tools used (memory mode)."""

    def __init__(self, text: str, notes: list | None = None, tools=None):
        self.text = text
        self.notes = notes or []
        self.tools = tools


def _cook_section(conn, user_id: int, profile: dict) -> str:
    """After Kus asked what food is at home (lib/cook.py)."""
    from lib import cook
    return cook.prompt_section(conn, user_id, no_numbers=_no_numbers(conn, profile))


def compute_answer(conn, user_id: int, question: str, profile: dict) -> AskAnswer | None:
    """Answer a question (quota already spent) and store both turns in the
    chat history. Shared by the chat and the app API (lib/app_api.py).
    None = the model failed; the caller says "try again"."""
    if memory_mod.enabled(user_id):
        return _memory_answer(conn, user_id, question, profile)
    try:
        today_log = get_today_log(conn, user_id)
        today_meals = get_meals_for_day(conn, user_id, today_log["date"])
        history = get_chat_history(conn, user_id, limit=READ_LIMIT, minutes=60)
        answer = ask_chat(question, history, today_log, today_meals,
                          targets_mod.profile_for_day(conn, user_id, profile),
                          language=language_for_locale(i18n_mod.locale_of(profile)),
                          health_block=_health_block(conn, user_id),
                          no_numbers=_no_numbers(conn, profile),
                          extra_section=_cook_section(conn, user_id, profile))
    except Exception:
        print("ask_chat error:", traceback.format_exc(), flush=True)
        return None
    append_chat_message(conn, user_id, "user", question)
    append_chat_message(conn, user_id, "assistant", answer)
    return AskAnswer(answer or "")


def handle_product_help(conn, chat_id: int, question: str, profile: dict) -> bool:
    """Keep help separate from logging, the recipe flow and chat tool calls."""
    from lib import product_help
    locale = i18n_mod.locale_of(profile)
    guide = product_help.answer(conn, profile, question, "chat", locale)
    if not guide:
        return False
    send_message(chat_id, _html.escape(guide, quote=False), reply_markup=main_menu_keyboard(locale=locale))
    return True


def handle_ask(conn, user_id: int, chat_id: int, question: str, profile: dict) -> None:
    if handle_product_help(conn, chat_id, question, profile):
        return
    # Stream H: with the `memory` flag /ask answers from the whole history
    # (tools over the user's own records) instead of today only.
    if memory_mod.enabled(user_id):
        handle_ask_memory(conn, user_id, chat_id, question, profile)
        return
    from lib import cook
    if not _enforce_quota(conn, chat_id, user_id, cook.quota_action(conn, user_id)):
        return
    send_message(chat_id, _t("ask.thinking", profile))
    result = compute_answer(conn, user_id, question, profile)
    if result is None:
        send_message(chat_id, _t("ask.error", profile), reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    answer = result.text
    from lib import quota_ledger
    if answer and answer.strip():
        quota_ledger.settle(conn, "success")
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
        history = get_chat_history(conn, user_id, limit=READ_LIMIT, minutes=60)
        answer = ask_chat_with_photo(
            image_bytes, caption, history, today_log, today_meals,
            targets_mod.profile_for_day(conn, user_id, profile),
            language=language_for_locale(i18n_mod.locale_of(profile)),
            health_block=_health_block(conn, user_id),
            no_numbers=_no_numbers(conn, profile),
        )
    except Exception as e:
        error("ask_photo_failed", exc=e, user_id=user_id)
        send_message(chat_id, _t("ask.error", profile),
                     reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))
        return
    if not answer or not answer.strip():
        send_message(chat_id, _t("ask.error", profile))
        return
    append_chat_message(conn, user_id, "user", f"[photo] {caption}")
    append_chat_message(conn, user_id, "assistant", answer)
    from lib import quota_ledger
    quota_ledger.settle(conn, "success")
    set_awaiting_input(conn, user_id, "ask_thread")
    n = count_chat_messages(conn, user_id, minutes=60)
    footer = ("\n\n" + _t("ask.thread_footer", profile, n=n)) if n >= 4 else ""
    # FIX_PLAN 1.5: model text is plain text; escape it for parse_mode=HTML.
    send_message(chat_id, _html.escape(answer or "", quote=False) + footer,
                 reply_markup=main_menu_keyboard(locale=i18n_mod.locale_of(profile)))


# ---------- Stream H: /ask over the whole history, /memory card ----------
#
# Callback prefixes (stream H): ``mem:`` (memory card and "remember?"
# buttons). ``ask:`` is reserved. The "open the whole history" button reuses
# stream D's ``pay:o`` (the /premium screen).

MEM_PREFIX = "mem:"
_BTN_LABEL_CHARS = 28


def _short(text: str, n: int = _BTN_LABEL_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _today_date(conn, user_id: int):
    from datetime import date as _date
    from lib.datehelpers import today_str_for_user
    return _date.fromisoformat(today_str_for_user(conn, user_id))


def _health_block(conn, user_id: int) -> str:
    """The health profile for the prompt (one consent policy: lib.health)."""
    from lib.health import prompt_addendum
    return prompt_addendum(conn, user_id)


def _no_numbers(conn, profile: dict | None) -> bool:
    from lib.summary import hide_numbers
    return hide_numbers(conn, profile)


def _tone_block(conn, user_id: int, profile: dict) -> str | None:
    """Stream F's tone, once merged: ``lib.tone.prompt_block(conn, user_id,
    profile) -> str | None``. Until then: None = the soft default."""
    try:
        import importlib
        tone = importlib.import_module("lib.tone")
    except Exception:
        return None
    fn = getattr(tone, "prompt_block", None)
    if not callable(fn):
        return None
    try:
        return fn(conn, user_id, profile)
    except Exception as exc:
        error("ask_tone_block_failed", exc=exc, user_id=user_id)
        return None


def _answer_keyboard(tools, profile: dict) -> dict | None:
    rows = []
    for fact_id, text in tools.proposals:
        rows.append([
            {"text": _t("memory_h.btn_remember", profile, fact=_short(text)),
             "callback_data": f"{MEM_PREFIX}s:{fact_id}"},
            {"text": _t("memory_h.btn_dismiss", profile),
             "callback_data": f"{MEM_PREFIX}n:{fact_id}"},
        ])
    if tools.locked_rows > 0:
        rows.append([{"text": _t("memory_h.btn_open_history", profile), "callback_data": "pay:o"}])
    return {"inline_keyboard": rows} if rows else None


def _memory_answer(conn, user_id: int, question: str, profile: dict) -> AskAnswer | None:
    """Stream H answer: history tools (N5), "can I have X?" (N6), the memory
    window by tariff. Every model request inside the loop passes the
    spend-cap guard."""
    from lib import openai_chat
    from lib.datehelpers import user_tz
    from lib.log import info

    profile = profile or {}
    locale = i18n_mod.locale_of(profile)
    try:
        today = _today_date(conn, user_id)
        window_from = memory_mod.window_start(conn, user_id, today)
        today_log = get_today_log(conn, user_id)
        today_meals = get_meals_for_day(conn, user_id, today_log["date"])
        history = get_chat_history(conn, user_id, limit=READ_LIMIT, minutes=60)
        can_i = memory_mod.is_can_i_question(question)
        tools = memory_mod.HistoryTools(conn, user_id, today, window_from, tz=user_tz(profile))
        system = openai_chat.build_memory_system_prompt(
            profile=targets_mod.profile_for_day(conn, user_id, profile),
            today_log=today_log,
            today_meals=today_meals,
            language=language_for_locale(locale),
            today=today,
            window_from=window_from,
            memory_block="\n".join(x for x in (
                memory_mod.context_block(conn, user_id, today),
                routine_mod.context_line(conn, user_id) if routine_mod.enabled(user_id) else "",
            ) if x),
            health_block=_health_block(conn, user_id),
            tone_block=_tone_block(conn, user_id, profile),
            can_i=can_i,
            no_numbers=_no_numbers(conn, profile),
            extra_section=_cook_section(conn, user_id, profile),
        )
        result = openai_chat.ask_with_memory(
            question=question, history=history, system_prompt=system, tools=tools,
            max_steps=2 if can_i else None,
        )
    except Exception as exc:
        error("ask_memory_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return None

    info("ask_memory_answer", user_id=user_id, steps=result.steps, stopped=result.stopped,
         tools=[name for name, _ in result.tool_calls], can_i=can_i,
         prompt_tokens=result.usage["prompt_tokens"],
         completion_tokens=result.usage["completion_tokens"],
         locked=tools.locked_rows, window=bool(window_from))

    answer = result.text
    if not answer:
        return None
    append_chat_message(conn, user_id, "user", question)
    append_chat_message(conn, user_id, "assistant", answer)
    notes = []
    if memory_mod.looks_like_diagnosis(answer):
        notes.append(("memory_h.not_diagnosis", {}))
    if tools.locked_rows > 0:
        notes.append(("memory_h.locked_hint", {"days": memory_mod.FREE_WINDOW_DAYS}))
    return AskAnswer(answer, notes, tools)


def handle_ask_memory(conn, user_id: int, chat_id: int, question: str, profile: dict) -> None:
    """/ask with history tools (N5), "can I have X?" (N6) and the memory
    window by tariff. One question = one ``ask`` quota unit."""
    profile = profile or {}
    locale = i18n_mod.locale_of(profile)
    menu = main_menu_keyboard(locale=locale)

    # RELEASE_2_0_PLAN §7: alarming symptoms -> doctor / 103, no food advice,
    # no model call (and no quota spent).
    if memory_mod.alarm_symptoms(question):
        send_message(chat_id, _t("memory_h.alarm", profile), reply_markup=menu)
        return

    from lib import cook
    if not _enforce_quota(conn, chat_id, user_id, cook.quota_action(conn, user_id)):
        return
    send_message(chat_id, _t("ask.thinking", profile))

    result = _memory_answer(conn, user_id, question, profile)
    if result is None or not (result.text or "").strip():
        send_message(chat_id, _t("ask.error", profile), reply_markup=menu)
        return
    from lib import quota_ledger
    quota_ledger.settle(conn, "success")
    set_awaiting_input(conn, user_id, "ask_thread")

    # FIX_PLAN 1.5: model text is plain text; escape it for parse_mode=HTML.
    text = _html.escape(result.text, quote=False)
    for key, kw in result.notes:
        text += "\n\n" + _t(key, profile, **kw)
    n = count_chat_messages(conn, user_id, minutes=60)
    if n >= 4:
        text += "\n\n" + _t("ask.thread_footer", profile, n=n)
    send_message(chat_id, text, reply_markup=_answer_keyboard(result.tools, profile) or menu)


# ----- /memory: "what I know about you" (N19) -----

def _memory_items(conn, user_id: int, profile: dict, today) -> dict:
    """Everything the card shows. Each list item: (label, callback suffix)."""
    from datetime import timedelta
    from lib import personalization as pers
    from lib import privacy as privacy_mod
    from lib.health import label_for

    items: dict = {"facts": [], "habits": [], "dishes": [], "aliases": [], "health": []}
    for f in memory_mod.list_facts(conn, user_id):
        items["facts"].append((f["text"], f"d:{f['id']}"))
    for f in memory_mod.list_facts(conn, user_id, kind="habit", limit=8):
        items["habits"].append((f["text"], f"d:{f['id']}"))
    for d in memory_mod.frequent_dishes(conn, user_id, today - timedelta(days=30)):
        items["dishes"].append((_t("memory_h.dish_line", profile, name=d["name"], n=d["count"]),
                                f"x:{memory_mod.short_hash(d['name'])}"))
    try:
        aliases = pers.recent_aliases(conn, user_id, limit=8)
    except Exception:
        aliases = []
    for a in aliases:
        if a["sample_count"] < 2 or a["default_kcal"] <= 0:
            continue
        items["aliases"].append((
            _t("memory_h.alias_line", profile, name=a["normalized_name"], kcal=int(round(a["default_kcal"]))),
            f"a:{memory_mod.short_hash(a['alias'])}",
        ))
    try:
        ingredients = pers.usual_ingredients(conn, user_id, limit=10)
    except Exception:
        conn.rollback()
        ingredients = []
    for g in ingredients:
        key = "memory_h.ingredient_line_fixed" if g["corrections"] else "memory_h.ingredient_line"
        items["aliases"].append((_t(key, profile, name=g["label"], grams=int(round(g["grams"]))),
                                 f"i:{memory_mod.short_hash(g['name'])}"))
    try:
        consent = privacy_mod.has_health_consent(conn, user_id)
    except Exception:
        consent = False
    if consent:
        health = get_health_profile(conn, user_id) or {}
        locale = i18n_mod.locale_of(profile)
        for a in health.get("allergens") or []:
            items["health"].append((_t("memory_h.health_allergen", profile, v=label_for("allergens", a, locale)),
                                    f"ha:{a}"))
        from lib.health import custom_of
        for w in custom_of(health):
            items["health"].append((_t("memory_h.health_allergen", profile, v=w), f"ho:{memory_mod.short_hash(w)}"))
        for c in health.get("conditions") or []:
            items["health"].append((label_for("conditions", c, locale), f"hc:{c}"))
    return items


def render_memory_card(conn, user_id: int, profile: dict) -> tuple[str, dict]:
    profile = profile or {}
    esc = lambda s: _html.escape(str(s), quote=False)  # noqa: E731
    today = _today_date(conn, user_id)
    items = _memory_items(conn, user_id, profile, today)
    lines = [_t("memory_h.card_title", profile), ""]
    goal = profile.get("goal")
    if goal:
        goal_label = _t(f"goal_keyboard.{goal}", profile)
        if goal_label == f"goal_keyboard.{goal}":  # a goal added by another stream
            goal_label = str(goal)
        from lib import diary
        if diary.norm_hidden(conn, user_id, profile):
            lines.append(_t("memory_h.card_goal_plain", profile, goal=esc(goal_label)))
        else:
            lines.append(_t("memory_h.card_goal", profile, goal=esc(goal_label),
                            kcal=targets_mod.norm(profile) or "—"))
    sections = (("facts", "memory_h.card_facts"), ("habits", "memory_h.card_habits"),
                ("dishes", "memory_h.card_dishes"),
                ("aliases", "memory_h.card_aliases"), ("health", "memory_h.card_health"))
    rows = []
    any_item = False
    for key, title in sections:
        if not items[key]:
            continue
        any_item = True
        lines += ["", _t(title, profile)]
        for label, suffix in items[key]:
            lines.append("• " + esc(label))
            if len(rows) < 60:
                rows.append([{"text": _t("memory_h.btn_forget", profile, item=_short(label)),
                              "callback_data": f"{MEM_PREFIX}{suffix}"[:64]}])
    if not any_item:
        lines += ["", _t("memory_h.card_empty", profile)]
    lines += ["", _t("memory_h.card_footer", profile)]
    return "\n".join(lines), {"inline_keyboard": rows}


def handle_memory_command(conn, message: dict, args: list[str], profile: dict) -> bool:
    """``/memory`` shows the card; ``/memory <text>`` remembers a fact.
    Returns False while the ``memory`` flag is off (command stays unknown)."""
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    if not memory_mod.enabled(user_id):
        return False
    text = " ".join(args or []).strip()
    if text:
        status, _ = memory_mod.add_fact(conn, user_id, text)
        key = {"added": "memory_h.saved", "duplicate": "memory_h.duplicate",
               "too_short": "memory_h.too_short", "health": "memory_h.health_fact",
               "full": "memory_h.full"}[status]
        send_message(chat_id, _t(key, profile, fact=_html.escape(text[:200], quote=False),
                                 max=memory_mod.MAX_FACTS))
        return True
    card, kb = render_memory_card(conn, user_id, profile)
    send_message(chat_id, card, reply_markup=kb)
    return True


def _drop_buttons(markup: dict | None, fact_id: str) -> dict:
    rows = []
    for row in (markup or {}).get("inline_keyboard") or []:
        if any(b.get("callback_data") in (f"{MEM_PREFIX}s:{fact_id}", f"{MEM_PREFIX}n:{fact_id}") for b in row):
            continue
        rows.append(row)
    return {"inline_keyboard": rows}


def _forget_by_hash(conn, user_id: int, kind: str, h: str, profile: dict) -> bool:
    from datetime import timedelta
    from lib import personalization as pers

    if kind == "x":
        today = _today_date(conn, user_id)
        for d in memory_mod.frequent_dishes(conn, user_id, today - timedelta(days=30), limit=20):
            if memory_mod.short_hash(d["name"]) == h:
                memory_mod.hide_dish(conn, user_id, d["name"])
                return True
        return False
    if kind == "i":
        for g in pers.usual_ingredients(conn, user_id, limit=50):
            if memory_mod.short_hash(g["name"]) == h:
                return pers.forget_ingredient(conn, user_id, g["name"])
        return False
    for a in pers.recent_aliases(conn, user_id, limit=50):
        if memory_mod.short_hash(a["alias"]) == h:
            return pers.delete_alias(conn, user_id, a["alias"])
    return False


def _forget_health(conn, user_id: int, field: str, item: str) -> bool:
    health = get_health_profile(conn, user_id) or {}
    if field == "ho":
        from lib.database import set_health_custom
        from lib.health import custom_of
        words = custom_of(health)
        kept = [w for w in words if memory_mod.short_hash(w) != item]
        if len(kept) == len(words):
            return False
        set_health_custom(conn, user_id, kept)
        return True
    key = "allergens" if field == "ha" else "conditions"
    current = list(health.get(key) or [])
    if item not in current:
        return False
    current.remove(item)
    (set_health_allergens if key == "allergens" else set_health_conditions)(conn, user_id, current)
    return True


def handle_memory_callback(conn, cb: dict, profile: dict) -> None:
    """``mem:s:<id>`` remember / ``mem:n:<id>`` don't (under an answer);
    ``mem:d:<id>`` / ``x:<hash>`` / ``a:<hash>`` / ``ha:<id>`` / ``hc:<id>``
    forget one card item; ``mem:o`` reopen the card."""
    user_id = cb["from"]["id"]
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if not memory_mod.enabled(user_id):
        answer_callback_query(cb["id"], _t("toast.unknown_action", profile))
        return
    parts = (cb.get("data") or "")[len(MEM_PREFIX):].split(":", 1)
    op, arg = parts[0], (parts[1] if len(parts) > 1 else "")

    if op in ("s", "n"):
        if not arg.isdigit():
            answer_callback_query(cb["id"])
            return
        if op == "s":
            status = memory_mod.confirm_fact(conn, user_id, int(arg))
            toast = {"confirmed": "memory_h.toast_remembered", "full": "memory_h.toast_full",
                     "gone": "memory_h.toast_gone"}[status]
        else:
            memory_mod.delete_fact(conn, user_id, int(arg))
            toast = "memory_h.toast_dismissed"
        answer_callback_query(cb["id"], _t(toast, profile))
        if chat_id and message_id:
            edit_message_reply_markup(chat_id, message_id, _drop_buttons(message.get("reply_markup"), arg))
        return

    done = False
    if op == "d" and arg.isdigit():
        done = memory_mod.delete_fact(conn, user_id, int(arg))
    elif op in ("x", "a", "i") and arg:
        done = _forget_by_hash(conn, user_id, op, arg, profile)
    elif op in ("ha", "hc", "ho") and arg:
        done = _forget_health(conn, user_id, op, arg)
    elif op != "o":
        answer_callback_query(cb["id"])
        return
    if op != "o":
        answer_callback_query(cb["id"], _t("memory_h.toast_forgot" if done else "memory_h.toast_gone", profile))
    else:
        answer_callback_query(cb["id"])
    if chat_id and message_id:
        card, kb = render_memory_card(conn, user_id, profile)
        edit_message_text(chat_id, message_id, card, reply_markup=kb)
