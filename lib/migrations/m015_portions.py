"""Portion memory: what this user really eats, learned from their meals and
above all from their corrections (lib/personalization.py, lib/habits.py).

user_ingredient_portions: the usual amount of one ingredient for this user
("bread: ~50 g"), EWMA over saved meals; a correction weighs much more
(``corrections`` counts them, they go first in the prompt).
user_food_aliases.corrections: the same counter for whole dishes.
habit_digests: the day the nightly habits digest last ran for the user
(one model call per user per local day, lib/habits.py). The notes
themselves are ``user_memory_facts`` rows of kind ``habit``.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_ingredient_portions (
            user_id     BIGINT NOT NULL,
            name        TEXT NOT NULL,
            label       TEXT NOT NULL,
            grams       DOUBLE PRECISION NOT NULL,
            samples     INTEGER NOT NULL DEFAULT 0,
            corrections INTEGER NOT NULL DEFAULT 0,
            updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, name)
        )
        """
    )
    cur.execute(
        "ALTER TABLE user_food_aliases ADD COLUMN IF NOT EXISTS corrections INTEGER NOT NULL DEFAULT 0"
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS habit_digests (
            user_id    BIGINT PRIMARY KEY,
            last_day   TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
