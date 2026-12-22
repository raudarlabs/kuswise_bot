import json
from unittest.mock import patch

from lib import nutrient_priority, openai_vision
from lib.food_origins import simple_origin, usda_origin
from lib.nutrient_values import validate, ingredients
from lib.nutrient_details import portion
from scripts.build_origin_index import enrich, evidence_row


def test_composition_is_conservative():
    assert simple_origin(["milk", "water", "salt"]) == "animal"
    assert simple_origin(["oat flakes", "walnuts"]) == "plant"
    assert not simple_origin(["oat flakes", "milk"])
    assert not simple_origin(["soy", "yeast"])
    assert not simple_origin(["salt", "water"])
    assert not usda_origin("Fish, breaded, baked")
    assert not usda_origin("Rice, pudding, raw")
    assert usda_origin("Beef, steak, broiled") == "animal"
    assert not ingredients("milk https://example.com")


def test_only_declared_percentages():
    row = evidence_row(
        {"ingredients": [{"text": "milk", "percent": 75}, {"text": "oats", "percent_estimate": 25}]}
    )
    assert "pct" not in row["items"][1]
    card = dict(name="mix", protein=6, fat=4, carbs=20, kcal=140)
    refs = {"fdc171265": {"calcium_mg": 100}, "fdc173904": {"calcium_mg": 40}}
    macros = {"fdc171265": dict(protein=4, fat=3, carbs=4), "fdc173904": dict(protein=12, fat=7, carbs=68)}
    row["items"][1]["name"] = "rolled oats"
    assert not enrich(card, row, {}, refs, macros)
    row["items"][1]["pct"] = 25
    found = enrich(card, row, {}, refs, macros)
    assert found == {"animal": [3, "recipe"], "plant": [3, "recipe"], "calcium_mg": [85, "recipe"]}
    assert not enrich(dict(card, protein=15), row, {}, refs, macros)


def test_explicit_zero_and_mass_limits():
    assert validate(
        dict(sugar=0, added=4, sat=5, unsat=5, calcium_mg=0, iron_mg=True, sodium_mg=float("inf"), unknown=1),
        dict(fat=2, carbs=6),
    ) == dict(sugar=0, calcium_mg=0)


def test_ai_in_one_request_and_partial():
    sample = {
        "_source": {"kind": "barcode"},
        "catalog_id": "fdc171688",
        "ingredients": [
            dict(
                name="Meal one", estimated_grams=50, details100=dict(plant=3, sugar=4, sat=3, iron_mg=2, extra=3)
            ),
            dict(name="Meal two", estimated_grams=30),
        ],
    }
    for fn, arg in ((openai_vision.analyze_text, "meal one"), (openai_vision.analyze_photo, b"sample")):
        with patch.object(openai_vision, "chat_completion", return_value=json.dumps(sample)) as model:
            a, raw = fn(arg)
            assert model.call_count == 1 and "details100" in model.call_args.kwargs["messages"][0]["content"]
            assert a == json.loads(raw) and not set(a) & {"_source", "catalog_id"}
            info = portion(a, dict(**a, protein_g=5, carbs_g=6, fat_g=2))
            assert info["values"] == dict(plant=1.5, sat=1.5, sugar=2, iron_mg=1)
            assert set(info["estimates"]) == set(info["partial"]) == set(info["values"])
            assert info["parts"][0]["values"] == info["values"]
            assert info["evidence"]["iron_mg"] == "ai"


def test_reference_priority():
    a = dict(
        ingredients=[dict(name="apple", estimated_grams=100, details100=dict(iron_mg=444, animal=5, sugar=77))]
    )
    info = portion(a, dict(**a, protein_g=1, carbs_g=90, fat_g=1))
    assert info["values"]["iron_mg"] < 1 and info["values"]["animal"] == 0 and info["values"]["sugar"] < 15
    assert not portion(dict(a, manual_nutrition=True), a)


def test_exclude_personal_records():
    for a in [
        {"catalog_id": "private:123:test"},
        {"catalog_id": "off:notpublic:x"},
        {"catalog_id": "fdc171688", "label_data": {"composition": "apple"}},
        {"dish_name": "an apple"},
    ]:
        assert not nutrient_priority.public_key(a)


def test_label_percentage_estimates_keep_printed_values():
    from lib.nutrient_recipes import reference_macros

    a = dict(
        catalog_id="private:1:x",
        label_amount=100,
        label_data={"composition": "milk 75%, rolled oats (25%)", "details": {"calcium_mg": 88}},
    )
    refs = reference_macros()
    meal = {
        k + "_g": refs["fdc171265"][k] * 0.75 + refs["fdc173904"][k] * 0.25 for k in ("protein", "fat", "carbs")
    }
    details = portion(a, meal)
    assert details["values"]["calcium_mg"] == 88 and "calcium_mg" not in details["estimates"]
    assert details["values"]["animal"] > 0 and details["values"]["plant"] > 0
    assert details["evidence"]["fiber"] == "recipe"
    assert not portion(dict(a, portion_unit="ml"), meal)["estimates"]
