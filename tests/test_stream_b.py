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


# ---------- fake DB ----------


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.calls.append((sql, params))
        self.rowcount = self.conn.rowcount

    def fetchall(self):
        return list(self.conn.rows)

    def fetchone(self):
        return self.conn.rows[0] if self.conn.rows else None


class _Conn:
    def __init__(self, rows=None, rowcount=0):
        self.calls: list = []
        self.rows = rows or []
        self.rowcount = rowcount
        self.commits = 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass


# ---------- lib/cohorts.py: SQL shape ----------


def _sql(conn, i=0):
    return " ".join(conn.calls[i][0].split())


def test_cohort_queries_guard_unknown_timezones_and_use_windows():
    from lib import cohorts
    for fn in (cohorts.summary_cohort, cohorts.nudge_cohort, cohorts.morning_cohort):
        conn = _Conn()
        fn(conn)
        sql, params = conn.calls[0]
        flat = " ".join(sql.split())
        # 1.13: AT TIME ZONE only ever sees a zone Postgres knows.
        assert "pg_timezone_names" in flat
        assert "AT TIME ZONE up.tz" not in flat
        assert params["fallback_tz"] == "Europe/Kyiv"
        # 1.14: a window of local hours, not one exact hour.
        assert "EXTRACT(HOUR FROM ul.lnow) >= %(h_from)s" in flat
        assert "< %(h_to)s" in flat
        assert "= %s" not in flat
        assert "LIMIT %(limit)s" in flat
        assert "blocked_at IS NULL" in flat
    conn = _Conn()
    cohorts.summary_cohort(conn)
    assert (conn.calls[0][1]["h_from"], conn.calls[0][1]["h_to"]) == (22, 24)
    conn = _Conn()
    cohorts.morning_cohort(conn)
    assert (conn.calls[0][1]["h_from"], conn.calls[0][1]["h_to"]) == (8, 11)


def test_summary_cohort_matches_user_local_today_and_unsent():
    from lib import cohorts
    conn = _Conn(rows=[(5, "2026-12-16")])
    out = cohorts.summary_cohort(conn)
    assert out == [(5, "2026-12-16")]
    flat = _sql(conn)
    assert "dl.date = TO_CHAR(ul.lnow, 'YYYY-MM-DD')" in flat
    assert "dl.summary_sent = 0" in flat
    assert "ul.onboarding_step = 'done'" in flat


def test_nudge_cohort_rows_carry_cadence_inputs():
    from lib import cohorts
    conn = _Conn(rows=[(9, "uk", 4, 1)])
    out = cohorts.nudge_cohort(conn)
    assert out == [{"user_id": 9, "lang": "uk", "inactive_days": 4, "days_since_sent": 1}]
    flat = _sql(conn)
    assert "COALESCE(ul.nudge_optout, 0) = 0" in flat
    assert "last_nudge_sent_at" in flat


def test_morning_cohort_drops_unfinished_onboarding_after_n_days():
    """1.19: mid-onboarding users only during their first days."""
    from lib import cohorts
    conn = _Conn()
    cohorts.morning_cohort(conn)
    flat = _sql(conn)
    params = conn.calls[0][1]
    assert "ul.onboarding_step = 'done' OR" in flat
    assert "make_interval(days => %(unfinished_days)s)" in flat
    assert params["unfinished_days"] == cohorts.UNFINISHED_ONBOARDING_DAYS == 9


def test_activation_cohorts_keep_f17_gates():
    from lib import cohorts
    for stage, (prev, age) in cohorts.ACTIVATION_STAGES.items():
        conn = _Conn(rows=[(1, "en", "Ann", 1800)])
        out = cohorts.activation_cohort(conn, stage)
        assert out == [{"user_id": 1, "lang": "en", "first_name": "Ann", "cal": 1800}]
        flat = _sql(conn)
        params = conn.calls[0][1]
        assert "NOT EXISTS (SELECT 1 FROM meals m WHERE m.user_id = ul.user_id)" in flat
        assert params["prev_step"] == prev and params["min_age"] == age
        assert "last_morning_sent_at" in flat


def test_premark_only_closes_days_finished_in_user_tz():
    """1.12: 00:00 UTC must not close the current day of a New York user."""
    from lib import cohorts
    conn = _Conn(rowcount=3)
    assert cohorts.premark_finished_days(conn) == 3
    flat = _sql(conn)
    assert flat.startswith("WITH ul AS")
    assert "UPDATE daily_logs dl SET summary_sent = 1" in flat
    assert "dl.date < TO_CHAR(ul.lnow, 'YYYY-MM-DD')" in flat
    assert conn.commits == 1


def test_weekly_cohort_uses_local_week_and_window():
    from datetime import date
    from lib import cohorts
    conn = _Conn(rows=[(3, "en", None, date(2026, 12, 14))])
    out = cohorts.weekly_checkin_cohort(conn)
    assert out == [{"user_id": 3, "lang": "en", "awaiting_input_type": None,
                    "local_date": date(2026, 12, 14)}]
    flat = _sql(conn)
    params = conn.calls[0][1]
    assert "EXTRACT(ISODOW FROM ul.lnow) BETWEEN %(d_from)s AND %(d_to)s" in flat
    assert "date_trunc('week', ul.lnow)" in flat
    assert "COALESCE(ul.nudge_optout, 0) = 0" in flat  # obeys /quiet (5.4)
    assert (params["d_from"], params["d_to"]) == (1, 3)
    assert (params["h_from"], params["h_to"]) == (9, 21)


@pytest.mark.parametrize("inactive, since, allowed", [
    (0, None, True), (2, 1, True),            # active: daily
    (3, 1, False), (5, 2, False), (5, 3, True),   # quiet: every 3 days
    (14, 6, False), (20, 7, True),            # 2+ weeks: weekly
    (30, None, False), (90, 30, False),       # a month+: stop
    (None, None, True),
])
def test_cadence_for_inactive_users(inactive, since, allowed):
    from lib import cohorts
    assert cohorts.cadence_allows(inactive, since) is allowed


# ---------- datehelpers: Postgres-side tz validation (1.13) ----------


def test_is_valid_tz_checks_postgres_when_conn_given():
    from lib import datehelpers as dh
    assert dh.is_valid_tz("Europe/Kyiv") is True
    assert dh.is_valid_tz("Europe/Kyiv", conn=_Conn(rows=[(1,)])) is True
    assert dh.is_valid_tz("Europe/Kyiv", conn=_Conn(rows=[])) is False
    assert dh.is_valid_tz("Not/AZone", conn=_Conn(rows=[(1,)])) is False


def test_today_str_for_user_uses_profile_tz(monkeypatch):
    from lib import datehelpers as dh
    seen = []
    monkeypatch.setattr(dh, "today_str_user", lambda tz: seen.append(tz) or "2026-12-15")
    assert dh.today_str_for_user(_Conn(rows=[("America/New_York",)]), 1) == "2026-12-15"
    assert seen == ["America/New_York"]


# ---------- crons ----------


def _no_db_bracket(monkeypatch, mod):
    monkeypatch.setattr(mod, "get_conn", lambda: _Conn())
    monkeypatch.setattr(mod, "init_db", lambda conn: None)
    monkeypatch.setattr(mod, "start_cron_run", lambda conn, name: 1)
    finished = []
    monkeypatch.setattr(mod, "finish_cron_run",
                        lambda conn, run_id, status, result, err: finished.append(status))
    monkeypatch.setattr(mod, "_SEND_DELAY_S", 0, raising=False)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None, raising=False)
    return finished


def test_all_crons_use_start_finish_bracket():
    for name in ("cron_daily_summary", "cron_good_morning", "cron_midnight_reset",
                 "cron_weekly_weight_checkin", "cron_health_monitor"):
        src = open(os.path.join(_ROOT, "api", f"{name}.py")).read()
        assert f'start_cron_run(conn, "{name}")' in src, name
        assert "finish_cron_run(conn, run_id, status" in src, name
        assert "record_cron_run(conn" not in src, name
        assert src.find("run_id: int | None = None") < src.find(f'start_cron_run(conn, "{name}")')


def test_daily_summary_cron_flag_off_keeps_old_nudge(monkeypatch):
    mod = importlib.import_module("api.cron_daily_summary")
    finished = _no_db_bracket(monkeypatch, mod)
    monkeypatch.delenv("FEATURES", raising=False)
    monkeypatch.setattr(mod.cohorts, "nudge_cohort", lambda conn: [
        {"user_id": 1, "lang": "uk", "inactive_days": 40, "days_since_sent": 1}])
    monkeypatch.setattr(mod.cohorts, "summary_cohort", lambda conn: [])
    sent = []
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda conn, uid, text, markup=None: sent.append((uid, markup)) or "sent")
    monkeypatch.setattr(mod, "mark_nudge_sent", lambda conn, uid: None)
    out = mod.run_daily_summary()
    assert out["sent_nudge"] == 1 and sent == [(1, None)]
    assert finished == ["ok"]


def test_daily_summary_cron_notify_v2_button_and_cadence(monkeypatch):
    mod = importlib.import_module("api.cron_daily_summary")
    _no_db_bracket(monkeypatch, mod)
    monkeypatch.setenv("FEATURES", "notify_v2=on")
    monkeypatch.setattr(mod.cohorts, "nudge_cohort", lambda conn: [
        {"user_id": 1, "lang": "uk", "inactive_days": 1, "days_since_sent": 1},
        {"user_id": 2, "lang": "en", "inactive_days": 40, "days_since_sent": 9},
    ])
    monkeypatch.setattr(mod.cohorts, "summary_cohort", lambda conn: [])
    sent = []
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda conn, uid, text, markup=None: sent.append((uid, markup)) or "sent")
    monkeypatch.setattr(mod, "mark_nudge_sent", lambda conn, uid: None)
    out = mod.run_daily_summary()
    assert [u for u, _ in sent] == [1]
    markup = sent[0][1]
    assert markup["inline_keyboard"][0][0]["callback_data"] == "nudge:off"
    assert out["skipped_cadence"] == 1


def test_daily_summary_cron_sends_summary_for_matched_local_day(monkeypatch):
    mod = importlib.import_module("api.cron_daily_summary")
    _no_db_bracket(monkeypatch, mod)
    monkeypatch.setattr(mod.cohorts, "nudge_cohort", lambda conn: [])
    monkeypatch.setattr(mod.cohorts, "summary_cohort", lambda conn: [(7, "2026-12-15")])
    monkeypatch.setattr(mod, "get_profile", lambda conn, uid: {"onboarding_step": "done"})
    monkeypatch.setattr(mod, "profile_is_complete", lambda p: True)
    built = []
    monkeypatch.setattr(mod, "build_daily_summary",
                        lambda conn, uid, day, profile: built.append(day) or "text")
    outcomes = iter(["failed"])
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda conn, uid, text, markup=None: next(outcomes))
    marked = []
    monkeypatch.setattr(mod, "mark_summary_sent", lambda conn, uid, day: marked.append(day))
    monkeypatch.setattr(mod, "save_recommendation", lambda *a: None)
    out = mod.run_daily_summary()
    # A failed send is not stamped, so the next fire in the window retries.
    assert built == ["2026-12-15"] and marked == [] and out["sent_summary"] == 0


def test_daily_summary_cron_time_budget_defers_rest(monkeypatch):
    mod = importlib.import_module("api.cron_daily_summary")
    _no_db_bracket(monkeypatch, mod)
    monkeypatch.setenv("CRON_TIME_BUDGET_S", "0")
    monkeypatch.setattr(mod.cohorts, "nudge_cohort", lambda conn: [
        {"user_id": 1, "lang": "uk", "inactive_days": 0, "days_since_sent": None}])
    monkeypatch.setattr(mod.cohorts, "summary_cohort", lambda conn: [(2, "2026-12-15")])
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda *a, **k: pytest.fail("must not send after budget"))
    out = mod.run_daily_summary()
    assert out["ok"] is True and out["deferred"] == 2


def test_good_morning_mid_onboarding_has_no_button_done_has_with_flag(monkeypatch):
    mod = importlib.import_module("api.cron_good_morning")
    _no_db_bracket(monkeypatch, mod)
    monkeypatch.setenv("FEATURES", "notify_v2=on")
    monkeypatch.setattr(mod.cohorts, "activation_cohort", lambda conn, stage: [])
    monkeypatch.setattr(mod.cohorts, "morning_cohort", lambda conn: [
        {"user_id": 1, "lang": "uk", "onboarding_step": "awaiting_sex",
         "inactive_days": 50, "days_since_sent": 1},
        {"user_id": 2, "lang": "en", "onboarding_step": "done",
         "inactive_days": 0, "days_since_sent": 1},
    ])
    sent = []
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda conn, uid, text, markup=None: sent.append((uid, markup)) or "sent")
    monkeypatch.setattr(mod, "mark_morning_sent", lambda conn, uid: None)
    out = mod.run_good_morning()
    assert out["sent"] == 2
    assert sent[0] == (1, None)
    assert sent[1][1]["inline_keyboard"][0][0]["callback_data"] == "nudge:off"


def test_midnight_reset_premarks_per_user_tz():
    src = open(os.path.join(_ROOT, "api", "cron_midnight_reset.py")).read()
    assert "cohorts.premark_finished_days(conn)" in src
    assert "mark_all_previous_summaries_sent" not in src


def _weekly_setup(monkeypatch, rows, outcome="sent"):
    mod = importlib.import_module("api.cron_weekly_weight_checkin")
    _no_db_bracket(monkeypatch, mod)
    monkeypatch.setattr(mod.cohorts, "weekly_checkin_cohort", lambda conn: rows)
    log = []
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda conn, uid, text, markup=None: log.append(("send", uid)) or outcome)
    monkeypatch.setattr(mod, "set_awaiting_input",
                        lambda conn, uid, kind: log.append(("state", uid, kind)))
    monkeypatch.setattr(mod, "mark_weekly_checkin_sent",
                        lambda conn, uid: log.append(("stamp", uid)))
    monkeypatch.setattr(mod, "_send_weekly_recap_for", lambda conn, uid, end_date=None: True)
    return mod, log


def test_weekly_checkin_does_not_overwrite_another_input_state(monkeypatch):
    mod, log = _weekly_setup(monkeypatch, [
        {"user_id": 1, "lang": "uk", "awaiting_input_type": "barcode_manual", "local_date": None},
        {"user_id": 2, "lang": "uk", "awaiting_input_type": None, "local_date": None},
    ])
    out = mod.run_weekly_checkin()
    assert out["deferred_busy"] == 1 and out["sent"] == 1
    # State is set only after a successful send, then the stamp.
    assert log == [("send", 2), ("state", 2, "weight"), ("stamp", 2)]


def test_weekly_checkin_failed_send_is_retried_not_stamped(monkeypatch):
    mod, log = _weekly_setup(monkeypatch, [
        {"user_id": 2, "lang": "uk", "awaiting_input_type": None, "local_date": None},
    ], outcome="failed")
    out = mod.run_weekly_checkin()
    assert out["failed"] == 1 and log == [("send", 2)]


def test_vercel_json_schedules_and_max_duration():
    import json
    cfg = json.load(open(os.path.join(_ROOT, "vercel.json")))
    crons = {c["path"]: c["schedule"] for c in cfg["crons"]}
    assert crons["/api/cron_weekly_weight_checkin"] == "0 * * * *"
    assert cfg["functions"]["api/*.py"]["maxDuration"] == 300
    # Every cron file is scheduled, and every schedule points at a file.
    files = {"/api/" + os.path.basename(p)[:-3]
             for p in glob.glob(os.path.join(_ROOT, "api", "cron_*.py"))}
    assert files == set(crons)


def test_health_monitor_reports_unknown_timezones(monkeypatch):
    cm = importlib.import_module("api.cron_health_monitor")
    monkeypatch.setattr(cm.cohorts, "count_unknown_timezones",
                        lambda conn: {"Mars/Base": 2})
    out = cm._check_timezones(None)
    assert out["ok"] is False and "Mars/Base" in out["alerts"][0]
    monkeypatch.setattr(cm.cohorts, "count_unknown_timezones", lambda conn: {})
    assert cm._check_timezones(None)["ok"] is True
    # A check that cannot run turns into an alert, not an exception.
    bad = cm._safe_check("x", lambda c: 1 / 0, None)
    assert bad["ok"] is False and "x check failed" in bad["alerts"][0]
