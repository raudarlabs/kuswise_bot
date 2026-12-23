"""Rules of lib/apple_health.py that need no database (the rest: scripts/e2e_apple_health.py)."""
from datetime import datetime, timedelta, timezone

import pytest

from lib import apple_health as ah
from lib import flags, privacy, product_help
from lib.i18n import t

TODAY = "2026-12-22"
BASE = {"from": "2026-12-16", "to": TODAY}


def parse(**kw):
    return ah.parse({**BASE, **kw}, TODAY)


@pytest.fixture
def flag(monkeypatch):
    monkeypatch.setenv("FEATURES", "apple_health=on")


@pytest.mark.parametrize("body", [
    {}, {"from": "2026-12-22", "to": "2026-12-16"}, {"from": "x", "to": TODAY},
    {"from": "2026-12-16", "to": "2026-12-25"}, {"from": "2026-01-01", "to": TODAY},
    {**BASE, "days": "x"}, {**BASE, "days": [1]}, {**BASE, "weights": None},
    {**BASE, "workouts": [{}] * (ah.WORKOUTS_MAX + 1)},
])
def test_a_bad_window_is_refused(body):
    assert ah.parse(body, TODAY) is None


def test_the_longest_window_passes():
    frm = (datetime(2026, 12, 22) - timedelta(days=ah.WINDOW_MAX)).date().isoformat()
    assert ah.parse({"from": frm, "to": "2026-12-23"}, TODAY) is not None


def test_odd_records_are_skipped_one_by_one():
    got = parse(
        days=[{"date": "2026-12-20", "steps": 8000.4}, {"date": "2026-12-21", "steps": -5},
              {"date": "2026-12-19", "steps": True}, {"date": "2026-11-01", "steps": 5}, {"date": "2026-12-18", "steps": 0},
              {"date": "2026-12-17", "steps": float("nan")}],
        workouts=[{"id": "A" * 36, "date": "2026-12-20", "kind": "running", "minutes": 42.4},
                  {"id": "B" * 36, "date": "2026-12-20", "kind": "quidditch", "minutes": 20},
                  {"id": "C" * 36, "date": "2026-12-20", "kind": ["running"], "minutes": 20},
                  {"id": "bad id", "date": "2026-12-20", "kind": "running", "minutes": 20},
                  {"id": "D" * 36, "date": "2026-12-20", "kind": "running", "minutes": 0}],
        weights=[{"date": "2026-12-20", "kg": 71.23, "at": "2026-12-20T06:00:00Z"},
                 {"date": "2026-12-20", "kg": 71.96, "at": "2026-12-20T18:00:00Z"},
                 {"date": "2026-12-21", "kg": 5, "at": "2026-12-21T06:00:00Z"},
                 {"date": "2026-12-21", "kg": 70, "at": "2026-12-21T06:00:00"},
                 {"date": "2026-12-21", "kg": 70, "at": "2026-12-17T06:00:00Z"},
                 {"date": "2026-12-21", "kg": 70, "at": None}])
    assert got["days"] == {"2026-12-20": 8000}
    assert got["workouts"] == {"A" * 36: ("2026-12-20", "running", 42),
                               "B" * 36: ("2026-12-20", "other", 20),
                               "C" * 36: ("2026-12-20", "other", 20)}
    # One weigh-in a day: the first.
    assert {d: kg for d, (_, kg) in got["weights"].items()} == {"2026-12-20": 71.2}


def test_nights():
    night = {"date": "2026-12-20", "minutes": 431.6, "start": "23:40", "end": "07:05"}
    assert parse(nights=[night])["nights"] == {"2026-12-20": (432, "23:40", "07:05")}
    assert parse()["nights"] == {}, "an app from before sleep"
    for odd in ({"minutes": 10}, {"minutes": True}, {"minutes": 2000}, {"start": "24:00"}, {"end": "7:05"},
                {"end": None}, {"start": "23:40\n"}, {"date": "2026-12-01"}):
        assert parse(nights=[{**night, **odd}])["nights"] == {}, odd
    assert ah.parse({**BASE, "nights": [night] * (ah.WINDOW_MAX + 3)}, TODAY) is None
    assert ah.parse({**BASE, "nights": None}, TODAY) is None


def test_a_weigh_in_from_the_future_is_skipped():
    at = datetime.now(timezone.utc) + timedelta(hours=2)
    day = at.date().isoformat()
    got = ah.parse({"from": day, "to": day, "weights": [{"date": day, "kg": 70, "at": at.isoformat()}]}, day)
    assert got["weights"] == {}


@pytest.mark.parametrize("workouts, expected", [
    ([], False),
    ([("walking", 180)], False),
    ([("yoga", 60), ("walking", 120), ("other", 90)], False),
    ([("strength", 30)], True),
    ([("strength", 29)], False),
    ([("running", 15), ("cycling", 15)], True),     # together
    ([("hiking", 90), ("walking", 10)], True),
])
def test_what_counts_as_a_training_day(workouts, expected):
    assert ah.trains(workouts) is expected


def test_nothing_from_apple_health_reaches_a_prompt():
    from lib.config import profile_summary_line
    profile = {"age": 30, "sex": "female", "weight_kg": 71.6, "goal": "lose", "training_day": True}
    assert "71.6 kg" in profile_summary_line(profile) and "TRAINING" in profile_summary_line(profile)
    line = profile_summary_line({**profile, "weight_from_health": True, "_training_from_health": True})
    assert "71.6" not in line and "kg" not in line and "TRAINING" not in line
    from lib.memory import HistoryTools
    from datetime import date
    assert "health_day IS NULL" in HistoryTools(None, 1, date(2026, 12, 22), None)._weights_sql
    assert HistoryTools(None, 1, date(2026, 12, 22), None, imported_weights=True)._weights_sql == ""


@pytest.mark.parametrize("profile, ok", [
    ({"age": 30}, True), ({"age": 18}, True), ({"age": 17}, False), ({}, False), (None, False),
    ({"age": 30, "_protected": True}, False),
])
def test_adults_only(flag, profile, ok):
    assert ah.available(profile, 1) is ok


def test_off_by_default():
    assert ah.FLAG in flags.KNOWN_FLAGS
    assert not ah.available({"age": 30}, 1)


def test_health_tables_go_with_the_consent():
    assert {"apple_health_links", "health_days", "health_workouts", "health_nights"} <= set(privacy.HEALTH_TABLES)


@pytest.mark.parametrize("question", ["Чи можу я синхронізувати кроки з Apple Health?",
                                      "Як підключити Apple Здоровʼя?", "Does KusWise have Apple Health?"])
@pytest.mark.parametrize("lang", ["uk", "en"])
def test_help_answers_only_where_the_feature_is_on(monkeypatch, question, lang):
    profile = {"user_id": 5, "age": 30, "lang": lang}
    assert product_help.answer(None, profile, question, "chat", lang) == t("product_help.unknown", locale=lang)
    monkeypatch.setenv("FEATURES", "apple_health=on")
    assert product_help.answer(None, profile, question, "chat", lang) == t("product_help.apple_health", locale=lang)
    assert product_help.answer(None, {**profile, "age": 15}, question, "chat", lang) == t("product_help.unknown", locale=lang)


@pytest.mark.parametrize("lang", ["uk", "en"])
def test_privacy_command_tells_about_it_only_where_it_works(monkeypatch, lang):
    from lib import i18n
    from lib.handlers import privacy as handler
    sent = []
    monkeypatch.setattr(handler, "send_message", lambda chat, text, **kw: sent.append(text))
    monkeypatch.setattr(handler.privacy, "consent_status", lambda *a, **kw: None)
    for age, there in ((30, True), (15, False)):
        monkeypatch.setenv("FEATURES", "privacy_cmds=on,apple_health=on")
        handler.handle_privacy_command(None, 1, 1, "/privacy", {"lang": lang, "age": age})
        assert (i18n.t("privacy.apple_health", locale=lang) in sent[-1]) is there
        assert len(sent[-1]) < 4096


def test_an_error_report_has_no_local_variables(monkeypatch):
    sentry_sdk = pytest.importorskip("sentry_sdk")
    from lib import log
    options = {}
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: options.update(kw))
    monkeypatch.setattr(log, "_sentry_initialized", False)
    monkeypatch.setattr(log, "_sentry_active", False)
    monkeypatch.setenv("SENTRY_DSN", "https://x@example.invalid/1")
    log.setup_sentry("qa")
    assert options["include_local_variables"] is False
