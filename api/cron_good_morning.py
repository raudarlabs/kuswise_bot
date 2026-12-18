"""Vercel Cron endpoint — runs hourly at :00 UTC, the same minute as
`cron_daily_summary`, so the two share one Neon wake-up instead of two
(moved from :30 on 2026-11-25 to keep the free-plan compute budget).

Each invocation processes users whose local clock is inside the morning
window (08:00–10:59 local, ``lib.cohorts.MORNING_WINDOW``). A fire that
Vercel drops is caught up by the next one inside the window (FIX_PLAN
1.14); ``last_morning_sent_at`` keeps it to one message per local day.

Per cohort user:
  * F-17 never-logger funnel (demo / d4 / d7), processed first
  * onboarding_step == 'done'  → upbeat `morning.greeting_done`
  * mid-onboarding             → `morning.greeting_mid_onboarding`, only
                                 during the first 9 days after signup
                                 (FIX_PLAN 1.19; before, it went out daily
                                 forever)

Gates: `nudge_optout = 0`, `blocked_at IS NULL`, per-local-day dedup.

``notify_v2`` flag (FIX_PLAN 5.4), per user: the standard greeting carries a
visible 🔕 button (``nudge:off``) and goes out less often to users who have
not logged for a while (``lib.cohorts.cadence_allows``).

A time budget stops the run cleanly before ``maxDuration`` (1.15). Stamps
are written only on ``ok: true`` (1.8); `blocked_at` only for
``is_blocked_response`` (1.6).
"""
# Defer annotations to strings at module load — bulletproof against the
# `callable | None` class of typo (lowercase builtin used as a type) that
# crashed this module on import during F-17. With deferred annotations,
# even semantically-wrong text in annotations doesn't crash the runtime;
# it'd only surface at static-analysis or `typing.get_type_hints()` time.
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
    init_db,
    mark_morning_sent,
    safe_rollback,
    set_activation_step,
    start_cron_run,
)
from lib.telegram_helpers import nudge_optout_keyboard
from lib.log import setup_sentry, http_handler, error

setup_sentry("cron_good_morning")

_SEND_DELAY_S = SEND_DELAY_S


def _authorized(headers) -> bool:
    """Constant-time bearer check; fails closed if CRON_SECRET is unset."""
    return authorized(headers)


class handler(BaseHTTPRequestHandler):
    @http_handler("cron_good_morning")
    def do_GET(self):
        if not _authorized(self.headers):
            self.send_response(401)
            self.end_headers()
            return

        result = {"ok": True, "sent": 0, "skipped_blocked": 0, "errors": []}
        if in_quiet_hours():
            result = quiet_skip_result()  # no DB connection: Neon stays asleep
        else:
            try:
                result = run_good_morning()
            except Exception as exc:
                error("cron_good_morning_failed", exc=exc)
                result = {"ok": False, "error": "internal"}

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())


def _send_with_autoblock(conn, user_id: int, text: str, reply_markup=None) -> str:
    """Send; ``blocked_at`` only for ``is_blocked_response`` (see cronkit)."""
    return send_with_autoblock(conn, user_id, text, reply_markup)


def _process_activation_cohort(
    conn,
    cohort: list[dict],
    i18n_key: str,
    new_step: str,
    counter_key: str,
    counters: dict,
    extra_format_kwargs=None,
    budget: TimeBudget | None = None,
) -> None:
    """Send the activation-funnel message to one cohort, stamp the new
    `activation_step` + `last_morning_sent_at` on each successful send.

    `cohort`: result of one of `get_users_for_first_meal_demo` /
              `get_users_for_d4_followup` / `get_users_for_d7_final`.
    `i18n_key`: the `morning.first_meal_*` key to render per user.
    `new_step`: state to transition the user into on success.
    `counter_key`: which counter in `counters` to bump on success — one of
              `activation_sent_demo` / `activation_sent_d4` /
              `activation_sent_d7`. Per-variant counters keep each stage
              individually visible in `cron_runs.result_json` so the
              health monitor can confirm every funnel rung is firing.
    `budget`: optional `TimeBudget`; once exhausted the rest of the
              cohort is counted in `deferred` and left to the next fire.
    `extra_format_kwargs`: callable taking a cohort dict, returning the
              extra kwargs for `i18n_mod.t()` (used by the demo card to
              inject `name` and `cal`). None → no extra kwargs.
    `counters`: mutable dict; bumps `<counter_key>` / `skipped_blocked` /
              `errors` in place so the surrounding `run_good_morning`
              report aggregates correctly.
    """
    for u in cohort:
        uid = u["user_id"]
        if budget is not None and budget.exhausted():
            counters["deferred"] += 1
            continue
        try:
            kwargs = extra_format_kwargs(u) if extra_format_kwargs else {}
            text = i18n_mod.t(i18n_key, locale=u["lang"], **kwargs)
            outcome = notify.deliver(conn, uid, "winback", text,
                                     send_fn=lambda: _send_with_autoblock(conn, uid, text))
            if outcome == "blocked":
                counters["skipped_blocked"] += 1
                continue
            if outcome in ("sent", "pushed"):
                set_activation_step(conn, uid, new_step)
                mark_morning_sent(conn, uid)
                counters[counter_key] += 1
            elif outcome == "dropped":
                mark_morning_sent(conn, uid)
            time.sleep(_SEND_DELAY_S)
        except Exception as e:
            counters["errors"].append({"user_id": uid, "stage": new_step, "error": str(e)})
            error("morning_activation_failed", exc=e, user_id=uid, stage=new_step)


def run_good_morning() -> dict:
    conn = get_conn()
    # R2: initialise BEFORE the try block. `start_cron_run` is defensive
    # (returns None on DB error) but the caller still needs `run_id` in
    # scope for the `finally` block — even if start failed, finish gets
    # the None and falls back to a one-shot insert.
    run_id: int | None = None
    run_id = start_cron_run(conn, "cron_good_morning")
    sent = 0
    errors: list[dict] = []
    status = "ok"
    err_repr: str | None = None
    result: dict = {"ok": True}
    try:
        init_db(conn)
        budget = TimeBudget()

        # F-17 activation funnel — handle never-loggers BEFORE the
        # standard greeting. Each successful send stamps
        # `last_morning_sent_at`, which excludes the user from the
        # standard cohort below. Every funnel cohort requires zero
        # lifetime meals, so an active logger is never touched here.
        #
        # Per-variant counters (demo / d4 / d7) keep each funnel rung
        # individually visible in `cron_runs.result_json`.
        counters = {
            "activation_sent_demo": 0,
            "activation_sent_d4":   0,
            "activation_sent_d7":   0,
            "skipped_blocked":      0,
            "skipped_cadence":      0,
            "deferred":             0,
            "errors":               errors,
        }

        # Day 2+: first-meal demo card with personalised closing line.
        _process_activation_cohort(
            conn, cohorts.activation_cohort(conn, "demo"),
            "morning.first_meal_demo_full", "demo",
            "activation_sent_demo", counters,
            extra_format_kwargs=lambda u: {
                "name": u["first_name"] or "—",
                "cal":  u["cal"],
            },
            budget=budget,
        )
        # Day 4+: lighter follow-up.
        _process_activation_cohort(
            conn, cohorts.activation_cohort(conn, "d4_followup"),
            "morning.first_meal_followup_d4", "d4_followup",
            "activation_sent_d4", counters, budget=budget,
        )
        # Day 7+: final softer message.
        _process_activation_cohort(
            conn, cohorts.activation_cohort(conn, "d7_final"),
            "morning.first_meal_followup_d7", "d7_final",
            "activation_sent_d7", counters, budget=budget,
        )

        # Standard morning greeting — engaged users, mid-onboarding users
        # in their first days, never-loggers in their first 24 hours.
        for u in cohorts.morning_cohort(conn):
            uid = u["user_id"]
            if budget.exhausted():
                counters["deferred"] += 1
                continue
            try:
                lang = u["lang"]
                done = u["onboarding_step"] == "done"
                key = "morning.greeting_done" if done else "morning.greeting_mid_onboarding"
                markup = None
                if done and flags.is_enabled("notify_v2", uid):
                    if not cohorts.cadence_allows(u["inactive_days"], u["days_since_sent"]):
                        counters["skipped_cadence"] += 1
                        continue
                    markup = nudge_optout_keyboard(locale=lang)
                text = i18n_mod.t(key, locale=lang)
                outcome = notify.deliver(conn, uid, "morning" if done else "winback", text, markup,
                                         send_fn=lambda: _send_with_autoblock(conn, uid, text, markup))
                if outcome == "blocked":
                    counters["skipped_blocked"] += 1
                    continue
                if outcome in ("sent", "pushed", "dropped"):
                    mark_morning_sent(conn, uid)
                if outcome in ("sent", "pushed"):
                    sent += 1
                time.sleep(_SEND_DELAY_S)
            except Exception as e:
                errors.append({"user_id": uid, "error": str(e)})
                error("morning_user_failed", exc=e, user_id=uid)

        # Stream D: trial-ending / half-price / year-ending reminders. Hourly
        # is enough (each is stamped and sent once); a no-op while the
        # `billing` flag is off.
        try:
            from lib.handlers.payments import send_due_notifications
            billing_counts = send_due_notifications(conn)
        except Exception as e:
            safe_rollback(conn)
            error("billing_notifications_failed", exc=e)
            billing_counts = {"error": type(e).__name__}

        # Push receipts (lib/push.py): drop iPhone devices Expo says are gone.
        try:
            from lib import push
            push_counts = push.check_receipts(conn)
        except Exception as e:
            safe_rollback(conn)
            error("push_receipts_failed", exc=e)
            push_counts = {"error": type(e).__name__}

        # stream I: seasonal tip of the month / holiday-table guide (4.9),
        # at most one a day, switchable off; no-op while `insights` is off.
        try:
            from lib.seasonal import send_due_seasonal
            seasonal_counts = send_due_seasonal(conn, budget)
        except Exception as e:
            safe_rollback(conn)
            error("seasonal_tips_failed", exc=e)
            seasonal_counts = {"error": type(e).__name__}

        result = {
            "ok": True,
            "sent": sent,
            "billing_notifications": billing_counts,
            "seasonal": seasonal_counts,  # stream I
            "push_receipts": push_counts,
            "activation_sent_demo": counters["activation_sent_demo"],
            "activation_sent_d4":   counters["activation_sent_d4"],
            "activation_sent_d7":   counters["activation_sent_d7"],
            "skipped_blocked": counters["skipped_blocked"],
            "skipped_cadence": counters["skipped_cadence"],
            "deferred": counters["deferred"],
            "errors": errors,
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
