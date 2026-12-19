"""iPhone app login through Telegram (lib/app_auth.py, api/app.py, api/app_login.py).

Pure checks; scripts/e2e_app_api.py runs the whole flow on a local Postgres."""
from __future__ import annotations

import inspect

import pytest

from lib import app_api, app_auth


class _NoConn:
    def cursor(self):
        raise AssertionError("no DB access expected")

    def rollback(self):
        pass

    def commit(self):
        pass


class _Cur:
    def __init__(self, log, row):
        self.log, self.row, self.rowcount = log, row, 1

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, row=None):
        self.log, self.row = [], row

    def cursor(self):
        return _Cur(self.log, self.row)

    def commit(self):
        pass

    def rollback(self):
        pass


def test_pkce_challenge_matches_rfc_7636():
    assert app_auth.challenge_of("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == \
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_start_payload_needs_a_43_char_challenge():
    ok = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert app_auth.parse_start("al_" + ok) == ok
    assert len("al_" + ok) <= 64
    for bad in ("al_", "al_short", "ref_" + ok, "al_" + ok + "x", "al_" + ok[:-1] + "!"):
        assert app_auth.parse_start(bad) is None


def test_bad_code_or_verifier_never_touches_the_db():
    assert app_auth.exchange(_NoConn(), "bad code!", "v" * 43) is None
    assert app_auth.exchange(_NoConn(), "c" * 43, "short") is None
    assert app_auth.user_for_token(_NoConn(), "not a token!") is None


def test_wrong_verifier_burns_the_code(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_login=on")
    conn = _Conn(row=(5, app_auth.challenge_of("v" * 43)))
    assert app_auth.exchange(conn, "c" * 43, "w" * 43) is None
    sql = conn.log[0][0]
    assert sql.startswith("UPDATE app_login_codes SET used_at = now()")
    assert "used_at IS NULL" in sql and "INTERVAL '5 minutes'" in sql
    assert not any("app_tokens" in s for s, _ in conn.log)          # no token issued


def test_right_verifier_issues_a_hashed_token(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_login=on")
    conn = _Conn(row=(5, app_auth.challenge_of("v" * 43)))
    user_id, token, _ = app_auth.exchange(conn, "c" * 43, "v" * 43, "iPhone 17")
    assert user_id == 5
    insert = [p for s, p in conn.log if s.startswith("INSERT INTO app_tokens")][0]
    assert token not in insert and insert[0] == app_auth._hash(token)   # only the hash is stored
    assert conn.log[0][1] == (app_auth._hash("c" * 43),)


def test_login_flag_off_issues_no_token(monkeypatch):
    monkeypatch.setenv("FEATURES", "app_login=off")
    conn = _Conn(row=(5, app_auth.challenge_of("v" * 43)))
    assert app_auth.exchange(conn, "c" * 43, "v" * 43) is None


def test_bearer_calls_are_gated_by_app_login_not_app_ui(monkeypatch):
    monkeypatch.setattr("lib.database.get_profile", lambda conn, uid: {"user_id": uid, "lang": "uk"})
    body = {"action": "water_add", "ml": 0}            # answers 400 before any DB access
    monkeypatch.setenv("FEATURES", "app_ui=off,app_login=on")
    assert app_api.handle(_NoConn(), {"id": 5}, body, via="bearer")[0] == 400
    assert app_api.handle(_NoConn(), {"id": 5}, body)[0] == 403
    monkeypatch.setenv("FEATURES", "app_ui=on,app_login=off")
    assert app_api.handle(_NoConn(), {"id": 5}, body, via="bearer")[0] == 403


def test_login_link_is_not_a_signup_source_and_comes_before_start():
    src = inspect.getsource(__import__("api.webhook", fromlist=["x"]))
    assert "if source.startswith((_app_auth.START_PREFIX, _app_auth.LINK_PREFIX)):" in src
    i_login = src.index("app_login_handlers.handle_login_start(")
    assert i_login < src.index("privacy_handlers.on_message(conn, chat_id, user_id, text, profile)")
    assert i_login < src.index("            handle_start(\n")


def test_app_tables_are_deleted_with_the_user():
    from lib import privacy
    assert privacy.USER_TABLES["app_tokens"] == "user_id"
    assert privacy.USER_TABLES["app_login_codes"] == "user_id"
    assert "app_auth_attempts" in privacy.NON_USER_TABLES


def test_fallback_page_has_no_script_and_escapes():
    from api import app_login
    good = "Z" * 43
    body = app_login.page(good, "uk-UA,uk;q=0.9")
    assert f'href="kuswise://app-login?c={good}"' in body and "<script" not in body
    assert 'lang="uk"' in body
    bad = app_login.page('"><script>alert(1)</script>', "en")
    assert "<script>" not in bad and "kuswise://" not in bad


def test_aasa_comes_from_the_env(monkeypatch):
    from api import app_login
    monkeypatch.delenv("APPLE_APP_IDS", raising=False)
    assert app_login.aasa() is None
    monkeypatch.setenv("APPLE_APP_IDS", "ABCDE12345.app.kuswise.ios")
    d = app_login.aasa()["applinks"]["details"][0]
    assert d["appIDs"] == ["ABCDE12345.app.kuswise.ios"]
    assert d["components"] == [{"/": "/app-login", "?": {"c": "?*"}}]


@pytest.mark.parametrize("header,expected", [
    ("Bearer abc", ("bearer", "abc")), ("tma x=1", ("tma", "x=1")), ("", ("", "")),
])
def test_parse_auth(header, expected):
    from api import app as app_http
    assert app_http.parse_auth(header) == expected


def test_anonymous_requests_get_a_tiny_body_limit():
    from api import app as app_http
    assert app_http.MAX_ANON_BODY <= 4096 < app_http.MAX_BODY


def test_token_user_carries_the_telegram_first_name():
    # The app's `me` needs a name on iPhone too; it lives in `users`, not in
    # user_profiles. Without it the app showed its demo name instead.
    from datetime import datetime, timezone
    conn = _Conn(row=(7, datetime.now(timezone.utc), "Raudar"))
    user = app_auth.user_for_token(conn, "t" * 43)
    assert user == {"id": 7, "login_hash": app_auth._hash("t" * 43), "first_name": "Raudar"}
    assert "LEFT JOIN users u" in conn.log[0][0]

