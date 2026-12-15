"""Stream K (N15, N18): a routed photo waiting for the user's button tap.

At most one row per user (a newer photo replaces it). ``kind`` is
``pantry`` (the original Telegram message, so "it's my food" can send it on
to the meal analysis) or ``delivery`` (the order items parsed from a
delivery screenshot, saved on "Log all"). Rows are deleted when used and
ignored after ``lib.handlers.recognition.PENDING_TTL_S``.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS image_route_pending (
            user_id BIGINT PRIMARY KEY,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
