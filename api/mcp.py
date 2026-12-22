"""KusWise preview: stateless Streamable HTTP, pre-registered OAuth public clients."""

from __future__ import annotations

import html
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import app_auth, database, mcp_auth as auth, mcp_tools, stage_qa  # noqa: E402


def fields(text):
    parsed = parse_qs(text, keep_blank_values=True, max_num_fields=24, errors="strict")
    if any(len(values) != 1 for values in parsed.values()):
        raise ValueError
    return {k: v[0] for k, v in parsed.items()}


def consent(params):
    name = auth.CLIENTS[params["client_id"]][0]
    hidden = "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(params[k])}">'
        for k in (
            "client_id",
            "redirect_uri",
            "state",
            "code_challenge",
            "code_challenge_method",
            "resource",
            "scope",
            "response_type",
        )
        if k in params
    )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>KusWise QA · {name}</title><style>
body{{color:#faf4ed;background:#121315;font:17px/1.5 system-ui;max-width:460px;margin:6vh auto;padding:22px}}
strong{{color:#ffb362}}h1{{line-height:1.12}}input,button{{background:#242528;padding:15px;
color:inherit;font:inherit;width:100%;box-sizing:border-box;border-radius:18px;border:1px solid #59554f}}
button{{color:#281907;background:#ffb362;border:none;font-weight:600;margin-top:16px}}
button+button{{color:#f4e3cb;background:none}}</style>
<strong>kuswise. · QA</strong><h1>Connect {name}?</h1>
<p>For one hour {name} can read up to 30 days of your logged calories, macros and water,
including totals by meal. No photos, food descriptions, chats, weight or health notes.
It cannot change your diary.</p>
<p>Only continue if you started this in your own {name} account. Never send a code in chat.
In KusWise QA open Profile → Account &amp; data → AI assistants → {name}.</p>
<form method="post" action="/api/mcp?op=authorize">{hidden}
<label>One-time code<input required name="pair" maxlength="20" autocomplete="off"
autocapitalize="none" spellcheck="false"></label>
<button name="decision" value="allow">Allow {name} for one hour</button>
<button formnovalidate name="decision" value="deny">Cancel</button></form></html>"""


class handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # No URL parameters, credentials or diary data in handler logs.

    def send(self, status, value=None, **headers):
        page = isinstance(value, str)
        raw = (
            b""
            if value is None
            else (value if page else json.dumps(value, allow_nan=False)).encode()
        )
        self.send_response(status)
        self.send_header(
            "Content-Type",
            ("text/html" if page else "application/json") + "; charset=utf-8",
        )
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'",
        )
        # Under no-referrer a browser posts the consent form with "Origin: null",
        # which do_POST refuses. Same-origin still tells other sites nothing.
        self.send_header("Referrer-Policy", "same-origin" if page else "no-referrer")
        for key, val in headers.items():
            self.send_header(key.replace("_", "-"), val)
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def unauthorized(self):
        url = auth.ISSUER + "/.well-known/oauth-protected-resource/api/mcp"
        self.send(
            401,
            {"error": "invalid_token"},
            WWW_Authenticate=f'Bearer resource_metadata="{url}", scope="{auth.SCOPE}"',
        )

    def do_GET(self):
        if not stage_qa.active():
            return self.send(404)
        try:
            query = fields(urlsplit(self.path).query)
        except ValueError:
            return self.send(400)
        op = query.pop("op", "")
        if op == "protected":
            return self.send(200, auth.PROTECTED)
        if op == "issuer":
            return self.send(200, auth.METADATA)
        if op == "authorize":
            if not auth.authorization_valid(query):
                return self.send(400, {"error": "invalid_request"})
            return self.send(200, consent(query))
        self.send(405, Allow="POST")

    def do_POST(self):
        if not stage_qa.active():
            return self.send(404)
        try:
            op = fields(urlsplit(self.path).query).get("op", "")
            size = int(self.headers.get("Content-Length", "-1"))
            if not 0 < size <= 32768:
                return self.send(413)
            origin = self.headers.get("Origin")
            allowed = (
                (auth.ISSUER,)
                if op == "authorize"
                else (auth.ISSUER, "https://claude.ai", "https://chatgpt.com")
            )
            if (origin or op == "authorize") and origin not in allowed:
                return self.send(403)
            raw = self.rfile.read(size).decode()
            if op in ("authorize", "token", "revoke"):
                if (
                    self.headers.get_content_type()
                    != "application/x-www-form-urlencoded"
                ):
                    return self.send(415)
                return self.oauth(op, fields(raw))
            if op or self.headers.get_content_type() != "application/json":
                return self.send(415)
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not token.startswith("kwm_"):
                return self.unauthorized()
            with database.get_conn() as conn:
                principal = auth.owner(conn, token)
                if not principal:
                    return self.unauthorized()
                if (
                    self.headers.get("MCP-Protocol-Version", mcp_tools.VERSIONS[0])
                    not in mcp_tools.VERSIONS
                ):
                    return self.send(400)
                try:
                    request = json.loads(raw)
                except json.JSONDecodeError:
                    return self.send(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        },
                    )
                result = mcp_tools.rpc(conn, principal, request)
            return self.send(202 if result is None else 200, result)
        except (ValueError, RecursionError):
            return self.send(400, {"error": "invalid_request"})
        except Exception:
            return self.send(503, {"error": "temporarily_unavailable"})

    def oauth(self, op, form):
        if op == "authorize" and not auth.authorization_valid(form):
            return self.send(400, {"error": "invalid_request"})
        with database.get_conn() as conn:
            if op == "revoke":
                conn.execute(
                    "DELETE FROM mcp_grants WHERE secret_hash=%s AND phase='access'",
                    (auth.digest(form.get("token", "")),),
                )
                return self.send(200)
            if op == "token":
                token = auth.exchange(conn, form)
                return (
                    self.send(200, token)
                    if token
                    else self.send(400, {"error": "invalid_grant"})
                )
            response = {"state": form["state"], "iss": auth.ISSUER}
            if form.get("decision") == "deny":
                response["error"] = "access_denied"
            elif form.get("decision") == "allow":
                key = (
                    "mcp:" + self.headers.get("x-real-ip", self.client_address[0])[:64]
                )
                if not app_auth.allow_attempt(conn, key):
                    return self.send(429, {"error": "slow_down"})
                code = auth.approve(conn, form, form.get("pair", "").strip().lower())
                if not code:
                    return self.send(
                        400,
                        "Code invalid or expired. Go back and use a new KusWise code.",
                    )
                response["code"] = code
            else:
                return self.send(400)
            return self.send(
                303, Location=form["redirect_uri"] + "?" + urlencode(response)
            )
