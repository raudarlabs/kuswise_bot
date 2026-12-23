from datetime import datetime, timedelta

from lib.food_library import _prepare, _resize, catalog, parts_of, product, suggestion

NOW = datetime(2026, 12, 21, 11, 30)


def row(name, days, hour=11, kind="breakfast"):
    return {"name": name, "date": (NOW - timedelta(days=days)).date().isoformat(),
            "type": kind, "minute": hour * 60, "grams": 200 + days}


def test_two_days_not_two_entries():
    assert not suggestion([row("A", 1), row("A", 1)], NOW)
    assert not suggestion([row("A", 1), row("A", 15)], NOW)
    result = suggestion([row("A", 14), row("a", 1)], NOW)
    assert result["days"] == 2 and result["items"][0]["grams"] == 201
    assert not suggestion([row("A", 14), row("a", 1)], NOW, [result["key"]])


def test_combos_and_today():
    rows = [row("A", 2), row("B", 2), row("B", 1), row("A", 1)]
    assert len(suggestion(rows, NOW)["items"]) == 2
    assert not suggestion(rows + [row("C", 0)], NOW)
    assert not suggestion(rows, NOW + timedelta(hours=7))
    assert not suggestion([row("X", 2), row("X", 1, 15)], NOW)


def test_only_catalog_nutrition_is_trusted():
    ctx = type("Context", (), {"lang": "uk"})()
    assert len(catalog()) > 100
    assert product("stella-ua", "uk")["unit"] == "ml"
    for n in (-1, 0, 5001, True, 1.1, "100"):
        assert not _prepare(ctx, {"grams": n, "code": "stella-ua"})
    a, _ = _prepare(ctx, {"grams": 500, "code": "stella-ua", "calories": 1})
    assert a["nutrition"]["calories"] == 215
    assert a["nutrition"]["carbs_g"] == 23
    assert _prepare(ctx, {"grams": 150, "code": "rud-sirniki"})[0]["nutrition"]["calories"] == 300


def dish(*foods, **more):
    return dict(ingredients=[dict(name=n, estimated_grams=g, estimated_calories=c) for n, g, c in foods],
                nutrition=dict(calories=400, protein_g=20, fat_g=10, carbs_g=40, fiber_g=4, sugar_g=8), **more)


def test_combo_is_resized_food_by_food():
    a = dish(("Oatmeal", 200.4, 300), ("Honey", 10, 90), ("Americano", 250, 10))
    assert [p["grams"] for p in parts_of(a)] == [200, 10, 250]
    assert _resize(a, [200, 10, 250]) is a
    b = _resize(a, [100, 10, 250])
    assert [i["estimated_grams"] for i in b["ingredients"]] == [100, 10, 250]
    assert b["nutrition"]["calories"] == 250 and b["nutrition"]["protein_g"] == 12.5
    # Only the coffee grew: 460 g to 710 g must not turn 400 kcal into 617.
    assert _resize(a, [200, 10, 500])["nutrition"]["calories"] == 410
    c = _resize(a, [200, 10, 0])
    assert [i["name"] for i in c["ingredients"]] == ["Oatmeal", "Honey"]
    assert c["nutrition"]["calories"] == 390
    assert a["ingredients"][0]["estimated_grams"] == 200.4


def test_combo_refuses_bad_weights():
    a = dish(("Eggs", 100, 200), ("Pasta", 200, 200))
    for bad in ([100], [100, 200, 5], [0, 0], [-1, 200], [5000, 1], [True, 200], [1.5, 200], "100", {}):
        assert _resize(a, bad) is None


def test_what_has_no_parts():
    assert parts_of(dish(("Soup", 300, 200))) == []
    assert parts_of(dish(("Soup", 300, 200), ("Bread", 0, 80))) == []
    assert len(parts_of(dish(("Soup", 300, 200), ("Bread", 30, 80), ("Oil", 0, 0)))) == 2
    assert parts_of(dish(("A", 100, 1), ("B", 100, 1), portion_unit="ml")) == []
    assert parts_of(dict(ingredients=["Soup", "Bread"])) == []
