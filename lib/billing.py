"""Premium entitlement — the single source of truth for a user's tier.

Contract (other streams code against it — keep it):
    is_premium(conn, user_id) -> bool
        True while the user has an active Premium period (paid, trial,
        gift or referral), checked on every call — never only by a cron.

How it works (stream D, Telegram Stars; schema in
``lib/migrations/m160_billing.py``):

* Every period of Premium is a row in ``billing_grants`` (paid, trial,
  gift, referral). ``is_premium`` looks at the grants whose end is in the
  future and decides there and then — no cron flips a flag.
* A paid 30-day subscription grant runs to ``subscription_expiration_date``
  from ``successful_payment``. While the subscription is still set to renew
  (state ``active``) or the renewal just failed (``failed``), the grant
  keeps working ``GRACE_HOURS`` past its end, so a renewal that lands a few
  minutes late (or a failed charge the user fixes) does not lock anyone out.
  After a cancel (``canceled``) access ends exactly at the paid end.
* One-off purchases (year, half-price first month) and gifts are stacked
  after whatever Premium the user already has.
* Payments are idempotent by ``telegram_payment_charge_id`` (UNIQUE): a
  redelivered ``successful_payment`` records nothing and grants nothing.

Everything user-visible is behind the ``billing`` feature flag. Recording a
payment is not: if Telegram took the Stars, we store them.
"""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import psycopg

from lib import flags, trial_retention
from lib.log import error, info

# ---------------------------------------------------------------------------
# Prices and terms — AWAITING OWNER DECISION (RELEASE_2_0_PLAN.md §11, items
# 4, 6, 7, 9; legal/README.md §2). One place on purpose: the terms texts,
# invoices, pre-checkout validation and the admin page all read from here.
# ---------------------------------------------------------------------------
# Revisit pricing for new subscribers at iPhone launch. Never reprice an
# existing Telegram agreement or use the reference price for checkout.
BASE_MONTH_STARS = 260
PRICE_MONTH_STARS = 100
PRICE_YEAR_STARS = 1990       # one-off, 365 days, no auto-renew
PRICE_HALF_STARS = PRICE_MONTH_STARS // 2        # N13 "first month half price": one-off 30 days
TRIAL_DAYS = 7                # our own trial, Stars have none (PLATFORM_CHECKS §4)
LAUNCH_GIFT_DAYS = 30         # gift to existing users at 2.0 launch
GRACE_HOURS = 24              # after a renewal is due / failed
REFUND_WINDOW_DAYS = 7        # first Premium payment, no questions (terms §4)
SELF_SERVE_REFUND = True      # refund the first payment from /paysupport without the owner
SUPPORT_RESPONSE_DAYS = 2     # legal {support_response_days}
TERMS_VERSION = "2026-12-20-qa-trial-retention"  # bump when legal/*/terms.md changes

SUBSCRIPTION_PERIOD_S = 2592000  # the only period Telegram allows (30 days)
SUBSCRIPTION_MAX_STARS = 10000   # Telegram limit for a subscription price
YEAR_DAYS = 365
CURRENCY = "XTR"

PLAN_MONTH = "m"
PLAN_YEAR = "y"
PLAN_HALF = "h"

PLANS: dict[str, dict[str, Any]] = {
    PLAN_MONTH: {"stars": PRICE_MONTH_STARS, "days": 30, "subscription": True},
    PLAN_YEAR: {"stars": PRICE_YEAR_STARS, "days": YEAR_DAYS, "subscription": False},
    PLAN_HALF: {"stars": PRICE_HALF_STARS, "days": 30, "subscription": False},
}

PAYLOAD_PREFIX = "kw1"

# Subscription states. The first three come from BotSubscriptionUpdated; the
# list "can be extended" per the docs, unknown values are stored as they come.
STATE_ACTIVE = "active"
STATE_CANCELED = "canceled"
STATE_FAILED = "failed"
STATE_REFUNDED = "refunded"
_RENEWING_STATES = (STATE_ACTIVE, STATE_FAILED)

GRANT_PAYMENT = "payment"
GRANT_TRIAL = "trial"
GRANT_GIFT = "gift"
GRANT_LAUNCH_GIFT = "gift_launch"
GRANT_REFERRAL = "referral"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Invoice payload
# ---------------------------------------------------------------------------

def make_payload(plan: str, user_id: int) -> str:
    """``kw1:<plan>:<user_id>:<nonce>`` — well under Telegram's 128 bytes."""
    if plan not in PLANS:
        raise ValueError(f"unknown plan {plan!r}")
    return f"{PAYLOAD_PREFIX}:{plan}:{int(user_id)}:{secrets.token_hex(4)}"


def parse_payload(payload: str | None) -> dict | None:
    """``{"plan", "user_id"}`` or None if the payload is not ours."""
    parts = (payload or "").split(":")
    if len(parts) != 4 or parts[0] != PAYLOAD_PREFIX or parts[1] not in PLANS:
        return None
    if not parts[2].isdigit():
        return None
    return {"plan": parts[1], "user_id": int(parts[2])}


def plan_offered(plan: str) -> bool:
    """Restrict new sales without affecting existing renewals or refunds."""
    from lib import stage_qa
    return not stage_qa.active() and plan in PLANS and (plan == PLAN_MONTH or os.getenv("BILLING_MONTH_ONLY") != "1")


def validate_checkout(query: dict) -> str | None:
    """Static checks of a ``pre_checkout_query``; None = OK, else a reason
    code (``billing_d.precheckout_<code>`` is the user-facing text).

    No database here: this runs before ``init_db`` and must answer fast.
    """
    payer = (query.get("from") or {}).get("id")
    parsed = parse_payload(query.get("invoice_payload"))
    if parsed is None:
        return "stale"
    if not flags.is_enabled("billing", payer):
        return "unavailable"
    if parsed["user_id"] != payer:
        return "other_user"
    if not plan_offered(parsed["plan"]):
        return "unavailable"
    plan = PLANS[parsed["plan"]]
    if query.get("currency") != CURRENCY or query.get("total_amount") != plan["stars"]:
        return "stale"
    return None


# ---------------------------------------------------------------------------
# Telegram Bot API (payment methods only; messages go via telegram_helpers)
# ---------------------------------------------------------------------------

def _tg(method: str, payload: dict, timeout: float = 10.0) -> dict:
    from lib import stage_qa
    if stage_qa.active():
        return {"ok": False, "description": "QA sales disabled"}
    from lib.telegram_helpers import BASE_URL
    try:
        resp = httpx.post(f"{BASE_URL}/{method}", json=payload, timeout=timeout)
        return resp.json()
    except Exception as exc:  # network errors are reported, never raised
        return {"ok": False, "description": f"{type(exc).__name__}"}


def answer_pre_checkout(query_id: str, ok: bool, error_message: str | None = None) -> dict:
    payload: dict = {"pre_checkout_query_id": query_id, "ok": bool(ok)}
    if not ok:
        payload["error_message"] = (error_message or "")[:255] or "Payment unavailable"
    return _tg("answerPreCheckoutQuery", payload, timeout=3.0)


def create_invoice_link(plan: str, user_id: int, title: str, description: str,
                        label: str) -> str | None:
    """Invoice link for ``plan``. The 30-day plan is a Stars subscription,
    which Telegram allows only via ``createInvoiceLink`` (``sendInvoice`` has
    no ``subscription_period``)."""
    if not plan_offered(plan):
        return None
    spec = PLANS[plan]
    payload: dict = {
        "title": title[:32],
        "description": description[:255],
        "payload": make_payload(plan, user_id),
        "provider_token": "",
        "currency": CURRENCY,
        "prices": [{"label": label[:32], "amount": spec["stars"]}],
    }
    if spec["subscription"]:
        if spec["stars"] > SUBSCRIPTION_MAX_STARS:
            raise ValueError("subscription price above Telegram's limit")
        payload["subscription_period"] = SUBSCRIPTION_PERIOD_S
    resp = _tg("createInvoiceLink", payload)
    if resp.get("ok") and isinstance(resp.get("result"), str):
        return resp["result"]
    error("billing_invoice_link_failed", plan=plan, description=resp.get("description"))
    return None


def tg_refund(user_id: int, charge_id: str) -> dict:
    return _tg("refundStarPayment", {
        "user_id": int(user_id), "telegram_payment_charge_id": charge_id,
    })


def tg_set_subscription_canceled(user_id: int, charge_id: str, canceled: bool) -> dict:
    return _tg("editUserStarSubscription", {
        "user_id": int(user_id),
        "telegram_payment_charge_id": charge_id,
        "is_canceled": bool(canceled),
    })


def tg_star_transactions(offset: int = 0, limit: int = 100) -> dict:
    return _tg("getStarTransactions", {"offset": offset, "limit": limit})


# ---------------------------------------------------------------------------
# Storage. All SQL lives in PgStore; tests swap in an in-memory store with
# the same methods via ``_store_for``.
# ---------------------------------------------------------------------------

_PAYMENT_COLS = (
    "telegram_payment_charge_id", "provider_payment_charge_id", "user_id",
    "plan", "invoice_payload", "currency", "total_amount", "is_recurring",
    "is_first_recurring", "subscription_expiration_date", "subscription_id",
    "created_at", "refunded_at", "refund_source",
)
_SUB_COLS = (
    "id", "user_id", "first_charge_id", "last_charge_id", "invoice_payload",
    "plan", "state", "expires_at", "created_at", "updated_at", "last_event_at",
)
_GRANT_COLS = (
    "id", "user_id", "source", "starts_at", "ends_at", "charge_id",
    "subscription_id", "note", "created_at", "revoked_at",
)


class PgStore:
    def __init__(self, conn):
        self.conn = conn
        self.deferred = False

    def _all(self, sql: str, params: tuple, cols: tuple) -> list[dict]:
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [dict(zip(cols, r)) for r in rows]

    def _one(self, sql: str, params: tuple, cols: tuple) -> dict | None:
        rows = self._all(sql, params, cols)
        return rows[0] if rows else None

    def _write(self, sql: str, params: tuple):
        with self.conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone() if cur.description else None
        if not self.deferred:
            self.conn.commit()
        return row

    # payments
    def insert_payment(self, p: dict) -> bool:
        cols = [c for c in _PAYMENT_COLS if c in p]
        row = self._write(
            f"INSERT INTO billing_payments ({', '.join(cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))}) "
            "ON CONFLICT (telegram_payment_charge_id) DO NOTHING RETURNING id",
            tuple(p[c] for c in cols),
        )
        return row is not None

    def get_payment(self, charge_id: str) -> dict | None:
        return self._one(
            f"SELECT {', '.join(_PAYMENT_COLS)} FROM billing_payments "
            "WHERE telegram_payment_charge_id = %s",
            (charge_id,), _PAYMENT_COLS,
        )

    def list_payments(self, user_id: int) -> list[dict]:
        return self._all(
            f"SELECT {', '.join(_PAYMENT_COLS)} FROM billing_payments "
            "WHERE user_id = %s ORDER BY created_at, telegram_payment_charge_id",
            (user_id,), _PAYMENT_COLS,
        )

    def set_payment_subscription(self, charge_id: str, subscription_id: int) -> None:
        self._write(
            "UPDATE billing_payments SET subscription_id = %s "
            "WHERE telegram_payment_charge_id = %s",
            (subscription_id, charge_id),
        )

    def mark_payment_refunded(self, charge_id: str, source: str, at: datetime) -> bool:
        row = self._write(
            "UPDATE billing_payments SET refunded_at = %s, refund_source = %s "
            "WHERE telegram_payment_charge_id = %s AND refunded_at IS NULL RETURNING id",
            (at, source, charge_id),
        )
        return row is not None

    # subscriptions
    def insert_subscription(self, s: dict) -> int | None:
        cols = [c for c in _SUB_COLS if c in s and c != "id"]
        row = self._write(
            f"INSERT INTO billing_subscriptions ({', '.join(cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))}) "
            "ON CONFLICT (first_charge_id) DO NOTHING RETURNING id",
            tuple(s[c] for c in cols),
        )
        return row[0] if row else None

    def get_subscription(self, sub_id: int) -> dict | None:
        return self._one(
            f"SELECT {', '.join(_SUB_COLS)} FROM billing_subscriptions WHERE id = %s",
            (sub_id,), _SUB_COLS,
        )

    def latest_subscription(self, user_id: int, payload: str | None = None) -> dict | None:
        if payload is None:
            return self._one(
                f"SELECT {', '.join(_SUB_COLS)} FROM billing_subscriptions "
                "WHERE user_id = %s ORDER BY "
                "(state IN ('active','failed') AND expires_at > now()) DESC, "
                "(state='canceled' AND expires_at > now()) DESC, created_at DESC, id DESC LIMIT 1",
                (user_id,), _SUB_COLS,
            )
        return self._one(
            f"SELECT {', '.join(_SUB_COLS)} FROM billing_subscriptions "
            "WHERE user_id = %s AND invoice_payload = %s "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (user_id, payload), _SUB_COLS,
        )

    def update_subscription(self, sub_id: int, **fields) -> None:
        allowed = {"last_charge_id", "state", "expires_at", "updated_at", "last_event_at"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        self._write(
            f"UPDATE billing_subscriptions SET {', '.join(f'{k} = %s' for k in keys)} "
            "WHERE id = %s",
            tuple(fields[k] for k in keys) + (sub_id,),
        )

    # grants
    def insert_grant(self, g: dict) -> int | None:
        cols = [c for c in _GRANT_COLS if c in g and c != "id"]
        row = self._write(
            f"INSERT INTO billing_grants ({', '.join(cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))}) "
            "ON CONFLICT DO NOTHING RETURNING id",
            tuple(g[c] for c in cols),
        )
        return row[0] if row else None

    def live_grants(self, user_id: int, since: datetime) -> list[dict]:
        return self._all(
            f"SELECT {', '.join(_GRANT_COLS)} FROM billing_grants "
            "WHERE user_id = %s AND revoked_at IS NULL AND ends_at > %s "
            "ORDER BY starts_at, id",
            (user_id, since), _GRANT_COLS,
        )

    def has_grant(self, user_id: int, source: str) -> dict | None:
        return self._one(
            f"SELECT {', '.join(_GRANT_COLS)} FROM billing_grants "
            "WHERE user_id = %s AND source = %s ORDER BY id LIMIT 1",
            (user_id, source), _GRANT_COLS,
        )

    def revoke_grant_for_charge(self, charge_id: str, at: datetime) -> bool:
        row = self._write(
            "UPDATE billing_grants SET revoked_at = %s "
            "WHERE charge_id = %s AND revoked_at IS NULL RETURNING id",
            (at, charge_id),
        )
        return row is not None

    def trials_ending_between(self, start: datetime, end: datetime) -> list[dict]:
        return self._all(
            f"SELECT {', '.join(_GRANT_COLS)} FROM billing_grants "
            "WHERE source = 'trial' AND revoked_at IS NULL "
            "AND ends_at > %s AND ends_at <= %s ORDER BY id",
            (start, end), _GRANT_COLS,
        )

    def one_off_grants_ending_between(self, start: datetime, end: datetime) -> list[dict]:
        return self._all(
            f"SELECT {', '.join(_GRANT_COLS)} FROM billing_grants "
            "WHERE source = 'payment' AND subscription_id IS NULL "
            "AND revoked_at IS NULL AND ends_at > %s AND ends_at <= %s ORDER BY id",
            (start, end), _GRANT_COLS,
        )

    # terms, stamps, support
    def terms_version(self, user_id: int) -> str | None:
        row = self._one(
            "SELECT terms_version FROM billing_terms WHERE user_id = %s",
            (user_id,), ("terms_version",),
        )
        return row["terms_version"] if row else None

    def accept_terms(self, user_id: int, version: str, at: datetime) -> None:
        self._write(
            "INSERT INTO billing_terms (user_id, terms_version, accepted_at) "
            "VALUES (%s, %s, %s) ON CONFLICT (user_id) DO UPDATE "
            "SET terms_version = EXCLUDED.terms_version, accepted_at = EXCLUDED.accepted_at",
            (user_id, version, at),
        )

    def stamp_once(self, user_id: int, stamp: str, at: datetime) -> bool:
        row = self._write(
            "INSERT INTO billing_stamps (user_id, stamp, created_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (user_id, stamp) DO NOTHING RETURNING user_id",
            (user_id, stamp, at),
        )
        return row is not None

    def add_support(self, user_id: int, kind: str, body: str, at: datetime) -> int:
        row = self._write(
            "INSERT INTO billing_support (user_id, kind, body, created_at) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (user_id, kind, body, at),
        )
        return int(row[0])

    def has_meals(self, user_id: int) -> bool:
        with self.conn.cursor() as cur:
            cur.execute("SELECT 1 FROM meals WHERE user_id = %s LIMIT 1", (user_id,))
            return cur.fetchone() is not None

    def onboarded_user_ids(self) -> list[int]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT user_id FROM user_profiles "
                "WHERE onboarding_step = 'done' ORDER BY user_id"
            )
            return [int(r[0]) for r in cur.fetchall()]


def _store_for(conn):
    return PgStore(conn)


# ---------------------------------------------------------------------------
# Entitlement
# ---------------------------------------------------------------------------

_GRACE = timedelta(hours=GRACE_HOURS)


def _grant_end(grant: dict, subs: dict[int, dict | None], grace: bool) -> datetime:
    """Effective end of a grant: its ``ends_at``, plus the grace period for a
    subscription that is still set to renew (or whose renewal just failed)."""
    end = _aware(grant["ends_at"])
    sub = subs.get(grant.get("subscription_id")) if grant.get("subscription_id") else None
    if grace and sub and sub.get("state") in _RENEWING_STATES:
        return end + _GRACE
    return end


def premium_status(conn, user_id: int, now: datetime | None = None) -> dict:
    """Everything the /premium screen and is_premium need, in one read.

    Returns ``{"active", "until", "source", "subscription", "in_grace"}``:
    ``until`` is the paid/granted end of the current continuous run of
    Premium (without grace), ``source`` the grant source covering ``now``,
    ``subscription`` the user's latest subscription row (or None).
    """
    now = now or _now()
    from lib import stage_qa
    preview = stage_qa.override(conn, user_id, now)
    if preview is not None:
        return preview
    store = _store_for(conn)
    grants = store.live_grants(user_id, now - _GRACE)
    subs: dict[int, dict | None] = {}
    for g in grants:
        sid = g.get("subscription_id")
        if sid and sid not in subs:
            subs[sid] = store.get_subscription(sid)
    latest_sub = store.latest_subscription(user_id)

    ordered = sorted(grants, key=lambda x: (_aware(x["starts_at"]), x.get("id") or 0))
    covering = [
        g for g in ordered
        if _aware(g["starts_at"]) <= now < _grant_end(g, subs, grace=True)
    ]
    stars = any(g["source"] == GRANT_PAYMENT and _grant_end(g, subs, grace=True) > now
                for g in ordered)
    apple = any(g["source"] == "apple" for g in covering)
    paid = stars or apple
    renewing = sum(1 for s in subs.values() if s and s.get("state") in _RENEWING_STATES
                   and _aware(s["expires_at"]) + _GRACE > now)
    if not covering:
        return {"active": False, "paid": paid, "renewing": renewing, "until": None, "source": None,
                "subscription": latest_sub, "in_grace": False}
    best = max(covering, key=lambda g: _grant_end(g, subs, grace=False))
    until = _grant_end(best, subs, grace=False)
    # Extend the continuous run with grants stacked right after it
    # (a year bought during a trial, a gift on top of a subscription).
    for g in ordered:
        if _aware(g["starts_at"]) <= until + timedelta(seconds=1):
            until = max(until, _grant_end(g, subs, grace=False))
    return {
        "active": True,
        "paid": paid,
        "renewing": renewing,
        "until": until,
        "source": best["source"],
        "channel": ("both" if stars else "apple") if apple else ("stars" if stars else None),
        "subscription": latest_sub,
        "in_grace": now >= until,
    }


def premium_until(conn, user_id: int, now: datetime | None = None) -> datetime | None:
    st = premium_status(conn, user_id, now)
    return st["until"] if st["active"] else None


def is_premium(conn, user_id: int | None) -> bool:
    """True while the user has an active Premium period (paid, trial, gift
    or referral). Checked on every call by the end date — never by a cron.

    Sales flags never revoke existing entitlements.
    Fails closed on a database error (logged), so a broken read never hands
    out free Premium.
    """
    if user_id is None or conn is None:
        return False
    try:
        return bool(premium_status(conn, int(user_id))["active"])
    except Exception as exc:
        error("billing_is_premium_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        return False


def _stack_start(conn, user_id: int, now: datetime) -> datetime:
    """When a newly bought / gifted period should start: now, or at the end
    of the Premium the user already has."""
    until = premium_until(conn, user_id, now)
    return max(now, until) if until else now


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------

def _payment_transaction(conn, apply, *args):
    store = _store_for(conn)
    if not isinstance(conn, psycopg.Connection):
        return apply(store, conn, *args)
    # Keep the unique payment, subscription and grant in one transaction.
    # A caller may already have started a transaction with a profile read.
    store.deferred = True
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (int(args[0]),))
        result = apply(store, conn, *args)
    conn.commit()
    return result


def record_successful_payment(conn, user_id: int, sp: dict, now: datetime | None = None) -> dict:
    return _payment_transaction(conn, _apply_payment, user_id, sp, now)


def _apply_payment(store, conn, user_id: int, sp: dict,
                              now: datetime | None = None) -> dict:
    """Store a ``successful_payment`` and grant the period it pays for.

    Idempotent by ``telegram_payment_charge_id``. Returns
    ``{"status": "granted"|"duplicate"|"unknown_payload", "plan", "until",
    "renewal"}``.
    """
    now = now or _now()
    charge_id = sp.get("telegram_payment_charge_id") or ""
    if not charge_id:
        raise ValueError("Missing payment reference")
    payload = sp.get("invoice_payload") or ""
    parsed = parse_payload(payload)
    plan = parsed["plan"] if parsed else "unknown"
    exp_ts = sp.get("subscription_expiration_date")
    expires = datetime.fromtimestamp(int(exp_ts), tz=timezone.utc) if exp_ts else None
    is_recurring = bool(sp.get("is_recurring"))
    is_first = bool(sp.get("is_first_recurring"))

    inserted = store.insert_payment({
        "telegram_payment_charge_id": charge_id,
        "provider_payment_charge_id": sp.get("provider_payment_charge_id") or None,
        "user_id": int(user_id),
        "plan": plan,
        "invoice_payload": payload,
        "currency": sp.get("currency") or "",
        "total_amount": int(sp.get("total_amount") or 0),
        "is_recurring": is_recurring,
        "is_first_recurring": is_first,
        "subscription_expiration_date": expires,
        "created_at": now,
    })
    if not inserted:
        info("billing_payment_duplicate", user_id=user_id)
        return {"status": "duplicate", "plan": plan, "until": None, "renewal": False}

    info("billing_payment_recorded", user_id=user_id, plan=plan,
         amount=sp.get("total_amount"), recurring=is_recurring)
    if parsed is None:
        # Paid for something we do not recognise: keep the record, grant
        # nothing, let the owner sort it out from the admin page.
        error("billing_payment_unknown_payload", user_id=user_id)
        return {"status": "unknown_payload", "plan": plan, "until": None, "renewal": False}

    spec = PLANS[plan]
    renewal = False
    sub_id = None
    if spec["subscription"] or is_recurring or expires is not None:
        end = expires or (now + timedelta(days=spec["days"]))
        existing = None
        if is_recurring and not is_first:
            existing = store.latest_subscription(int(user_id), payload)
        if existing:
            renewal = True
            sub_id = existing["id"]
            store.update_subscription(
                sub_id, last_charge_id=charge_id, state=STATE_ACTIVE,
                expires_at=end, updated_at=now, last_event_at=now,
            )
        else:
            sub_id = store.insert_subscription({
                "user_id": int(user_id), "first_charge_id": charge_id,
                "last_charge_id": charge_id, "invoice_payload": payload,
                "plan": plan, "state": STATE_ACTIVE, "expires_at": end,
                "created_at": now, "updated_at": now, "last_event_at": now,
            })
        store.set_payment_subscription(charge_id, sub_id)
        start = now
    else:
        start = _stack_start(conn, int(user_id), now)
        end = start + timedelta(days=spec["days"])

    store.insert_grant({
        "user_id": int(user_id), "source": GRANT_PAYMENT,
        "starts_at": start, "ends_at": end, "charge_id": charge_id,
        "subscription_id": sub_id, "note": plan, "created_at": now,
    })
    return {"status": "granted", "plan": plan, "until": premium_until(conn, int(user_id), now) or end,
            "renewal": renewal}


def record_refunded_payment(conn, user_id: int, rp: dict, source: str = "telegram",
                            now: datetime | None = None) -> bool:
    return _payment_transaction(conn, _apply_refund, user_id, rp, source, now)


def _apply_refund(store, conn, user_id: int, rp: dict, source: str = "telegram",
                            now: datetime | None = None) -> bool:
    """Mark a payment refunded and revoke its period. Idempotent: returns
    True only the first time."""
    now = now or _now()
    charge_id = rp.get("telegram_payment_charge_id") or ""
    payment = store.get_payment(charge_id)
    if not payment or payment["user_id"] != int(user_id):
        return False
    changed = store.mark_payment_refunded(charge_id, source, now)
    store.revoke_grant_for_charge(charge_id, now)
    if payment and payment.get("subscription_id"):
        sub = store.get_subscription(payment["subscription_id"])
        if sub and sub["state"] != STATE_REFUNDED:
            store.update_subscription(sub["id"], state=STATE_REFUNDED,
                                      updated_at=now, last_event_at=now)
    return changed


def apply_subscription_update(conn, user_id: int, payload: str, state: str,
                              now: datetime | None = None) -> dict | None:
    """``BotSubscriptionUpdated``: store the new state of the subscription.

    The update carries no dates and no charge id — the expiry stays what the
    last ``successful_payment`` said. Returns the updated row with
    ``previous_state`` added, or None when we have no subscription with that
    payload (logged). Unknown states are stored as they come.
    """
    now = now or _now()
    store = _store_for(conn)
    sub = store.latest_subscription(int(user_id), payload)
    if not sub:
        error("billing_subscription_update_unknown", user_id=user_id, state=state)
        return None
    previous = sub["state"]
    if previous == STATE_REFUNDED:
        return dict(sub, previous_state=previous)
    state = (state or "")[:32]
    store.update_subscription(sub["id"], state=state, updated_at=now, last_event_at=now)
    return dict(sub, state=state, previous_state=previous)


def set_auto_renew(conn, user_id: int, enabled: bool,
                   now: datetime | None = None) -> dict:
    """Cancel / resume the user's Stars subscription via
    ``editUserStarSubscription``. Premium stays until the paid end either way.

    Returns ``{"ok": bool, "subscription": row|None}``.
    """
    now = now or _now()
    store = _store_for(conn)
    sub = store.latest_subscription(int(user_id))
    if not sub or sub["state"] == STATE_REFUNDED or _aware(sub["expires_at"]) <= now:
        return {"ok": False, "subscription": sub}
    return change_renewal(store, user_id, sub, enabled, now)


def change_renewal(store, user_id, sub, enabled, now):
    resp = tg_set_subscription_canceled(user_id, sub["first_charge_id"], not enabled)
    if not resp.get("ok") and sub["last_charge_id"] != sub["first_charge_id"]:
        # Unverified which charge id Telegram wants after renewals; try the latest.
        resp = tg_set_subscription_canceled(user_id, sub["last_charge_id"], not enabled)
    if not resp.get("ok"):
        error("billing_edit_subscription_failed", user_id=user_id,
              description=resp.get("description"))
        return {"ok": False, "subscription": sub}
    state = STATE_ACTIVE if enabled else STATE_CANCELED
    store.update_subscription(sub["id"], state=state, updated_at=now, last_event_at=now)
    return {"ok": True, "subscription": dict(sub, state=state)}


# ---------------------------------------------------------------------------
# Refunds (legal/uk/terms.md §4: the first Premium payment, on request,
# within 7 days, no questions; everything else — the owner decides)
# ---------------------------------------------------------------------------

def refund_eligibility(conn, user_id: int, now: datetime | None = None) -> dict:
    """``{"status": "eligible"|"review"|"none"|"already_refunded",
    "payment": row|None}`` for the self-serve refund button."""
    now = now or _now()
    payments = _store_for(conn).list_payments(int(user_id))
    if not payments:
        return {"status": "none", "payment": None}
    first = payments[0]
    if first.get("refunded_at"):
        latest = next((p for p in reversed(payments) if not p.get("refunded_at")), None)
        return {"status": "already_refunded" if latest is None else "review",
                "payment": latest or first}
    if now - _aware(first["created_at"]) <= timedelta(days=REFUND_WINDOW_DAYS):
        return {"status": "eligible", "payment": first}
    latest = next((p for p in reversed(payments) if not p.get("refunded_at")), first)
    return {"status": "review", "payment": latest}


def refund_payment(conn, user_id: int, charge_id: str, source: str,
                   now: datetime | None = None) -> dict:
    """Refund one payment through Telegram and revoke its period.

    ``source``: ``self`` (the user's button) or ``admin``. Also stops the
    subscription the payment belongs to, so it does not renew. Returns
    ``{"ok", "stars", "description"}``.
    """
    now = now or _now()
    store = _store_for(conn)
    payment = store.get_payment(charge_id)
    if not payment or payment["user_id"] != int(user_id):
        return {"ok": False, "stars": 0, "description": "payment not found"}
    if payment.get("refunded_at"):
        return {"ok": True, "stars": payment["total_amount"], "description": "already refunded"}
    resp = tg_refund(user_id, charge_id)
    if not resp.get("ok"):
        desc = str(resp.get("description") or "")
        # Telegram answers CHARGE_ALREADY_REFUNDED when it was refunded elsewhere.
        if "ALREADY_REFUNDED" not in desc.upper():
            error("billing_refund_failed", user_id=user_id, description=desc)
            return {"ok": False, "stars": payment["total_amount"], "description": desc}
    cancel_pending = False
    if payment.get("subscription_id"):
        sub = store.get_subscription(payment["subscription_id"])
        if sub and sub["state"] not in (STATE_CANCELED, STATE_REFUNDED):
            result = tg_set_subscription_canceled(user_id, sub["first_charge_id"], True)
            if not result.get("ok") and sub["last_charge_id"] != sub["first_charge_id"]:
                result = tg_set_subscription_canceled(user_id, sub["last_charge_id"], True)
            cancel_pending = not result.get("ok")
        elif not sub:
            cancel_pending = True
    if cancel_pending:
        error("billing_refund_cancel_unconfirmed", user_id=user_id)
    record_refunded_payment(conn, user_id, payment, source=source, now=now)
    info("billing_refunded", user_id=user_id, source=source, amount=payment["total_amount"])
    return {"ok": True, "stars": payment["total_amount"], "description": "",
            "cancel_pending": cancel_pending}


# ---------------------------------------------------------------------------
# Terms, trial, gifts, half-price offer
# ---------------------------------------------------------------------------

def terms_accepted(conn, user_id: int) -> bool:
    return _store_for(conn).terms_version(int(user_id)) == TERMS_VERSION


def accept_terms(conn, user_id: int, now: datetime | None = None) -> None:
    _store_for(conn).accept_terms(int(user_id), TERMS_VERSION, now or _now())


def trial_eligible(conn, user_id: int, now: datetime | None = None) -> bool:
    """Before any payment, subject to account and retained trial history."""
    from lib import age_policy
    if age_policy.pilot(user_id):
        from lib.database import get_profile
        profile = get_profile(conn, user_id)
        if age_policy.needs_age(profile, user_id) or age_policy.restricted(profile, user_id):
            return False
    from lib import stage_qa
    if stage_qa.override(conn, user_id, now or _now()) is not None:
        return False
    if trial_retention.blocked(conn, user_id, now or _now()):
        return False
    store = _store_for(conn)
    return (store.has_grant(int(user_id), GRANT_TRIAL) is None
            and store.has_grant(int(user_id), "apple") is None
            and not store.list_payments(int(user_id)))


def trial_on_visit(conn, uid):
    """First private Telegram interaction or authenticated Mini App visit.
    No onboarding prerequisite. The trial index arbitrates concurrent opens.
    """
    if not uid or uid <= 0 or not flags.is_enabled("billing", uid):
        return None
    try:
        return start_trial_if_eligible(conn, uid)
    except Exception as exc:
        conn.rollback()
        error("trial_visit_failed", user_id=uid, exc=exc)
        return None


def start_trial_if_eligible(conn, user_id: int, now: datetime | None = None) -> datetime | None:
    """Start on first visit, with meal save and /premium as fallbacks.
    Idempotent (one trial per user, unique index). Returns the
    trial end, or None when not started (flag off, already used, paid)."""
    if not flags.is_enabled("billing", user_id):
        return None
    now = now or _now()
    if not trial_eligible(conn, user_id, now):
        return None
    store = _store_for(conn)
    start = _stack_start(conn, int(user_id), now)
    end = start + timedelta(days=TRIAL_DAYS)
    gid = store.insert_grant({
        "user_id": int(user_id), "source": GRANT_TRIAL, "starts_at": start,
        "ends_at": end, "note": f"{TRIAL_DAYS}d", "created_at": now,
    })
    return end if gid else None


def grant_gift(conn, user_id: int, days: int, note: str = "",
               source: str = GRANT_GIFT, now: datetime | None = None) -> datetime | None:
    """Give ``days`` of Premium (owner gift, referral, launch gift), stacked
    after the user's current Premium. Returns the new end, or None when the
    grant already existed (launch gift is once per user)."""
    if days <= 0:
        raise ValueError("days must be positive")
    now = now or _now()
    start = _stack_start(conn, int(user_id), now)
    end = start + timedelta(days=int(days))
    gid = _store_for(conn).insert_grant({
        "user_id": int(user_id), "source": source, "starts_at": start,
        "ends_at": end, "note": (note or "")[:200], "created_at": now,
    })
    return end if gid else None


def gift_existing_users(conn, days: int = LAUNCH_GIFT_DAYS, dry_run: bool = True,
                        now: datetime | None = None) -> dict:
    """2.0 launch: ``days`` of Premium to every onboarded user, once each
    (``gift_launch`` unique per user). ``dry_run`` only counts."""
    store = _store_for(conn)
    ids = store.onboarded_user_ids()
    if dry_run:
        return {"dry_run": True, "users": len(ids), "granted": 0}
    granted = 0
    for uid in ids:
        if grant_gift(conn, uid, days, note="2.0 launch", source=GRANT_LAUNCH_GIFT, now=now):
            granted += 1
    return {"dry_run": False, "users": len(ids), "granted": granted}


def half_price_eligible(conn, user_id: int, now: datetime | None = None) -> bool:
    """N13: one discounted first month (one-off 30 days at
    ``PRICE_HALF_STARS``) for someone whose trial ended and who never paid.
    A Stars subscription cannot have a cheaper first period, so this is a
    one-off invoice without auto-renew (PLATFORM_CHECKS.md §4)."""
    if not plan_offered(PLAN_HALF):
        return False
    now = now or _now()
    store = _store_for(conn)
    if store.list_payments(int(user_id)) or store.has_grant(int(user_id), "apple"):
        return False
    trial = store.has_grant(int(user_id), GRANT_TRIAL)
    return bool(trial and _aware(trial["ends_at"]) <= now)


def has_meals(conn, user_id: int) -> bool:
    return _store_for(conn).has_meals(int(user_id))


def add_support_request(conn, user_id: int, kind: str, body: str,
                        now: datetime | None = None) -> int:
    return _store_for(conn).add_support(int(user_id), kind, (body or "")[:4000], now or _now())


def due_notifications(conn, now: datetime | None = None) -> list[dict]:
    """Billing reminders due now, each stamped so it is sent once:

    * ``trial_ending``  — trial ends within 24 h (plan: "day 6");
    * ``half_offer``    — trial ended in the last 48 h, never paid (N13, "day 8");
    * ``year_ending``   — a one-off paid period ends within 3 days.

    Returns ``[{"user_id", "kind", "until"}]``. Sending is the caller's job
    (``lib/handlers/payments.py::send_due_notifications``); call it from an
    hourly cron (stream B owns crons).
    """
    now = now or _now()
    store = _store_for(conn)
    out: list[dict] = []
    for g in store.trials_ending_between(now, now + timedelta(hours=24)):
        uid = int(g["user_id"])
        if not flags.is_enabled("billing", uid):
            continue
        if premium_until(conn, uid, now) and premium_until(conn, uid, now) > _aware(g["ends_at"]):
            continue  # already paid on top of the trial
        if store.stamp_once(uid, "trial_ending", now):
            out.append({"user_id": uid, "kind": "trial_ending", "until": _aware(g["ends_at"])})
    for g in store.trials_ending_between(now - timedelta(hours=48), now):
        uid = int(g["user_id"])
        if not flags.is_enabled("billing", uid) or not half_price_eligible(conn, uid, now):
            continue
        if premium_until(conn, uid, now):
            continue
        from lib import notify
        if not notify.allowed_now(conn, uid, "offer"):
            continue  # asked again next hour, inside the 48 h window
        if store.stamp_once(uid, "half_offer", now):
            out.append({"user_id": uid, "kind": "half_offer", "until": _aware(g["ends_at"])})
    for g in store.one_off_grants_ending_between(now, now + timedelta(days=3)):
        uid = int(g["user_id"])
        if not flags.is_enabled("billing", uid):
            continue
        until = premium_until(conn, uid, now)
        if until and until > _aware(g["ends_at"]):
            continue  # something else continues after it
        if store.stamp_once(uid, f"year_ending:{g['id']}", now):
            out.append({"user_id": uid, "kind": "year_ending", "until": _aware(g["ends_at"])})
    return out


def support_contact() -> str:
    """legal ``{support_contact}``: env ``SUPPORT_CONTACT`` (owner decision)."""
    return (os.environ.get("SUPPORT_CONTACT") or "").strip()
