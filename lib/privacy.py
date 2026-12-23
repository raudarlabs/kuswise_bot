"""Privacy core (stream G): what we keep about a user, how to export it,
delete it, and when it expires.

The texts in ``legal/`` promise four things this module makes true:

* ``/delete`` removes every row about the user, except payment records,
  which stay for accounting (``RETAINED_TABLES``);
* ``/export`` hands the user all of it as one JSON file;
* health data is stored only with consent, and withdrawing consent deletes it;
* the full model answer is cleared after ``AI_RAW_RETENTION_DAYS`` and
  accounts idle for ``INACTIVE_MONTHS`` are warned, then deleted.

Registry
--------
Every table holding per-user rows must appear in exactly one of:

``USER_TABLES``     deleted by ``/delete`` and exported by ``/export``;
``HEALTH_TABLES``   same, and also deleted when health consent is withdrawn;
``RETAINED_TABLES`` kept after ``/delete`` (payments), still exported.

``tests/test_stream_g.py`` parses the schema (legacy ``init_db`` plus every
``lib/migrations/m*.py``) and fails when a table with a user-id column is in
none of them. Streams adding tables add one line here::

    HEALTH_TABLES["wellbeing_logs"] = "user_id"   # stream F
    USER_TABLES["memory_facts"] = "user_id"       # stream H
    RETAINED_TABLES["payments"] = ("user_id", "accounting, 3 years")  # D

Tables without a per-user column that still mention users go to
``NON_USER_TABLES`` with a note on how they are handled.

Callers: ``lib/handlers/privacy.py`` (commands, consent buttons), stream F
(``has_health_consent`` before saving a wellbeing note), stream B's cron
(``purge_expired`` once a day).
"""
from __future__ import annotations

import html as _html
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from lib import billing, flags, trial_retention
from lib.trial_retention import trial_marker_until as trial_marker_until

FLAG = "privacy_cmds"

# ---------- Retention: proposals from legal/README.md §2 ----------
# AWAITING OWNER DECISION (legal/README.md §6.2). The same numbers are
# substituted into the /privacy text, so changing one here changes both the
# behaviour and the promise.
AI_RAW_RETENTION_DAYS = 90        # meals.ai_raw_response -> NULL after this
INACTIVE_MONTHS = 24              # idle this long -> warning
INACTIVE_GRACE_DAYS = 30          # ... then deleted this long after the warning
PURGE_BATCH = 200                 # users warned / deleted per purge run

# Version of the health-consent text the user agreed to. Bump when the text
# in legal/*/health_consent.md (and the i18n keys) changes materially.
HEALTH_CONSENT_VERSION = "2026-12-16-draft"

# Values for the {placeholders} of the /privacy and /terms texts.
# AWAITING OWNER DECISION: entries marked TBD are not decided yet
# (legal/README.md §2, §6). They render visibly so a tester notices.
LEGAL_VALUES: dict[str, Any] = {
    "min_age": 13,
    "inactive_months": INACTIVE_MONTHS,
    "ai_raw_days": AI_RAW_RETENTION_DAYS,
    "inactive_grace_days": INACTIVE_GRACE_DAYS,
    "price_month": billing.PRICE_MONTH_STARS,
    "price_year": billing.PRICE_YEAR_STARS,
    "trial_days": billing.TRIAL_DAYS,
    "operator_name": "[TBD operator_name]",
    "support_contact": "[TBD support_contact]",
    "governing_law": "[TBD governing_law]",
    "privacy_full_url": "[TBD privacy_full_url]",
    "terms_full_url": "[TBD terms_full_url]",
}


def legal_values() -> dict[str, Any]:
    return dict(LEGAL_VALUES)


# ---------- Registry: table -> user-id column ----------

# Deleted by /delete, exported by /export. Order is the delete order;
# ``users`` is handled last, separately.
USER_TABLES: dict[str, str] = {
    "pending_photos": "user_id",
    "pending_analyses": "user_id",
    "chat_sessions": "user_id",
    "daily_recommendations": "user_id",
    "daily_logs": "user_id",
    "meal_photos": "user_id",   # app meal card pictures (lib/meal_photos.py); before meals (FK)
    "meals": "user_id",
    "water_logs": "user_id",
    "water_prefs": "user_id",
    "weight_history": "user_id",
    "usage_quota": "user_id",
    "quota_operations": "user_id",
    "user_streaks": "user_id",
    "corrections": "user_id",
    "user_food_aliases": "user_id",
    "user_ingredient_portions": "user_id",  # usual amount per ingredient (lib/personalization.py)
    "habit_digests": "user_id",       # last nightly habits digest day (lib/habits.py)
    "menu_ocr_results": "user_id",
    "meal_plans": "user_id",
    "saved_recipes": "user_id",
    "qa_access": "user_id",
    "user_profiles": "user_id",
    "user_consents": "user_id",
    "user_activity": "user_id",
    "product_labels": "user_id",
    "diary_prefs": "user_id",  # stream E (migration 200)
    "scheduled_jobs": "user_id",      # stream B: delayed messages (lib/scheduler.py)
    "billing_stamps": "user_id",      # stream D: once-per-user billing reminders
    "billing_support": "user_id",     # stream D: /paysupport requests
    "wellbeing_asks": "user_id",      # stream F: delayed wellbeing questions sent
    "wellbeing_prefs": "user_id",     # stream F: question delay / off, assistant tone
    "dish_choices": "user_id",          # stream K: remembered dish variants
    "image_route_pending": "user_id",   # stream K: routed photo awaiting a tap
    "plan_prefs": "user_id",            # stream K: /plan budget settings
    "user_memory_facts": "user_id",   # stream H: /memory card (lib/memory.py)
    "day_notes": "user_id",           # notes for a day (lib/day_notes.py); health ones also go with the consent
    "user_about": "user_id",          # stream H: cooking / obstacle / budget answers (lib/about.py)
    "insight_tips": "user_id",        # stream I: tip of the day (N26)
    "insight_weekly": "user_id",      # stream I: goal of the week (N10)
    "insight_prefs": "user_id",       # stream I: seasonal tips on/off + stamps
    "report_links": "user_id",        # stream I: /report links (N7)
    "user_growth": "user_id",         # stream J: invite code, inviter's code, emoji-status consent
    "training_prefs": "user_id",      # usual training weekdays (lib/targets.py)
    "training_marks": "user_id",      # "training today" overrides per date
    "routine_prefs": "user_id",       # meal / water times, reminder switches (lib/routine.py)
    "routine_sent": "user_id",        # reminders sent, per day and slot
    "app_login_codes": "user_id",     # iPhone app login: one-time codes (hashes, lib/app_auth.py)
    "mcp_grants": "user_id",
    "app_tokens": "user_id",          # iPhone app login: sessions (token hashes, device name)
    "push_devices": "user_id",        # iPhone app push tokens (lib/push.py)
    "apple_identities": "user_id",    # Sign in with Apple: the Apple ID of the account (lib/apple_login.py)
    "meal_drafts": "user_id",         # meals shown but not saved yet (lib/meal_drafts.py)
    "push_tickets": "user_id",        # Expo push tickets awaiting a receipt (lib/push.py)
    "notify_log": "user_id",          # proactive messages decided (lib/notify.py)
    "notify_state": "user_id",        # last activity, unanswered count (lib/notify.py)
    "notify_prefs": "user_id",        # summaries / ideas / offers switches (lib/notify.py)
}

# Special-category (health) data: deleted by /delete AND by withdrawing
# health consent. Stream F adds its wellbeing tables here.
HEALTH_TABLES: dict[str, str] = {
    "saved_chats": "user_id",  # optional snapshots may contain sensitive content
    "app_plans": "user_id",
    "app_operations": "user_id",  # answers to repeated requests, a day at most (lib/app_once.py)
    "user_health_profile": "user_id",
    "wellbeing_logs": "user_id",      # stream F: wellbeing marks (N3)
    "apple_health_links": "user_id",  # Apple Health is on (lib/apple_health.py)
    "health_days": "user_id",         # steps a day, from Apple Health
    "health_workouts": "user_id",     # workouts, from Apple Health
    "health_nights": "user_id",       # sleep, from Apple Health
}

# Columns of otherwise-kept tables that are derived from health data and
# are cleared when consent is withdrawn: the allergen / Crohn warnings and
# the full model answer were computed from the user's allergens and
# conditions, so they would reveal them.
HEALTH_COLUMNS: dict[str, tuple[str, tuple[str, ...]]] = {
    # table: (user column, columns to NULL)
    "meals": ("user_id", ("allergen_warnings", "crohn_warnings", "ai_raw_response")),
}

# Kept after /delete: (user column, why). Exported, never deleted here.
# Stream D adds its payment tables, e.g.
#   RETAINED_TABLES["star_payments"] = ("user_id", "accounting, refunds")
RETAINED_TABLES: dict[str, tuple[str, str]] = {
    "apple_purchase_accounts": ("user_id", "sandbox ownership during restore"),
    "apple_transactions": ("user_id", "sandbox renewals and refunds"),
    # Stars payment evidence is separate from the refund data deadline.
    "billing_payments": ("user_id", "accounting and refunds"),
    "billing_subscriptions": ("user_id", "accounting; renewals are billed by Telegram"),
    "billing_grants": ("user_id", "trial / gift is granted once per user"),
    "billing_terms": ("user_id", "proof the terms were accepted before paying"),
}

# The account root. Deleted last.
ROOT_TABLE = ("users", "user_id")

# Tables with no per-user column, and how user ids inside them are handled.
NON_USER_TABLES: dict[str, str] = {
    "product_gaps": "daily barcode miss counts, no account identifiers",
    "nutrient_usage": "monthly public catalogue use counts only, no account identifiers",
    "agreed_products": "package facts read from labels only, no photos, user IDs or votes",
    "trial_markers": "pseudonymous trial only, no account id",
    "trial_marker_config": "single global key check",
    "schema_meta": "schema version only",
    "cron_runs": "user ids inside result_json / error are scrubbed by delete_user_data",
    "processed_updates": "Telegram update_id only (stream A dedupe), pruned after 2 days",
    "qa_ai_calls": "staging AI reservations without identities, content or credentials",
    "openai_spend_daily": "global spend counter per UTC day (stream C), no user data",
    "admin_auth_failures": "admin panel login failures by IP (stream C), no Telegram user",
    "app_auth_attempts": "iPhone app login attempts per hashed IP per minute, no Telegram user",
}


def deletable_tables() -> list[tuple[str, str]]:
    """(table, column) in delete order: health, then the rest, then users."""
    return list(HEALTH_TABLES.items()) + list(USER_TABLES.items()) + [ROOT_TABLE]


def exportable_tables() -> list[tuple[str, str]]:
    """(table, column) included in /export: everything we hold about the user."""
    return ([ROOT_TABLE] + list(USER_TABLES.items()) + list(HEALTH_TABLES.items())
            + [(t, c) for t, (c, _) in RETAINED_TABLES.items()])


def is_enabled(user_id: int | None) -> bool:
    return flags.is_enabled(FLAG, user_id)


# ---------- Small DB helpers ----------

def _table_exists(cur, table: str) -> bool:
    """True if ``table`` exists. Registry entries from streams that are not
    merged yet (or a DB not migrated yet) must not abort the transaction."""
    cur.execute("SELECT to_regclass(%s)", (table,))
    row = cur.fetchone()
    return bool(row and row[0])


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- Consent ----------

HEALTH = "health"
STATUS_PROMPTED = "prompted"
STATUS_GRANTED = "granted"
STATUS_DECLINED = "declined"
STATUS_REVOKED = "revoked"


def consent_status(conn, user_id: int, kind: str = HEALTH) -> str | None:
    """``prompted`` / ``granted`` / ``declined`` / ``revoked``, or None if
    the user was never asked."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status FROM user_consents WHERE user_id = %s AND kind = %s",
            (user_id, kind),
        )
        row = cur.fetchone()
    return row[0] if row else None


def has_health_consent(conn, user_id: int) -> bool:
    """Public check for every writer of health data (stream F before a
    wellbeing note, the /health input). Without it, do not store."""
    return consent_status(conn, user_id, HEALTH) == STATUS_GRANTED


def set_consent(conn, user_id: int, status: str, kind: str = HEALTH,
                commit: bool = True, version: str = HEALTH_CONSENT_VERSION) -> None:
    """Record a decision (granted / declined / revoked) with the text version."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_consents (user_id, kind, status, text_version, decided_at)
               VALUES (%s, %s, %s, %s, now())
               ON CONFLICT (user_id, kind) DO UPDATE SET
                   status = EXCLUDED.status,
                   text_version = EXCLUDED.text_version,
                   decided_at = EXCLUDED.decided_at""",
            (user_id, kind, status, version),
        )
    if commit:
        conn.commit()


def mark_consent_prompted(conn, user_id: int, kind: str = HEALTH) -> bool:
    """Stamp that the consent question was shown. Returns False if the user
    already has a row (asked before or decided), so callers ask only once."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_consents (user_id, kind, status, prompted_at)
               VALUES (%s, %s, %s, now())
               ON CONFLICT (user_id, kind) DO NOTHING""",
            (user_id, kind, STATUS_PROMPTED),
        )
        inserted = cur.rowcount > 0
    conn.commit()
    return inserted


def has_health_data(conn, user_id: int) -> bool:
    """True if the pre-2.0 health profile holds anything."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT 1 FROM user_health_profile
               WHERE user_id = %s
                 AND (cardinality(allergens) > 0 OR cardinality(conditions) > 0
                      OR notes <> '')""",
            (user_id,),
        )
        return cur.fetchone() is not None


def needs_existing_health_prompt(conn, user_id: int) -> bool:
    """True for a pre-2.0 user whose health profile holds data and who was
    never asked about consent. One round trip: this runs per message."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT EXISTS (
                   SELECT 1 FROM user_health_profile
                   WHERE user_id = %s
                     AND (cardinality(allergens) > 0 OR cardinality(conditions) > 0
                          OR notes <> ''))
               AND NOT EXISTS (
                   SELECT 1 FROM user_consents WHERE user_id = %s AND kind = %s)""",
            (user_id, user_id, HEALTH),
        )
        row = cur.fetchone()
    return bool(row and row[0])


def delete_health_data(conn, user_id: int, commit: bool = True) -> dict[str, int]:
    """Delete every health row of the user and clear health-derived columns.
    The diary itself stays. Also drops the /ask conversation (it may have
    discussed symptoms; it expires in an hour anyway)."""
    counts: dict[str, int] = {}
    with conn.cursor() as cur:
        if _table_exists(cur, "apple_health_links"):
            from lib import apple_health
            apple_health.forget(conn, user_id, weights=True)
        for table, col in HEALTH_TABLES.items():
            if not _table_exists(cur, table):
                continue
            cur.execute(f"DELETE FROM {table} WHERE {col} = %s", (user_id,))
            counts[table] = cur.rowcount
        if _table_exists(cur, "day_notes"):
            cur.execute("DELETE FROM day_notes WHERE user_id = %s AND health", (user_id,))
            counts["day_notes.health"] = cur.rowcount
        for table, (col, cols) in HEALTH_COLUMNS.items():
            if not _table_exists(cur, table):
                continue
            sets = ", ".join(f"{c} = NULL" for c in cols)
            cur.execute(f"UPDATE {table} SET {sets} WHERE {col} = %s", (user_id,))
            counts[f"{table}.health_columns"] = cur.rowcount
        cur.execute("DELETE FROM chat_sessions WHERE user_id = %s", (user_id,))
        counts["chat_sessions"] = cur.rowcount
    if commit:
        conn.commit()
    return counts


def revoke_health_consent(conn, user_id: int) -> dict[str, int]:
    """Withdraw consent and delete the data in one transaction."""
    try:
        counts = delete_health_data(conn, user_id, commit=False)
        set_consent(conn, user_id, STATUS_REVOKED, commit=False)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return counts


def decline_health_consent(conn, user_id: int, delete_existing: bool = False) -> None:
    """Record "not now". ``delete_existing`` is for pre-2.0 users who chose
    "delete my health data" instead of agreeing."""
    try:
        if delete_existing:
            delete_health_data(conn, user_id, commit=False)
        set_consent(conn, user_id, STATUS_DECLINED, commit=False)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def grant_health_consent(conn, user_id: int) -> None:
    set_consent(conn, user_id, STATUS_GRANTED)


# ---------- Delete ----------

def _scrub_cron_runs(cur, user_id: int) -> int:
    """Crons store per-user errors as ``{"user_id": ..., "error": ...}`` in
    ``cron_runs.result_json`` (FIX_PLAN 3.2). Replace the id with null so the
    observability rows survive without pointing at a deleted person."""
    if not _table_exists(cur, "cron_runs"):
        return 0
    needle = str(int(user_id))
    cur.execute(
        "SELECT id, result_json, error FROM cron_runs "
        "WHERE result_json LIKE %s OR error LIKE %s",
        (f"%{needle}%", f"%{needle}%"),
    )
    rows = cur.fetchall()
    changed = 0
    for run_id, result_json, err in rows:
        new_json = _scrub_json_text(result_json, int(user_id))
        new_err = _scrub_text(err, int(user_id))
        if new_json != result_json or new_err != err:
            cur.execute(
                "UPDATE cron_runs SET result_json = %s, error = %s WHERE id = %s",
                (new_json, new_err, run_id),
            )
            changed += 1
    return changed


def _scrub_json_text(raw: str | None, user_id: int) -> str | None:
    if not raw:
        return raw
    try:
        data = json.loads(raw)
    except Exception:
        return _scrub_text(raw, user_id)

    def walk(v):
        if isinstance(v, dict):
            return {k: (None if k.endswith("user_id") and _same_id(x, user_id) else walk(x))
                    for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v if not _same_id(x, user_id)]
        if isinstance(v, str):
            return _scrub_text(v, user_id)
        return v

    return json.dumps(walk(data), ensure_ascii=False)


def _scrub_text(text: str | None, user_id: int) -> str | None:
    """Replace the id as a whole number only (not inside a longer id)."""
    if not text:
        return text
    return re.sub(rf"(?<!\d){int(user_id)}(?!\d)", "[deleted]", text)


def _same_id(value, user_id: int) -> bool:
    try:
        return not isinstance(value, bool) and int(value) == user_id
    except (TypeError, ValueError):
        return False


def delete_user_data(conn, user_id: int) -> dict[str, int]:
    """Delete everything about ``user_id`` except ``RETAINED_TABLES``, in one
    transaction. Returns rows deleted per table. Raises (after rollback) on
    a DB error, so the caller can tell the user it did not happen.

    First stops auto-renewal of a Stars subscription (stream D): the
    subscription rows are retained, but Telegram would keep charging a user
    who deleted their account."""
    uncertain = _stop_auto_renew(conn, user_id)
    _clear_emoji_status(conn, user_id)
    return _erase(conn, user_id, uncertain)


def _erase(conn, user_id, uncertain=None, *, now=None):
    counts: dict[str, int] = {}
    try:
        with conn.cursor() as cur:
            trial_retention.forget_trial(conn, user_id, now or _now())
            if uncertain is not None and _table_exists(cur, "billing_subscriptions"):
                cur.execute("UPDATE billing_subscriptions SET cancel_pending=TRUE WHERE user_id=%s "
                            "AND state IN ('active','failed') AND expires_at > now()", (user_id,))
                if uncertain or cur.rowcount:
                    counts["cancel_pending"] = 1
            # First, as in lib/apple_health.py: a sync running now ends before this or finds no profile.
            cur.execute("SELECT 1 FROM user_profiles WHERE user_id = %s FOR UPDATE", (user_id,))
            for table, col in deletable_tables():
                if not _table_exists(cur, table):
                    continue
                cur.execute(f"DELETE FROM {table} WHERE {col} = %s", (user_id,))
                counts[table] = cur.rowcount
            counts["cron_runs.scrubbed"] = _scrub_cron_runs(cur, user_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return counts


def _clear_emoji_status(conn, user_id: int) -> None:
    """Stream J: remove the streak emoji status we set, best effort (it
    would expire by itself within 48 h)."""
    try:
        from lib.share import disable_emoji_status
        disable_emoji_status(conn, user_id)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _stop_auto_renew(conn, user_id: int) -> bool:
    """True means cancellation could not be confirmed."""
    from lib import billing
    try:
        result = billing.set_auto_renew(conn, user_id, False)
        sub = result.get("subscription")
        if result.get("ok") or not sub or sub["state"] in (billing.STATE_CANCELED, billing.STATE_REFUNDED):
            return False
        return billing._aware(sub["expires_at"]) > _now()
    except Exception:
        conn.rollback()
        return True


def retry_cancellations(conn):
    """Retry the exact retained subscriptions, never a later purchase."""
    from lib import billing
    store = billing.PgStore(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM billing_subscriptions WHERE cancel_pending ORDER BY updated_at LIMIT 4")
        ids = [r[0] for r in cur.fetchall()]
    conn.commit()
    cleared = 0
    for sid in ids:
        sub = store.get_subscription(sid)
        if not sub:
            continue
        now = _now()
        done = (sub["state"] in (billing.STATE_CANCELED, billing.STATE_REFUNDED)
                or billing._aware(sub["expires_at"]) <= now)
        if not done:
            done = billing.change_renewal(store, sub["user_id"], sub, False, now)["ok"]
        with conn.cursor() as cur:
            cur.execute("UPDATE billing_subscriptions SET cancel_pending=%s, updated_at=now() WHERE id=%s",
                        (not done, sid))
        conn.commit()
        cleared += int(done)
    return {"checked": len(ids), "cleared": cleared}


# ---------- Export ----------

EXPORT_FORMAT = "kuswise-export/1"


def export_user_data(conn, user_id: int) -> dict[str, Any]:
    """Everything we hold about the user, as plain JSON-able data."""
    tables: dict[str, list[dict[str, Any]]] = {}
    with conn.cursor() as cur:
        for table, col in exportable_tables():
            if not _table_exists(cur, table):
                continue
            cur.execute(f"SELECT * FROM {table} WHERE {col} = %s", (user_id,))
            names = [d[0] for d in (cur.description or [])]
            rows = [dict(zip(names, r)) for r in cur.fetchall()]
            if table == "mcp_grants":
                rows = [{k: r[k] for k in ("client_id", "phase", "expires_at") if k in r} for r in rows]
            if rows:
                tables[table] = rows
    return {
        "format": EXPORT_FORMAT,
        "exported_at": _now().isoformat(),
        "user_id": user_id,
        "retained_after_delete": sorted(RETAINED_TABLES),
        "tables": tables,
    }


def _json_default(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return None
    return str(v)


def export_json_bytes(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2, default=_json_default).encode("utf-8")


# ---------- Activity + retention ----------

STARS_REFUND_DATA_DAYS = 14


def _retention_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("Retention timestamps must include a time zone")
    return value.astimezone(timezone.utc)


def stars_refund_data_until(*, period_end_or_one_off_payment: datetime,
                            dispute_open: bool | None, resolved_at: datetime | None = None) -> datetime | None:
    """Deadline for refund data only. Pass the payment time only for non-period purchases.

    An unresolved or unknown dispute status blocks expiry. Independent accounting
    records and pending subscription cancellations have separate lifecycles.
    """
    if dispute_open is not False:
        return None
    end = _retention_utc(period_end_or_one_off_payment) + timedelta(days=STARS_REFUND_DATA_DAYS)
    return max(end, _retention_utc(resolved_at)) if resolved_at is not None else end


def preview_stars_refunds(conn, *, disputes: dict, now: datetime) -> dict[str, int]:
    """Read-only counts for QA. Never authorize deletion of the shared payment row.

    disputes maps an internal payment id to (open, resolved_at). Missing evidence
    blocks expiry. All current products, even non-renewing ones, have a period.
    """
    now = _retention_utc(now)
    counts = dict(hold=0, unknown=0, within_window=0, due_for_review=0)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.id, p.plan, p.created_at, g.ends_at, s.cancel_pending,
                   p.subscription_id, p.subscription_expiration_date
            FROM billing_payments p
            LEFT JOIN billing_grants g ON g.charge_id=p.telegram_payment_charge_id
                AND g.user_id=p.user_id AND g.source=%s
            LEFT JOIN billing_subscriptions s ON s.id=p.subscription_id AND s.user_id=p.user_id
            WHERE p.currency='XTR'
        """, (billing.GRANT_PAYMENT,))
        for pid, plan, paid, end, pending, sub, expires in cur:
            opened, resolved = disputes.get(pid, (None, None))
            if opened is True or pending:
                counts["hold"] += 1
                continue
            if (opened is not False or plan not in billing.PLANS or not end or end <= paid
                    or (sub is not None and pending is None)
                    or (billing.PLANS[plan]["subscription"] and sub is None)
                    or (expires and expires != end)):
                counts["unknown"] += 1
                continue
            deadline = stars_refund_data_until(period_end_or_one_off_payment=end,
                                               dispute_open=False, resolved_at=resolved)
            counts["due_for_review" if deadline <= now else "within_window"] += 1
    return counts


def touch_activity(conn, user_id: int) -> None:
    """Refresh the user's last activity (at most one write per hour) and
    cancel a pending inactivity warning."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_activity (user_id, last_seen_at)
               VALUES (%s, now())
               ON CONFLICT (user_id) DO UPDATE SET
                   last_seen_at = now(), inactive_warned_at = NULL
               WHERE user_activity.last_seen_at < now() - interval '1 hour'
                  OR user_activity.inactive_warned_at IS NOT NULL""",
            (user_id,),
        )
    conn.commit()


def _default_warn(conn, user_id: int) -> str:
    """Send the inactivity warning. ``sent`` / ``blocked`` / ``failed``."""
    from lib import i18n
    from lib.database import get_profile, set_blocked
    from lib.telegram_helpers import is_blocked_response, send_message

    profile = get_profile(conn, user_id)
    text = i18n.t("privacy.inactive_warning", locale=i18n.locale_of(profile),
                  months=INACTIVE_MONTHS, days=INACTIVE_GRACE_DAYS)
    resp = send_message(user_id, text)
    if not isinstance(resp, dict) or resp.get("ok") is not True:
        if is_blocked_response(resp):
            try:
                set_blocked(conn, user_id, True)
            except Exception:
                conn.rollback()
            return "blocked"
        return "failed"
    return "sent"


def purge_expired(conn, *, dry_run: bool = False,
                  warn: Callable[[Any, int], str] | None = None,
                  now: datetime | None = None) -> dict[str, Any]:
    """Apply the retention rules. Meant for a daily cron (stream B).

    1. ``meals.ai_raw_response`` older than ``AI_RAW_RETENTION_DAYS`` -> NULL.
    2. Every user gets a ``user_activity`` row (missing ones start "now", so
       the clock never runs backwards for users from before this table).
    3. Idle ``INACTIVE_MONTHS`` and not warned -> warning message, stamp.
    4. Warned ``INACTIVE_GRACE_DAYS`` ago and not back since -> full delete.

    Runs only when the ``privacy_cmds`` flag is ``on`` for everyone: deleting
    accounts must not start before the texts are published. Returns counters
    for ``cron_runs.result_json`` (ids are not included).
    """
    if flags.mode(FLAG) != "on":
        return {"ok": True, "skipped": "flag_off"}
    warn = warn or _default_warn
    now = now or _now()
    raw_cutoff = (now - timedelta(days=AI_RAW_RETENTION_DAYS)).isoformat()
    result: dict[str, Any] = {"ok": True, "dry_run": dry_run}

    with conn.cursor() as cur:
        if dry_run:
            cur.execute(
                "SELECT count(*) FROM meals WHERE ai_raw_response IS NOT NULL "
                "AND created_at < %s", (raw_cutoff,))
            result["ai_raw_cleared"] = (cur.fetchone() or [0])[0]
        else:
            cur.execute(
                "UPDATE meals SET ai_raw_response = NULL "
                "WHERE ai_raw_response IS NOT NULL AND created_at < %s", (raw_cutoff,))
            result["ai_raw_cleared"] = cur.rowcount
            cur.execute(
                "INSERT INTO user_activity (user_id, last_seen_at) "
                "SELECT user_id, %s FROM users ON CONFLICT (user_id) DO NOTHING", (now,))
            result["activity_seeded"] = cur.rowcount
        result["trial_markers_due"] = trial_retention.cleanup(conn, now, dry_run)
    conn.commit()

    # Add calendar months to the original timestamp. Feb 29 clamps to
    # Feb 28 in a non-leap target year, independent of the session timezone.
    due = ("(last_seen_at AT TIME ZONE 'UTC') + make_interval(months => %s) "
           "<= (%s::timestamptz AT TIME ZONE 'UTC')")
    with conn.cursor() as cur:
        cur.execute(
            "SELECT user_id FROM user_activity "
            "WHERE inactive_warned_at IS NULL AND " + due +
            " ORDER BY last_seen_at LIMIT %s", (INACTIVE_MONTHS, now, PURGE_BATCH))
        to_warn = [r[0] for r in cur.fetchall()]
    # A paying user is never "inactive" (owner decision 2026-12-16: Premium
    # keeps the whole history), even if they have not logged for months.
    to_warn = [uid for uid in to_warn if not _premium(conn, uid)]
    warned = {"sent": 0, "blocked": 0, "failed": 0}
    for uid in to_warn:
        if dry_run:
            continue
        try:
            outcome = warn(conn, uid)
        except Exception:
            outcome = "failed"
        warned[outcome] = warned.get(outcome, 0) + 1
        if outcome != "sent":
            continue  # retry tomorrow; the grace period starts only once warned
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE user_activity SET inactive_warned_at = %s WHERE user_id = %s "
                "AND inactive_warned_at IS NULL AND " + due,
                (now, uid, INACTIVE_MONTHS, now))
        conn.commit()
    result["inactive_to_warn"] = len(to_warn)
    result["inactive_warned"] = warned

    delete_before = now - timedelta(days=INACTIVE_GRACE_DAYS)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT user_id FROM user_activity "
            "WHERE inactive_warned_at IS NOT NULL AND inactive_warned_at <= %s "
            "AND last_seen_at < inactive_warned_at "
            "ORDER BY inactive_warned_at LIMIT %s", (delete_before, PURGE_BATCH))
        to_delete = [r[0] for r in cur.fetchall()]
    to_delete = [uid for uid in to_delete if not _premium(conn, uid)]
    deleted = errors = 0
    for uid in to_delete:
        if dry_run:
            continue
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (uid,))
                cur.execute("SELECT 1 FROM user_activity WHERE user_id=%s AND inactive_warned_at <= %s "
                            "AND last_seen_at < inactive_warned_at AND " + due + " FOR UPDATE",
                            (uid, delete_before, INACTIVE_MONTHS, now))
                eligible = bool(cur.fetchone())
            if not eligible or _premium(conn, uid):
                conn.rollback()
                continue
            _erase(conn, uid, now=now)
            deleted += 1
        except Exception:
            conn.rollback()
            errors += 1
    result["inactive_to_delete"] = len(to_delete)
    result["inactive_deleted"] = deleted
    result["inactive_delete_errors"] = errors
    return result


def _premium(conn, user_id: int) -> bool:
    """Premium users are exempt from inactivity deletion. A failed check
    counts as Premium: wrongly keeping an account is recoverable, wrongly
    deleting a paying user's history is not."""
    try:
        from lib.billing import premium_status
        status = premium_status(conn, user_id)
        return bool(status["active"] or status["paid"])
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return True


# ---------- Admin channel (FIX_PLAN 3.5) ----------

_GOAL_LABELS = {"lose": "🔥 Lose", "maintain": "⚖️ Maintain", "gain": "💪 Gain"}


def admin_new_user_text(profile: dict) -> str:
    """New-user post for ADMIN_NOTIFY_CHAT_ID: id and goal only. Name,
    @username, weight, height, age and sex stay out of the channel; look
    them up in the admin panel when needed."""
    profile = profile or {}
    goal = profile.get("goal") or ""
    goal_lbl = _GOAL_LABELS.get(goal) or (_html.escape(str(goal)) if goal else "—")
    uid = _html.escape(str(profile.get("user_id") or "—"))
    return f"🆕 <b>New user onboarded</b>\nid <code>{uid}</code> · 🎯 Goal: {goal_lbl}"
