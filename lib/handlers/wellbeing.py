"""Wellbeing buttons, free-text notes, tone choice (stream F).

Wiring in ``api/webhook.py`` (three small blocks marked ``# stream F``):

* importing this module registers the meal-card and summary hooks
  (``lib/wellbeing.py``) and the scheduler job ``wellbeing.ask``;
* ``handle_callback`` takes every ``wb:`` / ``tone:`` button, before the
  "profile complete" gate, because the tone is picked during onboarding;
* ``on_text`` runs for plain text before the command dispatcher and the
  meal-logging fallback: a note after "Other", or a message that reads as
  "how I feel" ("my stomach hurts"), becomes a wellbeing mark, not a meal.

Callback data (all ≤ 64 bytes):

``wb:d:<meal>:<min>``    delay under the meal card (15/60/120, 0 = don't ask)
``wb:m:<ask>:<code>``    answer to a question (codes in ``SYMPTOM_CODE``)
``wb:v:<log>:<1-3>``     severity of a mark
``wb:cfg`` / ``wb:on:<min>`` / ``wb:tone``   settings screen (from /profile)
``wb:x``                 inert (an already-chosen answer)
``tone:s:<code>:<origin>``  tone choice (``lib/tone.py``)

For stream E: put ``profile_button(profile)`` into the /profile keyboard;
it opens the wellbeing + tone settings handled here.
"""
from __future__ import annotations

from lib import i18n as i18n_mod
from lib import scheduler
from lib import tone as tone_mod
from lib import wellbeing as wb
from lib.database import get_profile, set_awaiting_input
from lib.log import error
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    send_message,
)

PREFIXES: tuple[str, ...] = (wb.PREFIX, tone_mod.PREFIX)
SEVERITY_PREFIX = f"{wb.PREFIX}v:"


def _t(key: str, profile, **kw) -> str:
    return i18n_mod.t(key, locale=i18n_mod.locale_of(profile), **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _consent_prompt(chat_id: int, profile) -> None:
    from lib.handlers.privacy import send_health_consent_prompt
    send_health_consent_prompt(chat_id, profile)


def _has_consent(conn, user_id: int) -> bool:
    from lib.privacy import has_health_consent
    return has_health_consent(conn, user_id)


def profile_button(profile) -> dict:
    """One button for stream E's /profile screen: wellbeing + tone settings."""
    return _btn(_t("wellbeing.profile_button", profile), f"{wb.PREFIX}cfg")


# ---------- callbacks ----------

def handle_callback(conn, cb: dict) -> None:
    data = cb.get("data", "")
    cb_id = cb.get("id")
    user_id = (cb.get("from") or {}).get("id")
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    profile = get_profile(conn, user_id) if user_id else None
    if not user_id or not chat_id or not wb.is_enabled(user_id):
        answer_callback_query(cb_id, i18n_mod.t(
            "toast.unknown_action", locale=i18n_mod.locale_of(profile)))
        return
    if profile is not None:
        profile = tone_mod.attach(conn, dict(profile))
    if data.startswith(tone_mod.PREFIX):
        _tone_callback(conn, cb, user_id, chat_id, profile)
        return
    parts = data[len(wb.PREFIX):].split(":")
    kind = parts[0]
    if kind == "x":
        answer_callback_query(cb_id)
        return
    if kind in ("cfg", "on", "tone"):
        _settings_callback(conn, cb, user_id, chat_id, profile, parts)
        return
    if not wb.is_active(user_id):
        answer_callback_query(cb_id, _t("wellbeing.toast_unavailable", profile))
        return
    if kind == "d":
        _delay_callback(conn, cb, user_id, profile, int(parts[1]), int(parts[2]))
    elif kind == "m":
        _mark_callback(conn, cb, user_id, chat_id, profile, int(parts[1]), parts[2])
    elif kind == "v":
        _severity_callback(conn, cb, user_id, profile, int(parts[1]), int(parts[2]))
    else:
        raise ValueError(f"unknown wb callback {kind!r}")


def _edit_rows(cb: dict, rows: list[list[dict]]) -> None:
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if chat_id and message_id:
        edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": rows})


def _replace_rows(cb: dict, prefix: str, new_row: list[dict] | None) -> None:
    """Swap our row (buttons whose data starts with ``prefix``) inside a
    keyboard that also holds other streams' rows (the meal card)."""
    message = cb.get("message") or {}
    rows = ((message.get("reply_markup") or {}).get("inline_keyboard")) or []
    out, replaced = [], False
    for row in rows:
        if any(str(b.get("callback_data", "")).startswith(prefix) for b in row):
            if new_row and not replaced:
                out.append(new_row)
            replaced = True
        else:
            out.append(row)
    if not replaced and new_row:
        out.append(new_row)
    _edit_rows(cb, out)


def _delay_callback(conn, cb, user_id: int, profile, meal_id: int, minutes: int) -> None:
    cb_id = cb.get("id")
    if minutes not in wb.DELAYS_MIN + (0,):
        raise ValueError(f"bad delay {minutes}")
    prefix = f"{wb.PREFIX}d:{meal_id}:"
    if minutes == 0:
        wb.set_delay(conn, user_id, 0)
        scheduler.cancel(conn, wb.JOB_KIND, user_id=user_id)
        answer_callback_query(cb_id, _t("wellbeing.toast_off", profile))
        _replace_rows(cb, prefix, wb.delay_row(meal_id, profile, 0))
        return
    eaten = wb.meal_time(conn, user_id, meal_id)
    if eaten is None:
        answer_callback_query(cb_id, i18n_mod.t(
            "core_a.button_outdated", locale=i18n_mod.locale_of(profile)))
        return
    wb.set_delay(conn, user_id, minutes)   # remembered for later meals
    plan = wb.plan_question(conn, user_id, meal_id, eaten, profile,
                            delay_min=minutes, explicit=True)
    if not plan.planned:
        reason = plan.reason if plan.reason in ("limit", "asked", "consent") else "cannot"
        answer_callback_query(cb_id, _t(f"wellbeing.toast_{reason}", profile))
        return
    if plan.state == "morning":
        toast = _t("wellbeing.toast_morning", profile)
    else:
        toast = _t("wellbeing.toast_at", profile, time=wb._hhmm(plan.due_at, profile))
    answer_callback_query(cb_id, toast)
    _replace_rows(cb, prefix, wb.delay_row(meal_id, profile, minutes))


def _mark_callback(conn, cb, user_id: int, chat_id: int, profile, ask_id: int, code: str) -> None:
    cb_id = cb.get("id")
    symptom = wb.CODE_SYMPTOM.get(code)
    if symptom is None:
        raise ValueError(f"bad symptom code {code!r}")
    ask = wb.get_ask(conn, user_id, ask_id)
    if ask is None:
        answer_callback_query(cb_id, i18n_mod.t(
            "core_a.button_outdated", locale=i18n_mod.locale_of(profile)))
        return
    if not _has_consent(conn, user_id):
        answer_callback_query(cb_id, _t("wellbeing.toast_consent_needed", profile))
        _consent_prompt(chat_id, profile)
        return   # buttons stay: after "I agree" the user taps again
    if symptom == "other":
        wb.set_note_ask(conn, user_id, ask_id)
        set_awaiting_input(conn, user_id, wb.NOTE_STATE)
        answer_callback_query(cb_id)
        send_message(chat_id, _t("wellbeing.other_prompt", profile))
        return
    log_id = wb.save_mark(conn, user_id, symptom, meal_ids=ask["meal_ids"],
                          ask_id=ask_id, source="question")
    if log_id is None:   # consent withdrawn in between
        answer_callback_query(cb_id, _t("wellbeing.toast_consent_needed", profile))
        return
    answer_callback_query(cb_id, tone_mod.phrase("wellbeing.thanks", profile))
    if symptom == "ok":
        _edit_rows(cb, [[_btn("✓ " + _t("wellbeing.btn.ok", profile), f"{wb.PREFIX}x")]])
        return
    chosen = wb.symptoms_for_ask(conn, user_id, ask_id) | {symptom}
    rows = wb.question_keyboard(ask_id, profile, chosen)
    rows.append(wb.severity_row(log_id, profile))
    _edit_rows(cb, rows)


def _severity_callback(conn, cb, user_id: int, profile, log_id: int, severity: int) -> None:
    cb_id = cb.get("id")
    if severity not in (1, 2, 3):
        raise ValueError(f"bad severity {severity}")
    if not wb.set_severity(conn, user_id, log_id, severity):
        answer_callback_query(cb_id, i18n_mod.t(
            "core_a.button_outdated", locale=i18n_mod.locale_of(profile)))
        return
    answer_callback_query(cb_id, _t("wellbeing.toast_severity", profile,
                                    level=_t(f"wellbeing.severity.{severity}", profile)))
    _replace_rows(cb, SEVERITY_PREFIX, None)


# ---------- settings (from /profile) ----------

def settings_text(conn, user_id: int, profile) -> str:
    prefs = wb.get_prefs(conn, user_id)
    ask = (_t("wellbeing.settings_ask_off", profile) if prefs.ask_off
           else _t("wellbeing.settings_ask_on", profile,
                   delay=wb.delay_label(prefs.delay_min, profile)))
    tone_name = tone_mod.label(tone_mod.get_tone(profile, conn), profile)
    return _t("wellbeing.settings", profile, ask=ask, tone=tone_name)


def settings_keyboard(conn, user_id: int, profile) -> dict:
    prefs = wb.get_prefs(conn, user_id)
    current = 0 if prefs.ask_off else prefs.delay_min
    row = []
    for m in wb.DELAYS_MIN + (0,):
        text = wb.delay_label(m, profile) if m else _t("wellbeing.btn_dont_ask", profile)
        if m == current:
            text = f"✓ {text}"
        row.append(_btn(text, f"{wb.PREFIX}on:{m}"))
    rows = [row] if wb.is_active(user_id) else []
    rows.append([_btn(_t("wellbeing.btn_tone", profile), f"{wb.PREFIX}tone")])
    return {"inline_keyboard": rows}


def send_settings(conn, chat_id: int, user_id: int, profile) -> None:
    send_message(chat_id, settings_text(conn, user_id, profile),
                 reply_markup=settings_keyboard(conn, user_id, profile))


def _settings_callback(conn, cb, user_id: int, chat_id: int, profile, parts: list[str]) -> None:
    cb_id = cb.get("id")
    kind = parts[0]
    if kind == "cfg":
        answer_callback_query(cb_id)
        send_settings(conn, chat_id, user_id, profile)
        return
    if kind == "tone":
        answer_callback_query(cb_id)
        text, markup = tone_mod.prompt(profile, origin="profile", conn=conn)
        send_message(chat_id, text, reply_markup=markup)
        return
    minutes = int(parts[1])
    if minutes not in wb.DELAYS_MIN + (0,):
        raise ValueError(f"bad delay {minutes}")
    if not wb.is_active(user_id):
        answer_callback_query(cb_id, _t("wellbeing.toast_unavailable", profile))
        return
    wb.set_delay(conn, user_id, minutes)
    if minutes == 0:
        scheduler.cancel(conn, wb.JOB_KIND, user_id=user_id)
        answer_callback_query(cb_id, _t("wellbeing.toast_off", profile))
    else:
        answer_callback_query(cb_id, _t("wellbeing.toast_delay_saved", profile,
                                        delay=wb.delay_label(minutes, profile)))
    _edit_rows(cb, settings_keyboard(conn, user_id, profile)["inline_keyboard"])


# ---------- tone ----------

def _tone_callback(conn, cb, user_id: int, chat_id: int, profile) -> None:
    cb_id = cb.get("id")
    parts = cb.get("data", "")[len(tone_mod.PREFIX):].split(":")
    if len(parts) < 3 or parts[0] != "s" or parts[1] not in tone_mod.CODES:
        raise ValueError("bad tone callback")
    tone = tone_mod.CODES[parts[1]]
    origin = tone_mod.ORIGINS.get(parts[2], "profile")
    if tone == tone_mod.DIRECT and not tone_mod.direct_offerable(profile):
        answer_callback_query(cb_id, _t("tone.direct_unavailable", profile))
        return
    if tone == tone_mod.DIRECT:
        # Age and height left the basic onboarding (2026-12-17); the direct
        # tone needs 18+ and a BMI check, so it asks what is missing, once.
        from lib.handlers import training as training_handlers
        if training_handlers.missing_for_direct(profile):
            answer_callback_query(cb_id)
            if origin == "onb":
                _edit_rows(cb, [])
            training_handlers.ask_for_direct(conn, chat_id, user_id, profile)
            return
        if not tone_mod.direct_allowed(profile):
            answer_callback_query(cb_id, _t("tone.direct_unavailable", profile))
            return
    tone_mod.set_tone(conn, user_id, tone)
    if profile is not None:
        profile["tone"] = tone
    answer_callback_query(cb_id, _t("tone.saved", profile, tone=tone_mod.label(tone, profile)))
    if origin == "onb":
        _edit_rows(cb, [])
        try:
            from lib.handlers import onboarding
            after = getattr(onboarding, "after_tone_chosen", None)
            if callable(after):
                after(conn, chat_id, user_id, profile)
        except Exception as exc:
            error("wellbeing_after_tone_failed", exc=exc)
        return
    _edit_rows(cb, tone_mod.keyboard(profile, origin, tone)["inline_keyboard"])
    if tone == tone_mod.NO_NUMBERS:
        send_message(chat_id, _t("tone.no_numbers_on", profile))


# ---------- free text ----------

def on_text(conn, chat_id: int, user_id: int, text: str, profile) -> bool:
    """Plain text that is a wellbeing note. True = handled, stop routing."""
    if not text or text.startswith("/") or not user_id or not wb.is_active(user_id):
        return False
    in_note = (profile or {}).get("awaiting_input_type") == wb.NOTE_STATE
    if not in_note and not wb.looks_like_wellbeing(text):
        return False
    try:
        handle_note(conn, chat_id, user_id, text, profile, in_note)
    except Exception as exc:
        error("wellbeing_note_failed", exc=exc)
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return True


def handle_note(conn, chat_id: int, user_id: int, text: str, profile, in_note: bool) -> None:
    ask_id = None
    if in_note:
        set_awaiting_input(conn, user_id, None)
        ask_id = wb.get_prefs(conn, user_id).note_ask_id
        if ask_id:
            wb.set_note_ask(conn, user_id, None)
    profile = tone_mod.attach(conn, dict(profile or {"user_id": user_id}))
    note = text.strip()[:wb.NOTE_MAX_CHARS]
    consent = _has_consent(conn, user_id)
    meal_ids: list[int] = []
    if consent:
        ask = wb.get_ask(conn, user_id, ask_id) if ask_id else None
        meal_ids = ask["meal_ids"] if ask else wb.recent_meal_ids(conn, user_id)
        if not ask:
            ask_id = None

    # §7: a danger sign first, before anything else — no food advice, no
    # consent paperwork for someone who may need a doctor now.
    if wb.is_red_flag(note):
        saved = False
        if consent:
            saved = wb.save_mark(conn, user_id, wb.classify(note), meal_ids=meal_ids,
                                 ask_id=ask_id, note=note, source="text",
                                 red_flag=True) is not None
        send_message(chat_id, wb.red_flag_text(profile, saved))
        return

    if not consent:
        _consent_prompt(chat_id, profile)
        send_message(chat_id, _t("wellbeing.resend_after_consent", profile))
        return

    symptom = wb.classify(note)
    log_id = wb.save_mark(conn, user_id, symptom, meal_ids=meal_ids, ask_id=ask_id,
                          note=note, source="text")
    if log_id is None:
        _consent_prompt(chat_id, profile)
        return
    reply = tone_mod.phrase("wellbeing.note_saved", profile,
                            symptom=wb.symptom_label(symptom, profile))
    rows = []
    if symptom != "ok":
        rows.append(wb.severity_row(log_id, profile))
    if tone_mod.mentions_guilt(note):
        reply += "\n\n" + _t("wellbeing.guilt_support", profile)
        if tone_mod.get_tone(profile, conn) != tone_mod.NO_NUMBERS:
            rows.append([_btn(_t("wellbeing.btn_no_numbers", profile),
                              f"{tone_mod.PREFIX}s:x:w")])
    send_message(chat_id, reply, reply_markup={"inline_keyboard": rows} if rows else None)

