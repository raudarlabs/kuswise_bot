"""A period's summary (week or month), shared by the app's Progress screen
(``progress`` in lib/app_api.py) and the bot's /history: daily averages
over the days with entries, the plain-day targets, water and how the
weight moved."""
from __future__ import annotations

from datetime import date, timedelta

from lib.database import get_history_range, get_water_range, get_weight_history
from lib.datehelpers import user_tz

MAX_DAYS = 1100          # the longest period: about three years
WEIGHTS_MAX = 2000       # weigh-ins read for one period


def _int(v) -> int:
    try:
        return int(round(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def weights(conn, user_id: int, since: str, keep=lambda d: True, until: str = "9999-12-31", tz=None) -> list[dict]:
    """Weigh-ins in [since, until] (YYYY-MM-DD, days in ``tz``), oldest first."""
    out = []
    for w in reversed(get_weight_history(conn, user_id, limit=WEIGHTS_MAX)):
        at = w.get("recorded_at")
        if tz and getattr(at, "tzinfo", None):
            at = at.astimezone(tz)
        d = w.get("health_day") or (at.date().isoformat() if hasattr(at, "date") else str(at or "")[:10])
        if d and since <= d <= until and keep(d):
            out.append({"date": d, "kg": round(float(w.get("weight_kg") or 0), 1)})
    return out


def first_day(conn, user_id: int, tz: str = "UTC") -> str | None:
    """The first day with a meal or a weigh-in (YYYY-MM-DD), None if neither."""
    with conn.cursor() as cur:
        # meals.date is TEXT (YYYY-MM-DD), weight_history.recorded_at a timestamp.
        cur.execute("""SELECT LEAST((SELECT MIN(date)::date FROM meals WHERE user_id = %s),
                                    (SELECT MIN(COALESCE(health_day::date, (recorded_at AT TIME ZONE %s)::date))
                                     FROM weight_history WHERE user_id = %s))""",
                    (user_id, tz, user_id))
        row = cur.fetchone()
    if not row or not row[0]:
        return None
    return row[0].isoformat() if hasattr(row[0], "isoformat") else str(row[0])[:10]


def bounds(conn, user_id: int, body: dict, today: str, tz: str = "UTC") -> tuple[str, str, str] | None:
    """(period, from, to) for ``{period: week|month|all|range, from?, to?}``;
    None = a bad request. Anything unknown is a week, as before. A period
    is at most ``MAX_DAYS`` long (the oldest days are cut) and never
    reaches past today."""
    to = date.fromisoformat(today)
    period = body.get("period")
    if period == "range":
        try:
            frm_d = date.fromisoformat(str(body.get("from") or ""))
            to_d = min(date.fromisoformat(str(body.get("to") or "")), to)
        except ValueError:
            return None
        if frm_d > to_d:
            return None
        to = to_d
    elif period == "all":
        first = first_day(conn, user_id, tz)
        frm_d = min(date.fromisoformat(first), to) if first else to
    elif period == "month":
        frm_d = to - timedelta(days=29)
    else:
        period, frm_d = "week", to - timedelta(days=6)
    frm_d = max(frm_d, to - timedelta(days=MAX_DAYS - 1))
    return period, frm_d.isoformat(), to.isoformat()


def longest_run(days: list[str]) -> int:
    """The longest run of consecutive dates (YYYY-MM-DD) in ``days``."""
    best = run = 0
    prev = None
    for d in sorted(set(days)):
        cur = date.fromisoformat(d)
        run = run + 1 if prev is not None and cur - prev == timedelta(days=1) else 1
        best, prev = max(best, run), cur
    return best


def targets(conn, user_id: int, profile: dict | None) -> dict:
    """A plain (rest) day's targets: the yardstick for the averages."""
    from lib import targets as targets_mod
    from lib.database import get_water_target
    t = targets_mod.day_targets(profile, (profile or {}).get("daily_calorie_target"), False)
    return {"kcal": _int(t.get("calories")), "protein": _int(t.get("protein")),
            "fat": _int(t.get("fat")), "carbs": _int(t.get("carbs")),
            "water_ml": int(get_water_target(conn, user_id) or 2000)}


def training(conn, user_id: int, profile: dict | None, frm: str, to: str, keep=lambda d: True) -> dict:
    """The training days in [frm, to] and what one adds to the norm (nothing
    with the user's own macros), by the same rule as ``targets.for_day``."""
    from lib import targets as targets_mod
    usual, marks = targets_mod.get_days(conn, user_id), targets_mod.get_marks(conn, user_id, frm)
    first = date.fromisoformat(frm)
    days = [(first + timedelta(days=i)).isoformat() for i in range((date.fromisoformat(to) - first).days + 1)]
    fixed = targets_mod.manual_macros(profile) or (profile or {}).get("_protected")
    return {"bonus_kcal": 0 if fixed else targets_mod.bonus(profile)["kcal"],
            "days": [d for d in days if keep(d) and targets_mod.is_training_day(usual, d, marks.get(d))]}


def summary(conn, user_id: int, profile: dict | None, frm: str, to: str, keep=lambda d: True,
            today: str | None = None) -> dict:
    """Averages over the days in [frm, to] that have entries (``keep``
    drops days the plan hides). Water: the average over days with water.
    With ``today``, also ``full``: the same without it, for it is not over
    yet (None when no other day has entries), and the last known weigh-in."""
    rows = [r for r in get_history_range(conn, user_id, frm, to) if keep(r["date"])]
    logged = [r for r in rows if r.get("meal_count")]
    n = len(logged)

    def avg(key: str, of=logged) -> int:
        return _int(sum(float(r.get(key) or 0) for r in of) / len(of)) if of else 0

    drunk = {d: ml for d, ml in get_water_range(conn, user_id, frm, to).items() if keep(d)}
    water = list(drunk.values())
    known = weights(conn, user_id, "", keep, until=to, tz=user_tz(profile or {}))
    w = [x for x in known if x["date"] >= frm]
    more = {}
    if today:
        full, wet = [r for r in logged if r["date"] < today], [ml for d, ml in drunk.items() if d < today]
        more = {"last_weight": known[-1] if known else None, "full": {
            "days": len(full), "kcal": avg("calories", full), "protein": avg("protein", full),
            "fat": avg("fat", full), "carbs": avg("carbs", full),
            "water_ml": _int(sum(wet) / len(wet)) if wet else 0} if full else None}
    return {
        "days_logged": n,
        "avg_kcal": avg("calories"),
        "avg_protein": avg("protein"),
        "avg_fat": avg("fat"),
        "avg_carbs": avg("carbs"),
        "avg_water_ml": _int(sum(water) / len(water)) if water else 0,
        "targets": targets(conn, user_id, profile),
        "weight": w,
        "weight_change_kg": round(w[-1]["kg"] - w[0]["kg"], 1) if len(w) >= 2 else None,
        "kcal_by_day": [{"date": r["date"], "kcal": _int(r.get("calories"))} for r in logged],
        **more,
    }
