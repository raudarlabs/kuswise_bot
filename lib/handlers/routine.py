"""Telegram side of the daily routine (flag ``routine``): the "tell me about
yourself" conversation, the ``/routine`` settings card, reminder buttons.
Rules, storage and the reminder job are in ``lib/routine.py``.

Callbacks (prefix ``rt:``):

* ``cfg``                       settings card;
* ``iv:start|skip|stop``        the conversation; ``iv:ok|redo|no`` its draft;
* ``on:b|m|w|n``                turn reminders on after the conversation;
* ``tg:m|w``, ``ed:m|w``        switches and "edit times" in the card;
* ``test``                      show what reminders look like;
* ``eat``, ``z:<slot>``, ``off:m|w``, ``resume``   buttons under a reminder;
* ``later``                     dismiss the one-off invitation.

Text states: ``routine_q`` (an answer in the conversation), ``routine_meals``
and ``routine_water`` (times typed in the settings).
"""
from __future__ import annotations

from lib import i18n as i18n_mod
from lib import routine as rt
from lib import scheduler
from lib import targets
from lib.database import get_profile, set_awaiting_input, update_profile
from lib.log import error
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    send_message,
)

PREFIX = rt.PREFIX
STATE_Q = "routine_q"
STATE_MEALS = "routine_meals"
STATE_WATER = "routine_water"
STATES = (STATE_Q, STATE_MEALS, STATE_WATER)
QUOTA_ACTION = "routine_interview"


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(key, locale=locale, **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": f"{PREFIX}{data}"}


def _clear_buttons(cb: dict) -> None:
    message = cb.get("message") or {}
    chat_id, message_id = (message.get("chat") or {}).get("id"), message.get("message_id")
    if chat_id and message_id:
        edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------

def start_button(locale: str) -> dict:
    return _btn(_t("routine.btn_start", locale), "iv:start")


def profile_button(locale: str) -> dict:
    return _btn(_t("routine.profile_btn", locale), "cfg")


def maybe_offer(conn, chat_id: int, user_id: int, locale: str) -> bool:
    """The one-off invitation after the first couple of meals. Never raises."""
    try:
        if not rt.should_offer(conn, user_id):
            return False
        rt.save(conn, user_id, offered_at=rt._now())
        send_message(chat_id, _t("routine.offer", locale), reply_markup={"inline_keyboard": [
            [start_button(locale)], [_btn(_t("routine.btn_later", locale), "later")]]})
        return True
    except Exception as exc:
        error("routine_offer_failed", exc=exc, user_id=user_id)
        rt._rollback(conn)
        return False


def send_card(conn, chat_id: int, user_id: int, profile: dict | None) -> None:
    locale = i18n_mod.locale_of(profile)
    if not rt.enabled(user_id):
        send_message(chat_id, _t("routine.disabled", locale))
        return
    prefs = rt.get(conn, user_id)
    text, markup = card(prefs, profile, locale)
    send_message(chat_id, text, reply_markup=markup)


def card(prefs: rt.Prefs, profile: dict | None, locale: str) -> tuple[str, dict]:
    on, off = _t("routine.state_on", locale), _t("routine.state_off", locale)
    lines = [_t("routine.card_title", locale), ""]
    lines.append(_t("routine.card_meals", locale, meals=rt.meals_line(prefs.meals, locale))
                 if prefs.meals else _t("routine.card_meals_empty", locale))
    lines.append(_t("routine.card_water", locale, water=", ".join(prefs.water_times))
                 if prefs.water_times else _t("routine.card_water_empty", locale))
    if prefs.paused_at:
        lines += ["", _t("routine.card_paused", locale)]
    else:
        due = rt.next_due(prefs, profile)
        if due:
            lines += ["", _t("routine.card_next", locale, time=due.strftime("%H:%M"))]
    if (profile or {}).get("nudge_optout") and prefs.any_on:
        lines += ["", _t("routine.quiet_note", locale)]
    lines += ["", _t("routine.card_hint", locale)]
    if not scheduler.qstash_enabled():
        # No exact-time wake-ups configured: jobs run on the hourly sweep.
        lines.append(_t("routine.card_hint_hourly", locale))
    rows = [
        [_btn(_t("routine.btn_toggle_meals", locale, state=on if prefs.meals_on else off), "tg:m")],
        [_btn(_t("routine.btn_toggle_water", locale, state=on if prefs.water_on else off), "tg:w")],
        [_btn(_t("routine.btn_edit_meals", locale), "ed:m"),
         _btn(_t("routine.btn_edit_water", locale), "ed:w")],
        [_btn(_t("routine.btn_test", locale), "test")],
        [start_button(locale)],
    ]
    if prefs.paused_at:
        rows.insert(0, [_btn(_t("routine.btn_resume", locale), "resume")])
    return "\n".join(lines), {"inline_keyboard": rows}


# ---------------------------------------------------------------------------
# the conversation
# ---------------------------------------------------------------------------

def start_interview(conn, chat_id: int, user_id: int, profile: dict | None) -> None:
    locale = i18n_mod.locale_of(profile)
    questions = rt.interview_questions(profile)
    rt.save(conn, user_id, interview={"q": questions, "i": 0, "a": {}, "changed": []})
    send_message(chat_id, _t("routine.intro", locale))
    _ask(conn, chat_id, user_id, profile, questions, 0)


def _ask(conn, chat_id: int, user_id: int, profile: dict | None, questions: list[str], i: int) -> None:
    locale = i18n_mod.locale_of(profile)
    key = questions[i]
    set_awaiting_input(conn, user_id, STATE_Q)
    text = (_t("routine.progress", locale, i=i + 1, n=len(questions)) + "\n\n"
            + _t(f"routine.q_{key}", locale, current=(profile or {}).get("weight_kg")))
    send_message(chat_id, text, reply_markup={"inline_keyboard": [[
        _btn(_t("routine.btn_skip", locale), "iv:skip"),
        _btn(_t("routine.btn_stop", locale), "iv:stop")]]})


def _advance(conn, chat_id: int, user_id: int, profile: dict | None, state: dict) -> None:
    state["i"] = int(state.get("i") or 0) + 1
    questions = state.get("q") or []
    if state["i"] < len(questions):
        rt.save(conn, user_id, interview=state)
        _ask(conn, chat_id, user_id, profile, questions, state["i"])
        return
    _finish(conn, chat_id, user_id, profile, state)


def _answer(conn, chat_id: int, user_id: int, text: str, profile: dict | None, state: dict) -> None:
    locale = i18n_mod.locale_of(profile)
    questions = state.get("q") or []
    i = int(state.get("i") or 0)
    if i >= len(questions):
        _finish(conn, chat_id, user_id, profile, state)
        return
    key = questions[i]
    if key in rt.NUMBER_RANGES:
        lo, hi = rt.NUMBER_RANGES[key]
        value = rt.parse_number(text)
        if value is None or not (lo <= value <= hi):
            send_message(chat_id, _t(f"routine.bad_{key}", locale, lo=lo, hi=hi))
            return
        if key == "age":
            update_profile(conn, user_id, age=int(value))
        else:
            problem = rt.target_problem((profile or {}).get("goal"), (profile or {}).get("weight_kg"), value)
            if problem:
                send_message(chat_id, _t(f"routine.target_mismatch_{problem}", locale,
                                         current=(profile or {}).get("weight_kg")))
                return
            update_profile(conn, user_id, target_weight_kg=float(value))
        state.setdefault("changed", []).append(key)
    else:
        state.setdefault("a", {})[key] = " ".join(text.split())[:rt.ANSWER_MAX_CHARS]
    _advance(conn, chat_id, user_id, profile, state)


def _finish(conn, chat_id: int, user_id: int, profile: dict | None, state: dict) -> None:
    """All questions done: recalculate the norm if the numbers changed, turn
    the free answers into a draft, show it. Nothing else is stored yet."""
    from lib.config import language_for_locale
    from lib.handlers.common import _enforce_quota
    locale = i18n_mod.locale_of(profile)
    set_awaiting_input(conn, user_id, None)
    new_norm = None
    if state.get("changed"):
        try:
            new_norm = targets.recompute_norm(conn, user_id, get_profile(conn, user_id) or {})
        except Exception as exc:
            error("routine_recompute_failed", exc=exc, user_id=user_id)
            rt._rollback(conn)
    answers = state.get("a") or {}
    model_data = None
    if answers and _enforce_quota(conn, chat_id, user_id, QUOTA_ACTION):
        send_message(chat_id, _t("routine.thinking", locale))
        try:
            model_data = rt.summarize(answers, language_for_locale(locale))
        except Exception as exc:
            error("routine_summarize_failed", exc=exc, user_id=user_id)
    draft = rt.build_draft(answers, model_data)
    has_content = bool(draft["meals"] or draft["facts"] or draft["summary"] or draft["water_ml"])
    if not has_content:
        rt.save(conn, user_id, interview=None)
        parts = [_t("routine.summary_empty", locale)]
        if new_norm:
            parts.insert(0, _t("routine.summary_norm", locale, cal=new_norm))
        send_message(chat_id, "\n\n".join(parts))
        return
    # From here only the draft is kept: the raw answers are gone.
    rt.save(conn, user_id, interview={"draft": draft})
    if model_data:
        from lib import quota_ledger
        quota_ledger.settle(conn, "success")
    lines = [_t("routine.summary_title", locale), ""]
    if draft["summary"]:
        lines += [rt.esc(draft["summary"]), ""]
    lines.append(_t("routine.summary_meals", locale, meals=rt.meals_line(draft["meals"], locale))
                 if draft["meals"] else _t("routine.summary_no_meals", locale))
    if draft["water_ml"]:
        lines.append(_t("routine.summary_water", locale, ml=draft["water_ml"]))
    if new_norm:
        lines.append(_t("routine.summary_norm", locale, cal=new_norm))
    if draft["facts"]:
        lines += ["", _t("routine.summary_facts", locale)] + [f"• {rt.esc(f)}" for f in draft["facts"]]
    if draft.get("health_hint"):
        lines += ["", _t("routine.summary_health", locale)]
    lines += ["", _t("routine.summary_confirm", locale)]
    send_message(chat_id, "\n".join(lines), reply_markup={"inline_keyboard": [
        [_btn(_t("routine.btn_save", locale), "iv:ok")],
        [_btn(_t("routine.btn_redo", locale), "iv:redo"),
         _btn(_t("routine.btn_discard", locale), "iv:no")]]})


def _save_draft(conn, chat_id: int, user_id: int, profile: dict | None, prefs: rt.Prefs) -> None:
    locale = i18n_mod.locale_of(profile)
    draft = (prefs.interview or {}).get("draft")
    if not isinstance(draft, dict):
        send_message(chat_id, _t("routine.draft_gone", locale))
        return
    result = rt.apply_draft(conn, user_id, draft, prefs)
    send_message(chat_id, _t("routine.saved" if result["facts_added"] else "routine.saved_plain", locale))
    water = ", ".join(result["water_times"])
    if result["meals"]:
        send_message(chat_id, _t("routine.ask_reminders", locale,
                                 meals=rt.meals_line(result["meals"], locale), water=water),
                     reply_markup={"inline_keyboard": [
                         [_btn(_t("routine.btn_on_both", locale), "on:b")],
                         [_btn(_t("routine.btn_on_meals", locale), "on:m"),
                          _btn(_t("routine.btn_on_water", locale), "on:w")],
                         [_btn(_t("routine.btn_on_none", locale), "on:n")]]})
    else:
        send_message(chat_id, _t("routine.ask_reminders_water_only", locale, water=water),
                     reply_markup={"inline_keyboard": [
                         [_btn(_t("routine.btn_on_water", locale), "on:w"),
                          _btn(_t("routine.btn_on_none", locale), "on:n")]]})


def _switch(conn, chat_id: int, user_id: int, profile: dict | None, *, meals: bool | None = None,
            water: bool | None = None, announce: bool = True) -> rt.Prefs:
    """Set the switches, re-plan, tell the user when the next one comes."""
    locale = i18n_mod.locale_of(profile)
    fields = {"paused_at": None, "unanswered": 0}
    if meals is not None:
        fields["meals_on"] = meals
    if water is not None:
        fields["water_on"] = water
    rt.save(conn, user_id, **fields)
    prefs = rt.get(conn, user_id)
    if prefs.water_on and not prefs.water_times:
        rt.save(conn, user_id, water_times=rt.default_water_times(prefs.meals))
        prefs = rt.get(conn, user_id)
    rt.replan(conn, user_id, profile, prefs)
    if announce:
        if prefs.any_on:
            due = rt.next_due(prefs, profile)
            text = (_t("routine.on_done", locale, time=due.strftime("%H:%M")) if due
                    else _t("routine.on_done_no_next", locale))
            if (profile or {}).get("nudge_optout"):
                text += "\n\n" + _t("routine.quiet_note", locale)
        else:
            text = _t("routine.on_none", locale)
        send_message(chat_id, text)
    return prefs


def _ask_times(conn, chat_id: int, user_id: int, locale: str, kind: str) -> None:
    set_awaiting_input(conn, user_id, STATE_MEALS if kind == "m" else STATE_WATER)
    key, n = (("routine.ask_meal_times", rt.MAX_MEAL_SLOTS) if kind == "m"
              else ("routine.ask_water_times", rt.MAX_WATER_SLOTS))
    send_message(chat_id, _t(key, locale, n=n))


# ---------------------------------------------------------------------------
# callbacks
# ---------------------------------------------------------------------------

def handle_callback(conn, cb: dict) -> None:
    cb_id = cb.get("id")
    user_id = (cb.get("from") or {}).get("id")
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or user_id
    profile = get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    parts = (cb.get("data") or "")[len(PREFIX):].split(":", 1)
    kind, arg = parts[0], (parts[1] if len(parts) > 1 else "")

    if not rt.enabled(user_id):
        answer_callback_query(cb_id, _t("routine.disabled", locale))
        return

    if kind == "cfg":
        answer_callback_query(cb_id)
        send_card(conn, chat_id, user_id, profile)
        return

    if kind == "later":
        answer_callback_query(cb_id)
        _clear_buttons(cb)
        send_message(chat_id, _t("routine.offer_later", locale))
        return

    if kind == "iv":
        _interview_callback(conn, cb, chat_id, user_id, profile, locale, arg)
        return

    if kind == "on" and arg in ("b", "m", "w", "n"):
        answer_callback_query(cb_id, _t("toast.saved", locale))
        _clear_buttons(cb)
        _switch(conn, chat_id, user_id, profile, meals=arg in ("b", "m"), water=arg in ("b", "w"))
        return

    if kind == "tg" and arg in ("m", "w"):
        prefs = rt.get(conn, user_id)
        if arg == "m" and not prefs.meals_on and not prefs.meals:
            answer_callback_query(cb_id)
            _ask_times(conn, chat_id, user_id, locale, "m")
            return
        answer_callback_query(cb_id, _t("toast.saved", locale))
        if arg == "m":
            prefs = _switch(conn, chat_id, user_id, profile, meals=not prefs.meals_on, announce=False)
        else:
            prefs = _switch(conn, chat_id, user_id, profile, water=not prefs.water_on, announce=False)
        _clear_buttons(cb)
        text, markup = card(prefs, profile, locale)
        send_message(chat_id, text, reply_markup=markup)
        return

    if kind == "ed" and arg in ("m", "w"):
        answer_callback_query(cb_id)
        _ask_times(conn, chat_id, user_id, locale, arg)
        return

    if kind == "test":
        answer_callback_query(cb_id)
        prefs = rt.get(conn, user_id)
        send_message(chat_id, _t("routine.test_intro", locale))
        meal_time = prefs.meals[0]["time"] if prefs.meals else "13:00"
        for slot in (f"m:{meal_time}", f"w:{(prefs.water_times or ['15:00'])[0]}"):
            text, markup = rt.reminder_message(conn, user_id, prefs, slot, locale)
            send_message(chat_id, text, reply_markup=markup)
        return

    if kind == "eat":
        answer_callback_query(cb_id)
        rt.touch(conn, user_id)
        from lib.handlers.plan import _run_suggest_meal
        _run_suggest_meal(conn, chat_id, user_id, profile, pantry="",
                          extra_hint=rt.suggest_hint(conn, user_id, profile))
        return

    if kind == "z" and arg[:2] in ("m:", "w:") and rt.valid_time(arg[2:]):
        rt.touch(conn, user_id)
        due = rt.snooze(conn, user_id, arg)
        local = due.astimezone(rt._tz(profile))
        answer_callback_query(cb_id, _t("routine.snoozed", locale, time=local.strftime("%H:%M")))
        _clear_buttons(cb)
        return

    if kind == "off" and arg in ("m", "w"):
        answer_callback_query(cb_id, _t("toast.saved", locale))
        _clear_buttons(cb)
        if arg == "m":
            _switch(conn, chat_id, user_id, profile, meals=False, announce=False)
        else:
            _switch(conn, chat_id, user_id, profile, water=False, announce=False)
        send_message(chat_id, _t("routine.off_meals" if arg == "m" else "routine.off_water", locale))
        return

    if kind == "resume":
        answer_callback_query(cb_id, _t("toast.saved", locale))
        _clear_buttons(cb)
        rt.resume(conn, user_id, profile)
        send_message(chat_id, _t("routine.resumed", locale))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", locale))


def _interview_callback(conn, cb: dict, chat_id: int, user_id: int, profile: dict,
                        locale: str, arg: str) -> None:
    cb_id = cb.get("id")
    if arg in ("start", "redo"):
        answer_callback_query(cb_id)
        if arg == "redo":
            _clear_buttons(cb)
        start_interview(conn, chat_id, user_id, profile)
        return
    prefs = rt.get(conn, user_id)
    state = prefs.interview or {}
    if arg == "stop":
        answer_callback_query(cb_id)
        _clear_buttons(cb)
        set_awaiting_input(conn, user_id, None)
        rt.save(conn, user_id, interview=None)
        send_message(chat_id, _t("routine.stopped", locale))
        return
    if arg == "skip":
        answer_callback_query(cb_id)
        _clear_buttons(cb)
        if "q" not in state:
            send_message(chat_id, _t("routine.draft_gone", locale))
            return
        _advance(conn, chat_id, user_id, profile, state)
        return
    if arg == "ok":
        answer_callback_query(cb_id, _t("toast.saved", locale))
        _clear_buttons(cb)
        _save_draft(conn, chat_id, user_id, profile, prefs)
        return
    if arg == "no":
        answer_callback_query(cb_id)
        _clear_buttons(cb)
        rt.save(conn, user_id, interview=None)
        send_message(chat_id, _t("routine.discarded", locale))
        return
    answer_callback_query(cb_id, _t("toast.unknown_action", locale))


# ---------------------------------------------------------------------------
# typed input
# ---------------------------------------------------------------------------

def on_text(conn, chat_id: int, user_id: int, text: str, profile: dict | None) -> bool:
    """An answer in the conversation, or times typed in the settings.
    True = handled. A slash command always leaves the state."""
    state_name = (profile or {}).get("awaiting_input_type")
    if state_name not in STATES or not text:
        return False
    if text.startswith("/") or not rt.enabled(user_id):
        set_awaiting_input(conn, user_id, None)
        if profile is not None:
            profile["awaiting_input_type"] = None
        return False
    locale = i18n_mod.locale_of(profile)

    if state_name == STATE_Q:
        state = rt.get(conn, user_id).interview or {}
        if "q" not in state:
            # the conversation expired or was stopped elsewhere: not an answer
            set_awaiting_input(conn, user_id, None)
            if profile is not None:
                profile["awaiting_input_type"] = None
            return False
        _answer(conn, chat_id, user_id, text, profile, state)
        return True

    limit = rt.MAX_MEAL_SLOTS if state_name == STATE_MEALS else rt.MAX_WATER_SLOTS
    times = rt.parse_times(text, limit)
    if not times:
        # Not times at all: leave the state so a typed meal is never trapped
        # here (CLAUDE.md scar 5.10).
        set_awaiting_input(conn, user_id, None)
        if profile is not None:
            profile["awaiting_input_type"] = None
        return False
    set_awaiting_input(conn, user_id, None)
    if state_name == STATE_MEALS:
        rt.save(conn, user_id, meals=rt.meals_from_times(times))
        prefs = _switch(conn, chat_id, user_id, profile, meals=True, announce=False)
        shown = rt.meals_line(prefs.meals, locale)
    else:
        rt.save(conn, user_id, water_times=times)
        prefs = _switch(conn, chat_id, user_id, profile, water=True, announce=False)
        shown = ", ".join(prefs.water_times)
    send_message(chat_id, _t("routine.times_saved", locale, times=shown))
    text_card, markup = card(prefs, profile, locale)
    send_message(chat_id, text_card, reply_markup=markup)
    return True
