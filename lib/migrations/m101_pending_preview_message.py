"""Stream A (FIX_PLAN 1.10): the chat message that shows the current meal
preview. ✅ Accept on an older preview message is refused instead of
saving the newer analysis. NULL = unknown (no check)."""


def up(cur):
    cur.execute(
        "ALTER TABLE pending_analyses ADD COLUMN IF NOT EXISTS preview_message_id BIGINT"
    )
