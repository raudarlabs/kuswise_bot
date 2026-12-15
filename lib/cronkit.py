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
"""
from __future__ import annotations

import hmac
import os
import time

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
