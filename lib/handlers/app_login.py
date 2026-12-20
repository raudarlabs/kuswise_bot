"""Bot side of the iPhone app login (lib/app_auth.py).

``/start al_<challenge>`` -> a message with a one-time "Open KusWise" button.
After the app exchanges the code, ``notify_login`` posts a "new sign-in"
notice whose button (``al:revoke``) ends every app session of the user.
"""
from __future__ import annotations

import html
from datetime import datetime, timezone

from lib import app_auth
from lib import i18n as i18n_mod
from lib.database import get_profile
from lib.log import error
from lib.telegram_helpers import (
    _resolve_host,
    answer_callback_query,
    edit_message_text,
    send_message,
)


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(key, locale=locale, **kw)


def handle_login_start(conn, chat_id: int, user_id: int, profile: dict | None,
                       language_code: str | None, challenge: str, purpose: str = "login") -> None:
    """``purpose="link"`` (/start ak_…) joins an Apple-only app account to
    this Telegram account: any Telegram user may do it, even a new one with
    no profile (the app account brings its own)."""
    from lib.database import profile_is_complete
    locale = (i18n_mod.locale_of(profile) if profile and profile.get("lang")
              else i18n_mod.normalize_lang(language_code))
    if not app_auth.enabled(user_id):
        send_message(chat_id, _t("app_login.unavailable", locale))
        return
    # The isolated QA app has its own age gate and onboarding. The
    # Telegram code still requires the original device verifier.
    from lib import stage_qa
    if purpose == "login" and not profile_is_complete(profile) and not stage_qa.active():
        send_message(chat_id, _t("app_login.need_profile", locale))
        return
    host = _resolve_host()
    if not host:
        error("app_login_no_host", user_id=user_id)
        send_message(chat_id, _t("app_login.unavailable", locale))
        return
    code = app_auth.start_login(conn, user_id, challenge, purpose)
    link = purpose == "link"
    keyboard = {"inline_keyboard": [[{"text": _t("apple_login.link_button" if link else "app_login.button", locale),
                                      "url": f"https://{host}/app-login?c={code}"}]]}
    send_message(chat_id, _t("apple_login.link_prompt" if link else "app_login.prompt", locale),
                 reply_markup=keyboard)


def notify_login(conn, user_id: int, device: str) -> None:
    """The "new sign-in" notice in the chat. Never raises."""
    try:
        profile = get_profile(conn, user_id) or {}
        locale = i18n_mod.locale_of(profile)
        try:
            from lib import diary
            when = diary.local_dt(profile, datetime.now(timezone.utc)).strftime("%H:%M")
        except Exception:
            when = datetime.now(timezone.utc).strftime("%H:%M UTC")
        dev = (device or "").strip()[:app_auth.DEVICE_MAX]
        text = _t("app_login.new_login", locale,
                  device=f" ({html.escape(dev)})" if dev else "", time=when)
        keyboard = {"inline_keyboard": [[{"text": _t("app_login.revoke_button", locale),
                                          "callback_data": f"{app_auth.CALLBACK_PREFIX}revoke"}]]}
        send_message(user_id, text, reply_markup=keyboard)
    except Exception as exc:
        error("app_login_notify_failed", exc=exc, user_id=user_id)


def handle_callback(conn, cb: dict) -> None:
    user_id = (cb.get("from") or {}).get("id")
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id") or user_id
    locale = i18n_mod.locale_of(get_profile(conn, user_id) or {})
    if cb.get("data") != f"{app_auth.CALLBACK_PREFIX}revoke" or not user_id:
        answer_callback_query(cb.get("id"), _t("core_a.button_outdated", locale))
        return
    app_auth.revoke_all(conn, int(user_id))
    answer_callback_query(cb.get("id"))
    text = _t("app_login.revoked", locale)
    if message.get("message_id"):
        edit_message_text(chat_id, message["message_id"], text)
    else:
        send_message(chat_id, text)
