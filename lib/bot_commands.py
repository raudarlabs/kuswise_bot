"""Canonical command-list registry for ``setMyCommands`` calls.

Single source of truth for the slash-command menu Telegram clients show
when the user types ``/`` in chat. Both setup scripts
(scripts/set_webhook.py and scripts/setup_bot_commands.py) read from
here.

Display order matches the order in ``COMMAND_NAMES``. Descriptions live
in lib/i18n/dict_<locale>.json under ``cmd.<name>`` so the same list
renders correctly per locale via ``setMyCommands(language_code=…)``.
"""
from __future__ import annotations

from lib.i18n import t


# Display order in the Telegram `/` autocomplete. Trim or reorder here
# rather than in the setup scripts.
COMMAND_NAMES: tuple[str, ...] = (
    "start",
    "today",
    "yesterday",
    "history",
    "streak",
    "goals",
    "recap",
    "scan",
    "menu",
    "plan",
    "suggest_meal",
    "fav",
    "recent",
    "water",
    "aliases",
    "ai",
    "ask",
    "ask_new",
    "recipes",
    "health",
    "language",
    "timezone",
    "profile",
    "quiet",
    "cancel",
    "help",
)


# diary_v2 (RELEASE_2_0_PLAN 3.8, path 5.1): 26 commands -> 8. Every
# legacy command keeps working when typed; it is just not in the menu.
# History, streak and goals move to the dashboard. /premium is stream D's
# (a "coming soon" stub answers while the ``billing`` flag is off); /report
# (stream I) is a stub until it lands. /paysupport is a hidden service
# command: stream D answers it, it is never in the menu.
COMMAND_NAMES_V2: tuple[str, ...] = (
    "start",
    "today",
    "ask",
    "report",
    "scan",
    "profile",
    "premium",
    "help",
)


def command_names(user_id: int | None = None) -> tuple[str, ...]:
    """The menu for ``user_id`` (``None`` = the bot-wide default menu,
    which switches only when ``diary_v2`` is on for everyone)."""
    from lib import flags
    if user_id is None:
        v2 = flags.mode("diary_v2") == "on"
    else:
        v2 = flags.is_enabled("diary_v2", user_id)
    return COMMAND_NAMES_V2 if v2 else COMMAND_NAMES


def build_commands(locale: str = "en", user_id: int | None = None) -> list[dict]:
    """Render the command list for one locale, ready to ship to setMyCommands.

    Each entry is ``{"command": "<name>", "description": "<localized>"}``.
    The diary_v2 menu uses the ``diary_e.cmd.<name>`` descriptions.
    """
    names = command_names(user_id)
    prefix = "diary_e.cmd." if names is COMMAND_NAMES_V2 else "cmd."
    return [
        {"command": name, "description": t(f"{prefix}{name}", locale=locale)}
        for name in names
    ]
