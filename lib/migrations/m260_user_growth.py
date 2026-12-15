"""Stream J (growth): one row per user for referrals and the emoji status.

One table on purpose (``lib/privacy.USER_TABLES`` gets one line, ``/delete``
removes everything):

* ``ref_code`` — the user's own invite code (random, UNIQUE). The invite
  link is ``t.me/<bot>?start=ref_<code>`` (or ``?startapp=ref_<code>`` for
  the Mini App).
* ``referred_by_code`` — the code that brought this user in. The inviter is
  stored by *code*, not by user id: if the inviter deletes their data, their
  code row is gone and nothing in other people's rows points at them.
* ``ref_status`` — ``pending`` → ``rewarded`` / ``rejected`` (see
  ``lib/referrals.py`` for the anti-abuse rules).
* ``emoji_*`` — consent to the streak emoji status (N29) and what was last
  set, so a daily refresh only calls Telegram when the value changes.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_growth (
            user_id BIGINT PRIMARY KEY,
            ref_code TEXT UNIQUE,
            referred_by_code TEXT,
            ref_via TEXT,
            ref_status TEXT,
            ref_reason TEXT,
            ref_joined_at TIMESTAMPTZ,
            ref_decided_at TIMESTAMPTZ,
            ref_bonus_days INTEGER NOT NULL DEFAULT 0,
            emoji_granted_at TIMESTAMPTZ,
            emoji_set_at TIMESTAMPTZ,
            emoji_value TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS user_growth_referred_by_idx "
        "ON user_growth (referred_by_code, ref_decided_at)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS user_growth_pending_idx "
        "ON user_growth (ref_joined_at) WHERE ref_status = 'pending'"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS user_growth_emoji_idx "
        "ON user_growth (user_id) WHERE emoji_granted_at IS NOT NULL"
    )
