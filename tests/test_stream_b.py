"""Stream B — time and crons: evening-summary module, cohort windows,
per-user timezone, weekly check-in, notification cadence, scheduler."""
from __future__ import annotations

import glob
import importlib
import os

import pytest

from lib import hooks

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _clean_hooks():
    hooks._reset_for_tests()
    yield
    hooks._reset_for_tests()


# ---------- lib/summary.py ----------


def _patch_summary_inputs(monkeypatch, summary_mod, ai_text="AI note"):
    calls = {}

    def fake_meals(conn, uid, day):
        calls["meals_day"] = day
        return [{"description": "borscht", "calories": 300}]

    def fake_generate(meals, log, profile, language="uk"):
        calls["generate"] = (meals, log, language)
        return ai_text

    monkeypatch.setattr(summary_mod, "get_meals_for_day", fake_meals)
    monkeypatch.setattr(summary_mod, "generate_daily_summary", fake_generate)
    return calls


def test_summary_text_without_providers_is_the_ai_note(monkeypatch):
    summary = importlib.import_module("lib.summary")
    monkeypatch.setattr(summary, "_loaded_providers", True)
    _patch_summary_inputs(monkeypatch, summary)
    monkeypatch.setattr(summary, "get_log_for_date",
                        lambda conn, uid, day: {"date": day, "calories": 300},
                        raising=False)
    monkeypatch.setattr(summary, "get_today_log",
                        lambda conn, uid: {"calories": 300}, raising=False)
    out = summary.build_daily_summary(None, 7, "2026-12-16", {"lang": "uk"})
    assert out == "AI note"


def test_summary_sections_hook_appends_blocks_and_isolates_failures(monkeypatch):
    summary = importlib.import_module("lib.summary")
    monkeypatch.setattr(summary, "_loaded_providers", True)
    _patch_summary_inputs(monkeypatch, summary)
    monkeypatch.setattr(summary, "get_log_for_date",
                        lambda conn, uid, day: {"date": day}, raising=False)
    monkeypatch.setattr(summary, "get_today_log",
                        lambda conn, uid: {}, raising=False)
    seen = []

    def good(user_id, day, profile):
        seen.append((user_id, day))
        return "  Wellbeing: ok  "

    def boom(user_id, day, profile):
        raise RuntimeError("provider bug")

    hooks.register("summary.sections", good)
    hooks.register("summary.sections", boom)
    hooks.register("summary.sections", lambda u, d, p: None)
    out = summary.build_daily_summary(None, 7, "2026-12-16", {"lang": "en"})
    assert out == "AI note\n\nWellbeing: ok"
    assert seen == [(7, "2026-12-16")]


def test_cron_daily_summary_builds_text_via_lib_summary():
    src = open(os.path.join(_ROOT, "api", "cron_daily_summary.py")).read()
    assert "build_daily_summary(" in src
    # The cron no longer talks to the model itself.
    assert "generate_daily_summary" not in src


# ---------- every cron module imports cleanly (auto-discovered) ----------


def test_every_cron_module_imports_and_exposes_handler():
    names = sorted(
        os.path.basename(p)[:-3]
        for p in glob.glob(os.path.join(_ROOT, "api", "cron_*.py"))
    )
    assert names, "no cron modules found"
    for name in names:
        mod = importlib.import_module(f"api.{name}")
        assert hasattr(mod, "handler"), name
        src = open(os.path.join(_ROOT, "api", f"{name}.py")).read()
        assert "from __future__ import annotations" in src, name
