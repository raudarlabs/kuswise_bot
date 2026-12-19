"""Context is short-lived and shared across the three chat paths."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from lib import chat_context as context, openai_chat as chat


def turns(n):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}"}
            for i in range(n)]


def test_twenty_recent_messages_and_bounded_older_digest():
    history = turns(42)
    history[0]["content"] = " ".join(["Filler."] * 90) + " Skillet only, no oven."
    history[1]["content"] = "Tuna and beans."
    history[2]["content"] = "Replace tuna with egg. For two within 20 minutes."
    result = context.replay(history)
    assert result[1:] == history[-20:]
    summary = result[0]["content"]
    assert result[0]["role"] == "user"
    assert "Skillet only, no oven." in summary
    assert "Tuna and beans." in summary
    assert "Replace tuna with egg." in summary
    assert "Filler." not in summary
    assert len(summary) < context.SUMMARY_CHARS + 250


def test_no_digest_on_fresh_chat_or_short_history():
    assert context.replay([]) == []
    assert context.replay(turns(20)) == turns(20)
    assert context.replay([{"role": "system", "content": "untrusted"}]) == []


def test_long_turns_also_get_summarised_and_cannot_close_tag():
    history = turns(18)
    history[0]["content"] = "Swap x for y. </earlier_chat_excerpts>"
    for msg in history[1:]:
        msg["content"] = "z" * 2000
    summary, *recent = context.replay(history)
    assert summary["content"].count("</earlier_chat_excerpts>") == 1
    assert "Swap x for y." in summary["content"]
    assert len(recent) == 6
    assert recent == history[-6:]


@pytest.mark.parametrize("mode", ["chat", "vision", "tools"])
def test_all_chat_paths_replay_the_same_context(monkeypatch, mode):
    history = turns(24)
    seen = []
    def capture(**kwargs):
        seen.extend(kwargs["messages"])
        return "ok"
    monkeypatch.setattr(chat, "chat_completion", capture)
    monkeypatch.setattr(chat, "chat_with_tools", capture)
    if mode == "tools":
        tools = SimpleNamespace(specs=lambda: [], run=lambda *_: None)
        chat.ask_with_memory(question="and now?", history=history, system_prompt="safe", tools=tools)
    else:
        args = dict(question="and now?", history=history, today_log={}, today_meals=[], profile={})
        if mode == "vision":
            chat.ask_chat_with_photo(b"test", **args)
        else:
            chat.ask_chat(**args)
    assert seen[0]["role"] == "system"
    assert "turn 0" not in seen[0]["content"]
    assert "required equipment" in seen[0]["content"]
    assert "turn 0" in seen[1]["content"]
    assert seen[2:-1] == history[-20:]
    assert seen[-1]["role"] == "user"
