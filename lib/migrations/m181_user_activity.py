"""Stream G: last activity per user, for the inactive-account retention rule.

``last_seen_at`` is refreshed on inbound messages; ``inactive_warned_at`` is
stamped when the "we will delete your data" warning goes out and cleared
when the user comes back. See ``lib/privacy.py::purge_expired``.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_activity (
            user_id BIGINT PRIMARY KEY,
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            inactive_warned_at TIMESTAMPTZ
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_activity_seen "
        "ON user_activity(last_seen_at)"
    )
