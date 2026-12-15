"""Stream E (diary_v2, RELEASE_2_0_PLAN 3.1-3.3, 3.13, 3.14):

* ``diary_prefs`` — per-user diary settings in their own table (not
  ``user_profiles`` columns, WORKSTREAMS.md rule 3): why the user is here
  (purpose, N1), the meal waiting for a "fix by words" (N2), whether the
  hidden-calories question is off (N20), the last day a "one thing to
  add" tip was shown (N23).
* ``meals.eaten_at`` — when the food was eaten (N21), ISO UTC; NULL =
  same as ``created_at``.
* ``meals.card_message_id`` — the chat message with the meal card, so a
  reply to the card can correct that meal (N2).
"""


def up(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS diary_prefs (
            user_id BIGINT PRIMARY KEY,
            purpose TEXT,
            stage TEXT,
            fix_meal_id BIGINT,
            fix_set_at TEXT,
            hidden_cal_off BOOLEAN DEFAULT FALSE,
            last_tip_date TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    """)
    cur.execute("ALTER TABLE meals ADD COLUMN IF NOT EXISTS eaten_at TEXT")
    cur.execute("ALTER TABLE meals ADD COLUMN IF NOT EXISTS card_message_id BIGINT")
