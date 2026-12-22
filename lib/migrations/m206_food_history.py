"""Keep logged nutrition and favourites when hiding a history shortcut."""


def up(cur):
    cur.execute("ALTER TABLE meals ADD COLUMN IF NOT EXISTS history_hidden boolean NOT NULL DEFAULT false")
