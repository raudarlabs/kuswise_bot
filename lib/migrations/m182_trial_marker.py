"""Only a keyed pseudonym and an absolute deadline survive trial deletion."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trial_markers (
            pseudonym BYTEA PRIMARY KEY,
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS trial_marker_expiry ON trial_markers(expires_at)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS trial_marker_config (
            singleton BOOLEAN PRIMARY KEY CHECK (singleton),
            key_check BYTEA NOT NULL
        )
    """)
