"""Stream H: what the bot remembers about the user (N19, ``/memory``).

One row per fact. ``status`` is ``confirmed`` (shown on the card and used
in answers) or ``proposed`` (the assistant offered to remember it, the user
has not tapped "remember" yet; stale proposals are dropped after a day by
``lib.memory.propose_fact``). ``kind`` is ``fact`` for what the user told us
and ``hidden_dish`` for a frequent dish the user removed from the card.

Health facts (allergies, illnesses) are NOT stored here: they go through
``/health`` and its consent gate (stream G).
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_memory_facts (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'fact',
            text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'confirmed',
            source TEXT NOT NULL DEFAULT 'user',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            confirmed_at TIMESTAMPTZ
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_memory_facts_user "
        "ON user_memory_facts (user_id, status, kind)"
    )
