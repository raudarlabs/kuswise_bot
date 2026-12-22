"""Vercel Cron — weekly weight check-in + recap PNG, in the user's own week.

Runs hourly at :00 UTC (same minute as the other hourly crons, so Neon wakes
once). A user is due when their *local* time is inside the weekly window —
Monday 09:00 to Wednesday 20:59 (``lib.cohorts.WEEKLY_DAYS`` / ``WEEKLY_HOURS``)
— and they have not had a check-in during their current local week
(FIX_PLAN 1.16). Before 2026-12 this was one fire per week at Monday 06:00
UTC: a dropped fire skipped the whole week, Los Angeles got it on Sunday
night, and it ignored /quiet.

Per due user:
  * If the user is in the middle of another input (``awaiting_input_type``
    set to anything but ``weight``), skip this hour instead of overwriting
    their state; the next fire in the window tries again.
  * Send ``weight.checkin_prompt``; only on success set
    ``awaiting_input_type = 'weight'`` and stamp ``weekly_checkin_sent_at``.
    ``is_blocked_response`` → ``blocked_at``; other failures retry next hour.
  * Piggyback the weekly recap PNG (F-12), computed for the user's own
    last 7 local days. Best effort.

Muted users (``nudge_optout``) get neither (FIX_PLAN 5.4).

The reply is handled by ``handle_weight_input`` (see scar 5.10 for the
abandon paths); ``/skip`` is a global command.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date as _date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import cohorts
from lib import recap as recap_mod
from lib.cronkit import (
    SEND_DELAY_S, TimeBudget, authorized, in_quiet_hours, quiet_skip_result,
    send_with_autoblock,
)
from lib.database import (
    finish_cron_run,
    get_conn,
    get_meals_in_range,
    get_profile,
    get_streak,
    get_weight_history,
    init_db,
    mark_weekly_checkin_sent,
    set_awaiting_input,
    start_cron_run,
)
from lib.datehelpers import now_user
from lib.i18n import locale_of as _i18n_locale_of, t as _i18n_t
from lib.log import error, http_handler, setup_sentry
from lib.telegram_helpers import send_photo

setup_sentry("cron_weekly_weight_checkin")


def _authorized(headers) -> bool:
    """Constant-time bearer check; fails closed if CRON_SECRET is unset."""
    return authorized(headers)


class handler(BaseHTTPRequestHandler):
    @http_handler("cron_weekly_weight_checkin")
    def do_GET(self):
        if not _authorized(self.headers):
            self.send_response(401)
            self.end_headers()
            return

        if in_quiet_hours():
            result = quiet_skip_result()  # no DB connection: Neon stays asleep
        else:
            try:
                result = run_weekly_checkin()
            except Exception as exc:
                error("cron_weekly_weight_checkin_failed", exc=exc)
                result = {"ok": False, "error": "internal"}

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())


def run_weekly_checkin() -> dict:
    conn = get_conn()
    run_id: int | None = None
    run_id = start_cron_run(conn, "cron_weekly_weight_checkin")
    status = "ok"
    err_repr: str | None = None
    result: dict = {"ok": True}
    try:
        init_db(conn)
        budget = TimeBudget()
        c: dict = {"sent": 0, "recaps_sent": 0, "skipped_blocked": 0,
                   "deferred_busy": 0, "deferred": 0, "failed": 0, "errors": []}
        for u in cohorts.weekly_checkin_cohort(conn):
            user_id = u["user_id"]
            if budget.exhausted():
                c["deferred"] += 1
                continue
            busy = u.get("awaiting_input_type")
            if busy and busy != "weight":
                c["deferred_busy"] += 1
                continue
            try:
                from lib import apple_health, notify
                known = apple_health.fresh_weight(conn, user_id)
                if known and notify.enabled(user_id) and notify.decide(conn, user_id, "weight_checkin").channel == "push":
                    # Nothing to ask, and the app gets no recap.
                    mark_weekly_checkin_sent(conn, user_id)
                    continue
                text = _i18n_t("weight.checkin_prompt", locale=u["lang"])
                # ``known``: no question, only the recap and the review below.
                outcome = notify.deliver(conn, user_id, "weight_checkin", text, push_ok=not known, send_fn=lambda: (
                    "sent" if known else send_with_autoblock(conn, user_id, text)))
                if outcome == "blocked":
                    c["skipped_blocked"] += 1
                    continue
                if outcome == "later":
                    continue
                if outcome in ("pushed", "dropped"):
                    # The app opens its weight screen (pushed), or the gate
                    # said no for today: no chat state, no recap in the chat.
                    mark_weekly_checkin_sent(conn, user_id)
                    c[outcome] = c.get(outcome, 0) + 1
                    continue
                if outcome != "sent":
                    c["failed"] += 1
                    continue
                if not known:
                    set_awaiting_input(conn, user_id, "weight")
                mark_weekly_checkin_sent(conn, user_id)
                c["sent"] += 1

                # F-12: piggyback the weekly recap PNG. Best-effort —
                # the weight prompt already went out.
                try:
                    if _send_weekly_recap_for(conn, user_id, end_date=_week_end(u.get("local_date"))):
                        c["recaps_sent"] += 1
                except Exception as recap_exc:
                    error("weekly_recap_failed", exc=recap_exc, user_id=user_id)
                # stream I: weekly review text + next week's goal (N10);
                # no-op while the `insights` flag is off for the user.
                try:
                    if recap_mod.send_weekly_review(conn, user_id, end_date=_week_end(u.get("local_date"))):
                        c["reviews_sent"] = c.get("reviews_sent", 0) + 1
                except Exception as review_exc:
                    error("weekly_review_failed", exc=review_exc, user_id=user_id)
                time.sleep(SEND_DELAY_S)
            except Exception as e:
                c["errors"].append({"user_id": user_id, "error": str(e)})
                error("weekly_checkin_user_failed", exc=e, user_id=user_id)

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


def _week_end(local_today) -> _date | None:
    """The last FULL day: yesterday. Today has only just started when the
    Monday cron fires, and an unfinished day dragged the week's average and
    score down (audit 2026-12-19)."""
    if not local_today:
        return None
    if isinstance(local_today, str):
        local_today = _date.fromisoformat(local_today[:10])
    return local_today - timedelta(days=1)


def _send_weekly_recap_for(conn, user_id: int, end_date: _date | None = None) -> bool:
    """Build + send a recap PNG to ``user_id``. Returns True on success.

    ``end_date`` is the user's last full day (yesterday, see _week_end); the
    card covers that day and the 6 before it. Skips users with no logged meals
    in that range. Same helpers as the on-demand /recap path.
    """
    profile = get_profile(conn, user_id) or {}
    # The card is all numbers (kcal, kg, macro %): not for the no-numbers mode.
    from lib.summary import hide_numbers
    if hide_numbers(conn, profile):
        return False
    end_date_obj = end_date or now_user(profile).date()
    start_date_obj = end_date_obj - timedelta(days=6)

    meals_7d = get_meals_in_range(
        conn, user_id,
        start_date_obj.isoformat(),
        end_date_obj.isoformat(),
    )
    if not meals_7d:
        return False

    # Sent on its own and made to be shared: no weigh-ins from Apple Health.
    weights_recent = get_weight_history(conn, user_id, limit=20, imported=False)
    try:
        streak_row = get_streak(conn, user_id)
    except Exception:
        streak_row = None

    stats = recap_mod.compute_weekly_stats(
        meals_last_7d=meals_7d,
        weight_history_recent=weights_recent,
        streak_row=streak_row,
        end_date=end_date_obj,
    )
    locale = _i18n_locale_of(profile)
    png = recap_mod.render_recap_png(stats, first_name=None, locale=locale)
    caption = _i18n_t(
        "recap.weekly_caption",
        locale=locale,
        streak=stats["streak"],
        avg=stats["avg_kcal"],
        days=stats["days_logged"],
    )
    resp = send_photo(user_id, png, caption=caption)
    return isinstance(resp, dict) and resp.get("ok") is True
