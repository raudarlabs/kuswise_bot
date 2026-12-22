"""Whole dish estimates vs. direct ingredient values and package snapshots."""

import json
from unittest.mock import patch

from lib import app_api, openai_vision
from lib.dish_estimates import reference, typical
from lib.nutrient_details import portion


def meal(name, grams=100):
    r = reference(name)
    return dict(
        ingredients=[dict(name=name, estimated_grams=grams)],
        calories=r["kcal"] * grams / 100,
        **{k + "_g": r[k] * grams / 100 for k in ("protein", "fat", "carbs")},
    )


def test_reference_dishes_scaled():
    for name in ["суші з лососем", "чізбургер", "лазанья з м'ясом", "хумус", "гамбургер"]:
        m = meal(name, 175)
        out = portion({"dish_name": name}, m)
        assert out["evidence"]["plant"] == "analogue"
        assert abs(out["values"]["plant"] + out["values"]["animal"] - m["protein_g"]) < 0.001
        assert not out["parts"]
        assert "added" not in out["values"]
        assert abs(out["values"]["sat"] - reference(name)["sat"] * 1.75) < 0.001
        assert not portion({"dish_name": name}, dict(m, fat_g=120))
        assert not portion({"dish_name": name, "manual_nutrition": True}, m)


def test_typical_comparable_products_and_exclusions():
    assert typical("молоко", dict(protein_g=3, fat_g=1, carbs_g=5), 100)["animal"] == 3
    for n in ["milk, soy", "Milk, infant formula", "unknown", "молоко мигдалеве", "паштет"]:
        assert not typical(n, dict(protein_g=3, fat_g=1, carbs_g=5), 100)
    assert not typical("молоко", dict(protein_g=20, fat_g=29, carbs_g=1), 100)


def test_reviewed_label_wins_and_milliliters_not_grams():
    a = dict(
        catalog_id="private:123:v",
        dish_name="Хумус · Brand",
        label_data={"details": {"fiber": 0, "sugar": 1, "iron_mg": 9}},
    )
    m = meal("хумус")
    info = portion(a, m)
    assert info["values"]["iron_mg"] == 9 and info["values"]["fiber"] == 0
    assert not {"iron_mg", "fiber", "sugar"}.intersection(info["estimates"])
    assert info["evidence"]["animal"] == "analogue"
    assert not portion(dict(a, portion_unit="ml"), m)["estimates"]


def test_single_request_and_no_double_counting_partial_components():
    a = dict(
        dish_name="Test recipe",
        ingredients=[dict(name="boiled egg", estimated_grams=50), dict(name="remainder", estimated_grams=150)],
        dish100=dict(plant=2, animal=6, iron_mg=3, added=5, sodium_mg=100, other=42),
    )
    with patch.object(openai_vision, "chat_completion", return_value=json.dumps(a)) as model:
        a, raw = openai_vision.analyze_text("recipe")
        assert model.call_count == 1 and "dish100" in model.call_args.kwargs["messages"][0]["content"]
        assert "other" not in json.loads(raw)["dish100"]
    m = dict(ingredients=a["ingredients"], protein_g=16, fat_g=12, carbs_g=15)
    d = portion(a, m)
    assert d["values"]["animal"] == 12 and d["values"]["plant"] == 4
    assert d["evidence"]["plant"] == "ai" and "animal" not in d["partial"]
    assert d["values"]["iron_mg"] == 6 and all("animal" not in p["values"] for p in d["parts"])
    assert "added" not in d["values"] and d["values"].get("sodium_mg") != 200
    assert "dish100" not in app_api._scaled(a, [40, 150])
    assert app_api._scaled(a, [100, 300])["dish100"] == a["dish100"]


def test_no_whole_dish_override_or_invented_ratio():
    a = dict(dish_name="test", dish100=dict(plant=10, animal=0, iron_mg=4))
    m = dict(ingredients=[dict(name="boiled egg", estimated_grams=100)], protein_g=12.58, fat_g=11, carbs_g=2)
    d = portion(a, m)
    assert d["values"]["animal"] == 12.58 and d["values"]["plant"] == 0
    assert d["values"]["iron_mg"] != 4
    m["ingredients"] = [dict(name="unknown", estimated_grams=100)]
    assert not portion({"dish_name": "unknown"}, m)


def test_do_not_estimate_sugar_across_incompatible_recipes():
    for name in ("Yogurt, no added sugar", "йогурт, без цукру", "Milk, dairy free"):
        assert not typical(name, dict(protein_g=3, fat_g=1, carbs_g=5), 100)
    cookie = typical("Cookie, chocolate", dict(protein_g=5, fat_g=20, carbs_g=70), 100)
    assert "sugar" not in cookie
