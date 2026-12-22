"""Conservative ingredient evidence. Unknown and mixed sources remain unassigned."""

from __future__ import annotations

import re
import unicodedata


def norm(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", value).split())


# Only whole, recognizable ingredients. This is not an allergen or vegan guarantee.
PLANT = re.compile(
    r"^(?:wheat flour|rye flour|wheat|durum wheat semolina|oats?|oat flakes|rolled oats|rice|buckwheat|"
    r"corn|maize|wheat gluten|pea protein|soy(?:a)?(?: protein| flour| beans?)?|cocoa(?: powder| mass)?|"
    r"almonds?|walnuts?|hazelnuts?|peanuts?|sunflower seeds?|tomato(?:es| paste)?|potatoes?|onions?|"
    r"олія соняшникова|борошно (?:пшеничне|житнє)(?: вищого ґатунку| вищого гатунку)?|пшениця|овес|"  # noqa: i18n
    r"вівсяні пластівці|пластівці вівсяні|рис|арахіс|соя|кукурудза|гречка|горох|сочевиця|нут|"  # noqa: i18n
    r"какао порошок|картопля|цибуля(?: ріпчаста)?|морква|часник|томати|томатна паста|родзинки|мигдаль|"  # noqa: i18n
    r"вода|гречневая крупа|овсяные хлопья|мука пшеничная|фундук|соєвий білок|білок соєвий)$"  # noqa: i18n
)  # noqa: i18n
ANIMAL = re.compile(
    r"^(?:(?:whole |skimmed |skim |pasteurised |pasteurized |powdered |cow s )?(?:milk|cream)(?: powder)?|"
    r"whey(?: powder| protein(?: isolate| concentrate)?)?|casein|milk protein|eggs?|egg white|chicken(?: breast)?|"
    r"pork|beef|salmon|tuna|cheese|yogurt|cottage cheese|"
    r"молоко(?: коров яче)?(?: незбиране| нормалізоване| пастеризоване| знежирене| сухе| цельное| коровье)*|"  # noqa: i18n
    r"вершки(?: пастеризовані)?|сир кисломолочний|сироватка(?: молочна)?|яйця(?: курячі)?|свинина|яловичина|курятина|молочний білок)$"  # noqa: i18n
)  # noqa: i18n
NEUTRAL = re.compile(
    r"^(?:water|salt|sugar|sea salt|sunflower oil|citric acid|rapeseed oil|olive oil|"
    r"сіль(?: кухонна)?|соль|цукор|сахар|вода(?: питна)?|олія соняшникова|лимонна кислота)$"  # noqa: i18n
)  # noqa: i18n


def simple_origin(items):
    kinds = set()
    for item in items:
        n = norm(item)
        if NEUTRAL.fullmatch(n):
            continue
        if PLANT.fullmatch(n):
            kinds.add("plant")
        elif ANIMAL.fullmatch(n):
            kinds.add("animal")
        else:
            return None
    return next(iter(kinds)) if len(kinds) == 1 else None


def usda_origin(text):
    n = text.casefold()
    if re.search(
        r"\b(with (?!salt\b|skin\b|bone\b)|mix(?:ed|ture)?|stuffed|sauce|salad|battered|breaded|flavored|"
        r"seasoned|sandwich|stew|meal replacement|marinated|burger|soup|substitute|glazed|gravy|loaf|"
        r"shake|coated|imitation|spread|sausage|nuggets|pizza|pie|vegetarian|vegan|burrito|"
        r"fast foods|formula|soy|beans|soybeans|wheat|cheese food|egg product|mushrooms?|fungi)\b",
        n,
    ):
        return None
    if re.match(
        r"^(beef|veal|pork|lamb|goat|chicken|turkey|duck|goose|game meat|fish|crustaceans|mollusks|finfish),", n
    ):
        if re.search(
            r"\b(raw|cooked|lean|roasted|braised|broiled|grilled|baked|smoked|canned|fillet|loin|flesh|cut|steak|meat only|meat and skin)\b",
            n,
        ) and not re.search(r"\b(fried|breading|wheat|cured, prepared|bbq|coating|coated|bread|rice)\b", n):
            return "animal"
    if re.match(
        r"^(cheese, (cheddar|brie|blue|mozzarella|parmesan|feta|camembert|gouda|swiss|cottage|ricotta|provolone)|egg, (whole|white|yolk)|milk, (whole|nonfat|reduced fat|lowfat)|yogurt, (greek, )?plain)\b",
        n,
    ):
        return "animal"
    if re.match(
        r"^(nuts|seeds|almonds|apples|pears|peaches|cherries|blueberries|strawberries|oranges|pineapple|"
        r"rice|oats|oat bran|barley|millet|quinoa|lentils|peas|chickpeas|peas, green|peanuts|corn|"
        r"spinach|cabbage|onions|potatoes|tomatoes|mangos|grapes|carrots|broccoli|cauliflower|spices),",
        n,
    ):
        if not re.search(
            r"\b(butter|cream|milk|chocolate|eggs?|meat|cheese|dairy|dessert|beef|chicken|pudding|bread|bakery|meatless|yogurt|sour|bacon|ham)\b",
            n,
        ):
            return "plant"
    return None
