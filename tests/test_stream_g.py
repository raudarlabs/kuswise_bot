"""Stream G (privacy): registry, delete, export, consent, retention, wiring.

DB calls use a recording fake connection: each test scripts what
``fetchone`` / ``fetchall`` return by matching on the SQL text.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from lib import privacy
from lib import i18n

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------- fake DB ----------

class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self.description = None
        self._one = None
        self._all = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        sql_n = " ".join(sql.split())
        self.conn.executed.append((sql_n, params))
        if self.conn.fail_on and self.conn.fail_on in sql_n:
            raise RuntimeError("boom")
        res = self.conn.responder(sql_n, params) or {}
        self._one = res.get("one")
        self._all = res.get("all", [])
        self.rowcount = res.get("rowcount", 1)
        self.description = res.get("description")

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Conn:
    def __init__(self, responder=None, fail_on=None):
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.responder = responder or _default_responder
        self.fail_on = fail_on

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def sqls(self):
        return [s for s, _ in self.executed]


def _default_responder(sql, params):
    if sql.startswith("SELECT to_regclass"):
        return {"one": (params[0],)}
    return {}


@pytest.fixture(autouse=True)
def _no_cross_stream_presteps(monkeypatch):
    """delete_user_data first stops Stars auto-renewal (D) and clears the
    emoji status (J); those are tested in tests/test_integration.py. Here
    the fake connection should only see the deletes."""
    monkeypatch.setattr(privacy, "_stop_auto_renew", lambda conn, uid: None)
    monkeypatch.setattr(privacy, "_clear_emoji_status", lambda conn, uid: None)


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv("FEATURES", "privacy_cmds=on")


@pytest.fixture
def sent(monkeypatch):
    """Capture Telegram calls made by the privacy handlers."""
    from lib.handlers import privacy as h
    out = []
    monkeypatch.setattr(h, "send_message", lambda chat_id, text, reply_markup=None: out.append(
        ("msg", chat_id, text, reply_markup)) or {"ok": True})
    monkeypatch.setattr(h, "answer_callback_query", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(h, "edit_message_reply_markup", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(h, "send_chat_action", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(h, "send_document", lambda chat_id, name, content, caption="": out.append(
        ("doc", chat_id, name, content)) or {"ok": True})
    return out


# ---------- registry vs schema ----------

_CREATE_RE = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\)\s*(?:\"\"\"|''')", re.S)
_ALTER_RE = re.compile(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)")
_USER_COL_RE = re.compile(r"^\s*(\w*user_id|\w*owner_id|telegram_id|\w*_tg_id)\b", re.M)


def _schema_sources() -> list[str]:
    paths = [os.path.join(ROOT, "lib", "database.py")]
    mig = os.path.join(ROOT, "lib", "migrations")
    paths += [os.path.join(mig, n) for n in sorted(os.listdir(mig)) if re.match(r"m\d{3}_\w+\.py$", n)]
    return [open(p, encoding="utf-8").read() for p in paths]


def _schema_tables() -> dict[str, set[str]]:
    """table -> user-id-like columns, from every CREATE/ALTER in the code."""
    tables: dict[str, set[str]] = {}
    for src in _schema_sources():
        for name, body in _CREATE_RE.findall(src):
            tables.setdefault(name, set()).update(_USER_COL_RE.findall(body))
        for name, col in _ALTER_RE.findall(src):
            if _USER_COL_RE.match(col):
                tables.setdefault(name, set()).add(col)
    tables.setdefault("schema_meta", set())
    return tables


def test_schema_parser_sees_known_tables():
    tables = _schema_tables()
    assert {"meals", "saved_recipes", "user_health_profile", "cron_runs",
            "user_consents", "user_activity"} <= set(tables)
    assert tables["meals"] == {"user_id"}
    assert tables["cron_runs"] == set()


def test_every_table_with_a_user_column_is_in_the_registry():
    """New table with a user id? Add it to USER_TABLES, HEALTH_TABLES or
    RETAINED_TABLES in lib/privacy.py, or /delete leaves it behind."""
    registered = {t: c for t, c in privacy.deletable_tables()}
    registered.update({t: c for t, (c, _) in privacy.RETAINED_TABLES.items()})
    missing, wrong_col = [], []
    for table, cols in _schema_tables().items():
        if not cols:
            continue
        if table not in registered:
            missing.append(table)
        elif registered[table] not in cols:
            wrong_col.append((table, registered[table], sorted(cols)))
    assert not missing, f"tables with a user column missing from lib/privacy.py registry: {missing}"
    assert not wrong_col, f"registry column not in table: {wrong_col}"


def test_tables_without_user_column_are_listed_explicitly():
    for table, cols in _schema_tables().items():
        if not cols:
            assert table in privacy.NON_USER_TABLES, (
                f"{table} has no user column: list it in NON_USER_TABLES with a note")


def test_registry_has_no_duplicates_and_includes_saved_recipes():
    names = [t for t, _ in privacy.deletable_tables()] + list(privacy.RETAINED_TABLES)
    assert len(names) == len(set(names))
    assert "saved_recipes" in privacy.USER_TABLES          # FIX_PLAN 3.2
    assert privacy.deletable_tables()[-1] == ("users", "user_id")


def test_registry_tables_exist_in_schema():
    tables = _schema_tables()
    for t, _ in privacy.deletable_tables():
        assert t in tables, f"{t} in registry but not in schema"


# ---------- delete ----------

def test_delete_user_data_deletes_every_table_users_last_and_commits():
    conn = _Conn()
    counts = privacy.delete_user_data(conn, 42)
    deletes = [s for s in conn.sqls() if s.startswith("DELETE FROM")]
    expected = [f"DELETE FROM {t} WHERE {c} = %s" for t, c in privacy.deletable_tables()]
    assert deletes == expected
    assert deletes[-1].startswith("DELETE FROM users ")
    assert all(p == (42,) for s, p in conn.executed if s.startswith("DELETE"))
    assert conn.commits == 1 and conn.rollbacks == 0
    assert "saved_recipes" in counts and "user_health_profile" in counts


def test_delete_keeps_retained_tables(monkeypatch):
    monkeypatch.setitem(privacy.RETAINED_TABLES, "star_payments", ("user_id", "accounting"))
    conn = _Conn()
    privacy.delete_user_data(conn, 42)
    assert not any("star_payments" in s for s in conn.sqls() if s.startswith("DELETE"))


def test_delete_skips_tables_not_created_yet(monkeypatch):
    monkeypatch.setitem(privacy.HEALTH_TABLES, "wellbeing_logs", "user_id")

    def responder(sql, params):
        if sql.startswith("SELECT to_regclass"):
            return {"one": (None,) if params[0] == "wellbeing_logs" else (params[0],)}
        return {}
    conn = _Conn(responder)
    privacy.delete_user_data(conn, 42)
    assert not any("wellbeing_logs" in s for s in conn.sqls() if s.startswith("DELETE"))


def test_delete_rolls_back_on_error():
    conn = _Conn(fail_on="DELETE FROM meals")
    with pytest.raises(RuntimeError):
        privacy.delete_user_data(conn, 42)
    assert conn.rollbacks == 1 and conn.commits == 0


def test_delete_scrubs_user_id_from_cron_runs():
    rj = json.dumps({"ok": True, "errors": [{"user_id": 4242, "error": "x 4242"},
                                             {"user_id": 14242, "error": "other"}],
                     "blocked": [4242, 7]})

    def responder(sql, params):
        if sql.startswith("SELECT to_regclass"):
            return {"one": (params[0],)}
        if sql.startswith("SELECT id, result_json, error FROM cron_runs"):
            return {"all": [(1, rj, "ValueError(4242)")]}
        return {}
    conn = _Conn(responder)
    privacy.delete_user_data(conn, 4242)
    upd = [(s, p) for s, p in conn.executed if s.startswith("UPDATE cron_runs")]
    assert len(upd) == 1
    new_json, new_err, run_id = upd[0][1]
    data = json.loads(new_json)
    assert data["errors"][0] == {"user_id": None, "error": "x [deleted]"}
    assert data["errors"][1]["user_id"] == 14242          # other users untouched
    assert data["blocked"] == [7]
    assert new_err == "ValueError([deleted])" and run_id == 1


# ---------- export ----------

def test_export_collects_all_tables_and_serializes():
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def responder(sql, params):
        if sql.startswith("SELECT to_regclass"):
            return {"one": (params[0],)}
        if sql.startswith("SELECT * FROM meals"):
            return {"all": [(1, "борщ", when)], "description": [("id",), ("description",), ("created_at",)]}
        if sql.startswith("SELECT * FROM user_health_profile"):
            return {"all": [(42, ["milk"])], "description": [("user_id",), ("allergens",)]}
        return {"all": [], "description": []}
    conn = _Conn(responder)
    data = privacy.export_user_data(conn, 42)
    selects = [s for s in conn.sqls() if s.startswith("SELECT * FROM")]
    assert len(selects) == len(privacy.exportable_tables())
    assert set(data["tables"]) == {"meals", "user_health_profile"}
    raw = privacy.export_json_bytes(data)
    back = json.loads(raw.decode("utf-8"))
    assert back["tables"]["meals"][0]["description"] == "борщ"  # noqa: i18n
    assert back["tables"]["meals"][0]["created_at"].startswith("2026-12-01")
    assert back["format"] == privacy.EXPORT_FORMAT


def test_export_command_sends_a_json_document(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    monkeypatch.setattr(h, "consume_quota", lambda conn, uid, action: 1)
    conn = _Conn(lambda s, p: {"one": (p[0],)} if s.startswith("SELECT to_regclass")
                 else {"all": [], "description": [], "one": None})
    assert h.on_message(conn, 42, 42, "/export", {"lang": "uk"}) is True
    docs = [x for x in sent if x[0] == "doc"]
    assert len(docs) == 1 and docs[0][2].endswith(".json")
    assert json.loads(docs[0][3])["user_id"] == 42


def test_export_respects_daily_quota(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    monkeypatch.setattr(h, "consume_quota", lambda conn, uid, action: h.EXPORT_DAILY_LIMIT + 1)
    h.on_message(_Conn(), 42, 42, "/export", {"lang": "en"})
    assert not [x for x in sent if x[0] == "doc"]
    assert "times a day" in sent[-1][2]


# ---------- consent ----------

def test_has_health_consent_only_for_granted():
    for status, expected in (("granted", True), ("declined", False),
                             ("revoked", False), ("prompted", False), (None, False)):
        conn = _Conn(lambda s, p, st=status: {"one": (st,) if st else None})
        assert privacy.has_health_consent(conn, 1) is expected


def test_revoke_deletes_health_data_and_records_revoked():
    conn = _Conn()
    privacy.revoke_health_consent(conn, 42)
    sqls = conn.sqls()
    assert "DELETE FROM user_health_profile WHERE user_id = %s" in sqls
    upd = [s for s in sqls if s.startswith("UPDATE meals SET")][0]
    assert "allergen_warnings = NULL" in upd and "crohn_warnings = NULL" in upd
    ins = [(s, p) for s, p in conn.executed if s.startswith("INSERT INTO user_consents")][0]
    assert ins[1][2] == "revoked" and ins[1][3] == privacy.HEALTH_CONSENT_VERSION
    assert conn.commits == 1


def test_decline_existing_users_deletes_only_with_flag():
    conn = _Conn()
    privacy.decline_health_consent(conn, 42)
    assert not any(s.startswith("DELETE") for s in conn.sqls())
    conn = _Conn()
    privacy.decline_health_consent(conn, 42, delete_existing=True)
    assert "DELETE FROM user_health_profile WHERE user_id = %s" in conn.sqls()


def test_health_gate_blocks_input_buttons_without_consent(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    import lib.database as db
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: {"lang": "uk"})
    conn = _Conn(lambda s, p: {"one": None})
    cb = {"id": "c", "from": {"id": 42}, "data": "h:set:conditions",
          "message": {"chat": {"id": 42}, "message_id": 5}}
    assert h.health_consent_gate(conn, cb) is True
    kb = sent[-1][3]["inline_keyboard"][0]
    assert kb[0]["callback_data"] == "prv:hc:y:c"


def test_health_gate_passes_with_consent_or_flag_off(monkeypatch, sent):
    from lib.handlers import privacy as h
    cb = {"id": "c", "from": {"id": 42}, "data": "h:set:allergens", "message": {"chat": {"id": 10}}}
    monkeypatch.delenv("FEATURES", raising=False)
    assert h.health_consent_gate(_Conn(), cb) is False
    monkeypatch.setenv("FEATURES", "privacy_cmds=on")
    assert h.health_consent_gate(_Conn(lambda s, p: {"one": ("granted",)}), cb) is False


def test_consent_agree_continues_the_allergen_flow(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    import lib.database as db
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: {"lang": "en"})
    states = []
    monkeypatch.setattr(h, "set_awaiting_input", lambda conn, uid, st: states.append(st))
    conn = _Conn()
    h.handle_privacy_callback(conn, {"id": "c", "from": {"id": 42}, "data": "prv:hc:y:a",
                                     "message": {"chat": {"id": 10}, "message_id": 5}})
    assert states == ["health_allergens"]
    assert any(s.startswith("INSERT INTO user_consents") for s in conn.sqls())


def test_health_text_input_without_consent_is_not_saved(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    states = []
    monkeypatch.setattr(h, "set_awaiting_input", lambda conn, uid, st: states.append(st))
    conn = _Conn(lambda s, p: {"one": None})
    handled = h.on_message(conn, 10, 42, "milk, nuts",
                           {"lang": "uk", "awaiting_input_type": "health_allergens"})
    assert handled is True and states == [None]


def test_photo_during_health_input_is_not_swallowed(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    monkeypatch.setattr(h, "set_awaiting_input", lambda *a: pytest.fail("state cleared"))
    conn = _Conn(lambda s, p: {"one": None})
    assert h.on_message(conn, 10, 42, "", {"lang": "uk", "awaiting_input_type": "health_allergens"}) is False


def test_existing_users_are_asked_once(flag_on, sent):
    from lib.handlers import privacy as h

    def responder(sql, params):
        if "SELECT EXISTS" in sql:
            return {"one": (True,)}
        return {}
    conn = _Conn(responder)
    profile = {"lang": "uk", "onboarding_step": "done", "daily_calorie_target": 2000}
    assert h.on_message(conn, 10, 42, "2 eggs", profile) is False   # message still handled
    assert sent and sent[-1][2] == i18n.t("consent.health.existing_users", locale="uk")
    assert any(s.startswith("INSERT INTO user_consents") and "DO NOTHING" in s for s in conn.sqls())


# ---------- commands + callbacks ----------

def test_delete_works_when_flag_off(monkeypatch, sent):
    from lib.handlers import privacy as h
    monkeypatch.delenv("FEATURES", raising=False)
    conn = _Conn()
    assert h.on_message(conn, 42, 42, "/delete", {"lang": "uk"})
    assert len(sent) == 1
    assert h.on_message(conn, 10, 42, "/export", {"lang": "uk"})
    assert len(sent) == 1


@pytest.mark.parametrize("lang", ["uk", "en"])
def test_privacy_and_terms_render_without_placeholders(flag_on, sent, lang):
    from lib.handlers import privacy as h
    conn = _Conn(lambda s, p: {"one": None})
    h.on_message(conn, 10, 42, "/privacy", {"lang": lang})
    h.on_message(conn, 10, 42, "/terms@KusWiseBot", {"lang": lang})
    texts = [x[2] for x in sent]
    assert len(texts) == 2
    for text in texts:
        assert "{" not in text and len(text) < 4096
    assert str(privacy.AI_RAW_RETENTION_DAYS) in texts[0]
    assert sent[0][3]["inline_keyboard"][0][0]["callback_data"] == "prv:hc:ask"


def test_privacy_shows_withdraw_button_with_consent(flag_on, sent):
    from lib.handlers import privacy as h
    h.on_message(_Conn(lambda s, p: {"one": ("granted",)}), 10, 42, "/privacy", {"lang": "uk"})
    assert sent[0][3]["inline_keyboard"][0][0]["callback_data"] == "prv:hc:rv"


def test_delete_flow_confirm_then_delete(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    import lib.database as db
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: {"lang": "uk"})
    calls = []
    monkeypatch.setattr(privacy, "delete_user_data", lambda conn, uid: calls.append(uid) or {})
    h.on_message(_Conn(), 42, 42, "/delete_my_data", {"lang": "uk"})
    yes = sent[-1][3]["inline_keyboard"][0][0]["callback_data"]
    assert yes.startswith("prv:del:y:") and len(yes.encode()) <= 64
    h.handle_privacy_callback(_Conn(), {"id": "c", "from": {"id": 42}, "data": yes,
                                        "message": {"chat": {"id": 42}, "message_id": 5}})
    assert calls == [42]
    assert sent[-1][3] == {"remove_keyboard": True}


def test_delete_button_expires(flag_on, sent, monkeypatch):
    from lib.handlers import privacy as h
    import lib.database as db
    monkeypatch.setattr(db, "get_profile", lambda conn, uid: {"lang": "en"})
    calls = []
    monkeypatch.setattr(privacy, "delete_user_data", lambda conn, uid: calls.append(uid))
    old = int(time.time()) - h.DELETE_BUTTON_TTL_S - 5
    h.handle_privacy_callback(_Conn(), {"id": "c", "from": {"id": 42}, "data": f"prv:del:y:{old}",
                                        "message": {"chat": {"id": 42}}})
    assert calls == [] and "expired" in sent[-1][2]


def test_all_callback_data_is_short():
    for data in ("prv:hc:y:a", "prv:hc:rvy", "prv:hc:del", f"prv:del:y:{2**40}"):
        assert len(data.encode()) <= 64


# ---------- retention ----------

def test_stars_refund_retention_crosses_year_and_preserves_time():
    end = datetime(2026, 12, 25, 1, tzinfo=timezone(timedelta(hours=2)))
    assert privacy.stars_refund_data_until(
        period_end_or_one_off_payment=end, dispute_open=False
    ) == datetime(2027, 1, 7, 23, tzinfo=timezone.utc)


@pytest.mark.parametrize("open_status", [True, None])
def test_stars_refund_retention_holds_on_open_or_unknown_dispute(open_status):
    payment = datetime(2026, 4, 1, tzinfo=timezone.utc)
    assert privacy.stars_refund_data_until(
        period_end_or_one_off_payment=payment, dispute_open=open_status
    ) is None


@pytest.mark.parametrize("resolved_day, expected_day", [(4, 15), (15, 15), (21, 21)])
def test_stars_dispute_does_not_restart_or_shorten_retention(resolved_day, expected_day):
    payment = datetime(2026, 4, 1, tzinfo=timezone.utc)
    assert privacy.stars_refund_data_until(
        period_end_or_one_off_payment=payment, dispute_open=False,
        resolved_at=payment.replace(day=resolved_day),
    ) == payment.replace(day=expected_day)


@pytest.mark.parametrize("start, expected", [
    ((2023, 3, 1), (2024, 3, 1)),
    ((2024, 2, 29), (2025, 2, 28)),
])
def test_trial_marker_calendar_year(start, expected):
    activated = datetime(*start, 12, 35, tzinfo=timezone.utc)
    assert privacy.trial_marker_until(activated) == datetime(*expected, 12, 35, tzinfo=timezone.utc)


def test_retention_rejects_ambiguous_timestamps():
    naive = datetime(2026, 1, 1)
    with pytest.raises(ValueError):
        privacy.trial_marker_until(naive)
    with pytest.raises(ValueError):
        privacy.stars_refund_data_until(period_end_or_one_off_payment=naive, dispute_open=False)



def test_purge_skipped_unless_flag_on_for_everyone(monkeypatch):
    monkeypatch.setenv("FEATURES", "privacy_cmds=testers")
    conn = _Conn()
    assert privacy.purge_expired(conn) == {"ok": True, "skipped": "flag_off"}
    assert conn.executed == []


def test_purge_clears_raw_warns_and_deletes(flag_on, monkeypatch):
    now = datetime(2027, 3, 1, tzinfo=timezone.utc)

    def responder(sql, params):
        if sql.startswith("UPDATE meals SET ai_raw_response = NULL"):
            return {"rowcount": 7}
        if "FOR UPDATE" in sql:
            return {"one": (1,)}
        if "inactive_warned_at IS NULL AND" in sql:
            return {"all": [(1,), (2,)]}
        if "inactive_warned_at IS NOT NULL AND inactive_warned_at <" in sql:
            return {"all": [(3,)]}
        return {}
    conn = _Conn(responder)
    deleted = []
    monkeypatch.setattr(privacy, "_erase", lambda c, uid, *, now: deleted.append(uid))
    outcomes = {1: "sent", 2: "failed"}
    res = privacy.purge_expired(conn, now=now, warn=lambda c, uid: outcomes[uid])

    raw = [p for s, p in conn.executed if s.startswith("UPDATE meals SET ai_raw_response")][0]
    assert raw[0] == (now - timedelta(days=privacy.AI_RAW_RETENTION_DAYS)).isoformat()
    stamped = [p for s, p in conn.executed if s.startswith("UPDATE user_activity SET inactive_warned_at")]
    assert stamped == [(now, 1, 24, now)]                  # failed send is retried tomorrow
    assert deleted == [3]
    assert res["ai_raw_cleared"] == 7 and res["inactive_deleted"] == 1
    assert res["inactive_warned"]["sent"] == 1 and res["inactive_warned"]["failed"] == 1
    assert "user_id" not in json.dumps(res)


def test_purge_dry_run_changes_nothing(flag_on, monkeypatch):
    def responder(sql, params):
        if "inactive_warned_at IS NULL" in sql or "inactive_warned_at IS NOT NULL" in sql:
            return {"all": [(1,)]}
        return {"one": (3,)}
    conn = _Conn(responder)
    monkeypatch.setattr(privacy, "delete_user_data", lambda c, uid: pytest.fail("deleted"))
    res = privacy.purge_expired(conn, dry_run=True, warn=lambda c, u: pytest.fail("warned"))
    assert not any(s.startswith(("UPDATE", "INSERT", "DELETE")) for s in conn.sqls())
    assert res["ai_raw_cleared"] == 3 and res["inactive_to_delete"] == 1


# ---------- admin channel (3.5) ----------

def test_admin_text_has_only_id_and_goal():
    text = privacy.admin_new_user_text({
        "user_id": 4242, "goal": "lose", "weight_kg": 81.5, "height_cm": 177,
        "age": 33, "sex": "female", "target_weight_kg": 70})
    assert "4242" in text and "Lose" in text
    for leak in ("81.5", "177", "33", "70", "♀", "Weight", "Age", "Height"):
        assert leak not in text


def test_notify_admin_uses_the_minimal_text():
    src = open(os.path.join(ROOT, "lib", "handlers", "onboarding.py"), encoding="utf-8").read()
    body = src.split("def _notify_admin_new_user(", 1)[1].split("\ndef ", 1)[0]
    assert "admin_new_user_text(" in body
    assert "format_new_user_notification(" not in body
    assert "SELECT username" not in body


# ---------- scripts (3.6) ----------

def test_scripts_contain_no_real_user_ids():
    """Telegram user ids are 9-10 digit numbers; scripts take ids as
    arguments instead of hard-coding real people."""
    folder = os.path.join(ROOT, "scripts")
    for name in os.listdir(folder):
        if not name.endswith(".py"):
            continue
        src = open(os.path.join(folder, name), encoding="utf-8").read()
        found = re.findall(r"(?<![\w.])\d{9,10}(?![\w.])", src)
        assert not found, f"scripts/{name} hard-codes ids: {found[:3]}"
        assert "format_new_user_notification" not in src, name


# ---------- wiring + strings ----------

def test_webhook_wires_stream_g_before_onboarding_and_profile_gate():
    src = open(os.path.join(ROOT, "api", "webhook.py"), encoding="utf-8").read()
    assert src.count("# stream G") >= 3
    pu = src.split("def process_update(", 1)[1]
    assert pu.index("privacy_handlers.on_message(") < pu.index("handle_onboarding_text(")
    cb = src.split("def handle_callback(", 1)[1]
    assert cb.index("privacy_handlers.handle_privacy_callback(") < cb.index("profile_is_complete(")
    assert cb.index("privacy_handlers.health_consent_gate(") < cb.index('startswith("h:")')


def test_privacy_flag_is_known():
    from lib import flags
    assert privacy.FLAG in flags.KNOWN_FLAGS


def test_strings_exist_in_both_languages_and_fit_telegram():
    for key in ("privacy.short", "terms.short", "consent.health.prompt",
                "consent.health.existing_users", "privacy.delete_confirm",
                "privacy.inactive_warning"):
        for lang in ("uk", "en"):
            text = i18n.t(key, locale=lang, **privacy.legal_values(), months=24, days=30, limit=3)
            assert text != key and "{" not in text and len(text) < 4096, (key, lang)


def test_legal_texts_match_the_drafts():
    """privacy.short / terms.short are copied from legal/; keep them in sync."""
    for lang in ("uk", "en"):
        for key, fname in (("privacy.short", "privacy.md"), ("terms.short", "terms.md")):
            src = open(os.path.join(ROOT, "legal", lang, fname), encoding="utf-8").read()
            block = re.findall(r"```text\n(.*?)\n```", src, re.S)[0]
            assert i18n._load(lang)[key] == block, (lang, key)


@pytest.mark.parametrize("lang", ["uk", "en"])
def test_month_only_terms_match_checkout(flag_on, sent, lang, monkeypatch):
    from lib.handlers import privacy as h
    monkeypatch.setenv("BILLING_MONTH_ONLY", "1")
    h.handle_privacy_command(None, 10, 42, "/terms", {"lang": lang})
    text = sent[-1][2]
    assert "100" in text and "250" not in text and "1990" not in text and "{" not in text
