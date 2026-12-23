"""Restricted staging preview. Never enable this harness on another branch."""
import os
import secrets
from datetime import timedelta
from functools import lru_cache

HOST = "kuswise-bot-git-staging-vicgorlenko-6241s-projects.vercel.app"
BOT = "food_djini_bot"
MEAL_URL = "https://" + HOST + "/api/cron_scheduler"
FEATURES = ("diary_v2=on,wellbeing=on,memory=on,billing=on,privacy_cmds=on,"
            "growth=on,image_router=on,package_photo=on,insights=on,routine=on,app_ui=on,"
            "app_login=on,apple_login=on,apple_health=on,ui_sync=on,age_check=on,teen_mode=on,quota_ledger=on")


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
    # Branch-scoped preview credential only. Never use a custom provider URL or retry a paid call.
    os.environ["OPENAI_MAX_RETRIES"] = "0"
    os.environ["SCHEDULER_WAKE_URL"] = MEAL_URL
    for key in ("POSTGRES_URL", "OPENAI_BASE_URL", "ADMIN_NOTIFY_CHAT_ID", "SENTRY_DSN",
                "ADMIN_PASSWORD", "CRON_SECRET", "KUSWISE_APPLE_SANDBOX"):
        os.environ.pop(key, None)
    # This isolated preview accepts every authenticated tester. A stale
    # beta list would fail Telegram verification before the app gets a say.
    os.environ.pop("ALLOWED_USER_IDS", None)
    os.environ["FEATURES"] = FEATURES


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


def has_test_settings(conn, uid):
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
    if (not active() or type(uid) is not int or uid <= 0 or chat.get("id") != uid
            or chat.get("type") != "private" or not verified_bot()):
        return False
    text = "" if cb else (msg.get("text") or "").strip()
    # Telegram already authenticated the webhook. Never use a start
    # parameter as identity. Keep old links working as an ordinary /start.
    if text.startswith("/start qa_"):
        msg["text"] = text = "/start"
    # qa_access now only stores per-chat simulation settings. Expiry resets
    # the simulated tier, never access to a verified user's own profile.
    new = False
    if not has_test_settings(conn, uid):
        row = conn.execute("""
            INSERT INTO qa_access(user_id,invite) VALUES (%s,%s)
            ON CONFLICT (user_id) DO UPDATE SET tier='auto', changed_at=now(),
                valid_until=now()+interval '30 days'
            WHERE qa_access.valid_until<=now() RETURNING user_id""", (uid, secrets.token_bytes(32))).fetchone()
        conn.commit()
        new = bool(row)
    if new or text == "/start":
        from lib import i18n
        lang = i18n.normalize_lang(((cb or msg).get("from") or {}).get("language_code"))
        install_menu(uid, lang)
        if new:
            send_message(uid, i18n.t("qa.welcome", locale=lang))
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
    # No /start is required for Apple or a direct Mini App login.
    # A tester can still opt into Free and Trial in their private chat.
    tier, changed = ("premium", now) if not row or row[0] == "auto" else row
    end = changed + timedelta(days=7 if tier == "trial" else 30)
    enabled = tier != "free" and end > now
    return dict(active=enabled, paid=enabled and tier == "premium", renewing=0,
                until=end if enabled else None, source=("trial" if tier == "trial" else "gift") if enabled else None,
                subscription=None, in_grace=False, channel=None)
