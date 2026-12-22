"""Staging readiness. Signed per-invitation checks return status only, no profile identifiers."""
from http.server import BaseHTTPRequestHandler
import hashlib
import hmac
import json
import os
import time
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from urllib.parse import urlsplit

HOST = "kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app"
BOT = "food_djini_bot"
STAGING_DB = "kuswise_staging"


def authorized(headers, action="readiness"):
    stamp = headers.get("X-QA-Time", "")
    key = os.getenv("WEBHOOK_SECRET", "")
    if not key or not stamp.isascii() or not stamp.isdecimal() or len(stamp) != 10:
        return False
    if abs(time.time() - int(stamp)) > 120:
        return False
    expected = hmac.new(key.encode(), ("qa:" + action + ":" + stamp).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), headers.get("X-QA-Proof", "").encode())


def app_menu(menu):
    url = urlsplit(menu.get("web_app", {}).get("url", ""))
    return menu.get("type") == "web_app" and (url.scheme, url.netloc, url.path) == ("https", HOST, "/app/")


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
                                  menu=app_menu(tg("getChatMenuButton")))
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
            from lib import database, stage_qa, config, flags
            from lib import apple_login
            result["harness"] = stage_qa.active()
            result["apple_login"] = flags.mode("apple_login") == "on"
            result["app_login"] = flags.mode("app_login") == "on"
            result["apple_bundle"] = "app.kuswise.ios" in apple_login.bundle_ids()
            result["legacy_restriction"] = bool(config.ALLOWED_USER_IDS)
            result["ai_configured"] = bool(config.OPENAI_API_KEY and config.OPENAI_MAX_RETRIES == 0)
            from lib import scheduler
            result["meal_queue"] = (stage_qa.active() and scheduler.wake_url() == stage_qa.MEAL_URL
                                    and result["queue_keys"] and scheduler.qstash_enabled())
            result["outbound_locked"] = not any((config.CRON_SECRET, config.ADMIN_NOTIFY_CHAT_ID))
            result["qa_flags"] = all(flags.mode(f) == "on" for f in
                                     ("age_check", "teen_mode", "quota_ledger", "app_ui", "billing"))
            t = time.monotonic()
            with database.get_checkout_conn() as reader:
                result["checkout_readonly"] = reader.execute("SHOW transaction_read_only").fetchone()[0] == "on"
                result["checkout_timeout"] = reader.execute("SHOW statement_timeout").fetchone()[0] == "450ms"
            result["checkout_probe_ms"] = round((time.monotonic() - t) * 1000)
            with psycopg.connect(dsn, connect_timeout=10) as c:
                c.execute("SET TRANSACTION READ ONLY")
                c.execute("SET LOCAL statement_timeout='5s'")
                result["db_verified"] = c.execute("SELECT current_database()='kuswise_staging', "
                                        "current_setting('transaction_read_only')='on'").fetchone() == (True, True)
                result["has_schema"] = c.execute("SELECT to_regclass('schema_meta') IS NOT NULL").fetchone()[0]
                result["schema_current"] = bool(c.execute("SELECT 1 FROM schema_meta WHERE key='schema_version' "
                                                          "AND value=%s", (database.SCHEMA_VERSION,)).fetchone())
                from lib import food_library, off
                result["verified_barcodes"] = sum(
                    code in food_library.catalog() for code in off.VERIFIED_BARCODES.values())
                from lib.open_food import records
                result["open_food"] = {k: len(records(k)) for k in ("off", "usda")}
                result["labels_ready"] = c.execute(
                    "SELECT to_regclass('product_labels') IS NOT NULL AND to_regclass('agreed_products') IS NOT NULL"
                ).fetchone()[0]
                if stage_qa.active() and result["db_verified"] and result["has_schema"]:
                    # Only aggregate counts, no profile identifiers, payloads or meal content.
                    from lib import staging_ai
                    used, waiting = c.execute("SELECT coalesce(sum(coalesce(settled,held)),0), coalesce(sum(held) "
                                              "FILTER (WHERE settled IS NULL),0) FROM qa_ai_calls").fetchone()
                    result["ai_budget_usd"] = {"limit": staging_ai.LIMIT / 1e6, "used": round(int(used) / 1e6, 2),
                                               "unconfirmed": round(int(waiting) / 1e6, 2)}
                    result["history_ready"] = c.execute(
                        "SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' "
                        "AND table_name='meals' AND column_name='history_hidden')").fetchone()[0]
                    from lib import nutrient_details, wellbeing
                    from lib import nutrient_priority
                    result["nutrient_revision"] = 6
                    from lib import dish_estimates
                    result["dish_reference_count"] = sum(k.isdigit() for k in dish_estimates.tables()[1])
                    result["dish_protein_count"] = sum(k.isdigit() and "plant" in row for k,row in dish_estimates.tables()[1].items())
                    result["nutrient_enrichment"] = {k:len(nutrient_details.enrichment(k)) for k in ("off","usda")}
                    if result["schema_current"]:
                        result["nutrient_gaps"] = nutrient_priority.backlog(c)
                    result["nutrient_rows"] = {k: len(nutrient_details.table(k)) for k in ("usda","off")}
                    result["nutrient_sample"] = nutrient_details.scaled("usda","fdc171688",150).get("fiber")
                    result["wellbeing_flags"] = [flags.mode(k) for k in (wellbeing.FLAG, wellbeing.PRIVACY_FLAG)]
                    result["wellbeing_channels"] = c.execute("""
                        SELECT count(*) FILTER (WHERE channel='telegram' AND status='sent'),
                               count(*) FILTER (WHERE channel='push' AND status='pushed'),
                               count(*) FILTER (WHERE status='failed'),
                               count(*) FILTER (WHERE opened_at IS NOT NULL)
                        FROM notify_log WHERE kind='wellbeing' AND reason='staging'
                        AND created_at > now()-interval '24 hours'""").fetchone()
                    result["followups"] = c.execute("""
                        SELECT count(*) FILTER (WHERE status='pending' AND due_at < now()
                            AND payload->>'stage_followup' IS DISTINCT FROM 'true'),
                            count(*) FILTER (WHERE payload->>'stage_followup'='true' AND status='pending'),
                            count(*) FILTER (WHERE status='done'),
                            count(*) FILTER (WHERE status='failed'),
                            count(DISTINCT user_id) FILTER (WHERE status='pending' AND due_at<now()
                                AND payload->>'stage_followup' IS DISTINCT FROM 'true'
                                AND (due_at AT TIME ZONE 'Europe/Kyiv')::date =
                                    (now() AT TIME ZONE 'Europe/Kyiv')::date)
                        FROM scheduled_jobs WHERE kind='wellbeing.ask'
                            AND due_at > now()-interval '24 hours'""").fetchone()
                result["manual_macros_ready"] = c.execute(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' "
                    "AND table_name='user_profiles' AND column_name='manual_macros')"
                ).fetchone()[0]
                result["food_catalog_size"] = len(food_library.catalog())
                result["food_preferences"] = c.execute(
                    "SELECT EXISTS(SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema='public' AND table_name='diary_prefs' "
                    "AND column_name='hidden_food_sets')").fetchone()[0]
                result["qa_access"] = c.execute("SELECT to_regclass('qa_access') IS NOT NULL").fetchone()[0]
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


def enrollment(expiry, status, *, sync=False):
    """Only an independently signed POST can sync the menu of this invitation."""
    from lib import database, stage_qa, billing, flags
    import httpx
    required = ("db_verified", "bot_verified", "webhook", "outbound_locked", "qa_access", "schema_current")
    if (not stage_qa.active() or not all(status.get(k) for k in required)
            or len(expiry) != 10 or not expiry.isascii() or not expiry.isdecimal()):
        return {"checked": False}
    secret = os.environ["WEBHOOK_SECRET"]
    proof = hmac.new(secret.encode(), ("qa:join:" + expiry).encode(), hashlib.sha256).hexdigest()[:32]
    fingerprint = hashlib.sha256(proof.encode()).digest()
    with database.get_conn() as c:
        c.execute("SET TRANSACTION READ ONLY")
        c.execute("SET LOCAL statement_timeout='4s'")
        if c.execute("SELECT current_database()").fetchone()[0] != STAGING_DB:
            return {"checked": False}
        row = c.execute("""SELECT q.user_id, q.valid_until>now(), q.tier='auto',
                              u.user_id IS NOT NULL, p.age IS NOT NULL, p.tg_menu_rev IS NOT NULL, p.lang
                           FROM qa_access q LEFT JOIN users u ON u.user_id=q.user_id
                           LEFT JOIN user_profiles p ON p.user_id=q.user_id
                           WHERE q.invite=%s""", (fingerprint,)).fetchone()
        if not row or not row[1]:
            return {"checked": True, "enrolled": False, "expired_access": bool(row)}
        uid = row[0]
        result = dict(checked=True, enrolled=True, automatic=row[2], started=row[3],
                      age_present=row[4], menu_stamped=row[5],
                      api_admission=flags.is_enabled("app_ui", uid),
                      premium_read=isinstance(billing.premium_status(c, uid).get("active"), bool))
    with httpx.Client(timeout=5, trust_env=False) as client:
        base = "https://api.telegram.org/bot" + os.environ["TELEGRAM_BOT_TOKEN"]
        bot = client.get(base + "/getMe").json().get("result") or {}
        if bot.get("username") != BOT:
            return {"checked": False}
        result["public_bot_id"] = bot.get("id")

        def current_menu():
            menu = client.post(base + "/getChatMenuButton", json={"chat_id": uid}).json().get("result") or {}
            if menu.get("type") == "default":
                return client.get(base + "/getChatMenuButton").json().get("result") or {}
            return menu

        menu = current_menu()
        result["private_menu_read"] = bool(menu)
        if sync and menu and not app_menu(menu) and result["api_admission"] and result["started"]:
            result["sync_ok"] = stage_qa.install_menu(uid, row[6])
            menu = current_menu()
        result["private_menu_correct"] = app_menu(menu)
    return result


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        # Signed preview-only regression check. The exact fixture is pinned:
        # no arbitrary photos, account access, product writes or chat messages.
        if os.getenv("VERCEL_ENV") == "preview" and authorized(self.headers, "label-fixture"):
            from lib import database, product_labels, quotas, stage_qa
            ok = False
            if (stage_qa.active() and stage_qa.verified_bot() and
                    self.headers.get("Content-Length") == "35698"):
                photo = self.rfile.read(35698)
                if hashlib.sha256(photo).hexdigest() == "4fb9d4ec6a1778b1202c9e62ecda9a013826acebcf4815247779b2a732352d1d":
                    with database.get_conn() as c:
                        if (c.execute("SELECT current_database()").fetchone()[0] == STAGING_DB and
                                quotas.consume(c, -9223372036854775800, "label_ocr").allowed):
                            panel = product_labels.draft(product_labels.readable(photo))
                            ok = all(panel[k] == v for k, v in
                                     dict(kcal=65, fat=3, carbs=6, protein=3, unit="ml").items())
            self.send_response(204 if ok else 422)
            self.end_headers()
            return
        if self.headers.get("X-QA-Invite-Expiry"):
            return self._report(sync=True)
        if os.getenv("VERCEL_ENV") == "preview" and authorized(self.headers, "arm-meals"):
            from lib import scheduler
            from datetime import datetime, timezone, timedelta
            status = check()
            safe = all(status.get(k) for k in ("meal_queue", "staging", "branch_alias", "bot_verified",
                       "webhook", "db_verified", "schema_current", "outbound_locked"))
            # Silent end-to-end callback. No caller-provided recipient, time or content.
            ok = safe and scheduler.publish_wakeup(0, datetime.now(timezone.utc) + timedelta(seconds=8))
            self.send_response(202 if ok else 503)
            self.end_headers()
            return
        # Fixed, idempotent migration only. No SQL, user or connection selector in input.
        if os.getenv("VERCEL_ENV") != "preview" or not authorized(self.headers, "init-staging"):
            self.send_response(404)
            self.end_headers()
            return
        status = check()
        if not all(status.get(k) for k in ("preview", "staging", "branch_alias", "bot_verified",
                   "webhook", "db_verified", "outbound_locked", "harness", "checkout_readonly")):
            self.send_response(409)
            self.end_headers()
            return
        from lib import database
        with database.get_conn() as c:
            if c.execute("SELECT current_database()").fetchone()[0] != "kuswise_staging":
                raise RuntimeError("Unexpected target")
            database.init_db(c)
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        self._report(sync=False)

    def _report(self, *, sync):
        expiry = self.headers.get("X-QA-Invite-Expiry", "")
        action = ("sync-menu:" if sync else "enrollment:") + expiry if expiry else "readiness"
        if os.getenv("VERCEL_ENV") != "preview" or not authorized(self.headers, action):
            self.send_response(404)
            self.end_headers()
            return
        status = check()
        if expiry:
            try:
                status = enrollment(expiry, status, sync=sync)
            except Exception:
                status = {"checked": False}
        body = json.dumps(status).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
