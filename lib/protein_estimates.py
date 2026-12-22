"""Last-resort protein estimates for ordinary, named foods in free-form meals."""

from __future__ import annotations

from statistics import fmean

from lib.food_origins import norm

# Dominant source in plain foods. Never use search substrings, branded variants,
# inferred percentages from a name, or an unrelated user's meal as a recipe.
# Each family contains comparable USDA SR foods. Only their protein is used.
_FAMILIES = {
    "rye": ("plant", ("172684",), "житній хліб|хліб житній|ржаной хлеб|хлеб ржаной|rye bread"),  # noqa: i18n
    "white": ("plant", ("174924",), "білий хліб|белый хлеб|white bread"),  # noqa: i18n
    "whole": ("plant", ("172688",), "цільнозерновий хліб|цельнозерновой хлеб|whole wheat bread"),  # noqa: i18n
    "baguette": ("plant", ("172675",), "багет|французький багет|багет французский|baguette"),  # noqa: i18n
    "chicken_pate": (
        "animal",
        ("172928", "172930"),
        "курячий паштет|паштет курячий|паштет з курки|паштет з курячого м’яса|паштет з м’ясом курки|"  # noqa: i18n
        "куриный паштет|паштет куриный|паштет из курицы|паштет из куриного мяса|chicken pâté|chicken pate",  # noqa: i18n
    ),  # noqa: i18n
    "liver_pate": (
        "animal",
        ("172928",),
        "паштет з курячої печінки|паштет из куриной печени|chicken liver pâté|chicken liver pate",  # noqa: i18n
    ),  # noqa: i18n
    "omelette": ("animal", ("172185",), "омлет|яєчний омлет|яичный омлет|plain omelette|omelet|omelette"),  # noqa: i18n
    "chicken": (
        "animal",
        ("171477", "172388", "171117"),
        "курка|куряче м’ясо|м’ясо курки|отварная курица|курица|куриное мясо|chicken|cooked chicken|chicken meat",  # noqa: i18n
    ),  # noqa: i18n
    "milk": ("animal", ("171265", "171269"), "молоко|коров’яче молоко|коровье молоко|milk|cow's milk"),  # noqa: i18n
    "eggs": ("animal", ("171287", "173424"), "яйце|яйця|яйцо|яйца|курячі яйця|куриные яйца|egg|eggs"),  # noqa: i18n
    "carrot": ("plant", ("170393", "170394"), "морква|морквина|морковь|морковка|carrot|carrots"),  # noqa: i18n
    "onion": ("plant", ("170000", "170001"), "цибуля|цибуля ріпчаста|лук|лук репчатый|onion|onions"),  # noqa: i18n
    "lentils": ("plant", ("172421",), "варена сочевиця|сочевиця варена|вареная чечевица|cooked lentils"),  # noqa: i18n
    "chickpeas": ("plant", ("173757",), "варений нут|нут варений|вареный нут|cooked chickpeas"),  # noqa: i18n
    "buckwheat": (
        "plant",
        ("170686",),
        "варена гречка|гречана каша|вареная гречка|гречневая каша|cooked buckwheat",  # noqa: i18n
    ),  # noqa: i18n
    "rice": ("plant", ("168878",), "варений рис|рис варений|вареный рис|рис отварной|cooked rice"),  # noqa: i18n
}
_BY_NAME = {norm(name): key for key, (_, _, aliases) in _FAMILIES.items() for name in aliases.split("|")}
_BY_CODE = {"fdc" + refs[0]: key for key, (_, refs, _) in _FAMILIES.items() if len(refs) == 1}


def _density(key, table):
    source, refs, _ = _FAMILIES[key]
    return source, fmean(table["fdc" + ref]["protein"] for ref in refs)


def _recipe(groups, table):
    """Percentages by mass, with equal shares within an unspecified remainder group."""
    if not isinstance(groups, list) or not 1 <= len(groups) <= 12:
        return None
    out = {"animal": 0.0, "plant": 0.0}
    total = 0.0
    for g in groups:
        if not isinstance(g, dict):
            return None
        pct, foods = g.get("percent"), g.get("foods")
        if (
            type(pct) not in (float, int)
            or not 0 < pct <= 100
            or not isinstance(foods, list)
            or not 1 <= len(foods) <= 10
        ):
            return None
        total += pct
        for food in foods:
            if not isinstance(food, str) or food not in _FAMILIES:
                return None
            kind, density = _density(food, table)
            out[kind] += density * pct / (100 * len(foods))
    return out if abs(total - 100) < 0.01 else None


def estimate(ingredient, code, table):
    recipe = _recipe(ingredient.get("protein_recipe"), table)
    if recipe:
        return recipe, "recipe"
    key = _BY_CODE.get(code) or _BY_NAME.get(norm(str(ingredient.get("name") or "")[:120]))
    if not key:
        return {}, None
    kind, density = _density(key, table)
    result = {"animal": 0.0, "plant": 0.0}
    result[kind] = density
    return result, "analogue"


def fit(parts, estimated, recipes, count, protein):
    """Split the available balance over estimated ingredients only, in proportion
    to their expected contributions. Do not distribute unknown foods' protein."""
    if not estimated or protein <= 0:
        return
    if len(parts) != count or not all({"plant", "animal"} <= p["values"].keys() for p in parts):
        # With missing ingredients leave a remainder and prefer any known amounts.
        known = sum(
            p["values"].get(k, 0) for i, p in enumerate(parts) if i not in estimated for k in ("plant", "animal")
        )
        guessed = sum(parts[i]["values"][k] for i in estimated for k in ("plant", "animal"))
        if known + guessed > protein:
            for i in estimated:
                for key in ("animal", "plant"):
                    parts[i]["values"].pop(key, None)
        return

    def amount(i):
        v = parts[i]["values"]
        return v["plant"] + v["animal"]

    # For a specified mixed recipe use its ratio only on the balance left by
    # the other ingredients, whose per-portion estimates are already known.
    if recipes and sum(amount(i) for i in range(count) if i not in recipes) < protein:
        estimated = recipes
    budget = protein - sum(amount(i) for i in range(count) if i not in estimated)
    weight = sum(amount(i) for i in estimated)
    if budget <= 0 or weight <= 0:
        for i in estimated:
            for key in ("animal", "plant"):
                parts[i]["values"].pop(key, None)
        return
    for i in estimated:
        for key in ("animal", "plant"):
            parts[i]["values"][key] *= budget / weight
