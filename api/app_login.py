"""GET pages of the iPhone app login (lib/app_auth.py). One function, two
URLs (rewrites in vercel.json):

- ``/app-login?c=<code>``: the URL of the bot's "Open KusWise" button. With
  the app installed iOS opens the app straight away (universal link) and this
  page is never shown. Otherwise it is a plain page with a button to
  ``kuswise://app-login?c=<code>``. It reads nothing and sends the code
  nowhere; no script at all.
- ``/.well-known/apple-app-site-association``: the universal-link file. The
  app ids come from ``APPLE_APP_IDS`` (comma-separated ``TEAMID.bundle``);
  unset -> 404.
"""
from __future__ import annotations

import html
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import app_auth  # noqa: E402
from lib import i18n as i18n_mod  # noqa: E402

APP_SCHEME = "kuswise"

_PAGE_HEADERS = (
    ("Content-Type", "text/html; charset=utf-8"),
    ("Cache-Control", "no-store"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Content-Security-Policy",
     "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
     "base-uri 'none'; form-action 'none'"),
)


def aasa() -> dict | None:
    ids = [x.strip() for x in (os.environ.get("APPLE_APP_IDS") or "").split(",") if x.strip()]
    if not ids:
        return None
    return {"applinks": {"details": [{"appIDs": ids,
                                      "components": [{"/": "/app-login", "?": {"c": "?*"}}]}]}}


def page(code: str, accept_language: str = "") -> str:
    lang = i18n_mod.normalize_lang((accept_language or "").split(",")[0].strip())

    def t(key: str) -> str:
        return html.escape(i18n_mod.t(f"app_login.{key}", locale=lang))
    button = ""
    if app_auth.valid_code(code):
        href = html.escape(f"{APP_SCHEME}://app-login?c={code}", quote=True)
        button = f'<a class="btn" href="{href}">{t("page_button")}</a>'
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{t("page_title")}</title>
<style>
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
         background: #141414; color: #f3ead7; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; }}
  main {{ max-width: 360px; padding: 32px 24px; text-align: center; }}
  img {{ width: 120px; height: 120px; }}
  h1 {{ font-size: 24px; margin: 16px 0 8px; }}
  p {{ color: #b9b0a0; line-height: 1.45; }}
  .btn {{ display: block; margin: 24px 0 16px; padding: 16px; border-radius: 999px; background: #d9b97a;
          color: #141414; font-weight: 700; text-decoration: none; }}
  small {{ color: #8a8275; line-height: 1.4; display: block; }}
</style></head>
<body><main>
<img src="/kus-dark.png" alt="">
<h1>{t("page_title")}</h1>
<p>{t("page_text")}</p>
{button}
<small>{t("page_note")}</small>
</main></body></html>"""


class handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, headers) -> None:
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        query = parse_qs(urlsplit(self.path).query)
        if (query.get("page") or [""])[0] == "aasa":
            data = aasa()
            if data is None:
                self._send(404, b"{}", (("Content-Type", "application/json"),))
                return
            self._send(200, json.dumps(data).encode("utf-8"),
                       (("Content-Type", "application/json"), ("Cache-Control", "max-age=3600")))
            return
        code = (query.get("c") or [""])[0]
        body = page(code, self.headers.get("Accept-Language", "")).encode("utf-8")
        self._send(200, body, _PAGE_HEADERS)
