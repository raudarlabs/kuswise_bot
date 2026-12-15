"""3-day meal plan generation (F-10).

Calls the text model in JSON mode to produce a structured plan with breakfast /
lunch / dinner / snack for each of three days. Each slot is a dict with a
dish name, short recipe, and macros — designed so the user can tap "Log
this" and have the meal flow into ``save_meal`` unchanged.

Public surface:
    - ``MEAL_SLOTS``        — canonical ordered list of slot keys
    - ``generate_meal_plan(...)`` → dict { "days": [ {date_label, slots}, ... ] }
    - ``slot_to_analysis(slot_dict)`` — convert one slot to the analysis
      shape ``save_meal`` expects.
"""
from __future__ import annotations

import json

from lib.config import OPENAI_MODEL_TEXT
from lib.openai_client import chat_completion
from lib.security import untrusted_block


# Canonical order — used by both prompt + UI rendering. Keys match the
# ``meal_type`` enum used by save_meal().
MEAL_SLOTS = ("breakfast", "lunch", "dinner", "snack")

_SLOT_LABELS_UA = {  # noqa: i18n
    "breakfast": "Сніданок",  # noqa: i18n
    "lunch":     "Обід",  # noqa: i18n
    "dinner":    "Вечеря",  # noqa: i18n
    "snack":     "Перекус",  # noqa: i18n
}

_SLOT_LABELS_EN = {
    "breakfast": "Breakfast",
    "lunch":     "Lunch",
    "dinner":    "Dinner",
    "snack":     "Snack",
}


def slot_label_uk(slot: str) -> str:
    return _SLOT_LABELS_UA.get(slot, slot.capitalize())


def slot_label_for_locale(slot: str, locale: str = "en") -> str:
    table = _SLOT_LABELS_UA if locale == "uk" else _SLOT_LABELS_EN
    return table.get(slot, slot.capitalize())


def _build_system_prompt(language: str = "English") -> str:
    return f"""You generate practical 3-day meal plans tailored to one user.

OUTPUT: ONLY valid JSON, matching this schema EXACTLY (no markdown, no prose):

{{
  "days": [
    {{
      "date_label": "Today" | "Tomorrow" | "Day 3",
      "slots": {{
        "breakfast": {{ "name": "...", "calories": 420, "protein_g": 25, "carbs_g": 50, "fat_g": 12, "recipe": "..." }},
        "lunch":     {{ ... same shape ... }},
        "dinner":    {{ ... }},
        "snack":     {{ ... }}
      }}
    }},
    {{ ... }},
    {{ ... }}
  ],
  "notes": "Optional 1-2 sentence summary in {language}."
}}

RULES:
- Every "name", "recipe", and "notes" string in {language}.
- "date_label" stays in English ("Today" / "Tomorrow" / "Day 3"); the bot translates it client-side.
- "recipe" is 1-3 short steps (one paragraph, ≤120 chars). Not a full how-to.
- Macros are integers (grams + kcal); calories ≈ p*4 + c*4 + f*9 ± 10%.
- Each day's total kcal should be within ±10% of the daily target.
- Each day's protein total must be ≥ 80% of the daily protein target.
- Skip ingredients in the user's allergen list. Respect their dietary
  conditions (FODMAP, celiac, diabetes, etc.) if specified.
- If the user lists pantry items, prefer recipes that USE them — don't
  invent exotic ingredients. Otherwise pick everyday foods.
- Include variety: don't repeat the same protein source 3 days in a row.

NEVER include any text outside the JSON object.
"""


def _user_message(
    *,
    cal_target: int,
    p_target:   int,
    c_target:   int,
    f_target:   int,
    remaining:  dict,
    goal:       str,
    pantry:     str,
    health_addendum: str,
) -> str:
    """Build the user-side prompt with the user's specific context."""
    # Stream C (FIX_PLAN 2.18): typed or OCR'd pantry text is untrusted —
    # tagged, with angle brackets neutralised, like the other prompts.
    pantry_line = (
        "PANTRY ITEMS the user wants to use up:\n"
        f"{untrusted_block(pantry, 'pantry_items', max_chars=300)}\n"
        if pantry.strip() else "PANTRY ITEMS: none specified — pick everyday foods.\n"
    )
    health_line = f"HEALTH CONTEXT:\n{health_addendum}\n" if health_addendum.strip() else ""
    return (
        f"USER GOAL: {goal}\n"
        f"DAILY TARGETS: {cal_target} kcal · P{p_target}g F{f_target}g C{c_target}g\n"
        f"REMAINING TODAY: {remaining.get('calories', 0)} kcal · "
        f"P{remaining.get('protein', 0)} F{remaining.get('fat', 0)} C{remaining.get('carbs', 0)}\n"
        f"{pantry_line}"
        f"{health_line}"
        f"\nGenerate the 3-day plan. Day 1 should respect REMAINING macros for today; "
        f"days 2-3 use full daily targets."
    )


def generate_meal_plan(
    *,
    cal_target: int,
    p_target:   int,
    c_target:   int,
    f_target:   int,
    remaining:  dict,
    goal:       str,
    pantry:     str = "",
    health_addendum: str = "",
    language:   str = "English",
) -> dict:
    """Call the text model in JSON mode and return a normalized plan dict.

    Returns ``{"days": [...], "notes": "..."}``. Raises on parse / API
    failure — caller should catch + show a user-friendly error.
    """
    user_msg = _user_message(
        cal_target=cal_target, p_target=p_target,
        c_target=c_target, f_target=f_target,
        remaining=remaining, goal=goal,
        pantry=pantry, health_addendum=health_addendum,
    )
    raw = chat_completion(
        model=OPENAI_MODEL_TEXT,
        max_output_tokens=1800,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _build_system_prompt(language=language)},
            {"role": "user",   "content": user_msg},
        ],
    ) or "{}"
    return normalize_plan(json.loads(raw))


def normalize_plan(raw: dict) -> dict:
    """Sanitize an LLM-produced plan into a stable shape callers can render.

    - Always returns 3 day entries (pads with empty slots if the model
      shorted us).
    - Each day always has all 4 slots in canonical order, with floats
      coerced to ints / numbers and missing values filled with 0.
    - Drops slots whose ``name`` is blank.
    """
    if not isinstance(raw, dict):
        raw = {}
    days_in = raw.get("days") or []
    days_out: list[dict] = []
    # date_label is English-language model output; the formatter translates
    # client-side based on user locale (see lib.formatters.format_meal_plan_day).
    default_labels = ("Today", "Tomorrow", "Day 3")
    for i in range(3):
        src = days_in[i] if (i < len(days_in) and isinstance(days_in[i], dict)) else {}
        slots_src = src.get("slots") or {}
        if not isinstance(slots_src, dict):
            slots_src = {}
        slots_out: dict = {}
        for key in MEAL_SLOTS:
            s = slots_src.get(key) or {}
            if not isinstance(s, dict):
                s = {}
            name = (s.get("name") or "").strip()[:80]
            if not name:
                slots_out[key] = None
                continue
            try:
                kcal = float(s.get("calories")  or 0)
                p    = float(s.get("protein_g") or 0)
                c    = float(s.get("carbs_g")   or 0)
                f    = float(s.get("fat_g")     or 0)
            except (TypeError, ValueError):
                kcal = p = c = f = 0.0
            recipe = (s.get("recipe") or "").strip()[:300]
            slots_out[key] = {
                "name":      name,
                "calories":  round(kcal),
                "protein_g": round(p),
                "carbs_g":   round(c),
                "fat_g":     round(f),
                "recipe":    recipe,
            }
        days_out.append({
            "date_label": (src.get("date_label") or default_labels[i])[:40],
            "slots":      slots_out,
        })
    notes = (raw.get("notes") or "").strip()[:300]
    return {"days": days_out, "notes": notes}


def slot_to_analysis(slot: dict) -> dict:
    """Convert one plan slot into the ``save_meal`` analysis shape.

    The pipeline downstream (streak, alias, daily-log) doesn't care that
    this came from the planner — we just feed plausible defaults for the
    fields that don't apply (ingredients, glycemic_index, allergen flags).
    """
    return {
        "dish_name":         slot["name"],
        "description":       slot["name"],
        # Locale-neutral source markers — the bot localises display via t()
        # at render time. Stored as English; treated as data, not display.
        "estimated_portion": "planned meal",
        "portion_reasoning": "from 3-day plan",
        "ingredients":       [],
        "allergen_flags":    [],
        "crohn_flags":       [],
        "nutrition": {
            "calories":  float(slot.get("calories")  or 0),
            "protein_g": float(slot.get("protein_g") or 0),
            "carbs_g":   float(slot.get("carbs_g")   or 0),
            "fat_g":     float(slot.get("fat_g")     or 0),
            "fiber_g":   0.0,
            "sugar_g":   0.0,
        },
        "glycemic_index":     {"level": "", "note": ""},
        "overall_assessment": "",
        "_source": {"kind": "meal_plan"},
    }


# ---------- Stream K (N17): grocery prices and budget mode ----------
#
# With the ``image_router`` flag on, /plan asks the model for each slot's
# ingredients as ids from ``lib/data/food_prices_uk.json`` with grams, and
# prices them here from the table: the hryvnia figures never come from the
# model. Budget mode adds a per-day limit to the prompt. The cost is the
# pro-rata cost of the grams used (not whole packages), at regular shelf
# prices (``price_uah``, not promo prices).

import os as _os
import re as _re
from functools import lru_cache as _lru_cache

_PRICES_PATH = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "data", "food_prices_uk.json")

BUDGET_OPTIONS = (0, 150, 250, 400)  # UAH per day; 0 = no limit
PRICED_PLAN_MAX_TOKENS = 2600        # the ingredient lists add ~600 tokens
_MAX_INGREDIENTS_PER_SLOT = 12
_MAX_INGREDIENT_G = 2000.0

# Grams in one price unit. ``pcs`` items carry their size in the product
# name ("... 70 g"), parsed by ``unit_grams``; eggs are ~60 g each.
_UNIT_GRAMS = {"kg": 1000.0, "l": 920.0, "10pcs": 600.0}
_PCS_SIZE_RE = _re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:g|г)\b", _re.I)  # noqa: i18n
_PCS_DEFAULT_G = 100.0


@_lru_cache(maxsize=1)
def load_prices() -> dict:
    with open(_PRICES_PATH, encoding="utf-8") as f:
        return json.load(f)


@_lru_cache(maxsize=1)
def price_index() -> dict[str, dict]:
    return {item["id"]: item for item in load_prices()["items"]}


def prices_date() -> str:
    """The table's update date as DD.MM.YYYY (for the "prices as of" note)."""
    raw = str(load_prices()["_meta"].get("updated") or "")
    parts = raw.split("-")
    return f"{parts[2]}.{parts[1]}.{parts[0]}" if len(parts) == 3 else raw


def unit_grams(item: dict) -> float:
    unit = item.get("unit")
    if unit in _UNIT_GRAMS:
        return _UNIT_GRAMS[unit]
    m = _PCS_SIZE_RE.search(str(item.get("product") or ""))
    if m:
        return float(m.group(1).replace(",", "."))
    return _PCS_DEFAULT_G


def ingredient_cost(item_id: str, grams: float) -> float | None:
    """Hryvnias for ``grams`` of a table item; None when the id is unknown."""
    item = price_index().get(item_id)
    if item is None:
        return None
    return float(item["price_uah"]) * max(0.0, float(grams)) / unit_grams(item)


def price_list_block() -> str:
    """Compact price list for the prompt: ``id name: UAH per unit``."""
    lines = []
    for item in load_prices()["items"]:
        lines.append(f"{item['id']} ({item['name']['en']}): {item['price_uah']:.0f} UAH/{item['unit']}")
    return "\n".join(lines)


_PRICED_RULES = """
INGREDIENTS (required in this mode): every slot also has
  "ingredients": [{{"id": "<id from PRICE LIST>", "g": 120}}, ...]
- raw grams of each ingredient for ONE portion; 2-8 ingredients per slot;
- use ids from the PRICE LIST only; an ingredient that is not on the list gets
  "id": "other" (it is not priced). Salt, spices and water are left out.
"""


def _budget_block(budget_uah_day: int | None) -> str:
    if not budget_uah_day:
        return ""
    return (
        f"\nBUDGET: the groceries for each day must cost at most {int(budget_uah_day)} UAH "
        "at the PRICE LIST prices (cost = price per unit x grams used). Prefer cheap staples: "
        "grains, legumes, eggs, cabbage, beets, carrots, potatoes, chicken drumsticks, "
        "seasonal fruit. Keep the calorie and protein targets as far as the budget allows.\n"
    )


def _clean_ingredients(raw: object) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for ing in raw[:_MAX_INGREDIENTS_PER_SLOT]:
        if not isinstance(ing, dict):
            continue
        item_id = str(ing.get("id") or "").strip().lower()[:40] or "other"
        try:
            grams = float(ing.get("g") or 0)
        except (TypeError, ValueError):
            continue
        if grams != grams or grams <= 0:
            continue
        out.append({"id": item_id, "g": round(min(grams, _MAX_INGREDIENT_G))})
    return out


def attach_ingredients(raw: dict, plan: dict) -> dict:
    """Copy the (sanitised) ingredient lists of ``raw`` model output onto the
    slots of the normalised ``plan``. ``normalize_plan`` drops them."""
    days_in = (raw or {}).get("days") if isinstance(raw, dict) else None
    for i, day in enumerate(plan.get("days") or []):
        src = days_in[i] if isinstance(days_in, list) and i < len(days_in) and isinstance(days_in[i], dict) else {}
        slots_src = src.get("slots") if isinstance(src.get("slots"), dict) else {}
        for key, slot in (day.get("slots") or {}).items():
            if slot is None:
                continue
            s = slots_src.get(key) if isinstance(slots_src.get(key), dict) else {}
            slot["ingredients"] = _clean_ingredients(s.get("ingredients"))
    return plan


def plan_cost(plan: dict) -> dict:
    """``{"total", "per_day": [..], "avg_per_day", "unpriced"}`` in UAH,
    rounded to whole hryvnias. ``unpriced`` counts ingredients with no price."""
    per_day: list[float] = []
    unpriced = 0
    for day in plan.get("days") or []:
        day_sum = 0.0
        for slot in (day.get("slots") or {}).values():
            for ing in (slot or {}).get("ingredients") or []:
                cost = ingredient_cost(ing["id"], ing["g"])
                if cost is None:
                    unpriced += 1
                else:
                    day_sum += cost
        per_day.append(day_sum)
    days_with_food = [c for c in per_day if c > 0] or [0.0]
    total = sum(per_day)
    return {
        "total": round(total),
        "per_day": [round(c) for c in per_day],
        "avg_per_day": round(total / len(days_with_food)),
        "unpriced": unpriced,
    }


def generate_priced_plan(
    *,
    cal_target: int,
    p_target: int,
    c_target: int,
    f_target: int,
    remaining: dict,
    goal: str,
    pantry: str = "",
    health_addendum: str = "",
    language: str = "English",
    budget_uah_day: int | None = None,
) -> dict:
    """Like ``generate_meal_plan``, plus ingredients priced from the table
    (``plan["cost"]``) and an optional daily budget. Extra plan keys:
    ``cost``, ``budget_uah_day``, ``pantry``, and ``ingredients`` per slot."""
    user_msg = _user_message(
        cal_target=cal_target, p_target=p_target,
        c_target=c_target, f_target=f_target,
        remaining=remaining, goal=goal,
        pantry=pantry, health_addendum=health_addendum,
    )
    user_msg += "\n\nPRICE LIST (Kyiv supermarkets):\n" + price_list_block() + "\n" + _budget_block(budget_uah_day)
    raw = chat_completion(
        model=OPENAI_MODEL_TEXT,
        max_output_tokens=PRICED_PLAN_MAX_TOKENS,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": _build_system_prompt(language=language) + _PRICED_RULES.format()},
            {"role": "user", "content": user_msg},
        ],
    ) or "{}"
    data = json.loads(raw)
    plan = attach_ingredients(data, normalize_plan(data))
    plan["cost"] = plan_cost(plan)
    plan["budget_uah_day"] = int(budget_uah_day or 0)
    plan["pantry"] = (pantry or "")[:300]
    return plan


# Budget settings (table plan_prefs, migration 282).

def get_plan_prefs(conn, user_id: int) -> dict:
    """``{"budget_uah_day": int, "trial_used": bool}``; defaults on any error."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT budget_uah_day, budget_trial_used_at FROM plan_prefs WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return {"budget_uah_day": 0, "trial_used": False}
    if not row:
        return {"budget_uah_day": 0, "trial_used": False}
    return {"budget_uah_day": int(row[0] or 0), "trial_used": row[1] is not None}


def set_budget(conn, user_id: int, budget_uah_day: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO plan_prefs (user_id, budget_uah_day, updated_at)
               VALUES (%s, %s, NOW())
               ON CONFLICT (user_id) DO UPDATE
               SET budget_uah_day = EXCLUDED.budget_uah_day, updated_at = NOW()""",
            (user_id, int(budget_uah_day)),
        )
    conn.commit()


def mark_budget_trial_used(conn, user_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO plan_prefs (user_id, budget_trial_used_at, updated_at)
               VALUES (%s, NOW(), NOW())
               ON CONFLICT (user_id) DO UPDATE
               SET budget_trial_used_at = COALESCE(plan_prefs.budget_trial_used_at, NOW()),
                   updated_at = NOW()""",
            (user_id,),
        )
    conn.commit()
