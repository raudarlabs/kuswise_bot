"""Stream F (wellbeing): marks, delayed question rules, tone, plants, safety.

DB access is faked two ways: rule tests monkeypatch the small helpers in
``lib/wellbeing.py`` (prefs, asks, scheduler); storage tests use a recording
fake connection that answers by matching on the SQL text.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from lib import hooks, i18n, plants, privacy, scheduler
from lib import tone as tone_mod
from lib import wellbeing as wb
from lib.handlers import wellbeing as wbh

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KYIV = ZoneInfo("Europe/Kyiv")
UID = 555


# ---------- fixtures / fakes ----------

class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        sql_n = " ".join(sql.split())
        self.conn.executed.append((sql_n, params))
        res = self.conn.responder(sql_n, params) or {}
        self._one = res.get("one")
        self._all = res.get("all", [])
        self.rowcount = res.get("rowcount", 1)

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Conn:
    def __init__(self, responder=None):
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.responder = responder or (lambda sql, params: {})

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def sqls(self):
        return [s for s, _ in self.executed]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("FEATURES", "wellbeing=on,privacy_cmds=on")
    # Other test files may reset the shared registries; put ours back.
    hooks.register("meal_card.footer", wb.card_footer)
    hooks.register("meal_card.extra_rows", wb.card_rows)
    hooks.register("summary.sections", wb.summary_section)
    if scheduler._handlers.get(wb.JOB_KIND) is not wb.run_ask:
        scheduler._handlers.pop(wb.JOB_KIND, None)
        scheduler.register(wb.JOB_KIND, wb.run_ask)
    wb._card_memo_clear()
    tone_mod._reset_cache_for_tests()
    yield
    wb._card_memo_clear()
    tone_mod._reset_cache_for_tests()


def _profile(**kw):
    p = {"user_id": UID, "lang": "uk", "tz": "Europe/Kyiv", "age": 30,
         "weight_kg": 70, "height_cm": 175, "goal": "maintain", "tone": None}
    p.update(kw)
    return p


def _kyiv(h, m=0, day=16):
    return datetime(2026, 12, day, h, m, tzinfo=KYIV).astimezone(timezone.utc)


class _Rules:
    """Monkeypatched state for plan_question."""

    def __init__(self, monkeypatch, *, prefs=None, consent=None, asked=(),
                 pending=None, streak=False, asks_today=0):
        self.scheduled = []
        self.prefs = prefs or wb.Prefs()
        monkeypatch.setattr(wb, "get_prefs", lambda conn, uid: self.prefs)
        monkeypatch.setattr(privacy, "consent_status", lambda conn, uid, kind="health": consent)
        monkeypatch.setattr(wb, "asked_meal_ids", lambda conn, uid, ids: {i for i in ids if i in asked})
        monkeypatch.setattr(wb.scheduler, "pending", lambda conn, uid, kind=None: list(pending or []))
        monkeypatch.setattr(wb, "ignored_streak", lambda conn, uid: streak)
        monkeypatch.setattr(wb, "asks_on_day", lambda conn, uid, local: asks_today)

        def fake_schedule(conn, kind, user_id, due, payload=None, **kw):
            self.scheduled.append({"kind": kind, "user_id": user_id, "due": due,
                                   "payload": payload, **kw})
            return 1
        monkeypatch.setattr(wb.scheduler, "schedule", fake_schedule)


def _job(meal_ids, due, morning=False, eaten=None):
    return scheduler.Job(id=9, kind=wb.JOB_KIND, user_id=UID, due_at=due,
                         payload={"meal_ids": meal_ids, "morning": morning,
                                  "eaten_at": (eaten or due).isoformat()})


# ---------- schema, registry, wiring ----------

def test_migration_in_stream_f_range_and_idempotent():
    from lib.migrations import RANGES, discover
    lo, hi = RANGES["F"]
    ours = [(i, n) for i, n in discover() if "wellbeing" in n]
    assert ours and all(lo <= i <= hi for i, _ in ours)
    src = open(os.path.join(ROOT, "lib", "migrations", ours[0][1] + ".py")).read()
    assert "DROP" not in src.upper().replace("DROP-", "")
    for table in ("wellbeing_logs", "wellbeing_asks", "wellbeing_prefs"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in src


def test_privacy_registry_has_our_tables():
    assert privacy.HEALTH_TABLES["wellbeing_logs"] == "user_id"
    assert privacy.USER_TABLES["wellbeing_asks"] == "user_id"
    assert privacy.USER_TABLES["wellbeing_prefs"] == "user_id"
    assert "wellbeing_logs" not in privacy.USER_TABLES


def test_flag_is_known():
    from lib import flags
    assert "wellbeing" in flags.KNOWN_FLAGS


def test_webhook_wiring_is_three_marked_blocks():
    src = open(os.path.join(ROOT, "api", "webhook.py"), encoding="utf-8").read()
    assert "from lib.handlers import wellbeing as wellbeing_handlers" in src
    assert "wellbeing_handlers.PREFIXES" in src
    assert "wellbeing_handlers.on_text(" in src
    assert src.count("# stream F") >= 2
    # callbacks go before the "profile complete" gate (tone during onboarding)
    assert src.index("wellbeing_handlers.PREFIXES") < src.index("Everything below requires a completed profile")
    # free text goes before the command dispatcher and the meal fallback
    assert src.index("wellbeing_handlers.on_text(") < src.index("handle_text_entry(conn, message, text)\n    except")


def test_webhook_routes_wb_callback_before_profile_gate(monkeypatch):
    import api.webhook as webhook
    seen = []
    monkeypatch.setattr(webhook.wellbeing_handlers, "handle_callback", lambda conn, cb: seen.append(cb["data"]))
    monkeypatch.setattr(webhook, "get_profile", lambda conn, uid: None)  # incomplete profile
    for data in ("wb:m:1:k", "tone:s:s:o"):
        webhook._dispatch_callback(_Conn(), {"id": "1", "data": data, "from": {"id": UID}})
    assert seen == ["wb:m:1:k", "tone:s:s:o"]


def test_hooks_and_job_are_registered():
    assert wb.card_footer in hooks.providers("meal_card.footer")
    assert wb.summary_section in hooks.providers("summary.sections")
    assert scheduler.get_handler(wb.JOB_KIND) is wb.run_ask
    src = open(os.path.join(ROOT, "lib", "wellbeing.py"), encoding="utf-8").read()
    assert 'hooks.register("meal_card.footer", card_footer)' in src
    # 19.12.2026: the delay row left the meal card (settings only).
    assert 'hooks.register("meal_card.extra_rows", card_rows)' not in src
    assert "@scheduler.handler(JOB_KIND)" in src
    from lib.summary import SECTION_PROVIDER_MODULES
    assert ("lib.wellbeing", "wellbeing") in SECTION_PROVIDER_MODULES


def test_callback_data_fits_64_bytes():
    p = _profile()
    big = 9_999_999_999_999
    datas = [b["callback_data"] for b in wb.delay_row(big, p, 60)]
    datas += [b["callback_data"] for row in wb.question_keyboard(big, p) for b in row]
    datas += [b["callback_data"] for b in wb.severity_row(big, p)]
    datas += [b["callback_data"] for row in tone_mod.keyboard(p, "onb")["inline_keyboard"] for b in row]
    for d in datas:
        assert len(d.encode()) <= 64
        assert d.startswith(wbh.PREFIXES)


# ---------- strings, legal texts, §7 wording ----------

def _ns(lang):
    with open(os.path.join(ROOT, "lib", "i18n", lang, "wellbeing_f.json"), encoding="utf-8") as fh:
        return json.load(fh)


def test_strings_same_keys_both_languages_and_render():
    uk, en = _ns("uk"), _ns("en")
    assert set(uk) == set(en)
    for key in uk:
        assert i18n.t(key, locale="uk") != key
        assert i18n.t(key, locale="en") != key
    for key in ("wellbeing.card_footer", "wellbeing.toast_at", "plants.summary_line"):
        assert re.findall(r"{(\w+)}", uk[key]) == re.findall(r"{(\w+)}", en[key])


def _legal_block(path, key):
    text = open(os.path.join(ROOT, path), encoding="utf-8").read()
    part = text.split(f"(ключ `{key}`)", 1)[1]  # noqa: i18n
    return part.split("```text\n", 1)[1].split("\n```", 1)[0]


@pytest.mark.parametrize("key", ["wellbeing.red_flag", "wellbeing.pattern_footer", "wellbeing.disclaimer"])
def test_legal_texts_are_used_verbatim(key):
    assert _ns("uk")[key] == _legal_block("legal/uk/disclaimer_wellbeing.md", key)


def test_no_shaming_or_diagnosis_words_in_any_tone():
    banned = ["зрив", "не можна", "погана їжа", "шкідлив", "у вас непереносимість",  # noqa: i18n
              "relapse", "forbidden", "bad food", "you have an intolerance"]
    for lang in ("uk", "en"):
        for key, value in _ns(lang).items():
            low = value.lower()
            for word in banned:
                assert word not in low, (lang, key, word)


def test_footer_line_matches_owner_wording():
    assert i18n.t("wellbeing.card_footer", locale="uk", delay=wb.delay_label(60, _profile())) == \
        "⏰ Через 1 год спитаю, як ти"  # noqa: i18n


# ---------- text detection: red flags, wellbeing vs food ----------

@pytest.mark.parametrize("text", [
    "кров у калі",  # noqa: i18n
    "мене вирвало двічі",  # noqa: i18n
    "сильний біль у животі",  # noqa: i18n
    "важко дихати після горіхів",  # noqa: i18n
    "набряк губ",  # noqa: i18n
    "знепритомніла",  # noqa: i18n
    "blood in my stool",
    "I can't breathe",
    "severe pain since lunch",
    "болить уже три дні",  # noqa: i18n
])
def test_red_flags_detected(text):
    assert wb.is_red_flag(text)
    assert wb.looks_like_wellbeing(text)


@pytest.mark.parametrize("text", [
    "кров'янка з гречкою",  # noqa: i18n
    "blood orange salad",
    "трохи здуло живіт",  # noqa: i18n
    "печія після кави",  # noqa: i18n
])
def test_not_red_flags(text):
    assert not wb.is_red_flag(text)


@pytest.mark.parametrize("text,code", [
    ("болить живіт", "pain"),  # noqa: i18n
    ("після обіду здуття", "bloat"),  # noqa: i18n
    ("печія після кави", "heartburn"),  # noqa: i18n
    ("якась важкість у шлунку", "heavy"),  # noqa: i18n
    ("нудить трохи", "nausea"),  # noqa: i18n
    ("I feel bloated", "bloat"),
    ("so tired after lunch", "tired"),
    ("все добре", "ok"),  # noqa: i18n
])
def test_wellbeing_text_classified(text, code):
    assert wb.looks_like_wellbeing(text)
    assert wb.classify(text) == code


@pytest.mark.parametrize("text", [
    "гречка з куркою 200 г",  # noqa: i18n
    "суп з печінкою",  # noqa: i18n
    "більше овочів на вечерю",  # noqa: i18n
    "pain au chocolat",
    "pasta with heavy cream",
    "автомобільна заправка, хот-дог",  # noqa: i18n
    "/today",
])
def test_food_text_is_not_wellbeing(text):
    assert not wb.looks_like_wellbeing(text)


# ---------- plan_question: the rules ----------

def test_default_delay_one_hour_and_footer(monkeypatch):
    r = _Rules(monkeypatch)
    now = _kyiv(13, 0)
    plan = wb.plan_question(_Conn(), UID, 11, now, _profile(), now=now)
    assert plan.state == "scheduled" and plan.delay_min == 60
    job = r.scheduled[0]
    assert job["kind"] == "wellbeing.ask" and job["due"] == now + timedelta(hours=1)
    assert job["dedupe_key"] == f"wb:{UID}" and job["payload"]["meal_ids"] == [11]
    assert job["expires_at"] == job["due"] + wb.ASK_EXPIRES_AFTER
    assert wb.footer_text(plan, _profile(), now=now) == "⏰ Через 1 год спитаю, як ти"  # noqa: i18n


def test_remembered_delay_is_used(monkeypatch):
    r = _Rules(monkeypatch, prefs=wb.Prefs(delay_min=15))
    now = _kyiv(13, 0)
    plan = wb.plan_question(_Conn(), UID, 11, now, _profile(), now=now)
    assert plan.delay_min == 15 and r.scheduled[0]["due"] == now + timedelta(minutes=15)


def test_dont_ask_is_remembered(monkeypatch):
    r = _Rules(monkeypatch, prefs=wb.Prefs(ask_off=True))
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(13), _profile(), now=_kyiv(13))
    assert plan.state == "off" and not r.scheduled
    assert wb.footer_text(plan, _profile()) is None


def test_at_most_three_questions_a_day(monkeypatch):
    r = _Rules(monkeypatch, asks_today=3)
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(13), _profile(), now=_kyiv(13))
    assert (plan.state, plan.reason) == ("none", "limit") and not r.scheduled


def test_night_moves_to_morning(monkeypatch):
    r = _Rules(monkeypatch)
    eaten = _kyiv(21, 30)
    plan = wb.plan_question(_Conn(), UID, 11, eaten, _profile(), now=eaten)
    assert plan.state == "morning"
    assert r.scheduled[0]["due"] == datetime(2026, 12, 17, 9, 0, tzinfo=KYIV).astimezone(timezone.utc)
    assert r.scheduled[0]["payload"]["morning"] is True
    assert wb.footer_text(plan, _profile()) == "⏰ Спитаю, як ти, вранці"  # noqa: i18n


def test_night_too_far_from_meal_is_skipped(monkeypatch):
    r = _Rules(monkeypatch, prefs=wb.Prefs(delay_min=120))
    eaten = _kyiv(20, 30)   # due 22:30 -> morning 09:00 is 12.5 h after the meal
    plan = wb.plan_question(_Conn(), UID, 11, eaten, _profile(), now=eaten)
    assert (plan.state, plan.reason) == ("none", "night") and not r.scheduled


def test_night_uses_user_timezone(monkeypatch):
    _Rules(monkeypatch)
    eaten = datetime(2026, 12, 16, 21, 30, tzinfo=ZoneInfo("America/New_York"))
    plan = wb.plan_question(_Conn(), UID, 11, eaten.astimezone(timezone.utc),
                            _profile(tz="America/New_York"), now=eaten)
    assert plan.state == "morning"
    assert plan.due_at.astimezone(ZoneInfo("America/New_York")).hour == 9


def test_meals_in_a_row_get_one_question(monkeypatch):
    first_due = _kyiv(13, 0)
    r = _Rules(monkeypatch, pending=[_job([11], first_due, eaten=_kyiv(12, 0))])
    eaten2 = _kyiv(12, 40)
    plan = wb.plan_question(_Conn(), UID, 12, eaten2, _profile(), now=eaten2)
    assert plan.state == "merged" and plan.meal_ids == [11, 12]
    job = r.scheduled[0]
    assert job["payload"]["meal_ids"] == [11, 12]
    assert job["due"] == eaten2 + timedelta(hours=1)      # after the latest meal
    assert job["dedupe_key"] == f"wb:{UID}"               # moves the same job
    assert "13:40" in wb.footer_text(plan, _profile())


def test_card_shown_again_does_not_move_the_job(monkeypatch):
    due = _kyiv(14, 0)
    r = _Rules(monkeypatch, pending=[_job([11], due)])
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(13), _profile(), now=_kyiv(13, 5))
    assert plan.state == "scheduled" and plan.due_at == due and not r.scheduled


def test_meal_already_asked_is_not_asked_again(monkeypatch):
    r = _Rules(monkeypatch, asked={11})
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(13), _profile(), now=_kyiv(13))
    assert (plan.state, plan.reason) == ("none", "asked") and not r.scheduled


def test_ignored_questions_pause_until_explicit_choice(monkeypatch):
    r = _Rules(monkeypatch, streak=True)
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(13), _profile(), now=_kyiv(13))
    assert (plan.state, plan.reason) == ("none", "paused") and not r.scheduled
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(13), _profile(), now=_kyiv(13),
                            delay_min=15, explicit=True)
    assert plan.state == "scheduled" and r.scheduled


def test_late_logged_meal_and_declined_consent_get_no_question(monkeypatch):
    r = _Rules(monkeypatch)
    now = _kyiv(15)
    assert wb.plan_question(_Conn(), UID, 11, now - timedelta(hours=4), _profile(), now=now).reason == "late"
    r2 = _Rules(monkeypatch, consent="declined")
    assert wb.plan_question(_Conn(), UID, 11, now, _profile(), now=now).reason == "consent"
    assert not r.scheduled and not r2.scheduled


def test_explicit_delay_counts_from_the_meal(monkeypatch):
    r = _Rules(monkeypatch)
    eaten = _kyiv(13, 0)
    now = _kyiv(13, 50)
    plan = wb.plan_question(_Conn(), UID, 11, eaten, _profile(), now=now, delay_min=15, explicit=True)
    assert plan.planned and r.scheduled[0]["due"] == now + wb.MIN_LEAD   # 13:15 already passed


# ---------- meal-card hooks ----------

def test_card_hooks_plan_once_and_render(monkeypatch):
    calls = []

    def fake_plan(conn, uid, mid, eaten, profile, **kw):
        calls.append((uid, mid))
        return wb.Plan("scheduled", due_at=wb._now() + timedelta(hours=1), delay_min=60, meal_ids=[mid])
    monkeypatch.setattr(wb, "plan_question", fake_plan)
    conn = _Conn()
    monkeypatch.setattr(wb, "_open_conn", lambda: conn)
    meal = {"id": 77, "created_at": wb._now().isoformat()}
    footers = hooks.collect("meal_card.footer", meal, _profile())
    rows = hooks.collect("meal_card.extra_rows", meal, _profile())
    assert calls == [(UID, 77)] and conn.closed
    assert "⏰ Через 1 год" in footers[-1]  # noqa: i18n
    row = rows[-1][0]
    assert [b["callback_data"] for b in row] == ["wb:d:77:15", "wb:d:77:60", "wb:d:77:120", "wb:d:77:0"]
    assert row[1]["text"].startswith("✓")


def test_card_hooks_silent_without_meal_id_or_flag(monkeypatch):
    monkeypatch.setattr(wb, "_open_conn", lambda: pytest.fail("no DB for a preview"))
    assert wb.card_footer({"description": "soup"}, _profile()) is None
    assert wb.card_rows({}, _profile()) is None
    monkeypatch.setenv("FEATURES", "")
    assert wb.card_footer({"id": 1}, _profile()) is None


def test_card_hook_failure_is_isolated(monkeypatch):
    monkeypatch.setattr(wb, "_open_conn", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    assert wb.card_footer({"id": 5}, _profile()) is None


# ---------- storage: consent gate ----------

def _consent_responder(granted: bool, extra=None):
    def responder(sql, params):
        if "FROM user_consents" in sql:
            return {"one": ("granted",) if granted else None}
        if sql.startswith("INSERT INTO wellbeing_logs"):
            return {"one": (101,)}
        if extra:
            return extra(sql, params)
        return {}
    return responder


def test_save_mark_writes_nothing_without_consent():
    conn = _Conn(_consent_responder(False))
    assert wb.save_mark(conn, UID, "bloat", meal_ids=[1]) is None
    assert not any("wellbeing_logs" in s for s in conn.sqls())


def test_save_mark_with_consent_links_meals_and_answers_question():
    conn = _Conn(_consent_responder(True))
    assert wb.save_mark(conn, UID, "bloat", meal_ids=[1, 2], ask_id=7, source="question") == 101
    ins = next(p for s, p in conn.executed if s.startswith("INSERT INTO wellbeing_logs"))
    assert ins[0] == UID and ins[1] == "bloat" and ins[4] == [1, 2] and ins[5] == 7
    assert any(s.startswith("UPDATE wellbeing_asks SET answered_at") for s in conn.sqls())


def test_set_severity_needs_consent():
    assert not wb.set_severity(_Conn(_consent_responder(False)), UID, 1, 2)
    assert wb.set_severity(_Conn(_consent_responder(True)), UID, 1, 2)


# ---------- the scheduled question ----------

class _Sent:
    def __init__(self, monkeypatch, resp=None):
        self.messages = []
        self.resp = resp or {"ok": True, "result": {"message_id": 4242}}
        monkeypatch.setattr(wb, "_send", self._send)

    def _send(self, uid, text, reply_markup=None):
        self.messages.append((uid, text, reply_markup))
        return self.resp


def _job_env(monkeypatch, *, now, asked=(), asks_today=0, profile=None):
    import lib.database as db
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: profile or _profile())
    monkeypatch.setattr(wb, "get_prefs", lambda conn, uid: wb.Prefs())
    monkeypatch.setattr(privacy, "consent_status", lambda conn, uid, kind="health": None)
    monkeypatch.setattr(wb, "asked_meal_ids", lambda conn, uid, ids: {i for i in ids if i in asked})
    monkeypatch.setattr(wb, "asks_on_day", lambda conn, uid, local: asks_today)
    monkeypatch.setattr(wb, "_now", lambda: now)
    created = []

    def fake_create(conn, uid, ids):
        created.append(ids)
        return 31
    monkeypatch.setattr(wb, "create_ask", fake_create)

    def responder(sql, params):
        if sql.startswith("SELECT id, description, meal_type FROM meals"):
            return {"all": [(i, f"dish{i}", "lunch") for i in params[1]]}
        return {}
    return _Conn(responder), created


def test_job_sends_question_after_storing_the_ask(monkeypatch):
    conn, created = _job_env(monkeypatch, now=_kyiv(14))
    sent = _Sent(monkeypatch)
    wb.run_ask(conn, _job([11, 12], _kyiv(14)))
    assert created == [[11, 12]]
    uid, text, markup = sent.messages[0]
    assert uid == UID and "dish11, dish12" in text
    datas = [b["callback_data"] for row in markup["inline_keyboard"] for b in row]
    assert datas == ["wb:m:31:k", "wb:m:31:h", "wb:m:31:b", "wb:m:31:r", "wb:m:31:t", "wb:m:31:o"]
    assert any(s.startswith("UPDATE wellbeing_asks SET message_id") for s in conn.sqls())


def test_job_skips_meals_already_asked_and_daily_cap(monkeypatch):
    conn, created = _job_env(monkeypatch, now=_kyiv(14), asked={11, 12})
    sent = _Sent(monkeypatch)
    wb.run_ask(conn, _job([11, 12], _kyiv(14)))
    conn2, created2 = _job_env(monkeypatch, now=_kyiv(14), asks_today=3)
    wb.run_ask(conn2, _job([11], _kyiv(14)))
    assert not sent.messages and not created and not created2


def test_job_arriving_at_night_moves_to_morning(monkeypatch):
    conn, created = _job_env(monkeypatch, now=_kyiv(23, 10))
    sent = _Sent(monkeypatch)
    moved = []
    monkeypatch.setattr(wb.scheduler, "schedule", lambda conn, kind, uid, due, payload=None, **kw: moved.append((due, payload)))
    wb.run_ask(conn, _job([11], _kyiv(21), eaten=_kyiv(21)))
    assert not sent.messages and not created
    assert moved[0][0] == datetime(2026, 12, 17, 9, 0, tzinfo=KYIV).astimezone(timezone.utc)
    assert moved[0][1]["morning"] is True


def test_job_marks_blocked_user(monkeypatch):
    import lib.database as db
    conn, _ = _job_env(monkeypatch, now=_kyiv(14))
    _Sent(monkeypatch, resp={"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"})
    blocked = []
    monkeypatch.setattr(db, "set_blocked", lambda conn, uid, b: blocked.append((uid, b)))
    wb.run_ask(conn, _job([11], _kyiv(14)))
    assert blocked == [(UID, True)]


def test_job_does_nothing_when_flag_off(monkeypatch):
    monkeypatch.setenv("FEATURES", "")
    conn = _Conn(lambda s, p: pytest.fail("no DB when the flag is off"))
    wb.run_ask(conn, _job([11], _kyiv(14)))


# ---------- handlers: buttons ----------

class _TG:
    def __init__(self, monkeypatch):
        self.toasts, self.sent, self.edits, self.prompts = [], [], [], []
        monkeypatch.setattr(wbh, "answer_callback_query", lambda cid, text=None: self.toasts.append(text))
        monkeypatch.setattr(wbh, "send_message", lambda chat, text, reply_markup=None: self.sent.append((text, reply_markup)))
        monkeypatch.setattr(wbh, "edit_message_reply_markup", lambda chat, mid, markup: self.edits.append(markup))
        monkeypatch.setattr(wbh, "_consent_prompt", lambda chat, profile: self.prompts.append(chat))
        monkeypatch.setattr(wbh, "get_profile", lambda conn, uid: _profile())
        monkeypatch.setattr(tone_mod, "attach", lambda conn, p: p)


def _cb(data, markup=None):
    return {"id": "cb1", "data": data, "from": {"id": UID},
            "message": {"message_id": 9, "chat": {"id": UID}, "reply_markup": markup or {}}}


def test_mark_without_consent_prompts_and_keeps_buttons(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wb, "get_ask", lambda conn, uid, aid: {"id": aid, "meal_ids": [11]})
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: False)
    monkeypatch.setattr(wb, "save_mark", lambda *a, **k: pytest.fail("must not store"))
    wbh.handle_callback(_Conn(), _cb("wb:m:31:b"))
    assert tg.prompts == [UID] and not tg.edits


def test_mark_with_consent_stores_and_offers_severity(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wb, "get_ask", lambda conn, uid, aid: {"id": aid, "meal_ids": [11, 12]})
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: True)
    saved = []
    monkeypatch.setattr(wb, "save_mark", lambda conn, uid, sym, **kw: saved.append((sym, kw)) or 501)
    monkeypatch.setattr(wb, "symptoms_for_ask", lambda conn, uid, aid: set())
    wbh.handle_callback(_Conn(), _cb("wb:m:31:b"))
    assert saved == [("bloat", {"meal_ids": [11, 12], "ask_id": 31, "source": "question"})]
    rows = tg.edits[-1]["inline_keyboard"]
    assert any(b["text"].startswith("✓") and b["callback_data"] == "wb:m:31:b" for r in rows for b in r)
    assert [b["callback_data"] for b in rows[-1]] == ["wb:v:501:1", "wb:v:501:2", "wb:v:501:3"]


def test_other_asks_for_text(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wb, "get_ask", lambda conn, uid, aid: {"id": aid, "meal_ids": [11]})
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: True)
    states, notes = [], []
    monkeypatch.setattr(wbh, "set_awaiting_input", lambda conn, uid, st: states.append(st))
    monkeypatch.setattr(wb, "set_note_ask", lambda conn, uid, aid: notes.append(aid))
    wbh.handle_callback(_Conn(), _cb("wb:m:31:o"))
    assert states == [wb.NOTE_STATE] and notes == [31] and tg.sent


def test_dont_ask_button_remembers_and_cancels(monkeypatch):
    tg = _TG(monkeypatch)
    delays, cancelled = [], []
    monkeypatch.setattr(wb, "set_delay", lambda conn, uid, m: delays.append(m))
    monkeypatch.setattr(wbh.scheduler, "cancel", lambda conn, kind, user_id=None, dedupe_key=None: cancelled.append(kind))
    markup = {"inline_keyboard": [[{"text": "E", "callback_data": "meal_del:77"}],
                                  wb.delay_row(77, _profile(), 60)]}
    wbh.handle_callback(_Conn(), _cb("wb:d:77:0", markup))
    assert delays == [0] and cancelled == ["wellbeing.ask"]
    rows = tg.edits[-1]["inline_keyboard"]
    assert rows[0] == [{"text": "E", "callback_data": "meal_del:77"}]   # E's row kept
    assert rows[1][-1]["text"].startswith("✓")


def test_delay_button_reschedules_explicitly(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wb, "set_delay", lambda conn, uid, m: None)
    monkeypatch.setattr(wb, "meal_time", lambda conn, uid, mid: _kyiv(13))
    got = {}

    def fake_plan(conn, uid, mid, eaten, profile, **kw):
        got.update(kw, mid=mid)
        return wb.Plan("scheduled", due_at=_kyiv(13, 15), delay_min=15, meal_ids=[mid])
    monkeypatch.setattr(wb, "plan_question", fake_plan)
    wbh.handle_callback(_Conn(), _cb("wb:d:77:15"))
    assert got == {"delay_min": 15, "explicit": True, "mid": 77}
    assert "13:15" in tg.toasts[-1]


@pytest.mark.parametrize("data", ["wb:d:77:45", "wb:m:31:z", "wb:v:1:9", "wb:q", "tone:s:q:p", "wb:d:abc:15"])
def test_bad_callback_raises_value_error_for_router(monkeypatch, data):
    _TG(monkeypatch)
    monkeypatch.setattr(wb, "get_ask", lambda conn, uid, aid: {"id": aid, "meal_ids": [1]})
    with pytest.raises(ValueError):
        wbh.handle_callback(_Conn(), _cb(data))


# ---------- handlers: free text ----------

def test_on_text_ignores_food_commands_and_flag_off(monkeypatch):
    _TG(monkeypatch)
    assert not wbh.on_text(_Conn(), UID, UID, "гречка з куркою", _profile())  # noqa: i18n
    assert not wbh.on_text(_Conn(), UID, UID, "/today", _profile())
    monkeypatch.setenv("FEATURES", "wellbeing=on")   # no consent mechanism -> off
    assert not wbh.on_text(_Conn(), UID, UID, "болить живіт", _profile())  # noqa: i18n


def test_note_without_consent_prompts_and_stores_nothing(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: False)
    monkeypatch.setattr(wb, "save_mark", lambda *a, **k: pytest.fail("must not store"))
    assert wbh.on_text(_Conn(), UID, UID, "болить живіт", _profile())  # noqa: i18n
    assert tg.prompts == [UID]


def test_note_with_consent_is_classified_and_linked(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: True)
    monkeypatch.setattr(wb, "recent_meal_ids", lambda conn, uid: [11])
    saved = []
    monkeypatch.setattr(wb, "save_mark", lambda conn, uid, sym, **kw: saved.append((sym, kw)) or 600)
    assert wbh.on_text(_Conn(), UID, UID, "після обіду здуття", _profile())  # noqa: i18n
    sym, kw = saved[0]
    assert sym == "bloat" and kw["meal_ids"] == [11] and kw["source"] == "text"
    text, markup = tg.sent[-1]
    assert "здуття" in text and markup["inline_keyboard"][0][0]["callback_data"] == "wb:v:600:1"  # noqa: i18n


def test_note_state_answers_the_question(monkeypatch):
    _TG(monkeypatch)
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: True)
    monkeypatch.setattr(wbh, "set_awaiting_input", lambda conn, uid, st: None)
    monkeypatch.setattr(wb, "get_prefs", lambda conn, uid: wb.Prefs(note_ask_id=31))
    monkeypatch.setattr(wb, "set_note_ask", lambda conn, uid, aid: None)
    monkeypatch.setattr(wb, "get_ask", lambda conn, uid, aid: {"id": aid, "meal_ids": [11, 12]})
    saved = []
    monkeypatch.setattr(wb, "save_mark", lambda conn, uid, sym, **kw: saved.append((sym, kw)) or 1)
    profile = _profile(awaiting_input_type=wb.NOTE_STATE)
    assert wbh.on_text(_Conn(), UID, UID, "щось дивне відчуття", profile)  # noqa: i18n
    assert saved[0][0] == "other" and saved[0][1]["ask_id"] == 31 and saved[0][1]["meal_ids"] == [11, 12]


@pytest.mark.parametrize("consent", [True, False])
def test_red_flag_answers_with_doctor_text_and_no_food_advice(monkeypatch, consent):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: consent)
    monkeypatch.setattr(wb, "recent_meal_ids", lambda conn, uid: [11])
    saved = []
    monkeypatch.setattr(wb, "save_mark", lambda conn, uid, sym, **kw: saved.append(kw) or 1)
    assert wbh.on_text(_Conn(), UID, UID, "кров у калі і сильний біль", _profile())  # noqa: i18n
    assert len(tg.sent) == 1 and not tg.prompts          # no consent paperwork now
    text = tg.sent[0][0]
    assert "103" in text and tg.sent[0][1] is None
    if consent:
        assert saved[0]["red_flag"] is True and text == i18n.t("wellbeing.red_flag", locale="uk")
    else:
        assert not saved and text == i18n.t("wellbeing.red_flag_unsaved", locale="uk")


def test_guilt_words_offer_no_numbers(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wbh, "_has_consent", lambda conn, uid: True)
    monkeypatch.setattr(wb, "recent_meal_ids", lambda conn, uid: [])
    monkeypatch.setattr(wb, "save_mark", lambda conn, uid, sym, **kw: 2)
    assert wbh.on_text(_Conn(), UID, UID, "переїла, тепер важкість і соромно", _profile())  # noqa: i18n
    datas = [b["callback_data"] for r in tg.sent[-1][1]["inline_keyboard"] for b in r]
    assert "tone:s:x:w" in datas


# ---------- tone ----------

def test_tone_default_soft_and_direct_safety():
    assert tone_mod.get_tone(_profile()) == "soft"
    assert tone_mod.direct_allowed(_profile(age=30))
    assert not tone_mod.direct_allowed(_profile(age=17))
    assert not tone_mod.direct_allowed(_profile(age=None))
    assert not tone_mod.direct_allowed(_profile(weight_kg=50, height_cm=175))   # BMI 16.3
    assert tone_mod.get_tone(_profile(tone="direct", age=16)) == "soft"
    assert tone_mod.get_tone(_profile(tone="direct")) == "direct"
    assert "direct" not in tone_mod.allowed_tones(_profile(age=16))
    datas = [r[0]["callback_data"] for r in tone_mod.keyboard(_profile(age=16), "onb")["inline_keyboard"]]
    assert datas == ["tone:s:s:o", "tone:s:n:o", "tone:s:x:o"]


def test_hide_numbers():
    assert tone_mod.hide_numbers(_profile(tone="no_numbers"))
    assert not tone_mod.hide_numbers(_profile(tone="soft"))
    assert tone_mod.voice(_profile(tone="no_numbers")) == "soft"


def test_hide_numbers_looks_up_stored_tone_once(monkeypatch):
    opened = []

    def responder(sql, params):
        return {"one": ("no_numbers",)} if "FROM wellbeing_prefs" in sql else {}
    monkeypatch.setattr(tone_mod, "_open_conn", lambda: opened.append(1) or _Conn(responder))
    profile = {"user_id": UID, "lang": "uk"}          # owner's profile: no "tone" key
    assert tone_mod.hide_numbers(profile) and tone_mod.hide_numbers(profile)
    assert opened == [1]                               # cached
    monkeypatch.setattr(tone_mod, "_open_conn", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    tone_mod._reset_cache_for_tests()
    assert not tone_mod.hide_numbers(profile)          # failure -> show numbers, never crash


def test_treat_question_only_direct_tone_with_own_weight_goal():
    cake = "торт наполеон"  # noqa: i18n
    assert tone_mod.treat_question(_profile(tone="direct", goal="lose"), cake)
    assert tone_mod.treat_question(_profile(tone="direct", goal="maintain", target_weight_kg=65), cake)
    assert tone_mod.treat_question(_profile(tone="soft", goal="lose"), cake) is None
    assert tone_mod.treat_question(_profile(tone="direct", goal="gain"), cake) is None
    assert tone_mod.treat_question(_profile(tone="direct", goal="lose", age=16), cake) is None
    assert tone_mod.treat_question(_profile(tone="direct", goal="lose"), "гречка") is None  # noqa: i18n


def test_tone_phrases_exist_for_every_voice():
    for voice in ("soft", "neutral", "direct"):
        for key in ("wellbeing.thanks", "wellbeing.note_saved"):
            assert i18n.t(f"{key}.{voice}", locale="uk") != f"{key}.{voice}"
    for t in tone_mod.TONES:
        assert i18n.t(f"tone.name.{t}", locale="en") != f"tone.name.{t}"


def test_tone_callback_refuses_direct_when_unsafe(monkeypatch):
    tg = _TG(monkeypatch)
    monkeypatch.setattr(wbh, "get_profile", lambda conn, uid: _profile(age=16))
    monkeypatch.setattr(tone_mod, "set_tone", lambda *a: pytest.fail("must not save"))
    wbh.handle_callback(_Conn(), _cb("tone:s:d:p"))
    assert tg.toasts[-1] == i18n.t("tone.direct_unavailable", locale="uk")


def test_tone_callback_saves_and_continues_onboarding(monkeypatch):
    _TG(monkeypatch)
    saved, continued = [], []
    monkeypatch.setattr(tone_mod, "set_tone", lambda conn, uid, t: saved.append(t))
    from lib.handlers import onboarding
    monkeypatch.setattr(onboarding, "after_tone_chosen",
                        lambda conn, chat, uid, profile: continued.append(profile["tone"]), raising=False)
    wbh.handle_callback(_Conn(), _cb("tone:s:x:o"))
    assert saved == ["no_numbers"] and continued == ["no_numbers"]


def test_set_tone_validates_and_upserts():
    with pytest.raises(ValueError):
        tone_mod.set_tone(_Conn(), UID, "harsh")
    conn = _Conn()
    tone_mod.set_tone(conn, UID, "neutral")
    assert conn.sqls()[0].startswith("INSERT INTO wellbeing_prefs") and conn.commits == 1


# ---------- plants ----------

@pytest.mark.parametrize("name,expected", [
    ("помідори черрі", {"tomato"}),  # noqa: i18n
    ("гречка", {"buckwheat"}),  # noqa: i18n
    ("салат з огірків і помідорів", {"cucumber", "tomato"}),  # noqa: i18n
    ("оливкова олія", set()),  # noqa: i18n
    ("апельсиновий сік", set()),  # noqa: i18n
    ("куряче філе", set()),  # noqa: i18n
    ("sweet potato", {"sweet_potato"}),
    ("cherry tomatoes", {"tomato"}),
    ("pineapple", {"pineapple"}),
    ("гарбузове насіння", {"pumpkin_seed"}),  # noqa: i18n
    ("печінка", set()),  # noqa: i18n
])
def test_plants_in(name, expected):
    assert plants.plants_in(name) == expected


def test_plants_counted_once_per_plant_across_meals():
    rows = [
        (json.dumps([{"name": "помідор"}, {"name": "огірок"}]), "salad"),  # noqa: i18n
        (json.dumps([{"name": "томати"}, {"name": "гречка"}]), "x"),  # noqa: i18n
        ("[]", "oatmeal with banana and walnuts"),
    ]
    assert plants.plants_from_meals(rows) == {"tomato", "cucumber", "buckwheat", "oat", "banana", "walnut"}


def test_week_plants_queries_seven_local_days():
    conn = _Conn(lambda sql, p: {"all": [(json.dumps([{"name": "apple"}]), "")]})
    assert plants.week_plants(conn, UID, "2026-12-16") == {"apple"}
    assert conn.executed[0][1] == (UID, "2026-12-10", "2026-12-16")


def test_plants_summary_line():
    conn = _Conn(lambda sql, p: {"all": [(json.dumps([{"name": "apple"}, {"name": "kiwi"}]), "")]})
    assert plants.summary_line(conn, UID, "2026-12-16", _profile()) == "🌱 Рослин за тиждень: 2/30"  # noqa: i18n
    assert plants.summary_line(_Conn(lambda s, p: {"all": []}), UID, "2026-12-16", _profile()) is None


def test_summary_section_plants_and_wellbeing(monkeypatch):
    def responder(sql, params):
        if "FROM meals" in sql:
            return {"all": [(json.dumps([{"name": "apple"}]), "")]}
        if "FROM user_consents" in sql:
            return {"one": ("granted",)}
        if "FROM wellbeing_logs" in sql:
            return {"all": [("bloat", 2), ("ok", 1)]}
        return {}
    conn = _Conn(responder)
    monkeypatch.setattr(wb, "_open_conn", lambda: conn)
    block = wb.summary_section(UID, "2026-12-16", _profile())
    assert "1/30" in block and "здуття, добре" in block and conn.closed  # noqa: i18n
    monkeypatch.setenv("FEATURES", "")
    assert wb.summary_section(UID, "2026-12-16", _profile()) is None


def test_summary_section_hides_wellbeing_without_consent(monkeypatch):
    def responder(sql, params):
        if "FROM meals" in sql:
            return {"all": []}
        if "FROM wellbeing_logs" in sql:
            pytest.fail("health data read without consent")
        return {}
    monkeypatch.setattr(wb, "_open_conn", lambda: _Conn(responder))
    assert wb.summary_section(UID, "2026-12-16", _profile()) is None


# ---------- texts for other streams ----------

def test_pattern_footer_and_disclaimer_helpers():
    assert wb.pattern_footer(_profile()) == _ns("uk")["wellbeing.pattern_footer"]
    assert "103" in wb.disclaimer(_profile(lang="en"))
    assert wbh.profile_button(_profile())["callback_data"] == "wb:cfg"


def test_meal_joining_a_morning_question_keeps_it_in_the_morning(monkeypatch):
    morning = datetime(2026, 12, 17, 9, 0, tzinfo=KYIV).astimezone(timezone.utc)
    r = _Rules(monkeypatch, pending=[_job([11], morning, morning=True, eaten=_kyiv(21, 30))])
    eaten = _kyiv(23, 0)
    plan = wb.plan_question(_Conn(), UID, 12, eaten, _profile(), now=eaten)
    assert plan.state == "morning" and r.scheduled[0]["due"] == morning
    payload = r.scheduled[0]["payload"]
    assert payload["meal_ids"] == [11, 12] and payload["morning"] is True
    assert payload["eaten"] == {"12": eaten.isoformat()}


# ---------- merge with E / H (wave 2) ----------

def _job_eaten(meal_eaten: dict, due):
    return scheduler.Job(id=9, kind=wb.JOB_KIND, user_id=UID, due_at=due,
                         expires_at=due + wb.ASK_EXPIRES_AFTER,
                         payload={"meal_ids": sorted(meal_eaten), "morning": False,
                                  "eaten": {str(k): v.isoformat() for k, v in meal_eaten.items()},
                                  "eaten_at": max(meal_eaten.values()).isoformat()})


def test_when_did_you_eat_retimes_the_question(monkeypatch):
    # Card first shown at 13:00 (created_at), then "30 min ago" -> eaten 12:30.
    r = _Rules(monkeypatch, pending=[_job_eaten({11: _kyiv(13)}, _kyiv(14))])
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(12, 30), _profile(), now=_kyiv(13, 1))
    assert plan.state == "scheduled" and r.scheduled[0]["due"] == _kyiv(13, 30)
    assert r.scheduled[0]["payload"]["eaten"] == {"11": _kyiv(12, 30).isoformat()}


def test_when_earlier_than_window_drops_the_meal(monkeypatch):
    r = _Rules(monkeypatch, pending=[_job_eaten({11: _kyiv(13)}, _kyiv(14))])
    cancelled = []
    monkeypatch.setattr(wb.scheduler, "cancel", lambda conn, kind, user_id=None, dedupe_key=None: cancelled.append(dedupe_key))
    plan = wb.plan_question(_Conn(), UID, 11, _kyiv(8), _profile(), now=_kyiv(13, 1))
    assert plan.reason == "late" and cancelled == [f"wb:{UID}"] and not r.scheduled
    # with another meal in the job, only this one leaves it
    r2 = _Rules(monkeypatch, pending=[_job_eaten({10: _kyiv(12, 50), 11: _kyiv(13)}, _kyiv(14))])
    wb.plan_question(_Conn(), UID, 11, _kyiv(8), _profile(), now=_kyiv(13, 1))
    assert r2.scheduled[0]["payload"]["meal_ids"] == [10] and r2.scheduled[0]["due"] == _kyiv(14)


def test_card_memo_follows_eaten_at(monkeypatch):
    calls = []
    monkeypatch.setattr(wb, "plan_question", lambda conn, uid, mid, eaten, profile, **kw: calls.append(eaten) or wb.Plan("none"))
    monkeypatch.setattr(wb, "_open_conn", lambda: _Conn())
    wb.card_footer({"id": 5, "created_at": _kyiv(13).isoformat()}, _profile())
    wb.card_footer({"id": 5, "created_at": _kyiv(13).isoformat()}, _profile())
    wb.card_footer({"id": 5, "created_at": _kyiv(13).isoformat(), "eaten_at": _kyiv(12, 30).isoformat()}, _profile())
    assert calls == [_kyiv(13), _kyiv(12, 30)]


def test_red_flags_use_the_shared_detector(monkeypatch):
    from lib import memory
    monkeypatch.setattr(memory, "alarm_symptoms", lambda text: text == "x-alarm")
    assert wb.is_red_flag("x-alarm") and not wb.is_red_flag("кров у калі")  # noqa: i18n
    lex = json.load(open(os.path.join(ROOT, "lib", "data", "wellbeing_lexicon_f.json"), encoding="utf-8"))
    assert "red_flags" not in lex


def test_notes_for_assistant(monkeypatch):
    import lib.database as db
    from datetime import date
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: _profile())
    felt = _kyiv(14, 5)

    def responder(sql, params):
        if "FROM user_consents" in sql:
            return {"one": ("granted",)}
        if "FROM wellbeing_logs" in sql:
            assert params[1] == _kyiv(0, 0, day=15) and params[2] == _kyiv(0, 0, day=17)
            return {"all": [(felt, "bloat", 2, None, [11], False),
                            (felt, "pain", None, "after soup", [], True)]}
        return {}
    notes = wb.notes_for_assistant(_Conn(responder), UID, date(2026, 12, 15), date(2026, 12, 16))
    assert notes[0] == {"date": "2026-12-16", "time": "14:05", "symptom": "bloat", "text": "здуття",  # noqa: i18n
                        "severity": 2, "meal_ids": [11], "red_flag": False}
    assert notes[1]["text"] == "біль: after soup" and notes[1]["red_flag"] is True  # noqa: i18n
    no = _Conn(lambda sql, p: pytest.fail("health data read without consent") if "wellbeing_logs" in sql else {})
    assert wb.notes_for_assistant(no, UID, date(2026, 12, 15), date(2026, 12, 16)) == []


def test_memory_tool_sees_the_reader():
    from lib import memory
    assert memory._wellbeing_reader() is wb.notes_for_assistant


def test_tone_prompt_block(monkeypatch):
    assert "gentle" in tone_mod.prompt_block(_Conn(), UID, _profile())
    assert "calories" in tone_mod.prompt_block(_Conn(), UID, _profile(tone="no_numbers"))
    assert "direct" in tone_mod.prompt_block(_Conn(), UID, _profile(tone="direct"))
    assert "gentle" in tone_mod.prompt_block(_Conn(), UID, _profile(tone="direct", age=15))
    for block in tone_mod._PROMPT_BLOCKS.values():
        assert block.isascii() and block.count(".") <= 3
    monkeypatch.setenv("FEATURES", "")
    assert tone_mod.prompt_block(_Conn(), UID, _profile()) is None


# ---------- small edits in stream E's files (marked "# stream F") ----------

_ANALYSIS = {"dish_name": "Borscht", "ingredients": [
    {"name": "beet", "estimated_grams": 120, "estimated_calories": 50}],
    "nutrition": {"calories": 420, "protein_g": 12, "carbs_g": 40, "fat_g": 18}}


def test_meal_card_hides_numbers():
    from lib.formatters import format_meal_card
    shown = format_meal_card("lunch", _ANALYSIS, locale="en", day_calories=1500, day_target=2000)
    hidden = format_meal_card("lunch", _ANALYSIS, locale="en", day_calories=1500, day_target=2000,
                              hide_numbers=True, extra_lines=["⏰ In 1 h I'll ask how you feel"])
    assert "420" in shown and "1500" in shown
    assert "420" not in hidden and "1500" not in hidden and "50" not in hidden and "120" not in hidden
    assert "beet" in hidden and "⏰ In 1 h" in hidden


def test_diary_card_text_asks_tone_for_numbers():
    src = open(os.path.join(ROOT, "lib", "handlers", "diary.py"), encoding="utf-8").read()
    body = src.split("def card_text(", 1)[1].split("\ndef ", 1)[0]
    assert "_hide_numbers(conn, profile)" in body and "hide_numbers=no_numbers" in body


def test_diary_hide_numbers_respects_flag(monkeypatch):
    from lib.handlers import diary as diary_h
    assert diary_h._hide_numbers(_Conn(), _profile(tone="no_numbers"))
    monkeypatch.setenv("FEATURES", "")
    assert not diary_h._hide_numbers(_Conn(), _profile(tone="no_numbers"))


def test_onboarding_ends_with_tone_question_once(monkeypatch):
    from lib.handlers import diary as diary_h
    sent = []
    monkeypatch.setattr(diary_h, "send_message", lambda chat, text, reply_markup=None: sent.append((text, reply_markup)))
    monkeypatch.setattr(diary_h, "get_profile", lambda conn, uid: _profile())
    monkeypatch.setattr(tone_mod, "stored_tone", lambda conn, uid: None)
    diary_h._offer_tone(_Conn(), UID, UID)
    assert sent[0][0].startswith(i18n.t("tone.prompt", locale="uk")[:20])
    assert sent[0][1]["inline_keyboard"][0][0]["callback_data"] == "tone:s:s:o"
    monkeypatch.setattr(tone_mod, "stored_tone", lambda conn, uid: "soft")
    diary_h._offer_tone(_Conn(), UID, UID)
    monkeypatch.setenv("FEATURES", "")
    monkeypatch.setattr(tone_mod, "stored_tone", lambda conn, uid: None)
    diary_h._offer_tone(_Conn(), UID, UID)
    assert len(sent) == 1
    src = open(os.path.join(ROOT, "lib", "handlers", "diary.py"), encoding="utf-8").read()
    assert src.count("_offer_tone(conn, chat_id, user_id)  # stream F") == 2


def test_e_card_renders_our_footer_and_rows_through_hooks(monkeypatch):
    from lib.handlers import diary as diary_h
    monkeypatch.setattr(wb, "plan_question", lambda conn, uid, mid, eaten, profile, **kw:
                        wb.Plan("scheduled", due_at=wb._now() + timedelta(hours=1), delay_min=60, meal_ids=[mid]))
    monkeypatch.setattr(wb, "_open_conn", lambda: _Conn())
    meal = {"id": 88, "created_at": wb._now().isoformat(), "meal_type": "lunch"}
    markup = diary_h.card_markup(meal, _profile(), set(), "uk")
    assert ["wb:d:88:15", "wb:d:88:60", "wb:d:88:120", "wb:d:88:0"] in \
        [[b["callback_data"] for b in row] for row in markup["inline_keyboard"]]
    assert ("lib.wellbeing" in dict((m, f) for f, m in diary_h.CARD_PROVIDERS))
