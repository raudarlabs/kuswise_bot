"""Training days (main session, 2026-12-17).

``training_prefs.days``: the user's usual training weekdays, ``"0,2,4"``
(Monday = 0). ``training_marks``: a per-day override from the
"🏋️ Training today" button — ``trained`` true or false for that local date.
On a training day the calorie norm gets a bonus (``lib/targets.py``).
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS training_prefs (
            user_id BIGINT PRIMARY KEY,
            days TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS training_marks (
            user_id BIGINT NOT NULL,
            date TEXT NOT NULL,
            trained BOOLEAN NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, date)
        )
    """)
