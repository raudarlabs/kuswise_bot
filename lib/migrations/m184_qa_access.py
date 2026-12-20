"""Temporary staging admission. Deleted with the profile."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS qa_access (
            user_id BIGINT PRIMARY KEY,
            invite BYTEA UNIQUE NOT NULL,
            valid_until TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '30 days'),
            tier TEXT NOT NULL DEFAULT 'auto' CHECK (tier IN ('auto','trial','premium','free')),
            changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
