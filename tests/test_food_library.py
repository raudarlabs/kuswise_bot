from datetime import datetime, timedelta

from lib.food_library import _prepare, catalog, product, suggestion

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
