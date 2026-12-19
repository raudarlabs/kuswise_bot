"""Operator-only, bounded migration of Telegram menu buttons. Never sends messages.

POST with the deployment cron credential. Preview uses a separate expiring
credential. All URLs and chat IDs come from this deployment, never the caller.
"""
from __future__ import annotations

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from lib import cronkit, database, flags, telegram_helpers as tg  # noqa: E402

BATCH = 30


def target(headers):
    env = os.getenv("VERCEL_ENV")
    if env == "production" and cronkit.authorized(headers):
        return "kuswise_bot"
    if env == "preview" and os.getenv("VERCEL_GIT_COMMIT_REF") == "staging":
        secret = os.getenv("STAGING_MENU_SYNC", "")
        expiry, _, key = secret.partition(".")
        if expiry.isdigit() and int(expiry) > time.time() and key and cronkit.authorized(headers, key):
            return "food_djini_bot"
    return None


def ensure_menu(uid, lang):
    """Check the Telegram result, including the actual URL after updating."""
    params = {} if uid is None else {"chat_id": uid}
    url = tg._dashboard_url(lang, uid)
    def failure(step, response):
        if uid is not None:
            return "failed"
        return {"step": step, "code": response.get("error_code"), "error": response.get("description", "")[:100]}

    def current():
        return tg._call("getChatMenuButton", json=params, timeout=5 if uid is None else 2)

    def address(result):
        return result.get("result", {}).get("web_app", {}).get("url", "")

    before = current()
    if not before.get("ok"):
        return failure("get", before)
    if address(before) == url:
        return "current"
    result = tg.set_chat_menu_button(uid, lang, timeout=5 if uid is None else 2)
    if not result.get("ok"):
        return failure("set", result)
    after = current()
    if uid is None and address(after) != url:
        time.sleep(1)
        after = current()
    if not after.get("ok"):
        return failure("verify", after)
    if address(after) == url:
        return "updated"
    if uid is None:
        actual = urlsplit(address(after))
        return {"step": "verify", "type": after.get("result", {}).get("type"),
                "host": actual.hostname, "path": actual.path}
    return "failed"


def refresh(bot, offset):
    expected = ("kuswise-bot.vercel.app" if bot == "kuswise_bot"
                else "kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app")
    if flags.mode("app_ui") != "on" or tg._resolve_host() != expected:
        return 409, {"error": "deployment_config", "app_ui": flags.mode("app_ui"),
                     "host_matches": tg._resolve_host() == expected}
    if tg._call("getMe", timeout=4).get("result", {}).get("username", "").lower() != bot:
        return 409, {"error": "bot_mismatch"}
    conn = database.get_conn()
    try:
        database.init_db(conn)
        with conn.cursor() as cur:
            cur.execute("""SELECT user_id,lang FROM user_profiles
                           WHERE user_id > 0 AND blocked_at IS NULL
                           ORDER BY user_id LIMIT %s OFFSET %s""", (BATCH + 1, offset))
            rows = cur.fetchall()
    finally:
        conn.close()
    counts = {"updated": 0, "current": 0, "failed": 0}
    default = ensure_menu(None, "en") if offset == 0 else "checked"
    for uid, lang in rows[:BATCH]:
        counts[ensure_menu(uid, "uk" if lang == "uk" else "en")] += 1
        time.sleep(0.12)
    return 200, {"bot": bot, "default": default, **counts,
                 "next": offset + BATCH if len(rows) > BATCH else None,
                 "ui_sync": flags.mode("ui_sync")}


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        bot = target(self.headers)
        if not bot:
            self.send_error(403)
            return
        offset = parse_qs(urlsplit(self.path).query).get("offset", ["0"])[0]
        if not offset.isdecimal() or len(offset) > 8:
            self.send_error(400)
            return
        try:
            status, result = refresh(bot, int(offset))
        except Exception:
            status, result = 500, {"error": "menu_refresh_failed"}
        data = json.dumps(result).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
