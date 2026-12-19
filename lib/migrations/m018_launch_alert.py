"""One opt-in for the iPhone launch. Keep first-touch attribution intact."""


def up(cur):
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS iphone_waitlist_at TIMESTAMPTZ")
