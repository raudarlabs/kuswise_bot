"""Notes for a day (lib/day_notes.py). Saving, consent and joining two diaries
run on Postgres in scripts/e2e_app_api.py and scripts/e2e_apple.py."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from lib import app_api, app_once, day_notes, memory, openai_nutrition, privacy
from tests.test_stream_h import _Conn

TODAY = date(2026, 12, 23)


@pytest.mark.parametrize("text, health", [
    ("гості ввечері, багато солодкого", False),  # noqa: i18n
    ("мало сну, важкий день", False),  # noqa: i18n
    ("Подорож до Львова", False),  # noqa: i18n
    ("guests in the evening", False),
    ("болить живіт після обіду", True),  # noqa: i18n
    ("печія зранку", True),  # noqa: i18n
    ("загострення гастриту", True),  # noqa: i18n
])
def test_what_counts_as_health(text, health):
    assert day_notes.is_health(text) is health


def test_clean_keeps_lines_only():
    assert day_notes.clean("  a   b \n\n\x00 c ") == "a b\nc"


def _responder(rows, granted):
    def respond(sql, params):
        if "FROM day_notes" in sql:
            return {"all": rows}
        if "user_consents" in sql:
            return {"one": (privacy.STATUS_GRANTED,) if granted else None}
        return {}
    return respond


def test_assistant_reads_health_notes_only_with_consent(monkeypatch):
    rows = [("2026-12-23", "печія", True), ("2026-12-22", "гості", False)]  # noqa: i18n
    for granted, want in ((True, ["гості", "печія"]), (False, ["гості"])):  # noqa: i18n
        monkeypatch.setattr(privacy, "has_health_consent", lambda _c, _u, g=granted: g)
        got = day_notes.for_assistant(_Conn(_responder(rows, granted)), 1, TODAY, TODAY)
        assert [n["text"] for n in got] == want


def test_history_tool_stays_in_the_window(monkeypatch):
    seen = []
    monkeypatch.setattr(day_notes, "count", lambda _c, _u, a, b: 2)
    monkeypatch.setattr(day_notes, "for_assistant", lambda _c, _u, a, b: seen.append((a, b)) or [{"date": "x", "text": "y"}])
    tools = memory.HistoryTools(_Conn(), 1, TODAY, date(2026, 12, 10))
    assert "day_notes" in {s["function"]["name"] for s in tools.specs()}
    out = tools.run("day_notes", {"date_from": "2026-12-01", "date_to": "2026-12-23"})
    assert seen == [(date(2026, 12, 10), TODAY)]
    assert out["older_entries_hidden"] == 2 and out["notes"]


def test_day_review_prompt_wraps_the_notes(monkeypatch):
    sent = []

    def answer(**kw):
        sent.append(kw["messages"][0]["content"])
        return '{"review": "r", "tip": "t"}'
    monkeypatch.setattr(openai_nutrition, "chat_completion", answer)
    for notes in (["гості"], None):  # noqa: i18n
        openai_nutrition.generate_day_review([], {}, {"score": 1, "parts": []}, notes=notes)
    assert "гості" in sent[0] and "own notes for the day" in sent[0]  # noqa: i18n
    assert "own notes for the day" not in sent[1]


def test_actions_and_validation(monkeypatch):
    assert "day_note_add" in app_once.ACTIONS
    ctx = SimpleNamespace(conn=None, user_id=1, lang="uk", profile={}, today=lambda: "2026-12-23")
    monkeypatch.setattr(app_api, "_history_policy", lambda _c: (90, 0))
    monkeypatch.setattr(app_api, "_locked", lambda *_a: False)
    monkeypatch.setattr(app_api, "_consent", lambda _c: "none")
    add = app_api.ACTIONS["day_note_add"]
    for body in ({"text": ""}, {"text": "a" * 501}, {"text": 5}, {"text": "ok", "date": "2026-12-24"},
                 {"text": "ok", "date": "2026-01-01"}, {"text": "ok", "date": "x"}):
        assert add(ctx, body)[0] == 400, body
    assert add(ctx, {"text": "печія"})[0] == 403  # noqa: i18n
    for bad in (None, "1", True, 0):
        assert app_api.ACTIONS["day_note_edit"](ctx, {"action": "day_note_delete", "id": bad})[0] == 400
