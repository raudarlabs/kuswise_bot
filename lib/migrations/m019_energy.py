"""User-owned settings. No history rewrites or eager recalculation."""


def up(cur):
    cur.execute("""
        ALTER TABLE user_profiles
            ADD COLUMN IF NOT EXISTS energy_activity TEXT,
            ADD COLUMN IF NOT EXISTS energy_offset INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS energy_reviewed DATE,
            ADD COLUMN IF NOT EXISTS energy_manual BOOLEAN
    """)
