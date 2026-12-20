"""«About you» answers and the app's new memory actions."""
from __future__ import annotations

import inspect

import pytest

from lib import about, app_api, memory, privacy


class _NoConn:
    def cursor(self):
        raise AssertionError("no DB expected")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(app_api.flags, "is_enabled", lambda name, uid=None: True)
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid, "lang": "uk", "age": 25})


def _call(action, **body):
    return app_api.handle(_NoConn(), {"id": 5}, {"action": action, **body})


def test_clean_takes_only_1_to_3():
    assert [about.clean(v) for v in (1, 2, 3)] == [1, 2, 3]
    for bad in (0, 4, -1, "1", 1.0, True, None, [1]):
        assert about.clean(bad) is None


def test_prompt_lines_are_ours_and_complete():
    for field in about.FIELDS:
        assert set(about._PROMPT[field]) == set(about.CHOICES)
    got = about.lines({"cooking": 3, "obstacle": 1, "budget": 1})
    assert len(got) == 3 and "cheap" in got[2] and "quick" in got[1]
    assert about.lines({"cooking": None, "obstacle": None, "budget": None}) == []
    assert about.lines({"budget": 9}) == []


def test_set_writes_only_known_columns():
    src = inspect.getsource(about.set_answers)
    assert "for f in FIELDS if f in patch" in src


@pytest.mark.parametrize("body", [{}, {"cooking": 4}, {"budget": "1"}, {"obstacle": True}, {"cooking": 1, "budget": 0}])
def test_about_set_rejects_bad_input_before_db(on, body):
    assert _call("about_set", **body)[0] == 400


@pytest.mark.parametrize("text", [None, "", "ab", "x" * 201, 5, ["a"]])
def test_memory_add_checks_text_before_db(on, text):
    assert _call("memory_add", text=text)[0] == 400


@pytest.mark.parametrize("name", [None, "", "   ", "x" * 201, 7])
def test_dish_hide_checks_name_before_db(on, name):
    assert _call("memory_dish_hide", name=name)[0] == 400


def test_new_actions_need_the_memory_flag(monkeypatch):
    monkeypatch.setattr(app_api.flags, "is_enabled", lambda name, uid=None: name != "memory")
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid, "lang": "uk"})
    for action, body in (("memory_add", {"text": "likes soup"}), ("memory_dish_hide", {"name": "soup"}),
                         ("memory_clear", {}), ("about_get", {}), ("about_set", {"budget": 1})):
        assert _call(action, **body)[0] == 403, action


def test_health_fact_is_refused_with_a_message(on, monkeypatch):
    monkeypatch.setattr(memory, "add_fact", lambda conn, uid, text, source="user": ("health", None))
    code, body = _call("memory_add", text="allergy to peanuts")
    assert code == 422 and body["error"] == "health" and body["message"]
    monkeypatch.setattr(memory, "add_fact", lambda conn, uid, text, source="user": ("full", None))
    code, body = _call("memory_add", text="likes soup")
    assert code == 409 and body["error"] == "full" and str(memory.MAX_FACTS) in body["message"]


def test_about_is_deleted_with_the_user_and_reaches_the_prompts():
    assert privacy.USER_TABLES["user_about"] == "user_id"
    assert "about.context_lines(conn, user_id)" in inspect.getsource(memory.context_block)
    from lib.handlers import plan
    src = inspect.getsource(plan.suggest_text)
    assert "about.hint(conn, user_id)" in src
    # suggest_meal reads the meal slot from the START of extra_hint.
    assert src.index("routine.suggest_hint") < src.index("about.hint")


def test_clear_keeps_hidden_dishes_and_remembers_removed_notes():
    src = inspect.getsource(memory.clear)
    assert "KIND_HIDDEN_DISH" not in src and "habits.KIND_REMOVED" in src
