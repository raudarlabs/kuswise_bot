from lib.nutrient_details import attach, portion, table
from lib import off, product_labels, open_food


def test_portions():
    meal = dict(ingredients=[dict(name="apple", estimated_grams=150)], protein_g=.39, fat_g=.255, carbs_g=20.715)
    values = portion(dict(catalog_id="fdc171688"), meal)["values"]
    assert values["fiber"] == 3.6 and values["sugar"] == 15.585
    assert values["plant"] == .39 and values["animal"] == 0
    assert values["potassium_mg"] == 160.5
    assert not portion(dict(manual_nutrition=True), meal)
    item = {}
    attach(item, meal, "{")
    assert not item


def test_mixed():
    ingredient = lambda n: dict(name=n, estimated_grams=100)
    meal = dict(ingredients=[ingredient("apple"),ingredient("boiled egg"),ingredient("unknown")],
                protein_g=14, fat_g=12, carbs_g=20, sugar_g=11)
    d = portion({}, meal)
    assert d["values"]["plant"] == .26 and d["values"]["animal"] > 10
    assert "plant" in d["partial"] and "sugar" not in d["partial"]
    assert d["values"]["sugar"] == 11 and "sugar" not in d["parts"][0]["values"]
    assert not portion({}, {"ingredients":[ingredient("unrecognized")], "sugar_g":0})
    assert not portion(dict(catalog_id="private:123:x"),meal)


def test_off_code_and_barcode():
    code = next(k for k, v in table("off").items() if v.get("fiber", 0)>0 and v.get("sugar",0)>0)
    card = open_food.records("off")[code]
    product = product_labels.as_product(code, card, "off")
    analysis = off.product_to_analysis(product, 150)
    assert analysis["_source"] == {"kind": "barcode", "ean": code}
    values = portion(analysis, analysis["nutrition"])["values"]
    assert abs(values["fiber"] - table("off")[code]["fiber"] * 1.5) < .0001
    assert "plant" not in values
    assert not portion(off.product_to_analysis(product_labels.as_product(code,card,"private"),150),{})
    token = open_food.key("off",code,card)
    _, macros = open_food.resolve(None,token)
    assert macros[-2] == table("off")[code]["fiber"]
