"""/profile as four sections, the same as the app's Profile screen.

The card text stays; under it four buttons open a section in place (the
message's buttons are swapped, no new message): body, goal and health;
reminders and chat; Premium and friends; account and data. Each section
reuses the buttons that already work (``prof:weight``, ``trn:cfg`` ...)
and ends with a Back button.

Callbacks (all under ``prof:``, routed by lib/handlers/profile.py):
``prof:sec:<name>`` opens a section (``home`` = the four sections),
``prof:go:<name>`` runs one of the commands in ``GO`` for the user,
``prof:restart`` asks before onboarding starts over (``onb:restart``;
``prof:restart:no`` keeps everything).
"""
from __future__ import annotations

from lib import flags
from lib import i18n as i18n_mod
from lib.log import error
from lib.telegram_helpers import (
    answer_callback_query,
    edit_message_reply_markup,
    edit_message_text,
    send_message,
)

PREFIX = "prof:"
SECTIONS = ("body", "talk", "plus", "acct")
# prof:go:<name> -> the command it runs (the same screen as typing it).
GO = {"health": "/health", "premium": "/premium", "privacy": "/privacy",
      "export": "/export", "delete": "/delete"}
# These are answered before the command dispatcher (lib/handlers/privacy.py,
# flag privacy_cmds), so they go straight there.
PRIVACY_GO = ("privacy", "export", "delete")


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(key, locale=locale, **kw)


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _back(locale: str, to: str = "home") -> list[dict]:
    return [_btn(_t("profile_menu.back", locale), f"{PREFIX}sec:{to}")]


def _privacy_on(user_id: int) -> bool:
    from lib import privacy
    return privacy.is_enabled(user_id)


def _shown(user_id: int) -> list[str]:
    """Sections with something in them for this user."""
    from lib import diary as diary_mod
    out = ["body", "talk"]
    if flags.is_enabled("billing", user_id) or flags.is_enabled("growth", user_id):
        out.append("plus")
    if _privacy_on(user_id) or not diary_mod.enabled(user_id):
        out.append("acct")
    return out


def home_keyboard(user_id: int, locale: str) -> dict:
    return {"inline_keyboard": [[_btn(_t(f"profile_menu.sec_{s}", locale), f"{PREFIX}sec:{s}")]
                                for s in _shown(user_id)]}


def section_keyboard(conn, user_id: int, profile: dict | None, section: str) -> dict:
    """One section's buttons. A button whose feature is off is left out;
    a part that fails to build is logged and skipped."""
    from lib import diary as diary_mod
    from lib.telegram_helpers import _i18n_t
    locale = i18n_mod.locale_of(profile)
    rows: list[list[dict]] = []

    def edit(key: str, data: str) -> dict:
        return _btn(_i18n_t(f"profile_edit.{key}", locale=locale), data)

    def add(name: str, build) -> None:
        try:
            row = build()
            if row:
                rows.append(row)
        except Exception as exc:
            error("profile_menu_button_failed", exc=exc, user_id=user_id, button=name)

    v2 = diary_mod.enabled(user_id)
    if section == "body":
        rows.append([edit("weight", f"{PREFIX}weight"), edit("goal", f"{PREFIX}goal")])
        rows.append([edit("target_weight", f"{PREFIX}target_weight"),
                     edit("weekly_delta", f"{PREFIX}weekly_delta")])
        rows.append([edit("water_goal", f"{PREFIX}water")])

        def training():
            from lib.handlers import training as _training
            return [_training.profile_button(locale)]
        add("training", training)
        rows.append([_btn(_t("energy.title", locale), "energy:open")])
        rows.append([_btn(_t("profile_menu.health", locale), f"{PREFIX}go:health")])
        if v2:
            from lib.handlers import diary as diary_handlers
            rows.append([_btn(_t("diary_e.btn_change_purpose", locale),
                              f"{diary_handlers.ONB_PREFIX}repurpose")])
    elif section == "talk":
        def routine():
            from lib import routine as _rt
            if not _rt.enabled(user_id):
                return None
            from lib.handlers import routine as _routine
            return [_routine.profile_button(locale)]
        add("routine", routine)

        def wellbeing():
            from lib import wellbeing as _wb
            if not _wb.is_enabled(user_id):
                return None
            from lib.handlers.wellbeing import profile_button
            return [profile_button(profile)]
        add("wellbeing", wellbeing)
        if v2:
            def quick():
                from lib.handlers import diary as diary_handlers
                return [diary_handlers.quick_log_button(conn, user_id, locale)]
            add("quick_log", quick)
        rows.append([edit("language", f"{PREFIX}lang"), edit("timezone", f"{PREFIX}timezone")])
    elif section == "plus":
        if flags.is_enabled("billing", user_id):
            rows.append([_btn(_t("profile_menu.premium", locale), f"{PREFIX}go:premium")])
        if flags.is_enabled("growth", user_id):
            rows.append([_btn(_t("profile_menu.invite", locale), "ref:show")])
    elif section == "acct":
        if _privacy_on(user_id):
            for name in PRIVACY_GO:
                rows.append([_btn(_t(f"profile_menu.{name}", locale), f"{PREFIX}go:{name}")])
        if not v2:
            # With diary_v2 "start over" only asks the purpose again, the
            # same as the purpose button in "body"; without it the six
            # questions start over, so it asks first.
            rows.append([edit("restart", f"{PREFIX}restart")])
    rows.append(_back(locale))
    return {"inline_keyboard": rows}


def _swap(cb: dict, markup: dict, locale: str) -> None:
    """Puts the new buttons on the same message; sends a new one if the
    old message can't be edited (too old, deleted)."""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id") or cb["from"]["id"]
    mid = msg.get("message_id")
    resp = edit_message_reply_markup(chat_id, mid, markup) if mid else None
    ok = isinstance(resp, dict) and (resp.get("ok") or "not modified" in str(resp.get("description", "")))
    if not ok:
        send_message(chat_id, _t("profile_menu.pick", locale), reply_markup=markup)


def handle(conn, cb: dict, profile: dict | None) -> bool:
    """Handles ``prof:sec:*``, ``prof:go:*`` and ``prof:restart``; False
    for any other ``prof:`` button (lib/handlers/profile.py has those)."""
    data = cb.get("data") or ""
    user_id = cb["from"]["id"]
    locale = i18n_mod.locale_of(profile)
    if data.startswith(f"{PREFIX}sec:"):
        section = data[len(f"{PREFIX}sec:"):]
        answer_callback_query(cb["id"])
        if section in SECTIONS:
            _swap(cb, section_keyboard(conn, user_id, profile, section), locale)
        else:
            _swap(cb, home_keyboard(user_id, locale), locale)
        return True
    if data.startswith(f"{PREFIX}go:"):
        name = data[len(f"{PREFIX}go:"):]
        cmd = GO.get(name)
        answer_callback_query(cb["id"])
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {"id": user_id}
        if name in PRIVACY_GO:
            if _privacy_on(user_id):
                from lib.handlers.privacy import handle_privacy_command
                handle_privacy_command(conn, chat["id"], user_id, cmd, profile)
        elif cmd:
            from lib.handlers.commands import handle_command
            handle_command(conn, {"chat": chat, "from": cb["from"], "text": cmd}, cmd,
                           cb["from"].get("first_name"), profile)
        return True
    if data in (f"{PREFIX}restart", f"{PREFIX}restart:no"):
        answer_callback_query(cb["id"])
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id") or user_id
        if data.endswith(":no"):
            if msg.get("message_id"):
                edit_message_text(chat_id, msg["message_id"], _t("profile_menu.restart_kept", locale))
            return True
        send_message(chat_id, _t("profile_menu.restart_ask", locale), reply_markup={"inline_keyboard": [
            [_btn(_t("profile_menu.restart_yes", locale), "onb:restart")],
            [_btn(_t("profile_menu.restart_no", locale), f"{PREFIX}restart:no")],
        ]})
        return True
    return False
