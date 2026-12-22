"""Stream E — "New diary" (diary_v2): rules and storage.

Everything here is behind the ``diary_v2`` flag (callers check
``enabled(user_id)``). Telegram I/O lives in ``lib/handlers/diary.py``;
this module holds the decisions so they are testable without a bot:

* purpose (N1): why the user is here, and which questions follow;
* meal type from the user's local clock (3.2);
* "fix by words" detection (N2);
* hidden calories — oil / sauce / sugar (N20);
* "when did you eat?" — late entries (N21);
* "one thing worth adding" — a gentle tip, at most once a day (N23);
* SQL for ``diary_prefs`` and the two ``meals`` columns from migration 200.

Tone (RELEASE_2_0_PLAN section 7): tips only ever suggest *adding*
something; no "bad food", no "you shouldn't", no numbers in the tip.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from lib import age_policy, flags

FLAG = "diary_v2"

# ---------- purpose (N1) ----------

# Order = button order. "why" = "understand what doesn't suit me".
PURPOSES: tuple[str, ...] = ("diary", "why", "lose", "gain", "train")
# Only these get the body questions and a calorie target.
WEIGHT_PURPOSES = frozenset({"lose", "gain", "train"})
# purpose -> user_profiles.goal (the calorie formula's input)
PURPOSE_GOAL = {"lose": "lose", "gain": "gain", "train": "maintain"}

# Profile questions per purpose, in order. "sex" and "gym" are buttons,
# the rest are numbers typed by the user.
QUESTIONS: dict[str, tuple[str, ...]] = {
    # Required only when someone chooses a goal with a numerical reference.
    "lose": ("sex", "weight", "age", "height"),
    "gain": ("sex", "weight", "age", "height"),
    "train": ("sex", "weight", "age", "height", "days"),
}
# awaiting_input_type value while a typed answer is expected.
INPUT_PREFIX = "onb_"
NUMBER_RANGES = {
    "age": (age_policy.MIN_AGE, age_policy.MAX_AGE),
    "weight": (30, 300),
    "height": (100, 250),
    "target": (30, 300),
}
# Placeholder target for users who never answer body questions: the old
# code paths (crons, /today) need a number; it is never shown to them.
PLACEHOLDER_CAL_TARGET = 2000

FIX_STATE = "meal_fix"           # awaiting_input_type while "✏️ Fix" waits
FIX_WINDOW_MIN = 30              # plain-text correction of the last meal (N2)
LATE_BATCH_MIN = 5               # several meals inside this window = catching up
TIP_MIN_KCAL = 250               # no tips under small snacks


def enabled(user_id: int | None) -> bool:
    return flags.is_enabled(FLAG, user_id)


def next_question(purpose: str | None, answered: set[str]) -> str | None:
    for q in QUESTIONS.get(purpose or "", ()):
        if q not in answered:
            return q
    return None


def answered_questions(profile: dict | None) -> set[str]:
    p = profile or {}
    done = set()
    for q, col in (("sex", "sex"), ("age", "age"), ("weight", "weight_kg"),
                   ("height", "height_cm"), ("gym", "gym_per_week"),
                   ("days", "gym_per_week"),  # stamped when the weekday picker is closed
                   ("target", "target_weight_kg")):
        if p.get(col) not in (None, ""):
            done.add(q)
    return done


def parse_number(text: str) -> float | None:
    s = (text or "").strip().lower().replace(",", ".")
    s = re.sub(r"\s*(kg|кг|cm|см|years?|років|роки|рік)\.?$", "", s)  # noqa: i18n
    try:
        return float(s)
    except ValueError:
        return None


def target_mismatch(purpose: str, weight: float | None, target: float) -> bool:
    if weight is None:
        return False
    if purpose == "lose":
        return target >= weight
    if purpose == "gain":
        return target <= weight
    return False


# ---------- meal type by local time (3.2) ----------

def meal_type_for_hour(hour: int) -> str:
    if 5 <= hour < 11:
        return "breakfast"
    if 11 <= hour < 16:
        return "lunch"
    if 16 <= hour < 22:
        return "dinner"
    return "snack"


def user_tz(profile: dict | None):
    from lib.datehelpers import user_tz as _tz
    return _tz(profile)


def local_dt(profile: dict | None, when_utc: datetime | None = None) -> datetime:
    when_utc = when_utc or datetime.now(timezone.utc)
    return when_utc.astimezone(user_tz(profile))


def parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------- "fix by words" (N2) ----------

# Phrases that correct something already logged rather than describe a
# new meal. Deliberately narrow: a false positive rewrites the last meal,
# a false negative only logs a second one the user can cancel.
_CORRECTION_RE = re.compile(
    r"(\bа не\b|\bа не\s+\d|^\s*не\s+\d|\bтам\s+(був|була|було|були)\b|\bнасправді\b"  # noqa: i18n
    r"|\bвиправ|\bзамість\b|\bпорція\s+(менша|більша|менше|більше)\b|\bне\s+було\b"  # noqa: i18n
    r"|\bactually\b|\binstead of\b|\bnot\s+\d|\bit was\b|\bthere (was|were)\b"
    r"|\b(smaller|bigger|larger) portion\b|\bno\s+\w+\s+in it\b)",
    re.IGNORECASE,
)


def looks_like_correction(text: str) -> bool:
    s = (text or "").strip()
    if not s or s.startswith("/") or len(s) > 200:
        return False
    return bool(_CORRECTION_RE.search(s))


# ---------- "when did you eat?" (N21) ----------

_PAST_RE = re.compile(
    r"(\bвранці\b|\bзранку\b|\bвчора\b|\bтому\b|\bраніше\b|\bдо цього\b"  # noqa: i18n
    r"|\bago\b|\bearlier\b|\bthis morning\b|\byesterday\b)",
    re.IGNORECASE,
)
_MEAL_WORD_RE = {
    "breakfast": re.compile(r"(сніданок|снідав|снідала|breakfast)", re.IGNORECASE),  # noqa: i18n
    "lunch": re.compile(r"(\bобід|обідав|обідала|\blunch)", re.IGNORECASE),  # noqa: i18n
    "dinner": re.compile(r"(вечер[яюі]|вечеряв|вечеряла|\bdinner|\bsupper)", re.IGNORECASE),  # noqa: i18n
}


def mentioned_meal_type(text: str | None) -> str | None:
    """breakfast / lunch / dinner named in the text, if exactly one is."""
    found = [mt for mt, rx in _MEAL_WORD_RE.items() if rx.search(text or "")]
    return found[0] if len(found) == 1 else None


# Choices for the "when?" buttons: key -> minutes ago. "earlier" opens
# the second row.
WHEN_CHOICES: dict[str, int] = {"now": 0, "30m": 30, "1h": 60}
WHEN_EARLIER: dict[str, int] = {"2h": 120, "3h": 180, "5h": 300}


def mentions_past(text: str | None, clock_meal_type: str | None = None) -> bool:
    """The text says the food was eaten earlier: an explicit time marker
    ("this morning", "2 h ago"), or a meal named that is not the one the
    clock suggests ("for breakfast" at 15:00)."""
    if not text:
        return False
    if _PAST_RE.search(text):
        return True
    named = mentioned_meal_type(text)
    return bool(named and clock_meal_type and named != clock_meal_type)


def is_late_entry(text: str | None, previous_meal_at: datetime | None,
                  now: datetime | None = None, clock_meal_type: str | None = None) -> bool:
    """True when it is worth asking when the food was eaten: the user
    wrote about the past, or is logging several meals in a row (catching
    up after the fact)."""
    if mentions_past(text, clock_meal_type):
        return True
    if previous_meal_at is not None:
        now = now or datetime.now(timezone.utc)
        return timedelta(0) <= now - previous_meal_at <= timedelta(minutes=LATE_BATCH_MIN)
    return False


def minutes_for_when(choice: str) -> int | None:
    if choice in WHEN_CHOICES:
        return WHEN_CHOICES[choice]
    return WHEN_EARLIER.get(choice)


# "Yesterday": the usual clock time of the meal type, one local day back.
_YESTERDAY_AT = {"breakfast": (8, 30), "lunch": (13, 0), "dinner": (19, 0), "snack": (16, 0)}


def eaten_for_when(choice: str, created: datetime, profile: dict | None,
                   meal_type: str | None = None) -> datetime | None:
    """When the food was eaten for a "when?" answer; None = unknown choice."""
    if choice == "yday":
        local = local_dt(profile, created) - timedelta(days=1)
        h, m = _YESTERDAY_AT.get(meal_type or "", (19, 0))
        return local.replace(hour=h, minute=m, second=0, microsecond=0)
    minutes = minutes_for_when(choice)
    if minutes is None:
        return None
    return created - timedelta(minutes=minutes)


def move_to_eaten_day(conn, meal: dict, user_id: int, profile: dict | None,
                      eaten: datetime) -> str:
    """Set eaten_at and the meal type, and move the meal to the local day it
    was eaten on, re-summing both days (audit 2026-12-19: 00:40 "3 h ago" and
    "yesterday evening" stayed on today). Returns the meal's date."""
    from lib.database import recalc_daily_log
    local = local_dt(profile, eaten)
    new_date = local.date().isoformat()
    old_date = str(meal.get("date") or "")[:10]
    set_meal_meta(conn, int(meal["id"]), user_id, eaten_at=eaten.isoformat(),
                  meal_type=meal_type_for_hour(local.hour))
    if old_date and new_date != old_date:
        set_meal_date(conn, int(meal["id"]), user_id, new_date)
        recalc_daily_log(conn, user_id, old_date)
        recalc_daily_log(conn, user_id, new_date)
    return new_date or old_date


def set_meal_date(conn, meal_id: int, user_id: int, day: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE meals SET date = %s WHERE id = %s AND user_id = %s",
                    (day, meal_id, user_id))
    conn.commit()


# ---------- hidden calories (N20) ----------

_COOKED_RE = re.compile(
    r"(fried|fry|sauté|saute|stir|roast|pan|salad|pasta|noodle|risotto|pilaf|plov|curry|stew"
    r"|omelet|scrambled|pancake|fritter|cutlet|schnitzel|potato|porridge|oatmeal|coffee|tea"
    r"|смаж|жарен|салат|паст|макарон|локшин|плов|рагу|омлет|яєчн|млинц|деруни|сирник"  # noqa: i18n
    r"|котлет|відбивн|картопл|каша|вівсян|кава|чай|піджар)",  # noqa: i18n
    re.IGNORECASE,
)
_ADDED_RE = {
    "oil": re.compile(r"(oil|butter|ghee|lard|олі|олія|масл|вершков|смалец|сало)", re.IGNORECASE),  # noqa: i18n
    "sauce": re.compile(r"(sauce|mayo|mayonnaise|ketchup|dressing|pesto|соус|майонез|кетчуп"  # noqa: i18n
                        r"|заправк|песто|сметан)", re.IGNORECASE),  # noqa: i18n
    "sugar": re.compile(r"(sugar|honey|syrup|jam|цукор|цукру|мед|сироп|варення|джем)", re.IGNORECASE),  # noqa: i18n
}
# A typical "forgot to mention" amount (not a maximum). Values per USDA:
# 1 tbsp sunflower oil 13.6 g ≈ 120 kcal; we take 10 g (a light pour);
# mayo-type sauce 15 g ≈ 100 kcal; 2 tsp sugar 8 g ≈ 32 kcal.
HIDDEN_ADDONS: dict[str, dict[str, float]] = {
    "oil":   {"grams": 10, "calories": 90, "protein_g": 0, "carbs_g": 0, "fat_g": 10, "sugar_g": 0},
    "sauce": {"grams": 15, "calories": 100, "protein_g": 0, "carbs_g": 1, "fat_g": 11, "sugar_g": 1},
    "sugar": {"grams": 8, "calories": 32, "protein_g": 0, "carbs_g": 8, "fat_g": 0, "sugar_g": 8},
}
_ADDON_LABEL = {"oil": "diary_e.hc_ing_oil", "sauce": "diary_e.hc_ing_sauce",
                "sugar": "diary_e.hc_ing_sugar"}


def _analysis_text(analysis: dict) -> str:
    parts = [str(analysis.get("dish_name") or ""), str(analysis.get("description") or "")]
    for ing in analysis.get("ingredients") or []:
        if isinstance(ing, dict):
            parts.append(str(ing.get("name") or ""))
    return " ".join(parts)


def hidden_calories_likely(analysis: dict) -> bool:
    """Fried / mixed / dressed food where none of oil, sauce or sugar is
    among the recognised ingredients — the main source of under-counting
    (FatShot; SnapCalorie's weak spot)."""
    text = _analysis_text(analysis or {})
    if not _COOKED_RE.search(text):
        return False
    return not any(rx.search(text) for rx in _ADDED_RE.values())


def apply_addon(analysis: dict, kind: str, locale: str = "uk") -> dict:
    """Return a copy of ``analysis`` with one hidden-calorie ingredient
    added and the totals updated."""
    from lib.i18n import t
    add = HIDDEN_ADDONS[kind]
    out = json.loads(json.dumps(analysis or {}))
    ings = list(out.get("ingredients") or [])
    ings.append({
        "name": t(_ADDON_LABEL[kind], locale=locale),
        "estimated_grams": add["grams"],
        "estimated_calories": add["calories"],
        # What it put on top: a picked alternative keeps it (openai_vision).
        "added": {k: float(add.get(k) or 0) for k in ("calories", "protein_g", "carbs_g", "fat_g", "sugar_g")},
    })
    out["ingredients"] = ings
    nut = dict(out.get("nutrition") or {})
    for key in ("calories", "protein_g", "carbs_g", "fat_g", "sugar_g"):
        nut[key] = round(float(nut.get(key) or 0) + add[key], 1)
    out["nutrition"] = nut
    out["hc_done"] = True
    return out


def _lock_meal(conn, meal_id: int, user_id: int) -> bool:
    """Lock the meal row until the next commit; False when it is gone."""
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM meals WHERE id = %s AND user_id = %s FOR UPDATE", (meal_id, user_id))
        return cur.fetchone() is not None


def add_addon_once(conn, meal_id: int, user_id: int, kind: str, locale: str = "uk") -> dict | None:
    """The hidden-calorie answer on a saved meal, applied at most once: the
    meal row is locked while it is read and written, so a double tap or an
    app retry adds nothing more. The new analysis, or None when the meal
    already had one (or is gone)."""
    meal = get_meal(conn, meal_id, user_id) if _lock_meal(conn, meal_id, user_id) else None  # still locked
    analysis = analysis_of_meal(meal) if meal else {}
    if not meal or analysis.get("hc_done"):
        if conn is not None:
            conn.rollback()
        return None
    new = apply_addon(analysis, kind, locale)
    update_meal_analysis(conn, meal_id, user_id, new)  # commits, releasing the lock
    return new


# ---------- "one thing worth adding" (N23) ----------

_VEG_RE = re.compile(
    r"(salad|vegetable|tomato|cucumber|pepper|carrot|cabbage|broccoli|spinach|greens|lettuce"
    r"|onion|beet|zucchini|herb|fruit|apple|banana|berr|orange"
    r"|салат|овоч|помідор|томат|огір|перец|морк|капуст|брокол|шпинат|зелен|цибул|буряк"  # noqa: i18n
    r"|кабач|кріп|петрушк|фрукт|яблук|банан|ягід|ягод|апельсин)",  # noqa: i18n
    re.IGNORECASE,
)


def pick_tip(analysis: dict, meal_type: str | None = None) -> str | None:
    """One gentle "add this" suggestion for a meal, as an i18n key, or
    None when the meal already has what we would suggest. Priority:
    protein, then vegetables, then fibre."""
    nut = (analysis or {}).get("nutrition") or {}
    kcal = float(nut.get("calories") or 0)
    if kcal < TIP_MIN_KCAL:
        return None
    protein = float(nut.get("protein_g") or 0)
    fiber = float(nut.get("fiber_g") or 0)
    has_veg = bool(_VEG_RE.search(_analysis_text(analysis or {})))
    if protein < 15:
        return "diary_e.tip_protein_breakfast" if meal_type == "breakfast" else "diary_e.tip_protein"
    if not has_veg:
        return "diary_e.tip_veg"
    if fiber < 4:
        return "diary_e.tip_fiber"
    return None


# ---------- storage ----------

_PREF_FIELDS = ("purpose", "stage", "fix_meal_id", "fix_set_at", "hidden_cal_off",
                "last_tip_date", "goals")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_prefs(conn, user_id: int) -> dict:
    """``diary_prefs`` row as a dict ({} when there is none)."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(_PREF_FIELDS)} FROM diary_prefs WHERE user_id = %s",
            (user_id,),
        )
        row = cur.fetchone()
    return dict(zip(_PREF_FIELDS, row)) if row else {}


def set_prefs(conn, user_id: int, **fields) -> None:
    fields = {k: v for k, v in fields.items() if k in _PREF_FIELDS}
    if "purpose" in fields:
        fields.setdefault("goals", None)  # A single choice in the bot replaces previous selections.
    if not fields:
        return
    now = _now_iso()
    cols = ", ".join(fields)
    marks = ", ".join(["%s"] * len(fields))
    updates = ", ".join(f"{k} = EXCLUDED.{k}" for k in fields)
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO diary_prefs (user_id, {cols}, created_at, updated_at) "
            f"VALUES (%s, {marks}, %s, %s) "
            f"ON CONFLICT (user_id) DO UPDATE SET {updates}, updated_at = EXCLUDED.updated_at",
            [user_id, *fields.values(), now, now],
        )
    conn.commit()


def purpose_of(prefs: dict | None, profile: dict | None) -> str | None:
    """The user's purpose. Users onboarded before diary_v2 have none
    stored but answered the weight questions: treat them as weight users."""
    p = (prefs or {}).get("purpose")
    if p in PURPOSES:
        return p
    if (prefs or {}).get("stage"):
        return None  # a v2 user who has not answered yet
    goal = (profile or {}).get("goal")
    return goal if goal in ("lose", "gain") else ("train" if goal == "maintain" else None)


def shows_calorie_target(prefs: dict | None, profile: dict | None) -> bool:
    """As the app does: for a weight or training goal, or with own macros."""
    from lib import targets
    return purpose_of(prefs, profile) in WEIGHT_PURPOSES or bool(targets.manual_macros(profile))


def norm_hidden(conn, user_id: int, profile: dict | None) -> bool:
    """No calorie norm on any screen: the goal is only to keep a diary, or
    there is nothing to calculate it from yet."""
    from lib import energy
    return not energy.ready(profile or {}) or enabled(user_id) and not shows_calorie_target(get_prefs(conn, user_id), profile)


def set_meal_meta(conn, meal_id: int, user_id: int, *, eaten_at: str | None = None,
                  card_message_id: int | None = None, meal_type: str | None = None,
                  commit: bool = True) -> None:
    sets, vals = [], []
    if eaten_at is not None:
        sets.append("eaten_at = %s")
        vals.append(eaten_at)
    if card_message_id is not None:
        sets.append("card_message_id = %s")
        vals.append(card_message_id)
    if meal_type is not None:
        sets.append("meal_type = %s")
        vals.append(meal_type)
    if not sets:
        return
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE meals SET {', '.join(sets)} WHERE id = %s AND user_id = %s",
            [*vals, meal_id, user_id],
        )
    if commit:
        conn.commit()


def update_meal_analysis(conn, meal_id: int, user_id: int, analysis: dict,
                         raw: str | None = None) -> None:
    """Rewrite a saved meal from a corrected analysis (same id, so the
    card's buttons and other streams' references stay valid)."""
    nut = analysis.get("nutrition") or {}
    raw_json = raw if raw is not None else json.dumps(analysis, ensure_ascii=False)
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE meals SET description = %s, ingredients = %s,
                   allergen_warnings = %s, crohn_warnings = %s,
                   calories = %s, protein_g = %s, carbs_g = %s, fat_g = %s,
                   fiber_g = %s, sugar_g = %s, ai_raw_response = %s
               WHERE id = %s AND user_id = %s""",
            (
                analysis.get("description") or analysis.get("dish_name", ""),
                json.dumps(analysis.get("ingredients", []), ensure_ascii=False),
                json.dumps(analysis.get("allergen_flags", []), ensure_ascii=False),
                json.dumps(analysis.get("crohn_flags", []), ensure_ascii=False),
                float(nut.get("calories", 0) or 0),
                float(nut.get("protein_g", 0) or 0),
                float(nut.get("carbs_g", 0) or 0),
                float(nut.get("fat_g", 0) or 0),
                float(nut.get("fiber_g", 0) or 0),
                float(nut.get("sugar_g", 0) or 0),
                raw_json,
                meal_id, user_id,
            ),
        )
    conn.commit()


_MEAL_COLS = ("id", "user_id", "meal_type", "description", "ingredients", "allergen_warnings",
              "crohn_warnings", "calories", "protein_g", "carbs_g", "fat_g", "fiber_g",
              "sugar_g", "photo_file_id", "ai_raw_response", "is_favorite", "date",
              "created_at", "eaten_at", "card_message_id")


def get_meal(conn, meal_id: int, user_id: int) -> dict | None:
    """A meal with the diary_v2 columns (``eaten_at``, ``card_message_id``)
    that ``database.get_meal_by_id`` does not select."""
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT {', '.join(_MEAL_COLS)} FROM meals WHERE id = %s AND user_id = %s",
            (meal_id, user_id),
        )
        row = cur.fetchone()
    if not row:
        return None
    meal = dict(zip(_MEAL_COLS, row))
    for key in ("ingredients", "allergen_warnings", "crohn_warnings"):
        try:
            meal[key] = json.loads(meal.get(key) or "[]")
        except (TypeError, ValueError):
            meal[key] = []
    for key in ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g"):
        meal[key] = meal.get(key) or 0
    return meal


def meal_id_by_card(conn, user_id: int, message_id: int) -> int | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id FROM meals WHERE user_id = %s AND card_message_id = %s "
            "ORDER BY id DESC LIMIT 1",
            (user_id, message_id),
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def last_meal(conn, user_id: int) -> dict | None:
    """id and created_at of the user's newest meal."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, created_at FROM meals WHERE user_id = %s ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
    return {"id": int(row[0]), "created_at": row[1]} if row else None


def count_meals(conn, user_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM meals WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
    return int(row[0]) if row else 0


_LOGGED = ("calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g")


def analysis_of_meal(meal: dict) -> dict:
    """The analysis dict behind a saved meal (raw model JSON when it has
    ingredients, else rebuilt from columns). The columns hold what was
    logged, so they win: a draft edited before saving used to keep the
    model's first numbers in the raw JSON."""
    raw = meal.get("ai_raw_response") or ""
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and isinstance(parsed.get("nutrition"), dict) and parsed["nutrition"]:
                parsed["nutrition"].update({k: meal[k] for k in _LOGGED if meal.get(k) is not None})
                if isinstance(meal.get("ingredients"), list) and meal["ingredients"]:
                    parsed["ingredients"] = meal["ingredients"]
                return parsed
        except (TypeError, ValueError):
            pass
    return {
        "dish_name": meal.get("description") or "",
        "description": meal.get("description") or "",
        "ingredients": meal.get("ingredients") or [],
        "nutrition": {k: meal.get(k) or 0 for k in _LOGGED},
        "allergen_flags": meal.get("allergen_warnings") or [],
        "crohn_flags": meal.get("crohn_warnings") or [],
    }


def is_food(analysis: dict | None) -> bool:
    """False for "this is not food" answers (a greeting typed as a meal,
    a photo of a cat): no calories and no ingredients."""
    if not isinstance(analysis, dict):
        return False
    nut = analysis.get("nutrition") or {}
    try:
        kcal = float(nut.get("calories") or 0)
    except (TypeError, ValueError):
        kcal = 0.0
    return kcal > 0 or bool(analysis.get("ingredients"))
