"""Details from Apple Health (lib/apple_health.py ``DETAILS``).

``apple_health_links.details``: the person agreed to share burned calories,
heart rate, distance and, with sleep, its stages; those who connected before
it existed did not, so it is off for them.
``detail`` of a day, a workout and a night: what the phone read about it, as
checked by ``apple_health.parse``. NULL = nothing or not agreed to. These
tables are already in ``lib.privacy.HEALTH_TABLES``.
"""


def up(cur) -> None:
    cur.execute("ALTER TABLE apple_health_links ADD COLUMN IF NOT EXISTS details BOOLEAN NOT NULL DEFAULT FALSE")
    for table in ("health_days", "health_workouts", "health_nights"):
        cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS detail JSONB")
