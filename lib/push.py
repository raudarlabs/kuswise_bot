"""iPhone app push through Expo (https://exp.host/--/api/v2/push/send).

Devices are registered by the app (``push_register``) and tied to the login
session that registered them (``login_hash`` = app_tokens.token_hash), so
logging out or "End all app sign-ins" removes them. Tickets are checked for
receipts about 15 minutes later (``check_receipts``, hourly cron); a
``DeviceNotRegistered`` receipt or ticket deletes the device, and the user
falls back to Telegram.
"""
from __future__ import annotations

import re

SEND_URL = "https://exp.host/--/api/v2/push/send"
RECEIPTS_URL = "https://exp.host/--/api/v2/push/getReceipts"
TOKEN_RE = re.compile(r"^(ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_\-]{10,200}\]$")
PLATFORMS = ("ios", "android")
TITLE_MAX = 40
BODY_MAX = 170


def valid_token(token: str) -> bool:
    return bool(TOKEN_RE.match(token or ""))


def register(conn, user_id: int, token: str, platform: str, device: str = "",
             login_hash: str | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO push_devices (token, user_id, login_hash, platform, device) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (token) DO UPDATE SET "
            "user_id = EXCLUDED.user_id, login_hash = EXCLUDED.login_hash, "
            "platform = EXCLUDED.platform, device = EXCLUDED.device",
            (token, user_id, login_hash, platform, (device or "").strip()[:80] or None),
        )
    conn.commit()


def unregister(conn, user_id: int, token: str) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM push_devices WHERE token = %s AND user_id = %s", (token, user_id))
    conn.commit()


def drop_for_login(conn, login_hash: str) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM push_devices WHERE login_hash = %s", (login_hash,))
    conn.commit()


def drop_for_user(conn, user_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM push_devices WHERE user_id = %s", (user_id,))
    conn.commit()


def tokens(conn, user_id: int) -> list[str]:
    try:
        with conn.cursor() as cur:
            from lib import stage_qa
            if stage_qa.active():
                cur.execute("""SELECT d.token FROM push_devices d JOIN app_tokens a
                    ON a.token_hash=d.login_hash AND a.user_id=d.user_id
                    WHERE d.user_id=%s AND d.platform='ios' AND a.revoked_at IS NULL
                    AND a.expires_at>now() ORDER BY d.created_at DESC""", (user_id,))
            else:
                cur.execute("SELECT token FROM push_devices WHERE user_id = %s ORDER BY created_at DESC",
                            (user_id,))
            return [r[0] for r in cur.fetchall() or []]
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return []


def has_device(conn, user_id: int) -> bool:
    return bool(tokens(conn, user_id))


def _post(url: str, payload) -> dict | None:
    from lib import stage_qa
    if stage_qa.active() and url != RECEIPTS_URL:
        if (url != SEND_URL or not isinstance(payload, list) or not payload
                or any(m.get("data", {}).get("kind") not in ("meal_reminder", "wellbeing") for m in payload)
                or not stage_qa.verified_bot()):
            return None
    try:
        from lib.telegram_helpers import _http
        resp = _http().post(url, json=payload, timeout=15,
                            headers={"Accept": "application/json", "Content-Type": "application/json"})
        return resp.json()
    except Exception as exc:
        from lib.log import error
        error("push_http_failed", exc=exc)
        return None


def send(conn, user_id: int, title: str, body: str, data: dict, ttl: int, thread: str) -> bool:
    """Push to every device of the user. True when Expo accepted at least one."""
    toks = tokens(conn, user_id)
    if not toks:
        return False
    title = (title or "").strip()[:TITLE_MAX]
    body = (body or "").strip()
    if len(body) > BODY_MAX:
        body = body[:BODY_MAX - 1].rstrip() + "…"
    messages = [{"to": t, "title": title, "body": body, "sound": "default", "ttl": int(ttl),
                 "threadId": thread, "data": data} for t in toks]
    out = _post(SEND_URL, messages)
    tickets = (out or {}).get("data") if isinstance(out, dict) else None
    if not isinstance(tickets, list):
        return False
    ok = False
    with conn.cursor() as cur:
        for tok, ticket in zip(toks, tickets):
            if not isinstance(ticket, dict):
                continue
            if ticket.get("status") == "ok" and ticket.get("id"):
                ok = True
                cur.execute("INSERT INTO push_tickets (ticket_id, token, user_id) VALUES (%s, %s, %s) "
                            "ON CONFLICT DO NOTHING", (str(ticket["id"]), tok, user_id))
            elif (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                cur.execute("DELETE FROM push_devices WHERE token = %s", (tok,))
    conn.commit()
    return ok


def check_receipts(conn, limit: int = 1000) -> dict:
    """Receipts of tickets older than 15 minutes; dead devices are removed."""
    with conn.cursor() as cur:
        cur.execute("SELECT ticket_id, token FROM push_tickets WHERE created_at < now() - INTERVAL '15 minutes' "
                    "ORDER BY created_at LIMIT %s", (limit,))
        rows = cur.fetchall() or []
    if not rows:
        return {"checked": 0, "removed": 0}
    by_id = {r[0]: r[1] for r in rows}
    out = _post(RECEIPTS_URL, {"ids": list(by_id)})
    receipts = (out or {}).get("data") if isinstance(out, dict) else None
    if not isinstance(receipts, dict):
        return {"checked": 0, "removed": 0}
    removed = 0
    with conn.cursor() as cur:
        for tid, rec in receipts.items():
            if isinstance(rec, dict) and (rec.get("details") or {}).get("error") == "DeviceNotRegistered":
                cur.execute("DELETE FROM push_devices WHERE token = %s", (by_id.get(tid),))
                removed += 1
        cur.execute("DELETE FROM push_tickets WHERE ticket_id = ANY(%s)", (list(by_id),))
    conn.commit()
    return {"checked": len(by_id), "removed": removed}
