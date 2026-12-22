"""Vercel Cron endpoint — runs daily at 00:00 UTC for housekeeping.

Summary pre-marking is per user timezone (``lib.cohorts.premark_finished_days``):
only days that are already over in the user's own clock are closed. The
old Kyiv-date version closed the *current* day of users at UTC−2 and
further west before their 22:00, so they never got a summary (FIX_PLAN 1.12).

Every housekeeping step runs on its own: a step that raises is rolled back
(``safe_rollback``, FIX_PLAN 1.9), logged, listed in ``result.errors`` by
step name and exception type only, and the next step still runs.

Steps: summary pre-mark, stale pending photos, quota / menu-OCR / meal-plan
pruning, ``cleanup_service_tables`` (stream A: processed_updates, cron_runs,
water_logs, recommendations, corrections, expired input states), monthly
freeze refill, stuck-tz finalisation, F-17 auto-quiet, and last
``privacy.purge_expired`` (stream G retention rules; a no-op unless the
``privacy_cmds`` flag is ``on``). Only counters go into ``result_json`` —
no user ids.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import cohorts
from lib import privacy
from lib.cronkit import authorized, send_with_autoblock
from lib.database import (
    cleanup_old_quotas,
    cleanup_old_menu_ocr_results,
    cleanup_old_meal_plans,
    cleanup_service_tables,
    finalize_stuck_tz_users,
    finish_cron_run,
    get_conn,
    get_profile,
    get_users_to_auto_quiet,
    init_db,
    reset_monthly_freezes,
    safe_rollback,
    set_activation_step,
    set_nudge_optout,
    start_cron_run,
)
from lib import i18n as i18n_mod
from lib.log import setup_sentry, http_handler, error

setup_sentry("cron_midnight_reset")


def _authorized(headers) -> bool:
    """Constant-time bearer check; fails closed if CRON_SECRET is unset."""
    return authorized(headers)


class handler(BaseHTTPRequestHandler):
    @http_handler("cron_midnight_reset")
    def do_GET(self):
        if not _authorized(self.headers):
            self.send_response(401)
            self.end_headers()
            return

        result = {"ok": True}
        try:
            result = run_midnight_reset()
        except Exception as exc:
            error("cron_midnight_reset_failed", exc=exc)
            result = {"ok": False, "error": "internal"}

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())


def _privacy_warn(conn, user_id: int) -> str:
    """Inactivity warning for ``privacy.purge_expired``: same text as
    stream G's default, sent through the cron helper so ``blocked_at`` follows
    ``is_blocked_response`` (FIX_PLAN 1.6)."""
    profile = get_profile(conn, user_id)
    text = i18n_mod.t("privacy.inactive_warning", locale=i18n_mod.locale_of(profile),
                      months=privacy.INACTIVE_MONTHS, days=privacy.INACTIVE_GRACE_DAYS)
    return send_with_autoblock(conn, user_id, text)


def _delete_stale_pending_photos(conn) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM pending_photos WHERE created_at < %s", (cutoff,))
        n = max(cur.rowcount or 0, 0)
    conn.commit()
    return n


def _unstick_tz_users(conn) -> dict:
    """F-16: users stuck on `awaiting_tz(_custom)` for >12h get the schema
    default (`Europe/Kyiv`) and a notice; `/timezone` changes it later."""
    freed = finalize_stuck_tz_users(conn, max_age_hours=12)
    notified = 0
    for u in freed:
        try:
            outcome = send_with_autoblock(
                conn, u["user_id"],
                i18n_mod.t("onboarding.tz_default_applied", locale=u["lang"]),
            )
            if outcome == "sent":
                notified += 1
        except Exception as exc:
            safe_rollback(conn)
            error("tz_unstuck_notify_failed", exc=exc, user_id=u["user_id"])
    return {"tz_unstuck": len(freed), "tz_unstuck_notified": notified}


def _auto_quiet(conn) -> dict:
    """F-17 safety net: onboarded ≥9 days ago and never logged a meal →
    silenced. The cohort requires zero lifetime meals, so an active logger
    is never touched."""
    to_quiet = get_users_to_auto_quiet(conn, days=9)
    notified = 0
    for u in to_quiet:
        try:
            set_nudge_optout(conn, u["user_id"], True)
            set_activation_step(conn, u["user_id"], "auto_quieted")
            outcome = send_with_autoblock(
                conn, u["user_id"],
                i18n_mod.t("morning.auto_quieted_notice", locale=u["lang"]),
            )
            if outcome == "sent":
                notified += 1
        except Exception as exc:
            safe_rollback(conn)
            error("auto_quiet_notify_failed", exc=exc, user_id=u["user_id"])
    return {"auto_quieted": len(to_quiet), "auto_quieted_notified": notified}


def _refill_freezes(conn) -> int:
    # F-4: on the 1st of each UTC month (not per user tz; a Kyiv user gets
    # the refill at 02:00 local).
    if datetime.now(timezone.utc).day == 1:
        reset_monthly_freezes(conn)
        return 1
    return 0


def _referrals_sweep(conn) -> dict:
    from lib import referrals  # stream J
    return referrals.sweep(conn)


def _refresh_emoji_statuses(conn) -> dict:
    from lib import share  # stream J
    return share.refresh_all_emoji_statuses(conn)


def _routine_sweep(conn) -> dict:
    from lib import routine  # eat / drink reminders: re-plan, prune
    return routine.sweep(conn)


def run_midnight_reset() -> dict:
    conn = get_conn()
    run_id: int | None = None
    run_id = start_cron_run(conn, "cron_midnight_reset")
    status = "ok"
    err: str | None = None
    result: dict = {"ok": True}
    try:
        init_db(conn)
        out: dict = {}
        errors: list[dict] = []

        def step(name: str, fn, key: str | None = None) -> None:
            try:
                value = fn(conn)
            except Exception as exc:
                safe_rollback(conn)
                error("midnight_step_failed", exc=exc, step=name)
                errors.append({"step": name, "error": type(exc).__name__})
                return
            if value is None:
                return
            if key is None and isinstance(value, dict):
                out.update(value)
            else:
                out[key or name] = value

        step("premark_summaries", cohorts.premark_finished_days, "summaries_premarked")
        step("pending_photos", _delete_stale_pending_photos, "pending_photos_deleted")
        from lib import app_once, quota_ledger
        step("recover_quotas", quota_ledger.recover)
        step("app_operations", app_once.cleanup, "app_operations_pruned")
        step("quotas", lambda c: cleanup_old_quotas(c, keep_days=7), "quotas_pruned")
        step("menu_ocr", lambda c: cleanup_old_menu_ocr_results(c, max_age_hours=1),
             "menu_ocr_pruned")
        step("meal_plans", lambda c: cleanup_old_meal_plans(c, max_age_days=90),
             "meal_plans_pruned")
        step("service_tables", cleanup_service_tables, "service_cleanup")
        step("freezes", _refill_freezes, "freezes_refilled")
        step("tz_unstick", _unstick_tz_users)
        step("auto_quiet", _auto_quiet)
        step("cancel_pending", privacy.retry_cancellations)
        step("privacy_purge", lambda c: privacy.purge_expired(c, warn=_privacy_warn),
             "privacy_purge")
        # stream J: referral rewards that came due, and emoji statuses
        # (Telegram expires them after 48 h, so they are renewed daily).
        step("referrals", _referrals_sweep, "referrals")
        step("emoji_status", _refresh_emoji_statuses, "emoji_status")
        step("routine", _routine_sweep, "routine")

        result = {
            "ok": True,
            "ran_at": datetime.now(timezone.utc).isoformat(),
            **out,
            "errors": errors,
        }
    except Exception as exc:
        status = "error"
        err = repr(exc)
        raise
    finally:
        try:
            finish_cron_run(conn, run_id, status,
                            result if status == "ok" else None, err)
        except Exception:
            pass  # never let cron-status logging mask the real run outcome
        try:
            conn.close()
        except Exception:
            pass
    return result
