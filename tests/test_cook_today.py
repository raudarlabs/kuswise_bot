"""Meal idea as a chat (lib/cook.py) and water on /today (lib/handlers/today.py)."""
from __future__ import annotations

import inspect

from lib import cook, i18n


def test_opener_in_both_languages_and_waiting(monkeypatch):
    uk, en = cook.opener("uk"), cook.opener("en")
    assert uk != en and "cook.opener" not in (uk + en)
    hist = []
    monkeypatch.setattr(cook, "get_chat_history", lambda conn, uid, limit=10, minutes=60: hist[-limit:])
    monkeypatch.setattr(cook, "append_chat_message",
                        lambda conn, uid, role, text: hist.append({"role": role, "content": text}))
    assert not cook.waiting(None, 1)
    assert cook.start(None, 1, {"lang": "uk"}) == uk
    assert cook.start(None, 1, {"lang": "uk"}) == uk          # not repeated
    assert len(hist) == 1 and cook.waiting(None, 1)
    assert cook.quota_action(None, 1) == "suggest"
    hist.append({"role": "user", "content": "chicken, rice"})
    assert not cook.waiting(None, 1) and cook.quota_action(None, 1) == "ask"


def test_prompt_section_only_while_waiting(monkeypatch):
    monkeypatch.setattr(cook, "waiting", lambda conn, uid: False)
    assert cook.prompt_section(None, 1) == ""
    monkeypatch.setattr(cook, "waiting", lambda conn, uid: True)
    monkeypatch.setattr("lib.flags.is_enabled", lambda name, uid=None: False)
    sec = cook.prompt_section(None, 1)
    assert "WHAT TO COOK" in sec and "kcal" in sec and "not a list of foods" in sec
    assert "kcal" not in cook.prompt_section(None, 1, no_numbers=True)


def test_both_assistants_get_the_section_and_quota():
    from lib.handlers import ask
    from lib import app_api, openai_chat
    assert "extra_section=_cook_section(" in inspect.getsource(ask.compute_answer)
    assert "extra_section=_cook_section(" in inspect.getsource(ask._memory_answer)
    assert "cook.quota_action(" in inspect.getsource(ask.handle_ask)
    assert "cook.quota_action(" in inspect.getsource(ask.handle_ask_memory)
    assert "cook.quota_action(" in inspect.getsource(app_api.act_ask)
    assert "extra_section" in inspect.getsource(openai_chat.ask_chat)
    assert "extra_section" in inspect.getsource(openai_chat.build_memory_system_prompt)
    assert app_api.ACTIONS["cook_start"] is app_api.act_cook_start


def test_idea_buttons_start_the_chat():
    from lib.handlers import commands, plan
    assert "start_cook_chat(" in inspect.getsource(commands.handle_command)
    assert "start_cook_chat(" in inspect.getsource(plan.handle_ai_menu_callback)
    src = inspect.getsource(plan.start_cook_chat)
    assert '"ask_thread"' in src and "cook.start(" in src


def test_water_line_under_calories():
    from lib.formatters import _liters, format_today_progress
    assert (_liters(750, "uk"), _liters(2100, "uk"), _liters(2000, "en"), _liters(1250, "en")) == ("0,75", "2,1", "2", "1.25")
    log = {"calories": 630, "protein": 38, "carbs": 70, "fat": 20, "meal_count": 2}
    out = format_today_progress(log, 1750, "Test", profile={"lang": "uk"}, water=(750, 2100))
    lines = out.splitlines()
    cal = next(i for i, x in enumerate(lines) if "1750" in x)
    assert lines[cal + 1].startswith("💧") and "0,75 / 2,1" in lines[cal + 1]
    assert "👤" not in out
    assert "💧" not in format_today_progress(log, 1750, "Test", profile={"lang": "uk"})


def test_water_button_redraws_today():
    from lib.handlers import body, today
    assert today.WATER_CALLBACK == "water:today:250"
    src = inspect.getsource(body.handle_water_callback)
    assert "today_view(" in src and "edit_message_text(" in src
    for lang in ("uk", "en"):
        assert "250" in i18n.t("today.water_btn", locale=lang, ml=250)
