"""/profile in four sections, the same as the app (lib/handlers/profile_menu.py)."""
from __future__ import annotations

import json

import pytest

from lib import i18n
from lib.handlers import profile_menu as pm

CALLS: list[tuple] = []


class _Conn:
    def cursor(self):
        raise AssertionError("no DB expected")

    def rollback(self):
        pass


@pytest.fixture
def tg(monkeypatch):
    CALLS.clear()
    monkeypatch.setattr(pm, "answer_callback_query", lambda *a, **k: CALLS.append(("answer",) + a))
    monkeypatch.setattr(pm, "edit_message_reply_markup",
                        lambda chat, mid, kb: CALLS.append(("markup", chat, mid, kb)) or {"ok": True})
    monkeypatch.setattr(pm, "edit_message_text", lambda chat, mid, text, *a, **k: CALLS.append(("text", chat, mid, text)))
    monkeypatch.setattr(pm, "send_message", lambda chat, text, **k: CALLS.append(("send", chat, text, k.get("reply_markup"))))


def _features(monkeypatch, on: set[str]):
    monkeypatch.setattr(pm.flags, "is_enabled", lambda name, uid=None: name in on)
    monkeypatch.setattr("lib.diary.enabled", lambda uid: "diary_v2" in on)
    monkeypatch.setattr("lib.routine.enabled", lambda uid: "routine" in on)
    monkeypatch.setattr("lib.wellbeing.is_enabled", lambda uid: "wellbeing" in on)
    monkeypatch.setattr("lib.privacy.is_enabled", lambda uid: "privacy_cmds" in on)
    monkeypatch.setattr("lib.handlers.diary.quick_log_button",
                        lambda conn, uid, locale: {"text": "quick", "callback_data": "md:quick:1"})


def _data(kb: dict) -> list[str]:
    return [b["callback_data"] for row in kb["inline_keyboard"] for b in row]


def _cb(data: str) -> dict:
    return {"id": "1", "data": data, "from": {"id": 7, "first_name": "A"},
            "message": {"message_id": 99, "chat": {"id": 7}}}


ALL = {"diary_v2", "routine", "wellbeing", "billing", "growth", "privacy_cmds"}


def test_home_has_four_sections_and_hides_an_empty_one(monkeypatch):
    _features(monkeypatch, ALL)
    assert _data(pm.home_keyboard(7, "uk")) == ["prof:sec:body", "prof:sec:talk", "prof:sec:plus", "prof:sec:acct"]
    _features(monkeypatch, set())
    assert "prof:sec:plus" not in _data(pm.home_keyboard(7, "uk"))


def test_every_old_profile_button_is_in_a_section(monkeypatch):
    _features(monkeypatch, ALL)
    got = {s: _data(pm.section_keyboard(_Conn(), 7, {"lang": "uk"}, s)) for s in pm.SECTIONS}
    assert {"prof:weight", "prof:goal", "prof:target_weight", "prof:weekly_delta", "prof:water",
            "trn:cfg", "prof:go:health", "onb:v2:repurpose"} <= set(got["body"])
    assert {"rt:cfg", "wb:cfg", "md:quick:1", "prof:lang", "prof:timezone"} <= set(got["talk"])
    assert got["plus"][:2] == ["prof:go:premium", "ref:show"]
    assert got["acct"][:3] == ["prof:go:privacy", "prof:go:export", "prof:go:delete"]
    # With diary_v2 "start over" is the purpose question, already in "body".
    assert "prof:restart" not in got["acct"]
    for s, data in got.items():
        assert data[-1] == "prof:sec:home", s
        assert all(len(d.encode()) <= 64 for d in data)


def test_without_diary_v2_start_over_asks_first(monkeypatch):
    _features(monkeypatch, set())
    assert "prof:sec:acct" in _data(pm.home_keyboard(7, "uk"))
    assert "prof:restart" in _data(pm.section_keyboard(_Conn(), 7, {"lang": "uk"}, "acct"))


def test_a_section_opens_in_place_and_back_returns(monkeypatch, tg):
    _features(monkeypatch, ALL)
    assert pm.handle(_Conn(), _cb("prof:sec:talk"), {"lang": "uk"})
    kind, chat, mid, kb = CALLS[-1]
    assert (kind, chat, mid) == ("markup", 7, 99) and "prof:lang" in _data(kb)
    assert pm.handle(_Conn(), _cb("prof:sec:home"), {"lang": "uk"})
    assert _data(CALLS[-1][3])[0] == "prof:sec:body"


def test_go_runs_only_listed_commands(monkeypatch, tg):
    seen = []
    monkeypatch.setattr("lib.handlers.commands.handle_command",
                        lambda conn, msg, text, first, profile: seen.append((msg["from"]["id"], msg["chat"]["id"], text)))
    monkeypatch.setattr("lib.handlers.privacy.handle_privacy_command",
                        lambda conn, chat, uid, cmd, profile: seen.append(("privacy", chat, cmd)))
    _features(monkeypatch, ALL)
    assert pm.handle(_Conn(), _cb("prof:go:health"), {"lang": "uk"})
    assert pm.handle(_Conn(), _cb("prof:go:drop_tables"), {"lang": "uk"})
    assert pm.handle(_Conn(), _cb("prof:go:export"), {"lang": "uk"})
    _features(monkeypatch, {"diary_v2"})
    assert pm.handle(_Conn(), _cb("prof:go:delete"), {"lang": "uk"})
    assert seen == [(7, 7, "/health"), ("privacy", 7, "/export")]


def test_account_section_hidden_when_empty(monkeypatch):
    _features(monkeypatch, {"diary_v2"})
    assert "prof:sec:acct" not in _data(pm.home_keyboard(7, "uk"))


def test_restart_asks_and_no_keeps(monkeypatch, tg):
    assert pm.handle(_Conn(), _cb("prof:restart"), {"lang": "uk"})
    kind, chat, text, kb = CALLS[-1]
    assert kind == "send" and _data(kb) == ["onb:restart", "prof:restart:no"]
    assert pm.handle(_Conn(), _cb("prof:restart:no"), {"lang": "uk"})
    assert CALLS[-1][0] == "text"


def test_other_prof_buttons_are_left_to_profile_py(tg):
    assert pm.handle(_Conn(), _cb("prof:weight"), {"lang": "uk"}) is False


def test_texts_exist_in_both_languages():
    uk = json.load(open("lib/i18n/uk/profile_menu.json", encoding="utf-8"))
    en = json.load(open("lib/i18n/en/profile_menu.json", encoding="utf-8"))
    assert set(uk) == set(en)
    for key in uk:
        assert i18n.t(key, locale="uk") != key and i18n.t(key, locale="en") != key
