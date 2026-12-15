"""Stream K (N16): the dish variant a user picked, remembered per dish.

One row per (user, dish). ``dish_id`` / ``variant_id`` are the ids from
``lib/data/uk_dishes.json``. When the analysis recognises the same dish
again, ``lib.dishes.apply_reference`` uses this variant instead of the
default one, and the variant buttons mark it with a star.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS dish_choices (
            user_id BIGINT NOT NULL,
            dish_id TEXT NOT NULL,
            variant_id TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, dish_id)
        )
    """)
