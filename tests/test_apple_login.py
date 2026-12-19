"""Sign in with Apple (lib/apple_login.py), app-only accounts (lib/identity.py)."""
from __future__ import annotations

import base64
import json

import pytest

from lib import apple_login, identity
from tests import apple_fake

NONCE = "a" * 64


def _verify(tok, nonce=NONCE):
    return apple_login.verify_identity_token(tok, nonce, key_lookup=apple_fake.lookup)


def test_a_good_token_passes():
    claims = _verify(apple_fake.token("001.abc", NONCE))
    assert claims == {"sub": "001.abc", "email": "x@privaterelay.appleid.com"}


@pytest.mark.parametrize("kw", [{"aud": "com.other.app"}, {"exp_in": -3600}, {"iss": "https://evil"},
                                {"kid": "unknown"}, {"alg": "none"}])
def test_bad_claims_fail(kw):
    assert _verify(apple_fake.token("001.abc", NONCE, **kw)) is None


def test_wrong_nonce_fails():
    assert _verify(apple_fake.token("001.abc", NONCE), nonce="b" * 64) is None
    assert _verify(apple_fake.token("001.abc", NONCE), nonce="short") is None


def test_a_changed_payload_fails():
    tok = apple_fake.token("001.abc", NONCE)
    h, p, s = tok.split(".")
    claims = json.loads(base64.urlsafe_b64decode(p + "=="))
    claims["sub"] = "002.evil"
    p2 = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    assert _verify(f"{h}.{p2}.{s}") is None
    assert _verify(f"{h}.{p}.{s[:-4]}AAAA") is None
    assert _verify("not.a.jwt") is None and _verify(None) is None and _verify("x" * 5000) is None


def test_small_keys_are_refused():
    n, e, d = apple_fake.key(1024)
    msg = b"m"
    assert not apple_login.rsa_verify_sha256(n, e, msg, apple_fake.sign(n, d, msg))
    n, e, d = apple_fake.key()
    assert apple_login.rsa_verify_sha256(n, e, msg, apple_fake.sign(n, d, msg))


def test_bundle_ids_from_env(monkeypatch):
    monkeypatch.setenv("APPLE_BUNDLE_IDS", "a.b.c, app.kuswise.dev")
    assert _verify(apple_fake.token("s", NONCE, aud="app.kuswise.dev"))
    assert _verify(apple_fake.token("s", NONCE)) is None


def test_app_only_ids():
    first = identity.APP_ONLY_MAX - 1
    assert identity.is_app_only(first) and identity.is_app_only(str(first))
    assert not identity.is_app_only(identity.APP_ONLY_MAX)
    assert not identity.is_app_only(-1001234567890) and not identity.is_app_only(777001)
    assert not identity.is_app_only(None) and not identity.is_app_only(True)
    assert abs(identity.APP_ONLY_MIN) < 2 ** 53     # exact in JavaScript


def test_nothing_is_sent_to_telegram_for_an_app_only_account(monkeypatch):
    from lib import telegram_helpers as tg
    monkeypatch.setattr(tg, "_http", lambda: pytest.fail("no HTTP call"))
    uid = identity.APP_ONLY_MAX - 5
    assert tg.send_message(uid, "hi")["ok"] is True
    assert tg._call("editUserStarSubscription", json={"user_id": uid})["app_only"] is True


def test_cohorts_skip_app_only_accounts_without_a_push_device():
    from lib import cohorts
    assert "up.user_id >= -4503599627370496" in cohorts._USERS_LOCAL
    assert -4503599627370496 == identity.APP_ONLY_MAX


def test_sign_in_is_anonymous_but_small():
    from api import app as app_http
    assert "auth_apple" in app_http.ANON_ACTIONS and app_http.MAX_ANON_BODY <= 4096


def test_link_actions_registered_and_tables_deleted_with_the_user():
    from lib import app_api, privacy
    for a in ("auth_apple_link", "auth_apple_unlink", "auth_telegram_link"):
        assert a in app_api.ACTIONS
    assert privacy.USER_TABLES["apple_identities"] == "user_id"


def test_join_code_prefix():
    from lib import app_auth
    ch = "A" * 43
    assert app_auth.parse_link_start("ak_" + ch) == ch and app_auth.parse_start("ak_" + ch) is None
    assert app_auth.parse_start("al_" + ch) == ch and app_auth.parse_link_start("al_" + ch) is None


def test_goal_from_target_with_a_one_kg_keep_band():
    from lib.app_api import goal_from_target
    assert goal_from_target(72.5, 65) == "lose"
    assert goal_from_target(80, 80.5) == goal_from_target(80, 79.0) == "maintain"
    assert goal_from_target(80, 81.01) == "gain" and goal_from_target(80, 78.99) == "lose"


def test_bad_join_code_is_not_a_401():
    # A 401 on a Bearer call signs the person out of the app.
    import inspect
    from lib import app_api
    src = inspect.getsource(app_api.act_auth_telegram_link)
    assert "err(401" not in src and "apple_login.code_invalid" in src and "reopen_link" in src
