"""Format checks for the content stream's data files (WORKSTREAMS.md, stream K).

- lib/data/uk_dishes.json      Ukrainian dishes, variants, nutrition per 100 g (N16)
- lib/data/seasonal_tips.json  monthly tips and holiday-table guides (N16, 4.9)
- lib/data/food_prices_uk.json basic food prices from ATB / Silpo (N17)

The dish file carries its recipes and the USDA ingredient table, so the
nutrition numbers are recomputed here: a hand edit that breaks the link
between a recipe and its numbers fails the suite.
"""
import datetime
import json
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "lib", "data")

CYRILLIC = re.compile("[Ѐ-ӿ]")
ID_RE = re.compile(r"^[a-z0-9_]+$")
NUTRIENTS = ("kcal", "protein_g", "fat_g", "carbs_g", "fiber_g")


def _load(name):
    with open(os.path.join(DATA, name), encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture(scope="module")
def dishes():
    return _load("uk_dishes.json")


@pytest.fixture(scope="module")
def tips():
    return _load("seasonal_tips.json")


@pytest.fixture(scope="module")
def prices():
    return _load("food_prices_uk.json")


def _bilingual(obj, where):
    assert isinstance(obj, dict), where
    uk, en = obj.get("uk"), obj.get("en")
    assert isinstance(uk, str) and uk.strip(), f"{where}: empty uk"
    assert isinstance(en, str) and en.strip(), f"{where}: empty en"
    assert CYRILLIC.search(uk), f"{where}: uk text has no Cyrillic"
    assert not CYRILLIC.search(en), f"{where}: en text contains Cyrillic"


# ------------------------------------------------------------------ dishes

def test_dishes_meta_and_size(dishes):
    meta = dishes["_meta"]
    datetime.date.fromisoformat(meta["updated"])
    assert meta["sources"], "sources list must not be empty"
    assert set(meta["confidence_levels"]) >= {"calculated", "estimate"}
    assert 45 <= len(dishes["dishes"]) <= 80


def test_dish_ids_names_and_synonyms(dishes):
    ids = set()
    owner = {}
    for d in dishes["dishes"]:
        assert ID_RE.match(d["id"]), d["id"]
        assert d["id"] not in ids, f"duplicate dish id {d['id']}"
        ids.add(d["id"])
        assert d["category"] in {"soup", "main", "side", "salad", "cold", "breakfast",
                                 "bakery", "dessert", "drink"}, d["id"]
        _bilingual(d["name"], d["id"])
        syn = d["synonyms"]
        assert len(syn) >= 3, f"{d['id']}: too few synonyms"
        assert any(CYRILLIC.search(s) for s in syn), d["id"]
        assert any(not CYRILLIC.search(s) for s in syn), f"{d['id']}: no latin synonym"
        for s in syn:
            assert isinstance(s, str) and s.strip() == s and s, (d["id"], s)
            key = s.lower()
            assert owner.setdefault(key, d["id"]) == d["id"], \
                f"synonym {s!r} used by both {owner[key]} and {d['id']}"


def test_dish_variants_shape(dishes):
    for d in dishes["dishes"]:
        vs = d["variants"]
        assert 2 <= len(vs) <= 5, f"{d['id']}: {len(vs)} variants"
        assert sum(1 for v in vs if v["default"] is True) == 1, f"{d['id']}: need one default"
        vids = [v["id"] for v in vs]
        assert len(vids) == len(set(vids)), d["id"]
        seen_alias = set()
        for v in vs:
            where = f"{d['id']}.{v['id']}"
            assert ID_RE.match(v["id"]), where
            _bilingual(v["name"], where)
            _bilingual(v["portion_desc"], where + ".portion_desc")
            assert 10 <= v["portion_g"] <= 1000, where
            assert v["portion_source"] in {"estimate", "reference"}, where
            assert v["confidence"] in {"calculated", "estimate", "reference"}, where
            for a in v["aliases"]:
                assert a and a.lower() not in seen_alias, f"{where}: alias {a!r} repeats"
                seen_alias.add(a.lower())


def test_dish_nutrition_in_sane_bounds(dishes):
    bounds = {"kcal": (5, 900), "protein_g": (0, 60), "fat_g": (0, 100),
              "carbs_g": (0, 100), "fiber_g": (0, 30)}
    for d in dishes["dishes"]:
        for v in d["variants"]:
            where = f"{d['id']}.{v['id']}"
            p = v["per_100g"]
            assert set(p) == set(NUTRIENTS), where
            for n, (lo, hi) in bounds.items():
                assert isinstance(p[n], (int, float)), (where, n)
                assert lo <= p[n] <= hi, f"{where}: {n}={p[n]}"
            assert p["fiber_g"] <= p["carbs_g"] + 0.1, where
            assert p["protein_g"] + p["fat_g"] + p["carbs_g"] <= 100.5, where
            atwater = 4 * p["protein_g"] + 4 * p["carbs_g"] + 9 * p["fat_g"]
            assert abs(atwater - p["kcal"]) <= max(15, 0.15 * p["kcal"]), \
                f"{where}: kcal {p['kcal']} vs macros {atwater:.0f}"


def test_every_variant_has_source_or_estimate_flag(dishes):
    for d in dishes["dishes"]:
        for v in d["variants"]:
            src = v.get("source") or {}
            has_source = bool(src.get("reference")) and bool(src.get("method"))
            assert has_source or v["confidence"] == "estimate", f"{d['id']}.{v['id']}"


def test_ingredient_table(dishes):
    ing = dishes["ingredients"]
    assert ing
    for key, i in ing.items():
        assert ID_RE.match(key), key
        assert isinstance(i["fdc_id"], int) and i["fdc_id"] > 0, key
        assert i["usda_description"] and i["name_uk"], key
        assert i["url"].startswith("https://fdc.nal.usda.gov/"), key
        p = i["per_100g"]
        assert 0 <= p["kcal"] <= 902, key
        assert all(0 <= p[n] <= 100 for n in NUTRIENTS[1:]), key


def test_dish_nutrition_matches_recipe(dishes):
    """per_100g must equal sum(ingredients) / yield; catches hand edits."""
    ing = dishes["ingredients"]
    for d in dishes["dishes"]:
        for v in d["variants"]:
            where = f"{d['id']}.{v['id']}"
            src = v["source"]
            if src.get("method") != "recipe_calc":
                continue
            recipe, y = src["recipe"], src["yield_g"]
            assert recipe and y > 0, where
            raw = sum(r["g"] for r in recipe) + src.get("water_g", 0)
            assert 0.2 * raw <= y <= 1.6 * raw, f"{where}: yield {y} vs raw {raw}"
            for r in recipe:
                assert r["ingredient"] in ing, f"{where}: unknown {r['ingredient']}"
                assert r["g"] > 0, where
            for n in NUTRIENTS:
                total = sum(ing[r["ingredient"]]["per_100g"][n] * r["g"] / 100 for r in recipe)
                expected = total / y * 100
                tol = 1.01 if n == "kcal" else 0.11
                assert abs(v["per_100g"][n] - expected) <= tol, \
                    f"{where}: {n} {v['per_100g'][n]} != {expected:.2f}"


def test_key_dishes_present(dishes):
    ids = {d["id"] for d in dishes["dishes"]}
    for must in ("borshch", "varenyky", "holubtsi", "deruny", "syrnyky", "olivie", "kholodets",
                 "vinehret", "banosh", "nalysnyky", "pampushky", "kotleta_po_kyivsky",
                 "hrechka_z_myasom", "yushka", "kapusniak", "kutia", "uzvar", "paska"):
        assert must in ids, must


# ------------------------------------------------------------------ seasonal tips

# Words the tone rules exclude (lower-case substrings). Escaped so this file
# stays free of Cyrillic literals.
FORBIDDEN = (
    "зрив",                          # zryv
    "не можна",      # ne mozhna
    "шкідлив",       # shkidlyv-
    "заборон",       # zaboron-
    "лікує",                    # likuie (cures)
    "cheat", "forbidden", "bad food", "junk", "guilt", "cure",
)


def _texts(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _texts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _texts(v)


def test_months_cover_the_year(tips):
    months = tips["months"]
    assert sorted(m["month"] for m in months) == list(range(1, 13))
    for m in months:
        _bilingual(m["tip"], f"month {m['month']}")
        uk, en = m["in_season"]["uk"], m["in_season"]["en"]
        assert len(uk) >= 3 and len(uk) == len(en), m["month"]
        assert all(CYRILLIC.search(x) for x in uk), m["month"]
        assert not any(CYRILLIC.search(x) for x in en), m["month"]


def test_holiday_guides(tips):
    hol = {h["id"]: h for h in tips["holidays"]}
    assert {"sviatvechir_rizdvo", "novyi_rik", "velykden", "den_narodzhennia_zastillia"} <= set(hol)
    for hid, h in hol.items():
        _bilingual(h["name"], hid)
        assert h["date"]["rule"] in {"fixed", "movable", "any"}, hid
        if h["date"]["rule"] == "fixed":
            datetime.date(2027, h["date"]["month"], h["date"]["day"])
        g = h["guide"]
        for field in ("title", "intro", "closing"):
            _bilingual({"uk": g["uk"][field], "en": g["en"][field]}, f"{hid}.{field}")
        assert len(g["uk"]["tips"]) >= 3, hid
        assert len(g["uk"]["tips"]) == len(g["en"]["tips"]), hid
        for uk, en in zip(g["uk"]["tips"], g["en"]["tips"]):
            _bilingual({"uk": uk, "en": en}, f"{hid}.tip")


def test_tips_tone(tips):
    content = {"months": tips["months"], "holidays": tips["holidays"]}
    for text in _texts(content):
        low = text.lower()
        for word in FORBIDDEN:
            assert word not in low, f"tone: {word!r} in {text!r}"


# ------------------------------------------------------------------ prices

PRICE_BOUNDS = {"kg": (5, 3000), "l": (20, 1500), "pcs": (5, 500), "10pcs": (20, 300)}


def test_prices_meta(prices):
    meta = prices["_meta"]
    datetime.date.fromisoformat(meta["updated"])
    assert meta["currency"] == "UAH"
    assert meta["disclaimer_uk"] and meta["disclaimer_en"]
    assert 90 <= len(prices["items"]) <= 150


def test_price_items(prices):
    updated = datetime.date.fromisoformat(prices["_meta"]["updated"])
    ids = set()
    for it in prices["items"]:
        pid = it["id"]
        assert ID_RE.match(pid) and pid not in ids, pid
        ids.add(pid)
        _bilingual(it["name"], pid)
        assert it["unit"] in PRICE_BOUNDS, pid
        lo, hi = PRICE_BOUNDS[it["unit"]]
        assert lo <= it["price_uah"] <= hi, f"{pid}: {it['price_uah']} per {it['unit']}"
        assert it["store"] in {"ATB", "Silpo"}, pid
        assert it["source_url"].startswith(("https://www.atbmarket.com/", "https://silpo.ua/")), pid
        assert it["product"], pid
        checked = datetime.date.fromisoformat(it["checked_on"])
        assert checked <= updated, pid
        assert it["package_size"] > 0 and it["package_price_uah"] > 0, pid
        assert abs(it["price_uah"] - it["package_price_uah"] / it["package_size"]) <= 0.01, pid
        if "promo_price_uah" in it:
            assert 0 < it["promo_price_uah"] < it["price_uah"], pid


def test_price_categories_cover_basics(prices):
    cats = {it["category"] for it in prices["items"]}
    assert {"grains", "dairy", "eggs", "meat", "fish", "vegetables", "fruit", "legumes",
            "bread", "pantry"} <= cats
