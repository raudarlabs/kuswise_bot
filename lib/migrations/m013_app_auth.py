"""iPhone app login through Telegram (lib/app_auth.py).

app_login_codes: one-time codes the bot hands out after /start al_<challenge>;
only a hash is stored, with the PKCE challenge, used once, 5 minutes.
app_tokens: the app's Bearer tokens, hash only, sliding expiry.
app_auth_attempts: auth_exchange calls per hashed client IP per minute.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_login_codes (
            code_hash   TEXT PRIMARY KEY,
            user_id     BIGINT NOT NULL,
            challenge   TEXT NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            used_at     TIMESTAMPTZ
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_app_login_codes_user ON app_login_codes (user_id)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_tokens (
            token_hash    TEXT PRIMARY KEY,
            user_id       BIGINT NOT NULL,
            device        TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_used_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at    TIMESTAMPTZ NOT NULL,
            revoked_at    TIMESTAMPTZ
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_app_tokens_user ON app_tokens (user_id)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_auth_attempts (
            ip_hash       TEXT PRIMARY KEY,
            attempts      INTEGER NOT NULL DEFAULT 0,
            window_start  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
