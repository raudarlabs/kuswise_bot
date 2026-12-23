"""One record per tap for the app's writes that cost no AI (water, barcode, a
saved food, «eat it again», a note for a day).

When the connection drops after the server has saved, the app sees an error and
the user taps again. The app sends the same ``operation_id`` then, and this
module answers with the first result. AI actions have ``quota_ledger``.
"""
from __future__ import annotations

import json
import re

ACTIONS = {"water_add", "barcode_log", "label_log", "food_save", "meal_relog", "day_note_add"}
KEEP_HOURS = 1  # then the nightly cron deletes the row


def run(ctx, action: str, body: dict, fn):
    """``fn(ctx, body)`` once per operation. Without an id: as before."""
    from lib.app_api import _say, err
    key = body.get("operation_id")
    if key is None:
        return fn(ctx, body)
    if not isinstance(key, str) or not re.fullmatch("[A-Za-z0-9_-]{1,80}", key):
        return err(400, "bad_request")
    operation = f"{action}:{key}"
    who = (ctx.user_id, operation)
    with ctx.conn.cursor() as cur:
        cur.execute("INSERT INTO app_operations(user_id, operation) VALUES (%s,%s) "
                    "ON CONFLICT DO NOTHING", who)
        first = cur.rowcount == 1
        answer = None
        if not first:
            cur.execute("SELECT answer FROM app_operations WHERE user_id=%s AND operation=%s", who)
            answer = (cur.fetchone() or [None])[0]
    ctx.conn.commit()
    if answer is not None:
        return 200, answer
    if not first:
        # Still running, or cut off half way: the diary shows what was saved.
        return err(409, "duplicate", _say(ctx, "quota.duplicate"))
    try:
        result = fn(ctx, body)
    except Exception:
        ctx.conn.rollback()
        _forget(ctx.conn, who)
        raise
    if result[0] >= 400:
        _forget(ctx.conn, who)      # nothing was saved: the same request may run again
        return result
    with ctx.conn.cursor() as cur:
        cur.execute("UPDATE app_operations SET answer=%s WHERE user_id=%s AND operation=%s",
                    (json.dumps(result[1], ensure_ascii=False, default=str), *who))
    ctx.conn.commit()
    return result


def _forget(conn, who) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM app_operations WHERE user_id=%s AND operation=%s", who)
    conn.commit()


def cleanup(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM app_operations WHERE created_at < now() - make_interval(hours => %s)",
                    (KEEP_HOURS,))
        n = cur.rowcount
    conn.commit()
    return n
