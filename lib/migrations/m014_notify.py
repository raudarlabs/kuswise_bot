"""One gate for every proactive message (lib/notify.py, flag ``notify_hub``).

notify_log: one row per proactive message decided (sent, pushed or dropped),
for the daily cap and per-kind metrics (opened within an hour, etc.).
notify_state: per user — last activity (for "not while you are here"),
messages without a reaction in a row, and when the pause notice went out.
notify_prefs: the summaries / ideas / offers switches (NULL = default).
push_devices: Expo push tokens of the iPhone app, tied to the login session.
push_tickets: Expo tickets awaiting a receipt check.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notify_log (
            id          BIGSERIAL PRIMARY KEY,
            user_id     BIGINT NOT NULL,
            kind        TEXT NOT NULL,
            category    TEXT NOT NULL,
            channel     TEXT,
            status      TEXT NOT NULL,
            reason      TEXT,
            local_date  TEXT NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            opened_at   TIMESTAMPTZ
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notify_log_user_date ON notify_log (user_id, local_date)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notify_state (
            user_id          BIGINT PRIMARY KEY,
            last_active_at   TIMESTAMPTZ,
            unanswered       INTEGER NOT NULL DEFAULT 0,
            paused_notice_at TIMESTAMPTZ
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notify_prefs (
            user_id    BIGINT PRIMARY KEY,
            summaries  BOOLEAN,
            ideas      BOOLEAN,
            offers     BOOLEAN
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS push_devices (
            token       TEXT PRIMARY KEY,
            user_id     BIGINT NOT NULL,
            login_hash  TEXT,
            platform    TEXT NOT NULL,
            device      TEXT,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_push_devices_user ON push_devices (user_id)")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS push_tickets (
            ticket_id   TEXT PRIMARY KEY,
            token       TEXT NOT NULL,
            user_id     BIGINT NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
