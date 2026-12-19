"""Meal drafts (lib/meal_drafts.py, the owner's yes 19.12.2026).

A photo, text or voice first becomes a draft: shown, not counted. It is
saved into ``meals`` on "Save", 10 minutes after its last change, or
when the next meal arrives. Drafts never live in ``meals``, so no reader of
``meals`` (totals, summaries, insights, reports…) can count one.

``status``: ``open``, or ``saved`` with ``saved_meal_id`` (kept two days so
a late "Save" from the app still finds its meal). A discarded draft is
deleted. ``photo``: the app's picture (a small JPEG) until it is saved.
diary_prefs.quick_log: quick logging, saving at once as before.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS meal_drafts (
            id              BIGSERIAL PRIMARY KEY,
            user_id         BIGINT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'open',
            analysis        TEXT NOT NULL,
            raw             TEXT,
            note            TEXT,
            file_id         TEXT,
            photo           BYTEA,
            meal_type       TEXT,
            source          TEXT NOT NULL DEFAULT 'chat',
            chat_id         BIGINT,
            card_message_id BIGINT,
            tip_key         TEXT,
            late            BOOLEAN NOT NULL DEFAULT FALSE,
            saved_meal_id   BIGINT,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS meal_drafts_user_status_idx ON meal_drafts (user_id, status)")
    cur.execute("ALTER TABLE diary_prefs ADD COLUMN IF NOT EXISTS quick_log BOOLEAN NOT NULL DEFAULT FALSE")
