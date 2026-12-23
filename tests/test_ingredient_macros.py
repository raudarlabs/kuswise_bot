"""A new weight of one food moves the macros of that food (lib/ingredient_macros.py)."""
from __future__ import annotations

import json

import pytest

from lib import ingredient_macros as im
from lib.app_api import _scaled


def _dish(*rows, **nut):
    return {"ingredients": [{"name": n, "estimated_grams": g, "estimated_calories": c} for n, g, c in rows],
            "nutrition": nut}


PASTA_EGG = _dish(("макарони варені", 125, 185), ("варене яйце", 50, 78), ("кава", 120, 2), ("молоко", 30, 18),  # noqa: i18n
                  calories=283, protein_g=15.8, carbs_g=43.0, fat_g=5.4, fiber_g=2.5, sugar_g=2.4)


def test_more_egg_adds_protein_and_fat_not_carbs():
    out = _scaled(PASTA_EGG, [125, 100, 120, 30])["nutrition"]
    assert out["calories"] == 361
    assert out["carbs_g"] - 43.0 <= 1.0
    assert 4.5 <= out["protein_g"] - 15.8 <= 8
    assert 3 <= out["fat_g"] - 5.4 <= 6


def test_shares_add_up_and_a_whole_portion_scales_evenly():
    rows = im.split(PASTA_EGG)
    for k in im.KEYS:
        assert sum(r[k] for r in rows) == pytest.approx(PASTA_EGG["nutrition"][k], abs=0.01)
    double = _scaled(PASTA_EGG, [250, 100, 240, 60])["nutrition"]
    for k in im.KEYS:
        assert double[k] == pytest.approx(2 * PASTA_EGG["nutrition"][k], abs=0.1)
    same = _scaled(PASTA_EGG, [125, 50, 120, 30])["nutrition"]
    assert {k: same[k] for k in im.KEYS} == {k: PASTA_EGG["nutrition"][k] for k in im.KEYS}


def test_there_and_back_returns_the_numbers():
    there = _scaled(PASTA_EGG, [125, 100, 120, 30])
    back = _scaled(there, [125, 50, 120, 30])["nutrition"]
    for k in im.MACROS:
        assert back[k] == pytest.approx(PASTA_EGG["nutrition"][k], abs=0.3)
    zero = _scaled(PASTA_EGG, [125, 0, 120, 30])
    restored = _scaled(zero, [125, 50, 120, 30], base=PASTA_EGG)["nutrition"]
    for k in im.MACROS:
        assert restored[k] == pytest.approx(PASTA_EGG["nutrition"][k], abs=0.3)


def test_oil_takes_only_fat():
    a = _dish(("Салат овочевий", 200, 60), ("олія соняшникова", 20, 177),  # noqa: i18n
              calories=237, protein_g=3, carbs_g=10, fat_g=20.5, fiber_g=3, sugar_g=6)
    out = _scaled(a, [200, 0])["nutrition"]
    assert out["protein_g"] >= 2.8 and out["carbs_g"] >= 9.5 and out["fat_g"] <= 1.5


def test_unknown_foods_follow_calories_and_odd_data_does_not_break():
    a = _dish(("щось", 100, 100), ("інше", 100, 300), calories=400, protein_g=20, carbs_g=40, fat_g=16)  # noqa: i18n
    out = _scaled(a, [100, 0])["nutrition"]
    assert out["protein_g"] == pytest.approx(5, abs=0.2) and out["carbs_g"] == pytest.approx(10, abs=0.2)
    assert im.split({}) is None and im.split({"ingredients": ["x"], "nutrition": {}}) is None
    assert im.split(_dish(("чай", 200, 0), calories=0)) is None  # noqa: i18n
    odd = _dish((None, None, 50), ("сир", 0, 80), calories=130, protein_g="7", carbs_g=None, fat_g=9)  # noqa: i18n
    assert json.dumps(im.rows_json(odd))


@pytest.mark.parametrize("name, density, macro, low, high", [
    ("варене яйце", 155, 0, 11, 14), ("твердий сир", 380, 2, 26, 34), ("банан", 90, 1, 19, 25),  # noqa: i18n
    ("Варені пенне", 150, 1, 27, 33), ("куряче філе, запечене", 160, 0, 26, 34), ("cooked rice", 130, 1, 25, 31),  # noqa: i18n
    ("вареный рис", 130, 1, 25, 31), ("вершкове масло", 740, 2, 78, 85), ("кава з молоком", 25, 1, 1, 5),  # noqa: i18n
])
def test_common_foods_are_known(name, density, macro, low, high):
    found = im.make_up(name, density)
    assert found and low <= found[macro] * density <= high
