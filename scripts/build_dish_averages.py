"""Build local estimates from USDA ARS 2021–23 FNDDS At A Glance workbooks.

Download FNDDS Ingredients, Ingredient Nutrient Values, FNDDS Nutrient Values:
https://www.ars.usda.gov/northeast-area/beltsville-md-bhnrc/beltsville-human-nutrition-research-center/food-surveys-research-group/docs/fndds-download-databases/
Run with PYTHONPATH=. python scripts/build_dish_averages.py DIRECTORY
Only the USDA reference data enters this index. No diary input.
"""

import json
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path
from statistics import fmean
import xml.etree.ElementTree as XML
from lib.food_origins import norm
from lib.nutrient_values import validate

ROOT = Path(__file__).resolve().parents[1]


def rows(f):
    with zipfile.ZipFile(f) as z:
        prefix = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        strings = ["".join(el.itertext()) for el in XML.fromstring(z.read("xl/sharedStrings.xml"))]

        def column(name):
            index = 0
            for c in re.match("[A-Z]+", name)[0]:
                index = index * 26 + ord(c) - 64
            return index - 1

        for _, el in XML.iterparse(z.open("xl/worksheets/sheet1.xml")):
            if el.tag != prefix + "row":
                continue
            row = []
            for cell in el:
                col = column(cell.get("r"))
                while len(row) <= col:
                    row.append(None)
                val = cell.findtext(prefix + "v")
                if val is not None:
                    row[col] = strings[int(val)] if cell.get("t") == "s" else val
            yield row
            el.clear()


def workbook(directory, name):
    f = directory / (name + ".xlsx")
    if not f.exists():
        f = directory / ("2021-2023 FNDDS At A Glance - " + name.replace("_", " ") + ".xlsx")
    it = rows(f)
    assert "2021-2023" in next(it)[0]
    next(it)
    return it


# Disambiguate by complete phrase, not fragments. These groups contain
# comparable preparations; recipes from individual users do not enter them.
GROUPS = [
    ("27510155", "чизбургер|чізбургер|cheeseburger"),
    ("27510521", "гамбургер|hamburger"),
    ("27564000 27564001", "хот дог|хотдог|hot dog sandwich"),
    ("14640000", "бутерброд с сыром|бутерброд із сиром|сендвіч із сиром|cheese sandwich"),
    ("14640100", "гарячий бутерброд із сиром|горячий бутерброд с сыром|grilled cheese sandwich"),
    (
        "58106220 58106225 58106230",
        "піца з сиром|піца маргарита|пицца с сыром|пицца маргарита|cheese pizza|margherita pizza",
    ),
    ("58106550 58106555 58106560", "піца пепероні|пицца пепперони|пицца пеперони|pepperoni pizza"),
    ("58130015", "лазанья з м’ясом|лазанья с мясом|meat lasagna|лазанья болоньєзе|лазанья болоньезе"),
    ("58130310", "лазанья без м’яса|лазанья без мяса|meatless lasagna"),
    ("58151420", "суші з лососем|суши с лососем|нігірі з лососем|salmon nigiri|salmon sushi"),
    ("58151440", "суші з тунцем|суши с тунцом|tuna sushi"),
    ("58150320", "смажений рис із куркою|жареный рис с курицей|chicken fried rice"),
    ("71400990", "картопля фрі|картошка фри|картофель фри|french fries"),
    ("71501000", "картопляне пюре|картофельное пюре|mashed potatoes"),
    ("41205070", "хумус|хумус класичний|хумус классический|hummus"),
    ("41209000", "фалафель|falafel"),
    ("63409010", "гуакамоле|guacamole"),
    ("75601100", "пісний борщ|постный борщ|борщ без м’яса|борщ без мяса|vegetarian borscht"),
    ("41602030", "гороховий суп з м’ясом|гороховый суп с мясом"),
    ("41603010", "сочевичний суп|суп із сочевиці|чечевичный суп|суп из чечевицы|lentil soup"),
    ("58403040", "курячий суп з локшиною|куриный суп с лапшой|chicken noodle soup"),
    ("28340660", "курячий суп|куриный суп|chicken soup"),
    ("75649110", "овочевий суп|овощной суп|vegetable soup"),
    ("75607060", "грибний крем суп|грибной крем суп|cream of mushroom soup"),
    ("55100005", "панкейки|панкейк|pancakes"),
    ("51166000", "круасан|круасан класичний|круассан|croissant"),
    ("51166100", "круасан із сиром|круассан с сыром|cheese croissant"),
    ("92101900", "лате|латте|кава лате|кофе латте|latte"),
    ("92161000", "капучино|капучіно|cappuccino"),
    ("11411010", "натуральний йогурт|натуральный йогурт|plain yogurt"),
    ("14107010", "моцарела|моцарелла|mozzarella"),
    ("51401010", "житній хліб|хліб житній|ржаной хлеб|хлеб ржаной|rye bread"),
    ("51300110", "цільнозерновий хліб|хліб цільнозерновий|цельнозерновой хлеб|whole wheat bread"),
    ("25112200", "паштет з курячої печінки|паштет из куриной печени|chicken liver pate|chicken liver pâté"),
]
# Per-100 g FNDDS columns. Omit added sugar, salt-sensitive and fortified
# nutrients from analogues. Never infer missing measurements from a zero.
COLUMNS = {
    7: "sugar",
    8: "fiber",
    10: "sat",
    23: "B3_mg",
    24: "B6_mg",
    28: "B9_ug",
    30: "B12_ug",
    32: "C_mg",
    34: "E_mg",
    37: "calcium_mg",
    38: "phosphorus_mg",
    39: "magnesium_mg",
    40: "iron_mg",
    41: "zinc_mg",
    42: "copper_mg",
    43: "selenium_ug",
    44: "potassium_mg",
}
PLANT = re.compile(
    r"^(?:bread, (?:wheat|rye|white|whole.wheat)|rolls, hamburger|rice,|pasta, cooked|macaroni,|wheat flour|oats,|spices,|sugars,|vinegar,|oil,|vegetable oil|beverages, coffee|garlic|onions|carrots|tomatoes|beets|vegetables as ingredient|mirepoix|potatoes,|potato,|hummus, commercial|falafel,|beans,|lentils,|tortillas,|peanuts,|nuts,|avocados,|spinach,|broccoli,|lettuce,|cabbage,|cucumber,|peppers,|celery,|corn,|lemon juice|apples,|bananas,|blueberries,|strawberries,|oranges,|grapes,|peaches,|peas,|squash,)",
    re.I,
)
ANIMAL = re.compile(
    r"^(?:beef,|veal,|pork,|turkey,|chicken,|fish,|crustaceans,|milk,|butter,|cheese,|cheese as ingredient|cheese product, pasteurized process, american|yogurt,|cream,|egg,|eggs,|pate, chicken liver,|egg white|egg yolk)",
    re.I,
)
EXCLUDE = re.compile(
    r"\b(?:breaded|battered|burger|imitat\w+|substitute|plant.based|alternative|stew|sandwich|mixture|meal|filled|stuffed|mix|salad|flavored|soy|coconut|almond|soup|with rice|with vegetables|with milk|with cheese|with meat)\b",
    re.I,
)


def build(directory):
    foods = {r[0]: r for r in workbook(directory, "FNDDS_Nutrient_Values")}
    ingredients = defaultdict(list)
    for r in workbook(directory, "FNDDS_Ingredients"):
        ingredients[r[0]].append((r[5], r[6], float(r[7])))
    raw = {
        r[0]: float(r[4])
        for r in workbook(directory, "Ingredient_Nutrient_Values")
        if r[2] == "203" and r[4] is not None
    }
    memo = {}

    def fraction(code, depth=0):
        if depth > 8 or code not in foods:
            return None
        if code in memo:
            return memo[code]
        total = animal = unknown = 0.0
        for key, name, weight in ingredients[code]:
            if weight <= 0:
                continue
            if key in foods:
                share = fraction(key, depth + 1)
                density = float(foods[key][5])
            else:
                density = raw.get(key)
                if density is None:
                    return None
                share = None
                if not EXCLUDE.search(name):
                    if ANIMAL.match(name):
                        share = 1.0
                    elif PLANT.match(name):
                        share = 0.0
            amount = weight * density / 100
            total += amount
            if share is None:
                unknown += amount
            else:
                animal += amount * share
        # Do not treat an unidentified major source as animal or plant.
        share = animal / (total - unknown) if total > 0 and unknown <= 0.01 * total else None
        memo[code] = share
        return share

    def profile(code):
        r = foods[code]
        if any(r[i] is None for i in [4, 5, 6, 9]):
            return {}
        vals = {v: float(r[k]) for k, v in COLUMNS.items() if r[k] and float(r[k]) > 0}
        if r[11] and r[12] and float(r[11]) + float(r[12]) > 0:
            vals["unsat"] = float(r[11]) + float(r[12])
        share = fraction(code)
        if share is not None and float(r[5]) > 0:
            vals.update(plant=(1 - share) * float(r[5]), animal=share * float(r[5]))
        macros = dict(protein=float(r[5]), fat=float(r[9]), carbs=float(r[6]), kcal=float(r[4]))
        return {**macros, **validate(vals, macros)}

    profiles = {k: profile(k) for k in foods}
    unique = defaultdict(list)
    for k, r in foods.items():
        unique[norm(r[1])].append(k)
    lookup = {n: keys[0] for n, keys in unique.items() if len(keys) == 1 and n}
    for group, aliases in GROUPS:
        ids = group.split()
        if len(ids) > 1:
            common = set.intersection(*(set(profiles[i]) for i in ids))
            profiles[group] = {k: round(fmean(profiles[i][k] for i in ids), 5) for k in common}
        for alias in aliases.split("|"):
            lookup[norm(alias)] = group
    from lib.dish_estimates import family_key

    grouped = defaultdict(list)
    for k, r in foods.items():
        family = family_key(r[1])
        if family and profiles.get(k):
            grouped["@" + "|".join([family[0], *family[1]])].append(k)
    lookup.update({k: v for k, v in grouped.items() if len(v) >= 3})
    dest = ROOT / "lib/dish_averages.json"
    dest.write_text(
        json.dumps([lookup, profiles], ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
        + "\n"
    )
    print("FNDDS", len(foods), "aliases", len(lookup), "protein", sum("plant" in profiles[k] for k in foods))


if __name__ == "__main__":
    build(Path(sys.argv[1]))
