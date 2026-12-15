"""Stream I (insights and reports, RELEASE_2_0_PLAN N7-N10, N16, N26).

* ``insight_tips`` — the one tip of the evening summary, per user-local day,
  so the next summary can say whether it worked (N26). ``focus`` is the day
  score component the tip aims at (protein, fiber, ...); the check is done
  on numbers, not on the wording.
* ``insight_weekly`` — the goal for the next week given by the weekly
  review (N10), checked in the following review. Only the goal is stored,
  never the review text (it may mention wellbeing, which is health data).
* ``insight_prefs`` — seasonal tips (4.9): switched off or not, and stamps
  so each month's tip and each holiday guide go out once.
* ``report_links`` — read-only report links for a trainer or a doctor
  (N7). Only the SHA-256 of the token is stored: a database leak does not
  give working links. A link works until ``expires_at`` and stops at once
  when ``revoked_at`` is set.
"""
from __future__ import annotations


def up(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS insight_tips (
            user_id     BIGINT NOT NULL,
            day         TEXT NOT NULL,
            focus       TEXT NOT NULL,
            tip         TEXT NOT NULL,
            ratio       REAL,
            score       INTEGER,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, day)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS insight_weekly (
            user_id     BIGINT NOT NULL,
            week_end    TEXT NOT NULL,
            focus       TEXT NOT NULL,
            goal        TEXT NOT NULL,
            ratio       REAL,
            avg_score   INTEGER,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (user_id, week_end)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS insight_prefs (
            user_id              BIGINT PRIMARY KEY,
            seasonal_off         BOOLEAN NOT NULL DEFAULT FALSE,
            seasonal_month       TEXT,
            seasonal_holiday     TEXT,
            seasonal_sent_on     TEXT,
            updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS report_links (
            id          BIGSERIAL PRIMARY KEY,
            user_id     BIGINT NOT NULL,
            token_hash  TEXT NOT NULL UNIQUE,
            kind        TEXT NOT NULL,
            date_from   TEXT NOT NULL,
            date_to     TEXT NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at  TIMESTAMPTZ NOT NULL,
            revoked_at  TIMESTAMPTZ,
            views       INTEGER NOT NULL DEFAULT 0
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_report_links_user "
        "ON report_links (user_id, created_at)"
    )
