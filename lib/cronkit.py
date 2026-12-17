"""Small helpers shared by the cron endpoints (stream B).

* :func:`authorized` — constant-time ``Authorization: Bearer $CRON_SECRET``
  check, fails closed when the secret is unset.
* :func:`send_with_autoblock` — send; ``"sent"`` only on ``ok: true``
  (FIX_PLAN 1.8), ``blocked_at`` only when ``is_blocked_response`` says the
  user cannot receive messages (403, or 400 "chat not found" / "user is
  deactivated" …, FIX_PLAN 1.6 — a plain 400 such as a bad entity is *not*
  a block). Never raises on a refusal (CLAUDE.md "Telegram auto-block").
* :class:`TimeBudget` — stop starting new users before the function hits
  ``maxDuration`` (FIX_PLAN 1.15). Whoever is left is picked up by the next
  fire inside the cohort's catch-up window, and the run still records its
  outcome in ``cron_runs`` because it ends cleanly.
* :func:`in_quiet_hours` — ``CRON_QUIET_HOURS_UTC`` ("22-5"): UTC hours in
  which the hourly crons answer without opening a database connection, so
  an idle Neon compute stays suspended overnight (free plan: 100 CU-hours a
  month, and every wake-up costs at least the 5-minute idle timeout). Off
  when unset. The health monitor lowers its expected fire count and reports
  timezones whose message window the quiet hours would hide.
"""
from __future__ import annotations

import hmac
import os
import time
from datetime import datetime, timezone

from lib.config import CRON_SECRET
from lib.database import set_blocked
from lib.telegram_helpers import is_blocked_response, send_message

# Telegram's global cap is 30 msg/s; 40 ms between sends stays under it.
SEND_DELAY_S = 0.04

# vercel.json sets maxDuration = 300 s for api/*.py. Leave headroom for
# the last OpenAI call (45 s client timeout) and for finish_cron_run.
DEFAULT_BUDGET_S = 230.0


def authorized(headers, secret: str | None = None) -> bool:
    secret = CRON_SECRET if secret is None else secret
    if not secret:
        return False
    auth = headers.get("Authorization", "") if headers is not None else ""
    expected = f"Bearer {secret}"
    return hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8"))


def send_with_autoblock(conn, user_id: int, text: str, reply_markup: dict | None = None,
                        *, sender=None) -> str:
    """``"sent"`` (Telegram answered ``ok: true``), ``"blocked"``
    (``is_blocked_response`` → ``blocked_at`` stamped) or ``"failed"``
    (anything else, including no answer; the caller does not stamp its
    "sent" marker, so a later fire retries)."""
    sender = sender or send_message
    if reply_markup is not None:
        resp = sender(user_id, text, reply_markup=reply_markup)
    else:
        resp = sender(user_id, text)
    if isinstance(resp, dict) and resp.get("ok") is True:
        return "sent"
    if is_blocked_response(resp):
        set_blocked(conn, user_id, True)
        return "blocked"
    return "failed"


class TimeBudget:
    """``exhausted()`` turns True ``seconds`` after creation.

    ``CRON_TIME_BUDGET_S`` overrides the default (e.g. if ``maxDuration``
    changes)."""

    def __init__(self, seconds: float | None = None, clock=time.monotonic):
        if seconds is None:
            try:
                seconds = float(os.environ.get("CRON_TIME_BUDGET_S") or DEFAULT_BUDGET_S)
            except ValueError:
                seconds = DEFAULT_BUDGET_S
        self.seconds = seconds
        self._clock = clock
        self._start = clock()

    def elapsed(self) -> float:
        return self._clock() - self._start

    def exhausted(self) -> bool:
        return self.elapsed() >= self.seconds


# ---------- quiet hours: skip the database while nobody can be due ----------

QUIET_ENV = "CRON_QUIET_HOURS_UTC"
# A longer range is treated as a typo ("5-22" for "22-5") and ignored: it
# would silence the crons for most of the day.
QUIET_MAX_HOURS = 12


def parse_quiet_hours(raw: str | None) -> frozenset[int] | None:
    """``"22-5"`` → ``{22, 23, 0, 1, 2, 3, 4}``: UTC hours ``[from, to)``,
    wrapping midnight. Empty → no hours. ``None`` when the value is not
    two hours 0–23 or covers more than :data:`QUIET_MAX_HOURS`."""
    raw = (raw or "").strip()
    if not raw:
        return frozenset()
    a, sep, b = raw.partition("-")
    try:
        start, end = int(a), int(b)
    except ValueError:
        return None
    if not sep or not (0 <= start <= 23 and 0 <= end <= 23):
        return None
    hours = frozenset((start + i) % 24 for i in range((end - start) % 24))
    if len(hours) > QUIET_MAX_HOURS:
        return None
    return hours


def quiet_hours_utc() -> frozenset[int]:
    """UTC hours in which the hourly crons skip. A bad value means none
    (:func:`quiet_hours_invalid` lets the health monitor say so)."""
    return parse_quiet_hours(os.environ.get(QUIET_ENV)) or frozenset()


def quiet_hours_invalid() -> bool:
    return parse_quiet_hours(os.environ.get(QUIET_ENV)) is None


def in_quiet_hours(now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).hour in quiet_hours_utc()


def quiet_skip_result() -> dict:
    """What an hourly cron answers inside the quiet hours. No ``cron_runs``
    row is written: writing it would wake the database."""
    return {"ok": True, "skipped": "quiet_hours"}
