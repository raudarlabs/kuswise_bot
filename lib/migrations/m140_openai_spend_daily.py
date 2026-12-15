"""Stream C: global daily OpenAI spend counter (lib/spend.py, FIX_PLAN 2.2)."""


def up(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS openai_spend_daily (
            day            TEXT PRIMARY KEY,           -- UTC day, YYYY-MM-DD
            calls          INTEGER NOT NULL DEFAULT 0,
            est_usd        DOUBLE PRECISION NOT NULL DEFAULT 0,
            blocked_calls  INTEGER NOT NULL DEFAULT 0,
            updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
