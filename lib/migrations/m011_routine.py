"""Daily routine: extended onboarding and eat / drink reminders
(main session, 2026-12-17; flag ``routine``). See ``lib/routine.py``.

``routine_prefs``: one row per user.

* ``meals``       JSON list ``[{"type": "lunch", "time": "13:00"}]``, local time;
* ``water_times`` ``"10:30,15:00,18:00"``, local time;
* ``meals_on`` / ``water_on``  reminders the user agreed to;
* ``unanswered``  reminders sent in a row with no reaction (auto-pause at 3);
* ``last_sent_at``, ``paused_at``;
* ``interview``   JSON of the conversation in progress (answers, then the
  draft waiting for "save"); raw answers are dropped once summarised;
* ``interviewed_at`` when a conversation was saved; ``offered_at`` when the
  one-off invitation was sent.

``routine_sent``: one row per reminder actually sent (user, local date,
slot) — makes a reminder at-most-once and feeds the daily cap.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS routine_prefs (
            user_id BIGINT PRIMARY KEY,
            meals TEXT NOT NULL DEFAULT '[]',
            water_times TEXT NOT NULL DEFAULT '',
            meals_on BOOLEAN NOT NULL DEFAULT FALSE,
            water_on BOOLEAN NOT NULL DEFAULT FALSE,
            unanswered INTEGER NOT NULL DEFAULT 0,
            last_sent_at TIMESTAMPTZ,
            paused_at TIMESTAMPTZ,
            interview TEXT,
            interview_at TIMESTAMPTZ,
            interviewed_at TIMESTAMPTZ,
            offered_at TIMESTAMPTZ,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS routine_sent (
            user_id BIGINT NOT NULL,
            date TEXT NOT NULL,
            slot TEXT NOT NULL,
            sent_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, date, slot)
        )
    """)
