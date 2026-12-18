"""POST /api/app — the JSON API of the KusWise app (iPhone and Telegram).

Authentication: ``Authorization: tma <initData>`` (Telegram Mini App, checked
like the dashboard via lib/initdata.py). The iPhone app's ``Bearer`` login
comes later. Body: JSON ``{"action": "...", ...}``. All logic is in
lib/app_api.py; this file only does HTTP.
"""
from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import app_api  # noqa: E402
from lib.database import get_conn, init_db  # noqa: E402
from lib.initdata import verify_init_data  # noqa: E402
from lib.log import error, setup_sentry  # noqa: E402

setup_sentry("app")

# A meal photo travels as base64 inside the JSON (app_api.PHOTO_MAX_BYTES =
# 3 MiB -> ~4 MiB of text); Vercel refuses request bodies over 4.5 MB.
MAX_BODY = 4_400_000

_HEADERS = (
    ("Content-Type", "application/json; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Strict-Transport-Security", "max-age=63072000; includeSubDomains"),
    ("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"),
)


def user_from_auth(header: str) -> dict | None:
    """``tma <initData>`` → the verified Telegram user, else None."""
    scheme, _, value = (header or "").strip().partition(" ")
    if scheme.lower() != "tma" or not value.strip():
        return None
    return verify_init_data(value.strip())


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
        user = user_from_auth(self.headers.get("Authorization", ""))
        if user is None:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._send(400, {"ok": False, "error": "bad_request"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except Exception:
            self._send(400, {"ok": False, "error": "bad_request"})
            return
        try:
            conn = get_conn()
        except Exception as exc:
            error("app_api_db_failed", exc=exc)
            self._send(500, {"ok": False, "error": "internal"})
            return
        try:
            init_db(conn)
            status, payload = app_api.handle(conn, user, body)
        except Exception as exc:
            error("app_api_failed", exc=exc)
            status, payload = 500, {"ok": False, "error": "internal"}
        finally:
            try:
                conn.close()
            except Exception:
                pass
        self._send(status, payload)
