"""Notes a person writes for one day of the diary (lib/day_notes.py).

``health`` marks a note about an illness or a symptom: such notes are saved
only with health consent and are deleted when it is withdrawn.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS day_notes (
            id          BIGSERIAL PRIMARY KEY,
            user_id     BIGINT NOT NULL,
            day         TEXT NOT NULL,
            text        TEXT NOT NULL,
            health      BOOLEAN NOT NULL DEFAULT FALSE,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_day_notes_user_day ON day_notes (user_id, day)")
