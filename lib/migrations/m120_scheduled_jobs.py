"""Stream B: table of delayed jobs for lib/scheduler.py."""


def up(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduled_jobs (
            id            BIGSERIAL PRIMARY KEY,
            kind          TEXT NOT NULL,
            user_id       BIGINT,
            due_at        TIMESTAMPTZ NOT NULL,
            expires_at    TIMESTAMPTZ,
            payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
            dedupe_key    TEXT,
            status        TEXT NOT NULL DEFAULT 'pending',
            attempts      INTEGER NOT NULL DEFAULT 0,
            max_attempts  INTEGER NOT NULL DEFAULT 3,
            last_error    TEXT,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at    TIMESTAMPTZ,
            finished_at   TIMESTAMPTZ
        )
        """
    )
    # Claim query: pending jobs in due order.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_pending_due "
        "ON scheduled_jobs (due_at) WHERE status = 'pending'"
    )
    # Per-user lookups (F: "max 3 questions a day", G: delete/export).
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_user "
        "ON scheduled_jobs (user_id, kind, status)"
    )
    # At most one *pending* job per (kind, dedupe_key): schedule() with the
    # same key moves the existing job instead of adding a second one.
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_scheduled_jobs_pending_dedupe "
        "ON scheduled_jobs (kind, dedupe_key) "
        "WHERE status = 'pending' AND dedupe_key IS NOT NULL"
    )
    # Health monitor and pruning look at finished jobs by time.
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_finished "
        "ON scheduled_jobs (finished_at) WHERE finished_at IS NOT NULL"
    )
