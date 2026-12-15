"""Stream D (Telegram Stars billing): payments, subscriptions, granted periods.

Tables, all keyed by Telegram ``user_id``:

``billing_payments``
    One row per Stars charge (first payment, every renewal, one-off).
    ``telegram_payment_charge_id`` is UNIQUE: a redelivered
    ``successful_payment`` hits ``ON CONFLICT DO NOTHING`` and grants nothing.
    Rows are kept after ``/delete`` (accounting), see legal/README.md.
``billing_subscriptions``
    One row per Stars subscription (30-day auto-renew). ``first_charge_id``
    identifies it towards ``editUserStarSubscription``; ``state`` follows
    ``BotSubscriptionUpdated`` (active / canceled / failed) plus our own
    ``refunded``. The expiry comes only from ``successful_payment``.
``billing_grants``
    Every period of Premium we handed out: paid, trial, gift, referral.
    ``is_premium`` reads only this table (+ the subscription state for the
    grace period). At most one grant per charge, one trial per user, one
    launch gift per user (partial unique indexes).
``billing_terms``
    Who accepted which version of the terms before the first payment.
``billing_stamps``
    Once-per-user notification / offer stamps (trial reminders, half-price
    offer, year-ending reminder).
``billing_support``
    ``/paysupport`` requests (free text, refund requests outside the rule).
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS billing_payments (
            id BIGSERIAL PRIMARY KEY,
            telegram_payment_charge_id TEXT NOT NULL UNIQUE,
            provider_payment_charge_id TEXT,
            user_id BIGINT NOT NULL,
            plan TEXT NOT NULL,
            invoice_payload TEXT NOT NULL,
            currency TEXT NOT NULL,
            total_amount INTEGER NOT NULL,
            is_recurring BOOLEAN NOT NULL DEFAULT FALSE,
            is_first_recurring BOOLEAN NOT NULL DEFAULT FALSE,
            subscription_expiration_date TIMESTAMPTZ,
            subscription_id BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            refunded_at TIMESTAMPTZ,
            refund_source TEXT
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS billing_payments_user_idx "
        "ON billing_payments (user_id, created_at)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS billing_payments_created_idx "
        "ON billing_payments (created_at)"
    )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS billing_subscriptions (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            first_charge_id TEXT NOT NULL UNIQUE,
            last_charge_id TEXT NOT NULL,
            invoice_payload TEXT NOT NULL,
            plan TEXT NOT NULL,
            state TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_event_at TIMESTAMPTZ
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS billing_subscriptions_user_idx "
        "ON billing_subscriptions (user_id, created_at)"
    )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS billing_grants (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            source TEXT NOT NULL,
            starts_at TIMESTAMPTZ NOT NULL,
            ends_at TIMESTAMPTZ NOT NULL,
            charge_id TEXT,
            subscription_id BIGINT,
            note TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            revoked_at TIMESTAMPTZ
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS billing_grants_user_idx "
        "ON billing_grants (user_id, ends_at)"
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS billing_grants_charge_uidx "
        "ON billing_grants (charge_id) WHERE charge_id IS NOT NULL"
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS billing_grants_trial_uidx "
        "ON billing_grants (user_id) WHERE source = 'trial'"
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS billing_grants_launch_gift_uidx "
        "ON billing_grants (user_id) WHERE source = 'gift_launch'"
    )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS billing_terms (
            user_id BIGINT PRIMARY KEY,
            terms_version TEXT NOT NULL,
            accepted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS billing_stamps (
            user_id BIGINT NOT NULL,
            stamp TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, stamp)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS billing_support (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            kind TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            answered_at TIMESTAMPTZ
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS billing_support_status_idx "
        "ON billing_support (status, created_at)"
    )
