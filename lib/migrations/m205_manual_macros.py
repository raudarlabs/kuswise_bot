"""User-selected daily macros follow profile export and deletion."""


def up(cur):
    cur.execute("ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS manual_macros jsonb")
