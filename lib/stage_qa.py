"""Restricted staging preview. Never enable this harness on another branch."""
import hashlib
import hmac
import os
import time
from datetime import timedelta
from functools import lru_cache

HOST = "kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app"
BOT = "food_djini_bot"


def active():
    return (os.getenv("VERCEL_ENV") == "preview"
            and os.getenv("VERCEL_GIT_COMMIT_REF") == "staging"
            and os.getenv("VERCEL_BRANCH_URL") == HOST)


def configure():
    if os.getenv("VERCEL") != "1":
        return
    # This file belongs to the staging branch only.
    if not active() or os.getenv("TELEGRAM_BOT_USERNAME", "").strip("@") != BOT:
        raise RuntimeError("wrong QA target")
    from psycopg.conninfo import conninfo_to_dict
    cfg = conninfo_to_dict(os.environ["DATABASE_URL"])
    host = cfg.get("host", "")
    if (cfg.get("dbname") != "kuswise_staging" or not host.endswith(".neon.tech")
            or not host.startswith("ep-") or host.startswith("ep-autumn-wind")
            or "," in host or cfg.get("hostaddr") or cfg.get("service")):
        raise RuntimeError("wrong QA database")
    for key in ("POSTGRES_URL", "OPENAI_API_KEY", "ADMIN_NOTIFY_CHAT_ID", "QSTASH_TOKEN",
                "QSTASH_CURRENT_SIGNING_KEY", "QSTASH_NEXT_SIGNING_KEY", "SENTRY_DSN",
                "ADMIN_PASSWORD", "CRON_SECRET", "KUSWISE_APPLE_SANDBOX"):
        os.environ.pop(key, None)
    os.environ["FEATURES"] = ("diary_v2=on,wellbeing=on,memory=on,billing=on,privacy_cmds=on,"
                              "growth=on,image_router=on,insights=on,routine=on,app_ui=on,"
                              "app_login=on,ui_sync=on,age_check=on,teen_mode=on,quota_ledger=on")


@lru_cache(maxsize=1)
def verified_bot():
    import httpx
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not active() or not token:
        return False
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            data = client.get("https://api.telegram.org/bot" + token + "/getMe").json()
            return (data.get("result") or {}).get("username") == BOT
    except Exception:
        raise RuntimeError("QA identity check unavailable") from None


def invite_id(text):
    # A signed invitation grants access only to the sender's own test profile.
    key = os.getenv("WEBHOOK_SECRET", "")
    if not key or not text.startswith("/start qa_"):
        return None
    expiry, _, proof = text[10:].partition("_")
    if (len(expiry) != 10 or not expiry.isascii() or not expiry.isdecimal()
            or not time.time() < int(expiry) <= time.time() + 7 * 86400):
        return None
    expected = hmac.new(key.encode(), ("qa:join:" + expiry).encode(), hashlib.sha256).hexdigest()[:32]
    if hmac.compare_digest(proof.encode(), expected.encode()):
        return hashlib.sha256(proof.encode()).digest()
    return None


def member(conn, uid):
    if not active():
        return True
    return bool(conn.execute("SELECT 1 FROM qa_access WHERE user_id=%s AND valid_until>now()",
                             (uid,)).fetchone())


def install_menu(uid, language="en"):
    """The age gate can return before the ordinary profile menu sync."""
    from lib import telegram_helpers as tg
    if not active() or not verified_bot() or not isinstance(uid, int) or uid <= 0:
        return False
    locale = "uk" if language == "uk" else "en"
    if not tg._dashboard_url(locale, uid).startswith("https://" + HOST + "/app/?"):
        return False
    return bool(tg.set_chat_menu_button(uid, locale=locale, timeout=4).get("ok"))


def admit(conn, update):
    from lib.telegram_helpers import send_message
    cb = update.get("callback_query") or {}
    msg = update.get("message") or cb.get("message") or {}
    uid = ((cb or msg).get("from") or {}).get("id")
    chat = msg.get("chat") or {}
    if not uid or chat.get("id") != uid or chat.get("type") != "private" or not verified_bot():
        return False
    text = "" if cb else (msg.get("text") or "").strip()
    invitation = invite_id(text)
    if invitation:
        row = conn.execute("INSERT INTO qa_access(user_id,invite) VALUES (%s,%s) "
                           "ON CONFLICT DO NOTHING RETURNING user_id", (uid, invitation)).fetchone()
        conn.commit()
        if row:
            send_message(uid, "KusWise QA · Staging only. AI replies use sample data. No purchases. "
                              "Use /qa_free, /qa_trial, /qa_premium or /qa_auto.")
        # Never persist an invitation in signup attribution.
        msg["text"] = "/start"
    if not member(conn, uid):
        return False
    if msg.get("text") == "/start" and not cb:
        install_menu(uid, (msg.get("from") or {}).get("language_code"))
    modes = {"/qa_free": "free", "/qa_trial": "trial", "/qa_premium": "premium", "/qa_auto": "auto"}
    if text in modes:
        conn.execute("UPDATE qa_access SET tier=%s,changed_at=now() WHERE user_id=%s", (modes[text], uid))
        conn.commit()
        send_message(uid, "QA · " + modes[text] + ". Reopen the Mini App to refresh.")
        return False
    return True


def override(conn, uid, now):
    if not active():
        return None
    row = conn.execute("SELECT tier,changed_at FROM qa_access WHERE user_id=%s AND valid_until>now()",
                       (uid,)).fetchone()
    if not row or row[0] == "auto":
        return None
    tier, changed = row
    end = changed + timedelta(days=7 if tier == "trial" else 30)
    enabled = tier != "free" and end > now
    return dict(active=enabled, paid=enabled and tier == "premium", renewing=0,
                until=end if enabled else None, source=("trial" if tier == "trial" else "gift") if enabled else None,
                subscription=None, in_grace=False, channel=None)
