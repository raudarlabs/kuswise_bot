"""Explicitly saved conversations and the user's current meal plan."""
from __future__ import annotations


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS saved_chats (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            messages JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS saved_chats_owner ON saved_chats(user_id, id DESC)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_plans (
            user_id BIGINT PRIMARY KEY,
            plan JSONB NOT NULL
        )
    """)
