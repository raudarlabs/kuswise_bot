"""Stream C: failed admin-panel logins per client IP (api/admin_stats.py,
FIX_PLAN 2.12). Survives across serverless instances, unlike a counter in
memory."""


def up(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_auth_failures (
            ip            TEXT PRIMARY KEY,
            failures      INTEGER NOT NULL DEFAULT 0,
            window_start  TIMESTAMPTZ NOT NULL DEFAULT now(),
            locked_until  TIMESTAMPTZ
        )
        """
    )
