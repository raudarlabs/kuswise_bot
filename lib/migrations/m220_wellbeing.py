"""Stream F: wellbeing marks, delayed-question log, per-user wellbeing/tone prefs.

``wellbeing_logs`` is special-category (health) data: written only with
health consent (``lib.privacy.has_health_consent``), registered in
``lib.privacy.HEALTH_TABLES`` so withdrawing consent deletes it.
``wellbeing_asks`` (which meals a question covered, when it was sent and
answered) and ``wellbeing_prefs`` (delay, "do not ask", tone) are plain
user data (``USER_TABLES``).
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wellbeing_logs (
            id          BIGSERIAL PRIMARY KEY,
            user_id     BIGINT NOT NULL,
            symptom     TEXT NOT NULL,
            severity    SMALLINT,
            note        TEXT,
            meal_ids    BIGINT[] NOT NULL DEFAULT '{}',
            ask_id      BIGINT,
            source      TEXT NOT NULL DEFAULT 'button',
            red_flag    BOOLEAN NOT NULL DEFAULT FALSE,
            felt_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_wellbeing_logs_user_felt "
        "ON wellbeing_logs (user_id, felt_at)"
    )
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wellbeing_asks (
            id           BIGSERIAL PRIMARY KEY,
            user_id      BIGINT NOT NULL,
            meal_ids     BIGINT[] NOT NULL DEFAULT '{}',
            asked_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            message_id   BIGINT,
            answered_at  TIMESTAMPTZ
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_wellbeing_asks_user_asked "
        "ON wellbeing_asks (user_id, asked_at)"
    )
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wellbeing_prefs (
            user_id          BIGINT PRIMARY KEY,
            ask_delay_min    INTEGER,
            ask_off          BOOLEAN NOT NULL DEFAULT FALSE,
            tone             TEXT,
            note_ask_id      BIGINT,
            updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
