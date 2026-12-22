"""Per-portion evidence, computed on read. Missing values never imply zero."""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Reviewed single-food entries only. Never infer origin from a brand or category.
PLANTS = set("""171688 173944 171705 171711 171719 168153 167746 167747 169910 169911
169913 169097 169928 169118 169124 167762 167765 167755 169949 174683 168389 169961
169145 170379 169975 170393 169986 169998 169214 168409 169230 168421 169247 170000
170419 170427 170026 170440 168462 169291 170457 170093 170567 170162 170182 170187
170184 169414 174263 171890 173227 173735 173757 172421 174290 170685 170686 170287
169700 168874 168917 169704 168878 168894 169737 173904 173905 169655 169593 171413 171025""".split())
ANIMAL = set("""171998 173686 173709 171971 173410 173430 173414 172179 173420 170845
170848 171265 171269 171284 170894 170903 171287 173424 173423 171477 171077 172388""".split())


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
        "173904": "rolled oats|овсяные хлопья", "173905": "oatmeal with water|вівсяна каша на воді",  # noqa: i18n
        "170187": "walnuts|волоські горіхи|грецкие орехи", "172421": "cooked lentils|варена сочевиця",  # noqa: i18n
        "170440": "boiled potato|варена картопля", "171688": "apple|яблоко", "173944": "banana",  # noqa: i18n
        "171705": "avocado", "173424": "boiled egg|варене яйце|яйце куряче варене",  # noqa: i18n
        "170457": "tomato|томат", "171413": "olive oil|оливкова олія", "168409": "cucumber",  # noqa: i18n
        "173757": "cooked chickpeas|варений нут", "168878": "cooked white rice|варений білий рис",  # noqa: i18n
        "171998": "baked salmon|запечений лосось", "170686": "гречана каша|гречка варена",  # noqa: i18n
        "170567": "almonds", "170379": "broccoli", "174290": "firm tofu",
    }.items():  # noqa: i18n
        result.update(dict.fromkeys(aliases.split("|"), "fdc" + code))
    # Extend to exact full USDA names without guessing at partial strings.
    from lib.open_food import records
    for code, card in records("usda").items():
        result.setdefault(card["name"].casefold(), code)
    return result


def scaled(source, code, grams):
    if not 0 < grams <= 20000:
        return {}
    row = table(source).get(code, {})
    data = {k: v * grams / 100 for k, v in row.items() if k not in ("protein", "origin")}
    origin = "plant" if code[3:] in PLANTS else "animal" if code[3:] in ANIMAL else row.get("origin")
    if source == "usda" and origin and "protein" in row:
        protein = row["protein"] * grams / 100
        data.update(plant=protein if origin == "plant" else 0, animal=protein if origin == "animal" else 0)
    return data


def portion(a, meal):
    from lib.personalization import _portion_grams_from_analysis
    if a.get("manual_nutrition"):
        return None
    token = str(a.get("catalog_id") or "")
    barcode = a.get("_source") or {}
    ingredients = meal.get("ingredients") or []
    parts, partial = [], set()
    if token or barcode.get("kind") == "barcode":
        if token.startswith("fdc"):
            source, code = "usda", token
        elif token.startswith(("usda:", "off:")):
            source, code, _ = token.split(":", 2)
        elif barcode.get("kind") == "barcode" and (a.get("off_amount") or barcode.get("database") == "off"):
            source, code = "off", barcode["ean"]
        else:
            return None
        grams = _portion_grams_from_analysis(dict(a, ingredients=ingredients)) or a.get("off_amount") or barcode.get("amount", 0)
        values = scaled(source, code, grams)
    else:
        source = "estimate"
        values = {}
        for ing in ingredients[:60]:
            name = str(ing.get("name") or "").strip()[:120]
            code = names().get(name.casefold())
            if not code:
                continue
            data = scaled("usda", code, float(ing.get("estimated_grams") or 0))
            if data:
                parts.append({"name":name, "values":data})
                for key, v in data.items():
                    values[key] = values.get(key, 0) + v
        for key in values:
            if sum(key in part["values"] for part in parts) < len(ingredients):
                partial.add(key)
        # The saved dish estimate takes precedence over an incomplete ingredient sum.
        for key in ("fiber", "sugar"):
            v = float(meal.get(key + "_g") or 0)
            if v > 0 and (key not in values or key in partial):
                values[key] = v
                partial.discard(key)
                for part in parts:
                    part["values"].pop(key, None)
    # Never attribute more than the recorded macro to a subset of ingredients.
    for keys, macro in [(("plant", "animal"), "protein"), (("sat", "unsat"), "fat"),
                        (("sugar",), "carbs")]:
        total = sum(values.get(k, 0) for k in keys)
        limit = float(meal.get(macro+"_g") or 0)
        if total > limit + 0.1:
            for k in keys:
                if source == "estimate" and total <= limit * 1.2 and k in values:
                    values[k] *= limit/total
                    for part in parts:
                        if k in part["values"]:
                            part["values"][k] *= limit/total
                else:
                    values.pop(k, None)
                    partial.discard(k)
    if not values:
        return None
    def clean(row):
        return {k: round(v, 5) for k, v in row.items() if k in values and math.isfinite(v) and v >= 0}
    return dict(source=source, values=clean(values), partial=sorted(partial),
                parts=[dict(name=p["name"], values=clean(p["values"])) for p in parts])


def attach(item, meal, raw):
    try:
        details = portion(json.loads(raw or "{}"), meal)
        if details:
            item["details"] = details
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
        # Legacy malformed records should never block access to the diary.
        return
