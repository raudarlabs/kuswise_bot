"""The weight a person typed is the weight counted and remembered."""
import json

import pytest

from lib import openai_vision, personalization


def _oats(grams=64, kcal=243, rows=1):
    return {"dish_name": "Вівсяна крупа, суха", "estimated_portion": "~64 г сухої крупи (звична порція)",
            "portion_reasoning": "usual", "ingredients": [
                {"name": "Вівсяна крупа", "estimated_grams": grams, "estimated_calories": kcal}] * rows,
            "nutrition": {"calories": kcal, "protein_g": 7.7, "carbs_g": 41, "fat_g": 6.4}}


def test_typed_weight_beats_the_usual_portion():
    a = openai_vision._keep_stated_weight("Вівсяна крупа «Козуб» 9 злаків, суха, 50 г", _oats())
    assert a["ingredients"][0]["estimated_grams"] == 50
    assert a["ingredients"][0]["estimated_calories"] == 190
    assert round(a["nutrition"]["calories"]) == 190
    assert a["estimated_portion"] == "~50 г"


@pytest.mark.parametrize("text", [
    "вівсянка", "вівсянка 20 г білка", "50 г вівсянки і 30 г меду", "половина від 50 г вівсянки",
    "вівсянка, 80% від 50 г", "150 г вівсянки", "вівсянка 64 г", "50 г менше, ніж завжди"])
def test_anything_unclear_is_left_to_the_model(text):
    assert openai_vision._keep_stated_weight(text, _oats()) == _oats()


def test_several_rows_are_left_alone():
    assert openai_vision._keep_stated_weight("50 г вівсянки", _oats(rows=2)) == _oats(rows=2)


@pytest.mark.parametrize("previous,grams", [(None, 50), ({"dish_name": "x", "ingredients": [], "nutrition": {}}, 64)])
def test_analyze_text_applies_it_to_a_new_meal_only(monkeypatch, previous, grams):
    monkeypatch.setattr(openai_vision, "chat_completion", lambda **kw: json.dumps(_oats()))
    a, _raw = openai_vision.analyze_text("Вівсянка 50 г", previous_analysis=previous)
    assert a["ingredients"][0]["estimated_grams"] == grams


def test_a_correction_is_remembered_exactly():
    # 0.2 * 120 g (first guess) + 0.8 * 50 g (typed) used to be offered as 64 g.
    assert personalization._CORRECTION_ALPHA == 1.0
