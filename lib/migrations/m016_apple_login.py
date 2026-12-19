"""Sign in with Apple (lib/apple_login.py).

apple_identities: one Apple ID (``sub``) per account. ``user_id`` is a
Telegram id, or a synthetic app-only id from ``app_only_user_seq``
(lib/identity.py). ``email`` may be Apple's private relay address; it is
never shown in the chat. ``refresh_token_enc`` is for the revoke on
account deletion, once the server has an Apple key (not yet).
app_login_codes.purpose: ``login`` (/start al_…) or ``link`` (/start ak_…,
joining an Apple-only account to this Telegram account).
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS apple_identities (
            sub               TEXT PRIMARY KEY,
            user_id           BIGINT NOT NULL UNIQUE,
            email             TEXT,
            refresh_token_enc TEXT,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    cur.execute("CREATE SEQUENCE IF NOT EXISTS app_only_user_seq")
    cur.execute("ALTER TABLE app_login_codes ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'login'")
