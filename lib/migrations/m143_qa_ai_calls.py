"""A single rollout budget, shared across preview workers and deployments."""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS qa_ai_calls (
            id BIGSERIAL PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('chat','transcribe')),
            held INTEGER NOT NULL CHECK (held > 0),
            settled INTEGER CHECK (settled BETWEEN 0 AND held),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
