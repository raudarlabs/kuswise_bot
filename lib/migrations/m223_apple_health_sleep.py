"""Sleep from Apple Health (lib/apple_health.py).

``apple_health_links.sleep``: the person agreed to share sleep too; those who
connected before it existed did not, so it is off for them.
``health_nights``: one night a day (the day of waking up): when it began and
ended on the phone's clock and how long the person slept. Health data, so it
is in ``lib.privacy.HEALTH_TABLES``.
"""


def up(cur) -> None:
    cur.execute("ALTER TABLE apple_health_links ADD COLUMN IF NOT EXISTS sleep BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS health_nights (
            user_id BIGINT NOT NULL,
            date TEXT NOT NULL,
            minutes INTEGER NOT NULL,
            start_at TEXT NOT NULL,
            end_at TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, date)
        )""")
