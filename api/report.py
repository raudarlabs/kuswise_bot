"""Read-only report page for a trainer or a doctor (stream I, N7).

``GET /api/report?t=<token>``            — the report (HTML)
``GET /api/report?t=<token>&format=pdf`` — downloadable PDF
``GET /api/report?t=<token>&photo=<id>`` — one dish photo (Premium reports)

The token is the only credential: it resolves to one ``report_links`` row
(``lib.reports.resolve``), and every query takes the user id from that
row. Unknown, revoked and expired tokens get the same 404 page. Behind the
``insights`` flag for the link's owner: switching the flag off closes every
link at once.
"""
from __future__ import annotations

import os
import secrets
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

_THIS = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_THIS)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib import flags
from lib import reports
from lib.database import get_conn, init_db
from lib.log import error, http_handler, setup_sentry

setup_sentry("report")

MAX_PHOTO_BYTES = 5 * 1024 * 1024


def _headers(handler, status: int, ctype: str, size: int = 0) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Cache-Control", "no-store, private")
    handler.send_header("X-Robots-Tag", "noindex, nofollow")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    if ctype == "application/pdf":
        handler.send_header("Content-Disposition", 'attachment; filename="KusWise-report.pdf"')
        handler.send_header("Content-Length", str(size))
    handler.send_header(
        "Content-Security-Policy",
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; script-src 'none'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    )
    handler.end_headers()


def open_report(conn, token: str | None, photo: str | None = None,
                nonce: str = "", *, pdf: bool = False) -> tuple[int, str, bytes]:
    """(status, content type, body) for one request. Free of HTTP so tests
    can call it with a fake connection."""
    link = reports.resolve(conn, token)
    if link is None or not flags.is_enabled("insights", link["user_id"]):
        return 404, "text/html; charset=utf-8", reports.not_found_html().encode()
    if photo is not None:
        return _photo(conn, link, photo)
    report = reports.build_report(conn, link)
    if pdf:
        from lib.report_pdf import render_pdf
        return 200, "application/pdf", render_pdf(report)
    return 200, "text/html; charset=utf-8", reports.render_html(report, token or "", nonce).encode()


class handler(BaseHTTPRequestHandler):
    @http_handler("report")
    def do_GET(self):
        qs = parse_qs(urlsplit(self.path).query)
        token = (qs.get("t") or [""])[0]
        photo = (qs.get("photo") or [None])[0]
        if not reports.valid_token_format(token):
            _headers(self, 404, "text/html; charset=utf-8")
            self.wfile.write(reports.not_found_html().encode())
            return
        conn = None
        nonce = secrets.token_urlsafe(16)
        try:
            conn = get_conn()
            init_db(conn)
            status, ctype, body = open_report(conn, token, photo, nonce, pdf=qs.get("format") == ["pdf"])
        except Exception as exc:
            error("report_page_failed", exc=exc)
            status, ctype, body = 500, "text/plain", b"error"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        _headers(self, status, ctype, len(body))
        self.wfile.write(body)


def _photo(conn, link: dict, photo: str) -> tuple[int, str, bytes]:
    from lib import summary
    from lib.telegram_helpers import get_file_bytes
    if not photo.isdigit() or not summary.full_access(conn, int(link["user_id"])):
        return 404, "text/plain", b"not found"
    file_id = reports.photo_file_id(conn, link, int(photo))
    if not file_id:
        return 404, "text/plain", b"not found"
    try:
        return 200, "image/jpeg", get_file_bytes(file_id, max_bytes=MAX_PHOTO_BYTES)
    except Exception:
        return 404, "text/plain", b"not found"
