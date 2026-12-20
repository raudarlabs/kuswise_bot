"""Training days: the weekday picker, the "training today" button, and the
one-off age / height questions for the direct tone.

Callbacks (prefix ``trn:``):

* ``trn:cfg``                 — open the weekday picker (from /profile);
* ``trn:d:<0-6>:<p|o>``       — toggle a weekday (``o`` = inside onboarding);
* ``trn:ok:<p|o>``            — done;
* ``trn:t:<YYYY-MM-DD>:<1|0>`` — mark that date as a training / rest day.

The rules and storage live in ``lib/targets.py``.
"""
from __future__ import annotations

import re

from lib import i18n as i18n_mod
from lib import targets
from lib.database import get_profile, set_awaiting_input, update_profile
from lib.log import error
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    send_message,
)

PREFIX = "trn:"
TONE_STATES = ("tone_age", "tone_height")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BUCKETS = ((0, "0"), (2, "1-2"), (4, "3-4"), (6, "5-6"), (7, "7"))


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(key, locale=locale, **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def gym_bucket(n_days: int) -> str:
    """The legacy ``gym_per_week`` bucket for ``n_days`` (kept in sync so
    the old column, prompts and the admin panel stay meaningful)."""
    for top, label in _BUCKETS:
        if n_days <= top:
            return label
    return "7"


def days_label(days, locale: str) -> str:
    if not days:
        return _t("training.no_days", locale)
    return ", ".join(_t(f"training.day.{d}", locale) for d in sorted(days))


def days_keyboard(days, locale: str, origin: str = "p", extra_rows=None) -> dict:
    def cell(d: int) -> dict:
        name = _t(f"training.day.{d}", locale)
        return _btn(("✅ " + name) if d in days else name, f"{PREFIX}d:{d}:{origin}")
    rows = [[cell(d) for d in (0, 1, 2, 3)], [cell(d) for d in (4, 5, 6)],
            [_btn(_t("training.btn_done", locale), f"{PREFIX}ok:{origin}")]]
    return {"inline_keyboard": rows + list(extra_rows or [])}


def ask_days(conn, chat_id: int, user_id: int, locale: str, origin: str = "p",
             profile: dict | None = None, extra_rows=None) -> None:
    days = targets.get_days(conn, user_id)
    if origin == "o":
        text = _t("training.ask_days", locale)
    else:
        text = _t("training.days_title", locale, kcal=targets.bonus(profile)["kcal"])
    send_message(chat_id, text, reply_markup=days_keyboard(days, locale, origin, extra_rows))


def profile_button(locale: str) -> dict:
    return _btn(_t("training.profile_btn", locale), f"{PREFIX}cfg")


def today_row(conn, user_id: int, profile: dict | None, day: str, locale: str) -> list[dict]:
    """The one-button row for /today: flips the day between training and rest."""
    training = targets.is_training_day(targets.get_days(conn, user_id), day,
                                       targets.get_mark(conn, user_id, day))
    if training:
        return [_btn(_t("training.btn_today_off", locale), f"{PREFIX}t:{day}:0")]
    return [_btn(_t("training.btn_today_on", locale), f"{PREFIX}t:{day}:1")]


def _message_ids(cb: dict) -> tuple[int | None, int | None]:
    message = cb.get("message") or {}
    return (message.get("chat") or {}).get("id"), message.get("message_id")


def _rows_with(cb: dict, new_row: list[dict]) -> list[list[dict]]:
    """The message's keyboard with our ``trn:t:`` row swapped for ``new_row``."""
    rows = (((cb.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard")) or []
    out, done = [], False
    for row in rows:
        if any(str(b.get("callback_data", "")).startswith(f"{PREFIX}t:") for b in row):
            if not done:
                out.append(new_row)
                done = True
        else:
            out.append(row)
    if not done:
        out.append(new_row)
    return out


def handle_callback(conn, cb: dict) -> None:
    cb_id = cb.get("id")
    user_id = (cb.get("from") or {}).get("id")
    chat_id, message_id = _message_ids(cb)
    profile = get_profile(conn, user_id) or {}
    locale = i18n_mod.locale_of(profile)
    parts = (cb.get("data") or "")[len(PREFIX):].split(":")
    kind = parts[0]

    if kind == "cfg":
        answer_callback_query(cb_id)
        ask_days(conn, chat_id, user_id, locale, "p", profile)
        return

    if kind == "d" and len(parts) >= 3 and parts[1].isdigit() and int(parts[1]) in targets.WEEKDAYS:
        origin = "o" if parts[2] == "o" else "p"
        days = targets.get_days(conn, user_id)
        days ^= {int(parts[1])}
        targets.set_days(conn, user_id, days)
        answer_callback_query(cb_id)
        if chat_id and message_id:
            old = (((cb.get("message") or {}).get("reply_markup") or {}).get("inline_keyboard")) or []
            extra = [r for r in old if not any(
                str(b.get("callback_data", "")).startswith(PREFIX) for b in r)]
            edit_message_reply_markup(chat_id, message_id, days_keyboard(days, locale, origin, extra))
        return

    if kind == "ok":
        origin = "o" if len(parts) > 1 and parts[1] == "o" else "p"
        days = targets.get_days(conn, user_id)
        targets.set_days(conn, user_id, days)          # creates the row even when empty
        update_profile(conn, user_id, gym_per_week=gym_bucket(len(days)))
        answer_callback_query(cb_id, _t("toast.saved", locale))
        if chat_id and message_id:
            edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
        if days:
            text = _t("training.days_saved", locale, days=days_label(days, locale),
                      kcal=targets.bonus(profile)["kcal"])
        else:
            text = _t("training.days_none", locale)
        send_message(chat_id, text)
        if origin == "o":
            from lib.handlers import diary as diary_handlers
            first_name = (cb.get("from") or {}).get("first_name")
            diary_handlers._continue_questions(conn, chat_id, user_id, locale, first_name)
        return

    if kind == "t" and len(parts) >= 3 and _DATE_RE.match(parts[1]) and parts[2] in ("0", "1"):
        day, trained = parts[1], parts[2] == "1"
        targets.set_mark(conn, user_id, day, trained)
        tg = targets.for_day(conn, user_id, profile, day)
        answer_callback_query(cb_id, _t("toast.saved", locale))
        if chat_id and message_id:
            edit_message_reply_markup(chat_id, message_id, {
                "inline_keyboard": _rows_with(cb, today_row(conn, user_id, profile, day, locale))})
        if tg["calories"]:
            key = "training.marked_on" if trained else "training.marked_off"
            send_message(chat_id, _t(key, locale, total=tg["calories"], kcal=targets.bonus(profile)["kcal"]))
        return

    answer_callback_query(cb_id, _t("toast.unknown_action", locale))


# ---------- age and height for the direct tone ----------

def missing_for_direct(profile: dict | None) -> str | None:
    """What the direct tone still needs to know: ``"age"`` (18+ rule), then
    ``"height"`` (BMI check, only when the weight is known), else None. The
    basic onboarding asks neither, so they are asked once, at this moment."""
    p = profile or {}
    if not p.get("age"):
        return "age"
    if p.get("weight_kg") and not p.get("height_cm"):
        return "height"
    return None


def ask_for_direct(conn, chat_id: int, user_id: int, profile: dict | None) -> None:
    what = missing_for_direct(profile)
    if not what:
        return
    set_awaiting_input(conn, user_id, f"tone_{what}")
    send_message(chat_id, _t(f"training.tone_ask_{what}", i18n_mod.locale_of(profile)))


def on_text(conn, chat_id: int, user_id: int, text: str, profile: dict | None) -> bool:
    """The age / height answer for the direct tone. True = handled. Anything
    that is not a number abandons the question (no input state may trap a
    typed meal, CLAUDE.md scar 5.10) and the tone stays as it was."""
    state = (profile or {}).get("awaiting_input_type")
    if state not in TONE_STATES or not text or text.startswith("/"):
        return False
    from lib import targets
    from lib import tone as tone_mod
    locale = i18n_mod.locale_of(profile)
    what = state[len("tone_"):]
    cleaned = re.sub(r"\s*(cm|см|years|y\.o\.|років|роки|рік)\.?$", "",  # noqa: i18n
                     text.strip().lower().replace(",", "."))
    try:
        value = float(cleaned)
    except ValueError:
        set_awaiting_input(conn, user_id, None)
        if profile is not None:
            profile["awaiting_input_type"] = None
        return False
    from lib.age_policy import MIN_AGE, MAX_AGE
    lo, hi = (MIN_AGE, MAX_AGE) if what == "age" else (100, 250)
    if not (lo <= value <= hi) or (what == "age" and not value.is_integer()):
        send_message(chat_id, _t(f"training.tone_{what}_range", locale))
        return True
    if what == "age":
        if value < 18:
            send_message(chat_id, _t("age.guidance", locale))
        update_profile(conn, user_id, age=int(value))
    else:
        update_profile(conn, user_id, height_cm=int(round(value)))
    set_awaiting_input(conn, user_id, None)
    fresh = get_profile(conn, user_id) or {}
    if what == "age":
        try:
            targets.recompute_norm(conn, user_id, fresh)   # age feeds the norm
        except Exception as exc:
            error("tone_age_recompute_failed", exc=exc, user_id=user_id)
        if int(value) < tone_mod.MIN_AGE_DIRECT:
            send_message(chat_id, _t("tone.direct_unavailable", locale))
            return True
        if missing_for_direct(fresh):
            ask_for_direct(conn, chat_id, user_id, fresh)
            return True
    try:
        if tone_mod.direct_allowed(fresh):
            tone_mod.set_tone(conn, user_id, tone_mod.DIRECT)
            send_message(chat_id, _t("tone.saved", locale, tone=tone_mod.label(tone_mod.DIRECT, fresh)))
        else:
            send_message(chat_id, _t("tone.direct_unavailable", locale))
    except Exception as exc:
        error("tone_height_failed", exc=exc, user_id=user_id)
    return True
