"""Stream G: per-user consent decisions (health data first).

One row per (user, kind). ``status`` is ``prompted`` (asked, no answer yet),
``granted``, ``declined`` or ``revoked``. ``text_version`` records which
version of the consent text the user saw, as ``legal/README.md`` asks.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_consents (
            user_id BIGINT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            text_version TEXT,
            decided_at TIMESTAMPTZ,
            prompted_at TIMESTAMPTZ,
            PRIMARY KEY (user_id, kind)
        )
    """)
