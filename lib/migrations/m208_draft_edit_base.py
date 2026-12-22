"""meal_drafts.edit_base: the draft as it was before the user's first
change of grams or nutrition (app). On save it becomes one correction
(lib/meal_drafts.py), so a portion fixed before saving is remembered the
same way as one fixed after. NULL when nothing was changed by hand.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("ALTER TABLE meal_drafts ADD COLUMN IF NOT EXISTS edit_base TEXT")
