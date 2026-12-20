"""Readiness checks for the staging preview. No user records or secret values."""
from http.server import BaseHTTPRequestHandler
import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlsplit

HOST = "kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app"
BOT = "food_djini_bot"


def authorized(headers):
    stamp = headers.get("X-QA-Time", "")
    key = os.getenv("WEBHOOK_SECRET", "")
    if not key or not stamp.isascii() or not stamp.isdecimal() or len(stamp) != 10:
        return False
    if abs(time.time() - int(stamp)) > 120:
        return False
    expected = hmac.new(key.encode(), ("qa:readiness:" + stamp).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), headers.get("X-QA-Proof", "").encode())


def check():
    import httpx
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    env = os.environ
    result = dict(preview=env.get("VERCEL_ENV") == "preview",
                  staging=env.get("VERCEL_GIT_COMMIT_REF") == "staging",
                  branch_alias=env.get("VERCEL_BRANCH_URL") == HOST,
                  expected_bot=env.get("TELEGRAM_BOT_USERNAME", "").strip("@") == BOT,
                  queue_target=urlsplit(env.get("SCHEDULER_WAKE_URL", "")).hostname == HOST,
                  queue_keys=all(env.get(k) for k in ("QSTASH_TOKEN","QSTASH_CURRENT_SIGNING_KEY",
                                                       "QSTASH_NEXT_SIGNING_KEY")),
                  testers_configured=bool(env.get("FEATURE_TESTERS")),
                  admin_configured=bool(env.get("ADMIN_NOTIFY_CHAT_ID")),
                  fallback_configured=bool(env.get("POSTGRES_URL")))
    if not result["preview"] or not result["staging"]:
        return result
    if result["expected_bot"] and env.get("TELEGRAM_BOT_TOKEN"):
        try:
            base = "https://api.telegram.org/bot" + env["TELEGRAM_BOT_TOKEN"]
            with httpx.Client(timeout=5, trust_env=False) as client:
                def tg(method):
                    return client.get(base + "/" + method).json().get("result") or {}
                result["bot_verified"] = tg("getMe").get("username") == BOT
                if result["bot_verified"]:
                    hook = tg("getWebhookInfo")
                    result.update(webhook=hook.get("url") == "https://" + HOST + "/api/webhook",
                                  pending=hook.get("pending_update_count", 0),
                                  menu=urlsplit(tg("getChatMenuButton").get("web_app", {}).get("url","")).hostname == HOST)
        except Exception:
            result["telegram_error"] = True
    try:
        dsn = env.get("DATABASE_URL","")
        cfg = conninfo_to_dict(dsn)
        host = cfg.get("host","")
        result["db_name"] = cfg.get("dbname") == "kuswise_staging"
        result["neon"] = (host.endswith(".neon.tech") and host.startswith("ep-")
                          and not host.startswith("ep-autumn-wind") and "," not in host
                          and not cfg.get("hostaddr") and not cfg.get("service"))
        if result["db_name"] and result["neon"]:
            try:
                with psycopg.connect(dsn, connect_timeout=5,
                                     options="-c default_transaction_read_only=on -c statement_timeout=450") as test:
                    result["checkout_options"] = test.execute("SHOW transaction_read_only").fetchone()[0] == "on"
            except psycopg.Error as ex:
                result["checkout_options"] = False
                result["pool_option_error"] = any(t in str(ex).lower() for t in ("startup parameter", "unsupported", "options"))
            with psycopg.connect(dsn, connect_timeout=10) as c:
                c.execute("SET TRANSACTION READ ONLY")
                c.execute("SET LOCAL statement_timeout='5s'")
                result["db_verified"] = c.execute("SELECT current_database()='kuswise_staging', "
                                        "current_setting('transaction_read_only')='on'").fetchone() == (True, True)
                result["has_schema"] = c.execute("SELECT to_regclass('schema_meta') IS NOT NULL").fetchone()[0]
                result["profile_schema"] = c.execute("SELECT EXISTS(SELECT 1 FROM information_schema.columns "
                                             "WHERE table_name='user_profiles' AND column_name='activity_level')").fetchone()[0]
    except Exception as error:
        result["db_error"] = type(error).__name__
        for label, token in (("timeout", "timeout"), ("password", "authentication failed"),
                             ("not_found", "does not exist"), ("dns", "translate host"),
                             ("disabled", "disabled"), ("limit", "quota"), ("ssl", "ssl")):
            if token in str(error).lower():
                result["db_" + label] = True
    return result


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if os.getenv("VERCEL_ENV") != "preview" or not authorized(self.headers):
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(check()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
