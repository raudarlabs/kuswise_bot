"""QA on a disposable local DB only. Never store the marker key in PostgreSQL."""
from datetime import datetime, timezone
import hmac
import os


def trial_marker_until(first_activation: datetime) -> datetime:
    """Twelve UTC calendar months from activation, independent of deletion."""
    if first_activation.utcoffset() is None:
        raise ValueError("timezone required")
    start = first_activation.astimezone(timezone.utc)
    day = 28 if (start.month, start.day) == (2, 29) else start.day
    return start.replace(year=start.year + 1, day=day)


def _local(conn):
    info = getattr(conn, "info", None)
    name = getattr(info, "dbname", None)
    return (os.getenv("VERCEL_ENV") != "production" and isinstance(name, str)
            and name.startswith(("qa_", "e2e_")) and info.host.startswith("/"))


def _token(conn, uid):
    if not _local(conn):
        return None
    raw = os.getenv("KUSWISE_QA_TRIAL_KEY")
    # Do not silently reissue trials on a lost or changed key.
    if not raw and not conn.execute("SELECT 1 FROM trial_marker_config").fetchone():
        return None
    try:
        key = bytes.fromhex(raw or "")
    except ValueError:
        key = b""
    if len(key) != 32:
        raise RuntimeError("missing or invalid QA trial key")
    check = hmac.digest(key, b"kuswise:trial:check:v1", "sha256")
    conn.execute("INSERT INTO trial_marker_config VALUES(TRUE,%s) ON CONFLICT DO NOTHING", (check,))
    previous = conn.execute("SELECT key_check FROM trial_marker_config").fetchone()
    if not previous or not hmac.compare_digest(previous[0], check):
        raise RuntimeError("QA trial key mismatch")
    conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (int(uid),))
    return hmac.digest(key, f"kuswise:trial:v1:{int(uid)}".encode(), "sha256")


def blocked(conn, uid, now):
    token = _token(conn, uid)
    return token is not None and bool(conn.execute(
        "SELECT 1 FROM trial_markers WHERE pseudonym=%s AND expires_at>%s", (token, now)
    ).fetchone())


def forget_trial(conn, uid, now):
    """Called in the account erasure transaction. Never touch paid grants."""
    token = _token(conn, uid)
    if token is None:
        return
    row = conn.execute("DELETE FROM billing_grants WHERE user_id=%s AND source='trial' "
                       "RETURNING starts_at", (uid,)).fetchone()
    if row:
        expiry = trial_marker_until(row[0])
        if expiry > now:
            conn.execute("INSERT INTO trial_markers VALUES (%s,%s) ON CONFLICT (pseudonym) "
                         "DO UPDATE SET expires_at=LEAST(trial_markers.expires_at,EXCLUDED.expires_at)",
                         (token, expiry))


def cleanup(conn, now, dry_run):
    if not _local(conn):
        return 0
    if dry_run:
        return conn.execute("SELECT count(*) FROM trial_markers WHERE expires_at<=%s",
                            (now,)).fetchone()[0]
    return conn.execute("DELETE FROM trial_markers WHERE expires_at<=%s", (now,)).rowcount
