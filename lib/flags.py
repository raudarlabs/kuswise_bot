"""Feature flags for 2.0 work that lands in ``main`` before it is switched on.

Pushing to ``main`` deploys to production, and 2.0 is built in parallel
branches (see ``WORKSTREAMS.md``). Every new feature is therefore merged
behind a flag that is off by default and switched on per environment.

Configuration (environment variables):

``FEATURES``
    Comma-separated ``name=mode`` pairs, e.g. ``diary_v2=on,billing=testers``.
    ``on`` enables the flag for everyone, ``testers`` only for the user ids in
    ``FEATURE_TESTERS``, ``off`` (or the flag being absent) disables it.
``FEATURE_TESTERS``
    Comma-separated Telegram user ids that see ``testers`` flags.

Flag names in use are listed in ``KNOWN_FLAGS``; asking for an unknown name
raises, so a typo cannot silently keep a feature off.
"""
from __future__ import annotations

import os

# One flag per user-visible 2.0 feature area. Add yours here in the same
# commit that first calls ``is_enabled`` with it.
KNOWN_FLAGS: frozenset[str] = frozenset({
    "quota_ledger",   # operation-based AI limits
    "teen_mode",      # QA only, restricted energy estimates
    "age_check",      # request missing age before the first diary action
    "diary_v2",       # stream E: new onboarding + one-step logging
    "wellbeing",      # stream F: wellbeing logs, delayed question, tone
    "memory",         # stream H: history questions, memory card
    "ui_sync",        # refresh native Telegram menus on interaction
    "billing",        # stream D: Telegram Stars payments and tiers
    "privacy_cmds",   # stream G: /privacy /terms /delete /export
    "growth",         # stream J: sharing, guest mode, emoji status
    "image_router",   # stream K: barcode/delivery/dish variants/budget
    "package_photo",  # a package in any photo: its label is read (lib/packages.py, needs image_router)
    "insights",       # stream I: scores, weekly analysis, reports
    "notify_v2",      # stream B: mute button on reminders, rarer for inactive
    "routine",        # extended onboarding, eat / drink reminders (lib/routine.py)
    "app_ui",         # Mini App = the web build of the iPhone app (/app/, api/app.py)
    "app_login",      # iPhone app login through Telegram + Bearer tokens (lib/app_auth.py)
    "notify_hub",     # one gate for proactive messages, daily cap, app push (lib/notify.py)
    "apple_health",   # steps, workouts and weight the iPhone app reads in Apple Health (lib/apple_health.py)
    "apple_login",    # Sign in with Apple, app-only accounts without Telegram (lib/apple_login.py)
})

_VALID_MODES = ("on", "testers", "off")


def _parse_features(raw: str | None) -> dict[str, str]:
    modes: dict[str, str] = {}
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, _, mode = part.partition("=")
        name, mode = name.strip(), (mode.strip() or "on")
        if mode not in _VALID_MODES:
            mode = "off"
        modes[name] = mode
    return modes


def _parse_testers(raw: str | None) -> frozenset[int]:
    ids: set[int] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return frozenset(ids)


def mode(name: str) -> str:
    """The configured mode of ``name``: ``on``, ``testers`` or ``off``."""
    if name not in KNOWN_FLAGS:
        raise KeyError(f"unknown feature flag: {name}")
    modes = _parse_features(os.environ.get("FEATURES", ""))
    # Shipping the common client also enables silent menu refresh. An explicit
    # kill switch still takes priority, including on the two release branches.
    if name in ("app_ui", "ui_sync") and name not in modes:
        env = os.getenv("VERCEL_ENV")
        if env == "production" or (env == "preview" and os.getenv("VERCEL_GIT_COMMIT_REF") == "staging"):
            return "on"
    return modes.get(name, "off")


def is_enabled(name: str, user_id: int | None = None) -> bool:
    """True when ``name`` is on for everyone, or on for testers and
    ``user_id`` is one of them. Read from the environment on every call so
    tests can monkeypatch it and Vercel env changes apply on the next cold
    start without code changes."""
    m = mode(name)
    if m == "on":
        return True
    if m == "testers" and user_id is not None:
        return int(user_id) in _parse_testers(os.environ.get("FEATURE_TESTERS"))
    return False
