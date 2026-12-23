"""JSON API shared by the KusWise app on iPhone and in Telegram (the web build
of ``kuswise_app`` opened as the bot's Mini App).

The contract lives outside the repo, in ``KUSWISE_APP_API.md`` next to it.
``api/app.py`` does HTTP and authentication; this module turns one action
into ``(http_status, payload)`` and owns every read and write. It reuses the
bot's own helpers, so the bot and the app always show the same numbers.
"""
from __future__ import annotations

import base64
import json
from datetime import date, datetime, timedelta
from typing import Any, Callable

from lib import app_once, flags, quota_ledger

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

    def __init__(self, conn, user: dict, profile: dict | None, via: str = "tma"):
        self.conn = conn
        self.user = user
        self.user_id = int(user["id"])
        self.profile = profile or {}
        self.via = via
        self.token_hash = user.get("login_hash")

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
    except (TypeError, ValueError, OverflowError):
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
    from lib import meal_drafts
    delay = None
    try:
        from lib import wellbeing
        if wellbeing.is_active(ctx.user_id):
            wp = wellbeing.get_prefs(ctx.conn, ctx.user_id)
            delay = 0 if wp.ask_off else int(wp.delay_min)
    except Exception:
        ctx.conn.rollback()
    protected = ctx.profile.get("_protected")
    goal = "diary" if protected else _PURPOSE_TO_GOAL.get(purpose, "diary")
    return {
        "goal": goal,
        "goals": [goal] if protected else prefs.get("goals") or [goal],
        "tone": t if t in TONES else "soft",
        "no_numbers": t == tone.NO_NUMBERS,
        # Meal drafts: True = saved at once, no draft (lib/meal_drafts.py).
        "quick_log": meal_drafts.quick_log(ctx.conn, ctx.user_id),
        # The wellbeing question after a meal: 15 / 60 / 120 min, 0 = off,
        # None = not available (no wellbeing flag).
        "wellbeing_delay": delay,
        # Products read from labels are found by everyone (lib/product_labels.py).
        "share_products": product_labels.sharing(ctx.conn, ctx.user_id) is not False,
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


def _dish_name(raw: Any) -> str:
    """The short dish name the chat card shows (``dish_name`` in the model's
    JSON). ``meals.description`` is the model's longer sentence."""
    if not raw:
        return ""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    name = parsed.get("dish_name") if isinstance(parsed, dict) else None
    return str(name).strip()[:120] if name else ""


def _meal_name(m: dict, extras: dict[int, tuple[str, bool]] | None = None) -> str:
    name = _dish_name(m.get("ai_raw_response"))
    if not name and extras:
        name = extras.get(int(m.get("id") or 0), ("", False))[0]
    return name or m.get("description") or ""


def _meal_extras(ctx: Ctx, ids: list[int], raw=None) -> dict[int, tuple[str, bool]]:
    """meal id -> (dish name, has a photo) for list screens, whose queries
    do not select the model's JSON or the photo."""
    if not ids:
        return {}
    from lib import meal_photos
    out: dict[int, tuple[str, bool]] = {}
    try:
        with ctx.conn.cursor() as cur:
            cur.execute("SELECT id, ai_raw_response, photo_file_id FROM meals "
                        "WHERE user_id = %s AND id = ANY(%s)", (ctx.user_id, ids))
            rows = cur.fetchall() or []
        for r in rows:
            if raw is not None:
                raw[int(r[0])] = r[1]
            out[int(r[0])] = (_dish_name(r[1]), bool(r[2]))
    except Exception:
        try:
            ctx.conn.rollback()
        except Exception:
            pass
        return {}
    stored = meal_photos.stored_ids(ctx.conn, ctx.user_id, ids)
    return {i: (n, p or i in stored) for i, (n, p) in out.items()}


def _meal_json(ctx: Ctx, m: dict, favourites: set[int],
               extras: dict[int, tuple[str, bool]] | None = None) -> dict:
    mtype = (m.get("meal_type") or "").lower()
    mid = int(m.get("id") or 0)
    return {
        "id": m.get("id"),
        "time": _meal_time(ctx, m),
        "type": mtype if mtype in MEAL_TYPES else "snack",
        "name": _meal_name(m, extras),
        "has_photo": bool(extras.get(mid, ("", False))[1]) if extras else bool(m.get("photo_file_id")),
        "kcal": _int(m.get("calories")),
        "protein": _int(m.get("protein_g")),
        "carbs": _int(m.get("carbs_g")),
        "fat": _int(m.get("fat_g")),
        "fiber": _int(m.get("fiber_g")),
        "sugar": _int(m.get("sugar_g")),
        "favourite": int(m.get("id") or 0) in favourites,
        "draft": bool(m.get("draft")),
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
    from lib import billing, energy, targets
    from lib.database import get_streak, get_water_target
    today = ctx.today()
    day_t = targets.for_day(ctx.conn, ctx.user_id, ctx.profile, today)
    from api.dashboard import _fiber_sugar_targets
    fiber, sugar = _fiber_sugar_targets(ctx.profile, int(day_t.get("calories") or 2000))
    streak = get_streak(ctx.conn, ctx.user_id) or {}
    from lib.age_policy import needs_age
    age_required = needs_age(ctx.profile, ctx.user_id)
    if not age_required and not ctx.profile.get("_protected") and (ctx.via == "tma" or
                             (ctx.via == "bearer" and ctx.profile.get("age") is not None)):
        billing.trial_on_visit(ctx.conn, ctx.user_id)
    try:
        prem = billing.premium_status(ctx.conn, ctx.user_id)
    except Exception:
        ctx.conn.rollback()
        prem = {}
    from lib import storekit
    from lib.age_policy import valid
    from lib.mcp_auth import eligible
    age = ctx.profile.get("age")
    iap_restore = (ctx.via == "bearer" and flags.is_enabled("billing", ctx.user_id)
                   and storekit.enabled(ctx.conn))
    apple_renew = (storekit.renewal_state(ctx.conn, ctx.user_id)
                   if prem.get("channel") in ("apple", "both") else None)
    iap_sale = iap_restore and valid(age) and age >= 18 and bool(prem) and not (
        prem.get("active") or prem.get("paid"))
    until = prem.get("until")
    max_days, lock_days = _history_policy(ctx)
    from lib import apple_health
    health_ready = not age_required and apple_health.available(ctx.profile, ctx.user_id)
    health_link = apple_health.link(ctx.conn, ctx.user_id) if health_ready else None
    from lib.identity import has_telegram
    try:
        from lib import apple_login
        apple = apple_login.sub_of(ctx.conn, ctx.user_id) is not None
    except Exception:
        ctx.conn.rollback()
        apple = False
    return 200, {
        "age_required": age_required,
        "mcp_available": eligible(ctx.profile),
        "teen_mode": bool(ctx.profile.get("_protected") and not age_required),
        "estimated_energy": ctx.profile.get("daily_calorie_target") if ctx.profile.get("_protected") else None,
        "custom_targets": bool(ctx.profile.get("manual_macros")) and not ctx.profile.get("_protected", False),
        "recover_operations": flags.is_enabled("quota_ledger", ctx.user_id),
        "photo_grace_left": (quota_ledger.grace_left(ctx.conn, ctx.user_id)
                             if flags.is_enabled("quota_ledger", ctx.user_id) else None),
        "user": {
            "id": ctx.user_id,
            "first_name": ctx.profile.get("first_name") or ctx.user.get("first_name") or "",
            "lang": ctx.lang,
            "timezone": ctx.profile.get("tz") or "Europe/Kyiv",
            "telegram": has_telegram(ctx.user_id),
            "apple": apple,
        },
        # The app's own onboarding (Apple-only accounts): until sex, age,
        # height, weight and goal are set (lib/apple_login.py).
        "onboarding": not ctx.profile.get("_protected") and (ctx.profile.get("onboarding_step") or "") != "done",
        "settings": _settings(ctx),
        "today": today,
        "targets": {
            "kcal": _int(day_t.get("calories")),
            "protein": _int(day_t.get("protein")),
            "carbs": _int(day_t.get("carbs")),
            "fat": _int(day_t.get("fat")),
            "fiber": 0 if ctx.profile.get("_protected") else fiber,
            "sugar": 0 if ctx.profile.get("_protected") else sugar,
            "water_ml": int(get_water_target(ctx.conn, ctx.user_id) or 2000),
        },
        "energy_ready": energy.ready(ctx.profile),
        "training_today": bool(day_t.get("training")),
        "streak": {"days": int(streak.get("current_streak") or 0),
                   "freezes": int(streak.get("freeze_days_remaining") or 0)},
        "premium": {"active": bool(prem.get("active")),
                    "iap_restore": iap_restore, "iap_sale": iap_sale,
                    "apple_auto_renew": apple_renew,
                    "paid": bool(prem.get("paid")), "source": prem.get("source"),
                    "renewing": int(prem.get("renewing") or 0),
                    "channel": prem.get("channel") or ("stars" if prem.get("paid") else None),
                    "subscription_state": (prem.get("subscription") or {}).get("state"),
                    "until": until.date().isoformat() if hasattr(until, "date") else (str(until)[:10] if until else None),
                    "trial": prem.get("source") == "trial" and not prem.get("paid")},
        "history": {"max_days": max_days, "lock_days": lock_days},
        "features": {f: flags.is_enabled(f, ctx.user_id)
                     for f in ("wellbeing", "memory", "routine", "billing", "insights")}
        | {"apple_health": health_ready},
        # The iPhone app reads Apple Health only while this is true.
        "apple_health_on": health_link is not None,
        # Sleep and details are agreed to on their own. No key = the app says nothing about it.
        **({"apple_health_sleep": bool(health_link and health_link["sleep"]),
            "apple_health_details": bool(health_link and health_link["details"])} if health_ready else {}),
    }


def _day_notes(ctx: Ctx, day: str) -> list[dict]:
    from lib import day_notes
    from lib.datehelpers import user_tz
    return day_notes.of_day(ctx.conn, ctx.user_id, day, user_tz(ctx.profile))


def _note_text(ctx: Ctx, body: dict) -> tuple[str, Result | None]:
    """(clean text, None) or ("", why not). A complaint needs health consent."""
    from lib import day_notes
    raw = body.get("text")
    text = day_notes.clean(raw) if isinstance(raw, str) else ""
    if not text or len(text) > day_notes.MAX_CHARS:
        return "", err(400, "bad_request")
    if day_notes.is_health(text) and _consent(ctx) != "granted":
        return "", err(403, "consent_required", _say(ctx, "day_notes.consent"))
    return text, None


def act_day_note_add(ctx: Ctx, body: dict) -> Result:
    from lib import day_notes
    day = str(body.get("date") or ctx.today())
    if not _valid_date(day):
        return err(400, "bad_request")
    max_days, lock_days = _history_policy(ctx)
    age = (date.fromisoformat(ctx.today()) - date.fromisoformat(day)).days
    if age < 0 or age > max_days:
        return err(400, "bad_request")
    if _locked(ctx, day, lock_days):
        return err(403, "premium_required")
    text, refused = _note_text(ctx, body)
    if refused:
        return refused
    if day_notes.add(ctx.conn, ctx.user_id, day, text) is None:
        return err(409, "conflict", _say(ctx, "day_notes.full", n=day_notes.MAX_PER_DAY))
    return 200, {"notes": _day_notes(ctx, day)}


def act_day_note_edit(ctx: Ctx, body: dict) -> Result:
    """New text, or ``day_note_delete``."""
    from lib import day_notes
    note_id = body.get("id")
    if type(note_id) is not int or not 0 < note_id < 2**63:
        return err(400, "bad_request")
    if body.get("action") == "day_note_delete":
        done = day_notes.delete(ctx.conn, ctx.user_id, note_id)
    else:
        text, refused = _note_text(ctx, body)
        if refused:
            return refused
        done = day_notes.edit(ctx.conn, ctx.user_id, note_id, text)
    return (200, {"ok": True}) if done else err(404, "not_found")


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
    raw = {}
    extras = _meal_extras(ctx, ids, raw)
    items = [_meal_json(ctx, m, favs, extras) for m in meals]
    if not ctx.profile.get("_protected"):
        from lib.nutrient_details import attach
        for item, meal in zip(items, meals):
            attach(item, meal, raw.get(item["id"]))
    totals = {k: sum(i[k] for i in items) for k in ("kcal", "protein", "carbs", "fat", "fiber", "sugar")}
    totals["meals"] = len(items)
    # Open drafts of this day are listed (greyed out in the app), never counted.
    items += [d for d in _drafts_json(ctx) if d.get("_date") == day]
    for d in items:
        d.pop("_date", None)
    from lib import targets
    day_t = targets.for_day(ctx.conn, ctx.user_id, ctx.profile, day)
    return 200, {"date": day, "meals": items, "totals": totals,
                 "targets": {"kcal": day_t["calories"], "protein": day_t["protein"],
                             "carbs": day_t["carbs"], "fat": day_t["fat"]},
                 "training": day_t["training"],
                 "water_ml": int(get_water_for_date(ctx.conn, ctx.user_id, day) or 0),
                 "notes": _day_notes(ctx, day),
                 "summary": None if ctx.profile.get("_protected") else _day_summary(ctx, day)}


def _day_summary(ctx: Ctx, day: str) -> str | None:
    """The evening summary sent for ``day`` (plain text), else None. A push
    carries only its first sentence; the app shows the whole text here."""
    from lib.telegram_helpers import html_to_plain
    try:
        with ctx.conn.cursor() as cur:
            cur.execute("SELECT recommendation FROM daily_recommendations WHERE user_id = %s AND date = %s "
                        "ORDER BY created_at DESC LIMIT 1", (ctx.user_id, day))
            row = cur.fetchone()
    except Exception:
        ctx.conn.rollback()
        return None
    return html_to_plain(row[0]).strip() if row and row[0] else None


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
    """The Progress screen: ``{period: week|month|all|range, from?, to?}``
    (lib/progress.py ``bounds``)."""
    from lib import progress
    from lib.datehelpers import user_tz
    from lib.database import get_streak
    got = progress.bounds(ctx.conn, ctx.user_id, body, ctx.today(), user_tz(ctx.profile or {}).key)
    if got is None:
        return err(400, "bad_request")
    period, frm, to = got
    _max_days, lock_days = _history_policy(ctx)

    def keep(d: str) -> bool:
        return not _locked(ctx, d, lock_days)

    s = progress.summary(ctx.conn, ctx.user_id, ctx.profile, frm, to, keep=keep, today=ctx.today())
    s["training"] = progress.training(ctx.conn, ctx.user_id, ctx.profile, frm, to, keep)
    if to == ctx.today():
        streak = int((get_streak(ctx.conn, ctx.user_id) or {}).get("current_streak") or 0)
    else:
        # A past range: its own longest run of days with entries.
        streak = progress.longest_run([d["date"] for d in s["kcal_by_day"]])
    from lib import apple_health
    if apple_health.available(ctx.profile, ctx.user_id):
        moved = apple_health.activity(ctx.conn, ctx.user_id, frm, to, ctx.today(), keep=keep)
        if moved:
            s["activity"] = moved
        slept = apple_health.nights(ctx.conn, ctx.user_id, frm, to, keep)
        if slept:
            s["sleep"] = slept
    return 200, {"period": period, "from": frm, "to": to, "streak": streak, **s}


def act_memory_list(ctx: Ctx, body: dict) -> Result:
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    facts = [dict(f, kind="fact") for f in memory.list_facts(ctx.conn, ctx.user_id)]
    # The nightly digest's notes (lib/habits.py) are shown and removed the
    # same way; ``kind`` lets the app put them under their own heading.
    facts += [dict(f, kind="habit") for f in memory.list_facts(ctx.conn, ctx.user_id, kind="habit", limit=8)]
    return 200, {"facts": [_fact_json(f) for f in facts], "dishes": _dishes_json(ctx)}


DISHES_DAYS = 30
DISHES_MAX = 10


def _fact_json(f: dict) -> dict:
    at = f.get("created_at")
    return {"id": f["id"], "text": f["text"], "kind": f.get("kind") or "fact",
            "created_at": at.isoformat() if hasattr(at, "isoformat") else str(at or "")}


def _dishes_json(ctx: Ctx) -> list[dict]:
    """What the user eats often (the chat's /memory list): logged at least
    twice in ``DISHES_DAYS`` days, minus the hidden ones, with the learned
    usual portion when there is one."""
    from lib import memory, personalization
    try:
        since = date.fromisoformat(ctx.today()) - timedelta(days=DISHES_DAYS)
        dishes = memory.frequent_dishes(ctx.conn, ctx.user_id, since, limit=DISHES_MAX)
        grams = personalization.usual_portions(ctx.conn, ctx.user_id, [d["name"] for d in dishes])
    except Exception as exc:
        from lib.log import error
        error("app_memory_dishes_failed", exc=exc, user_id=ctx.user_id)
        ctx.conn.rollback()
        return []
    return [{"name": d["name"], "times": d["count"], "portion_g": grams.get(d["name"])} for d in dishes]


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


def _positive_id(body: dict) -> int | None:
    value = _record_id(body.get("id"))
    return value if value > 0 else None


def _record_id(value: Any) -> int:
    """Allow JSON integers and decimal strings, never truncate a record key."""
    if isinstance(value, str) and value.removeprefix("-").isascii() and value.removeprefix("-").isdecimal():
        try:
            value = int(value)
        except ValueError:
            return 0
    return value if type(value) is int and abs(value) < 2**63 else 0


def act_meal_delete(ctx: Ctx, body: dict) -> Result:
    from lib.database import delete_meal, recalc_daily_log
    if _draft_target(body):
        from lib import meal_drafts
        if not meal_drafts.discard(ctx.conn, ctx.user_id, _draft_target(body)):
            return err(404, "not_found")
        return 200, {"ok": True}
    mid = _positive_id(body)
    if mid is None:
        return err(400, "bad_request")
    deleted = delete_meal(ctx.conn, mid, ctx.user_id)
    if not deleted:
        return err(404, "not_found")
    recalc_daily_log(ctx.conn, ctx.user_id, str(deleted["date"]))
    return 200, {"ok": True}


def act_meal_favourite(ctx: Ctx, body: dict) -> Result:
    from lib.database import set_favorite
    mid = _positive_id(body)
    if mid is None:
        return err(400, "bad_request")
    on = body.get("on")
    if not isinstance(on, bool):
        return err(400, "bad_request")
    if not set_favorite(ctx.conn, mid, ctx.user_id, on):
        return err(404, "not_found")
    return 200, {"favourite": on}


def act_weight_add(ctx: Ctx, body: dict) -> Result:
    try:
        kg = round(float(body.get("kg")), 1)
    except (TypeError, ValueError, OverflowError):
        return err(400, "bad_request")
    if not WEIGHT_MIN <= kg <= WEIGHT_MAX:
        return err(400, "bad_request")
    from lib.handlers.body import _apply_new_weight
    p = ctx.profile
    if p.get("_protected"):
        from lib.database import insert_weight, update_profile
        insert_weight(ctx.conn, ctx.user_id, kg, source="app")
        update_profile(ctx.conn, ctx.user_id, weight_kg=kg)
        return 200, {"ok": True}
    _apply_new_weight(ctx.conn, ctx.user_id, kg, p.get("goal") or "maintain", "app",
                      p.get("target_weight_kg"), p.get("age"), profile=p)
    ctx.conn.commit()
    _finish_onboarding(ctx)
    return 200, {"ok": True}


def act_settings_set(ctx: Ctx, body: dict) -> Result:
    from lib import diary, tone
    from lib.database import get_profile, update_profile
    # Helpers below commit independently. Reject the whole patch before any write.
    lang, goal = body.get("lang"), body.get("goal")
    goals = body.get("goals")
    if "goals" in body:
        if (not isinstance(goals, list) or not 1 <= len(goals) <= 3
                or any(g not in GOALS for g in goals) or len(set(goals)) != len(goals)
                or ("lose" in goals and "gain" in goals)):
            return err(400, "bad_request")
        primary = next(g for g in ("lose", "gain", "training", "understand", "diary") if g in goals)
        if goal is not None and goal != primary:
            return err(400, "bad_request")
        goal = primary
    new_tone, no_numbers = body.get("tone"), body.get("no_numbers")
    if ((lang is not None and lang not in LANGS)
            or (goal is not None and goal not in GOALS)
            or (new_tone is not None and new_tone not in TONES)
            or ("no_numbers" in body and not isinstance(no_numbers, bool))
            or any(k in body and not isinstance(body[k], bool) for k in ("quick_log", "share_products"))):
        return err(400, "bad_request")
    if "wellbeing_delay" in body:
        from lib import scheduler, wellbeing
        minutes = body["wellbeing_delay"]
        if isinstance(minutes, bool) or minutes not in wellbeing.DELAYS_MIN + (0,):
            return err(400, "bad_request")
        if not wellbeing.is_active(ctx.user_id):
            return err(403, "unavailable")
    change_tone = new_tone is not None or no_numbers is not None
    if change_tone:
        current = _settings(ctx)
        hide = current["no_numbers"] if no_numbers is None else no_numbers
        chosen = new_tone or current["tone"]
        if chosen == tone.DIRECT and not tone.direct_offerable({**ctx.profile, "user_id": ctx.user_id}):
            return err(400, "bad_request", "direct")

    if lang is not None:
        update_profile(ctx.conn, ctx.user_id, lang=lang)
    if goal is not None:
        purpose = _GOAL_TO_PURPOSE[goal]
        diary.set_prefs(ctx.conn, ctx.user_id, purpose=purpose, goals=goals)
        if purpose in diary.PURPOSE_GOAL:
            from lib import targets
            update_profile(ctx.conn, ctx.user_id, goal=diary.PURPOSE_GOAL[purpose])
            targets.recompute_norm(ctx.conn, ctx.user_id, get_profile(ctx.conn, ctx.user_id))
    if "quick_log" in body:
        from lib import meal_drafts
        meal_drafts.set_quick_log(ctx.conn, ctx.user_id, body["quick_log"])
    if "share_products" in body:
        product_labels.set_sharing(ctx.conn, ctx.user_id, body["share_products"])
    if "wellbeing_delay" in body:
        wellbeing.set_delay(ctx.conn, ctx.user_id, int(minutes))
        if minutes == 0:
            scheduler.cancel(ctx.conn, wellbeing.JOB_KIND, user_id=ctx.user_id)
    if change_tone:
        tone.set_tone(ctx.conn, ctx.user_id, tone.NO_NUMBERS if hide else chosen)
    ctx.conn.commit()
    ctx.profile = get_profile(ctx.conn, ctx.user_id) or ctx.profile
    return 200, _settings(ctx)


def act_memory_delete(ctx: Ctx, body: dict) -> Result:
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    fid = _positive_id(body)
    if fid is None:
        return err(400, "bad_request")
    if not memory.delete_fact(ctx.conn, ctx.user_id, fid):
        return err(404, "not_found")
    return 200, {"ok": True}


def act_memory_add(ctx: Ctx, body: dict) -> Result:
    """A fact the user typed («+ Add»). Health facts are refused: they live
    in the health profile, behind its consent."""
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    raw = body.get("text")
    text = " ".join(raw.split()) if isinstance(raw, str) else ""
    if not memory.FACT_MIN_CHARS <= len(text) <= memory.FACT_MAX_CHARS:
        return err(400, "bad_request")
    status, fid = memory.add_fact(ctx.conn, ctx.user_id, text, source="user")
    if status == "health":
        return err(422, "health", _say(ctx, "memory_h.app_health_fact"))
    if status == "full":
        return err(409, "full", _say(ctx, "memory_h.app_full", n=memory.MAX_FACTS))
    if fid is None:
        return err(400, "bad_request")
    fact = next((f for f in memory.list_facts(ctx.conn, ctx.user_id) if f["id"] == fid), None)
    if fact is None:
        return err(404, "not_found")
    return 200, {"fact": _fact_json(fact), "duplicate": status == "duplicate"}


def act_memory_dish_hide(ctx: Ctx, body: dict) -> Result:
    """Takes a frequent dish off the list for good (the chat's ✕)."""
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    name = body.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= memory.FACT_MAX_CHARS:
        return err(400, "bad_request")
    memory.hide_dish(ctx.conn, ctx.user_id, name)
    return 200, {"ok": True}


def act_memory_clear(ctx: Ctx, body: dict) -> Result:
    """«Forget everything»: all facts and habit notes (see memory.clear)."""
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import memory
    return 200, {"deleted": memory.clear(ctx.conn, ctx.user_id)}


def act_about_get(ctx: Ctx, body: dict) -> Result:
    """The three «about you» answers; null where not answered."""
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import about
    return 200, about.get(ctx.conn, ctx.user_id)


def act_about_set(ctx: Ctx, body: dict) -> Result:
    """``{cooking?, obstacle?, budget?}``: 1..3, or null to clear one."""
    if not flags.is_enabled("memory", ctx.user_id):
        return err(403, "unavailable")
    from lib import about
    patch: dict[str, int | None] = {}
    for field in about.FIELDS:
        if field not in body:
            continue
        value = body[field]
        if value is not None and about.clean(value) is None:
            return err(400, "bad_request")
        patch[field] = value
    if not patch:
        return err(400, "bad_request")
    return 200, about.set_answers(ctx.conn, ctx.user_id, patch)


# ===================================================================== v2 --
# Food entry, the card's questions, saved meals, the assistant, the meal
# idea and reminders. Every paid step goes through quotas.consume() before
# any download or model call, exactly like the chat (lib/handlers/*).

TEXT_MIN, TEXT_MAX = 2, 1000
FIX_MAX = 500
PANTRY_MAX = 300
ASK_MAX = 1000
PHOTO_MAX_BYTES = 3 * 1024 * 1024
VOICE_TYPES = {"m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac", "webm": "audio/webm",
               "ogg": "audio/ogg", "mp3": "audio/mpeg", "wav": "audio/wav"}
GRAMS_MAX = 5000
CHAT_LIMIT = 40


def _say(ctx: Ctx, key: str, **kw) -> str:
    """An i18n string as plain text (the app draws its own styling)."""
    from lib.i18n import t
    from lib.telegram_helpers import html_to_plain
    return html_to_plain(t(key, locale=ctx.lang, **kw))


def _spend(ctx: Ctx, action: str) -> Result | None:
    """One quota unit, or the refusal the app shows (None = go ahead)."""
    from lib import quotas
    q = quotas.consume(ctx.conn, ctx.user_id, action)
    if q.allowed:
        return None
    text = quotas.rejection_text(q, action, ctx.lang) or ""
    from lib.telegram_helpers import html_to_plain
    text = html_to_plain(text)
    if q.reason == "duplicate":
        return err(409, "duplicate", text)
    if q.reason == "rate":
        return err(429, "rate", text)
    if q.reason == "premium_only":
        return err(403, "premium_required", text)
    if q.reason == "over":
        return err(429, "daily_limit", text)
    return err(503, "unavailable", text)


def _failed(ctx: Ctx, key: str) -> Result:
    """A model step did not work out: 422 for "not food / not understood",
    502 for a failed call. ``message`` is the bot's own wording."""
    code = {"quota.blur": "blur", "diary_e.not_food": "not_food", "diary_e.fix_not_understood": "not_understood",
            "voice.empty": "not_understood"}.get(key, "failed")
    return err(422 if code != "failed" else 502, code, _say(ctx, key))


def _decode(value: Any, max_bytes: int) -> bytes | None:
    import base64
    import binascii
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("data:"):
        value = value.split(",", 1)[-1]
    if len(value) > (max_bytes * 4) // 3 + 8:
        return None
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data if 0 < len(data) <= max_bytes else None


def _is_image(data: bytes) -> bool:
    return (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"))


def _flags(raw: Any) -> list:
    """A meal's allergen or crohn flags: a list, or the TEXT column's JSON."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return [raw] if raw.strip() else []
    return list(raw) if isinstance(raw, list) else []


def _flag_text(x: Any, kind: str, lang: str) -> str:
    """One plain warning line for the app, the same facts the chat shows
    (lib/formatters.py ``_format_warnings``): an allergen with what
    contains it, or a health concern."""
    from lib.formatters import _ALLERGEN_LABEL_TO_ID
    from lib.i18n import t
    if isinstance(x, str):
        return x.strip()
    if not isinstance(x, dict):
        return ""
    ing = str(x.get("ingredient") or "").strip()
    if kind == "allergen":
        raw = str(x.get("allergen") or "").strip().lower()
        if not raw:
            return str(x.get("message") or x.get("text") or x.get("name") or "")
        aid = _ALLERGEN_LABEL_TO_ID.get(raw, raw)
        key = f"health.allergens.{aid}"
        name = t(key, lang)
        if name == key:
            name = raw
        text = t("app_warn.allergen", lang, name=name[:1].upper() + name[1:],
                 ing=ing or t("meal.warnings_default_ingredient", lang))
        if str(x.get("confidence") or "").lower() == "low":
            text += t("app_warn.maybe", lang)
        return text
    concern = str(x.get("concern") or x.get("message") or x.get("text") or "").strip()
    if not concern:
        return ""
    return f"{concern} ({ing})" if ing else concern


def _meal_full(ctx: Ctx, meal: dict) -> dict:
    """A meal with what the review / card screen shows."""
    from lib import diary, meal_photos
    from lib.handlers.diary import _alternatives
    mid = int(meal.get("id") or 0)
    out = _meal_json(ctx, meal, {mid} if meal.get("is_favorite") else set())
    analysis = diary.analysis_of_meal(meal)
    from lib import ingredient_macros
    items = []
    ings = analysis.get("ingredients") or []
    macros = ingredient_macros.rows_json(analysis) or [{}] * len(ings)
    for ing, of in zip(ings, macros):
        if isinstance(ing, dict) and ing.get("name"):
            items.append({"name": str(ing["name"])[:80],
                          "grams": _int(ing.get("estimated_grams")),
                          "kcal": _int(ing.get("estimated_calories")), **of})
    gi = analysis.get("glycemic_index") if isinstance(analysis.get("glycemic_index"), dict) else {}
    warnings = [w for w in ([_flag_text(x, "allergen", ctx.lang) for x in _flags(meal.get("allergen_warnings"))]
                            + [_flag_text(x, "crohn", ctx.lang) for x in _flags(meal.get("crohn_warnings"))]) if w]
    out.update({
        "date": str(meal.get("date") or ""),
        "items": items,
        "portion": str(analysis.get("estimated_portion") or ""),
        "gi": gi.get("level") if gi.get("level") in ("low", "medium", "high") else None,
        "warnings": warnings[:6],
        "alternatives": [{"name": a["name"], "kcal": _int(a["calories"])}
                         for a in _alternatives(meal)[:2]],
        "has_photo": bool(meal.get("photo_file_id"))
                     or bool(meal_photos.stored_ids(ctx.conn, ctx.user_id, [mid])),
    })
    return out


def _own_meal(ctx: Ctx, body: dict) -> tuple[dict | None, Result | None]:
    from lib import diary
    mid = _positive_id(body)
    if mid is None:
        return None, err(400, "bad_request")
    meal = diary.get_meal(ctx.conn, mid, ctx.user_id)
    if not meal:
        return None, err(404, "not_found")
    return meal, None


# ----------------------------------------------------------- meal drafts --
# lib/meal_drafts.py. The app sees a draft as a meal with a NEGATIVE id and
# ``draft: true``; meal_get / meal_fix / meal_edit / meal_answer /
# meal_delete / meal_photo take that id, meal_confirm saves it.

def _draft_target(body: dict) -> int | None:
    """The draft id for a negative ``id``, else None."""
    v = _record_id(body.get("id"))
    return -v if v < 0 else None


def _own_draft(ctx: Ctx, body: dict) -> tuple[dict | None, Result | None]:
    from lib import meal_drafts
    did = _draft_target(body)
    draft = meal_drafts.get(ctx.conn, ctx.user_id, did) if did else None
    if draft is None:
        return None, err(404, "not_found")
    return draft, None


def _draft_meal(ctx: Ctx, draft: dict) -> dict:
    from lib import meal_drafts
    m = meal_drafts.meal_like(draft, ctx.profile)
    m["id"] = -int(draft["id"])
    return m


def _draft_full(ctx: Ctx, draft: dict) -> dict:
    from lib import meal_drafts
    out = _meal_full(ctx, _draft_meal(ctx, draft))
    out["draft"] = True
    out["has_photo"] = bool(draft.get("file_id")) or meal_drafts.photo_of(
        ctx.conn, ctx.user_id, int(draft["id"])) is not None
    return out


def _drafts_json(ctx: Ctx) -> list[dict]:
    from lib import meal_drafts
    try:
        drafts = meal_drafts.open_drafts(ctx.conn, ctx.user_id)
    except Exception:
        ctx.conn.rollback()
        return []
    out = []
    for d in drafts:
        m = _draft_meal(ctx, d)
        j = _meal_json(ctx, m, set())
        j["_date"] = m["date"]
        out.append(j)
    return out


def _draft_result(ctx: Ctx, draft: dict) -> Result:
    from lib import meal_drafts
    return 200, {"meal": _draft_full(ctx, draft), "asks": meal_drafts.asks_json(draft.get("analysis") or {})}


def act_meal_confirm(ctx: Ctx, body: dict) -> Result:
    """"Save": the draft goes into the diary. A draft saved already (its
    10 minutes passed) or a meal id answers its meal, 200."""
    from lib import diary, meal_drafts
    from lib.handlers import diary as dh
    did = _draft_target(body)
    if did is None:
        meal, refused = _own_meal(ctx, body)
        return refused or (200, {"meal": _meal_full(ctx, meal), "asks": [], "trial_until": None})
    res = meal_drafts.confirm(ctx.conn, ctx.user_id, did, ctx.profile)
    if res is None:
        return err(404, "not_found")
    trial_until = None
    if not res["already"]:
        if res["draft"].get("source") == "chat":
            dh.after_draft_saved(ctx.conn, ctx.user_id, res, auto=False)
        elif res.get("prev") is None:
            try:
                from lib import billing
                end = billing.start_trial_if_eligible(ctx.conn, ctx.user_id)
                trial_until = end.date().isoformat() if end else None
            except Exception as exc:
                ctx.conn.rollback()
                from lib.log import error
                error("app_trial_start_failed", exc=exc, user_id=ctx.user_id)
        if res["draft"].get("source") != "chat":
            from lib import wellbeing
            wellbeing.plan_after_app_save(ctx.conn, ctx.user_id, int(res["meal_id"]))
    meal = diary.get_meal(ctx.conn, int(res["meal_id"]), ctx.user_id)
    if not meal:
        return err(404, "not_found")
    late = bool(res["draft"].get("late")) and not res["already"]
    return 200, {"meal": _meal_full(ctx, meal), "asks": ["when"] if late else [],
                 "trial_until": trial_until}


def _draft_answer(ctx: Ctx, body: dict) -> Result:
    from lib import meal_drafts, personalization
    from lib.handlers.diary import _alternatives
    from lib.openai_vision import candidate_to_analysis
    draft, refused = _own_draft(ctx, body)
    if refused:
        return refused
    if draft["status"] != "open":
        return err(409, "conflict")
    ask, value = body.get("ask"), str(body.get("value") or "")
    previous = draft.get("analysis") or {}
    picked = ask == "alt"
    if picked:
        alts = _alternatives(_draft_meal(ctx, draft))
        if not value.isdigit() or not 1 <= int(value) <= len(alts):
            return err(400, "bad_request")
        new = candidate_to_analysis(alts[int(value) - 1], base=previous)
        new["_learned"] = True
    else:
        new = meal_drafts.apply_option(previous, str(ask or ""), value) if isinstance(ask, str) else None
        if new is None:
            return err(400, "bad_request")
    # Written only over the draft it was made from: a parallel answer or a
    # fix in words in between, or a save, makes this a 409. The hand edits
    # so far are recorded inside update, before a picked alternative.
    if not meal_drafts.update(ctx.conn, ctx.user_id, int(draft["id"]), new, since=draft.get("updated_at")):
        return err(409, "conflict")
    if picked:
        try:
            personalization.record_correction(ctx.conn, ctx.user_id, source="pick_alt",
                                              original=previous, corrected=new)
        except Exception as exc:
            from lib.log import error
            error("record_correction_failed", exc=exc, user_id=ctx.user_id)
    return _draft_result(ctx, meal_drafts.get(ctx.conn, ctx.user_id, int(draft["id"])) or draft)


def act_meal_add(ctx: Ctx, body: dict) -> Result:
    """Text, photo or voice -> analysis -> saved at once (like the chat), or,
    with ``draft: true`` and quick logging off, a draft (lib/meal_drafts.py)
    that meal_confirm saves."""
    from lib import diary, meal_drafts
    from lib.handlers import diary as dh
    if "text" in body and not isinstance(body["text"], str):
        return err(400, "bad_request")
    text = str(body.get("text") or "").strip()
    note = str(body.get("note") or "").strip()[:300]
    mtype = body.get("type")
    if mtype is not None and mtype not in MEAL_TYPES:
        return err(400, "bad_request")
    photo, voice = body.get("photo"), body.get("voice")
    if sum(1 for x in (text, photo, voice) if x) != 1:
        return err(400, "bad_request")
    image = None
    transcript = None
    if photo:
        image = _decode(photo, PHOTO_MAX_BYTES)
        if image is None or not _is_image(image):
            return err(400, "bad_request")
        refused = _spend(ctx, "meal_photo")
        if refused:
            return refused
    elif voice:
        from lib.quotas import MAX_VOICE_BYTES
        fmt = str(body.get("format") or "m4a").lower()
        audio = _decode(voice, MAX_VOICE_BYTES)
        if fmt not in VOICE_TYPES or audio is None:
            return err(400, "bad_request")
        refused = _spend(ctx, "voice_transcribe")
        if refused:
            return refused
        from lib.openai_voice import transcribe_voice
        try:
            transcript = transcribe_voice(audio, filename=f"voice.{fmt}", locale=ctx.lang,
                                          content_type=VOICE_TYPES[fmt])
        except Exception as exc:
            from lib.log import error
            error("app_voice_failed", exc=exc, user_id=ctx.user_id)
            return _failed(ctx, "voice.error")
        if not transcript or len(transcript) < 3:
            return _failed(ctx, "voice.empty")
        text = transcript[:TEXT_MAX]
    if image is None:
        if not TEXT_MIN <= len(text) <= TEXT_MAX:
            return err(400, "bad_request")
        refused = _spend(ctx, "meal_analysis")
        if refused:
            return refused
        note = text
    drafting = body.get("draft") is True and meal_drafts.active(ctx.conn, ctx.user_id)
    asks_on = drafting and not diary.get_prefs(ctx.conn, ctx.user_id).get("hidden_cal_off")
    # ``packages: true``: this app can show a label instead of a meal (lib/packages.py).
    look = None
    if image is not None and body.get("packages") is True:
        from lib import packages
        look = packages.start(ctx, image, note)
    analysis, raw, key = dh.analyse_meal(ctx.conn, ctx.user_id, ctx.profile, image=image, note=note,
                                         asks=asks_on)
    if look:
        found = packages.answer(ctx, image, look.result())
        if found:
            quota_ledger.settle(ctx.conn, "success")
            return 200, {"package": found}
    if key:
        return _failed(ctx, key)
    if drafting:
        from lib import meal_photos
        thumb = meal_photos.thumb(image) if image is not None else None
        did, _ = dh.create_draft(ctx.conn, ctx.user_id, ctx.profile, analysis, raw, note=note,
                                 photo=thumb, meal_type=mtype, source="app")
        draft = meal_drafts.get(ctx.conn, ctx.user_id, did) or {}
        code, out = _draft_result(ctx, draft)
        out.update({"tip": _say(ctx, draft["tip_key"]) if draft.get("tip_key") else None,
                    "transcript": transcript, "trial_until": None})
        return code, out
    saved = dh.save_analysed(ctx.conn, ctx.user_id, ctx.profile, analysis, raw, note=note,
                             meal_type=mtype)
    if image is not None:
        from lib import meal_photos
        meal_photos.save(ctx.conn, ctx.user_id, int(saved["meal_id"]), image)
    asks = dh.card_asks(ctx.conn, ctx.user_id, ctx.profile, analysis, note, saved)
    tip_key = dh._maybe_tip(ctx.conn, ctx.user_id, ctx.profile, analysis, saved["meal_type"])
    trial_until = None
    if saved["prev"] is None:
        try:
            from lib import billing
            end = billing.start_trial_if_eligible(ctx.conn, ctx.user_id)
            trial_until = end.date().isoformat() if end else None
        except Exception as exc:
            from lib.log import error
            error("app_trial_start_failed", exc=exc, user_id=ctx.user_id)
    ctx.conn.commit()
    from lib import wellbeing
    wellbeing.plan_after_app_save(ctx.conn, ctx.user_id, int(saved["meal_id"]))
    meal = diary.get_meal(ctx.conn, saved["meal_id"], ctx.user_id) or {"id": saved["meal_id"]}
    return 200, {"meal": _meal_full(ctx, meal), "asks": sorted(asks),
                 "tip": _say(ctx, tip_key) if tip_key else None,
                 "transcript": transcript, "trial_until": trial_until}


def act_meal_get(ctx: Ctx, body: dict) -> Result:
    if _draft_target(body):
        draft, refused = _own_draft(ctx, body)
        if refused:
            return refused
        if draft["status"] == "saved" and draft.get("saved_meal_id"):
            body = {"id": draft["saved_meal_id"]}
        else:
            return _draft_result(ctx, draft)
    meal, refused = _own_meal(ctx, body)
    if refused:
        return refused
    return 200, {"meal": _meal_full(ctx, meal)}


def act_meal_fix(ctx: Ctx, body: dict) -> Result:
    """"Correct with words": the same patch as the chat's ✏️."""
    from lib.handlers import diary as dh
    text = str(body.get("text") or "").strip()
    if not TEXT_MIN <= len(text) <= FIX_MAX:
        return err(400, "bad_request")
    if _draft_target(body):
        from lib import meal_drafts
        draft, refused = _own_draft(ctx, body)
        if refused:
            return refused
        if draft["status"] != "open":
            return err(409, "conflict")
        refused = _spend(ctx, "draft_fix")
        if refused:
            return refused
        did = int(draft["id"])
        new, raw, key = dh.corrected_analysis(ctx.conn, ctx.user_id, ctx.profile, draft["analysis"], text,
                                              before_record=lambda: meal_drafts.flush_edits(ctx.conn, ctx.user_id, did))
        if key:
            return _failed(ctx, key)
        new["asks"], new["asks_done"], new["_learned"] = [], [], True
        if not meal_drafts.update(ctx.conn, ctx.user_id, int(draft["id"]), new, raw, since=draft.get("updated_at")):
            return err(409, "conflict")
        return _draft_result(ctx, meal_drafts.get(ctx.conn, ctx.user_id, int(draft["id"])) or draft)
    meal, refused = _own_meal(ctx, body)
    if refused:
        return refused
    refused = _spend(ctx, "meal_analysis")
    if refused:
        return refused
    fresh, key = dh.refix_meal(ctx.conn, ctx.user_id, ctx.profile, meal, text)
    if key:
        return _failed(ctx, key)
    return 200, {"meal": _meal_full(ctx, fresh)}


def _scaled(analysis: dict, grams: list[int], base: dict | None = None) -> dict | None:
    """The analysis with new grams per ingredient; calories follow the
    ingredients', and each macro the foods that carry it (an extra egg adds
    no carbs). None when the list does not fit. ``base`` (a
    draft before its hand edits) gives the calories per gram of an
    ingredient set to 0 g, so 0 g and back restores it."""
    import json
    out = json.loads(json.dumps(analysis or {}))
    ings = out.get("ingredients") or []
    if not isinstance(ings, list) or len(ings) != len(grams) or not ings:
        return None
    base_ings = (base or {}).get("ingredients") or []
    if not isinstance(base_ings, list) or len(base_ings) != len(ings):
        base_ings = [None] * len(ings)
    from lib import ingredient_macros
    nut = out.setdefault("nutrition", {})
    macros, base_macros = ingredient_macros.split(out), None
    moved = dict.fromkeys(ingredient_macros.KEYS, 0.0)
    old_kcal = new_kcal = 0.0
    ratios = set()
    for i, (ing, g, b) in enumerate(zip(ings, grams, base_ings)):
        if not isinstance(ing, dict):
            return None
        og = float(ing.get("estimated_grams") or 0)
        oc = float(ing.get("estimated_calories") or 0)
        if og <= 0 and isinstance(b, dict) and float(b.get("estimated_grams") or 0) > 0:
            # Back from 0 g: the base's calories per gram, not 0.
            bg, bc = float(b["estimated_grams"]), float(b.get("estimated_calories") or 0)
            nc, og = bc * g / bg, bg
            base_macros = base_macros or ingredient_macros.split(base)
            row = base_macros and base_macros[i]
        else:
            nc = oc * g / og if og > 0 else oc
            row = macros and macros[i]
        for k, v in (row or {}).items():
            moved[k] += v * g / og if og > 0 else v
        ratios.add(round(g / og, 5) if og > 0 else None)
        old_kcal += oc
        new_kcal += nc
        ing["estimated_grams"] = g
        ing["estimated_calories"] = round(nc)
    if len(ratios) != 1 or None in ratios:
        out.pop("dish100", None)
    # A picked alternative would undo hand edits; the portion line follows.
    out.pop("top_guesses", None)
    from lib.meal_drafts import _sync
    _sync(out, composition_changed=False)
    src = nut
    if old_kcal > 0:
        ratio = new_kcal / old_kcal
    elif new_kcal > 0 and base:
        # Every ingredient was at 0 g: start again from the base's totals.
        src = base.get("nutrition") or {}
        bkcal = sum(float(b.get("estimated_calories") or 0) for b in base_ings if isinstance(b, dict))
        ratio = new_kcal / bkcal if bkcal > 0 else 1.0
    else:
        ratio = 1.0
    total = float(src.get("calories") or 0)
    nut["calories"] = round(total * ratio)
    for k in ("protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g"):
        value = moved[k] if macros or base_macros else float(src.get(k) or 0) * ratio
        nut[k] = round(value, 1)
    return out


def act_meal_edit(ctx: Ctx, body: dict) -> Result:
    """Meal type and / or grams per ingredient (no model call)."""
    from lib import diary
    from lib.database import recalc_daily_log
    nutrition = body.get("nutrition")
    mtype, grams = body.get("type"), body.get("grams")
    if mtype is None and grams is None and nutrition is None:
        return err(400, "bad_request")
    if mtype is not None and mtype not in MEAL_TYPES:
        return err(400, "bad_request")
    if grams is not None:
        if not isinstance(grams, list) or not all(
                isinstance(g, (int, float)) and not isinstance(g, bool) and 0 <= g <= GRAMS_MAX
                for g in grams):
            return err(400, "bad_request")
        grams = [int(round(g)) for g in grams]
    if _draft_target(body):
        from lib import meal_drafts
        from lib.security import validate_analysis
        draft, refused = _own_draft(ctx, body)
        if refused:
            return refused
        if draft["status"] != "open":
            return err(409, "conflict")
        new = draft["analysis"]
        if grams is not None:
            new = _scaled(new, grams, base=meal_drafts.edit_base(ctx.conn, ctx.user_id, int(draft["id"])))
            new = validate_analysis(new) if new is not None else None
            if new is None:
                return err(400, "bad_request", _say(ctx, "meal_edit.too_much"))
        if nutrition is not None:
            from lib.manual_nutrition import apply as manual_apply
            new = manual_apply(new, nutrition)
            if new is None:
                return err(400, "bad_request")
        meal_drafts.update(ctx.conn, ctx.user_id, int(draft["id"]), new, meal_type=mtype,
                           edits="manual" if grams is not None or nutrition is not None else "keep")
        return _draft_result(ctx, meal_drafts.get(ctx.conn, ctx.user_id, int(draft["id"])) or draft)
    meal, refused = _own_meal(ctx, body)
    if refused:
        return refused
    mid = int(meal["id"])
    if grams is not None or nutrition is not None:
        previous = diary.analysis_of_meal(meal)
        new = _scaled(previous, grams) if grams is not None else previous
        if new is not None and nutrition is not None:
            from lib.manual_nutrition import apply as manual_apply
            new = manual_apply(new, nutrition)
        if new is None:
            return err(400, "bad_request")
        # Same bounds as a model answer (5000 kcal, 500 g of a macro per meal).
        from lib.security import validate_analysis
        new = validate_analysis(new)
        if new is None:
            return err(400, "bad_request", _say(ctx, "meal_edit.too_much"))
        try:
            from lib import personalization
            personalization.record_correction(ctx.conn, ctx.user_id, source="manual",
                                              original=previous, corrected=new)
        except Exception as exc:
            from lib.log import error
            error("record_correction_failed", exc=exc, user_id=ctx.user_id)
        diary.update_meal_analysis(ctx.conn, mid, ctx.user_id, new)
        recalc_daily_log(ctx.conn, ctx.user_id, meal["date"])
    if mtype is not None:
        diary.set_meal_meta(ctx.conn, mid, ctx.user_id, meal_type=mtype)
    return 200, {"meal": _meal_full(ctx, diary.get_meal(ctx.conn, mid, ctx.user_id) or meal)}


def act_meal_answer(ctx: Ctx, body: dict) -> Result:
    """The card's questions: "maybe it's …" (alt), hidden calories (hc),
    "when did you eat?" (when) — same effects as the chat's buttons."""
    from datetime import timezone
    from lib import diary, personalization
    from lib.database import recalc_daily_log
    from lib.handlers.diary import _alternatives
    from lib.openai_vision import candidate_to_analysis
    if _draft_target(body):
        return _draft_answer(ctx, body)
    ask, value = body.get("ask"), str(body.get("value") or "")
    if ask not in ("alt", "hc", "when"):
        return err(400, "bad_request")
    meal, refused = _own_meal(ctx, body)
    if refused:
        return refused
    mid = int(meal["id"])
    if ask == "alt":
        alts = _alternatives(meal)
        if not value.isdigit() or not 1 <= int(value) <= len(alts):
            return err(400, "bad_request")
        previous = diary.analysis_of_meal(meal)
        new = candidate_to_analysis(alts[int(value) - 1], base=previous)
        try:
            personalization.record_correction(ctx.conn, ctx.user_id, source="pick_alt",
                                              original=previous, corrected=new)
        except Exception as exc:
            from lib.log import error
            error("record_correction_failed", exc=exc, user_id=ctx.user_id)
        diary.update_meal_analysis(ctx.conn, mid, ctx.user_id, new)
        recalc_daily_log(ctx.conn, ctx.user_id, meal["date"])
    elif ask == "hc":
        if value in diary.HIDDEN_ADDONS:
            if diary.add_addon_once(ctx.conn, mid, ctx.user_id, value, ctx.lang) is None:
                return err(400, "bad_request")
            recalc_daily_log(ctx.conn, ctx.user_id, meal["date"])
        elif value == "off":
            diary.set_prefs(ctx.conn, ctx.user_id, hidden_cal_off=True)
        elif value != "no":
            return err(400, "bad_request")
    else:
        created = diary.parse_iso(meal.get("created_at")) or datetime.now(timezone.utc)
        eaten = diary.eaten_for_when(str(value), created, ctx.profile, meal.get("meal_type"))
        if eaten is None:
            return err(400, "bad_request")
        diary.move_to_eaten_day(ctx.conn, meal, ctx.user_id, ctx.profile, eaten)
    return 200, {"meal": _meal_full(ctx, diary.get_meal(ctx.conn, mid, ctx.user_id) or meal)}


def act_meals_saved(ctx: Ctx, body: dict) -> Result:
    """Favourites or recent dishes (one per name), for "add again"."""
    from lib.database import get_favorites, get_recent_meals
    kind = body.get("kind")
    if kind not in ("favourites", "recent"):
        return err(400, "bad_request")
    rows = (get_favorites(ctx.conn, ctx.user_id, limit=20) if kind == "favourites"
            else get_recent_meals(ctx.conn, ctx.user_id, limit=10))
    out = []
    extras = _meal_extras(ctx, [int(m["id"]) for m in rows if m.get("id")])
    for m in rows:
        mtype = (m.get("meal_type") or "").lower()
        mid = int(m.get("id") or 0)
        out.append({"id": m.get("id"), "name": _meal_name(m, extras),
                    "has_photo": bool(extras.get(mid, ("", False))[1]) or bool(m.get("photo_file_id")),
                    "type": mtype if mtype in MEAL_TYPES else "snack",
                    "kcal": _int(m.get("calories")), "protein": _int(m.get("protein_g")),
                    "carbs": _int(m.get("carbs_g")), "fat": _int(m.get("fat_g")),
                    "favourite": bool(m.get("is_favorite"))})
    return 200, {"kind": kind, "meals": out}


def act_meal_relog(ctx: Ctx, body: dict) -> Result:
    """"Eat it again": a copy into today, typed by the local hour."""
    from datetime import timezone
    from lib import diary
    from lib.database import clone_meal_for_today
    src, refused = _own_meal(ctx, body)
    if refused:
        return refused
    mtype = body.get("type")
    if mtype is not None and mtype not in MEAL_TYPES:
        return err(400, "bad_request")
    mtype = mtype or diary.meal_type_for_hour(
        diary.local_dt(ctx.profile, datetime.now(timezone.utc)).hour)
    new_id = clone_meal_for_today(ctx.conn, int(src["id"]), ctx.user_id, mtype)
    if not new_id:
        return err(404, "not_found")
    from lib import meal_photos, wellbeing
    meal_photos.copy(ctx.conn, ctx.user_id, int(src["id"]), int(new_id))
    ctx.conn.commit()
    wellbeing.plan_after_app_save(ctx.conn, ctx.user_id, int(new_id))
    return 200, {"meal": _meal_full(ctx, diary.get_meal(ctx.conn, new_id, ctx.user_id) or {"id": new_id})}


def act_meal_photo(ctx: Ctx, body: dict) -> Result:
    """The meal's picture as a small base64 JPEG; 404 when it has none."""
    from lib import meal_photos
    if _draft_target(body):
        from lib import meal_drafts
        draft, refused = _own_draft(ctx, body)
        if refused:
            return refused
        jpeg = meal_drafts.photo_of(ctx.conn, ctx.user_id, int(draft["id"]))
        if not jpeg and draft.get("file_id"):
            try:
                from lib.telegram_helpers import get_file_bytes
                jpeg = meal_photos.thumb(get_file_bytes(draft["file_id"]))
            except Exception:
                jpeg = None
        if not jpeg:
            return err(404, "not_found")
        return 200, {"meal_id": -int(draft["id"]), "mime": "image/jpeg",
                     "jpeg": base64.b64encode(jpeg).decode("ascii")}
    meal, refused = _own_meal(ctx, body)
    if refused:
        return refused
    jpeg = meal_photos.photo_for(ctx.conn, ctx.user_id, meal)
    if not jpeg:
        return err(404, "not_found")
    return 200, {"meal_id": int(meal["id"]), "mime": "image/jpeg",
                 "jpeg": base64.b64encode(jpeg).decode("ascii")}


def act_ask(ctx: Ctx, body: dict) -> Result:
    """The assistant: same model, history and memory as /ask in the chat."""
    from lib import memory
    from lib.handlers import ask as ask_handlers
    question = str(body.get("message") or "").strip()
    if not 1 <= len(question) <= ASK_MAX:
        return err(400, "bad_request")
    if memory.enabled(ctx.user_id) and memory.alarm_symptoms(question):
        return 200, {"reply": _say(ctx, "memory_h.alarm"), "notes": [], "alarm": True}
    from lib import product_help
    guide = product_help.answer(ctx.conn, ctx.profile, question,
                                "iphone" if ctx.via == "bearer" else "tma", ctx.lang)
    if guide:
        from lib.database import append_chat_message
        append_chat_message(ctx.conn, ctx.user_id, "user", question)
        append_chat_message(ctx.conn, ctx.user_id, "assistant", guide)
        return 200, {"reply": guide, "notes": [], "alarm": False, "guide": True}
    from lib import cook
    refused = _spend(ctx, cook.quota_action(ctx.conn, ctx.user_id))
    if refused:
        return refused
    result = ask_handlers.compute_answer(ctx.conn, ctx.user_id, question, ctx.profile)
    if result is None or not (result.text or "").strip():
        return _failed(ctx, "ask.error")
    return 200, {"reply": result.text, "notes": [_say(ctx, k, **kw) for k, kw in result.notes],
                 "alarm": False}


def act_cook_start(ctx: Ctx, body: dict) -> Result:
    """The idea card: Kus asks what food is at home; the next ``ask`` is
    read as the product list and answered with a recipe (lib/cook.py)."""
    from lib import cook
    return 200, {"message": {"role": "assistant", "text": cook.start(ctx.conn, ctx.user_id, ctx.profile)}}


def act_chat_history(ctx: Ctx, body: dict) -> Result:
    """The running conversation (the chat's last hour, shared with /ask)."""
    from lib.database import get_chat_history
    rows = get_chat_history(ctx.conn, ctx.user_id, limit=CHAT_LIMIT, minutes=60)
    return 200, {"messages": [{"role": r.get("role"), "text": r.get("content") or ""}
                              for r in rows if r.get("role") in ("user", "assistant")]}


def act_chat_clear(ctx: Ctx, body: dict) -> Result:
    from lib.database import clear_chat_history
    clear_chat_history(ctx.conn, ctx.user_id)
    return 200, {"ok": True}


def act_plan_generate(ctx: Ctx, body: dict) -> Result:
    from lib import app_plans, mealplan
    from lib.handlers.plan import _k_budget_allowed
    try:
        options = app_plans.inputs(body)
    except ValueError:
        return err(400, "bad_request")
    trial = False
    if options[3]:
        prefs = mealplan.get_plan_prefs(ctx.conn, ctx.user_id)
        allowed, trial = _k_budget_allowed(ctx.conn, ctx.user_id, prefs)
        if not allowed:
            return err(403, "premium_required", _say(ctx, "recognition_k.plan_budget_premium"))
    refused = _spend(ctx, "plan_generate")
    if refused:
        return refused
    try:
        plan = app_plans.generate(ctx, options)
    except Exception as exc:
        from lib.log import error
        error("app_plan_generation_failed", user_id=ctx.user_id, reason=type(exc).__name__)
        ctx.conn.rollback()
        return _failed(ctx, "plan.failed")
    app_plans.save(ctx.conn, ctx.user_id, plan)
    if trial:
        mealplan.mark_budget_trial_used(ctx.conn, ctx.user_id)
    return 200, {"plan": plan}


def act_plan_get(ctx: Ctx, body: dict) -> Result:
    from lib import app_plans
    return 200, {"plan": app_plans.latest(ctx.conn, ctx.user_id)}


def act_saved_chats(ctx: Ctx, body: dict) -> Result:
    from lib import saved_chats
    return 200, {"chats": saved_chats.saved(ctx.conn, ctx.user_id)}


def act_chat_archive(ctx: Ctx, body: dict) -> Result:
    from lib import saved_chats
    op = body.get("operation")
    item = body.get("id")
    if op == "save":
        messages = saved_chats.switch(ctx.conn, ctx.user_id, CHAT_LIMIT)
    elif type(item) is not int or not 0 < item < 2**63:
        return err(400, "bad_request")
    elif op == "open":
        messages = saved_chats.saved(ctx.conn, ctx.user_id, item)
    elif op == "restore":
        messages = saved_chats.switch(ctx.conn, ctx.user_id, CHAT_LIMIT, item)
    elif op == "delete":
        saved_chats.remove(ctx.conn, ctx.user_id, item)
        return 200, {"ok": True}
    else:
        return err(400, "bad_request")
    if messages is None:
        return err(404, "not_found")
    return 200, {"messages": messages}


def act_suggest_meal(ctx: Ctx, body: dict) -> Result:
    """"What to eat?": the chat's recipe idea for what is left of the day."""
    from lib.handlers.plan import suggest_text
    pantry = str(body.get("pantry") or "").strip()
    if len(pantry) > PANTRY_MAX:
        return err(400, "bad_request")
    refused = _spend(ctx, "suggest")
    if refused:
        return refused
    # The routine slot, interview facts, training day and health context are
    # added inside suggest_text, the same for the chat and the app.
    text = suggest_text(ctx.conn, ctx.user_id, ctx.profile, pantry=pantry)
    if not (text or "").strip():
        return _failed(ctx, "suggest.failed")
    return 200, {"text": text}


def act_routine_get(ctx: Ctx, body: dict) -> Result:
    from lib import routine
    prefs = routine.get(ctx.conn, ctx.user_id)
    return 200, {
        "available": routine.enabled(ctx.user_id),
        "meals_on": prefs.meals_on, "meals": prefs.meals,
        "water_on": prefs.water_on, "water_times": prefs.water_times,
        "paused": bool(prefs.paused_at),
        "daily_messages": not bool(ctx.profile.get("nudge_optout")),
        **_notify_json(ctx),
    }


def _notify_json(ctx: Ctx) -> dict:
    """``notify`` (the three switches) and ``push`` (a live app device) when
    the notification gate is on for this user; nothing otherwise, so the
    app keeps the single ``daily_messages`` switch."""
    from lib import notify, push
    if not notify.enabled(ctx.user_id):
        return {}
    on_push = push.has_device(ctx.conn, ctx.user_id)
    eff = notify.effective_prefs(ctx.conn, ctx.user_id, ctx.profile, on_push)
    return {"notify": eff, "push": on_push,
            "daily_messages": bool(eff["summaries"] or eff["ideas"])}


def act_routine_set(ctx: Ctx, body: dict) -> Result:
    """Reminder switches and times (the chat's /routine card) and the
    morning / evening messages (the chat's quiet switch)."""
    from lib import routine
    from lib.database import get_profile, set_nudge_optout
    fields: dict[str, Any] = {}
    if "meals" in body:
        raw = body["meals"]
        if not isinstance(raw, list) or len(raw) > routine.MAX_MEAL_SLOTS:
            return err(400, "bad_request")
        meals = routine.normalize_meals(raw)
        if len(meals) != len(raw):
            return err(400, "bad_request")
        fields["meals"] = meals
    if "water_times" in body:
        raw = body["water_times"]
        if not isinstance(raw, list) or len(raw) > routine.MAX_WATER_SLOTS:
            return err(400, "bad_request")
        times = [routine.valid_time(x) for x in raw]
        if not all(times):
            return err(400, "bad_request")
        fields["water_times"] = times
    for key in ("meals_on", "water_on"):
        if key in body:
            if not isinstance(body[key], bool):
                return err(400, "bad_request")
            fields[key] = body[key]
    daily = body.get("daily_messages")
    if daily is not None and not isinstance(daily, bool):
        return err(400, "bad_request")
    switches = body.get("notify")
    if switches is not None:
        from lib import notify
        if (not isinstance(switches, dict) or not switches
                or any(k not in notify.SWITCHES or not isinstance(v, bool) for k, v in switches.items())):
            return err(400, "bad_request")
        if not notify.enabled(ctx.user_id):
            return err(403, "unavailable")
    if not fields and daily is None and switches is None:
        return err(400, "bad_request")
    if fields:
        if not routine.enabled(ctx.user_id):
            return err(403, "unavailable")
        prefs = routine.get(ctx.conn, ctx.user_id)
        if fields.get("meals_on") and not (fields.get("meals") or prefs.meals):
            return err(400, "bad_request", "times")
        routine.save(ctx.conn, ctx.user_id, paused_at=None, unanswered=0, **fields)
        prefs = routine.get(ctx.conn, ctx.user_id)
        if prefs.water_on and not prefs.water_times:
            routine.save(ctx.conn, ctx.user_id, water_times=routine.default_water_times(prefs.meals))
            prefs = routine.get(ctx.conn, ctx.user_id)
        routine.replan(ctx.conn, ctx.user_id, ctx.profile, prefs)
        ctx.conn.commit()
    if daily is not None:
        set_nudge_optout(ctx.conn, ctx.user_id, not daily)
        ctx.profile = get_profile(ctx.conn, ctx.user_id) or ctx.profile
        from lib import notify
        if notify.enabled(ctx.user_id):
            notify.set_prefs(ctx.conn, ctx.user_id, {"summaries": daily, "ideas": daily})
    if switches:
        from lib import notify
        notify.set_prefs(ctx.conn, ctx.user_id, switches)
    return act_routine_get(ctx, {})


def act_push_register(ctx: Ctx, body: dict) -> Result:
    """The iPhone app's Expo push token (Bearer only)."""
    from lib import push
    login_hash = ctx.user.get("login_hash")
    if not login_hash:
        return err(400, "bad_request")
    token = str(body.get("token") or "")
    platform = str(body.get("platform") or "")
    device = body.get("device") or ""
    if not push.valid_token(token) or platform not in push.PLATFORMS or not isinstance(device, str):
        return err(400, "bad_request")
    push.register(ctx.conn, ctx.user_id, token, platform, device, login_hash)
    return 200, {"ok": True}


def act_push_unregister(ctx: Ctx, body: dict) -> Result:
    from lib import push
    if not ctx.user.get("login_hash"):
        return err(400, "bad_request")
    token = str(body.get("token") or "")
    if not token or len(token) > 300:
        return err(400, "bad_request")
    push.unregister(ctx.conn, ctx.user_id, token)
    return 200, {"ok": True}


def act_notify_opened(ctx: Ctx, body: dict) -> Result:
    from lib import notify
    log_id = _positive_id(body)
    if log_id is not None:
        notify.opened(ctx.conn, ctx.user_id, log_id)
    return 200, {"ok": True}


# ------------------------------------------------- parity: training, account --

def _training_json(ctx: Ctx) -> dict:
    from lib import targets
    today = ctx.today()
    days = targets.get_days(ctx.conn, ctx.user_id)
    mark = targets.get_mark(ctx.conn, ctx.user_id, today)
    scheduled = targets.is_training_day(days, today)
    return {
        "days": sorted(days),
        "today": {"date": today, "scheduled": scheduled, "mark": mark,
                  "trained": mark if mark is not None else scheduled,
                  "from_health": mark is True and targets.mark_source(ctx.conn, ctx.user_id, today) == "health"},
        "bonus_kcal": 0 if ctx.profile.get("_protected") else targets.bonus(ctx.profile)["kcal"],
    }


def act_training_get(ctx: Ctx, body: dict) -> Result:
    return 200, _training_json(ctx)


def act_training_set(ctx: Ctx, body: dict) -> Result:
    """Same as the chat's training buttons (lib/handlers/training.py):
    ``days`` = usual weekdays, Monday = 0; ``today`` = a one-off mark."""
    from lib import targets
    from lib.database import update_profile
    from lib.handlers.training import gym_bucket
    days, today = body.get("days"), body.get("today")
    if days is None and not isinstance(today, bool):
        return err(400, "bad_request")
    if days is not None:
        if not isinstance(days, list) or len(days) > 7 or not all(
                isinstance(d, int) and not isinstance(d, bool) and d in targets.WEEKDAYS for d in days):
            return err(400, "bad_request")
        targets.set_days(ctx.conn, ctx.user_id, set(days))
        update_profile(ctx.conn, ctx.user_id, gym_per_week=gym_bucket(len(set(days))))
    if isinstance(today, bool):
        targets.set_mark(ctx.conn, ctx.user_id, ctx.today(), today)
    return 200, _training_json(ctx)


def act_account_export(ctx: Ctx, body: dict) -> Result:
    """The chat's /export as a file the app hands to the share sheet."""
    from lib import privacy
    from lib.database import consume_quota
    from lib.handlers.privacy import EXPORT_DAILY_LIMIT
    if consume_quota(ctx.conn, ctx.user_id, "privacy_export") > EXPORT_DAILY_LIMIT:
        return err(429, "daily_limit", _say(ctx, "privacy.export_quota", limit=EXPORT_DAILY_LIMIT))
    payload = privacy.export_json_bytes(privacy.export_user_data(ctx.conn, ctx.user_id))
    return 200, {"filename": f"kuswise_export_{ctx.today()}.json",
                 "json_base64": base64.b64encode(payload).decode("ascii")}


def act_account_delete(ctx: Ctx, body: dict) -> Result:
    """The chat's /delete (Apple 5.1.1(v): deletion inside the app). Needs
    ``confirm: "DELETE"``. Deletes the app logins too, so every later call
    of this phone gets 401 and the app goes back to its welcome screen."""
    from lib import privacy
    if body.get("confirm") != "DELETE":
        return err(400, "bad_request")
    done = _say(ctx, "privacy.delete_done")
    warning = _say(ctx, "privacy.delete_pending")
    counts = privacy.delete_user_data(ctx.conn, ctx.user_id)
    pending = bool(counts.get("cancel_pending"))
    text = warning if pending else done
    try:
        from lib.telegram_helpers import send_message
        send_message(ctx.user_id, text, reply_markup={"remove_keyboard": True})
    except Exception:
        pass
    return 200, {"ok": True, "cancel_pending": pending, "message": text}


# ------------------------------------- parity: health, consent, wellbeing --

CONSENT_TEXT_VERSION = "2026-12"


def _consent(ctx: Ctx) -> str:
    from lib import privacy
    status = privacy.consent_status(ctx.conn, ctx.user_id)
    if status == privacy.STATUS_GRANTED:
        return "granted"
    if status in (privacy.STATUS_DECLINED, privacy.STATUS_REVOKED):
        return "declined"
    return "none"


def _health_json(ctx: Ctx) -> dict:
    from lib import health
    from lib.database import get_health_profile
    from lib.i18n import t
    consent = _consent(ctx)
    h = (get_health_profile(ctx.conn, ctx.user_id) or {}) if consent == "granted" else {}
    return {
        "consent": consent,
        "allergens": [a for a in (h.get("allergens") or []) if a in health.ALLERGENS],
        "custom": health.custom_of(h),
        "conditions": [c for c in (h.get("conditions") or []) if c in health.CONDITIONS],
        "options": {
            "allergens": [{"id": a, "label": t(f"health.allergens.{a}", locale=ctx.lang)}
                          for a in health.ALLERGEN_IDS],
            "conditions": [{"id": c, "label": t(f"health.conditions.{c}", locale=ctx.lang)}
                           for c in health.CONDITION_IDS],
        },
    }


def act_health_get(ctx: Ctx, body: dict) -> Result:
    return 200, _health_json(ctx)


def act_health_set(ctx: Ctx, body: dict) -> Result:
    """The chat's /health lists. Special-category data: only with consent."""
    from lib import health
    from lib.database import get_health_profile, set_health_allergens, set_health_conditions, set_health_custom
    allergens, conditions, custom = body.get("allergens"), body.get("conditions"), body.get("custom")
    if allergens is None and conditions is None and custom is None:
        return err(400, "bad_request")
    for value, known in ((allergens, health.ALLERGENS), (conditions, health.CONDITIONS)):
        if value is not None and (not isinstance(value, list) or len(value) > 30
                                  or not all(isinstance(x, str) and x in known for x in value)):
            return err(400, "bad_request")
    if custom is not None and (not isinstance(custom, list) or len(custom) > health.CUSTOM_MAX
                               or not all(isinstance(x, str) and len(x) <= 200 for x in custom)):
        return err(400, "bad_request")
    if _consent(ctx) != "granted":
        return err(403, "consent_required")
    if custom is not None:
        known, own = health.clean_custom(custom)
        set_health_custom(ctx.conn, ctx.user_id, own)
        if known:
            # «Арахіс» typed by hand is the button «Арахіс».  # noqa: i18n
            if allergens is None:
                allergens = [a for a in (get_health_profile(ctx.conn, ctx.user_id) or {}).get("allergens") or []
                             if a in health.ALLERGENS]
            allergens = allergens + known
    if allergens is not None:
        set_health_allergens(ctx.conn, ctx.user_id, sorted(set(allergens)))
    if conditions is not None:
        set_health_conditions(ctx.conn, ctx.user_id, sorted(set(conditions)))
    return 200, _health_json(ctx)


def act_consent_set(ctx: Ctx, body: dict) -> Result:
    """Health-data consent: grant / decline / revoke (revoking deletes the
    health data, as the chat's /privacy does)."""
    from lib import privacy
    decision = body.get("decision")
    if decision == "grant":
        privacy.grant_health_consent(ctx.conn, ctx.user_id)
    elif decision == "decline":
        privacy.decline_health_consent(ctx.conn, ctx.user_id)
    elif decision == "revoke":
        privacy.revoke_health_consent(ctx.conn, ctx.user_id)
    else:
        return err(400, "bad_request")
    return 200, {"consent": _consent(ctx), "text_version": CONSENT_TEXT_VERSION}


def _wellbeing_options(ctx: Ctx) -> list[dict]:
    from lib import wellbeing as wb
    return [{"id": s, "label": wb.symptom_label(s, ctx.profile)} for s in wb.BUTTON_SYMPTOMS]


def act_wellbeing_day(ctx: Ctx, body: dict) -> Result:
    from lib import wellbeing as wb
    if not wb.is_enabled(ctx.user_id):
        return err(403, "unavailable")
    day = body.get("date") or ctx.today()
    if not _valid_date(day):
        return err(400, "bad_request")
    marks, logs = [], []
    if _consent(ctx) == "granted":
        logs = [dict(m, label=wb.symptom_label(m["symptom"], ctx.profile))
                for m in wb.day_marks(ctx.conn, ctx.user_id, day, ctx.profile)]
        marks = [{"symptom": s, "label": wb.symptom_label(s, ctx.profile), "count": n, "severity": None}
                 for s, n in wb.day_symptoms(ctx.conn, ctx.user_id, day, ctx.profile)]
    return 200, {"marks": marks, "logs": logs, "options": _wellbeing_options(ctx)}


def act_wellbeing_delete(ctx: Ctx, body: dict) -> Result:
    from lib import wellbeing as wb
    if not wb.is_enabled(ctx.user_id):
        return err(403, "unavailable")
    mid = body.get("id")
    if type(mid) is not int or not 0 < mid < 2**63:
        return err(400, "bad_request")
    if not wb.delete_mark(ctx.conn, ctx.user_id, mid):
        return err(404, "not_found")
    return 200, {"deleted": True}


def act_wellbeing_add(ctx: Ctx, body: dict) -> Result:
    """A wellbeing mark, as the chat's buttons / free text. A danger sign is
    answered first (see a doctor), even without consent, as in the chat.
    With ``id`` (wellbeing_edit) the saved mark is corrected instead."""
    from lib import tone as tone_mod
    from lib import wellbeing as wb
    if not wb.is_enabled(ctx.user_id):
        return err(403, "unavailable")
    symptom = body.get("symptom")
    severity = body.get("severity")
    note = body.get("note")
    if symptom not in wb.TEXT_SYMPTOMS:
        return err(400, "bad_request")
    if severity is not None and severity not in (1, 2, 3):
        return err(400, "bad_request")
    if note is not None and (not isinstance(note, str) or len(note) > wb.NOTE_MAX_CHARS):
        return err(400, "bad_request")
    note = (note or "").strip() or None
    editing = body.get("action") == "wellbeing_edit"
    mid = body.get("id")
    if editing and (type(mid) is not int or not 0 < mid < 2**63):
        return err(400, "bad_request")
    profile = tone_mod.attach(ctx.conn, dict(ctx.profile or {"user_id": ctx.user_id}))
    consent = _consent(ctx) == "granted"
    red = bool(note and wb.is_red_flag(note))
    if editing:
        from lib.telegram_helpers import html_to_plain
        saved = consent and wb.edit_mark(ctx.conn, ctx.user_id, mid, symptom, severity, note, red)
        if not saved and not red:
            return err(404, "not_found") if consent else err(403, "consent_required")
        reply = (wb.red_flag_text(profile, saved) if red else
                 tone_mod.phrase("wellbeing.note_saved", profile, symptom=wb.symptom_label(symptom, profile)))
        return 200, {"id": mid if saved else 0, "symptom": symptom, "red_flag": red, "reply": html_to_plain(reply)}
    if red:
        log_id = None
        if consent:
            log_id = wb.save_mark(ctx.conn, ctx.user_id, wb.classify(note) if symptom == "other" else symptom,
                                  meal_ids=wb.recent_meal_ids(ctx.conn, ctx.user_id), note=note,
                                  source="app", severity=severity, red_flag=True)
        from lib.telegram_helpers import html_to_plain
        return 200, {"id": int(log_id or 0), "symptom": symptom, "red_flag": True,
                     "reply": html_to_plain(wb.red_flag_text(profile, log_id is not None))}
    if not consent:
        return err(403, "consent_required")
    log_id = wb.save_mark(ctx.conn, ctx.user_id, symptom,
                          meal_ids=wb.recent_meal_ids(ctx.conn, ctx.user_id),
                          note=note, source="app", severity=severity)
    if log_id is None:
        return err(403, "consent_required")
    from lib.telegram_helpers import html_to_plain
    reply = tone_mod.phrase("wellbeing.note_saved", profile, symptom=wb.symptom_label(symptom, profile))
    return 200, {"id": int(log_id), "symptom": symptom, "red_flag": False, "reply": html_to_plain(reply)}


# ------------------------------------------------------- parity: profile --

def _body_json(ctx: Ctx) -> dict:
    from lib import energy, goals, targets
    from lib.database import get_profile, get_water_prefs
    p = get_profile(ctx.conn, ctx.user_id) or ctx.profile or {}
    water = get_water_prefs(ctx.conn, ctx.user_id) or {}
    day_t = targets.for_day(ctx.conn, ctx.user_id, p, ctx.today())
    from api.dashboard import _fiber_sugar_targets
    fiber, _sugar = _fiber_sugar_targets(p, int(day_t.get("calories") or 2000))
    water_ml = int(water.get("target_ml") or 2000)
    proj = goals.projection_for_profile(p)
    sex = {"male": "m", "female": "f"}.get(str(p.get("sex") or ""))

    def num(v):
        try:
            return None if v is None else round(float(v), 1)
        except (TypeError, ValueError):
            return None
    return {
        "manual_macros": p.get("manual_macros") if not p.get("_protected") else None,
        "timezone": p.get("tz") or "Europe/Kyiv",
        "sex": sex,
        "activity": p.get("energy_activity"),
        "manual": bool(targets.manual_macros(p)) or energy.manual(p),
        "energy": None if p.get("_protected") else energy.estimate(p),
        "age": int(p["age"]) if p.get("age") else None,
        "height_cm": int(p["height_cm"]) if p.get("height_cm") else None,
        "weight_kg": num(p.get("weight_kg")),
        "teen_mode": bool(p.get("_protected")),
        "activity_level": p.get("activity_level") if p.get("_protected") else None,
        "estimated_energy": p.get("daily_calorie_target") if p.get("_protected") else None,
        "target_weight_kg": num(p.get("target_weight_kg")),
        "weekly_delta_kg": num(p.get("weekly_delta_kg")),
        "water_ml": water_ml,
        "water_overridden": bool(water.get("target_overridden")),
        "targets": {"kcal": _int(day_t.get("calories")), "protein": _int(day_t.get("protein")),
                    "carbs": _int(day_t.get("carbs")), "fat": _int(day_t.get("fat")),
                    "fiber": 0 if p.get("_protected") else fiber, "water_ml": water_ml},
        "projection": ({"weeks": proj.weeks_to_goal, "date": proj.projected_date.isoformat()}
                       if proj.reason == "ok" and proj.projected_date else None),
    }


def act_energy_review(ctx: Ctx, body: dict) -> Result:
    from lib.energy_review import review
    if not ctx.profile.get("user_id"):
        return 200, {"status": "missing"}
    return 200, review(ctx.conn, ctx.profile)


def act_energy_decide(ctx: Ctx, body: dict) -> Result:
    from lib.energy_review import decide
    if not decide(ctx.conn, ctx.user_id, body.get("token"), body.get("decision")):
        return err(409, "expired")
    return 200, {"ok": True}


def act_profile_get(ctx: Ctx, body: dict) -> Result:
    return 200, _body_json(ctx)


def _num_in(v, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def act_profile_set(ctx: Ctx, body: dict) -> Result:
    """Body and goal details from /profile and /goals, with the same ranges
    and goal checks as the chat. ``null`` clears the target weight / pace.
    The norm is recomputed as in the chat (age and target weight feed it)."""
    from lib import targets
    from lib.database import get_profile, set_water_target, update_profile
    from lib.datehelpers import is_valid_tz
    keys = ("activity", "timezone", "sex", "age", "height_cm", "target_weight_kg", "weekly_delta_kg", "water_ml", "goal")
    fields: dict[str, Any] = {}
    p = ctx.profile or {}
    if "activity_level" in body:
        from lib.teen_energy import ACTIVITIES
        from lib.age_policy import pilot, teen
        if (not pilot(ctx.user_id) or not teen(body.get("age", p.get("age")))
                or body["activity_level"] not in ACTIVITIES):
            return err(400, "bad_request")
        fields["activity_level"] = body["activity_level"]
        if "weight_kg" in body:
            if not _num_in(body["weight_kg"], WEIGHT_MIN, WEIGHT_MAX):
                return err(400, "bad_request")
            fields["weight_kg"] = round(body["weight_kg"], 1)
    if not fields and not any(k in body for k in keys):
        return err(400, "bad_request")
    goal = p.get("goal") or "maintain"
    current = p.get("weight_kg")
    onboarding = (p.get("onboarding_step") or "") != "done"
    if onboarding and "goal" not in body and _num_in(body.get("target_weight_kg"), 30, 300) and current:
        # The app's onboarding sends no goal: it follows from the target
        # against the latest weigh-in.
        fields["goal"] = goal = goal_from_target(float(current), float(body["target_weight_kg"]))
    if "goal" in body:
        new_goal = BODY_GOALS.get(body["goal"]) if isinstance(body["goal"], str) else None
        if new_goal is None:
            return err(400, "bad_request")
        fields["goal"] = goal = new_goal
        # A target or pace on the wrong side of the new goal is dropped.
        tw, d = p.get("target_weight_kg"), p.get("weekly_delta_kg")
        if tw is not None and current is not None and (
                goal == "maintain" or (goal == "lose") != (float(tw) < float(current))):
            fields["target_weight_kg"] = None
        if d is not None and (goal == "maintain" or (goal == "lose") != (float(d) < 0)):
            fields["weekly_delta_kg"] = None
    if "timezone" in body:
        if not isinstance(body["timezone"], str) or not is_valid_tz(body["timezone"]):
            return err(400, "bad_request")
        fields["tz"] = body["timezone"]
    if "activity" in body:
        from lib import energy
        if not isinstance(body["activity"], str) or body["activity"] not in energy.ACTIVITY:
            return err(400, "bad_request")
        fields["energy_activity"] = body["activity"]
    if "sex" in body:
        if body["sex"] not in ("m", "f"):
            return err(400, "bad_request")
        fields["sex"] = "male" if body["sex"] == "m" else "female"
    if "age" in body:
        from lib.age_policy import valid
        if not valid(body["age"]):
            return err(400, "bad_request", _say(ctx, "age.prompt"))
        fields["age"] = int(body["age"])
    if "height_cm" in body:
        if not _num_in(body["height_cm"], 100, 250):
            return err(400, "bad_request")
        fields["height_cm"] = int(round(body["height_cm"]))
    if "target_weight_kg" in body:
        tw = body["target_weight_kg"]
        if tw is not None:
            if not _num_in(tw, 30, 300):
                return err(400, "bad_request")
            if current is not None and goal == "lose" and tw >= float(current):
                return err(400, "bad_request", _say(ctx, "target_weight.lose_mismatch", current=current))
            if current is not None and goal == "gain" and tw <= float(current):
                return err(400, "bad_request", _say(ctx, "target_weight.gain_mismatch", current=current))
            tw = float(tw)
        fields["target_weight_kg"] = tw
    if "weekly_delta_kg" in body:
        d = body["weekly_delta_kg"]
        if d is not None:
            if not _num_in(d, -2.0, 2.0) or abs(d) < 0.1:
                return err(400, "bad_request", _say(ctx, "goals.weekly_invalid"))
            if goal == "maintain":
                return err(400, "bad_request", _say(ctx, "goals.weekly_not_for_maintain"))
            if (goal == "lose" and d > 0) or (goal == "gain" and d < 0):
                return err(400, "bad_request", _say(ctx, "goals.weekly_wrong_sign"))
            d = float(d)
        fields["weekly_delta_kg"] = d
    water = body.get("water_ml")
    if "water_ml" in body and not _num_in(water, 1500, 4000):
        return err(400, "bad_request", _say(ctx, "profile.water_range"))
    if fields:
        update_profile(ctx.conn, ctx.user_id, **fields)
    if "water_ml" in body:
        set_water_target(ctx.conn, ctx.user_id, int(water), overridden=True)
    if fields.keys() & {"age", "height_cm", "sex", "energy_activity", "goal"}:
        fresh = get_profile(ctx.conn, ctx.user_id) or {}
        try:
            targets.recompute_norm(ctx.conn, ctx.user_id, fresh)
        except Exception as exc:
            from lib.log import error
            error("app_profile_recompute_failed", exc=exc, user_id=ctx.user_id)
            ctx.conn.rollback()
    from lib import stage_qa
    basic = body.get("finish_basic_setup") is True and stage_qa.active()
    _finish_onboarding(ctx, basic=basic)
    return 200, _body_json(ctx)


# app goal -> profile goal (profile_set)
BODY_GOALS = {"lose": "lose", "keep": "maintain", "maintain": "maintain", "gain": "gain"}
ONBOARDING_FIELDS = ("sex", "age", "height_cm", "weight_kg", "goal")
KEEP_BAND_KG = 1.0


def goal_from_target(current_kg: float, target_kg: float) -> str:
    """lose / maintain / gain: a target within 1 kg of the weight is keep."""
    if target_kg < current_kg - KEEP_BAND_KG:
        return "lose"
    if target_kg > current_kg + KEEP_BAND_KG:
        return "gain"
    return "maintain"


def _finish_onboarding(ctx: Ctx, *, basic: bool = False) -> None:
    """An explicit basic completion on staging may defer height: the norm then
    waits for it (``energy_ready`` is false). All other callers still require
    every field."""
    from lib.energy import reference
    from lib.database import get_profile, update_profile
    p = get_profile(ctx.conn, ctx.user_id) or {}
    if p.get("_protected"):
        ctx.profile = p
        return
    if (p.get("onboarding_step") != "done" and not p.get("goal")
            and p.get("weight_kg") and p.get("target_weight_kg")):
        # The weigh-in came after the target: the goal follows now.
        update_profile(ctx.conn, ctx.user_id,
                       goal=goal_from_target(float(p["weight_kg"]), float(p["target_weight_kg"])))
        p = get_profile(ctx.conn, ctx.user_id) or p
    if p.get("onboarding_step") == "done" or not all(
            p.get(f) for f in ONBOARDING_FIELDS if not (basic and f == "height_cm")):
        ctx.profile = p or ctx.profile
        return
    rec = reference(p) or 2000
    update_profile(ctx.conn, ctx.user_id, recommended_calorie_target=rec, daily_calorie_target=rec,
                   onboarding_step="done")
    ctx.profile = get_profile(ctx.conn, ctx.user_id) or p


# ------------------------------------------------- Sign in with Apple links --

def act_auth_apple_link(ctx: Ctx, body: dict) -> Result:
    """Tie an Apple ID to this Telegram account (the app's Profile screen)."""
    from lib import apple_login
    from lib.identity import is_app_only
    if not apple_login.enabled_for(ctx.user_id):
        return err(403, "unavailable")
    if is_app_only(ctx.user_id):
        return err(400, "bad_request")
    claims = apple_login.verify_identity_token(body.get("identity_token"), body.get("nonce"))
    if claims is None:
        return err(401, "unauthorized")
    keep = body.get("keep")
    if keep is not None and keep not in ("both", "telegram"):
        return err(400, "bad_request")
    # ``meals``: how many entries the person was told will be deleted.
    outcome = apple_login.link(ctx.conn, ctx.user_id, claims, keep, _int(body.get("meals")))
    if outcome == "taken":
        return err(409, "conflict", _say(ctx, "apple_login.link_taken"))
    if outcome == "conflict":
        # The app asks: join the diaries or drop the Apple one, then calls again with ``keep``.
        owner = apple_login.user_for_sub(ctx.conn, claims["sub"])
        return 409, {"ok": False, "error": "conflict", "message": _say(ctx, "apple_login.link_conflict"),
                     "can_merge": True, "apple": apple_login.meal_stats(ctx.conn, owner),
                     "telegram": apple_login.meal_stats(ctx.conn, ctx.user_id)}
    return 200, {"ok": True}


def act_auth_apple_unlink(ctx: Ctx, body: dict) -> Result:
    from lib import apple_login
    from lib.identity import is_app_only
    if not apple_login.enabled_for(ctx.user_id):
        return err(403, "unavailable")
    if is_app_only(ctx.user_id):
        return err(400, "bad_request", _say(ctx, "apple_login.unlink_only_login"))
    apple_login.unlink(ctx.conn, ctx.user_id)
    return 200, {"ok": True}


def act_auth_telegram_link(ctx: Ctx, body: dict) -> Result:
    """An Apple-only account joins a Telegram account: the code comes from
    the bot's /start ak_<challenge> button, as the Telegram login does.
    Answers a new token for the Telegram account (the old one is dead)."""
    from lib import apple_login, app_auth
    from lib.identity import is_app_only
    if ctx.via != "bearer" or not is_app_only(ctx.user_id):
        return err(400, "bad_request")
    keep = body.get("keep")
    if keep is not None and keep not in ("both", "apple", "telegram"):
        return err(400, "bad_request")
    code = str(body.get("code") or "")
    tg_user = app_auth.redeem(ctx.conn, code, str(body.get("verifier") or ""), "link")
    # Not 401: on a Bearer call that would sign the person out of the app.
    if tg_user is None or not app_auth.enabled(tg_user):
        return err(400, "bad_request", _say(ctx, "apple_login.code_invalid"))
    outcome, info = apple_login.join_telegram(ctx.conn, ctx.user_id, tg_user, keep)
    if outcome == "refused":
        return err(409, "conflict", _say(ctx, "apple_login.telegram_has_apple"))
    if outcome == "conflict":
        # The app asks which diary to keep and sends the same code once
        # more, with ``keep``.
        app_auth.reopen_link(ctx.conn, code)
        return 409, {"ok": False, "error": "conflict", "can_merge": True, **info}
    token, expires = app_auth.issue_token(ctx.conn, tg_user, str(body.get("device") or ""))
    return 200, {"token": token, "expires_at": expires.isoformat(), "joined": "moved"}


def act_iap(ctx: Ctx, body: dict) -> Result:
    from lib.storekit import action
    return action(ctx, body)


def act_mcp_access(ctx: Ctx, body: dict) -> Result:
    from lib.mcp_auth import manage
    return manage(ctx, body)


ACTIONS: dict[str, Callable[[Ctx, dict], Result]] = {
    "mcp_access": act_mcp_access,
    "iap_prepare": act_iap,
    "iap_verify": act_iap,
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
    "memory_add": act_memory_add,
    "cook_start": act_cook_start,
    "memory_dish_hide": act_memory_dish_hide,
    "memory_clear": act_memory_clear,
    "about_get": act_about_get,
    "about_set": act_about_set,
    # v2
    "meal_add": act_meal_add,
    "meal_get": act_meal_get,
    "meal_fix": act_meal_fix,
    "meal_edit": act_meal_edit,
    "meal_answer": act_meal_answer,
    "meals_saved": act_meals_saved,
    "meal_relog": act_meal_relog,
    "meal_photo": act_meal_photo,
    "ask": act_ask,
    "chat_history": act_chat_history,
    "chat_clear": act_chat_clear,
    "saved_chats": act_saved_chats,
    "chat_archive": act_chat_archive,
    "plan_get": act_plan_get,
    "plan_generate": act_plan_generate,
    "suggest_meal": act_suggest_meal,
    "routine_get": act_routine_get,
    "routine_set": act_routine_set,
    "push_register": act_push_register,
    "push_unregister": act_push_unregister,
    "notify_opened": act_notify_opened,
    # parity with the chat
    "training_get": act_training_get,
    "training_set": act_training_set,
    "account_export": act_account_export,
    "account_delete": act_account_delete,
    "health_get": act_health_get,
    "health_set": act_health_set,
    "consent_set": act_consent_set,
    "day_note_add": act_day_note_add,
    "day_note_edit": act_day_note_edit,
    "day_note_delete": act_day_note_edit,
    "wellbeing_day": act_wellbeing_day,
    "wellbeing_add": act_wellbeing_add,
    "wellbeing_edit": act_wellbeing_add,
    "wellbeing_delete": act_wellbeing_delete,
    "profile_get": act_profile_get,
    "energy_review": act_energy_review,
    "energy_decide": act_energy_decide,
    "profile_set": act_profile_set,
    "meal_confirm": act_meal_confirm,
    "auth_apple_link": act_auth_apple_link,
    "auth_apple_unlink": act_auth_apple_unlink,
    "auth_telegram_link": act_auth_telegram_link,
}


def handle(conn, user: dict, body: dict, via: str = "tma") -> Result:
    """Run one action for a verified user. Never raises.

    ``via="tma"``: the Mini App in Telegram, gated by ``app_ui``.
    ``via="bearer"``: the iPhone app's login (lib/app_auth.py), gated by
    ``app_login`` instead, so switching that flag off also ends sessions."""
    action = str(body.get("action") or "")
    fn = ACTIONS.get(action)
    if fn is None:
        return err(400, "bad_request")
    from lib.identity import is_app_only
    gate = "app_login" if via == "bearer" else FLAG
    if is_app_only(user["id"]):
        gate = "apple_login"        # an Apple-only account (lib/apple_login.py)
    if action not in ("account_export", "account_delete") and not flags.is_enabled(gate, int(user["id"])):
        return err(403, "unavailable")
    from lib.database import get_profile
    try:
        ctx = Ctx(conn, user, get_profile(conn, int(user["id"])), via)
        from lib.age_policy import needs_age, pilot, protected_profile
        if not ctx.profile and pilot(ctx.user_id):
            ctx.profile = protected_profile({"user_id": ctx.user_id})
        if needs_age(ctx.profile, ctx.user_id):
            if action == "profile_set" and "age" in body:
                from lib.database import ensure_profile_row
                from lib.age_policy import valid
                if not valid(body["age"]):
                    return err(400, "bad_request", _say(ctx, "age.prompt"))
                ensure_profile_row(conn, ctx.user_id)
            elif action not in ("me", "auth_logout", "account_export", "account_delete"):
                return err(403, "age_required", _say(ctx, "age.prompt"))
        from lib.age_policy import denied
        if denied(ctx.profile, ctx.user_id, action, body):
            return err(403, "unavailable", _say(ctx, "age.restricted"))
        if action in quota_ledger.APP_ACTIONS and flags.is_enabled("quota_ledger", ctx.user_id):
            try:
                token = quota_ledger.begin(action, body.get("operation_id"))
            except ValueError:
                return err(400, "bad_request")
            success = False
            try:
                result = fn(ctx, body)
                success = result[0] < 400
                if result[1].get("error") in ("not_food", "blur", "not_understood"):
                    left = quota_ledger.settle(conn, result[1]["error"])
                    if left is not None:
                        result[1]["photo_grace_left"] = left
                        result[1]["message"] += " " + _say(ctx, "quota.grace_left" if left else "quota.grace_end")
            except Exception:
                conn.rollback()
                raise
            finally:
                quota_ledger.finish(conn, token, success)
        elif action in app_once.ACTIONS:
            result = app_once.run(ctx, action, body, fn)
        else:
            result = fn(ctx, body)
        if result[0] < 400 and action not in ("account_delete", "auth_telegram_link") and flags.is_enabled("privacy_cmds", ctx.user_id):
            from lib.privacy import touch_activity
            try:
                touch_activity(conn, ctx.user_id)
            except Exception:
                from lib.log import error
                conn.rollback()
                error("privacy_touch_activity_failed")
        return result
    except Exception as exc:
        from lib.log import error
        error("app_api_failed", exc=exc, action=action)
        try:
            conn.rollback()
        except Exception:
            pass
        return err(500, "internal")


# Barcode, restaurant menu, report links, patterns and invites live in
# lib/app_api_more.py (it imports this module only inside its functions).
from lib import app_api_more as _more  # noqa: E402

ACTIONS.update(_more.ACTIONS)

from lib import manual_nutrition, product_labels, open_food  # noqa: E402
from lib import food_library as _food  # noqa: E402

ACTIONS.update({"food_library": _food.library, "food_save": _food.save, "food_hide": _food.hide, "food_unfavourite": _food.unfavourite,
                "food_history_hide": _food.hide_history})

ACTIONS.update({"label_read": product_labels.read, "label_save": product_labels.save, "label_log": product_labels.log,
                "food_search": open_food.matching})

ACTIONS["nutrition_targets_set"] = manual_nutrition.set_targets

from lib import apple_health as _apple_health  # noqa: E402

ACTIONS.update(_apple_health.ACTIONS)
