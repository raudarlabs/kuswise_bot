"""POST /api/app — the JSON API of the KusWise app (iPhone and Telegram).

Authentication: ``Authorization: tma <initData>`` (Telegram Mini App, checked
like the dashboard via lib/initdata.py) or ``Authorization: Bearer <token>``
(the iPhone app, after logging in through the bot: lib/app_auth.py). The one
unauthenticated actions are ``auth_exchange`` (login code + PKCE verifier ->
token) and ``auth_apple`` (Sign in with Apple, lib/apple_login.py), both
rate-limited per IP; ``auth_logout`` ends a Bearer session.
Body: JSON ``{"action": "...", ...}``. All logic is in lib/app_api.py and
lib/app_auth.py; this file only does HTTP.
"""
from __future__ import annotations

import json
import os
import time
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import app_api, app_auth  # noqa: E402
from lib.database import get_conn, init_db  # noqa: E402
from lib.initdata import verify_init_data  # noqa: E402
from lib.log import error, info, setup_sentry  # noqa: E402

setup_sentry("app")

# A meal photo travels as base64 inside the JSON (app_api.PHOTO_MAX_BYTES =
# 3 MiB -> ~4 MiB of text); Vercel refuses request bodies over 4.5 MB.
MAX_BODY = 4_400_000
# Without an Authorization header only the sign-in actions are possible:
# a small body (an Apple identity token is ~1 KB).
MAX_ANON_BODY = 4096
ANON_ACTIONS = ("auth_exchange", "auth_apple")

_HEADERS = (
    ("Content-Type", "application/json; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Strict-Transport-Security", "max-age=63072000; includeSubDomains"),
    ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"),
)


def parse_auth(header: str) -> tuple[str, str]:
    """``Authorization`` -> (scheme in lower case, value)."""
    scheme, _, value = (header or "").strip().partition(" ")
    return scheme.lower(), value.strip()


def user_from_auth(header: str) -> dict | None:
    """``tma <initData>`` → the verified Telegram user, else None."""
    scheme, value = parse_auth(header)
    if scheme != "tma" or not value:
        return None
    return verify_init_data(value)


def client_ip(headers) -> str:
    ip = (headers.get("x-real-ip") or "").strip()
    if not ip:
        ip = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return ip[:64] or "unknown"


def _exchange(conn, headers, body: dict) -> tuple[int, dict]:
    if not app_auth.allow_attempt(conn, client_ip(headers)):
        return 429, {"ok": False, "error": "too_many_requests"}
    got = app_auth.exchange(conn, str(body.get("code") or ""), str(body.get("verifier") or ""),
                            str(body.get("device") or ""))
    if got is None:
        return 401, {"ok": False, "error": "unauthorized"}
    user_id, token, expires = got
    from lib.handlers import app_login
    app_login.notify_login(conn, user_id, str(body.get("device") or ""))
    return 200, {"token": token, "expires_at": expires.isoformat()}


def _apple(conn, headers, body: dict) -> tuple[int, dict]:
    """Sign in with Apple (lib/apple_login.py): log in to the account of
    this Apple ID, or create an app-only one."""
    from lib import apple_login
    from lib.identity import is_app_only
    if apple_login.mode() == "off":
        return 403, {"ok": False, "error": "unavailable"}
    if not app_auth.allow_attempt(conn, client_ip(headers)):
        return 429, {"ok": False, "error": "too_many_requests"}
    claims = apple_login.verify_identity_token(body.get("identity_token"), body.get("nonce"))
    if claims is None:
        return 401, {"ok": False, "error": "unauthorized"}
    known = apple_login.user_for_sub(conn, claims["sub"])
    if not apple_login.enabled_for(known):
        return 403, {"ok": False, "error": "unavailable"}
    if known is not None and not is_app_only(known) and not app_auth.enabled(known):
        return 403, {"ok": False, "error": "unavailable"}
    lang = body.get("lang") if body.get("lang") in ("uk", "en") else "uk"
    tz = body.get("timezone") if isinstance(body.get("timezone"), str) else None
    if tz:
        from lib.datehelpers import is_valid_tz
        tz = tz if is_valid_tz(tz) else None
    user_id, created = apple_login.sign_in(conn, claims, apple_login.clean_name(body.get("first_name")),
                                           lang, tz)
    device = str(body.get("device") or "")
    token, expires = app_auth.issue_token(conn, user_id, device)
    if not is_app_only(user_id):
        from lib.handlers import app_login
        app_login.notify_login(conn, user_id, device)
    return 200, {"token": token, "expires_at": expires.isoformat(), "created": created}


def _trace(action: str, status: int, started: float, scheme: str, payload: dict) -> None:
    """Staging only: one line per call (action, status, ms; no user), so a
    client stuck in a loop shows which action it repeats."""
    if os.environ.get("VERCEL_ENV") != "preview":
        return
    # Never log arbitrary client-provided strings, Telegram IDs, or token material.
    action_name = action if action in app_api.ACTIONS or action in ANON_ACTIONS else "other"
    reason = payload.get("error")
    info("app_call", action=action_name, status=status,
         auth=scheme if scheme in ("bearer", "tma") else "none",
         result=reason if reason in ("unavailable", "unauthorized", "age_required", "premium_required",
                                    "internal", "bad_request", "too_many_requests") else "other" if status >= 400 else "ok",
         ms=int((time.monotonic() - started) * 1000))


def _attach_invite(conn, user, verified_init_data):
    """Only accept start_param from a verified Telegram launch, never a URL tab."""
    from urllib.parse import parse_qs
    from lib import database, referrals
    try:
        start = parse_qs(verified_init_data).get("start_param", [""])[0]
        if referrals.parse_code(start):
            uid = int(user["id"])
            referrals.attach(conn, uid, start, database.get_profile(conn, uid), via="miniapp")
    except Exception as exc:
        conn.rollback()
        error("app_invite_failed", exc=exc)


def _touch(conn, user: dict) -> None:
    """Using the app counts as activity for the notification gate."""
    from lib import notify
    try:
        notify.touch_active(conn, int(user["id"]))
    except Exception:
        pass


class handler(BaseHTTPRequestHandler):
    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        for k, v in _HEADERS:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(405, {"ok": False, "error": "bad_request"})

    def do_POST(self):
        scheme, value = parse_auth(self.headers.get("Authorization", ""))
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        limit = MAX_BODY if scheme in ("tma", "bearer") and value else MAX_ANON_BODY
        if length <= 0 or length > limit:
            if limit == MAX_ANON_BODY and length > limit:
                self._send(401, {"ok": False, "error": "unauthorized"})
            else:
                self._send(400, {"ok": False, "error": "bad_request"})
            return
        user = None
        if scheme == "tma":
            user = user_from_auth(self.headers.get("Authorization", ""))
            if user is None:
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except Exception:
            self._send(400, {"ok": False, "error": "bad_request"})
            return
        action = str(body.get("action") or "")
        if user is None and not (scheme == "bearer" and value) and action not in ANON_ACTIONS:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            conn = get_conn()
        except Exception as exc:
            error("app_api_db_failed", exc=exc)
            self._send(500, {"ok": False, "error": "internal"})
            return
        started = time.monotonic()
        try:
            init_db(conn)
            status, payload = self._run(conn, scheme, value, user, action, body)
            if scheme == "tma" and action == "me" and status == 200 and user:
                from lib import ui_sync
                _attach_invite(conn, user, value)
                ui_sync.finish(conn, miniapp_uid=int(user["id"]))
        except Exception as exc:
            error("app_api_failed", exc=exc)
            status, payload = 500, {"ok": False, "error": "internal"}
        finally:
            try:
                conn.close()
            except Exception:
                pass
        _trace(action, status, started, scheme, payload)
        self._send(status, payload)

    def _run(self, conn, scheme: str, value: str, user: dict | None, action: str,
             body: dict) -> tuple[int, dict]:
        if action == "auth_exchange":
            return _exchange(conn, self.headers, body)
        if action == "auth_apple":
            return _apple(conn, self.headers, body)
        if scheme == "bearer":
            if action == "auth_logout":
                app_auth.logout(conn, value)
                return 200, {"ok": True}
            user = app_auth.user_for_token(conn, value)
            if user is None:
                return 401, {"ok": False, "error": "unauthorized"}
            _touch(conn, user)
            return app_api.handle(conn, user, body, via="bearer")
        if user is None:
            return 401, {"ok": False, "error": "unauthorized"}
        if action == "auth_logout":
            return 400, {"ok": False, "error": "bad_request"}
        _touch(conn, user)
        return app_api.handle(conn, user, body)
