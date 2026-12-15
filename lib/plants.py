"""Plants per week (N22, stream F): how many *different* plants the user ate
in the last 7 days, out of a goal of 30 ("27/30 🌱").

Counted from the ingredient names the meal analysis already stores in
``meals.ingredients`` (a JSON list of ``{"name": ...}``); a meal without
ingredients falls back to its description. Matching is a word list
(``lib/data/plants_f.json``, Ukrainian, Russian and English stems):
vegetables, fruit, whole grains, legumes, nuts and seeds, herbs and spices.
Oils, juice, sugar, starch, syrups and sauces never count. Two names of
the same plant ("tomatoes", "cherry tomatoes") count once.

The evening summary gets one line through ``summary.sections`` (registered
by ``lib/wellbeing.py``, which owns the stream's single summary provider).
Stream I can reuse :func:`week_plants` for the day score and weekly recap.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from functools import lru_cache

from lib import i18n as i18n_mod

_SPLIT_RE = re.compile(r"[,;+/]| з | с | with | and | і | и ", re.IGNORECASE)  # noqa: i18n
_DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "plants_f.json")


@lru_cache(maxsize=1)
def _lexicon() -> tuple[int, re.Pattern, tuple[tuple[str, str, re.Pattern], ...]]:
    with open(_DATA, encoding="utf-8") as fh:
        raw = json.load(fh)
    exclude = re.compile("|".join(f"(?:{p})" for p in raw["exclude"]), re.IGNORECASE)
    plants = tuple(
        (pid, cat, re.compile("|".join(f"(?:{p})" for p in pats), re.IGNORECASE))
        for pid, (cat, pats) in raw["plants"].items()
    )
    return int(raw.get("goal", 30)), exclude, plants


def weekly_goal() -> int:
    return _lexicon()[0]


def plants_in(name: str) -> set[str]:
    """Plant ids named by one ingredient (may be several, may be none)."""
    text = (name or "").strip().lower()
    if not text:
        return set()
    _, exclude, plants = _lexicon()
    if exclude.search(text):
        return set()
    return {pid for pid, _, rx in plants if rx.search(text)}


def category_of(plant_id: str) -> str | None:
    for pid, cat, _ in _lexicon()[2]:
        if pid == plant_id:
            return cat
    return None


def _ingredient_names(ingredients_json, description: str | None) -> list[str]:
    names: list[str] = []
    data = ingredients_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            data = None
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                n = item.get("name") or item.get("name_en") or ""
            else:
                n = str(item or "")
            if n:
                names.append(str(n))
    if not names and description:
        # A plain description ("buckwheat, chicken, cucumber"): split it.
        names = [p for p in _SPLIT_RE.split(description) if p.strip()]
    return names


def plants_from_meals(rows) -> set[str]:
    """``rows``: iterable of ``(ingredients_json, description)``."""
    found: set[str] = set()
    for ingredients, description in rows:
        for name in _ingredient_names(ingredients, description):
            found |= plants_in(name)
    return found


def week_bounds(end_day: str) -> tuple[str, str]:
    end = date.fromisoformat(end_day)
    return (end - timedelta(days=6)).isoformat(), end.isoformat()


def week_plants(conn, user_id: int, end_day: str) -> set[str]:
    """Distinct plant ids in meals dated ``end_day`` and the 6 days before
    (``meals.date`` is the user's local calendar day)."""
    start, end = week_bounds(end_day)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT ingredients, description FROM meals "
            "WHERE user_id = %s AND date >= %s AND date <= %s",
            (user_id, start, end),
        )
        rows = cur.fetchall()
    return plants_from_meals(rows)


def summary_line(conn, user_id: int, day: str, profile: dict | None) -> str | None:
    """'🌱 Plants this week: 12/30' for the evening summary; None when the
    week has no plants yet (nothing to praise, nothing to nag about)."""
    count = len(week_plants(conn, user_id, day))
    if count <= 0:
        return None
    goal = weekly_goal()
    key = "plants.summary_line_done" if count >= goal else "plants.summary_line"
    return i18n_mod.t(key, locale=i18n_mod.locale_of(profile), count=count, goal=goal)
