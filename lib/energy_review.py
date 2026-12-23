"""A voluntary, bounded 21-day review shared by the chat and the two clients.

This is a consistency check, not a measurement of metabolism. Missing days are
never counted as zero. Compare separate weeks, not individual weigh-ins.
"""
from __future__ import annotations

from datetime import date, timedelta
from hashlib import sha256
from statistics import median

from lib import diary, energy, goals, targets, tone
from lib.datehelpers import today_str_user, user_tz

WINDOW = 21
MIN_DAYS = 16
STEP = 100
MAX_OFFSET = 200


def evaluate(p, today, entries, weights):
    """entries: date -> (logged kcal, expected kcal); weights: one per date."""
    calc = energy.estimate(p)
    if not calc or energy.manual(p) or calc["limited"]:
        return {"status": "unavailable"}
    start = today - timedelta(days=WINDOW)
    samples = [v for d, v in entries.items() if start <= d < today]
    first = [(d, w) for d, w in weights.items() if start <= d < start + timedelta(days=7)]
    last = [(d, w) for d, w in weights.items() if today - timedelta(days=7) <= d < today]
    if len(samples) < MIN_DAYS or min(len(first), len(last)) < 2:
        return {"status": "collect", "days": len(samples)}
    # Large mismatches often reflect incomplete logging. Never prescribe a
    # lower target simply because some meals are missing from the diary.
    if sum(abs(actual - expected) <= expected * .25 for actual, expected in samples) < 14:
        return {"status": "check"}
    if abs(sum(actual - expected for actual, expected in samples)) > 150 * len(samples):
        return {"status": "check"}
    span = median(d.toordinal() for d, _ in last) - median(d.toordinal() for d, _ in first)
    rate = (median(w for _, w in last) - median(w for _, w in first)) * 7 / span
    weight = float(p["weight_kg"])
    goal = p["goal"]
    pace = goals.effective_weekly_delta(p) if goal != "maintain" else 0
    if (goal == "lose" and pace > 0) or (goal == "gain" and pace < 0):
        return {"status": "check"}
    if abs(rate) > .01 * weight or abs(pace) > .01 * weight:
        return {"status": "check"}
    if abs(rate - pace) <= .2:
        return {"status": "steady", "days": len(samples), "weekly": round(rate, 2), "pace": pace}
    delta = STEP if rate < pace else -STEP
    offset = int(p.get("energy_offset") or 0)
    proposed = calc["kcal"] + delta
    bmi = weight / (float(p["height_cm"]) / 100) ** 2
    target = float(p.get("target_weight_kg") or weight)
    if (not 18.5 <= bmi < 40 or (delta < 0 and min(weight, target) / (float(p["height_cm"])/100)**2 < 20)
            or abs(offset + delta) > MAX_OFFSET or proposed < energy.FLOOR[p["sex"]]
            or (delta < 0 and proposed < calc["tdee"] * .75)
            or (goal == "lose" and (proposed >= calc["tdee"] or (p.get("target_weight_kg") and weight <= target)))
            or (goal == "gain" and (proposed <= calc["tdee"] or (p.get("target_weight_kg") and weight >= target)))):
        return {"status": "check"}
    signature = (p["user_id"], today, calc["kcal"], offset, p.get("energy_activity"),
                 goal, pace, weight, target, delta, round(rate, 3), len(samples))
    return {"status": "offer", "days": len(samples), "weekly": round(rate, 2),
            "pace": pace, "current": calc["kcal"], "next": proposed, "delta": delta,
            "token": sha256(repr(signature).encode()).hexdigest()[:16]}


def review(conn, p):
    uid = p["user_id"]
    if tone.hide_numbers(p, conn) or not diary.shows_calorie_target(diary.get_prefs(conn, uid), p):
        return {"status": "hidden"}
    if energy.manual(p) or targets.manual_macros(p):
        return {"status": "manual"}
    if not energy.estimate(p):
        return {"status": "missing"}
    if not p.get("energy_activity"):
        return {"status": "activity"}
    today = date.fromisoformat(today_str_user(p))
    start = today - timedelta(days=WINDOW)
    if p.get("energy_reviewed") and p["energy_reviewed"] >= start:
        return {"status": "waiting"}
    with conn.cursor() as cur:
        cur.execute("""SELECT date, SUM(calories) FROM meals
            WHERE user_id=%s AND date >= %s AND date < %s AND calories > 0
            GROUP BY date HAVING COUNT(*) >= 3""", (uid, start.isoformat(), today.isoformat()))
        rows = cur.fetchall()
        cur.execute("""SELECT (recorded_at AT TIME ZONE %s)::date AS d, AVG(weight_kg)
            FROM weight_history WHERE user_id=%s AND recorded_at >= %s AND recorded_at < %s
            GROUP BY d""", (str(user_tz(p)), uid, start.isoformat() + " 00:00 " + str(user_tz(p)),
                             today.isoformat() + " 00:00 " + str(user_tz(p))))
        weights = {d: float(w) for d, w in cur.fetchall()}
    days = targets.get_days(conn, uid)
    marks = targets.get_marks(conn, uid, start.isoformat())
    base = energy.reference(p)
    bonus = targets.bonus(p)["kcal"]
    entries = {date.fromisoformat(day): (float(total), base + (bonus if targets.is_training_day(
        days, day, marks.get(day)) else 0)) for day, total in rows}
    return evaluate(p, today, entries, weights)


def decide(conn, uid, token, action):
    """Re-read under a row lock. A changed or already handled offer expires."""
    from lib.database import get_profile
    if action not in ("apply", "keep") or not token:
        return False
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM user_profiles WHERE user_id=%s FOR UPDATE", (uid,))
            if not cur.fetchone():
                return False
            p = get_profile(conn, uid)
            offer = review(conn, p)
            if offer.get("status") != "offer" or offer["token"] != token:
                return False
            day = today_str_user(p)
            if action == "keep":
                cur.execute("UPDATE user_profiles SET energy_reviewed=%s WHERE user_id=%s", (day, uid))
            else:
                cur.execute("""UPDATE user_profiles SET energy_reviewed=%s, energy_manual=FALSE,
                    energy_offset=energy_offset+%s, daily_calorie_target=%s, recommended_calorie_target=%s
                    WHERE user_id=%s""", (day, offer["delta"], offer["next"], offer["next"], uid))
    conn.commit()
    return True
