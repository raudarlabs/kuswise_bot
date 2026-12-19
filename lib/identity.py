"""Who a ``user_id`` is: a Telegram user, or an app-only account.

``users.user_id`` is the Telegram id for everyone who came through the bot.
An account made by Sign in with Apple, with no Telegram, gets a synthetic
id below ``APP_ONLY_MAX`` = -2**52 (lib/apple_login.py). Telegram ids of
users and chats have at most 52 significant bits, so they never reach that
range, and the ids stay exact in JavaScript (|id| < 2**53).

Nothing may be sent to Telegram for such an id: ``telegram_helpers._call``
drops it (central guard), and the cron cohorts skip app-only users who have
no iPhone push device (lib/cohorts.py).
"""
from __future__ import annotations

APP_ONLY_MAX = -(2 ** 52)      # app-only ids are strictly below this
APP_ONLY_MIN = -(2 ** 53) + 1  # still exact as a JavaScript number


def is_app_only(user_id) -> bool:
    if isinstance(user_id, bool):
        return False
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    return APP_ONLY_MIN <= uid < APP_ONLY_MAX


def has_telegram(user_id) -> bool:
    return not is_app_only(user_id)
