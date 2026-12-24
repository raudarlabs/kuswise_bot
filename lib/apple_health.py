"""Apple Health: what the iPhone app reads there and how KusWise uses it.

The phone reads, the server never does. The app sends the last days (``sync``)
each time it opens; the server replaces what it knew about them, so sending the
same window again changes nothing.

One rule for each kind of data:

* **Weight** becomes a normal weigh-in, one a day: the first, usually the
  morning one. A weigh-in entered in KusWise on that day wins. The newest one
  updates the profile's weight and the norm, unless the user set their own norm.
* **Workouts** decide whether the day is a training day, so the usual training
  bonus is added on the days that really had one (``trains``). The user's own
  "training today" button always wins. Days before the connection keep the norm
  they had.
* **Steps** are only shown.
* **Sleep** is only shown, and only for people who agreed to it on its own
  (``apple_health_links.sleep``): those who connected before it was offered
  shared steps, workouts and weight, not sleep.

* **Details** are only shown too, and only after their own yes
  (``apple_health_links.details``): burned calories, heart rate and distance of
  a workout, the same for a day with steps by the hour, and, for people who
  share sleep, its stages with heart rate and breathing.

Burned calories never change the norm: watches miss by about a quarter, the body
makes up for part of them, and the bonus already covers a workout.

Apple's rules: nothing from here goes to an AI provider (``config
.profile_summary_line``, ``memory.HistoryTools``), to analytics, or into
messages the bot sends on its own. AI does see the day's norm, as in the app,
and the norm follows the weight: the connect screen and the policy say so. Adults only. Consent is its own kind (``CONSENT``) and
switching off deletes the data.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone

from lib import flags

FLAG = "apple_health"
CONSENT = "apple_health"
# The texts on the app's connect screen; change them together. An app from
# before sleep still shows the first one and sends no ``sleep``.
CONSENT_VERSION = "2026-12-22"
CONSENT_VERSION_SLEEP = "2026-12-23"
CONSENT_VERSION_DETAILS = "2026-12-24"
WINDOW_MAX = 31              # days in one sync (iOS may share only the last 30)
WORKOUTS_MAX = 200           # in one sync
SOURCE = "apple_health"      # weight_history.source
CURVE_MAX = 60               # points of a workout's heart rate
STAGES_MAX = 200             # stretches of one night
STAGE_UNKNOWN = 4            # after 0 awake, 1 REM, 2 core, 3 deep: a gap nothing was written about
USUAL_DAYS = 28              # behind «your usual day», when at least USUAL_MIN of them have hours
USUAL_MIN = 5

# A day counts as a training day from this many minutes of real training.
TRAIN_MINUTES = 30
GENTLE = frozenset({"walking", "yoga", "stretching", "breathing", "golf", "other"})
KINDS = frozenset({
    "walking", "running", "cycling", "swimming", "strength", "hiit", "hiking", "yoga",
    "pilates", "dance", "rowing", "elliptical", "stairs", "team_sport", "racket", "martial",
    "water", "multisport", "winter", "climbing", "stretching", "breathing", "golf", "other",
})
_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_CLOCK_RE = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


def available(profile: dict | None, user_id: int) -> bool:
    age = (profile or {}).get("age")
    return (flags.is_enabled(FLAG, user_id) and type(age) is int and age >= 18
            and not (profile or {}).get("_protected"))


# ---------- reading the request ----------

def _day(value) -> str | None:
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) and len(value) == 10 else None
    except ValueError:
        return None


def _number(value, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if low <= value <= high else None


def _whole(value, low: int, high: int) -> int | None:
    got = _number(value, low, high)
    return None if got is None else round(got)


def _found(detail: dict) -> dict | None:
    """Without what the phone did not know; None when it knew nothing."""
    return {k: v for k, v in detail.items() if v is not None} or None


def _workout_detail(raw) -> dict | None:
    """``{start, end, sec, kcal, m, hr, hr_max, curve}``: the clock, the length
    without pauses, active calories, metres, heart rate and its even steps from
    start to end (null where the watch did not measure)."""
    if not isinstance(raw, dict):
        return None
    curve = raw.get("curve")
    if isinstance(curve, list) and 2 <= len(curve) <= CURVE_MAX:
        curve = [_whole(x, 25, 250) for x in curve]
        curve = curve if any(curve) else None
    else:
        curve = None
    known = _found({"sec": _whole(raw.get("sec"), 60, 86_400), "kcal": _whole(raw.get("kcal"), 1, 20_000),
                    "m": _whole(raw.get("m"), 10, 1_000_000), "hr": _whole(raw.get("hr"), 25, 250),
                    "hr_max": _whole(raw.get("hr_max"), 25, 250), "curve": curve})
    clocks = {k: raw.get(k) for k in ("start", "end")}
    if all(isinstance(c, str) and _CLOCK_RE.fullmatch(c) for c in clocks.values()):
        return {**clocks, **(known or {})}
    return known


def _day_detail(raw) -> dict | None:
    """``{kcal, m, active, floors, hours}``: active calories, metres on foot,
    minutes of brisk movement, floors, steps of each of the 24 hours."""
    if not isinstance(raw, dict):
        return None
    hours = raw.get("hours")
    if isinstance(hours, list) and len(hours) == 24:
        hours = [_whole(x, 0, 60_000) for x in hours]
        hours = hours if None not in hours and any(hours) else None
    else:
        hours = None
    return _found({"kcal": _whole(raw.get("kcal"), 1, 20_000), "m": _whole(raw.get("m"), 1, 300_000),
                   "active": _whole(raw.get("active"), 1, 1440), "floors": _whole(raw.get("floors"), 1, 2000),
                   "hours": hours})


def _night_detail(raw) -> dict | None:
    """``{stages: [[stage, seconds], …], hr, br}``: the night in order, heart
    rate and breaths a minute while asleep."""
    if not isinstance(raw, dict):
        return None
    stages = raw.get("stages")
    good = (isinstance(stages, list) and 0 < len(stages) <= STAGES_MAX
            and all(isinstance(x, list) and len(x) == 2 and type(x[0]) is int and 0 <= x[0] <= STAGE_UNKNOWN
                    and _whole(x[1], 1, 86_400) for x in stages))
    stages = [[x[0], _whole(x[1], 1, 86_400)] for x in stages] if good else None
    if stages and sum(x[1] for x in stages) > 86_400:
        stages = None
    breaths = _number(raw.get("br"), 4, 60)
    return _found({"stages": stages, "hr": _whole(raw.get("hr"), 25, 250),
                   "br": None if breaths is None else round(breaths, 1)})


def parse(body: dict, today: str) -> dict | None:
    """The sync request, checked. None = a bad request. A single odd record
    (a negative weight, an unknown day) is skipped, not the whole sync."""
    frm, to = _day(body.get("from")), _day(body.get("to"))
    limit = date.fromisoformat(today)
    if not frm or not to or frm > to or to > (limit + timedelta(days=1)).isoformat():
        return None
    if frm < (limit - timedelta(days=WINDOW_MAX)).isoformat():
        return None
    raw = {k: body.get(k, []) for k in ("days", "workouts", "weights", "nights")}
    if not all(isinstance(v, list) and all(isinstance(x, dict) for x in v) for v in raw.values()):
        return None
    if any(len(raw[k]) > WINDOW_MAX + 2 for k in ("days", "weights", "nights")) or len(raw["workouts"]) > WORKOUTS_MAX:
        return None

    def inside(value) -> str | None:
        d = _day(value)
        return d if d and frm <= d <= to else None

    days, workouts, weights, nights = {}, {}, {}, {}
    for x in raw["days"]:
        d = inside(x.get("date"))
        steps = _number(x.get("steps"), 1, 200_000)
        if d and steps:
            days[d] = (round(steps), _day_detail(x.get("detail")))
    for x in raw["workouts"]:
        d, minutes = inside(x.get("date")), _number(x.get("minutes"), 1, 24 * 60)
        wid = x.get("id")
        if d and minutes and isinstance(wid, str) and _ID_RE.match(wid):
            kind = x.get("kind")
            workouts[wid] = (d, kind if isinstance(kind, str) and kind in KINDS else "other", round(minutes),
                             _workout_detail(x.get("detail")))
    now = datetime.now(timezone.utc)
    for x in raw["weights"]:
        d, kg = inside(x.get("date")), _number(x.get("kg"), 30, 300)
        try:
            at = datetime.fromisoformat(str(x.get("at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if not d or not kg or at.tzinfo is None or at > now + timedelta(minutes=5):
            continue
        if abs((at.date() - date.fromisoformat(d)).days) > 1:
            continue
        if d not in weights or at < weights[d][0]:
            weights[d] = (at, round(kg, 1))
    for x in raw["nights"]:
        d, minutes = inside(x.get("date")), _number(x.get("minutes"), 30, 24 * 60)
        start, end = x.get("start"), x.get("end")
        if d and minutes and all(isinstance(c, str) and _CLOCK_RE.fullmatch(c) for c in (start, end)):
            nights[d] = (round(minutes), start, end, _night_detail(x.get("detail")))
    return {"from": frm, "to": to, "days": days, "workouts": workouts, "weights": weights, "nights": nights}


def trains(workouts: list[tuple]) -> bool:
    """Is a day with these ``(kind, minutes)`` a training day?"""
    return sum(minutes for kind, minutes in workouts if kind not in GENTLE) >= TRAIN_MINUTES


# ---------- on / off ----------

def link(conn, user_id: int) -> dict | None:
    with conn.cursor() as cur:
        cur.execute("SELECT since, synced_at, sleep, details FROM apple_health_links WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return {"since": row[0], "synced_at": row[1], "sleep": row[2], "details": row[3]} if row else None


def drop_sleep(conn, user_id: int) -> None:
    """Stop sharing sleep and delete the nights. Never connects: another phone
    may have switched everything off meanwhile."""
    with conn.cursor() as cur:
        cur.execute("UPDATE apple_health_links SET sleep = FALSE WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM health_nights WHERE user_id = %s", (user_id,))
    conn.commit()


def drop_details(conn, user_id: int) -> None:
    """Stop sharing details and delete them; the rest stays. Never connects, as above."""
    try:
        with conn.cursor() as cur:
            _lock_profile(cur, user_id)
            cur.execute("UPDATE apple_health_links SET details = FALSE WHERE user_id = %s", (user_id,))
            for table in ("health_days", "health_workouts", "health_nights"):
                cur.execute(f"UPDATE {table} SET detail = NULL WHERE user_id = %s AND detail IS NOT NULL", (user_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def connect(conn, user_id: int, today: str, sleep: bool = False, details: bool = False) -> None:
    """``sleep``, ``details``: the person agreed to share them too. Without
    them (also every older app) both stay as they were."""
    from lib import privacy
    try:
        with conn.cursor() as cur:
            if _lock_profile(cur, user_id):
                cur.execute("INSERT INTO apple_health_links (user_id, since) VALUES (%s, %s) "
                            "ON CONFLICT (user_id) DO NOTHING", (user_id, today))
                if sleep:
                    cur.execute("UPDATE apple_health_links SET sleep = TRUE WHERE user_id = %s", (user_id,))
                if details:
                    cur.execute("UPDATE apple_health_links SET details = TRUE WHERE user_id = %s", (user_id,))
                cur.execute("SELECT sleep, details FROM apple_health_links WHERE user_id = %s", (user_id,))
                has_sleep, has_details = cur.fetchone()
                privacy.set_consent(conn, user_id, privacy.STATUS_GRANTED, kind=CONSENT, commit=False,
                                    version=CONSENT_VERSION_DETAILS if has_details
                                    else CONSENT_VERSION_SLEEP if has_sleep else CONSENT_VERSION)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def forget(conn, user_id: int, weights: bool) -> None:
    """Switch off and delete what came from Apple Health (no commit).

    ``weights``: the imported weigh-ins too. The profile goes back to the last
    weight entered in KusWise; without one it keeps its weight, the norm needs it."""
    from lib import privacy
    with conn.cursor() as cur:
        profile = _lock_profile(cur, user_id)
        for table in ("apple_health_links", "health_days", "health_workouts", "health_nights"):
            cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
        cur.execute("DELETE FROM training_marks WHERE user_id = %s AND source = 'health'", (user_id,))
        cur.execute("UPDATE user_consents SET status = %s, decided_at = now() "
                    "WHERE user_id = %s AND kind = %s AND status = %s",
                    (privacy.STATUS_REVOKED, user_id, CONSENT, privacy.STATUS_GRANTED))
        if weights:
            cur.execute("DELETE FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL", (user_id,))
            if profile:
                _settle_weight(conn, cur, user_id, profile)


def disconnect(conn, user_id: int, weights: bool = False) -> None:
    try:
        forget(conn, user_id, weights)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


_PROFILE = ("weight_kg", "weight_from_health")


def _lock_profile(cur, user_id: int) -> dict | None:
    """The profile as it is now, locked until the commit. Everything that writes
    or deletes this data takes the lock first (also ``privacy``), so a sync
    cannot bring back what a deletion removed or undo a weight just typed."""
    cur.execute(f"SELECT {', '.join(_PROFILE)} FROM user_profiles WHERE user_id = %s FOR UPDATE", (user_id,))
    row = cur.fetchone()
    return dict(zip(_PROFILE, row)) if row else None


# ---------- sync ----------

def sync(conn, user_id: int, data: dict, tz: str) -> bool:
    """Store one window. False when Apple Health is switched off here (another
    device did it): then nothing is saved."""
    try:
        with conn.cursor() as cur:
            profile = _lock_profile(cur, user_id)
            cur.execute("SELECT since, sleep, details FROM apple_health_links WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            if not row or not profile:
                conn.rollback()
                return False
            _save_days(cur, user_id, data["days"], row[2])
            _save_workouts(cur, user_id, data, row[2])
            if row[1]:
                _save_nights(cur, user_id, data, row[2])
            _mark_training(cur, user_id, max(row[0], data["from"]), data["to"])
            if data["weights"]:
                _save_weights(cur, user_id, data, tz)
                _settle_weight(conn, cur, user_id, profile, since=row[0])
            cur.execute("UPDATE apple_health_links SET synced_at = now() WHERE user_id = %s", (user_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return True


def _json(detail: dict | None, allowed: bool) -> str | None:
    """A detail for a JSONB column; None unless the person shares details."""
    return json.dumps(detail) if allowed and detail else None


# The app reads details of the last days only, an older app reads none, and
# another iPhone may not have access to all of them: what a record comes
# without stays as it was. iOS answers the same way about a deleted value, so
# that one stays too, until the person removes details. Numbers that only make
# sense together never mix: hours with the day's steps, distance with its time.

def _save_days(cur, user_id: int, days: dict, details: bool) -> None:
    for d, (steps, detail) in days.items():
        cur.execute(
            """INSERT INTO health_days (user_id, date, steps, detail) VALUES (%s, %s, %s, %s::jsonb)
               ON CONFLICT (user_id, date) DO UPDATE SET steps = EXCLUDED.steps,
               detail = NULLIF(CASE WHEN health_days.steps = EXCLUDED.steps THEN COALESCE(health_days.detail, '{}')
                               ELSE COALESCE(health_days.detail, '{}') - 'hours' END
                               || COALESCE(EXCLUDED.detail, '{}'), '{}'), updated_at = now()""",
            (user_id, d, steps, _json(detail, details)))


def _join_workout(had: dict | None, new: dict | None) -> dict:
    had, new = had or {}, new or {}
    joined = {**had, **new}
    if "m" in had and "m" not in new and "sec" in had:
        joined["sec"] = had["sec"]
    return joined


def _save_workouts(cur, user_id: int, data: dict, details: bool) -> None:
    """The window's workouts replace the stored ones. An empty list changes
    nothing: iOS answers the same way when the user closed the access."""
    if not data["workouts"]:
        return
    cur.execute("DELETE FROM health_workouts WHERE user_id = %s AND ((date >= %s AND date <= %s) OR workout_id = ANY(%s)) "
                "RETURNING workout_id, detail",
                (user_id, data["from"], data["to"], list(data["workouts"])))
    had = dict(cur.fetchall())
    for wid, (d, kind, minutes, detail) in data["workouts"].items():
        cur.execute("INSERT INTO health_workouts (user_id, workout_id, date, kind, minutes, detail) "
                    "VALUES (%s, %s, %s, %s, %s, %s::jsonb)",
                    (user_id, wid, d, kind, minutes, _json(_join_workout(had.get(wid), detail), details)))


def _save_nights(cur, user_id: int, data: dict, details: bool) -> None:
    """The window's nights replace the stored ones, except on its first day:
    the window cuts that night, so the app leaves it out. An empty list
    changes nothing, as with workouts. Old details stay only with the very
    same night."""
    if not data["nights"]:
        return
    cur.execute("DELETE FROM health_nights WHERE user_id = %s AND date > %s AND date <= %s AND NOT (date = ANY(%s))",
                (user_id, data["from"], data["to"], list(data["nights"])))
    for d, (minutes, start, end, detail) in data["nights"].items():
        cur.execute(
            """INSERT INTO health_nights AS n (user_id, date, minutes, start_at, end_at, detail)
               VALUES (%s, %s, %s, %s, %s, %s::jsonb)
               ON CONFLICT (user_id, date) DO UPDATE SET minutes = EXCLUDED.minutes,
               start_at = EXCLUDED.start_at, end_at = EXCLUDED.end_at, updated_at = now(),
               detail = CASE WHEN (n.minutes, n.start_at, n.end_at) = (EXCLUDED.minutes, EXCLUDED.start_at, EXCLUDED.end_at)
                   THEN COALESCE(n.detail || EXCLUDED.detail, EXCLUDED.detail, n.detail) ELSE EXCLUDED.detail END""",
            (user_id, d, minutes, start, end, _json(detail, details)))


def _mark_training(cur, user_id: int, frm: str, to: str) -> None:
    cur.execute("SELECT date, kind, minutes FROM health_workouts "
                "WHERE user_id = %s AND date >= %s AND date <= %s", (user_id, frm, to))
    by_day: dict[str, list] = {}
    for d, *workout in cur.fetchall():
        by_day.setdefault(d, []).append(tuple(workout))
    trained = [d for d, workouts in by_day.items() if trains(workouts)]
    cur.execute("DELETE FROM training_marks WHERE user_id = %s AND source = 'health' "
                "AND date >= %s AND date <= %s AND NOT (date = ANY(%s))", (user_id, frm, to, trained))
    for d in trained:
        cur.execute("INSERT INTO training_marks (user_id, date, trained, source) VALUES (%s, %s, TRUE, 'health') "
                    "ON CONFLICT (user_id, date) DO NOTHING", (user_id, d))


def _save_weights(cur, user_id: int, data: dict, tz: str) -> None:
    """The window's weigh-ins replace the imported ones in it, so one deleted
    in Apple Health goes here too (not when the list is empty, as above)."""
    cur.execute("SELECT DISTINCT (recorded_at AT TIME ZONE %s)::date::text FROM weight_history "
                "WHERE user_id = %s AND health_day IS NULL", (tz, user_id))
    typed = {row[0] for row in cur.fetchall()}
    weights = {d: w for d, w in data["weights"].items() if d not in typed}
    # By time too: after a time zone change the same weigh-in may have another day.
    cur.execute("DELETE FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL "
                "AND ((health_day >= %s AND health_day <= %s) OR recorded_at >= %s) AND NOT (health_day = ANY(%s))",
                (user_id, data["from"], data["to"], min(at for at, _ in data["weights"].values()), list(weights)))
    for d, (at, kg) in weights.items():
        cur.execute(
            """INSERT INTO weight_history (user_id, weight_kg, source, recorded_at, health_day)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (user_id, health_day) WHERE health_day IS NOT NULL
               DO UPDATE SET weight_kg = EXCLUDED.weight_kg, recorded_at = EXCLUDED.recorded_at""",
            (user_id, kg, SOURCE, at, d))


def _settle_weight(conn, cur, user_id: int, profile: dict, since: str = "") -> None:
    """The profile follows the newest weigh-in when that one is from Apple
    Health, or when the profile's weight was and is no longer the newest."""
    cur.execute("SELECT weight_kg, health_day FROM weight_history WHERE user_id = %s "
                "ORDER BY recorded_at DESC, id DESC LIMIT 1", (user_id,))
    row = cur.fetchone()
    if not row:
        return
    kg, day = round(float(row[0]), 1), row[1]
    old, from_health = profile["weight_kg"], profile["weight_from_health"]
    if day is None and not from_health:
        return
    if day and old and not from_health:
        # The chat's first questions used to save the weight only in the profile.
        # Its date is unknown: a weigh-in from before the connection may be older.
        cur.execute("SELECT 1 FROM weight_history WHERE user_id = %s AND health_day IS NULL LIMIT 1", (user_id,))
        if day < since and not cur.fetchone():
            return
    if old is None or round(float(old), 1) != kg or from_health != bool(day):
        _apply_weight(conn, user_id, kg, bool(day))


def _apply_weight(conn, user_id: int, kg: float, from_health: bool) -> None:
    """The new weight moves the norm (``update_profile`` recalculates it) only
    when the norm is ours: the user's own number or macros stay. No commit."""
    from lib.database import update_profile, upsert_water_target_from_profile
    update_profile(conn, user_id, commit=False, weight_kg=kg, weight_from_health=from_health)
    upsert_water_target_from_profile(conn, user_id, kg, commit=False)


# ---------- reading back ----------

def _rows(conn, user_id: int, frm: str, to: str) -> tuple[list, list]:
    with conn.cursor() as cur:
        cur.execute("SELECT date, steps FROM health_days WHERE user_id = %s "
                    "AND date >= %s AND date <= %s ORDER BY date", (user_id, frm, to))
        days = cur.fetchall()
        cur.execute("SELECT date, kind, minutes, (detail->>'kcal')::int FROM health_workouts WHERE user_id = %s "
                    "AND date >= %s AND date <= %s ORDER BY date, workout_id", (user_id, frm, to))
        return days, cur.fetchall()


def activity(conn, user_id: int, frm: str, to: str, today: str, keep=lambda d: True) -> dict | None:
    """Movement in a period for the Progress screen; None when there is none.
    Averages skip today: it is not over yet."""
    days, workouts = _rows(conn, user_id, frm, to)
    days = [r for r in days if keep(r[0])]
    workouts = [r for r in workouts if keep(r[0])]
    if not days and not workouts:
        return None
    full = [r[1] for r in days if r[0] < today] or [r[1] for r in days]
    return {
        "avg_steps": round(sum(full) / len(full)) if full else None,
        "steps_by_day": [{"date": r[0], "steps": r[1]} for r in days],
        "workouts": len(workouts),
        "workout_minutes": sum(r[2] for r in workouts),
        "workout_list": _workout_list(workouts, WORKOUTS_MAX),
    }


def _workout_list(rows: list, limit: int) -> list[dict]:
    """Newest first."""
    return [{"date": r[0], "kind": r[1], "minutes": r[2], **({"kcal": r[3]} if r[3] else {})}
            for r in reversed(rows)][:limit]


# Heart rate of moderate and of hard work, as shares of the usual top for the
# age, 220 − age (American Heart Association: 50–70 % and from 70 %).
MODERATE, HARD = 0.5, 0.7


def effort(curve: list | None, minutes: int, age: int) -> dict | None:
    """How long a workout was easy, moderate and hard, by its heart rate. None
    when it was measured for less than half of the time: too little to share out."""
    beats = [x for x in curve or [] if x]
    if len(beats) < 5 or len(beats) * 2 < len(curve):
        return None
    top = 220 - age
    hard = round(minutes * sum(x >= HARD * top for x in beats) / len(beats))
    easy = round(minutes * sum(x < MODERATE * top for x in beats) / len(beats))
    easy = min(easy, minutes - hard)
    return {"easy": easy, "moderate": minutes - hard - easy, "hard": hard,
            "from_moderate": round(MODERATE * top), "from_hard": round(HARD * top)}


def usual(rows: list) -> dict | None:
    """An ordinary day out of ``(steps, detail)`` of the days before: steps and
    calories on average, and steps of each hour. None with too few days."""
    rows = [(steps, d) for steps, d in rows if d and d.get("hours")]
    if len(rows) < USUAL_MIN:
        return None
    burned = [d["kcal"] for _, d in rows if d.get("kcal")]
    return {"days": len(rows), "steps": round(sum(r[0] for r in rows) / len(rows)),
            "kcal": round(sum(burned) / len(burned)) if len(burned) >= USUAL_MIN else None,
            "hours": [round(sum(d["hours"][h] for _, d in rows) / len(rows)) for h in range(24)]}


def day(conn, user_id: int, profile: dict, date_: str, keep=lambda d: True) -> dict:
    """Everything about one day. Workouts go as in ``activity`` (newest
    first), so the app finds the same one by its place."""
    frm = (date.fromisoformat(date_) - timedelta(days=USUAL_DAYS)).isoformat()
    with conn.cursor() as cur:
        cur.execute("SELECT date, steps, detail FROM health_days WHERE user_id = %s "
                    "AND date >= %s AND date <= %s ORDER BY date", (user_id, frm, date_))
        days = cur.fetchall()
        cur.execute("SELECT kind, minutes, detail FROM health_workouts WHERE user_id = %s AND date = %s "
                    "ORDER BY workout_id DESC", (user_id, date_))
        workouts = cur.fetchall()
        cur.execute("SELECT minutes, start_at, end_at, detail FROM health_nights WHERE user_id = %s AND date = %s",
                    (user_id, date_))
        night = cur.fetchone()
    moved = next((r for r in days if r[0] == date_), None)
    return {
        "date": date_,
        "steps": moved[1] if moved else None,
        "move": moved[2] if moved else None,
        "usual": usual([r[1:] for r in days if r[0] < date_ and keep(r[0])]),
        "workouts": [{"date": date_, "kind": kind, "minutes": minutes, "detail": detail,
                      "effort": effort((detail or {}).get("curve"), minutes, profile["age"])}
                     for kind, minutes, detail in workouts],
        "night": {"date": date_, "minutes": night[0], "start": night[1], "end": night[2],
                  "detail": night[3]} if night else None,
    }


def nights(conn, user_id: int, frm: str, to: str, keep=lambda d: True) -> dict | None:
    """Sleep in a period; None when there is none. Last night is over, so
    today's counts too."""
    with conn.cursor() as cur:
        cur.execute("SELECT date, minutes, start_at, end_at FROM health_nights WHERE user_id = %s "
                    "AND date >= %s AND date <= %s ORDER BY date", (user_id, frm, to))
        rows = [r for r in cur.fetchall() if keep(r[0])]
    if not rows:
        return None
    return {"avg_minutes": round(sum(r[1] for r in rows) / len(rows)),
            "nights": [{"date": r[0], "minutes": r[1], "start": r[2], "end": r[3]} for r in rows]}


def status(conn, user_id: int, profile: dict, today: str) -> dict:
    """The «Apple Health» screen: the switch, today and the last week."""
    if not available(profile, user_id):
        return {"available": False, "on": False}
    got = link(conn, user_id)
    if not got:
        return {"available": True, "on": False}
    week = (date.fromisoformat(today) - timedelta(days=6)).isoformat()
    days, workouts = _rows(conn, user_id, week, today)
    steps = next((r[1] for r in days if r[0] == today), None)
    with conn.cursor() as cur:
        cur.execute("SELECT weight_kg, health_day FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL "
                    "ORDER BY recorded_at DESC LIMIT 1", (user_id,))
        weight = cur.fetchone()
        cur.execute("SELECT 1 FROM training_marks WHERE user_id = %s AND date = %s AND source = 'health'", (user_id, today))
        marked = cur.fetchone() is not None
    return {
        "available": True, "on": True, "since": got["since"],
        "synced_at": got["synced_at"].isoformat() if got["synced_at"] else None,
        "today": {"steps": steps, "training_from_health": marked},
        "workouts": _workout_list(workouts, 10),
        "week": activity(conn, user_id, week, today, today),
        "weight": {"kg": round(float(weight[0]), 1), "date": weight[1]} if weight else None,
        "details": got["details"],
        # Only when it is shared: no key means «not agreed to».
        **({"sleep": nights(conn, user_id, week, today)} if got["sleep"] else {}),
    }


def fresh_weight(conn, user_id: int, days: int = 7) -> bool:
    """A weigh-in arrived by itself lately, so the Monday question is not needed."""
    if not flags.is_enabled(FLAG, user_id) or not link(conn, user_id):
        return False
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM weight_history WHERE user_id = %s AND health_day IS NOT NULL "
                    "AND recorded_at > now() - %s * interval '1 day' LIMIT 1", (user_id, days))
        return cur.fetchone() is not None


# ---------- app actions (lib/app_api.py ACTIONS) ----------

def act_get(ctx, body: dict):
    return 200, status(ctx.conn, ctx.user_id, ctx.profile, ctx.today())


def act_set(ctx, body: dict):
    """``{on: true, sleep?: true, details?: true}`` after the user agreed on
    the screen; ``{on: true, sleep: false}`` or ``{on: true, details: false}``
    stops only that; ``{on: false, weights?: true}`` switches off and deletes."""
    from lib.app_api import err
    on = body.get("on")
    if not isinstance(on, bool):
        return err(400, "bad_request")
    if on:
        if not available(ctx.profile, ctx.user_id):
            return err(403, "unavailable")
        sleep, details = body.get("sleep"), body.get("details")
        if any(x is not None and not isinstance(x, bool) for x in (sleep, details)):
            return err(400, "bad_request")
        if {sleep, details} == {True, False}:  # one yes and one no: two requests
            return err(400, "bad_request")
        if sleep is False:
            drop_sleep(ctx.conn, ctx.user_id)
        if details is False:
            drop_details(ctx.conn, ctx.user_id)
        if sleep is not False and details is not False:
            connect(ctx.conn, ctx.user_id, ctx.today(), bool(sleep), bool(details))
    else:
        disconnect(ctx.conn, ctx.user_id, body.get("weights") is True)
    return act_get(ctx, body)


def act_sync(ctx, body: dict):
    from lib.app_api import err
    from lib.datehelpers import user_tz
    if not available(ctx.profile, ctx.user_id):
        return err(403, "unavailable")
    data = parse(body, ctx.today())
    if data is None:
        return err(400, "bad_request")
    if not sync(ctx.conn, ctx.user_id, data, user_tz(ctx.profile).key):
        return err(409, "conflict")
    return act_get(ctx, body)


def act_day(ctx, body: dict):
    """``{date}``: a workout, a night and movement of one day, with details."""
    from lib.app_api import _history_policy, _locked, err
    if not available(ctx.profile, ctx.user_id):
        return err(403, "unavailable")
    wanted = _day(body.get("date"))
    if not wanted:
        return err(400, "bad_request")
    max_days, lock_days = _history_policy(ctx)
    ago = (date.fromisoformat(ctx.today()) - date.fromisoformat(wanted)).days
    if ago < -1 or ago > max_days:
        return err(400, "bad_request")
    if _locked(ctx, wanted, lock_days):
        return err(403, "premium_required")
    return 200, day(ctx.conn, ctx.user_id, ctx.profile, wanted, keep=lambda d: not _locked(ctx, d, lock_days))


ACTIONS = {"apple_health_day": act_day, "apple_health_get": act_get, "apple_health_set": act_set, "apple_health_sync": act_sync}
