"""CRON_QUIET_HOURS_UTC: the hourly crons skip the database overnight so an
idle Neon compute stays suspended (free plan: 100 CU-hours a month).

Covers the parser, the skip in each hourly cron (no connection is opened),
the scheduler exception (no QStash → the sweep never skips), the timezone
guard and the health monitor's adjusted expectations.
"""
from __future__ import annotations

import importlib
import io
import json
from datetime import datetime, timezone

import pytest

from lib import cohorts, cronkit

HOURLY_CRONS = [
    ("api.cron_daily_summary", "run_daily_summary"),
    ("api.cron_good_morning", "run_good_morning"),
    ("api.cron_weekly_weight_checkin", "run_weekly_checkin"),
    ("api.cron_scheduler", "run_scheduler"),
]


def _get(mod) -> tuple[int, dict]:
    """Call ``handler.do_GET`` without a socket; return (status, JSON body)."""
    h = mod.handler.__new__(mod.handler)
    h.headers = {}
    h.wfile = io.BytesIO()
    status: list[int] = []
    h.send_response = lambda code, *a: status.append(code)
    h.send_header = lambda *a: None
    h.end_headers = lambda: None
    h.do_GET()
    return status[0], json.loads(h.wfile.getvalue() or b"{}")


# ---------- parser ----------

def test_parse_quiet_hours_wraps_midnight():
    assert cronkit.parse_quiet_hours("22-5") == frozenset({22, 23, 0, 1, 2, 3, 4})
    assert cronkit.parse_quiet_hours(" 1-4 ") == frozenset({1, 2, 3})


def test_parse_quiet_hours_empty_means_off():
    assert cronkit.parse_quiet_hours("") == frozenset()
    assert cronkit.parse_quiet_hours(None) == frozenset()
    assert cronkit.parse_quiet_hours("3-3") == frozenset()


@pytest.mark.parametrize("raw", ["5-22", "abc", "22", "22-24", "-1-5", "22-5-7"])
def test_parse_quiet_hours_rejects_bad_or_too_long(raw):
    # "5-22" is 17 hours: a swapped range must not silence the crons all day.
    assert cronkit.parse_quiet_hours(raw) is None


def test_bad_value_turns_quiet_hours_off(monkeypatch):
    monkeypatch.setenv(cronkit.QUIET_ENV, "5-22")
    assert cronkit.quiet_hours_utc() == frozenset()
    assert cronkit.quiet_hours_invalid()
    assert not cronkit.in_quiet_hours(datetime(2026, 12, 17, 12, tzinfo=timezone.utc))


def test_in_quiet_hours(monkeypatch):
    monkeypatch.delenv(cronkit.QUIET_ENV, raising=False)
    night = datetime(2026, 12, 17, 23, 0, tzinfo=timezone.utc)
    assert not cronkit.in_quiet_hours(night)  # off by default
    monkeypatch.setenv(cronkit.QUIET_ENV, "22-5")
    assert cronkit.in_quiet_hours(night)
    assert cronkit.in_quiet_hours(datetime(2026, 12, 17, 4, 59, tzinfo=timezone.utc))
    assert not cronkit.in_quiet_hours(datetime(2026, 12, 17, 5, 0, tzinfo=timezone.utc))
    assert not cronkit.in_quiet_hours(datetime(2026, 12, 17, 21, 59, tzinfo=timezone.utc))


# ---------- hourly crons ----------

@pytest.mark.parametrize("module, runner", HOURLY_CRONS)
def test_hourly_cron_skips_database_in_quiet_hours(monkeypatch, module, runner):
    mod = importlib.import_module(module)
    monkeypatch.setattr(mod, "_authorized", lambda headers: True)
    monkeypatch.setattr(mod, "in_quiet_hours", lambda: True)
    if module == "api.cron_scheduler":
        monkeypatch.setattr(mod.scheduler, "qstash_enabled", lambda: True)

    def boom(*a, **k):
        raise AssertionError("database touched during quiet hours")

    monkeypatch.setattr(mod, "get_conn", boom)
    monkeypatch.setattr(mod, runner, boom)
    status, body = _get(mod)
    assert status == 200
    assert body == {"ok": True, "skipped": "quiet_hours"}


@pytest.mark.parametrize("module, runner", HOURLY_CRONS)
def test_hourly_cron_runs_outside_quiet_hours(monkeypatch, module, runner):
    mod = importlib.import_module(module)
    monkeypatch.setattr(mod, "_authorized", lambda headers: True)
    monkeypatch.setattr(mod, "in_quiet_hours", lambda: False)
    monkeypatch.setattr(mod, runner, lambda *a, **k: {"ok": True, "ran": 1})
    status, body = _get(mod)
    assert status == 200
    assert body == {"ok": True, "ran": 1}


def test_scheduler_sweep_never_skips_without_qstash(monkeypatch):
    """Without QStash the hourly sweep is the only thing that runs jobs."""
    mod = importlib.import_module("api.cron_scheduler")
    monkeypatch.setattr(mod, "_authorized", lambda headers: True)
    monkeypatch.setattr(mod, "in_quiet_hours", lambda: True)
    monkeypatch.setattr(mod.scheduler, "qstash_enabled", lambda: False)
    monkeypatch.setattr(mod, "run_scheduler", lambda source="cron": {"ok": True, "ran": 1})
    assert _get(mod) == (200, {"ok": True, "ran": 1})


def test_unauthorized_still_401_in_quiet_hours(monkeypatch):
    mod = importlib.import_module("api.cron_daily_summary")
    monkeypatch.setattr(mod, "_authorized", lambda headers: False)
    monkeypatch.setattr(mod, "in_quiet_hours", lambda: True)
    h = mod.handler.__new__(mod.handler)
    h.headers = {}
    h.wfile = io.BytesIO()
    status: list[int] = []
    h.send_response = lambda code, *a: status.append(code)
    h.send_header = lambda *a: None
    h.end_headers = lambda: None
    h.do_GET()
    assert status == [401]


# ---------- timezone guard ----------

QUIET = cronkit.parse_quiet_hours("22-5")
WINTER = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
SUMMER = datetime(2026, 7, 1, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("now", [WINTER, SUMMER])
def test_kyiv_windows_survive_22_to_5(now):
    assert cohorts.windows_hidden_by(QUIET, "Europe/Kyiv", now) == []


def test_far_timezones_lose_a_window():
    # London, winter: 22:00–23:59 local is 22–24 UTC, all quiet.
    assert cohorts.windows_hidden_by(QUIET, "Europe/London", WINTER) == ["evening"]
    # New York, winter: the evening window is 03–05 UTC.
    assert cohorts.windows_hidden_by(QUIET, "America/New_York", WINTER) == ["evening"]
    # Tokyo: 08:00–10:59 local is 23–02 UTC.
    assert cohorts.windows_hidden_by(QUIET, "Asia/Tokyo", WINTER) == ["morning"]


def test_half_hour_offset_and_unknown_zone():
    # Kolkata (UTC+5:30): the 05:00 UTC fire lands at 10:30 local.
    assert cohorts.windows_hidden_by(QUIET, "Asia/Kolkata", WINTER) == []
    # Unknown zone falls back to Kyiv, like the cohort queries do.
    assert cohorts.windows_hidden_by(QUIET, "Mars/Olympus", WINTER) == []


def test_no_quiet_hours_hides_nothing():
    assert cohorts.windows_hidden_by(frozenset(), "Asia/Tokyo", WINTER) == []


# ---------- health monitor ----------

def test_health_monitor_expects_fewer_starts(monkeypatch):
    cm = importlib.import_module("api.cron_health_monitor")
    monkeypatch.delenv(cronkit.QUIET_ENV, raising=False)
    assert cm._hourly_thresholds() == (20, 24)
    monkeypatch.setenv(cronkit.QUIET_ENV, "22-5")
    assert cm._hourly_thresholds() == (13, 17)
    assert cm._hourly_thresholds(skips_quiet=False) == (20, 24)


def test_health_monitor_cron_firing_uses_quiet_floor(monkeypatch):
    cm = importlib.import_module("api.cron_health_monitor")
    monkeypatch.setenv(cronkit.QUIET_ENV, "22-5")
    monkeypatch.setattr(cm, "count_cron_runs_24h_by_status", lambda conn, name: {
        "started": 15, "finished_ok": 15, "errored": 0, "running_unfinished": 0})
    out = cm._check_cron_firing(conn=None, today_dow=2)
    assert out["ok"], out["alerts"]
    monkeypatch.delenv(cronkit.QUIET_ENV)
    out = cm._check_cron_firing(conn=None, today_dow=2)
    assert any("15/24" in a for a in out["alerts"])


def test_health_monitor_quiet_check(monkeypatch):
    cm = importlib.import_module("api.cron_health_monitor")
    monkeypatch.delenv(cronkit.QUIET_ENV, raising=False)
    assert cm._check_quiet_hours(None) == {"ok": True, "lines": [], "alerts": []}

    monkeypatch.setenv(cronkit.QUIET_ENV, "22-5")
    monkeypatch.setattr(cm.cohorts, "count_by_timezone",
                        lambda conn: {"Europe/Kyiv": 40, "Asia/Tokyo": 2})
    out = cm._check_quiet_hours(None)
    assert not out["ok"]
    assert "skip 7 of 24" in out["lines"][0]
    assert len(out["alerts"]) == 1
    assert "2 users in Asia/Tokyo" in out["alerts"][0]
    assert "morning" in out["alerts"][0]

    monkeypatch.setattr(cm.cohorts, "count_by_timezone", lambda conn: {"Europe/Kyiv": 40})
    assert cm._check_quiet_hours(None)["ok"]

    monkeypatch.setenv(cronkit.QUIET_ENV, "5-22")
    out = cm._check_quiet_hours(None)
    assert not out["ok"] and "ignored" in out["alerts"][0]
