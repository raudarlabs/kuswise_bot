"""Optional self-reported PAL category. No automatic default for old accounts."""


def up(cur):
    cur.execute("ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS activity_level TEXT")
