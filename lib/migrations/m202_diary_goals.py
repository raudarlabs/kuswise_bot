"""Optional additional goals for the diary. Keep purpose for older clients."""


def up(cur):
    cur.execute("ALTER TABLE diary_prefs ADD COLUMN IF NOT EXISTS goals TEXT[]")
