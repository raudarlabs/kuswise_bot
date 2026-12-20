"""Read-only anomaly counts. Candidates require independent review."""
from psycopg.pq import TransactionStatus

KEYS = ("meal_duplicates", "fact_duplicates", "stale_drafts", "daily_totals",
        "dates", "streaks", "affected_users")
NUTRIENTS = ("calories", "protein_g", "fat_g", "carbs_g", "fiber_g", "sugar_g")


def report(conn):
    """Dedicated idle connection. Only aggregate counts leave PostgreSQL."""
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("Use a fresh read-only connection")
    sums = ", ".join(f"sum({n}) AS {n}" for n in NUTRIENTS)
    mismatch = " OR ".join(f"abs(coalesce(m.{n},0)-coalesce(d.total_{n},0)) > 0.01" for n in NUTRIENTS)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '12s'")
            cur.execute("""
                WITH totals AS (
                    SELECT user_id,date, """ + sums + """ FROM meals GROUP BY user_id,date
                ), issues AS (
                    SELECT user_id,'meal_duplicates' AS issue,count(*)-1 AS n
                    FROM meals WHERE created_at IS NOT NULL
                    GROUP BY user_id,date,created_at,meal_type,description,calories,protein_g,
                             fat_g,carbs_g,photo_file_id
                    HAVING count(*)>1
                    UNION ALL
                    SELECT user_id,'fact_duplicates',count(*)-1
                    FROM user_memory_facts WHERE status='confirmed'
                    GROUP BY user_id,kind,lower(trim(text)) HAVING count(*)>1
                    UNION ALL
                    SELECT user_id,'stale_drafts',1 FROM meal_drafts
                    WHERE status IN ('open','saving') AND updated_at < now()-interval '1 hour'
                    UNION ALL
                    SELECT user_id,'daily_totals',1 FROM totals m
                    FULL JOIN daily_logs d USING(user_id,date)
                    WHERE d.user_id IS NULL OR """ + mismatch + """
                    UNION ALL
                    SELECT user_id,'dates',1 FROM meals
                    WHERE date IS NULL OR created_at IS NULL
                       OR date !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
                       OR CASE WHEN pg_input_is_valid(date,'date')
                                AND pg_input_is_valid(created_at,'timestamp with time zone')
                               THEN abs(date::date - (created_at::timestamptz AT TIME ZONE 'UTC')::date) > 1
                               ELSE true END
                    UNION ALL
                    SELECT s.user_id,'streaks',1 FROM user_streaks s
                    LEFT JOIN (SELECT user_id,max(date) AS last_day FROM totals GROUP BY user_id) t
                      ON t.user_id=s.user_id
                    WHERE s.current_streak<0 OR s.current_streak>s.longest_streak
                       OR (s.current_streak>0 AND s.last_log_date IS DISTINCT FROM t.last_day)
                )
                SELECT issue, sum(n) FROM issues GROUP BY issue
                UNION ALL SELECT 'affected_users',count(DISTINCT user_id) FROM issues
            """)
            counts = dict(cur.fetchall())
    return {key: int(counts.get(key, 0)) for key in KEYS}


def summary(counts):
    return "History review · " + ", ".join(f"{k}={counts[k]}" for k in KEYS)
