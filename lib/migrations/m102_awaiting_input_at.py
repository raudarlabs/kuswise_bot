"""Stream A (FIX_PLAN 1.21): when the current input state was set, so it can
expire. Written only by ``set_awaiting_input``; deliberately not part of
PROFILE_COLUMNS (read in SQL by ``expire_input_state_if_stale``)."""


def up(cur):
    cur.execute(
        "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS awaiting_input_at TIMESTAMPTZ"
    )
