"""Per-portion evidence, computed on read. Missing values never imply zero."""

from __future__ import annotations

import json
import math
import re

from lib import dish_estimates, protein_estimates
from lib.food_origins import norm, simple_origin
from lib.nutrient_values import scale, validate
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Reviewed single-food entries only. Never infer origin from a brand or category.
PLANTS = set(
    """171688 173944 171705 171711 171719 168153 167746 167747 169910 169911
169913 169097 169928 169118 169124 167762 167765 167755 169949 174683 168389 169961
169145 170379 169975 170393 169986 169998 169214 168409 169230 168421 169247 170000
170419 170427 170026 170440 168462 169291 170457 170093 170567 170162 170182 170187
170184 169414 174263 171890 173227 173735 173757 172421 174290 170685 170686 170287
169700 168874 168917 169704 168878 168894 169737 173904 173905 169655 169593 171413 171025""".split()
)
ANIMAL = set(
    """171998 173686 173709 171971 173410 173430 173414 172179 173420 170845
170848 171265 171269 171284 170894 170903 171287 173424 173423 171477 171077 172388""".split()
)


@lru_cache(maxsize=2)
def table(source):
    path = "lib/usda_details.json" if source == "usda" else "public/data/off-details.json"
    return json.loads((ROOT / path).read_text())


@lru_cache(maxsize=1)
def names():
    from lib.food_library import catalog

    result = {}
    for code, card in catalog().items():
        if code.startswith("fdc"):
            for name in card[:2]:
                result[name.casefold()] = code
    for code, aliases in {
        "173904": "rolled oats|овсяные хлопья",  # noqa: i18n
        "173905": "oatmeal with water|вівсяна каша на воді",  # noqa: i18n
        "170187": "walnuts|волоські горіхи|грецкие орехи",  # noqa: i18n
        "172421": "cooked lentils|варена сочевиця",  # noqa: i18n
        "170440": "boiled potato|варена картопля",  # noqa: i18n
        "171688": "apple|яблоко",  # noqa: i18n
        "173944": "banana",  # noqa: i18n
        "171705": "avocado",
        "173424": "boiled egg|варене яйце|яйце куряче варене",  # noqa: i18n
        "170457": "tomato|томат",  # noqa: i18n
        "171413": "olive oil|оливкова олія",  # noqa: i18n
        "168409": "cucumber",  # noqa: i18n
        "173757": "cooked chickpeas|варений нут",  # noqa: i18n
        "168878": "cooked white rice|варений білий рис",  # noqa: i18n
        "171998": "baked salmon|запечений лосось",  # noqa: i18n
        "170686": "гречана каша|гречка варена",  # noqa: i18n
        "170567": "almonds",
        "170379": "broccoli",
        "174290": "firm tofu",
    }.items():  # noqa: i18n
        result.update(dict.fromkeys(aliases.split("|"), "fdc" + code))
    # Extend to exact full USDA names without guessing at partial strings.
    from lib.open_food import records

    for code, card in records("usda").items():
        result.setdefault(card["name"].casefold(), code)
    return result


# Full ingredient phrases only. Keep preparation and species, and never match
# an entire recipe just because one word (e.g. "egg") appears inside it.
@lru_cache(maxsize=1)
def _ingredient_phrases():
    index = {}

    def add(code, *phrases):
        for phrase in phrases:
            key = tuple(sorted(norm(phrase).replace("ё", "е").split()))  # noqa: i18n
            index[key] = "fdc" + code

    for egg, cooked, chicken in (
        ("яйце", "варене", "куряче"),  # noqa: i18n
        ("яйця", "варені", "курячі"),  # noqa: i18n
        ("яйцо", "вареное", "куриное"),  # noqa: i18n
        ("яйца", "вареные", "куриные"),  # noqa: i18n
        ("egg", "boiled", "chicken"),
        ("eggs", "boiled", "chicken"),
    ):
        for kind in ("", chicken):
            add("173424", f"{cooked} {kind} {egg}")
            if egg in ("egg", "eggs"):
                add("173424", f"hard boiled {kind} {egg}")
            elif egg in ("яйцо", "яйца"):  # noqa: i18n
                add("173424", f"{kind} {egg} вкрутую", f"{kind} {egg} {cooked} вкрутую")  # noqa: i18n
            else:
                add("173424", f"{kind} {egg} круто", f"{kind} {egg} {cooked} круто")  # noqa: i18n
    for food, cooked, modifiers in (
        ("макарони", "варені відварені", ("", "з твердих сортів пшениці", "з твердої пшениці")),  # noqa: i18n
        ("макароны", "вареные отварные", ("", "из твердых сортов пшеницы", "из твердой пшеницы")),  # noqa: i18n
        ("pasta", "cooked boiled", ("", "durum wheat")),
    ):
        for prep in cooked.split():
            for modifier in modifiers:
                add("169737", f"{food} {prep} {modifier}")
    add(
        "168409",
        "свіжий огірок",  # noqa: i18n
        "свіжі огірки",  # noqa: i18n
        "свежий огурец",  # noqa: i18n
        "свежие огурцы",  # noqa: i18n
        "fresh cucumber",
        "fresh cucumbers",
    )  # noqa: i18n
    add("172684", "житній хліб", "ржаной хлеб", "rye bread")  # noqa: i18n
    add("173430", "вершкове масло", "сливочное масло", "несолоне вершкове масло", "unsalted butter")  # noqa: i18n
    return index


def ingredient_code(name):
    exact = names().get(name.casefold())
    if exact:
        return exact
    key = tuple(sorted(norm(name).replace("ё", "е").split()))  # noqa: i18n
    return _ingredient_phrases().get(key)


@lru_cache(maxsize=2)
def enrichment(source):
    filename = "lib/usda_origins.json" if source == "usda" else "public/data/off-estimates.json"
    return json.loads((ROOT / filename).read_text())


def scaled(source, code, grams):
    if not 0 < grams <= 20000:
        return {}
    row = table(source).get(code, {})
    data = {k: v * grams / 100 for k, v in row.items() if k not in ("protein", "origin")}
    origin = (
        "plant"
        if code[3:] in PLANTS
        else "animal"
        if code[3:] in ANIMAL
        else row.get("origin") or (enrichment(source).get(code) if source == "usda" else None)
    )
    if source == "usda" and origin and "protein" in row:
        protein = row["protein"] * grams / 100
        data.update(plant=protein if origin == "plant" else 0, animal=protein if origin == "animal" else 0)
    if source == "off":
        for k, (value, _) in enrichment(source).get(code, {}).items():
            data.setdefault(k, value * grams / 100)
    return data


def package(record, grams, meal, unit):
    limits = {key: float(meal.get(key + "_g") or 0) * 100 / grams for key in ("protein", "carbs", "fat")}
    direct = validate(record.get("details"), limits)
    composition = record.get("composition") or ""
    origin = simple_origin(re.split(r"[,;]", re.sub(r"\(?\d+(?:[.,]\d+)?\s*%\)?", "", composition)))
    evidence = {}
    if origin and "animal" not in direct and "plant" not in direct and limits["protein"] > 0:
        direct.update(plant=0, animal=0)
        direct[origin] = limits["protein"]
        evidence.update(plant="origin", animal="origin")
    if "%" in composition and unit == "g":
        from lib.nutrient_recipes import label_recipe

        estimated = label_recipe(composition, limits)
        if "plant" in direct or "animal" in direct:
            estimated.pop("plant", None)
            estimated.pop("animal", None)
        for key, value in validate({**estimated, **direct}, limits).items():
            if key not in direct:
                direct[key] = value
                evidence[key] = "recipe"
    return scale(direct, grams), evidence


def portion(a, meal):
    from lib.personalization import _portion_grams_from_analysis

    if a.get("manual_nutrition"):
        return None
    token = str(a.get("catalog_id") or "")
    barcode = a.get("_source") or {}
    ingredients = meal.get("ingredients") or []
    parts, partial, evidence = [], set(), {}
    if a.get("label_data") and (
        token.startswith(("private:", "pending:", "verified:")) or barcode.get("kind") == "barcode"
    ):
        grams = _portion_grams_from_analysis(dict(a, ingredients=ingredients)) or a.get("label_amount")
        if not grams or not 0 < grams <= 20000:
            return None
        source = "label"
        values, evidence = package(a["label_data"], grams, meal, a.get("portion_unit", "g"))
    elif (
        token.startswith(("private:", "pending:", "verified:"))
        or (barcode.get("kind") == "barcode" and not a.get("off_amount") and barcode.get("database") != "off")
    ) and a.get("dish_name"):
        source = "label"
        grams = _portion_grams_from_analysis(dict(a, ingredients=ingredients)) or a.get("label_amount")
        values = {}
    elif token or barcode.get("kind") == "barcode":
        if token.startswith("fdc"):
            source, code = "usda", token
        elif token.startswith(("usda:", "off:")):
            source, code, _ = token.split(":", 2)
        elif barcode.get("kind") == "barcode" and (a.get("off_amount") or barcode.get("database") == "off"):
            source, code = "off", barcode["ean"]
        else:
            return None
        grams = (
            _portion_grams_from_analysis(dict(a, ingredients=ingredients))
            or a.get("off_amount")
            or barcode.get("amount", 0)
        )
        values = scaled(source, code, grams)
        if source == "off":
            evidence = {
                k: why
                for k, (_, why) in enrichment("off").get(code, {}).items()
                if k not in table("off").get(code, {})
            }
        elif "plant" in values:
            evidence.update(plant="origin", animal="origin")
        elif "animal" not in values:
            split, method = protein_estimates.estimate({}, code, table("usda"))
            protein = float(meal.get("protein_g") or 0)
            if split and protein > 0:
                values.update({k: protein * v / sum(split.values()) for k, v in split.items()})
                evidence.update(plant=method, animal=method)
    else:
        source = "estimate"
        values = {}
        approximate = set()
        recipe_parts = set()
        total_grams = _portion_grams_from_analysis(dict(a, ingredients=ingredients))
        for ing in ingredients[:60]:
            name = str(ing.get("name") or "").strip()[:120]
            code = ingredient_code(name)
            grams = float(ing.get("estimated_grams") or 0)
            if not 0 < grams <= 20000:
                continue
            data = scaled("usda", code, grams) if code else {}
            predictions = validate(ing.get("details100"))
            if code:
                # A generic match cannot certify salt content or fortification.
                if code in ("fdc169737", "fdc173430") and name.casefold() not in names():
                    data.pop("sodium_mg", None)
                    if code == "fdc169737":
                        for k in ("iron_mg", "B1_mg", "B2_mg", "B3_mg", "B9_ug"):
                            data.pop(k, None)
                # Paired amounts from different methods need not be consistent.
                for pair in (("plant", "animal"), ("sat", "unsat")):
                    if any(k in data for k in pair):
                        for k in pair:
                            predictions.pop(k, None)
            for k, v in scale(predictions, grams).items():
                if k not in data:
                    data[k] = v
                    evidence[k] = "ai"
            if not code and not ing.get("protein_recipe") and len(ingredients) > 1:
                profile = dish_estimates.reference(name)
                kcal = float(ing.get("estimated_calories") or 0) * 100 / grams
                if profile and (not kcal or abs(profile["kcal"] - kcal) <= max(25, 0.25 * kcal)):
                    for k, v in scale(validate(profile), grams).items():
                        if (
                            k in data
                            or k in ("added", "sodium_mg", "iodine_ug")
                            or k in dish_estimates.PROTEIN
                            and dish_estimates.PROTEIN.intersection(predictions)
                            or k in dish_estimates.FAT
                            and dish_estimates.FAT.intersection(predictions)
                        ):
                            continue
                        data[k] = v
                        evidence.setdefault(k, "analogue")
                        if k == "animal":
                            approximate.add(len(parts))
            if not {"animal", "plant"}.intersection(data):
                split, method = protein_estimates.estimate(ing, code, table("usda"))
                if split:
                    data.update(scale(split, grams))
                    approximate.add(len(parts))
                    if method == "recipe":
                        recipe_parts.add(len(parts))
                    for k in split:
                        if method == "recipe" or k not in evidence:
                            evidence[k] = method
            if data:
                parts.append({"name": name, "values": data})
        protein_estimates.fit(
            parts, approximate, recipe_parts, len(ingredients), float(meal.get("protein_g") or 0)
        )
        for part in parts:
            for key, v in part["values"].items():
                values[key] = values.get(key, 0) + v
        for key in values:
            if sum(key in part["values"] for part in parts) < len(ingredients):
                partial.add(key)
        # Zero from only the known ingredients cannot establish a zero
        # for the whole dish when another ingredient is unclassified.
        for key in partial:
            if values[key] == 0:
                values.pop(key)
        # The saved dish estimate takes precedence over an incomplete ingredient sum.
        for key in ("fiber", "sugar"):
            v = float(meal.get(key + "_g") or 0)
            if v > 0 and (key not in values or key in partial):
                values[key] = v
                evidence[key] = "ai"
                partial.discard(key)
                for part in parts:
                    part["values"].pop(key, None)
    dish_estimates.fill(
        a, meal, total_grams if source == "estimate" else grams, source, values, partial, evidence, parts
    )
    # Never attribute more than the recorded macro to a subset of ingredients.
    for keys, macro in [
        (("plant", "animal"), "protein"),
        (("sat", "unsat"), "fat"),
        (("sugar",), "carbs"),
        (("added",), "carbs"),
    ]:
        total = sum(values.get(k, 0) for k in keys)
        limit = float(meal.get(macro + "_g") or 0)
        if total > limit + 0.1:
            for k in keys:
                if source == "estimate" and total <= limit * 1.2 and k in values:
                    values[k] *= limit / total
                    for part in parts:
                        if k in part["values"]:
                            part["values"][k] *= limit / total
                else:
                    values.pop(k, None)
                    partial.discard(k)
    if values.get("added", 0) > values.get("sugar", math.inf):
        values.pop("added", None)
    if not values:
        return None

    def clean(row):
        return {k: round(v, 5) for k, v in row.items() if k in values and math.isfinite(v) and v >= 0}

    values = clean(values)
    if not values:
        return None
    estimates = sorted(values if source == "estimate" else values.keys() & evidence.keys())
    return dict(
        source=source,
        values=values,
        partial=sorted(partial & values.keys()),
        estimates=estimates,
        evidence={k: evidence[k] for k in estimates if k in evidence},
        parts=[dict(name=p["name"], values=clean(p["values"])) for p in parts],
    )


def attach(item, meal, raw):
    try:
        details = portion(json.loads(raw or "{}"), meal)
        if details:
            item["details"] = details
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        # Legacy malformed records should never block access to the diary.
        return
