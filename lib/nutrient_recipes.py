"""Portion-independent reference estimates for verified ingredient percentages."""

from __future__ import annotations
from functools import lru_cache
import re
from lib.food_origins import norm


# Exact food families for conservative reference matching. These are estimates.
FOODS = {
    "173904": r"вівсяні пластівці|пластівці вівсяні|овсяные хлопья|rolled oats|oat flakes|геркулес|пластівці вівсяні екстра|крупа вівсяна плющена|oatmeal flakes",  # noqa: i18n
    "170685": r"(?:крупа )?гречана(?: ядриця)?|гречка|крупа гречневая|гречана крупа",  # noqa: i18n
    "169756": r"рис(?: білий| довгозернистий| шліфований| довгозернистий шліфований| круглозернистий| басматі| басмати)?|white rice|basmati rice",  # noqa: i18n
    "168927": r"макарони|спагеті|спагетти|spaghetti|pasta|фузіллі|пенне|макаронні вироби|fusilli|penne",  # noqa: i18n
    "172420": r"сочевиця(?: червона| зелена)?|чечевица|lentils",  # noqa: i18n
    "173756": r"нут|chickpeas",  # noqa: i18n
    "168874": r"кіноа|киноа|quinoa",  # noqa: i18n
    "170567": r"мигдаль|миндаль|almonds?",  # noqa: i18n
    "170187": r"горіх волоський|волоські горіхи|волоський горіх|walnuts?",  # noqa: i18n
    "170581": r"фундук|hazelnuts?",  # noqa: i18n
    "170162": r"кеш ю|кешью|cashews?",  # noqa: i18n
    "170562": r"насіння соняшника(?: очищене)?|sunflower seeds",  # noqa: i18n
    "169414": r"насіння льону|flax seeds?",  # noqa: i18n
    "172430": r"арахіс(?: сирий)?|peanuts?",  # noqa: i18n
    "170459": r"паста томатна|томатна паста|tomato paste",  # noqa: i18n
    "170904": r"кефір(?: нежирний| класичний| знежирений)?|кефир|plain kefir",  # noqa: i18n
    "171257": r"сметана(?: класична| традиційна)?|sour cream",  # noqa: i18n
    "171304": r"йогурт грецький(?: натуральний)?|грецький йогурт|plain greek yogurt",  # noqa: i18n
    "171265": r"молоко(?: коров яче| питне| пастеризоване| ультрапастеризоване| незбиране| органічне| селянське| ультра пастеризоване)*|молоко коровье|milk|whole milk",  # noqa: i18n
    "171284": r"йогурт (?:натуральний|натуральный|білий|без наповнювача)|plain yogurt",  # noqa: i18n
    "173430": r"масло (?:солодковершкове|вершкове|сливочное)(?: екстра| селянське| несолоне| традиційне)*|unsalted butter",  # noqa: i18n
    "173414": r"(?:сир )?(?:чеддер|чедер)|cheddar(?: cheese)?",  # noqa: i18n
    "171241": r"(?:сир )?гауда|gouda",  # noqa: i18n
    "170845": r"(?:сир )?моцарел+а|mozzarella",  # noqa: i18n
    "172177": r"(?:сир )?брі|brie",  # noqa: i18n
    "173420": r"(?:сир )?фета|feta",  # noqa: i18n
    "170848": r"(?:сир )?пармезан|parmesan",  # noqa: i18n
    "171077": r"філе куряче|куряче філе|куриная грудка|chicken breast",  # noqa: i18n
    "171413": r"олія оливкова(?: extra virgin)?|оливкова олія|(?:extra virgin )?olive oil",  # noqa: i18n
    "171025": r"олія соняшникова(?: рафінована| нерафінована| дезодорована| виморожена)*|соняшникова олія|sunflower oil|huile de tournesol|масло подсолнечное",  # noqa: i18n
    "169593": r"какао порошок|cocoa powder",  # noqa: i18n
    "171688": r"яблуко|яблоко|apples?",  # noqa: i18n
    "173944": r"банан|bananas?",  # noqa: i18n
    "171705": r"авокадо|avocado",  # noqa: i18n
    "170457": r"томат|помідор|tomato",  # noqa: i18n
    "170393": r"морква|carrots?",  # noqa: i18n
    "168409": r"огірок|cucumber",  # noqa: i18n
    "170379": r"броколі|broccoli",  # noqa: i18n
    "169640": r"мед(?: натуральний)?|honey",  # noqa: i18n
    "169655": r"цукор|сахар|sugar",  # noqa: i18n
}
PATTERNS = [(k, re.compile(v)) for k, v in FOODS.items()]
ANIMAL = {
    x
    for x in (
        "171257",
        "171256",
        "170904",
        "171304",
        "171267",
        "170872",
        "173432",
        "170886",
        "170887",
        "171265",
        "171284",
        "173430",
        "173414",
        "171241",
        "170845",
        "172177",
        "173420",
        "170848",
        "171077",
    )
}


def family(name):
    text = norm(re.sub(r"\d+(?:[.,]\d+)?\s*(?:%|г\b|мл\b|кг\b|ml\b|g\b)", "", name.lower()))  # noqa: i18n
    text = re.sub(r" (?:жиру|жирності|жирности|жир)$", "", text)  # noqa: i18n
    return next((code for code, p in PATTERNS if p.fullmatch(text)), None), text


def recipe_values(card, items, references, macros):
    """A recipe is usable only with explicit weights for every ingredient."""
    if (
        len(items) > 1
        and all("pct" in i and not i.get("children") for i in items)
        and abs(sum(i["pct"] for i in items) - 100) < 0.01
    ):
        known = [(family(i["name"])[0], i["pct"] / 100) for i in items]
        if all(k and k != "169640" for k, w in known):

            def combined(k):
                return sum(macros["fdc" + x][k] * w for x, w in known)

            predicted = combined("protein")
            if predicted > 0 and all(
                abs(combined(k) - card[k]) <= max(0.6, 0.2 * card[k]) for k in ("protein", "fat", "carbs")
            ):
                estimates = {}
                common = set.intersection(*(set(references["fdc" + x]) for x, _ in known))
                for k in common - {"origin", "protein", "sodium_mg", "A_ug", "D_ug", "iodine_ug"}:
                    estimates[k] = sum(references["fdc" + x][k] * w for x, w in known)
                plant = sum(macros["fdc" + x]["protein"] * w for x, w in known if x not in ANIMAL)
                estimates.update(
                    plant=card["protein"] * plant / predicted, animal=card["protein"] * (1 - plant / predicted)
                )
                return estimates
    return {}


@lru_cache(maxsize=1)
def reference_macros():
    from lib.food_library import catalog
    from lib.open_food import records

    return {**records("usda"), **{k: dict(protein=v[4], fat=v[5], carbs=v[6]) for k, v in catalog().items()}}


def label_recipe(composition, limits):
    from lib.nutrient_details import table

    items = []
    for part in re.split(r"[,;]", re.sub(r"(?<=\d),(?=\d)", ".", composition)):
        m = re.fullmatch(r"\s*([^%\d()]+?)\s*\(?\s*(\d{1,3}(?:\.\d+)?)\s*%\s*\)?\s*", part)
        if not m or not 0 < float(m[2]) <= 100:
            return {}
        items.append({"name": m[1], "pct": float(m[2])})
    return recipe_values(limits, items, table("usda"), reference_macros())
