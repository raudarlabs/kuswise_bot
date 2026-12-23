"""One reservation per user operation across application and diary requests."""
from contextvars import ContextVar
from dataclasses import dataclass
import re
from uuid import uuid4

from lib import flags

GRACE = 2
GRACE_BUCKET = "photo_grace"
# Text and voice about something other than food: free this many times a day,
# then each one uses the normal limit (every one is a paid model call).
TEXT_GRACE = 5
TEXT_GRACE_BUCKET = "text_grace"
TEXT_BUCKETS = ("meal_analysis", "voice_transcribe", "draft_fix")
DAILY_EDITS = 60
PER_MINUTE = 12
APP_ACTIONS = {"meal_add", "meal_fix", "ask", "plan_generate", "suggest_meal", "menu_read"}


@dataclass
class Request:
    operation: str
    channel: str
    uid: int | None = None
    bucket: str = ""
    terminal: bool = False


_current = ContextVar("quota_operation", default=None)


def begin(channel, key=None):
    key = str(key) if key is not None else uuid4().hex
    if not re.fullmatch("[A-Za-z0-9_-]{1,80}", key):
        raise ValueError("Invalid operation ID")
    return _current.set(Request(channel + ":" + key, channel))


def tracks(uid, action):
    req = _current.get()
    if req is None or not flags.is_enabled("quota_ledger", uid):
        return False
    if req.channel == "tg":
        if action in ("ask", "plan_generate", "suggest", "menu_ocr", "routine_interview"):
            return True
        return (flags.is_enabled("diary_v2", uid)
                and action in {"meal_analysis", "meal_photo", "voice_transcribe", "draft_fix"})
    # One operation holds one reservation, the meal's. The package check beside it is counted apart.
    return req.channel in APP_ACTIONS and action != "image_route"


def _increment(cur, uid, bucket, day, limit):
    cur.execute("""INSERT INTO usage_quota(user_id,action,day,count) VALUES(%s,%s,%s,1)
                   ON CONFLICT(user_id,action,day) DO UPDATE SET count=usage_quota.count+1
                   WHERE usage_quota.count < %s RETURNING count""", (uid, bucket, day, limit))
    row = cur.fetchone()
    return row[0] if row else None


def reserve(conn, uid, bucket, limit):
    """One transaction locks one user. No lock is held during inference."""
    from lib.database import _today_str
    req = _current.get()
    if req.uid is not None:
        if req.uid != uid or req.bucket != "voice_transcribe":
            return "duplicate", None
        if bucket in ("meal_analysis", "draft_fix"):
            return "ok", None
        if bucket in ("ask", "suggest", "plan_generate", "routine_interview"):
            return _move(conn, req, bucket, limit)
        return "duplicate", None
    day = _today_str()
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (uid,))
        cur.execute("SELECT state FROM quota_operations WHERE user_id=%s AND operation=%s",
                    (uid, req.operation))
        row = cur.fetchone()
        if row and row[0] != "returned":
            conn.rollback()
            return "duplicate", None
        if row:
            # That attempt failed, saved nothing and gave its unit back, so the
            # same request may run again. Its row stays for the per-minute limit.
            cur.execute("UPDATE quota_operations SET operation=%s WHERE user_id=%s AND operation=%s",
                        (f"{req.operation}#{uuid4().hex}", uid, req.operation))
        cur.execute("SELECT count(*) FROM quota_operations WHERE user_id=%s "
                    "AND created_at>now()-interval '1 minute'", (uid,))
        if cur.fetchone()[0] >= PER_MINUTE:
            conn.rollback()
            return "rate", None
        used = _increment(cur, uid, bucket, day, limit)
        if used is None:
            conn.rollback()
            return "over", limit
        cur.execute("INSERT INTO quota_operations(user_id,operation,day,bucket) VALUES(%s,%s,%s,%s)",
                    (uid, req.operation, day, bucket))
    conn.commit()
    req.uid, req.bucket = uid, bucket
    return "ok", used


def _move(conn, req, bucket, limit):
    """A spoken question counts as a question, not as a voice entry. Without a
    question left the voice unit stays spent: the recording was transcribed."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (req.uid,))
        cur.execute("SELECT day FROM quota_operations WHERE user_id=%s AND operation=%s "
                    "AND state='reserved' FOR UPDATE", (req.uid, req.operation))
        row = cur.fetchone()
        if not row:
            conn.rollback()
            return "duplicate", None
        used = _increment(cur, req.uid, bucket, row[0], limit)
        if used is None:
            conn.rollback()
            return "over", limit
        cur.execute("UPDATE usage_quota SET count=count-1 WHERE user_id=%s AND action=%s "
                    "AND day=%s AND count>0", (req.uid, req.bucket, row[0]))
        cur.execute("UPDATE quota_operations SET bucket=%s WHERE user_id=%s AND operation=%s",
                    (bucket, req.uid, req.operation))
    conn.commit()
    req.bucket = bucket
    return "ok", used


def _resolve(cur, uid, operation, outcome):
    cur.execute("SELECT day,bucket FROM quota_operations WHERE user_id=%s AND operation=%s "
                "AND state='reserved' FOR UPDATE", (uid, operation))
    row = cur.fetchone()
    if not row:
        return None
    day, bucket = row
    remaining = None
    state = "spent" if outcome == "success" else "returned"
    if bucket == "meal_photo" and outcome in ("blur", "not_food"):
        count = _increment(cur, uid, GRACE_BUCKET, day, GRACE)
        remaining = max(0, GRACE - (count or GRACE))
        state = "grace" if count else "spent"
    elif bucket in TEXT_BUCKETS and outcome in ("not_food", "not_understood"):
        state = "grace" if _increment(cur, uid, TEXT_GRACE_BUCKET, day, TEXT_GRACE) else "spent"
    if state != "spent":
        cur.execute("UPDATE usage_quota SET count=count-1 WHERE user_id=%s AND action=%s "
                    "AND day=%s AND count>0", (uid, bucket, day))
        if cur.rowcount != 1:
            raise RuntimeError("Reservation counter missing")
    cur.execute("UPDATE quota_operations SET state=%s WHERE user_id=%s AND operation=%s",
                (state, uid, operation))
    return remaining


def settle(conn, outcome, *, commit=True):
    req = _current.get()
    if not req or not req.uid or req.terminal:
        return None
    with conn.cursor() as cur:
        left = _resolve(cur, req.uid, req.operation, outcome)
    if commit:
        conn.commit()
        req.terminal = True
    return left


def finish(conn, token, ok=False):
    try:
        if conn is not None:
            settle(conn, "success" if ok else "error")
    finally:
        _current.reset(token)


def grace_left(conn, uid):
    from lib.database import _today_str
    with conn.cursor() as cur:
        cur.execute("SELECT count FROM usage_quota WHERE user_id=%s AND action=%s AND day=%s",
                    (uid, GRACE_BUCKET, _today_str()))
        row = cur.fetchone()
    return max(0, GRACE - (row[0] if row else 0))


def recover(conn):
    """Saved meals finalize in their own transaction. Recover abandoned work."""
    with conn.cursor() as cur:
        cur.execute("SELECT user_id, operation FROM quota_operations WHERE state='reserved' "
                    "AND created_at < now()-interval '15 minutes' ORDER BY created_at LIMIT 500 "
                    "FOR UPDATE SKIP LOCKED")
        rows = cur.fetchall()
        for uid, operation in rows:
            _resolve(cur, uid, operation, "error")
        cur.execute("DELETE FROM quota_operations WHERE state!='reserved' "
                    "AND created_at < now()-interval '7 days'")
    conn.commit()
    return len(rows)
