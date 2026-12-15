"""Global daily cap on estimated OpenAI spend, summed over all users
(stream C, FIX_PLAN 2.2).

Per-user quotas (``lib/quotas.py``) bound one user; this bounds the whole
bot: many accounts, a bug in a loop, a cron gone wild.

How it works:

* ``before_call`` is registered on the ``openai.before_call`` hook
  (``lib/hooks.py``), which ``lib/openai_client.py`` runs before every chat
  and transcription request. It adds the estimated cost of the call to
  today's row in ``openai_spend_daily`` (UTC day, as OpenAI bills) and
  raises ``SpendCapReached`` once the total has reached the cap. The first
  refused call of the day posts an alert to ``ADMIN_NOTIFY_CHAT_ID`` and
  logs ``openai_spend_cap_reached`` (Sentry); ``blocked_calls`` counts the
  rest for the health monitor.
* ``cap_reached`` is the cheap read used by ``lib.quotas.consume`` so a
  user asking for a quota'd action gets a clear "paused for today" message
  before anything is downloaded or sent to OpenAI.

The estimate per call comes from ``COST_RATES`` in ``lib/config.py``
(calibrated for gpt-4o, so it overstates gpt-6-luna costs: the cap errs on
the safe side). It is an estimate, not the invoice.

Environment:

``OPENAI_DAILY_SPEND_CAP_USD``
    Cap on the estimated spend per UTC day. Default 25. ``0`` or ``off``
    disables the cap.

Failure policy: if the counter can't be read or written the call is
allowed (the per-user quotas still apply) and further checks are skipped
for a minute, so a database outage doesn't add a connection timeout to
every OpenAI request.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from lib import hooks
from lib.config import COST_RATES
from lib.log import error

DEFAULT_CAP_USD = 25.0
_BACKOFF_S = 60.0

# Estimated USD per request, by the ``kind`` openai_client passes.
RATE_BY_KIND: dict[str, float] = {
    "chat": float(COST_RATES["meal_analysis"]),
    "transcribe": float(COST_RATES["voice_transcribe"]),
}


class SpendCapReached(RuntimeError):
    """Raised by the hook to block an OpenAI call for the rest of the day."""


def cap_usd() -> float:
    """Configured cap in USD; 0.0 means the cap is off."""
    raw = (os.environ.get("OPENAI_DAILY_SPEND_CAP_USD") or "").strip().lower()
    if not raw:
        return DEFAULT_CAP_USD
    if raw in ("off", "none", "disabled"):
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CAP_USD
    return value if value > 0 else 0.0


def today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ---------- own DB connection ----------
# The hook has no access to the request's connection, and touching that
# connection's transaction from inside an OpenAI wrapper would be fragile.
# One small autocommit connection per warm instance instead.

_conn = None
_skip_until = 0.0


def _get_conn():
    global _conn
    if _conn is not None and not getattr(_conn, "closed", False):
        return _conn
    import psycopg
    from lib.config import DATABASE_URL
    _conn = psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=3)
    return _conn


def _drop_conn() -> None:
    global _conn
    try:
        if _conn is not None:
            _conn.close()
    except Exception:
        pass
    _conn = None


def _run(sql: str, params: tuple):
    """Execute and return ``fetchone()``; None when the DB is unavailable
    (then checks are skipped for ``_BACKOFF_S``)."""
    global _skip_until
    if time.monotonic() < _skip_until:
        raise _Unavailable()
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()
    except Exception as exc:
        _drop_conn()
        _skip_until = time.monotonic() + _BACKOFF_S
        error("openai_spend_counter_failed", exc=exc)
        raise _Unavailable() from exc


class _Unavailable(Exception):
    pass


_RECORD_SQL = """
INSERT INTO openai_spend_daily (day, calls, est_usd, updated_at)
VALUES (%s, 1, %s, now())
ON CONFLICT (day) DO UPDATE
    SET calls = openai_spend_daily.calls + 1,
        est_usd = openai_spend_daily.est_usd + EXCLUDED.est_usd,
        updated_at = now()
    WHERE openai_spend_daily.est_usd < %s
RETURNING est_usd
"""

_BLOCKED_SQL = """
UPDATE openai_spend_daily
   SET blocked_calls = blocked_calls + 1, updated_at = now()
 WHERE day = %s
RETURNING blocked_calls
"""


def cap_reached(conn=None) -> bool:
    """True when today's estimated spend has reached the cap.

    ``conn`` is accepted for call-site symmetry and ignored (see above)."""
    cap = cap_usd()
    if cap <= 0:
        return False
    try:
        row = _run("SELECT est_usd FROM openai_spend_daily WHERE day = %s", (today_utc(),))
    except _Unavailable:
        return False
    return bool(row) and float(row[0] or 0) >= cap


def before_call(model: str = "", kind: str = "chat", **_: object) -> None:
    """``openai.before_call`` provider: count the call or block it."""
    cap = cap_usd()
    if cap <= 0:
        return
    day = today_utc()
    rate = RATE_BY_KIND.get(kind, RATE_BY_KIND["chat"])
    try:
        row = _run(_RECORD_SQL, (day, rate, cap))
        if row is not None:
            return
        blocked = _run(_BLOCKED_SQL, (day,))
    except _Unavailable:
        return
    if blocked and int(blocked[0] or 0) == 1:
        _alert(day, cap, model, kind)
    raise SpendCapReached(f"daily OpenAI spend cap reached ({cap:.2f} USD est.)")


def _alert(day: str, cap: float, model: str, kind: str) -> None:
    error(
        "openai_spend_cap_reached",
        exc=SpendCapReached(f"cap {cap:.2f} USD est. reached for {day}"),
        day=day, cap_usd=cap, model=model, kind=kind,
    )
    try:
        from lib.config import ADMIN_NOTIFY_CHAT_ID
        if not ADMIN_NOTIFY_CHAT_ID:
            return
        from lib.i18n import t
        from lib.telegram_helpers import send_message
        send_message(ADMIN_NOTIFY_CHAT_ID, t("security_c.spend_cap_admin_alert", locale="uk", day=day, cap=f"{cap:.2f}"))
    except Exception as exc:
        error("openai_spend_alert_failed", exc=exc)


def day_summary(conn, day: str) -> dict | None:
    """``{calls, est_usd, blocked_calls}`` for ``day`` (YYYY-MM-DD, UTC), or
    None. For the health monitor (stream B) and the admin panel."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT calls, est_usd, blocked_calls FROM openai_spend_daily WHERE day = %s",
            (day,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {"calls": int(row[0] or 0), "est_usd": round(float(row[1] or 0), 2), "blocked_calls": int(row[2] or 0)}


def health_check(conn) -> dict:
    """For the daily health monitor (stream B owns ``api/cron_health_monitor.py``):
    yesterday's and today's counters plus alert lines.

    Alerts when calls were blocked yesterday or today, or when yesterday's
    estimate went over 80 % of the cap."""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    cap = cap_usd()
    out = {"cap_usd": cap, "today": day_summary(conn, today),
           "yesterday": day_summary(conn, yesterday), "alerts": []}
    for label, row in (("yesterday", out["yesterday"]), ("today", out["today"])):
        if not row:
            continue
        if row["blocked_calls"]:
            out["alerts"].append(
                f"OpenAI spend cap hit {label}: {row['blocked_calls']} calls blocked "
                f"(est. {row['est_usd']} of {cap:.2f} USD)"
            )
        elif label == "yesterday" and cap > 0 and row["est_usd"] >= 0.8 * cap:
            out["alerts"].append(
                f"OpenAI spend yesterday at {row['est_usd']} USD est., over 80% of the {cap:.2f} cap"
            )
    return out


def _reset_for_tests() -> None:
    global _skip_until
    _drop_conn()
    _skip_until = 0.0


hooks.register("openai.before_call", before_call)
