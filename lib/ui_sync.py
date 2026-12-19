"""Refresh a returning private chat on interaction without sending a greeting."""
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
import json
import os

from lib import database, flags, i18n
from lib.log import error


@dataclass
class Refresh:
    uid: int
    keyboard: dict | None = None
    delivered: bool = False


_pending = ContextVar("tg_refresh", default=None)


def _revision(value):
    data = [os.getenv("TELEGRAM_UI_VERSION", ""), value]
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:24]


def begin(uid, chat_id, profile=None):
    """Allow a keyboard only on a regular reply, never on an inline edit."""
    from lib import telegram_helpers as tg
    _pending.set(None)
    if not uid or uid != chat_id or uid <= 0 or not flags.is_enabled("ui_sync", uid):
        return
    state = Refresh(uid)
    _pending.set(state)
    try:
        if (database.profile_is_complete(profile) and not profile.get("awaiting_input_type")
                and not profile.get("blocked_at")):
            keyboard = tg.main_menu_keyboard(i18n.locale_of(profile))
            if profile.get("tg_keyboard_rev") != _revision(keyboard):
                state.keyboard = keyboard
    except Exception as exc:
        error("tg_keyboard_prepare_failed", exc=exc)


def pending_for(chat_id):
    state = _pending.get()
    if state and state.uid == chat_id and state.keyboard and not state.delivered:
        return state
    return None


def finish(conn, *, miniapp_uid=None):
    """Called after routing. Isolate stamp writes from handler transactions."""
    state = _pending.get()
    _pending.set(None)
    try:
        if miniapp_uid is not None:
            if miniapp_uid <= 0 or not flags.is_enabled("ui_sync", miniapp_uid):
                return
            state = Refresh(miniapp_uid)
        if state:
            # The caller is about to close this connection. End any leftover
            # handler transaction before writing our own delivery stamps.
            conn.rollback()
            _refresh(conn, state)
    except Exception as exc:
        error("tg_ui_refresh_failed", exc=exc)


def _refresh(conn, state):
    from lib import telegram_helpers as tg
    from lib.bot_commands import build_commands

    uid = state.uid
    # Re-read after the action: /delete, language changes and onboarding can
    # change the profile during this very request.
    profile = database.get_profile(conn, uid)
    if not database.profile_is_complete(profile) or profile.get("blocked_at"):
        return
    conn.rollback()  # no open database transaction during Telegram requests
    locale = i18n.locale_of(profile)
    commands = build_commands(locale=locale, user_id=uid)
    url = tg._dashboard_url(locale=locale, user_id=uid)
    rev = _revision([locale, url, commands])
    menu = None
    if profile.get("tg_menu_rev") != rev and not url.startswith("https://invalid.invalid/"):
        button = tg.set_chat_menu_button(uid, locale=locale, timeout=1.5)
        if button.get("ok") and tg.set_my_commands(
            commands, scope={"type": "chat", "chat_id": uid}, timeout=1.5
        ).get("ok"):
            menu = rev
    keyboard = _revision(state.keyboard) if state.delivered else None
    if menu or keyboard:
        with conn.transaction():
            conn.execute("""
                UPDATE user_profiles SET tg_menu_rev = COALESCE(%s, tg_menu_rev),
                    tg_keyboard_rev = COALESCE(%s, tg_keyboard_rev)
                WHERE user_id = %s
            """, (menu, keyboard, uid))
