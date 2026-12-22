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

    def rollback(self):
        pass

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
        assert "EXTRACT(HOUR FROM ul.lnow) >= %(h_from)s::int" in flat
        assert "< %(h_to)s::int" in flat
        assert "= %s" not in flat
        assert "LIMIT %(limit)s::int" in flat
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
    assert "make_interval(days => %(unfinished_days)s::int)" in flat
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
    assert "EXTRACT(ISODOW FROM ul.lnow) BETWEEN %(d_from)s::int AND %(d_to)s::int" in flat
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
    if hasattr(mod, "time"):
        monkeypatch.setattr(mod.time, "sleep", lambda s: None)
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
    assert "cohorts.premark_finished_days" in src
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


def test_weekly_checkin_asks_nothing_when_apple_health_has_the_weight(monkeypatch):
    from lib import apple_health
    mod, log = _weekly_setup(monkeypatch, [
        {"user_id": 2, "lang": "uk", "awaiting_input_type": None, "local_date": None},
    ])
    monkeypatch.setattr(apple_health, "fresh_weight", lambda conn, uid: True)
    out = mod.run_weekly_checkin()
    assert log == [("stamp", 2)] and out["recaps_sent"] == 1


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


# ---------- lib/scheduler.py ----------


@pytest.fixture
def sched(monkeypatch):
    from lib import scheduler
    scheduler._reset_for_tests()
    for k in ("QSTASH_TOKEN", "SCHEDULER_WAKE_URL", "VERCEL_PROJECT_PRODUCTION_URL",
              "QSTASH_CURRENT_SIGNING_KEY", "QSTASH_NEXT_SIGNING_KEY"):
        monkeypatch.delenv(k, raising=False)
    yield scheduler
    scheduler._reset_for_tests()


def test_scheduler_register_validates_kind_and_rejects_double(sched):
    def h(conn, job):
        return None
    sched.register("wellbeing.ask", h)
    sched.register("wellbeing.ask", h)  # idempotent for the same function
    with pytest.raises(ValueError):
        sched.register("wellbeing.ask", lambda c, j: None)
    with pytest.raises(ValueError):
        sched.register("NoDot", h)


def test_scheduler_autoloads_provider_module_by_kind_prefix(sched, monkeypatch):
    imported = []

    def fake_import(name):
        imported.append(name)
        if name == "lib.wellbeing":
            sched.register("wellbeing.ask", lambda c, j: None)
            return object()
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(sched.importlib, "import_module", fake_import)
    assert sched.get_handler("wellbeing.ask") is not None
    assert sched.get_handler("nothere.job") is None
    assert sched.get_handler("nothere.job") is None   # import tried once
    assert imported == ["lib.wellbeing", "lib.nothere"]


def test_schedule_inserts_commits_then_publishes(sched, monkeypatch):
    from datetime import datetime, timedelta, timezone
    order = []
    conn = _Conn(rows=[(41,)])
    conn.commit = lambda: order.append("commit")
    monkeypatch.setattr(sched, "publish_wakeup",
                        lambda job_id, due_at: order.append(("publish", job_id, due_at)))
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    jid = sched.schedule(conn, "wellbeing.ask", 7, timedelta(hours=1), {"meal_ids": [1]},
                         dedupe_key="wb:7", now=now)
    assert jid == 41
    sql, params = conn.calls[0]
    assert "ON CONFLICT (kind, dedupe_key) WHERE status = 'pending'" in sql
    assert params["due_at"] == now + timedelta(hours=1)
    assert params["dedupe_key"] == "wb:7" and params["user_id"] == 7
    assert order == ["commit", ("publish", 41, now + timedelta(hours=1))]
    with pytest.raises(ValueError):
        sched.schedule(_Conn(rows=[(1,)]), "wellbeing.ask", 7, datetime(2026, 12, 16, 12))


def _job(sched, jid=1, kind="test.job", attempts=1, max_attempts=3):
    from datetime import datetime, timezone
    return sched.Job(id=jid, kind=kind, user_id=5,
                     due_at=datetime(2026, 12, 16, tzinfo=timezone.utc),
                     payload={"x": 1}, attempts=attempts, max_attempts=max_attempts)


def _run_with_jobs(sched, monkeypatch, jobs, budget=None):
    batches = [list(jobs), []]
    monkeypatch.setattr(sched, "_claim", lambda conn, limit, grace: batches.pop(0))
    executed = []

    def fake_exec(conn, sql, params):
        for name in ("_SQL_DONE", "_SQL_FAIL", "_SQL_RETRY", "_SQL_RELEASE",
                     "_SQL_MARK_LOST", "_SQL_EXPIRE", "_SQL_PRUNE"):
            if sql is getattr(sched, name):
                executed.append((name, params.get("id")))
        return 0

    monkeypatch.setattr(sched, "_exec_count", fake_exec)
    out = sched.run_due(_Conn(), budget=budget)
    return out, [e for e in executed if e[0] not in ("_SQL_MARK_LOST", "_SQL_EXPIRE")]


def test_run_due_dispatches_and_records_outcomes(sched, monkeypatch):
    seen = []
    sched.register("test.ok", lambda conn, job: seen.append((job.id, job.payload)))

    def flaky(conn, job):
        raise sched.Retry(60, "not yet")
    sched.register("test.retry", flaky)

    def broken(conn, job):
        raise RuntimeError("boom")
    sched.register("test.broken", broken)
    monkeypatch.setattr(sched, "_log", lambda *a, **k: None)

    jobs = [_job(sched, 1, "test.ok"), _job(sched, 2, "test.retry"),
            _job(sched, 3, "test.broken", attempts=3, max_attempts=3),
            _job(sched, 4, "missing.kind")]
    monkeypatch.setattr(sched.importlib, "import_module",
                        lambda name: (_ for _ in ()).throw(ModuleNotFoundError(name)))
    out, executed = _run_with_jobs(sched, monkeypatch, jobs)
    assert seen == [(1, {"x": 1})]
    assert executed == [("_SQL_DONE", 1), ("_SQL_RETRY", 2), ("_SQL_FAIL", 3), ("_SQL_FAIL", 4)]
    assert (out["done"], out["retried"], out["failed"], out["no_handler"]) == (1, 1, 1, 1)
    assert out["errors"][0]["job_id"] == 3


def test_run_due_releases_claimed_jobs_when_budget_runs_out(sched, monkeypatch):
    calls = []
    sched.register("test.ok", lambda conn, job: calls.append(job.id))

    class _Budget:
        def __init__(self):
            self.n = 0

        def exhausted(self):
            self.n += 1
            return self.n > 2   # loop check + first job ok, then out

    out, executed = _run_with_jobs(sched, monkeypatch,
                                   [_job(sched, 1, "test.ok"), _job(sched, 2, "test.ok"),
                                    _job(sched, 3, "test.ok")], budget=_Budget())
    assert calls == [1]
    assert executed == [("_SQL_DONE", 1), ("_SQL_RELEASE", 2), ("_SQL_RELEASE", 3)]
    assert out["released"] == 2


def test_scheduler_sql_never_retries_running_jobs_and_claims_atomically(sched):
    claim = " ".join(sched._SQL_CLAIM.split())
    assert "FOR UPDATE SKIP LOCKED" in claim
    assert "status = 'pending'" in claim and "SET status = 'running'" in claim
    lost = " ".join(sched._SQL_MARK_LOST.split())
    assert "SET status = 'lost'" in lost and "status = 'running'" in lost
    # Finishing only touches a job this dispatcher still owns.
    for sql in (sched._SQL_DONE, sched._SQL_FAIL, sched._SQL_RETRY, sched._SQL_RELEASE):
        assert "AND status = 'running'" in sql


def test_publish_wakeup_headers(sched, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setenv("QSTASH_TOKEN", "tok")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "kuswise.example.app")
    sent = {}

    class _Resp:
        status_code = 201

    def poster(url, headers, content, timeout):
        sent.update(url=url, headers=headers, content=content)
        return _Resp()

    due = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert sched.publish_wakeup(9, due, poster=poster) is True
    assert sent["url"] == ("https://qstash.upstash.io/v2/publish/"
                           "https://kuswise.example.app/api/cron_scheduler")
    h = sent["headers"]
    assert h["Authorization"] == "Bearer tok"
    assert int(h["Upstash-Not-Before"]) == int(due.timestamp()) + 2
    assert h["Upstash-Deduplication-Id"].startswith("kw-job-9-")
    assert '"job_id": 9' in sent["content"]


def test_publish_wakeup_is_off_without_token_and_never_raises(sched):
    from datetime import datetime, timezone
    due = datetime(2026, 12, 16, tzinfo=timezone.utc)
    assert sched.publish_wakeup(1, due, poster=lambda *a, **k: 1 / 0) is False
    import os as _os
    _os.environ["QSTASH_TOKEN"] = "tok"
    _os.environ["SCHEDULER_WAKE_URL"] = "https://x.example/api/cron_scheduler"
    try:
        assert sched.publish_wakeup(1, due, poster=lambda *a, **k: 1 / 0) is False
    finally:
        del _os.environ["QSTASH_TOKEN"], _os.environ["SCHEDULER_WAKE_URL"]


def _jwt(key, claims, alg="HS256"):
    import base64
    import hashlib
    import hmac
    import json

    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    head = enc({"alg": alg, "typ": "JWT"})
    body = enc(claims)
    sig = hmac.new(key.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}." + base64.urlsafe_b64encode(sig).decode().rstrip("=")


def test_verify_qstash_signature(sched):
    import base64
    import hashlib
    url = "https://kuswise.example.app/api/cron_scheduler"
    raw = b'{"job_id": 9}'
    body_hash = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode()
    claims = {"iss": "Upstash", "sub": url, "exp": 2000, "nbf": 1000, "body": body_hash}
    good = _jwt("sig_current", claims)
    kw = dict(url=url, keys=["sig_current", "sig_next"], now=1500)
    assert sched.verify_qstash_signature(good, raw, **kw) is True
    assert sched.verify_qstash_signature(_jwt("sig_next", claims), raw, **kw) is True
    assert sched.verify_qstash_signature(_jwt("other", claims), raw, **kw) is False
    assert sched.verify_qstash_signature(good, b"tampered", **kw) is False
    assert sched.verify_qstash_signature(good, raw, **{**kw, "now": 5000}) is False
    assert sched.verify_qstash_signature(
        _jwt("sig_current", {**claims, "sub": "https://evil/"}), raw, **kw) is False
    assert sched.verify_qstash_signature(_jwt("sig_current", claims, alg="none"), raw, **kw) is False
    assert sched.verify_qstash_signature("garbage", raw, **kw) is False
    # No signing keys configured → fail closed.
    assert sched.verify_qstash_signature(good, raw, url=url, keys=[], now=1500) is False


def test_cron_scheduler_endpoint_auth(monkeypatch):
    import io
    mod = importlib.import_module("api.cron_scheduler")
    ran = []
    monkeypatch.setattr(mod, "run_scheduler", lambda source: ran.append(source) or {"ok": True})

    def call(method, headers, body=b""):
        h = mod.handler.__new__(mod.handler)
        h.headers = headers
        h.rfile = io.BytesIO(body)
        h.wfile = io.BytesIO()
        codes = []
        h.send_response = codes.append
        h.send_header = lambda *a: None
        h.end_headers = lambda: None
        getattr(h, method)()
        return codes[0]

    assert call("do_GET", {}) == 401
    assert call("do_GET", {"Authorization": "Bearer test-cron-secret"}) == 200
    monkeypatch.setattr(mod.scheduler, "verify_qstash_signature", lambda sig, body: False)
    assert call("do_POST", {"Content-Length": "2", "Upstash-Signature": "x"}, b"{}") == 401
    monkeypatch.setattr(mod.scheduler, "verify_qstash_signature", lambda sig, body: True)
    assert call("do_POST", {"Content-Length": "2", "Upstash-Signature": "x"}, b"{}") == 200
    assert ran == ["cron", "qstash"]


def test_scheduled_jobs_migration_in_stream_b_range():
    from lib import migrations
    ids = [i for i, name in migrations.discover() if name.startswith("m12")]
    assert 120 in ids
    lo, hi = migrations.RANGES["B"]
    assert all(lo <= i <= hi for i in ids)
    m = importlib.import_module("lib.migrations.m120_scheduled_jobs")
    conn = _Conn()
    with conn.cursor() as cur:
        m.up(cur)
    ddl = " ".join(" ".join(s.split()) for s, _ in conn.calls)
    assert "CREATE TABLE IF NOT EXISTS scheduled_jobs" in ddl
    assert "DROP" not in ddl.upper()
    assert "WHERE status = 'pending' AND dedupe_key IS NOT NULL" in ddl


# ---------- release-2-0 follow-ups: A (1.6, 1.8, 1.9) and G (retention) ----------


@pytest.mark.parametrize("resp, outcome, blocked", [
    ({"ok": True, "result": {}}, "sent", False),
    ({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"},
     "blocked", True),
    ({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"},
     "blocked", True),
    # A plain 400 (e.g. bad entity) is not a block — FIX_PLAN 1.6.
    ({"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities"},
     "failed", False),
    ({"ok": False, "error_code": 429, "parameters": {"retry_after": 30}}, "failed", False),
    # No clear ok:true → not "sent", so no stamp — FIX_PLAN 1.8.
    ({"error": "timeout"}, "failed", False),
    (None, "failed", False),
])
def test_send_with_autoblock_uses_is_blocked_response(monkeypatch, resp, outcome, blocked):
    from lib import cronkit
    stamped = []
    monkeypatch.setattr(cronkit, "set_blocked", lambda conn, uid, b: stamped.append((uid, b)))
    out = cronkit.send_with_autoblock(None, 5, "hi", sender=lambda *a, **k: resp)
    assert out == outcome
    assert stamped == ([(5, True)] if blocked else [])


def test_no_cron_matches_raw_400_403():
    for path in glob.glob(os.path.join(_ROOT, "api", "cron_*.py")) + [
            os.path.join(_ROOT, "lib", "cronkit.py")]:
        src = open(path).read()
        assert "(400, 403)" not in src, path


def _midnight(monkeypatch):
    mod = importlib.import_module("api.cron_midnight_reset")
    _no_db_bracket(monkeypatch, mod)
    calls = []
    monkeypatch.setattr(mod.cohorts, "premark_finished_days", lambda c: calls.append("premark") or 2)
    monkeypatch.setattr(mod, "_delete_stale_pending_photos", lambda c: calls.append("photos") or 0)
    monkeypatch.setattr(mod, "cleanup_old_quotas", lambda c, keep_days: calls.append("quotas"))
    monkeypatch.setattr(mod, "cleanup_old_menu_ocr_results", lambda c, max_age_hours: None)
    monkeypatch.setattr(mod, "cleanup_old_meal_plans", lambda c, max_age_days: None)
    monkeypatch.setattr(mod, "cleanup_service_tables",
                        lambda c: calls.append("service") or {"processed_updates": 4})
    monkeypatch.setattr(mod, "finalize_stuck_tz_users", lambda c, max_age_hours: [])
    monkeypatch.setattr(mod, "get_users_to_auto_quiet", lambda c, days: [])
    rolled = []
    monkeypatch.setattr(mod, "safe_rollback", lambda c: rolled.append(1))
    return mod, calls, rolled


def test_midnight_calls_service_cleanup_and_privacy_purge(monkeypatch):
    mod, calls, _ = _midnight(monkeypatch)
    seen = {}

    def purge(conn, warn=None):
        seen["warn"] = warn
        return {"ok": True, "ai_raw_cleared": 3, "inactive_deleted": 0}
    monkeypatch.setattr(mod.privacy, "purge_expired", purge)
    out = mod.run_midnight_reset()
    assert out["service_cleanup"] == {"processed_updates": 4}
    assert out["privacy_purge"]["ai_raw_cleared"] == 3
    assert out["summaries_premarked"] == 2
    assert out["errors"] == []
    assert seen["warn"] is mod._privacy_warn
    assert calls[:2] == ["premark", "photos"] and "service" in calls


def test_midnight_step_failure_rolls_back_and_continues(monkeypatch):
    mod, calls, rolled = _midnight(monkeypatch)
    import psycopg

    def boom(conn):
        raise psycopg.errors.UniqueViolation("Key (user_id)=(42) already exists")
    monkeypatch.setattr(mod, "_delete_stale_pending_photos", boom)
    monkeypatch.setattr(mod.privacy, "purge_expired", lambda c, warn=None: {"ok": True})
    out = mod.run_midnight_reset()
    assert rolled == [1]
    assert out["errors"] == [{"step": "pending_photos", "error": "UniqueViolation"}]
    assert "service" in calls and out["privacy_purge"] == {"ok": True}
    # Only the exception type is stored: no user ids in result_json.
    assert "42" not in str(out["errors"])


def test_privacy_purge_is_noop_without_flag(monkeypatch):
    from lib import privacy
    monkeypatch.delenv("FEATURES", raising=False)
    assert privacy.purge_expired(_Conn()) == {"ok": True, "skipped": "flag_off"}


def test_privacy_warn_uses_cron_send_helper(monkeypatch):
    mod = importlib.import_module("api.cron_midnight_reset")
    monkeypatch.setattr(mod, "get_profile", lambda c, uid: {"lang": "en"})
    sent = []
    monkeypatch.setattr(mod, "send_with_autoblock",
                        lambda c, uid, text, markup=None: sent.append((uid, text)) or "blocked")
    assert mod._privacy_warn(None, 8) == "blocked"
    assert sent and sent[0][0] == 8


def test_scheduled_jobs_registered_for_delete_and_export():
    from lib import privacy
    assert dict(privacy.deletable_tables())["scheduled_jobs"] == "user_id"
