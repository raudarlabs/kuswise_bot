"""Who gets a scheduled message right now — cohort queries for the crons.

Stream B (time and crons) owns this module. It replaces the hour-equality
cohort helpers in ``lib/database.py`` for the crons; those helpers stay for
now because other code and tests still import them (main session may
delete them after the merge).

Three rules apply to every query here:

1. **The user's own day.** "Today", "this morning" and "this week" are
   computed in the user's timezone (``user_profiles.tz``), never Kyiv's
   (FIX_PLAN 1.12).
2. **A bad timezone string cannot break the cron (1.13).** ``tz`` is
   validated in Python when the user types it, but Postgres evaluates
   ``AT TIME ZONE``; a value Postgres does not know raises and fails the
   whole query for *every* user. Each query therefore resolves an
   effective zone first: ``tz`` if it is in ``pg_timezone_names``,
   otherwise ``Europe/Kyiv``. ``count_unknown_timezones`` lets the health
   monitor report such rows.
3. **Catch-up window instead of one exact hour (1.14).** Vercel cron drops
   30–40 % of hourly fires (CLAUDE.md scar 5.7). A cohort matches during a
   window of local hours, and the per-day stamps (``summary_sent``,
   ``last_nudge_sent_at``, ``last_morning_sent_at``,
   ``weekly_checkin_sent_at``) keep it to one message per local day/week.
   A missed fire only delays the message to the next fire in the window.

All SQL is static text with bound parameters; nothing user-supplied is
interpolated.
"""
from __future__ import annotations

from datetime import date as _date
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

# Effective-zone fallback; matches the schema default of user_profiles.tz.
FALLBACK_TZ = "Europe/Kyiv"

# Local-hour windows, [from, to) in the user's own clock.
SUMMARY_WINDOW: tuple[int, int] = (22, 24)   # 22:00–23:59
MORNING_WINDOW: tuple[int, int] = (8, 11)    # 08:00–10:59
# Weekly weight check-in: Monday 09:00 local, catch-up until Wednesday 20:59.
WEEKLY_DAYS: tuple[int, int] = (1, 3)        # ISO weekday, inclusive
WEEKLY_HOURS: tuple[int, int] = (9, 21)

# 1.19: users who never finished onboarding get the "finish setup" morning
# message only during their first N days, like the never-logger funnel.
UNFINISHED_ONBOARDING_DAYS = 9

# Default row cap per query; the crons also stop on a time budget and the
# next fire inside the window picks up whoever is left.
DEFAULT_LIMIT = 500

# Users joined with their effective zone and local "now". `blocked_at`
# users are excluded from every cohort here.
_USERS_LOCAL = """
    SELECT up.*,
           z.etz,
           (NOW() AT TIME ZONE z.etz) AS lnow,
           u.first_name AS u_first_name,
           u.created_at AS u_created_at
    FROM user_profiles up
    LEFT JOIN users u ON u.user_id = up.user_id
    CROSS JOIN LATERAL (
        SELECT CASE WHEN up.tz IN (SELECT name FROM pg_timezone_names)
                    THEN up.tz ELSE %(fallback_tz)s END AS etz
    ) z
    WHERE up.blocked_at IS NULL
      AND (up.user_id >= -4503599627370496
           OR EXISTS (SELECT 1 FROM push_devices pd WHERE pd.user_id = up.user_id))
"""
# The second condition: an app-only account (lib/identity.py, ids below
# -2**52) has no Telegram chat; it is in a cohort only with an iPhone push
# device, so no AI summary is made for a message nobody can get.

# Days since the user was last active: latest meal date, or signup if none.
_INACTIVE_DAYS = """
    (ul.lnow::date - COALESCE(
        (SELECT MAX(m.date)::date FROM meals m WHERE m.user_id = ul.user_id),
        (ul.u_created_at::timestamptz AT TIME ZONE ul.etz)::date,
        ul.lnow::date
    ))
"""


def _days_since(col: str) -> str:
    """SQL: whole local days between stamp ``col`` and local today, or NULL."""
    return (f"(ul.lnow::date - (ul.{col}::timestamptz AT TIME ZONE ul.etz)::date)")


def _sent_before_today(col: str) -> str:
    return (f"(ul.{col} IS NULL OR "
            f"(ul.{col}::timestamptz AT TIME ZONE ul.etz)::date < ul.lnow::date)")


def _in_hours(window: tuple[int, int]) -> str:
    del window  # bound as parameters; kept for readability at call sites
    return ("EXTRACT(HOUR FROM ul.lnow) >= %(h_from)s::int "
            "AND EXTRACT(HOUR FROM ul.lnow) < %(h_to)s::int")


def _params(window: Optional[tuple[int, int]] = None, limit: int = DEFAULT_LIMIT,
            **extra: Any) -> dict:
    p: dict[str, Any] = {"fallback_tz": FALLBACK_TZ, "limit": int(limit)}
    if window is not None:
        p["h_from"], p["h_to"] = int(window[0]), int(window[1])
    p.update(extra)
    return p


def _fetch(conn, sql: str, params: dict) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# ---------- evening: AI summary + zero-log nudge ----------

def summary_cohort(conn, window: tuple[int, int] = SUMMARY_WINDOW,
                   limit: int = DEFAULT_LIMIT) -> list[tuple[int, str]]:
    """``(user_id, local_date)`` for onboarded users inside the evening
    window who logged at least one meal on their local today and have not
    had today's summary yet."""
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT dl.user_id, dl.date
        FROM daily_logs dl
        JOIN ul ON ul.user_id = dl.user_id
        WHERE ul.onboarding_step = 'done'
          AND {_in_hours(window)}
          AND dl.date = TO_CHAR(ul.lnow, 'YYYY-MM-DD')
          AND dl.summary_sent = 0
          AND EXISTS (SELECT 1 FROM meals m
                      WHERE m.user_id = dl.user_id AND m.date = dl.date)
        ORDER BY dl.user_id
        LIMIT %(limit)s::int
    """
    return [(r[0], r[1]) for r in _fetch(conn, sql, _params(window, limit))]


def nudge_cohort(conn, window: tuple[int, int] = SUMMARY_WINDOW,
                 limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Onboarded, not muted users inside the evening window with zero meals
    on their local today and no nudge yet today.

    Each row: ``user_id, lang, inactive_days, days_since_sent`` — the last
    two feed :func:`cadence_allows` (FIX_PLAN 5.4)."""
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT ul.user_id, COALESCE(ul.lang, 'en'),
               {_INACTIVE_DAYS} AS inactive_days,
               {_days_since('last_nudge_sent_at')} AS days_since_sent
        FROM ul
        WHERE ul.onboarding_step = 'done'
          AND ul.daily_calorie_target IS NOT NULL
          AND COALESCE(ul.nudge_optout, 0) = 0
          AND {_in_hours(window)}
          AND NOT EXISTS (SELECT 1 FROM meals m
                          WHERE m.user_id = ul.user_id
                            AND m.date = TO_CHAR(ul.lnow, 'YYYY-MM-DD'))
          AND {_sent_before_today('last_nudge_sent_at')}
        ORDER BY ul.user_id
        LIMIT %(limit)s::int
    """
    return [
        {"user_id": r[0], "lang": r[1], "inactive_days": r[2], "days_since_sent": r[3]}
        for r in _fetch(conn, sql, _params(window, limit))
    ]


def premark_finished_days(conn) -> int:
    """Mark summaries of *finished* local days as sent (midnight cleanup).

    Replaces ``mark_all_previous_summaries_sent``, which compared against
    Kyiv's date at 00:00 UTC and so closed the current day of every user
    at UTC−2 and further west before their 22:00 — they never got a
    summary (FIX_PLAN 1.12)."""
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        UPDATE daily_logs dl
        SET summary_sent = 1
        FROM ul
        WHERE dl.user_id = ul.user_id
          AND dl.summary_sent = 0
          AND dl.date < TO_CHAR(ul.lnow, 'YYYY-MM-DD')
    """
    with conn.cursor() as cur:
        cur.execute(sql, _params())
        n = cur.rowcount or 0
    conn.commit()
    return n


# ---------- morning: greeting + F-17 activation funnel ----------

def morning_cohort(conn, window: tuple[int, int] = MORNING_WINDOW,
                   limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Not muted users inside the morning window with no morning message
    yet today. Users who never finished onboarding are included only for
    their first :data:`UNFINISHED_ONBOARDING_DAYS` days (FIX_PLAN 1.19).

    Each row: ``user_id, lang, onboarding_step, inactive_days,
    days_since_sent``."""
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT ul.user_id, COALESCE(ul.lang, 'en'), ul.onboarding_step,
               {_INACTIVE_DAYS} AS inactive_days,
               {_days_since('last_morning_sent_at')} AS days_since_sent
        FROM ul
        WHERE COALESCE(ul.nudge_optout, 0) = 0
          AND {_in_hours(window)}
          AND {_sent_before_today('last_morning_sent_at')}
          AND (
              ul.onboarding_step = 'done'
              OR (ul.u_created_at IS NOT NULL
                  AND ul.u_created_at::timestamptz
                      > NOW() - make_interval(days => %(unfinished_days)s::int))
          )
        ORDER BY ul.user_id
        LIMIT %(limit)s::int
    """
    rows = _fetch(conn, sql, _params(window, limit,
                                     unfinished_days=UNFINISHED_ONBOARDING_DAYS))
    return [
        {"user_id": r[0], "lang": r[1], "onboarding_step": r[2],
         "inactive_days": r[3], "days_since_sent": r[4]}
        for r in rows
    ]


# stage -> (required current activation_step, min age since signup)
ACTIVATION_STAGES: dict[str, tuple[str, str]] = {
    "demo":        ("",            "24 hours"),
    "d4_followup": ("demo",        "3 days"),
    "d7_final":    ("d4_followup", "6 days"),
}


def activation_cohort(conn, stage: str, window: tuple[int, int] = MORNING_WINDOW,
                      limit: int = DEFAULT_LIMIT) -> list[dict]:
    """F-17 never-logger funnel cohort that may move *into* ``stage``.

    Same gates as the legacy ``get_users_for_*`` helpers (profile done, not
    muted, zero lifetime meals, no morning message yet today, signed up long
    enough ago), with the morning catch-up window instead of hour 8 only.
    Rows: ``user_id, lang, first_name, cal``."""
    prev_step, min_age = ACTIVATION_STAGES[stage]
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT ul.user_id, COALESCE(ul.lang, 'en'),
               COALESCE(ul.u_first_name, ''),
               COALESCE(ul.daily_calorie_target, 2000)
        FROM ul
        WHERE ul.onboarding_step = 'done'
          AND COALESCE(ul.nudge_optout, 0) = 0
          AND {_in_hours(window)}
          AND {_sent_before_today('last_morning_sent_at')}
          AND NOT EXISTS (SELECT 1 FROM meals m WHERE m.user_id = ul.user_id)
          AND COALESCE(ul.activation_step, '') = %(prev_step)s
          AND ul.u_created_at IS NOT NULL
          AND NOW() - ul.u_created_at::timestamptz >= %(min_age)s::interval
        ORDER BY ul.user_id
        LIMIT %(limit)s::int
    """
    rows = _fetch(conn, sql, _params(window, limit, prev_step=prev_step,
                                     min_age=min_age))
    return [
        {"user_id": r[0], "lang": r[1], "first_name": r[2], "cal": int(r[3])}
        for r in rows
    ]


# ---------- weekly weight check-in ----------

def weekly_checkin_cohort(conn, days: tuple[int, int] = WEEKLY_DAYS,
                          hours: tuple[int, int] = WEEKLY_HOURS,
                          limit: int = DEFAULT_LIMIT) -> list[dict]:
    """Onboarded, not muted users whose local time is inside the weekly
    window (Mon 09:00 – Wed 20:59 by default) and who have not had a
    check-in during their current local week (FIX_PLAN 1.16).

    Rows: ``user_id, lang, awaiting_input_type, local_date`` (``date``)."""
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT ul.user_id, COALESCE(ul.lang, 'en'), ul.awaiting_input_type,
               ul.lnow::date
        FROM ul
        WHERE ul.onboarding_step = 'done'
          AND COALESCE(ul.nudge_optout, 0) = 0
          AND EXTRACT(ISODOW FROM ul.lnow) BETWEEN %(d_from)s::int AND %(d_to)s::int
          AND {_in_hours(hours)}
          AND (ul.weekly_checkin_sent_at IS NULL
               OR (ul.weekly_checkin_sent_at::timestamptz AT TIME ZONE ul.etz)
                  < date_trunc('week', ul.lnow))
        ORDER BY ul.user_id
        LIMIT %(limit)s::int
    """
    rows = _fetch(conn, sql, _params(hours, limit, d_from=int(days[0]),
                                     d_to=int(days[1])))
    return [
        {"user_id": r[0], "lang": r[1], "awaiting_input_type": r[2],
         "local_date": r[3] if isinstance(r[3], _date) else None}
        for r in rows
    ]


# ---------- diagnostics ----------

def count_unknown_timezones(conn) -> dict[str, int]:
    """``{tz: users}`` for stored zones Postgres does not know (1.13)."""
    sql = """
        SELECT tz, COUNT(*)
        FROM user_profiles
        WHERE tz IS NOT NULL AND tz <> ''
          AND tz NOT IN (SELECT name FROM pg_timezone_names)
        GROUP BY tz
        ORDER BY COUNT(*) DESC
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        return {r[0]: int(r[1]) for r in cur.fetchall()}


def count_by_timezone(conn) -> dict[str, int]:
    """``{effective tz: users}`` for users who can still get messages."""
    sql = f"""
        WITH ul AS ({_USERS_LOCAL})
        SELECT ul.etz, COUNT(*)
        FROM ul
        GROUP BY ul.etz
        ORDER BY COUNT(*) DESC
    """
    return {r[0]: int(r[1]) for r in _fetch(conn, sql, _params())}


# Local-hour windows of the hourly crons, by the name the health monitor
# shows.
MESSAGE_WINDOWS: dict[str, tuple[int, int]] = {
    "morning": MORNING_WINDOW,
    "evening": SUMMARY_WINDOW,
    "weekly check-in": WEEKLY_HOURS,
}


def windows_hidden_by(quiet_utc_hours: Iterable[int], tz_name: str,
                      now: Optional[datetime] = None) -> list[str]:
    """Message windows that get no cron fire at all in ``tz_name`` when the
    hourly crons skip ``quiet_utc_hours`` (``lib.cronkit.in_quiet_hours``).

    Users of such a zone would silently stop getting that message, so the
    health monitor alerts on it. Offsets are taken for ``now``'s date, so a
    DST change shows up in the next daily report."""
    quiet = set(quiet_utc_hours)
    if not quiet:
        return []
    try:
        zone = ZoneInfo(tz_name)
    except Exception:
        zone = ZoneInfo(FALLBACK_TZ)
    base = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(
        minute=0, second=0, microsecond=0)
    served = {base.replace(hour=h).astimezone(zone).hour
              for h in range(24) if h not in quiet}
    return [name for name, (h_from, h_to) in MESSAGE_WINDOWS.items()
            if not any(h_from <= h < h_to for h in served)]


# ---------- notification cadence for inactive users (5.4) ----------

def cadence_gap_days(inactive_days: Optional[int]) -> Optional[int]:
    """Minimum days between two reminder messages, by days since the user
    last logged a meal (or signed up): daily while active, every 3 days
    after 3 quiet days, weekly after 2 weeks, none after 30 days."""
    if inactive_days is None or inactive_days <= 2:
        return 1
    if inactive_days <= 13:
        return 3
    if inactive_days <= 29:
        return 7
    return None


def cadence_allows(inactive_days: Optional[int],
                   days_since_sent: Optional[int]) -> bool:
    gap = cadence_gap_days(inactive_days)
    if gap is None:
        return False
    return days_since_sent is None or days_since_sent >= gap
