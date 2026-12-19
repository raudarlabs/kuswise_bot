"""A period's summary (week or month), shared by the app's Progress screen
(``progress`` in lib/app_api.py) and the bot's /history: daily averages
over the days with entries, the plain-day targets, water and how the
weight moved."""
from __future__ import annotations

from lib.database import get_history_range, get_water_range, get_weight_history


def _int(v) -> int:
    try:
        return int(round(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def weights(conn, user_id: int, since: str, keep=lambda d: True) -> list[dict]:
    """Weigh-ins from ``since`` (YYYY-MM-DD) on, oldest first."""
    out = []
    for w in reversed(get_weight_history(conn, user_id, limit=120)):
        at = w.get("recorded_at")
        d = at.date().isoformat() if hasattr(at, "date") else str(at or "")[:10]
        if d and d >= since and keep(d):
            out.append({"date": d, "kg": round(float(w.get("weight_kg") or 0), 1)})
    return out


def targets(conn, user_id: int, profile: dict | None) -> dict:
    """A plain (rest) day's targets: the yardstick for the averages."""
    from lib import targets as targets_mod
    from lib.database import get_water_target
    t = targets_mod.day_targets(profile, (profile or {}).get("daily_calorie_target"), False)
    return {"kcal": _int(t.get("calories")), "protein": _int(t.get("protein")),
            "fat": _int(t.get("fat")), "carbs": _int(t.get("carbs")),
            "water_ml": int(get_water_target(conn, user_id) or 2000)}


def summary(conn, user_id: int, profile: dict | None, frm: str, to: str, keep=lambda d: True) -> dict:
    """Averages over the days in [frm, to] that have entries (``keep``
    drops days the plan hides). Water: the average over days with water."""
    rows = [r for r in get_history_range(conn, user_id, frm, to) if keep(r["date"])]
    logged = [r for r in rows if r.get("meal_count")]
    n = len(logged)

    def avg(key: str) -> int:
        return _int(sum(float(r.get(key) or 0) for r in logged) / n) if n else 0

    water = [ml for d, ml in get_water_range(conn, user_id, frm, to).items() if keep(d)]
    w = weights(conn, user_id, frm, keep)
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
    }
