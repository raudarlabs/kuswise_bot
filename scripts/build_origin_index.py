"""Build separate OFF and USDA evidence indexes from matching open snapshots."""

from __future__ import annotations
import argparse
import json
import re
from collections import Counter
from pathlib import Path

from lib.food_origins import usda_origin, simple_origin
from lib.nutrient_recipes import ANIMAL, family, recipe_values
from lib.nutrient_values import validate
from scripts.build_open_food import records, ROOT

PLAIN_DAIRY = re.compile(
    r"(?:сир (?:кисломолочний|домашній|твердий|розсільний)|творог|кефір|кефир|ряжанка|сметана|вершки|молоко|молоко коров яче|йогурт грецький)(?: (?:традиційний|пастеризована|селянський|нежирний|знежирений|термостатний|класичний|кисломолочний|домашній|м яка|натуральний|органічний|органічна|питне|екстра|грецький|безлактозний))*"
)
EXCLUDE = re.compile(r"гриб|mushroom|fungus|fungi|yeast|дріждж|спірулін|spirulina|mycoprotein|algae|дрожж")
MIXED = re.compile(
    r"молок|молоч|сироват|вершк|яйц|яєч|м ясо|курят|желатин|риба|сыр|сливк|whey|egg|milk|casein|meat|cream|chicken|beef|pork|fish|honey|мед\b"
)


def evidence_row(row):
    tags = set(row.get("ingredients_analysis_tags") or [])
    text = {v["lang"]: v["text"] for v in row.get("ingredients_text") or [] if v.get("text")}
    raw = row.get("ingredients")
    items = json.loads(raw) if isinstance(raw, str) else raw

    def parse(item):
        rec = {"name": item.get("text") or "", "id": item.get("id")}
        if isinstance(item.get("percent"), (int, float)) and 0 <= item["percent"] <= 100:
            rec["pct"] = item["percent"]
        if item.get("ingredients"):
            rec["children"] = [parse(i) for i in item["ingredients"]]
        return rec

    return dict(
        text=next((text[k] for k in ("uk", "main", "ru", "en") if text.get(k)), next(iter(text.values()), "")),
        vegan="en:vegan" in tags and "en:non-vegan" not in tags,
        non_vegan="en:non-vegan" in tags,
        items=[parse(i) for i in items or []],
    )


def enrich(card, recipe, raw, references, macros):
    items = recipe.get("items", [])
    text = recipe.get("text", "").lower()
    names = [i["name"] for i in items]
    family_id, label = family(card["name"])
    # Choose a fat-matched analogue before applying the full macro checks.
    fat = card["fat"]
    if family_id == "171265" and fat < 2.6:
        family_id = "173432" if fat < 0.6 else "170872" if fat < 1.5 else "171267"
    if family_id == "171284" and fat < 2.3:
        family_id = "170887" if fat < 0.7 else "170886"
    if family_id == "171257" and fat < 16:
        family_id = "171256"
    origin = None
    if recipe.get("vegan") and text and not MIXED.search(text) and not EXCLUDE.search(text):
        origin = "plant"
    if items and all(not i.get("children") for i in items):
        identified = simple_origin(names)
        if identified and not (identified == "plant" and MIXED.search(text)):
            origin = identified
    if not text and not items and PLAIN_DAIRY.fullmatch(label) and card["carbs"] <= 7:
        origin = "animal"
    if origin == "plant" and recipe.get("non_vegan"):
        origin = None
    if EXCLUDE.search(text + " " + label):
        return {}

    def match(key):
        ref = macros["fdc" + key]
        for field in ["protein", "fat", "carbs"]:
            x, y = ref[field], card[field]
            if abs(x - y) > max(1.3, 0.28 * y):
                return False
        return abs(ref["kcal"] - card["kcal"]) <= max(15, 0.22 * card["kcal"])

    estimates = {}
    rationale = "analogue"
    same_single = (
        len(items) == 1
        and not items[0].get("children")
        and family(items[0]["name"])[0] is not None
        and family(items[0]["name"])[0] == family(card["name"])[0]
    )
    if (
        family_id
        and match(family_id)
        and ((not text and not items) or same_single or (len(items) <= 3 and origin))
    ):
        src = "animal" if family_id in ANIMAL else "plant"
        if (
            (not origin or origin == src)
            and not (src == "animal" and recipe.get("vegan"))
            and not (src == "plant" and (recipe.get("non_vegan") or MIXED.search(text)))
        ):
            if family_id != "169640":
                origin = src
            ref = references["fdc" + family_id]
            estimates = {
                k: v
                for k, v in ref.items()
                if type(v) in (int, float)
                and v > 0
                and k not in ("protein", "sodium_mg", "added", "D_ug", "A_ug", "iodine_ug")
            }
            for k in ("sat", "unsat"):
                if k in estimates and macros["fdc" + family_id]["fat"]:
                    estimates[k] *= card["fat"] / macros["fdc" + family_id]["fat"]
    elif card.get("unit", "g") == "g":
        estimates = recipe_values(card, items, references, macros)
        if estimates:
            rationale = "recipe"
    if origin and card["protein"] > 0 and "plant" not in estimates:
        estimates.update(
            plant=card["protein"] if origin == "plant" else 0, animal=card["protein"] if origin == "animal" else 0
        )
    for key in ("sat", "unsat"):
        if (
            key in estimates
            and estimates[key] + raw.get("sat" if key == "unsat" else "unsat", 0) > card["fat"] + 0.1
        ):
            estimates.pop(key)
    merged = validate({**estimates, **raw}, card)
    return {
        k: [merged[k], ("origin" if k in ("plant", "animal") and rationale != "recipe" else rationale)]
        for k in sorted(merged)
        if k not in raw and k in estimates
    }


def run(parts, partial=False, review=False):
    def read(path):
        return json.loads((ROOT / path).read_text())

    def write(path, obj):
        (ROOT / path).write_text(
            json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        )

    off = read("public/data/off-ua.json")
    raw = read("public/data/off-details.json")
    refs = read("lib/usda_details.json")
    usda = read("lib/usda_search.json")
    macros = {
        **usda,
        **{
            k: dict(kcal=v[3], protein=v[4], fat=v[5], carbs=v[6])
            for k, v in read("lib/food_catalog.json").items()
        },
    }
    more = {k: usda_origin(c["name"]) for k, c in usda.items() if not refs[k].get("origin") and c["protein"] > 0}
    write("lib/usda_origins.json", {k: v for k, v in more.items() if v})
    # A review only changes the nutrient table, so the committed ingredient
    # evidence is enough to refresh the estimates.
    seen = set(off) if review else set()
    evidence = read("public/data/off-ingredients.json") if review else {}
    for row in records(parts):
        k = row["code"]
        if k not in off:
            continue
        seen.add(k)
        recipe = evidence_row(row)
        if recipe["text"] or recipe["items"]:
            evidence[k] = recipe
    if not partial and set(off) != seen:
        raise RuntimeError(f"Missing {len(set(off) - seen)} OFF rows")
    if not review:
        write("public/data/off-ingredients.json", evidence)
    extra = {k: enrich(c, evidence.get(k, {}), raw.get(k, {}), refs, macros) for k, c in off.items() if k in seen}
    write("public/data/off-estimates.json", {k: v for k, v in extra.items() if v})
    print(
        "OFF",
        len(seen),
        len(evidence),
        "vegan",
        sum(d["vegan"] for d in evidence.values()),
        "percentages",
        sum(any("pct" in x for x in d["items"]) for d in evidence.values()),
        "USDA",
        Counter(more.values()),
        "additions",
        Counter(k for row in extra.values() for k in row),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("parts", type=Path, nargs="*")
    parser.add_argument("--partial", action="store_true")
    parser.add_argument("--review", action="store_true", help="refresh the estimates without the snapshots")
    args = parser.parse_args()
    if bool(args.parts) == args.review:
        parser.error("pass the snapshot parts or --review")
    run(args.parts, args.partial, args.review)
