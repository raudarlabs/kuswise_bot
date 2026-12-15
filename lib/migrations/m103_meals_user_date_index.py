"""Stream A (FIX_PLAN 1.26): `meals` had no index; every /today, dashboard
and summary query filtered it by user and date with a sequential scan.

Not done here (migrations may not DROP): `idx_daily_logs_user_date`
duplicates the UNIQUE(user_id, date) index of daily_logs."""


def up(cur):
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_meals_user_date ON meals(user_id, date)"
    )
