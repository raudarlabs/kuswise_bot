"""Stream J — one-tap sharing (N27) and the streak emoji status (N29).

Sharing
    The Mini App asks the server for a *prepared inline message*
    (``savePreparedInlineMessage``, Bot API 8.0) and hands its id to
    ``Telegram.WebApp.shareMessage``; for Stories it calls
    ``Telegram.WebApp.shareToStory`` with the URL of the same card image.
    Both need the image on a public HTTPS URL that Telegram fetches, so the
    card is served by ``/api/dashboard?img=<token>``: the token is signed
    here (HMAC from the bot token), short-lived and names the user, the
    format and the language — nothing else can be asked for.

    The card is privacy-safe by default (plan N27): streak, days with
    records and number of dishes — no weight, no calories, no meal names.

Emoji status
    Only for Telegram Premium users (PLATFORM_CHECKS §8). The Mini App asks
    for permission with ``requestEmojiStatusAccess`` after a tap; then the
    bot sets a custom emoji with ``setUserEmojiStatus``. Statuses are
    custom emoji only, so the owner provides ids in ``STREAK_EMOJI_IDS``
    (index = streak days, ``0:<id>,3:<id>,7:<id>`` → the largest key not
    above the streak). Every status is set with an expiry
    (``EMOJI_STATUS_TTL_H``): if we stop refreshing it (streak broken,
    consent withdrawn, data deleted, cron missing) it disappears by itself.

Everything here is behind the ``growth`` flag (callers check it).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from lib.config import TELEGRAM_BOT_TOKEN, TELEGRAM_BOT_USERNAME
from lib.log import error

FLAG = "growth"

CARD_STORY = "story"   # 1080 x 1920, Stories
CARD_SQUARE = "card"   # 1080 x 1080, shared message
CARD_KINDS = (CARD_STORY, CARD_SQUARE)
_SIZES = {CARD_STORY: (1080, 1920), CARD_SQUARE: (1080, 1080)}

TOKEN_TTL_S = 2 * 24 * 3600     # Telegram fetches the photo when it is sent
EMOJI_STATUS_TTL_H = 48         # status disappears unless refreshed
MAX_IMAGE_BYTES = 5 * 1024 * 1024  # InlineQueryResultPhoto limit


# ---------------------------------------------------------------------------
# Signed image tokens
# ---------------------------------------------------------------------------

def _key() -> bytes:
    secret = os.environ.get("SHARE_SECRET") or TELEGRAM_BOT_TOKEN or ""
    return hmac.new(b"kuswise-share-v1", secret.encode("utf-8"), hashlib.sha256).digest()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign_token(user_id: int, kind: str, locale: str, now: float | None = None) -> str:
    if kind not in CARD_KINDS:
        raise ValueError(kind)
    exp = int((now if now is not None else time.time()) + TOKEN_TTL_S)
    payload = f"{int(user_id)}.{kind}.{locale}.{exp}".encode("ascii")
    sig = hmac.new(_key(), payload, hashlib.sha256).digest()[:16]
    return f"{_b64(payload)}.{_b64(sig)}"


def verify_token(token: str, now: float | None = None) -> dict | None:
    """``{"user_id", "kind", "locale"}`` or None (bad signature, expired,
    malformed)."""
    if not token or len(token) > 200 or not _key():
        return None
    try:
        p64, s64 = token.split(".", 1)
        payload = _unb64(p64)
        sig = _unb64(s64)
    except Exception:
        return None
    expected = hmac.new(_key(), payload, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        uid, kind, locale, exp = payload.decode("ascii").split(".")
        uid_i, exp_i = int(uid), int(exp)
    except Exception:
        return None
    if kind not in CARD_KINDS or locale not in ("uk", "en") or uid_i <= 0:
        return None
    if exp_i < (now if now is not None else time.time()):
        return None
    return {"user_id": uid_i, "kind": kind, "locale": locale}


def image_url(host: str, token: str) -> str:
    """Public URL of a card. ``host`` is the Mini App's own host, so the
    image comes from the launch origin (domain rule, PLATFORM_CHECKS §10)."""
    return f"https://{host}/api/dashboard?img={token}"


# ---------------------------------------------------------------------------
# Week stats (privacy-safe: no weight, no calories, no meal names)
# ---------------------------------------------------------------------------

def effective_streak(streak_row: dict | None, today_local: str) -> int:
    """``user_streaks.current_streak`` is only updated when a meal is saved,
    so after a gap it still shows the old number. Same rule as
    ``update_streak_for_meal``: logged today or yesterday — the streak is
    alive; a one-day gap is covered by a freeze; otherwise it is 0."""
    if not streak_row or not streak_row.get("last_log_date"):
        return 0
    try:
        last = date.fromisoformat(str(streak_row["last_log_date"])[:10])
        today = date.fromisoformat(today_local[:10])
    except ValueError:
        return 0
    gap = (today - last).days
    cur = int(streak_row.get("current_streak") or 0)
    if gap <= 1:
        return cur
    if gap == 2 and int(streak_row.get("freeze_days_remaining") or 0) > 0:
        return cur
    return 0


def week_stats(conn, user_id: int, today_local: str) -> dict:
    """Last 7 local days ending today: days with records, dishes, streak."""
    from lib.database import get_streak
    start = (date.fromisoformat(today_local) - timedelta(days=6)).isoformat()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(DISTINCT date), COUNT(*) FROM meals "
            "WHERE user_id = %s AND date >= %s AND date <= %s",
            (int(user_id), start, today_local),
        )
        row = cur.fetchone() or (0, 0)
    streak_row = get_streak(conn, int(user_id))
    return {
        "days_logged": int(row[0] or 0),
        "meals": int(row[1] or 0),
        "streak": effective_streak(streak_row, today_local),
        "best": int((streak_row or {}).get("longest_streak") or 0),
    }


# ---------------------------------------------------------------------------
# Card image
# ---------------------------------------------------------------------------

# KusWise 2.0 palette, same values as lib/recap.py.
_BG_TOP = (74, 46, 20)
_BG_BOTTOM = (17, 18, 20)
_FG = (243, 237, 223)
_DIM = (184, 177, 164)
_ACCENT = (249, 150, 30)
_GOLD = (216, 183, 123)


def card_lines(stats: dict, locale: str) -> dict[str, str]:
    """All texts on the card (also used by tests and the share caption)."""
    from lib.i18n import t
    from lib.i18n.plurals import pluralize

    def days(n: int) -> str:
        return pluralize(n, locale, t("growth_j.day_one", locale=locale),
                         t("growth_j.day_few", locale=locale),
                         t("growth_j.day_many", locale=locale))

    n = int(stats.get("streak") or 0)
    return {
        "title": t("growth_j.card_title", locale=locale),
        "big": str(n),
        "big_label": t("growth_j.card_streak_label", locale=locale, days=days(n)),
        "days": t("growth_j.card_days_logged", locale=locale, n=int(stats.get("days_logged") or 0)),
        "meals": t("growth_j.card_meals", locale=locale, n=int(stats.get("meals") or 0)),
        "cta": t("growth_j.card_cta", locale=locale),
        "handle": f"@{TELEGRAM_BOT_USERNAME}" if TELEGRAM_BOT_USERNAME else "KusWise",
    }


def render_card(stats: dict, locale: str, kind: str = CARD_SQUARE,
                invite_url: str | None = None) -> bytes:
    """JPEG of the week card (InlineQueryResultPhoto wants JPEG)."""
    from PIL import Image, ImageDraw

    from lib.recap import _make_qr_image, _try_truetype, paste_kus_badge

    w, h = _SIZES[kind]
    img = Image.new("RGB", (w, h), _BG_BOTTOM)
    draw = ImageDraw.Draw(img)
    for y in range(h):  # vertical gradient
        k = y / max(h - 1, 1)
        c = tuple(int(_BG_TOP[i] * (1 - k) + _BG_BOTTOM[i] * k) for i in range(3))
        draw.line([(0, y), (w, y)], fill=c)

    lines = card_lines(stats, locale)
    tall = kind == CARD_STORY
    y = 220 if tall else 90

    def center(text: str, size: int, fill, bold: bool = True, gap: int = 24) -> None:
        nonlocal y
        font = _try_truetype(size, bold=bold)
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(((w - (box[2] - box[0])) / 2, y), text, font=font, fill=fill)
        y += (box[3] - box[1]) + gap

    badge = 150 if tall else 110
    paste_kus_badge(img, badge, w - badge - 40, 40)
    center(lines["title"], 64 if tall else 56, _FG, gap=70 if tall else 40)
    # The streak number inside an accent ring.
    r = 210 if tall else 170
    cx, cy = w // 2, y + r
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=_ACCENT, width=18)
    big = _try_truetype(200 if tall else 160, bold=True)
    box = draw.textbbox((0, 0), lines["big"], font=big)
    draw.text((cx - (box[2] - box[0]) / 2 - box[0], cy - (box[3] - box[1]) / 2 - box[1]),
              lines["big"], font=big, fill=_ACCENT)
    y = cy + r + (50 if tall else 30)
    center(lines["big_label"], 52 if tall else 44, _FG, gap=60 if tall else 30)
    center(lines["days"], 44 if tall else 38, _DIM, bold=False, gap=20)
    center(lines["meals"], 44 if tall else 38, _DIM, bold=False, gap=60 if tall else 30)

    if invite_url and tall:
        qr = _make_qr_image(invite_url, target_px=300)
        img.paste(qr, ((w - 300) // 2, y + 20))
        y += 360
    y = h - (230 if tall else 150)
    center(lines["cta"], 50 if tall else 42, _GOLD, gap=16)
    center(lines["handle"], 40 if tall else 34, _DIM, bold=False)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88, optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Prepared inline message (shareMessage) — Bot API
# ---------------------------------------------------------------------------

def _tg(method: str, payload: dict) -> dict:
    from lib.telegram_helpers import _call
    return _call(method, json=payload, timeout=10)


def prepare_share_message(user_id: int, photo_url: str, caption: str,
                          button_text: str, button_url: str) -> dict | None:
    """``savePreparedInlineMessage`` with the card photo and a "Try KusWise"
    button. Returns ``{"id", "expiration_date"}`` or None."""
    result: dict[str, Any] = {
        "type": "photo",
        "id": f"wk{int(time.time())}",
        "photo_url": photo_url,
        "thumbnail_url": photo_url,
        "caption": caption[:1024],
        "parse_mode": "HTML",
    }
    if button_url:
        result["reply_markup"] = {"inline_keyboard": [[{"text": button_text[:64], "url": button_url}]]}
    resp = _tg("savePreparedInlineMessage", {
        "user_id": int(user_id),
        "result": result,
        "allow_user_chats": True,
        "allow_bot_chats": False,
        "allow_group_chats": True,
        "allow_channel_chats": True,
    })
    if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("result"), dict):
        r = resp["result"]
        if r.get("id"):
            return {"id": str(r["id"]), "expiration_date": r.get("expiration_date")}
    error("share_prepare_failed", user_id=user_id,
          description=(resp or {}).get("description") if isinstance(resp, dict) else None)
    return None


# ---------------------------------------------------------------------------
# Emoji status (N29)
# ---------------------------------------------------------------------------

def emoji_ids(raw: str | None = None) -> dict[int, str]:
    """``STREAK_EMOJI_IDS``: ``"0:5368…,3:5370…,7:5371…"`` → {0: id, 3: id, 7: id}.
    A bare id (no colon) means "for any streak". Bad parts are ignored."""
    raw = os.environ.get("STREAK_EMOJI_IDS") if raw is None else raw
    out: dict[int, str] = {}
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        key, sep, val = part.partition(":")
        if not sep:
            key, val = "1", key
        key, val = key.strip(), val.strip()
        if key.isdigit() and val.isdigit():
            out[int(key)] = val
    return out


def emoji_available() -> bool:
    return bool(emoji_ids())


def emoji_for_streak(streak: int, ids: dict[int, str] | None = None) -> str | None:
    """Custom emoji id for a streak: the largest configured key ≤ streak.
    None for a streak of 0 (no status) or nothing configured."""
    ids = emoji_ids() if ids is None else ids
    if streak <= 0 or not ids:
        return None
    keys = [k for k in ids if k <= streak]
    return ids[max(keys)] if keys else None


def set_emoji_status(user_id: int, custom_emoji_id: str | None,
                     now: datetime | None = None) -> dict:
    """``setUserEmojiStatus``; an empty id removes the status."""
    payload: dict[str, Any] = {"user_id": int(user_id)}
    if custom_emoji_id:
        now = now or datetime.now(timezone.utc)
        payload["emoji_status_custom_emoji_id"] = custom_emoji_id
        payload["emoji_status_expiration_date"] = int(
            (now + timedelta(hours=EMOJI_STATUS_TTL_H)).timestamp())
    else:
        payload["emoji_status_custom_emoji_id"] = ""
    return _tg("setUserEmojiStatus", payload)


def _store(conn):
    from lib import referrals
    return referrals.store_for(conn)


def enable_emoji_status(conn, user_id: int, streak: int,
                        now: datetime | None = None) -> dict:
    """After ``emojiStatusAccessRequested`` → ``allowed``: remember the
    consent and set the status now. Returns ``{"ok", "emoji_id", "reason"}``."""
    now = now or datetime.now(timezone.utc)
    store = _store(conn)
    store.ensure(int(user_id), now)
    store.set_emoji(int(user_id), granted_at=now)
    return refresh_emoji_status(conn, int(user_id), streak, now=now, force=True)


def disable_emoji_status(conn, user_id: int, now: datetime | None = None) -> dict:
    """Withdraw consent and clear the status on Telegram."""
    store = _store(conn)
    store.set_emoji(int(user_id), granted_at=None, set_at=now or datetime.now(timezone.utc), value="")
    resp = set_emoji_status(int(user_id), None)
    return {"ok": bool(isinstance(resp, dict) and resp.get("ok")), "emoji_id": None, "reason": "off"}


def refresh_emoji_status(conn, user_id: int, streak: int, now: datetime | None = None,
                         force: bool = False) -> dict:
    """Set the status for ``streak`` if consent is on. Calls Telegram only
    when the value changes or the last set is older than half the TTL, so
    the status never expires while the streak lives."""
    from lib.telegram_helpers import is_blocked_response

    now = now or datetime.now(timezone.utc)
    store = _store(conn)
    row = store.get(int(user_id)) or {}
    if not row.get("emoji_granted_at"):
        return {"ok": False, "emoji_id": None, "reason": "no_consent"}
    emoji_id = emoji_for_streak(streak)
    value = emoji_id or ""
    last_set = row.get("emoji_set_at")
    fresh = bool(last_set) and (now - last_set) < timedelta(hours=EMOJI_STATUS_TTL_H / 2)
    if not force and value == (row.get("emoji_value") or "") and (fresh or not value):
        return {"ok": True, "emoji_id": emoji_id, "reason": "unchanged"}
    resp = set_emoji_status(int(user_id), emoji_id, now=now)
    if isinstance(resp, dict) and resp.get("ok"):
        store.set_emoji(int(user_id), set_at=now, value=value)
        return {"ok": True, "emoji_id": emoji_id, "reason": "set" if emoji_id else "cleared"}
    if is_blocked_response(resp) or "access" in str((resp or {}).get("description", "")).lower():
        # The user revoked the permission in Telegram, or blocked the bot.
        store.set_emoji(int(user_id), granted_at=None, set_at=now, value="")
        return {"ok": False, "emoji_id": None, "reason": "revoked"}
    return {"ok": False, "emoji_id": None, "reason": "failed"}


def refresh_all_emoji_statuses(conn, now: datetime | None = None, limit: int = 500) -> dict:
    """For a daily cron (stream B owns crons): refresh every consenting
    user's status from their current streak. Returns counters."""
    from lib import flags
    from lib.database import get_profile, get_streak
    from lib.datehelpers import today_str_user

    now = now or datetime.now(timezone.utc)
    counts = {"checked": 0, "set": 0, "cleared": 0, "unchanged": 0, "revoked": 0, "failed": 0}
    if not emoji_available():
        return counts
    for uid in _store(conn).emoji_users(limit):
        if not flags.is_enabled(FLAG, uid):
            continue
        counts["checked"] += 1
        try:
            profile = get_profile(conn, uid) or {}
            streak = effective_streak(get_streak(conn, uid), today_str_user(profile))
            res = refresh_emoji_status(conn, uid, streak, now=now)
        except Exception as exc:
            error("emoji_status_refresh_failed", exc=exc, user_id=uid)
            try:
                conn.rollback()
            except Exception:
                pass
            counts["failed"] += 1
            continue
        key = res["reason"] if res["reason"] in counts else ("failed" if not res["ok"] else "set")
        counts[key] += 1
    return counts


# ---------------------------------------------------------------------------
# Chat button ``shr:week`` (N27 outside the Mini App)
# ---------------------------------------------------------------------------

def share_caption(stats: dict, locale: str, link: str) -> str:
    from lib.i18n import t
    lines = card_lines(stats, locale)
    return t("growth_j.share_caption", locale=locale, streak=lines["big"],
             days=lines["big_label"], link=link)


def handle_callback(conn, cb: dict, profile: dict | None = None) -> None:
    """``shr:week`` — send the privacy-safe week card into the user's chat
    with a "share" button (Telegram's chat picker). Any message — the
    evening summary, the weekly recap (streams B, I) — can carry it."""
    from lib import flags, quotas, referrals
    from lib.database import get_profile
    from lib.datehelpers import today_str_user
    from lib.i18n import locale_of, t
    from lib.telegram_helpers import answer_callback_query, send_photo

    uid = (cb.get("from") or {}).get("id")
    data = cb.get("data") or ""
    profile = profile if profile is not None else (get_profile(conn, uid) if uid else None)
    locale = locale_of(profile or {})
    if not uid or not flags.is_enabled(FLAG, uid) or data != "shr:week":
        answer_callback_query(cb.get("id"), t("growth_j.unavailable", locale=locale))
        return
    q = quotas.consume(conn, uid, "share_recap")
    if not q.allowed:
        answer_callback_query(cb.get("id"), (quotas.rejection_text(q, "share_recap", locale) or "")[:200])
        return
    answer_callback_query(cb.get("id"))
    stats = week_stats(conn, uid, today_str_user(profile or {}))
    link = referrals.invite_link(referrals.code_for(conn, uid))
    jpeg = render_card(stats, locale, CARD_SQUARE)
    share = referrals.share_url(link, t("growth_j.ref_share_text", locale=locale, days=referrals.BONUS_DAYS))
    kb = {"inline_keyboard": [[{"text": t("growth_j.btn_share_card", locale=locale), "url": share}]]}
    send_photo(uid, jpeg, caption=share_caption(stats, locale, link), filename="week.jpg", reply_markup=kb)
