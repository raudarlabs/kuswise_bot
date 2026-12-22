"""Stream E — "New diary" handlers (flag ``diary_v2``).

RELEASE_2_0_PLAN 3.1 (value first + purpose, N1), 3.2 (one-step logging),
3.3 (fix by words, N2), 3.13 (hidden calories N20, "when did you eat?"
N21), 3.14 part (one thing worth adding, N23), 3.15 (drafts, N24).

Entry points (all no-ops / ``False`` when the flag is off for the user):

``start``                 /start of a user without a finished profile
``adopt_new_user``        router, before the onboarding gate: a new user's
                          first food message is logged at once
``log_meal``              photo / text / voice → analysis → saved → card
``on_text``               router text hook: onboarding answers, "✏️ fix"
                          input, a reply to a card, "there were 2 eggs"
``handle_meal_callback``  ``meal:`` buttons on the card
``handle_onb_callback``   ``onb:v2:`` buttons (purpose, sex, gym)

The legacy flow (meal-type keyboard → preview → ✅ Accept) is untouched
and still serves everyone the flag is off for.

Callback data (prefixes ``meal:`` / ``onb:`` owned by stream E, ≤ 64 B):

``meal:fix:<id>``             ✏️ fix: next text / voice corrects the meal
``meal:mt:<id>``              🍽 other meal type → ``meal:mt:<id>:<type>``
``meal:del:<id>``             ↩️ cancel: remove the meal
``meal:hc:<id>:<k>``          hidden calories: oil / sauce / sugar / no / off
``meal:when:<id>:<k>``        when eaten: now / 30m / 1h / earlier / 2h / 3h / 5h
``meal:alt:<id>:<i>``         "maybe it's …" alternative i of the model's guesses
``md:ok:<d>`` / ``md:fix:<d>`` / ``md:del:<d>``   draft: save / fix by words / don't save
``md:a:<d>:<q>:<o>``          draft: answer o of the model's question q
``md:alt:<d>:<i>``            draft: alternative i
``md:quick:<0|1>``            quick logging off / on (from /profile)
``onb:v2:p:<purpose>``        purpose (N1)
``onb:v2:sex:<m|f>``, ``onb:v2:gym:<freq>``, ``onb:v2:skip``, ``onb:v2:repurpose``
"""
from __future__ import annotations

import html as _html
import json
from datetime import datetime, timedelta, timezone

from lib import config as config_mod
from lib import diary, quota_ledger
from lib import hooks
from lib import i18n as i18n_mod
from lib import flags
from lib import personalization as personalization_mod
from lib.database import (
    delete_meal,
    ensure_profile_row,
    get_health_profile,
    get_log_for_date,
    get_profile,
    profile_is_complete,
    recalc_daily_log,
    safe_rollback,
    save_meal,
    set_awaiting_input,
    update_profile,
    update_streak_for_meal,
    upsert_daily_log_from_meal,
    upsert_water_target_from_profile,
)
from lib.datehelpers import today_str_user
from lib.draft_stream import DraftStream
from lib.formatters import format_meal_card
from lib.health import addendum_for_profile
from lib.log import error
from lib.security import validate_analysis
from lib.openai_vision import (
    analyze_photo,
    analyze_text,
    candidate_to_analysis,
    is_ambiguous,
    normalize_candidates,
)
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    edit_message_text,
    get_file_bytes,
    main_menu_keyboard,
    send_chat_action,
    send_message,
    set_chat_menu_button,
    set_my_commands,
)

MEAL_PREFIX = "meal:"
DRAFT_PREFIX = "md:"     # meal drafts (lib/meal_drafts.py)
ONB_PREFIX = "onb:v2:"
MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
GYM_CHOICES = ("0", "1-2", "3-4", "5-6", "7")

# Modules that register meal-card / photo-router hooks, imported lazily
# behind their own flags (hooks.py: "the owner imports the provider
# modules it expects"). A module that does not exist yet is skipped.
CARD_PROVIDERS = (("wellbeing", "lib.wellbeing"), ("image_router", "lib.dishes"))
PHOTO_ROUTERS = (("image_router", "lib.image_router"),)


def enabled(user_id) -> bool:
    return diary.enabled(user_id)


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(key, locale=locale, **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _load_providers(pairs, user_id) -> None:
    import importlib
    for flag, module in pairs:
        try:
            if flags.is_enabled(flag, user_id):
                importlib.import_module(module)
        except ImportError:
            pass
        except Exception as exc:  # a broken provider must not break logging
            error("diary_provider_import_failed", exc=exc, module=module)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# stream F: tone (N4), "no numbers" (N25), wellbeing disclaimer. No-ops
# unless the wellbeing flag is on for the user.
def _hide_numbers(conn, profile: dict) -> bool:
    try:
        from lib import tone
        return flags.is_enabled("wellbeing", profile.get("user_id")) and tone.hide_numbers(profile, conn)
    except Exception as exc:
        error("diary_hide_numbers_failed", exc=exc)
        return False


def _offer_tone(conn, chat_id: int, user_id: int) -> None:
    """Last onboarding step: "how should I talk to you?" (once)."""
    if not flags.is_enabled("wellbeing", user_id):
        return
    try:
        from lib import tone
        if tone.stored_tone(conn, user_id) is not None:
            return
        text, markup = tone.prompt(get_profile(conn, user_id) or {"user_id": user_id},
                                   origin="onb", conn=conn)
        send_message(chat_id, text, reply_markup=markup)
    except Exception as exc:
        safe_rollback(conn)
        error("diary_offer_tone_failed", exc=exc, user_id=user_id)


# ====================================================================
# /start and new users (3.1, N1)
# ====================================================================

def _new_user_lang(profile: dict | None, language_code: str | None) -> str:
    """Language for a user who has not finished setup. An unfinished row's
    ``lang`` is usually the column default 'en', so it counts only once it
    was stamped (``lang_confirmed_at``); otherwise Telegram's language_code
    decides (ru / uk / be -> uk)."""
    p = profile or {}
    if p.get("lang") and p.get("lang_confirmed_at"):
        return p["lang"]
    return i18n_mod.normalize_lang(language_code)


def _adopt(conn, user_id: int, lang: str) -> None:
    """Make the user a diary user right away: profile complete with
    placeholders, so every existing path (crons, callbacks, /today) works
    before any question is answered."""
    profile = ensure_profile_row(conn, user_id)
    # A new row's ``lang`` is the column default 'en', not a choice. Only a
    # stamped language (onboarding or a past adoption) beats the one detected
    # from Telegram's language_code, or a Russian-speaking user gets English.
    confirmed = bool(profile.get("lang_confirmed_at"))
    update_profile(
        conn, user_id,
        lang=(profile.get("lang") if confirmed else None) or lang,
        lang_confirmed_at=profile.get("lang_confirmed_at") or _now_utc().isoformat(),
        onboarding_step="done",
        daily_calorie_target=profile.get("daily_calorie_target") or diary.PLACEHOLDER_CAL_TARGET,
        goal=profile.get("goal") or "maintain",
        tz=profile.get("tz") or "Europe/Kyiv",
    )
    prefs = diary.get_prefs(conn, user_id)
    if not prefs.get("purpose"):
        diary.set_prefs(conn, user_id, stage="new")


def _sync_menus(chat_id: int, user_id: int, lang: str) -> None:
    from lib.bot_commands import build_commands
    try:
        set_my_commands(commands=build_commands(locale=lang, user_id=user_id),
                        scope={"type": "chat", "chat_id": chat_id})
    except Exception as exc:
        error("diary_set_commands_failed", exc=exc)
    try:
        set_chat_menu_button(chat_id=chat_id, locale=lang)
    except Exception as exc:
        error("diary_menu_button_failed", exc=exc)


def start(conn, chat_id: int, user_id: int, first_name: str | None,
          profile: dict | None, language_code: str | None = None) -> None:
    """/start under diary_v2: no questionnaire, just "send me your food"."""
    if profile_is_complete(profile):
        lang = profile.get("lang") or i18n_mod.normalize_lang(language_code)
        _sync_menus(chat_id, user_id, lang)
        send_message(chat_id, _t("diary_e.welcome_back", lang),
                     reply_markup=main_menu_keyboard(locale=lang))
        return
    lang = _new_user_lang(profile, language_code)
    _adopt(conn, user_id, lang)
    _sync_menus(chat_id, user_id, lang)
    send_message(chat_id, _t("diary_e.welcome", lang), reply_markup=main_menu_keyboard(locale=lang))


def adopt_new_user(conn, chat_id: int, user_id: int, message: dict, profile: dict | None) -> bool:
    """Router hook in front of the onboarding gate. A user without a
    finished profile who sends food (photo, voice, or text that is not a
    number answering an old onboarding question) becomes a diary user and
    the message is routed as a meal. True = profile now complete."""
    if not user_id or not enabled(user_id) or profile_is_complete(profile):
        return False
    text = (message.get("text") or "").strip()
    if text.startswith("/"):
        return False
    is_food_msg = bool(message.get("photo") or message.get("voice") or message.get("audio"))
    if not is_food_msg and not (text and diary.parse_number(text) is None):
        return False
    lang = _new_user_lang(profile, (message.get("from") or {}).get("language_code"))
    _adopt(conn, user_id, lang)
    _sync_menus(chat_id, user_id, lang)
    return True


def purpose_keyboard(locale: str) -> dict:
    return {"inline_keyboard": [
        [_btn(_t(f"diary_e.purpose_{p}", locale), f"{ONB_PREFIX}p:{p}")] for p in diary.PURPOSES
    ]}


def send_purpose_question(conn, chat_id: int, user_id: int, locale: str, after_draft: bool = False) -> None:
    diary.set_prefs(conn, user_id, stage="asked")
    # Under a draft nothing is saved yet: no "saved!" opener.
    key = "drafts.purpose_question" if after_draft else "diary_e.purpose_question"
    send_message(chat_id, _t(key, locale), reply_markup=purpose_keyboard(locale))


def _ask(conn, chat_id: int, user_id: int, question: str, purpose: str, locale: str) -> None:
    skip_row = [_btn(_t("diary_e.btn_skip_questions", locale), f"{ONB_PREFIX}skip")]
    if question == "sex":
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("diary_e.ask_sex", locale), reply_markup={"inline_keyboard": [
            [_btn(_t("sex_keyboard.male", locale), f"{ONB_PREFIX}sex:m"),
             _btn(_t("sex_keyboard.female", locale), f"{ONB_PREFIX}sex:f")],
            skip_row,
        ]})
        return
    if question == "days":
        set_awaiting_input(conn, user_id, None)
        from lib.handlers import training as training_handlers
        training_handlers.ask_days(conn, chat_id, user_id, locale, "o", extra_rows=[skip_row])
        return
    if question == "gym":
        set_awaiting_input(conn, user_id, None)
        send_message(chat_id, _t("diary_e.ask_gym", locale), reply_markup={"inline_keyboard": [
            [_btn(c.replace("-", "–"), f"{ONB_PREFIX}gym:{c}") for c in GYM_CHOICES],
            skip_row,
        ]})
        return
    set_awaiting_input(conn, user_id, diary.INPUT_PREFIX + question)
    key = f"diary_e.ask_{question}"
    if question == "target":
        key = "diary_e.ask_target_gain" if purpose == "gain" else "diary_e.ask_target_lose"
    send_message(chat_id, _t(key, locale), reply_markup={"inline_keyboard": [skip_row]})


def _continue_questions(conn, chat_id: int, user_id: int, locale: str,
                        first_name: str | None = None) -> None:
    profile = get_profile(conn, user_id) or {}
    prefs = diary.get_prefs(conn, user_id)
    purpose = prefs.get("purpose")
    q = diary.next_question(purpose, diary.answered_questions(profile))
    if q:
        _ask(conn, chat_id, user_id, q, purpose, locale)
        return
    _finish_weight_purpose(conn, chat_id, user_id, profile, purpose, locale, first_name)


def _finish_weight_purpose(conn, chat_id, user_id, profile, purpose, locale, first_name) -> None:
    set_awaiting_input(conn, user_id, None)
    goal = diary.PURPOSE_GOAL.get(purpose, "maintain")
    weight = profile.get("weight_kg")
    if not weight:
        _finish(conn, chat_id, user_id, locale, first_name, "diary_e.done_later")
        return
    from lib import energy
    update_profile(conn, user_id, goal=goal)
    fresh = get_profile(conn, user_id) or {}
    if not energy.estimate(fresh):
        _finish(conn, chat_id, user_id, locale, first_name, "energy.missing")
        return
    rec = energy.reference(fresh)
    try:
        water = upsert_water_target_from_profile(conn, user_id, float(weight))
    except Exception as exc:
        error("water_target_upsert_failed", exc=exc, user_id=user_id)
        water = 2000
    diary.set_prefs(conn, user_id, stage="done")
    send_message(chat_id, _t("diary_e.target_set", locale, cal=rec, water=water) + "\n" + _t("energy.hint", locale),
                 reply_markup=main_menu_keyboard(locale=locale))
    _notify_admin_once(conn, user_id, first_name)
    _offer_tone(conn, chat_id, user_id)  # stream F


def _finish(conn, chat_id, user_id, locale, first_name, key: str) -> None:
    set_awaiting_input(conn, user_id, None)
    diary.set_prefs(conn, user_id, stage="done")
    send_message(chat_id, _t(key, locale), reply_markup=main_menu_keyboard(locale=locale))
    _notify_admin_once(conn, user_id, first_name)
    _offer_tone(conn, chat_id, user_id)  # stream F


def _notify_admin_once(conn, user_id: int, first_name: str | None) -> None:
    """Same "new user" admin post as the legacy onboarding, once."""
    try:
        profile = get_profile(conn, user_id) or {}
        if profile.get("admin_notified_at"):
            return
        from lib.handlers.onboarding import _notify_admin_new_user
        if _notify_admin_new_user(conn, user_id, first_name):
            update_profile(conn, user_id, admin_notified_at=_now_utc().isoformat())
    except Exception:
        print("admin notify dispatch failed", flush=True)


def handle_onb_callback(conn, cb: dict) -> None:
    """``onb:v2:*`` buttons."""
    cb_id = cb["id"]
    user_id = cb["from"]["id"]
    first_name = cb["from"].get("first_name")
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id", user_id)
    message_id = message.get("message_id")
    profile = get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    data = cb.get("data", "")
    parts = (data[len(ONB_PREFIX):] if data.startswith(ONB_PREFIX) else data[len("onb:"):]).split(":")
    kind, arg = parts[0], (parts[1] if len(parts) > 1 else "")

    def clear_buttons():
        if message_id:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})

    if kind in ("repurpose", "restart"):
        answer_callback_query(cb_id)
        send_purpose_question(conn, chat_id, user_id, locale)
        return

    if kind == "p":
        if arg not in diary.PURPOSES:
            answer_callback_query(cb_id, _t("toast.invalid", locale))
            return
        answer_callback_query(cb_id, _t("toast.saved", locale))
        clear_buttons()
        diary.set_prefs(conn, user_id, purpose=arg, stage="questions")
        if arg == "diary":
            _finish(conn, chat_id, user_id, locale, first_name, "diary_e.purpose_done_diary")
            return
        if arg == "why":
            if flags.is_enabled("wellbeing", user_id):  # stream F: legal disclaimer first
                from lib.wellbeing import disclaimer
                send_message(chat_id, disclaimer(profile))
            send_message(chat_id, _t("diary_e.purpose_why_intro", locale), reply_markup={
                "inline_keyboard": [
                    [_btn(_t("diary_e.btn_why_conditions", locale), "h:set:conditions")],
                    [_btn(_t("diary_e.btn_why_allergens", locale), "h:set:allergens")],
                ]})
            _finish(conn, chat_id, user_id, locale, first_name, "diary_e.purpose_done_why")
            return
        update_profile(conn, user_id, goal=diary.PURPOSE_GOAL[arg])
        send_message(chat_id, _t("diary_e.questions_intro", locale))
        _continue_questions(conn, chat_id, user_id, locale, first_name)
        return

    if kind == "sex":
        sex = {"m": "male", "f": "female"}.get(arg)
        if not sex:
            answer_callback_query(cb_id, _t("toast.invalid", locale))
            return
        answer_callback_query(cb_id, _t("toast.saved", locale))
        clear_buttons()
        update_profile(conn, user_id, sex=sex)
        _continue_questions(conn, chat_id, user_id, locale, first_name)
        return

    if kind == "gym":
        if arg not in GYM_CHOICES:
            answer_callback_query(cb_id, _t("toast.invalid", locale))
            return
        answer_callback_query(cb_id, _t("toast.saved", locale))
        clear_buttons()
        update_profile(conn, user_id, gym_per_week=arg)
        _continue_questions(conn, chat_id, user_id, locale, first_name)
        return

    if kind == "skip":
        answer_callback_query(cb_id)
        clear_buttons()
        _finish(conn, chat_id, user_id, locale, first_name, "diary_e.done_later")
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", locale))


def _answer_number(conn, chat_id: int, user_id: int, question: str, text: str,
                   profile: dict, locale: str) -> None:
    value = diary.parse_number(text)
    lo, hi = diary.NUMBER_RANGES[question]
    if value is None or not (lo <= value <= hi) or (question == "age" and int(value) != value):
        send_message(chat_id, _t(f"diary_e.range_{question}", locale, lo=lo, hi=hi))
        return
    prefs = diary.get_prefs(conn, user_id)
    purpose = prefs.get("purpose")
    if question == "age":
        if value < 18:
            send_message(chat_id, _t("age.guidance", locale))
        update_profile(conn, user_id, age=int(value))
    elif question == "weight":
        update_profile(conn, user_id, weight_kg=value)
        try:
            from lib.database import insert_weight
            insert_weight(conn, user_id, value, source="onboarding")
        except Exception as exc:
            error("diary_insert_weight_failed", exc=exc, user_id=user_id)
    elif question == "height":
        update_profile(conn, user_id, height_cm=int(value))
    elif question == "target":
        weight = profile.get("weight_kg")
        if diary.target_mismatch(purpose, float(weight) if weight else None, value):
            send_message(chat_id, _t(f"diary_e.target_mismatch_{purpose}", locale, current=weight))
            return
        update_profile(conn, user_id, target_weight_kg=value)
    _continue_questions(conn, chat_id, user_id, locale)


# ====================================================================
# one-step logging (3.2) and the meal card
# ====================================================================

def _addenda(conn, user_id: int) -> tuple[str, str]:
    health = ""
    try:
        health = addendum_for_profile(get_health_profile(conn, user_id))
    except Exception as exc:
        error("diary_health_addendum_failed", exc=exc, user_id=user_id)
    personal = ""
    try:
        personal = personalization_mod.aliases_prompt_block(conn, user_id)
    except Exception as exc:
        error("personalization_prompt_failed", exc=exc, user_id=user_id)
    return health, personal


def _rows_with_prefix(markup: dict | None, prefix: str) -> bool:
    for row in (markup or {}).get("inline_keyboard") or []:
        for b in row:
            if str(b.get("callback_data", "")).startswith(prefix):
                return True
    return False


def asks_from_markup(markup: dict | None, meal_id: int) -> set[str]:
    """Which card questions are still open, read off the card's keyboard
    (no extra storage: a tapped question is simply not re-rendered)."""
    asks = set()
    for kind in ("alt", "hc"):
        if _rows_with_prefix(markup, f"{MEAL_PREFIX}{kind}:{meal_id}:"):
            asks.add(kind)
    if _rows_with_prefix(markup, f"{MEAL_PREFIX}when:{meal_id}:2h"):
        asks.add("whenx")
    elif _rows_with_prefix(markup, f"{MEAL_PREFIX}when:{meal_id}:"):
        asks.add("when")
    return asks


def _alternatives(meal: dict) -> list[dict]:
    try:
        raw = json.loads(meal.get("ai_raw_response") or "{}")
    except (TypeError, ValueError):
        return []
    cands = normalize_candidates(raw if isinstance(raw, dict) else {})
    return cands[1:] if is_ambiguous(cands) else []


def _short(conn, user_id: int) -> bool:
    """A saved meal's card for a drafts user: only ✏️ and 🕐 (the draft
    already had the questions)."""
    try:
        from lib import meal_drafts
        return meal_drafts.active(conn, user_id)
    except Exception:
        safe_rollback(conn)
        return False


def card_markup(meal: dict, profile: dict, asks: set[str], locale: str, short: bool = False) -> dict:
    mid = meal["id"]
    if short:
        top = [_btn(_t("diary_e.btn_fix", locale), f"{MEAL_PREFIX}fix:{mid}")]
        if not asks & {"when", "whenx"}:
            top.append(_btn(_t("drafts.btn_earlier", locale), f"{MEAL_PREFIX}when:{mid}:open"))
        rows = [top]
        if "when" in asks:
            rows.append([_btn(_t(f"diary_e.btn_when_{k}", locale), f"{MEAL_PREFIX}when:{mid}:{k}")
                         for k in ("now", "30m", "1h", "earlier")])
        elif "whenx" in asks:
            rows.append([_btn(_t(f"diary_e.btn_when_{k}", locale), f"{MEAL_PREFIX}when:{mid}:{k}")
                         for k in ("2h", "3h", "5h", "yday")])
        for extra in hooks.collect("meal_card.extra_rows", meal, profile):
            for row in extra or []:
                if isinstance(row, list) and row:
                    rows.append(row)
        return {"inline_keyboard": rows}
    rows: list[list[dict]] = [[
        _btn(_t("diary_e.btn_fix", locale), f"{MEAL_PREFIX}fix:{mid}"),
        _btn(_t("diary_e.btn_other_meal", locale), f"{MEAL_PREFIX}mt:{mid}"),
        _btn(_t("diary_e.btn_cancel", locale), f"{MEAL_PREFIX}del:{mid}"),
    ]]
    if "alt" in asks:
        alts = _alternatives(meal)
        if alts:
            rows.append([
                _btn(_t("diary_e.btn_alt", locale, name=a["name"][:28]), f"{MEAL_PREFIX}alt:{mid}:{i + 1}")
                for i, a in enumerate(alts[:2])
            ])
    if "hc" in asks:
        rows.append([_btn(_t(f"diary_e.btn_hc_{k}", locale), f"{MEAL_PREFIX}hc:{mid}:{k}")
                     for k in ("oil", "sauce", "sugar")])
        rows.append([_btn(_t("diary_e.btn_hc_no", locale), f"{MEAL_PREFIX}hc:{mid}:no"),
                     _btn(_t("diary_e.btn_hc_off", locale), f"{MEAL_PREFIX}hc:{mid}:off")])
    if "when" in asks:
        rows.append([_btn(_t(f"diary_e.btn_when_{k}", locale), f"{MEAL_PREFIX}when:{mid}:{k}")
                     for k in ("now", "30m", "1h", "earlier")])
    elif "whenx" in asks:
        rows.append([_btn(_t(f"diary_e.btn_when_{k}", locale), f"{MEAL_PREFIX}when:{mid}:{k}")
                     for k in ("2h", "3h", "5h", "yday")])
    for extra in hooks.collect("meal_card.extra_rows", meal, profile):
        for row in extra or []:
            if isinstance(row, list) and row:
                rows.append(row)
    return {"inline_keyboard": rows}


def card_text(conn, meal: dict, profile: dict, asks: set[str], tip_key: str | None,
              locale: str) -> str:
    from lib import energy
    user_id = profile.get("user_id") or meal.get("user_id")
    analysis = diary.analysis_of_meal(meal)
    eaten = diary.parse_iso(meal.get("eaten_at") or meal.get("created_at"))
    prefs = diary.get_prefs(conn, user_id) if user_id else {}
    day_cal = None
    try:
        day_cal = (get_log_for_date(conn, user_id, meal["date"]) or {}).get("calories")
    except Exception as exc:
        error("diary_day_total_failed", exc=exc, user_id=user_id)
    target = profile.get("daily_calorie_target") if diary.shows_calorie_target(prefs, profile) and energy.ready(profile) else None
    if target and user_id:
        from lib import targets as targets_mod  # training day: a higher norm
        target = targets_mod.for_day(conn, user_id, profile, meal["date"], target)["calories"]
    health_profile = None
    try:
        health_profile = get_health_profile(conn, user_id)
    except Exception as exc:
        error("diary_health_profile_failed", exc=exc, user_id=user_id)
    no_numbers = _hide_numbers(conn, profile)  # stream F: N25
    footer = []
    for line in hooks.collect("meal_card.footer", meal, profile):
        if isinstance(line, str) and line.strip():
            footer.append(line.strip())
    text = format_meal_card(
        meal.get("meal_type") or "", analysis, locale=locale,
        eaten_local=diary.local_dt(profile, eaten) if eaten else None,
        day_calories=day_cal, day_target=target, health_profile=health_profile,
        tip_key=tip_key, extra_lines=footer, hide_numbers=no_numbers,
    )
    questions = []
    if "alt" in asks and _alternatives(meal):
        questions.append(_t("diary_e.ask_alt", locale))
    if "hc" in asks:
        questions.append(_t("diary_e.ask_hidden", locale))
    if "when" in asks or "whenx" in asks:
        questions.append(_t("diary_e.ask_when", locale))
    if questions:
        text += "\n\n" + "\n".join(questions)
    return text


def tip_from_text(text: str | None, locale: str) -> str | None:
    """The tip key a card was rendered with (re-rendering keeps it)."""
    for key in ("diary_e.tip_protein", "diary_e.tip_protein_breakfast", "diary_e.tip_veg",
                "diary_e.tip_fiber"):
        tip = i18n_mod.t(key, locale=locale)
        if text and tip and _strip_tags(tip) in text:
            return key
    return None


def _strip_tags(s: str) -> str:
    from lib.telegram_helpers import html_to_plain
    return html_to_plain(s)


def _maybe_tip(conn, user_id: int, profile: dict, analysis: dict, meal_type: str) -> str | None:
    """N23: at most one tip per local day."""
    key = diary.pick_tip(analysis, meal_type)
    if not key:
        return None
    today = today_str_user(profile)
    prefs = diary.get_prefs(conn, user_id)
    if prefs.get("last_tip_date") == today:
        return None
    diary.set_prefs(conn, user_id, last_tip_date=today)
    return key


def _remember_card(conn, meal_id: int, user_id: int, resp) -> None:
    if isinstance(resp, dict) and resp.get("ok"):
        message_id = (resp.get("result") or {}).get("message_id")
        if message_id:
            diary.set_meal_meta(conn, meal_id, user_id, card_message_id=message_id)


def _after_save(conn, user_id: int, profile: dict, analysis: dict, *, day: str | None = None,
                learn: bool = True) -> None:
    """Side effects the legacy ✅ Accept path has (streak, usual portions).
    ``learn=False``: the meal was already learned as a correction."""
    if not (profile or {}).get("_protected"):
        from lib import nutrient_priority
        nutrient_priority.record(conn, analysis)
    try:
        update_streak_for_meal(conn, user_id, day or today_str_user(profile))
    except Exception as exc:
        error("streak_update_failed", exc=exc, user_id=user_id)
    if not learn:
        return
    try:
        personalization_mod.upsert_alias_from_meal(conn, user_id, analysis)
    except Exception as exc:
        error("upsert_alias_failed", exc=exc, user_id=user_id)


def _start_trial_if_eligible(conn, chat_id: int, user_id: int, profile: dict) -> None:
    """Stream D: the 7-day trial starts after the first saved meal
    (idempotent; no-op unless the ``billing`` flag is on for the user)."""
    try:
        from lib import billing
        end = billing.start_trial_if_eligible(conn, user_id)
        if end:
            from lib.handlers.payments import _date
            send_message(chat_id, i18n_mod.t("billing_d.trial_started", locale=i18n_mod.locale_of(profile),
                                             days=billing.TRIAL_DAYS, date=_date(end, profile)))
    except Exception as exc:
        error("diary_trial_start_failed", exc=exc, user_id=user_id)


def route_photo(conn, message: dict, profile: dict | None, file_id: str) -> bool:
    """Run the ``photo.route`` hook (stream K's image router) before meal
    analysis. True = a provider handled the photo.

    ``ctx`` passed to providers::

        {
          "conn":     DB connection (same transaction rules as handlers),
          "message":  the Telegram message dict (photo, caption, reply_to…),
          "chat_id":  int,
          "user_id":  int,
          "profile":  user_profiles row as a dict (may be {}),
          "locale":   "uk" | "en",
          "file_id":  file_id of the largest photo size,
          "caption":  message caption ("" when none),
        }

    A provider returns True only when it has fully answered the user
    (barcode found, delivery screenshot parsed…); anything else falls
    through to food analysis.
    """
    user_id = (message.get("from") or {}).get("id")
    _load_providers(PHOTO_ROUTERS, user_id)
    ctx = {
        "conn": conn,
        "message": message,
        "chat_id": (message.get("chat") or {}).get("id"),
        "user_id": user_id,
        "profile": profile or {},
        "locale": i18n_mod.locale_of(profile),
        "file_id": file_id,
        "caption": (message.get("caption") or "").strip(),
    }
    return hooks.first_true("photo.route", ctx)


def analyse_meal(conn, user_id: int, profile: dict, *, image: bytes | None,
                 note: str, asks: bool = False) -> tuple[dict | None, str, str | None]:
    """Photo bytes or a typed / spoken description -> a checked analysis.

    Shared by the chat (``log_meal``) and the app API (lib/app_api.py).
    Returns ``(analysis, raw, None)`` or ``(None, "", i18n_error_key)``.
    The caller has already spent the quota."""
    locale = i18n_mod.locale_of(profile)
    health, personal = _addenda(conn, user_id)
    language = config_mod.language_for_locale(locale)
    try:
        if image is not None:
            analysis, raw = analyze_photo(image, health_addendum=health,
                                          personalization_addendum=personal,
                                          language=language, user_note=note, asks=asks)
        else:
            analysis, raw = analyze_text(note, health_addendum=health,
                                         personalization_addendum=personal, language=language,
                                         asks=asks)
    except Exception as exc:
        error("diary_analysis_failed", exc=exc, user_id=user_id,
              kind="photo" if image is not None else "text")
        return None, "", ("errors.photo_analysis_failed" if image is not None
                          else "errors.text_analysis_failed")

    # Stream C (FIX_PLAN 2.14): refuse NaN / Infinity / absurd numbers.
    checked = validate_analysis(analysis)
    if checked is None:
        error("analysis_rejected", user_id=user_id)
        return None, "", "security_c.analysis_invalid"
    analysis = checked
    if not diary.is_food(analysis):
        if image is not None and analysis.get("recognition_status") == "blur":
            return None, "", "quota.blur"
        return None, "", "diary_e.not_food"
    # A draft's questions (lib/meal_drafts.py), checked; none otherwise.
    from lib import meal_drafts
    questions = meal_drafts.clean_asks(analysis.pop("asks", None)) if asks else []
    # Stream K (N16): a known Ukrainian dish gets the recipe-calculated
    # numbers of its variant (flag `image_router`; None = keep the model's).
    try:
        from lib import dishes
        ref = dishes.apply_reference(analysis, conn, user_id)
        if ref:
            analysis = ref
    except Exception as exc:
        safe_rollback(conn)
        error("dish_reference_failed", exc=exc, user_id=user_id)
    if questions:
        analysis["asks"] = questions
    return analysis, raw, None


def save_analysed(conn, user_id: int, profile: dict, analysis: dict, raw: str, *,
                  note: str, file_id: str = "", meal_type: str | None = None,
                  draft_time: datetime | None = None) -> dict:
    """Save a checked analysis the way every new meal is saved (daily log,
    eaten_at, streak, usual portions). Returns what the card needs:
    ``meal_id``, ``meal_type``, ``clock_type``, ``prev``, ``now``."""
    # Draft confirmation owns its transaction and runs _after_save after commit.
    now = draft_time or _now_utc()
    clock_type = diary.meal_type_for_hour(diary.local_dt(profile, now).hour)
    meal_type = meal_type or diary.mentioned_meal_type(note) or clock_type
    prev = diary.last_meal(conn, user_id)
    deferred = draft_time is not None
    opts = {"day": diary.local_dt(profile, now).date().isoformat(), "commit": False} if deferred else {}
    if not deferred and quota_ledger.tracks(user_id, "meal_analysis"):
        opts = {"commit": False}
    meal_id = save_meal(conn, user_id, meal_type, analysis, file_id or "", raw, **opts)
    upsert_daily_log_from_meal(conn, user_id, analysis, **opts)
    if not deferred:
        quota_ledger.settle(conn, "success", commit=False)
    diary.set_meal_meta(conn, meal_id, user_id, eaten_at=now.isoformat(), commit=not deferred)
    if not deferred:
        _after_save(conn, user_id, profile, analysis)
    return {"meal_id": meal_id, "meal_type": meal_type, "clock_type": clock_type,
            "prev": prev, "now": now}


def card_asks(conn, user_id: int, profile: dict, analysis: dict, note: str, saved: dict) -> set[str]:
    """The questions under a fresh card: alternatives, hidden calories, "when"."""
    prefs = diary.get_prefs(conn, user_id)
    asks = set()
    if is_ambiguous(normalize_candidates(analysis)):
        asks.add("alt")
    if (not prefs.get("hidden_cal_off") and diary.hidden_calories_likely(analysis)
            and not _no_numbers(profile)):  # stream F: no oil/sauce question in no-numbers mode
        asks.add("hc")
    prev = saved.get("prev")
    prev_at = diary.parse_iso(prev["created_at"]) if prev else None
    if diary.is_late_entry(note, prev_at, saved["now"], clock_meal_type=saved["clock_type"]):
        asks.add("when")
    return asks


def _analysis_failure(conn, err_key, locale):
    text = _t(err_key, locale)
    outcome = {"diary_e.not_food": "not_food", "quota.blur": "blur",
               "diary_e.fix_not_understood": "not_understood"}.get(err_key)
    if outcome:
        left = quota_ledger.settle(conn, outcome)
        if left is not None:
            text += " " + _t("quota.grace_left" if left else "quota.grace_end", locale)
    return text


def log_meal(conn, message: dict, profile: dict | None, *, file_id: str | None = None,
             text: str | None = None) -> int | None:
    """Photo / text / voice → analysis → saved at once → card. Returns
    the new meal id (None when nothing was saved)."""
    from lib.handlers.common import _enforce_quota
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    profile = profile or get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    note = (text if text is not None else message.get("caption") or "").strip()

    from lib import meal_drafts
    if meal_drafts.active(conn, user_id):
        return log_draft(conn, message, profile, file_id=file_id, note=note, typed=text is not None)

    # Stream C: photos have their own bucket once billing is on (lib/quotas.py).
    if not _enforce_quota(conn, chat_id, user_id, "meal_photo" if file_id else "meal_analysis"):
        return None

    draft = DraftStream(chat_id)
    draft.show(_t("diary_e.analyzing_photo" if file_id else "diary_e.analyzing_text", locale))
    if not draft.active:
        send_chat_action(chat_id, "typing")

    image = None
    if file_id:
        try:
            image = get_file_bytes(file_id)
        except Exception as exc:
            error("diary_analysis_failed", exc=exc, user_id=user_id, kind="photo")
            draft.finish(_t("errors.photo_analysis_failed", locale))
            return None
    analysis, raw, err_key = analyse_meal(conn, user_id, profile, image=image, note=note)
    if err_key:
        draft.finish(_analysis_failure(conn, err_key, locale))
        return None

    saved = save_analysed(conn, user_id, profile, analysis, raw, note=note, file_id=file_id or "")
    meal_id, meal_type, prev = saved["meal_id"], saved["meal_type"], saved["prev"]
    prefs = diary.get_prefs(conn, user_id)
    asks = card_asks(conn, user_id, profile, analysis, note, saved)
    tip_key = _maybe_tip(conn, user_id, profile, analysis, meal_type)

    _load_providers(CARD_PROVIDERS, user_id)
    meal = diary.get_meal(conn, meal_id, user_id) or {"id": meal_id, "user_id": user_id}
    # What the dish-variant buttons (stream K) need without another lookup.
    for key in ("_dish", "estimated_portion"):
        if analysis.get(key) is not None and key not in meal:
            meal[key] = analysis[key]
    resp = draft.finish(card_text(conn, meal, profile, asks, tip_key, locale),
                        reply_markup=card_markup(meal, profile, asks, locale))
    _remember_card(conn, meal_id, user_id, resp)

    if prev is None:
        _start_trial_if_eligible(conn, chat_id, user_id, profile)
    if prefs.get("stage") == "new" and not prefs.get("purpose"):
        send_purpose_question(conn, chat_id, user_id, locale)
    elif prefs.get("stage") not in ("new", "asked", "questions"):
        # One-off invitation to the extended onboarding (flag `routine`),
        # only once the basic questions are behind.
        from lib.handlers import routine as routine_handlers
        routine_handlers.maybe_offer(conn, chat_id, user_id, locale)
    return meal_id


def _rerender(conn, chat_id: int, message_id: int | None, meal_id: int, user_id: int,
              profile: dict, asks: set[str], tip_key: str | None, locale: str) -> None:
    meal = diary.get_meal(conn, meal_id, user_id)
    if not meal or not message_id:
        return
    _load_providers(CARD_PROVIDERS, user_id)
    edit_message_text(chat_id, message_id, card_text(conn, meal, profile, asks, tip_key, locale),
                      reply_markup=card_markup(meal, profile, asks, locale, short=_short(conn, user_id)))


# ====================================================================
# fix by words (N2)
# ====================================================================

def refix_meal(conn, user_id: int, profile: dict, meal: dict,
               correction: str) -> tuple[dict | None, str | None]:
    """Patch a saved meal from a free-text correction (quota already spent).
    Shared by the chat and the app API. Returns ``(fresh_meal, None)`` or
    ``(None, i18n_error_key)``."""
    previous = diary.analysis_of_meal(meal)
    analysis, raw, err_key = corrected_analysis(conn, user_id, profile, previous, correction)
    if err_key:
        return None, err_key
    meal_id = int(meal["id"])
    diary.update_meal_analysis(conn, meal_id, user_id, analysis, raw)
    recalc_daily_log(conn, user_id, meal["date"])
    return diary.get_meal(conn, meal_id, user_id) or meal, None


_NOT_FOR_MODEL = ("asks", "asks_done", "asks_answers", "asks_scale", "top_guesses", "dish100", "_dish",
                  "_learned", "hc_done")


def corrected_analysis(conn, user_id: int, profile: dict, previous: dict,
                       correction: str, before_record=None) -> tuple[dict | None, str, str | None]:
    """``previous`` patched by a free-text correction (quota already spent):
    ``(analysis, raw, None)`` or ``(None, "", i18n_error_key)``. The
    correction is remembered (lib/personalization.py); ``before_record``
    runs first, only when the model answered (a draft's pending hand
    edits are recorded before the fix, so the fix is learned last)."""
    locale = i18n_mod.locale_of(profile)
    health, personal = _addenda(conn, user_id)
    # Our own bookkeeping is not food: the model would copy it back, and an
    # old alternative or dish size would later undo the fix.
    shown = {k: v for k, v in (previous or {}).items() if k not in _NOT_FOR_MODEL}
    shown["ingredients"] = [{k: v for k, v in g.items() if k != "added"} if isinstance(g, dict) else g
                            for g in (previous or {}).get("ingredients") or []]
    try:
        analysis, raw = analyze_text(
            correction, previous_analysis=shown, health_addendum=health,
            personalization_addendum=personal,
            language=config_mod.language_for_locale(locale),
        )
    except Exception as exc:
        error("diary_fix_failed", exc=exc, user_id=user_id)
        return None, "", "errors.text_analysis_failed"
    checked = validate_analysis(analysis)
    if checked is None:
        error("analysis_rejected", user_id=user_id)
        return None, "", "security_c.analysis_invalid"
    analysis = checked
    analysis.pop("asks", None)
    for key in _NOT_FOR_MODEL:
        analysis.pop(key, None)
    if (previous or {}).get("hc_done"):
        analysis["hc_done"] = True
    if not diary.is_food(analysis):
        return None, "", "diary_e.fix_not_understood"
    if before_record is not None:
        before_record()
    try:
        personalization_mod.record_correction(conn, user_id, source="manual",
                                              original=previous, corrected=analysis)
    except Exception as exc:
        error("record_correction_failed", exc=exc, user_id=user_id)
    return analysis, raw, None


def fix_meal(conn, chat_id: int, user_id: int, meal_id: int, correction: str,
             profile: dict) -> bool:
    """Patch a saved meal from a free-text correction and send a fresh card."""
    from lib.handlers.common import _enforce_quota
    locale = i18n_mod.locale_of(profile)
    set_awaiting_input(conn, user_id, None)
    diary.set_prefs(conn, user_id, fix_meal_id=None, fix_set_at=None)
    if meal_id < 0:
        return fix_draft(conn, chat_id, user_id, -meal_id, correction, profile)
    meal = diary.get_meal(conn, meal_id, user_id)
    if not meal:
        send_message(chat_id, _t("errors.meal_not_found", locale))
        return True
    if not _enforce_quota(conn, chat_id, user_id, "meal_analysis"):
        return True
    draft = DraftStream(chat_id)
    draft.show(_t("diary_e.recalculating", locale))
    fresh, err_key = refix_meal(conn, user_id, profile, meal, correction)
    if err_key:
        draft.finish(_t(err_key, locale))
        return True
    quota_ledger.settle(conn, "success")
    if meal.get("card_message_id"):
        edit_message_reply_markup(chat_id, meal["card_message_id"], {"inline_keyboard": []})
    _load_providers(CARD_PROVIDERS, user_id)
    resp = draft.finish(
        _t("diary_e.fixed_header", locale) + "\n" + card_text(conn, fresh, profile, set(), None, locale),
        reply_markup=card_markup(fresh, profile, set(), locale, short=_short(conn, user_id)),
    )
    _remember_card(conn, meal_id, user_id, resp)
    return True


def _no_numbers(profile: dict | None) -> bool:
    try:
        from lib import tone
        return bool(tone.hide_numbers(profile))
    except Exception:
        return False


def _is_wellbeing_text(user_id, text: str) -> bool:
    try:
        from lib import wellbeing
        return wellbeing.is_active(user_id) and wellbeing.looks_like_wellbeing(text)
    except Exception:
        return False


def on_text(conn, message: dict, text: str, profile: dict | None) -> bool:
    """Router text hook (diary_v2). True = handled.

    Order: onboarding number answers; the "✏️ fix" input; a reply to a
    meal card; a correction phrase within ``FIX_WINDOW_MIN`` of the last
    meal. Commands always pass through. A non-number while a number is
    expected abandons the question and the text is logged as food
    (scar 5.10: no input state may trap a typed meal).
    """
    user_id = (message.get("from") or {}).get("id")
    if not user_id or not enabled(user_id) or not text:
        return False
    chat_id = message["chat"]["id"]
    profile = profile or {}
    locale = i18n_mod.locale_of(profile)
    state = profile.get("awaiting_input_type") or ""
    if text.startswith("/"):
        return False

    if state.startswith(diary.INPUT_PREFIX):
        question = state[len(diary.INPUT_PREFIX):]
        if question in diary.NUMBER_RANGES and diary.parse_number(text) is not None:
            _answer_number(conn, chat_id, user_id, question, text, profile, locale)
            return True
        set_awaiting_input(conn, user_id, None)
        profile["awaiting_input_type"] = None
        return False

    if state == diary.FIX_STATE:
        prefs = diary.get_prefs(conn, user_id)
        meal_id = prefs.get("fix_meal_id")
        if meal_id:
            return fix_meal(conn, chat_id, user_id, int(meal_id), text, profile)
        set_awaiting_input(conn, user_id, None)
        return False

    if state:
        return False

    # Stream F: "my stomach hurts after this" (even as a reply to the card) is
    # how the user feels, not a correction of the meal — leave it to the
    # wellbeing handler further down the router.
    if _is_wellbeing_text(user_id, text):
        return False

    from lib import meal_drafts
    reply_to = message.get("reply_to_message") or {}
    if (reply_to.get("from") or {}).get("is_bot") and reply_to.get("message_id"):
        d = meal_drafts.by_card(conn, user_id, reply_to["message_id"])
        if d and d["status"] == "open":
            return fix_draft(conn, chat_id, user_id, int(d["id"]), text, profile)
        if d and d.get("saved_meal_id"):
            return fix_meal(conn, chat_id, user_id, int(d["saved_meal_id"]), text, profile)
        meal_id = diary.meal_id_by_card(conn, user_id, reply_to["message_id"])
        if meal_id:
            return fix_meal(conn, chat_id, user_id, meal_id, text, profile)

    if diary.looks_like_correction(text) or meal_drafts.looks_like_addition(text):
        d = meal_drafts.newest_open(conn, user_id)
        if d:
            return fix_draft(conn, chat_id, user_id, int(d["id"]), text, profile)
    if diary.looks_like_correction(text):
        last = diary.last_meal(conn, user_id)
        created = diary.parse_iso(last["created_at"]) if last else None
        if created and _now_utc() - created <= timedelta(minutes=diary.FIX_WINDOW_MIN):
            return fix_meal(conn, chat_id, user_id, last["id"], text, profile)
    return False


# ====================================================================
# card buttons
# ====================================================================

def handle_meal_callback(conn, cb: dict, profile: dict) -> None:
    from lib.handlers.common import cb_int
    cb_id = cb["id"]
    data = cb.get("data", "")
    user_id = cb["from"]["id"]
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id", user_id)
    message_id = message.get("message_id")
    locale = i18n_mod.locale_of(profile)
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""
    meal_id = cb_int(data, 2)
    arg = parts[3] if len(parts) > 3 else ""
    if meal_id is None:
        answer_callback_query(cb_id, _t("core_a.button_outdated", locale))
        return
    meal = diary.get_meal(conn, meal_id, user_id)
    if not meal:
        answer_callback_query(cb_id, _t("toast.meal_not_found", locale))
        if message_id:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
        return
    markup = message.get("reply_markup")
    asks = asks_from_markup(markup, meal_id)
    tip_key = tip_from_text(message.get("text"), locale)

    if action == "fix":
        answer_callback_query(cb_id, _t("toast.waiting_text", locale))
        diary.set_prefs(conn, user_id, fix_meal_id=meal_id, fix_set_at=_now_utc().isoformat())
        set_awaiting_input(conn, user_id, diary.FIX_STATE)
        send_message(chat_id, _t("diary_e.fix_prompt", locale,
                                 dish=_html.escape((meal.get("description") or "")[:40], quote=False)))
        return

    if action == "mt":
        if arg in MEAL_TYPES:
            diary.set_meal_meta(conn, meal_id, user_id, meal_type=arg)
            answer_callback_query(cb_id, _t("toast.saved_check", locale))
            _rerender(conn, chat_id, message_id, meal_id, user_id, profile, asks, tip_key, locale)
            return
        answer_callback_query(cb_id)
        if message_id:
            rows = [[_btn(_t(f"meal_type.{m}_btn", locale), f"{MEAL_PREFIX}mt:{meal_id}:{m}")
                     for m in MEAL_TYPES[:2]],
                    [_btn(_t(f"meal_type.{m}_btn", locale), f"{MEAL_PREFIX}mt:{meal_id}:{m}")
                     for m in MEAL_TYPES[2:]]]
            current = card_markup(meal, profile, asks, locale, short=_short(conn, user_id))["inline_keyboard"]
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": rows + current[1:]})
        return

    if action == "del":
        deleted = delete_meal(conn, meal_id, user_id)
        if deleted:
            recalc_daily_log(conn, user_id, deleted["date"])
        answer_callback_query(cb_id, _t("diary_e.toast_removed", locale))
        if message_id:
            edit_message_text(chat_id, message_id, _t(
                "diary_e.removed", locale,
                dish=_html.escape((meal.get("description") or "")[:40], quote=False)))
        return

    if action == "hc":
        asks.discard("hc")
        if arg in diary.HIDDEN_ADDONS:
            if diary.add_addon_once(conn, meal_id, user_id, arg, locale) is None:
                answer_callback_query(cb_id, _t("toast.option_unavailable", locale))
                return
            recalc_daily_log(conn, user_id, meal["date"])
            answer_callback_query(cb_id, _t("diary_e.toast_added", locale,
                                            kcal=round(diary.HIDDEN_ADDONS[arg]["calories"])))
        elif arg == "off":
            diary.set_prefs(conn, user_id, hidden_cal_off=True)
            answer_callback_query(cb_id, _t("diary_e.toast_hc_off", locale))
        else:
            answer_callback_query(cb_id, _t("toast.saved_check", locale))
        _rerender(conn, chat_id, message_id, meal_id, user_id, profile, asks, tip_key, locale)
        return

    if action == "when":
        if arg == "open":
            answer_callback_query(cb_id)
            asks.add("when")
            _rerender(conn, chat_id, message_id, meal_id, user_id, profile, asks, tip_key, locale)
            return
        if arg == "earlier":
            answer_callback_query(cb_id)
            asks.discard("when")
            asks.add("whenx")
            _rerender(conn, chat_id, message_id, meal_id, user_id, profile, asks, tip_key, locale)
            return
        created = diary.parse_iso(meal.get("created_at")) or _now_utc()
        eaten = diary.eaten_for_when(arg, created, profile, meal.get("meal_type"))
        if eaten is None:
            answer_callback_query(cb_id, _t("toast.unknown_option", locale))
            return
        diary.move_to_eaten_day(conn, meal, user_id, profile, eaten)
        asks.discard("when")
        asks.discard("whenx")
        answer_callback_query(cb_id, _t("toast.saved_check", locale))
        _rerender(conn, chat_id, message_id, meal_id, user_id, profile, asks, tip_key, locale)
        return

    if action == "alt":
        idx = cb_int(data, 3)
        alts = _alternatives(meal)
        if idx is None or not (1 <= idx <= len(alts)):
            answer_callback_query(cb_id, _t("toast.option_unavailable", locale))
            return
        chosen = alts[idx - 1]
        previous = diary.analysis_of_meal(meal)
        new = candidate_to_analysis(chosen, base=previous)
        try:
            personalization_mod.record_correction(conn, user_id, source="pick_alt",
                                                  original=previous, corrected=new)
        except Exception as exc:
            error("record_correction_failed", exc=exc, user_id=user_id)
        diary.update_meal_analysis(conn, meal_id, user_id, new)
        recalc_daily_log(conn, user_id, meal["date"])
        asks.discard("alt")
        answer_callback_query(cb_id, "✓ " + chosen["name"][:40])
        _rerender(conn, chat_id, message_id, meal_id, user_id, profile, asks, tip_key, locale)
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", locale))


# ====================================================================
# commands helpers (used by lib/handlers/commands.py)
# ====================================================================

def stub_command(chat_id: int, cmd: str, profile: dict | None) -> None:
    """/report and /premium until streams I and D land their handlers."""
    locale = i18n_mod.locale_of(profile)
    send_message(chat_id, _t(f"diary_e.stub_{cmd.lstrip('/')}", locale),
                 reply_markup=main_menu_keyboard(locale=locale))


# ====================================================================
# meal drafts (lib/meal_drafts.py): shown first, saved on "Save"
# ====================================================================

def _draft_meal(draft: dict, profile: dict) -> dict:
    from lib import meal_drafts
    return meal_drafts.meal_like(draft, profile)


def draft_card_text(conn, draft: dict, profile: dict, locale: str) -> str:
    from lib import meal_drafts
    meal = _draft_meal(draft, profile)
    analysis = draft.get("analysis") or {}
    health_profile = None
    try:
        health_profile = get_health_profile(conn, draft["user_id"])
    except Exception as exc:
        safe_rollback(conn)
        error("diary_health_profile_failed", exc=exc, user_id=draft["user_id"])
    text = format_meal_card(
        meal.get("meal_type") or "", analysis, locale=locale,
        eaten_local=diary.local_dt(profile, meal["created_at"]),
        day_calories=None, day_target=None, health_profile=health_profile,
        tip_key=draft.get("tip_key"), extra_lines=[], hide_numbers=_hide_numbers(conn, profile),
    )
    questions = []
    if _alternatives(meal):
        questions.append(_t("diary_e.ask_alt", locale))
    for ask in meal_drafts.open_asks(analysis):
        questions.append("❓ " + _html.escape(ask["question"], quote=False))
    out = _t("drafts.header", locale) + "\n" + text
    if questions:
        out += "\n\n" + "\n".join(questions)
    return out + "\n\n" + _t("drafts.autosave_note", locale, min=meal_drafts.AUTOSAVE_MIN)


def draft_card_markup(draft: dict, profile: dict, locale: str) -> dict:
    did = int(draft["id"])
    analysis = draft.get("analysis") or {}
    done = set(analysis.get("asks_done") or [])
    rows: list[list[dict]] = []
    alts = _alternatives(_draft_meal(draft, profile))
    if alts:
        rows.append([_btn(_t("diary_e.btn_alt", locale, name=a["name"][:28]), f"{DRAFT_PREFIX}alt:{did}:{i + 1}")
                     for i, a in enumerate(alts[:2])])
    for qi, ask in enumerate(analysis.get("asks") or []):
        if ask.get("id") in done:
            continue
        rows.append([_btn(o["label"], f"{DRAFT_PREFIX}a:{did}:{qi}:{oi}")
                     for oi, o in enumerate(ask.get("options") or [])])
    rows.append([_btn(_t("drafts.btn_save", locale), f"{DRAFT_PREFIX}ok:{did}"),
                 _btn(_t("diary_e.btn_fix", locale), f"{DRAFT_PREFIX}fix:{did}"),
                 _btn(_t("drafts.btn_discard", locale), f"{DRAFT_PREFIX}del:{did}")])
    return {"inline_keyboard": rows}


def _redraw_draft(conn, draft: dict, profile: dict, locale: str) -> None:
    if draft.get("chat_id") and draft.get("card_message_id"):
        edit_message_text(draft["chat_id"], draft["card_message_id"], draft_card_text(conn, draft, profile, locale),
                          reply_markup=draft_card_markup(draft, profile, locale))


def log_draft(conn, message: dict, profile: dict, *, file_id: str | None, note: str,
              typed: bool) -> int | None:
    """Photo / text / voice → analysis → a draft card. Text that adds to
    or corrects an open draft ("one more slice of bread", "no mayo") patches
    it instead. Returns minus the draft id."""
    from lib import meal_drafts
    from lib.handlers.common import _enforce_quota
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    locale = i18n_mod.locale_of(profile)
    if typed and not file_id:
        open_draft = meal_drafts.newest_open(conn, user_id)
        if open_draft and (meal_drafts.looks_like_addition(note) or diary.looks_like_correction(note)):
            fix_draft(conn, chat_id, user_id, int(open_draft["id"]), note, profile)
            return -int(open_draft["id"])
    if not _enforce_quota(conn, chat_id, user_id, "meal_photo" if file_id else "meal_analysis"):
        return None
    stream = DraftStream(chat_id)
    stream.show(_t("diary_e.analyzing_photo" if file_id else "diary_e.analyzing_text", locale))
    if not stream.active:
        send_chat_action(chat_id, "typing")
    image = None
    if file_id:
        try:
            image = get_file_bytes(file_id)
        except Exception as exc:
            error("diary_analysis_failed", exc=exc, user_id=user_id, kind="photo")
            stream.finish(_t("errors.photo_analysis_failed", locale))
            return None
    prefs = diary.get_prefs(conn, user_id)
    analysis, raw, err_key = analyse_meal(conn, user_id, profile, image=image, note=note,
                                          asks=not prefs.get("hidden_cal_off"))
    if err_key:
        stream.finish(_analysis_failure(conn, err_key, locale))
        return None
    draft_id, _ = create_draft(conn, user_id, profile, analysis, raw, note=note,
                                        file_id=file_id or "", source="chat", chat_id=chat_id)
    draft = meal_drafts.get(conn, user_id, draft_id) or {}
    resp = stream.finish(draft_card_text(conn, draft, profile, locale),
                         reply_markup=draft_card_markup(draft, profile, locale))
    if isinstance(resp, dict) and resp.get("ok"):
        mid = (resp.get("result") or {}).get("message_id")
        if mid:
            meal_drafts.set_card(conn, user_id, draft_id, mid)
    if prefs.get("stage") == "new" and not prefs.get("purpose"):
        send_purpose_question(conn, chat_id, user_id, locale, after_draft=True)
    elif prefs.get("stage") not in ("new", "asked", "questions"):
        from lib.handlers import routine as routine_handlers
        routine_handlers.maybe_offer(conn, chat_id, user_id, locale)
    return -draft_id


def create_draft(conn, user_id: int, profile: dict, analysis: dict, raw: str, *, note: str,
                 file_id: str = "", photo: bytes | None = None, meal_type: str | None = None,
                 source: str = "chat", chat_id: int | None = None) -> tuple[int, bool]:
    """Save the user's open drafts (a new meal arrived), then store this one.
    Shared by the chat and the app. Returns (draft id, had a saved meal before)."""
    from lib import meal_drafts
    now = _now_utc()
    prev = diary.last_meal(conn, user_id)
    newest = meal_drafts.newest_open(conn, user_id)
    times = [t for t in (diary.parse_iso(prev["created_at"]) if prev else None,
                         newest["created_at"] if newest else None) if t is not None]
    prev_at = max(times) if times else None
    meal_drafts.save_all_open(conn, user_id)
    clock_type = diary.meal_type_for_hour(diary.local_dt(profile, now).hour)
    late = diary.is_late_entry(note, prev_at, now, clock_meal_type=clock_type)
    mtype = meal_type or diary.mentioned_meal_type(note)
    tip_key = _maybe_tip(conn, user_id, profile, analysis, mtype or clock_type)
    draft_id = meal_drafts.create(conn, user_id, analysis, raw, note=note, file_id=file_id, photo=photo,
                                  meal_type=mtype, source=source, chat_id=chat_id, tip_key=tip_key, late=late)
    return draft_id, prev is not None or newest is not None


def fix_draft(conn, chat_id: int, user_id: int, draft_id: int, correction: str, profile: dict) -> bool:
    """A correction in words applied to an open draft; the draft card moves
    to the bottom of the chat."""
    from lib import meal_drafts
    from lib.handlers.common import _enforce_quota
    locale = i18n_mod.locale_of(profile)
    set_awaiting_input(conn, user_id, None)
    draft = meal_drafts.get(conn, user_id, draft_id)
    if not draft or draft["status"] != "open":
        if draft and draft.get("saved_meal_id"):
            return fix_meal(conn, chat_id, user_id, int(draft["saved_meal_id"]), correction, profile)
        send_message(chat_id, _t("drafts.gone", locale))
        return True
    if not _enforce_quota(conn, chat_id, user_id, "draft_fix"):
        return True
    stream = DraftStream(chat_id)
    stream.show(_t("diary_e.recalculating", locale))
    new, raw, err_key = corrected_analysis(conn, user_id, profile, draft["analysis"], correction,
                                           before_record=lambda: meal_drafts.flush_edits(conn, user_id, draft_id))
    if err_key:
        stream.finish(_t(err_key, locale))
        return True
    new["asks"], new["asks_done"], new["_learned"] = [], [], True
    quota_ledger.settle(conn, "success")
    if not meal_drafts.update(conn, user_id, draft_id, new, raw, since=draft.get("updated_at")):
        # Answered, edited or saved while the model was busy: keep that.
        stream.finish(_t("drafts.changed", locale))
        return True
    if draft.get("card_message_id"):
        edit_message_reply_markup(chat_id, draft["card_message_id"], {"inline_keyboard": []})
    draft = meal_drafts.get(conn, user_id, draft_id) or draft
    resp = stream.finish(draft_card_text(conn, draft, profile, locale),
                         reply_markup=draft_card_markup(draft, profile, locale))
    if isinstance(resp, dict) and resp.get("ok") and (resp.get("result") or {}).get("message_id"):
        meal_drafts.set_card(conn, user_id, draft_id, resp["result"]["message_id"])
    return True


def after_draft_saved(conn, user_id: int, res: dict, *, auto: bool) -> None:
    """A draft just went into ``meals``: its chat card becomes the short
    saved card (and the first meal starts the trial)."""
    draft = res["draft"]
    profile = get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    chat_id = draft.get("chat_id")
    if draft.get("source") == "chat" and chat_id:
        meal = diary.get_meal(conn, int(res["meal_id"]), user_id)
        if meal and draft.get("card_message_id"):
            a = draft.get("analysis") or {}
            for key in ("_dish", "estimated_portion"):
                if a.get(key) is not None:
                    meal[key] = a[key]
            _load_providers(CARD_PROVIDERS, user_id)
            asks = {"when"} if draft.get("late") else set()
            head = _t("drafts.autosaved_header" if auto else "drafts.saved_header", locale)
            resp = edit_message_text(chat_id, draft["card_message_id"],
                                     head + "\n" + card_text(conn, meal, profile, asks, draft.get("tip_key"), locale),
                                     reply_markup=card_markup(meal, profile, asks, locale, short=True))
            if isinstance(resp, dict) and resp.get("ok"):
                diary.set_meal_meta(conn, int(res["meal_id"]), user_id, card_message_id=draft["card_message_id"])
        if res.get("prev") is None:
            _start_trial_if_eligible(conn, chat_id, user_id, profile)
    elif res.get("prev") is None:
        try:
            from lib import billing
            billing.start_trial_if_eligible(conn, user_id)
        except Exception as exc:
            safe_rollback(conn)
            error("draft_trial_start_failed", exc=exc, user_id=user_id)
    if draft.get("source") != "chat":
        # The chat card plans the wellbeing question through its hooks; a
        # draft saved from the app has no card, so plan it here.
        from lib import wellbeing
        wellbeing.plan_after_app_save(conn, user_id, int(res["meal_id"]))


def quick_log_button(conn, user_id: int, locale: str) -> dict:
    from lib import meal_drafts
    on = meal_drafts.quick_log(conn, user_id)
    return _btn(_t("drafts.quick_on_btn" if on else "drafts.quick_off_btn", locale),
                f"{DRAFT_PREFIX}quick:{0 if on else 1}")


def handle_draft_callback(conn, cb: dict, profile: dict) -> None:
    from lib import meal_drafts
    from lib.handlers.common import cb_int
    cb_id = cb["id"]
    data = cb.get("data", "")
    user_id = cb["from"]["id"]
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id", user_id)
    message_id = message.get("message_id")
    locale = i18n_mod.locale_of(profile)
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "quick":
        on = parts[2:3] == ["1"]
        meal_drafts.set_quick_log(conn, user_id, on)
        answer_callback_query(cb_id, _t("drafts.quick_on_toast" if on else "drafts.quick_off_toast", locale))
        markup = message.get("reply_markup") or {}
        rows = [[quick_log_button(conn, user_id, locale) if str(b.get("callback_data", "")).startswith(
            f"{DRAFT_PREFIX}quick:") else b for b in row] for row in markup.get("inline_keyboard") or []]
        if message_id and rows:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": rows})
        return

    draft_id = cb_int(data, 2)
    draft = meal_drafts.get(conn, user_id, draft_id) if draft_id else None
    if draft is None or draft["status"] == "saving":
        answer_callback_query(cb_id, _t("drafts.gone", locale))
        if message_id and draft is None:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
        return
    if draft["status"] == "saved":
        answer_callback_query(cb_id, _t("drafts.toast_saved", locale))
        return
    dish = _html.escape(((draft.get("analysis") or {}).get("dish_name") or "")[:40], quote=False)

    if action == "ok":
        res = meal_drafts.confirm(conn, user_id, int(draft_id), profile)
        answer_callback_query(cb_id, _t("drafts.toast_saved", locale))
        if res and not res["already"]:
            after_draft_saved(conn, user_id, res, auto=False)
        return

    if action == "del":
        if not meal_drafts.discard(conn, user_id, int(draft_id)):
            # Saved a moment ago (auto-save): it is in the diary, not gone.
            answer_callback_query(cb_id, _t("drafts.toast_saved", locale))
            return
        answer_callback_query(cb_id, _t("drafts.toast_discarded", locale))
        if message_id:
            edit_message_text(chat_id, message_id, _t("drafts.discarded", locale, dish=dish))
        return

    if action == "fix":
        answer_callback_query(cb_id, _t("toast.waiting_text", locale))
        diary.set_prefs(conn, user_id, fix_meal_id=-int(draft_id), fix_set_at=_now_utc().isoformat())
        set_awaiting_input(conn, user_id, diary.FIX_STATE)
        send_message(chat_id, _t("diary_e.fix_prompt", locale, dish=dish))
        return

    if action == "a":
        qi, oi = cb_int(data, 3), cb_int(data, 4)
        asks = (draft.get("analysis") or {}).get("asks") or []
        if qi is None or oi is None or not 0 <= qi < len(asks) or not 0 <= oi < len(asks[qi].get("options") or []):
            answer_callback_query(cb_id, _t("toast.option_unavailable", locale))
            return
        before = float(((draft.get("analysis") or {}).get("nutrition") or {}).get("calories") or 0)
        new = meal_drafts.apply_option(draft["analysis"], asks[qi]["id"], asks[qi]["options"][oi]["id"])
        if new is None:
            answer_callback_query(cb_id, _t("toast.option_unavailable", locale))
            return
        if not meal_drafts.update(conn, user_id, int(draft_id), new, since=draft.get("updated_at")):
            answer_callback_query(cb_id, _t("drafts.changed", locale))
            return
        delta = round(float((new.get("nutrition") or {}).get("calories") or 0) - before)
        answer_callback_query(cb_id, _t("drafts.toast_answer", locale, kcal=f"{delta:+d}") if delta
                              else _t("toast.saved_check", locale))
        _redraw_draft(conn, meal_drafts.get(conn, user_id, int(draft_id)) or draft, profile, locale)
        return

    if action == "alt":
        idx = cb_int(data, 3)
        alts = _alternatives(_draft_meal(draft, profile))
        if idx is None or not 1 <= idx <= len(alts):
            answer_callback_query(cb_id, _t("toast.option_unavailable", locale))
            return
        chosen = alts[idx - 1]
        previous = draft["analysis"]
        new = candidate_to_analysis(chosen, base=previous)
        new["_learned"] = True
        # The hand edits so far are recorded first (inside update), then the pick.
        if not meal_drafts.update(conn, user_id, int(draft_id), new, since=draft.get("updated_at")):
            answer_callback_query(cb_id, _t("drafts.changed", locale))
            return
        try:
            personalization_mod.record_correction(conn, user_id, source="pick_alt",
                                                  original=previous, corrected=new)
        except Exception as exc:
            error("record_correction_failed", exc=exc, user_id=user_id)
        answer_callback_query(cb_id, "✓ " + chosen["name"][:40])
        _redraw_draft(conn, meal_drafts.get(conn, user_id, int(draft_id)) or draft, profile, locale)
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", locale))
