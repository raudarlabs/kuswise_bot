"""Meal drafts (lib/meal_drafts.py): questions, answers, routing."""
from __future__ import annotations

import inspect
import json

import pytest

from lib import config, meal_drafts, privacy


def _analysis():
    return {"dish_name": "Fried potatoes", "nutrition": {"calories": 300, "protein_g": 5, "carbs_g": 40,
                                                        "fat_g": 12, "fiber_g": 4, "sugar_g": 1},
            "ingredients": [{"name": "potatoes", "estimated_grams": 250, "estimated_calories": 300}]}


ASKS = [
    {"id": "Fat!", "question": "  On what was it   fried? ", "options": [
        {"id": "oil", "label": "Oil", "grams": 10, "calories": 90, "fat_g": 10},
        {"id": "none", "label": "No oil", "calories": 0}]},
    {"id": "portion", "question": "Portion?", "options": [
        {"id": "less", "label": "Smaller", "scale": 0.5}, {"id": "same", "label": "Same", "scale": 1},
        {"id": "huge", "label": "Huge", "scale": 9}]},
    {"id": "third", "question": "Third?", "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]},
]


def test_clean_asks_keeps_two_bounded_questions():
    out = meal_drafts.clean_asks(ASKS)
    assert [a["id"] for a in out] == ["fat", "portion"]
    assert out[0]["question"] == "On what was it fried?"
    assert out[0]["options"][0]["add"]["calories"] == 90 and "add" not in out[0]["options"][1]
    # A scale out of range is no scale: the answer changes nothing.
    assert "scale" not in out[1]["options"][2] and out[1]["options"][0]["scale"] == 0.5


def test_clean_asks_drops_junk():
    assert meal_drafts.clean_asks(None) == [] and meal_drafts.clean_asks("x") == []
    assert meal_drafts.clean_asks([{"id": "a", "question": "Q", "options": [{"label": "one"}]}]) == []
    bad = [{"id": "a", "question": "Q", "options": [{"label": "x" * 99, "calories": 1e9}, {"label": ""},
                                                     {"label": "ok", "calories": float("nan")}]}]
    out = meal_drafts.clean_asks(bad)
    assert out == [] or all(len(o["label"]) <= meal_drafts.LABEL_MAX and "add" not in o for o in out[0]["options"])


def test_apply_option_adds_scales_and_answers_once():
    a = {**_analysis(), "asks": meal_drafts.clean_asks(ASKS)}
    oil = meal_drafts.apply_option(a, "fat", "oil")
    assert oil["nutrition"]["calories"] == 390 and oil["nutrition"]["fat_g"] == 22
    assert oil["ingredients"][-1]["estimated_calories"] == 90
    assert meal_drafts.apply_option(oil, "fat", "none") is None
    half = meal_drafts.apply_option(oil, "portion", "less")
    assert half["nutrition"]["calories"] == 195 and half["ingredients"][0]["estimated_grams"] == 125
    assert meal_drafts.open_asks(half) == [] and meal_drafts.asks_json(half) == []
    assert meal_drafts.apply_option(a, "nope", "oil") is None and a["nutrition"]["calories"] == 300


def test_asks_json_has_no_amounts():
    j = meal_drafts.asks_json({"asks": meal_drafts.clean_asks(ASKS)})
    assert j[0] == {"id": "fat", "question": "On what was it fried?",
                    "options": [{"id": "oil", "label": "Oil"}, {"id": "none", "label": "No oil"}]}


def test_additions_patch_a_draft_new_dishes_do_not():
    for t in ("ще скибка хліба", "без майонезу", "плюс кава", "і ще ложка сметани", "add cheese",  # noqa: i18n
              "without the bun"):
        assert meal_drafts.looks_like_addition(t), t
    for t in ("борщ з хлібом", "омлет", "/today", "щоденник", "add" + "x" * 300):  # noqa: i18n
        assert not meal_drafts.looks_like_addition(t), t


def test_prompt_asks_only_for_drafts():
    assert "QUESTIONS THAT CHANGE THE NUMBERS" in config.analysis_system_prompt("Ukrainian", asks=True)
    assert "QUESTIONS THAT CHANGE THE NUMBERS" not in config.analysis_system_prompt("Ukrainian")
    assert "Ukrainian" in config.analysis_system_prompt("Ukrainian", asks=True).split("QUESTIONS")[1]


def test_drafts_are_deleted_with_the_user_and_never_in_meals():
    assert privacy.USER_TABLES["meal_drafts"] == "user_id"
    from lib.migrations import m201_meal_drafts
    src = inspect.getsource(m201_meal_drafts)
    assert "CREATE TABLE IF NOT EXISTS meal_drafts" in src and "INSERT" not in src


def test_routes_and_jobs():
    from api import webhook
    from lib import scheduler
    from lib.handlers import diary as dh
    assert 'diary_handlers.handle_draft_callback(conn, cb, profile)' in inspect.getsource(webhook)
    assert scheduler.get_handler(meal_drafts.AUTOSAVE_KIND) is meal_drafts._autosave_job
    for data in ("md:a:123456789:1:3", "md:alt:123456789:2", "md:quick:1"):
        assert len(data.encode()) <= 64
    assert dh.DRAFT_PREFIX == "md:"


def test_short_saved_card_has_fix_and_earlier_only():
    from lib.handlers import diary as dh
    kb = dh.card_markup({"id": 5}, {}, set(), "uk", short=True)["inline_keyboard"]
    assert [b["callback_data"] for b in kb[0]] == ["meal:fix:5", "meal:when:5:open"]
    kb = dh.card_markup({"id": 5}, {}, {"when"}, "uk", short=True)["inline_keyboard"]
    assert [b["callback_data"] for b in kb[0]] == ["meal:fix:5"] and "meal:when:5:30m" in str(kb[1])


def test_draft_card_shows_questions_and_three_buttons():
    from lib.handlers import diary as dh
    draft = {"id": 7, "user_id": 1, "analysis": {**_analysis(), "asks": meal_drafts.clean_asks(ASKS)},
             "created_at": None, "meal_type": "lunch"}
    rows = dh.draft_card_markup(draft, {}, "uk")["inline_keyboard"]
    assert [b["callback_data"] for b in rows[-1]] == ["md:ok:7", "md:fix:7", "md:del:7"]
    assert rows[0][0]["callback_data"] == "md:a:7:0:0" and len(rows) == 3


def test_meal_photo_has_no_local_base64_import():
    # CLAUDE.md scar 5.9: a local import makes the name local for the whole
    # function, so the non-draft branch crashed with UnboundLocalError.
    from lib import app_api
    assert "import base64" not in inspect.getsource(app_api.act_meal_photo)


def test_logged_numbers_win_over_the_first_model_answer():
    """An older meal, edited as a draft, has the model's 400 kcal in the raw JSON."""
    from lib import diary
    raw = {"dish_name": "rice", "estimated_portion": "a bowl",
           "nutrition": {"calories": 400, "protein_g": 8, "sodium_mg": 5},
           "ingredients": [{"name": "rice", "estimated_grams": 200, "estimated_calories": 400}]}
    logged = [{"name": "rice", "estimated_grams": 100, "estimated_calories": 200}]
    a = diary.analysis_of_meal({"ai_raw_response": json.dumps(raw), "calories": 200.0, "protein_g": 4.0,
                                "ingredients": logged})
    assert a["nutrition"] == {"calories": 200.0, "protein_g": 4.0, "sodium_mg": 5}
    assert a["ingredients"] == logged and a["dish_name"] == "rice"
    assert diary.analysis_of_meal({"ai_raw_response": json.dumps(raw)}) == raw


def _cheese(asks):
    return {"dish_name": "Сир", "description": "Сир", "estimated_portion": "~100 г, умовно прийнята порція",  # noqa: i18n
            "ingredients": [{"name": "Сир невизначеного виду", "estimated_grams": 100, "estimated_calories": 330}],  # noqa: i18n
            "nutrition": {"calories": 330, "protein_g": 25, "carbs_g": 1, "fat_g": 25, "fiber_g": 0, "sugar_g": 1},
            "dish100": {"calories": 330}, "asks": meal_drafts.clean_asks(asks)}


def test_kind_answer_replaces_the_food():
    a = _cheese([{"id": "kind", "question": "Який сир?", "options": [  # noqa: i18n
        {"id": "cottage", "label": "Кисломолочний", "replaces": "Сир невизначеного виду",  # noqa: i18n
         "ingredient": "кисломолочний сир", "grams": 100, "calories": 120, "protein_g": 17, "fat_g": 5},  # noqa: i18n
        {"id": "hard", "label": "Твердий", "replaces": "Сир невизначеного виду",  # noqa: i18n
         "ingredient": "твердий сир", "grams": 100, "calories": 360, "protein_g": 25, "fat_g": 29}]}])  # noqa: i18n
    out = meal_drafts.apply_option(a, "kind", "cottage")
    assert len(out["ingredients"]) == 1 and out["ingredients"][0]["estimated_calories"] == 120
    assert out["nutrition"]["calories"] == 120 and out["nutrition"]["protein_g"] == 17
    assert out["dish_name"] == "Кисломолочний сир" and out["estimated_portion"] == "~100 г"  # noqa: i18n
    assert "dish100" not in out


def test_old_add_answer_for_a_listed_food_replaces_it():
    """Drafts made before "replaces": the owner's «Сир» bug (330 + 120)."""
    a = _cheese([{"id": "kind", "question": "Який сир?", "options": [  # noqa: i18n
        {"id": "cottage", "label": "Кисломолочний", "ingredient": "кисломолочний сир",  # noqa: i18n
         "grams": 100, "calories": 120, "protein_g": 17, "fat_g": 5},
        {"id": "hard", "label": "Твердий", "ingredient": "твердий сир", "grams": 100, "calories": 360}]}])  # noqa: i18n
    out = meal_drafts.apply_option(a, "kind", "cottage")
    assert [g["name"] for g in out["ingredients"]] == ["кисломолочний сир"]  # noqa: i18n
    assert out["nutrition"]["calories"] == 120


def test_milk_in_coffee_and_sugar_in_tea_are_still_added():
    coffee = {"ingredients": [{"name": "кава з молоком", "estimated_grams": 250, "estimated_calories": 60}],  # noqa: i18n
              "nutrition": {"calories": 60}, "estimated_portion": "~250 мл",  # noqa: i18n
              "asks": meal_drafts.clean_asks([{"id": "milk", "question": "Ще молоко?", "options": [  # noqa: i18n
                  {"id": "yes", "label": "Так", "ingredient": "молоко", "grams": 30, "calories": 18},  # noqa: i18n
                  {"id": "no", "label": "Ні", "calories": 0}]}])}  # noqa: i18n
    out = meal_drafts.apply_option(coffee, "milk", "yes")
    assert len(out["ingredients"]) == 2 and out["nutrition"]["calories"] == 78
    assert out["estimated_portion"] == "~280 мл"  # noqa: i18n
    tea = {"ingredients": [{"name": "чай з цукром", "estimated_grams": 250, "estimated_calories": 40}],  # noqa: i18n
           "nutrition": {"calories": 40},
           "asks": meal_drafts.clean_asks([{"id": "sugar", "question": "Скільки цукру?", "options": [  # noqa: i18n
               {"id": "one", "label": "1 ложка", "ingredient": "цукор", "grams": 5, "calories": 20},  # noqa: i18n
               {"id": "two", "label": "2 ложки", "ingredient": "цукор", "grams": 10, "calories": 40}]}])}  # noqa: i18n
    out = meal_drafts.apply_option(tea, "sugar", "two")
    assert len(out["ingredients"]) == 2 and out["nutrition"]["calories"] == 80


def test_kind_answer_in_a_dish_keeps_the_rest():
    a = {"ingredients": [{"name": "макарони", "estimated_grams": 200, "estimated_calories": 300},  # noqa: i18n
                         {"name": "сир", "estimated_grams": 30, "estimated_calories": 100}],  # noqa: i18n
         "nutrition": {"calories": 400, "protein_g": 20, "fat_g": 10},
         "asks": meal_drafts.clean_asks([{"id": "kind", "question": "Який сир?", "options": [  # noqa: i18n
             {"id": "parm", "label": "Пармезан", "replaces": "сир", "ingredient": "пармезан",  # noqa: i18n
              "grams": 30, "calories": 120, "protein_g": 11, "fat_g": 8},
             {"id": "ched", "label": "Чедер", "replaces": "сир", "ingredient": "чедер", "grams": 30,  # noqa: i18n
              "calories": 120}]}])}
    out = meal_drafts.apply_option(a, "kind", "parm")
    assert [g["name"] for g in out["ingredients"]] == ["макарони", "пармезан"]  # noqa: i18n
    assert out["nutrition"]["calories"] == 420
    # The old cheese leaves with its own protein (about 7 g), not with a quarter of the dish's 20 g.
    assert 23 <= out["nutrition"]["protein_g"] <= 24.5
    assert out.get("dish_name") is None


def test_answers_do_not_depend_on_their_order():
    a = {**_analysis(), "asks": meal_drafts.clean_asks(ASKS)}
    first = meal_drafts.apply_option(meal_drafts.apply_option(a, "fat", "oil"), "portion", "less")
    second = meal_drafts.apply_option(meal_drafts.apply_option(a, "portion", "less"), "fat", "oil")
    assert first["nutrition"] == second["nutrition"]
    assert sorted(g["estimated_calories"] for g in first["ingredients"]) == \
        sorted(g["estimated_calories"] for g in second["ingredients"])


def test_picked_alternative_keeps_answers():
    from lib.openai_vision import candidate_to_analysis
    a = {**_analysis(), "asks": meal_drafts.clean_asks(ASKS)}
    oiled = meal_drafts.apply_option(a, "fat", "oil")
    new = candidate_to_analysis({"name": "Other", "calories": 600, "protein_g": 20, "carbs_g": 50, "fat_g": 30},
                                base=oiled)
    assert new["nutrition"]["calories"] == 690 and new["nutrition"]["fat_g"] == 40
    assert sum(g["estimated_calories"] for g in new["ingredients"]) == 690
    assert "fat" in new["asks_done"] and meal_drafts.apply_option(new, "fat", "oil") is None


def test_kind_answer_keeps_typed_grams():
    a = _cheese([{"id": "kind", "question": "Який сир?", "options": [  # noqa: i18n
        {"id": "cottage", "label": "Кисломолочний", "replaces": "Сир невизначеного виду",  # noqa: i18n
         "ingredient": "кисломолочний сир", "grams": 100, "calories": 120, "protein_g": 17},  # noqa: i18n
        {"id": "hard", "label": "Твердий", "replaces": "Сир невизначеного виду",  # noqa: i18n
         "ingredient": "твердий сир", "grams": 100, "calories": 360}]}])  # noqa: i18n
    from lib.app_api import _scaled
    typed = _scaled(a, [200])
    assert typed["estimated_portion"] == "~200 г"  # noqa: i18n
    out = meal_drafts.apply_option(typed, "kind", "cottage")
    assert out["ingredients"][0]["estimated_grams"] == 200 and out["nutrition"]["calories"] == 240
    assert out["nutrition"]["protein_g"] == 34 and out["estimated_portion"] == "~200 г"  # noqa: i18n


DRAFT = {"analysis": {"ingredients": [{"name": "гречка варена"}, {"name": "індичка"}]}}  # noqa: i18n


@pytest.mark.parametrize("text", [
    "це не індичка, це курка", "ні, це курка", "не індичка, а курка", "менше хліба", "гречки більше",  # noqa: i18n
    "половина порції", "я зʼїв половину", "гречки 200 г", "200 г гречки", "без хліба",  # noqa: i18n
    "it's chicken, not turkey", "less bread", "half of it"])
def test_words_about_the_open_draft(text):
    assert meal_drafts.about_draft(text, DRAFT)
    assert not meal_drafts.about_draft(text, None)


@pytest.mark.parametrize("text", [
    "борщ 300 г", "гречка з котлетою", "половина піци", "200 мл кефіру", "це багато?", "не їла сьогодні",  # noqa: i18n
    "кава", "2 яйця", "/today"])  # noqa: i18n
def test_a_new_meal_is_not_a_correction(text):
    assert not meal_drafts.about_draft(text, DRAFT)
