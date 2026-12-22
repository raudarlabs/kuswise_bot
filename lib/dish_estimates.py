"""Read-only per-field fallback for diary dishes, never a rewrite of recorded totals."""

from __future__ import annotations
from functools import lru_cache
from pathlib import Path
import json
import re
from statistics import fmean
from lib.food_origins import norm
from lib.nutrient_values import validate, scale

PROTEIN = {"plant", "animal"}
FAT = {"sat", "unsat"}


@lru_cache(maxsize=1)
def tables():
    return json.loads(Path(__file__).with_name("dish_averages.json").read_text())


def reference(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        return {}
    lookup, profiles = tables()
    return profiles.get(lookup.get(norm(name)), {})


def compatible(row, meal, grams):
    if not row or not 0 < grams <= 20000:
        return False
    for field in ("protein", "fat", "carbs"):
        macro = meal.get(field + "_g")
        if macro is None:
            return False
        recorded = float(macro) * 100 / grams
        if abs(recorded - row[field]) > max(2.0, 0.35 * recorded):
            return False
    kcal = meal.get("calories")
    if kcal:
        kcal = float(kcal) * 100 / grams
        if abs(kcal - row["kcal"]) > max(25, 0.25 * kcal):
            return False
    return True


# Only compare the same type of dish. Generic categories such as "soup"
# and "fish" do not determine a recipe. Keep modifiers that alter origin.
_FAMILIES = {
    "yogurt": "йогурт",  # noqa: i18n
    "cheese": "сир твердий|твердий сир|сыр твердый|твердый сыр",  # noqa: i18n
    "milk": "молоко",  # noqa: i18n
    "ice cream": "морозиво|мороженое",  # noqa: i18n
    "rice": "рис варений|варений рис|рис отварной",  # noqa: i18n
    "bread": "хліб|хлеб",  # noqa: i18n
    "pasta": "паста|макарони варені|макароны вареные",  # noqa: i18n
    "potato": "картопля|картофель|potatoes",  # noqa: i18n
    "oatmeal": "вівсянка|овсянка",  # noqa: i18n
    "carrots": "морква|морковь",  # noqa: i18n
    "broccoli": "броколі|брокколи",  # noqa: i18n
    "spinach": "шпинат",  # noqa: i18n
    "corn": "кукурудза|кукуруза",  # noqa: i18n
    "green beans": "стручкова квасоля|стручковая фасоль",  # noqa: i18n
    "green peas": "зелений горошок|зеленый горошек",  # noqa: i18n
    "pork": "свинина",  # noqa: i18n
    "beef": "яловичина|говядина",  # noqa: i18n
    "turkey": "індичка|индейка",  # noqa: i18n
    "chicken": "курка|курица",  # noqa: i18n
    "chicken breast": "куряча грудка|куряче філе|куриная грудка|куриное филе",  # noqa: i18n
    "chicken thigh": "куряче стегно|куриное бедро",  # noqa: i18n
    "chicken wing": "курячі крильця|куриные крылышки",  # noqa: i18n
    "egg": "яйця|яйцо|яйца|яйце",  # noqa: i18n
    "pancakes": "панкейки",  # noqa: i18n
    "pizza": "піца|пицца",  # noqa: i18n
    "burrito": "буріто|бурріто|буррито",  # noqa: i18n
    "ravioli": "равіолі|равиоли",  # noqa: i18n
    "taco": "тако",  # noqa: i18n
    "popcorn": "попкорн",  # noqa: i18n
    "potato chips": "чипси картопляні|чіпси картопляні|картофельные чипсы",  # noqa: i18n
    "cookie": "печиво|печенье|cookies",  # noqa: i18n
    "crackers": "крекер|крекери|крекеры",  # noqa: i18n
    "waffle": "вафля|вафлі|вафли",  # noqa: i18n
    "muffin": "мафін|маффин",  # noqa: i18n
}
_FAMILY_NAMES = {n: k for k, v in _FAMILIES.items() for n in [k, *v.split("|")]}
# Exclude incompatible processing or diet variants even if macros are similar.
_EXCLUDE = re.compile(
    r"\b(vegan|vegetarian|imitation|substitute|meatless|alternative|soy|almond milk|lactose free|dairy free|plant based|formula|babyfood|without sugar|sugar free|no sugar|no added sugar|unsweetened|sweetener|diet|sugar reduced|reduced sugar|light|без цукру|без сахара|рослинне|растительное|веганський|веганский|gluten free|infant|fortified|supplement|powder|mix|dehydrated|dried|uncooked)\b"  # noqa: i18n
)


def family_key(name):
    if not isinstance(name, str) or _EXCLUDE.search(norm(name)):
        return None
    key = _FAMILY_NAMES.get(norm(name.split(",")[0]))
    if not key:
        return None
    words = set(norm(name).split())
    preparation = tuple(
        sorted(
            words.intersection(
                {
                    "raw",
                    "fried",
                    "breaded",
                    "cooked",
                    "roasted",
                    "canned",
                    "smoked",
                    "pickled",
                    "sweetened",
                    "fruit",
                    "chocolate",
                    "vanilla",
                    "plain",
                    "greek",
                    "coated",
                    "filled",
                    "sandwich",
                    "nuts",
                }
            )
        )
    )
    return (key, preparation)


@lru_cache(maxsize=1)
def families():
    groups = {}
    lookup, profiles = tables()
    for key, ids in lookup.items():
        if not key.startswith("@"):
            continue
        groups[key[1:]] = [profiles[i] for i in ids]
    return groups


def typical(name, meal, grams):
    """Require at least three macro-compatible records and agreement per field."""
    family = family_key(name)
    if not family or not grams:
        return {}
    key = "|".join([family[0], *family[1]])
    rows = [r for r in families().get(key, []) if compatible(r, meal, grams)]
    if len(rows) < 3:
        return {}
    measured = {k: float(meal[k + "_g"]) * 100 / grams for k in ("protein", "fat", "carbs")}

    def distance(row):
        return sum(abs(row[k] - v) / max(2, v) for k, v in measured.items())

    nearest = sorted(rows, key=distance)[:7]
    common = set.intersection(*(set(row) for row in nearest))
    out = {}
    if PROTEIN <= common and all(r["protein"] > 0 for r in nearest):
        fractions = [r["animal"] / r["protein"] for r in nearest]
        if max(fractions) - min(fractions) <= 0.12:
            out["animal"] = measured["protein"] * fmean(fractions)
            out["plant"] = measured["protein"] - out["animal"]
    for k in common - PROTEIN - {"kcal", "protein", "fat", "carbs"}:
        vals = [row[k] for row in nearest]
        # Sugar content in snacks and sweets varied widely even between
        # foods with similar macros. Require a recipe for these categories.
        if k == "sugar" and (
            family[0] in {"crackers", "cookie", "ice cream", "waffle", "muffin"} or max(vals) - min(vals) > 2
        ):
            continue
        if max(vals) <= 1.6 * min(vals):
            out[k] = fmean(vals)
    return validate(out, measured)


def product_name(a, meal):
    from lib.open_food import records
    from lib.food_library import catalog

    token = str(a.get("catalog_id") or "")
    if token in catalog():
        return catalog()[token][0]
    if token.startswith(("off:", "usda:")):
        source, code, _ = token.split(":", 2)
        return records(source).get(code, {}).get("name")
    if (a.get("_source") or {}).get("kind") == "barcode" and a.get("off_amount"):
        return records("off").get(a["_source"].get("ean"), {}).get("name")
    return a.get("dish_name") or meal.get("description")


def fill(a, meal, grams, source, values, partial, evidence, parts):
    """One estimate per field. No mixing with an incomplete ingredient subtotal."""
    if not grams or not 0 < grams <= 20000 or a.get("portion_unit") == "ml":
        return
    title = product_name(a, meal)
    if source == "label" and isinstance(title, str):
        title = title.split(" · ")[0]
    row = reference(title)
    ingredients = meal.get("ingredients") or []
    if source == "estimate" and not row and len(ingredients) == 1:
        title = ingredients[0].get("name")
        row = reference(title)
    choices = []
    if compatible(row, meal, grams):
        choices.append(("analogue", validate(row)))
    elif not row:
        similar = typical(title, meal, grams)
        if similar:
            choices.append(("analogue", similar))
    if source == "estimate" and a.get("dish_name") and isinstance(a.get("dish100"), dict):
        choices.append(("ai", validate(a["dish100"])))
    for reason, profile in choices:
        guesses = scale(profile, grams)
        for key in ("added", "iodine_ug", "sodium_mg"):
            guesses.pop(key, None)
        for keys, macro in ((PROTEIN, "protein_g"), (FAT, "fat_g")):
            known = keys.intersection(values)
            total = float(meal.get(macro) or 0)
            declared = sum(guesses.get(k, 0) for k in keys)
            if (
                known - partial
                or not keys <= guesses.keys()
                or not total
                or not declared
                or declared > total * 1.35 + 0.1
                or declared < total * 0.55
            ):
                for k in keys:
                    guesses.pop(k, None)
                continue
            factor = total / declared if keys == PROTEIN else min(total / declared, 1)
            if any(guesses[k] * factor < values.get(k, 0) for k in keys):
                for k in keys:
                    guesses.pop(k, None)
                continue
            for k in keys:
                guesses[k] *= factor
        for k, value in guesses.items():
            if k in values and k not in partial:
                continue
            if k == "sugar" and not values.get("added", 0) <= value <= float(meal.get("carbs_g") or 0) + 0.1:
                continue
            if value < values.get(k, 0) or (value == 0 and k not in PROTEIN):
                continue
            values[k] = value
            evidence[k] = reason
            partial.discard(k)
            for part in parts:
                part["values"].pop(k, None)
