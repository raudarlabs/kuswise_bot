"""Vercel Cron endpoint — runs hourly at :00 UTC.

Each invocation processes users whose local clock is inside the evening
window (22:00–23:59 local, ``lib.cohorts.SUMMARY_WINDOW``). A fire that
Vercel drops is caught up by the next one inside the window (FIX_PLAN 1.14,
scar 5.7); the per-day stamps keep it to one message per local day.

Per cohort user:
  (1) zero meals on user-local   → one warm `nudge.daily_zero`, gated by
      today                      `last_nudge_sent_at` (one per local day)
  (2) meals on user-local today  → AI end-of-day summary, gated by
                                   `daily_logs.summary_sent`

The nudges go first: they are cheap, the summaries call OpenAI. A time
budget (``lib.cronkit.TimeBudget``) stops the run cleanly before
``maxDuration``; whoever is left goes out on the next fire (1.15).

The summary *text* is built by ``lib.summary`` (stream I owns it); this
cron only picks the cohort and sends.

``notify_v2`` flag (FIX_PLAN 5.4), per user: the nudge carries a visible
🔕 button (``nudge:off``, already handled by the webhook) and users who have
not logged for a while get it less often (``lib.cohorts.cadence_allows``).

A send counts only when Telegram answers ``ok: true``; otherwise no stamp
is written and the next fire in the window retries (FIX_PLAN 1.8).
``blocked_at`` is stamped only for responses ``is_blocked_response``
recognises (403, 400 "chat not found" …; FIX_PLAN 1.6), so the user leaves
every cohort until they message the bot again.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import cohorts
from lib import flags
from lib import notify
from lib import i18n as i18n_mod
from lib.cronkit import (
    SEND_DELAY_S, TimeBudget, authorized, in_quiet_hours, quiet_skip_result,
    send_with_autoblock,
)
from lib.database import (
    finish_cron_run,
    get_conn,
    get_profile,
    init_db,
    mark_nudge_sent,
    mark_summary_sent,
    profile_is_complete,
    save_recommendation,
    start_cron_run,
)
from lib.log import error, http_handler, setup_sentry
from lib.summary import build_daily_summary
from lib.telegram_helpers import nudge_optout_keyboard

setup_sentry("cron_daily_summary")

_SEND_DELAY_S = SEND_DELAY_S


def _authorized(headers) -> bool:
    """Constant-time bearer check; fails closed if CRON_SECRET is unset."""
    return authorized(headers)


class handler(BaseHTTPRequestHandler):
    @http_handler("cron_daily_summary")
    def do_GET(self):
        if not _authorized(self.headers):
            self.send_response(401)
            self.end_headers()
            return

        if in_quiet_hours():
            result = quiet_skip_result()  # no DB connection: Neon stays asleep
        else:
            try:
                result = run_daily_summary()
            except Exception as exc:
                error("cron_daily_summary_failed", exc=exc)
                result = {"ok": False, "error": "internal"}

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())


def _send_nudges(conn, budget: TimeBudget, c: dict) -> None:
    for u in cohorts.nudge_cohort(conn):
        uid = u["user_id"]
        if budget.exhausted():
            c["deferred"] += 1
            continue
        try:
            lang = u["lang"]
            markup = None
            if flags.is_enabled("notify_v2", uid):
                if not cohorts.cadence_allows(u["inactive_days"], u["days_since_sent"]):
                    c["skipped_cadence"] += 1
                    continue
                markup = nudge_optout_keyboard(locale=lang)
            text = i18n_mod.t("nudge.daily_zero", locale=lang)
            outcome = notify.deliver(conn, uid, "day_nudge", text, markup,
                                     send_fn=lambda: send_with_autoblock(conn, uid, text, markup))
            if outcome == "blocked":
                c["skipped_blocked"] += 1
                continue
            if outcome in ("sent", "pushed"):
                mark_nudge_sent(conn, uid)
                c["sent_nudge"] += 1
            elif outcome == "dropped":
                mark_nudge_sent(conn, uid)
            time.sleep(_SEND_DELAY_S)
        except Exception as e:
            c["errors"].append({"user_id": uid, "branch": "nudge", "error": str(e)})
            error("nudge_user_failed", exc=e, user_id=uid)


def _send_summaries(conn, budget: TimeBudget, c: dict) -> None:
    for user_id, day in cohorts.summary_cohort(conn):
        if budget.exhausted():
            c["deferred"] += 1
            continue
        try:
            profile = get_profile(conn, user_id)
            if not profile_is_complete(profile):
                continue
            gate = notify.precheck(conn, user_id, "day_summary", profile)
            if gate == "later":
                continue
            if gate == "dropped":
                mark_summary_sent(conn, user_id, day)
                continue
            text = build_daily_summary(conn, user_id, day, profile)
            outcome = notify.deliver(conn, user_id, "day_summary", text, profile=profile,
                                     push_body=notify.first_sentence(text),
                                     send_fn=lambda: send_with_autoblock(conn, user_id, text))
            if outcome == "blocked":
                c["skipped_blocked"] += 1
                continue
            if outcome == "dropped":
                mark_summary_sent(conn, user_id, day)
                continue
            if outcome not in ("sent", "pushed"):
                continue  # retried on the next fire inside the window
            save_recommendation(conn, user_id, day, text)
            mark_summary_sent(conn, user_id, day)
            c["sent_summary"] += 1
            time.sleep(_SEND_DELAY_S)
        except Exception as e:
            c["errors"].append({"user_id": user_id, "branch": "summary", "error": str(e)})
            error("summary_user_failed", exc=e, user_id=user_id)


def run_daily_summary() -> dict:
    conn = get_conn()
    run_id: int | None = None
    run_id = start_cron_run(conn, "cron_daily_summary")
    status = "ok"
    err_repr: str | None = None
    result: dict = {"ok": True}
    try:
        init_db(conn)
        budget = TimeBudget()
        c: dict = {"sent_summary": 0, "sent_nudge": 0, "skipped_blocked": 0,
                   "skipped_cadence": 0, "deferred": 0, "errors": []}
        # Meal drafts past their 10 minutes are saved before anything counts
        # the day (the scheduler job normally did it already).
        try:
            from lib import meal_drafts
            c["drafts_saved"] = meal_drafts.save_due_everywhere(conn)
        except Exception as exc:
            error("drafts_autosave_sweep_failed", exc=exc)
            try:
                conn.rollback()
            except Exception:
                pass
        _send_nudges(conn, budget, c)
        _send_summaries(conn, budget, c)
        # Nightly habits notebook (lib/habits.py): after the messages, with
        # what is left of the time budget; nothing is sent to the user.
        try:
            from lib import habits
            habits.run(conn, budget, c)
        except Exception as exc:
            error("habits_run_failed", exc=exc)
            try:
                conn.rollback()
            except Exception:
                pass
        result = {
            "ok": True,
            **c,
            "elapsed_s": round(budget.elapsed(), 1),
            "ran_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        status = "error"
        err_repr = repr(exc)
        raise
    finally:
        try:
            finish_cron_run(conn, run_id, status,
                            result if status == "ok" else None, err_repr)
        except Exception:
            pass  # never let cron-status logging mask the real run outcome
        try:
            conn.close()
        except Exception:
            pass

    return result
