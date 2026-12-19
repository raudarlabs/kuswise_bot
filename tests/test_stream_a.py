"""Stream A — "Надійність ядра" (core reliability), FIX_PLAN 1.4–1.11,
1.17, 1.18, 1.20, 1.21, 1.26, 1.27, 2.6, 2.7.

Behaviour tests: the Telegram transport runs against a fake httpx client,
the DB helpers against a fake connection that records SQL, and the router
(`process_update` / `handle_callback`) with its collaborators patched.
Nothing here talks to Telegram, OpenAI or Postgres.
"""
import json
import sys
import types

import httpx
import psycopg
import pytest

from lib import database as db
from lib import log as log_mod
from lib import telegram_helpers as th


# ---------- fakes ----------

class _Resp:
    def __init__(self, body=None, status=200, content=b""):
        self._body = body
        self.status_code = status
        self.content = content

    def json(self):
        return self._body


class _FakeClient:
    """Stands in for the shared httpx.Client; replays queued responses."""

    def __init__(self, posts=(), gets=()):
        self.posts = list(posts)
        self.gets = list(gets)
        self.post_calls = []
        self.get_calls = []

    def post(self, url, json=None, data=None, files=None, timeout=None):
        self.post_calls.append({"url": url, "json": json, "data": data})
        nxt = self.posts.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return _Resp(nxt)

    def get(self, url, params=None, timeout=None):
        self.get_calls.append(url)
        nxt = self.gets.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


@pytest.fixture
def client(monkeypatch):
    holder = {}

    def install(**kw):
        fake = _FakeClient(**kw)
        holder["c"] = fake
        monkeypatch.setattr(th, "_http", lambda: fake)
        return fake

    monkeypatch.setattr(th.time, "sleep", lambda s: holder.setdefault("slept", []).append(s))
    install.holder = holder
    return install


OK = {"ok": True, "result": {"message_id": 1}}
PARSE_ERR = {"ok": False, "error_code": 400,
             "description": "Bad Request: can't parse entities: Unsupported start tag \"5\""}


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.calls.append((" ".join(sql.split()), params))
        if self.conn.raise_on and self.conn.raise_on in sql:
            raise psycopg.errors.UndefinedTable("boom")
        self.rowcount = self.conn.rowcount

    def fetchone(self):
        return self.conn.rows.pop(0) if self.conn.rows else None

    def fetchall(self):
        out, self.conn.rows = self.conn.rows, []
        return out


class _Conn:
    def __init__(self, rows=None, raise_on=None, rowcount=0):
        self.rows = list(rows or [])
        self.calls = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.raise_on = raise_on
        self.rowcount = rowcount

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


# ---------- 1.8: 429 / retry_after ----------

def test_429_with_short_retry_after_is_retried_once(client):
    fake = client(posts=[
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 2}},
        OK,
    ])
    resp = th.send_message(1, "hi")
    assert resp["ok"] is True
    assert len(fake.post_calls) == 2
    assert client.holder["slept"] == [2.0]


def test_429_with_long_retry_after_is_returned_not_slept(client):
    fake = client(posts=[{"ok": False, "error_code": 429, "parameters": {"retry_after": 60}}])
    resp = th.send_message(1, "hi")
    assert resp["error_code"] == 429
    assert len(fake.post_calls) == 1
    assert "slept" not in client.holder


# ---------- 1.8: 4096 limit ----------

def test_long_message_is_split_and_keyboard_rides_on_last_chunk(client):
    para = ("x" * 1000 + "\n\n") * 6  # ~6 KB
    fake = client(posts=[OK, OK])
    kb = {"inline_keyboard": []}
    resp = th.send_message(1, para, reply_markup=kb)
    assert resp["ok"] is True
    assert len(fake.post_calls) == 2
    texts = [c["json"]["text"] for c in fake.post_calls]
    assert all(len(t) <= th.MAX_MESSAGE_CHARS for t in texts)
    assert "".join(texts).replace("\n", "") == para.replace("\n", "")
    assert "reply_markup" not in fake.post_calls[0]["json"]
    assert fake.post_calls[1]["json"]["reply_markup"] == kb


def test_split_stops_at_first_failed_chunk(client):
    fake = client(posts=[{"ok": False, "error_code": 403, "description": "Forbidden"}])
    resp = th.send_message(1, "y" * 9000)
    assert resp["error_code"] == 403
    assert len(fake.post_calls) == 1


def test_edit_message_text_is_trimmed_to_limit(client):
    fake = client(posts=[OK])
    th.edit_message_text(1, 2, "z" * 5000)
    assert len(fake.post_calls[0]["json"]["text"]) == th.MAX_MESSAGE_CHARS


# ---------- 1.5 / 1.18: parse error -> plain-text resend ----------

def test_parse_error_resends_as_plain_text(client):
    fake = client(posts=[PARSE_ERR, OK])
    resp = th.send_message(1, "<b>Білок</b> &lt;5 г, жир <5 г")  # noqa: i18n
    assert resp["ok"] is True
    first, second = (c["json"] for c in fake.post_calls)
    assert first["parse_mode"] == "HTML"
    assert "parse_mode" not in second
    assert second["text"] == "Білок <5 г, жир <5 г"  # noqa: i18n


def test_edit_parse_error_also_falls_back(client):
    fake = client(posts=[PARSE_ERR, OK])
    th.edit_message_text(1, 2, "a < b")
    assert "parse_mode" not in fake.post_calls[1]["json"]


def test_other_400_is_not_resent(client):
    fake = client(posts=[{"ok": False, "error_code": 400, "description": "Bad Request: message is too long"}])
    th.send_message(1, "x")
    assert len(fake.post_calls) == 1


def test_html_to_plain_keeps_non_tag_angle_brackets():
    assert th.html_to_plain("<i>a</i> < 5 and x>3 <code>y</code>") == "a < 5 and x>3 y"


# ---------- 1.6: what counts as "blocked" ----------

@pytest.mark.parametrize("resp,blocked", [
    ({"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}, True),
    ({"ok": False, "error_code": 403, "description": "Forbidden: user is deactivated"}, True),
    ({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}, True),
    ({"ok": False, "error_code": 400, "description": "Bad Request: can't parse entities: x"}, False),
    ({"ok": False, "error_code": 400, "description": "Bad Request: message is too long"}, False),
    ({"ok": False, "error_code": 429, "description": "Too Many Requests"}, False),
    ({"ok": False, "error": "ConnectError"}, False),
    ({"ok": True, "result": {}}, False),
    (None, False),
])
def test_is_blocked_response(resp, blocked):
    assert th.is_blocked_response(resp) is blocked


# ---------- 2.6: token never in errors ----------

def test_transport_error_is_returned_redacted(client, monkeypatch):
    client(posts=[httpx.ConnectError(f"cannot reach {th.BASE_URL}/sendMessage")])
    resp = th.send_message(1, "hi")
    assert resp["ok"] is False
    assert "test-token" not in resp["error"]
    assert "[REDACTED]" in resp["error"]


def test_get_file_bytes_http_error_has_no_url_or_token(client):
    client(gets=[_Resp({"ok": True, "result": {"file_path": "photos/x.jpg"}}),
                 _Resp(status=404)])
    with pytest.raises(th.TelegramFileError) as ei:
        th.get_file_bytes("fid")
    msg = str(ei.value)
    assert "404" in msg
    assert "test-token" not in msg and "api.telegram.org" not in msg


def test_get_file_bytes_transport_error_drops_exception_chain(client):
    client(gets=[httpx.ConnectError(f"boom {th.BASE_URL}/getFile")])
    with pytest.raises(th.TelegramFileError) as ei:
        th.get_file_bytes("fid")
    assert "test-token" not in str(ei.value)
    assert ei.value.__suppress_context__ is True  # `from None`


def test_get_file_bytes_success(client):
    client(gets=[_Resp({"ok": True, "result": {"file_path": "p"}}),
                 _Resp(status=200, content=b"jpeg")])
    assert th.get_file_bytes("fid") == b"jpeg"


REAL_LOOKING = "123456789:AAH" + "x" * 32


def test_redact_pattern_and_env_value(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "my-secret-token-value")
    s = f"https://api.telegram.org/bot{REAL_LOOKING}/getFile and my-secret-token-value"
    out = log_mod.redact(s)
    assert REAL_LOOKING not in out and "my-secret-token-value" not in out
    assert out.count("[REDACTED]") == 2
    assert log_mod.redact(42) == 42


def test_sentry_before_send_scrubs_nested_event():
    event = {
        "exception": {"values": [{"value": f"HTTP 404 for /file/bot{REAL_LOOKING}/x"}]},
        "spans": [{"description": f"GET https://api.telegram.org/bot{REAL_LOOKING}/getFile"}],
        "extra": {"tuple": (f"bot{REAL_LOOKING}",)},
    }
    out = log_mod._sentry_before_send(event, {})
    assert REAL_LOOKING not in json.dumps(out, default=str)


def test_log_lines_are_redacted(capsys):
    log_mod.error("download_failed", url=f"https://api.telegram.org/file/bot{REAL_LOOKING}/p")
    out = capsys.readouterr().out
    assert REAL_LOOKING not in out
    assert "[REDACTED]" in out


# ---------- 1.27: Sentry flush ----------

def test_http_handler_flushes_sentry(monkeypatch):
    flushed = []
    fake_sdk = types.SimpleNamespace(flush=lambda timeout=None: flushed.append(timeout))
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake_sdk)
    monkeypatch.setattr(log_mod, "_sentry_active", True)

    class H:
        @log_mod.http_handler("t")
        def do_GET(self):
            return "done"

    assert H().do_GET() == "done"
    assert flushed == [2.0]


def test_flush_is_noop_without_sentry(monkeypatch):
    monkeypatch.setattr(log_mod, "_sentry_active", False)
    monkeypatch.setitem(sys.modules, "sentry_sdk", None)  # import would fail
    log_mod.flush_sentry()  # must not raise


# ---------- 1.7 / 1.17: get_conn ----------

def test_get_conn_sets_timeout_and_retries_once(monkeypatch):
    calls = []

    def fake_connect(url, **kw):
        calls.append(kw)
        if len(calls) == 1:
            raise psycopg.OperationalError("endpoint waking up")
        return "conn"

    monkeypatch.setattr(db.psycopg, "connect", fake_connect)
    monkeypatch.setattr(db.time, "sleep", lambda s: None)
    assert db.get_conn() == "conn"
    assert len(calls) == 2
    assert calls[0]["connect_timeout"] == db.CONNECT_TIMEOUT_S


def test_get_conn_gives_up_after_second_failure(monkeypatch):
    def fake_connect(url, **kw):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(db.psycopg, "connect", fake_connect)
    monkeypatch.setattr(db.time, "sleep", lambda s: None)
    with pytest.raises(psycopg.OperationalError):
        db.get_conn()


# ---------- 1.9: rollback on error ----------

def test_db_helper_rolls_back_before_reraising():
    conn = _Conn(raise_on="UPDATE user_profiles")
    with pytest.raises(psycopg.Error):
        db.set_awaiting_input(conn, 1, "weight")
    assert conn.rollbacks == 1


def test_every_public_conn_helper_is_wrapped():
    import inspect
    missing = [
        name for name, fn in vars(db).items()
        if inspect.isfunction(fn) and not name.startswith("_")
        and name not in ("get_conn", "safe_rollback")
        and getattr(fn, "__module__", "") == db.__name__
        and list(inspect.signature(fn).parameters)[:1] == ["conn"]
        and not getattr(fn, "_rollback_wrapped", False)
    ]
    assert missing == []


def test_enforce_quota_rolls_back_on_db_error(monkeypatch):
    # Quotas moved to lib/quotas.py (stream C, FIX_PLAN 2.2): on a DB error
    # the transaction is rolled back; paid actions then fail closed.
    from lib import quotas

    def boom(conn, user_id, action):
        raise psycopg.errors.UndefinedTable("usage_quota")

    monkeypatch.setattr(quotas, "consume_quota", boom)
    monkeypatch.setattr(quotas, "send_message", lambda *a, **kw: None, raising=False)
    conn = _Conn()
    quotas.consume(conn, 1, "ask")
    assert conn.rollbacks >= 1


# ---------- 1.10: atomic pops ----------

_PENDING_ROW = (7, "lunch", json.dumps({"dish_name": "borscht"}), "ph", None,
                "raw", 0, "2026-12-16T10:00:00+00:00", None, None, 555)


def test_pop_pending_analysis_is_one_delete_returning():
    conn = _Conn(rows=[_PENDING_ROW])
    out = db.pop_pending_analysis(conn, 1)
    assert out["analysis"] == {"dish_name": "borscht"}
    assert out["preview_message_id"] == 555
    assert len(conn.calls) == 1
    sql = conn.calls[0][0]
    assert sql.startswith("DELETE FROM pending_analyses") and "RETURNING" in sql


def test_second_pop_gets_nothing():
    """Double tap on ✅: the first DELETE takes the row, the second finds none."""
    conn = _Conn(rows=[_PENDING_ROW])
    assert db.pop_pending_analysis(conn, 1) is not None
    assert db.pop_pending_analysis(conn, 1) is None


def test_pop_pending_entry_returns_newest_of_several():
    conn = _Conn(rows=[(3, "old", None), (9, None, "2 eggs")])
    assert db.pop_pending_entry(conn, 1) == (None, "2 eggs")
    assert conn.calls[0][0].startswith("DELETE FROM pending_photos")
    assert db.pop_pending_entry(conn, 1) is None


def test_get_pending_analysis_reads_preview_message_id_and_legacy_rows():
    assert db.get_pending_analysis(_Conn(rows=[_PENDING_ROW]), 1)["preview_message_id"] == 555
    assert db.get_pending_analysis(_Conn(rows=[_PENDING_ROW[:10]]), 1)["preview_message_id"] is None


def test_claim_update_true_once_then_false():
    assert db.claim_update(_Conn(rows=[(42,)]), 42) is True
    assert db.claim_update(_Conn(rows=[]), 42) is False
    assert db.claim_update(_Conn(), None) is True


def test_clone_does_not_copy_raw_model_json(monkeypatch):
    src = {"description": "x", "ingredients": [], "allergen_warnings": [], "crohn_warnings": [],
           "calories": 1, "protein_g": 1, "carbs_g": 1, "fat_g": 1, "fiber_g": 0, "sugar_g": 0,
           "photo_file_id": "ph", "ai_raw_response": "{huge}"}
    monkeypatch.setattr(db, "get_meal_by_id", lambda conn, mid, uid: src)
    monkeypatch.setattr(db, "recalc_daily_log", lambda conn, uid, d: None)
    monkeypatch.setattr(db, "_user_today_str", lambda conn, uid: "2027-01-01")  # stream B user tz
    conn = _Conn(rows=[(99,)])
    assert db.clone_meal_for_today(conn, 1, 1, "lunch") == 99
    params = conn.calls[0][1]
    assert "{huge}" not in params


# ---------- 1.21: input-state expiry ----------

@pytest.mark.parametrize("state,minutes", [("weight", 1440), ("ask_thread", 60), ("menu_photo", 30)])
def test_expire_input_state_uses_per_state_ttl(state, minutes):
    conn = _Conn(rows=[(1,)])
    assert db.expire_input_state_if_stale(conn, 1, state) is True
    sql, params = conn.calls[0]
    assert "awaiting_input_at IS NULL" in sql
    assert params[-1] == minutes


def test_fresh_state_is_kept():
    assert db.expire_input_state_if_stale(_Conn(rows=[]), 1, "menu_photo") is False
    assert db.expire_input_state_if_stale(_Conn(), 1, None) is False


def test_set_awaiting_input_stamps_time():
    conn = _Conn()
    db.set_awaiting_input(conn, 5, "timezone")
    sql, params = conn.calls[0]
    assert "awaiting_input_at" in sql
    assert params[:2] == ("timezone", "timezone")


# ---------- 1.26: retention ----------

def test_cleanup_continues_after_one_table_fails(monkeypatch):
    conn = _Conn(raise_on="FROM cron_runs", rowcount=3)
    out = db.cleanup_service_tables(conn)
    assert out["cron_runs"] == -1
    assert out["processed_updates"] == 3
    assert out["corrections"] == 3
    assert conn.rollbacks >= 1


def test_stream_a_migrations_are_in_range_and_idempotent():
    from lib import migrations
    ids = [i for i, name in migrations.discover() if 100 <= i <= 119]
    assert ids == [100, 101, 102, 103]
    import importlib
    for i, name in migrations.discover():
        if 100 <= i <= 119:
            seen = []
            cur = types.SimpleNamespace(execute=lambda sql, *a: seen.append(sql))
            importlib.import_module(f"lib.migrations.{name}").up(cur)
            assert seen and all("IF NOT EXISTS" in s for s in seen)
            assert not any("DROP" in s.upper() for s in seen)


# ---------- router: process_update ----------

@pytest.fixture
def router(monkeypatch):
    """api.webhook with DB + Telegram + handlers replaced by recorders."""
    from api import webhook as wh

    rec = types.SimpleNamespace(sent=[], toasts=[], calls=[], conn=None, claim=True,
                                profile={"user_id": 1, "onboarding_step": "done",
                                         "daily_calorie_target": 2000, "lang": "en",
                                         "awaiting_input_type": None, "blocked_at": None},
                                expire=False, pending=None)

    def new_conn():
        rec.conn = _Conn()
        return rec.conn

    def recorder(name):
        def f(*a, **kw):
            rec.calls.append((name, a, kw))
        return f

    monkeypatch.setattr(wh, "get_conn", new_conn)
    monkeypatch.setattr(wh, "init_db", lambda conn: None)
    monkeypatch.setattr(wh, "claim_update", lambda conn, uid: rec.claim)
    for name in ("cleanup_stale_pending", "cleanup_stale_analyses", "cleanup_stale_chat",
                 "upsert_user", "cleanup_service_tables"):
        monkeypatch.setattr(wh, name, lambda *a, **kw: None)
    monkeypatch.setattr(wh, "get_profile", lambda conn, uid: dict(rec.profile) if rec.profile else None)
    monkeypatch.setattr(wh, "expire_input_state_if_stale", lambda conn, uid, st: rec.expire)
    monkeypatch.setattr(wh, "get_pending_analysis", lambda conn, uid: rec.pending)
    monkeypatch.setattr(wh, "send_message",
                        lambda chat_id, text, reply_markup=None: rec.sent.append((chat_id, text)) or OK)
    monkeypatch.setattr(wh, "answer_callback_query",
                        lambda cb_id, text=None: rec.toasts.append((cb_id, text)) or OK)
    for name in ("set_blocked", "set_awaiting_input", "pop_pending_analysis", "pop_pending_entry",
                 "handle_text_entry", "handle_manual_text_input", "handle_ask", "handle_command",
                 "handle_moderation_callback", "handle_photo", "handle_timezone_input"):
        monkeypatch.setattr(wh, name, recorder(name))
    rec.wh = wh
    return rec


def _msg(text, update_id=1000, **extra):
    m = {"message_id": 5, "from": {"id": 1, "first_name": "A", "language_code": "en"},
         "chat": {"id": 1, "type": "private"}, "text": text}
    m.update(extra)
    return {"update_id": update_id, "message": m}


def _names(rec):
    return [c[0] for c in rec.calls]


def test_plain_text_routes_to_meal_entry(router):
    router.wh.process_update(_msg("2 eggs"))
    assert _names(router) == ["handle_text_entry"]
    assert router.conn.closed


def test_redelivered_update_is_skipped(router):
    router.claim = False
    router.wh.process_update(_msg("2 eggs"))
    assert router.calls == [] and router.sent == []


def test_edited_message_is_ignored(router):
    upd = _msg("2 eggs")
    upd["edited_message"] = upd.pop("message")
    router.wh.process_update(upd)
    assert router.calls == [] and router.sent == []


@pytest.mark.parametrize("status,blocked", [("kicked", True), ("member", False)])
def test_my_chat_member_updates_blocked_flag(router, status, blocked):
    router.wh.process_update({"update_id": 7, "my_chat_member": {
        "chat": {"id": 1, "type": "private"}, "from": {"id": 1},
        "new_chat_member": {"status": status}}})
    assert router.calls == [("set_blocked", (router.conn, 1, blocked), {})]


def test_my_chat_member_in_group_is_ignored(router):
    router.wh.process_update({"update_id": 7, "my_chat_member": {
        "chat": {"id": -5, "type": "group"}, "from": {"id": 1},
        "new_chat_member": {"status": "kicked"}}})
    assert router.calls == []


def test_exception_after_200_gets_generic_reply_and_rollback(router, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(router.wh, "handle_text_entry", boom)
    router.wh.process_update(_msg("2 eggs"))
    from lib import i18n
    assert router.sent == [(1, i18n.t("core_a.error_generic", locale="en"))]
    assert router.conn.rollbacks >= 1
    assert router.conn.closed


def test_exception_in_callback_answers_toast_and_message(router, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("x")

    monkeypatch.setattr(router.wh, "handle_fav_callback", boom)
    router.wh.process_update({"update_id": 3, "callback_query": {
        "id": "cb1", "data": "fav:1", "from": {"id": 1, "language_code": "uk"},
        "message": {"message_id": 9, "chat": {"id": 1}}}})
    from lib import i18n
    assert router.toasts == [("cb1", i18n.t("core_a.error_toast", locale="en"))]
    assert router.sent == [(1, i18n.t("core_a.error_generic", locale="en"))]


def test_cancel_beats_manual_correction_state(router):
    """/cancel used to reach OpenAI as a meal edit while awaiting_manual."""
    router.pending = {"awaiting_manual": True, "preview_message_id": None}
    router.wh.process_update(_msg("/cancel"))
    names = _names(router)
    assert "handle_manual_text_input" not in names
    assert names == ["pop_pending_analysis", "pop_pending_entry", "set_awaiting_input"]
    assert router.calls[2][1][2] is None
    assert len(router.sent) == 1


@pytest.mark.parametrize("state", ["timezone", "ask_thread", "plan_pantry", "weight", "menu_photo"])
def test_cancel_works_in_every_input_state(router, state):
    router.profile["awaiting_input_type"] = state
    router.wh.process_update(_msg("/cancel@KusWiseBot"))
    names = _names(router)
    assert "set_awaiting_input" in names
    assert not any(n.startswith("handle_") for n in names)


def test_stale_ask_thread_no_longer_captures_meal_text(router):
    router.profile["awaiting_input_type"] = "ask_thread"
    router.expire = True
    router.wh.process_update(_msg("2 eggs"))
    assert _names(router) == ["handle_text_entry"]


def test_fresh_ask_thread_still_continues_chat(router):
    router.profile["awaiting_input_type"] = "ask_thread"
    router.expire = False
    router.wh.process_update(_msg("and tomorrow?"))
    assert _names(router) == ["handle_ask"]


# ---------- router: handle_callback ----------

def _cb(data, message_id=9):
    return {"id": "cb", "data": data, "from": {"id": 1, "language_code": "en"},
            "message": {"message_id": message_id, "chat": {"id": 1}}}


def test_malformed_callback_id_answers_button_outdated(router, monkeypatch):
    # The real handler does a bare int() on the id part.
    monkeypatch.setattr(router.wh, "handle_meal_manage_callback",
                        __import__("lib.handlers.meal_flow", fromlist=["x"]).handle_meal_manage_callback)
    import lib.handlers.meal_flow as mf
    monkeypatch.setattr(mf, "get_profile", lambda conn, uid: dict(router.profile))
    monkeypatch.setattr(mf, "answer_callback_query", lambda *a, **kw: None)
    conn = _Conn()
    router.wh.handle_callback(conn, _cb("meal_del:abc"))
    from lib import i18n
    assert router.toasts == [("cb", i18n.t("core_a.button_outdated", locale="en"))]
    assert conn.rollbacks == 1


def test_accept_on_older_preview_is_refused(router):
    router.pending = {"preview_message_id": 10, "awaiting_manual": False}
    router.wh.handle_callback(_Conn(), _cb("mod:accept", message_id=9))
    assert "handle_moderation_callback" not in _names(router)
    from lib import i18n
    assert router.toasts == [("cb", i18n.t("core_a.preview_outdated", locale="en"))]


def test_accept_on_current_or_unknown_preview_proceeds(router):
    router.pending = {"preview_message_id": 9}
    router.wh.handle_callback(_Conn(), _cb("mod:accept", message_id=9))
    router.pending = {"preview_message_id": None}
    router.wh.handle_callback(_Conn(), _cb("mod:accept", message_id=9))
    assert _names(router) == ["handle_moderation_callback", "handle_moderation_callback"]


# ---------- helpers & handlers touched by stream A ----------

def test_cb_int():
    from lib.handlers.common import cb_int
    assert cb_int("meal_del:42", 1) == 42
    assert cb_int("meal_del:abc", 1) is None
    assert cb_int("meal_del", 1) is None
    assert cb_int(None, 1) is None


def test_send_analysis_preview_remembers_message_id(monkeypatch):
    from lib.handlers import common
    stored = []
    monkeypatch.setattr(common, "get_profile", lambda conn, uid: {"lang": "en"})
    monkeypatch.setattr(common, "save_pending_analysis", lambda *a, **kw: None)
    monkeypatch.setattr(common, "normalize_candidates", lambda a: [])
    monkeypatch.setattr(common, "is_ambiguous", lambda c: False)
    monkeypatch.setattr(common, "format_meal_preview", lambda *a, **kw: "preview")
    monkeypatch.setattr(common, "send_message",
                        lambda *a, **kw: {"ok": True, "result": {"message_id": 77}})
    monkeypatch.setattr(common, "set_pending_preview_message",
                        lambda conn, uid, mid: stored.append((uid, mid)))
    analysis = {"nutrition": {"calories": 150, "protein_g": 12, "carbs_g": 1, "fat_g": 10, "fiber_g": 0, "sugar_g": 0}}
    common._send_analysis_preview(_Conn(), 1, 5, "lunch", analysis, None, "2 eggs", "raw")
    assert stored == [(5, 77)]


def test_double_tap_accept_saves_once(monkeypatch):
    import lib.handlers.meal_flow as mf
    saved, toasts = [], []
    monkeypatch.setattr(mf, "pop_pending_analysis", lambda conn, uid: None)
    monkeypatch.setattr(mf, "save_meal", lambda *a, **kw: saved.append(a))
    monkeypatch.setattr(mf, "answer_callback_query", lambda cb_id, text=None: toasts.append(text))
    monkeypatch.setattr(mf, "send_message", lambda *a, **kw: OK)
    mf.handle_moderation_callback(_Conn(), _cb("mod:accept"), {"lang": "en"})
    assert saved == []
    assert toasts == [None]  # no "Saved" toast for the losing tap


def test_barcode_double_tap_saves_once(monkeypatch):
    import lib.handlers.barcode_flow as bf
    saved = []
    monkeypatch.setattr(bf, "pop_pending_analysis", lambda conn, uid: None)
    monkeypatch.setattr(bf, "save_meal", lambda *a, **kw: saved.append(a))
    monkeypatch.setattr(bf.off_mod, "product_to_analysis", lambda *a, **kw: {"nutrition": {}})
    pending = {"analysis": {"_pending_kind": "barcode", "per_100g": {}}, "meal_type": "snack"}
    bf._save_barcode_meal(_Conn(), 1, 1, "A", {"lang": "en"}, pending, 100.0)
    assert saved == []


def test_ask_answer_is_html_escaped(monkeypatch):
    import lib.handlers.ask as ask
    sent = []
    monkeypatch.setattr(ask, "_enforce_quota", lambda *a: True)
    monkeypatch.setattr(ask, "get_today_log", lambda conn, uid: {"date": "2026-12-16"})
    monkeypatch.setattr(ask, "get_meals_for_day", lambda *a: [])
    monkeypatch.setattr(ask, "get_chat_history", lambda *a, **kw: [])
    monkeypatch.setattr(ask, "ask_chat", lambda *a, **kw: "Keep sugar <5 g & fat > 3 g")
    for name in ("append_chat_message", "set_awaiting_input", "send_chat_action"):
        if hasattr(ask, name):
            monkeypatch.setattr(ask, name, lambda *a, **kw: None)
    monkeypatch.setattr(ask, "count_chat_messages", lambda *a, **kw: 0)
    monkeypatch.setattr(ask, "send_message", lambda chat_id, text, reply_markup=None: sent.append(text))
    ask.handle_ask(_Conn(), 1, 1, "sugar?", {"lang": "en"})
    assert sent[-1] == "Keep sugar &lt;5 g &amp; fat &gt; 3 g"


def test_plain_product_question_does_not_log_meal(router, monkeypatch):
    from lib.handlers import ask
    messages = []
    monkeypatch.setattr(ask, "send_message", lambda chat_id, text, **kw: messages.append(text))
    router.wh.process_update(_msg("How do I log water?"))
    assert len(messages) == 1 and "/water" in messages[0]
    assert "handle_text_entry" not in _names(router)
    assert "set_awaiting_input" not in _names(router)
