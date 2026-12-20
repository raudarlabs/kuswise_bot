"""App Store Server Notifications V2. Only the isolated sandbox is supported."""
import json
from http.server import BaseHTTPRequestHandler
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib import storekit  # noqa: E402
from lib.database import get_conn, init_db  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if os.getenv("KUSWISE_APPLE_SANDBOX") != "1" or os.getenv("VERCEL_ENV") == "production":
            return self.respond(404)
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 98304:
                return self.respond(413)
            payload = json.loads(self.rfile.read(length))["signedPayload"]
        except (ValueError, TypeError, KeyError):
            return self.respond(400)
        try:
            with get_conn() as conn:
                if not storekit.enabled(conn):
                    return self.respond(404)
                init_db(conn)
                status = storekit.notification(conn, payload)
        except storekit.InvalidReceipt:
            status = 400
        except Exception:
            status = 503
        self.respond(status)

    def respond(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()
