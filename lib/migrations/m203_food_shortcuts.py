"""Account-level suppressed suggestions follow existing diary deletion/export."""


def up(cur):
    cur.execute("ALTER TABLE diary_prefs ADD COLUMN IF NOT EXISTS hidden_food_sets TEXT[]")
