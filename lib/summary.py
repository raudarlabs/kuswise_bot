"""Text of the evening summary (the AI end-of-day note) and the day score.

Ownership (WORKSTREAMS.md): the *schedule* — who gets a summary and when —
belongs to ``api/cron_daily_summary.py`` (stream B). The *content* lives
here (stream I).

Two versions:

* ``insights`` flag off for the user: the pre-2.0 AI note, unchanged.
* ``insights`` on (RELEASE_2_0_PLAN N9, 4.6, N26):

  1. **Day score 0-100** (``day_score``). A transparent sum of components,
     each shown with its points: variety, protein, fiber, water (only for
     users who log water), regularity, and calories *only* for users whose
     purpose is about weight. A user who "just keeps a diary" is never
     scored on calories.
  2. **Yesterday's tip** (N26): the tip of the previous summary is stored
     (``insight_tips``) together with the component it aimed at; today we
     check that component's numbers and say gently whether it worked.
  3. **Day review** (Premium, 4.6): an AI note "why this score and what to
     try tomorrow", one quota unit (``insight``). The free tier gets the
     score, the yesterday line and a rule-based tip, with no model call.
     While the ``billing`` flag is off for the user nothing can be bought,
     so everyone gets the full version (same rule as the memory window).

Extension point: every provider registered on ``summary.sections``
(``lib/hooks.py``) is called with ``(user_id, day, profile)`` and may return
a text block; non-empty blocks are appended at the end, separated by a
blank line. Providers are isolated: one that raises is logged and skipped.
"""
from __future__ import annotations

import html
import importlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from lib import billing, flags
from lib import hooks
from lib import i18n as i18n_mod
from lib.config import language_for_locale, macro_gram_targets
from lib.database import get_log_for_date, get_meals_for_day
from lib.log import error
from lib.openai_nutrition import generate_daily_summary

FLAG = "insights"
QUOTA_ACTION = "insight"

# Modules expected to register ``summary.sections`` providers, with the
# feature flag that gates them. Imported lazily (and only while the flag is
# not fully off) so a provider registers itself before the point is called.
# A module that does not exist yet (its stream is not merged) is skipped.
# Stream I's own blocks (score, review) need the DB connection and are
# built directly in ``build_daily_summary``, not through the hook.
SECTION_PROVIDER_MODULES: tuple[tuple[str, str], ...] = (
    ("lib.wellbeing", "wellbeing"),   # stream F: wellbeing check-in line
)

_loaded_providers = False


def _load_section_providers() -> None:
    global _loaded_providers
    if _loaded_providers:
        return
    _loaded_providers = True
    for module_name, flag in SECTION_PROVIDER_MODULES:
        try:
            if flags.mode(flag) == "off":
                continue
            importlib.import_module(module_name)
        except ModuleNotFoundError:
            continue
        except Exception as exc:  # a broken provider must not kill the summary
            try:
                error("summary_provider_import_failed", exc=exc, module=module_name)
            except Exception:
                pass


def extra_sections(user_id: int, day: str, profile: dict) -> list[str]:
    """Text blocks contributed by ``summary.sections`` providers."""
    _load_section_providers()
    blocks = hooks.collect("summary.sections", user_id, day, profile)
    return [b.strip() for b in blocks if isinstance(b, str) and b.strip()]


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

def enabled(user_id: int | None) -> bool:
    return flags.is_enabled(FLAG, user_id)


def full_access(conn, user_id: int) -> bool:
    """Premium parts (day review, full weekly review, patterns, long
    reports). While billing is off for the user nothing can be bought, so
    the full version is shown."""
    if not flags.is_enabled("billing", user_id):
        return True
    return billing.is_premium(conn, user_id)


def _t(key: str, locale: str, **kw) -> str:
    return i18n_mod.t(f"insights_i.{key}", locale=locale, **kw)


def purpose_of(conn, user_id: int, profile: dict | None) -> str | None:
    """Stream E's purpose (diary / why / lose / gain / train)."""
    try:
        from lib import diary
        return diary.purpose_of(diary.get_prefs(conn, user_id), profile)
    except Exception as exc:
        error("insights_purpose_failed", exc=exc, user_id=user_id)
        try:
            conn.rollback()
        except Exception:
            pass
        goal = (profile or {}).get("goal")
        return goal if goal in ("lose", "gain") else None


def weight_purpose(purpose: str | None) -> bool:
    return purpose in ("lose", "gain", "train")


def hide_numbers(conn, profile: dict | None) -> bool:
    """Stream F's "no numbers" tone (N25), when it is merged."""
    try:
        mod = importlib.import_module("lib.tone")
    except Exception:
        return False
    fn = getattr(mod, "hide_numbers", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(profile, conn))
    except Exception:
        return False


def tone_voice(conn, profile: dict | None) -> str:
    """Stream F's tone instruction for prompts, when it is merged."""
    try:
        mod = importlib.import_module("lib.tone")
        fn = getattr(mod, "voice", None)
        return str(fn(profile, conn) or "") if callable(fn) else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Day score (N9) — pure
# ---------------------------------------------------------------------------

# Points per component. The weight set adds calories; the plain set (diary,
# wellbeing purposes) never scores calories. Water drops out for users who
# do not log water, the total is rescaled to 100.
POINTS_PLAIN: dict[str, int] = {
    "variety": 20, "protein": 20, "fiber": 20, "water": 20, "regularity": 20,
}
POINTS_WEIGHT: dict[str, int] = {
    "variety": 15, "protein": 20, "fiber": 15, "water": 15, "regularity": 15, "calories": 20,
}
# Components a tip may aim at: all of them suggest *adding* something.
TIP_FOCUSES: tuple[str, ...] = ("protein", "fiber", "variety", "water", "regularity")

VARIETY_FULL = 10          # different foods in a day for full points
FIBER_TARGET_G = 25        # WHO: at least 25 g a day
REGULAR_FULL = 3           # eating occasions
OCCASION_GAP_MIN = 90      # meals closer than this are one occasion
PROTEIN_G_PER_KG = 1.2
PROTEIN_DEFAULT_G = 60
PROTEIN_MIN_G = 50
CAL_TOLERANCE = 0.10       # within ±10 % of the target = full points
CAL_ZERO_AT = 0.50         # ±50 % = no points
KEEP_RATIO = 0.9           # every component this good -> "keep it up"

BANDS: tuple[tuple[int, str], ...] = ((80, "great"), (60, "good"), (40, "ok"), (0, "start"))


@dataclass
class DayData:
    day: str
    meals: list[dict] = field(default_factory=list)
    water_ml: int = 0


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def meal_time(meal: dict) -> datetime | None:
    return parse_time(meal.get("eaten_at")) or parse_time(meal.get("created_at"))


_PAREN_RE = re.compile(r"\([^)]*\)")


def ingredient_names(meal: dict) -> list[str]:
    """Normalised food names of one meal: the ingredient list from the
    analysis (dicts with ``name`` or plain strings), else the description."""
    raw = meal.get("ingredients")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raw = []
    names: list[str] = []
    for item in raw or []:
        name = item.get("name") if isinstance(item, dict) else item
        if not isinstance(name, str):
            continue
        name = " ".join(_PAREN_RE.sub(" ", name).lower().split()).strip(" .,;:-")[:40]
        if len(name) >= 2 and name not in names:
            names.append(name)
    if not names:
        desc = " ".join(str(meal.get("description") or "").lower().split())[:40]
        if desc:
            names.append(desc)
    return names


def eating_occasions(meals: list[dict]) -> int:
    """Meals closer than ``OCCASION_GAP_MIN`` minutes count as one."""
    times = sorted(t for t in (meal_time(m) for m in meals) if t is not None)
    if len(times) < len(meals) or not times:
        return len(meals)
    n, last = 1, times[0]
    for t in times[1:]:
        if (t - last).total_seconds() >= OCCASION_GAP_MIN * 60:
            n += 1
        last = t
    return n


def protein_target(profile: dict | None, weight_goal: bool) -> int:
    p = profile or {}
    # The same protein the card and the app show (audit 2026-12-19: the
    # score used a 30/40/30 split and told users to add protein they had).
    if p.get("daily_calorie_target") or (p.get("weight_kg") and p.get("goal")):
        from lib import targets
        return int(targets.macros_for(p)["protein"])
    try:
        kg = float(p.get("weight_kg") or 0)
    except (TypeError, ValueError):
        kg = 0
    if kg > 0:
        return max(PROTEIN_MIN_G, round(kg * PROTEIN_G_PER_KG))
    return PROTEIN_DEFAULT_G


def _calorie_ratio(kcal: float, target: float) -> float:
    if target <= 0:
        return 1.0
    dev = abs(kcal / target - 1)
    if dev <= CAL_TOLERANCE:
        return 1.0
    return max(0.0, 1 - (dev - CAL_TOLERANCE) / (CAL_ZERO_AT - CAL_TOLERANCE))


def day_score(data: DayData, profile: dict | None, *, weight_goal: bool,
              water_tracked: bool, water_target: int = 2000,
              no_numbers: bool = False) -> dict | None:
    """Score one day. ``None`` when nothing is logged.

    Returns ``{"score", "parts": [{key, points, max, ratio, value, target}],
    "focus", "excluded"}``. ``focus`` is the weakest component a tip can aim
    at, or ``keep`` when every one is good.
    """
    meals = data.meals or []
    if not meals:
        return None
    weights = dict(POINTS_WEIGHT if weight_goal and not no_numbers else POINTS_PLAIN)
    excluded: list[str] = []
    if not water_tracked:
        weights.pop("water", None)
        excluded.append("water")

    foods: list[str] = []
    for m in meals:
        for n in ingredient_names(m):
            if n not in foods:
                foods.append(n)
    protein = sum(float(m.get("protein_g") or 0) for m in meals)
    fiber = sum(float(m.get("fiber_g") or 0) for m in meals)
    kcal = sum(float(m.get("calories") or 0) for m in meals)
    p_target = protein_target(profile, weight_goal)
    cal_target = float((profile or {}).get("daily_calorie_target") or 0)
    occasions = eating_occasions(meals)

    measures = {
        "variety": (min(1.0, len(foods) / VARIETY_FULL), len(foods), VARIETY_FULL),
        "protein": (min(1.0, protein / p_target), round(protein), p_target),
        "fiber": (min(1.0, fiber / FIBER_TARGET_G), round(fiber), FIBER_TARGET_G),
        "water": (min(1.0, data.water_ml / water_target) if water_target else 0.0,
                  int(data.water_ml), int(water_target)),
        "regularity": (min(1.0, occasions / REGULAR_FULL), occasions, REGULAR_FULL),
        "calories": (_calorie_ratio(kcal, cal_target), round(kcal), round(cal_target)),
    }
    parts = []
    for key, max_pts in weights.items():
        ratio, value, target = measures[key]
        parts.append({"key": key, "max": max_pts, "ratio": round(ratio, 3),
                      "points": round(max_pts * ratio), "value": value, "target": target})
    total_max = sum(p["max"] for p in parts)
    score = round(100 * sum(p["max"] * p["ratio"] for p in parts) / total_max) if total_max else 0
    candidates = [p for p in parts if p["key"] in TIP_FOCUSES]
    weakest = min(candidates, key=lambda p: (p["ratio"], TIP_FOCUSES.index(p["key"])), default=None)
    focus = "keep" if weakest is None or weakest["ratio"] >= KEEP_RATIO else weakest["key"]
    return {"score": max(0, min(100, score)), "parts": parts, "focus": focus,
            "excluded": excluded}


def band(score: int) -> str:
    for floor, name in BANDS:
        if score >= floor:
            return name
    return "start"


def part_ratio(result: dict | None, key: str) -> float | None:
    for p in (result or {}).get("parts", []):
        if p["key"] == key:
            return float(p["ratio"])
    return None


def tip_worked(focus: str, today: dict | None, yesterday_ratio: float | None,
               yesterday_score: int | None = None) -> bool | None:
    """Did the user follow yesterday's tip? ``None`` = can't tell (no data
    today, or the component is not scored)."""
    if not today:
        return None
    if focus == "keep":
        return today["score"] >= max(60, (yesterday_score or 0) - 10)
    r = part_ratio(today, focus)
    if r is None:
        return None
    return r >= 0.8 or (yesterday_ratio is not None and r >= yesterday_ratio + 0.15)


def tip_text(focus: str, locale: str, day: str) -> str:
    """Rule-based tip for ``focus``; two wordings, alternating by day."""
    try:
        variant = 1 + date.fromisoformat(day).toordinal() % 2
    except ValueError:
        variant = 1
    return _t(f"tip_{focus}_{variant}", locale)


# ---------------------------------------------------------------------------
# Data access (module-level so tests can replace them)
# ---------------------------------------------------------------------------

def load_meals(conn, user_id: int, d_from: str, d_to: str) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT date, meal_type, description, ingredients, calories, protein_g,
                      carbs_g, fat_g, fiber_g, created_at, eaten_at, id, photo_file_id
               FROM meals WHERE user_id = %s AND date >= %s AND date <= %s
               ORDER BY date ASC, id ASC""",
            (user_id, d_from, d_to),
        )
        rows = cur.fetchall() or []
    return [{
        "date": r[0], "meal_type": r[1], "description": r[2], "ingredients": r[3],
        "calories": r[4] or 0, "protein_g": r[5] or 0, "carbs_g": r[6] or 0,
        "fat_g": r[7] or 0, "fiber_g": r[8] or 0, "created_at": r[9], "eaten_at": r[10],
        "id": r[11], "photo_file_id": r[12],
    } for r in rows]


def _history_tools(conn, user_id: int, today: date, imported: bool = True):
    from lib.memory import HistoryTools
    return HistoryTools(conn, user_id, today, None, imported_weights=imported)


def water_by_day(conn, user_id: int, d_from: str, d_to: str) -> dict[str, int]:
    """ml per user-local day (stream H's ``water_log`` query)."""
    tools = _history_tools(conn, user_id, date.fromisoformat(d_to))
    reply = tools.run("water_log", {"date_from": d_from, "date_to": d_to}) or {}
    return {str(d["date"]): int(d.get("ml") or 0) for d in reply.get("days") or []}


def weights_between(conn, user_id: int, d_from: str, d_to: str, imported: bool = True) -> list[dict]:
    """``[{date, kg}]`` (stream H's ``weight_log`` query). ``imported=False``
    leaves out Apple Health: for messages that the bot sends on its own."""
    tools = _history_tools(conn, user_id, date.fromisoformat(d_to), imported)
    reply = tools.run("weight_log", {"date_from": d_from, "date_to": d_to}) or {}
    return list(reply.get("entries") or [])


def water_target(conn, user_id: int) -> int:
    try:
        from lib.database import get_water_target
        return int(get_water_target(conn, user_id) or 2000)
    except Exception:
        return 2000


WATER_LOOKBACK_DAYS = 14


def load_days(conn, user_id: int, d_from: date, d_to: date) -> tuple[dict[str, DayData], bool]:
    """Per-day data from ``d_from`` to ``d_to`` plus "does the user log
    water" (any water in the range or the 14 days before it)."""
    meals = load_meals(conn, user_id, d_from.isoformat(), d_to.isoformat())
    w_from = min(d_from, d_to - timedelta(days=WATER_LOOKBACK_DAYS - 1))
    water = water_by_day(conn, user_id, w_from.isoformat(), d_to.isoformat())
    days: dict[str, DayData] = {}
    d = d_from
    while d <= d_to:
        key = d.isoformat()
        days[key] = DayData(day=key, water_ml=water.get(key, 0))
        d += timedelta(days=1)
    for m in meals:
        if m["date"] in days:
            days[m["date"]].meals.append(m)
    return days, any(v > 0 for v in water.values())


def score_days(conn, user_id: int, profile: dict | None, d_from: date, d_to: date,
               weight_goal: bool, no_numbers: bool = False) -> dict[str, dict | None]:
    days, tracked = load_days(conn, user_id, d_from, d_to)
    target = water_target(conn, user_id)
    from lib import targets as targets_mod   # training days carry a higher norm
    profiles = targets_mod.profiles_by_day(conn, user_id, profile, days.keys())
    return {k: day_score(v, profiles.get(k, profile), weight_goal=weight_goal, water_tracked=tracked,
                         water_target=target, no_numbers=no_numbers)
            for k, v in days.items()}


# ---------- insight_tips ----------

def yesterday_tip(conn, user_id: int, day: str) -> dict | None:
    """The tip of the day before ``day`` — only if that summary was sent."""
    prev = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    with conn.cursor() as cur:
        cur.execute(
            """SELECT t.focus, t.tip, t.ratio, t.score FROM insight_tips t
               JOIN daily_logs dl ON dl.user_id = t.user_id AND dl.date = t.day
               WHERE t.user_id = %s AND t.day = %s AND dl.summary_sent = 1""",
            (user_id, prev),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {"focus": row[0], "tip": row[1], "ratio": row[2], "score": row[3], "day": prev}


def save_tip(conn, user_id: int, day: str, focus: str, tip: str,
             ratio: float | None, score: int | None) -> None:
    """Upsert: the cron retries a failed send in the same window."""
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO insight_tips (user_id, day, focus, tip, ratio, score)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, day) DO UPDATE SET
                   focus = EXCLUDED.focus, tip = EXCLUDED.tip,
                   ratio = EXCLUDED.ratio, score = EXCLUDED.score,
                   created_at = NOW()""",
            (user_id, day, focus, tip[:300], ratio, score),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Text blocks
# ---------------------------------------------------------------------------

def score_block(result: dict, locale: str, no_numbers: bool = False) -> str:
    name = _t(f"band_{band(result['score'])}", locale)
    if no_numbers:
        return _t("score_line_nonum", locale, band=name)
    lines = [_t("score_line", locale, score=result["score"], band=name)]
    for p in result["parts"]:
        lines.append(_t(f"part_{p['key']}", locale, points=p["points"], max=p["max"],
                        value=p["value"], target=p["target"]))
    if "water" in result.get("excluded", []):
        lines.append(_t("water_not_counted", locale))
    return "\n".join(lines)


def yesterday_line(prev: dict | None, today: dict | None, locale: str) -> str | None:
    if not prev:
        return None
    worked = tip_worked(prev["focus"], today, prev.get("ratio"), prev.get("score"))
    if worked is None:
        return None
    tip = html.escape(str(prev["tip"] or ""), quote=False)
    return _t("yesterday_ok" if worked else "yesterday_retry", locale, tip=tip)


_BANNED_RE = re.compile(
    r"(зрив|не можна|шкідлив|погана їжа|погану їжу|заборонен|"  # noqa: i18n
    r"\bcheat|forbidden|bad food|junk|guilt)",
    re.IGNORECASE,
)


def safe_ai_text(text: str | None) -> bool:
    """RELEASE_2_0_PLAN §7: no shaming words, no diagnoses."""
    if not text or not text.strip():
        return False
    if _BANNED_RE.search(text):
        return False
    try:
        from lib.memory import looks_like_diagnosis
        if looks_like_diagnosis(text):
            return False
    except Exception:
        pass
    return True


def consume_insight_quota(conn, user_id: int) -> bool:
    try:
        from lib import quotas
        return quotas.consume(conn, user_id, QUOTA_ACTION).allowed
    except Exception as exc:
        error("insight_quota_failed", exc=exc, user_id=user_id)
        return False


def _ai_day_review(conn, user_id: int, day: str, profile: dict, data: DayData,
                   result: dict, prev: dict | None, locale: str,
                   no_numbers: bool) -> tuple[str, str] | None:
    """(review, tip) from the model, or None (quota, error, unsafe text)."""
    if not consume_insight_quota(conn, user_id):
        return None
    try:
        from lib import day_notes
        from lib.openai_nutrition import generate_day_review
        d = date.fromisoformat(day)
        notes = [n["text"] for n in day_notes.for_review(conn, user_id, d, d)]
        out = generate_day_review(
            data.meals, profile, result,
            yesterday=prev, focus=result["focus"],
            language=language_for_locale(locale),
            no_numbers=no_numbers, voice=tone_voice(conn, profile), notes=notes,
        )
    except Exception as exc:
        error("insight_day_review_failed", exc=exc, user_id=user_id, day=day)
        return None
    if not out:
        return None
    review, tip = out
    if not safe_ai_text(review) or not safe_ai_text(tip):
        return None
    return review.strip(), tip.strip()


def build_insights_summary(conn, user_id: int, day: str, profile: dict) -> str:
    """The 2.0 evening summary (``insights`` flag on)."""
    locale = i18n_mod.locale_of(profile)
    purpose = purpose_of(conn, user_id, profile)
    no_numbers = hide_numbers(conn, profile)
    d = date.fromisoformat(day)
    days, tracked = load_days(conn, user_id, d, d)
    data = days[day]
    result = day_score(data, profile, weight_goal=weight_purpose(purpose),
                       water_tracked=tracked, water_target=water_target(conn, user_id),
                       no_numbers=no_numbers)
    if result is None:  # the cohort only picks days with meals; be safe anyway
        return generate_daily_summary(
            get_meals_for_day(conn, user_id, day), get_log_for_date(conn, user_id, day),
            profile, language=language_for_locale(locale))

    blocks = [score_block(result, locale, no_numbers)]
    prev = yesterday_tip(conn, user_id, day)
    line = yesterday_line(prev, result, locale)
    if line:
        blocks.append(line)

    full = full_access(conn, user_id)
    ai = _ai_day_review(conn, user_id, day, profile, data, result, prev, locale,
                        no_numbers) if full else None
    if ai:
        review, tip = ai
        blocks.append(html.escape(review, quote=False))
    else:
        tip = tip_text(result["focus"], locale, day)
    blocks.append(_t("tip_line", locale, tip=html.escape(tip, quote=False)))
    if not full:
        blocks.append(_t("upsell_day", locale))
    try:
        save_tip(conn, user_id, day, result["focus"], tip,
                 part_ratio(result, result["focus"]), result["score"])
    except Exception as exc:
        error("insight_tip_save_failed", exc=exc, user_id=user_id, day=day)
        try:
            conn.rollback()
        except Exception:
            pass
    return "\n\n".join(blocks)


def build_daily_summary(conn, user_id: int, day: str, profile: dict) -> str:
    """Full evening-summary text for ``user_id`` and local date ``day``.

    ``day`` is the user-local ``YYYY-MM-DD`` the cohort query matched; the
    totals and the meal list are both read for that same day (before
    2026-12 the totals were Kyiv's "today", so a London user's numbers did
    not match their meal list — FIX_PLAN 1.12).
    """
    # Training day: the norm for ``day`` carries the bonus (lib/targets.py).
    from lib import targets as targets_mod
    profile = targets_mod.profile_for_day(conn, user_id, profile, day)
    text = None
    if enabled(user_id):
        try:
            text = build_insights_summary(conn, user_id, day, profile)
        except Exception as exc:  # never lose the summary over an insight bug
            error("insights_summary_failed", exc=exc, user_id=user_id, day=day)
            try:
                conn.rollback()
            except Exception:
                pass
            text = None
    if text is None:
        log = get_log_for_date(conn, user_id, day)
        meals = get_meals_for_day(conn, user_id, day)
        kw = {"no_numbers": True} if hide_numbers(conn, profile) else {}  # stream F, N25
        text = generate_daily_summary(
            meals, log, profile,
            language=language_for_locale(i18n_mod.locale_of(profile)), **kw,
        )
    extra = extra_sections(user_id, day, profile)
    if extra:
        text = "\n\n".join([text, *extra])
    return text
