"""Apple Health (lib/apple_health.py).

``apple_health_links``: who switched it on and since which day.
``health_days`` / ``health_workouts``: steps and workouts the iPhone app
read, only with the user's permission; health data, so both are in
``lib.privacy.HEALTH_TABLES``.
``weight_history.health_day``: the local day of a weigh-in taken from Apple
Health (NULL = entered in KusWise); one such weigh-in a day.
``user_profiles.weight_from_health``: the current weight is such a weigh-in,
so it stays out of AI prompts.
``training_marks.source``: ``user`` for the button, ``health`` for a workout.
"""


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS apple_health_links (
            user_id BIGINT PRIMARY KEY,
            since TEXT NOT NULL,
            connected_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            synced_at TIMESTAMPTZ
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS health_days (
            user_id BIGINT NOT NULL,
            date TEXT NOT NULL,
            steps INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, date)
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS health_workouts (
            user_id BIGINT NOT NULL,
            workout_id TEXT NOT NULL,
            date TEXT NOT NULL,
            kind TEXT NOT NULL,
            minutes INTEGER NOT NULL,
            PRIMARY KEY (user_id, workout_id)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS health_workouts_day ON health_workouts(user_id, date)")
    cur.execute("ALTER TABLE weight_history ADD COLUMN IF NOT EXISTS health_day TEXT")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS weight_history_health_day "
                "ON weight_history(user_id, health_day) WHERE health_day IS NOT NULL")
    cur.execute("ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS weight_from_health BOOLEAN NOT NULL DEFAULT FALSE")
    cur.execute("ALTER TABLE training_marks ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'user'")
