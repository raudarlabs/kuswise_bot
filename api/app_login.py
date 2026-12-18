"""The universal-link file of the iPhone app login (lib/app_auth.py):
``/.well-known/apple-app-site-association`` (rewrite in vercel.json).

The bot's "Open KusWise" button points to ``https://<host>/app/signin?c=<code>``.
With the app installed iOS opens the app straight away; otherwise /app/ (the
app's web build) shows its own "open the app" page for that route.
The app ids come from ``APPLE_APP_IDS`` (comma-separated ``TEAMID.bundle``);
unset -> 404.
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler

SIGNIN_PATH = "/app/signin"


def aasa() -> dict | None:
    ids = [x.strip() for x in (os.environ.get("APPLE_APP_IDS") or "").split(",") if x.strip()]
    if not ids:
        return None
    return {"applinks": {"details": [{"appIDs": ids,
                                      "components": [{"/": SIGNIN_PATH, "?": {"c": "?*"}}]}]}}


class handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, headers) -> None:
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        data = aasa()
        if data is None:
            self._send(404, b"{}", (("Content-Type", "application/json"),))
            return
        self._send(200, json.dumps(data).encode("utf-8"),
                   (("Content-Type", "application/json"), ("Cache-Control", "max-age=3600")))
