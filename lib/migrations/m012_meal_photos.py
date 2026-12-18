"""Meal photos for the app's meal card (lib/meal_photos.py).

One small JPEG per meal. A photo sent in the chat is fetched from Telegram
the first time the app asks for it; a photo taken in the app has no
Telegram file, so it is stored when the meal is saved. Deleting the meal
deletes its photo (ON DELETE CASCADE); /delete clears the table through
lib/privacy.py.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS meal_photos (
            meal_id BIGINT PRIMARY KEY REFERENCES meals(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            jpeg BYTEA NOT NULL,
            created_at TEXT
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_meal_photos_user ON meal_photos (user_id)")
