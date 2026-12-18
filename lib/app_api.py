"""JSON API shared by the KusWise app on iPhone and in Telegram (the web build
of ``kuswise_app`` opened as the bot's Mini App).

The contract lives outside the repo, in ``KUSWISE_APP_API.md`` next to it.
``api/app.py`` does HTTP and authentication; this module turns one action
into ``(http_status, payload)`` and owns every read and write. It reuses the
bot's own helpers, so the bot and the app always show the same numbers.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Callable

from lib import flags

FLAG = "app_ui"

GOALS = ("diary", "understand", "lose", "gain", "training")
# app goal <-> bot purpose (lib/diary.PURPOSES)
_GOAL_TO_PURPOSE = {"diary": "diary", "understand": "why", "lose": "lose",
                    "gain": "gain", "training": "train"}
_PURPOSE_TO_GOAL = {v: k for k, v in _GOAL_TO_PURPOSE.items()}
TONES = ("soft", "neutral", "direct")
LANGS = ("uk", "en")
MEAL_TYPES = ("breakfast", "lunch", "dinner", "snack")
WATER_MIN, WATER_MAX = 50, 2000
WEIGHT_MIN, WEIGHT_MAX = 30.0, 300.0

Result = tuple[int, dict]


class Ctx:
    """One request: the open connection, the user and their profile."""

    def __init__(self, conn, user: dict, profile: dict | None):
        self.conn = conn
        self.user = user
        self.user_id = int(user["id"])
        self.profile = profile or {}

    @property
    def lang(self) -> str:
        from lib.i18n import locale_of
        try:
            return locale_of(self.profile) if self.profile else "uk"
        except Exception:
            return "uk"

    def today(self) -> str:
        from lib.datehelpers import today_str_user
        try:
            return today_str_user(self.profile)
        except Exception:
            return date.today().isoformat()


def err(status: int, code: str, message: str | None = None) -> Result:
    body: dict[str, Any] = {"ok": False, "error": code}
    if message:
        body["message"] = message
    return status, body


# ---------------------------------------------------------------- helpers --

def _int(v) -> int:
    try:
        return int(round(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def _valid_date(s: Any) -> bool:
    try:
        datetime.strptime(str(s), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _history_policy(ctx: Ctx) -> tuple[int, int]:
    from api.dashboard import _history_policy as policy
    return policy(ctx.conn, ctx.user_id)


def _locked(ctx: Ctx, day: str, lock_days: int) -> bool:
    from api.dashboard import _day_is_locked
    return _day_is_locked(day, lock_days, ctx.today())


def _settings(ctx: Ctx) -> dict:
    from lib import diary, tone
    prefs = diary.get_prefs(ctx.conn, ctx.user_id)
    purpose = diary.purpose_of(prefs, ctx.profile) or "diary"
    t = tone.get_tone({**ctx.profile, "user_id": ctx.user_id}, ctx.conn)
    return {
        "goal": _PURPOSE_TO_GOAL.get(purpose, "diary"),
        "tone": t if t in TONES else "soft",
        "no_numbers": t == tone.NO_NUMBERS,
    }


def _meal_time(ctx: Ctx, m: dict) -> str:
    from lib import diary
    when = diary.parse_iso(m.get("eaten_at")) or diary.parse_iso(m.get("created_at"))
    if when is None:
        return ""
    try:
        return diary.local_dt(ctx.profile, when).strftime("%H:%M")
    except Exception:
        return when.strftime("%H:%M")


def _meal_json(ctx: Ctx, m: dict, favourites: set[int]) -> dict:
    mtype = (m.get("meal_type") or "").lower()
    return {
        "id": m.get("id"),
        "time": _meal_time(ctx, m),
        "type": mtype if mtype in MEAL_TYPES else "snack",
        "name": m.get("description") or "",
        "kcal": _int(m.get("calories")),
        "protein": _int(m.get("protein_g")),
        "carbs": _int(m.get("carbs_g")),
        "fat": _int(m.get("fat_g")),
        "fiber": _int(m.get("fiber_g")),
        "sugar": _int(m.get("sugar_g")),
        "favourite": int(m.get("id") or 0) in favourites,
    }


def _favourite_ids(ctx: Ctx, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    with ctx.conn.cursor() as cur:
        cur.execute("SELECT id FROM meals WHERE user_id = %s AND id = ANY(%s) AND is_favorite = 1",
                    (ctx.user_id, ids))
        return {int(r[0]) for r in cur.fetchall() or []}


def _meal_times(ctx: Ctx, ids: list[int]) -> dict[int, Any]:
    """eaten_at (stream E: «I ate this an hour ago») for the given meals."""
    if not ids:
        return {}
    try:
        with ctx.conn.cursor() as cur:
            cur.execute("SELECT id, eaten_at FROM meals WHERE user_id = %s AND id = ANY(%s)",
                        (ctx.user_id, ids))
            return {int(r[0]): r[1] for r in cur.fetchall() or [] if r[1]}
    except Exception:
        ctx.conn.rollback()
        return {}


# ------------------------------------------------------------------ reads --

def act_me(ctx: Ctx, body: dict) -> Result:
    from lib import billing, targets
    from lib.database import get_streak, get_water_target
    today = ctx.today()
    day_t = targets.for_day(ctx.conn, ctx.user_id, ctx.profile, today)
    from api.dashboard import _fiber_sugar_targets
    fiber, sugar = _fiber_sugar_targets(ctx.profile, int(day_t.get("calories") or 2000))
    streak = get_streak(ctx.conn, ctx.user_id) or {}
    try:
        prem = billing.premium_status(ctx.conn, ctx.user_id)
    except Exception:
        ctx.conn.rollback()
        prem = {}
    until = prem.get("until")
    max_days, lock_days = _history_policy(ctx)
    return 200, {
        "user": {
            "id": ctx.user_id,
            "first_name": ctx.profile.get("first_name") or ctx.user.get("first_name") or "",
            "lang": ctx.lang,
            "timezone": ctx.profile.get("tz") or "Europe/Kyiv",
        },
        "settings": _settings(ctx),
        "today": today,
        "targets": {
            "kcal": _int(day_t.get("calories")),
            "protein": _int(day_t.get("protein")),
            "carbs": _int(day_t.get("carbs")),
            "fat": _int(day_t.get("fat")),
            "fiber": fiber,
            "sugar": sugar,
            "water_ml": int(get_water_target(ctx.conn, ctx.user_id) or 2000),
        },
        "training_today": bool(day_t.get("training")),
        "streak": {"days": int(streak.get("current_streak") or 0),
                   "freezes": int(streak.get("freeze_days_remaining") or 0)},
        "premium": {"active": bool(prem.get("active")),
                    "until": until.date().isoformat() if hasattr(until, "date") else (str(until)[:10] if until else None),
                    "trial": prem.get("source") == "trial"},
        "history": {"max_days": max_days, "lock_days": lock_days},
        "features": {f: flags.is_enabled(f, ctx.user_id)
                     for f in ("wellbeing", "memory", "routine", "billing", "insights")},
    }


def act_day(ctx: Ctx, body: dict) -> Result:
    from lib.database import get_meals_for_day, get_water_for_date
    day = str(body.get("date") or ctx.today())
    if not _valid_date(day):
        return err(400, "bad_request")
    max_days, lock_days = _history_policy(ctx)
    d = datetime.strptime(day, "%Y-%m-%d").date()
    today = datetime.strptime(ctx.today(), "%Y-%m-%d").date()
    if d > today + timedelta(days=1) or (today - d).days > max_days:
        return err(400, "bad_request")
    if _locked(ctx, day, lock_days):
        return err(403, "premium_required")
    meals = get_meals_for_day(ctx.conn, ctx.user_id, day)
    ids = [int(m["id"]) for m in meals]
    times = _meal_times(ctx, ids)
    for m in meals:
        if int(m["id"]) in times:
            m["eaten_at"] = times[int(m["id"])]
    favs = _favourite_ids(ctx, ids)
    items = [_meal_json(ctx, m, favs) for m in meals]
    totals = {k: sum(i[k] for i in items) for k in ("kcal", "protein", "carbs", "fat", "fiber", "sugar")}
    totals["meals"] = len(items)
    return 200, {"date": day, "meals": items, "totals": totals,
                 "water_ml": int(get_water_for_date(ctx.conn, ctx.user_id, day) or 0)}


def act_month(ctx: Ctx, body: dict) -> Result:
    from lib.database import get_history_range
    month = str(body.get("month") or ctx.today()[:7])
    try:
        first = datetime.strptime(month + "-01", "%Y-%m-%d").date()
    except ValueError:
        return err(400, "bad_request")
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    _max_days, lock_days = _history_policy(ctx)
    days = {}
    for r in get_history_range(ctx.conn, ctx.user_id, first.isoformat(),
                               (nxt - timedelta(days=1)).isoformat()):
        if not r.get("meal_count"):
            continue
        locked = _locked(ctx, r["date"], lock_days)
        days[r["date"]] = {"kcal": 0 if locked else _int(r.get("calories")),
                           "meals": int(r["meal_count"]), "locked": locked}
    return 200, {"month": month, "days": days}


def act_progress(ctx: Ctx, body: dict) -> Result:
    from lib.database import get_history_range, get_streak, get_weight_history
    period = body.get("period") if body.get("period") in ("week", "month") else "week"
    to = datetime.strptime(ctx.today(), "%Y-%m-%d").date()
    frm = to - timedelta(days=6 if period == "week" else 29)
    _max_days, lock_days = _history_policy(ctx)
    rows = [r for r in get_history_range(ctx.conn, ctx.user_id, frm.isoformat(), to.isoformat())
            if not _locked(ctx, r["date"], lock_days)]
    logged = [r for r in rows if r.get("meal_count")]
    weights = []
    for w in reversed(get_weight_history(ctx.conn, ctx.user_id, limit=120)):
        at = w.get("recorded_at")
        d = at.date().isoformat() if hasattr(at, "date") else str(at or "")[:10]
        if d and d >= frm.isoformat() and not _locked(ctx, d, lock_days):
            weights.append({"date": d, "kg": round(float(w.get("weight_kg") or 0), 1)})
    streak = get_streak(ctx.conn, ctx.user_id) or {}
    return 200, {
        "period": period, "from": frm.isoformat(), "to": to.isoformat(),
        "days_logged": len(logged),
        "avg_kcal": _int(sum(r["calories"] for r in logged) / len(logged)) if logged else 0,
        "streak": int(streak.get("current_streak") or 0),
        "weight": weights,
        "kcal_by_day": [{"date": r["date"], "kcal": _int(r.get("calories"))} for r in logged],
    }


def act_memory_list(ctx: Ctx, body: dict) -> Result:
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    facts = memory.list_facts(ctx.conn, ctx.user_id)
    return 200, {"facts": [{"id": f["id"], "text": f["text"],
                            "created_at": f["created_at"].isoformat() if hasattr(f["created_at"], "isoformat")
                            else str(f["created_at"] or "")} for f in facts]}


# ----------------------------------------------------------------- writes --

def act_water_add(ctx: Ctx, body: dict) -> Result:
    from lib.database import add_water
    ml = _int(body.get("ml"))
    if not WATER_MIN <= ml <= WATER_MAX:
        return err(400, "bad_request")
    return 200, {"water_ml": add_water(ctx.conn, ctx.user_id, ml)}


def act_water_undo(ctx: Ctx, body: dict) -> Result:
    from lib.database import get_water_today, remove_last_water_today
    total = remove_last_water_today(ctx.conn, ctx.user_id)
    return 200, {"water_ml": total if total is not None else get_water_today(ctx.conn, ctx.user_id)}


def _meal_id(body: dict) -> int | None:
    try:
        v = int(body.get("id"))
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def act_meal_delete(ctx: Ctx, body: dict) -> Result:
    from lib.database import delete_meal, recalc_daily_log
    mid = _meal_id(body)
    if mid is None:
        return err(400, "bad_request")
    deleted = delete_meal(ctx.conn, mid, ctx.user_id)
    if not deleted:
        return err(404, "not_found")
    recalc_daily_log(ctx.conn, ctx.user_id, str(deleted["date"]))
    return 200, {"ok": True}


def act_meal_favourite(ctx: Ctx, body: dict) -> Result:
    from lib.database import set_favorite
    mid = _meal_id(body)
    if mid is None:
        return err(400, "bad_request")
    on = bool(body.get("on"))
    if not set_favorite(ctx.conn, mid, ctx.user_id, on):
        return err(404, "not_found")
    return 200, {"favourite": on}


def act_weight_add(ctx: Ctx, body: dict) -> Result:
    try:
        kg = round(float(body.get("kg")), 1)
    except (TypeError, ValueError):
        return err(400, "bad_request")
    if not WEIGHT_MIN <= kg <= WEIGHT_MAX:
        return err(400, "bad_request")
    from lib.handlers.body import _apply_new_weight
    p = ctx.profile
    _apply_new_weight(ctx.conn, ctx.user_id, kg, p.get("goal") or "maintain", "app",
                      p.get("target_weight_kg"), p.get("age"))
    ctx.conn.commit()
    return 200, {"ok": True}


def act_settings_set(ctx: Ctx, body: dict) -> Result:
    from lib import diary, tone
    from lib.database import get_profile, update_profile
    lang = body.get("lang")
    if lang is not None:
        if lang not in LANGS:
            return err(400, "bad_request")
        update_profile(ctx.conn, ctx.user_id, lang=lang)
    goal = body.get("goal")
    if goal is not None:
        if goal not in GOALS:
            return err(400, "bad_request")
        purpose = _GOAL_TO_PURPOSE[goal]
        diary.set_prefs(ctx.conn, ctx.user_id, purpose=purpose)
        if purpose in diary.PURPOSE_GOAL:
            from lib import targets
            update_profile(ctx.conn, ctx.user_id, goal=diary.PURPOSE_GOAL[purpose])
            targets.recompute_norm(ctx.conn, ctx.user_id, get_profile(ctx.conn, ctx.user_id))
    new_tone = body.get("tone")
    no_numbers = body.get("no_numbers")
    if new_tone is not None and new_tone not in TONES:
        return err(400, "bad_request")
    if new_tone is not None or no_numbers is not None:
        current = _settings(ctx)
        hide = current["no_numbers"] if no_numbers is None else bool(no_numbers)
        chosen = new_tone or current["tone"]
        if chosen == tone.DIRECT and not tone.direct_offerable({**ctx.profile, "user_id": ctx.user_id}):
            return err(400, "bad_request", "direct")
        tone.set_tone(ctx.conn, ctx.user_id, tone.NO_NUMBERS if hide else chosen)
    ctx.conn.commit()
    ctx.profile = get_profile(ctx.conn, ctx.user_id) or ctx.profile
    return 200, _settings(ctx)


def act_memory_delete(ctx: Ctx, body: dict) -> Result:
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    fid = _meal_id(body)
    if fid is None:
        return err(400, "bad_request")
    if not memory.delete_fact(ctx.conn, ctx.user_id, fid):
        return err(404, "not_found")
    return 200, {"ok": True}


ACTIONS: dict[str, Callable[[Ctx, dict], Result]] = {
    "me": act_me,
    "day": act_day,
    "month": act_month,
    "progress": act_progress,
    "memory_list": act_memory_list,
    "water_add": act_water_add,
    "water_undo": act_water_undo,
    "meal_delete": act_meal_delete,
    "meal_favourite": act_meal_favourite,
    "weight_add": act_weight_add,
    "settings_set": act_settings_set,
    "memory_delete": act_memory_delete,
}


def handle(conn, user: dict, body: dict) -> Result:
    """Run one action for a verified user. Never raises."""
    action = str(body.get("action") or "")
    fn = ACTIONS.get(action)
    if fn is None:
        return err(400, "bad_request")
    if not flags.is_enabled(FLAG, int(user["id"])):
        return err(403, "unavailable")
    from lib.database import get_profile
    try:
        ctx = Ctx(conn, user, get_profile(conn, int(user["id"])))
        return fn(ctx, body)
    except Exception as exc:
        from lib.log import error
        error("app_api_failed", exc=exc, action=action)
        try:
            conn.rollback()
        except Exception:
            pass
        return err(500, "internal")
