"""Stream A (FIX_PLAN 1.10): one row per handled Telegram update_id, so a
redelivered update is skipped instead of processed twice. Pruned after
2 days by ``cleanup_service_tables``."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS processed_updates (
            update_id BIGINT PRIMARY KEY,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_processed_updates_created "
        "ON processed_updates(created_at)"
    )
