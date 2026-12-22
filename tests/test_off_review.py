"""Open Food Facts is typed in by volunteers: values that cannot be true stay out."""
import json

import pytest

from lib import open_food
from lib.nutrient_details import enrichment, table
from scripts import build_nutrient_details as build

CARD = dict(unit="g", protein=4, fat=8, carbs=29)


@pytest.mark.parametrize("sodium,carbs,bad", [
    (40000, 29, True),    # ice cream that is 100 g of salt per 100 g
    (.9, 29, True),       # salt in grams typed as milligrams
    (0, 29, False), (2.4, 29, False), (900, 29, False),
    (38000, -12, False),  # table salt itself
])
def test_impossible_sodium(sodium, carbs, bad):
    assert build.impossible_sodium(dict(CARD, carbs=carbs), {"sodium_mg": sodium}) is bad


def test_review_removes_the_value_only_until_it_is_corrected(tmp_path, monkeypatch):
    path = tmp_path / "rejected.json"
    path.write_text(json.dumps({"1": {"zinc_mg": [1770, "unit error"]}, "2": {"fiber": [40, "jam"]}}))
    monkeypatch.setattr(build, "REJECTED", path)
    cards = {k: CARD for k in "123"}
    rows = {"1": {"zinc_mg": 1769.99998, "sat": 1.0}, "2": {"fiber": 40.0}, "3": {"zinc_mg": 1770.0}}
    assert build.reviewed(rows, cards, {}) == {"1": {"sat": 1.0}, "3": {"zinc_mg": 1770.0}}
    assert build.reviewed({"1": {"zinc_mg": 1.8}}, cards, {}) == {"1": {"zinc_mg": 1.8}}


def test_false_zeros():
    micros = "calcium_mg iron_mg zinc_mg C_mg D_ug E_mg K_ug B12_ug".split()
    assert build.false_zeros(dict.fromkeys(micros, 0) | {"sodium_mg": 0}) == set(micros)
    assert not build.false_zeros(dict.fromkeys(micros, 0) | {"iron_mg": 2})
    assert not build.false_zeros(dict.fromkeys(micros[:4], 0))      # the four a US label prints
    row = {"added": 0, "sugar": 33.6}
    for text in ("вода, цукор білий", "сироп глюкозний", "Sugar, milk"):  # noqa: i18n
        assert build.false_zeros(row, text) == {"added"}
    for text in ("", "яблука", "шоколад без цукру (мальтит)", "кукурудза цукрова, вода", "олігофруктоза"):  # noqa: i18n
        assert not build.false_zeros(row, text)
    assert not build.false_zeros({"added": 0, "sugar": .5}, "sugar")


def test_committed_table_is_already_reviewed():
    details, cards = table("off"), open_food.records("off")
    assert build.reviewed(details, cards, build.ingredient_evidence()) == details
    rejected = json.loads(build.REJECTED.read_text(encoding="utf-8"))
    assert set(rejected) <= set(cards)
    # Every entry names a real field and says why.
    fields = {*build.USDA.values(), *build.OFF.values()} - {"protein", "mono", "poly"}
    for row in rejected.values():
        for field, (value, reason) in row.items():
            assert field in fields and value >= 0 and reason


def test_known_errors_are_gone_and_real_extremes_stay():
    details = table("off")
    assert "sodium_mg" not in details["4823097812211"]          # mochi ice cream, 40 g sodium
    assert "zinc_mg" not in details.get("4820152180155", {})    # rice cakes, 1.8 g zinc
    assert "sodium_mg" not in details["4770190105682"]          # dumplings, 39 g sodium
    assert "fiber" not in details["2999300089427"]              # jam, 62 g fibre
    assert "added" not in details["8000500023976"]              # Raffaello, sugar listed
    assert details["4820267700019"]["sodium_mg"] == 40000       # table salt
    assert details["3850104008825"]["sodium_mg"] > 20000        # Vegeta seasoning
    assert details["4820276150065"]["fiber"] > 40               # freeze-dried raspberry


def test_estimates_do_not_repeat_measured_values():
    details = table("off")
    for code, row in enrichment("off").items():
        assert not set(row) & set(details.get(code, {}))
