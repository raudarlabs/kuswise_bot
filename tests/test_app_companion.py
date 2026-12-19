"""App planning and archive boundaries, no network or production credentials."""
import json
from datetime import date

import pytest

from lib import app_api, app_plans, saved_chats


def sample(days):
    return {"days": [[["Toast", "Toast a slice of bread.", 220]] * 4 for _ in range(days)],
            "shopping": ["Bread", "Apples", "Bread"]}


@pytest.mark.parametrize("days", [1, 3, 7])
def test_complete_plan(days):
    options = app_plans.inputs({"days": days, "people": 2, "budget": 450, "minutes": 20})
    plan = app_plans.normalize(sample(days), date(2026, 12, 31), options)
    assert len(plan["days"]) == days and len(plan["days"][-1]["meals"]) == 4
    assert plan["shopping"] == ["Bread", "Apples"] and plan["budget"] == 450
    if days == 7:
        assert plan["days"][-1]["date"] == "2027-01-06"


@pytest.mark.parametrize("patch", [{"days": True}, {"days": 4}, {"minutes": -1}, {"people": 0},
                                   {"budget": -1}, {"budget": 1.5}, {"pantry": "x" * 301}])
def test_bad_request_before_quota(patch):
    assert app_api.act_plan_generate(None, patch)[0] == 400


def test_refusal_before_ai(monkeypatch):
    ctx = app_api.Ctx(None, {"id": 33}, {})
    monkeypatch.setattr(app_api, "_spend", lambda c, key: (403, {}) if key == "plan_generate" else None)
    assert app_api.act_plan_generate(ctx, {})[0] == 403


def test_invalid_result_does_not_replace_plan(monkeypatch):
    ctx = app_api.Ctx(None, {"id": 33}, {})
    monkeypatch.setattr(app_api, "_spend", lambda *_: None)
    monkeypatch.setattr(app_plans, "save", lambda *_: pytest.fail("invalid plan saved"))
    monkeypatch.setattr(app_plans, "generate", lambda c, opts: app_plans.normalize(sample(3), date.today(), opts))
    from unittest.mock import Mock
    ctx.conn = Mock()
    assert app_api.act_plan_generate(ctx, {"days": 7})[0] == 502


def test_context_and_slots(monkeypatch):
    ctx = app_api.Ctx(None, {"id": 33}, {"lang": "en", "daily_calorie_target": 2000})
    monkeypatch.setattr(app_plans.flags, "is_enabled", lambda *_: True)
    monkeypatch.setattr(app_plans.memory, "context_block", lambda *_: "likes lentils")
    monkeypatch.setattr(app_plans.health, "prompt_addendum", lambda *_: "avoid peanuts")
    monkeypatch.setattr(app_plans.targets, "get_days", lambda *_: set())
    monkeypatch.setattr(app_plans.targets, "get_mark", lambda *_: None)
    def fake(**kwargs):
        system, user = [m["content"] for m in kwargs["messages"]]
        assert "20 minutes" in system and "3 people" in system
        assert "likes lentils" in user and "avoid peanuts" in user and "beans" in user
        return json.dumps(sample(7))
    monkeypatch.setattr(app_plans, "chat_completion", fake)
    assert app_plans.generate(ctx, (7, 3, 20, 0, "beans"))["people"] == 3


def test_archive_never_takes_user_from_request(monkeypatch):
    ctx = app_api.Ctx(None, {"id": 42}, {})
    calls = []
    monkeypatch.setattr(saved_chats, "saved", lambda c, uid, item: calls.append((uid, item)))
    assert app_api.act_chat_archive(ctx, {"operation": "open", "user_id": 7, "id": 5})[0] == 404
    assert calls == [(42, 5)]
    assert app_api.act_chat_archive(ctx, {"operation": "delete", "id": False})[0] == 400
