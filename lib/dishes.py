"""Ukrainian dishes reference (N16, plan 3.11) on top of ``lib/data/uk_dishes.json``.

What it does:

* ``find_dish(text)`` — finds a dish by name or synonym (Ukrainian, Russian,
  English spellings from the data file), plus the variant if the text names
  one ("borshch pisnyi", "varenyky z vyshneyu").
* ``apply_reference(analysis, conn, user_id)`` — for the analysis pipeline
  (stream E): when the recognised dish is in the reference, replace the
  model's per-100 g guess with the recipe-calculated numbers of the variant
  (named in the text > the user's remembered choice > the default), keeping
  the model's portion in grams.
* ``variant_rows(meal, profile)`` — provider for the ``meal_card.extra_rows``
  hook: one button per variant (``dish:s:...``), the current one ticked, the
  remembered one starred. Handled by ``lib.handlers.recognition``.
* ``get_choice`` / ``set_choice`` — the remembered variant per user and dish
  (table ``dish_choices``, migration 280).

Everything user-visible is behind the ``image_router`` flag.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from functools import lru_cache
from typing import Any

from lib import flags, hooks

FLAG = "image_router"
CALLBACK_PREFIX = "dish:"

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "uk_dishes.json")

# Portion sanity bounds (grams of finished dish) when estimating from text
# or calories. Outside them the typical portion from the data file is used.
MIN_PORTION_G = 30
MAX_PORTION_G = 1500

# Synonyms shorter than this only match the whole text, never inside a
# longer phrase (Ukrainian "ukha" must not match inside "vukha").
_MIN_CONTAINED_SYNONYM = 4

_AND_WORDS = {"та": "і", "й": "і"}  # noqa: i18n
_APOSTROPHES = "'’ʼ‘`´"
_GRAMS_RE = re.compile(r"(\d{2,4})\s*(?:g|gr|ml|г|гр|мл)\b", re.I)  # noqa: i18n


def normalize(text: str | None) -> str:
    """Lowercase, one apostrophe, Russian yo -> ye, punctuation to spaces,
    one spelling of "and", single spaces."""
    s = unicodedata.normalize("NFC", str(text or "")).lower()
    for a in _APOSTROPHES:
        s = s.replace(a, "'")
    s = s.replace("ё", "е")  # noqa: i18n
    s = re.sub(r"[^\w' ]+", " ", s)
    # Ukrainian has three spellings of "and" (ta / y / i): keep one, so an
    # alias written with one still matches text written with another.
    return " ".join(_AND_WORDS.get(w, w) for w in s.split())


@lru_cache(maxsize=1)
def load() -> dict:
    with open(_DATA_PATH, encoding="utf-8") as f:
        return json.load(f)


def all_dishes() -> list[dict]:
    return load()["dishes"]


@lru_cache(maxsize=1)
def _index() -> tuple[dict[str, str], list[tuple[str, str]]]:
    """(exact name -> dish id, [(synonym, dish id)] longest first)."""
    exact: dict[str, str] = {}
    contained: list[tuple[str, str]] = []
    for d in all_dishes():
        names = [d["name"].get("uk"), d["name"].get("en")] + list(d.get("synonyms") or [])
        for n in names:
            key = normalize(n)
            if not key:
                continue
            exact.setdefault(key, d["id"])
            if len(key) >= _MIN_CONTAINED_SYNONYM:
                contained.append((key, d["id"]))
    contained.sort(key=lambda p: len(p[0]), reverse=True)
    return exact, contained


def dish_by_id(dish_id: str | None) -> dict | None:
    for d in all_dishes():
        if d["id"] == dish_id:
            return d
    return None


def variant_by_id(dish: dict, variant_id: str | None) -> dict | None:
    for v in dish.get("variants") or []:
        if v["id"] == variant_id:
            return v
    return None


def default_variant(dish: dict) -> dict:
    variants = dish.get("variants") or []
    for v in variants:
        if v.get("default"):
            return v
    return variants[0]


def _contains_phrase(text: str, phrase: str) -> bool:
    return f" {phrase} " in f" {text} "


def detect_variant(dish: dict, text: str | None) -> dict | None:
    """The variant whose name or alias appears in ``text`` (longest wins)."""
    t = normalize(text)
    if not t:
        return None
    best, best_len = None, 0
    for v in dish.get("variants") or []:
        names = [v["name"].get("uk"), v["name"].get("en")] + list(v.get("aliases") or [])
        for n in names:
            key = normalize(n)
            if key and len(key) > best_len and _contains_phrase(t, key):
                best, best_len = v, len(key)
    return best


def find_dish(text: str | None) -> tuple[dict, dict | None] | None:
    """(dish, variant named in the text or None), or None if not a reference dish."""
    t = normalize(text)
    if not t:
        return None
    exact, contained = _index()
    dish_id = exact.get(t)
    if dish_id is None:
        for key, did in contained:
            if _contains_phrase(t, key):
                dish_id = did
                break
    if dish_id is None:
        return None
    dish = dish_by_id(dish_id)
    if dish is None:
        return None
    return dish, detect_variant(dish, t)


# Words that may sit next to a dish name without making it a different or
# mixed dish ("homemade borscht", "a bowl of borscht").
_FILLER_WORDS = frozenset({
    "a", "an", "and", "bowl", "classic", "home", "homemade", "made", "of",
    "plate", "portion", "the", "traditional", "ukrainian", "with",
    "з", "із", "зі", "і", "на",  # noqa: i18n
    "домашній", "домашня", "домашнє", "домашні",  # noqa: i18n
    "класичний", "класична", "класичні",  # noqa: i18n
    "український", "українська", "українські",  # noqa: i18n
    "порція", "тарілка",  # noqa: i18n
})


def _matched_phrases(dish: dict, text: str) -> list[str]:
    phrases = []
    names = [dish["name"].get("uk"), dish["name"].get("en")] + list(dish.get("synonyms") or [])
    for v in dish.get("variants") or []:
        names += [v["name"].get("uk"), v["name"].get("en")] + list(v.get("aliases") or [])
    for n in names:
        key = normalize(n)
        if key and _contains_phrase(text, key):
            phrases.append(key)
    return sorted(set(phrases), key=len, reverse=True)


def find_whole_dish(text: str | None) -> tuple[dict, dict | None] | None:
    """Like ``find_dish`` but only when the whole text is that dish: after
    removing the dish and variant names only filler words may remain.
    "Borscht with sour cream" matches; "borscht with pampushky and salo" (a
    plate of several things) does not, so its numbers are not replaced by
    the borscht ones."""
    found = find_dish(text)
    if not found:
        return None
    t = f" {normalize(text)} "
    for phrase in _matched_phrases(found[0], t.strip()):
        t = t.replace(f" {phrase} ", " ")
    leftover = [w for w in t.split() if w not in _FILLER_WORDS]
    return found if not leftover else None


def variant_nutrition(variant: dict, grams: float) -> dict:
    """Nutrition of ``grams`` of the variant, in the analysis ``nutrition`` shape."""
    per = variant.get("per_100g") or {}
    k = max(0.0, float(grams)) / 100.0
    return {
        "calories": round(float(per.get("kcal") or 0) * k, 1),
        "protein_g": round(float(per.get("protein_g") or 0) * k, 1),
        "carbs_g": round(float(per.get("carbs_g") or 0) * k, 1),
        "fat_g": round(float(per.get("fat_g") or 0) * k, 1),
        "fiber_g": round(float(per.get("fiber_g") or 0) * k, 1),
        "sugar_g": 0.0,
    }


def grams_from_text(text: str | None) -> int | None:
    """Portion grams written in a string such as "~300 g" or "1 bowl (350 g)"."""
    m = _GRAMS_RE.search(str(text or ""))
    if not m:
        return None
    g = int(m.group(1))
    return g if MIN_PORTION_G <= g <= MAX_PORTION_G else None


def estimate_grams(calories: float | None, variant: dict) -> int:
    """Portion grams implied by ``calories`` of ``variant``; typical portion
    when that is impossible or implausible."""
    typical = int(variant.get("portion_g") or 250)
    kcal100 = float((variant.get("per_100g") or {}).get("kcal") or 0)
    try:
        cal = float(calories or 0)
    except (TypeError, ValueError):
        cal = 0.0
    if cal <= 0 or kcal100 <= 0:
        return typical
    g = int(round(cal / kcal100 * 100))
    return g if MIN_PORTION_G <= g <= MAX_PORTION_G else typical


def display_name(dish: dict, variant: dict | None, locale: str = "uk") -> str:
    lang = "uk" if locale == "uk" else "en"
    name = dish["name"].get(lang) or dish["name"]["uk"]
    if variant is None:
        return name
    return f"{name} ({variant['name'].get(lang) or variant['name']['uk']})"


# ---------- remembered choice (dish_choices, migration 280) ----------

def get_choice(conn, user_id: int | None, dish_id: str) -> str | None:
    if conn is None or not user_id:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT variant_id FROM dish_choices WHERE user_id = %s AND dish_id = %s",
                (user_id, dish_id),
            )
            row = cur.fetchone()
    except Exception as exc:
        _rollback(conn)
        _log("dish_choice_read_failed", exc, user_id=user_id)
        return None
    return row[0] if row else None


def set_choice(conn, user_id: int, dish_id: str, variant_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO dish_choices (user_id, dish_id, variant_id, updated_at)
               VALUES (%s, %s, %s, NOW())
               ON CONFLICT (user_id, dish_id)
               DO UPDATE SET variant_id = EXCLUDED.variant_id, updated_at = NOW()""",
            (user_id, dish_id, variant_id),
        )
    conn.commit()


def _rollback(conn) -> None:
    try:
        conn.rollback()
    except Exception:
        pass


def _log(event: str, exc: Exception, **kw: Any) -> None:
    try:
        from lib.log import error
        error(event, exc=exc, **kw)
    except Exception:
        pass


def chosen_variant(dish: dict, text: str | None, conn=None, user_id: int | None = None) -> dict:
    """Variant named in the text > the user's remembered one > the default."""
    named = detect_variant(dish, text)
    if named is not None:
        return named
    remembered = variant_by_id(dish, get_choice(conn, user_id, dish["id"]))
    return remembered or default_variant(dish)


# ---------- analysis integration (called by stream E) ----------

def _analysis_text(analysis: dict) -> str:
    return " ".join(str(analysis.get(k) or "") for k in ("dish_name", "description"))


def apply_reference(analysis: dict, conn=None, user_id: int | None = None) -> dict | None:
    """Replace the model's numbers with the reference ones for a known dish.

    Returns a new analysis dict (input untouched) with ``nutrition`` from the
    chosen variant at the model's portion grams, and ``_dish`` =
    ``{"id", "variant", "grams", "remembered"}`` so the card and the variant
    buttons know what was applied without another DB read. Returns None when the flag is off for ``user_id``, the
    dish name is not exactly a reference dish (``find_whole_dish``: a mixed
    plate keeps the model's numbers).
    """
    if not isinstance(analysis, dict) or not flags.is_enabled(FLAG, user_id):
        return None
    name = str(analysis.get("dish_name") or analysis.get("description") or "")
    found = find_whole_dish(name)
    if not found:
        return None
    dish, _ = found
    remembered = get_choice(conn, user_id, dish["id"])
    variant = (detect_variant(dish, _analysis_text(analysis))
               or variant_by_id(dish, remembered) or default_variant(dish))
    nutrition = analysis.get("nutrition") or {}
    grams = grams_from_text(analysis.get("estimated_portion")) or estimate_grams(
        nutrition.get("calories"), variant)
    out = dict(analysis)
    new_n = variant_nutrition(variant, grams)
    if nutrition.get("sugar_g"):
        new_n["sugar_g"] = float(nutrition["sugar_g"])
    out["nutrition"] = new_n
    out["_dish"] = {"id": dish["id"], "variant": variant["id"], "grams": grams,
                    "remembered": remembered}
    return out


def apply_variant_to_meal(conn, user_id: int, meal: dict, dish: dict, variant: dict,
                          grams: int, locale: str = "uk") -> dict:
    """Rewrite a saved meal with the variant's numbers at ``grams`` and
    recompute that day's totals. Returns the new nutrition."""
    from lib.database import recalc_daily_log
    n = variant_nutrition(variant, grams)
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE meals SET description = %s, calories = %s, protein_g = %s,
                      carbs_g = %s, fat_g = %s, fiber_g = %s
               WHERE id = %s AND user_id = %s""",
            (display_name(dish, variant, locale), n["calories"], n["protein_g"],
             n["carbs_g"], n["fat_g"], n["fiber_g"], int(meal["id"]), user_id),
        )
    conn.commit()
    if meal.get("date"):
        recalc_daily_log(conn, user_id, meal["date"])
    return n


# ---------- meal_card.extra_rows provider ----------

def _meal_text(meal: dict) -> str:
    return " ".join(str(meal.get(k) or "") for k in ("dish_name", "description", "name"))


def _meal_calories(meal: dict) -> float:
    for src in (meal, meal.get("nutrition") or {}):
        v = src.get("calories")
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _user_id_of(meal: dict, profile: dict | None) -> int | None:
    for src in (meal, profile or {}):
        uid = src.get("user_id")
        if uid:
            return int(uid)
    return None


def callback_data(meal_id: int, grams: int, dish_id: str, variant_idx: int) -> str:
    """``dish:s:<meal_id>:<grams>:<dish_id>:<variant index>`` (≤ 64 bytes)."""
    return f"dish:s:{int(meal_id)}:{int(grams)}:{dish_id}:{int(variant_idx)}"


def variant_rows(meal: dict, profile: dict | None, conn=None) -> list[list[dict]] | None:
    """Buttons to switch the dish variant of a saved meal (``meal["id"]``).

    Returns None (no rows) when the flag is off, the meal is not a reference
    dish with more than one variant, or the meal has no id yet.
    """
    if not isinstance(meal, dict):
        return None
    user_id = _user_id_of(meal, profile)
    if not flags.is_enabled(FLAG, user_id):
        return None
    meal_id = meal.get("id") or meal.get("meal_id")
    if not meal_id:
        return None
    applied = meal.get("_dish") or ((meal.get("analysis") or {}).get("_dish")) or {}
    dish = dish_by_id(applied.get("id")) if applied else None
    text = _meal_text(meal)
    if dish is None:
        found = find_whole_dish(meal.get("dish_name") or meal.get("description") or meal.get("name"))
        if not found:
            return None
        dish = found[0]
    variants = dish.get("variants") or []
    if len(variants) < 2:
        return None
    current = variant_by_id(dish, applied.get("variant")) or chosen_variant(
        dish, text, conn, user_id)
    grams = applied.get("grams") or grams_from_text(meal.get("estimated_portion")) \
        or estimate_grams(_meal_calories(meal), current)
    remembered = applied.get("remembered") if applied else None
    if remembered is None and conn is not None:
        remembered = get_choice(conn, user_id, dish["id"])
    from lib import i18n
    lang = "uk" if i18n.locale_of(profile or {}) == "uk" else "en"
    buttons = []
    for idx, v in enumerate(variants):
        label = v["name"].get(lang) or v["name"]["uk"]
        if v["id"] == current["id"]:
            label = "✓ " + label
        elif v["id"] == remembered:
            label = "⭐ " + label
        buttons.append({"text": label[:60], "callback_data": callback_data(meal_id, grams, dish["id"], idx)})
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def _extra_rows_provider(meal: dict, profile: dict) -> list[list[dict]] | None:
    """Hook entry. The hook contract carries no DB connection and opening one
    per card would cost a Neon round trip, so the remembered variant comes
    from ``meal["_dish"]["remembered"]`` (set by ``apply_reference``)."""
    return variant_rows(meal, profile, conn=None)


hooks.register("meal_card.extra_rows", _extra_rows_provider)
