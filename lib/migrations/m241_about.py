"""Stream H: three short answers about the user's cooking (lib/about.py).

One row per user. Each column is a choice 1..3 or NULL (not answered):
``cooking`` (how often they cook), ``obstacle`` (what gets in the way) and
``budget`` (how much the price matters). They go into the assistant's and
the recipe idea's prompt. Not health data.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_about (
            user_id    BIGINT PRIMARY KEY,
            cooking    SMALLINT,
            obstacle   SMALLINT,
            budget     SMALLINT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
