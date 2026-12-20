"""Isolated StoreKit sandbox. No raw receipts, no changes to Stars rows."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS apple_purchase_accounts (
            token UUID PRIMARY KEY,
            user_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS apple_purchase_uid ON apple_purchase_accounts(user_id)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS apple_transactions (
            transaction_id TEXT PRIMARY KEY, original_id TEXT NOT NULL,
            user_id BIGINT NOT NULL, product_id TEXT NOT NULL, signed_ms BIGINT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL, revoked BOOLEAN NOT NULL
        )
    """)
    cur.execute("ALTER TABLE apple_transactions ADD COLUMN IF NOT EXISTS auto_renew BOOLEAN")
    cur.execute("ALTER TABLE apple_transactions ADD COLUMN IF NOT EXISTS renewal_ms BIGINT")
    cur.execute("CREATE INDEX IF NOT EXISTS apple_tx_uid ON apple_transactions(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS apple_tx_origin ON apple_transactions(original_id)")
