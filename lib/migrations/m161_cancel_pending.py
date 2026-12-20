"""Retry cancellation on retained subscription rows only."""


def up(cur) -> None:
    cur.execute("ALTER TABLE billing_subscriptions ADD COLUMN IF NOT EXISTS "
                "cancel_pending BOOLEAN NOT NULL DEFAULT FALSE")
