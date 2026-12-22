"""Build separate per-100 reference tables from the same snapshots as build_open_food.

Open Food Facts is typed in by volunteers, so `reviewed` removes values that cannot
be true: mechanical rules plus the hand-checked list in off_rejected.json
({code: {field: [value, reason]}}). Removed means "no data", never zero. A value that
was corrected at the source since the review is kept.

`python -m scripts.build_nutrient_details --review` applies this to the committed
table without the snapshots; run `python -m scripts.build_origin_index --review` next.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import sys
import zipfile
from pathlib import Path

from scripts.build_open_food import ROOT, records

# Keep grams for macronutrients. Mineral and vitamin units are explicit.
USDA = dict(zip("1079 2000 1258 1292 1293 1087 1089 1090 1091 1092 1093 1095 1098 1100 1101 1103 1106 1109 1114 1162 1165 1166 1167 1175 1177 1178 1185 1003".split(),
                "fiber sugar sat mono poly calcium_mg iron_mg magnesium_mg phosphorus_mg potassium_mg sodium_mg zinc_mg copper_mg iodine_ug manganese_mg selenium_ug A_ug E_mg D_ug C_mg B1_mg B2_mg B3_mg B6_mg B9_ug B12_ug K_ug protein".split(), strict=True))
OFF = dict(zip("fiber sugars saturated-fat monounsaturated-fat polyunsaturated-fat calcium iron magnesium phosphorus potassium sodium zinc copper iodine manganese selenium".split(),
               list(USDA.values())[:16], strict=True))
OFF.update({"added-sugars": "added", "unsaturated-fat": "unsat"})
for name in list(USDA.values())[16:-1]:
    OFF["vitamin-" + name.split("_")[0].lower()] = name
OFF["folates"] = "B9_ug"
OFF.pop("vitamin-b9")
# The OFF taxonomy uses vitamin-pp for niacin. Do not substitute folic acid
# for total folates or phylloquinone for total vitamin K.
OFF["vitamin-pp"] = "B3_mg"


REJECTED = ROOT / "scripts/off_rejected.json"


NO_SUGAR = re.compile(r"без(?: додавання| доданого)? цукру|без(?: добавления)? сахара|sugar[- ]free|no (?:added )?sugar"  # noqa: i18n
                      r"|(?:кукурудза|кукуруза) (?:цукров|сахарн)\w*|sugar (?:snap|beet)", re.I)  # noqa: i18n
SUGAR = re.compile(r"\bцук[оі]?р(?!озам)|\bсахар(?!озам|ин)|\bsugar|\bzucker|\bsucre\b|\bcukier|\bcukr\b|сироп|syrup|sirup"  # noqa: i18n
                   r"|\bглюкоз|\bglucose|\bдекстроз|\bdextrose|\bфруктоз|\bfructose|\bмед\b|\bhoney", re.I)  # noqa: i18n


def impossible_sodium(card, row):
    """Salt typed in grams into a milligram field, or more salt than fits in 100 g."""
    sodium = row.get("sodium_mg")
    if sodium is None:
        return False
    if 0 < sodium < 2:
        return True
    return card["unit"] == "g" and card["protein"] + card["fat"] + card["carbs"] + sodium * 2.5 / 1000 > 104


def false_zeros(row, ingredients=""):
    """A form saved with every vitamin and mineral at 0, and "no added sugar"
    on a product that lists sugar or syrup among its ingredients."""
    micros = [k for k in row if k.endswith(("_mg", "_ug")) and k != "sodium_mg"]
    bad = set(micros) if len(micros) >= 8 and not any(row[k] for k in micros) else set()
    if row.get("added") == 0 and row.get("sugar", 0) > 1 and SUGAR.search(NO_SUGAR.sub(" ", ingredients)):
        bad.add("added")
    return bad


def reviewed(details, cards, evidence):
    rejected = json.loads(REJECTED.read_text(encoding="utf-8"))
    result = {}
    for code, row in details.items():
        bad = {k for k, (value, _) in rejected.get(code, {}).items()
               if k in row and math.isclose(row[k], value, rel_tol=.001, abs_tol=.0001)}
        bad |= false_zeros(row, evidence.get(code, {}).get("text", ""))
        if impossible_sodium(cards[code], row):
            bad.add("sodium_mg")
        row = {k: v for k, v in row.items() if k not in bad}
        if row:
            result[code] = row
    return result


def ingredient_evidence():
    # From the previous build_origin_index run; new products are covered on the next --review.
    return json.loads((ROOT / "public/data/off-ingredients.json").read_text())


def finish(data):
    if "mono" in data and "poly" in data:
        data["unsat"] = round(data["mono"] + data["poly"], 5)
    for key in ("mono", "poly"):
        data.pop(key, None)
    return data


def build_usda(archive):
    with zipfile.ZipFile(archive) as z:
        def rows(table):
            path = next(n for n in z.namelist() if n.endswith("/" + table + ".csv"))
            return csv.DictReader(io.TextIOWrapper(z.open(path), "utf8"))
        data = {}
        for row in rows("food_nutrient"):
            name = USDA.get(row["nutrient_id"])
            if name and row["amount"]:
                val = float(row["amount"])
                if math.isfinite(val) and val >= 0:
                    data.setdefault("fdc" + row["fdc_id"], {})[name] = val
        # Only plain ingredients with explicit preparation data, never whole mixed categories.
        plain = re.compile(r"\b(raw|boiled|dry roasted|cooked, dry heat|dried|cooked, moist heat)\b")
        exclude = re.compile(r"\b(mixed|sauce|breaded|stuffed|battered|flavored|egg|milk|cream|soup|butter|salad|mushrooms?|fungi|meat substitute)\b")
        for r in rows("food"):
            key = "fdc" + r["fdc_id"]
            name = r["description"].lower().replace("with salt", "")
            if key not in data or not plain.search(name) or exclude.search(name) or " with " in name:
                continue
            kind = int(r["food_category_id"] or 0)
            if kind in (9, 11, 12, 16, 20):
                data[key]["origin"] = "plant"
            elif kind in (5, 10, 13, 15, 17):
                data[key]["origin"] = "animal"
        return {k: finish(v) for k, v in data.items()}


def build_off(parts):
    search = json.loads((ROOT / "public/data/off-ua.json").read_text())
    result = {}
    for row in records(parts):
        code = row.get("code")
        if code not in search:
            continue
        nutrients = {n["name"]: n.get("100g") for n in row.get("nutriments") or []}
        card = search[code]
        if any(nutrients.get(k) is None or abs(nutrients[k]-card[c]) > 0.11
               for k, c in (("proteins","protein"), ("fat","fat"), ("carbohydrates","carbs"))):
            continue
        profile = {}
        for key, name in OFF.items():
            val = nutrients.get(key)
            if val is None or not math.isfinite(val) or not 0 <= val <= 100:
                continue
            # OFF exports standardized *_100g masses in grams, regardless of display unit.
            val *= 1000 if name.endswith("_mg") else 1000000 if name.endswith("_ug") else 1
            if name.endswith(("_mg","_ug")) and val > (40000 if name == "sodium_mg" else 5000):
                continue
            profile[name] = round(val, 5)
        finish(profile)
        for name, limit in (("sat","fat"), ("unsat","fat"), ("sugar","carbs"), ("added","carbs")):
            if profile.get(name, 0) > card[limit] + 0.1:
                profile.pop(name)
        if profile.get("added",0) > profile.get("sugar",100):
            profile.pop("added")
        if profile:
            result[code] = profile
    return reviewed(result, search, ingredient_evidence())


def rebuilt(args):
    if args == ["--review"]:
        path = "public/data/off-details.json"
        cards = json.loads((ROOT / "public/data/off-ua.json").read_text())
        return [(path, reviewed(json.loads((ROOT / path).read_text()), cards, ingredient_evidence()))]
    return [("lib/usda_details.json", build_usda(args[0])),
            ("public/data/off-details.json", build_off(map(Path, args[1:])))]


if __name__ == "__main__":
    for file, data in rebuilt(sys.argv[1:]):
        (ROOT / file).write_text(json.dumps(data, sort_keys=True, separators=(",",":"),allow_nan=False)+"\n")
        print(file, len(data), {k:sum(k in d for d in data.values()) for k in ("sat","sugar","fiber","unsat","calcium_mg")})
