"""Idempotent reservations. No prompts, model output, or photos."""
def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS quota_operations (
            user_id BIGINT NOT NULL, operation TEXT NOT NULL,
            day TEXT NOT NULL, bucket TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'reserved'
                CHECK (state IN ('reserved','spent','grace','returned')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, operation)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS quota_operation_age ON quota_operations(created_at)")
    cur.execute("CREATE INDEX IF NOT EXISTS quota_operation_rate ON quota_operations(user_id,created_at)")
