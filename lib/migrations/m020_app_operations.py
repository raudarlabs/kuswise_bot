"""Writes of the app that must happen once (lib/app_once.py). The answer is kept
for a short while, so a repeated request gets it instead of a second record."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_operations (
            user_id BIGINT NOT NULL,
            operation TEXT NOT NULL,
            answer JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, operation)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS app_operation_age ON app_operations(created_at)")
