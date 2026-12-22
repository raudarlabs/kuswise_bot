"""Meal drafts (lib/meal_drafts.py): questions, answers, routing."""
from __future__ import annotations

import inspect
import json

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
