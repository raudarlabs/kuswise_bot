"""Per-user daily quotas on actions that cost money (stream C, FIX_PLAN 2.1–2.5).

The bot is public, so these caps plus the global spend cap in ``lib/spend.py``
are the budget's main defence against abuse.

One table, ``TIER_LIMITS``, holds every limit:

``legacy``
    The limits production runs today. Used while the ``billing`` feature
    flag is off for the user, so merging this module changes nothing for
    current users.
``free`` / ``premium``
    The 2.0 tariffs (RELEASE_2_0_PLAN.md §3): free gets 3 photos, 3 voice
    notes and 3 questions a day; Premium has no visible limit, only a
    protective ceiling (~40 a day). Active when ``billing`` is on for the
    user; the tier comes from ``lib.billing.is_premium`` (stream D).

A limit of ``0`` means "Premium only" (the user gets an upgrade message, not
a "limit reached" one); an action missing from the table is not limited.

Environment:

``QUOTA_LIMITS``
    Optional overrides, comma-separated ``tier.action=N``, e.g.
    ``free.meal_photo=5,premium.ask=60``. Bad entries are ignored.

Failure policy (FIX_PLAN 2.2): when the quota table can't be read, actions
that call a vision or transcription model are refused; cheap text actions
and the barcode lookup are let through so a DB hiccup doesn't make the bot
useless.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from lib import billing, flags, quota_ledger
from lib import i18n as i18n_mod
from lib import spend
from lib.database import consume_quota, get_profile
from lib.log import error
from lib.telegram_helpers import send_message


TIER_LIMITS: dict[str, dict[str, int]] = {
    # Production today (billing flag off). Do not change without the owner:
    # these are live limits.
    "legacy": {
        "meal_analysis":    50,  # photo + text + voice meal logging
        "voice_transcribe": 30,
        "ask":              50,  # /ask chat
        "suggest":          20,  # /suggest_meal recipe generator
        "label_ocr":         10,
        "label_check":       20,  # is a typed product fit for everyone: one short text call
        "menu_ocr":          5,  # /menu restaurant menu scan (vision)
        "plan_generate":     3,  # /plan 3-day meal plan
        "pantry_photo":     10,  # fridge / pantry photo (vision) — FIX_PLAN 2.1
        "share_recap":       5,  # dashboard "share results" PNG — FIX_PLAN 2.5
        "image_route":      60,  # stream K: photo router, one low-detail vision call
        "insight":           3,  # stream I: AI day / weekly review
        "guest_query":       5,  # stream J: @KusWise in other chats (N28)
        "routine_interview": 3,  # "tell me about yourself": one summary call
        "habits_digest":     1,  # nightly habits notebook (lib/habits.py), one call
    },
    "free": {
        "meal_photo":        3,
        "meal_analysis":    50,  # text logging: "unlimited", protective ceiling
        "voice_transcribe":  3,
        "ask":               3,
        "suggest":           3,
        "label_ocr":         10,
        "label_check":       20,  # is a typed product fit for everyone: one short text call
        "menu_ocr":          0,  # Premium only
        "plan_generate":     0,  # Premium only
        "pantry_photo":      3,
        "share_recap":       3,
        "barcode":          30,  # no OpenAI call, flood protection only
        "image_route":      60,  # stream K: photo router (cheap; flood protection)
        "insight":           0,  # stream I: AI reviews are Premium
        "guest_query":       5,  # stream J: @KusWise in other chats (N28)
        "routine_interview": 2,  # "tell me about yourself": one summary call
        "habits_digest":     1,  # nightly habits notebook (lib/habits.py)
    },
    "premium": {
        "meal_photo":       40,
        "meal_analysis":   100,
        "voice_transcribe": 40,
        "ask":              40,
        "suggest":          20,
        "label_ocr":         10,
        "label_check":       20,  # is a typed product fit for everyone: one short text call
        "menu_ocr":          5,
        "plan_generate":     3,
        "pantry_photo":     10,
        "share_recap":      10,
        "barcode":          60,
        "image_route":     100,  # stream K: photo router
        "insight":           3,  # stream I: AI day / weekly review
        "guest_query":      20,  # stream J: @KusWise in other chats (N28)
        "routine_interview": 3,  # "tell me about yourself": one summary call
        "habits_digest":     1,  # nightly habits notebook (lib/habits.py)
    },
}

# In the legacy tier some new action names still count against the old
# shared bucket, so that their limits stay exactly as on production:
# photos and barcode scans have always shared ``meal_analysis`` (50/day).
_LEGACY_BUCKETS: dict[str, str] = {
    "meal_photo": "meal_analysis",
    "barcode":    "meal_analysis",
}

# Refused when the quota table is unreachable (FIX_PLAN 2.2).
EXPENSIVE_ACTIONS: frozenset[str] = frozenset({
    "meal_photo", "voice_transcribe", "menu_ocr", "label_ocr", "plan_generate",
    "pantry_photo", "share_recap", "guest_query",
})

# Actions that don't call OpenAI skip the global spend-cap check.
_NO_OPENAI_ACTIONS: frozenset[str] = frozenset({"barcode", "share_recap"})

# Back-compat name: ``lib.handlers.common.DAILY_QUOTAS`` re-exports this.
DAILY_QUOTAS = TIER_LIMITS["legacy"]


def _overrides(raw: str | None) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    for part in (raw or "").split(","):
        key, _, value = part.strip().partition("=")
        tier, _, action = key.strip().partition(".")
        value = value.strip()
        if tier in TIER_LIMITS and action and value.isdigit():
            out[(tier, action)] = int(value)
    return out


def tier_for(conn, user_id: int | None) -> str:
    """``legacy`` while billing is off for the user, else ``premium`` / ``free``."""
    if not flags.is_enabled("billing", user_id):
        return "premium" if conn is not None and billing.is_premium(conn, user_id) else "legacy"
    try:
        return "premium" if billing.is_premium(conn, user_id) else "free"
    except Exception as exc:  # a broken entitlement check must not open the gates
        error("quota_tier_check_failed", exc=exc, user_id=user_id)
        return "free"


def bucket_for(tier: str, action: str) -> str:
    """Name of the ``usage_quota`` counter (and limit row) the action uses."""
    if tier == "legacy" and action not in TIER_LIMITS["legacy"]:
        return _LEGACY_BUCKETS.get(action, action)
    return action


def limit_in_tier(tier: str, action: str) -> int | None:
    """Daily limit of ``action`` in ``tier``; ``None`` = not limited."""
    key = bucket_for(tier, action)
    over = _overrides(os.environ.get("QUOTA_LIMITS"))
    if (tier, key) in over:
        return over[(tier, key)]
    return TIER_LIMITS[tier].get(key)


def limit_for(conn, user_id: int | None, action: str) -> int | None:
    """Daily limit of ``action`` for this user, by tariff."""
    return limit_in_tier(tier_for(conn, user_id), action)


@dataclass(frozen=True)
class QuotaResult:
    allowed: bool
    reason: str          # ok | over | premium_only | error | spend_cap | unlimited
    tier: str
    limit: int | None = None
    used: int | None = None


def consume(conn, user_id: int | None, action: str) -> QuotaResult:
    """Count one use of ``action`` and say whether it is allowed.

    Silent (sends nothing) — for HTTP endpoints like the barcode API and the
    dashboard; bot handlers use ``enforce`` which also replies to the user.
    """
    if not user_id:
        return QuotaResult(True, "unlimited", "legacy")
    tier = tier_for(conn, user_id)
    tracked = quota_ledger.tracks(user_id, action)
    if action == "draft_fix" and not tracked:
        action = "meal_analysis"
    limit = quota_ledger.DAILY_EDITS if action == "draft_fix" else limit_in_tier(tier, action)
    if limit is None:
        return QuotaResult(True, "unlimited", tier)
    if limit <= 0:
        return QuotaResult(False, "premium_only", tier, limit=0)
    if action not in _NO_OPENAI_ACTIONS and spend.cap_reached(conn):
        return QuotaResult(False, "spend_cap", tier, limit=limit)
    try:
        if tracked:
            reason, used = quota_ledger.reserve(conn, user_id, bucket_for(tier, action), limit)
            return QuotaResult(reason == "ok", reason, tier, limit=limit, used=used)
        used = consume_quota(conn, user_id, bucket_for(tier, action))
    except Exception as exc:
        error("quota_check_failed", exc=exc, user_id=user_id, action=action)
        try:
            conn.rollback()
        except Exception:
            pass
        if tracked or action in EXPENSIVE_ACTIONS:
            return QuotaResult(False, "error", tier, limit=limit)
        return QuotaResult(True, "error", tier, limit=limit)
    if used > limit:
        return QuotaResult(False, "over", tier, limit=limit, used=used)
    return QuotaResult(True, "ok", tier, limit=limit, used=used)


def action_label(action: str, locale: str) -> str:
    key = f"quota.kind_{action}"
    label = i18n_mod.t(key, locale=locale)
    return action if label == key else label


def rejection_text(result: QuotaResult, action: str, locale: str) -> str | None:
    """User-facing text for a refused ``consume`` result (None if allowed)."""
    if result.allowed:
        return None
    if result.reason in ("duplicate", "rate"):
        return i18n_mod.t("quota." + result.reason, locale=locale)
    label = action_label("meal_analysis" if action == "draft_fix" else action, locale)
    if result.reason == "spend_cap":
        return i18n_mod.t("security_c.spend_cap_reached", locale=locale)
    if result.reason == "error":
        return i18n_mod.t("security_c.quota_unavailable", locale=locale)
    if result.reason == "premium_only":
        return i18n_mod.t("security_c.quota_premium_only", locale=locale, action=label)
    if result.tier == "free":
        return i18n_mod.t("security_c.quota_free_limit", locale=locale, action=label, limit=result.limit)
    return i18n_mod.t("quota.daily_limit_message", locale=locale, action=label, limit=result.limit)


def enforce(conn, chat_id: int, user_id: int, action: str) -> bool:
    """Count one use; when refused, tell the user why and return False.

    Drop-in replacement of the old ``_enforce_quota`` in
    ``lib/handlers/common.py`` (same signature, same message for the
    legacy tier)."""
    result = consume(conn, user_id, action)
    if result.allowed:
        return True
    try:
        profile = get_profile(conn, user_id) or {}
    except Exception:
        profile = {}
    locale = i18n_mod.locale_of(profile)
    send_message(chat_id, rejection_text(result, action, locale))
    return False


# Back-compat name used by every handler.
_enforce_quota = enforce


# ---------- Media size / duration limits (FIX_PLAN 2.4) ----------

MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_VOICE_BYTES = 2 * 1024 * 1024
MAX_VOICE_SECONDS = 90


def voice_rejection(message: dict) -> str | None:
    """i18n key explaining why a voice note is refused, or None if fine.

    Only real voice notes are accepted (``message.audio`` — music files —
    is refused: it can be an hour long). A missing ``file_size`` or
    ``duration`` counts as over the limit, so a crafted update can't skip
    the check."""
    voice = message.get("voice")
    if not voice:
        return "security_c.voice_only" if message.get("audio") else None
    try:
        size = int(voice.get("file_size") or 0)
        duration = int(voice.get("duration") or 0)
    except (TypeError, ValueError):
        return "security_c.voice_too_long"
    if size <= 0 or size > MAX_VOICE_BYTES or duration <= 0 or duration > MAX_VOICE_SECONDS:
        return "security_c.voice_too_long"
    return None


def photo_too_large(photo_size: dict | None, require_size: bool = False) -> bool:
    """True when a Telegram PhotoSize is over ``MAX_PHOTO_BYTES``.

    ``require_size=True`` also refuses a photo whose size is unknown (menu
    and pantry scans, where Telegram always sends it for real photos)."""
    try:
        size = int((photo_size or {}).get("file_size") or 0)
    except (TypeError, ValueError):
        return True
    if size <= 0:
        return require_size
    return size > MAX_PHOTO_BYTES
