"""Optional per-100 nutrient fields shared by estimates and package readings."""

from __future__ import annotations

import math
import re

MICROS = (
    "calcium_mg iron_mg magnesium_mg potassium_mg sodium_mg phosphorus_mg zinc_mg "
    "copper_mg manganese_mg selenium_ug iodine_ug A_ug B1_mg B2_mg B3_mg B6_mg B9_ug "
    "B12_ug C_mg D_ug E_mg K_ug"
).split()
MACROS = "plant animal sat unsat sugar added fiber".split()
KEYS = MACROS + MICROS
# Salt, salt substitutes, baking powder and dried herbs go over 5 g per 100 g.
# The label editor in the app has the same limits (src/api/nutrient-fields.ts).
MINERALS_TO_40_G = {"calcium_mg", "magnesium_mg", "potassium_mg", "sodium_mg", "phosphorus_mg"}
FIELDS = ", ".join(KEYS)
AI_HINT = (
    """
For each ingredients[] entry you may include a compact details100 object of well-supported
nutrient estimates PER 100 g of that ingredient as eaten (not the serving). Allowed keys: """
    + FIELDS
    + """.
plant and animal mean grams of protein from those sources, not ingredient weight.
sat and unsat mean saturated and unsaturated fat, sugar total sugars, added added sugars,
fiber dietary fibre, all in grams. _mg is mg and _ug is micrograms. Use plain numbers.
Prefer reliable protein origin and fat splits and key characteristic micronutrients.
For recognizable mixed foods with no exact recipe, estimate plant and animal
protein from typical ingredient proportions and protein densities. Use the user's
stated recipe first. Percent by weight is not percent of protein. Do not split
an unidentified food arbitrarily. Omit unsupported fields and never use 0 for unknown.
If you recognize a dish but cannot break down all its ingredients, also give
a compact top-level dish100 using the same keys PER 100 g of the entire dish.
Use the typical recipe for that specific preparation, adjusted to the known
ingredients. Include both protein sources for mixed dishes if plausible.
Do not invent an average for a completely unidentified item. Only give minerals
or vitamins when supported. Never include added sugar or sodium in dish100.
Never output protein_recipe. Do not infer added sugar from total sugar.
Keep estimates consistent with ingredient grams and meal totals. Do not output
catalog_id, _source, off_amount, label_data or manual_nutrition.
"""
)
LABEL_HINT = (
    """
Also return composition (just the printed ingredients and stated percentages in original
language, never addresses or contacts) and details (an object). Only transcribe visible
per-100 values, do not infer any nutrients. Allowed detail keys: """
    + FIELDS
    + """.
plant and animal are explicitly declared plant and animal PROTEIN grams only.
sat and unsat are saturated and total unsaturated fat, sugar is total sugars,
added is added sugars, fiber is fibre, all in grams. _mg means mg, _ug micrograms.
Convert units exactly. Do not confuse salt with sodium, or % daily values with mass.
Omit missing values. Never infer unsaturated fat by subtraction.
"""
)


def validate(data, limits=None):
    """Drop unknown or implausible measurements, preserving explicitly measured zeros."""
    if not isinstance(data, dict):
        return {}
    row = {}
    for key in KEYS:
        v = data.get(key)
        upper = 100 if key in MACROS else 40000 if key in MINERALS_TO_40_G else 5000
        if type(v) in (int, float) and 0 <= v <= upper and math.isfinite(v):
            row[key] = round(float(v), 5)
    for fields, macro in (
        (("plant", "animal"), "protein"),
        (("sat", "unsat"), "fat"),
        (("sugar",), "carbs"),
        (("added",), "carbs"),
    ):
        maximum = (limits or {}).get(macro)
        if sum(row.get(k, 0) for k in fields) > (maximum if maximum is not None else 100) + 0.1:
            for k in fields:
                row.pop(k, None)
    if row.get("added", 0) > row.get("sugar", 100):
        row.pop("added", None)
    return row


def ingredients(text):
    if not isinstance(text, str):
        return ""
    text = " ".join(text.split())
    if len(text) > 1200 or re.search(r"[<>@]|https?[:/]|www\.|\d{7}|[\u200b-\u200f\u202a-\u202e]", text, re.I):
        return ""
    return text


def scale(values, grams):
    return {key: value * grams / 100 for key, value in values.items() if key in KEYS}
