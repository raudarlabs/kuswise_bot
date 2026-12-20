"""Explicit one-off iPhone alert request from a private Telegram chat."""


def set_alert(conn, user_id, enabled):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE users SET iphone_waitlist_at = "
            "CASE WHEN %s THEN COALESCE(iphone_waitlist_at, now()) ELSE NULL END WHERE user_id = %s",
            (enabled, user_id),
        )
    conn.commit()
